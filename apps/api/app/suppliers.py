"""供应商持久化（任务 04）。

- 供应商身份由服务端生成的 ``supplier_id`` 决定，改名不改变身份；
- 名称不唯一：同名供应商可以并存，描述不作为合并依据；
- 写入与读取都限定在请求的数据范围内，跨范围一律查不到；
- 更新按 ``expected_revision`` 条件写入：修订不一致时不写入任何修改。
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

LOGGER = logging.getLogger("listai.suppliers")

ACTIVE_STATUS = "active"
DISABLED_STATUS = "disabled"
STATUS_ALL = "all"
VALID_STATUSES: tuple[str, ...] = (ACTIVE_STATUS, DISABLED_STATUS)

DEFAULT_LIMIT = 20
MAX_LIMIT = 100
MAX_NAME_LENGTH = 200
MAX_DESCRIPTION_LENGTH = 2000

SELECT_COLUMNS = (
    "supplier_id, scope_id, name, description, status, revision, created_at, updated_at"
)

# 与迁移 0004_suppliers 保持一致；使用 IF NOT EXISTS，迁移未执行时按需补建。
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS suppliers (
        supplier_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        name TEXT NOT NULL,
        description TEXT,
        status TEXT NOT NULL DEFAULT 'active'
            CHECK (status IN ('active', 'disabled')),
        revision INTEGER NOT NULL DEFAULT 1,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_suppliers_scope_created "
    "ON suppliers (scope_id, created_at, supplier_id)",
)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False


class SupplierStoreError(RuntimeError):
    """供应商存储不可用；调用方应返回通用错误，不泄漏细节。"""


class InvalidCursorError(ValueError):
    """分页游标无法解析；调用方应返回参数错误。"""


class RevisionConflictError(RuntimeError):
    """期望修订与当前修订不一致；此时没有写入任何修改。"""

    def __init__(self, current_revision: int, current: "SupplierRecord") -> None:
        super().__init__("supplier revision conflict")
        self.current_revision = current_revision
        self.current = current


@dataclass(frozen=True)
class SupplierRecord:
    """一个供应商；身份是 supplier_id，名称与描述都只是属性。"""

    supplier_id: str
    scope_id: str
    name: str
    description: str | None
    status: str
    revision: int
    created_at: datetime
    updated_at: datetime

    def to_payload(self) -> dict[str, Any]:
        return {
            "supplier_id": self.supplier_id,
            "scope_id": self.scope_id,
            "name": self.name,
            "description": self.description,
            "status": self.status,
            "revision": self.revision,
            "created_at": _iso_utc(self.created_at),
            "updated_at": _iso_utc(self.updated_at),
        }


def _iso_utc(value: datetime) -> str:
    """统一输出 UTC ISO 8601 时间戳。"""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _row_to_record(row: Any) -> SupplierRecord:
    return SupplierRecord(
        supplier_id=row[0],
        scope_id=row[1],
        name=row[2],
        description=row[3],
        status=row[4],
        revision=int(row[5]),
        created_at=row[6],
        updated_at=row[7],
    )


def encode_cursor(record: SupplierRecord) -> str:
    """把排序位置编码为不透明的游标。"""
    payload = json.dumps(
        {
            "created_at": _iso_utc(record.created_at),
            "supplier_id": record.supplier_id,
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
        supplier_id = str(data["supplier_id"])
    except (binascii.Error, ValueError, KeyError, TypeError) as exc:
        raise InvalidCursorError("invalid cursor") from exc
    if not supplier_id:
        raise InvalidCursorError("invalid cursor")
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return created_at.astimezone(timezone.utc), supplier_id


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
            raise SupplierStoreError("supplier storage unavailable") from exc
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
    except SupplierStoreError:
        raise
    except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
        raise SupplierStoreError("supplier storage unavailable") from exc
    finally:
        engine.dispose()


def create_supplier(
    scope_id: str, name: str, description: str | None = None
) -> SupplierRecord:
    """创建供应商；身份由服务端生成，名称不要求唯一。"""
    supplier_id = f"sup-{uuid.uuid4().hex}"
    now = datetime.now(timezone.utc)
    with _connection(write=True) as connection:
        connection.execute(
            text(
                "INSERT INTO suppliers "
                "(supplier_id, scope_id, name, description, status, revision, "
                "created_at, updated_at) "
                "VALUES (:supplier_id, :scope_id, :name, :description, :status, "
                ":revision, :created_at, :updated_at)"
            ),
            {
                "supplier_id": supplier_id,
                "scope_id": scope_id,
                "name": name,
                "description": description,
                "status": ACTIVE_STATUS,
                "revision": 1,
                "created_at": now,
                "updated_at": now,
            },
        )
    return SupplierRecord(
        supplier_id=supplier_id,
        scope_id=scope_id,
        name=name,
        description=description,
        status=ACTIVE_STATUS,
        revision=1,
        created_at=now,
        updated_at=now,
    )


def get_supplier(scope_id: str, supplier_id: str) -> SupplierRecord | None:
    """按身份读取供应商；不属于该范围时返回 None（已停用的仍可读取）。"""
    candidate = (supplier_id or "").strip()
    if not candidate:
        return None
    with _connection(write=False) as connection:
        row = connection.execute(
            text(
                f"SELECT {SELECT_COLUMNS} FROM suppliers "
                "WHERE supplier_id = :supplier_id AND scope_id = :scope_id"
            ),
            {"supplier_id": candidate, "scope_id": scope_id},
        ).first()
    if row is None:
        return None
    return _row_to_record(row)


def list_suppliers(
    scope_id: str,
    status: str = ACTIVE_STATUS,
    query: str | None = None,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> tuple[list[SupplierRecord], str | None]:
    """按范围、状态与名称关键字分页列出供应商；按 created_at 与 supplier_id 稳定排序。"""
    clauses = ["scope_id = :scope_id"]
    params: dict[str, Any] = {"scope_id": scope_id, "row_limit": int(limit) + 1}

    if status != STATUS_ALL:
        clauses.append("status = :status")
        params["status"] = status

    keyword = (query or "").strip()
    if keyword:
        # 名称包含匹配（不区分大小写）；不依赖 LIKE，避免关键字里的通配符。
        clauses.append("strpos(lower(name), lower(:keyword)) > 0")
        params["keyword"] = keyword

    if cursor:
        cursor_created_at, cursor_supplier_id = decode_cursor(cursor)
        clauses.append(
            "(created_at, supplier_id) > (:cursor_created_at, :cursor_supplier_id)"
        )
        params["cursor_created_at"] = cursor_created_at
        params["cursor_supplier_id"] = cursor_supplier_id

    statement = (
        f"SELECT {SELECT_COLUMNS} FROM suppliers WHERE "
        + " AND ".join(clauses)
        + " ORDER BY created_at, supplier_id LIMIT :row_limit"
    )
    with _connection(write=False) as connection:
        rows = connection.execute(text(statement), params).all()

    records = [_row_to_record(row) for row in rows]
    has_more = len(records) > int(limit)
    page = records[: int(limit)]
    next_cursor = encode_cursor(page[-1]) if has_more and page else None
    return page, next_cursor


def update_supplier(
    scope_id: str,
    supplier_id: str,
    expected_revision: int,
    changes: dict[str, Any],
) -> SupplierRecord | None:
    """按期望修订条件更新；范围外或不存在返回 None，修订不一致抛出冲突。

    修订不一致时不执行任何写入，冲突对象携带当前修订与当前对象，
    调用方据此展示差异而不是覆盖别人的修改。
    """
    candidate = (supplier_id or "").strip()
    if not candidate:
        return None

    if not changes:
        current = get_supplier(scope_id, candidate)
        if current is None:
            return None
        if current.revision != int(expected_revision):
            raise RevisionConflictError(current.revision, current)
        return current

    assignments: list[str] = []
    params: dict[str, Any] = {
        "supplier_id": candidate,
        "scope_id": scope_id,
        "expected_revision": int(expected_revision),
        "updated_at": datetime.now(timezone.utc),
    }
    for column in ("name", "description", "status"):
        if column in changes:
            assignments.append(f"{column} = :{column}")
            params[column] = changes[column]
    assignments.append("revision = revision + 1")
    assignments.append("updated_at = :updated_at")

    statement = (
        "UPDATE suppliers SET "
        + ", ".join(assignments)
        + " WHERE supplier_id = :supplier_id AND scope_id = :scope_id "
        "AND revision = :expected_revision "
        f"RETURNING {SELECT_COLUMNS}"
    )
    with _connection(write=True) as connection:
        row = connection.execute(text(statement), params).first()

    if row is not None:
        return _row_to_record(row)

    current = get_supplier(scope_id, candidate)
    if current is None:
        return None
    raise RevisionConflictError(current.revision, current)
