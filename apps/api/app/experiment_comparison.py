"""#51 按样本比较两次实验（只读对比）。

本模块**只读**：它接受调用方提供的**两份**运行报告对象，按稳定样本身份逐条配对，
核对实验条件差异、追踪回归样本、并从回归行回到两侧的证据与 Trace。
它不执行任何实验、不确认事实、不批准刊登、不导出、不下载，也不写任何表。

六条结构性边界：

- **没有持久化的运行记录存储。** 仓库里不存在「历史运行库」，本模块也不新建一个：
  对比只接受调用方传入的两份报告对象，历史报告保持只读。
- **配对与输入顺序无关。** 样本按稳定身份（题号 / 用例号 / 场景号）对齐，
  两份结果的顺序不同也必须配出同一批行。
- **新增、缺失与失败单独成块。** 三类都不进主分母；降级样本同样单独汇总，
  同时在混合口径里一律计为未改善。
- **不可比就不给差值。** 模式不同、统计口径不同、条件未知、结果未测、样本降级、
  指标缺失或指标口径不同时，差值是空值并写明原因码，绝不显示成零。
- **回放与实测不合并成提升结论。** 一侧回放一侧实测、或任一侧未测时，
  结论一律标为受阻；本模块任何字段都不会给出「提升多少」。
- **多变量变化不可单独归因。** 两个及以上维度同时变化时归因被阻断，并列出是哪些维度。

报告由调用方即时汇总，不落库：没有表、没有迁移、没有幂等冻结。
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any, Callable, Sequence

from . import experiment_report, local_tracing

LOGGER = logging.getLogger("listai.experiment_comparison")

CAPABILITY = "experiment_comparison"
COMPARISON_VERSION = "experiment-comparison-v1"
MODE = "read_only"
LIVE_AUTHORIZED = False

# --- 样本状态 -----------------------------------------------------------

SAMPLE_MEASURED = "measured"
SAMPLE_UNTESTED = "untested"
SAMPLE_FAILED = "failed"
VALID_SAMPLE_STATUSES = frozenset({SAMPLE_MEASURED, SAMPLE_UNTESTED, SAMPLE_FAILED})
SAMPLE_STATUS_LABELS = {
    SAMPLE_MEASURED: "有结果",
    SAMPLE_UNTESTED: "未测",
    SAMPLE_FAILED: "失败",
}

# --- 条件维度 -----------------------------------------------------------

DIMENSION_DATA_GROUP = "data_group"
DIMENSION_MODEL = "model"
DIMENSION_TEMPLATES = "templates"
DIMENSION_KNOWLEDGE = "knowledge_snapshot"
DIMENSION_MODE = "mode"
DIMENSION_CALIBER = "caliber"

CONDITION_DIMENSIONS: tuple[str, ...] = (
    DIMENSION_DATA_GROUP,
    DIMENSION_MODEL,
    DIMENSION_TEMPLATES,
    DIMENSION_KNOWLEDGE,
    DIMENSION_MODE,
    DIMENSION_CALIBER,
)

CONDITION_LABELS = {
    DIMENSION_DATA_GROUP: "数据分组",
    DIMENSION_MODEL: "模型",
    DIMENSION_TEMPLATES: "模板",
    DIMENSION_KNOWLEDGE: "知识快照",
    DIMENSION_MODE: "模式",
    DIMENSION_CALIBER: "统计口径",
}

MODE_REPLAY = "replay"
MODE_LIVE = "live"
MODE_UNTESTED = "untested"
VALID_RUN_MODES = frozenset({MODE_REPLAY, MODE_LIVE, MODE_UNTESTED})
MODE_LABELS = {
    MODE_REPLAY: "回放",
    MODE_LIVE: "实测",
    MODE_UNTESTED: "未测",
}

# --- 不可比与受阻原因码 -------------------------------------------------

REASON_MODE_MIXED = "MODE_MIXED"
REASON_MODE_UNTESTED = "MODE_UNTESTED"
REASON_CALIBER_MISMATCH = "CALIBER_MISMATCH"
REASON_CONDITION_UNKNOWN = "CONDITION_UNKNOWN"
REASON_MULTI_VARIABLE_CHANGED = "MULTI_VARIABLE_CHANGED"
REASON_IDENTITY_KEY_MISMATCH = "IDENTITY_KEY_MISMATCH"
REASON_NO_PAIRED_SAMPLES = "NO_PAIRED_SAMPLES"
REASON_NO_COMPARABLE_METRIC = "NO_COMPARABLE_METRIC"
REASON_SAMPLE_SET_CHANGED = "SAMPLE_SET_CHANGED"
REASON_RESULT_UNTESTED = "RESULT_UNTESTED"
REASON_SAMPLE_FAILED = "SAMPLE_FAILED"
REASON_SAMPLE_DEGRADED = "SAMPLE_DEGRADED"
REASON_METRIC_ABSENT = "METRIC_ABSENT"
REASON_METRIC_CALIBER_MISMATCH = "METRIC_CALIBER_MISMATCH"
REASON_VALUE_MISSING = "VALUE_MISSING"
REASON_HARD_VIOLATION_PRESENT = "HARD_VIOLATION_PRESENT"

REASON_LABELS = {
    REASON_MODE_MIXED: "一侧回放一侧实测：回放与实测不能合并成提升结论。",
    REASON_MODE_UNTESTED: "至少一侧的模式是未测。",
    REASON_CALIBER_MISMATCH: "两侧统计口径不同：差值不可比。",
    REASON_CONDITION_UNKNOWN: "至少一个实验条件维度在某一侧缺失：无法声明条件一致。",
    REASON_MULTI_VARIABLE_CHANGED: "两个及以上维度同时变化：不可单独归因。",
    REASON_IDENTITY_KEY_MISMATCH: "两侧的样本身份键不同：无法按稳定身份配对。",
    REASON_NO_PAIRED_SAMPLES: "两侧没有可配对的样本。",
    REASON_NO_COMPARABLE_METRIC: "没有任何指标在两侧都可比。",
    REASON_SAMPLE_SET_CHANGED: "样本集合发生变化（新增、缺失或失败）：聚合结论受阻。",
    REASON_RESULT_UNTESTED: "样本在某一侧未测。",
    REASON_SAMPLE_FAILED: "样本在某一侧执行失败、没有产出结果。",
    REASON_SAMPLE_DEGRADED: "样本在某一侧降级：不进主分母。",
    REASON_METRIC_ABSENT: "该指标在某一侧不存在。",
    REASON_METRIC_CALIBER_MISMATCH: "该指标在两侧的口径不同。",
    REASON_VALUE_MISSING: "该指标在某一侧没有可用取值（例如零分母）。",
    REASON_HARD_VIOLATION_PRESENT: "至少一侧出现硬性违规：不给出提升结论。",
}

ATTRIBUTION_IDENTICAL = "CONDITIONS_IDENTICAL"
ATTRIBUTION_SINGLE = "SINGLE_VARIABLE_CHANGED"
ATTRIBUTION_MULTI = "MULTI_VARIABLE_CHANGED"
ATTRIBUTION_UNKNOWN = "CONDITION_UNKNOWN"

TRACE_PATH = "/api/v1/products/{product_id}/local-trace"

# --- 限制 ---------------------------------------------------------------

MAX_ID_LENGTH = 64
MAX_TEXT_LENGTH = 400
MAX_LIST_ITEMS = 400
MAX_SAMPLES = 5000
MAX_METRICS = 64

_VOLATILE_KEYS = frozenset({"comparison_id", "generated_at", "digest"})

UNTESTED_ITEMS: tuple[dict[str, str], ...] = (
    {
        "item": "持久化的运行记录存储",
        "reason": "仓库里没有运行记录库；本模块只接受调用方传入的两份报告对象，不新建写库面。",
    },
    {
        "item": "实时模型实验对比",
        "reason": "未授权调用付费模型；本模块不发起任何外部调用，也不执行任何实验。",
    },
    {
        "item": "真实统计显著性",
        "reason": "本模块只做逐样本配对与口径核对，不做显著性检验，也不给提升幅度。",
    },
    {
        "item": "真实数据库迁移与真事务",
        "reason": "本模块不落库；上游迁移只在内存替身上验证过。",
    },
    {
        "item": "前端浏览器端到端",
        "reason": "只过类型检查，没有浏览器端到端验证。",
    },
)


class ExperimentComparisonError(ValueError):
    """输入的运行记录不合法：调用方的问题，不是存储问题。"""


# --- 小工具 -------------------------------------------------------------


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _digest_of(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()[:16]


def _clean(value: Any, limit: int = MAX_TEXT_LENGTH) -> str:
    if value is None:
        return ""
    return str(value).strip()[:limit]


def _opt_clean(value: Any, limit: int = MAX_TEXT_LENGTH) -> str | None:
    text = _clean(value, limit)
    return text or None


def _string_list(value: Any, *, limit: int = MAX_LIST_ITEMS) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, bytes)):
        return [_clean(value, MAX_ID_LENGTH)]
    if isinstance(value, dict) or not isinstance(value, Iterable):
        raise ExperimentComparisonError("expected a list of identifiers")
    items: list[str] = []
    for item in value:
        text = _clean(item, MAX_ID_LENGTH)
        if text and text not in items:
            items.append(text)
        if len(items) >= limit:
            break
    return items


def _mapping(value: Any, *, label: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ExperimentComparisonError(f"{label} must be an object")
    return value


def _sequence(value: Any, *, label: str) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (str, bytes, dict)) or not isinstance(value, Iterable):
        raise ExperimentComparisonError(f"{label} must be a list")
    items = list(value)
    if len(items) > MAX_SAMPLES:
        raise ExperimentComparisonError(f"{label} holds too many entries")
    return items


def _metric_value(value: Any) -> float | None:
    """把指标取值归一成浮点数；分子分母块取比率，缺比率一律空值。"""
    if isinstance(value, dict):
        rate = value.get("rate")
        if isinstance(rate, bool) or not isinstance(rate, (int, float)):
            return None
        return float(rate)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _source_from(label: str, call: Callable[[], Any]) -> dict[str, Any]:
    """只读来源的降级：读不到就标不可用并写明原因，整份对比照常返回。"""
    try:
        raw = call()
    except Exception as exc:  # noqa: BLE001 - 只读对比，任何来源故障都只降级
        return {"name": label, "available": False, "reason": type(exc).__name__, "payload": None}
    body = getattr(raw, "body", None)
    status = getattr(raw, "status_code", None)
    if isinstance(body, dict):
        if isinstance(status, int) and not isinstance(status, bool) and status != 200:
            return {
                "name": label,
                "available": False,
                "reason": _clean(body.get("code"), MAX_ID_LENGTH) or f"status_{status}",
                "payload": None,
            }
        return {"name": label, "available": True, "reason": None, "payload": body}
    if isinstance(raw, dict):
        return {"name": label, "available": True, "reason": None, "payload": raw}
    return {"name": label, "available": False, "reason": "unexpected_payload", "payload": None}


# --- 目录 ---------------------------------------------------------------


def condition_catalogue() -> list[dict[str, Any]]:
    """对比核对的六个实验条件维度。"""
    return [
        {"dimension": name, "label": CONDITION_LABELS[name], "required": True}
        for name in CONDITION_DIMENSIONS
    ]


def hard_violation_catalogue() -> list[dict[str, Any]]:
    """七类硬性违规：编码与规则号直接取自实验报告模块的公开目录。"""
    return experiment_report.hard_violation_catalogue()


def guarantees() -> dict[str, Any]:
    """结构性保证：只读、无运行库、顺序无关、不可比不给差值、不合并提升结论。"""
    return {
        "read_only": True,
        "no_business_writes": True,
        "no_new_truth_paths": True,
        "no_external_calls": True,
        "no_model_calls": True,
        "no_file_writes": True,
        "no_persistence": True,
        "no_run_record_store": True,
        "no_experiment_execution": True,
        "history_reports_are_read_only": True,
        "pairing_is_order_independent": True,
        "pairing_uses_stable_sample_identity": True,
        "added_missing_failed_listed_apart": True,
        "degraded_listed_apart_and_counted_as_not_improved": True,
        "incompatible_metrics_never_produce_a_delta": True,
        "untested_results_never_shown_as_zero": True,
        "replay_and_live_never_merged_into_improvement": True,
        "multi_variable_change_blocks_attribution": True,
        "hard_violations_are_labelled": True,
        "drilldown_reads_are_read_only": True,
        "unknown_violation_codes_are_listed_not_dropped": True,
        "real_improvement_measured": False,
        "may_change_price": False,
        "may_confirm_facts": False,
        "may_approve": False,
        "may_export": False,
        "may_download": False,
        "may_publish": False,
    }


# --- 归一化 -------------------------------------------------------------


def _sample_record(raw: Any) -> dict[str, Any]:
    entry = _mapping(raw, label="sample")
    sample_id = _clean(entry.get("sample_id"), MAX_ID_LENGTH)
    if not sample_id:
        raise ExperimentComparisonError("sample needs a sample_id")

    status = _clean(entry.get("status"), MAX_ID_LENGTH) or SAMPLE_MEASURED
    if status not in VALID_SAMPLE_STATUSES:
        raise ExperimentComparisonError(f"unknown sample status: {status}")

    metrics_raw = _mapping(entry.get("metrics"), label="metrics")
    metrics: dict[str, float | None] = {}
    for name, value in metrics_raw.items():
        key = _clean(name, MAX_ID_LENGTH)
        if not key:
            continue
        metrics[key] = _metric_value(value)
        if len(metrics) >= MAX_METRICS:
            break

    calibers_raw = _mapping(entry.get("metric_calibers"), label="metric_calibers")
    metric_calibers: dict[str, str | None] = {}
    for name, value in calibers_raw.items():
        key = _clean(name, MAX_ID_LENGTH)
        if not key:
            continue
        metric_calibers[key] = _opt_clean(value, MAX_ID_LENGTH)

    return {
        "sample_id": sample_id,
        "label": _opt_clean(entry.get("label")),
        "status": status,
        "status_label": SAMPLE_STATUS_LABELS[status],
        "outcome": _opt_clean(entry.get("outcome"), MAX_ID_LENGTH),
        "degraded": bool(entry.get("degraded")),
        "degradation": _opt_clean(entry.get("degradation"), MAX_ID_LENGTH),
        "failure_reason": _opt_clean(entry.get("failure_reason")),
        "metrics": metrics,
        "metric_calibers": metric_calibers,
        "violations": _string_list(entry.get("violations")),
        "evidence_refs": _string_list(entry.get("evidence_refs")),
        "trace_refs": _string_list(entry.get("trace_refs")),
    }


def _run_mode(value: Any) -> str | None:
    mode = _opt_clean(value, MAX_ID_LENGTH)
    if mode is None:
        return None
    if mode not in VALID_RUN_MODES:
        raise ExperimentComparisonError(f"unknown run mode: {mode}")
    return mode


def normalize_run(raw: Any, *, label: str | None = None, run_id: str | None = None) -> dict[str, Any]:
    """把调用方传入的一份运行信封归一成对比用的运行对象。

    信封形状::

        {
          "run_id": "...", "label": "...", "source": "...",
          "identity_key": "question_id",
          "scope_id": "...", "product_id": "...",
          "conditions": {"data_group": {...}, "model": {...}, "templates": {...},
                         "knowledge_snapshot": {...}, "mode": "replay", "caliber": {...}},
          "samples": [{"sample_id": "...", "status": "measured", "degraded": false,
                       "metrics": {...}, "metric_calibers": {...},
                       "violations": [...], "evidence_refs": [...], "trace_refs": [...]}]
        }

    ``conditions`` 里缺失的维度一律保留为未知，不补默认值。
    """
    envelope = _mapping(raw, label="run")
    conditions_raw = _mapping(envelope.get("conditions"), label="conditions")
    conditions: dict[str, Any] = {}
    for name in CONDITION_DIMENSIONS:
        if name == DIMENSION_MODE:
            conditions[name] = _run_mode(conditions_raw.get(name))
        else:
            conditions[name] = conditions_raw.get(name)

    supplied = _sequence(envelope.get("samples"), label="samples")
    by_id: dict[str, dict[str, Any]] = {}
    duplicated: list[str] = []
    for item in supplied:
        record = _sample_record(item)
        sample_id = record["sample_id"]
        if sample_id in by_id:
            if sample_id not in duplicated:
                duplicated.append(sample_id)
            continue
        by_id[sample_id] = record

    return {
        "run_id": _opt_clean(run_id, MAX_ID_LENGTH)
        or _opt_clean(envelope.get("run_id"), MAX_ID_LENGTH),
        "label": _opt_clean(label) or _opt_clean(envelope.get("label")),
        "source": _opt_clean(envelope.get("source"), MAX_ID_LENGTH),
        "identity_key": _opt_clean(envelope.get("identity_key"), MAX_ID_LENGTH),
        "scope_id": _opt_clean(envelope.get("scope_id"), MAX_ID_LENGTH),
        "product_id": _opt_clean(envelope.get("product_id"), MAX_ID_LENGTH),
        "conditions": conditions,
        "samples": by_id,
        "supplied_sample_count": len(supplied),
        "duplicated_sample_ids": sorted(duplicated),
    }


# --- 上游报告适配（只读键，不改上游） -----------------------------------


def _arm_metrics(raw: Any) -> dict[str, Any]:
    """把一臂的指标块原样搬过来；比率取 rate，纯数值直接用。"""
    block = _mapping(raw, label="arm metrics")
    return {key: block[key] for key in block if isinstance(key, str)}


def run_from_retrieval_report(
    report: Any,
    *,
    strategy_id: str | None = None,
    label: str | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """从检索评测台的报告形状读出一份运行信封；只读公开键。"""
    payload = _mapping(report, label="retrieval report")
    experiment = _mapping(payload.get("experiment"), label="experiment")
    dataset = _mapping(payload.get("dataset"), label="dataset")
    corpus = _mapping(payload.get("corpus"), label="corpus")
    model = _mapping(experiment.get("model"), label="model")
    execution = _mapping(payload.get("execution"), label="execution")
    replay = _mapping(execution.get("replay"), label="replay")

    samples: list[dict[str, Any]] = []
    for item in _sequence(payload.get("results"), label="results"):
        entry = _mapping(item, label="result")
        item_strategy = _clean(entry.get("strategy_id"), MAX_ID_LENGTH)
        if strategy_id is not None and item_strategy != strategy_id:
            continue
        question_id = _clean(entry.get("question_id"), MAX_ID_LENGTH)
        if not question_id:
            continue
        sample_id = question_id if strategy_id is not None else f"{item_strategy}/{question_id}"
        counted = bool(entry.get("counted"))
        samples.append(
            {
                "sample_id": sample_id,
                "label": _opt_clean(entry.get("text")),
                "status": SAMPLE_MEASURED if counted else SAMPLE_UNTESTED,
                "outcome": _opt_clean(entry.get("verdict"), MAX_ID_LENGTH),
                "degraded": bool(entry.get("degraded")),
                "degradation": _opt_clean(entry.get("degradation"), MAX_ID_LENGTH),
                "metrics": _arm_metrics(
                    {
                        name: entry.get(name)
                        for name in (
                            "recall_at_5",
                            "precision_at_k",
                            "reciprocal_rank",
                            "ndcg",
                        )
                        if name in entry
                    }
                ),
                "violations": [],
                "evidence_refs": _string_list(entry.get("visible")),
                "trace_refs": [],
            }
        )

    return normalize_run(
        {
            "run_id": run_id or payload.get("run_id"),
            "label": label or _opt_clean(payload.get("capability"), MAX_ID_LENGTH),
            "source": "retrieval_evaluation",
            "identity_key": "question_id" if strategy_id is not None else "strategy_id/question_id",
            "conditions": {
                DIMENSION_DATA_GROUP: {
                    "dataset_version": dataset.get("version"),
                    "dataset_digest": dataset.get("digest"),
                    "question_count": dataset.get("question_count"),
                    "strategy_id": strategy_id,
                    "filters": experiment.get("filters"),
                },
                DIMENSION_MODEL: model or None,
                DIMENSION_TEMPLATES: {
                    "applicable": False,
                    "reason": "检索评测台不使用提示模板。",
                },
                DIMENSION_KNOWLEDGE: {
                    "corpus_version": corpus.get("version"),
                    "corpus_digest": corpus.get("digest"),
                    "visible_chunk_count": corpus.get("visible_chunk_count"),
                },
                DIMENSION_MODE: _clean(payload.get("mode"), MAX_ID_LENGTH) or None,
                DIMENSION_CALIBER: {
                    "cutoffs": experiment.get("cutoffs"),
                    "denominator": "human_verified_only",
                    "degraded_handling": "excluded_from_main_denominator",
                    "aggregation": "mean_over_applicable_samples",
                    "replay_status": replay.get("status"),
                },
            },
            "samples": samples,
        },
        label=label,
        run_id=run_id,
    )


def run_from_arm_report(
    report: Any,
    *,
    arm: str = "experiment",
    label: str | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """从可选外部服务对照报告（重排 / 查询改写）读出一臂的运行信封。"""
    payload = _mapping(report, label="arm report")
    if arm not in ("baseline", "experiment"):
        raise ExperimentComparisonError(f"unknown arm: {arm}")
    experiment = _mapping(payload.get("experiment"), label="experiment")
    corpus = _mapping(payload.get("corpus"), label="corpus")
    provider = _mapping(payload.get("provider"), label="provider")
    metrics_key = f"{arm}_metrics"

    samples: list[dict[str, Any]] = []
    for item in _sequence(payload.get("results"), label="results"):
        entry = _mapping(item, label="result")
        question_id = _clean(entry.get("question_id"), MAX_ID_LENGTH)
        if not question_id:
            continue
        applicable = bool(entry.get("retrieval_applicable"))
        samples.append(
            {
                "sample_id": question_id,
                "label": _opt_clean(entry.get("text")),
                "status": SAMPLE_MEASURED if applicable else SAMPLE_UNTESTED,
                "outcome": None,
                "degraded": bool(entry.get("degraded")),
                "degradation": _opt_clean(entry.get("degradation"), MAX_ID_LENGTH),
                "metrics": _arm_metrics(entry.get(metrics_key)),
                "violations": [],
                "evidence_refs": _string_list(entry.get("final_visible")),
                "trace_refs": [],
            }
        )

    return normalize_run(
        {
            "run_id": run_id or payload.get("run_id"),
            "label": label or f"{_clean(payload.get('capability'), MAX_ID_LENGTH)}:{arm}",
            "source": _clean(payload.get("capability"), MAX_ID_LENGTH) or "arm_report",
            "identity_key": "question_id",
            "conditions": {
                DIMENSION_DATA_GROUP: {
                    "dataset_version": corpus.get("dataset_version"),
                    "strategy_id": experiment.get(f"{arm}_strategy_id"),
                },
                DIMENSION_MODEL: {
                    "provider": provider.get("name"),
                    "model_id": provider.get("model_id"),
                    "client_bound": provider.get("client_bound"),
                },
                DIMENSION_TEMPLATES: {
                    "applicable": False,
                    "reason": "对照实验不使用提示模板。",
                },
                DIMENSION_KNOWLEDGE: {
                    "corpus_version": corpus.get("version"),
                    "corpus_digest": corpus.get("digest"),
                    "visible_chunk_count": corpus.get("visible_chunk_count"),
                },
                DIMENSION_MODE: _clean(payload.get("mode"), MAX_ID_LENGTH) or None,
                DIMENSION_CALIBER: {
                    "cutoffs": experiment.get("cutoffs"),
                    "denominator": "answerable_and_not_degraded",
                    "degraded_handling": "excluded_from_main_denominator",
                    "aggregation": "mean_over_applicable_samples",
                    "arm": arm,
                },
            },
            "samples": samples,
        },
        label=label,
        run_id=run_id,
    )


def run_from_experiment_report(
    report: Any,
    *,
    label: str | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """从实验报告的形状读出一份运行信封；样本身份是验收用例与故障演练编号。"""
    payload = _mapping(report, label="experiment report")
    acceptance = _mapping(payload.get("acceptance"), label="acceptance")
    provenance = _mapping(payload.get("provenance"), label="provenance")
    execution = _mapping(payload.get("execution"), label="execution")
    replay = _mapping(execution.get("replay"), label="replay")

    samples: list[dict[str, Any]] = []
    for item in _sequence(acceptance.get("items"), label="acceptance items"):
        entry = _mapping(item, label="acceptance item")
        check_id = _clean(entry.get("check_id"), MAX_ID_LENGTH)
        if not check_id:
            continue
        executed = bool(entry.get("executed"))
        samples.append(
            {
                "sample_id": check_id,
                "label": _opt_clean(entry.get("title")),
                "status": SAMPLE_MEASURED if executed else SAMPLE_UNTESTED,
                "outcome": _opt_clean(entry.get("status"), MAX_ID_LENGTH),
                "degraded": False,
                "metrics": {},
                "violations": _string_list(entry.get("violations")),
                "evidence_refs": _string_list(entry.get("evidence_refs")),
                "trace_refs": [],
            }
        )

    return normalize_run(
        {
            "run_id": run_id or payload.get("run_id"),
            "label": label or _opt_clean(payload.get("capability"), MAX_ID_LENGTH),
            "source": "experiment_report",
            "identity_key": "check_id",
            "scope_id": payload.get("scope_id"),
            "product_id": payload.get("product_id"),
            "conditions": {
                DIMENSION_DATA_GROUP: provenance.get("data"),
                DIMENSION_MODEL: provenance.get("model"),
                DIMENSION_TEMPLATES: provenance.get("templates"),
                DIMENSION_KNOWLEDGE: provenance.get("knowledge"),
                DIMENSION_MODE: _clean(payload.get("mode"), MAX_ID_LENGTH) or None,
                DIMENSION_CALIBER: {
                    "parameters": provenance.get("parameters"),
                    "repetitions": provenance.get("repetitions"),
                    "replay_status": replay.get("status"),
                },
            },
            "samples": samples,
        },
        label=label,
        run_id=run_id,
    )


# --- 条件对比 -----------------------------------------------------------


def _condition_view(name: str, left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    left_value = left.get(name)
    right_value = right.get(name)
    known = left_value is not None and right_value is not None
    changed = None if not known else _canonical_json(left_value) != _canonical_json(right_value)
    return {
        "dimension": name,
        "label": CONDITION_LABELS[name],
        "left": left_value,
        "right": right_value,
        "known": known,
        "changed": changed,
    }


def _compare_conditions(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    views = [_condition_view(name, left, right) for name in CONDITION_DIMENSIONS]
    changed = [item["dimension"] for item in views if item["changed"] is True]
    unknown = [item["dimension"] for item in views if not item["known"]]

    if unknown:
        reason = ATTRIBUTION_UNKNOWN
    elif len(changed) >= 2:
        reason = ATTRIBUTION_MULTI
    elif len(changed) == 1:
        reason = ATTRIBUTION_SINGLE
    else:
        reason = ATTRIBUTION_IDENTICAL

    blocked = reason in (ATTRIBUTION_UNKNOWN, ATTRIBUTION_MULTI)
    return {
        "dimensions": views,
        "changed_dimensions": changed,
        "changed_count": len(changed),
        "unknown_dimensions": unknown,
        "attribution": {
            "blocked": blocked,
            "reason": reason,
            "single_variable_dimension": changed[0] if len(changed) == 1 and not unknown else None,
            "note": (
                "两个及以上维度同时变化时不可单独归因；任一维度未知时也不能声明条件一致。"
            ),
        },
        "mode": {
            "left": left.get(DIMENSION_MODE),
            "right": right.get(DIMENSION_MODE),
            "left_label": MODE_LABELS.get(left.get(DIMENSION_MODE) or "", "未知"),
            "right_label": MODE_LABELS.get(right.get(DIMENSION_MODE) or "", "未知"),
            "mixed": bool(
                left.get(DIMENSION_MODE)
                and right.get(DIMENSION_MODE)
                and left.get(DIMENSION_MODE) != right.get(DIMENSION_MODE)
            ),
        },
        "note": "条件只来自两侧报告里显式给出的键；缺失项保留为未知，不补默认值。",
    }


# --- 违规 ---------------------------------------------------------------


def _violation_rows(run: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    catalogue = {item["code"]: item for item in experiment_report.hard_violation_catalogue()}
    found: list[dict[str, Any]] = []
    unknown: list[str] = []
    for sample_id in sorted(run["samples"]):
        sample = run["samples"][sample_id]
        for code in sorted(sample["violations"]):
            definition = catalogue.get(code)
            if definition is None:
                if code not in unknown:
                    unknown.append(code)
                found.append(
                    {
                        "code": code,
                        "label": "无法识别的违规编码",
                        "rule": None,
                        "summary": None,
                        "sample_id": sample_id,
                        "hard": False,
                        "known": False,
                    }
                )
                continue
            found.append(
                {
                    "code": code,
                    "label": definition["label"],
                    "rule": definition["rule"],
                    "summary": definition["summary"],
                    "sample_id": sample_id,
                    "hard": True,
                    "known": True,
                }
            )
    return found[:MAX_LIST_ITEMS], sorted(unknown)


# --- Trace 与证据 -------------------------------------------------------


def _trace_pointer(
    run: dict[str, Any],
    reader: Callable[..., Any] | None,
    cache: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """按范围与商品读一次本地 Trace；只读，读不到只标不可用。"""
    scope_id = run["scope_id"]
    product_id = run["product_id"]
    if not scope_id or not product_id:
        return {
            "name": "local_tracing.trace_product",
            "available": False,
            "reason": "未提供范围与商品标识",
            "product_id": product_id,
            "span_count": None,
            "trace_ids": [],
            "path": TRACE_PATH,
            "read_only": True,
        }
    key = f"{scope_id}|{product_id}"
    if key in cache:
        return dict(cache[key])
    active = reader or local_tracing.trace_product
    source = _source_from(
        "local_tracing.trace_product",
        lambda: active(scope_id=scope_id, product_id=product_id),
    )
    pointer: dict[str, Any] = {
        "name": source["name"],
        "available": bool(source["available"]),
        "reason": source["reason"],
        "product_id": product_id,
        "span_count": None,
        "trace_ids": [],
        "path": TRACE_PATH,
        "read_only": True,
    }
    payload = source["payload"]
    if source["available"] and isinstance(payload, dict) and "spans" in payload:
        spans = payload.get("spans") or []
        pointer["span_count"] = len(spans)
        pointer["trace_ids"] = sorted(
            {str(item.get("trace_id")) for item in spans if item.get("trace_id")}
        )
    cache[key] = dict(pointer)
    return pointer


def _evidence_pointer(sample: dict[str, Any]) -> dict[str, Any]:
    refs = list(sample["evidence_refs"])
    return {
        "available": bool(refs),
        "refs": refs,
        "count": len(refs),
        "reason": None if refs else "该样本没有登记证据引用",
        "read_only": True,
    }


# --- 配对 ---------------------------------------------------------------


def _pair_samples(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    left_ids = set(left["samples"])
    right_ids = set(right["samples"])
    identity_ok = bool(left["identity_key"]) and left["identity_key"] == right["identity_key"]

    if not identity_ok:
        return {
            "identity_key": {"left": left["identity_key"], "right": right["identity_key"]},
            "identity_matches": False,
            "paired_sample_ids": [],
            "added": _side_block(right, sorted(right_ids)),
            "missing": _side_block(left, sorted(left_ids)),
            "failed": {"sample_ids": [], "left": [], "right": [], "count": 0},
            "degraded": {"sample_ids": [], "left": [], "right": [], "count": 0},
            "untested_sample_ids": [],
            "duplicated_sample_ids": {
                "left": list(left["duplicated_sample_ids"]),
                "right": list(right["duplicated_sample_ids"]),
            },
            "counts": {
                "paired": 0,
                "added": len(right_ids),
                "missing": len(left_ids),
                "failed": 0,
                "degraded": 0,
                "untested": 0,
            },
            "note": "两侧样本身份键不同：无法按稳定身份配对，全部样本分别落入新增与缺失。",
        }

    paired: list[str] = []
    added: list[str] = []
    missing: list[str] = []
    failed: list[str] = []
    degraded: list[str] = []
    untested: list[str] = []

    for sample_id in sorted(left_ids | right_ids):
        in_left = sample_id in left_ids
        in_right = sample_id in right_ids
        left_sample = left["samples"].get(sample_id)
        right_sample = right["samples"].get(sample_id)
        if not in_left:
            added.append(sample_id)
            continue
        if not in_right:
            missing.append(sample_id)
            continue
        statuses = {left_sample["status"], right_sample["status"]}
        if SAMPLE_FAILED in statuses:
            failed.append(sample_id)
            continue
        paired.append(sample_id)
        if SAMPLE_UNTESTED in statuses:
            untested.append(sample_id)
        if left_sample["degraded"] or right_sample["degraded"]:
            degraded.append(sample_id)

    return {
        "identity_key": {"left": left["identity_key"], "right": right["identity_key"]},
        "identity_matches": True,
        "paired_sample_ids": paired,
        "added": _side_block(right, added),
        "missing": _side_block(left, missing),
        "failed": {
            "sample_ids": failed,
            "left": [item for item in failed if left["samples"][item]["status"] == SAMPLE_FAILED],
            "right": [item for item in failed if right["samples"][item]["status"] == SAMPLE_FAILED],
            "count": len(failed),
            "note": "失败样本没有产出结果，单独成块，不进主分母。",
        },
        "degraded": {
            "sample_ids": degraded,
            "left": [item for item in degraded if left["samples"][item]["degraded"]],
            "right": [item for item in degraded if right["samples"][item]["degraded"]],
            "count": len(degraded),
            "note": "降级样本不进主分母，但在混合口径里一律计为未改善。",
        },
        "untested_sample_ids": untested,
        "duplicated_sample_ids": {
            "left": list(left["duplicated_sample_ids"]),
            "right": list(right["duplicated_sample_ids"]),
        },
        "counts": {
            "paired": len(paired),
            "added": len(added),
            "missing": len(missing),
            "failed": len(failed),
            "degraded": len(degraded),
            "untested": len(untested),
        },
        "note": "配对按稳定样本身份进行，与输入顺序无关；新增、缺失与失败各自单独成块。",
    }


def _side_block(run: dict[str, Any], sample_ids: Sequence[str]) -> dict[str, Any]:
    return {
        "sample_ids": list(sample_ids),
        "count": len(sample_ids),
        "items": [
            {
                "sample_id": sample_id,
                "label": run["samples"][sample_id]["label"],
                "status": run["samples"][sample_id]["status"],
                "status_label": run["samples"][sample_id]["status_label"],
                "degraded": run["samples"][sample_id]["degraded"],
            }
            for sample_id in sample_ids
        ],
    }


# --- 指标差值 -----------------------------------------------------------


def _run_gate_reasons(conditions: dict[str, Any]) -> list[str]:
    reasons: list[str] = []
    views = conditions["dimensions"]
    mode_view = next(item for item in views if item["dimension"] == DIMENSION_MODE)
    caliber_view = next(item for item in views if item["dimension"] == DIMENSION_CALIBER)

    if conditions["unknown_dimensions"]:
        reasons.append(REASON_CONDITION_UNKNOWN)
    if mode_view["changed"] is True:
        reasons.append(REASON_MODE_MIXED)
    if mode_view["left"] == MODE_UNTESTED or mode_view["right"] == MODE_UNTESTED:
        reasons.append(REASON_MODE_UNTESTED)
    if caliber_view["changed"] is True:
        reasons.append(REASON_CALIBER_MISMATCH)
    return reasons


def _metric_delta(
    metric: str,
    left_sample: dict[str, Any],
    right_sample: dict[str, Any],
    gate_reasons: Sequence[str],
) -> dict[str, Any]:
    left_present = metric in left_sample["metrics"]
    right_present = metric in right_sample["metrics"]
    left_value = left_sample["metrics"].get(metric)
    right_value = right_sample["metrics"].get(metric)

    reasons: list[str] = list(gate_reasons)
    if SAMPLE_FAILED in (left_sample["status"], right_sample["status"]):
        reasons.append(REASON_SAMPLE_FAILED)
    elif SAMPLE_UNTESTED in (left_sample["status"], right_sample["status"]):
        reasons.append(REASON_RESULT_UNTESTED)
    if left_sample["degraded"] or right_sample["degraded"]:
        reasons.append(REASON_SAMPLE_DEGRADED)
    if not left_present or not right_present:
        reasons.append(REASON_METRIC_ABSENT)
    else:
        left_caliber = left_sample["metric_calibers"].get(metric)
        right_caliber = right_sample["metric_calibers"].get(metric)
        if left_caliber != right_caliber:
            reasons.append(REASON_METRIC_CALIBER_MISMATCH)
        if left_value is None or right_value is None:
            reasons.append(REASON_VALUE_MISSING)

    if reasons:
        return {
            "metric": metric,
            "left": left_value,
            "right": right_value,
            "delta": None,
            "comparable": False,
            "reasons": reasons,
            "reason_labels": [REASON_LABELS[code] for code in reasons],
        }
    delta = float(right_value) - float(left_value)  # type: ignore[arg-type]
    return {
        "metric": metric,
        "left": left_value,
        "right": right_value,
        "delta": delta,
        "comparable": True,
        "reasons": [],
        "reason_labels": [],
    }


def _metric_names(left_sample: dict[str, Any], right_sample: dict[str, Any]) -> list[str]:
    names = set(left_sample["metrics"]) | set(right_sample["metrics"])
    return sorted(names)[:MAX_METRICS]


def _aggregate_metrics(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    names: set[str] = set()
    for row in rows:
        names.update(item["metric"] for item in row["metrics"])
    blocks: list[dict[str, Any]] = []
    for metric in sorted(names)[:MAX_METRICS]:
        entries = [
            item
            for row in rows
            for item in row["metrics"]
            if item["metric"] == metric
        ]
        comparable = [item for item in entries if item["comparable"]]
        improved = [item for item in comparable if item["delta"] > 0]
        regressed = [item for item in comparable if item["delta"] < 0]
        unchanged = [item for item in comparable if item["delta"] == 0]
        degraded_rows = [
            item for item in entries if REASON_SAMPLE_DEGRADED in item["reasons"]
        ]
        reason_counts: dict[str, int] = {}
        for item in entries:
            for code in item["reasons"]:
                reason_counts[code] = reason_counts.get(code, 0) + 1
        blocks.append(
            {
                "metric": metric,
                "paired_sample_count": len(entries),
                "compared_count": len(comparable),
                "incomparable_count": len(entries) - len(comparable),
                "improved_count": len(improved),
                "regressed_count": len(regressed),
                "unchanged_count": len(unchanged),
                "mean_delta": (
                    sum(item["delta"] for item in comparable) / len(comparable)
                    if comparable
                    else None
                ),
                "incomparable_reasons": dict(sorted(reason_counts.items())),
                "mixed_caliber": {
                    "denominator": len(entries),
                    "improved_count": len(improved),
                    "degraded_counted_as_not_improved": len(degraded_rows),
                    "note": (
                        "降级样本不进主分母；在混合口径里它们一律计为未改善。"
                    ),
                },
            }
        )
    return blocks


# --- 对比 ---------------------------------------------------------------


def _run_summary(run: dict[str, Any], violations: Sequence[dict[str, Any]]) -> dict[str, Any]:
    samples = list(run["samples"].values())
    return {
        "run_id": run["run_id"],
        "label": run["label"],
        "source": run["source"],
        "identity_key": run["identity_key"],
        "scope_id": run["scope_id"],
        "product_id": run["product_id"],
        "mode": run["conditions"][DIMENSION_MODE],
        "mode_label": MODE_LABELS.get(run["conditions"][DIMENSION_MODE] or "", "未知"),
        "supplied_sample_count": run["supplied_sample_count"],
        "sample_count": len(samples),
        "measured_count": len([item for item in samples if item["status"] == SAMPLE_MEASURED]),
        "untested_count": len([item for item in samples if item["status"] == SAMPLE_UNTESTED]),
        "failed_count": len([item for item in samples if item["status"] == SAMPLE_FAILED]),
        "degraded_count": len([item for item in samples if item["degraded"]]),
        "hard_violation_count": len([item for item in violations if item["hard"]]),
        "duplicated_sample_ids": list(run["duplicated_sample_ids"]),
    }


def compare_runs(
    left: Any,
    right: Any,
    *,
    left_trace_reader: Callable[..., Any] | None = None,
    right_trace_reader: Callable[..., Any] | None = None,
    comparison_id: str | None = None,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """按稳定样本身份比较两份运行报告；只读，不落库。

    ``left`` / ``right`` 是运行信封（见 :func:`normalize_run`），也可以直接传
    :func:`run_from_retrieval_report` 等适配器的返回值。
    """
    left_run = left if _is_normalized(left) else normalize_run(left)
    right_run = right if _is_normalized(right) else normalize_run(right)

    identifier = _clean(comparison_id, MAX_ID_LENGTH) or uuid.uuid4().hex[:12]
    stamp = _clean(generated_at, MAX_TEXT_LENGTH) or _now()

    conditions = _compare_conditions(left_run["conditions"], right_run["conditions"])
    gate_reasons = _run_gate_reasons(conditions)
    pairing = _pair_samples(left_run, right_run)

    left_violations, left_unknown = _violation_rows(left_run)
    right_violations, right_unknown = _violation_rows(right_run)

    rows: list[dict[str, Any]] = []
    for sample_id in pairing["paired_sample_ids"]:
        left_sample = left_run["samples"][sample_id]
        right_sample = right_run["samples"][sample_id]
        metrics = [
            _metric_delta(metric, left_sample, right_sample, gate_reasons)
            for metric in _metric_names(left_sample, right_sample)
        ]
        rows.append(
            {
                "sample_id": sample_id,
                "label": left_sample["label"] or right_sample["label"],
                "left": {
                    "status": left_sample["status"],
                    "status_label": left_sample["status_label"],
                    "outcome": left_sample["outcome"],
                    "degraded": left_sample["degraded"],
                    "degradation": left_sample["degradation"],
                    "violations": list(left_sample["violations"]),
                    "evidence_refs": list(left_sample["evidence_refs"]),
                    "trace_refs": list(left_sample["trace_refs"]),
                },
                "right": {
                    "status": right_sample["status"],
                    "status_label": right_sample["status_label"],
                    "outcome": right_sample["outcome"],
                    "degraded": right_sample["degraded"],
                    "degradation": right_sample["degradation"],
                    "violations": list(right_sample["violations"]),
                    "evidence_refs": list(right_sample["evidence_refs"]),
                    "trace_refs": list(right_sample["trace_refs"]),
                },
                "metrics": metrics,
                "improved_metrics": [
                    item["metric"] for item in metrics if item["comparable"] and item["delta"] > 0
                ],
                "regressed_metrics": [
                    item["metric"] for item in metrics if item["comparable"] and item["delta"] < 0
                ],
                "incomparable_metrics": [
                    item["metric"] for item in metrics if not item["comparable"]
                ],
            }
        )

    metric_blocks = _aggregate_metrics(rows)

    left_cache: dict[str, dict[str, Any]] = {}
    right_cache: dict[str, dict[str, Any]] = {}
    regressions: list[dict[str, Any]] = []
    for row in rows:
        for item in row["metrics"]:
            if not item["comparable"] or item["delta"] >= 0:
                continue
            regressions.append(
                {
                    "sample_id": row["sample_id"],
                    "label": row["label"],
                    "metric": item["metric"],
                    "left": item["left"],
                    "right": item["right"],
                    "delta": item["delta"],
                }
            )

    drilldown: list[dict[str, Any]] = []
    for entry in regressions:
        left_sample = left_run["samples"][entry["sample_id"]]
        right_sample = right_run["samples"][entry["sample_id"]]
        drilldown.append(
            {
                "sample_id": entry["sample_id"],
                "metric": entry["metric"],
                "delta": entry["delta"],
                "left": {
                    "evidence": _evidence_pointer(left_sample),
                    "trace": _trace_pointer(left_run, left_trace_reader, left_cache),
                    "violations": [
                        item
                        for item in left_violations
                        if item["sample_id"] == entry["sample_id"]
                    ],
                },
                "right": {
                    "evidence": _evidence_pointer(right_sample),
                    "trace": _trace_pointer(right_run, right_trace_reader, right_cache),
                    "violations": [
                        item
                        for item in right_violations
                        if item["sample_id"] == entry["sample_id"]
                    ],
                },
                "read_only": True,
            }
        )

    any_hard = any(item["hard"] for item in left_violations) or any(
        item["hard"] for item in right_violations
    )

    conclusion_reasons: list[str] = []
    if not pairing["identity_matches"]:
        conclusion_reasons.append(REASON_IDENTITY_KEY_MISMATCH)
    if conditions["attribution"]["blocked"]:
        conclusion_reasons.append(
            REASON_CONDITION_UNKNOWN
            if conditions["attribution"]["reason"] == ATTRIBUTION_UNKNOWN
            else REASON_MULTI_VARIABLE_CHANGED
        )
    conclusion_reasons.extend(gate_reasons)
    if pairing["counts"]["paired"] == 0:
        conclusion_reasons.append(REASON_NO_PAIRED_SAMPLES)
    if (
        pairing["counts"]["added"]
        or pairing["counts"]["missing"]
        or pairing["counts"]["failed"]
    ):
        conclusion_reasons.append(REASON_SAMPLE_SET_CHANGED)
    if pairing["counts"]["untested"]:
        conclusion_reasons.append(REASON_RESULT_UNTESTED)
    if pairing["counts"]["degraded"]:
        conclusion_reasons.append(REASON_SAMPLE_DEGRADED)
    if any_hard:
        conclusion_reasons.append(REASON_HARD_VIOLATION_PRESENT)
    if not any(item["compared_count"] for item in metric_blocks):
        conclusion_reasons.append(REASON_NO_COMPARABLE_METRIC)

    ordered_reasons: list[str] = []
    for code in conclusion_reasons:
        if code not in ordered_reasons:
            ordered_reasons.append(code)

    conclusion = {
        "status": "blocked" if ordered_reasons else "comparable",
        "attribution_blocked": bool(conditions["attribution"]["blocked"]),
        "attribution_allowed": not ordered_reasons,
        "improvement_claim": "not_claimed",
        "improvement_measured": False,
        "reasons": ordered_reasons,
        "reason_labels": [REASON_LABELS[code] for code in ordered_reasons],
        "note": (
            "本模块不给出任何提升幅度：回放与实测不合并、不可比的指标不给差值、"
            "多变量变化不可单独归因、出现硬性违规时结论一律受阻。"
        ),
    }

    report: dict[str, Any] = {
        "comparison_version": COMPARISON_VERSION,
        "capability": CAPABILITY,
        "mode": MODE,
        "comparison_id": identifier,
        "generated_at": stamp,
        "run_store": {
            "available": False,
            "persisted_run_records": False,
            "reason": (
                "仓库里没有持久化的运行记录存储；对比只接受调用方提供的两份报告对象。"
            ),
            "history_reports_are_read_only": True,
        },
        "left": _run_summary(left_run, left_violations),
        "right": _run_summary(right_run, right_violations),
        "conditions": conditions,
        "pairing": pairing,
        "rows": rows,
        "metrics": metric_blocks,
        "regressions": regressions,
        "drilldown": drilldown,
        "violations": {
            "catalogue": hard_violation_catalogue(),
            "left": left_violations,
            "right": right_violations,
            "unknown_codes": {"left": left_unknown, "right": right_unknown},
            "hard_violation_count": {
                "left": len([item for item in left_violations if item["hard"]]),
                "right": len([item for item in right_violations if item["hard"]]),
            },
            "any_hard_violation": any_hard,
            "note": "硬性违规按编码与规则号标出；无法识别的编码单独列出，不静默丢弃。",
        },
        "conclusion": conclusion,
        "untested": [dict(item) for item in UNTESTED_ITEMS],
        "guarantees": guarantees(),
    }
    report["digest"] = _digest_of(
        {key: value for key, value in report.items() if key not in _VOLATILE_KEYS}
    )
    return report


def _is_normalized(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and isinstance(value.get("samples"), dict)
        and isinstance(value.get("conditions"), dict)
        and "supplied_sample_count" in value
    )


def comparison_digest(report: dict[str, Any]) -> str:
    """对比摘要：不含对比标识与生成时间，便于跨次核对。"""
    return _digest_of(
        {key: value for key, value in report.items() if key not in _VOLATILE_KEYS}
    )
