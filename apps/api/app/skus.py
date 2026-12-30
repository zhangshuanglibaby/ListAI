"""SKU 持久化（任务 06）。

- SKU 身份由服务端生成的 ``sku_id`` 决定；内部编码只在同一数据范围内唯一；
- 只登记有依据的实际规格：选项组合由请求给出，服务端不按选项笛卡尔积补建任何组合；
- 选项只允许 Color 与 Size 两个维度，值做首尾空白与大小写规范化，
  规范化后的组合在同一范围内同一商品的在册 SKU 中唯一；
- 外部编码可以缺失（``None``）：缺失状态被原样保留，不表示为零库存；
- 归档保留记录：归档后的 SKU 仍可按身份读取，同一组合可以重新登记为新的 sku_id；
- 读取与写入都限定在请求的数据范围内，跨范围一律查不到；
- 更新与归档按 ``expected_revision`` 条件写入：修订不一致时不写入任何修改。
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
from typing import Any, Iterator

from sqlalchemy import text

from .db import create_database_engine

LOGGER = logging.getLogger("listai.skus")

ACTIVE_STATUS = "ACTIVE"
ARCHIVED_STATUS = "ARCHIVED"
STATUS_ALL = "all"
VALID_STATUSES: tuple[str, ...] = (ACTIVE_STATUS, ARCHIVED_STATUS)

OPTION_COLOR = "Color"
OPTION_SIZE = "Size"
# 固定的回显顺序：Color 在前、Size 在后。
OPTION_NAMES: tuple[str, ...] = (OPTION_COLOR, OPTION_SIZE)
MAX_OPTIONS = 2

DEFAULT_LIMIT = 20
MAX_LIMIT = 100
MAX_INTERNAL_CODE_LENGTH = 100
MAX_BASIS_LENGTH = 500

SELECT_COLUMNS = (
    "sku_id, scope_id, product_id, internal_code, external_code, options_json, "
    "registration_basis, status, revision, created_at, updated_at"
)

# 与迁移 0009_skus 保持一致；使用 IF NOT EXISTS，迁移未执行时按需补建。
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS skus (
        sku_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        internal_code TEXT NOT NULL,
        external_code TEXT,
        options_key TEXT NOT NULL,
        options_json TEXT NOT NULL,
        registration_basis TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'ACTIVE'
            CHECK (status IN ('ACTIVE', 'ARCHIVED')),
        revision INTEGER NOT NULL DEFAULT 1,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, internal_code)
    )
    """,
    # 只有在册 SKU 占用选项组合；归档记录保留但不阻塞重新登记。
    # 组合唯一性限定在数据范围内：另一范围可以独立登记同一商品下的同一组合。
    # 先删除旧索引：已建库的表上可能残留按商品全局唯一的旧索引。
    "DROP INDEX IF EXISTS ux_skus_active_options",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_skus_active_options_scoped "
    "ON skus (scope_id, product_id, options_key) WHERE status = 'ACTIVE'",
    "CREATE INDEX IF NOT EXISTS ix_skus_product_created "
    "ON skus (product_id, created_at, sku_id)",
    "CREATE INDEX IF NOT EXISTS ix_skus_scope_created "
    "ON skus (scope_id, created_at, sku_id)",
)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False

_WHITESPACE_RUN = re.compile(r"\s+")


class SkuStoreError(RuntimeError):
    """SKU 存储不可用；调用方应返回通用错误，不泄漏细节。"""


class InvalidCursorError(ValueError):
    """分页游标无法解析；调用方应返回参数错误。"""


class InvalidOptionError(ValueError):
    """选项不合法：超过两个维度、名称不在白名单、值为空或维度重复。"""


class InternalCodeConflictError(RuntimeError):
    """同一范围内内部编码重复；此时没有写入任何记录。"""

    def __init__(self, internal_code: str) -> None:
        super().__init__("duplicate internal code")
        self.internal_code = internal_code


class OptionConflictError(RuntimeError):
    """同一商品下规范化后的选项组合重复；此时没有写入任何记录。"""

    def __init__(self, options_key: str) -> None:
        super().__init__("duplicate option combination")
        self.options_key = options_key


class RevisionConflictError(RuntimeError):
    """期望修订与当前修订不一致；此时没有写入任何修改。"""

    def __init__(self, current_revision: int, current: "SkuRecord") -> None:
        super().__init__("sku revision conflict")
        self.current_revision = current_revision
        self.current = current


class ArchivedImmutableError(RuntimeError):
    """已归档的 SKU 停止新处理；此时没有写入任何修改。"""

    def __init__(self, current: "SkuRecord") -> None:
        super().__init__("archived sku is immutable")
        self.current_revision = current.revision
        self.current = current


@dataclass(frozen=True)
class SkuRecord:
    """一个 SKU；身份是 sku_id，内部编码与选项都只是属性。"""

    sku_id: str
    scope_id: str
    product_id: str
    internal_code: str
    external_code: str | None
    options: tuple[dict[str, str], ...]
    registration_basis: str
    status: str
    revision: int
    created_at: datetime
    updated_at: datetime

    def to_payload(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "product_id": self.product_id,
            "scope_id": self.scope_id,
            "internal_code": self.internal_code,
            "external_code": self.external_code,
            "options": [dict(option) for option in self.options],
            "status": self.status,
            "registration_basis": self.registration_basis,
            "revision": self.revision,
            "created_at": _iso_utc(self.created_at),
            "updated_at": _iso_utc(self.updated_at),
        }


def _iso_utc(value: datetime) -> str:
    """统一输出 UTC ISO 8601 时间戳。"""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def normalize_option_value(raw: Any) -> str:
    """规范化选项值：去掉首尾空白并折叠内部空白。

    规范化不改变大小写本身；大小写差异在组合键上统一折叠，
    因此 ``Black`` 与 ``black`` 视为同一组合。
    """
    if not isinstance(raw, str):
        raise InvalidOptionError("option value must be a string")
    value = _WHITESPACE_RUN.sub(" ", raw).strip()
    if not value:
        raise InvalidOptionError("option value must not be empty")
    return value


def normalize_options(raw_options: Any) -> tuple[dict[str, str], ...]:
    """校验并规范化选项；按 Color 在前、Size 在后的固定顺序返回。

    允许 0 到 2 项；每个维度最多出现一次；名称只能是 Color 或 Size。
    """
    if raw_options is None:
        raw_options = []
    if not isinstance(raw_options, (list, tuple)):
        raise InvalidOptionError("options must be a list")
    if len(raw_options) > MAX_OPTIONS:
        raise InvalidOptionError("at most two option dimensions are allowed")

    normalized: dict[str, str] = {}
    for item in raw_options:
        if not isinstance(item, dict):
            raise InvalidOptionError("each option must be an object")
        name = item.get("name")
        if not isinstance(name, str) or name not in OPTION_NAMES:
            raise InvalidOptionError("option name must be Color or Size")
        if name in normalized:
            raise InvalidOptionError("option dimension must not repeat")
        normalized[name] = normalize_option_value(item.get("value"))

    return tuple(
        {"name": name, "value": normalized[name]}
        for name in OPTION_NAMES
        if name in normalized
    )


def options_key(options: tuple[dict[str, str], ...] | list[dict[str, str]]) -> str:
    """规范化组合键：与选项顺序无关，且不区分大小写。"""
    parts = [
        f"{option['name'].lower()}={str(option['value']).casefold()}"
        for option in options
    ]
    parts.sort()
    return "|".join(parts)


def generate_internal_code() -> str:
    """生成非空的内部编码；同一范围内重复时由调用方重试。"""
    return f"SKU-{uuid.uuid4().hex[:12].upper()}"


def _row_to_record(row: Any) -> SkuRecord:
    try:
        raw_options = json.loads(row[5])
    except (TypeError, ValueError) as exc:
        raise SkuStoreError("sku storage unavailable") from exc
    options = tuple(
        {"name": str(item["name"]), "value": str(item["value"])}
        for item in raw_options
    )
    return SkuRecord(
        sku_id=row[0],
        scope_id=row[1],
        product_id=row[2],
        internal_code=row[3],
        external_code=row[4],
        options=options,
        registration_basis=row[6],
        status=row[7],
        revision=int(row[8]),
        created_at=row[9],
        updated_at=row[10],
    )


def encode_cursor(record: SkuRecord) -> str:
    """把排序位置编码为不透明的游标。"""
    payload = json.dumps(
        {"created_at": _iso_utc(record.created_at), "sku_id": record.sku_id},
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
        sku_id = str(data["sku_id"])
    except (binascii.Error, ValueError, KeyError, TypeError) as exc:
        raise InvalidCursorError("invalid cursor") from exc
    if not sku_id:
        raise InvalidCursorError("invalid cursor")
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return created_at.astimezone(timezone.utc), sku_id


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
            raise SkuStoreError("sku storage unavailable") from exc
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
        SkuStoreError,
        InvalidCursorError,
        InvalidOptionError,
        InternalCodeConflictError,
        OptionConflictError,
        RevisionConflictError,
        ArchivedImmutableError,
    ):
        raise
    except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
        raise SkuStoreError("sku storage unavailable") from exc
    finally:
        engine.dispose()


def _clean_external_code(raw: Any) -> str | None:
    """外部编码：空值与空白都表示缺失，缺失状态原样保留。"""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise SkuStoreError("external code must be a string or null")
    value = raw.strip()
    return value or None


def create_sku(
    scope_id: str,
    product_id: str,
    options: Any,
    internal_code: str | None,
    external_code: Any,
    registration_basis: str,
) -> SkuRecord:
    """登记一条实际存在的规格；冲突时抛出对应错误且不写入任何记录。

    省略内部编码时由服务端生成非空编码；不按选项笛卡尔积补建任何组合。
    """
    normalized = normalize_options(options)
    key = options_key(normalized)
    code = (internal_code or "").strip() if isinstance(internal_code, str) else ""
    if internal_code is not None and not isinstance(internal_code, str):
        raise SkuStoreError("internal code must be a string")
    auto_code = not code
    external = _clean_external_code(external_code)
    basis = (registration_basis or "").strip()

    insert_statement = (
        "INSERT INTO skus (sku_id, scope_id, product_id, internal_code, "
        "external_code, options_key, options_json, registration_basis, status, "
        "revision, created_at, updated_at) "
        "VALUES (:sku_id, :scope_id, :product_id, :internal_code, :external_code, "
        ":options_key, :options_json, :registration_basis, :status, :revision, "
        ":created_at, :updated_at) "
        "ON CONFLICT DO NOTHING "
        f"RETURNING {SELECT_COLUMNS}"
    )

    attempts = 5 if auto_code else 1
    with _connection(write=True) as connection:
        for _ in range(attempts):
            sku_id = f"sku-{uuid.uuid4().hex[:16]}"
            now = datetime.now(timezone.utc)
            row = connection.execute(
                text(insert_statement),
                {
                    "sku_id": sku_id,
                    "scope_id": scope_id,
                    "product_id": product_id,
                    "internal_code": code or generate_internal_code(),
                    "external_code": external,
                    "options_key": key,
                    "options_json": json.dumps(
                        [dict(option) for option in normalized],
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    "registration_basis": basis,
                    "status": ACTIVE_STATUS,
                    "revision": 1,
                    "created_at": now,
                    "updated_at": now,
                },
            ).first()
            if row is not None:
                return _row_to_record(row)

            # 未写入：判断是编码冲突还是选项组合冲突，两者都不留下任何记录。
            duplicate_code = connection.execute(
                text(
                    "SELECT sku_id FROM skus "
                    "WHERE scope_id = :scope_id AND internal_code = :internal_code"
                ),
                {"scope_id": scope_id, "internal_code": code},
            ).first()
            if duplicate_code is not None:
                raise InternalCodeConflictError(code)

            duplicate_options = connection.execute(
                text(
                    "SELECT sku_id FROM skus "
                    "WHERE scope_id = :scope_id AND product_id = :product_id "
                    "AND options_key = :options_key AND status = :status"
                ),
                {
                    "scope_id": scope_id,
                    "product_id": product_id,
                    "options_key": key,
                    "status": ACTIVE_STATUS,
                },
            ).first()
            if duplicate_options is not None:
                raise OptionConflictError(key)

            if not auto_code:
                break
    raise SkuStoreError("sku storage unavailable")


def get_sku(scope_id: str, sku_id: str) -> SkuRecord | None:
    """按身份读取 SKU；不属于该范围时返回 None（已归档的仍可读取）。"""
    candidate = (sku_id or "").strip()
    if not candidate:
        return None
    with _connection(write=False) as connection:
        row = connection.execute(
            text(
                f"SELECT {SELECT_COLUMNS} FROM skus "
                "WHERE sku_id = :sku_id AND scope_id = :scope_id"
            ),
            {"sku_id": candidate, "scope_id": scope_id},
        ).first()
    if row is None:
        return None
    return _row_to_record(row)


def get_sku_any_scope(sku_id: str) -> SkuRecord | None:
    """按身份读取 SKU（不限定范围）。

    只用于判断关联目标是否错配（该规格属于另一个商品）；读取结果不会作为
    可访问数据返回，跨范围读取仍然一律 404。
    """
    candidate = (sku_id or "").strip()
    if not candidate:
        return None
    with _connection(write=False) as connection:
        row = connection.execute(
            text(f"SELECT {SELECT_COLUMNS} FROM skus WHERE sku_id = :sku_id"),
            {"sku_id": candidate},
        ).first()
    if row is None:
        return None
    return _row_to_record(row)


def list_skus(
    scope_id: str,
    product_id: str,
    status: str | None = None,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> tuple[list[SkuRecord], str | None]:
    """按范围、商品与状态分页列出 SKU；结果按 created_at 与 sku_id 稳定排序。"""
    clauses = ["scope_id = :scope_id", "product_id = :product_id"]
    params: dict[str, Any] = {
        "scope_id": scope_id,
        "product_id": product_id,
        "row_limit": int(limit) + 1,
    }

    status_value = (status or ACTIVE_STATUS).strip().upper()
    if status_value != STATUS_ALL.upper():
        clauses.append("status = :status")
        params["status"] = status_value

    if cursor:
        cursor_created_at, cursor_sku_id = decode_cursor(cursor)
        clauses.append("(created_at, sku_id) > (:cursor_created_at, :cursor_sku_id)")
        params["cursor_created_at"] = cursor_created_at
        params["cursor_sku_id"] = cursor_sku_id

    statement = (
        f"SELECT {SELECT_COLUMNS} FROM skus WHERE "
        + " AND ".join(clauses)
        + " ORDER BY created_at, sku_id LIMIT :row_limit"
    )
    with _connection(write=False) as connection:
        rows = connection.execute(text(statement), params).all()

    records = [_row_to_record(row) for row in rows]
    has_more = len(records) > int(limit)
    page = records[: int(limit)]
    next_cursor = encode_cursor(page[-1]) if has_more and page else None
    return page, next_cursor


def _resolve_unwritten(
    scope_id: str, sku_id: str
) -> tuple[SkuRecord | None, Exception | None]:
    """条件写入未命中时判断原因：不存在、已归档或修订不一致。"""
    current = get_sku(scope_id, sku_id)
    if current is None:
        return None, None
    if current.status == ARCHIVED_STATUS:
        return current, ArchivedImmutableError(current)
    return current, RevisionConflictError(current.revision, current)


def update_sku(
    scope_id: str,
    sku_id: str,
    expected_revision: int,
    changes: dict[str, Any],
) -> SkuRecord | None:
    """按期望修订条件更新；范围外或不存在返回 None。

    不修改 product_id 与 internal_code；修订不一致、已归档或选项组合与同商品
    另一条在册 SKU 重复时，不写入任何修改。
    """
    candidate = (sku_id or "").strip()
    if not candidate:
        return None

    assignments: list[str] = []
    params: dict[str, Any] = {
        "sku_id": candidate,
        "scope_id": scope_id,
        "expected_revision": int(expected_revision),
        "updated_at": datetime.now(timezone.utc),
    }

    if "options" in changes:
        normalized = normalize_options(changes["options"])
        key = options_key(normalized)
        params["options_key"] = key
        params["options_json"] = json.dumps(
            [dict(option) for option in normalized],
            ensure_ascii=False,
            sort_keys=True,
        )
        assignments.append("options_key = :options_key")
        assignments.append("options_json = :options_json")
    if "external_code" in changes:
        params["external_code"] = _clean_external_code(changes["external_code"])
        assignments.append("external_code = :external_code")
    if "registration_basis" in changes:
        params["registration_basis"] = str(changes["registration_basis"]).strip()
        assignments.append("registration_basis = :registration_basis")

    if not assignments:
        current = get_sku(scope_id, candidate)
        if current is None:
            return None
        if current.status == ARCHIVED_STATUS:
            raise ArchivedImmutableError(current)
        if current.revision != int(expected_revision):
            raise RevisionConflictError(current.revision, current)
        return current

    assignments.append("revision = revision + 1")
    assignments.append("updated_at = :updated_at")

    statement = (
        "UPDATE skus SET "
        + ", ".join(assignments)
        + " WHERE sku_id = :sku_id AND scope_id = :scope_id "
        "AND revision = :expected_revision AND status = :active_status "
        f"RETURNING {SELECT_COLUMNS}"
    )
    params["active_status"] = ACTIVE_STATUS

    with _connection(write=True) as connection:
        if "options" in changes:
            conflict = connection.execute(
                text(
                    "SELECT sku_id FROM skus "
                    "WHERE scope_id = :scope_id AND product_id = :product_id "
                    "AND options_key = :options_key "
                    "AND status = :active_status AND sku_id <> :sku_id"
                ),
                {
                    "scope_id": scope_id,
                    "product_id": _product_id_of(connection, candidate, scope_id),
                    "options_key": params["options_key"],
                    "active_status": ACTIVE_STATUS,
                    "sku_id": candidate,
                },
            ).first()
            if conflict is not None:
                raise OptionConflictError(params["options_key"])
        row = connection.execute(text(statement), params).first()

    if row is not None:
        return _row_to_record(row)

    current, error = _resolve_unwritten(scope_id, candidate)
    if current is None:
        return None
    assert error is not None
    raise error


def _product_id_of(connection: Any, sku_id: str, scope_id: str) -> str:
    row = connection.execute(
        text(
            "SELECT product_id FROM skus "
            "WHERE sku_id = :sku_id AND scope_id = :scope_id"
        ),
        {"sku_id": sku_id, "scope_id": scope_id},
    ).first()
    if row is None:
        raise SkuStoreError("sku storage unavailable")
    return str(row[0])


def archive_sku(
    scope_id: str, sku_id: str, expected_revision: int
) -> SkuRecord | None:
    """按期望修订归档；范围外或不存在返回 None。

    归档后状态为 ARCHIVED 且修订递增；记录保留，仍可按身份读取，
    同一选项组合可以重新登记为新的 sku_id。
    """
    candidate = (sku_id or "").strip()
    if not candidate:
        return None

    statement = (
        "UPDATE skus SET status = :archived_status, revision = revision + 1, "
        "updated_at = :updated_at "
        "WHERE sku_id = :sku_id AND scope_id = :scope_id "
        "AND revision = :expected_revision AND status = :active_status "
        f"RETURNING {SELECT_COLUMNS}"
    )
    params = {
        "sku_id": candidate,
        "scope_id": scope_id,
        "expected_revision": int(expected_revision),
        "archived_status": ARCHIVED_STATUS,
        "active_status": ACTIVE_STATUS,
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


def delete_sku(scope_id: str, sku_id: str) -> bool:
    """物理删除一条 SKU 记录；只用于导入确认的逐款回滚。

    只删除本次新建的规格，不归档、不改写历史；被引用的旧规格仍走归档流程。
    """
    candidate = (sku_id or "").strip()
    if not candidate:
        return False
    with _connection(write=True) as connection:
        row = connection.execute(
            text(
                "DELETE FROM skus WHERE sku_id = :sku_id AND scope_id = :scope_id "
                "RETURNING sku_id"
            ),
            {"sku_id": candidate, "scope_id": scope_id},
        ).first()
    return row is not None
