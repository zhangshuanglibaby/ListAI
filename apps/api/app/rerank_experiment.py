"""对照 VikingDB 可选重排序（任务 47）。

本模块是**默认关闭、零外发实现**的 E5 重排对照台：它在 #42 评测台**同一份固定知识快照、
同一批固定混合候选集**上，把 E4 的 RRF 融合顺序与「重排后的顺序」并排比较，给出排名变化、
检索指标差、失败原因与外发审计。

结构上钉死的六条边界：

1. **默认关闭，且默认不授权外发。** 服务开关与外发授权是两个互相独立的闸门，都必须显式
   打开；两个都打开、凭据已配置、客户端已注入、且本次调用的片段级白名单覆盖全部候选，
   才会真正发起一次重排请求。任一条件不满足时**一帧资料都不发送**，E4 基线照常可用。
2. **本模块不实现任何客户端。** 仓库不新增依赖，本模块也不含任何网络实现：没有端点地址、
   没有传输层代码、没有读取任何密钥明文。重排客户端由调用方注入；本轮只用**服务替身**
   验证，替身表现一律不写成真实提升。
3. **只发送允许外发的候选片段。** 外发载荷只有「题面 + 候选片段正文」，没有内部片段标识、
   没有标注、没有任何业务资料；不在本次过滤范围内的片段一律不发送，回包里出现任何未声明
   字段也一律拒绝。**不迁移任何向量数据**，本模块不建引擎、不落库、不写文件。
4. **拒绝新增候选与越界结果。** 回包的名次必须恰好覆盖本次发送的全部片段：越界、重复、
   缺失、出现未声明字段、分数不是有限数值，一律拒绝。
5. **异常一律回退原 RRF 并标注原因，回退不计 E5 成功。** 超时、客户端不可用、非法回包、
   外发越界都退回 E4 的融合顺序，写明原因码；只要发生回退，本题就不计入 E5 成功。
6. **不把替身表现当作真实提升。** 报告里真实提升恒为「未测」，代价与延迟一律标未知，
   不填零。

独立标注只用于**给排名打分**，不进入外发载荷，也不进入任何排名。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from . import retrieval_evaluation

LOGGER = logging.getLogger("listai.rerank_experiment")

CAPABILITY = "rerank_experiment"
EXPERIMENT_VERSION = "rerank-experiment-v1"
MODE = "replay"

# --- 服务商与候选模型（只是候选接入点，不代表已配置或已实测） -------------

PROVIDER = "vikingdb"
MODEL_ID = "base-multilingual-rerank"

# --- 开关与授权（三个环境变量互相独立） ---------------------------------

ENABLED_ENV = "LISTAI_RERANK_EXPERIMENT_ENABLED"
OUTBOUND_ENV = "LISTAI_RERANK_OUTBOUND_AUTHORIZED"
CREDENTIAL_ENV = "LISTAI_RERANK_CREDENTIAL"
ENABLED_VALUES = frozenset({"1", "true", "yes", "on"})

# --- 与 #42 评测台对齐的自造常量（由契约测试逐项钉住） -------------------

BASELINE_STRATEGY_ID = "e4_hybrid"
EXPERIMENT_STRATEGY_ID = "e5_rerank"
RECALL_CUTOFF = 5
PRECISION_CUTOFF = 5
NDCG_CUTOFF = 5
FUSED_LIMIT = 8
FINAL_MIN_EVIDENCE = 3
FINAL_MAX_EVIDENCE = 5

# --- 本模块自己的上限 ---------------------------------------------------

MAX_ID_LENGTH = 64
MAX_QUERY_CHARS = 500
MAX_DOCUMENT_CHARS = 2000
DEFAULT_TIMEOUT_SECONDS = 5.0
MAX_TIMEOUT_SECONDS = 30.0

# --- 失败原因码（回退原因；全部只描述本模块这一侧） ---------------------

SERVICE_DISABLED = "SERVICE_DISABLED"
OUTBOUND_NOT_AUTHORIZED = "OUTBOUND_NOT_AUTHORIZED"
CREDENTIAL_NOT_CONFIGURED = "CREDENTIAL_NOT_CONFIGURED"
CLIENT_UNAVAILABLE = "CLIENT_UNAVAILABLE"
OUTBOUND_SCOPE_VIOLATION = "OUTBOUND_SCOPE_VIOLATION"
RERANK_TIMEOUT = "RERANK_TIMEOUT"
RERANK_UNAVAILABLE = "RERANK_UNAVAILABLE"
RERANK_RESULT_OUT_OF_SCOPE = "RERANK_RESULT_OUT_OF_SCOPE"
RERANK_RESULT_INCOMPLETE = "RERANK_RESULT_INCOMPLETE"
RERANK_RESULT_INVALID = "RERANK_RESULT_INVALID"

FALLBACK_MESSAGES: dict[str, str] = {
    SERVICE_DISABLED: "重排实验默认关闭；本次未发送任何资料，沿用 E4 融合顺序。",
    OUTBOUND_NOT_AUTHORIZED: "未取得外发授权；本次未发送任何资料，沿用 E4 融合顺序。",
    CREDENTIAL_NOT_CONFIGURED: "未配置重排服务专用凭据；本次未发送任何资料，沿用 E4 融合顺序。",
    CLIENT_UNAVAILABLE: "没有可用的重排客户端；本次未发送任何资料，沿用 E4 融合顺序。",
    OUTBOUND_SCOPE_VIOLATION: "候选片段不在本次外发白名单内；本次未发送任何资料，沿用 E4 融合顺序。",
    RERANK_TIMEOUT: "重排服务超时；结果未知，已回退 E4 融合顺序。",
    RERANK_UNAVAILABLE: "重排服务不可用；已回退 E4 融合顺序。",
    RERANK_RESULT_OUT_OF_SCOPE: "重排回包越界或出现未声明字段；已拒绝并回退 E4 融合顺序。",
    RERANK_RESULT_INCOMPLETE: "重排回包缺少已发送的片段；已拒绝并回退 E4 融合顺序。",
    RERANK_RESULT_INVALID: "重排回包不是合法排名；已拒绝并回退 E4 融合顺序。",
}

RESULT_KEYS = frozenset({"index", "score"})
TOP_LEVEL_RESULT_KEYS = frozenset({"results"})

COST_UNKNOWN: dict[str, Any] = {
    "known": False,
    "amount": None,
    "currency": None,
    "reason": "本轮未授权真实调用；重排服务的单价与用量未知，不填零。",
}


class ExperimentRequestError(ValueError):
    """调用方参数不合法；不产生任何外发。"""


class RerankTimeout(TimeoutError):
    """重排客户端在约定时间内没有返回。"""


@dataclass(frozen=True)
class RerankRequest:
    """一次外发载荷；刻意不含任何内部片段标识、标注或业务资料。"""

    model_id: str
    query: str
    documents: tuple[str, ...]
    timeout_seconds: float


class RerankClient(Protocol):
    """注入的重排客户端契约；本模块不提供任何实现。"""

    def rerank(self, request: RerankRequest) -> Any:  # pragma: no cover - 协议声明
        ...


# --- 客户端注入 ---------------------------------------------------------

_BOUND_CLIENT: Any = None


def bind_client(client: Any | None) -> None:
    """绑定模块级默认客户端；传 None 恢复为「没有客户端」。"""
    global _BOUND_CLIENT
    _BOUND_CLIENT = client


def _resolve_client(client: Any | None) -> Any:
    return client if client is not None else _BOUND_CLIENT


def _client_kind(client: Any) -> str:
    kind = getattr(client, "client_kind", "unknown")
    return kind if isinstance(kind, str) and kind else "unknown"


# --- 开关 ---------------------------------------------------------------


def service_enabled(enabled: bool | None = None) -> bool:
    """重排实验是否启用；默认关闭，必须显式打开。"""
    if enabled is not None:
        return bool(enabled)
    return os.environ.get(ENABLED_ENV, "").strip().lower() in ENABLED_VALUES


def outbound_authorized(authorized: bool | None = None) -> bool:
    """是否取得外发授权；默认不授权，必须显式打开。"""
    if authorized is not None:
        return bool(authorized)
    return os.environ.get(OUTBOUND_ENV, "").strip().lower() in ENABLED_VALUES


def credential_configured() -> bool:
    """重排服务专用凭据是否已配置；**只判断存在性，从不读取或回显取值**。"""
    return bool((os.environ.get(CREDENTIAL_ENV) or "").strip())


def readiness(client: Any | None = None) -> dict[str, Any]:
    """发车前的四道闸门与四项**未核实**事实；本模块无法核实的一律标未测。"""
    active = _resolve_client(client)
    blockers: list[str] = []
    if not service_enabled():
        blockers.append(SERVICE_DISABLED)
    if not outbound_authorized():
        blockers.append(OUTBOUND_NOT_AUTHORIZED)
    if not credential_configured():
        blockers.append(CREDENTIAL_NOT_CONFIGURED)
    if active is None:
        blockers.append(CLIENT_UNAVAILABLE)
    return {
        "provider": PROVIDER,
        "model_id": MODEL_ID,
        "service_enabled": service_enabled(),
        "outbound_authorized": outbound_authorized(),
        "credential_configured": credential_configured(),
        "credential_env": CREDENTIAL_ENV,
        "client_bound": active is not None,
        "client_kind": _client_kind(active) if active is not None else "",
        "ready": not blockers,
        "blockers": blockers,
        # 下面四项本模块**无法**自行核实，一律如实标未测/未知。
        "permission_verified": "untested",
        "pricing": "unknown",
        "model_availability": "untested",
        "ark_credentials_reused": False,
    }


# --- 小工具 -------------------------------------------------------------


def _clean(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:limit]


def _ratio(numerator: float, denominator: int) -> dict[str, Any]:
    """分母为零一律返回 ``rate=None``（不适用），绝不返回 0。"""
    rate = None if denominator == 0 else numerator / denominator
    return {"numerator": numerator, "denominator": denominator, "rate": rate}


def _mean(values: Sequence[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "mean": None}
    return {"count": len(values), "mean": sum(values) / len(values)}


def _canonical(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _gain(grade: int) -> float:
    return float(2**grade - 1)


def _dcg(gains: Sequence[float]) -> float:
    return sum(gain / math.log2(rank + 1) for rank, gain in enumerate(gains, start=1))


def corpus_digest() -> str:
    """本次可见语料的摘要；同一份快照必然得到同一个值。"""
    items = [
        [chunk_id, retrieval_evaluation.CHUNK_BY_ID[chunk_id].content]
        for chunk_id in sorted(retrieval_evaluation.VISIBLE_CHUNK_IDS)
    ]
    return _digest(_canonical(items))


def _payload_digest(request: RerankRequest) -> str:
    return _digest(
        _canonical(
            {
                "model_id": request.model_id,
                "query": request.query,
                "documents": list(request.documents),
            }
        )
    )


# --- 指标（与 #42 的口径逐字对齐，由契约测试钉住） ----------------------


def retrieval_metrics(
    ranking: Sequence[str], relevant: dict[str, int]
) -> dict[str, Any]:
    """有答案题的检索指标；无相关片段时分母为零，rate 一律为 None。"""
    hit_ranks: dict[str, int] = {}
    for index, chunk_id in enumerate(ranking, start=1):
        if chunk_id in relevant and chunk_id not in hit_ranks:
            hit_ranks[chunk_id] = index

    top_recall = [chunk_id for chunk_id in ranking[:RECALL_CUTOFF] if chunk_id in relevant]
    recall = _ratio(len(top_recall), len(relevant))

    k = min(PRECISION_CUTOFF, len(ranking))
    precision_hits = len([chunk_id for chunk_id in ranking[:k] if chunk_id in relevant])
    precision = _ratio(precision_hits, k)
    precision["k"] = k

    reciprocal_rank = 0.0
    if hit_ranks:
        reciprocal_rank = 1.0 / float(min(hit_ranks.values()))

    gains = [
        _gain(relevant[chunk_id])
        for chunk_id in ranking[:NDCG_CUTOFF]
        if chunk_id in relevant
    ]
    ideal = sorted((_gain(grade) for grade in relevant.values()), reverse=True)[
        :NDCG_CUTOFF
    ]
    idcg = _dcg(ideal)
    ndcg = None if idcg == 0 else _dcg(gains) / idcg

    missed = [chunk_id for chunk_id in relevant if chunk_id not in hit_ranks]
    low_rank = [chunk_id for chunk_id, rank in hit_ranks.items() if rank > RECALL_CUTOFF]

    return {
        "hit_ranks": hit_ranks,
        "missed_chunks": sorted(missed),
        "low_rank_chunks": sorted(low_rank),
        "recall_at_5": recall,
        "precision_at_k": precision,
        "reciprocal_rank": reciprocal_rank,
        "ndcg": ndcg,
    }


def _aggregate(metrics_list: Sequence[dict[str, Any]]) -> dict[str, Any]:
    return {
        "question_count": len(metrics_list),
        "recall_at_5": _ratio(
            sum(item["recall_at_5"]["numerator"] for item in metrics_list),
            sum(item["recall_at_5"]["denominator"] for item in metrics_list),
        ),
        "precision_at_k": _ratio(
            sum(item["precision_at_k"]["numerator"] for item in metrics_list),
            sum(item["precision_at_k"]["denominator"] for item in metrics_list),
        ),
        "reciprocal_rank": _mean(
            [item["reciprocal_rank"] for item in metrics_list if item["reciprocal_rank"] is not None]
        ),
        "ndcg": _mean([item["ndcg"] for item in metrics_list if item["ndcg"] is not None]),
    }


def _delta(left: Any, right: Any) -> float | None:
    if left is None or right is None:
        return None
    return float(right) - float(left)


def _aggregate_deltas(baseline: dict[str, Any], experiment: dict[str, Any]) -> dict[str, Any]:
    return {
        "recall_at_5": _delta(baseline["recall_at_5"]["rate"], experiment["recall_at_5"]["rate"]),
        "precision_at_k": _delta(
            baseline["precision_at_k"]["rate"], experiment["precision_at_k"]["rate"]
        ),
        "reciprocal_rank": _delta(
            baseline["reciprocal_rank"]["mean"], experiment["reciprocal_rank"]["mean"]
        ),
        "ndcg": _delta(baseline["ndcg"]["mean"], experiment["ndcg"]["mean"]),
    }


# --- 外发闸门 -----------------------------------------------------------


def _authorized_ids(outbound_allowed_chunk_ids: Any) -> frozenset[str]:
    if outbound_allowed_chunk_ids is None:
        return frozenset()
    if isinstance(outbound_allowed_chunk_ids, (str, bytes, Mapping)):
        raise ExperimentRequestError("外发白名单必须是片段标识序列，不能是单个字符串或映射。")
    try:
        items = list(outbound_allowed_chunk_ids)
    except TypeError as error:
        raise ExperimentRequestError("外发白名单必须是片段标识序列。") from error
    allowed: set[str] = set()
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise ExperimentRequestError("外发白名单里的片段标识必须是非空字符串。")
        chunk_id = item.strip()
        if chunk_id not in retrieval_evaluation.CHUNK_BY_ID:
            raise ExperimentRequestError(f"外发白名单引用了未知片段：{chunk_id}")
        allowed.add(chunk_id)
    return frozenset(allowed)


def _outbound_gate(candidate_ids: Sequence[str], allowed: frozenset[str]) -> str:
    """返回阻断原因码；空串表示可以外发。"""
    if not candidate_ids:
        return OUTBOUND_SCOPE_VIOLATION
    for chunk_id in candidate_ids:
        if chunk_id not in retrieval_evaluation.VISIBLE_CHUNK_IDS:
            return OUTBOUND_SCOPE_VIOLATION
        if chunk_id not in allowed:
            return OUTBOUND_SCOPE_VIOLATION
    return ""


def _outbound_documents(
    candidate_ids: Sequence[str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    documents: list[str] = []
    truncated: list[str] = []
    for chunk_id in candidate_ids:
        content = retrieval_evaluation.CHUNK_BY_ID[chunk_id].content
        if len(content) > MAX_DOCUMENT_CHARS:
            content = content[:MAX_DOCUMENT_CHARS]
            truncated.append(chunk_id)
        documents.append(content)
    return tuple(documents), tuple(truncated)


# --- 回包校验 -----------------------------------------------------------


def _result_items(response: Any) -> tuple[list[Any] | None, str, str]:
    if isinstance(response, Mapping):
        if set(response) - TOP_LEVEL_RESULT_KEYS or "results" not in response:
            return None, RERANK_RESULT_OUT_OF_SCOPE, "回包出现未声明的顶层字段"
        raw = response["results"]
    else:
        raw = response
    if not isinstance(raw, (list, tuple)):
        return None, RERANK_RESULT_INVALID, "回包不是结果序列"
    return list(raw), "", ""


def validated_order(response: Any, count: int) -> tuple[list[int] | None, str, str]:
    """把回包校验成「恰好覆盖本次发送的全部片段」的名次序列。

    返回 ``(顺序, 原因码, 说明)``；顺序为 None 时原因码必填。分数并列时保持原 RRF 顺序。
    """
    items, code, detail = _result_items(response)
    if items is None:
        return None, code, detail
    if not items:
        return None, RERANK_RESULT_INCOMPLETE, "回包没有任何结果"

    scores: dict[int, float] = {}
    for item in items:
        if not isinstance(item, Mapping):
            return None, RERANK_RESULT_INVALID, "结果条目不是映射"
        if set(item) - RESULT_KEYS:
            return None, RERANK_RESULT_OUT_OF_SCOPE, "结果条目出现未声明字段"
        if "index" not in item or "score" not in item:
            return None, RERANK_RESULT_INVALID, "结果条目缺少名次或分数"
        index = item["index"]
        score = item["score"]
        if isinstance(index, bool) or not isinstance(index, int):
            return None, RERANK_RESULT_INVALID, "名次不是整数"
        if index < 0 or index >= count:
            return None, RERANK_RESULT_OUT_OF_SCOPE, "名次越出本次发送的片段范围"
        if index in scores:
            return None, RERANK_RESULT_INVALID, "同一片段出现两次"
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            return None, RERANK_RESULT_INVALID, "分数不是数值"
        if not math.isfinite(float(score)):
            return None, RERANK_RESULT_INVALID, "分数不是有限值"
        scores[index] = float(score)

    if set(scores) != set(range(count)):
        return None, RERANK_RESULT_INCOMPLETE, "回包缺少部分已发送片段"

    order = sorted(range(count), key=lambda index: (-scores[index], index))
    return order, "", ""


# --- 单题 ---------------------------------------------------------------


def _baseline(question_id: str) -> dict[str, Any]:
    try:
        return retrieval_evaluation.run_question(question_id, BASELINE_STRATEGY_ID)
    except (
        retrieval_evaluation.EvaluationRequestError,
        retrieval_evaluation.EvaluationDatasetError,
    ) as error:
        raise ExperimentRequestError(str(error)) from error


def _empty_outbound() -> dict[str, Any]:
    return {
        "dispatched": False,
        "document_count": 0,
        "document_ids": [],
        "document_char_count": 0,
        "truncated_chunk_ids": [],
        "query_char_count": 0,
        "payload_digest": "",
    }


def _position_changes(
    baseline_ranking: Sequence[str], final_ranking: Sequence[str]
) -> list[dict[str, Any]]:
    baseline_rank = {chunk_id: index + 1 for index, chunk_id in enumerate(baseline_ranking)}
    changes: list[dict[str, Any]] = []
    for index, chunk_id in enumerate(final_ranking):
        before = baseline_rank.get(chunk_id)
        after = index + 1
        if before != after:
            changes.append(
                {"chunk_id": chunk_id, "baseline_rank": before, "final_rank": after}
            )
    return changes


def _experiment_question(
    question_id: str,
    *,
    allowed: frozenset[str],
    client: Any,
    timeout_seconds: float,
) -> dict[str, Any]:
    baseline = _baseline(question_id)
    baseline_ranking = [str(item) for item in baseline["ranking"]]
    baseline_visible = [str(item) for item in baseline["visible"]]
    answerable = bool(baseline["answerable"])
    degraded = bool(baseline["degraded"])
    counted = bool(baseline["counted"])
    relevant = {
        str(item["chunk_id"]): int(item["grade"]) for item in baseline["relevant"]
    }

    outbound = _empty_outbound()
    fallback_reason = ""
    fallback_detail = ""
    dispatched = False
    rerank_applied = False
    latency_ms: float | None = None
    final_ranking = list(baseline_ranking)

    gate_reason = ""
    if not service_enabled():
        gate_reason = SERVICE_DISABLED
    elif not outbound_authorized():
        gate_reason = OUTBOUND_NOT_AUTHORIZED
    elif not credential_configured():
        gate_reason = CREDENTIAL_NOT_CONFIGURED
    elif client is None:
        gate_reason = CLIENT_UNAVAILABLE
    else:
        gate_reason = _outbound_gate(baseline_ranking, allowed)

    if gate_reason:
        fallback_reason = gate_reason
        fallback_detail = FALLBACK_MESSAGES[gate_reason]
    else:
        documents, truncated = _outbound_documents(baseline_ranking)
        query = _clean(baseline["text"], MAX_QUERY_CHARS)
        request = RerankRequest(
            model_id=MODEL_ID,
            query=query,
            documents=documents,
            timeout_seconds=timeout_seconds,
        )
        outbound = {
            "dispatched": True,
            "document_count": len(documents),
            "document_ids": list(baseline_ranking),
            "document_char_count": sum(len(item) for item in documents),
            "truncated_chunk_ids": list(truncated),
            "query_char_count": len(query),
            "payload_digest": _payload_digest(request),
        }
        dispatched = True
        started = time.monotonic()
        try:
            response = client.rerank(request)
        except TimeoutError:
            fallback_reason = RERANK_TIMEOUT
            fallback_detail = FALLBACK_MESSAGES[RERANK_TIMEOUT]
        except Exception as error:  # 客户端故障一律回退，不透传上游细节
            fallback_reason = RERANK_UNAVAILABLE
            fallback_detail = f"{FALLBACK_MESSAGES[RERANK_UNAVAILABLE]}（{type(error).__name__}）"
        else:
            order, code, detail = validated_order(response, len(documents))
            if order is None:
                fallback_reason = code
                fallback_detail = f"{FALLBACK_MESSAGES[code]}（{detail}）"
            else:
                final_ranking = [baseline_ranking[index] for index in order]
                rerank_applied = True
        finally:
            latency_ms = round((time.monotonic() - started) * 1000.0, 3)

    if rerank_applied:
        final_selection = retrieval_evaluation.select_final_evidence(
            [{"chunk_id": chunk_id} for chunk_id in final_ranking]
        )
        final_visible = [str(item["chunk_id"]) for item in final_selection["items"]]
    else:
        final_visible = list(baseline_visible)

    entry: dict[str, Any] = {
        "question_id": question_id,
        "category": baseline["category"],
        "text": baseline["text"],
        "answerable": answerable,
        "human_check": baseline["human_check"],
        "counted": counted,
        "degraded": degraded,
        "degradation": baseline["degradation"],
        "baseline_strategy_id": BASELINE_STRATEGY_ID,
        "candidate_count": len(baseline_ranking),
        "baseline_ranking": list(baseline_ranking),
        "baseline_visible": list(baseline_visible),
        "dispatched": dispatched,
        "rerank_applied": rerank_applied,
        "fallback_reason": fallback_reason,
        "fallback_detail": fallback_detail,
        "counted_as_e5_success": bool(rerank_applied and answerable and not degraded),
        "final_ranking": list(final_ranking),
        "final_visible": list(final_visible),
        "order_changed": final_ranking != baseline_ranking,
        "top1_changed": bool(
            baseline_ranking and final_ranking and baseline_ranking[0] != final_ranking[0]
        ),
        "position_changes": _position_changes(baseline_ranking, final_ranking),
        "outbound": outbound,
        "latency_ms": latency_ms,
        "latency_source": "injected_client_wall_clock" if dispatched else "",
        "cost": dict(COST_UNKNOWN),
    }

    if answerable:
        baseline_metrics = retrieval_metrics(baseline_ranking, relevant)
        experiment_metrics = retrieval_metrics(final_ranking, relevant)
        entry["retrieval_applicable"] = True
        entry["baseline_metrics"] = baseline_metrics
        entry["experiment_metrics"] = experiment_metrics
        entry["metric_deltas"] = {
            "recall_at_5": _delta(
                baseline_metrics["recall_at_5"]["rate"],
                experiment_metrics["recall_at_5"]["rate"],
            ),
            "precision_at_k": _delta(
                baseline_metrics["precision_at_k"]["rate"],
                experiment_metrics["precision_at_k"]["rate"],
            ),
            "reciprocal_rank": _delta(
                baseline_metrics["reciprocal_rank"], experiment_metrics["reciprocal_rank"]
            ),
            "ndcg": _delta(baseline_metrics["ndcg"], experiment_metrics["ndcg"]),
        }
    else:
        entry["retrieval_applicable"] = False
        entry["baseline_metrics"] = None
        entry["experiment_metrics"] = None
        entry["metric_deltas"] = None

    return entry


# --- 报告 ---------------------------------------------------------------


def _untested_items() -> list[dict[str, str]]:
    return [
        {
            "item": "VikingDB 权限与凭据",
            "reason": "本模块只判断专用凭据是否存在，不读取取值；权限范围未核实。",
        },
        {
            "item": "重排服务费用",
            "reason": "本轮未授权真实调用；单价与用量未知，一律不填零。",
        },
        {
            "item": "候选模型 base-multilingual-rerank 可用性",
            "reason": "本轮只用服务替身验证；候选模型是否可用未核实。",
        },
        {
            "item": "真实重排质量",
            "reason": "替身表现不代表真实提升；真实重排对排名与引用的影响未测。",
        },
        {
            "item": "真实延迟分布",
            "reason": "本模块记录的耗时是注入客户端的墙钟时间，不代表真实服务延迟。",
        },
        {
            "item": "真实数据库与迁移",
            "reason": "本模块不建引擎、不落库、不迁移任何向量数据。",
        },
    ]


def guarantees() -> dict[str, Any]:
    """结构性保证：默认关闭、零外发实现、只发白名单片段、异常回退、不计成功、不称提升。"""
    return {
        "disabled_by_default": True,
        "outbound_not_authorized_by_default": True,
        "ships_no_client_implementation": True,
        "module_performs_no_external_call": True,
        "no_business_module_imported": True,
        "no_database_engine": True,
        "no_business_store_writes": True,
        "no_file_writes": True,
        "no_vector_data_migration": True,
        "ark_credentials_not_reused": True,
        "credential_value_never_read": True,
        "only_allowlisted_fragments_may_leave": True,
        "fragments_outside_filter_scope_never_sent": True,
        "no_internal_identifiers_in_outbound_payload": True,
        "annotations_never_enter_outbound_payload": True,
        "annotations_never_enter_ranking": True,
        "added_candidates_are_refused": True,
        "out_of_scope_results_are_refused": True,
        "invalid_ranking_falls_back_to_rrf": True,
        "timeout_falls_back_to_rrf": True,
        "fallback_reason_is_always_reported": True,
        "fallback_is_never_counted_as_e5_success": True,
        "baseline_unchanged_when_disabled": True,
        "stand_in_result_is_never_reported_as_improvement": True,
        "real_improvement_measured": False,
        "upstream_evaluation_module_unmodified": True,
        "may_change_price": False,
        "may_confirm_facts": False,
        "may_approve": False,
        "may_export": False,
        "may_download": False,
        "may_publish": False,
    }


def _question_ids(question_ids: Any) -> list[str]:
    if question_ids is None:
        return [item.question_id for item in retrieval_evaluation.QUESTIONS]
    if isinstance(question_ids, (str, bytes, Mapping)):
        raise ExperimentRequestError("题号必须是字符串序列，不能是单个字符串或映射。")
    try:
        items = list(question_ids)
    except TypeError as error:
        raise ExperimentRequestError("题号必须是字符串序列。") from error
    selected: list[str] = []
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise ExperimentRequestError("题号必须是非空字符串。")
        question_id = item.strip()
        if len(question_id) > MAX_ID_LENGTH:
            raise ExperimentRequestError("题号超长。")
        if question_id not in retrieval_evaluation.QUESTION_BY_ID:
            raise ExperimentRequestError(f"未知题号：{question_id}")
        if question_id in selected:
            raise ExperimentRequestError(f"题号重复：{question_id}")
        selected.append(question_id)
    if not selected:
        raise ExperimentRequestError("至少要选一道题。")
    return selected


def _timeout(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ExperimentRequestError("超时必须是数值。")
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0 or seconds > MAX_TIMEOUT_SECONDS:
        raise ExperimentRequestError("超时必须落在 (0, 30] 秒内。")
    return seconds


def run_experiment(
    *,
    question_ids: Sequence[str] | None = None,
    client: Any | None = None,
    outbound_allowed_chunk_ids: Sequence[str] | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    run_id: str | None = None,
) -> dict[str, Any]:
    """在 #42 的固定语料与固定混合候选集上跑 E5 重排对照。

    未启用、未授权、无凭据、无客户端或白名单不覆盖全部候选时，**不发送任何资料**，
    每题都回退 E4 融合顺序并写明原因，且不计 E5 成功。
    """
    selected = _question_ids(question_ids)
    allowed = _authorized_ids(outbound_allowed_chunk_ids)
    seconds = _timeout(timeout_seconds)
    active_client = _resolve_client(client)

    results = [
        _experiment_question(
            question_id,
            allowed=allowed,
            client=active_client,
            timeout_seconds=seconds,
        )
        for question_id in selected
    ]

    dispatched = [item for item in results if item["dispatched"]]
    applied = [item for item in results if item["rerank_applied"]]
    fallbacks = [item for item in results if not item["rerank_applied"]]
    comparable = [
        item
        for item in results
        if item["counted"] and item["answerable"] and not item["degraded"]
    ]
    comparable_applied = [item for item in comparable if item["rerank_applied"]]

    reason_counts: dict[str, int] = {}
    for item in fallbacks:
        reason = item["fallback_reason"]
        reason_counts[reason] = reason_counts.get(reason, 0) + 1

    baseline_block = _aggregate([item["baseline_metrics"] for item in comparable])
    experiment_block = _aggregate([item["experiment_metrics"] for item in comparable])
    applied_block = (
        _aggregate([item["experiment_metrics"] for item in comparable_applied])
        if comparable_applied
        else None
    )

    report: dict[str, Any] = {
        "experiment_version": EXPERIMENT_VERSION,
        "capability": CAPABILITY,
        "mode": MODE,
        "run_id": run_id or uuid.uuid4().hex[:12],
        "provider": {
            "name": PROVIDER,
            "model_id": MODEL_ID,
            "client_bound": active_client is not None,
            "client_kind": _client_kind(active_client) if active_client is not None else "",
        },
        "corpus": {
            "version": retrieval_evaluation.CORPUS_VERSION,
            "dataset_version": retrieval_evaluation.DATASET_VERSION,
            "visible_chunk_count": len(retrieval_evaluation.VISIBLE_CHUNK_IDS),
            "digest": corpus_digest(),
        },
        "experiment": {
            "baseline_strategy_id": BASELINE_STRATEGY_ID,
            "experiment_strategy_id": EXPERIMENT_STRATEGY_ID,
            "candidate_limit": FUSED_LIMIT,
            "final_min_evidence": FINAL_MIN_EVIDENCE,
            "final_max_evidence": FINAL_MAX_EVIDENCE,
            "timeout_seconds": seconds,
            "cutoffs": {
                "recall": RECALL_CUTOFF,
                "precision": PRECISION_CUTOFF,
                "ndcg": NDCG_CUTOFF,
            },
            "upstream_e5_status": retrieval_evaluation.STRATEGY_BY_ID[
                EXPERIMENT_STRATEGY_ID
            ].status,
            "upstream_untested": retrieval_evaluation.STRATEGY_BY_ID[
                EXPERIMENT_STRATEGY_ID
            ].status
            == retrieval_evaluation.STATUS_UNTESTED,
        },
        "readiness": readiness(active_client),
        "outbound": {
            "authorized": outbound_authorized(),
            "allowed_chunk_count": len(allowed),
            "allowed_chunk_ids": sorted(allowed),
            "dispatched_question_count": len(dispatched),
            "dispatched_document_count": sum(
                item["outbound"]["document_count"] for item in dispatched
            ),
            "payload_digests": [item["outbound"]["payload_digest"] for item in dispatched],
        },
        "results": results,
        "summary": {
            "question_count": len(results),
            "answerable_count": len([item for item in results if item["answerable"]]),
            "degraded_question_ids": sorted(
                item["question_id"] for item in results if item["degraded"]
            ),
            "comparable_question_ids": [item["question_id"] for item in comparable],
            "dispatched_count": len(dispatched),
            "rerank_applied_count": len(applied),
            "fallback_count": len(fallbacks),
            "fallback_reasons": dict(sorted(reason_counts.items())),
            "e5_success_count": len(
                [item for item in results if item["counted_as_e5_success"]]
            ),
            "order_changed_count": len([item for item in results if item["order_changed"]]),
            "top1_changed_count": len([item for item in results if item["top1_changed"]]),
            "baseline_metrics": baseline_block,
            "experiment_metrics": experiment_block,
            "rerank_applied_metrics": applied_block,
            "metric_deltas": _aggregate_deltas(baseline_block, experiment_block),
            "claims_real_improvement": False,
        },
        "evidence": {
            "client_kind": _client_kind(active_client) if active_client is not None else "",
            "client_injected": True,
            "module_ships_no_client": True,
            "module_performs_no_external_call": True,
            "real_service_called": "unknown" if dispatched else False,
            "real_improvement_measured": False,
            "counts_as_real_improvement": False,
            "improvement_claim": "not_measured",
            "note": (
                "本模块不实现任何客户端；重排结果来自调用方注入的客户端。"
                "本轮只以服务替身验证，替身表现不代表真实提升。"
            ),
        },
        "untested": _untested_items(),
        "guarantees": guarantees(),
    }
    return report


def comparable_view(report: dict[str, Any]) -> dict[str, Any]:
    """去掉运行标识与墙钟耗时后的可比较视图；同一输入两次运行必须逐字相等。"""
    view = json.loads(_canonical(report))
    view.pop("run_id", None)
    view.pop("readiness", None)
    for item in view.get("results", []):
        item.pop("latency_ms", None)
    return view
