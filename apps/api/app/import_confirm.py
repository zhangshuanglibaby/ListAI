"""导入预检清单与确认导入（任务 12）。

- 预检只读：按货号分组报价行、图片与说明，列出新增、疑似重复、变更、
  缺货号与未匹配项，不创建或修改任何正式商品；
- SKU_IDENTITY 是阻断规则：货源编码重复且规格冲突、或无法唯一匹配时，
  款式留在暂存区，不猜配；理论组合缺行只提示，不补建；
- 确认只纳入明确选择且身份已核实的完整款式，逐款原子保存商品、实际 SKU、
  持久资料引用、输入修订与待处理任务；某款中途失败时补偿删除该款本次
  新建的记录，不留半套；
- 更换文件、映射或上下文使旧预检失效：确认前重算上下文摘要，不一致即拒绝。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Iterator, Sequence

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text

from .db import create_database_engine

LOGGER = logging.getLogger("listai.import_confirm")

IMPORTS_PATH = "/api/v1/imports"
CONFIRM_NAMESPACE = "imports:confirm"
CONFIRM_TASK_NAMESPACE = "imports:confirm:task"
TASK_OPERATION = "profile_check"

RULE_SKU_IDENTITY = "SKU_IDENTITY"

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
TEXT_MIME = "text/plain"
PNG_MIME = "image/png"
JPEG_MIME = "image/jpeg"

ROLE_QUOTE = "quote"
ROLE_IMAGE = "image"
ROLE_NOTES = "notes"

GROUP_NEW = "new"
GROUP_SUSPECTED_DUPLICATE = "suspected_duplicate"
GROUP_CHANGED = "changed"

REASON_MISSING_PRODUCT_NO = "MISSING_PRODUCT_NO"
REASON_DUPLICATE_OPTIONS = "DUPLICATE_OPTION_COMBINATION"
REASON_DUPLICATE_SPEC_CODE = "DUPLICATE_SPEC_CODE"
REASON_UNIDENTIFIABLE_SPEC = "UNIDENTIFIABLE_SPEC"
REASON_CODE_OPTIONS_MISMATCH = "SPEC_CODE_OPTIONS_MISMATCH"
REASON_AMBIGUOUS_MATCH = "AMBIGUOUS_EXISTING_MATCH"
REASON_PRODUCT_MISSING = "EXISTING_PRODUCT_MISSING"
REASON_NOT_SELECTED = "NOT_SELECTED"
REASON_STAGED = "STAGED_SKU_IDENTITY"
REASON_UNKNOWN_GROUP = "UNKNOWN_PRODUCT_NO"
REASON_WRITE_FAILED = "WRITE_FAILED"

OPTION_COLOR = "Color"
OPTION_SIZE = "Size"
OPTION_ORDER: tuple[str, ...] = (OPTION_COLOR, OPTION_SIZE)
OPTION_FIELD_BY_NAME: dict[str, str] = {
    OPTION_COLOR: "option_color",
    OPTION_SIZE: "option_size",
}

FIELD_PRODUCT_NAME = "product_name"
FIELD_PRODUCT_NO = "supplier_sku_code"
FIELD_SPEC_CODE = "spec_code"
FIELD_PRICE = "supplier_purchase_price"
FIELD_RETAIL = "retail_price_usd"
FIELD_STOCK = "stock_quantity"

CODE_STALE_PREVIEW = "STALE_PREVIEW"
CODE_PREVIEW_NOT_FOUND = "PREVIEW_NOT_FOUND"
CODE_SUPPLIER_NOT_FOUND = "SUPPLIER_NOT_FOUND"
CODE_SKU_IDENTITY = "SKU_IDENTITY"
CODE_EMPTY_SELECTION = "EMPTY_SELECTION"
CODE_UNKNOWN_PRODUCT_NO = "UNKNOWN_PRODUCT_NO"
CODE_ASSET_NOT_FOUND = "ASSET_NOT_FOUND"
CODE_INVALID_WORKBOOK = "INVALID_WORKBOOK"
CODE_IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"

STATUS_CONFIRMED = "confirmed"
STATUS_DUPLICATE = "duplicate"
STATUS_FAILED = "failed"

MISSING_IDEMPOTENCY_KEY_ERROR = {
    "code": "missing_idempotency_key",
    "message": "写请求必须携带 Idempotency-Key 请求头",
}
SERVICE_UNAVAILABLE_ERROR = {"code": "service_unavailable", "message": "服务暂不可用"}
UNPROCESSABLE_ENTITY_ERROR = {"code": "invalid_request", "message": "请求内容不合法"}
PREVIEW_NOT_FOUND_ERROR = {"code": CODE_PREVIEW_NOT_FOUND, "message": "指定的预检不存在"}
SUPPLIER_NOT_FOUND_ERROR = {
    "code": CODE_SUPPLIER_NOT_FOUND,
    "message": "指定的供应商不存在",
}
ASSET_NOT_FOUND_ERROR = {"code": CODE_ASSET_NOT_FOUND, "message": "指定的资料不存在"}
IDEMPOTENCY_CONFLICT_ERROR = {
    "code": CODE_IDEMPOTENCY_CONFLICT,
    "message": "相同 Idempotency-Key 的请求体与首次请求不一致",
}

MAX_PRODUCT_NO_LENGTH = 200
MAX_SPEC_CODE_LENGTH = 200
MAX_NAME_LENGTH = 200
CENT = Decimal("0.01")

SELECT_ITEM_COLUMNS = (
    "item_id, batch_id, scope_id, supplier_product_no, product_id, status, "
    "reason, asset_ids_json, task_id, sku_count, created_at"
)

# 与迁移 0019_import_confirmation 一致；使用 IF NOT EXISTS，迁移未执行时按需补建。
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS import_batches (
        batch_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        supplier_id TEXT NOT NULL,
        preview_id TEXT NOT NULL,
        mode TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS import_batch_items (
        item_id TEXT PRIMARY KEY,
        batch_id TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        supplier_product_no TEXT NOT NULL,
        product_id TEXT,
        status TEXT NOT NULL,
        reason TEXT,
        asset_ids_json TEXT NOT NULL DEFAULT '[]',
        task_id TEXT,
        sku_count INTEGER NOT NULL DEFAULT 0,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (batch_id, supplier_product_no)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_import_batch_items_batch "
    "ON import_batch_items (batch_id, supplier_product_no)",
)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False


class ConfirmStoreError(RuntimeError):
    """导入批次存储不可用；调用方应返回通用错误。"""


# --- 规范化 -----------------------------------------------------------


def _iso_utc(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def normalize_product_no(value: Any) -> str:
    text_value = _text(value)
    return text_value[:MAX_PRODUCT_NO_LENGTH]


def normalize_spec_code(value: Any) -> str | None:
    text_value = _text(value)
    if not text_value:
        return None
    return text_value[:MAX_SPEC_CODE_LENGTH]


def normalize_price(value: Any) -> str | None:
    """把单元格里的采购价规范化为两位小数的定点字符串；空值返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        raw = str(value)
    else:
        raw = str(value).strip()
    if not raw:
        return None
    try:
        amount = Decimal(raw)
    except InvalidOperation:
        return None
    if not amount.is_finite() or amount < 0:
        return None
    quantized = amount.quantize(CENT)
    if quantized != amount:
        return None
    return format(quantized, "f")


def normalize_stock(value: Any) -> int | None:
    """库存：空值表示未知；非整数或负数返回 None（未知），不做猜测。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if not value.is_integer() or value < 0:
            return None
        return int(value)
    raw = str(value).strip()
    if not raw:
        return None
    try:
        number = int(raw)
    except ValueError:
        return None
    return number if number >= 0 else None


def asset_role(mime_type: str) -> str:
    """按 mime 分派资料职责：XLSX 出报价行，图片计数与归属，文本作为说明。"""
    if mime_type == XLSX_MIME:
        return ROLE_QUOTE
    if mime_type in (PNG_MIME, JPEG_MIME):
        return ROLE_IMAGE
    return ROLE_NOTES


def options_key(options: Sequence[dict[str, str]]) -> str:
    """规范化组合键：与选项顺序无关且不区分大小写（与 skus、supplier_links 一致）。"""
    parts = [
        f"{str(option['name']).casefold()}={str(option['value']).casefold()}"
        for option in options
    ]
    parts.sort()
    return "|".join(parts)


# --- 行提取与分组 -----------------------------------------------------


@dataclass(frozen=True)
class RowRecord:
    """一条报价行：按映射后的标准字段取值，并保留原始定位。"""

    sheet: str
    sheet_index: int
    row: int
    values: dict[str, Any]
    coordinates: dict[str, str]

    def field(self, code: str) -> Any:
        return self.values.get(code)

    def to_payload(self) -> dict[str, Any]:
        return {
            "sheet": self.sheet,
            "row": int(self.row),
            "product_no": normalize_product_no(self.field(FIELD_PRODUCT_NO)),
            "spec_code": normalize_spec_code(self.field(FIELD_SPEC_CODE)),
            "options": build_options(self),
            "coordinates": dict(self.coordinates),
        }


def extract_rows(
    workbook: Any, targets: dict[tuple[int, int], Any]
) -> list[RowRecord]:
    """按映射后的目标字段遍历工作簿全部数据行；未映射的列不进入行记录。"""
    rows: list[RowRecord] = []
    for sheet_index, sheet in enumerate(workbook.sheets):
        for row_number, cells in sheet.all_rows():
            values: dict[str, Any] = {}
            coordinates: dict[str, str] = {}
            for cell in cells:
                target = targets.get((sheet_index, cell.column))
                if not target:
                    continue
                code = str(target)
                # 同一标准字段只取第一次出现的列；重复映射在映射阶段已被拒绝。
                if code in values:
                    continue
                values[code] = cell.raw_value
                coordinates[code] = cell.coordinate
            rows.append(
                RowRecord(
                    sheet=sheet.name,
                    sheet_index=sheet_index,
                    row=int(row_number),
                    values=values,
                    coordinates=coordinates,
                )
            )
    return rows


def build_options(row: RowRecord) -> list[dict[str, str]]:
    """按 Color 在前、Size 在后的固定顺序构造选项；空值维度不出现。"""
    options: list[dict[str, str]] = []
    for name in OPTION_ORDER:
        value = _text(row.field(OPTION_FIELD_BY_NAME[name]))
        if value:
            options.append({"name": name, "value": value})
    return options


def attribute_asset(asset: dict[str, Any], product_nos: Sequence[str]) -> str | None:
    """按文件名里的货号把图片或说明归属到款式；匹配不到返回 None。

    只做字面包含匹配，不做任何猜测：匹配不到的资料进入未匹配项。
    """
    name = str(asset.get("original_filename") or "")
    if not name:
        return None
    for product_no in sorted(product_nos, key=len, reverse=True):
        if product_no and product_no in name:
            return product_no
    return None


# --- 既有状态 ---------------------------------------------------------


@dataclass(frozen=True)
class ExistingSpec:
    supplier_sku_id: str
    external_code: str | None
    options: tuple[dict[str, str], ...]
    options_key: str
    price: str | None
    stock: int | None


@dataclass(frozen=True)
class ExistingStyle:
    supplier_product_id: str
    product_id: str
    supplier_product_no: str
    specs: tuple[ExistingSpec, ...]


def load_existing_styles(
    supplier_links_module: Any,
    products_module: Any,
    scope_id: str,
    supplier_id: str,
) -> dict[str, ExistingStyle]:
    """读取该供应商在当前范围内已有的货源款与规格；只读，不写入任何记录。"""
    styles: dict[str, ExistingStyle] = {}
    cursor: str | None = None
    while True:
        records, cursor = supplier_links_module.list_supplier_products(
            scope_id, supplier_id=supplier_id, cursor=cursor,
            limit=supplier_links_module.MAX_LIMIT,
        )
        for record in records:
            product_no = normalize_product_no(record.supplier_product_no)
            if not product_no or product_no in styles:
                continue
            specs: list[ExistingSpec] = []
            sku_cursor: str | None = None
            while True:
                sku_records, sku_cursor = supplier_links_module.list_supplier_skus(
                    scope_id, record.supplier_product_id, cursor=sku_cursor,
                    limit=supplier_links_module.MAX_LIMIT,
                )
                for sku in sku_records:
                    revisions, _ = supplier_links_module.list_offer_revisions(
                        scope_id, sku.supplier_sku_id, None,
                        supplier_links_module.MAX_LIMIT,
                    )
                    latest = max(revisions, key=lambda item: int(item.revision), default=None)
                    specs.append(
                        ExistingSpec(
                            supplier_sku_id=sku.supplier_sku_id,
                            external_code=sku.external_code,
                            options=tuple(dict(option) for option in sku.source_options),
                            options_key=options_key(
                                [dict(option) for option in sku.source_options]
                            ),
                            price=latest.price if latest is not None else None,
                            stock=latest.stock if latest is not None else None,
                        )
                    )
                if not sku_cursor:
                    break
            styles[product_no] = ExistingStyle(
                supplier_product_id=record.supplier_product_id,
                product_id=record.product_id,
                supplier_product_no=product_no,
                specs=tuple(specs),
            )
        if not cursor:
            break
    return styles


# --- 预检清单 ---------------------------------------------------------


def _spec_entry(row: RowRecord) -> dict[str, Any]:
    options = build_options(row)
    return {
        "sheet": row.sheet,
        "row": int(row.row),
        "spec_code": normalize_spec_code(row.field(FIELD_SPEC_CODE)),
        "options": options,
        "options_key": options_key(options),
        "price": normalize_price(row.field(FIELD_PRICE)),
        "retail_price_usd": _text(row.field(FIELD_RETAIL)) or None,
        "stock": normalize_stock(row.field(FIELD_STOCK)),
        "coordinates": dict(row.coordinates),
    }


def _missing_combinations(options_list: Sequence[Sequence[dict[str, str]]]) -> list[dict[str, str]]:
    """理论组合缺行：只提示，不补建。"""
    colors = sorted(
        {
            str(option["value"])
            for options in options_list
            for option in options
            if option["name"] == OPTION_COLOR
        }
    )
    sizes = sorted(
        {
            str(option["value"])
            for options in options_list
            for option in options
            if option["name"] == OPTION_SIZE
        }
    )
    if not colors or not sizes:
        return []
    present = {
        options_key(list(options)) for options in options_list if len(options) == 2
    }
    missing: list[dict[str, str]] = []
    for color in colors:
        for size in sizes:
            candidate = [
                {"name": OPTION_COLOR, "value": color},
                {"name": OPTION_SIZE, "value": size},
            ]
            if options_key(candidate) not in present:
                missing.append({"color": color, "size": size})
    return missing


def _match_existing(
    entry: dict[str, Any], existing: ExistingStyle
) -> tuple[ExistingSpec | None, str | None]:
    """把一条报价行匹配到既有规格；无法唯一匹配时返回阻断原因。"""
    spec_code = entry["spec_code"]
    key = entry["options_key"]
    by_options = [spec for spec in existing.specs if spec.options_key == key]
    by_code = (
        [spec for spec in existing.specs if spec.external_code == spec_code]
        if spec_code
        else []
    )

    if spec_code and by_code:
        # 货源编码重复且规格冲突：编码命中但选项不同，必须先核实身份。
        for spec in by_code:
            if spec.options_key != key:
                return None, REASON_CODE_OPTIONS_MISMATCH
        if len(by_code) > 1:
            return None, REASON_AMBIGUOUS_MATCH
        return by_code[0], None

    if len(by_options) > 1:
        return None, REASON_AMBIGUOUS_MATCH
    if len(by_options) == 1:
        matched = by_options[0]
        if spec_code and matched.external_code and matched.external_code != spec_code:
            return None, REASON_CODE_OPTIONS_MISMATCH
        return matched, None
    if not spec_code and not entry["options"]:
        # 既无编码也无选项：款式下已有多条规格时无法唯一匹配。
        if len(existing.specs) > 1:
            return None, REASON_UNIDENTIFIABLE_SPEC
    return None, None


def build_plan(
    rows: Sequence[RowRecord],
    assets: Sequence[dict[str, Any]],
    existing: dict[str, ExistingStyle],
    *,
    mode: str,
) -> dict[str, Any]:
    """生成预检清单：分组、分类、暂存项、缺货号与未匹配项。纯函数，不写任何记录。"""
    grouped: dict[str, list[RowRecord]] = {}
    missing_product_no: list[dict[str, Any]] = []
    for row in rows:
        product_no = normalize_product_no(row.field(FIELD_PRODUCT_NO))
        if not product_no:
            missing_product_no.append(row.to_payload())
            continue
        grouped.setdefault(product_no, []).append(row)

    product_nos = list(grouped)
    attributed: dict[str, list[dict[str, Any]]] = {no: [] for no in product_nos}
    unmatched_assets: list[dict[str, Any]] = []
    for asset in assets:
        owner = attribute_asset(asset, product_nos)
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

    groups: list[dict[str, Any]] = []
    for product_no in product_nos:
        group_rows = grouped[product_no]
        entries = [_spec_entry(row) for row in group_rows]
        staging: list[dict[str, Any]] = []

        seen_options: dict[str, dict[str, Any]] = {}
        seen_codes: dict[str, dict[str, Any]] = {}
        for entry in entries:
            if entry["options_key"]:
                if entry["options_key"] in seen_options:
                    staging.append(
                        {
                            "rule": RULE_SKU_IDENTITY,
                            "reason": REASON_DUPLICATE_OPTIONS,
                            "row": entry["row"],
                            "sheet": entry["sheet"],
                            "message": "同一货源款下规范化选项组合重复，需先核实身份",
                        }
                    )
                else:
                    seen_options[entry["options_key"]] = entry
            if entry["spec_code"]:
                if entry["spec_code"] in seen_codes:
                    staging.append(
                        {
                            "rule": RULE_SKU_IDENTITY,
                            "reason": REASON_DUPLICATE_SPEC_CODE,
                            "row": entry["row"],
                            "sheet": entry["sheet"],
                            "message": "同一货源款下货源编码重复，需先核实身份",
                        }
                    )
                else:
                    seen_codes[entry["spec_code"]] = entry
            if not entry["spec_code"] and not entry["options"] and len(entries) > 1:
                staging.append(
                    {
                        "rule": RULE_SKU_IDENTITY,
                        "reason": REASON_UNIDENTIFIABLE_SPEC,
                        "row": entry["row"],
                        "sheet": entry["sheet"],
                        "message": "该行既无货源编码也无选项，款式下有多行时无法唯一识别",
                    }
                )

        style = existing.get(product_no)
        matches: list[dict[str, Any]] = []
        changed_fields: list[str] = []
        new_spec_count = 0
        if style is not None:
            for entry in entries:
                matched, reason = _match_existing(entry, style)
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
                    continue
                if matched is None:
                    new_spec_count += 1
                    matches.append({"row": entry["row"], "action": "create"})
                    continue
                price_changed = matched.price != entry["price"]
                stock_changed = matched.stock != entry["stock"]
                if price_changed:
                    changed_fields.append("supplier_purchase_price")
                if stock_changed:
                    changed_fields.append("stock_quantity")
                matches.append(
                    {
                        "row": entry["row"],
                        "action": "update" if (price_changed or stock_changed) else "same",
                        "supplier_sku_id": matched.supplier_sku_id,
                    }
                )

        if style is None:
            status = GROUP_NEW
        elif new_spec_count == 0 and not changed_fields:
            status = GROUP_SUSPECTED_DUPLICATE
        else:
            status = GROUP_CHANGED

        group_assets = attributed.get(product_no, [])
        groups.append(
            {
                "supplier_product_no": product_no,
                "product_name": _text(group_rows[0].field(FIELD_PRODUCT_NAME)),
                "status": status,
                "identity_verified": not staging,
                "staging": staging,
                "specs": entries,
                "spec_count": len(entries),
                "matches": matches,
                "changed_fields": sorted(set(changed_fields)),
                "new_spec_count": new_spec_count,
                "missing_combinations": _missing_combinations(
                    [entry["options"] for entry in entries]
                ),
                "assets": group_assets,
                "image_count": sum(
                    1 for item in group_assets if item.get("role") == "image"
                ),
                "note_count": sum(
                    1 for item in group_assets if item.get("role") == "notes"
                ),
                "existing_product_id": style.product_id if style is not None else None,
                "existing_supplier_product_id": (
                    style.supplier_product_id if style is not None else None
                ),
            }
        )

    return {
        "mode": (mode or "").strip(),
        "rule": RULE_SKU_IDENTITY,
        "counts": {
            "groups": len(groups),
            "new": sum(1 for item in groups if item["status"] == GROUP_NEW),
            "suspected_duplicate": sum(
                1 for item in groups if item["status"] == GROUP_SUSPECTED_DUPLICATE
            ),
            "changed": sum(1 for item in groups if item["status"] == GROUP_CHANGED),
            "staged": sum(1 for item in groups if item["staging"]),
            "missing_product_no": len(missing_product_no),
            "unmatched_assets": len(unmatched_assets),
            "specs": sum(int(item["spec_count"]) for item in groups),
        },
        "groups": groups,
        "missing_product_no": missing_product_no,
        "unmatched_assets": unmatched_assets,
        "note": "预检不创建任何商品；SKU_IDENTITY 歧义留在暂存区，不猜配。",
    }


def build_preview_plan(
    supplier_links_module: Any,
    products_module: Any,
    scope_id: str,
    supplier_id: str,
    workbook: Any,
    targets: dict[tuple[int, int], Any],
    assets: Sequence[dict[str, Any]],
    mode: str,
) -> dict[str, Any]:
    """读取既有货源状态并生成预检清单；只读，不写入任何记录。"""
    existing = load_existing_styles(
        supplier_links_module, products_module, scope_id, supplier_id
    )
    return build_plan(
        extract_rows(workbook, targets), assets, existing, mode=mode
    )


def apply_quote_references(
    groups: Sequence[dict[str, Any]], quote_asset: dict[str, Any]
) -> list[dict[str, Any]]:
    """把报价表本身加入每个款式的持久资料引用。

    报价表是全部款式的共同来源；确认导入时它随每个款式一起由暂存转持久，
    因此每个款式都至少有一条持久资料引用。
    """
    result: list[dict[str, Any]] = []
    for group in groups:
        assets = list(group.get("assets", []))
        if not any(item.get("asset_id") == quote_asset.get("asset_id") for item in assets):
            assets.insert(0, dict(quote_asset))
        updated = dict(group)
        updated["assets"] = assets
        result.append(updated)
    return result


# --- 上下文摘要 -------------------------------------------------------


def context_digest(
    scope_id: str,
    supplier_id: str,
    mode: str,
    assets: Sequence[dict[str, Any]],
    header_fingerprint: str,
    columns: Sequence[dict[str, Any]],
) -> str:
    """文件、映射与上下文的摘要；确认前重算，不一致即视为预检失效。"""
    payload = {
        "scope_id": scope_id,
        "supplier_id": supplier_id,
        "mode": mode,
        "header_fingerprint": header_fingerprint,
        "assets": [
            {
                "asset_id": item.get("asset_id"),
                "digest": item.get("digest"),
                "mime_type": item.get("mime_type"),
                "role": item.get("role"),
            }
            for item in assets
        ],
        "columns": [
            {
                "sheet": column.get("sheet"),
                "column": column.get("column"),
                "raw_header": column.get("raw_header"),
                "target_field": column.get("target_field"),
            }
            for column in columns
        ],
    }
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# --- 批次存储 ---------------------------------------------------------


def _prepare_schema() -> None:
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return
    with _SCHEMA_LOCK:
        if _SCHEMA_READY:
            return
        engine = create_database_engine()
        try:
            with engine.begin() as connection:
                for statement in SCHEMA_STATEMENTS:
                    connection.execute(text(statement))
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
            raise ConfirmStoreError("import batch storage unavailable") from exc
        finally:
            engine.dispose()
        _SCHEMA_READY = True


@contextmanager
def _connection(*, write: bool) -> Iterator[Any]:
    _prepare_schema()
    engine = create_database_engine()
    try:
        if write:
            with engine.begin() as connection:
                yield connection
        else:
            with engine.connect() as connection:
                yield connection
    except ConfirmStoreError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ConfirmStoreError("import batch storage unavailable") from exc
    finally:
        engine.dispose()


def generate_batch_id() -> str:
    return f"bat-{uuid.uuid4().hex[:16]}"


def insert_batch(
    scope_id: str, supplier_id: str, preview_id: str, mode: str
) -> str:
    batch_id = generate_batch_id()
    with _connection(write=True) as connection:
        connection.execute(
            text(
                "INSERT INTO import_batches (batch_id, scope_id, supplier_id, "
                "preview_id, mode, created_at) VALUES (:batch_id, :scope_id, "
                ":supplier_id, :preview_id, :mode, :created_at)"
            ),
            {
                "batch_id": batch_id,
                "scope_id": scope_id,
                "supplier_id": supplier_id,
                "preview_id": preview_id,
                "mode": mode,
                "created_at": datetime.now(timezone.utc),
            },
        )
    return batch_id


def insert_batch_item(
    batch_id: str,
    scope_id: str,
    supplier_product_no: str,
    product_id: str | None,
    status: str,
    reason: str | None,
    asset_ids: Sequence[str],
    task_id: str | None,
    sku_count: int,
) -> None:
    with _connection(write=True) as connection:
        connection.execute(
            text(
                "INSERT INTO import_batch_items (item_id, batch_id, scope_id, "
                "supplier_product_no, product_id, status, reason, asset_ids_json, "
                "task_id, sku_count, created_at) VALUES (:item_id, :batch_id, "
                ":scope_id, :supplier_product_no, :product_id, :status, :reason, "
                ":asset_ids_json, :task_id, :sku_count, :created_at)"
            ),
            {
                "item_id": f"ibi-{uuid.uuid4().hex[:16]}",
                "batch_id": batch_id,
                "scope_id": scope_id,
                "supplier_product_no": supplier_product_no,
                "product_id": product_id,
                "status": status,
                "reason": reason,
                "asset_ids_json": json.dumps(list(asset_ids), ensure_ascii=False),
                "task_id": task_id,
                "sku_count": int(sku_count),
                "created_at": datetime.now(timezone.utc),
            },
        )


def delete_scope_data(scope_id: str) -> int:
    """清空该范围内的导入批次与批次明细；只用于演示实例重置。

    只删除限定在该范围的数据，普通导入与评测运行不受影响。
    """
    candidate = (scope_id or "").strip()
    if not candidate:
        return 0
    with _connection(write=True) as connection:
        connection.execute(
            text("DELETE FROM import_batch_items WHERE scope_id = :scope_id"),
            {"scope_id": candidate},
        )
        rows = connection.execute(
            text(
                "DELETE FROM import_batches WHERE scope_id = :scope_id "
                "RETURNING batch_id"
            ),
            {"scope_id": candidate},
        ).all()
    return len(rows)


def list_batch_items(batch_id: str, scope_id: str) -> list[dict[str, Any]]:
    with _connection(write=False) as connection:
        rows = connection.execute(
            text(
                f"SELECT {SELECT_ITEM_COLUMNS} FROM import_batch_items "
                "WHERE batch_id = :batch_id AND scope_id = :scope_id "
                "ORDER BY created_at, item_id"
            ),
            {"batch_id": batch_id, "scope_id": scope_id},
        ).all()
    return [
        {
            "item_id": row[0],
            "batch_id": row[1],
            "scope_id": row[2],
            "supplier_product_no": row[3],
            "product_id": row[4],
            "status": row[5],
            "reason": row[6],
            "asset_ids": json.loads(row[7] or "[]"),
            "task_id": row[8],
            "sku_count": int(row[9] or 0),
            "created_at": _iso_utc(row[10]),
        }
        for row in rows
    ]


# --- 逐款原子保存 -----------------------------------------------------


@dataclass
class StyleWrites:
    """一款本次新建的全部记录标识；失败时按相反顺序补偿删除。"""

    product_id: str | None = None
    # 只有本次新建的记录才参与回滚；既有记录只追加修订，不删除。
    product_created: bool = False
    supplier_product_id: str | None = None
    supplier_product_created: bool = False
    supplier_sku_ids: list[str] = field(default_factory=list)
    offer_revision_ids: list[str] = field(default_factory=list)
    sku_ids: list[str] = field(default_factory=list)
    image_ids: list[str] = field(default_factory=list)
    task_id: str | None = None
    asset_ids: list[str] = field(default_factory=list)

    def to_payload(self) -> dict[str, Any]:
        return {
            "product_id": self.product_id,
            "supplier_product_id": self.supplier_product_id,
            "supplier_sku_ids": list(self.supplier_sku_ids),
            "offer_revision_ids": list(self.offer_revision_ids),
            "sku_ids": list(self.sku_ids),
            "image_ids": list(self.image_ids),
            "task_id": self.task_id,
            "asset_ids": list(self.asset_ids),
        }


class StyleWriteError(RuntimeError):
    """某款写入失败；调用方必须先补偿删除该款本次新建的记录。"""

    def __init__(
        self, reason: str, message: str, writes: "StyleWrites | None" = None
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        # 已写入的半套记录；调用方据此补偿删除，不留半套。
        self.writes = writes if writes is not None else StyleWrites()


def rollback_style(modules: dict[str, Any], scope_id: str, writes: StyleWrites) -> list[str]:
    """按相反顺序补偿删除本款本次新建的记录；返回未能删除的残留标识。"""
    residual: list[str] = []

    def attempt(label: str, action: Callable[[], Any]) -> None:
        try:
            action()
        except Exception:  # noqa: BLE001 - 补偿失败只登记残留，不掩盖原始失败
            LOGGER.error("import rollback step failed (step=%s)", label)
            residual.append(label)

    if writes.task_id:
        attempt(
            "task",
            lambda: modules["tasks"].delete_task(scope_id, writes.task_id),
        )
    for image_id in reversed(writes.image_ids):
        attempt(
            "image",
            lambda image_id=image_id: modules["product_images"].delete_image(
                scope_id, image_id
            ),
        )
    for sku_id in reversed(writes.sku_ids):
        attempt("sku", lambda sku_id=sku_id: modules["skus"].delete_sku(scope_id, sku_id))
    for revision_id in reversed(writes.offer_revision_ids):
        attempt(
            "offer_revision",
            lambda revision_id=revision_id: modules["supplier_links"].delete_offer_revision(
                scope_id, revision_id
            ),
        )
    for supplier_sku_id in reversed(writes.supplier_sku_ids):
        attempt(
            "supplier_sku",
            lambda supplier_sku_id=supplier_sku_id: modules[
                "supplier_links"
            ].delete_supplier_sku(scope_id, supplier_sku_id),
        )
    if writes.supplier_product_created and writes.supplier_product_id:
        attempt(
            "supplier_product",
            lambda: modules["supplier_links"].delete_supplier_product(
                scope_id, writes.supplier_product_id
            ),
        )
    if writes.product_created and writes.product_id:
        attempt(
            "product",
            lambda: modules["products"].delete_product(scope_id, writes.product_id),
        )
    return residual


def write_style(
    modules: dict[str, Any],
    scope_id: str,
    supplier_id: str,
    group: dict[str, Any],
    *,
    idem_key: str,
    fingerprint: str,
    preview_id: str,
) -> tuple[StyleWrites, dict[str, Any]]:
    """逐款保存商品、实际 SKU、资料引用、输入修订与待处理任务。

    任何一步失败都抛出 StyleWriteError；调用方负责补偿删除，不留半套记录。
    """
    products_module = modules["products"]
    skus_module = modules["skus"]
    links_module = modules["supplier_links"]
    images_module = modules["product_images"]
    assets_module = modules["assets"]
    tasks_module = modules["tasks"]
    quality_module = modules["image_quality"]

    writes = StyleWrites()
    product_no = group["supplier_product_no"]
    product_name = (group.get("product_name") or product_no)[:MAX_NAME_LENGTH]
    asset_ids = [str(item["asset_id"]) for item in group.get("assets", [])]
    writes.asset_ids = list(asset_ids)

    try:
        product_id = group.get("existing_product_id")
        if product_id is None:
            product = products_module.create_product(
                scope_id, product_name, product_no[:MAX_PRODUCT_NO_LENGTH]
            )
            product_id = product.product_id
            writes.product_id = product_id
            writes.product_created = True
        product_record = products_module.get_product(scope_id, product_id)
        if product_record is None:
            raise StyleWriteError(
                REASON_PRODUCT_MISSING, "既有商品在当前范围内不可见", writes
            )

        supplier_product_id = group.get("existing_supplier_product_id")
        if supplier_product_id is None:
            supplier_product = links_module.create_supplier_product(
                scope_id, supplier_id, product_id, product_no
            )
            supplier_product_id = supplier_product.supplier_product_id
            writes.supplier_product_id = supplier_product_id
            writes.supplier_product_created = True

        matches_by_row = {
            int(item["row"]): item for item in group.get("matches", [])
        }
        for entry in group.get("specs", []):
            row_number = int(entry["row"])
            matched = matches_by_row.get(row_number, {})
            supplier_sku_id = matched.get("supplier_sku_id")
            expected_revision = 1
            if supplier_sku_id is None:
                sku_record = links_module.create_supplier_sku(
                    scope_id,
                    supplier_product_id,
                    entry["spec_code"],
                    entry["options"],
                )
                supplier_sku_id = sku_record.supplier_sku_id
                expected_revision = int(sku_record.revision)
                writes.supplier_sku_ids.append(supplier_sku_id)
            else:
                existing_sku = links_module.get_supplier_sku(scope_id, supplier_sku_id)
                if existing_sku is None:
                    raise StyleWriteError(
                        REASON_AMBIGUOUS_MATCH,
                        "既有货源规格在当前范围内不可见",
                        writes,
                    )
                expected_revision = int(existing_sku.revision)

            if matched.get("action") != "same":
                revision = links_module.create_offer_revision(
                    scope_id,
                    supplier_sku_id,
                    entry["price"],
                    links_module.CURRENCY_CNY,
                    entry["stock"],
                    expected_revision,
                )
                if revision is None:
                    raise StyleWriteError(REASON_WRITE_FAILED, "供货修订未能写入", writes)
                writes.offer_revision_ids.append(revision.offer_revision_id)

            if matched.get("supplier_sku_id") is None:
                # 只有本次新建的货源规格才登记内部 SKU；既有规格不重复登记。
                basis = (
                    f"导入确认：预检 {preview_id} 工作表 {entry['sheet']} "
                    f"第 {entry['row']} 行"
                )
                sku = skus_module.create_sku(
                    scope_id,
                    product_id,
                    entry["options"],
                    None,
                    entry["spec_code"],
                    basis,
                )
                writes.sku_ids.append(sku.sku_id)

        for asset in group.get("assets", []):
            asset_id = str(asset["asset_id"])
            assets_module.promote_asset(scope_id, asset_id)
            if asset.get("role") != ROLE_IMAGE:
                continue
            record = assets_module.get_asset(scope_id, asset_id)
            data = assets_module.read_asset_content(record) if record is not None else None
            if record is None or data is None:
                raise StyleWriteError(
                    REASON_WRITE_FAILED, "图片素材在当前范围内不可读", writes
                )
            dimensions = quality_module.probe_image_dimensions(data)
            width, height = dimensions if dimensions is not None else (0, 0)
            warnings = quality_module.build_quality_warnings(
                width,
                height,
                duplicate=images_module.product_has_digest(
                    scope_id, product_id, record.digest
                ),
                dimensions_known=dimensions is not None,
            )
            image = images_module.create_image_link(
                scope_id,
                product_id,
                images_module.TARGET_PRODUCT,
                None,
                asset_id,
                images_module.PURPOSE_MAIN,
                record.digest,
                record.mime_type,
                record.original_filename,
                width,
                height,
                warnings,
                False,
            )
            writes.image_ids.append(image.image_id)

        namespace = f"{CONFIRM_TASK_NAMESPACE}:{scope_id}:{preview_id}:{product_no}"
        creation = tasks_module.create_task(
            scope_id,
            product_id,
            TASK_OPERATION,
            int(product_record.revision),
            namespace,
            idem_key,
            fingerprint,
            f"导入确认批次：{preview_id}",
        )
        writes.task_id = str(creation.body.get("task_id") or "")
        if not writes.task_id:
            raise StyleWriteError(REASON_WRITE_FAILED, "待处理任务未能入队", writes)
    except StyleWriteError:
        raise
    except Exception as exc:  # noqa: BLE001 - 统一转换为本款写入失败
        raise StyleWriteError(
            REASON_WRITE_FAILED, type(exc).__name__, writes
        ) from exc

    return writes, {
        "supplier_product_no": product_no,
        "product_id": product_id,
        "task_id": writes.task_id,
        "sku_count": len(group.get("specs", [])),
        "asset_ids": list(asset_ids),
    }


# --- 路由 -------------------------------------------------------------


class ConfirmRequest(BaseModel):
    """确认导入的请求体；必须给出预检修订与明确选择的货号。"""

    model_config = ConfigDict(extra="ignore")

    preview_id: str
    expected_revision: int
    product_nos: list[str] = []
    mapping: dict[str, Any] | None = None
    save_template: bool = False
    scope_id: str | None = None


@dataclass(frozen=True)
class ConfirmRouterDeps:
    """路由依赖：由 main 注入，避免本模块反向依赖热点文件。

    ``task_scope`` 与 ``modules`` 允许在注册路由之后才赋值：调用方先把
    ``task_scope`` 指向一个延迟解析的函数，注册完成后再替换成真正的实现，
    这样路由注册不受模块内定义顺序约束。
    """

    authenticate: Callable[[Any], tuple[str, Any]]
    authorize_write: Callable[[Any, str], Any]
    json_response: Callable[..., Any]
    task_replay: Callable[[str, str, str], Any]
    task_finish: Callable[[str, str, str, int, dict[str, Any]], Any]
    fingerprint: Callable[[str, dict[str, Any]], str]
    idempotency_header: str
    task_scope: Callable[[str | None], str]
    modules: Callable[[], dict[str, Any]]


def _idem_key(request: Request, deps: ConfirmRouterDeps) -> str:
    return (request.headers.get(deps.idempotency_header) or "").strip()


def _load_assets(
    modules: dict[str, Any], scope_id: str, asset_ids: Sequence[str]
) -> tuple[list[dict[str, Any]], bytes | None, Response | None]:
    """按预检记录里的资料清单重新读取；返回（资料元数据, 报价表字节, 错误响应）。"""
    assets_module = modules["assets"]
    items: list[dict[str, Any]] = []
    quote_bytes: bytes | None = None
    for asset_id in asset_ids:
        record = assets_module.get_asset(scope_id, asset_id)
        if record is None:
            return [], None, None
        data = assets_module.read_asset_content(record)
        if data is None:
            return [], None, None
        role = asset_role(record.mime_type)
        items.append(
            {
                "asset_id": record.asset_id,
                "role": role,
                "mime_type": record.mime_type,
                "original_filename": record.original_filename,
                "digest": record.digest,
            }
        )
        if role == "quote" and quote_bytes is None:
            quote_bytes = data
    return items, quote_bytes, None


def build_router(deps: ConfirmRouterDeps) -> APIRouter:
    """构造确认导入路由；只暴露 admin 业务操作，助手没有确认入口。"""

    router = APIRouter()

    @router.post(IMPORTS_PATH + "/{preview_id}/confirm")
    def confirm_import(
        preview_id: str, payload: ConfirmRequest, request: Request
    ) -> Response:
        """确认导入：只纳入明确选择且身份已核实的完整款式，逐款原子保存。"""
        token_digest, error = deps.authenticate(request)
        if error is not None:
            return error
        write_error = deps.authorize_write(request, token_digest)
        if write_error is not None:
            return write_error
        idem_key = _idem_key(request, deps)
        if not idem_key:
            return deps.json_response(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

        modules = deps.modules()
        imports_module = modules["imports"]
        mapping_module = modules["mapping"]
        suppliers_module = modules["suppliers"]
        links_module = modules["supplier_links"]
        products_module = modules["products"]

        scope_value = deps.task_scope(payload.scope_id)
        namespace = f"{CONFIRM_NAMESPACE}:{scope_value}:{preview_id}"
        fingerprint = deps.fingerprint(namespace, payload.model_dump())
        replay = deps.task_replay(namespace, idem_key, fingerprint)
        if replay is not None:
            return replay

        try:
            preview = imports_module.get_preview(scope_value, preview_id)
        except imports_module.ImportStoreError:
            LOGGER.error("confirm failed: import storage unavailable")
            return deps.json_response(SERVICE_UNAVAILABLE_ERROR, 503)
        if preview is None or preview.preview_id != preview_id:
            return deps.json_response(PREVIEW_NOT_FOUND_ERROR, 404)
        if preview.scope_id != scope_value or not preview.supplier_id:
            return deps.json_response(PREVIEW_NOT_FOUND_ERROR, 404)
        # 同一份资料上已出现更新的预检：旧预检失效，不能再提交。
        try:
            latest_revision = imports_module.next_preview_revision(
                scope_value, preview.supplier_id, preview.asset_id
            ) - 1
        except imports_module.ImportStoreError:
            LOGGER.error("confirm failed: import storage unavailable")
            return deps.json_response(SERVICE_UNAVAILABLE_ERROR, 503)
        if int(latest_revision) > int(preview.revision):
            return deps.json_response(
                {
                    "code": CODE_STALE_PREVIEW,
                    "message": "同一份资料已有更新的预检，旧预检失效，请重新预检",
                    "expected_revision": int(preview.revision),
                    "current_revision": int(latest_revision),
                    "retryable": False,
                },
                409,
            )
        if int(preview.revision) != int(payload.expected_revision):
            return deps.json_response(
                {
                    "code": CODE_STALE_PREVIEW,
                    "message": "预检修订已变化，请重新预检",
                    "expected_revision": int(payload.expected_revision),
                    "current_revision": int(preview.revision),
                    "retryable": False,
                },
                409,
            )

        try:
            supplier = suppliers_module.get_supplier(scope_value, preview.supplier_id)
        except suppliers_module.SupplierStoreError:
            LOGGER.error("confirm failed: supplier storage unavailable")
            return deps.json_response(SERVICE_UNAVAILABLE_ERROR, 503)
        if supplier is None:
            return deps.json_response(SUPPLIER_NOT_FOUND_ERROR, 404)

        asset_ids = list(preview.all_asset_ids)
        asset_items, quote_bytes, _unused = _load_assets(modules, scope_value, asset_ids)
        if not asset_items or quote_bytes is None:
            return deps.json_response(ASSET_NOT_FOUND_ERROR, 404)

        try:
            workbook = mapping_module.parse_workbook(quote_bytes)
        except mapping_module.WorkbookError as exc:
            return deps.json_response(
                {"code": CODE_INVALID_WORKBOOK, "message": str(exc)}, 422
            )

        columns = [dict(column) for column in preview.columns]
        if payload.mapping:
            try:
                manual = mapping_module.resolve_mapping_keys(payload.mapping, columns)
            except mapping_module.MappingError as exc:
                return deps.json_response(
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

        current_digest = context_digest(
            scope_value,
            preview.supplier_id,
            preview.mode,
            asset_items,
            mapping_module.header_fingerprint(workbook),
            columns,
        )
        stored_digest = str(getattr(preview, "context_digest", "") or "")
        if stored_digest and stored_digest != current_digest:
            return deps.json_response(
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
            existing = load_existing_styles(
                links_module, products_module, scope_value, preview.supplier_id
            )
        except Exception:  # noqa: BLE001 - 存储不可用统一转换
            LOGGER.error("confirm failed: supplier link storage unavailable")
            return deps.json_response(SERVICE_UNAVAILABLE_ERROR, 503)

        plan = build_plan(
            extract_rows(workbook, targets),
            [item for item in asset_items if item["role"] != ROLE_QUOTE],
            existing,
            mode=preview.mode,
        )
        quote_asset = next(
            (item for item in asset_items if item["role"] == ROLE_QUOTE), None
        )
        if quote_asset is not None:
            plan["groups"] = apply_quote_references(plan["groups"], quote_asset)

        selected: list[str] = []
        for raw in payload.product_nos:
            candidate = normalize_product_no(raw)
            if candidate and candidate not in selected:
                selected.append(candidate)
        if not selected:
            return deps.json_response(
                {
                    "code": CODE_EMPTY_SELECTION,
                    "message": "确认导入必须至少明确选择一个款式",
                },
                422,
            )

        by_no = {group["supplier_product_no"]: group for group in plan["groups"]}
        unknown = [item for item in selected if item not in by_no]
        if unknown:
            return deps.json_response(
                {
                    "code": CODE_UNKNOWN_PRODUCT_NO,
                    "message": "选择的货号不在本次预检清单中",
                    "field_errors": [{"supplier_product_no": item} for item in unknown],
                },
                422,
            )

        staged = [
            item
            for item in selected
            if not by_no[item]["identity_verified"]
        ]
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

        try:
            batch_id = insert_batch(
                scope_value, preview.supplier_id, preview_id, preview.mode
            )
        except ConfirmStoreError:
            LOGGER.error("confirm failed: import batch storage unavailable")
            return deps.json_response(SERVICE_UNAVAILABLE_ERROR, 503)

        items: list[dict[str, Any]] = []
        duplicates: list[dict[str, Any]] = []
        failures: list[dict[str, Any]] = []
        task_ids: list[str] = []

        for product_no in selected:
            group = by_no[product_no]
            if group["status"] == GROUP_SUSPECTED_DUPLICATE:
                # 完全重复资料展示原结果，不重复建档。
                duplicates.append(
                    {
                        "supplier_product_no": product_no,
                        "product_id": group.get("existing_product_id"),
                        "reason": GROUP_SUSPECTED_DUPLICATE,
                    }
                )
                try:
                    insert_batch_item(
                        batch_id,
                        scope_value,
                        product_no,
                        group.get("existing_product_id"),
                        STATUS_DUPLICATE,
                        GROUP_SUSPECTED_DUPLICATE,
                        [str(item["asset_id"]) for item in group.get("assets", [])],
                        None,
                        int(group.get("spec_count") or 0),
                    )
                except ConfirmStoreError:
                    LOGGER.error("confirm failed: import batch storage unavailable")
                    return deps.json_response(SERVICE_UNAVAILABLE_ERROR, 503)
                continue

            try:
                writes, summary = write_style(
                    modules,
                    scope_value,
                    preview.supplier_id,
                    group,
                    idem_key=idem_key,
                    fingerprint=fingerprint,
                    preview_id=preview_id,
                )
            except StyleWriteError as exc:
                residual = rollback_style(modules, scope_value, exc.writes)
                failures.append(
                    {
                        "supplier_product_no": product_no,
                        "reason": exc.reason,
                        "message": exc.message,
                        "residual": residual,
                    }
                )
                try:
                    insert_batch_item(
                        batch_id,
                        scope_value,
                        product_no,
                        None,
                        STATUS_FAILED,
                        exc.reason,
                        [str(item["asset_id"]) for item in group.get("assets", [])],
                        None,
                        0,
                    )
                except ConfirmStoreError:
                    LOGGER.error("confirm failed: import batch storage unavailable")
                    return deps.json_response(SERVICE_UNAVAILABLE_ERROR, 503)
                continue

            task_ids.append(summary["task_id"])
            items.append(summary)
            try:
                insert_batch_item(
                    batch_id,
                    scope_value,
                    product_no,
                    summary["product_id"],
                    STATUS_CONFIRMED,
                    None,
                    summary["asset_ids"],
                    summary["task_id"],
                    summary["sku_count"],
                )
            except ConfirmStoreError:
                LOGGER.error("confirm failed: import batch storage unavailable")
                return deps.json_response(SERVICE_UNAVAILABLE_ERROR, 503)

        body: dict[str, Any] = {
            "batch_id": batch_id,
            "preview_id": preview_id,
            "revision": int(preview.revision),
            "scope_id": scope_value,
            "supplier_id": preview.supplier_id,
            "mode": preview.mode,
            "task_ids": task_ids,
            "items": items,
            "duplicates": duplicates,
            "failed": failures,
            "counts": {
                "confirmed": len(items),
                "duplicate": len(duplicates),
                "failed": len(failures),
            },
            "note": "确认只表示已入队；处理结果必须从任务记录读取。",
        }
        LOGGER.info(
            "import confirmed (scope=%s, batch=%s, confirmed=%d, duplicate=%d, failed=%d)",
            scope_value,
            batch_id,
            len(items),
            len(duplicates),
            len(failures),
        )
        return deps.task_finish(namespace, idem_key, fingerprint, 202, body)

    return router
