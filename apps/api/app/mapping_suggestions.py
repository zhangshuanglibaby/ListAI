"""表头映射建议：只走内置回放，不联网、不写库。

本模块只做三件事：按能力、样本、模板版本与输出契约版本匹配内置夹具；
把夹具产出的原始建议按三类规则拒绝；把通过的建议补齐列号、来源与置信不足标记。

模块不读取也不写入任何存储，不创建或修改任何商品与映射模板。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from . import mapping

CAPABILITY = "table_header_mapping"
REPLAY_MODE = "replay"
REPLAY_MODEL_ID = "replay-fixture:table-header-mapping-v1"

FIXTURE_SAMPLE_ID = "devflow-suggest-sample"
INVALID_SAMPLE_ID = "devflow-suggest-invalid"
FIXTURE_TEMPLATE_VERSION = "table-header-mapping-v1"
FIXTURE_OUTPUT_CONTRACT_VERSION = "mapping-suggestion-v1"

# 置信不足阈值：低于该值时 low_confidence 必须为 true。
CONFIDENCE_THRESHOLD = 0.6

AI_SOURCE = "ai"

UNKNOWN_COLUMN_CODE = "SUGGESTION_UNKNOWN_COLUMN"
UNKNOWN_FIELD_CODE = "SUGGESTION_UNKNOWN_FIELD"
PRICE_MISUSE_CODE = "INVALID_PRICE_MAPPING"

REPLAY_MISS_CODE = "REPLAY_MISS"
REPLAY_MISS_OPTIONS: tuple[str, ...] = ("reselect_sample", "stop")
OUTPUT_INVALID_CODE = "OUTPUT_INVALID"

STATUS_SUCCEEDED = "succeeded"

SUGGESTION_FIELDS: tuple[str, ...] = (
    "column",
    "raw_header",
    "target_field",
    "confidence",
    "low_confidence",
    "source",
    "confirmed",
)

# 命中夹具时模型给出的原始建议：既包含可接受的建议，也包含必须被拒绝的建议。
# 条目只承载列名与字段关系，不夹带任何单元格原始值。
FIXTURE_RAW_SUGGESTIONS: tuple[dict[str, Any], ...] = (
    {"raw_header": "货品色号", "target_field": "option_color", "confidence": 0.82},
    {"raw_header": "库存数", "target_field": "stock_quantity", "confidence": 0.45},
    {"raw_header": "拿货价", "target_field": "retail_price_usd", "confidence": 0.91},
    {"raw_header": "虚构列名", "target_field": "option_size", "confidence": 0.77},
    {"raw_header": "库存数", "target_field": "custom_field", "confidence": 0.66},
)

# 输出无效样本：夹具输出结构不合格，必须整体拒绝，不得返回残缺结果。
INVALID_RAW_OUTPUT: dict[str, Any] = {"suggestions": "not-a-list"}

_RAW_ITEM_KEYS = {"raw_header", "target_field", "confidence"}


@dataclass(frozen=True)
class SuggestionOutcome:
    """一次建议请求的完整结果：HTTP 状态码、响应体与是否成功。"""

    status_code: int
    body: dict[str, Any]
    succeeded: bool


def _fixture_match(
    capability: str,
    sample_id: str,
    template_version: str,
    output_contract_version: str,
) -> bool:
    return (
        capability == CAPABILITY
        and sample_id in (FIXTURE_SAMPLE_ID, INVALID_SAMPLE_ID)
        and template_version == FIXTURE_TEMPLATE_VERSION
        and output_contract_version == FIXTURE_OUTPUT_CONTRACT_VERSION
    )


def _is_confidence(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    number = float(value)
    return number == number and number not in (float("inf"), float("-inf"))


def _validate_raw_output(payload: Any) -> list[dict[str, Any]] | None:
    """校验夹具输出结构；不合格返回 None，调用方不得返回残缺结果。"""
    if not isinstance(payload, dict):
        return None
    if set(payload.keys()) != {"suggestions"}:
        return None
    items = payload.get("suggestions")
    if not isinstance(items, list) or not items:
        return None
    normalized: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            return None
        # 只允许列名、字段与置信度：任何多余内容都视为不合格。
        if set(item.keys()) != _RAW_ITEM_KEYS:
            return None
        raw_header = item.get("raw_header")
        target_field = item.get("target_field")
        confidence = item.get("confidence")
        if not isinstance(raw_header, str) or not raw_header.strip():
            return None
        if target_field is not None and not isinstance(target_field, str):
            return None
        if not _is_confidence(confidence):
            return None
        normalized.append(
            {
                "raw_header": raw_header,
                "target_field": target_field,
                "confidence": float(confidence),
            }
        )
    return normalized


def _price_misuse(raw_header: str, target_field: str | None) -> bool:
    """采购价来源列只能映射到采购价字段，其他列不得映射到采购价字段。"""
    if target_field is None:
        return False
    if raw_header.strip() == mapping.PRICE_SOURCE_HEADER:
        return target_field != mapping.PRICE_TARGET_FIELD
    return target_field == mapping.PRICE_TARGET_FIELD


def _rejection(
    raw_header: str, target_field: str | None, known_headers: set[str]
) -> tuple[str, str] | None:
    """按越界字段、采购价误用、虚构列三类判定拒绝原因。

    判定顺序固定：越界字段与采购价误用只取决于建议本身，虚构列取决于本次预览，
    因此三类拒绝码不会因为预览里有没有某一列而互相冒充。
    """
    if target_field is not None and target_field not in mapping.STANDARD_FIELDS:
        return UNKNOWN_FIELD_CODE, "目标字段不在标准字段白名单内"
    if _price_misuse(raw_header, target_field):
        return PRICE_MISUSE_CODE, "采购价列与目标字段不匹配"
    if raw_header not in known_headers:
        return UNKNOWN_COLUMN_CODE, "原始表头不在本次预览中"
    return None


def _eligible_columns(
    columns: list[dict[str, Any]],
    decisions: dict[tuple[int, int], dict[str, Any]],
) -> list[dict[str, Any]]:
    """本次预览中判定为未识别的列，按工作表与列顺序排列。"""
    eligible: list[dict[str, Any]] = []
    for column in columns:
        key = (column["sheet_index"], column["column"])
        decision = decisions.get(key, {})
        if decision.get("decision") == mapping.DECISION_UNRECOGNIZED:
            eligible.append(column)
    return eligible


def run_replay(
    *,
    capability: str,
    sample_id: str,
    template_version: str,
    output_contract_version: str,
    columns: list[dict[str, Any]],
    decisions: dict[tuple[int, int], dict[str, Any]],
) -> SuggestionOutcome:
    """匹配内置夹具并把原始建议整理成契约要求的响应体。

    `columns` 是本次预览的原始表头列，`decisions` 是本次预览逐列的判定；
    只有判定为 unrecognized 的列才允许出现在 suggestions 中。
    """
    if not _fixture_match(
        capability, sample_id, template_version, output_contract_version
    ):
        return SuggestionOutcome(
            409,
            {
                "code": REPLAY_MISS_CODE,
                "message": "没有匹配的回放夹具，请更换样本或停止",
                "options": list(REPLAY_MISS_OPTIONS),
            },
            False,
        )

    raw_payload = (
        INVALID_RAW_OUTPUT
        if sample_id == INVALID_SAMPLE_ID
        else {"suggestions": [dict(item) for item in FIXTURE_RAW_SUGGESTIONS]}
    )
    raw_items = _validate_raw_output(raw_payload)
    if raw_items is None:
        return SuggestionOutcome(
            502,
            {
                "code": OUTPUT_INVALID_CODE,
                "message": "建议输出不符合契约，已整体丢弃",
            },
            False,
        )

    known_headers = {
        column["raw_header"]
        for column in columns
        if isinstance(column.get("raw_header"), str)
    }
    eligible = _eligible_columns(columns, decisions)
    eligible_by_header: dict[str, list[dict[str, Any]]] = {}
    for column in eligible:
        eligible_by_header.setdefault(column["raw_header"], []).append(column)

    suggestions: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    taken: set[tuple[int, int]] = set()
    for item in raw_items:
        raw_header = item["raw_header"]
        target_field = item["target_field"]
        rejection = _rejection(raw_header, target_field, known_headers)
        if rejection is not None:
            code, message = rejection
            rejected.append({"raw_header": raw_header, "code": code, "message": message})
            continue
        candidates = eligible_by_header.get(raw_header, [])
        if not candidates:
            # 已由规则、已确认模板或人工决定的列不给建议，也不计入拒绝项。
            continue
        column = candidates[0]
        key = (column["sheet_index"], column["column"])
        if key in taken:
            continue
        taken.add(key)
        confidence = item["confidence"]
        suggestions.append(
            {
                "column": int(column["column"]),
                "raw_header": column["raw_header"],
                "target_field": target_field,
                "confidence": confidence,
                "low_confidence": confidence < CONFIDENCE_THRESHOLD,
                "source": AI_SOURCE,
                "confirmed": False,
            }
        )

    sent_columns = list(dict.fromkeys(column["raw_header"] for column in eligible))
    body: dict[str, Any] = {
        "suggestion_id": f"sug-{uuid.uuid4().hex}",
        "mode": REPLAY_MODE,
        "model": REPLAY_MODEL_ID,
        "status": STATUS_SUCCEEDED,
        "suggestions": suggestions,
        "rejected": rejected,
        "input_summary": {
            "columns": list(sent_columns),
            "sample_columns": list(sent_columns),
        },
    }
    return SuggestionOutcome(200, body, True)
