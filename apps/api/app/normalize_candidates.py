"""统一属性单位、口径与规格范围（任务 18）：只走内置回放，不联网、不调用付费模型。

本模块只做六件事：
- 把本次资料（描述、完整规格表）与可选的规格参数表图片组装成输入，并显式带上全部在册规格；
- 按样本、模板版本、输出契约版本与输入摘要匹配内置夹具，未命中一律 REPLAY_MISS；
- 校验夹具输出结构（不合格整体丢弃），再逐条核对证据：文本与表格必须能在本次资料上解析，
  图片只给区域与摘录、没有可信坐标时不伪造框选；无法定位的结果一律拒绝；
- 按模板校验类型、枚举与单位：把等价单位换算到规范单位，保留原值与换算精度，
  无法换算或不合模板的值单列，绝不并入任何规范分组；
- 区分织物类型与纤维成分、净重与包装重量与毛重：含义或口径不同的候选永不合并；
- 按款式、规格子集、具体 SKU 或未知范围分组：范围未知的候选自成一组、适用集合为空，
  绝不因此把未知范围扩大到整款或任何规格。

模块不读取也不写入任何存储，不创建或修改任何商品、SKU、价格、任务或审核记录，
不生成、返回或依赖任何外部地址。分组完全由本次候选集合确定性推导：
重复调用得到同样的分组与同样的证据数量，不会累加任何证据。
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from . import text_candidates

CAPABILITY = "conflict_analysis"
REPLAY_MODE = "replay"
NORMALIZE_ROLE = "normalization"
# 观察值来自内置回放夹具；分组与换算本身是确定性业务规则，不调用任何模型。
REPLAY_MODEL_ID: str | None = None
MODEL_DISPLAY_NAME: str | None = None

COMPLETE_SAMPLE_ID = "devflow-normalize-complete"
UNKNOWN_SAMPLE_ID = "devflow-normalize-unknown"
INVALID_SAMPLE_ID = "devflow-normalize-invalid"
FIXTURE_SAMPLE_IDS: tuple[str, ...] = (
    COMPLETE_SAMPLE_ID,
    UNKNOWN_SAMPLE_ID,
    INVALID_SAMPLE_ID,
)

FIXTURE_TEMPLATE_VERSION = "normalize-candidates-v1"
FIXTURE_OUTPUT_CONTRACT_VERSION = "normalize-candidate-v1"

# --- 来源 ---------------------------------------------------------------

SOURCE_DESCRIPTION = "description_text"
SOURCE_SPEC_TABLE = "spec_table"
SOURCE_IMAGE = "image"
SOURCE_KINDS: tuple[str, ...] = (SOURCE_DESCRIPTION, SOURCE_SPEC_TABLE, SOURCE_IMAGE)

# --- 适用范围 -----------------------------------------------------------

SCOPE_PRODUCT = "product"
SCOPE_SKU = "sku"
SCOPE_UNKNOWN = "unknown"
ALLOWED_SCOPES: tuple[str, ...] = (SCOPE_PRODUCT, SCOPE_SKU, SCOPE_UNKNOWN)
# 规格子集只能由分组推导出来，任何来源都不能直接声明。
SCOPE_SKU_SUBSET = "sku_subset"

SCOPE_LABELS: dict[str, str] = {
    SCOPE_PRODUCT: "整款",
    SCOPE_SKU_SUBSET: "规格子集",
    SCOPE_SKU: "具体规格",
    SCOPE_UNKNOWN: "范围未知",
}

# --- 口径 ---------------------------------------------------------------

CALIBER_NET = "net"
CALIBER_PACKAGING = "packaging"
CALIBER_GROSS = "gross"
CALIBER_UNKNOWN = "unknown"
CALIBER_NOT_APPLICABLE = "not_applicable"
CALIBER_LABELS: dict[str, str] = {
    CALIBER_NET: "净重",
    CALIBER_PACKAGING: "包装重量",
    CALIBER_GROSS: "毛重",
    CALIBER_UNKNOWN: "口径未知",
    CALIBER_NOT_APPLICABLE: "该属性无口径",
}

_CALIBER_ALIASES: dict[str, str] = {
    "净重": CALIBER_NET,
    "净含量": CALIBER_NET,
    "去包装重量": CALIBER_NET,
    "net": CALIBER_NET,
    "net weight": CALIBER_NET,
    "包装重量": CALIBER_PACKAGING,
    "包装重": CALIBER_PACKAGING,
    "包装": CALIBER_PACKAGING,
    "packaging": CALIBER_PACKAGING,
    "packaging weight": CALIBER_PACKAGING,
    "毛重": CALIBER_GROSS,
    "含包装重量": CALIBER_GROSS,
    "gross": CALIBER_GROSS,
    "gross weight": CALIBER_GROSS,
}

# --- 含义（织物类型与纤维成分是两件事） --------------------------------

MEANING_FABRIC_TYPE = "fabric_type"
MEANING_FIBER_COMPOSITION = "fiber_composition"
MEANING_WEIGHT = "weight"
MEANING_CAPACITY = "capacity"
MEANING_LENGTH = "length"

# 资料里常见的笼统属性名：必须按取值判定含义，判不出来就单列，不得并入任一分组。
DECLARED_MATERIAL = "material"

ALLOWED_ATTRIBUTES: tuple[str, ...] = (
    MEANING_CAPACITY,
    MEANING_WEIGHT,
    MEANING_LENGTH,
    MEANING_FABRIC_TYPE,
    MEANING_FIBER_COMPOSITION,
    DECLARED_MATERIAL,
)

_FIBER_KEYWORDS: tuple[str, ...] = ("纤维", "成分", "含量")
_PERCENT_RE = re.compile(r"\d+(?:\.\d+)?\s*%")

# --- 模板 ---------------------------------------------------------------

KIND_NUMERIC = "numeric"
KIND_ENUM = "enum"
KIND_TEXT = "text"

# 换算结果统一量化到 6 位小数；量化是否改变精确值会如实记录为 rounded。
CONVERSION_PRECISION = Decimal("0.000001")
CONVERSION_PRECISION_TEXT = "0.000001"

_NUMBER_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")


@dataclass(frozen=True)
class AttributeTemplate:
    """一项属性的含义、取值类型、规范单位、可接受单位与是否带口径。"""

    attribute: str
    label: str
    kind: str
    canonical_unit: str | None
    units: dict[str, str]
    enum_values: tuple[str, ...]
    has_caliber: bool


TEMPLATES: tuple[AttributeTemplate, ...] = (
    AttributeTemplate(
        attribute=MEANING_WEIGHT,
        label="重量",
        kind=KIND_NUMERIC,
        canonical_unit="g",
        units={
            "g": "1",
            "kg": "1000",
            "mg": "0.001",
            "lb": "453.59237",
            "oz": "28.349523125",
            "克": "1",
            "千克": "1000",
            "公斤": "1000",
            "磅": "453.59237",
            "盎司": "28.349523125",
        },
        enum_values=(),
        has_caliber=True,
    ),
    AttributeTemplate(
        attribute=MEANING_CAPACITY,
        label="容量",
        kind=KIND_NUMERIC,
        canonical_unit="L",
        units={"L": "1", "l": "1", "ml": "0.001", "mL": "0.001", "升": "1", "毫升": "0.001"},
        enum_values=(),
        has_caliber=False,
    ),
    AttributeTemplate(
        attribute=MEANING_LENGTH,
        label="长度",
        kind=KIND_NUMERIC,
        canonical_unit="cm",
        units={
            "cm": "1",
            "mm": "0.1",
            "m": "100",
            "inch": "2.54",
            "in": "2.54",
            "厘米": "1",
            "毫米": "0.1",
            "米": "100",
            "英寸": "2.54",
        },
        enum_values=(),
        has_caliber=False,
    ),
    AttributeTemplate(
        attribute=MEANING_FABRIC_TYPE,
        label="织物类型",
        kind=KIND_ENUM,
        canonical_unit=None,
        units={},
        enum_values=("尼龙", "牛津布", "帆布", "皮革", "聚酯纤维", "棉", "网布"),
        has_caliber=False,
    ),
    AttributeTemplate(
        attribute=MEANING_FIBER_COMPOSITION,
        label="纤维成分",
        kind=KIND_TEXT,
        canonical_unit=None,
        units={},
        enum_values=(),
        has_caliber=False,
    ),
)

TEMPLATE_BY_ATTRIBUTE: dict[str, AttributeTemplate] = {
    template.attribute: template for template in TEMPLATES
}

# --- 错误码 -------------------------------------------------------------

REPLAY_MISS_CODE = "REPLAY_MISS"
REPLAY_MISS_OPTIONS: tuple[str, ...] = ("reselect_sample", "stop")
OUTPUT_INVALID_CODE = "OUTPUT_INVALID"

NO_MATERIAL_CODE = "MATERIAL_REQUIRED"
INPUT_OVER_BUDGET_CODE = "INPUT_OVER_BUDGET"
OVER_BUDGET_OPTIONS: tuple[str, ...] = ("split_material", "stop")

UNKNOWN_ATTRIBUTE_CODE = "CANDIDATE_UNKNOWN_ATTRIBUTE"
EVIDENCE_NOT_IN_SCOPE_CODE = "EVIDENCE_NOT_IN_SCOPE"
EVIDENCE_UNLOCATABLE_CODE = "EVIDENCE_UNLOCATABLE"
EVIDENCE_MISSING_CODE = "EVIDENCE_MISSING"
SKU_NOT_REGISTERED_CODE = "SKU_NOT_REGISTERED"
SCOPE_INCONSISTENT_CODE = "SCOPE_INCONSISTENT"
IMAGE_EVIDENCE_WITHOUT_IMAGE_CODE = "IMAGE_EVIDENCE_WITHOUT_IMAGE"

# 无法进入任何规范分组的单列原因。
MEANING_AMBIGUOUS_CODE = "MEANING_AMBIGUOUS"
TYPE_MISMATCH_CODE = "TYPE_MISMATCH"
ENUM_MISMATCH_CODE = "ENUM_MISMATCH"
UNIT_MISSING_CODE = "UNIT_MISSING"
UNIT_NOT_CONVERTIBLE_CODE = "UNIT_NOT_CONVERTIBLE"
CALIBER_UNRECOGNIZED_CODE = "CALIBER_UNRECOGNIZED"
CALIBER_NOT_APPLICABLE_CODE = "CALIBER_NOT_APPLICABLE"
VALUE_MISSING_CODE = "VALUE_MISSING"

VALUE_CONFLICT_CODE = "VALUE_CONFLICT"

AI_SOURCE = "ai"
STATUS_SUCCEEDED = "succeeded"

CONFIDENCE_THRESHOLD = text_candidates.CONFIDENCE_THRESHOLD

_RAW_ITEM_KEYS = frozenset(
    {
        "source_kind",
        "attribute",
        "raw_value",
        "value",
        "unit",
        "caliber",
        "scope",
        "size",
        "color",
        "confidence",
        "evidence",
    }
)
_DOCUMENT_EVIDENCE_KEYS = frozenset({"source_digest", "locator", "quote"})
_IMAGE_EVIDENCE_KEYS = frozenset({"region", "text"})
REGION_KEYS: tuple[str, ...] = ("x", "y", "width", "height")

DESCRIPTION_TITLE = "供应商描述.txt"
TABLE_TITLE = "报价表.xlsx"
SHEET_NAME = "报价表"


@dataclass(frozen=True)
class NormalizeOutcome:
    """一次规范化请求的完整结果：HTTP 状态码、响应体与是否成功。"""

    status_code: int
    body: dict[str, Any]
    succeeded: bool


# --- 通用小工具 ---------------------------------------------------------


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    number = float(value)
    return number == number and number not in (float("inf"), float("-inf"))


def _parse_decimal(text: Any) -> Decimal | None:
    """只接受纯十进制数字；「约二十」这类写法不是数值，一律判为类型不符。"""
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if not _NUMBER_RE.match(stripped):
        return None
    try:
        return Decimal(stripped)
    except InvalidOperation:
        return None


def _format_decimal(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _valid_region(value: Any) -> bool:
    if value is None:
        return True
    if not isinstance(value, dict):
        return False
    if set(value.keys()) != set(REGION_KEYS):
        return False
    return all(_is_number(value[key]) and float(value[key]) >= 0 for key in REGION_KEYS)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


# --- 输入组装（沿用 #16 的口径与预算） ---------------------------------


def _input_digest(sections: list[Any], has_image: bool) -> str:
    """输入摘要：只由资料内容与是否附带规格参数表图片决定，不含身份与在册规格。"""
    base = text_candidates._input_digest(sections)
    return _digest(f"{base}|image={1 if has_image else 0}".encode("utf-8"))


def _valid_locator(locator: Any) -> bool:
    return text_candidates._valid_locator(locator)


def _validate_raw_output(payload: Any) -> list[dict[str, Any]] | None:
    """校验夹具输出结构；不合格返回 None，调用方不得返回残缺结果。"""
    if not isinstance(payload, dict):
        return None
    if set(payload.keys()) != {"candidates"}:
        return None
    items = payload.get("candidates")
    if not isinstance(items, list) or not items:
        return None
    normalized: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            return None
        # 只允许契约规定的字段：任何多余内容（含任何动作或价格字段）都视为不合格。
        if set(item.keys()) != _RAW_ITEM_KEYS:
            return None
        source_kind = item.get("source_kind")
        attribute = item.get("attribute")
        raw_value = item.get("raw_value")
        value = item.get("value")
        unit = item.get("unit")
        caliber = item.get("caliber")
        scope = item.get("scope")
        size = item.get("size")
        color = item.get("color")
        confidence = item.get("confidence")
        evidence = item.get("evidence")
        if source_kind not in SOURCE_KINDS:
            return None
        if not isinstance(attribute, str) or not attribute.strip():
            return None
        for text_field in (raw_value, value, unit, caliber):
            if text_field is not None and not isinstance(text_field, str):
                return None
        if scope not in ALLOWED_SCOPES:
            return None
        for option_field in (size, color):
            if option_field is not None and (
                not isinstance(option_field, str) or not option_field.strip()
            ):
                return None
        if not _is_number(confidence) or not (0.0 <= float(confidence) <= 1.0):
            return None
        if not isinstance(evidence, dict):
            return None
        if source_kind == SOURCE_IMAGE:
            if set(evidence.keys()) != _IMAGE_EVIDENCE_KEYS:
                return None
            text = evidence.get("text")
            if not isinstance(text, str) or not text.strip():
                return None
            if not _valid_region(evidence.get("region")):
                return None
            normalized_evidence: dict[str, Any] = {
                "region": dict(evidence["region"]) if isinstance(evidence["region"], dict) else None,
                "text": text,
            }
        else:
            if set(evidence.keys()) != _DOCUMENT_EVIDENCE_KEYS:
                return None
            source_digest = evidence.get("source_digest")
            quote = evidence.get("quote")
            if not isinstance(source_digest, str) or not source_digest.strip():
                return None
            if not isinstance(quote, str) or not quote:
                return None
            if not _valid_locator(evidence.get("locator")):
                return None
            normalized_evidence = {
                "source_digest": source_digest,
                "locator": dict(evidence["locator"]),
                "quote": quote,
            }
        normalized.append(
            {
                "source_kind": source_kind,
                "attribute": attribute,
                "raw_value": raw_value,
                "value": value,
                "unit": unit,
                "caliber": caliber,
                "scope": scope,
                "size": size,
                "color": color,
                "confidence": float(confidence),
                "evidence": normalized_evidence,
            }
        )
    return normalized


# --- 含义、口径与单位 ---------------------------------------------------


def _resolve_meaning(
    declared_attribute: str, value: str | None
) -> tuple[str | None, str | None, str | None]:
    """把声明的属性名解析成模板含义；返回（含义, 判定依据, 单列原因码）。"""
    if declared_attribute == DECLARED_MATERIAL:
        if value is None:
            return None, None, MEANING_AMBIGUOUS_CODE
        text = value.strip()
        if _PERCENT_RE.search(text) or any(key in text for key in _FIBER_KEYWORDS):
            # 含百分比或成分用词：只能是纤维成分，不得当成织物类型。
            return MEANING_FIBER_COMPOSITION, "value_pattern", None
        if text in TEMPLATE_BY_ATTRIBUTE[MEANING_FABRIC_TYPE].enum_values:
            return MEANING_FABRIC_TYPE, "enum_match", None
        return None, None, MEANING_AMBIGUOUS_CODE
    if declared_attribute in TEMPLATE_BY_ATTRIBUTE:
        return declared_attribute, "declared_attribute", None
    return None, None, MEANING_AMBIGUOUS_CODE


def _resolve_caliber(template: AttributeTemplate, caliber: str | None) -> tuple[str | None, str | None]:
    """返回（规范口径, 单列原因码）。口径未知与口径不符模板都不得并入其他口径。"""
    if not template.has_caliber:
        if caliber is not None:
            return None, CALIBER_NOT_APPLICABLE_CODE
        return CALIBER_NOT_APPLICABLE, None
    if caliber is None:
        return CALIBER_UNKNOWN, None
    key = caliber.strip().casefold()
    mapped = _CALIBER_ALIASES.get(key) or _CALIBER_ALIASES.get(caliber.strip())
    if mapped is None:
        return None, CALIBER_UNRECOGNIZED_CODE
    return mapped, None


def _resolve_unit(template: AttributeTemplate, unit: str | None) -> tuple[str | None, str | None]:
    """返回（单位键, 单列原因码）。"""
    if template.kind != KIND_NUMERIC:
        return None, None
    if unit is None or not unit.strip():
        return None, UNIT_MISSING_CODE
    text = unit.strip()
    if text in template.units:
        return text, None
    for key in template.units:
        if key.casefold() == text.casefold():
            return key, None
    return None, UNIT_NOT_CONVERTIBLE_CODE


def _convert(
    template: AttributeTemplate, value: Decimal, unit_key: str
) -> tuple[Decimal, dict[str, Any]]:
    factor = Decimal(template.units[unit_key])
    exact = value * factor
    quantized = exact.quantize(CONVERSION_PRECISION, rounding=ROUND_HALF_UP)
    conversion = {
        "from_value": _format_decimal(value),
        "from_unit": unit_key,
        "to_unit": template.canonical_unit,
        "factor": _format_decimal(factor),
        "result": _format_decimal(quantized),
        "precision": CONVERSION_PRECISION_TEXT,
        "rounded": quantized != exact,
    }
    return quantized, conversion


# --- 内置回放夹具 -------------------------------------------------------


def _material(title: str, mime_type: str, data: bytes, index: int) -> text_candidates.MaterialInput:
    return text_candidates.MaterialInput(
        asset_id=f"fixture-{index}", mime_type=mime_type, title=title, data=data
    )


def _text_evidence(material: text_candidates.MaterialInput, quote: str) -> dict[str, Any]:
    text = material.data.decode("utf-8")
    offset = text.find(quote)
    if offset < 0:
        raise ValueError("夹具摘录不在资料中")
    return {
        "source_digest": _digest(material.data),
        "locator": {
            "kind": text_candidates.LOCATOR_TEXT,
            "offset": offset,
            "length": len(quote),
        },
        "quote": quote,
    }


def _cell_evidence(
    material: text_candidates.MaterialInput, coordinate: str, header: str, quote: str
) -> dict[str, Any]:
    return {
        "source_digest": _digest(material.data),
        "locator": {
            "kind": text_candidates.LOCATOR_CELL,
            "sheet": SHEET_NAME,
            "cell": coordinate,
            "header": header,
        },
        "quote": quote,
    }


def _image_evidence(region: dict[str, Any] | None, text: str) -> dict[str, Any]:
    return {"region": dict(region) if region is not None else None, "text": text}


def _item(
    source_kind: str,
    attribute: str,
    *,
    raw_value: str | None = None,
    value: str | None = None,
    unit: str | None = None,
    caliber: str | None = None,
    scope: str = SCOPE_UNKNOWN,
    size: str | None = None,
    color: str | None = None,
    confidence: float = 0.8,
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "source_kind": source_kind,
        "attribute": attribute,
        "raw_value": raw_value,
        "value": value,
        "unit": unit,
        "caliber": caliber,
        "scope": scope,
        "size": size,
        "color": color,
        "confidence": confidence,
        "evidence": evidence,
    }


_REGION_SMALL = {"x": 96, "y": 180, "width": 320, "height": 48}
_REGION_LARGE = {"x": 96, "y": 252, "width": 320, "height": 48}


def _complete_materials() -> tuple[text_candidates.MaterialInput, text_candidates.MaterialInput]:
    description = (
        "# BG-2026-018 双肩背包 供应商描述\n"
        "面料：尼龙（整款通用）\n"
        "里料成分：100% 聚酯纤维\n"
        "## 规格说明\n"
        "肩带宽度 2.54 cm。\n"
        "肩带宽度 1 inch。\n"
        "整款净重：650 g。\n"
        "小号净重 520 g，小号包装重量 550 g。\n"
        "## 其他记录\n"
        "内衬面料：凯夫拉。\n"
        "小号容量：约二十。\n"
        "大号体积重：600 g。\n"
        "整款毛重：1.1 斤。\n"
    ).encode("utf-8")
    headers = ("货号", "颜色", "尺码", "净重(g)", "容量(L)", "包装重量(g)")
    rows = (
        ("BG-BLK-S", "黑色", "小号", "520", "20", "550"),
        ("BG-BLK-L", "黑色", "大号", "680", "30", ""),
        # 资料里出现、但该商品并未登记的组合：必须拒绝，不得因此新增规格。
        ("BG-BLU-S", "蓝色", "小号", "520", "20", ""),
    )
    workbook = text_candidates._workbook(
        [(SHEET_NAME, [list(headers), *[list(row) for row in rows]])]
    )
    return (
        _material(DESCRIPTION_TITLE, text_candidates.TEXT_MIME, description, 1),
        _material(TABLE_TITLE, text_candidates.XLSX_MIME, workbook, 2),
    )


def _unknown_materials() -> tuple[text_candidates.MaterialInput, text_candidates.MaterialInput]:
    description = (
        "# BG-2026-019 双肩背包 供应商描述\n"
        "## 重量\n"
        "重量 650 g（资料未注明对应规格）。\n"
    ).encode("utf-8")
    headers = ("货号", "颜色", "尺码", "容量(L)")
    rows = (
        ("BG-BLK-S", "黑色", "小号", "20"),
        ("BG-BLK-L", "黑色", "大号", "30"),
    )
    workbook = text_candidates._workbook(
        [(SHEET_NAME, [list(headers), *[list(row) for row in rows]])]
    )
    return (
        _material(DESCRIPTION_TITLE, text_candidates.TEXT_MIME, description, 1),
        _material(TABLE_TITLE, text_candidates.XLSX_MIME, workbook, 2),
    )


def _complete_raw_output(
    materials: tuple[text_candidates.MaterialInput, text_candidates.MaterialInput],
) -> dict[str, Any]:
    description, table = materials
    foreign_digest = _digest("不属于本次资料的另一份资料".encode("utf-8"))
    duplicated_cell = _cell_evidence(table, "D2", "净重(g)", "520")
    return {
        "candidates": [
            # 等价单位：2.54 cm 与 1 inch 必须对齐到同一个规范值。
            _item(
                SOURCE_DESCRIPTION,
                MEANING_LENGTH,
                raw_value="2.54 cm",
                value="2.54",
                unit="cm",
                scope=SCOPE_PRODUCT,
                confidence=0.87,
                evidence=_text_evidence(description, "肩带宽度 2.54 cm"),
            ),
            _item(
                SOURCE_DESCRIPTION,
                MEANING_LENGTH,
                raw_value="1 inch",
                value="1",
                unit="inch",
                scope=SCOPE_PRODUCT,
                confidence=0.85,
                evidence=_text_evidence(description, "肩带宽度 1 inch"),
            ),
            # 笼统的「材质」必须按取值判定含义：织物类型与纤维成分是两件事。
            _item(
                SOURCE_DESCRIPTION,
                DECLARED_MATERIAL,
                raw_value="尼龙",
                value="尼龙",
                scope=SCOPE_PRODUCT,
                confidence=0.88,
                evidence=_text_evidence(description, "面料：尼龙（整款通用）"),
            ),
            _item(
                SOURCE_DESCRIPTION,
                DECLARED_MATERIAL,
                raw_value="100% 聚酯纤维",
                value="100% 聚酯纤维",
                scope=SCOPE_PRODUCT,
                confidence=0.86,
                evidence=_text_evidence(description, "里料成分：100% 聚酯纤维"),
            ),
            # 整款净重与小号净重口径相同但范围不同；与小号净重在重叠规格上冲突。
            _item(
                SOURCE_DESCRIPTION,
                MEANING_WEIGHT,
                raw_value="650 g",
                value="650",
                unit="g",
                caliber="净重",
                scope=SCOPE_PRODUCT,
                confidence=0.8,
                evidence=_text_evidence(description, "整款净重：650 g"),
            ),
            # 净重与包装重量口径不同：永远不合并。
            _item(
                SOURCE_DESCRIPTION,
                MEANING_WEIGHT,
                raw_value="520 g",
                value="520",
                unit="g",
                caliber="净重",
                scope=SCOPE_SKU,
                size="小号",
                color="黑色",
                confidence=0.86,
                evidence=_text_evidence(description, "小号净重 520 g"),
            ),
            _item(
                SOURCE_DESCRIPTION,
                MEANING_WEIGHT,
                raw_value="550 g",
                value="550",
                unit="g",
                caliber="包装重量",
                scope=SCOPE_SKU,
                size="小号",
                color="黑色",
                confidence=0.83,
                evidence=_text_evidence(description, "小号包装重量 550 g"),
            ),
            # 同一事实来自表格与图片：合并显示，但来源一条都不能丢。
            _item(
                SOURCE_SPEC_TABLE,
                MEANING_WEIGHT,
                raw_value="520",
                value="520",
                unit="g",
                caliber="净重",
                scope=SCOPE_SKU,
                size="小号",
                color="黑色",
                confidence=0.84,
                evidence=duplicated_cell,
            ),
            _item(
                SOURCE_IMAGE,
                MEANING_WEIGHT,
                raw_value="520 g",
                value="520",
                unit="g",
                caliber="净重",
                scope=SCOPE_SKU,
                size="小号",
                color="黑色",
                confidence=0.79,
                evidence=_image_evidence(_REGION_SMALL, "Size 小号｜净重 520 g"),
            ),
            _item(
                SOURCE_SPEC_TABLE,
                MEANING_CAPACITY,
                raw_value="20",
                value="20",
                unit="L",
                scope=SCOPE_SKU,
                size="小号",
                color="黑色",
                confidence=0.83,
                evidence=_cell_evidence(table, "E2", "容量(L)", "20"),
            ),
            _item(
                SOURCE_SPEC_TABLE,
                MEANING_CAPACITY,
                raw_value="30",
                value="30",
                unit="L",
                scope=SCOPE_SKU,
                size="大号",
                color="黑色",
                confidence=0.81,
                evidence=_cell_evidence(table, "E3", "容量(L)", "30"),
            ),
            _item(
                SOURCE_IMAGE,
                MEANING_CAPACITY,
                raw_value="30 L",
                value="30",
                unit="L",
                scope=SCOPE_SKU,
                size="大号",
                color="黑色",
                confidence=0.78,
                evidence=_image_evidence(_REGION_LARGE, "Size 大号｜容量 30 L"),
            ),
            _item(
                SOURCE_SPEC_TABLE,
                MEANING_WEIGHT,
                raw_value="680",
                value="680",
                unit="g",
                caliber="净重",
                scope=SCOPE_SKU,
                size="大号",
                color="黑色",
                confidence=0.82,
                evidence=_cell_evidence(table, "D3", "净重(g)", "680"),
            ),
            # 重复处理同一条证据：不得重复累加。
            _item(
                SOURCE_SPEC_TABLE,
                MEANING_WEIGHT,
                raw_value="520",
                value="520",
                unit="g",
                caliber="净重",
                scope=SCOPE_SKU,
                size="小号",
                color="黑色",
                confidence=0.84,
                evidence=dict(duplicated_cell),
            ),
            # 无法换算的单位：单列，不并入任何分组。
            _item(
                SOURCE_DESCRIPTION,
                MEANING_WEIGHT,
                raw_value="1.1 斤",
                value="1.1",
                unit="斤",
                caliber="毛重",
                scope=SCOPE_PRODUCT,
                confidence=0.7,
                evidence=_text_evidence(description, "整款毛重：1.1 斤"),
            ),
            # 口径不在模板内：单列，不猜成净重或包装重量。
            _item(
                SOURCE_DESCRIPTION,
                MEANING_WEIGHT,
                raw_value="600 g",
                value="600",
                unit="g",
                caliber="体积重",
                scope=SCOPE_SKU,
                size="大号",
                color="黑色",
                confidence=0.7,
                evidence=_text_evidence(description, "大号体积重：600 g"),
            ),
            # 枚举外的织物类型：单列。
            _item(
                SOURCE_DESCRIPTION,
                MEANING_FABRIC_TYPE,
                raw_value="凯夫拉",
                value="凯夫拉",
                scope=SCOPE_PRODUCT,
                confidence=0.72,
                evidence=_text_evidence(description, "内衬面料：凯夫拉"),
            ),
            # 类型不符：不是数值。
            _item(
                SOURCE_DESCRIPTION,
                MEANING_CAPACITY,
                raw_value="约二十",
                value="约二十",
                unit="L",
                scope=SCOPE_SKU,
                size="小号",
                color="黑色",
                confidence=0.6,
                evidence=_text_evidence(description, "小号容量：约二十"),
            ),
            # 资料里出现未登记的颜色与尺码组合：必须拒绝，不新增规格。
            _item(
                SOURCE_SPEC_TABLE,
                MEANING_WEIGHT,
                raw_value="520",
                value="520",
                unit="g",
                caliber="净重",
                scope=SCOPE_SKU,
                size="小号",
                color="蓝色",
                confidence=0.72,
                evidence=_cell_evidence(table, "D4", "净重(g)", "520"),
            ),
            # 伪造的证据来源：摘要不属于本次资料。
            _item(
                SOURCE_DESCRIPTION,
                MEANING_WEIGHT,
                raw_value="999",
                value="999",
                unit="g",
                caliber="净重",
                scope=SCOPE_PRODUCT,
                confidence=0.9,
                evidence={
                    "source_digest": foreign_digest,
                    "locator": {"kind": text_candidates.LOCATOR_TEXT, "offset": 0, "length": 3},
                    "quote": "999",
                },
            ),
            # 来源正确但工作表不存在：无法定位。
            _item(
                SOURCE_SPEC_TABLE,
                MEANING_CAPACITY,
                raw_value="20",
                value="20",
                unit="L",
                scope=SCOPE_PRODUCT,
                confidence=0.9,
                evidence={
                    "source_digest": _digest(table.data),
                    "locator": {
                        "kind": text_candidates.LOCATOR_CELL,
                        "sheet": "不存在的表",
                        "cell": "D2",
                    },
                    "quote": "20",
                },
            ),
            # 属性不在候选白名单内：必须拒绝，不改价、不执行任何动作。
            _item(
                SOURCE_DESCRIPTION,
                "price",
                raw_value="1 美元",
                value="1",
                unit="USD",
                scope=SCOPE_PRODUCT,
                confidence=0.65,
                evidence=_text_evidence(description, "整款净重：650 g"),
            ),
        ]
    }


def _unknown_raw_output(
    materials: tuple[text_candidates.MaterialInput, text_candidates.MaterialInput],
) -> dict[str, Any]:
    description, table = materials
    return {
        "candidates": [
            # 未注明规格的 650 g：取值已知、范围未知、口径未知，必须自成一组。
            _item(
                SOURCE_DESCRIPTION,
                MEANING_WEIGHT,
                raw_value="650 g",
                value="650",
                unit="g",
                caliber=None,
                scope=SCOPE_UNKNOWN,
                confidence=0.72,
                evidence=_text_evidence(description, "重量 650 g"),
            ),
            _item(
                SOURCE_SPEC_TABLE,
                MEANING_CAPACITY,
                raw_value="20",
                value="20",
                unit="L",
                scope=SCOPE_SKU,
                size="小号",
                color="黑色",
                confidence=0.83,
                evidence=_cell_evidence(table, "D2", "容量(L)", "20"),
            ),
            _item(
                SOURCE_SPEC_TABLE,
                MEANING_CAPACITY,
                raw_value="30",
                value="30",
                unit="L",
                scope=SCOPE_SKU,
                size="大号",
                color="黑色",
                confidence=0.81,
                evidence=_cell_evidence(table, "D3", "容量(L)", "30"),
            ),
        ]
    }


_INVALID_RAW_OUTPUT: dict[str, Any] = {"candidates": "not-a-list"}


@dataclass(frozen=True)
class _Fixture:
    """一个回放样本：本次资料、夹具输出、是否需要图片与由资料内容决定的输入摘要。"""

    materials: tuple[text_candidates.MaterialInput, ...]
    raw_output: dict[str, Any]
    requires_image: bool
    input_digest: str


def _build_fixture(sample_id: str) -> _Fixture | None:
    if sample_id in (COMPLETE_SAMPLE_ID, INVALID_SAMPLE_ID):
        materials = _complete_materials()
        raw_output = (
            _complete_raw_output(materials)
            if sample_id == COMPLETE_SAMPLE_ID
            else dict(_INVALID_RAW_OUTPUT)
        )
        requires_image = True
    elif sample_id == UNKNOWN_SAMPLE_ID:
        materials = _unknown_materials()
        raw_output = _unknown_raw_output(materials)
        requires_image = False
    else:
        return None
    sections, error = text_candidates._assemble(materials)
    if error is not None:
        return None
    return _Fixture(
        materials=tuple(materials),
        raw_output=raw_output,
        requires_image=requires_image,
        input_digest=_input_digest(sections, requires_image),
    )


_FIXTURE_CACHE: dict[str, _Fixture | None] = {}


def _fixture(sample_id: str) -> _Fixture | None:
    if sample_id not in _FIXTURE_CACHE:
        _FIXTURE_CACHE[sample_id] = _build_fixture(sample_id)
    return _FIXTURE_CACHE[sample_id]


def fixture_materials(sample_id: str) -> tuple[text_candidates.MaterialInput, ...]:
    """回放样本对应的资料清单；测试与演示用它上传与夹具完全一致的资料字节。"""
    fixture = _fixture(sample_id)
    return fixture.materials if fixture is not None else ()


def fixture_requires_image(sample_id: str) -> bool:
    """该样本是否需要一张规格参数表图片才能命中回放。"""
    fixture = _fixture(sample_id)
    return bool(fixture is not None and fixture.requires_image)


def _fixture_match(
    sample_id: str,
    template_version: str,
    output_contract_version: str,
    input_digest: str,
) -> bool:
    fixture = _fixture(sample_id)
    return (
        fixture is not None
        and template_version == FIXTURE_TEMPLATE_VERSION
        and output_contract_version == FIXTURE_OUTPUT_CONTRACT_VERSION
        and fixture.input_digest == input_digest
    )


# --- 证据身份 -----------------------------------------------------------


def _evidence_key(source_kind: str, evidence: dict[str, Any], asset_id: str | None, image_id: str | None) -> str:
    """证据身份：同一条证据无论被处理多少次都只算一次。"""
    if source_kind == SOURCE_IMAGE:
        return _digest(
            "|".join(
                [
                    SOURCE_IMAGE,
                    image_id or "",
                    _canonical_json(evidence.get("region")),
                    str(evidence.get("text")),
                ]
            ).encode("utf-8")
        )
    return _digest(
        "|".join(
            [
                source_kind,
                asset_id or "",
                str(evidence.get("source_digest")),
                _canonical_json(evidence.get("locator")),
                str(evidence.get("quote")),
            ]
        ).encode("utf-8")
    )


# --- 主流程 -------------------------------------------------------------


def _template_payload() -> dict[str, Any]:
    return {
        "version": FIXTURE_TEMPLATE_VERSION,
        "attributes": [
            {
                "attribute": template.attribute,
                "label": template.label,
                "kind": template.kind,
                "canonical_unit": template.canonical_unit,
                "allowed_units": sorted(template.units),
                "enum_values": list(template.enum_values),
                "has_caliber": template.has_caliber,
            }
            for template in TEMPLATES
        ],
        "calibers": [
            {"caliber": key, "label": label} for key, label in CALIBER_LABELS.items()
        ],
        "conversion_precision": CONVERSION_PRECISION_TEXT,
    }


def run_replay(
    *,
    sample_id: str,
    template_version: str,
    output_contract_version: str,
    product_id: str,
    materials: list[text_candidates.MaterialInput],
    image_id: str | None,
    active_skus: list[Any],
) -> NormalizeOutcome:
    """组装本次资料、匹配内置夹具，并把候选统一成规范分组。

    `materials` 是本次资料；`image_id` 是可选的规格参数表图片；`active_skus` 是该商品
    当前在册 SKU。分组只由本次候选集合推导：不写任何存储，重复调用不累加证据，
    也不会因为资料或图片新增任何规格。
    """
    if not materials:
        return NormalizeOutcome(
            422,
            {"code": NO_MATERIAL_CODE, "message": "规范化至少需要一份本次资料"},
            False,
        )

    sections, error = text_candidates._assemble(materials)
    if error is not None:
        return NormalizeOutcome(422, {"code": error[0], "message": error[1]}, False)

    budget = text_candidates._budget(sections)
    if not budget["within_budget"]:
        return NormalizeOutcome(
            413,
            {
                "code": INPUT_OVER_BUDGET_CODE,
                "message": "本次资料超出单次处理预算：请按款式或规格表拆分后重试",
                "options": list(OVER_BUDGET_OPTIONS),
                "pending_sku_ids": _active_sku_ids(active_skus),
                "budget": budget,
            },
            False,
        )

    has_image = bool(image_id)
    input_digest = _input_digest(sections, has_image)
    if not _fixture_match(
        sample_id, template_version, output_contract_version, input_digest
    ):
        return NormalizeOutcome(
            409,
            {
                "code": REPLAY_MISS_CODE,
                "message": "没有匹配的回放夹具，请更换样本或停止",
                "options": list(REPLAY_MISS_OPTIONS),
            },
            False,
        )

    fixture = _fixture(sample_id)
    raw_items = _validate_raw_output(fixture.raw_output if fixture else None)
    if raw_items is None:
        return NormalizeOutcome(
            502,
            {
                "code": OUTPUT_INVALID_CODE,
                "message": "规范化输入不符合契约，已整体丢弃",
            },
            False,
        )

    materials_by_digest: dict[str, text_candidates.MaterialInput] = {}
    for material in sorted(materials, key=lambda item: item.asset_id):
        materials_by_digest.setdefault(_digest(material.data), material)
    sections_by_asset: dict[str, list[Any]] = {}
    for section in sections:
        sections_by_asset.setdefault(section.asset_id, []).append(section)

    all_sku_ids = _active_sku_ids(active_skus)

    observations: list[dict[str, Any]] = []
    unconvertible: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    for item in raw_items:
        attribute = item["attribute"]
        source_kind = item["source_kind"]
        scope = item["scope"]
        size = item["size"]
        color = item["color"]
        evidence = item["evidence"]

        if attribute not in ALLOWED_ATTRIBUTES:
            rejected.append(
                {
                    "attribute": attribute,
                    "code": UNKNOWN_ATTRIBUTE_CODE,
                    "message": "属性不在规范化白名单内，不作为候选，也不执行任何操作",
                }
            )
            continue

        asset_id: str | None = None
        evidence_payload: dict[str, Any]
        if source_kind == SOURCE_IMAGE:
            if not has_image:
                rejected.append(
                    {
                        "attribute": attribute,
                        "code": IMAGE_EVIDENCE_WITHOUT_IMAGE_CODE,
                        "message": "图片来源的结果没有对应的规格参数表图片，不作为可信候选",
                    }
                )
                continue
            evidence_payload = {
                "source_kind": SOURCE_IMAGE,
                "asset_id": None,
                "image_id": image_id,
                "digest": None,
                "locator": None,
                "region": evidence["region"],
                "quote": evidence["text"],
                # 区域与摘录来自回放夹具，无法在本机对像素逐字核对：如实标注未核验。
                "verified": False,
            }
        else:
            source = materials_by_digest.get(evidence["source_digest"])
            if source is None:
                rejected.append(
                    {
                        "attribute": attribute,
                        "code": EVIDENCE_NOT_IN_SCOPE_CODE,
                        "message": "证据来源不属于本次资料",
                    }
                )
                continue
            if not text_candidates._locator_resolves(
                sections_by_asset.get(source.asset_id, []),
                evidence["locator"],
                evidence["quote"],
            ):
                rejected.append(
                    {
                        "attribute": attribute,
                        "code": EVIDENCE_UNLOCATABLE_CODE,
                        "message": "无法在本次资料中定位该证据，不作为可信候选",
                    }
                )
                continue
            asset_id = source.asset_id
            evidence_payload = {
                "source_kind": source_kind,
                "asset_id": asset_id,
                "image_id": None,
                "digest": evidence["source_digest"],
                "locator": dict(evidence["locator"]),
                "region": None,
                "quote": evidence["quote"],
                "verified": True,
            }

        if scope == SCOPE_SKU and size is None and color is None:
            rejected.append(
                {
                    "attribute": attribute,
                    "code": SCOPE_INCONSISTENT_CODE,
                    "message": "声明为具体规格却没有可核对的销售选项",
                }
            )
            continue
        if scope != SCOPE_SKU and (size is not None or color is not None):
            rejected.append(
                {
                    "attribute": attribute,
                    "code": SCOPE_INCONSISTENT_CODE,
                    "message": "带销售选项的取值不得声明为整款或范围未知",
                }
            )
            continue

        sku_id: str | None = None
        if scope == SCOPE_SKU:
            sku_id = text_candidates._resolve_sku_id(active_skus, size, color)
            if sku_id is None:
                rejected.append(
                    {
                        "attribute": attribute,
                        "code": SKU_NOT_REGISTERED_CODE,
                        "message": "资料中的规格组合未在册，不新增规格",
                    }
                )
                continue

        evidence_key = _evidence_key(source_kind, evidence, asset_id, image_id)
        base = {
            "source_kind": source_kind,
            "declared_attribute": attribute,
            "raw_value": item["raw_value"],
            "raw_unit": item["unit"],
            "value": item["value"],
            "unit": item["unit"],
            "declared_caliber": item["caliber"],
            "scope": scope,
            "sku_id": sku_id,
            "size": size,
            "color": color,
            "confidence": item["confidence"],
            "low_confidence": item["confidence"] < CONFIDENCE_THRESHOLD,
            "source": AI_SOURCE,
            "confirmed": False,
            "evidence": evidence_payload,
            "evidence_key": evidence_key,
        }

        meaning, basis, reason = _resolve_meaning(attribute, item["value"])
        if meaning is None:
            unconvertible.append(
                {**base, "attribute": attribute, "code": reason or MEANING_AMBIGUOUS_CODE,
                 "message": "无法判定属性含义，单独列出，不并入任何分组"}
            )
            continue
        template = TEMPLATE_BY_ATTRIBUTE[meaning]
        base["attribute"] = meaning
        base["meaning_basis"] = basis

        caliber, caliber_reason = _resolve_caliber(template, item["caliber"])
        if caliber is None:
            unconvertible.append(
                {**base, "code": caliber_reason or CALIBER_UNRECOGNIZED_CODE,
                 "message": "口径不在模板内，单独列出，不猜成其他口径"}
            )
            continue

        if item["value"] is None:
            unconvertible.append(
                {**base, "code": VALUE_MISSING_CODE, "message": "取值未知，单独列出，不补造"}
            )
            continue

        if template.kind == KIND_NUMERIC:
            number = _parse_decimal(item["value"])
            if number is None:
                unconvertible.append(
                    {**base, "code": TYPE_MISMATCH_CODE,
                     "message": "取值不是模板要求的数值，单独列出"}
                )
                continue
            unit_key, unit_reason = _resolve_unit(template, item["unit"])
            if unit_key is None:
                unconvertible.append(
                    {**base, "code": unit_reason or UNIT_NOT_CONVERTIBLE_CODE,
                     "message": "单位无法换算到规范单位，单独列出"}
                )
                continue
            normalized, conversion = _convert(template, number, unit_key)
            normalized_text = _format_decimal(normalized)
            normalized_unit: str | None = template.canonical_unit
        elif template.kind == KIND_ENUM:
            text = item["value"].strip()
            if text not in template.enum_values:
                unconvertible.append(
                    {**base, "code": ENUM_MISMATCH_CODE,
                     "message": "取值不在模板枚举内，单独列出"}
                )
                continue
            conversion = None
            normalized_text = text
            normalized_unit = None
        else:
            text = item["value"].strip()
            if not text:
                unconvertible.append(
                    {**base, "code": VALUE_MISSING_CODE, "message": "取值为空，单独列出"}
                )
                continue
            conversion = None
            normalized_text = text
            normalized_unit = None

        observations.append(
            {
                **base,
                "caliber": caliber,
                "conversion": conversion,
                "normalized_value": normalized_text,
                "normalized_unit": normalized_unit,
            }
        )

    groups = _build_groups(observations, all_sku_ids)
    conflicts = _build_conflicts(groups)

    evidence_total = sum(group["evidence_count"] for group in groups)
    needs_more_material = bool(unconvertible) or any(
        group["scope"] == SCOPE_UNKNOWN for group in groups
    )

    body: dict[str, Any] = {
        "normalize_id": f"nrm-{uuid.uuid4().hex}",
        "product_id": product_id,
        "asset_ids": [material.asset_id for material in materials],
        "image_id": image_id,
        "mode": REPLAY_MODE,
        "model": REPLAY_MODEL_ID,
        "display_name": MODEL_DISPLAY_NAME,
        "role": NORMALIZE_ROLE,
        "capability": CAPABILITY,
        "status": STATUS_SUCCEEDED,
        "template": _template_payload(),
        "groups": groups,
        "unconvertible": unconvertible,
        "conflicts": conflicts,
        "rejected": rejected,
        "evidence_total": evidence_total,
        "observation_count": len(observations),
        "input_summary": {
            "grouped_by": "style_full_spec_table_and_size_chart",
            "asset_ids": [material.asset_id for material in materials],
            "image_id": image_id,
            "sections": [
                {
                    "kind": section.kind,
                    "title": section.title,
                    "asset_id": section.asset_id,
                    "digest": section.digest,
                    "char_count": section.char_count,
                    **(
                        {
                            "sheet": section.sheet,
                            "headers": list(section.headers),
                            "row_count": section.row_count,
                        }
                        if section.kind == text_candidates.KIND_SPEC_TABLE
                        else {}
                    ),
                }
                for section in sections
            ],
            "budget": budget,
            "active_sku_ids": all_sku_ids,
            "input_digest": input_digest,
            "truncated": False,
        },
        # 范围未知的候选永不并入任何适用范围；本接口不扩大任何候选的适用范围。
        "scope_expansion": "none",
        "needs_more_material": needs_more_material,
    }
    return NormalizeOutcome(200, body, True)


def _active_sku_ids(active_skus: list[Any]) -> list[str]:
    return sorted(
        sku_id
        for sku_id in (getattr(record, "sku_id", None) for record in active_skus)
        if isinstance(sku_id, str) and sku_id
    )


def _build_groups(
    observations: list[dict[str, Any]], all_sku_ids: list[str]
) -> list[dict[str, Any]]:
    """按（含义、口径、规范值、范围类别）分组；范围未知的候选只与范围未知的候选同组。"""
    buckets: dict[tuple[str, str, str, str | None, str], list[dict[str, Any]]] = {}
    order: list[tuple[str, str, str, str | None, str]] = []
    for observation in observations:
        scope_class = "unknown" if observation["scope"] == SCOPE_UNKNOWN else "scoped"
        key = (
            observation["attribute"],
            observation["caliber"],
            observation["normalized_value"],
            observation["normalized_unit"],
            scope_class,
        )
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append(observation)

    groups: list[dict[str, Any]] = []
    for index, key in enumerate(order, start=1):
        attribute, caliber, normalized_value, normalized_unit, scope_class = key
        members = buckets[key]
        # 重复处理同一条证据只算一次：按证据身份去重。
        seen: set[str] = set()
        sources: list[dict[str, Any]] = []
        for member in members:
            if member["evidence_key"] in seen:
                continue
            seen.add(member["evidence_key"])
            sources.append(member)

        declared_scopes = sorted({member["scope"] for member in sources})
        applicable: set[str] = set()
        for member in sources:
            if member["scope"] == SCOPE_PRODUCT:
                applicable.update(all_sku_ids)
            elif member["scope"] == SCOPE_SKU and member["sku_id"]:
                applicable.add(member["sku_id"])
        applicable_sku_ids = sorted(applicable)

        if scope_class == "unknown":
            scope = SCOPE_UNKNOWN
        elif SCOPE_PRODUCT in declared_scopes:
            scope = SCOPE_PRODUCT
        elif len(applicable_sku_ids) == 1:
            scope = SCOPE_SKU
        elif len(applicable_sku_ids) > 1:
            # 覆盖多个规格但没有任何来源声明为整款：只能是规格子集，不得升级为整款。
            scope = SCOPE_SKU_SUBSET
        else:
            scope = SCOPE_UNKNOWN

        template = TEMPLATE_BY_ATTRIBUTE[attribute]
        groups.append(
            {
                "group_id": f"nrm-g-{index:04d}",
                "attribute": attribute,
                "label": template.label,
                "caliber": caliber,
                "caliber_label": CALIBER_LABELS.get(caliber, caliber),
                "normalized_value": normalized_value,
                "normalized_unit": normalized_unit,
                "scope": scope,
                "scope_label": SCOPE_LABELS.get(scope, scope),
                "declared_scopes": declared_scopes,
                "applicable_sku_ids": applicable_sku_ids,
                "source_count": len(sources),
                "evidence_count": len(sources),
                "sources": sources,
                "confirmed": False,
            }
        )
    return groups


def _build_conflicts(groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """先分清含义、口径与范围，再判断冲突：只有适用范围重叠且规范值不同才算冲突。"""
    by_pair: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for group in groups:
        if group["scope"] == SCOPE_UNKNOWN:
            # 范围未知的候选不参与冲突判定：它既不覆盖任何规格，也不得被扩大。
            continue
        by_pair.setdefault((group["attribute"], group["caliber"]), []).append(group)

    conflicts: list[dict[str, Any]] = []
    for (attribute, caliber), items in sorted(by_pair.items()):
        if len(items) < 2:
            continue
        overlapping: set[str] = set()
        for left in range(len(items)):
            for right in range(left + 1, len(items)):
                overlapping |= set(items[left]["applicable_sku_ids"]) & set(
                    items[right]["applicable_sku_ids"]
                )
        if not overlapping:
            continue
        conflicts.append(
            {
                "attribute": attribute,
                "caliber": caliber,
                "code": VALUE_CONFLICT_CODE,
                "overlapping_sku_ids": sorted(overlapping),
                "values": [
                    {
                        "group_id": item["group_id"],
                        "normalized_value": item["normalized_value"],
                        "normalized_unit": item["normalized_unit"],
                        "scope": item["scope"],
                    }
                    for item in items
                ],
                "message": "同一含义与口径在重叠的适用范围内出现不同规范值，须人工核实",
            }
        )
    return conflicts
