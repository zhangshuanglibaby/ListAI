"""货源关联与供货修订持久化（任务 08）。

- 同一供应商的货号唯一，不同供应商的相同货号互不合并；
- 首版一款货源只关联一个内部商品，不提供改指其他商品的入口；
- 货源规格按外码与实际选项核实：外码在货源款内唯一，规范化选项组合也不重复；
- 采购价按人民币定点金额（CNY，精确到分）记录，库存未知（null）与为零（0）分开；
- 供货变动只追加修订，历史修订不可修改或删除，每次成功写入使规格修订加 1；
- 读取与写入都限定在请求的数据范围内，跨范围一律查不到。
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterator

from sqlalchemy import text

from .db import create_database_engine

LOGGER = logging.getLogger("listai.supplier_links")

DEFAULT_LIMIT = 20
MAX_LIMIT = 100
MAX_SUPPLIER_PRODUCT_NO_LENGTH = 200
MAX_EXTERNAL_CODE_LENGTH = 200
MAX_OPTIONS = 10
CURRENCY_CNY = "CNY"
CENT = Decimal("0.01")

_WHITESPACE_RUN = re.compile(r"\s+")

SELECT_PRODUCT_COLUMNS = (
    "supplier_product_id, scope_id, supplier_id, product_id, supplier_product_no, "
    "revision, created_at, updated_at"
)
SELECT_SKU_COLUMNS = (
    "supplier_sku_id, scope_id, supplier_product_id, external_code, "
    "source_options_json, options_key, manual_verification_required, "
    "revision, created_at, updated_at"
)
SELECT_REVISION_COLUMNS = (
    "offer_revision_id, scope_id, supplier_sku_id, revision, price, currency, "
    "stock, created_at"
)

# 与迁移 0012_supplier_links 保持一致；使用 IF NOT EXISTS，迁移未执行时按需补建。
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS supplier_products (
        supplier_product_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        supplier_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        supplier_product_no TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (supplier_id, supplier_product_no)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_supplier_products_scope_created "
    "ON supplier_products (scope_id, created_at, supplier_product_id)",
    "CREATE INDEX IF NOT EXISTS ix_supplier_products_filters "
    "ON supplier_products (scope_id, supplier_id, product_id)",
    """
    CREATE TABLE IF NOT EXISTS supplier_skus (
        supplier_sku_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        supplier_product_id TEXT NOT NULL,
        external_code TEXT,
        source_options_json TEXT NOT NULL,
        options_key TEXT NOT NULL,
        manual_verification_required BOOLEAN NOT NULL DEFAULT FALSE,
        revision INTEGER NOT NULL DEFAULT 1,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (supplier_product_id, external_code),
        UNIQUE (supplier_product_id, options_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_supplier_skus_scope_created "
    "ON supplier_skus (scope_id, created_at, supplier_sku_id)",
    """
    CREATE TABLE IF NOT EXISTS offer_revisions (
        offer_revision_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        supplier_sku_id TEXT NOT NULL,
        revision INTEGER NOT NULL,
        price TEXT NOT NULL,
        currency TEXT NOT NULL DEFAULT 'CNY' CHECK (currency = 'CNY'),
        stock INTEGER,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (supplier_sku_id, revision)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_offer_revisions_scope_sku "
    "ON offer_revisions (scope_id, supplier_sku_id, revision)",
)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False


class SupplierLinksStoreError(RuntimeError):
    """货源存储不可用；调用方应返回通用错误，不泄漏细节。"""


class InvalidCursorError(ValueError):
    """分页游标无法解析；调用方应返回参数错误。"""


class InvalidSourceOptionsError(ValueError):
    """来源选项不合法。"""


class InvalidPriceError(ValueError):
    """采购价不是合法的人民币定点金额。"""


class InvalidStockError(ValueError):
    """库存不是整数或空值。"""


class DuplicateSupplierProductNoError(RuntimeError):
    """同一供应商下货号重复；此时没有写入任何记录。"""


class DuplicateSupplierSkuCodeError(RuntimeError):
    """同一货源款下外码重复；此时没有写入任何记录。"""


class SkuIdentityConflictError(RuntimeError):
    """同一货源款下规范化选项组合重复；此时没有写入或覆盖任何记录。"""


class RevisionConflictError(RuntimeError):
    """期望修订与当前修订不一致；此时没有写入任何修订。"""

    def __init__(self, current_revision: int) -> None:
        super().__init__("supplier sku revision conflict")
        self.current_revision = current_revision


@dataclass(frozen=True)
class SupplierProductRecord:
    supplier_product_id: str
    scope_id: str
    supplier_id: str
    product_id: str
    supplier_product_no: str
    revision: int
    created_at: datetime
    updated_at: datetime

    def to_payload(self) -> dict[str, Any]:
        return {
            "supplier_product_id": self.supplier_product_id,
            "supplier_id": self.supplier_id,
            "product_id": self.product_id,
            "supplier_product_no": self.supplier_product_no,
            "scope_id": self.scope_id,
            "revision": int(self.revision),
            "created_at": _iso_utc(self.created_at),
        }


@dataclass(frozen=True)
class SupplierSkuRecord:
    supplier_sku_id: str
    scope_id: str
    supplier_product_id: str
    external_code: str | None
    source_options: tuple[dict[str, str], ...]
    manual_verification_required: bool
    revision: int
    created_at: datetime
    updated_at: datetime

    def to_payload(self) -> dict[str, Any]:
        return {
            "supplier_sku_id": self.supplier_sku_id,
            "supplier_product_id": self.supplier_product_id,
            "external_code": self.external_code,
            "source_options": [dict(option) for option in self.source_options],
            "manual_verification_required": bool(self.manual_verification_required),
            "scope_id": self.scope_id,
            "revision": int(self.revision),
            "created_at": _iso_utc(self.created_at),
        }


@dataclass(frozen=True)
class OfferRevisionRecord:
    offer_revision_id: str
    scope_id: str
    supplier_sku_id: str
    revision: int
    price: str
    currency: str
    stock: int | None
    created_at: datetime

    def to_payload(self) -> dict[str, Any]:
        return {
            "offer_revision_id": self.offer_revision_id,
            "supplier_sku_id": self.supplier_sku_id,
            "revision": int(self.revision),
            "price": self.price,
            "currency": self.currency,
            "stock": self.stock,
            "created_at": _iso_utc(self.created_at),
        }


def _iso_utc(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def normalize_source_options(raw: Any) -> list[dict[str, str]]:
    """校验来源选项；空白折叠但不改变大小写，按原顺序返回。"""
    if not isinstance(raw, list):
        raise InvalidSourceOptionsError("source_options must be a list")
    if len(raw) > MAX_OPTIONS:
        raise InvalidSourceOptionsError("too many source options")
    normalized: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise InvalidSourceOptionsError("each source option must be an object")
        name = item.get("name")
        value = item.get("value")
        if not isinstance(name, str) or not isinstance(value, str):
            raise InvalidSourceOptionsError("source option name and value must be strings")
        clean_name = _WHITESPACE_RUN.sub(" ", name).strip()
        clean_value = _WHITESPACE_RUN.sub(" ", value).strip()
        if not clean_name or not clean_value:
            raise InvalidSourceOptionsError("source option name and value must not be empty")
        normalized.append({"name": clean_name, "value": clean_value})
    return normalized


def source_options_key(options: Any) -> str:
    """规范化组合键：与选项顺序无关且不区分大小写。"""
    parts = [
        f"{str(option['name']).casefold()}={str(option['value']).casefold()}"
        for option in options
    ]
    parts.sort()
    return "|".join(parts)


def normalize_price(raw: Any) -> str:
    """把人民币金额规范化为定点十进制字符串（精确到分）。"""
    if not isinstance(raw, str):
        raise InvalidPriceError("price must be a decimal string")
    text_value = raw.strip()
    if not text_value:
        raise InvalidPriceError("price must be a decimal string")
    try:
        amount = Decimal(text_value)
    except InvalidOperation as exc:
        raise InvalidPriceError("price must be a decimal string") from exc
    if not amount.is_finite() or amount < 0:
        raise InvalidPriceError("price must be a non-negative finite decimal")
    quantized = amount.quantize(CENT)
    if quantized != amount:
        raise InvalidPriceError("CNY price supports at most two decimal places")
    return format(quantized, "f")


def normalize_stock(raw: Any) -> int | None:
    """库存：null 表示未知，0 表示为零，其余非负整数表示件数。"""
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise InvalidStockError("stock must be a non-negative integer or null")
    return raw


def _encode_cursor(payload: dict[str, Any]) -> str:
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return base64.urlsafe_b64encode(encoded.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_cursor(raw: str) -> dict[str, Any]:
    candidate = (raw or "").strip()
    if not candidate:
        raise InvalidCursorError("empty cursor")
    padding = "=" * (-len(candidate) % 4)
    try:
        decoded = base64.urlsafe_b64decode(candidate + padding).decode("utf-8")
        data = json.loads(decoded)
    except (binascii.Error, ValueError, KeyError, TypeError) as exc:
        raise InvalidCursorError("invalid cursor") from exc
    if not isinstance(data, dict):
        raise InvalidCursorError("invalid cursor")
    return data


def encode_product_cursor(record: SupplierProductRecord) -> str:
    return _encode_cursor(
        {"created_at": _iso_utc(record.created_at), "supplier_product_id": record.supplier_product_id}
    )


def encode_revision_cursor(record: OfferRevisionRecord) -> str:
    return _encode_cursor({"revision": int(record.revision)})


def _row_to_product(row: Any) -> SupplierProductRecord:
    return SupplierProductRecord(
        supplier_product_id=row[0],
        scope_id=row[1],
        supplier_id=row[2],
        product_id=row[3],
        supplier_product_no=row[4],
        revision=int(row[5]),
        created_at=row[6],
        updated_at=row[7],
    )


def _row_to_sku(row: Any) -> SupplierSkuRecord:
    try:
        raw_options = json.loads(row[4])
    except (TypeError, ValueError) as exc:
        raise SupplierLinksStoreError("supplier sku storage unavailable") from exc
    options = tuple(
        {"name": str(item["name"]), "value": str(item["value"])}
        for item in raw_options
    )
    return SupplierSkuRecord(
        supplier_sku_id=row[0],
        scope_id=row[1],
        supplier_product_id=row[2],
        external_code=row[3],
        source_options=options,
        manual_verification_required=bool(row[6]),
        revision=int(row[7]),
        created_at=row[8],
        updated_at=row[9],
    )


def _row_to_revision(row: Any) -> OfferRevisionRecord:
    return OfferRevisionRecord(
        offer_revision_id=row[0],
        scope_id=row[1],
        supplier_sku_id=row[2],
        revision=int(row[3]),
        price=str(row[4]),
        currency=str(row[5]),
        stock=None if row[6] is None else int(row[6]),
        created_at=row[7],
    )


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
            raise SupplierLinksStoreError("supplier links storage unavailable") from exc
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
    except (
        SupplierLinksStoreError,
        InvalidCursorError,
        InvalidSourceOptionsError,
        InvalidPriceError,
        InvalidStockError,
        DuplicateSupplierProductNoError,
        DuplicateSupplierSkuCodeError,
        SkuIdentityConflictError,
        RevisionConflictError,
    ):
        raise
    except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
        raise SupplierLinksStoreError("supplier links storage unavailable") from exc
    finally:
        engine.dispose()


def create_supplier_product(
    scope_id: str,
    supplier_id: str,
    product_id: str,
    supplier_product_no: str,
) -> SupplierProductRecord:
    """按供应商与货号建立货源关联；同供应商重复货号时拒绝且不写入。"""
    now = datetime.now(timezone.utc)
    supplier_product_id = f"sp-{uuid.uuid4().hex[:16]}"
    with _connection(write=True) as connection:
        row = connection.execute(
            text(
                "INSERT INTO supplier_products "
                "(supplier_product_id, scope_id, supplier_id, product_id, "
                "supplier_product_no, revision, created_at, updated_at) "
                "VALUES (:supplier_product_id, :scope_id, :supplier_id, :product_id, "
                ":supplier_product_no, :revision, :created_at, :updated_at) "
                "ON CONFLICT DO NOTHING "
                f"RETURNING {SELECT_PRODUCT_COLUMNS}"
            ),
            {
                "supplier_product_id": supplier_product_id,
                "scope_id": scope_id,
                "supplier_id": supplier_id,
                "product_id": product_id,
                "supplier_product_no": supplier_product_no,
                "revision": 1,
                "created_at": now,
                "updated_at": now,
            },
        ).first()
        if row is None:
            raise DuplicateSupplierProductNoError("duplicate supplier product no")
    return _row_to_product(row)


def get_supplier_product(
    scope_id: str, supplier_product_id: str
) -> SupplierProductRecord | None:
    candidate = (supplier_product_id or "").strip()
    if not candidate:
        return None
    with _connection(write=False) as connection:
        row = connection.execute(
            text(
                f"SELECT {SELECT_PRODUCT_COLUMNS} FROM supplier_products "
                "WHERE supplier_product_id = :supplier_product_id "
                "AND scope_id = :scope_id"
            ),
            {"supplier_product_id": candidate, "scope_id": scope_id},
        ).first()
    return _row_to_product(row) if row is not None else None


def list_supplier_products(
    scope_id: str,
    supplier_id: str | None = None,
    product_id: str | None = None,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> tuple[list[SupplierProductRecord], str | None]:
    """按范围、供应商与商品过滤，按创建顺序稳定分页。"""
    clauses = ["scope_id = :scope_id"]
    params: dict[str, Any] = {"scope_id": scope_id, "row_limit": int(limit) + 1}
    if supplier_id:
        clauses.append("supplier_id = :supplier_id")
        params["supplier_id"] = supplier_id
    if product_id:
        clauses.append("product_id = :product_id")
        params["product_id"] = product_id
    if cursor:
        data = _decode_cursor(cursor)
        try:
            created_at = datetime.fromisoformat(str(data["created_at"]))
            cursor_id = str(data["supplier_product_id"])
        except (ValueError, KeyError, TypeError) as exc:
            raise InvalidCursorError("invalid cursor") from exc
        if not cursor_id:
            raise InvalidCursorError("invalid cursor")
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        clauses.append(
            "(created_at, supplier_product_id) > "
            "(:cursor_created_at, :cursor_supplier_product_id)"
        )
        params["cursor_created_at"] = created_at.astimezone(timezone.utc)
        params["cursor_supplier_product_id"] = cursor_id

    statement = (
        f"SELECT {SELECT_PRODUCT_COLUMNS} FROM supplier_products WHERE "
        + " AND ".join(clauses)
        + " ORDER BY created_at, supplier_product_id LIMIT :row_limit"
    )
    with _connection(write=False) as connection:
        rows = connection.execute(text(statement), params).all()
    records = [_row_to_product(row) for row in rows]
    has_more = len(records) > int(limit)
    page = records[: int(limit)]
    next_cursor = encode_product_cursor(page[-1]) if has_more and page else None
    return page, next_cursor


def create_supplier_sku(
    scope_id: str,
    supplier_product_id: str,
    external_code: Any,
    source_options: Any,
) -> SupplierSkuRecord:
    """登记一条货源规格；外码重复或选项组合冲突时拒绝，不覆盖已有记录。

    ``external_code`` 原样保留；缺失（None）时 ``manual_verification_required`` 为 true。
    """
    if external_code is not None and not isinstance(external_code, str):
        raise InvalidSourceOptionsError("external_code must be a string or null")
    if isinstance(external_code, str) and len(external_code) > MAX_EXTERNAL_CODE_LENGTH:
        raise InvalidSourceOptionsError("external_code is too long")
    # 空字符串与缺失同义：不作为非空外码参与唯一约束。
    if external_code == "":
        external_code = None
    normalized_options = normalize_source_options(source_options)
    key = source_options_key(normalized_options)
    manual = external_code is None
    now = datetime.now(timezone.utc)
    supplier_sku_id = f"ssku-{uuid.uuid4().hex[:16]}"

    with _connection(write=True) as connection:
        row = connection.execute(
            text(
                "INSERT INTO supplier_skus "
                "(supplier_sku_id, scope_id, supplier_product_id, external_code, "
                "source_options_json, options_key, manual_verification_required, "
                "revision, created_at, updated_at) "
                "VALUES (:supplier_sku_id, :scope_id, :supplier_product_id, "
                ":external_code, :source_options_json, :options_key, "
                ":manual_verification_required, :revision, :created_at, :updated_at) "
                "ON CONFLICT DO NOTHING "
                f"RETURNING {SELECT_SKU_COLUMNS}"
            ),
            {
                "supplier_sku_id": supplier_sku_id,
                "scope_id": scope_id,
                "supplier_product_id": supplier_product_id,
                "external_code": external_code,
                "source_options_json": json.dumps(
                    source_options, ensure_ascii=False, sort_keys=True
                ),
                "options_key": key,
                "manual_verification_required": manual,
                "revision": 1,
                "created_at": now,
                "updated_at": now,
            },
        ).first()
        if row is None:
            duplicate_code = None
            if external_code is not None and external_code != "":
                duplicate_code = connection.execute(
                    text(
                        "SELECT supplier_sku_id FROM supplier_skus "
                        "WHERE supplier_product_id = :supplier_product_id "
                        "AND external_code = :external_code"
                    ),
                    {
                        "supplier_product_id": supplier_product_id,
                        "external_code": external_code,
                    },
                ).first()
            if duplicate_code is not None:
                raise DuplicateSupplierSkuCodeError("duplicate supplier sku external code")
            conflict = connection.execute(
                text(
                    "SELECT supplier_sku_id FROM supplier_skus "
                    "WHERE supplier_product_id = :supplier_product_id "
                    "AND options_key = :options_key"
                ),
                {"supplier_product_id": supplier_product_id, "options_key": key},
            ).first()
            if conflict is not None:
                raise SkuIdentityConflictError("duplicate supplier sku option combination")
            raise SupplierLinksStoreError("supplier sku storage unavailable")
    return _row_to_sku(row)


def get_supplier_sku(
    scope_id: str, supplier_sku_id: str
) -> SupplierSkuRecord | None:
    candidate = (supplier_sku_id or "").strip()
    if not candidate:
        return None
    with _connection(write=False) as connection:
        row = connection.execute(
            text(
                f"SELECT {SELECT_SKU_COLUMNS} FROM supplier_skus "
                "WHERE supplier_sku_id = :supplier_sku_id AND scope_id = :scope_id"
            ),
            {"supplier_sku_id": candidate, "scope_id": scope_id},
        ).first()
    return _row_to_sku(row) if row is not None else None


def encode_sku_cursor(record: SupplierSkuRecord) -> str:
    return _encode_cursor(
        {"created_at": _iso_utc(record.created_at), "supplier_sku_id": record.supplier_sku_id}
    )


def list_supplier_skus(
    scope_id: str,
    supplier_product_id: str,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> tuple[list[SupplierSkuRecord], str | None]:
    """按范围与货源款分页列出货源规格，按创建顺序稳定排序。"""
    clauses = ["scope_id = :scope_id", "supplier_product_id = :supplier_product_id"]
    params: dict[str, Any] = {
        "scope_id": scope_id,
        "supplier_product_id": supplier_product_id,
        "row_limit": int(limit) + 1,
    }
    if cursor:
        data = _decode_cursor(cursor)
        try:
            created_at = datetime.fromisoformat(str(data["created_at"]))
            cursor_id = str(data["supplier_sku_id"])
        except (ValueError, KeyError, TypeError) as exc:
            raise InvalidCursorError("invalid cursor") from exc
        if not cursor_id:
            raise InvalidCursorError("invalid cursor")
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        clauses.append(
            "(created_at, supplier_sku_id) > (:cursor_created_at, :cursor_supplier_sku_id)"
        )
        params["cursor_created_at"] = created_at.astimezone(timezone.utc)
        params["cursor_supplier_sku_id"] = cursor_id

    statement = (
        f"SELECT {SELECT_SKU_COLUMNS} FROM supplier_skus WHERE "
        + " AND ".join(clauses)
        + " ORDER BY created_at, supplier_sku_id LIMIT :row_limit"
    )
    with _connection(write=False) as connection:
        rows = connection.execute(text(statement), params).all()
    records = [_row_to_sku(row) for row in rows]
    has_more = len(records) > int(limit)
    page = records[: int(limit)]
    next_cursor = encode_sku_cursor(page[-1]) if has_more and page else None
    return page, next_cursor


def create_offer_revision(
    scope_id: str,
    supplier_sku_id: str,
    price: str,
    currency: str,
    stock: int | None,
    expected_revision: int,
) -> OfferRevisionRecord | None:
    """追加一条供货修订；规格修订加 1，历史修订永不被修改或删除。

    规格不存在或不属于当前范围返回 None；期望修订不一致抛出 RevisionConflictError。
    """
    candidate = (supplier_sku_id or "").strip()
    if not candidate:
        return None
    now = datetime.now(timezone.utc)
    offer_revision_id = f"ofr-{uuid.uuid4().hex[:16]}"
    with _connection(write=True) as connection:
        updated = connection.execute(
            text(
                "UPDATE supplier_skus SET revision = revision + 1, "
                "updated_at = :updated_at "
                "WHERE supplier_sku_id = :supplier_sku_id AND scope_id = :scope_id "
                "AND revision = :expected_revision RETURNING revision"
            ),
            {
                "supplier_sku_id": candidate,
                "scope_id": scope_id,
                "expected_revision": int(expected_revision),
                "updated_at": now,
            },
        ).first()
        if updated is None:
            current = connection.execute(
                text(
                    "SELECT revision FROM supplier_skus "
                    "WHERE supplier_sku_id = :supplier_sku_id AND scope_id = :scope_id"
                ),
                {"supplier_sku_id": candidate, "scope_id": scope_id},
            ).first()
            if current is None:
                return None
            raise RevisionConflictError(int(current[0]))

        revision = int(updated[0])
        row = connection.execute(
            text(
                "INSERT INTO offer_revisions "
                "(offer_revision_id, scope_id, supplier_sku_id, revision, price, "
                "currency, stock, created_at) "
                "VALUES (:offer_revision_id, :scope_id, :supplier_sku_id, :revision, "
                ":price, :currency, :stock, :created_at) "
                f"RETURNING {SELECT_REVISION_COLUMNS}"
            ),
            {
                "offer_revision_id": offer_revision_id,
                "scope_id": scope_id,
                "supplier_sku_id": candidate,
                "revision": revision,
                "price": price,
                "currency": currency,
                "stock": stock,
                "created_at": now,
            },
        ).first()
    if row is None:
        raise SupplierLinksStoreError("offer revision storage unavailable")
    return _row_to_revision(row)


def list_offer_revisions(
    scope_id: str,
    supplier_sku_id: str,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> tuple[list[OfferRevisionRecord], str | None]:
    """按修订号升序返回全部历史修订；没有任何修订时返回空列表。"""
    clauses = ["scope_id = :scope_id", "supplier_sku_id = :supplier_sku_id"]
    params: dict[str, Any] = {
        "scope_id": scope_id,
        "supplier_sku_id": supplier_sku_id,
        "row_limit": int(limit) + 1,
    }
    if cursor:
        data = _decode_cursor(cursor)
        try:
            cursor_revision = int(data["revision"])
        except (ValueError, KeyError, TypeError) as exc:
            raise InvalidCursorError("invalid cursor") from exc
        clauses.append("revision > :cursor_revision")
        params["cursor_revision"] = cursor_revision

    statement = (
        f"SELECT {SELECT_REVISION_COLUMNS} FROM offer_revisions WHERE "
        + " AND ".join(clauses)
        + " ORDER BY revision LIMIT :row_limit"
    )
    with _connection(write=False) as connection:
        rows = connection.execute(text(statement), params).all()
    records = [_row_to_revision(row) for row in rows]
    has_more = len(records) > int(limit)
    page = records[: int(limit)]
    next_cursor = encode_revision_cursor(page[-1]) if has_more and page else None
    return page, next_cursor


def delete_supplier_product(scope_id: str, supplier_product_id: str) -> bool:
    """物理删除一条货源关联；只用于导入确认的逐款回滚。

    只删除本次新建的货源款记录，不改写任何历史供货修订。
    """
    candidate = (supplier_product_id or "").strip()
    if not candidate:
        return False
    with _connection(write=True) as connection:
        row = connection.execute(
            text(
                "DELETE FROM supplier_products WHERE supplier_product_id = :id "
                "AND scope_id = :scope_id RETURNING supplier_product_id"
            ),
            {"id": candidate, "scope_id": scope_id},
        ).first()
    return row is not None


def delete_supplier_sku(scope_id: str, supplier_sku_id: str) -> bool:
    """物理删除一条货源规格及其全部供货修订；只用于导入确认的逐款回滚。"""
    candidate = (supplier_sku_id or "").strip()
    if not candidate:
        return False
    with _connection(write=True) as connection:
        connection.execute(
            text(
                "DELETE FROM offer_revisions WHERE supplier_sku_id = :id "
                "AND scope_id = :scope_id"
            ),
            {"id": candidate, "scope_id": scope_id},
        )
        row = connection.execute(
            text(
                "DELETE FROM supplier_skus WHERE supplier_sku_id = :id "
                "AND scope_id = :scope_id RETURNING supplier_sku_id"
            ),
            {"id": candidate, "scope_id": scope_id},
        ).first()
    return row is not None


def delete_offer_revision(scope_id: str, offer_revision_id: str) -> bool:
    """物理删除一条供货修订；只用于导入确认的逐款回滚。"""
    candidate = (offer_revision_id or "").strip()
    if not candidate:
        return False
    with _connection(write=True) as connection:
        row = connection.execute(
            text(
                "DELETE FROM offer_revisions WHERE offer_revision_id = :id "
                "AND scope_id = :scope_id RETURNING offer_revision_id"
            ),
            {"id": candidate, "scope_id": scope_id},
        ).first()
    return row is not None
