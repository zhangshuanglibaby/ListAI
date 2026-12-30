"""再次导入的重复识别与增量更新（任务 13）。

三类"重复"必须分开处理，混成一个字段就会要么漏拦、要么误拦：

- **请求重放** —— 同一操作键 + 同一载荷摘要：返回原批次，不重复建档；
- **键复用冲突** —— 同一操作键 + 不同载荷：返回 409，不写入任何记录；
- **文件重复** —— 换了操作键但传的是相同资料：幂等键拦不住，必须按资料内容
  摘要（``assets`` 的 ``digest``）识别，同样不重复建档或排任务。

业务变更只按"供应商 + 货号 + 已核实规格"比较：

- 采购价与库存变化只追加供货修订，不排任何再生成任务（不触发无关文案再生成）；
- 属性取值出现新证据时两份证据都保留，列出受影响属性并等待复核，不自动覆盖；
- 缺少旧 SKU 只提示，不删除；身份冲突留在暂存区，不自动合并或删除；
- 换供应商同号不是同一款：既有状态按供应商限定读取。

再次导入只做"更新"：不新建商品、不新建 SKU、不排任务。新规格与新款式仍走
任务 12 的确认导入入口。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterator, Sequence

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text

from . import import_confirm as confirm
from .db import create_database_engine

LOGGER = logging.getLogger("listai.reimport_diff")

IMPORTS_PATH = "/api/v1/imports"
DIFF_NAMESPACE = "imports:diff"
REIMPORT_NAMESPACE = "imports:reimport"

RULE_SKU_IDENTITY = confirm.RULE_SKU_IDENTITY
RULE_ATTRIBUTE_EVIDENCE = "ATTRIBUTE_EVIDENCE"

# 更新范围：必须显式选择，"none" 只核对不写入。
SCOPE_NONE = "none"
SCOPE_SUPPLY = "supply"
SCOPE_ATTRIBUTES = "attributes"
SCOPE_ALL = "all"
VALID_UPDATE_SCOPES: tuple[str, ...] = (
    SCOPE_NONE,
    SCOPE_SUPPLY,
    SCOPE_ATTRIBUTES,
    SCOPE_ALL,
)

ACTION_SAME = "same"
ACTION_SUPPLY_CHANGE = "supply_change"
ACTION_UNMATCHED_NEW = "unmatched_new"
ACTION_IDENTITY_CONFLICT = "identity_conflict"
ACTION_HINT_ONLY = "hint_only"

CLASS_FULL = "full"
CLASS_INCREMENTAL = "incremental"
CLASS_NEW = "new"

REASON_NO_EXISTING_STYLE = "NO_EXISTING_STYLE"
REASON_MISSING_OLD_SKU = "MISSING_OLD_SKU"
REASON_ATTRIBUTE_CONFLICT = "ATTRIBUTE_CONFLICT"
REASON_ATTRIBUTE_SCOPE_UNRESOLVED = "ATTRIBUTE_SCOPE_UNRESOLVED"
REASON_ATTRIBUTE_NEW = "ATTRIBUTE_NEW_EVIDENCE"
REASON_ATTRIBUTE_SAME = "ATTRIBUTE_SAME_VALUE"

# 观测状态：recorded 表示已有取值；pending_review 表示与已有取值冲突，等待复核。
OBS_STATUS_RECORDED = "recorded"
OBS_STATUS_PENDING_REVIEW = "pending_review"

CODE_STALE_PREVIEW = confirm.CODE_STALE_PREVIEW
CODE_PREVIEW_NOT_FOUND = confirm.CODE_PREVIEW_NOT_FOUND
CODE_SUPPLIER_NOT_FOUND = confirm.CODE_SUPPLIER_NOT_FOUND
CODE_ASSET_NOT_FOUND = confirm.CODE_ASSET_NOT_FOUND
CODE_INVALID_WORKBOOK = confirm.CODE_INVALID_WORKBOOK
CODE_SKU_IDENTITY = confirm.CODE_SKU_IDENTITY
CODE_EMPTY_SELECTION = confirm.CODE_EMPTY_SELECTION
CODE_UNKNOWN_PRODUCT_NO = confirm.CODE_UNKNOWN_PRODUCT_NO
CODE_INVALID_UPDATE_SCOPE = "INVALID_UPDATE_SCOPE"

MAX_ATTRIBUTE_CODE_LENGTH = 100
MAX_VALUE_LENGTH = 200
MAX_UNIT_LENGTH = 40
MAX_LOCATOR_LENGTH = 500

SELECT_LEDGER_COLUMNS = (
    "ledger_id, scope_id, supplier_id, materials_digest, preview_id, "
    "product_nos_json, result_json, created_at"
)
SELECT_OBSERVATION_COLUMNS = (
    "observation_id, scope_id, supplier_id, supplier_product_no, supplier_sku_id, "
    "attribute_code, value, unit, status, conflicts_with, asset_id, locator, "
    "preview_id, created_at"
)

# 与迁移 0020_reimport_diff 一致；使用 IF NOT EXISTS，迁移未执行时按需补建。
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS reimport_material_ledgers (
        ledger_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        supplier_id TEXT NOT NULL,
        materials_digest TEXT NOT NULL,
        preview_id TEXT NOT NULL,
        product_nos_json TEXT NOT NULL DEFAULT '[]',
        result_json TEXT NOT NULL DEFAULT '{}',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, supplier_id, materials_digest)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS attribute_observations (
        observation_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        supplier_id TEXT NOT NULL,
        supplier_product_no TEXT NOT NULL,
        supplier_sku_id TEXT,
        attribute_code TEXT NOT NULL,
        value TEXT NOT NULL,
        unit TEXT,
        status TEXT NOT NULL,
        conflicts_with TEXT,
        asset_id TEXT,
        locator TEXT,
        preview_id TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_attribute_observations_lookup "
    "ON attribute_observations (scope_id, supplier_id, supplier_product_no, "
    "attribute_code)",
    "CREATE INDEX IF NOT EXISTS ix_reimport_material_ledgers_lookup "
    "ON reimport_material_ledgers (scope_id, supplier_id, materials_digest)",
)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False


class ReimportStoreError(RuntimeError):
    """再次导入的存储不可用；调用方应返回通用错误。"""


# --- 规范化 -----------------------------------------------------------


def _iso_utc(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def materials_digest(assets: Sequence[dict[str, Any]]) -> str:
    """按资料内容摘要识别"文件重复"。

    只取角色、内容摘要与类型：换操作键、换文件名、换 ``asset_id`` 但内容相同的
    资料得到同一个摘要。顺序无关。
    """
    items = sorted(
        (
            {
                "role": str(item.get("role") or ""),
                "digest": str(item.get("digest") or ""),
                "mime_type": str(item.get("mime_type") or ""),
            }
            for item in assets
        ),
        key=lambda item: (item["role"], item["digest"], item["mime_type"]),
    )
    canonical = json.dumps(
        items, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def normalize_attribute_code(value: Any) -> str:
    return str(value or "").strip()[:MAX_ATTRIBUTE_CODE_LENGTH]


def normalize_observation_value(value: Any, unit: Any) -> tuple[str, str]:
    """属性取值与单位规范化；数值按定点比较，避免 520 与 520.0 被当成冲突。"""
    raw = str(value if value is not None else "").strip()[:MAX_VALUE_LENGTH]
    unit_text = str(unit if unit is not None else "").strip()[:MAX_UNIT_LENGTH]
    if not raw:
        return raw, unit_text
    try:
        amount = Decimal(raw)
    except (InvalidOperation, ValueError):
        return raw, unit_text
    if not amount.is_finite():
        return raw, unit_text
    return format(amount.normalize(), "f"), unit_text


def supply_changes(
    old_price: str | None,
    old_stock: int | None,
    new_price: str | None,
    new_stock: int | None,
) -> list[dict[str, Any]]:
    """逐字段列出供货条件差异；没有差异返回空列表。"""
    changes: list[dict[str, Any]] = []
    if old_price != new_price:
        changes.append(
            {"field": confirm.FIELD_PRICE, "old": old_price, "new": new_price}
        )
    if old_stock != new_stock:
        changes.append(
            {"field": confirm.FIELD_STOCK, "old": old_stock, "new": new_stock}
        )
    return changes


# --- 差异清单 ---------------------------------------------------------


def _file_identity_staging(
    entries: Sequence[dict[str, Any]]
) -> tuple[list[dict[str, Any]], set[tuple[str, int]]]:
    """同一份资料内部的重复组合、重复编码与无法识别的行；返回（暂存项, 受阻行）。"""
    staging: list[dict[str, Any]] = []
    blocked: set[tuple[str, int]] = set()
    seen_options: dict[str, dict[str, Any]] = {}
    seen_codes: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if entry["options_key"]:
            if entry["options_key"] in seen_options:
                staging.append(
                    {
                        "rule": RULE_SKU_IDENTITY,
                        "reason": confirm.REASON_DUPLICATE_OPTIONS,
                        "row": entry["row"],
                        "sheet": entry["sheet"],
                        "message": "同一货源款下规范化选项组合重复，需先核实身份",
                    }
                )
                blocked.add((entry["sheet"], int(entry["row"])))
            else:
                seen_options[entry["options_key"]] = entry
        if entry["spec_code"]:
            if entry["spec_code"] in seen_codes:
                staging.append(
                    {
                        "rule": RULE_SKU_IDENTITY,
                        "reason": confirm.REASON_DUPLICATE_SPEC_CODE,
                        "row": entry["row"],
                        "sheet": entry["sheet"],
                        "message": "同一货源款下货源编码重复，需先核实身份",
                    }
                )
                blocked.add((entry["sheet"], int(entry["row"])))
            else:
                seen_codes[entry["spec_code"]] = entry
        if not entry["spec_code"] and not entry["options"] and len(entries) > 1:
            staging.append(
                {
                    "rule": RULE_SKU_IDENTITY,
                    "reason": confirm.REASON_UNIDENTIFIABLE_SPEC,
                    "row": entry["row"],
                    "sheet": entry["sheet"],
                    "message": "该行既无货源编码也无选项，款式下有多行时无法唯一识别",
                }
            )
            blocked.add((entry["sheet"], int(entry["row"])))
    return staging, blocked


def _spec_payload(entry: dict[str, Any], **extra: Any) -> dict[str, Any]:
    payload = {
        "sheet": entry["sheet"],
        "row": int(entry["row"]),
        "spec_code": entry["spec_code"],
        "options": [dict(option) for option in entry["options"]],
        "options_key": entry["options_key"],
        "price": entry["price"],
        "stock": entry["stock"],
        "coordinates": dict(entry["coordinates"]),
        "supplier_sku_id": None,
        "action": ACTION_UNMATCHED_NEW,
        "changes": [],
        "old": None,
        "new": {"price": entry["price"], "stock": entry["stock"]},
        "reason": None,
    }
    payload.update(extra)
    return payload


def _resolve_observation_scope(
    style: Any, spec_code: str | None, options: Sequence[dict[str, str]]
) -> tuple[Any, str | None]:
    """把一条属性观测定位到既有规格；无法唯一匹配时返回原因，不猜配。"""
    if not spec_code and not options:
        # 款式通用属性：不落到具体规格。
        return None, None
    key = confirm.options_key(list(options))
    if spec_code:
        by_code = [spec for spec in style.specs if spec.external_code == spec_code]
        if len(by_code) > 1:
            return None, confirm.REASON_AMBIGUOUS_MATCH
        if len(by_code) == 1:
            matched = by_code[0]
            if key and matched.options_key != key:
                return None, confirm.REASON_CODE_OPTIONS_MISMATCH
            return matched, None
    by_options = [spec for spec in style.specs if spec.options_key == key]
    if len(by_options) > 1:
        return None, confirm.REASON_AMBIGUOUS_MATCH
    if len(by_options) == 1:
        return by_options[0], None
    return None, REASON_ATTRIBUTE_SCOPE_UNRESOLVED


def _attribute_diff(
    style: Any,
    product_no: str,
    incoming: Sequence[dict[str, Any]],
    observations: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """比对属性观测：冲突时两份证据都保留并等待复核。

    返回（待写入的观测, 冲突清单）。同一取值与口径已有观测时不再重复登记，
    因此换键重传相同资料不会产生第二份证据。
    """
    planned: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    for item in incoming:
        spec_code = confirm.normalize_spec_code(item.get("spec_code"))
        options = [
            {
                "name": str(option.get("name") or ""),
                "value": str(option.get("value") or ""),
            }
            for option in (item.get("options") or [])
            if str(option.get("name") or "").strip()
        ]
        attribute_code = normalize_attribute_code(item.get("attribute_code"))
        value, unit = normalize_observation_value(item.get("value"), item.get("unit"))
        if not attribute_code or not value:
            continue

        if style is None:
            conflicts.append(
                {
                    "rule": RULE_ATTRIBUTE_EVIDENCE,
                    "reason": REASON_NO_EXISTING_STYLE,
                    "supplier_product_no": product_no,
                    "supplier_sku_id": None,
                    "attribute_code": attribute_code,
                    "incoming": {"value": value, "unit": unit},
                    "existing": None,
                    "status": OBS_STATUS_PENDING_REVIEW,
                    "requires_review": False,
                    "action": "skip",
                    "affected_attributes": [attribute_code],
                    "message": "该货号在当前供应商下没有既有档案：再次导入只更新，不新建",
                }
            )
            continue

        matched, reason = _resolve_observation_scope(style, spec_code, options)
        if reason is not None:
            conflicts.append(
                {
                    "rule": RULE_ATTRIBUTE_EVIDENCE,
                    "reason": reason,
                    "supplier_product_no": product_no,
                    "supplier_sku_id": None,
                    "attribute_code": attribute_code,
                    "incoming": {"value": value, "unit": unit},
                    "existing": None,
                    "status": OBS_STATUS_PENDING_REVIEW,
                    "requires_review": True,
                    "action": "keep_both",
                    "affected_attributes": [attribute_code],
                    "message": "属性观测无法唯一匹配到既有规格，不猜配，等待复核",
                }
            )
            continue

        supplier_sku_id = matched.supplier_sku_id if matched is not None else None
        prior = [
            record
            for record in observations
            if str(record.get("attribute_code")) == attribute_code
            and (record.get("supplier_sku_id") or None) == supplier_sku_id
        ]
        equal_records = [
            record
            for record in prior
            if normalize_observation_value(record.get("value"), record.get("unit"))
            == (value, unit)
        ]
        conflicting = [
            record
            for record in prior
            if str(record.get("status")) == OBS_STATUS_RECORDED
            and normalize_observation_value(record.get("value"), record.get("unit"))
            != (value, unit)
        ]

        if conflicting:
            # 与已有取值冲突：两份证据都保留，列出受影响属性并等待复核，
            # 不自动覆盖已确认事实。同一份新证据重复上传不产生第三份。
            latest = max(
                conflicting, key=lambda record: str(record.get("created_at") or "")
            )
            already_pending = any(
                str(record.get("status")) == OBS_STATUS_PENDING_REVIEW
                for record in equal_records
            )
            planned.append(
                {
                    "supplier_product_no": product_no,
                    "supplier_sku_id": supplier_sku_id,
                    "attribute_code": attribute_code,
                    "value": value,
                    "unit": unit,
                    "status": None if already_pending else OBS_STATUS_PENDING_REVIEW,
                    "reason": REASON_ATTRIBUTE_CONFLICT,
                    "conflicts_with": str(latest.get("observation_id") or ""),
                    "asset_id": item.get("asset_id"),
                    "locator": str(item.get("locator") or "")[:MAX_LOCATOR_LENGTH],
                }
            )
            conflicts.append(
                {
                    "rule": RULE_ATTRIBUTE_EVIDENCE,
                    "reason": REASON_ATTRIBUTE_CONFLICT,
                    "supplier_product_no": product_no,
                    "supplier_sku_id": supplier_sku_id,
                    "attribute_code": attribute_code,
                    "incoming": {
                        "value": value,
                        "unit": unit,
                        "asset_id": item.get("asset_id"),
                        "locator": str(item.get("locator") or "")[:MAX_LOCATOR_LENGTH],
                    },
                    "existing": {
                        "observation_id": latest.get("observation_id"),
                        "value": latest.get("value"),
                        "unit": latest.get("unit"),
                        "asset_id": latest.get("asset_id"),
                        "locator": latest.get("locator"),
                    },
                    "status": OBS_STATUS_PENDING_REVIEW,
                    "requires_review": True,
                    "action": "keep_both",
                    "affected_attributes": [attribute_code],
                    "message": (
                        "新证据与已有取值不一致：两份证据都保留，"
                        "列出受影响属性并等待复核，不自动覆盖已确认事实"
                    ),
                }
            )
            continue

        if equal_records:
            # 取值与口径一致的证据已经存在：不重复登记。
            planned.append(
                {
                    "supplier_product_no": product_no,
                    "supplier_sku_id": supplier_sku_id,
                    "attribute_code": attribute_code,
                    "value": value,
                    "unit": unit,
                    "status": None,
                    "reason": REASON_ATTRIBUTE_SAME,
                    "conflicts_with": None,
                    "asset_id": item.get("asset_id"),
                    "locator": str(item.get("locator") or "")[:MAX_LOCATOR_LENGTH],
                }
            )
            continue

        planned.append(
            {
                "supplier_product_no": product_no,
                "supplier_sku_id": supplier_sku_id,
                "attribute_code": attribute_code,
                "value": value,
                "unit": unit,
                "status": OBS_STATUS_RECORDED,
                "reason": REASON_ATTRIBUTE_NEW,
                "conflicts_with": None,
                "asset_id": item.get("asset_id"),
                "locator": str(item.get("locator") or "")[:MAX_LOCATOR_LENGTH],
            }
        )
    return planned, conflicts


def build_diff(
    rows: Sequence[Any],
    assets: Sequence[dict[str, Any]],
    existing: dict[str, Any],
    observations: Sequence[dict[str, Any]],
    *,
    mode: str,
    attribute_observations: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    """生成再次导入的逐行差异清单；纯函数，不写任何记录。"""
    grouped: dict[str, list[Any]] = {}
    missing_product_no: list[dict[str, Any]] = []
    for row in rows:
        product_no = confirm.normalize_product_no(row.field(confirm.FIELD_PRODUCT_NO))
        if not product_no:
            missing_product_no.append(row.to_payload())
            continue
        grouped.setdefault(product_no, []).append(row)

    product_nos = list(grouped)
    attributed: dict[str, list[dict[str, Any]]] = {no: [] for no in product_nos}
    unmatched_assets: list[dict[str, Any]] = []
    for asset in assets:
        owner = confirm.attribute_asset(asset, product_nos)
        payload = {
            "asset_id": asset.get("asset_id"),
            "role": asset.get("role"),
            "mime_type": asset.get("mime_type"),
            "original_filename": asset.get("original_filename"),
        }
        if owner is None:
            unmatched_assets.append(payload)
        else:
            attributed[owner].append(payload)

    observations_by_no: dict[str, list[dict[str, Any]]] = {}
    for record in observations:
        observations_by_no.setdefault(
            str(record.get("supplier_product_no") or ""), []
        ).append(record)

    incoming_by_no: dict[str, list[dict[str, Any]]] = {}
    for item in attribute_observations:
        product_no = confirm.normalize_product_no(item.get("supplier_product_no"))
        if not product_no:
            continue
        incoming_by_no.setdefault(product_no, []).append(item)

    styles: list[dict[str, Any]] = []
    for product_no in product_nos:
        group_rows = grouped[product_no]
        entries = [confirm._spec_entry(row) for row in group_rows]
        staging, blocked = _file_identity_staging(entries)
        style = existing.get(product_no)

        specs: list[dict[str, Any]] = []
        matched_ids: set[str] = set()
        new_spec_count = 0
        supply_change_count = 0
        for entry in entries:
            row_key = (entry["sheet"], int(entry["row"]))
            if row_key in blocked:
                specs.append(_spec_payload(entry, action=ACTION_IDENTITY_CONFLICT))
                continue
            if style is None:
                new_spec_count += 1
                specs.append(
                    _spec_payload(
                        entry,
                        action=ACTION_UNMATCHED_NEW,
                        reason=REASON_NO_EXISTING_STYLE,
                    )
                )
                continue
            matched, reason = confirm._match_existing(entry, style)
            if reason is not None:
                staging.append(
                    {
                        "rule": RULE_SKU_IDENTITY,
                        "reason": reason,
                        "row": entry["row"],
                        "sheet": entry["sheet"],
                        "message": "与既有规格无法唯一匹配，需先核实身份",
                    }
                )
                specs.append(
                    _spec_payload(entry, action=ACTION_IDENTITY_CONFLICT, reason=reason)
                )
                continue
            if matched is None:
                new_spec_count += 1
                specs.append(_spec_payload(entry, action=ACTION_UNMATCHED_NEW))
                continue
            matched_ids.add(matched.supplier_sku_id)
            changes = supply_changes(
                matched.price, matched.stock, entry["price"], entry["stock"]
            )
            if changes:
                supply_change_count += 1
            specs.append(
                _spec_payload(
                    entry,
                    supplier_sku_id=matched.supplier_sku_id,
                    action=ACTION_SUPPLY_CHANGE if changes else ACTION_SAME,
                    changes=changes,
                    old={"price": matched.price, "stock": matched.stock},
                )
            )

        # 缺少旧 SKU 只提示：不删除、不归档、不改写任何既有规格。
        missing_existing = [
            {
                "supplier_sku_id": spec.supplier_sku_id,
                "external_code": spec.external_code,
                "options": [dict(option) for option in spec.options],
                "options_key": spec.options_key,
                "price": spec.price,
                "stock": spec.stock,
                "reason": REASON_MISSING_OLD_SKU,
                "action": ACTION_HINT_ONLY,
                "message": "新资料未包含该既有规格：只提示，不删除、不归档",
            }
            for spec in (style.specs if style is not None else ())
            if spec.supplier_sku_id not in matched_ids
        ]

        planned_observations, attribute_conflicts = _attribute_diff(
            style,
            product_no,
            incoming_by_no.get(product_no, ()),
            observations_by_no.get(product_no, ()),
        )

        if style is None:
            classification = CLASS_NEW
        elif not missing_existing and new_spec_count == 0 and not staging:
            classification = CLASS_FULL
        else:
            classification = CLASS_INCREMENTAL

        styles.append(
            {
                "supplier_product_no": product_no,
                "product_name": confirm._text(
                    group_rows[0].field(confirm.FIELD_PRODUCT_NAME)
                ),
                "product_id": style.product_id if style is not None else None,
                "supplier_product_id": (
                    style.supplier_product_id if style is not None else None
                ),
                "classification": classification,
                "identity_verified": not staging,
                "staging": staging,
                "specs": specs,
                "spec_count": len(entries),
                "supply_change_count": supply_change_count,
                "new_spec_count": new_spec_count,
                "missing_existing_specs": missing_existing,
                "planned_observations": planned_observations,
                "attribute_conflicts": attribute_conflicts,
                "assets": attributed.get(product_no, []),
                "coverage": {
                    "existing_specs": len(style.specs) if style is not None else 0,
                    "matched": len(matched_ids),
                    "missing": len(missing_existing),
                    "new": new_spec_count,
                },
                "regeneration": {
                    "triggered": False,
                    "reason": "供货修订与待复核证据都不排再生成任务",
                },
            }
        )

    classifications = [item["classification"] for item in styles]
    if not styles:
        overall = CLASS_INCREMENTAL
    elif all(item == CLASS_FULL for item in classifications):
        overall = CLASS_FULL
    elif all(item == CLASS_NEW for item in classifications):
        overall = CLASS_NEW
    else:
        overall = CLASS_INCREMENTAL

    return {
        "mode": (mode or "").strip(),
        "rule": RULE_SKU_IDENTITY,
        "classification": overall,
        "counts": {
            "styles": len(styles),
            "full": sum(1 for item in classifications if item == CLASS_FULL),
            "incremental": sum(
                1 for item in classifications if item == CLASS_INCREMENTAL
            ),
            "new": sum(1 for item in classifications if item == CLASS_NEW),
            "specs": sum(int(item["spec_count"]) for item in styles),
            "supply_changes": sum(int(item["supply_change_count"]) for item in styles),
            "unmatched_new": sum(int(item["new_spec_count"]) for item in styles),
            "missing_old_sku": sum(
                len(item["missing_existing_specs"]) for item in styles
            ),
            "staged": sum(1 for item in styles if item["staging"]),
            "attribute_conflicts": sum(
                len(item["attribute_conflicts"]) for item in styles
            ),
            "missing_product_no": len(missing_product_no),
            "unmatched_assets": len(unmatched_assets),
        },
        "styles": styles,
        "missing_product_no": missing_product_no,
        "unmatched_assets": unmatched_assets,
        "note": (
            "再次导入只做更新：不新建商品、不新建 SKU、不排任务；"
            "缺少旧 SKU 只提示，身份冲突留在暂存区，不自动合并或删除。"
        ),
    }


# --- 存储 -------------------------------------------------------------


def _prepare_schema() -> None:
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return
    with _SCHEMA_LOCK:
        if _SCHEMA_READY:
            return
        try:
            engine = create_database_engine()
        except Exception as exc:  # noqa: BLE001 - 驱动不可用也按存储不可用处理
            raise ReimportStoreError("reimport storage unavailable") from exc
        try:
            with engine.begin() as connection:
                for statement in SCHEMA_STATEMENTS:
                    connection.execute(text(statement))
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
            raise ReimportStoreError("reimport storage unavailable") from exc
        finally:
            engine.dispose()
        _SCHEMA_READY = True


@contextmanager
def _connection(*, write: bool) -> Iterator[Any]:
    _prepare_schema()
    try:
        engine = create_database_engine()
    except Exception as exc:  # noqa: BLE001
        raise ReimportStoreError("reimport storage unavailable") from exc
    try:
        if write:
            with engine.begin() as connection:
                yield connection
        else:
            with engine.connect() as connection:
                yield connection
    except ReimportStoreError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ReimportStoreError("reimport storage unavailable") from exc
    finally:
        engine.dispose()


def find_material_ledger(
    scope_id: str, supplier_id: str, digest: str
) -> dict[str, Any] | None:
    """按范围、供应商与资料摘要查找既有记录；用于识别换键重传相同资料。"""
    with _connection(write=False) as connection:
        row = connection.execute(
            text(
                f"SELECT {SELECT_LEDGER_COLUMNS} FROM reimport_material_ledgers "
                "WHERE scope_id = :scope_id AND supplier_id = :supplier_id "
                "AND materials_digest = :digest"
            ),
            {"scope_id": scope_id, "supplier_id": supplier_id, "digest": digest},
        ).first()
    if row is None:
        return None
    return {
        "ledger_id": row[0],
        "scope_id": row[1],
        "supplier_id": row[2],
        "materials_digest": row[3],
        "preview_id": row[4],
        "product_nos": json.loads(row[5] or "[]"),
        "result": json.loads(row[6] or "{}"),
        "created_at": _iso_utc(row[7]),
    }


def save_material_ledger(
    scope_id: str,
    supplier_id: str,
    digest: str,
    preview_id: str,
    product_nos: Sequence[str],
    result: dict[str, Any],
) -> None:
    """登记（或更新）该资料集合最近一次生效的结果；同范围同供应商同内容唯一。"""
    with _connection(write=True) as connection:
        connection.execute(
            text(
                "INSERT INTO reimport_material_ledgers (ledger_id, scope_id, "
                "supplier_id, materials_digest, preview_id, product_nos_json, "
                "result_json, created_at) VALUES (:ledger_id, :scope_id, "
                ":supplier_id, :digest, :preview_id, :product_nos_json, "
                ":result_json, :created_at) "
                "ON CONFLICT (scope_id, supplier_id, materials_digest) DO UPDATE SET "
                "preview_id = EXCLUDED.preview_id, "
                "product_nos_json = EXCLUDED.product_nos_json, "
                "result_json = EXCLUDED.result_json"
            ),
            {
                "ledger_id": f"rml-{uuid.uuid4().hex[:16]}",
                "scope_id": scope_id,
                "supplier_id": supplier_id,
                "digest": digest,
                "preview_id": preview_id,
                "product_nos_json": json.dumps(list(product_nos), ensure_ascii=False),
                "result_json": json.dumps(result, ensure_ascii=False, sort_keys=True),
                "created_at": datetime.now(timezone.utc),
            },
        )


def list_observations(scope_id: str, supplier_id: str) -> list[dict[str, Any]]:
    with _connection(write=False) as connection:
        rows = connection.execute(
            text(
                f"SELECT {SELECT_OBSERVATION_COLUMNS} FROM attribute_observations "
                "WHERE scope_id = :scope_id AND supplier_id = :supplier_id "
                "ORDER BY created_at, observation_id"
            ),
            {"scope_id": scope_id, "supplier_id": supplier_id},
        ).all()
    return [
        {
            "observation_id": row[0],
            "scope_id": row[1],
            "supplier_id": row[2],
            "supplier_product_no": row[3],
            "supplier_sku_id": row[4],
            "attribute_code": row[5],
            "value": row[6],
            "unit": row[7],
            "status": row[8],
            "conflicts_with": row[9],
            "asset_id": row[10],
            "locator": row[11],
            "preview_id": row[12],
            "created_at": _iso_utc(row[13]),
        }
        for row in rows
    ]


def insert_observation(
    scope_id: str,
    supplier_id: str,
    supplier_product_no: str,
    supplier_sku_id: str | None,
    attribute_code: str,
    value: str,
    unit: str,
    status: str,
    conflicts_with: str | None,
    asset_id: str | None,
    locator: str | None,
    preview_id: str,
) -> str:
    """追加一条属性观测；既有观测永不被修改或删除。"""
    observation_id = f"aob-{uuid.uuid4().hex[:16]}"
    with _connection(write=True) as connection:
        connection.execute(
            text(
                "INSERT INTO attribute_observations (observation_id, scope_id, "
                "supplier_id, supplier_product_no, supplier_sku_id, attribute_code, "
                "value, unit, status, conflicts_with, asset_id, locator, preview_id, "
                "created_at) VALUES (:observation_id, :scope_id, :supplier_id, "
                ":supplier_product_no, :supplier_sku_id, :attribute_code, :value, "
                ":unit, :status, :conflicts_with, :asset_id, :locator, :preview_id, "
                ":created_at)"
            ),
            {
                "observation_id": observation_id,
                "scope_id": scope_id,
                "supplier_id": supplier_id,
                "supplier_product_no": supplier_product_no,
                "supplier_sku_id": supplier_sku_id,
                "attribute_code": attribute_code,
                "value": value,
                "unit": unit,
                "status": status,
                "conflicts_with": conflicts_with,
                "asset_id": asset_id,
                "locator": locator,
                "preview_id": preview_id,
                "created_at": datetime.now(timezone.utc),
            },
        )
    return observation_id


def delete_scope_data(scope_id: str) -> int:
    """清空该范围内的再次导入记录与属性观测；只用于演示实例重置。"""
    candidate = (scope_id or "").strip()
    if not candidate:
        return 0
    with _connection(write=True) as connection:
        connection.execute(
            text("DELETE FROM attribute_observations WHERE scope_id = :scope_id"),
            {"scope_id": candidate},
        )
        rows = connection.execute(
            text(
                "DELETE FROM reimport_material_ledgers WHERE scope_id = :scope_id "
                "RETURNING ledger_id"
            ),
            {"scope_id": candidate},
        ).all()
    return len(rows)


# --- 路由 -------------------------------------------------------------


class AttributeObservationInput(BaseModel):
    """一条声明式的属性观测：适用范围、取值、单位与证据定位。"""

    model_config = ConfigDict(extra="ignore")

    supplier_product_no: str
    spec_code: str | None = None
    options: list[dict[str, str]] = []
    attribute_code: str
    value: str
    unit: str | None = None
    asset_id: str | None = None
    locator: str | None = None


class DiffRequest(BaseModel):
    """再次导入的差异核对；只读，不写入任何记录。"""

    model_config = ConfigDict(extra="ignore")

    expected_revision: int
    product_nos: list[str] = []
    mapping: dict[str, Any] | None = None
    attribute_observations: list[AttributeObservationInput] = []
    scope_id: str | None = None


class ReimportRequest(BaseModel):
    """再次导入的应用请求；更新范围必须显式给出。"""

    model_config = ConfigDict(extra="ignore")

    expected_revision: int
    product_nos: list[str] = []
    update_scope: str = SCOPE_NONE
    mapping: dict[str, Any] | None = None
    attribute_observations: list[AttributeObservationInput] = []
    scope_id: str | None = None


def _idem_key(request: Request, deps: Any) -> str:
    return (request.headers.get(deps.idempotency_header) or "").strip()


def _observation_payloads(
    items: Sequence[AttributeObservationInput],
) -> list[dict[str, Any]]:
    return [item.model_dump() for item in items]


def _load_context(
    deps: Any,
    modules: dict[str, Any],
    scope_value: str,
    preview_id: str,
    expected_revision: int,
    mapping_override: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, Response | None]:
    """读取预检、资料与工作簿，并重算上下文摘要；任何不一致都拒绝。"""
    imports_module = modules["imports"]
    mapping_module = modules["mapping"]
    suppliers_module = modules["suppliers"]
    links_module = modules["supplier_links"]
    products_module = modules["products"]

    try:
        preview = imports_module.get_preview(scope_value, preview_id)
    except imports_module.ImportStoreError:
        LOGGER.error("reimport failed: import storage unavailable")
        return None, deps.json_response(confirm.SERVICE_UNAVAILABLE_ERROR, 503)
    if preview is None or preview.preview_id != preview_id:
        return None, deps.json_response(confirm.PREVIEW_NOT_FOUND_ERROR, 404)
    if preview.scope_id != scope_value or not preview.supplier_id:
        return None, deps.json_response(confirm.PREVIEW_NOT_FOUND_ERROR, 404)

    try:
        latest_revision = imports_module.next_preview_revision(
            scope_value, preview.supplier_id, preview.asset_id
        ) - 1
    except imports_module.ImportStoreError:
        LOGGER.error("reimport failed: import storage unavailable")
        return None, deps.json_response(confirm.SERVICE_UNAVAILABLE_ERROR, 503)
    if int(latest_revision) > int(preview.revision):
        return None, deps.json_response(
            {
                "code": CODE_STALE_PREVIEW,
                "message": "同一份资料已有更新的预检，旧预检失效，请重新预检",
                "expected_revision": int(preview.revision),
                "current_revision": int(latest_revision),
                "retryable": False,
            },
            409,
        )
    if int(preview.revision) != int(expected_revision):
        return None, deps.json_response(
            {
                "code": CODE_STALE_PREVIEW,
                "message": "预检修订已变化，请重新预检",
                "expected_revision": int(expected_revision),
                "current_revision": int(preview.revision),
                "retryable": False,
            },
            409,
        )

    try:
        supplier = suppliers_module.get_supplier(scope_value, preview.supplier_id)
    except suppliers_module.SupplierStoreError:
        LOGGER.error("reimport failed: supplier storage unavailable")
        return None, deps.json_response(confirm.SERVICE_UNAVAILABLE_ERROR, 503)
    if supplier is None:
        return None, deps.json_response(confirm.SUPPLIER_NOT_FOUND_ERROR, 404)

    asset_items, quote_bytes, _unused = confirm._load_assets(
        modules, scope_value, list(preview.all_asset_ids)
    )
    if not asset_items or quote_bytes is None:
        return None, deps.json_response(confirm.ASSET_NOT_FOUND_ERROR, 404)

    try:
        workbook = mapping_module.parse_workbook(quote_bytes)
    except mapping_module.WorkbookError as exc:
        return None, deps.json_response(
            {"code": CODE_INVALID_WORKBOOK, "message": str(exc)}, 422
        )

    columns = [dict(column) for column in preview.columns]
    if mapping_override:
        try:
            manual = mapping_module.resolve_mapping_keys(mapping_override, columns)
        except mapping_module.MappingError as exc:
            return None, deps.json_response(
                {
                    "code": exc.code,
                    "message": exc.message,
                    "field_errors": list(exc.field_errors),
                },
                422,
            )
        for column in columns:
            key = (column["sheet_index"], column["column"])
            if key in manual:
                column["target_field"] = manual[key]

    current_digest = confirm.context_digest(
        scope_value,
        preview.supplier_id,
        preview.mode,
        asset_items,
        mapping_module.header_fingerprint(workbook),
        columns,
    )
    stored_digest = str(getattr(preview, "context_digest", "") or "")
    if stored_digest and stored_digest != current_digest:
        return None, deps.json_response(
            {
                "code": CODE_STALE_PREVIEW,
                "message": "文件、映射或上下文已变化，旧预检失效，请重新预检",
                "retryable": False,
            },
            409,
        )

    targets = {
        (column["sheet_index"], column["column"]): column.get("target_field")
        for column in columns
    }
    try:
        existing = confirm.load_existing_styles(
            links_module, products_module, scope_value, preview.supplier_id
        )
    except Exception:  # noqa: BLE001 - 存储不可用统一转换
        LOGGER.error("reimport failed: supplier link storage unavailable")
        return None, deps.json_response(confirm.SERVICE_UNAVAILABLE_ERROR, 503)

    return (
        {
            "preview": preview,
            "asset_items": asset_items,
            "workbook": workbook,
            "targets": targets,
            "existing": existing,
            "materials_digest": materials_digest(asset_items),
        },
        None,
    )


def _count_write_actions(
    styles: Sequence[dict[str, Any]], update_scope: str
) -> int:
    """统计本次会真正写入的动作数；为零时不新建任何记录。"""
    total = 0
    if update_scope in (SCOPE_SUPPLY, SCOPE_ALL):
        total += sum(
            1
            for style in styles
            for spec in style["specs"]
            if spec["action"] == ACTION_SUPPLY_CHANGE
        )
    if update_scope in (SCOPE_ATTRIBUTES, SCOPE_ALL):
        total += sum(
            1
            for style in styles
            for item in style["planned_observations"]
            if item.get("status")
        )
    return total


def _blocking_attribute_conflicts(styles: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """属性观测无法唯一匹配到既有规格的冲突：必须先核实身份，不猜配。"""
    blocking = {
        REASON_ATTRIBUTE_SCOPE_UNRESOLVED,
        confirm.REASON_AMBIGUOUS_MATCH,
        confirm.REASON_CODE_OPTIONS_MISMATCH,
    }
    return [
        conflict
        for style in styles
        for conflict in style["attribute_conflicts"]
        if conflict["reason"] in blocking
    ]


def build_router(deps: Any) -> APIRouter:
    """构造再次导入路由；只暴露 admin 业务操作，助手没有入口。

    ``deps`` 复用 ``import_confirm.ConfirmRouterDeps``：两个入口共用同一套
    会话、来源、幂等与范围解析依赖，避免两处漂移。
    """

    router = APIRouter()

    @router.post(IMPORTS_PATH + "/{preview_id}/diff")
    def diff_import(
        preview_id: str, payload: DiffRequest, request: Request
    ) -> Response:
        """核对逐行新旧差异；只读，不创建或修改任何记录。"""
        token_digest, error = deps.authenticate(request)
        if error is not None:
            return error
        write_error = deps.authorize_write(request, token_digest)
        if write_error is not None:
            return write_error
        idem_key = _idem_key(request, deps)
        if not idem_key:
            return deps.json_response(confirm.MISSING_IDEMPOTENCY_KEY_ERROR, 400)

        modules = deps.modules()
        scope_value = deps.task_scope(payload.scope_id)
        namespace = f"{DIFF_NAMESPACE}:{scope_value}:{preview_id}"
        fingerprint = deps.fingerprint(namespace, payload.model_dump())
        replay = deps.task_replay(namespace, idem_key, fingerprint)
        if replay is not None:
            return replay

        context, failure = _load_context(
            deps,
            modules,
            scope_value,
            preview_id,
            payload.expected_revision,
            payload.mapping,
        )
        if failure is not None:
            return failure
        assert context is not None
        preview = context["preview"]

        try:
            observations = list_observations(scope_value, preview.supplier_id)
        except ReimportStoreError:
            LOGGER.error("diff failed: reimport storage unavailable")
            return deps.json_response(confirm.SERVICE_UNAVAILABLE_ERROR, 503)

        plan = build_diff(
            confirm.extract_rows(context["workbook"], context["targets"]),
            [
                item
                for item in context["asset_items"]
                if item["role"] != confirm.ROLE_QUOTE
            ],
            context["existing"],
            observations,
            mode=preview.mode,
            attribute_observations=_observation_payloads(
                payload.attribute_observations
            ),
        )

        selected: list[str] = []
        for raw in payload.product_nos:
            candidate = confirm.normalize_product_no(raw)
            if candidate and candidate not in selected:
                selected.append(candidate)
        if selected:
            by_no = {item["supplier_product_no"]: item for item in plan["styles"]}
            unknown = [item for item in selected if item not in by_no]
            if unknown:
                return deps.json_response(
                    {
                        "code": CODE_UNKNOWN_PRODUCT_NO,
                        "message": "选择的货号不在本次预检清单中",
                        "field_errors": [
                            {"supplier_product_no": item} for item in unknown
                        ],
                    },
                    422,
                )
            plan["styles"] = [by_no[item] for item in selected]

        body: dict[str, Any] = {
            "preview_id": preview_id,
            "revision": int(preview.revision),
            "scope_id": scope_value,
            "supplier_id": preview.supplier_id,
            "mode": preview.mode,
            "materials_digest": context["materials_digest"],
            "diff": plan,
            "note": "差异核对只读：不创建或修改任何记录。",
        }
        return deps.task_finish(namespace, idem_key, fingerprint, 200, body)

    @router.post(IMPORTS_PATH + "/{preview_id}/reimport")
    def reimport(
        preview_id: str, payload: ReimportRequest, request: Request
    ) -> Response:
        """按明确选择的更新范围应用差异；不新建商品、不新建 SKU、不排任务。"""
        token_digest, error = deps.authenticate(request)
        if error is not None:
            return error
        write_error = deps.authorize_write(request, token_digest)
        if write_error is not None:
            return write_error
        idem_key = _idem_key(request, deps)
        if not idem_key:
            return deps.json_response(confirm.MISSING_IDEMPOTENCY_KEY_ERROR, 400)

        update_scope = (payload.update_scope or "").strip()
        if update_scope not in VALID_UPDATE_SCOPES:
            return deps.json_response(
                {
                    "code": CODE_INVALID_UPDATE_SCOPE,
                    "message": "更新范围必须是 none、supply、attributes 或 all",
                    "field_errors": [{"update_scope": payload.update_scope}],
                },
                422,
            )

        modules = deps.modules()
        links_module = modules["supplier_links"]
        scope_value = deps.task_scope(payload.scope_id)
        namespace = f"{REIMPORT_NAMESPACE}:{scope_value}:{preview_id}"
        fingerprint = deps.fingerprint(namespace, payload.model_dump())
        replay = deps.task_replay(namespace, idem_key, fingerprint)
        if replay is not None:
            return replay

        context, failure = _load_context(
            deps,
            modules,
            scope_value,
            preview_id,
            payload.expected_revision,
            payload.mapping,
        )
        if failure is not None:
            return failure
        assert context is not None
        preview = context["preview"]

        selected: list[str] = []
        for raw in payload.product_nos:
            candidate = confirm.normalize_product_no(raw)
            if candidate and candidate not in selected:
                selected.append(candidate)
        if not selected:
            return deps.json_response(
                {
                    "code": CODE_EMPTY_SELECTION,
                    "message": "再次导入必须至少明确选择一个款式",
                },
                422,
            )

        try:
            observations = list_observations(scope_value, preview.supplier_id)
        except ReimportStoreError:
            LOGGER.error("reimport failed: reimport storage unavailable")
            return deps.json_response(confirm.SERVICE_UNAVAILABLE_ERROR, 503)

        plan = build_diff(
            confirm.extract_rows(context["workbook"], context["targets"]),
            [
                item
                for item in context["asset_items"]
                if item["role"] != confirm.ROLE_QUOTE
            ],
            context["existing"],
            observations,
            mode=preview.mode,
            attribute_observations=_observation_payloads(
                payload.attribute_observations
            ),
        )

        by_no = {item["supplier_product_no"]: item for item in plan["styles"]}
        unknown = [item for item in selected if item not in by_no]
        if unknown:
            return deps.json_response(
                {
                    "code": CODE_UNKNOWN_PRODUCT_NO,
                    "message": "选择的货号不在本次预检清单中",
                    "field_errors": [
                        {"supplier_product_no": item} for item in unknown
                    ],
                },
                422,
            )

        staged = [item for item in selected if not by_no[item]["identity_verified"]]
        if staged:
            return deps.json_response(
                {
                    "code": CODE_SKU_IDENTITY,
                    "message": "所选款式存在未核实的身份歧义，必须留在暂存区",
                    "field_errors": [
                        {
                            "supplier_product_no": item,
                            "rule": RULE_SKU_IDENTITY,
                            "staging": by_no[item]["staging"],
                        }
                        for item in staged
                    ],
                },
                422,
            )

        chosen = [by_no[item] for item in selected]
        if update_scope in (SCOPE_ATTRIBUTES, SCOPE_ALL):
            blocking = _blocking_attribute_conflicts(chosen)
            if blocking:
                return deps.json_response(
                    {
                        "code": RULE_ATTRIBUTE_EVIDENCE,
                        "message": "属性观测无法唯一匹配到既有规格，不猜配，必须先核实身份",
                        "field_errors": blocking,
                    },
                    422,
                )

        # 文件重复：换了操作键但资料内容相同，且本次已无任何可写动作。
        # 差异按当前既有状态重算，已生效的供货修订与证据自然不再出现。
        write_actions = _count_write_actions(chosen, update_scope)
        try:
            ledger = find_material_ledger(
                scope_value, preview.supplier_id, context["materials_digest"]
            )
        except ReimportStoreError:
            LOGGER.error("reimport failed: reimport storage unavailable")
            return deps.json_response(confirm.SERVICE_UNAVAILABLE_ERROR, 503)

        current_hints = [
            {
                "kind": REASON_MISSING_OLD_SKU,
                "supplier_product_no": style["supplier_product_no"],
                "supplier_sku_id": item["supplier_sku_id"],
                "external_code": item["external_code"],
                "options": item["options"],
                "message": item["message"],
            }
            for style in chosen
            for item in style["missing_existing_specs"]
        ]
        current_pending = [
            dict(conflict)
            for style in chosen
            for conflict in style["attribute_conflicts"]
        ]
        current_unmatched = [
            {
                "supplier_product_no": style["supplier_product_no"],
                "row": spec["row"],
                "sheet": spec["sheet"],
                "spec_code": spec["spec_code"],
                "options": spec["options"],
                "reason": spec["reason"] or "NEW_SPEC",
                "message": (
                    "新资料含既有档案之外的规格：再次导入不新建，请走确认导入"
                ),
            }
            for style in chosen
            for spec in style["specs"]
            if spec["action"] == ACTION_UNMATCHED_NEW
        ]

        if (
            ledger is not None
            and write_actions == 0
            and update_scope != SCOPE_NONE
        ):
            # 展示原结果，不重复建档、不排任务；提示与待复核项按当前状态刷新。
            original = dict(ledger.get("result") or {})
            original["file_duplicate"] = True
            original["duplicate_of_batch_id"] = original.get("batch_id")
            original["ledger_id"] = ledger.get("ledger_id")
            original["applied"] = {"offer_revisions": [], "observations": []}
            original["failed"] = []
            original["task_ids"] = []
            original["hints"] = current_hints
            original["pending_review"] = current_pending
            original["unmatched"] = current_unmatched
            original["counts"] = {
                "offer_revisions": 0,
                "observations": 0,
                "pending_review": len(current_pending),
                "hints": len(current_hints),
                "unmatched": len(current_unmatched),
                "failed": 0,
                "tasks": 0,
            }
            original["note"] = (
                "相同资料已再次导入过：展示原结果，不重复建档、不排任务。"
            )
            return deps.task_finish(namespace, idem_key, fingerprint, 200, original)

        applied_revisions: list[dict[str, Any]] = []
        applied_observations: list[dict[str, Any]] = []
        failures: list[dict[str, Any]] = []
        hints: list[dict[str, Any]] = []
        pending_review: list[dict[str, Any]] = []
        unmatched: list[dict[str, Any]] = []

        for style in chosen:
            product_no = style["supplier_product_no"]
            hints.extend(
                item
                for item in current_hints
                if item["supplier_product_no"] == product_no
            )
            unmatched.extend(
                item
                for item in current_unmatched
                if item["supplier_product_no"] == product_no
            )
            pending_review.extend(
                item
                for item in current_pending
                if item["supplier_product_no"] == product_no
            )

            if update_scope in (SCOPE_SUPPLY, SCOPE_ALL):
                for spec in style["specs"]:
                    if spec["action"] != ACTION_SUPPLY_CHANGE:
                        continue
                    supplier_sku_id = spec["supplier_sku_id"]
                    try:
                        current = links_module.get_supplier_sku(
                            scope_value, supplier_sku_id
                        )
                    except Exception:  # noqa: BLE001
                        LOGGER.error(
                            "reimport failed: supplier link storage unavailable"
                        )
                        return deps.json_response(
                            confirm.SERVICE_UNAVAILABLE_ERROR, 503
                        )
                    if current is None:
                        failures.append(
                            {
                                "supplier_product_no": product_no,
                                "supplier_sku_id": supplier_sku_id,
                                "reason": confirm.REASON_AMBIGUOUS_MATCH,
                                "message": "既有货源规格在当前范围内不可见",
                            }
                        )
                        continue
                    try:
                        revision = links_module.create_offer_revision(
                            scope_value,
                            supplier_sku_id,
                            spec["new"]["price"],
                            links_module.CURRENCY_CNY,
                            spec["new"]["stock"],
                            int(current.revision),
                        )
                    except Exception as exc:  # noqa: BLE001
                        failures.append(
                            {
                                "supplier_product_no": product_no,
                                "supplier_sku_id": supplier_sku_id,
                                "reason": confirm.REASON_WRITE_FAILED,
                                "message": type(exc).__name__,
                            }
                        )
                        continue
                    if revision is None:
                        failures.append(
                            {
                                "supplier_product_no": product_no,
                                "supplier_sku_id": supplier_sku_id,
                                "reason": confirm.REASON_WRITE_FAILED,
                                "message": "供货修订未能写入",
                            }
                        )
                        continue
                    applied_revisions.append(
                        {
                            "supplier_product_no": product_no,
                            "supplier_sku_id": supplier_sku_id,
                            "offer_revision_id": revision.offer_revision_id,
                            "revision": int(revision.revision),
                            "changes": spec["changes"],
                        }
                    )

            if update_scope in (SCOPE_ATTRIBUTES, SCOPE_ALL):
                for item in style["planned_observations"]:
                    status = item.get("status")
                    if not status:
                        # 取值与口径一致的已有证据：不重复登记。
                        continue
                    try:
                        observation_id = insert_observation(
                            scope_value,
                            preview.supplier_id,
                            item["supplier_product_no"],
                            item["supplier_sku_id"],
                            item["attribute_code"],
                            item["value"],
                            item["unit"],
                            status,
                            item.get("conflicts_with"),
                            item.get("asset_id"),
                            item.get("locator"),
                            preview_id,
                        )
                    except ReimportStoreError:
                        LOGGER.error("reimport failed: reimport storage unavailable")
                        return deps.json_response(
                            confirm.SERVICE_UNAVAILABLE_ERROR, 503
                        )
                    applied_observations.append(
                        {
                            "observation_id": observation_id,
                            "supplier_product_no": item["supplier_product_no"],
                            "supplier_sku_id": item["supplier_sku_id"],
                            "attribute_code": item["attribute_code"],
                            "value": item["value"],
                            "unit": item["unit"],
                            "status": status,
                            "conflicts_with": item.get("conflicts_with"),
                        }
                    )

        # 只有真正写入时才产生新批次；只核对或无变更时不产生批次标识。
        batch_id = f"rib-{uuid.uuid4().hex[:16]}" if write_actions > 0 else None
        body: dict[str, Any] = {
            "batch_id": batch_id,
            "preview_id": preview_id,
            "revision": int(preview.revision),
            "scope_id": scope_value,
            "supplier_id": preview.supplier_id,
            "mode": preview.mode,
            "materials_digest": context["materials_digest"],
            "update_scope": update_scope,
            "classification": plan["classification"],
            "file_duplicate": False,
            "duplicate_of_batch_id": None,
            "applied": {
                "offer_revisions": applied_revisions,
                "observations": applied_observations,
            },
            "pending_review": pending_review,
            "hints": hints,
            "unmatched": unmatched,
            "failed": failures,
            # 再次导入不排任何任务：供货修订与待复核证据都不触发文案再生成。
            "task_ids": [],
            "regeneration": {
                "triggered": False,
                "reason": "再次导入只追加供货修订与待复核证据，不排任何再生成任务",
            },
            "counts": {
                "offer_revisions": len(applied_revisions),
                "observations": len(applied_observations),
                "pending_review": len(pending_review),
                "hints": len(hints),
                "unmatched": len(unmatched),
                "failed": len(failures),
                "tasks": 0,
            },
            "note": (
                "再次导入只做更新：不新建商品、不新建 SKU、不排任务；"
                "属性冲突保留两份证据并等待复核。"
            ),
        }

        if write_actions == 0:
            body["note"] = (
                "本次没有需要写入的变更：不新建任何业务记录、不排任务；"
                "已登记该资料集合的处理结果，换键重传相同资料将展示原结果。"
            )
            LOGGER.info(
                "reimport produced no writes (scope=%s, preview=%s, "
                "update_scope=%s)",
                scope_value,
                preview_id,
                update_scope,
            )

        # "none" 只核对：连台账都不写。登记台账是为了让换键重传相同资料时能
        # 展示原结果，不产生任何业务记录。
        if update_scope != SCOPE_NONE:
            try:
                save_material_ledger(
                    scope_value,
                    preview.supplier_id,
                    context["materials_digest"],
                    preview_id,
                    selected,
                    body,
                )
            except ReimportStoreError:
                LOGGER.error("reimport failed: reimport storage unavailable")
                return deps.json_response(confirm.SERVICE_UNAVAILABLE_ERROR, 503)

        LOGGER.info(
            "reimport applied (scope=%s, batch=%s, update_scope=%s, revisions=%d, "
            "observations=%d, pending=%d, failed=%d)",
            scope_value,
            batch_id,
            update_scope,
            len(applied_revisions),
            len(applied_observations),
            len(pending_review),
            len(failures),
        )
        return deps.task_finish(namespace, idem_key, fingerprint, 200, body)

    return router
