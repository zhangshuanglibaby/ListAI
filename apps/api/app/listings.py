"""模拟美国站刊登草稿与销售变体快照（任务 26）。

- 刊登只面向固定的模拟美国市场与模拟渠道，不连接任何真实店铺，也不保存任何店铺凭据；
- 同一商品在同一数据范围内只允许一份刊登：重复创建不写入任何记录；
- handle 由服务端生成并在站内唯一；创建后不再改变（稳定）；
- 变体是创建时的快照：按当时在册（ACTIVE）SKU 一一映射，不按选项笛卡尔积补建任何组合；
  无选项的单一规格对应空选项数组，不编造选项；
- 快照创建后不再被改写；当前在册 SKU 集合与快照不一致时只提示核对，不自动补建或删除变体；
- 草稿初始允许缺售价：价格保持缺失，不编造任何售价；
- 售价（任务 27）只能由 admin 显式录入的美元金额写入：从不按采购价换算，也不随供货变更
  自动改动；保存金额与确认决定是两个独立动作，金额一旦变更，原确认立即失效。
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
from typing import Any, Iterable, Iterator

from sqlalchemy import text

from .db import create_database_engine

LOGGER = logging.getLogger("listai.listings")

MARKET = "US"
CHANNEL = "shopify_simulated"
DRAFT_STATUS = "DRAFT"
VALID_STATUSES: tuple[str, ...] = (DRAFT_STATUS,)
VALID_MARKETS: tuple[str, ...] = (MARKET,)
VALID_CHANNELS: tuple[str, ...] = (CHANNEL,)

DEFAULT_LIMIT = 20
MAX_LIMIT = 100
MAX_HANDLE_SLUG_LENGTH = 40

# 售价（任务 27）：首版只接受明确的人工美元金额，正数、至多两位小数。
PRICE_CURRENCY = "USD"
PRICE_REQUIRED_RULE = "PRICE_REQUIRED"
PRICE_CENT = Decimal("0.01")

SELECT_COLUMNS = (
    "listing_id, scope_id, product_id, handle, market, channel, status, price, "
    "variants_json, revision, created_at, updated_at"
)

# 与迁移 0015_listings 保持一致；使用 IF NOT EXISTS，迁移未执行时按需补建。
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS listings (
        listing_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        handle TEXT NOT NULL,
        market TEXT NOT NULL DEFAULT 'US'
            CHECK (market IN ('US')),
        channel TEXT NOT NULL DEFAULT 'shopify_simulated'
            CHECK (channel IN ('shopify_simulated')),
        status TEXT NOT NULL DEFAULT 'DRAFT'
            CHECK (status IN ('DRAFT')),
        price TEXT,
        variants_json TEXT NOT NULL DEFAULT '[]',
        revision INTEGER NOT NULL DEFAULT 1,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, product_id, market),
        UNIQUE (handle)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_listings_scope_product "
    "ON listings (scope_id, product_id, created_at, listing_id)",
    # 变体美元售价与确认记录（任务 27）：与创建时的变体快照分表保存，
    # 快照本身永不被改写；草稿允许空价，空价即未确认。
    """
    CREATE TABLE IF NOT EXISTS listing_variant_prices (
        price_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        listing_id TEXT NOT NULL,
        sku_id TEXT NOT NULL,
        price TEXT,
        currency TEXT NOT NULL DEFAULT 'USD'
            CHECK (currency IN ('USD')),
        confirmed_by TEXT,
        confirmed_at TIMESTAMPTZ,
        confirmed_revision INTEGER,
        revision INTEGER NOT NULL DEFAULT 1,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (listing_id, sku_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_listing_variant_prices_scope_listing "
    "ON listing_variant_prices (scope_id, listing_id, sku_id)",
)

PRICE_SELECT_COLUMNS = (
    "listing_id, sku_id, price, currency, confirmed_by, confirmed_at, "
    "confirmed_revision, revision, updated_at"
)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False

_NON_HANDLE_CHARS = re.compile(r"[^a-z0-9]+")


class ListingStoreError(RuntimeError):
    """刊登存储不可用；调用方应返回通用错误，不泄漏细节。"""


class InvalidCursorError(ValueError):
    """分页游标无法解析；调用方应返回参数错误。"""


class ListingAlreadyExistsError(RuntimeError):
    """同一商品在固定模拟市场已存在刊登；此时没有写入任何记录。"""

    def __init__(self, product_id: str) -> None:
        super().__init__("listing already exists")
        self.product_id = product_id


@dataclass(frozen=True)
class ListingRecord:
    """一份刊登草稿；变体是创建时的快照，创建后不再改写。"""

    listing_id: str
    scope_id: str
    product_id: str
    handle: str
    market: str
    channel: str
    status: str
    price: str | None
    variants: tuple[dict[str, Any], ...]
    revision: int
    created_at: datetime
    updated_at: datetime

    def to_payload(self) -> dict[str, Any]:
        return {
            "listing_id": self.listing_id,
            "product_id": self.product_id,
            "scope_id": self.scope_id,
            "handle": self.handle,
            "market": self.market,
            "channel": self.channel,
            "status": self.status,
            # 草稿初始允许缺售价：缺失状态原样保留，不编造任何售价。
            "price": self.price,
            "revision": self.revision,
            "variants": [dict(variant) for variant in self.variants],
            "created_at": _iso_utc(self.created_at),
            "updated_at": _iso_utc(self.updated_at),
        }


def _iso_utc(value: datetime) -> str:
    """统一输出 UTC ISO 8601 时间戳。"""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


class ListingRevisionConflictError(RuntimeError):
    """期望修订与当前修订不一致；本次写入未生效。"""

    def __init__(self, current_revision: int) -> None:
        super().__init__("listing revision conflict")
        self.current_revision = int(current_revision)


@dataclass(frozen=True)
class VariantPriceRecord:
    """一条变体的美元售价记录：金额与确认决定分列，便于区分保存与确认。"""

    listing_id: str
    sku_id: str
    price: str | None
    currency: str
    confirmed_by: str | None
    confirmed_at: datetime | None
    confirmed_revision: int | None
    revision: int
    updated_at: datetime

    def to_payload(self) -> dict[str, Any]:
        return {
            "listing_id": self.listing_id,
            "sku_id": self.sku_id,
            "price": self.price,
            "currency": self.currency,
            "confirmed_by": self.confirmed_by,
            "confirmed_at": _iso_utc(self.confirmed_at) if self.confirmed_at else None,
            "confirmed_revision": self.confirmed_revision,
            "revision": self.revision,
            "updated_at": _iso_utc(self.updated_at),
        }


@dataclass(frozen=True)
class VariantPriceWriteResult:
    """一次售价写入的结果：写入后的刊登与全部变体售价记录。"""

    listing: ListingRecord
    prices: tuple[VariantPriceRecord, ...]


def _row_to_price(row: Any) -> VariantPriceRecord:
    return VariantPriceRecord(
        listing_id=row[0],
        sku_id=row[1],
        price=row[2],
        currency=str(row[3]),
        confirmed_by=row[4],
        confirmed_at=row[5],
        confirmed_revision=None if row[6] is None else int(row[6]),
        revision=int(row[7]),
        updated_at=row[8],
    )


def _normalize_variant(raw: Any) -> dict[str, Any]:
    """把一条变体规范为只含 sku_id 与 options 的公开结构。"""
    if not isinstance(raw, dict):
        raise ListingStoreError("listing storage unavailable")
    options = raw.get("options")
    if not isinstance(options, list):
        raise ListingStoreError("listing storage unavailable")
    return {
        "sku_id": str(raw.get("sku_id") or ""),
        "options": [
            {"name": str(option.get("name")), "value": str(option.get("value"))}
            for option in options
            if isinstance(option, dict)
        ],
    }


def _row_to_record(row: Any) -> ListingRecord:
    try:
        raw_variants = json.loads(row[8])
    except (TypeError, ValueError) as exc:
        raise ListingStoreError("listing storage unavailable") from exc
    if not isinstance(raw_variants, list):
        raise ListingStoreError("listing storage unavailable")
    variants = tuple(_normalize_variant(item) for item in raw_variants)
    return ListingRecord(
        listing_id=row[0],
        scope_id=row[1],
        product_id=row[2],
        handle=row[3],
        market=row[4],
        channel=row[5],
        status=row[6],
        price=row[7],
        variants=variants,
        revision=int(row[9]),
        created_at=row[10],
        updated_at=row[11],
    )


def encode_cursor(record: ListingRecord) -> str:
    """把排序位置编码为不透明的游标。"""
    payload = json.dumps(
        {"created_at": _iso_utc(record.created_at), "listing_id": record.listing_id},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    encoded = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")
    return encoded.rstrip("=")


def decode_cursor(raw: str) -> tuple[datetime, str]:
    """解析游标；无法解析时抛出 InvalidCursorError。"""
    candidate = (raw or "").strip()
    if not candidate:
        raise InvalidCursorError("empty cursor")
    padding = "=" * (-len(candidate) % 4)
    try:
        decoded = base64.urlsafe_b64decode(candidate + padding).decode("utf-8")
        data = json.loads(decoded)
        created_at = datetime.fromisoformat(str(data["created_at"]))
        listing_id = str(data["listing_id"])
    except (binascii.Error, ValueError, KeyError, TypeError) as exc:
        raise InvalidCursorError("invalid cursor") from exc
    if not listing_id:
        raise InvalidCursorError("invalid cursor")
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return created_at.astimezone(timezone.utc), listing_id


def generate_handle(product_id: str, internal_code: str | None) -> str:
    """生成稳定且站内唯一的 handle。

    商品身份全局唯一，因此 handle 以商品身份结尾，天然不会与另一商品重复；
    创建后 handle 写入记录且不再改变。
    """
    slug = _NON_HANDLE_CHARS.sub("-", str(internal_code or "").lower()).strip("-")
    slug = slug[:MAX_HANDLE_SLUG_LENGTH].strip("-")
    if not slug:
        slug = "listing"
    identity = _NON_HANDLE_CHARS.sub("-", str(product_id or "").lower()).strip("-")
    if not identity:
        raise ListingStoreError("listing storage unavailable")
    return f"{slug}-{identity}"


def variants_from_skus(records: Iterable[Any]) -> list[dict[str, Any]]:
    """把在册 SKU 一一映射为销售变体；不补建任何不存在的组合。

    SKU 的选项原样映射：无选项的单一规格得到空选项数组，不编造选项。
    """
    variants: list[dict[str, Any]] = []
    for record in records:
        options = getattr(record, "options", ()) or ()
        variants.append(
            {
                "sku_id": str(getattr(record, "sku_id", "")),
                "options": [
                    {"name": str(option["name"]), "value": str(option["value"])}
                    for option in options
                ],
            }
        )
    return variants


def variant_signature(variants: Any) -> tuple[tuple[str, tuple[tuple[str, str], ...]], ...]:
    """变体集合的可比较签名：按 sku_id 与选项内容整体比较，顺序无关。"""
    items: list[tuple[str, tuple[tuple[str, str], ...]]] = []
    if not isinstance(variants, (list, tuple)):
        return ()
    for variant in variants:
        if not isinstance(variant, dict):
            continue
        raw_options = variant.get("options")
        options = tuple(
            sorted(
                (str(option.get("name")), str(option.get("value")))
                for option in raw_options
                if isinstance(option, dict)
            )
        ) if isinstance(raw_options, (list, tuple)) else ()
        items.append((str(variant.get("sku_id") or ""), options))
    items.sort()
    return tuple(items)


def snapshot_matches(snapshot: Any, current: Any) -> bool:
    """快照与当前在册 SKU 集合是否一致；不一致时只提示核对，不改写快照。"""
    return variant_signature(snapshot) == variant_signature(current)


def _prepare_schema() -> None:
    """按需补建表结构；每个进程只执行一次，失败时不缓存成功状态。"""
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
            raise ListingStoreError("listing storage unavailable") from exc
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
        ListingStoreError,
        InvalidCursorError,
        ListingAlreadyExistsError,
        ListingRevisionConflictError,
    ):
        raise
    except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
        raise ListingStoreError("listing storage unavailable") from exc
    finally:
        engine.dispose()


def create_listing(
    scope_id: str,
    product_id: str,
    handle: str,
    variants: list[dict[str, Any]],
) -> ListingRecord:
    """创建一份刊登草稿；同一商品已有刊登时抛出冲突且不写入任何记录。"""
    listing_id = f"lst-{uuid.uuid4().hex[:16]}"
    now = datetime.now(timezone.utc)
    statement = (
        "INSERT INTO listings (listing_id, scope_id, product_id, handle, market, "
        "channel, status, price, variants_json, revision, created_at, updated_at) "
        "VALUES (:listing_id, :scope_id, :product_id, :handle, :market, :channel, "
        ":status, :price, :variants_json, :revision, :created_at, :updated_at) "
        "ON CONFLICT DO NOTHING "
        f"RETURNING {SELECT_COLUMNS}"
    )
    payload = json.dumps(
        [_normalize_variant(variant) for variant in variants],
        ensure_ascii=False,
        sort_keys=True,
    )
    with _connection(write=True) as connection:
        row = connection.execute(
            text(statement),
            {
                "listing_id": listing_id,
                "scope_id": scope_id,
                "product_id": product_id,
                "handle": handle,
                "market": MARKET,
                "channel": CHANNEL,
                "status": DRAFT_STATUS,
                # 草稿初始允许缺售价：不写入任何编造的价格。
                "price": None,
                "variants_json": payload,
                "revision": 1,
                "created_at": now,
                "updated_at": now,
            },
        ).first()
        if row is None:
            existing = connection.execute(
                text(
                    "SELECT listing_id FROM listings "
                    "WHERE scope_id = :scope_id AND product_id = :product_id "
                    "AND market = :market"
                ),
                {
                    "scope_id": scope_id,
                    "product_id": product_id,
                    "market": MARKET,
                },
            ).first()
            if existing is not None:
                raise ListingAlreadyExistsError(product_id)
            raise ListingStoreError("listing storage unavailable")
    return _row_to_record(row)


def get_listing(scope_id: str, listing_id: str) -> ListingRecord | None:
    """按身份与范围读取刊登；不属于该范围或不存在时返回 None。"""
    candidate = (listing_id or "").strip()
    if not candidate:
        return None
    with _connection(write=False) as connection:
        row = connection.execute(
            text(
                f"SELECT {SELECT_COLUMNS} FROM listings "
                "WHERE listing_id = :listing_id AND scope_id = :scope_id"
            ),
            {"listing_id": candidate, "scope_id": scope_id},
        ).first()
    if row is None:
        return None
    return _row_to_record(row)


def find_listing_by_product(scope_id: str, product_id: str) -> ListingRecord | None:
    """按范围与商品查找固定模拟美国市场的那一份刊登；不存在返回 None。

    同一商品在固定模拟市场只允许一份刊登：重复创建前先据此判定冲突，
    冲突时不写入任何记录。
    """
    with _connection(write=False) as connection:
        row = connection.execute(
            text(
                f"SELECT {SELECT_COLUMNS} FROM listings "
                "WHERE scope_id = :scope_id AND product_id = :product_id "
                "AND market = :market"
            ),
            {"scope_id": scope_id, "product_id": product_id, "market": MARKET},
        ).first()
    if row is None:
        return None
    return _row_to_record(row)


def get_listing_scope(listing_id: str) -> str | None:
    """按身份查找刊登所属范围；不存在返回 None。

    刊登身份全局唯一：读取时请求范围里查不到刊登，仍要能按身份解析出它属于哪个范围。
    """
    candidate = (listing_id or "").strip()
    if not candidate:
        return None
    with _connection(write=False) as connection:
        row = connection.execute(
            text("SELECT scope_id FROM listings WHERE listing_id = :listing_id"),
            {"listing_id": candidate},
        ).first()
    if row is None:
        return None
    return str(row[0])


def list_listings(
    scope_id: str,
    product_id: str,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> tuple[list[ListingRecord], str | None]:
    """按范围与商品分页列出刊登；结果按 created_at 与 listing_id 稳定排序。"""
    clauses = ["scope_id = :scope_id", "product_id = :product_id"]
    params: dict[str, Any] = {
        "scope_id": scope_id,
        "product_id": product_id,
        "row_limit": int(limit) + 1,
    }
    if cursor:
        cursor_created_at, cursor_listing_id = decode_cursor(cursor)
        clauses.append(
            "(created_at, listing_id) > (:cursor_created_at, :cursor_listing_id)"
        )
        params["cursor_created_at"] = cursor_created_at
        params["cursor_listing_id"] = cursor_listing_id

    statement = (
        f"SELECT {SELECT_COLUMNS} FROM listings WHERE "
        + " AND ".join(clauses)
        + " ORDER BY created_at, listing_id LIMIT :row_limit"
    )
    with _connection(write=False) as connection:
        rows = connection.execute(text(statement), params).all()

    records = [_row_to_record(row) for row in rows]
    has_more = len(records) > int(limit)
    page = records[: int(limit)]
    next_cursor = encode_cursor(page[-1]) if has_more and page else None
    return page, next_cursor


# --- 变体美元售价（任务 27） -------------------------------------------


def get_variant_prices(
    scope_id: str, listing_id: str
) -> tuple[VariantPriceRecord, ...]:
    """读取一份刊登已保存的全部变体售价记录；没有记录时返回空元组。"""
    candidate = (listing_id or "").strip()
    if not candidate:
        return ()
    with _connection(write=False) as connection:
        rows = connection.execute(
            text(
                f"SELECT {PRICE_SELECT_COLUMNS} FROM listing_variant_prices "
                "WHERE scope_id = :scope_id AND listing_id = :listing_id "
                "ORDER BY sku_id"
            ),
            {"scope_id": scope_id, "listing_id": candidate},
        ).all()
    return tuple(_row_to_price(row) for row in rows)


def write_variant_prices(
    scope_id: str,
    listing_id: str,
    *,
    expected_revision: int,
    states: dict[str, Any],
) -> VariantPriceWriteResult:
    """按期望修订写入所选变体的售价记录，并推进刊登修订号。

    - 只写入 ``states`` 中列出的 SKU：未选变体的记录与确认决定原样保留；
    - 期望修订与当前修订不一致时抛出 ListingRevisionConflictError，本次不写入任何记录；
    - 刊登修订号随每次写入加 1，使任何针对旧版本的写入都变成冲突。
    """
    candidate = (listing_id or "").strip()
    if not candidate or not states:
        raise ListingStoreError("listing storage unavailable")
    now = datetime.now(timezone.utc)
    with _connection(write=True) as connection:
        updated = connection.execute(
            text(
                "UPDATE listings SET revision = revision + 1, updated_at = :updated_at "
                "WHERE listing_id = :listing_id AND scope_id = :scope_id "
                "AND revision = :expected_revision "
                f"RETURNING {SELECT_COLUMNS}"
            ),
            {
                "listing_id": candidate,
                "scope_id": scope_id,
                "expected_revision": int(expected_revision),
                "updated_at": now,
            },
        ).first()
        if updated is None:
            current = connection.execute(
                text(
                    "SELECT revision FROM listings "
                    "WHERE listing_id = :listing_id AND scope_id = :scope_id"
                ),
                {"listing_id": candidate, "scope_id": scope_id},
            ).first()
            if current is None:
                raise ListingStoreError("listing storage unavailable")
            raise ListingRevisionConflictError(int(current[0]))

        for sku_id in sorted(states):
            state = states[sku_id]
            connection.execute(
                text(
                    "INSERT INTO listing_variant_prices "
                    "(price_id, scope_id, listing_id, sku_id, price, currency, "
                    "confirmed_by, confirmed_at, confirmed_revision, revision, "
                    "created_at, updated_at) "
                    "VALUES (:price_id, :scope_id, :listing_id, :sku_id, :price, "
                    ":currency, :confirmed_by, :confirmed_at, :confirmed_revision, "
                    ":revision, :created_at, :updated_at) "
                    "ON CONFLICT (listing_id, sku_id) DO UPDATE SET "
                    "price = EXCLUDED.price, currency = EXCLUDED.currency, "
                    "confirmed_by = EXCLUDED.confirmed_by, "
                    "confirmed_at = EXCLUDED.confirmed_at, "
                    "confirmed_revision = EXCLUDED.confirmed_revision, "
                    "revision = EXCLUDED.revision, updated_at = EXCLUDED.updated_at"
                ),
                {
                    "price_id": f"lvp-{uuid.uuid4().hex[:16]}",
                    "scope_id": scope_id,
                    "listing_id": candidate,
                    "sku_id": str(sku_id),
                    "price": getattr(state, "price", None),
                    "currency": str(getattr(state, "currency", PRICE_CURRENCY)),
                    "confirmed_by": getattr(state, "confirmed_by", None),
                    "confirmed_at": getattr(state, "confirmed_at", None),
                    "confirmed_revision": getattr(state, "confirmed_revision", None),
                    "revision": int(getattr(state, "revision", 1) or 1),
                    "created_at": now,
                    "updated_at": now,
                },
            )

        rows = connection.execute(
            text(
                f"SELECT {PRICE_SELECT_COLUMNS} FROM listing_variant_prices "
                "WHERE scope_id = :scope_id AND listing_id = :listing_id "
                "ORDER BY sku_id"
            ),
            {"scope_id": scope_id, "listing_id": candidate},
        ).all()

    listing = _row_to_record(updated)
    return VariantPriceWriteResult(
        listing=listing, prices=tuple(_row_to_price(row) for row in rows)
    )
