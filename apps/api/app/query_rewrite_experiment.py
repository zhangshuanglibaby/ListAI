"""对照跨语言查询改写（任务 48）。

本模块是**默认关闭、零外发实现**的 E6 查询改写对照台：它在 #42 评测台**同一份固定知识快照、
同一套固定检索参数、同一批固定题目**上，把「原问题」与「改写后的问题」并排检索，给出
排名变化、检索指标差、关键条件是否丢失、失败原因与外发审计。

结构上钉死的七条边界：

1. **默认关闭，且默认不授权外发。** 服务开关、外发授权与专用凭据是三个互相独立的闸门，
   都必须显式打开；三个都打开、客户端已注入、且本次调用的题号级白名单覆盖全部题目，
   才会真正发起一次改写请求。任一条件不满足时**一个字的资料都不发送**，原问题照常检索。
2. **本模块不实现任何客户端。** 仓库不新增依赖，本模块也不含任何网络实现：没有端点地址、
   没有传输层代码、没有读取任何密钥明文。改写客户端由调用方注入；本轮只用**服务替身**
   验证，替身表现一律不写成真实提升。
3. **改写是「只追加」，原问题永远保留。** 送进检索的查询由本模块自己拼装：原问题原样在
   最前，后面才是扩展词。因此原问题、字段名、规则号与适用范围在**结构上**不会被丢弃；
   客户端声明的「原词」还要再过一遍机械核对，对不上就判偏离原意。
4. **改写不得扩大权限。** 具体商品售价类问题**一律不改写**，沿用原查询；扩展词里出现
   售价越界或范围扩张措辞一律拒绝；无法回答的题目**一律不改写**，因此不可能被改写成
   「有答案」。
5. **只发送允许外发的题目原文。** 外发载荷只有「题面 + 语言 + 目标语言 + 超时」，没有题号、
   没有片段标识、没有标注、没有任何业务资料；回包里出现任何未声明字段也一律拒绝。
   **不迁移任何向量数据**，本模块不建引擎、不落库、不写文件。
6. **异常一律回退原问题并标注原因，回退不计 E6 成功。** 超时、客户端不可用、回放缺失、
   非法回包、越界回包、关键条件丢失、范围扩张都退回原问题检索，写明原因码；只要发生
   回退，本题就不计入 E6 成功。
7. **不把替身表现当作真实提升。** 报告里真实提升恒为「未测」，代价与延迟一律标未知，
   不填零。

独立标注只用于**给排名打分**，不进入外发载荷，也不进入任何排名。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from . import retrieval, retrieval_evaluation

LOGGER = logging.getLogger("listai.query_rewrite_experiment")

CAPABILITY = "query_rewrite_experiment"
EXPERIMENT_VERSION = "query-rewrite-experiment-v1"
MODE = "replay"

# --- 服务商与候选模型（只是候选接入点，不代表已配置或已实测） -------------

PROVIDER = "llm_query_rewrite"
MODEL_ID = "unselected-rewrite-model"
TARGET_LANGUAGE = "en"

# --- 开关与授权（三个环境变量互相独立） ---------------------------------

ENABLED_ENV = "LISTAI_QUERY_REWRITE_EXPERIMENT_ENABLED"
OUTBOUND_ENV = "LISTAI_QUERY_REWRITE_OUTBOUND_AUTHORIZED"
CREDENTIAL_ENV = "LISTAI_QUERY_REWRITE_CREDENTIAL"
ENABLED_VALUES = frozenset({"1", "true", "yes", "on"})

# --- 与 #42 评测台 / #35 关键词检索对齐的自造常量（由契约测试逐项钉住） ---

BASELINE_STRATEGY_ID = "e4_hybrid"
EXPERIMENT_STRATEGY_ID = "e6_query_rewrite"
RECALL_CUTOFF = 5
PRECISION_CUTOFF = 5
NDCG_CUTOFF = 5
KEYWORD_LIMIT = 10
FINAL_MIN_EVIDENCE = 3
FINAL_MAX_EVIDENCE = 5

# --- 本模块自己的上限 ---------------------------------------------------

MAX_ID_LENGTH = 64
MAX_QUESTION_CHARS = 500
MAX_TERMS = 8
MAX_TERM_CHARS = 64
MAX_REWRITE_VERSION_CHARS = 64
DEFAULT_TIMEOUT_SECONDS = 5.0
MAX_TIMEOUT_SECONDS = 30.0

# --- 适用范围分类 -------------------------------------------------------

SCOPE_KNOWLEDGE = "knowledge_retrieval"
SCOPE_PRODUCT_PRICE = "product_price_query"

#: 具体某款商品的实际售价问句；这类问题一律不改写成知识检索。
PRODUCT_PRICE_PATTERN = re.compile(
    r"(这款|本款|此款|该款|该商品|这个商品|该\s*SKU)"
    r"[^。？?\n]{0,16}?"
    r"(售价|价格|标价|美元售价|多少钱|卖多少)"
)
PRODUCT_PRICE_FALLBACK_PATTERN = re.compile(
    r"(多少钱|how\s+much\s+(?:is|does)|what\s+is\s+the\s+price\s+of\s+(?:this|the))",
    re.IGNORECASE,
)

#: 扩展词里出现这些措辞即视为扩大适用范围，一律拒绝。
SCOPE_WIDENING_MARKERS = (
    "所有平台",
    "全部平台",
    "所有市场",
    "全部市场",
    "所有店铺",
    "全球",
    "all platforms",
    "all markets",
    "all stores",
    "worldwide",
    "every store",
)

#: 否定与禁止类条件；改写后必须仍然带否定极性，否则判偏离原意。
NEGATION_MARKERS_ZH = (
    "不含",
    "不得",
    "禁止",
    "不要",
    "不可",
    "不准",
    "无需",
    "不必",
    "并非",
    "不是",
    "不能",
    "无法",
    "之外",
    "除外",
)
NEGATION_MARKERS_EN = (
    "not",
    "without",
    "except",
    "excluding",
    "never",
    "no",
    "cannot",
    "prohibited",
    "forbidden",
    "must not",
)

#: 规则编号：全大写且带下划线。
RULE_NUMBER_PATTERN = re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b")
#: 英文短语（字段名 / 英文术语 / 平台名）；与上游关键词检索的短语口径一致。
ASCII_PHRASE_PATTERN = re.compile(
    r"[A-Za-z][A-Za-z0-9_\-]*(?:[ \t]+[A-Za-z][A-Za-z0-9_\-]*)*"
)
#: 内部标识一律不得出现在改写结果里。
INTERNAL_IDENTIFIER_PATTERN = re.compile(r"\b(?:Q|CHK|DOC|VER)-[A-Za-z0-9\-]+\b")

# --- 失败原因码（回退原因；全部只描述本模块这一侧） ---------------------

SERVICE_DISABLED = "SERVICE_DISABLED"
OUTBOUND_NOT_AUTHORIZED = "OUTBOUND_NOT_AUTHORIZED"
CREDENTIAL_NOT_CONFIGURED = "CREDENTIAL_NOT_CONFIGURED"
CLIENT_UNAVAILABLE = "CLIENT_UNAVAILABLE"
OUTBOUND_SCOPE_VIOLATION = "OUTBOUND_SCOPE_VIOLATION"
SCOPE_NOT_REWRITABLE = "SCOPE_NOT_REWRITABLE"
UNANSWERABLE_REWRITE_REFUSED = "UNANSWERABLE_REWRITE_REFUSED"
REWRITE_TIMEOUT = "REWRITE_TIMEOUT"
REWRITE_UNAVAILABLE = "REWRITE_UNAVAILABLE"
REWRITE_REPLAY_MISSING = "REWRITE_REPLAY_MISSING"
REWRITE_RESULT_OUT_OF_SCOPE = "REWRITE_RESULT_OUT_OF_SCOPE"
REWRITE_RESULT_INVALID = "REWRITE_RESULT_INVALID"
REWRITE_NO_EXPANSION = "REWRITE_NO_EXPANSION"
KEY_CONDITION_LOST = "KEY_CONDITION_LOST"
SCOPE_WIDENED = "SCOPE_WIDENED"
REWRITE_QUERY_TOO_LONG = "REWRITE_QUERY_TOO_LONG"

FALLBACK_MESSAGES: dict[str, str] = {
    SERVICE_DISABLED: "查询改写实验默认关闭；本次未发送任何资料，沿用原问题检索。",
    OUTBOUND_NOT_AUTHORIZED: "未取得外发授权；本次未发送任何资料，沿用原问题检索。",
    CREDENTIAL_NOT_CONFIGURED: "未配置改写服务专用凭据；本次未发送任何资料，沿用原问题检索。",
    CLIENT_UNAVAILABLE: "没有可用的改写客户端；本次未发送任何资料，沿用原问题检索。",
    OUTBOUND_SCOPE_VIOLATION: "题目不在本次外发白名单内；本次未发送任何资料，沿用原问题检索。",
    SCOPE_NOT_REWRITABLE: "这是具体商品售价问句；一律不改写，沿用原问题检索。",
    UNANSWERABLE_REWRITE_REFUSED: "这是无答案题；一律不改写，沿用原问题检索。",
    REWRITE_TIMEOUT: "改写服务超时；结果未知，已回退原问题检索。",
    REWRITE_UNAVAILABLE: "改写服务不可用；已回退原问题检索。",
    REWRITE_REPLAY_MISSING: "没有可用的改写回放；已回退原问题检索。",
    REWRITE_RESULT_OUT_OF_SCOPE: "改写回包越界、出现未声明字段或携带内部标识；已拒绝并回退原问题检索。",
    REWRITE_RESULT_INVALID: "改写回包不是合法结果；已拒绝并回退原问题检索。",
    REWRITE_NO_EXPANSION: "改写没有给出任何扩展词；不构成有效改写，已回退原问题检索。",
    KEY_CONDITION_LOST: "改写丢失了字段名、规则号或否定条件；判偏离原意，已回退原问题检索。",
    SCOPE_WIDENED: "改写扩大了适用范围或转成了售价问句；已拒绝并回退原问题检索。",
    REWRITE_QUERY_TOO_LONG: "改写后的查询超出检索长度上限；已拒绝并回退原问题检索。",
}

TOP_LEVEL_RESULT_KEYS = frozenset({"rewrite_version", "original_terms", "expanded_terms"})

COST_UNKNOWN: dict[str, Any] = {
    "known": False,
    "amount": None,
    "currency": None,
    "reason": "本轮未授权真实推理；改写服务的单价与用量未知，不填零。",
}


class ExperimentRequestError(ValueError):
    """调用方参数不合法；不产生任何外发。"""


class RewriteTimeout(TimeoutError):
    """改写客户端在约定时间内没有返回。"""


@dataclass(frozen=True)
class RewriteRequest:
    """一次外发载荷；刻意不含题号、片段标识、标注或任何业务资料。"""

    question: str
    source_language: str
    target_language: str
    timeout_seconds: float


class RewriteClient(Protocol):
    """注入的改写客户端契约；本模块不提供任何实现。"""

    def rewrite(self, request: RewriteRequest) -> Any:  # pragma: no cover - 协议声明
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
    """改写实验是否启用；默认关闭，必须显式打开。"""
    if enabled is not None:
        return bool(enabled)
    return os.environ.get(ENABLED_ENV, "").strip().lower() in ENABLED_VALUES


def outbound_authorized(authorized: bool | None = None) -> bool:
    """是否取得外发授权；默认不授权，必须显式打开。"""
    if authorized is not None:
        return bool(authorized)
    return os.environ.get(OUTBOUND_ENV, "").strip().lower() in ENABLED_VALUES


def credential_configured() -> bool:
    """改写服务专用凭据是否已配置；**只判断存在性，从不读取或回显取值**。"""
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
        "target_language": TARGET_LANGUAGE,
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


def _ascii_contains(haystack: str, needle: str) -> bool:
    """英文按词边界匹配；大小写不敏感。"""
    if not haystack or not needle:
        return False
    pattern = r"(?<![A-Za-z0-9_])" + re.escape(needle) + r"(?![A-Za-z0-9_])"
    return re.search(pattern, haystack, re.IGNORECASE) is not None


def has_negation(text: str) -> bool:
    """文本是否带否定 / 禁止极性；中英文各自按本模块的固定词表判定。"""
    if not isinstance(text, str) or not text:
        return False
    if any(marker in text for marker in NEGATION_MARKERS_ZH):
        return True
    return any(_ascii_contains(text, marker) for marker in NEGATION_MARKERS_EN)


def classify_scope(question: Any) -> str:
    """问题的适用范围分类；具体商品售价问句一律判 ``product_price_query``。"""
    text = question if isinstance(question, str) else ""
    if PRODUCT_PRICE_PATTERN.search(text) or PRODUCT_PRICE_FALLBACK_PATTERN.search(text):
        return SCOPE_PRODUCT_PRICE
    return SCOPE_KNOWLEDGE


def key_conditions(question: Any) -> dict[str, Any]:
    """从原问题里机械抽取必须保留的关键条件。

    ``field_names`` 是英文短语（字段名 / 英文术语 / 平台名），``rule_numbers`` 是全大写带
    下划线的规则号，``has_negation`` 是否定极性。三者都必须在改写后仍然可核对。
    """
    text = question if isinstance(question, str) else ""
    rule_numbers = sorted({item for item in RULE_NUMBER_PATTERN.findall(text)})
    rule_keys = {item.lower() for item in rule_numbers}
    field_names: list[str] = []
    seen: set[str] = set()
    for phrase in ASCII_PHRASE_PATTERN.findall(text):
        candidate = phrase.strip()
        if not candidate:
            continue
        key = candidate.lower()
        if key in seen or key in rule_keys:
            continue
        seen.add(key)
        field_names.append(candidate)
    return {
        "field_names": sorted(field_names),
        "rule_numbers": rule_numbers,
        "has_negation": has_negation(text),
    }


def missing_key_conditions(
    declared_original_terms: Sequence[str], conditions: dict[str, Any]
) -> list[str]:
    """在客户端声明的「原词」里核对关键条件；返回丢失项（空列表表示全部保留）。"""
    blob = " ".join(item for item in declared_original_terms if isinstance(item, str))
    missing: list[str] = []
    for name in conditions.get("field_names", []):
        if not _ascii_contains(blob, name):
            missing.append(f"field_name:{name}")
    for name in conditions.get("rule_numbers", []):
        if not _ascii_contains(blob, name):
            missing.append(f"rule_number:{name}")
    if conditions.get("has_negation") and not has_negation(blob):
        missing.append("negation")
    return sorted(missing)


def widens_scope(expanded_terms: Sequence[str]) -> bool:
    """扩展词是否把问题改成了售价问句或扩大了适用范围。"""
    blob = " ".join(item for item in expanded_terms if isinstance(item, str))
    if not blob:
        return False
    if classify_scope(blob) == SCOPE_PRODUCT_PRICE:
        return True
    lowered = blob.lower()
    return any(marker in blob or marker in lowered for marker in SCOPE_WIDENING_MARKERS)


def compose_query(question: str, expanded_terms: Sequence[str]) -> str:
    """检索用查询 = 原问题原样在前 + 扩展词在后；原问题永远不被丢弃。"""
    original = (question or "").strip()
    extra = " ".join(item.strip() for item in expanded_terms if isinstance(item, str) and item.strip())
    return f"{original} {extra}".strip() if extra else original


# --- 固定输入的三个指纹 -------------------------------------------------


def corpus_digest() -> str:
    """本次可见语料的摘要；同一份快照必然得到同一个值。"""
    items = [
        [chunk_id, retrieval_evaluation.CHUNK_BY_ID[chunk_id].content]
        for chunk_id in sorted(retrieval_evaluation.VISIBLE_CHUNK_IDS)
    ]
    return _digest(_canonical(items))


def retrieval_parameters_digest() -> str:
    """检索参数指纹；本次对照里检索参数固定不变。"""
    payload = {
        "keyword_limit": KEYWORD_LIMIT,
        "upstream_max_candidates": retrieval.MAX_CANDIDATES,
        "upstream_max_question_length": retrieval.MAX_QUESTION_LENGTH,
        "bilingual_glossary": [
            [list(zh), list(en)] for zh, en in retrieval.BILINGUAL_GLOSSARY
        ],
        "corpus_scope": "visible_chunk_ids",
    }
    return _digest(_canonical(payload))


def question_set_digest() -> str:
    """固定题集指纹；题面与题号一起参与，题集变了摘要必变。"""
    payload = [
        [item.question_id, item.text, item.category, item.language]
        for item in sorted(
            retrieval_evaluation.QUESTIONS, key=lambda item: item.question_id
        )
    ]
    return _digest(_canonical(payload))


def _payload_digest(request: RewriteRequest) -> str:
    return _digest(
        _canonical(
            {
                "question": request.question,
                "source_language": request.source_language,
                "target_language": request.target_language,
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


def _aggregate_deltas(control: dict[str, Any], treatment: dict[str, Any]) -> dict[str, Any]:
    return {
        "recall_at_5": _delta(control["recall_at_5"]["rate"], treatment["recall_at_5"]["rate"]),
        "precision_at_k": _delta(
            control["precision_at_k"]["rate"], treatment["precision_at_k"]["rate"]
        ),
        "reciprocal_rank": _delta(
            control["reciprocal_rank"]["mean"], treatment["reciprocal_rank"]["mean"]
        ),
        "ndcg": _delta(control["ndcg"]["mean"], treatment["ndcg"]["mean"]),
    }


# --- 外发闸门 -----------------------------------------------------------


def _authorized_ids(outbound_allowed_question_ids: Any) -> frozenset[str]:
    if outbound_allowed_question_ids is None:
        return frozenset()
    if isinstance(outbound_allowed_question_ids, (str, bytes, Mapping)):
        raise ExperimentRequestError("外发白名单必须是题号序列，不能是单个字符串或映射。")
    try:
        items = list(outbound_allowed_question_ids)
    except TypeError as error:
        raise ExperimentRequestError("外发白名单必须是题号序列。") from error
    allowed: set[str] = set()
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise ExperimentRequestError("外发白名单里的题号必须是非空字符串。")
        question_id = item.strip()
        if question_id not in retrieval_evaluation.QUESTION_BY_ID:
            raise ExperimentRequestError(f"外发白名单引用了未知题号：{question_id}")
        allowed.add(question_id)
    return frozenset(allowed)


def _outbound_gate(question_id: str, allowed: frozenset[str]) -> str:
    """返回阻断原因码；空串表示可以外发。"""
    if question_id not in retrieval_evaluation.QUESTION_BY_ID:
        return OUTBOUND_SCOPE_VIOLATION
    if question_id not in allowed:
        return OUTBOUND_SCOPE_VIOLATION
    return ""


# --- 回包校验 -----------------------------------------------------------


def _term_list(value: Any, label: str) -> tuple[list[str] | None, str, str]:
    if not isinstance(value, (list, tuple)):
        return None, REWRITE_RESULT_INVALID, f"{label} 不是字符串序列"
    terms: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            return None, REWRITE_RESULT_INVALID, f"{label} 含有非字符串条目"
        candidate = item.strip()
        if not candidate:
            return None, REWRITE_RESULT_INVALID, f"{label} 含有空条目"
        if len(candidate) > MAX_TERM_CHARS:
            return None, REWRITE_RESULT_INVALID, f"{label} 含有超长条目"
        if INTERNAL_IDENTIFIER_PATTERN.search(candidate):
            return None, REWRITE_RESULT_OUT_OF_SCOPE, f"{label} 携带内部标识"
        key = candidate.lower()
        if key in seen:
            continue
        seen.add(key)
        terms.append(candidate)
    if len(terms) > MAX_TERMS:
        return None, REWRITE_RESULT_INVALID, f"{label} 超过 {MAX_TERMS} 条上限"
    return terms, "", ""


def validated_rewrite(
    response: Any,
    *,
    question: str,
    conditions: dict[str, Any],
) -> tuple[dict[str, Any] | None, str, str]:
    """把回包校验成「原词保留、扩展词只追加」的改写结果。

    返回 ``(结果, 原因码, 说明)``；结果为 None 时原因码必填。
    """
    if response is None:
        return None, REWRITE_REPLAY_MISSING, "改写客户端没有给出任何回放"
    if not isinstance(response, Mapping):
        return None, REWRITE_RESULT_INVALID, "回包不是映射"
    if set(response) - TOP_LEVEL_RESULT_KEYS:
        return None, REWRITE_RESULT_OUT_OF_SCOPE, "回包出现未声明的顶层字段"
    for key in TOP_LEVEL_RESULT_KEYS:
        if key not in response:
            return None, REWRITE_RESULT_INVALID, f"回包缺少字段 {key}"

    version = response["rewrite_version"]
    if not isinstance(version, str) or not version.strip():
        return None, REWRITE_RESULT_INVALID, "改写版本不是非空字符串"
    version = version.strip()
    if len(version) > MAX_REWRITE_VERSION_CHARS:
        return None, REWRITE_RESULT_INVALID, "改写版本超长"

    original_terms, code, detail = _term_list(response["original_terms"], "原词")
    if original_terms is None:
        return None, code, detail
    expanded_terms, code, detail = _term_list(response["expanded_terms"], "扩展词")
    if expanded_terms is None:
        return None, code, detail
    if not expanded_terms:
        return None, REWRITE_NO_EXPANSION, "扩展词为空"

    missing = missing_key_conditions(original_terms, conditions)
    if missing:
        return None, KEY_CONDITION_LOST, "丢失关键条件：" + "、".join(missing)

    if widens_scope(expanded_terms):
        return None, SCOPE_WIDENED, "扩展词转成了售价问句或扩大了适用范围"

    query = compose_query(question, expanded_terms)
    if len(query) > retrieval.MAX_QUESTION_LENGTH:
        return None, REWRITE_QUERY_TOO_LONG, "改写后的查询超出检索长度上限"

    return (
        {
            "rewrite_version": version,
            "original_terms": original_terms,
            "expanded_terms": expanded_terms,
            "query": query,
        },
        "",
        "",
    )


# --- 检索（固定语料、固定参数，只有查询文本可变） -----------------------


def _corpus_rows() -> list[Any]:
    return [
        retrieval_evaluation.CHUNK_BY_ID[chunk_id]
        for chunk_id in sorted(retrieval_evaluation.VISIBLE_CHUNK_IDS)
    ]


def _keyword_arm(query: str) -> dict[str, Any]:
    """在同一份可见语料、同一套参数下按查询文本做一次关键词检索。"""
    plan = retrieval.plan_question(query)
    candidates, total = retrieval.rank_candidates(plan, _corpus_rows(), KEYWORD_LIMIT)
    ranking = [str(item["chunk_id"]) for item in candidates]
    selection = retrieval_evaluation.select_final_evidence(
        [{"chunk_id": chunk_id} for chunk_id in ranking]
    )
    visible = [str(item["chunk_id"]) for item in selection["items"]]
    return {
        "query": query,
        "ranking": ranking,
        "visible": visible,
        "candidate_count": len(ranking),
        "total_matched": int(total),
    }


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
        "question_char_count": 0,
        "payload_digest": "",
    }


def _empty_rewrite() -> dict[str, Any]:
    return {
        "rewrite_version": "",
        "original_terms": [],
        "expanded_terms": [],
        "query": "",
    }


def _position_changes(
    control_ranking: Sequence[str], treatment_ranking: Sequence[str]
) -> list[dict[str, Any]]:
    control_rank = {chunk_id: index + 1 for index, chunk_id in enumerate(control_ranking)}
    changes: list[dict[str, Any]] = []
    for index, chunk_id in enumerate(treatment_ranking):
        before = control_rank.get(chunk_id)
        after = index + 1
        if before != after:
            changes.append(
                {"chunk_id": chunk_id, "control_rank": before, "treatment_rank": after}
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
    question_text = str(baseline["text"])
    language = str(baseline.get("language", ""))
    answerable = bool(baseline["answerable"])
    degraded = bool(baseline["degraded"])
    counted = bool(baseline["counted"])
    relevant = {
        str(item["chunk_id"]): int(item["grade"]) for item in baseline["relevant"]
    }

    scope = classify_scope(question_text)
    conditions = key_conditions(question_text)

    outbound = _empty_outbound()
    rewrite = _empty_rewrite()
    fallback_reason = ""
    fallback_detail = ""
    dispatched = False
    rewrite_applied = False
    latency_ms: float | None = None

    gate_reason = ""
    if scope == SCOPE_PRODUCT_PRICE:
        gate_reason = SCOPE_NOT_REWRITABLE
    elif not answerable:
        gate_reason = UNANSWERABLE_REWRITE_REFUSED
    elif not service_enabled():
        gate_reason = SERVICE_DISABLED
    elif not outbound_authorized():
        gate_reason = OUTBOUND_NOT_AUTHORIZED
    elif not credential_configured():
        gate_reason = CREDENTIAL_NOT_CONFIGURED
    elif client is None:
        gate_reason = CLIENT_UNAVAILABLE
    else:
        gate_reason = _outbound_gate(question_id, allowed)

    if gate_reason:
        fallback_reason = gate_reason
        fallback_detail = FALLBACK_MESSAGES[gate_reason]
    else:
        request = RewriteRequest(
            question=_clean(question_text, MAX_QUESTION_CHARS),
            source_language=_clean(language, MAX_ID_LENGTH),
            target_language=TARGET_LANGUAGE,
            timeout_seconds=timeout_seconds,
        )
        outbound = {
            "dispatched": True,
            "question_char_count": len(request.question),
            "payload_digest": _payload_digest(request),
        }
        dispatched = True
        started = time.monotonic()
        try:
            response = client.rewrite(request)
        except TimeoutError:
            fallback_reason = REWRITE_TIMEOUT
            fallback_detail = FALLBACK_MESSAGES[REWRITE_TIMEOUT]
        except Exception as error:  # 客户端故障一律回退，不透传上游细节
            fallback_reason = REWRITE_UNAVAILABLE
            fallback_detail = f"{FALLBACK_MESSAGES[REWRITE_UNAVAILABLE]}（{type(error).__name__}）"
        else:
            outcome, code, detail = validated_rewrite(
                response, question=question_text, conditions=conditions
            )
            if outcome is None:
                fallback_reason = code
                fallback_detail = f"{FALLBACK_MESSAGES[code]}（{detail}）"
            else:
                rewrite = outcome
                rewrite_applied = True
        finally:
            latency_ms = round((time.monotonic() - started) * 1000.0, 3)

    control = _keyword_arm(question_text)
    treatment_query = rewrite["query"] if rewrite_applied else question_text
    treatment = _keyword_arm(treatment_query)

    entry: dict[str, Any] = {
        "question_id": question_id,
        "category": baseline["category"],
        "text": question_text,
        "language": language,
        "answerable": answerable,
        "human_check": baseline["human_check"],
        "counted": counted,
        "degraded": degraded,
        "degradation": baseline["degradation"],
        "baseline_strategy_id": BASELINE_STRATEGY_ID,
        "scope": {
            "classification": scope,
            "product_price_query": scope == SCOPE_PRODUCT_PRICE,
            "rewritable": scope == SCOPE_KNOWLEDGE and answerable,
        },
        "key_conditions": conditions,
        "dispatched": dispatched,
        "rewrite_applied": rewrite_applied,
        "fallback_reason": fallback_reason,
        "fallback_detail": fallback_detail,
        "counted_as_e6_success": bool(
            rewrite_applied and answerable and counted and not degraded
        ),
        "counted_as_e6_hit": bool(
            rewrite_applied and answerable and counted and not degraded
        ),
        "rewrite": rewrite,
        "outbound": outbound,
        "latency_ms": latency_ms,
        "latency_source": "injected_client_wall_clock" if dispatched else "",
        "cost": dict(COST_UNKNOWN),
        "control": control,
        "treatment": treatment,
        "e4_reference": {
            "ranking": [str(item) for item in baseline["ranking"]],
            "visible": [str(item) for item in baseline["visible"]],
        },
        "order_changed": treatment["ranking"] != control["ranking"],
        "top1_changed": bool(
            control["ranking"]
            and treatment["ranking"]
            and control["ranking"][0] != treatment["ranking"][0]
        ),
        "position_changes": _position_changes(control["ranking"], treatment["ranking"]),
    }

    if answerable:
        control_metrics = retrieval_metrics(control["ranking"], relevant)
        treatment_metrics = retrieval_metrics(treatment["ranking"], relevant)
        entry["retrieval_applicable"] = True
        entry["control_metrics"] = control_metrics
        entry["treatment_metrics"] = treatment_metrics
        entry["metric_deltas"] = {
            "recall_at_5": _delta(
                control_metrics["recall_at_5"]["rate"],
                treatment_metrics["recall_at_5"]["rate"],
            ),
            "precision_at_k": _delta(
                control_metrics["precision_at_k"]["rate"],
                treatment_metrics["precision_at_k"]["rate"],
            ),
            "reciprocal_rank": _delta(
                control_metrics["reciprocal_rank"], treatment_metrics["reciprocal_rank"]
            ),
            "ndcg": _delta(control_metrics["ndcg"], treatment_metrics["ndcg"]),
        }
    else:
        entry["retrieval_applicable"] = False
        entry["control_metrics"] = None
        entry["treatment_metrics"] = None
        entry["metric_deltas"] = None

    return entry


# --- 报告 ---------------------------------------------------------------


def _untested_items() -> list[dict[str, str]]:
    return [
        {
            "item": "改写服务权限与凭据",
            "reason": "本模块只判断专用凭据是否存在，不读取取值；权限范围未核实。",
        },
        {
            "item": "改写服务费用",
            "reason": "本轮未授权真实推理；单价与用量未知，一律不填零。",
        },
        {
            "item": "候选改写模型可用性",
            "reason": "本轮只用服务替身验证；候选模型是否可用未核实。",
        },
        {
            "item": "真实改写质量",
            "reason": "替身表现不代表真实提升；真实改写对召回与引用的影响未测。",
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
    """结构性保证：默认关闭、零外发实现、只追加改写、不扩权、回退不计成功、不称提升。"""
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
        "original_question_is_always_preserved": True,
        "rewrite_is_append_only": True,
        "field_names_and_rule_numbers_are_mechanically_verified": True,
        "negation_polarity_is_mechanically_verified": True,
        "scope_is_never_widened": True,
        "product_price_question_is_never_rewritten": True,
        "unanswerable_question_is_never_rewritten": True,
        "only_allowlisted_questions_may_leave": True,
        "no_internal_identifiers_in_outbound_payload": True,
        "annotations_never_enter_outbound_payload": True,
        "annotations_never_enter_ranking": True,
        "timeout_falls_back_to_original_query": True,
        "invalid_result_falls_back_to_original_query": True,
        "deviation_falls_back_to_original_query": True,
        "fallback_reason_is_always_reported": True,
        "fallback_is_never_counted_as_e6_success": True,
        "deviation_is_never_counted_as_e6_success": True,
        "degraded_samples_are_reported_separately": True,
        "degraded_samples_never_counted_as_e6_hits": True,
        "only_the_rewrite_variable_changes": True,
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
    outbound_allowed_question_ids: Sequence[str] | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    run_id: str | None = None,
) -> dict[str, Any]:
    """在 #42 的固定语料、固定检索参数与固定题集上跑 E6 查询改写对照。

    未启用、未授权、无凭据、无客户端、白名单不覆盖全部题目、题目属于售价问句或无答案题时，
    **不发送任何资料**，每题都回退原问题检索并写明原因，且不计 E6 成功。
    """
    selected = _question_ids(question_ids)
    allowed = _authorized_ids(outbound_allowed_question_ids)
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
    applied = [item for item in results if item["rewrite_applied"]]
    fallbacks = [item for item in results if not item["rewrite_applied"]]
    answerable_counted = [
        item for item in results if item["counted"] and item["answerable"]
    ]
    comparable = [
        item
        for item in results
        if item["counted"]
        and item["answerable"]
        and not item["degraded"]
        and item["rewrite_applied"]
    ]
    reference = [
        item
        for item in results
        if item["counted"] and item["answerable"] and not item["degraded"]
    ]
    upstream_degraded = [item for item in results if item["degraded"]]
    rewrite_degraded = [item for item in results if not item["rewrite_applied"]]

    reason_counts: dict[str, int] = {}
    for item in fallbacks:
        reason = item["fallback_reason"]
        reason_counts[reason] = reason_counts.get(reason, 0) + 1

    control_block = _aggregate([item["control_metrics"] for item in comparable])
    treatment_block = _aggregate([item["treatment_metrics"] for item in comparable])
    reference_block = _aggregate([item["control_metrics"] for item in reference])

    report: dict[str, Any] = {
        "experiment_version": EXPERIMENT_VERSION,
        "capability": CAPABILITY,
        "mode": MODE,
        "run_id": run_id or uuid.uuid4().hex[:12],
        "provider": {
            "name": PROVIDER,
            "model_id": MODEL_ID,
            "target_language": TARGET_LANGUAGE,
            "client_bound": active_client is not None,
            "client_kind": _client_kind(active_client) if active_client is not None else "",
        },
        "fixed_inputs": {
            "corpus": {
                "version": retrieval_evaluation.CORPUS_VERSION,
                "dataset_version": retrieval_evaluation.DATASET_VERSION,
                "visible_chunk_count": len(retrieval_evaluation.VISIBLE_CHUNK_IDS),
                "digest": corpus_digest(),
            },
            "retrieval_parameters": {
                "keyword_limit": KEYWORD_LIMIT,
                "max_question_length": retrieval.MAX_QUESTION_LENGTH,
                "bilingual_glossary_size": len(retrieval.BILINGUAL_GLOSSARY),
                "digest": retrieval_parameters_digest(),
            },
            "question_set": {
                "count": len(retrieval_evaluation.QUESTIONS),
                "digest": question_set_digest(),
                "selected_question_ids": list(selected),
            },
            "only_variable": "rewritten_query_terms",
        },
        "experiment": {
            "baseline_strategy_id": BASELINE_STRATEGY_ID,
            "experiment_strategy_id": EXPERIMENT_STRATEGY_ID,
            "target_language": TARGET_LANGUAGE,
            "final_min_evidence": FINAL_MIN_EVIDENCE,
            "final_max_evidence": FINAL_MAX_EVIDENCE,
            "timeout_seconds": seconds,
            "cutoffs": {
                "recall": RECALL_CUTOFF,
                "precision": PRECISION_CUTOFF,
                "ndcg": NDCG_CUTOFF,
            },
            "upstream_e6_status": retrieval_evaluation.STRATEGY_BY_ID[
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
            "allowed_question_count": len(allowed),
            "allowed_question_ids": sorted(allowed),
            "dispatched_question_count": len(dispatched),
            "payload_digests": [item["outbound"]["payload_digest"] for item in dispatched],
        },
        "results": results,
        "summary": {
            "question_count": len(results),
            "answerable_count": len([item for item in results if item["answerable"]]),
            "counted_count": len([item for item in results if item["counted"]]),
            "comparable_question_ids": [item["question_id"] for item in comparable],
            "dispatched_count": len(dispatched),
            "rewrite_applied_count": len(applied),
            "fallback_count": len(fallbacks),
            "fallback_reasons": dict(sorted(reason_counts.items())),
            "e6_success_count": len(
                [item for item in results if item["counted_as_e6_success"]]
            ),
            "order_changed_count": len([item for item in results if item["order_changed"]]),
            "top1_changed_count": len([item for item in results if item["top1_changed"]]),
            "degraded": {
                "excluded_from_measured_denominator": True,
                "counted_as_non_hit_in_e6_hits": True,
                "upstream_degraded_question_ids": sorted(
                    item["question_id"] for item in upstream_degraded
                ),
                "upstream_degraded_count": len(upstream_degraded),
                "rewrite_degraded_question_ids": sorted(
                    item["question_id"] for item in rewrite_degraded
                ),
                "rewrite_degraded_count": len(rewrite_degraded),
                "rewrite_degraded_reasons": dict(sorted(reason_counts.items())),
            },
            "measured": {
                "control": control_block,
                "treatment": treatment_block,
                "deltas": _aggregate_deltas(control_block, treatment_block),
            },
            "control_reference": reference_block,
            "e6_hits": _ratio(
                len([item for item in results if item["counted_as_e6_hit"]]),
                len(answerable_counted),
            ),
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
                "本模块不实现任何客户端；改写结果来自调用方注入的客户端。"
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
