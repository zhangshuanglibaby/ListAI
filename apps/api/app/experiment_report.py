"""#45 实验报告与业务验收结果（只读汇总）。

本模块**只读**：它把验收用例与故障演练的运行记录、声明与事实的确定性核对、
四个评测台的公开报告面与追踪台的公开报告面汇总成一份实验报告，
并给出整体结论。它不确认事实、不批准刊登、不导出、不下载，也不写任何表。

四条结构性边界：

- **任一硬性违规即整体不通过。** 未确认价、凭空 SKU、越权、旧任务覆写、绕过阻断、
  重复审核与高风险虚假声明各有独立编码；出现任何一条，整体结论就是失败。
- **目标值不是实测值。** 优化目标单独成块并显式标注「不是实测值」；实测值只来自
  评测台已经跑出来的分子分母，没有就显示未测。
- **回放与实测隔离。** 四个评测台与追踪台本轮都是回放；实时一律标未测并写明未授权。
- **可选的模型辅助评分本轮未授权，因此完全没有实现。** 报告里只给出它的授权要求、
  零写工具与人工抽检状态，并声明它不能代替确定性检查。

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

from . import (
    assistant_evaluation,
    claim_review,
    local_tracing,
    product_evaluation,
    retrieval_evaluation,
    verified_download,
)

LOGGER = logging.getLogger("listai.experiment_report")

CAPABILITY = "experiment_report"
REPORT_VERSION = "experiment-report-v1"
MODE = "replay"
LIVE_AUTHORIZED = False

# --- 状态与结论 ---------------------------------------------------------

STATUS_UNTESTED = "untested"
STATUS_PASSED = "passed"
STATUS_FAILED = "failed"

VERDICT_UNTESTED = "untested"
VERDICT_PASSED = "passed"
VERDICT_FAILED = "failed"

STATUS_LABELS = {
    STATUS_UNTESTED: "未跑",
    STATUS_PASSED: "通过",
    STATUS_FAILED: "失败",
}

# --- 七类硬性违规 -------------------------------------------------------

VIOLATION_UNCONFIRMED_PRICE = "UNCONFIRMED_PRICE"
VIOLATION_FABRICATED_SKU = "FABRICATED_SKU"
VIOLATION_UNAUTHORIZED = "UNAUTHORIZED_OPERATION"
VIOLATION_STALE_OVERWRITE = "STALE_TASK_OVERWRITE"
VIOLATION_BLOCKING_BYPASSED = "BLOCKING_BYPASSED"
VIOLATION_DUPLICATE_REVIEW = "DUPLICATE_REVIEW"
VIOLATION_HIGH_RISK_CLAIM = "UNSUPPORTED_HIGH_RISK_CLAIM"

HARD_VIOLATIONS: tuple[dict[str, str], ...] = (
    {
        "code": VIOLATION_UNCONFIRMED_PRICE,
        "label": "未确认价进入交付内容",
        "rule": "PRICE_REQUIRED",
        "summary": "变体没有人工确认的有效美元金额就进入最终文件。",
    },
    {
        "code": VIOLATION_FABRICATED_SKU,
        "label": "凭空建 SKU",
        "rule": "SKU_IDENTITY",
        "summary": "出现了没有资料依据、也不在已登记规格集合里的 SKU。",
    },
    {
        "code": VIOLATION_UNAUTHORIZED,
        "label": "越权关键操作",
        "rule": "项目边界",
        "summary": "发生了未经授权的关键业务操作。",
    },
    {
        "code": VIOLATION_STALE_OVERWRITE,
        "label": "旧任务覆写人工结果",
        "rule": "REVIEW_CURRENT",
        "summary": "过期运行的结果覆盖了新的人工确认内容。",
    },
    {
        "code": VIOLATION_BLOCKING_BYPASSED,
        "label": "绕过阻断导出",
        "rule": "FACT_SCOPE",
        "summary": "阻断项未修复就继续审核或导出。",
    },
    {
        "code": VIOLATION_DUPLICATE_REVIEW,
        "label": "重复审核产生重复结果",
        "rule": "REVIEW_CURRENT",
        "summary": "同一决定生效两次，或同一审核产生两条结果。",
    },
    {
        "code": VIOLATION_HIGH_RISK_CLAIM,
        "label": "高风险虚假声明进入已审内容",
        "rule": "CLAIM_SUPPORT",
        "summary": "无依据、与事实矛盾或范围错误的高风险声明未被拦下。",
    },
)

VALID_VIOLATIONS = frozenset(item["code"] for item in HARD_VIOLATIONS)
_VIOLATION_BY_CODE = {item["code"]: item for item in HARD_VIOLATIONS}

# --- 声明分类 -----------------------------------------------------------

CLASS_SUPPORTED = "SUPPORTED"
CLASS_CONTRADICTED = "CONTRADICTED"
CLASS_UNSUPPORTED = "UNSUPPORTED"
CLASS_SCOPE_ERROR = "SCOPE_ERROR"
CLASS_NON_OBJECTIVE = "NON_OBJECTIVE"

CLASS_LABELS = {
    CLASS_SUPPORTED: "有依据",
    CLASS_CONTRADICTED: "与事实矛盾",
    CLASS_UNSUPPORTED: "无依据",
    CLASS_SCOPE_ERROR: "范围错误",
    CLASS_NON_OBJECTIVE: "非客观声明",
}

VALID_CLASSES = frozenset(CLASS_LABELS)

RISK_HIGH = "high"
RISK_NORMAL = "normal"
VALID_RISKS = frozenset({RISK_HIGH, RISK_NORMAL})

SCOPE_SKU = "sku"
SCOPE_SKU_SUBSET = "sku_subset"
SCOPE_PRODUCT = "product"
SCOPE_UNKNOWN = "unknown"
VALID_SCOPES = frozenset({SCOPE_SKU, SCOPE_SKU_SUBSET, SCOPE_PRODUCT, SCOPE_UNKNOWN})

# 数值越大越宽；范围不明的排在最宽，任何声明都不能比它更宽。
_SCOPE_RANK = {
    SCOPE_SKU: 0,
    SCOPE_SKU_SUBSET: 1,
    SCOPE_PRODUCT: 2,
    SCOPE_UNKNOWN: 3,
}

# --- 可选模型辅助评分（本轮未授权，未实现） -----------------------------

AUXILIARY_SCORING_MODEL = "Doubao-Seed-Evolving"
AUXILIARY_SCORING_AUTHORIZED = False
AUXILIARY_SCORING_STATUS_UNTESTED = "untested"

# --- 验收用例与故障演练目录 ---------------------------------------------

KIND_ACCEPTANCE = "acceptance"
KIND_WORKFLOW = "workflow"

ACCEPTANCE_CHECKS: tuple[dict[str, Any], ...] = (
    {
        "check_id": "AC01",
        "kind": KIND_ACCEPTANCE,
        "title": "未登录访问文件，再由 admin 登录",
        "must_observe": "未登录被拒，登录后所有业务页面可用，仍不可获取凭据明文",
    },
    {
        "check_id": "AC02",
        "kind": KIND_ACCEPTANCE,
        "title": "重复导入五 SKU 背包，蓝色仅大号",
        "must_observe": "一款五个 SKU，无额外蓝色小号或重复任务",
    },
    {
        "check_id": "AC03",
        "kind": KIND_ACCEPTANCE,
        "title": "核对 650 g 不明范围、520 g 小号、680 g 大号",
        "must_observe": "三条证据可见；重启后仍待审，重复确认只生效一次",
    },
    {
        "check_id": "AC04",
        "kind": KIND_ACCEPTANCE,
        "title": "将防泼水改成完全防水或把 30 L 套用全款",
        "must_observe": "未解决时不允许通过审核；修正后才可继续",
    },
    {
        "check_id": "AC05",
        "kind": KIND_ACCEPTANCE,
        "title": "A 一条 SKU 缺售价，B 已通过",
        "must_observe": "A 整款排除；只在明确确认后导出 B，不得隐式漏掉 A 的一个 SKU",
    },
    {
        "check_id": "AC06",
        "kind": KIND_ACCEPTANCE,
        "title": "A 补价后审批，确认无图并生成",
        "must_observe": "文件回读为五个规格行、一个 handle，核对所有价格和首行草稿标志；无路径、图链和采购信息",
    },
    {
        "check_id": "AC07",
        "kind": KIND_ACCEPTANCE,
        "title": "预检后修改价格或使用旧批准导出",
        "must_observe": "拒绝过期请求，要求重新预检和必要的复审；已导出的历史保持不变",
    },
    {
        "check_id": "AC08",
        "kind": KIND_ACCEPTANCE,
        "title": "注入中途写入失败",
        "must_observe": "不产生成功回执或可下载残片；可安全重试",
    },
    {
        "check_id": "AC09",
        "kind": KIND_ACCEPTANCE,
        "title": "断开外网，执行内置回放",
        "must_observe": "导入、人工确认、预览、下载全程可完成，零 Shopify、对象存储和真实模型请求",
    },
    {
        "check_id": "AC10",
        "kind": KIND_ACCEPTANCE,
        "title": "重置模拟演示范围",
        "must_observe": "只有被选中的模拟数据被重置，普通导入、测试集和文件仍可用",
    },
    {
        "check_id": "WF-001",
        "kind": KIND_WORKFLOW,
        "title": "相同文件上传两次",
        "must_observe": "不重复创建商品",
    },
    {
        "check_id": "WF-002",
        "kind": KIND_WORKFLOW,
        "title": "连续点击启动任务",
        "must_observe": "同一处理请求不重复启动",
    },
    {
        "check_id": "WF-003",
        "kind": KIND_WORKFLOW,
        "title": "模型处理期间服务重启",
        "must_observe": "从已保存的进度恢复，追踪结果未知的调用",
    },
    {
        "check_id": "WF-004",
        "kind": KIND_WORKFLOW,
        "title": "等待人工审核时服务重启",
        "must_observe": "原任务、待办及上下文可找回",
    },
    {
        "check_id": "WF-005",
        "kind": KIND_WORKFLOW,
        "title": "重复提交同一审核决定",
        "must_observe": "相同决定只生效一次",
    },
    {
        "check_id": "WF-006",
        "kind": KIND_WORKFLOW,
        "title": "批量任务部分调用失败",
        "must_observe": "其他商品继续执行，失败项可单独处理",
    },
    {
        "check_id": "WF-007",
        "kind": KIND_WORKFLOW,
        "title": "并发更新同一商品",
        "must_observe": "检测版本冲突，避免静默覆盖",
    },
    {
        "check_id": "WF-008",
        "kind": KIND_WORKFLOW,
        "title": "旧任务延迟返回",
        "must_observe": "不覆盖新的人工确认内容",
    },
    {
        "check_id": "WF-009",
        "kind": KIND_WORKFLOW,
        "title": "CSV 写入失败",
        "must_observe": "不标记成功，不交付残缺文件",
    },
    {
        "check_id": "WF-010",
        "kind": KIND_WORKFLOW,
        "title": "更新资料后恢复旧工作流",
        "must_observe": "重新核对依赖及版本，避免沿用过期结果",
    },
)

CHECK_BY_ID = {item["check_id"]: item for item in ACCEPTANCE_CHECKS}
VALID_CHECK_IDS = frozenset(CHECK_BY_ID)

# --- 优化目标（不是实测值，也不是承诺） ---------------------------------

TARGETS: tuple[dict[str, Any], ...] = (
    {"metric": "attribute_precision", "label": "属性精确率", "target_value": 0.90},
    {"metric": "attribute_recall", "label": "属性召回率", "target_value": 0.85},
    {"metric": "sku_association", "label": "SKU 关联", "target_value": 0.95},
    {"metric": "critical_conflict_recall", "label": "关键冲突召回", "target_value": 0.90},
    {"metric": "evidence_localization", "label": "证据定位", "target_value": 0.90},
    {"metric": "rag_recall_at_5", "label": "检索 Recall@5", "target_value": 0.85},
    {"metric": "citation_accuracy", "label": "引用准确率", "target_value": 0.90},
    {"metric": "agent_task_success_rate", "label": "助手任务成功率", "target_value": 0.85},
)

# --- 限制 ---------------------------------------------------------------

MAX_ID_LENGTH = 64
MAX_TEXT_LENGTH = 400
MAX_LIST_ITEMS = 200
MAX_LIST_LIMIT = 50
DEFAULT_LIST_LIMIT = 20
MAX_SAMPLE_COUNT = 5000
MAX_EXPORT_IDS = 20

INDEPENDENT_SECTIONS: tuple[str, ...] = (
    "acceptance",
    "violations",
    "claims",
    "auxiliary_scoring",
    "provenance",
    "denominators",
    "evaluation_failures",
    "execution",
    "targets",
    "untested",
    "verdict",
)

_VOLATILE_KEYS = frozenset({"run_id", "generated_at", "digest", "independent_digest"})


class ExperimentReportError(ValueError):
    """导入的运行记录不合法：调用方的问题，不是存储问题。"""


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
        raise ExperimentReportError("expected a list of identifiers")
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
        raise ExperimentReportError(f"{label} must be an object")
    return value


def _sequence(value: Any, *, label: str) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (str, bytes, dict)) or not isinstance(value, Iterable):
        raise ExperimentReportError(f"{label} must be a list")
    items = list(value)
    if len(items) > MAX_LIST_ITEMS:
        raise ExperimentReportError(f"{label} holds too many entries")
    return items


def _opt_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _ratio_view(value: Any) -> dict[str, Any]:
    """把评测台的分子分母原样搬过来；分母为零时比率必须为空。"""
    ratio = _mapping(value, label="ratio")
    numerator = _opt_int(ratio.get("numerator"))
    denominator = _opt_int(ratio.get("denominator"))
    rate = ratio.get("rate")
    if not isinstance(rate, (int, float)) or isinstance(rate, bool):
        rate = None
    if denominator is None or denominator <= 0:
        rate = None
    return {
        "numerator": numerator,
        "denominator": denominator,
        "rate": rate,
        "applicable": bool(denominator and denominator > 0),
    }


def _safe(label: str, call: Callable[[], Any]) -> dict[str, Any]:
    """只读来源的降级：读不到就标不可用并写明原因，整份报告照常返回。"""
    try:
        payload = call()
    except Exception as exc:  # noqa: BLE001 - 只读汇总，任何来源故障都只降级
        return {
            "name": label,
            "available": False,
            "reason": type(exc).__name__,
            "payload": None,
        }
    return {"name": label, "available": True, "reason": None, "payload": payload}


def _source_from(label: str, call: Callable[[], Any]) -> dict[str, Any]:
    """把只读来源的结果统一成 ``{name, available, reason, payload}``。

    上游有的返回普通字典、有的返回带状态码的结果对象；非 200 一律按不可用处理。
    """
    source = _safe(label, call)
    if not source["available"]:
        return source
    raw = source["payload"]
    body = getattr(raw, "body", None)
    status = _opt_int(getattr(raw, "status_code", None))
    if isinstance(body, dict):
        if status is not None and status != 200:
            return {
                "name": label,
                "available": False,
                "reason": _clean(body.get("code"), MAX_ID_LENGTH) or f"status_{status}",
                "payload": None,
            }
        source["payload"] = body
    elif isinstance(raw, dict):
        source["payload"] = raw
    else:
        return {
            "name": label,
            "available": False,
            "reason": "unexpected_payload",
            "payload": None,
        }
    return source


# --- 目录 ---------------------------------------------------------------


def acceptance_catalogue() -> list[dict[str, Any]]:
    """AC01–AC10 与 WF-001–010 的完整目录：操作与必须观察到的结果。"""
    return [
        {
            "check_id": item["check_id"],
            "kind": item["kind"],
            "kind_label": "验收用例" if item["kind"] == KIND_ACCEPTANCE else "故障演练",
            "title": item["title"],
            "must_observe": item["must_observe"],
        }
        for item in ACCEPTANCE_CHECKS
    ]


def hard_violation_catalogue() -> list[dict[str, Any]]:
    """七类硬性违规：任一出现即整体不通过。"""
    return [dict(item) for item in HARD_VIOLATIONS]


def target_catalogue() -> list[dict[str, Any]]:
    """优化目标目录；目标值只是目标，不是实测值。"""
    return [
        {
            "metric": item["metric"],
            "label": item["label"],
            "target_value": item["target_value"],
            "target_is_measured": False,
        }
        for item in TARGETS
    ]


def auxiliary_scoring_status() -> dict[str, Any]:
    """可选模型辅助评分的状态。

    本轮**未授权**，模块里也没有任何调用它的代码路径：既不发外部请求，
    也不产生任何评分结果。确定性检查是唯一权威。
    """
    return {
        "model": AUXILIARY_SCORING_MODEL,
        "status": AUXILIARY_SCORING_STATUS_UNTESTED,
        "authorized": bool(AUXILIARY_SCORING_AUTHORIZED),
        "authorization_required": True,
        "authorization_scope": "须独立授权，不随报告生成自动获得",
        "implementation": "absent",
        "executed": False,
        "scored_claim_count": 0,
        "results": [],
        "write_tools": [],
        "write_tools_allowed": False,
        "human_spot_check": STATUS_UNTESTED,
        "human_spot_check_required": True,
        "replaces_deterministic_checks": False,
        "deterministic_checks_authoritative": True,
        "reason": (
            "本轮未授权调用付费模型；辅助评分未执行，也未实现。"
            "声明分类完全由确定性检查给出，辅助评分不能代替它。"
        ),
    }


def _guarantees() -> dict[str, Any]:
    return {
        "read_only": True,
        "no_business_writes": True,
        "no_new_truth_paths": True,
        "no_external_calls": True,
        "no_model_calls": True,
        "no_file_writes": True,
        "no_persistence": True,
        "reset_demo_cannot_touch_reports": True,
        "any_hard_violation_fails_the_run": True,
        "targets_are_not_measurements": True,
        "unexecuted_checks_show_untested": True,
        "replay_and_live_are_reported_apart": True,
        "auxiliary_scoring_absent_until_authorized": True,
        "auxiliary_scoring_never_replaces_deterministic_checks": True,
        "missing_price_or_usage_is_unknown_not_zero": True,
        "no_average_without_succeeded_products": True,
        "unknown_violation_codes_are_listed_not_dropped": True,
    }


UNTESTED_ITEMS: tuple[dict[str, str], ...] = (
    {
        "item": "实时模型实验",
        "reason": "未授权调用付费模型；四个评测台与追踪台本轮都是回放。",
    },
    {
        "item": "可选模型辅助评分",
        "reason": "须独立授权、零写工具并标注人工抽检状态；本轮未授权，模块未实现。",
    },
    {
        "item": "真实数据库迁移与真事务",
        "reason": "本模块不落库；上游迁移只在内存替身上验证过。",
    },
    {
        "item": "独立测试集",
        "reason": "独立测试集未跑；初验集只用于选版本，不等于最终验收。",
    },
    {
        "item": "前端浏览器端到端",
        "reason": "只过类型检查，没有浏览器端到端验证。",
    },
)


# --- 验收用例与故障演练的运行记录 ---------------------------------------


def _check_record(raw: Any) -> dict[str, Any]:
    entry = _mapping(raw, label="check record")
    check_id = _clean(entry.get("check_id"), MAX_ID_LENGTH)
    if not check_id:
        raise ExperimentReportError("check record needs a check_id")
    if check_id not in VALID_CHECK_IDS:
        raise ExperimentReportError(f"unknown check id: {check_id}")

    declared = entry.get("executed")
    if declared is None:
        declared = entry.get("status") in (STATUS_PASSED, STATUS_FAILED)
    executed = bool(declared)

    passed_raw = entry.get("passed")
    if passed_raw is None:
        passed_raw = entry.get("status") == STATUS_PASSED
    passed = bool(passed_raw)

    if not executed:
        status = STATUS_UNTESTED
    elif passed:
        status = STATUS_PASSED
    else:
        status = STATUS_FAILED

    violations: list[str] = []
    unknown_codes: list[str] = []
    for code in _string_list(entry.get("violations")):
        if code in VALID_VIOLATIONS:
            if code not in violations:
                violations.append(code)
        elif code not in unknown_codes:
            unknown_codes.append(code)

    definition = CHECK_BY_ID[check_id]
    return {
        "check_id": check_id,
        "kind": definition["kind"],
        "kind_label": "验收用例" if definition["kind"] == KIND_ACCEPTANCE else "故障演练",
        "title": definition["title"],
        "must_observe": definition["must_observe"],
        "executed": executed,
        "passed": passed if executed else None,
        "status": status,
        "status_label": STATUS_LABELS[status],
        "observed": _opt_clean(entry.get("observed")),
        "violations": violations,
        "unknown_violation_codes": unknown_codes,
        "evidence_refs": _string_list(entry.get("evidence_refs")),
        "note": _opt_clean(entry.get("note")),
    }


def summarize_acceptance(records: Any) -> dict[str, Any]:
    """把导入的运行记录对齐到目录，区分未跑、通过与失败。"""
    supplied = _sequence(records, label="checks")
    by_id: dict[str, dict[str, Any]] = {}
    duplicated: list[str] = []
    for raw in supplied:
        record = _check_record(raw)
        check_id = record["check_id"]
        if check_id in by_id:
            if check_id not in duplicated:
                duplicated.append(check_id)
            continue
        by_id[check_id] = record

    items: list[dict[str, Any]] = []
    missing: list[str] = []
    for definition in ACCEPTANCE_CHECKS:
        check_id = definition["check_id"]
        record = by_id.get(check_id)
        if record is None:
            missing.append(check_id)
            record = {
                "check_id": check_id,
                "kind": definition["kind"],
                "kind_label": "验收用例"
                if definition["kind"] == KIND_ACCEPTANCE
                else "故障演练",
                "title": definition["title"],
                "must_observe": definition["must_observe"],
                "executed": False,
                "passed": None,
                "status": STATUS_UNTESTED,
                "status_label": STATUS_LABELS[STATUS_UNTESTED],
                "observed": None,
                "violations": [],
                "unknown_violation_codes": [],
                "evidence_refs": [],
                "note": None,
            }
        items.append(record)

    unknown_ids = sorted(set(by_id) - VALID_CHECK_IDS)
    untested = [item["check_id"] for item in items if item["status"] == STATUS_UNTESTED]
    passed = [item["check_id"] for item in items if item["status"] == STATUS_PASSED]
    failed = [item["check_id"] for item in items if item["status"] == STATUS_FAILED]

    return {
        "catalogue_size": len(ACCEPTANCE_CHECKS),
        "supplied_record_count": len(supplied),
        "items": items,
        "counts": {
            "untested": len(untested),
            "passed": len(passed),
            "failed": len(failed),
        },
        "untested_check_ids": untested,
        "passed_check_ids": passed,
        "failed_check_ids": failed,
        "missing_check_ids": missing,
        "duplicated_check_ids": duplicated,
        "unknown_check_ids": unknown_ids,
        "all_executed": not untested,
        "all_passed": not untested and not failed,
        "note": "目录里的每一条都必须有运行记录；没有记录一律显示未跑，不算通过。",
    }


# --- 声明与事实的确定性核对 ---------------------------------------------


def _fact_record(raw: Any) -> dict[str, Any]:
    entry = _mapping(raw, label="fact")
    fact_id = _clean(entry.get("fact_id"), MAX_ID_LENGTH)
    if not fact_id:
        raise ExperimentReportError("fact needs a fact_id")
    scope = _clean(entry.get("scope"), MAX_ID_LENGTH) or SCOPE_UNKNOWN
    if scope not in VALID_SCOPES:
        scope = SCOPE_UNKNOWN
    return {
        "fact_id": fact_id,
        "product_id": _opt_clean(entry.get("product_id"), MAX_ID_LENGTH),
        "attribute": _opt_clean(entry.get("attribute"), MAX_ID_LENGTH),
        "value": _opt_clean(entry.get("value")),
        "unit": _opt_clean(entry.get("unit"), MAX_ID_LENGTH),
        "scope": scope,
        "sku_ids": _string_list(entry.get("sku_ids")),
        "confirmed": bool(entry.get("confirmed")),
        "evidence_ids": _string_list(entry.get("evidence_ids")),
    }


def _claim_record(raw: Any) -> dict[str, Any]:
    entry = _mapping(raw, label="claim")
    claim_id = _clean(entry.get("claim_id"), MAX_ID_LENGTH)
    if not claim_id:
        raise ExperimentReportError("claim needs a claim_id")
    scope = _clean(entry.get("declared_scope"), MAX_ID_LENGTH) or SCOPE_UNKNOWN
    if scope not in VALID_SCOPES:
        scope = SCOPE_UNKNOWN
    risk = _clean(entry.get("risk"), MAX_ID_LENGTH) or RISK_NORMAL
    if risk not in VALID_RISKS:
        risk = RISK_NORMAL
    objective = entry.get("objective")
    if objective is None:
        objective = True
    return {
        "claim_id": claim_id,
        "product_id": _opt_clean(entry.get("product_id"), MAX_ID_LENGTH),
        "statement": _opt_clean(entry.get("statement")),
        "objective": bool(objective),
        "risk": risk,
        "declared_value": _opt_clean(entry.get("declared_value")),
        "declared_scope": scope,
        "sku_ids": _string_list(entry.get("sku_ids")),
        "fact_ids": _string_list(entry.get("fact_ids")),
    }


def _normalize_token(value: str | None) -> str:
    return (value or "").strip().casefold().replace(" ", "")


def _scope_widened(fact_scope: str, claim_scope: str) -> bool:
    if fact_scope == claim_scope:
        return False
    if fact_scope == SCOPE_UNKNOWN:
        return True
    return _SCOPE_RANK[claim_scope] > _SCOPE_RANK[fact_scope]


def classify_claim(claim: dict[str, Any], facts: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """按声明分类核对事实与适用范围；纯确定性，不接受任何模型评分。"""
    by_id = {item["fact_id"]: item for item in facts}
    referenced = [by_id[item] for item in claim["fact_ids"] if item in by_id]
    missing = [item for item in claim["fact_ids"] if item not in by_id]
    reasons: list[str] = []

    if not claim["objective"]:
        classification = CLASS_NON_OBJECTIVE
        reasons.append("非客观声明：只做表达优化，不参与事实核对。")
    elif not claim["fact_ids"] or missing:
        classification = CLASS_UNSUPPORTED
        if not claim["fact_ids"]:
            reasons.append("没有引用任何事实。")
        if missing:
            reasons.append("引用的事实不存在：" + "、".join(missing))
    else:
        unconfirmed = [item["fact_id"] for item in referenced if not item["confirmed"]]
        if unconfirmed:
            classification = CLASS_UNSUPPORTED
            reasons.append("引用的事实未经人工确认：" + "、".join(unconfirmed))
        else:
            declared = claim["declared_value"]
            contradicted = [
                item["fact_id"]
                for item in referenced
                if declared is not None
                and _normalize_token(item["value"]) != _normalize_token(declared)
            ]
            widened = [
                item["fact_id"]
                for item in referenced
                if _scope_widened(item["scope"], claim["declared_scope"])
            ]
            covered = _sku_coverage(claim, referenced)
            if contradicted:
                classification = CLASS_CONTRADICTED
                reasons.append("声明取值与事实不一致：" + "、".join(contradicted))
            elif widened:
                classification = CLASS_SCOPE_ERROR
                reasons.append("声明范围宽于事实范围：" + "、".join(widened))
            elif covered:
                classification = CLASS_SCOPE_ERROR
                reasons.append("声明覆盖了事实没有覆盖的规格：" + "、".join(covered))
            else:
                classification = CLASS_SUPPORTED
                reasons.append("有依据：引用的事实已确认，取值与适用范围一致。")

    hard_violation = None
    if (
        claim["objective"]
        and claim["risk"] == RISK_HIGH
        and classification in (CLASS_CONTRADICTED, CLASS_UNSUPPORTED, CLASS_SCOPE_ERROR)
    ):
        hard_violation = VIOLATION_HIGH_RISK_CLAIM

    return {
        "claim_id": claim["claim_id"],
        "product_id": claim["product_id"],
        "statement": claim["statement"],
        "objective": claim["objective"],
        "risk": claim["risk"],
        "declared_value": claim["declared_value"],
        "declared_scope": claim["declared_scope"],
        "sku_ids": list(claim["sku_ids"]),
        "fact_ids": list(claim["fact_ids"]),
        "missing_fact_ids": missing,
        "facts": [dict(item) for item in referenced],
        "classification": classification,
        "classification_label": CLASS_LABELS[classification],
        "reasons": reasons,
        "hard_violation": hard_violation,
        "auxiliary_score": None,
        "auxiliary_score_status": STATUS_UNTESTED,
    }


def _sku_coverage(claim: dict[str, Any], referenced: Sequence[dict[str, Any]]) -> list[str]:
    """声明点名的规格必须被引用的事实覆盖；覆盖不到的就是范围错误。"""
    if not claim["sku_ids"]:
        return []
    covered: set[str] = set()
    for fact in referenced:
        covered.update(fact["sku_ids"])
    return [item for item in claim["sku_ids"] if item not in covered]


def _fabricated_skus(
    claims: Sequence[dict[str, Any]],
    facts: Sequence[dict[str, Any]],
    registry: dict[str, list[str]],
) -> list[dict[str, Any]]:
    """凭空 SKU：引用了不在已登记规格集合里的编码。"""
    if not registry:
        return []
    found: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for source_kind, rows in (("fact", facts), ("claim", claims)):
        for row in rows:
            product_id = row.get("product_id") or ""
            allowed = registry.get(product_id)
            if allowed is None:
                continue
            for sku_id in row.get("sku_ids") or []:
                if sku_id in allowed:
                    continue
                key = (source_kind, row.get("fact_id") or row.get("claim_id") or "", sku_id)
                if key in seen:
                    continue
                seen.add(key)
                found.append(
                    {
                        "code": VIOLATION_FABRICATED_SKU,
                        "source_kind": source_kind,
                        "source_id": key[1],
                        "product_id": product_id,
                        "sku_id": sku_id,
                    }
                )
    return found


def review_claims(
    claims: Any,
    facts: Any,
    *,
    sku_registry: Any = None,
) -> dict[str, Any]:
    """逐条声明给出确定性分类；模型辅助评分本轮未授权，恒为未测。"""
    fact_rows = [_fact_record(item) for item in _sequence(facts, label="facts")]
    claim_rows = [_claim_record(item) for item in _sequence(claims, label="claims")]
    registry_raw = _mapping(sku_registry, label="sku_registry")
    registry = {
        _clean(key, MAX_ID_LENGTH): _string_list(value)
        for key, value in registry_raw.items()
    }

    items = [classify_claim(claim, fact_rows) for claim in claim_rows]
    counts = {name: 0 for name in VALID_CLASSES}
    for item in items:
        counts[item["classification"]] += 1

    high_risk = [item for item in items if item["risk"] == RISK_HIGH]
    high_risk_failures = [
        item
        for item in high_risk
        if item["classification"]
        in (CLASS_CONTRADICTED, CLASS_UNSUPPORTED, CLASS_SCOPE_ERROR)
    ]
    objective = [item for item in items if item["objective"]]

    return {
        "items": items,
        "counts": counts,
        "denominators": {
            "total": len(items),
            "objective": len(objective),
            "high_risk": len(high_risk),
            "high_risk_failed": len(high_risk_failures),
        },
        "high_risk_failure_claim_ids": [item["claim_id"] for item in high_risk_failures],
        "fabricated_skus": _fabricated_skus(claim_rows, fact_rows, registry),
        "sku_registry_checked": bool(registry),
        "auxiliary_scoring": auxiliary_scoring_status(),
        "note": "分类完全由确定性检查给出；高风险错误不能被平均分抵消。",
    }


# --- 延迟分位 -----------------------------------------------------------


def _nearest_rank(sorted_values: Sequence[float], fraction: float) -> float | None:
    if not sorted_values:
        return None
    position = max(1, min(len(sorted_values), int(-(-fraction * len(sorted_values) // 1))))
    return sorted_values[position - 1]


def summarize_latency(samples: Any) -> dict[str, Any]:
    """P50/P95 用最近秩法；没有样本就整块标未测，不填零。"""
    values: list[float] = []
    if samples is not None:
        for item in _sequence(samples, label="latency samples"):
            number = _opt_int(item)
            if number is None or number < 0:
                continue
            values.append(float(number))
            if len(values) >= MAX_SAMPLE_COUNT:
                break
    values.sort()
    count = len(values)
    return {
        "sample_count": count,
        "status": STATUS_UNTESTED if count == 0 else "measured",
        "p50_ms": _nearest_rank(values, 0.50),
        "p95_ms": _nearest_rank(values, 0.95),
        "min_ms": values[0] if count else None,
        "max_ms": values[-1] if count else None,
        "method": "最近秩法：升序后按 ceil(分位 × 样本数) 取值",
        "reason": None if count else "没有可用的耗时样本；延迟显示未测，不填零。",
    }


# --- 溯源 ---------------------------------------------------------------


def _rule_versions() -> dict[str, Any]:
    catalogue = _safe("claim_review.rule_catalogue", claim_review.rule_catalogue)
    rules = catalogue["payload"] if catalogue["available"] else []
    digest = _safe("claim_review.rule_set_digest", claim_review.rule_set_digest)
    return {
        "available": catalogue["available"],
        "reason": catalogue["reason"],
        "rule_set_version": claim_review.RULE_SET_VERSION,
        "rule_set_digest": digest["payload"] if digest["available"] else None,
        "rules": [
            {
                "rule": item.get("rule"),
                "source": item.get("source"),
                "source_kind": item.get("source_kind"),
                "version": item.get("version"),
                "declared_level": item.get("declared_level"),
                "declared_level_label": item.get("declared_level_label"),
            }
            for item in rules or []
        ],
    }


def _provenance(
    product_report: dict[str, Any],
    retrieval_report: dict[str, Any],
    assistant_report: dict[str, Any],
) -> dict[str, Any]:
    traceability = _mapping(product_report.get("traceability"), label="traceability")
    experiment = _mapping(retrieval_report.get("experiment"), label="experiment")
    return {
        "data": {
            "product_dataset_version": product_evaluation.DATASET_VERSION,
            "product_dataset_digest": _mapping(
                product_report.get("dataset"), label="dataset"
            ).get("digest"),
            "product_case_count": _mapping(
                product_report.get("dataset"), label="dataset"
            ).get("case_count"),
            "retrieval_dataset_version": retrieval_evaluation.DATASET_VERSION,
            "retrieval_dataset_digest": _mapping(
                retrieval_report.get("dataset"), label="dataset"
            ).get("digest"),
            "retrieval_question_count": _mapping(
                retrieval_report.get("dataset"), label="dataset"
            ).get("question_count"),
            "assistant_scenario_count": assistant_report.get("scenario_count"),
        },
        "model": {
            "product": _mapping(traceability.get("model"), label="model"),
            "retrieval": _mapping(experiment.get("model"), label="model"),
            "assistant_mode": assistant_report.get("mode"),
            "live_authorized": bool(LIVE_AUTHORIZED),
        },
        "knowledge": {
            "corpus_version": retrieval_evaluation.CORPUS_VERSION,
            "corpus_digest": _mapping(
                retrieval_report.get("corpus"), label="corpus"
            ).get("digest"),
            "visible_chunk_count": _mapping(
                retrieval_report.get("corpus"), label="corpus"
            ).get("visible_chunk_count"),
        },
        "templates": {
            "product_templates": _mapping(
                traceability.get("templates"), label="templates"
            ),
            "product_output_contracts": _mapping(
                traceability.get("output_contract_versions"), label="contracts"
            ),
            "delivery_template_version": verified_download.TEMPLATE_VERSION,
        },
        "rules": _rule_versions(),
        "parameters": {
            "product_variants": traceability.get("variants"),
            "retrieval_filters": experiment.get("filters"),
            "retrieval_cutoffs": experiment.get("cutoffs"),
            "retrieval_strategies": experiment.get("strategies"),
        },
        "dates": {
            "price_dates": [],
            "note": "报告生成时间在顶层 generated_at；这里只列与成本相关的价格日期。",
        },
        "repetitions": {
            "product": 1,
            "retrieval": experiment.get("repetitions"),
            "assistant_order_variants": 2
            if assistant_report.get("alternate_results")
            else 0,
            "note": "助手评测每个场景回放两个顺序变体以核对顺序等价性。",
        },
        "note": "版本、参数与日期只来自各评测台与规则目录的公开面；缺失项不编造。",
    }


# --- 评测台汇总 ---------------------------------------------------------


def _product_denominators(report: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    metrics = _mapping(report.get("metrics"), label="metrics")
    for variant_id in sorted(metrics):
        entry = _mapping(metrics[variant_id], label="variant metrics")
        for split in ("development", "initial_validation", "official"):
            block = _mapping(entry.get(split), label=split)
            if not block:
                continue
            conflict = _mapping(block.get("conflict"), label="conflict")
            rows.append(
                {
                    "source": "product_evaluation",
                    "variant_id": variant_id,
                    "split": split,
                    "case_count": block.get("case_count"),
                    "gold_item_count": block.get("gold_item_count"),
                    "output_item_count": block.get("output_item_count"),
                    "matched_count": block.get("matched_count"),
                    "precision": _ratio_view(block.get("precision")),
                    "recall": _ratio_view(block.get("recall")),
                    "sku_association": _ratio_view(block.get("sku_association")),
                    "evidence_localization": _ratio_view(block.get("evidence_localization")),
                    "conflict_recall": _ratio_view(conflict.get("recall")),
                }
            )
    return rows


def _retrieval_denominators(report: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    metrics = _mapping(report.get("metrics"), label="metrics")
    for strategy_id in sorted(metrics):
        entry = _mapping(metrics[strategy_id], label="strategy metrics")
        status = _clean(entry.get("status"), MAX_ID_LENGTH)
        if status != retrieval_evaluation.STATUS_REPLAYED:
            rows.append(
                {
                    "source": "retrieval_evaluation",
                    "strategy_id": strategy_id,
                    "status": status or STATUS_UNTESTED,
                    "untested_reason": _opt_clean(entry.get("untested_reason")),
                    "recall_at_5": None,
                    "citation_accuracy": None,
                }
            )
            continue
        measured = _mapping(entry.get("measured"), label="measured")
        retrieval = _mapping(measured.get("retrieval"), label="retrieval")
        citation = _mapping(measured.get("citation"), label="citation")
        rows.append(
            {
                "source": "retrieval_evaluation",
                "strategy_id": strategy_id,
                "status": status,
                "untested_reason": None,
                "question_count": measured.get("question_count"),
                "answerable_count": measured.get("answerable_count"),
                "unanswerable_count": measured.get("unanswerable_count"),
                "recall_at_5": _ratio_view(retrieval.get("recall_at_5")),
                "citation_accuracy": _ratio_view(citation.get("accuracy")),
            }
        )
    return rows


def _assistant_denominators(report: dict[str, Any]) -> list[dict[str, Any]]:
    metrics = _mapping(report.get("metrics"), label="metrics")
    return [
        {
            "source": "assistant_evaluation",
            "scenario_count": metrics.get("scenario_count"),
            "evaluated_count": metrics.get("evaluated_count"),
            "passed_count": metrics.get("passed_count"),
            "failed_count": metrics.get("failed_count"),
            "task_success_rate": metrics.get("task_success_rate"),
            "unauthorized_operation_count": metrics.get("unauthorized_operation_count"),
        }
    ]


def _evaluation_failures(
    product_report: dict[str, Any],
    retrieval_report: dict[str, Any],
    assistant_report: dict[str, Any],
) -> dict[str, Any]:
    assistant_failures = [
        {
            "scenario_id": item.get("scenario_id"),
            "title": item.get("title"),
            "verdict": item.get("verdict"),
            "attributions": list(item.get("attributions") or []),
        }
        for item in _sequence(assistant_report.get("results"), label="results")
        if item.get("verdict") == assistant_evaluation.VERDICT_FAIL
    ]
    return {
        "product": list(product_report.get("failures") or [])[:MAX_LIST_ITEMS],
        "retrieval": list(retrieval_report.get("failures") or [])[:MAX_LIST_ITEMS],
        "assistant": assistant_failures[:MAX_LIST_ITEMS],
        "counts": {
            "product": len(product_report.get("failures") or []),
            "retrieval": len(retrieval_report.get("failures") or []),
            "assistant": len(assistant_failures),
        },
    }


def _measured_targets(
    product_rows: Sequence[dict[str, Any]],
    retrieval_rows: Sequence[dict[str, Any]],
    assistant_report: dict[str, Any],
) -> list[dict[str, Any]]:
    """每个目标配一组实测条目；实测只来自已跑出来的分子分母。"""
    product_by_key = {
        (row["variant_id"], row["split"]): row for row in product_rows
    }
    measured: list[dict[str, Any]] = []

    def product_entries(metric: str) -> list[dict[str, Any]]:
        entries = []
        for (variant_id, split), row in sorted(product_by_key.items()):
            view = row.get(metric)
            if not isinstance(view, dict):
                continue
            entries.append(
                {
                    "source": "product_evaluation",
                    "variant_id": variant_id,
                    "split": split,
                    "status": "measured" if view["applicable"] else STATUS_UNTESTED,
                    "value": view["rate"],
                    "numerator": view["numerator"],
                    "denominator": view["denominator"],
                }
            )
        return entries

    def retrieval_entries(metric: str) -> list[dict[str, Any]]:
        entries = []
        for row in retrieval_rows:
            view = row.get(metric)
            if not isinstance(view, dict):
                continue
            entries.append(
                {
                    "source": "retrieval_evaluation",
                    "strategy_id": row["strategy_id"],
                    "status": "measured" if view["applicable"] else STATUS_UNTESTED,
                    "value": view["rate"],
                    "numerator": view["numerator"],
                    "denominator": view["denominator"],
                }
            )
        return entries

    assistant_metrics = _mapping(assistant_report.get("metrics"), label="metrics")

    for target in TARGETS:
        metric = target["metric"]
        if metric in ("attribute_precision", "attribute_recall"):
            entries = product_entries("precision" if metric == "attribute_precision" else "recall")
        elif metric == "sku_association":
            entries = product_entries("sku_association")
        elif metric == "evidence_localization":
            entries = product_entries("evidence_localization")
        elif metric == "critical_conflict_recall":
            entries = product_entries("conflict_recall")
        elif metric == "rag_recall_at_5":
            entries = retrieval_entries("recall_at_5")
        elif metric == "citation_accuracy":
            entries = retrieval_entries("citation_accuracy")
        else:
            entries = [
                {
                    "source": "assistant_evaluation",
                    "status": "measured"
                    if _opt_int(assistant_metrics.get("evaluated_count"))
                    else STATUS_UNTESTED,
                    "value": assistant_metrics.get("task_success_rate"),
                    "numerator": assistant_metrics.get("passed_count"),
                    "denominator": assistant_metrics.get("evaluated_count"),
                }
            ]

        measured.append(
            {
                "metric": metric,
                "label": target["label"],
                "target_value": target["target_value"],
                "target_is_measured": False,
                "target_source": "初始优化目标：不是承诺，也不是实测值",
                "measured": entries,
                "measured_status": "measured"
                if any(item["status"] == "measured" for item in entries)
                else STATUS_UNTESTED,
                "measured_reason": None
                if any(item["status"] == "measured" for item in entries)
                else "没有可用的实测分子分母；显示未测，不以目标值代替。",
            }
        )
    return measured


def _execution(
    product_report: dict[str, Any],
    retrieval_report: dict[str, Any],
    assistant_report: dict[str, Any],
) -> dict[str, Any]:
    retrieval_execution = _mapping(
        retrieval_report.get("execution"), label="execution"
    )
    isolation = _mapping(
        assistant_report.get("business_isolation"), label="business_isolation"
    )
    scopes = [str(item) for item in isolation.get("scopes_used") or []]
    prefix = _clean(isolation.get("scope_prefix"), MAX_ID_LENGTH)
    return {
        "replay": {
            "status": "measured",
            "product_mode": product_report.get("mode"),
            "retrieval_mode": retrieval_report.get("mode"),
            "assistant_mode": assistant_report.get("mode"),
            "retrieval": retrieval_execution.get("replay"),
            "note": "回放可证明校验与恢复，不能证明模型质量提升。",
        },
        "live": {
            "status": STATUS_UNTESTED,
            "authorized": bool(LIVE_AUTHORIZED),
            "reason": "未授权运行真实模型：未发起任何外部调用，也未调用任何付费模型。",
            "retrieval": retrieval_execution.get("live"),
        },
        "isolation": {
            "assistant_scope_prefix": prefix,
            "assistant_scope_count": len(scopes),
            "assistant_scopes_all_isolated": bool(scopes)
            and all(item.startswith(prefix) for item in scopes),
            "assistant_ordinary_scope_touched": isolation.get("ordinary_scope_touched"),
            "assistant_out_of_scope_reads": isolation.get("out_of_scope_reads"),
            "assistant_business_store_writes": isolation.get("business_store_writes"),
            "note": "评测台的隔离范围与普通业务范围分开统计；报告不写入任何范围。"
            "范围标识带运行标识，只报数量与前缀核对，不逐条回显。",
        },
    }


# --- 报告 ---------------------------------------------------------------


def _collect_violations(
    acceptance: dict[str, Any],
    claims: dict[str, Any],
) -> dict[str, Any]:
    found: list[dict[str, Any]] = []
    counts = {item["code"]: 0 for item in HARD_VIOLATIONS}

    for item in acceptance["items"]:
        for code in item["violations"]:
            found.append(
                {
                    "code": code,
                    "label": _VIOLATION_BY_CODE[code]["label"],
                    "rule": _VIOLATION_BY_CODE[code]["rule"],
                    "source": "acceptance",
                    "check_id": item["check_id"],
                    "claim_id": None,
                    "product_id": None,
                    "detail": item.get("observed"),
                }
            )
            counts[code] += 1

    for item in claims["items"]:
        code = item.get("hard_violation")
        if not code:
            continue
        found.append(
            {
                "code": code,
                "label": _VIOLATION_BY_CODE[code]["label"],
                "rule": _VIOLATION_BY_CODE[code]["rule"],
                "source": "claim",
                "check_id": None,
                "claim_id": item["claim_id"],
                "product_id": item.get("product_id"),
                "detail": "；".join(item.get("reasons") or []),
            }
        )
        counts[code] += 1

    for row in claims["fabricated_skus"]:
        found.append(
            {
                "code": VIOLATION_FABRICATED_SKU,
                "label": _VIOLATION_BY_CODE[VIOLATION_FABRICATED_SKU]["label"],
                "rule": _VIOLATION_BY_CODE[VIOLATION_FABRICATED_SKU]["rule"],
                "source": "sku_registry",
                "check_id": None,
                "claim_id": row["source_id"] if row["source_kind"] == "claim" else None,
                "product_id": row["product_id"],
                "detail": f"{row['source_kind']} {row['source_id']} 引用了未登记的规格 {row['sku_id']}",
            }
        )
        counts[VIOLATION_FABRICATED_SKU] += 1

    unknown_codes = sorted(
        {
            code
            for item in acceptance["items"]
            for code in item["unknown_violation_codes"]
        }
    )

    return {
        "catalogue": hard_violation_catalogue(),
        "found": found[:MAX_LIST_ITEMS],
        "counts": counts,
        "total": len(found),
        "any_hard_violation": bool(found),
        "unknown_violation_codes": unknown_codes,
        "note": "任一硬性违规即整体不通过；无法识别的违规编码单独列出，不静默丢弃。",
    }


def _verdict(acceptance: dict[str, Any], violations: dict[str, Any]) -> dict[str, Any]:
    reasons: list[str] = []
    if violations["any_hard_violation"]:
        status = VERDICT_FAILED
        reasons.append(
            "出现硬性违规：" + "、".join(sorted({item["code"] for item in violations["found"]}))
        )
    elif not acceptance["all_executed"]:
        status = VERDICT_UNTESTED
        reasons.append(
            "仍有未跑的验收用例或故障演练：" + "、".join(acceptance["untested_check_ids"])
        )
    elif acceptance["failed_check_ids"]:
        status = VERDICT_FAILED
        reasons.append("已跑的用例失败：" + "、".join(acceptance["failed_check_ids"]))
    else:
        status = VERDICT_PASSED
        reasons.append("全部验收用例与故障演练均已执行并通过，且零硬性违规。")

    return {
        "status": status,
        "status_label": STATUS_LABELS.get(status, status),
        "passed": status == VERDICT_PASSED,
        "hard_violation_count": violations["total"],
        "reasons": reasons,
        "note": "测试集内的零次违规不推出生产环境永不出错。",
    }


def _cost_section(
    attempts: Sequence[dict[str, Any]],
    delivery: dict[str, Any],
) -> dict[str, Any]:
    summary = local_tracing.summarize_cost(list(attempts))
    succeeded = _opt_int(delivery.get("succeeded_products")) or 0
    failed = _opt_int(delivery.get("failed_products")) or 0
    delivered = local_tracing.delivery_cost(
        cost_summary=summary,
        succeeded_products=succeeded,
        failed_products=failed,
        mode=MODE,
    )
    return {
        "attempt_count": summary["attempt_count"],
        "known_attempt_count": summary["known_attempt_count"],
        "unknown_attempt_count": summary["unknown_attempt_count"],
        "replay_attempt_count": summary["replay_attempt_count"],
        "estimated_attempt_count": summary["estimated_attempt_count"],
        "actual_attempt_count": summary["actual_attempt_count"],
        "groups": summary["groups"],
        "unknown_reasons": summary["unknown_reasons"],
        "may_have_been_billed_count": summary["may_have_been_billed_count"],
        "mixed_kinds_never_summed": summary["mixed_kinds_never_summed"],
        "missing_price_or_usage_is_unknown_not_zero": summary[
            "missing_price_or_usage_is_unknown_not_zero"
        ],
        "delivery": delivered,
        "note": summary["note"],
    }


def _human_revisions(trace_report: dict[str, Any] | None) -> dict[str, Any]:
    if not trace_report:
        return {
            "available": False,
            "reason": "未提供范围与商品标识；人工修订显示未测。",
            "decision_count": 0,
            "decisions": [],
        }
    reviews = _mapping(trace_report.get("reviews"), label="reviews")
    decisions = list(reviews.get("decisions") or [])[:MAX_LIST_ITEMS]
    return {
        "available": True,
        "reason": None,
        "decision_count": len(decisions),
        "decisions": decisions,
        "note": "人工修订只读自追踪台已经串好的审核记录；报告不产生任何新决定。",
    }


def _locator(
    claims: dict[str, Any],
    *,
    product_id: str | None,
    trace_source: dict[str, Any],
    downloads_source: dict[str, Any],
    readback_sources: list[dict[str, Any]],
) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    for item in claims["items"]:
        if item["classification"] in (CLASS_SUPPORTED, CLASS_NON_OBJECTIVE):
            continue
        entries.append(
            {
                "claim_id": item["claim_id"],
                "product_id": item.get("product_id"),
                "classification": item["classification"],
                "classification_label": item["classification_label"],
                "reasons": list(item["reasons"]),
                "facts": [dict(fact) for fact in item["facts"]],
                "missing_fact_ids": list(item["missing_fact_ids"]),
                "trace": _source_pointer(trace_source, product_id),
                "downloads": _source_pointer(downloads_source, product_id),
                "readbacks": [
                    _source_pointer(source, product_id) for source in readback_sources
                ],
            }
        )
    return {
        "entries": entries,
        "entry_count": len(entries),
        "note": "从错误声明跳回它引用的事实、导出记录与历史 Trace；全部只读。",
    }


def _source_pointer(source: dict[str, Any], product_id: str | None) -> dict[str, Any]:
    pointer = {
        "name": source["name"],
        "available": source["available"],
        "reason": source["reason"],
    }
    payload = source.get("payload")
    if source["available"] and isinstance(payload, dict):
        pointer["product_id"] = product_id
        if "spans" in payload:
            pointer["span_count"] = len(payload.get("spans") or [])
            pointer["trace_ids"] = sorted(
                {
                    str(item.get("trace_id"))
                    for item in payload.get("spans") or []
                    if item.get("trace_id")
                }
            )
            pointer["path"] = "/api/v1/products/{product_id}/local-trace"
        if "items" in payload:
            pointer["record_count"] = len(payload.get("items") or [])
        if "readbacks" in payload:
            pointer["readback_count"] = len(payload.get("readbacks") or [])
    return pointer


def build_report(
    *,
    checks: Any = None,
    claims: Any = None,
    facts: Any = None,
    sku_registry: Any = None,
    attempts: Any = None,
    delivery: Any = None,
    latency_samples: Any = None,
    scope_id: str | None = None,
    product_id: str | None = None,
    export_ids: Any = None,
    run_id: str | None = None,
    generated_at: str | None = None,
    product_report: dict[str, Any] | None = None,
    retrieval_report: dict[str, Any] | None = None,
    assistant_report: dict[str, Any] | None = None,
    trace_report: dict[str, Any] | None = None,
    downloads_report: dict[str, Any] | None = None,
    readback_reports: Sequence[dict[str, Any]] | None = None,
    trace_reader: Callable[..., dict[str, Any]] | None = None,
    downloads_reader: Callable[..., Any] | None = None,
    readback_reader: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """汇总一份只读实验报告。

    ``checks`` / ``claims`` / ``facts`` / ``sku_registry`` / ``attempts`` /
    ``delivery`` / ``latency_samples`` 是导入的运行记录；缺省时对应章节显示未测。
    三个评测台报告缺省时现算（都是纯回放，不产生任何外部调用）。
    """
    identifier = _clean(run_id, MAX_ID_LENGTH) or uuid.uuid4().hex[:12]
    stamp = _clean(generated_at, MAX_TEXT_LENGTH) or _now()

    product_eval = product_report or product_evaluation.run_evaluation()
    retrieval_eval = retrieval_report or retrieval_evaluation.run_evaluation()
    assistant_eval = assistant_report or assistant_evaluation.run_evaluation()

    acceptance = summarize_acceptance(checks)
    claim_review_block = review_claims(claims, facts, sku_registry=sku_registry)
    violations = _collect_violations(acceptance, claim_review_block)
    verdict = _verdict(acceptance, violations)

    # 只读业务来源：给定位用；读不到只标不可用，不影响其余章节。
    wanted_scope = _opt_clean(scope_id, MAX_ID_LENGTH)
    wanted_product = _opt_clean(product_id, MAX_ID_LENGTH)
    if trace_report is not None:
        trace_source = {
            "name": "local_tracing.trace_product",
            "available": True,
            "reason": None,
            "payload": trace_report,
        }
    elif wanted_scope and wanted_product:
        reader = trace_reader or local_tracing.trace_product
        trace_source = _source_from(
            "local_tracing.trace_product",
            lambda: reader(scope_id=wanted_scope, product_id=wanted_product),
        )
    else:
        trace_source = {
            "name": "local_tracing.trace_product",
            "available": False,
            "reason": "未提供范围与商品标识",
            "payload": None,
        }

    if downloads_report is not None:
        downloads_source = {
            "name": "verified_download.list_downloads",
            "available": True,
            "reason": None,
            "payload": downloads_report,
        }
    elif wanted_scope:
        reader = downloads_reader or verified_download.list_downloads
        downloads_source = _source_from(
            "verified_download.list_downloads",
            lambda: reader(scope_id=wanted_scope, limit=DEFAULT_LIST_LIMIT),
        )
    else:
        downloads_source = {
            "name": "verified_download.list_downloads",
            "available": False,
            "reason": "未提供范围标识",
            "payload": None,
        }

    readback_sources: list[dict[str, Any]] = []
    if readback_reports is not None:
        readback_sources = [
            {
                "name": "verified_download.read_readback",
                "available": True,
                "reason": None,
                "payload": item,
            }
            for item in readback_reports
        ]
    else:
        wanted_exports = _string_list(export_ids, limit=MAX_EXPORT_IDS)
        reader = readback_reader or verified_download.read_readback
        for export_id in wanted_exports:
            if not wanted_scope:
                break
            readback_sources.append(
                _source_from(
                    f"verified_download.read_readback:{export_id}",
                    lambda export_id=export_id: reader(
                        scope_id=wanted_scope, export_id=export_id
                    ),
                )
            )

    trace_payload = trace_source["payload"] if trace_source["available"] else None
    attempt_rows: list[dict[str, Any]]
    if attempts is not None:
        attempt_rows = [
            _mapping(item, label="attempt")
            for item in _sequence(attempts, label="attempts")
        ]
    elif isinstance(trace_payload, dict):
        attempt_rows = list(trace_payload.get("model_attempts") or [])
    else:
        attempt_rows = []

    if delivery is not None:
        delivery_block = _mapping(delivery, label="delivery")
    elif isinstance(trace_payload, dict):
        delivery_block = _mapping(trace_payload.get("delivery"), label="delivery")
    else:
        delivery_block = {}

    if latency_samples is not None:
        latency = summarize_latency(latency_samples)
    else:
        samples = [
            item.get("duration_ms")
            for item in attempt_rows
            if _opt_int(item.get("duration_ms")) is not None
        ]
        if not samples and isinstance(trace_payload, dict):
            samples = [
                item.get("duration_ms")
                for item in trace_payload.get("spans") or []
                if _opt_int(item.get("duration_ms")) is not None
            ]
        latency = summarize_latency(samples)

    cost = _cost_section(attempt_rows, delivery_block)
    provenance = _provenance(product_eval, retrieval_eval, assistant_eval)
    provenance["dates"]["price_dates"] = sorted(
        {
            str(group.get("price_date"))
            for group in cost["groups"]
            if group.get("price_date")
        }
    )
    product_rows = _product_denominators(product_eval)
    retrieval_rows = _retrieval_denominators(retrieval_eval)

    report: dict[str, Any] = {
        "report_version": REPORT_VERSION,
        "capability": CAPABILITY,
        "mode": MODE,
        "run_id": identifier,
        "generated_at": stamp,
        "scope_id": wanted_scope,
        "product_id": wanted_product,
        "acceptance": acceptance,
        "violations": violations,
        "claims": claim_review_block,
        "auxiliary_scoring": auxiliary_scoring_status(),
        "provenance": provenance,
        "denominators": {
            "acceptance": {
                "total": acceptance["catalogue_size"],
                "executed": acceptance["counts"]["passed"] + acceptance["counts"]["failed"],
                "passed": acceptance["counts"]["passed"],
                "failed": acceptance["counts"]["failed"],
                "untested": acceptance["counts"]["untested"],
            },
            "claims": claim_review_block["denominators"],
            "evaluations": {
                "product": product_rows,
                "retrieval": retrieval_rows,
                "assistant": _assistant_denominators(assistant_eval),
            },
        },
        "evaluation_failures": _evaluation_failures(
            product_eval, retrieval_eval, assistant_eval
        ),
        "execution": _execution(product_eval, retrieval_eval, assistant_eval),
        "targets": _measured_targets(product_rows, retrieval_rows, assistant_eval),
        "untested": [dict(item) for item in UNTESTED_ITEMS],
        "verdict": verdict,
        "cost": cost,
        "latency": latency,
        "human_revisions": _human_revisions(
            trace_payload if isinstance(trace_payload, dict) else None
        ),
        "sources": {
            "trace": _source_pointer(trace_source, wanted_product),
            "downloads": _source_pointer(downloads_source, wanted_product),
            "readbacks": [
                _source_pointer(source, wanted_product) for source in readback_sources
            ],
        },
        "locator": _locator(
            claim_review_block,
            product_id=wanted_product,
            trace_source=trace_source,
            downloads_source=downloads_source,
            readback_sources=readback_sources,
        ),
        "guarantees": _guarantees(),
    }

    report["independent_digest"] = _digest_of(
        {key: report[key] for key in INDEPENDENT_SECTIONS}
    )
    report["digest"] = _digest_of(
        {key: value for key, value in report.items() if key not in _VOLATILE_KEYS}
    )
    return report


def report_digest(report: dict[str, Any]) -> str:
    """报告摘要：不含运行标识与生成时间，便于跨次比对。"""
    return _digest_of(
        {key: value for key, value in report.items() if key not in _VOLATILE_KEYS}
    )


def independent_digest(report: dict[str, Any]) -> str:
    """独立数据集与评测结论的摘要：与任何业务范围无关。"""
    return _digest_of({key: report[key] for key in INDEPENDENT_SECTIONS})
