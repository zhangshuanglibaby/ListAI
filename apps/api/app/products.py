"""标准商品持久化（任务 05）。

- 商品身份由服务端生成的 ``product_id`` 决定；内部编码只在同一数据范围内唯一；
- 名称不要求唯一：同名商品可以并存，名称不能作为合并依据；
- 新建商品的档案状态固定为 ``DRAFT``：尚未核实的商品不会显示为就绪；
- 读取与写入都限定在请求的数据范围内，跨范围一律查不到（404）；
- 更新与归档按 ``expected_revision`` 条件写入：修订不一致时不写入任何修改；
- 归档后停止新处理（编辑与再次归档被拒），历史仍可读取。
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterator

from sqlalchemy import text

from .db import create_database_engine

LOGGER = logging.getLogger("listai.products")

DRAFT_STATUS = "DRAFT"
INCOMPLETE_STATUS = "INCOMPLETE"
NEEDS_REVIEW_STATUS = "NEEDS_REVIEW"
READY_STATUS = "READY"
ARCHIVED_STATUS = "ARCHIVED"
STATUS_ALL = "all"
VALID_STATUSES: tuple[str, ...] = (
    DRAFT_STATUS,
    INCOMPLETE_STATUS,
    NEEDS_REVIEW_STATUS,
    READY_STATUS,
    ARCHIVED_STATUS,
)

DEFAULT_LIMIT = 20
MAX_LIMIT = 100
MAX_NAME_LENGTH = 200
MAX_INTERNAL_CODE_LENGTH = 100

SELECT_COLUMNS = (
    "product_id, scope_id, internal_code, name, archive_status, revision, "
    "created_at, updated_at"
)

# 与迁移 0005_products 保持一致；使用 IF NOT EXISTS，迁移未执行时按需补建。
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS products (
        product_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        internal_code TEXT NOT NULL,
        name TEXT NOT NULL,
        archive_status TEXT NOT NULL DEFAULT 'DRAFT'
            CHECK (archive_status IN (
                'DRAFT', 'INCOMPLETE', 'NEEDS_REVIEW', 'READY', 'ARCHIVED'
            )),
        revision INTEGER NOT NULL DEFAULT 1,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, internal_code)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_products_scope_created "
    "ON products (scope_id, created_at, product_id)",
)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False


class ProductStoreError(RuntimeError):
    """商品存储不可用；调用方应返回通用错误，不泄漏细节。"""


class InvalidCursorError(ValueError):
    """分页游标无法解析；调用方应返回参数错误。"""


class DuplicateInternalCodeError(RuntimeError):
    """同一范围内内部编码重复；此时没有写入任何记录。"""

    def __init__(self, internal_code: str) -> None:
        super().__init__("duplicate internal code")
        self.internal_code = internal_code


class RevisionConflictError(RuntimeError):
    """期望修订与当前修订不一致；此时没有写入任何修改。"""

    def __init__(self, current_revision: int, current: "ProductRecord") -> None:
        super().__init__("product revision conflict")
        self.current_revision = current_revision
        self.current = current


class ArchivedImmutableError(RuntimeError):
    """已归档的商品停止新处理；此时没有写入任何修改。"""

    def __init__(self, current: "ProductRecord") -> None:
        super().__init__("archived product is immutable")
        self.current_revision = current.revision
        self.current = current


@dataclass(frozen=True)
class ProductRecord:
    """一个标准商品；身份是 product_id，名称与内部编码都只是属性。"""

    product_id: str
    scope_id: str
    internal_code: str
    name: str
    archive_status: str
    revision: int
    created_at: datetime
    updated_at: datetime

    def to_payload(self) -> dict[str, Any]:
        return {
            "product_id": self.product_id,
            "scope_id": self.scope_id,
            "internal_code": self.internal_code,
            "name": self.name,
            "archive_status": self.archive_status,
            "revision": self.revision,
            "created_at": _iso_utc(self.created_at),
            "updated_at": _iso_utc(self.updated_at),
        }


def _iso_utc(value: datetime) -> str:
    """统一输出 UTC ISO 8601 时间戳。"""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _row_to_record(row: Any) -> ProductRecord:
    return ProductRecord(
        product_id=row[0],
        scope_id=row[1],
        internal_code=row[2],
        name=row[3],
        archive_status=row[4],
        revision=int(row[5]),
        created_at=row[6],
        updated_at=row[7],
    )


def encode_cursor(record: ProductRecord) -> str:
    """把排序位置编码为不透明的游标。"""
    payload = json.dumps(
        {
            "created_at": _iso_utc(record.created_at),
            "product_id": record.product_id,
        },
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
        product_id = str(data["product_id"])
    except (binascii.Error, ValueError, KeyError, TypeError) as exc:
        raise InvalidCursorError("invalid cursor") from exc
    if not product_id:
        raise InvalidCursorError("invalid cursor")
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return created_at.astimezone(timezone.utc), product_id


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
            raise ProductStoreError("product storage unavailable") from exc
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
    except (ProductStoreError, DuplicateInternalCodeError):
        raise
    except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
        raise ProductStoreError("product storage unavailable") from exc
    finally:
        engine.dispose()


def create_product(scope_id: str, name: str, internal_code: str) -> ProductRecord:
    """创建商品草稿；同一范围内内部编码重复时抛出冲突且不写入任何记录。

    新建商品的档案状态固定为 DRAFT：尚未核实的商品不得显示为就绪。
    """
    product_id = f"prd-{uuid.uuid4().hex[:16]}"
    now = datetime.now(timezone.utc)
    statement = (
        "INSERT INTO products "
        "(product_id, scope_id, internal_code, name, archive_status, revision, "
        "created_at, updated_at) "
        "VALUES (:product_id, :scope_id, :internal_code, :name, :archive_status, "
        ":revision, :created_at, :updated_at) "
        "ON CONFLICT (scope_id, internal_code) DO NOTHING "
        f"RETURNING {SELECT_COLUMNS}"
    )
    with _connection(write=True) as connection:
        row = connection.execute(
            text(statement),
            {
                "product_id": product_id,
                "scope_id": scope_id,
                "internal_code": internal_code,
                "name": name,
                "archive_status": DRAFT_STATUS,
                "revision": 1,
                "created_at": now,
                "updated_at": now,
            },
        ).first()
    if row is None:
        raise DuplicateInternalCodeError(internal_code)
    return _row_to_record(row)


def get_product(scope_id: str, product_id: str) -> ProductRecord | None:
    """按身份读取商品；不属于该范围时返回 None（已归档的仍可读取）。"""
    candidate = (product_id or "").strip()
    if not candidate:
        return None
    with _connection(write=False) as connection:
        row = connection.execute(
            text(
                f"SELECT {SELECT_COLUMNS} FROM products "
                "WHERE product_id = :product_id AND scope_id = :scope_id"
            ),
            {"product_id": candidate, "scope_id": scope_id},
        ).first()
    if row is None:
        return None
    return _row_to_record(row)


def get_product_scope(product_id: str) -> str | None:
    """按身份查找商品所属范围；不存在返回 None。

    商品身份全局唯一。商品下的 SKU 登记需要按身份解析商品：请求范围里查不到
    商品时，仍要能判断该商品属于哪个范围；SKU 自身的读取与写入仍按请求范围过滤。
    """
    candidate = (product_id or "").strip()
    if not candidate:
        return None
    with _connection(write=False) as connection:
        row = connection.execute(
            text("SELECT scope_id FROM products WHERE product_id = :product_id"),
            {"product_id": candidate},
        ).first()
    if row is None:
        return None
    return str(row[0])


def list_products(
    scope_id: str,
    archive_status: str | None = None,
    internal_code: str | None = None,
    query: str | None = None,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> tuple[list[ProductRecord], str | None]:
    """按范围、档案状态、内部编码与名称关键字分页列出商品。

    ``archive_status`` 省略时返回除已归档以外的全部；``all`` 返回全部。
    结果按 created_at 与 product_id 稳定排序，翻页不重复也不遗漏。
    """
    clauses = ["scope_id = :scope_id"]
    params: dict[str, Any] = {"scope_id": scope_id, "row_limit": int(limit) + 1}

    status_value = (archive_status or "").strip().upper()
    if not status_value:
        clauses.append("archive_status <> :archived_status")
        params["archived_status"] = ARCHIVED_STATUS
    elif status_value != STATUS_ALL.upper():
        clauses.append("archive_status = :archive_status")
        params["archive_status"] = status_value

    code_value = (internal_code or "").strip()
    if code_value:
        clauses.append("internal_code = :internal_code")
        params["internal_code"] = code_value

    keyword = (query or "").strip()
    if keyword:
        # 名称包含匹配（不区分大小写）；不依赖 LIKE，避免关键字里的通配符。
        clauses.append("strpos(lower(name), lower(:keyword)) > 0")
        params["keyword"] = keyword

    if cursor:
        cursor_created_at, cursor_product_id = decode_cursor(cursor)
        clauses.append(
            "(created_at, product_id) > (:cursor_created_at, :cursor_product_id)"
        )
        params["cursor_created_at"] = cursor_created_at
        params["cursor_product_id"] = cursor_product_id

    statement = (
        f"SELECT {SELECT_COLUMNS} FROM products WHERE "
        + " AND ".join(clauses)
        + " ORDER BY created_at, product_id LIMIT :row_limit"
    )
    with _connection(write=False) as connection:
        rows = connection.execute(text(statement), params).all()

    records = [_row_to_record(row) for row in rows]
    has_more = len(records) > int(limit)
    page = records[: int(limit)]
    next_cursor = encode_cursor(page[-1]) if has_more and page else None
    return page, next_cursor


def _resolve_unwritten(
    scope_id: str, product_id: str
) -> tuple[ProductRecord | None, Exception | None]:
    """条件写入未命中时判断原因：不存在、已归档或修订不一致。"""
    current = get_product(scope_id, product_id)
    if current is None:
        return None, None
    if current.archive_status == ARCHIVED_STATUS:
        return current, ArchivedImmutableError(current)
    return current, RevisionConflictError(current.revision, current)


def update_product(
    scope_id: str,
    product_id: str,
    expected_revision: int,
    changes: dict[str, Any],
) -> ProductRecord | None:
    """按期望修订条件更新；范围外或不存在返回 None。

    修订不一致或商品已归档时不执行任何写入，冲突对象携带当前修订与当前对象，
    调用方据此展示差异而不是覆盖别人的修改。
    """
    candidate = (product_id or "").strip()
    if not candidate:
        return None

    if not changes:
        current = get_product(scope_id, candidate)
        if current is None:
            return None
        if current.archive_status == ARCHIVED_STATUS:
            raise ArchivedImmutableError(current)
        if current.revision != int(expected_revision):
            raise RevisionConflictError(current.revision, current)
        return current

    assignments: list[str] = []
    params: dict[str, Any] = {
        "product_id": candidate,
        "scope_id": scope_id,
        "expected_revision": int(expected_revision),
        "updated_at": datetime.now(timezone.utc),
    }
    for column in ("name",):
        if column in changes:
            assignments.append(f"{column} = :{column}")
            params[column] = changes[column]
    assignments.append("revision = revision + 1")
    assignments.append("updated_at = :updated_at")

    statement = (
        "UPDATE products SET "
        + ", ".join(assignments)
        + " WHERE product_id = :product_id AND scope_id = :scope_id "
        "AND revision = :expected_revision "
        "AND archive_status <> :archived_status "
        f"RETURNING {SELECT_COLUMNS}"
    )
    params["archived_status"] = ARCHIVED_STATUS
    with _connection(write=True) as connection:
        row = connection.execute(text(statement), params).first()

    if row is not None:
        return _row_to_record(row)

    current, error = _resolve_unwritten(scope_id, candidate)
    if current is None:
        return None
    assert error is not None
    raise error


def archive_product(
    scope_id: str, product_id: str, expected_revision: int
) -> ProductRecord | None:
    """按期望修订归档；范围外或不存在返回 None。

    归档后档案状态为 ARCHIVED 且修订递增；修订不一致或已归档时不写入任何修改。
    """
    candidate = (product_id or "").strip()
    if not candidate:
        return None

    statement = (
        "UPDATE products SET archive_status = :archived_status, "
        "revision = revision + 1, updated_at = :updated_at "
        "WHERE product_id = :product_id AND scope_id = :scope_id "
        "AND revision = :expected_revision "
        "AND archive_status <> :archived_status "
        f"RETURNING {SELECT_COLUMNS}"
    )
    params: dict[str, Any] = {
        "product_id": candidate,
        "scope_id": scope_id,
        "expected_revision": int(expected_revision),
        "archived_status": ARCHIVED_STATUS,
        "updated_at": datetime.now(timezone.utc),
    }
    with _connection(write=True) as connection:
        row = connection.execute(text(statement), params).first()

    if row is not None:
        return _row_to_record(row)

    current, error = _resolve_unwritten(scope_id, candidate)
    if current is None:
        return None
    assert error is not None
    raise error


def delete_product(scope_id: str, product_id: str) -> bool:
    """物理删除一条商品记录；只用于导入确认的逐款回滚。

    导入确认按款原子保存：某款中途写入失败时，补偿删除该款本次新建的商品，
    不留半套记录。历史修订、归档记录都不走这里。
    """
    candidate = (product_id or "").strip()
    if not candidate:
        return False
    with _connection(write=True) as connection:
        row = connection.execute(
            text(
                "DELETE FROM products WHERE product_id = :product_id "
                "AND scope_id = :scope_id RETURNING product_id"
            ),
            {"product_id": candidate, "scope_id": scope_id},
        ).first()
    return row is not None
