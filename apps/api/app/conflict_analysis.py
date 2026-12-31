"""识别语义冲突并列出待核实问题（任务 19）：只走内置回放，不联网、不调用付费模型。

本模块在 #18「统一属性单位、口径与规格范围」之上加一层**语义分析**，只做六件事：

- 直接复用 #18 的规范化结果：候选的单位、口径与适用范围一律来自 ``normalize_candidates``，
  本模块不重写任何分组或换算逻辑；#19 的回放样本通过 ``normalize_candidates`` 的夹具表
  注册，``run_replay`` 原样产出分组、单列项与被拒项；
- 把 #18 的每个规范分组与本层提取的声明型候选统一编号成**候选 ID**，语义判断只能引用
  这些 ID；引用了不存在的 ID 的判断整条作废并如实记录，绝不静默丢弃；
- 严格校验语义夹具的结构：任何多余字段（例如 ``majority_vote``、``selected_candidate_id``、
  ``auto_confirm``）都视为不合格并整体丢弃，从结构上禁止多数表决与自动确认；
- 按「同含义、同口径、适用范围重叠」逐对比较规范分组，只有重叠且规范值不同才算关键冲突；
  不同范围、范围未知都单独成条，不并入冲突；
- 按 ``FACT_SCOPE`` 区分关键冲突、缺必填项与非关键未知，并为每条问题记录规则、规则版本、
  来源、级别、关联 SKU、证据、理由、修复动作与复查要求；
- 问题身份由输入确定性推导：``issue_key`` 只由规则、类别、属性、口径、候选 ID 与关联 SKU
  决定，重复分析同一输入得到同样的问题集合，不重复开问题。

本模块不读取也不写入任何存储，不创建或修改任何商品、SKU、价格、任务、审核或问题记录，
不生成、返回或依赖任何外部地址。所有问题的 ``confirmed`` 恒为 ``false``、状态恒为 ``OPEN``：
模型只提供候选与理由，确认永远由人完成。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from typing import Any

from . import attributes, normalize_candidates as nc, text_candidates

CAPABILITY = "conflict_analysis"
REPLAY_MODE = "replay"
ANALYSIS_ROLE = "conflict_analysis"
# 语义判断来自内置回放夹具；比较、覆盖率与分级本身是确定性业务规则，不调用任何模型。
REPLAY_MODEL_ID: str | None = None
MODEL_DISPLAY_NAME: str | None = None

FIXTURE_TEMPLATE_VERSION = "conflict-analysis-v1"
FIXTURE_OUTPUT_CONTRACT_VERSION = "conflict-issue-v1"

COMPLETE_SAMPLE_ID = "devflow-conflict-complete"
SAMESCOPE_SAMPLE_ID = "devflow-conflict-samescope"
MISSING_SAMPLE_ID = "devflow-conflict-missing"
BLURRY_SAMPLE_ID = "devflow-conflict-blurry"
INVALID_SAMPLE_ID = "devflow-conflict-invalid"
ILLEGAL_SAMPLE_ID = "devflow-conflict-illegal"

FIXTURE_SAMPLE_IDS: tuple[str, ...] = (
    COMPLETE_SAMPLE_ID,
    SAMESCOPE_SAMPLE_ID,
    MISSING_SAMPLE_ID,
    BLURRY_SAMPLE_ID,
    INVALID_SAMPLE_ID,
    ILLEGAL_SAMPLE_ID,
)

# --- 语义关系 -----------------------------------------------------------

RELATION_COMPATIBLE = "compatible"
RELATION_SCOPE_DIFFERS = "scope_differs"
RELATION_SCOPE_UNKNOWN = "scope_unknown"
RELATION_SEMANTIC_DIFFERENCE = "semantic_difference"
RELATION_MUTUALLY_EXCLUSIVE = "mutually_exclusive"

ALLOWED_RELATIONS: tuple[str, ...] = (
    RELATION_COMPATIBLE,
    RELATION_SCOPE_DIFFERS,
    RELATION_SCOPE_UNKNOWN,
    RELATION_SEMANTIC_DIFFERENCE,
    RELATION_MUTUALLY_EXCLUSIVE,
)

RELATION_LABELS: dict[str, str] = {
    RELATION_COMPATIBLE: "不互斥（不同含义）",
    RELATION_SCOPE_DIFFERS: "不互斥（适用范围不同）",
    RELATION_SCOPE_UNKNOWN: "范围未知，单独待核实",
    RELATION_SEMANTIC_DIFFERENCE: "语义差异",
    RELATION_MUTUALLY_EXCLUSIVE: "互斥",
}

# --- 问题类别、级别与规则 -----------------------------------------------

CATEGORY_CRITICAL_CONFLICT = "critical_conflict"
CATEGORY_MISSING_REQUIRED = "missing_required"
CATEGORY_NON_CRITICAL_UNKNOWN = "non_critical_unknown"
CATEGORY_SEMANTIC_DIFFERENCE = "semantic_difference"
CATEGORY_SCOPE_DIFFERENCE = "scope_difference"
CATEGORY_MATERIAL_GAP = "material_gap"

CATEGORY_LABELS: dict[str, str] = {
    CATEGORY_CRITICAL_CONFLICT: "关键冲突",
    CATEGORY_MISSING_REQUIRED: "缺必填项",
    CATEGORY_NON_CRITICAL_UNKNOWN: "非关键未知",
    CATEGORY_SEMANTIC_DIFFERENCE: "语义差异",
    CATEGORY_SCOPE_DIFFERENCE: "适用范围不同",
    CATEGORY_MATERIAL_GAP: "材料缺口",
}

LEVEL_BLOCKING = "blocking"
LEVEL_WARNING = "warning"
LEVEL_ADVISORY = "advisory"

LEVEL_LABELS: dict[str, str] = {
    LEVEL_BLOCKING: "阻断",
    LEVEL_WARNING: "警告",
    LEVEL_ADVISORY: "建议",
}

LEVEL_ORDER: dict[str, int] = {
    LEVEL_BLOCKING: 0,
    LEVEL_WARNING: 1,
    LEVEL_ADVISORY: 2,
}

RULE_FACT_SCOPE = "FACT_SCOPE"
RULE_CLAIM_SUPPORT = "CLAIM_SUPPORT"
RULE_MEDIA_QUALITY = "MEDIA_QUALITY"

# 规则记录包含来源、版本、级别、触发对象、证据、修复动作及复查结果。
RULES: tuple[dict[str, Any], ...] = (
    {
        "rule": RULE_FACT_SCOPE,
        "source": "企业规范",
        "source_kind": "enterprise",
        "version": "fact-scope-v1",
        "declared_level": "conditional_blocking",
        "declared_level_label": "条件阻断",
        "summary": "关键事实冲突、范围不明或影响将导出内容时暂停；非必填且不采用的未知信息可警告并记录理由",
    },
    {
        "rule": RULE_CLAIM_SUPPORT,
        "source": "企业规范",
        "source_kind": "enterprise",
        "version": "claim-support-v1",
        "declared_level": "blocking",
        "declared_level_label": "阻断",
        "summary": "缺乏依据的性能、认证、保修或错误适用范围仍在正文中，修正后复查",
    },
    {
        "rule": RULE_MEDIA_QUALITY,
        "source": "企业规范",
        "source_kind": "enterprise",
        "version": "media-quality-v1",
        "declared_level": "warning",
        "declared_level_label": "警告",
        "summary": "分辨率不足、重复图、缺非关键角度时提示补件；关键参数不可识别时按 FACT_SCOPE 处理",
    },
)

RULE_BY_NAME: dict[str, dict[str, Any]] = {rule["rule"]: rule for rule in RULES}

# --- 声明型候选（不在 #18 的规范化白名单内） ----------------------------

CLAIM_WATER_RESISTANCE = "water_resistance"
CLAIM_LABELS: dict[str, str] = {CLAIM_WATER_RESISTANCE: "防护性能"}

# --- 错误码 -------------------------------------------------------------

REPLAY_MISS_CODE = "REPLAY_MISS"
REPLAY_MISS_OPTIONS: tuple[str, ...] = ("reselect_sample", "stop")
OUTPUT_INVALID_CODE = "OUTPUT_INVALID"

CANDIDATE_ID_ILLEGAL_CODE = "CANDIDATE_ID_ILLEGAL"
CLAIM_EVIDENCE_NOT_IN_SCOPE_CODE = "EVIDENCE_NOT_IN_SCOPE"
CLAIM_EVIDENCE_UNLOCATABLE_CODE = "EVIDENCE_UNLOCATABLE"

STATUS_OPEN = "OPEN"
STATUS_SUCCEEDED = "succeeded"
AI_SOURCE = "ai"

# 候选 ID 前缀：规范分组来自 #18，声明型候选来自本层。
CANDIDATE_PREFIX_GROUP = "nrm"
CANDIDATE_PREFIX_CLAIM = "clm"

_SEMANTIC_KEYS = frozenset({"claims", "judgments"})
_CLAIM_KEYS = frozenset(
    {"attribute", "label", "value", "scope", "confidence", "evidence"}
)
_CLAIM_EVIDENCE_KEYS = frozenset({"source_digest", "locator", "quote"})
_JUDGMENT_KEYS = frozenset(
    {
        "judgment_id",
        "candidate_ids",
        "relation",
        "attribute",
        "caliber",
        "rationale",
        "knowledge_refs",
    }
)
_KNOWLEDGE_KEYS = frozenset({"source", "version", "statement"})

# (含义, 口径) → 属性模板字段；只用于读取必填性与适用层级，不重新校验取值。
FIELD_BY_MEANING: dict[tuple[str, str], str] = {
    (nc.MEANING_FABRIC_TYPE, nc.CALIBER_NOT_APPLICABLE): "fabric_type",
    (nc.MEANING_FIBER_COMPOSITION, nc.CALIBER_NOT_APPLICABLE): "fiber_content",
    (nc.MEANING_WEIGHT, nc.CALIBER_NET): "net_weight",
    (nc.MEANING_WEIGHT, nc.CALIBER_PACKAGING): "package_weight",
    (nc.MEANING_CAPACITY, nc.CALIBER_NOT_APPLICABLE): "capacity",
}

FIELD_LABELS: dict[str, str] = {
    code: nc.TEMPLATE_BY_ATTRIBUTE[meaning].label
    for (meaning, _caliber), code in FIELD_BY_MEANING.items()
}


@dataclass(frozen=True)
class ConflictOutcome:
    """一次冲突分析请求的完整结果：HTTP 状态码、响应体与是否成功。"""

    status_code: int
    body: dict[str, Any]
    succeeded: bool


# --- 小工具 -------------------------------------------------------------


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _is_number(value: Any) -> bool:
    return nc._is_number(value)


def _dedup(values: list[Any]) -> list[Any]:
    seen: set[str] = set()
    result: list[Any] = []
    for value in values:
        key = _canonical_json(value)
        if key in seen:
            continue
        seen.add(key)
        result.append(value)
    return result


def _group_candidate_id(group: dict[str, Any]) -> str:
    """规范分组的候选 ID：只由含义、口径、规范值、规范单位与范围类别决定。"""
    return ":".join(
        [
            CANDIDATE_PREFIX_GROUP,
            str(group["attribute"]),
            str(group["caliber"]),
            str(group["normalized_value"]),
            str(group["normalized_unit"] or "-"),
            str(group["scope"]),
        ]
    )


def _claim_candidate_id(claim: dict[str, Any]) -> str:
    return ":".join(
        [
            CANDIDATE_PREFIX_CLAIM,
            str(claim["attribute"]),
            str(claim["value"]),
            str(claim["scope"]),
        ]
    )


def _evidence_payload(evidence: dict[str, Any]) -> dict[str, Any]:
    return {
        "source_kind": evidence.get("source_kind"),
        "asset_id": evidence.get("asset_id"),
        "image_id": evidence.get("image_id"),
        "locator": evidence.get("locator"),
        "region": evidence.get("region"),
        "quote": evidence.get("quote"),
        "verified": evidence.get("verified"),
    }


def _locate(candidates: list[dict[str, Any]], sku_ids: list[str]) -> dict[str, Any]:
    """问题可从列表定位：把候选的每条证据折成可直接跳转的坐标。"""
    asset_ids: list[str] = []
    image_ids: list[str] = []
    cells: list[dict[str, Any]] = []
    offsets: list[dict[str, Any]] = []
    regions: list[dict[str, Any]] = []
    for candidate in candidates:
        for evidence in candidate.get("evidence", []):
            if evidence.get("asset_id"):
                asset_ids.append(str(evidence["asset_id"]))
            if evidence.get("image_id"):
                image_ids.append(str(evidence["image_id"]))
            locator = evidence.get("locator")
            if isinstance(locator, dict):
                if locator.get("kind") == text_candidates.LOCATOR_CELL:
                    cells.append(
                        {
                            "asset_id": evidence.get("asset_id"),
                            "sheet": locator.get("sheet"),
                            "cell": locator.get("cell"),
                            "header": locator.get("header"),
                        }
                    )
                else:
                    offsets.append(
                        {
                            "asset_id": evidence.get("asset_id"),
                            "offset": locator.get("offset"),
                            "length": locator.get("length"),
                        }
                    )
            region = evidence.get("region")
            if isinstance(region, dict):
                regions.append({"image_id": evidence.get("image_id"), **region})
    return {
        "candidate_ids": [candidate["candidate_id"] for candidate in candidates],
        "group_ids": sorted(
            {
                str(candidate["group_id"])
                for candidate in candidates
                if candidate.get("group_id")
            }
        ),
        "asset_ids": sorted(set(asset_ids)),
        "image_ids": sorted(set(image_ids)),
        "cells": _dedup(cells),
        "text_offsets": _dedup(offsets),
        "regions": _dedup(regions),
        "sku_ids": sorted(set(sku_ids)),
    }


# --- 内置回放样本 -------------------------------------------------------

DESCRIPTION_TITLE = "供应商描述.txt"
TABLE_TITLE = "报价表.xlsx"
SHEET_NAME = "报价表"

_REGION_SMALL = {"x": 96, "y": 180, "width": 320, "height": 48}
_REGION_LARGE = {"x": 96, "y": 252, "width": 320, "height": 48}
_REGION_SMALL_CAPACITY = {"x": 96, "y": 300, "width": 320, "height": 48}

_KNOWLEDGE_FABRIC_VS_FIBER = {
    "source": "商品领域知识",
    "version": "domain-terms-v1",
    "statement": "织物类型描述织法，纤维成分描述材质；两者是独立属性，可以同时成立。",
}
_KNOWLEDGE_WATERPROOF = {
    "source": "商品领域知识",
    "version": "domain-terms-v1",
    "statement": "防泼水指表面拒水，防水指在一定水压下不透水；两者强度不同，防泼水证据不足以支持防水声明。",
}


def _materials(description: str, headers: tuple[str, ...], rows: tuple[tuple[str, ...], ...]):
    workbook = text_candidates._workbook(
        [(SHEET_NAME, [list(headers), *[list(row) for row in rows]])]
    )
    return (
        nc._material(DESCRIPTION_TITLE, text_candidates.TEXT_MIME, description.encode("utf-8"), 1),
        nc._material(TABLE_TITLE, text_candidates.XLSX_MIME, workbook, 2),
    )


def _complete_materials():
    description = (
        "# BG-2026-020 双肩背包 供应商描述\n"
        "面料：牛津布（整款通用）\n"
        "里料成分：100% 聚酯纤维\n"
        "## 规格说明\n"
        "小号净重 520 g。\n"
        "大号净重 680 g。\n"
        "## 防护性能\n"
        "面料表面防泼水处理。\n"
        "拉链处防水压胶。\n"
        "## 其他记录\n"
        "重量 650 g（资料未注明对应规格）。\n"
    )
    return _materials(
        description,
        ("货号", "颜色", "尺码", "净重(g)", "容量(L)"),
        (
            ("BG-BLK-S", "黑色", "小号", "520", "20"),
            ("BG-BLK-L", "黑色", "大号", "680", "30"),
        ),
    )


def _samescope_materials():
    description = (
        "# BG-2026-021 双肩背包 供应商描述\n"
        "面料：牛津布（整款通用）\n"
        "里料成分：100% 聚酯纤维\n"
        "## 规格说明\n"
        "小号净重 520 g。\n"
        "大号净重 680 g。\n"
        "## 防护性能\n"
        "面料表面防泼水处理。\n"
    )
    return _materials(
        description,
        ("货号", "颜色", "尺码", "净重(g)", "容量(L)"),
        (
            # 表格与描述对小号净重给出不同数值：同含义、同口径、范围重叠。
            ("BG-BLK-S", "黑色", "小号", "560", "20"),
            ("BG-BLK-L", "黑色", "大号", "680", "30"),
        ),
    )


def _missing_materials():
    description = (
        "# BG-2026-022 双肩背包 供应商描述\n"
        "面料：牛津布（整款通用）\n"
        "里料成分：100% 聚酯纤维\n"
        "## 规格说明\n"
        "小号净重 520 g。\n"
    )
    # 资料只覆盖小号：大号既没有净重也没有容量，也没有规格参数表图片。
    return _materials(
        description,
        ("货号", "颜色", "尺码", "净重(g)", "容量(L)"),
        (("BG-BLK-S", "黑色", "小号", "520", "20"),),
    )


def _blurry_materials():
    description = (
        "# BG-2026-023 双肩背包 供应商描述\n"
        "面料：牛津布（整款通用）\n"
        "里料成分：100% 聚酯纤维\n"
        "## 规格说明\n"
        "大号净重 680 g。\n"
        "## 防护性能\n"
        "面料表面防泼水处理。\n"
    )
    return _materials(
        description,
        ("货号", "颜色", "尺码", "净重(g)", "容量(L)"),
        (
            # 小号净重在表格里是空的，只有模糊的规格参数表图片提到它。
            ("BG-BLK-S", "黑色", "小号", "", "20"),
            ("BG-BLK-L", "黑色", "大号", "680", "30"),
        ),
    )


def _fabric_and_fiber_items(description: Any) -> list[dict[str, Any]]:
    return [
        nc._item(
            nc.SOURCE_DESCRIPTION,
            nc.DECLARED_MATERIAL,
            raw_value="牛津布",
            value="牛津布",
            scope=nc.SCOPE_PRODUCT,
            confidence=0.88,
            evidence=nc._text_evidence(description, "面料：牛津布（整款通用）"),
        ),
        nc._item(
            nc.SOURCE_DESCRIPTION,
            nc.DECLARED_MATERIAL,
            raw_value="100% 聚酯纤维",
            value="100% 聚酯纤维",
            scope=nc.SCOPE_PRODUCT,
            confidence=0.86,
            evidence=nc._text_evidence(description, "里料成分：100% 聚酯纤维"),
        ),
    ]


def _complete_normalize_raw(materials: Any) -> dict[str, Any]:
    description, table = materials
    return {
        "candidates": [
            *_fabric_and_fiber_items(description),
            nc._item(
                nc.SOURCE_DESCRIPTION,
                nc.MEANING_WEIGHT,
                raw_value="520 g",
                value="520",
                unit="g",
                caliber="净重",
                scope=nc.SCOPE_SKU,
                size="小号",
                color="黑色",
                confidence=0.86,
                evidence=nc._text_evidence(description, "小号净重 520 g"),
            ),
            nc._item(
                nc.SOURCE_SPEC_TABLE,
                nc.MEANING_WEIGHT,
                raw_value="520",
                value="520",
                unit="g",
                caliber="净重",
                scope=nc.SCOPE_SKU,
                size="小号",
                color="黑色",
                confidence=0.84,
                evidence=nc._cell_evidence(table, "D2", "净重(g)", "520"),
            ),
            nc._item(
                nc.SOURCE_IMAGE,
                nc.MEANING_WEIGHT,
                raw_value="520 g",
                value="520",
                unit="g",
                caliber="净重",
                scope=nc.SCOPE_SKU,
                size="小号",
                color="黑色",
                confidence=0.79,
                evidence=nc._image_evidence(_REGION_SMALL, "Size 小号｜净重 520 g"),
            ),
            nc._item(
                nc.SOURCE_SPEC_TABLE,
                nc.MEANING_WEIGHT,
                raw_value="680",
                value="680",
                unit="g",
                caliber="净重",
                scope=nc.SCOPE_SKU,
                size="大号",
                color="黑色",
                confidence=0.82,
                evidence=nc._cell_evidence(table, "D3", "净重(g)", "680"),
            ),
            # 范围未知的 650 g：取值已知、口径与范围未知，自成一组。
            nc._item(
                nc.SOURCE_DESCRIPTION,
                nc.MEANING_WEIGHT,
                raw_value="650 g",
                value="650",
                unit="g",
                caliber=None,
                scope=nc.SCOPE_UNKNOWN,
                confidence=0.72,
                evidence=nc._text_evidence(description, "重量 650 g"),
            ),
            nc._item(
                nc.SOURCE_SPEC_TABLE,
                nc.MEANING_CAPACITY,
                raw_value="20",
                value="20",
                unit="L",
                scope=nc.SCOPE_SKU,
                size="小号",
                color="黑色",
                confidence=0.83,
                evidence=nc._cell_evidence(table, "E2", "容量(L)", "20"),
            ),
            nc._item(
                nc.SOURCE_SPEC_TABLE,
                nc.MEANING_CAPACITY,
                raw_value="30",
                value="30",
                unit="L",
                scope=nc.SCOPE_SKU,
                size="大号",
                color="黑色",
                confidence=0.81,
                evidence=nc._cell_evidence(table, "E3", "容量(L)", "30"),
            ),
        ]
    }


def _samescope_normalize_raw(materials: Any) -> dict[str, Any]:
    description, table = materials
    return {
        "candidates": [
            *_fabric_and_fiber_items(description),
            nc._item(
                nc.SOURCE_DESCRIPTION,
                nc.MEANING_WEIGHT,
                raw_value="520 g",
                value="520",
                unit="g",
                caliber="净重",
                scope=nc.SCOPE_SKU,
                size="小号",
                color="黑色",
                confidence=0.86,
                evidence=nc._text_evidence(description, "小号净重 520 g"),
            ),
            nc._item(
                nc.SOURCE_SPEC_TABLE,
                nc.MEANING_WEIGHT,
                raw_value="560",
                value="560",
                unit="g",
                caliber="净重",
                scope=nc.SCOPE_SKU,
                size="小号",
                color="黑色",
                confidence=0.84,
                evidence=nc._cell_evidence(table, "D2", "净重(g)", "560"),
            ),
            nc._item(
                nc.SOURCE_SPEC_TABLE,
                nc.MEANING_WEIGHT,
                raw_value="680",
                value="680",
                unit="g",
                caliber="净重",
                scope=nc.SCOPE_SKU,
                size="大号",
                color="黑色",
                confidence=0.82,
                evidence=nc._cell_evidence(table, "D3", "净重(g)", "680"),
            ),
            nc._item(
                nc.SOURCE_SPEC_TABLE,
                nc.MEANING_CAPACITY,
                raw_value="20",
                value="20",
                unit="L",
                scope=nc.SCOPE_SKU,
                size="小号",
                color="黑色",
                confidence=0.83,
                evidence=nc._cell_evidence(table, "E2", "容量(L)", "20"),
            ),
            nc._item(
                nc.SOURCE_SPEC_TABLE,
                nc.MEANING_CAPACITY,
                raw_value="30",
                value="30",
                unit="L",
                scope=nc.SCOPE_SKU,
                size="大号",
                color="黑色",
                confidence=0.81,
                evidence=nc._cell_evidence(table, "E3", "容量(L)", "30"),
            ),
        ]
    }


def _missing_normalize_raw(materials: Any) -> dict[str, Any]:
    description, table = materials
    return {
        "candidates": [
            *_fabric_and_fiber_items(description),
            nc._item(
                nc.SOURCE_DESCRIPTION,
                nc.MEANING_WEIGHT,
                raw_value="520 g",
                value="520",
                unit="g",
                caliber="净重",
                scope=nc.SCOPE_SKU,
                size="小号",
                color="黑色",
                confidence=0.86,
                evidence=nc._text_evidence(description, "小号净重 520 g"),
            ),
            nc._item(
                nc.SOURCE_SPEC_TABLE,
                nc.MEANING_WEIGHT,
                raw_value="520",
                value="520",
                unit="g",
                caliber="净重",
                scope=nc.SCOPE_SKU,
                size="小号",
                color="黑色",
                confidence=0.84,
                evidence=nc._cell_evidence(table, "D2", "净重(g)", "520"),
            ),
            nc._item(
                nc.SOURCE_SPEC_TABLE,
                nc.MEANING_CAPACITY,
                raw_value="20",
                value="20",
                unit="L",
                scope=nc.SCOPE_SKU,
                size="小号",
                color="黑色",
                confidence=0.83,
                evidence=nc._cell_evidence(table, "E2", "容量(L)", "20"),
            ),
        ]
    }


def _blurry_normalize_raw(materials: Any) -> dict[str, Any]:
    description, table = materials
    return {
        "candidates": [
            *_fabric_and_fiber_items(description),
            nc._item(
                nc.SOURCE_DESCRIPTION,
                nc.MEANING_WEIGHT,
                raw_value="680 g",
                value="680",
                unit="g",
                caliber="净重",
                scope=nc.SCOPE_SKU,
                size="大号",
                color="黑色",
                confidence=0.86,
                evidence=nc._text_evidence(description, "大号净重 680 g"),
            ),
            nc._item(
                nc.SOURCE_SPEC_TABLE,
                nc.MEANING_WEIGHT,
                raw_value="680",
                value="680",
                unit="g",
                caliber="净重",
                scope=nc.SCOPE_SKU,
                size="大号",
                color="黑色",
                confidence=0.82,
                evidence=nc._cell_evidence(table, "D3", "净重(g)", "680"),
            ),
            # 模糊图上的关键参数：数字不可辨认，一律保留未知，不猜数。
            nc._item(
                nc.SOURCE_IMAGE,
                nc.MEANING_WEIGHT,
                raw_value="净重数字模糊，无法辨认",
                value=None,
                unit="g",
                caliber="净重",
                scope=nc.SCOPE_SKU,
                size="小号",
                color="黑色",
                confidence=0.31,
                evidence=nc._image_evidence(_REGION_SMALL, "Size 小号｜净重数字模糊，无法辨认"),
            ),
            nc._item(
                nc.SOURCE_IMAGE,
                nc.MEANING_CAPACITY,
                raw_value="容量数字模糊，无法辨认",
                value=None,
                unit="L",
                scope=nc.SCOPE_SKU,
                size="小号",
                color="黑色",
                confidence=0.31,
                evidence=nc._image_evidence(
                    _REGION_SMALL_CAPACITY, "Size 小号｜容量数字模糊，无法辨认"
                ),
            ),
            nc._item(
                nc.SOURCE_SPEC_TABLE,
                nc.MEANING_CAPACITY,
                raw_value="20",
                value="20",
                unit="L",
                scope=nc.SCOPE_SKU,
                size="小号",
                color="黑色",
                confidence=0.83,
                evidence=nc._cell_evidence(table, "E2", "容量(L)", "20"),
            ),
            nc._item(
                nc.SOURCE_SPEC_TABLE,
                nc.MEANING_CAPACITY,
                raw_value="30",
                value="30",
                unit="L",
                scope=nc.SCOPE_SKU,
                size="大号",
                color="黑色",
                confidence=0.81,
                evidence=nc._cell_evidence(table, "E3", "容量(L)", "30"),
            ),
        ]
    }


def _water_claim(description: Any, value: str, quote: str, confidence: float) -> dict[str, Any]:
    return {
        "attribute": CLAIM_WATER_RESISTANCE,
        "label": CLAIM_LABELS[CLAIM_WATER_RESISTANCE],
        "value": value,
        "scope": nc.SCOPE_PRODUCT,
        "confidence": confidence,
        "evidence": nc._text_evidence(description, quote),
    }


def _compatible_judgment(judgment_id: str) -> dict[str, Any]:
    return {
        "judgment_id": judgment_id,
        "candidate_ids": [
            "nrm:fabric_type:not_applicable:牛津布:-:product",
            "nrm:fiber_composition:not_applicable:100% 聚酯纤维:-:product",
        ],
        "relation": RELATION_COMPATIBLE,
        "attribute": nc.DECLARED_MATERIAL,
        "caliber": nc.CALIBER_NOT_APPLICABLE,
        "rationale": "牛津布是织物类型、聚酯纤维是纤维成分：两者描述不同维度，同一款面料可以既是牛津布又由聚酯纤维织成，不构成互斥。",
        "knowledge_refs": [_KNOWLEDGE_FABRIC_VS_FIBER],
    }


def _complete_semantic_raw(materials: Any) -> dict[str, Any]:
    description, _table = materials
    return {
        "claims": [
            _water_claim(description, "防泼水", "面料表面防泼水处理", 0.82),
            _water_claim(description, "防水", "拉链处防水压胶", 0.78),
        ],
        "judgments": [
            _compatible_judgment("jdg-0001"),
            {
                "judgment_id": "jdg-0002",
                "candidate_ids": [
                    "nrm:weight:net:520:g:sku",
                    "nrm:weight:net:680:g:sku",
                ],
                "relation": RELATION_SCOPE_DIFFERS,
                "attribute": nc.MEANING_WEIGHT,
                "caliber": nc.CALIBER_NET,
                "rationale": "520 g 只覆盖小号、680 g 只覆盖大号，适用范围不重叠：不同规格可以有不同净重，不构成冲突。",
                "knowledge_refs": [],
            },
            {
                "judgment_id": "jdg-0003",
                "candidate_ids": ["nrm:weight:unknown:650:g:unknown"],
                "relation": RELATION_SCOPE_UNKNOWN,
                "attribute": nc.MEANING_WEIGHT,
                "caliber": nc.CALIBER_UNKNOWN,
                "rationale": "资料未注明 650 g 对应哪个规格：取值已知但适用范围未知，既不并入任何规格，也不参与冲突判定，单独待核实。",
                "knowledge_refs": [],
            },
            {
                "judgment_id": "jdg-0004",
                "candidate_ids": [
                    f"{CANDIDATE_PREFIX_CLAIM}:{CLAIM_WATER_RESISTANCE}:防泼水:product",
                    f"{CANDIDATE_PREFIX_CLAIM}:{CLAIM_WATER_RESISTANCE}:防水:product",
                ],
                "relation": RELATION_SEMANTIC_DIFFERENCE,
                "attribute": CLAIM_WATER_RESISTANCE,
                "caliber": nc.CALIBER_NOT_APPLICABLE,
                "rationale": "防泼水与防水不是同一强度的性能声明：现有证据只支持面料表面防泼水，拉链处压胶不足以支持整款防水声明。",
                "knowledge_refs": [_KNOWLEDGE_WATERPROOF],
            },
        ],
    }


def _samescope_semantic_raw(materials: Any) -> dict[str, Any]:
    description, _table = materials
    return {
        "claims": [_water_claim(description, "防泼水", "面料表面防泼水处理", 0.82)],
        "judgments": [
            _compatible_judgment("jdg-0001"),
            {
                "judgment_id": "jdg-0002",
                "candidate_ids": [
                    "nrm:weight:net:520:g:sku",
                    "nrm:weight:net:560:g:sku",
                ],
                "relation": RELATION_MUTUALLY_EXCLUSIVE,
                "attribute": nc.MEANING_WEIGHT,
                "caliber": nc.CALIBER_NET,
                "rationale": "描述与报价表都声明小号净重，含义、口径与适用范围完全相同，却给出 520 g 与 560 g 两个规范值：同范围矛盾，必须人工核实。",
                "knowledge_refs": [],
            },
            {
                "judgment_id": "jdg-0003",
                "candidate_ids": [
                    "nrm:weight:net:520:g:sku",
                    "nrm:weight:net:680:g:sku",
                ],
                "relation": RELATION_SCOPE_DIFFERS,
                "attribute": nc.MEANING_WEIGHT,
                "caliber": nc.CALIBER_NET,
                "rationale": "520 g 只覆盖小号、680 g 只覆盖大号，适用范围不重叠：不同规格可以有不同净重，不构成冲突。",
                "knowledge_refs": [],
            },
        ],
    }


def _missing_semantic_raw(materials: Any) -> dict[str, Any]:
    _description, _table = materials
    return {"claims": [], "judgments": [_compatible_judgment("jdg-0001")]}


def _blurry_semantic_raw(materials: Any) -> dict[str, Any]:
    description, _table = materials
    return {
        "claims": [_water_claim(description, "防泼水", "面料表面防泼水处理", 0.82)],
        "judgments": [_compatible_judgment("jdg-0001")],
    }


def _invalid_semantic_raw(materials: Any) -> dict[str, Any]:
    """夹具试图用多数票挑一个「正确」值：结构上多出字段，整体丢弃。"""
    payload = _complete_semantic_raw(materials)
    payload["judgments"] = [
        {
            **_compatible_judgment("jdg-0001"),
            "majority_vote": "牛津布",
            "selected_candidate_id": "nrm:fabric_type:not_applicable:牛津布:-:product",
        }
    ]
    return payload


def _illegal_semantic_raw(materials: Any) -> dict[str, Any]:
    """夹具引用了不存在的候选 ID：对应判断整条作废，其余判断照常处理。"""
    payload = _complete_semantic_raw(materials)
    payload["judgments"] = [
        _compatible_judgment("jdg-0001"),
        {
            "judgment_id": "jdg-9001",
            "candidate_ids": ["nrm:weight:net:999:g:product"],
            "relation": RELATION_MUTUALLY_EXCLUSIVE,
            "attribute": nc.MEANING_WEIGHT,
            "caliber": nc.CALIBER_NET,
            "rationale": "引用了一个本次并不存在的候选。",
            "knowledge_refs": [],
        },
        {
            "judgment_id": "jdg-9002",
            "candidate_ids": [
                f"{CANDIDATE_PREFIX_CLAIM}:{CLAIM_WATER_RESISTANCE}:防尘:product"
            ],
            "relation": RELATION_SEMANTIC_DIFFERENCE,
            "attribute": CLAIM_WATER_RESISTANCE,
            "caliber": nc.CALIBER_NOT_APPLICABLE,
            "rationale": "引用了一个本次并不存在的声明候选。",
            "knowledge_refs": [],
        },
    ]
    return payload


@dataclass(frozen=True)
class _Sample:
    """一个 #19 回放样本：资料、#18 规范化夹具输出、语义夹具输出与是否需要图片。"""

    sample_id: str
    materials: tuple[Any, ...]
    normalize_raw: dict[str, Any]
    semantic_raw: dict[str, Any]
    requires_image: bool


def _build_sample(sample_id: str) -> _Sample | None:
    if sample_id in (COMPLETE_SAMPLE_ID, INVALID_SAMPLE_ID, ILLEGAL_SAMPLE_ID):
        materials = _complete_materials()
        normalize_raw = _complete_normalize_raw(materials)
        requires_image = True
        if sample_id == INVALID_SAMPLE_ID:
            semantic_raw = _invalid_semantic_raw(materials)
        elif sample_id == ILLEGAL_SAMPLE_ID:
            semantic_raw = _illegal_semantic_raw(materials)
        else:
            semantic_raw = _complete_semantic_raw(materials)
    elif sample_id == SAMESCOPE_SAMPLE_ID:
        materials = _samescope_materials()
        normalize_raw = _samescope_normalize_raw(materials)
        semantic_raw = _samescope_semantic_raw(materials)
        requires_image = False
    elif sample_id == MISSING_SAMPLE_ID:
        materials = _missing_materials()
        normalize_raw = _missing_normalize_raw(materials)
        semantic_raw = _missing_semantic_raw(materials)
        requires_image = False
    elif sample_id == BLURRY_SAMPLE_ID:
        materials = _blurry_materials()
        normalize_raw = _blurry_normalize_raw(materials)
        semantic_raw = _blurry_semantic_raw(materials)
        requires_image = True
    else:
        return None
    return _Sample(
        sample_id=sample_id,
        materials=tuple(materials),
        normalize_raw=normalize_raw,
        semantic_raw=semantic_raw,
        requires_image=requires_image,
    )


_SAMPLE_CACHE: dict[str, _Sample | None] = {}


def _sample(sample_id: str) -> _Sample | None:
    if sample_id not in _SAMPLE_CACHE:
        _SAMPLE_CACHE[sample_id] = _build_sample(sample_id)
    return _SAMPLE_CACHE[sample_id]


def _register_into_normalize() -> None:
    """把 #19 的样本登记到 #18 的夹具表：#19 只消费 #18 的输出，不重写其分组逻辑。"""
    for sample_id in FIXTURE_SAMPLE_IDS:
        if sample_id in nc._FIXTURE_CACHE:
            continue
        sample = _sample(sample_id)
        if sample is None:
            continue
        sections, error = text_candidates._assemble(sample.materials)
        if error is not None:
            continue
        nc._FIXTURE_CACHE[sample_id] = nc._Fixture(
            materials=sample.materials,
            raw_output=sample.normalize_raw,
            requires_image=sample.requires_image,
            input_digest=nc._input_digest(sections, sample.requires_image),
        )


_register_into_normalize()


def fixture_materials(sample_id: str) -> tuple[Any, ...]:
    """回放样本对应的资料清单；测试与演示用它上传与夹具完全一致的资料字节。"""
    sample = _sample(sample_id)
    return sample.materials if sample is not None else ()


def fixture_requires_image(sample_id: str) -> bool:
    """该样本是否需要一张规格参数表图片才能命中回放。"""
    sample = _sample(sample_id)
    return bool(sample is not None and sample.requires_image)


# --- 语义夹具校验 -------------------------------------------------------


def _validate_semantic_raw(payload: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | None:
    """校验语义夹具输出结构；不合格返回 None，调用方不得返回残缺结果。

    字段集合是严格白名单：任何多余字段（尤其是任何「选一个值」「自动确认」「投票」
    之类的字段）都使整份输出作废，从结构上禁止多数表决与自动确认。
    """
    if not isinstance(payload, dict):
        return None
    if set(payload.keys()) != _SEMANTIC_KEYS:
        return None
    raw_claims = payload.get("claims")
    raw_judgments = payload.get("judgments")
    if not isinstance(raw_claims, list) or not isinstance(raw_judgments, list):
        return None

    claims: list[dict[str, Any]] = []
    for item in raw_claims:
        if not isinstance(item, dict) or set(item.keys()) != _CLAIM_KEYS:
            return None
        attribute = item.get("attribute")
        label = item.get("label")
        value = item.get("value")
        scope = item.get("scope")
        confidence = item.get("confidence")
        evidence = item.get("evidence")
        if not isinstance(attribute, str) or not attribute.strip():
            return None
        if not isinstance(label, str) or not label.strip():
            return None
        if not isinstance(value, str) or not value.strip():
            return None
        if scope not in nc.ALLOWED_SCOPES:
            return None
        if not _is_number(confidence) or not (0.0 <= float(confidence) <= 1.0):
            return None
        if not isinstance(evidence, dict) or set(evidence.keys()) != _CLAIM_EVIDENCE_KEYS:
            return None
        source_digest = evidence.get("source_digest")
        quote = evidence.get("quote")
        locator = evidence.get("locator")
        if not isinstance(source_digest, str) or not source_digest.strip():
            return None
        if not isinstance(quote, str) or not quote:
            return None
        if not text_candidates._valid_locator(locator):
            return None
        claims.append(
            {
                "attribute": attribute,
                "label": label,
                "value": value,
                "scope": scope,
                "confidence": float(confidence),
                "evidence": {
                    "source_digest": source_digest,
                    "locator": dict(locator),
                    "quote": quote,
                },
            }
        )

    judgments: list[dict[str, Any]] = []
    for item in raw_judgments:
        if not isinstance(item, dict) or set(item.keys()) != _JUDGMENT_KEYS:
            return None
        judgment_id = item.get("judgment_id")
        candidate_ids = item.get("candidate_ids")
        relation = item.get("relation")
        attribute = item.get("attribute")
        caliber = item.get("caliber")
        rationale = item.get("rationale")
        knowledge_refs = item.get("knowledge_refs")
        if not isinstance(judgment_id, str) or not judgment_id.strip():
            return None
        if not isinstance(candidate_ids, list) or not candidate_ids:
            return None
        if any(not isinstance(value, str) or not value.strip() for value in candidate_ids):
            return None
        if relation not in ALLOWED_RELATIONS:
            return None
        if not isinstance(attribute, str) or not attribute.strip():
            return None
        if caliber is not None and not isinstance(caliber, str):
            return None
        # 没有理由的判断一律不合格：不允许静默丢弃任何一条证据。
        if not isinstance(rationale, str) or not rationale.strip():
            return None
        if not isinstance(knowledge_refs, list):
            return None
        normalized_refs: list[dict[str, str]] = []
        for ref in knowledge_refs:
            if not isinstance(ref, dict) or set(ref.keys()) != _KNOWLEDGE_KEYS:
                return None
            for key in ("source", "version", "statement"):
                if not isinstance(ref.get(key), str) or not ref[key].strip():
                    return None
            normalized_refs.append(
                {
                    "source": ref["source"],
                    "version": ref["version"],
                    "statement": ref["statement"],
                }
            )
        judgments.append(
            {
                "judgment_id": judgment_id,
                "candidate_ids": list(candidate_ids),
                "relation": relation,
                "attribute": attribute,
                "caliber": caliber,
                "rationale": rationale,
                "knowledge_refs": normalized_refs,
            }
        )
    return claims, judgments


# --- 候选、比较与问题 ---------------------------------------------------


def _group_candidate(group: dict[str, Any]) -> dict[str, Any]:
    return {
        "candidate_id": _group_candidate_id(group),
        "kind": "normalized_group",
        "attribute": group["attribute"],
        "label": group["label"],
        "caliber": group["caliber"],
        "caliber_label": group["caliber_label"],
        "value": group["normalized_value"],
        "unit": group["normalized_unit"],
        "scope": group["scope"],
        "scope_label": group["scope_label"],
        "applicable_sku_ids": list(group["applicable_sku_ids"]),
        "group_id": group["group_id"],
        "evidence_count": group["evidence_count"],
        "evidence": [
            _evidence_payload(source["evidence"]) for source in group["sources"]
        ],
        "source": AI_SOURCE,
        "confirmed": False,
    }


def _claim_candidate(claim: dict[str, Any], asset_id: str) -> dict[str, Any]:
    locator = dict(claim["evidence"]["locator"])
    source_kind = (
        nc.SOURCE_SPEC_TABLE
        if locator.get("kind") == text_candidates.LOCATOR_CELL
        else nc.SOURCE_DESCRIPTION
    )
    evidence = {
        "source_kind": source_kind,
        "asset_id": asset_id,
        "image_id": None,
        "digest": claim["evidence"]["source_digest"],
        "locator": locator,
        "region": None,
        "quote": claim["evidence"]["quote"],
        "verified": True,
    }
    return {
        "candidate_id": _claim_candidate_id(claim),
        "kind": "claim",
        "attribute": claim["attribute"],
        "label": claim["label"],
        "caliber": nc.CALIBER_NOT_APPLICABLE,
        "caliber_label": nc.CALIBER_LABELS[nc.CALIBER_NOT_APPLICABLE],
        "value": claim["value"],
        "unit": None,
        "scope": claim["scope"],
        "scope_label": nc.SCOPE_LABELS.get(claim["scope"], claim["scope"]),
        "applicable_sku_ids": [],
        "group_id": None,
        "evidence_count": 1,
        "confidence": claim["confidence"],
        "evidence": [_evidence_payload(evidence)],
        "source": AI_SOURCE,
        "confirmed": False,
    }


def _issue_key(
    rule: str,
    category: str,
    code: str,
    attribute: str | None,
    caliber: str | None,
    candidate_ids: list[str],
    sku_ids: list[str],
) -> str:
    payload = "|".join(
        [
            rule,
            category,
            code,
            attribute or "",
            caliber or "",
            ",".join(sorted(set(candidate_ids))),
            ",".join(sorted(set(sku_ids))),
        ]
    )
    return _digest(payload.encode("utf-8"))


def _make_issue(
    *,
    rule: str,
    category: str,
    level: str,
    code: str,
    attribute: str | None,
    attribute_label: str | None,
    caliber: str | None,
    candidates: list[dict[str, Any]],
    related_sku_ids: list[str],
    reason: str,
    remediation: str,
    recheck: str,
    knowledge_refs: list[dict[str, str]] | None = None,
    evidence_override: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    rule_record = RULE_BY_NAME[rule]
    candidate_ids = [candidate["candidate_id"] for candidate in candidates]
    evidence = (
        evidence_override
        if evidence_override is not None
        else [item for candidate in candidates for item in candidate.get("evidence", [])]
    )
    key = _issue_key(
        rule, category, code, attribute, caliber, candidate_ids, related_sku_ids
    )
    return {
        "issue_id": f"iss-{key[:16]}",
        "issue_key": key,
        "rule": rule,
        "rule_version": rule_record["version"],
        "rule_source": rule_record["source"],
        "rule_source_kind": rule_record["source_kind"],
        "rule_declared_level": rule_record["declared_level"],
        "level": level,
        "level_label": LEVEL_LABELS[level],
        "blocking": level == LEVEL_BLOCKING,
        "category": category,
        "category_label": CATEGORY_LABELS[category],
        "code": code,
        "attribute": attribute,
        "attribute_label": attribute_label,
        "caliber": caliber,
        "caliber_label": nc.CALIBER_LABELS.get(caliber or "", caliber),
        "related_sku_ids": sorted(set(related_sku_ids)),
        "candidate_ids": candidate_ids,
        "evidence": _dedup(evidence),
        "knowledge_refs": list(knowledge_refs or []),
        "reason": reason,
        "remediation": remediation,
        "recheck": recheck,
        "status": STATUS_OPEN,
        "confirmed": False,
        "locate": _locate(candidates, related_sku_ids),
    }


def _pair_conflicts(groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同含义、同口径、适用范围重叠且规范值不同：逐对比较，只有重叠才算冲突。"""
    scoped = [group for group in groups if group["scope"] != nc.SCOPE_UNKNOWN]
    pairs: list[dict[str, Any]] = []
    for left in range(len(scoped)):
        for right in range(left + 1, len(scoped)):
            first, second = scoped[left], scoped[right]
            if first["attribute"] != second["attribute"]:
                continue
            if first["caliber"] != second["caliber"]:
                continue
            if first["normalized_value"] == second["normalized_value"]:
                continue
            overlap = sorted(
                set(first["applicable_sku_ids"]) & set(second["applicable_sku_ids"])
            )
            if not overlap:
                continue
            pairs.append(
                {
                    "left": first,
                    "right": second,
                    "overlapping_sku_ids": overlap,
                }
            )
    return pairs


def _unconvertible_meaning(item: dict[str, Any]) -> tuple[str | None, str | None]:
    """单列项的含义与口径：#18 的单列项只保留声明口径，这里只为分级重新解析一次。"""
    attribute = item.get("attribute")
    if not isinstance(attribute, str) or attribute not in nc.TEMPLATE_BY_ATTRIBUTE:
        return None, None
    template = nc.TEMPLATE_BY_ATTRIBUTE[attribute]
    caliber, _reason = nc._resolve_caliber(template, item.get("declared_caliber"))
    return attribute, caliber


def _coverage(
    groups: list[dict[str, Any]],
    unconvertible: list[dict[str, Any]],
    all_sku_ids: list[str],
) -> dict[str, dict[str, Any]]:
    """按属性模板字段统计覆盖情况。

    必填字段一律检查（资料完全没提到也算缺口）；非必填字段只在本次资料实际提到时才检查，
    避免把「本次没打算提供」的可选属性写成噪声。
    """
    present: set[tuple[str, str]] = set()
    for group in groups:
        present.add((str(group["attribute"]), str(group["caliber"])))
    for item in unconvertible:
        attribute, caliber = _unconvertible_meaning(item)
        if attribute is not None and caliber is not None:
            present.add((attribute, caliber))

    coverage: dict[str, dict[str, Any]] = {}
    for meaning, code in sorted(FIELD_BY_MEANING.items()):
        field = attributes.FIELD_BY_CODE[code]
        required = bool(field["required"])
        if not required and meaning not in present:
            continue
        applicable: set[str] = set()
        product_declared = False
        for group in groups:
            if (group["attribute"], group["caliber"]) != meaning:
                continue
            applicable.update(group["applicable_sku_ids"])
            if group["scope"] == nc.SCOPE_PRODUCT:
                product_declared = True
        missing = sorted(set(all_sku_ids) - applicable)
        coverage[code] = {
            "field_code": code,
            "attribute": meaning[0],
            "caliber": meaning[1],
            "required": required,
            "applicable_level": str(field["applicable_level"]),
            "applicable_sku_ids": sorted(applicable),
            "missing_sku_ids": missing,
            "covered": not missing,
            "product_declared": product_declared,
        }
    return coverage


def _template_payload() -> dict[str, Any]:
    return {
        "version": FIXTURE_TEMPLATE_VERSION,
        "output_contract_version": FIXTURE_OUTPUT_CONTRACT_VERSION,
        "rules": [dict(rule) for rule in RULES],
        "relations": [
            {"relation": key, "label": label} for key, label in RELATION_LABELS.items()
        ],
        "categories": [
            {"category": key, "label": label} for key, label in CATEGORY_LABELS.items()
        ],
        "levels": [{"level": key, "label": label} for key, label in LEVEL_LABELS.items()],
        "required_fields": [
            {
                "field_code": code,
                "required": bool(field["required"]),
                "applicable_level": str(field["applicable_level"]),
            }
            for code, field in attributes.FIELD_BY_CODE.items()
        ],
    }


def run_replay(
    *,
    sample_id: str,
    template_version: str,
    output_contract_version: str,
    product_id: str,
    materials: list[Any],
    image_id: str | None,
    active_skus: list[Any],
) -> ConflictOutcome:
    """复用 #18 的规范化结果，再做语义层冲突分析并列出待核实问题。

    本函数不写任何存储：问题集合完全由本次输入确定性推导，``issue_key`` 与 ``issue_id``
    只取决于规则、类别、属性、口径、候选 ID 与关联 SKU，因此重复分析同一输入得到同样的
    问题集合，不会重复开问题。
    """
    if not materials:
        return ConflictOutcome(
            422,
            {"code": nc.NO_MATERIAL_CODE, "message": "冲突分析至少需要一份本次资料"},
            False,
        )

    sample = _sample(sample_id)
    if (
        sample is None
        or template_version != FIXTURE_TEMPLATE_VERSION
        or output_contract_version != FIXTURE_OUTPUT_CONTRACT_VERSION
    ):
        return ConflictOutcome(
            409,
            {
                "code": REPLAY_MISS_CODE,
                "message": "没有匹配的回放夹具，请更换样本或停止",
                "options": list(REPLAY_MISS_OPTIONS),
            },
            False,
        )

    # 第一层：直接消费 #18 的规范化输出，不重写其分组、换算与证据校验逻辑。
    normalized = nc.run_replay(
        sample_id=sample_id,
        template_version=nc.FIXTURE_TEMPLATE_VERSION,
        output_contract_version=nc.FIXTURE_OUTPUT_CONTRACT_VERSION,
        product_id=product_id,
        materials=list(materials),
        image_id=image_id,
        active_skus=active_skus,
    )
    if not normalized.succeeded:
        return ConflictOutcome(normalized.status_code, normalized.body, False)

    groups: list[dict[str, Any]] = list(normalized.body["groups"])
    unconvertible: list[dict[str, Any]] = list(normalized.body["unconvertible"])
    all_sku_ids: list[str] = list(normalized.body["input_summary"]["active_sku_ids"])

    sections, error = text_candidates._assemble(list(materials))
    if error is not None:
        return ConflictOutcome(422, {"code": error[0], "message": error[1]}, False)
    materials_by_digest: dict[str, Any] = {}
    for material in sorted(materials, key=lambda item: item.asset_id):
        materials_by_digest.setdefault(_digest(material.data), material)
    sections_by_asset: dict[str, list[Any]] = {}
    for section in sections:
        sections_by_asset.setdefault(section.asset_id, []).append(section)

    # 第二层：语义夹具（声明型候选 + 语义判断）。
    validated = _validate_semantic_raw(sample.semantic_raw)
    if validated is None:
        return ConflictOutcome(
            502,
            {
                "code": OUTPUT_INVALID_CODE,
                "message": "语义分析输入不符合契约，已整体丢弃",
            },
            False,
        )
    raw_claims, raw_judgments = validated

    rejected: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = [_group_candidate(group) for group in groups]
    for claim in raw_claims:
        source = materials_by_digest.get(claim["evidence"]["source_digest"])
        if source is None:
            rejected.append(
                {
                    "code": CLAIM_EVIDENCE_NOT_IN_SCOPE_CODE,
                    "attribute": claim["attribute"],
                    "message": "声明候选的证据来源不属于本次资料",
                }
            )
            continue
        if not text_candidates._locator_resolves(
            sections_by_asset.get(source.asset_id, []),
            claim["evidence"]["locator"],
            claim["evidence"]["quote"],
        ):
            rejected.append(
                {
                    "code": CLAIM_EVIDENCE_UNLOCATABLE_CODE,
                    "attribute": claim["attribute"],
                    "message": "无法在本次资料中定位该声明的证据，不作为可信候选",
                }
            )
            continue
        candidates.append(_claim_candidate(claim, source.asset_id))

    by_id: dict[str, dict[str, Any]] = {
        candidate["candidate_id"]: candidate for candidate in candidates
    }

    comparisons: list[dict[str, Any]] = []
    judgments: list[dict[str, Any]] = []
    for judgment in raw_judgments:
        illegal = [
            candidate_id
            for candidate_id in judgment["candidate_ids"]
            if candidate_id not in by_id
        ]
        if illegal:
            rejected.append(
                {
                    "code": CANDIDATE_ID_ILLEGAL_CODE,
                    "judgment_id": judgment["judgment_id"],
                    "candidate_ids": list(judgment["candidate_ids"]),
                    "message": "语义判断引用了本次不存在的候选 ID，该判断整条作废",
                }
            )
            continue
        referenced = [by_id[candidate_id] for candidate_id in judgment["candidate_ids"]]
        judgments.append({**judgment, "candidates": referenced})
        comparisons.append(
            {
                "comparison_id": f"cmp-{judgment['judgment_id']}",
                "judgment_id": judgment["judgment_id"],
                "relation": judgment["relation"],
                "relation_label": RELATION_LABELS[judgment["relation"]],
                "attribute": judgment["attribute"],
                "caliber": judgment["caliber"],
                "candidate_ids": list(judgment["candidate_ids"]),
                "rationale": judgment["rationale"],
                "knowledge_refs": list(judgment["knowledge_refs"]),
                "evidence": _dedup(
                    [
                        item
                        for candidate in referenced
                        for item in candidate.get("evidence", [])
                    ]
                ),
                "confirmed": False,
            }
        )

    coverage = _coverage(groups, unconvertible, all_sku_ids)

    issues: list[dict[str, Any]] = []

    # 关键冲突：逐对比较同含义、同口径、范围重叠且规范值不同的分组。
    pairs = _pair_conflicts(groups)
    explained: set[frozenset[str]] = set()
    for judgment in judgments:
        if judgment["relation"] != RELATION_MUTUALLY_EXCLUSIVE:
            continue
        key = frozenset(judgment["candidate_ids"])
        matched = next(
            (
                pair
                for pair in pairs
                if frozenset(
                    {
                        _group_candidate_id(pair["left"]),
                        _group_candidate_id(pair["right"]),
                    }
                )
                == key
            ),
            None,
        )
        if matched is None:
            issues.append(
                _make_issue(
                    rule=RULE_FACT_SCOPE,
                    category=CATEGORY_CRITICAL_CONFLICT,
                    level=LEVEL_BLOCKING,
                    code="SEMANTIC_EXCLUSIVE",
                    attribute=judgment["attribute"],
                    attribute_label=_attribute_label(judgment["attribute"]),
                    caliber=judgment["caliber"],
                    candidates=judgment["candidates"],
                    related_sku_ids=_union_sku_ids(judgment["candidates"]),
                    reason=judgment["rationale"],
                    remediation="人工核实两条候选的适用范围与依据，确认其中一条或补件；不得由系统择一。",
                    recheck="重新执行冲突分析，确认该问题不再出现后才可继续生成与审批。",
                    knowledge_refs=judgment["knowledge_refs"],
                )
            )
            continue
        explained.add(key)
        issues.append(
            _make_issue(
                rule=RULE_FACT_SCOPE,
                category=CATEGORY_CRITICAL_CONFLICT,
                level=LEVEL_BLOCKING,
                code=nc.VALUE_CONFLICT_CODE,
                attribute=matched["left"]["attribute"],
                attribute_label=matched["left"]["label"],
                caliber=matched["left"]["caliber"],
                candidates=[
                    _group_candidate(matched["left"]),
                    _group_candidate(matched["right"]),
                ],
                related_sku_ids=matched["overlapping_sku_ids"],
                reason=judgment["rationale"],
                remediation="人工核实两条候选的适用范围与依据，确认其中一条或补件；不得由系统择一。",
                recheck="重新执行冲突分析，确认该问题不再出现后才可继续生成与审批。",
                knowledge_refs=judgment["knowledge_refs"],
            )
        )
    for pair in pairs:
        key = frozenset(
            {
                _group_candidate_id(pair["left"]),
                _group_candidate_id(pair["right"]),
            }
        )
        if key in explained:
            continue
        issues.append(
            _make_issue(
                rule=RULE_FACT_SCOPE,
                category=CATEGORY_CRITICAL_CONFLICT,
                level=LEVEL_BLOCKING,
                code=nc.VALUE_CONFLICT_CODE,
                attribute=pair["left"]["attribute"],
                attribute_label=pair["left"]["label"],
                caliber=pair["left"]["caliber"],
                candidates=[
                    _group_candidate(pair["left"]),
                    _group_candidate(pair["right"]),
                ],
                related_sku_ids=pair["overlapping_sku_ids"],
                reason=(
                    f"同一含义与口径在重叠的适用范围上出现不同规范值："
                    f"{pair['left']['normalized_value']} 与 {pair['right']['normalized_value']}。"
                ),
                remediation="人工核实两条候选的适用范围与依据，确认其中一条或补件；不得由系统择一。",
                recheck="重新执行冲突分析，确认该问题不再出现后才可继续生成与审批。",
            )
        )

    # 语义判断产生的其他问题。
    for judgment in judgments:
        relation = judgment["relation"]
        if relation == RELATION_MUTUALLY_EXCLUSIVE:
            continue
        if relation == RELATION_COMPATIBLE:
            # 不互斥：只保留对照记录，不开问题。
            continue
        attribute = judgment["attribute"]
        attribute_label = _attribute_label(attribute)
        if relation == RELATION_SEMANTIC_DIFFERENCE:
            issues.append(
                _make_issue(
                    rule=RULE_CLAIM_SUPPORT,
                    category=CATEGORY_SEMANTIC_DIFFERENCE,
                    level=LEVEL_BLOCKING,
                    code="CLAIM_SEMANTIC_DIFFERENCE",
                    attribute=attribute,
                    attribute_label=attribute_label,
                    caliber=judgment["caliber"],
                    candidates=judgment["candidates"],
                    related_sku_ids=_union_sku_ids(judgment["candidates"]),
                    reason=judgment["rationale"],
                    remediation="补件证明更强的声明，或把文案改写为证据支持的那一档；不得凭知识引用替商品背书。",
                    recheck="修正后重新执行冲突分析与语义复核，确认无依据声明已消失。",
                    knowledge_refs=judgment["knowledge_refs"],
                )
            )
            continue
        if relation == RELATION_SCOPE_DIFFERS:
            issues.append(
                _make_issue(
                    rule=RULE_FACT_SCOPE,
                    category=CATEGORY_SCOPE_DIFFERENCE,
                    level=LEVEL_ADVISORY,
                    code="SCOPE_DIFFERS",
                    attribute=attribute,
                    attribute_label=attribute_label,
                    caliber=judgment["caliber"],
                    candidates=judgment["candidates"],
                    related_sku_ids=_union_sku_ids(judgment["candidates"]),
                    reason=judgment["rationale"],
                    remediation="确认各条候选的适用范围已在文案中分别写明；不得把某个规格的取值写成整款。",
                    recheck="复核文案中的适用范围标注；本项不阻断导出。",
                    knowledge_refs=judgment["knowledge_refs"],
                )
            )
            continue
        # 范围未知：属性必填且覆盖不全时阻断，否则按非关键未知警告。
        code = FIELD_BY_MEANING.get((attribute, judgment["caliber"] or ""))
        entry = coverage.get(code) if code else None
        blocking = bool(entry and entry["required"] and not entry["covered"])
        issues.append(
            _make_issue(
                rule=RULE_FACT_SCOPE,
                category=CATEGORY_NON_CRITICAL_UNKNOWN,
                level=LEVEL_BLOCKING if blocking else LEVEL_WARNING,
                code="SCOPE_UNKNOWN",
                attribute=attribute,
                attribute_label=attribute_label,
                caliber=judgment["caliber"],
                candidates=judgment["candidates"],
                related_sku_ids=[],
                reason=judgment["rationale"],
                remediation="补件说明该取值的适用范围；或确认不采用并记录理由。范围未知的取值不会被分配到任何规格。",
                recheck="补件后重新执行冲突分析；确认不采用时须留下理由。",
                knowledge_refs=judgment["knowledge_refs"],
            )
        )

    # 缺必填项与非关键未知：按属性模板的必填性与适用层级统计覆盖。
    for code in sorted(coverage):
        entry = coverage[code]
        if entry["covered"]:
            continue
        field = attributes.FIELD_BY_CODE[code]
        label = _field_label(code)
        if field["required"]:
            issues.append(
                _make_issue(
                    rule=RULE_FACT_SCOPE,
                    category=CATEGORY_MISSING_REQUIRED,
                    level=LEVEL_BLOCKING,
                    code="REQUIRED_MISSING",
                    attribute=entry["attribute"],
                    attribute_label=label,
                    caliber=entry["caliber"],
                    candidates=[],
                    related_sku_ids=entry["missing_sku_ids"],
                    reason=(
                        f"必填属性「{label}」在本次资料中没有覆盖全部在册规格；"
                        f"缺少该属性的规格不得据此认定库存为零，也不补造取值。"
                    ),
                    remediation="补充覆盖缺失规格的资料，或在事实确认环节显式处理；不得填零或猜测。",
                    recheck="补件后重新执行冲突分析，确认覆盖完整后才可继续生成与审批。",
                    evidence_override=[],
                )
            )
        else:
            issues.append(
                _make_issue(
                    rule=RULE_FACT_SCOPE,
                    category=CATEGORY_NON_CRITICAL_UNKNOWN,
                    level=LEVEL_WARNING,
                    code="OPTIONAL_MISSING",
                    attribute=entry["attribute"],
                    attribute_label=label,
                    caliber=entry["caliber"],
                    candidates=[],
                    related_sku_ids=entry["missing_sku_ids"],
                    reason=(
                        f"非必填属性「{label}」在本次资料中没有覆盖全部在册规格；"
                        f"未提供的规格不新增、也不补造取值。"
                    ),
                    remediation="需要该属性时补件；不采用时记录理由即可继续。",
                    recheck="采用前须补件并重新执行冲突分析；本项不阻断导出。",
                    evidence_override=[],
                )
            )

    # 单列项：关键参数不可识别按 FACT_SCOPE 阻断，非关键按警告处理。
    for item in unconvertible:
        attribute, caliber = _unconvertible_meaning(item)
        code = FIELD_BY_MEANING.get((attribute or "", caliber or ""))
        entry = coverage.get(code) if code else None
        required = bool(entry and entry["required"])
        covered = bool(entry and entry["covered"])
        evidence = item.get("evidence") or {}
        from_image = evidence.get("source_kind") == nc.SOURCE_IMAGE
        blocking = required and not covered
        rule = (
            RULE_FACT_SCOPE
            if blocking
            else (RULE_MEDIA_QUALITY if from_image else RULE_FACT_SCOPE)
        )
        issues.append(
            _make_issue(
                rule=rule,
                category=CATEGORY_MATERIAL_GAP if blocking else CATEGORY_NON_CRITICAL_UNKNOWN,
                level=LEVEL_BLOCKING if blocking else LEVEL_WARNING,
                code=str(item.get("code") or "UNCONVERTIBLE"),
                attribute=attribute,
                attribute_label=_attribute_label(attribute),
                caliber=caliber,
                candidates=[],
                related_sku_ids=[item["sku_id"]] if item.get("sku_id") else [],
                reason=(
                    f"本次资料中的「{item.get('raw_value') or item.get('value') or '未知取值'}」"
                    f"无法作为可信候选：{item.get('message') or ''}"
                ),
                remediation=(
                    "补件提供可辨认的关键参数；关键参数不可识别时按 FACT_SCOPE 暂停。"
                    if blocking
                    else "需要该取值时补件；不采用时记录理由即可继续。"
                ),
                recheck=(
                    "补件后重新执行冲突分析，确认关键参数可辨认后才可继续。"
                    if blocking
                    else "补件后重新执行冲突分析；本项不阻断导出。"
                ),
                evidence_override=[_evidence_payload(evidence)] if evidence else [],
            )
        )

    issues.sort(key=lambda item: (LEVEL_ORDER[item["level"]], item["issue_key"]))
    for position, issue in enumerate(issues, start=1):
        issue["position"] = position

    blocking_count = sum(1 for issue in issues if issue["level"] == LEVEL_BLOCKING)
    warning_count = sum(1 for issue in issues if issue["level"] == LEVEL_WARNING)
    advisory_count = sum(1 for issue in issues if issue["level"] == LEVEL_ADVISORY)

    body: dict[str, Any] = {
        "analysis_id": f"cfa-{uuid.uuid4().hex}",
        "product_id": product_id,
        "asset_ids": [material.asset_id for material in materials],
        "image_id": image_id,
        "mode": REPLAY_MODE,
        "model": REPLAY_MODEL_ID,
        "display_name": MODEL_DISPLAY_NAME,
        "role": ANALYSIS_ROLE,
        "capability": CAPABILITY,
        "status": STATUS_SUCCEEDED,
        "template": _template_payload(),
        "candidates": candidates,
        "comparisons": comparisons,
        "issues": issues,
        "rejected": rejected,
        "normalize": {
            "normalize_id": normalized.body["normalize_id"],
            "group_count": len(groups),
            "evidence_total": normalized.body["evidence_total"],
            "observation_count": normalized.body["observation_count"],
            "conflicts": normalized.body["conflicts"],
            "unconvertible_count": len(unconvertible),
            "rejected_count": len(normalized.body["rejected"]),
            "rejected": normalized.body["rejected"],
        },
        "coverage": [coverage[code] for code in sorted(coverage)],
        "blocking_count": blocking_count,
        "warning_count": warning_count,
        "advisory_count": advisory_count,
        "issue_count": len(issues),
        "needs_more_material": blocking_count > 0,
        "scope_expansion": "none",
        # 结构性保证：模型只提供候选与理由，确认与取舍永远由人完成。
        "guarantees": {
            "auto_confirm": False,
            "majority_vote": False,
            "silent_evidence_drop": False,
            "scope_expansion": "none",
        },
        "input_summary": normalized.body["input_summary"],
    }
    return ConflictOutcome(200, body, True)


def _attribute_label(attribute: str | None) -> str | None:
    if attribute is None:
        return None
    template = nc.TEMPLATE_BY_ATTRIBUTE.get(attribute)
    if template is not None:
        return template.label
    if attribute in CLAIM_LABELS:
        return CLAIM_LABELS[attribute]
    if attribute == nc.DECLARED_MATERIAL:
        return "材质"
    return attribute


def _field_label(code: str) -> str:
    return FIELD_LABELS.get(code, code)


def _union_sku_ids(candidates: list[dict[str, Any]]) -> list[str]:
    result: set[str] = set()
    for candidate in candidates:
        result.update(candidate.get("applicable_sku_ids") or [])
    return sorted(result)
