"""导入预览与供应商映射模板的持久化（任务 11）。

- 预览只记录工作簿的表头结构与指纹，不创建或修改任何正式商品；
- 模板按供应商与表头指纹保存，版本从 1 开始递增，旧版本保留可查；
- 写入与读取都限定在请求的数据范围内，跨范围一律查不到；
- 表结构与迁移 ``0010_import_mapping`` 一致，缺失时按需补建。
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

LOGGER = logging.getLogger("listai.imports")

DEFAULT_LIMIT = 20
MAX_LIMIT = 100
CONFIRMED_STATUS = "confirmed"

SELECT_TEMPLATE_COLUMNS = (
    "template_id, scope_id, supplier_id, header_fingerprint, version, status, "
    "mapping_json, columns_json, resolved_json, created_at"
)
SELECT_PREVIEW_COLUMNS = (
    "preview_id, scope_id, supplier_id, asset_id, mode, header_fingerprint, "
    "revision, columns_json, created_at, asset_ids_json, context_digest"
)

SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS import_previews (
        preview_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        supplier_id TEXT NOT NULL,
        asset_id TEXT NOT NULL,
        mode TEXT NOT NULL,
        header_fingerprint TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1,
        columns_json TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mapping_templates (
        template_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        supplier_id TEXT NOT NULL,
        header_fingerprint TEXT NOT NULL,
        version INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'confirmed',
        mapping_json TEXT NOT NULL,
        columns_json TEXT NOT NULL,
        resolved_json TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, supplier_id, header_fingerprint, version)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_mapping_templates_lookup "
    "ON mapping_templates (scope_id, supplier_id, header_fingerprint, version)",
    # 预检记录扩展（任务 12）：本次纳入的全部资料与上下文摘要。
    # 使用 ADD COLUMN IF NOT EXISTS，迁移未执行时按需补齐。
    "ALTER TABLE import_previews ADD COLUMN IF NOT EXISTS asset_ids_json "
    "TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE import_previews ADD COLUMN IF NOT EXISTS context_digest "
    "TEXT NOT NULL DEFAULT ''",
)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False


class ImportStoreError(RuntimeError):
    """导入预览或模板存储不可用；调用方应返回通用错误。"""


class InvalidCursorError(ValueError):
    """分页游标无法解析。"""


@dataclass(frozen=True)
class PreviewRecord:
    """一次预览：只保存表头结构与指纹，不保存任何商品。

    ``asset_id`` 是本次纳入的报价表；``asset_ids`` 是本次纳入的全部资料
    （报价表、图片与说明），旧记录只有 ``asset_id`` 时按单份资料处理。
    """

    preview_id: str
    scope_id: str
    supplier_id: str
    asset_id: str
    mode: str
    header_fingerprint: str
    revision: int
    columns: tuple[dict[str, Any], ...]
    created_at: datetime
    asset_ids: tuple[str, ...] = ()
    context_digest: str = ""

    @property
    def all_asset_ids(self) -> tuple[str, ...]:
        """本次预检纳入的全部资料；旧记录退回单份报价表。"""
        return tuple(self.asset_ids) or ((self.asset_id,) if self.asset_id else ())


@dataclass(frozen=True)
class TemplateRecord:
    """一个已确认的映射模板版本。"""

    template_id: str
    scope_id: str
    supplier_id: str
    header_fingerprint: str
    version: int
    status: str
    mapping: dict[str, Any]
    columns: tuple[dict[str, Any], ...]
    resolved: tuple[dict[str, Any], ...]
    created_at: datetime

    def to_payload(self) -> dict[str, Any]:
        return {
            "template_id": self.template_id,
            "supplier_id": self.supplier_id,
            "header_fingerprint": self.header_fingerprint,
            "version": int(self.version),
            "status": self.status,
            "mapping": dict(self.mapping),
            "created_at": _iso_utc(self.created_at),
        }


def _iso_utc(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def encode_cursor(created_at: datetime, template_id: str) -> str:
    payload = json.dumps(
        {"created_at": _iso_utc(created_at), "template_id": template_id},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")


def decode_cursor(raw: str) -> tuple[datetime, str]:
    candidate = (raw or "").strip()
    if not candidate:
        raise InvalidCursorError("empty cursor")
    padding = "=" * (-len(candidate) % 4)
    try:
        decoded = base64.urlsafe_b64decode(candidate + padding).decode("utf-8")
        data = json.loads(decoded)
        created_at = datetime.fromisoformat(str(data["created_at"]))
        template_id = str(data["template_id"])
    except (binascii.Error, ValueError, KeyError, TypeError) as exc:
        raise InvalidCursorError("invalid cursor") from exc
    if not template_id:
        raise InvalidCursorError("invalid cursor")
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return created_at.astimezone(timezone.utc), template_id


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
            raise ImportStoreError("import storage unavailable") from exc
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
    except ImportStoreError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ImportStoreError("import storage unavailable") from exc
    finally:
        engine.dispose()


def _template_from_row(row: Any) -> TemplateRecord:
    return TemplateRecord(
        template_id=row[0],
        scope_id=row[1],
        supplier_id=row[2],
        header_fingerprint=row[3],
        version=int(row[4]),
        status=row[5],
        mapping=json.loads(row[6]),
        columns=tuple(json.loads(row[7])),
        resolved=tuple(json.loads(row[8])),
        created_at=row[9],
    )


def _preview_from_row(row: Any) -> PreviewRecord:
    asset_ids: tuple[str, ...] = ()
    context_digest = ""
    if len(row) > 9:
        try:
            parsed = json.loads(row[9] or "[]")
        except (TypeError, ValueError):
            parsed = []
        if isinstance(parsed, list):
            asset_ids = tuple(str(item) for item in parsed if isinstance(item, str))
        context_digest = str(row[10] or "")
    return PreviewRecord(
        preview_id=row[0],
        scope_id=row[1],
        supplier_id=row[2],
        asset_id=row[3],
        mode=row[4],
        header_fingerprint=row[5],
        revision=int(row[6]),
        columns=tuple(json.loads(row[7])),
        created_at=row[8],
        asset_ids=asset_ids,
        context_digest=context_digest,
    )


class DatabaseImportBackend:
    """PostgreSQL 实现；契约测试用内存替身替换。"""

    def next_preview_revision(self, scope_id: str, supplier_id: str, asset_id: str) -> int:
        with _connection(write=False) as connection:
            total = connection.execute(
                text(
                    "SELECT count(*) FROM import_previews "
                    "WHERE scope_id = :scope_id AND supplier_id = :supplier_id "
                    "AND asset_id = :asset_id"
                ),
                {"scope_id": scope_id, "supplier_id": supplier_id, "asset_id": asset_id},
            ).scalar()
        return int(total or 0) + 1

    def insert_preview(self, record: PreviewRecord) -> PreviewRecord:
        with _connection(write=True) as connection:
            connection.execute(
                text(
                    "INSERT INTO import_previews (preview_id, scope_id, supplier_id, "
                    "asset_id, mode, header_fingerprint, revision, columns_json, "
                    "created_at, asset_ids_json, context_digest) "
                    "VALUES (:preview_id, :scope_id, :supplier_id, :asset_id, :mode, "
                    ":header_fingerprint, :revision, :columns_json, :created_at, "
                    ":asset_ids_json, :context_digest)"
                ),
                {
                    "preview_id": record.preview_id,
                    "scope_id": record.scope_id,
                    "supplier_id": record.supplier_id,
                    "asset_id": record.asset_id,
                    "mode": record.mode,
                    "header_fingerprint": record.header_fingerprint,
                    "revision": int(record.revision),
                    "columns_json": json.dumps(list(record.columns), ensure_ascii=False),
                    "created_at": record.created_at,
                    "asset_ids_json": json.dumps(
                        list(record.asset_ids), ensure_ascii=False
                    ),
                    "context_digest": record.context_digest,
                },
            )
        return record

    def get_preview(self, scope_id: str, preview_id: str) -> PreviewRecord | None:
        candidate = (preview_id or "").strip()
        if not candidate:
            return None
        with _connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {SELECT_PREVIEW_COLUMNS} FROM import_previews "
                    "WHERE preview_id = :preview_id AND scope_id = :scope_id"
                ),
                {"preview_id": candidate, "scope_id": scope_id},
            ).first()
        return None if row is None else _preview_from_row(row)

    def latest_template(
        self, scope_id: str, supplier_id: str, header_fingerprint: str
    ) -> TemplateRecord | None:
        with _connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {SELECT_TEMPLATE_COLUMNS} FROM mapping_templates "
                    "WHERE scope_id = :scope_id AND supplier_id = :supplier_id "
                    "AND header_fingerprint = :fingerprint AND status = :status "
                    "ORDER BY version DESC LIMIT 1"
                ),
                {
                    "scope_id": scope_id,
                    "supplier_id": supplier_id,
                    "fingerprint": header_fingerprint,
                    "status": CONFIRMED_STATUS,
                },
            ).first()
        return None if row is None else _template_from_row(row)

    def latest_template_for_supplier(
        self, scope_id: str, supplier_id: str
    ) -> TemplateRecord | None:
        with _connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {SELECT_TEMPLATE_COLUMNS} FROM mapping_templates "
                    "WHERE scope_id = :scope_id AND supplier_id = :supplier_id "
                    "AND status = :status ORDER BY created_at DESC, template_id DESC LIMIT 1"
                ),
                {
                    "scope_id": scope_id,
                    "supplier_id": supplier_id,
                    "status": CONFIRMED_STATUS,
                },
            ).first()
        return None if row is None else _template_from_row(row)

    def templates_for_fingerprint(
        self, scope_id: str, supplier_id: str, header_fingerprint: str
    ) -> list[TemplateRecord]:
        with _connection(write=False) as connection:
            rows = connection.execute(
                text(
                    f"SELECT {SELECT_TEMPLATE_COLUMNS} FROM mapping_templates "
                    "WHERE scope_id = :scope_id AND supplier_id = :supplier_id "
                    "AND header_fingerprint = :fingerprint "
                    "ORDER BY version ASC"
                ),
                {
                    "scope_id": scope_id,
                    "supplier_id": supplier_id,
                    "fingerprint": header_fingerprint,
                },
            ).all()
        return [_template_from_row(row) for row in rows]

    def next_template_version(
        self, scope_id: str, supplier_id: str, header_fingerprint: str
    ) -> int:
        with _connection(write=False) as connection:
            total = connection.execute(
                text(
                    "SELECT count(*) FROM mapping_templates "
                    "WHERE scope_id = :scope_id AND supplier_id = :supplier_id "
                    "AND header_fingerprint = :fingerprint"
                ),
                {
                    "scope_id": scope_id,
                    "supplier_id": supplier_id,
                    "fingerprint": header_fingerprint,
                },
            ).scalar()
        return int(total or 0) + 1

    def insert_template(self, record: TemplateRecord) -> TemplateRecord:
        with _connection(write=True) as connection:
            connection.execute(
                text(
                    "INSERT INTO mapping_templates (template_id, scope_id, supplier_id, "
                    "header_fingerprint, version, status, mapping_json, columns_json, "
                    "resolved_json, created_at) VALUES (:template_id, :scope_id, "
                    ":supplier_id, :header_fingerprint, :version, :status, :mapping_json, "
                    ":columns_json, :resolved_json, :created_at)"
                ),
                {
                    "template_id": record.template_id,
                    "scope_id": record.scope_id,
                    "supplier_id": record.supplier_id,
                    "header_fingerprint": record.header_fingerprint,
                    "version": int(record.version),
                    "status": record.status,
                    "mapping_json": json.dumps(record.mapping, ensure_ascii=False),
                    "columns_json": json.dumps(list(record.columns), ensure_ascii=False),
                    "resolved_json": json.dumps(list(record.resolved), ensure_ascii=False),
                    "created_at": record.created_at,
                },
            )
        return record

    def list_templates(
        self,
        scope_id: str,
        supplier_id: str,
        header_fingerprint: str | None,
        cursor: str | None,
        limit: int,
    ) -> tuple[list[TemplateRecord], str | None]:
        clauses = ["scope_id = :scope_id", "supplier_id = :supplier_id"]
        params: dict[str, Any] = {
            "scope_id": scope_id,
            "supplier_id": supplier_id,
            "row_limit": int(limit) + 1,
        }
        if header_fingerprint:
            clauses.append("header_fingerprint = :fingerprint")
            params["fingerprint"] = header_fingerprint
        if cursor:
            cursor_created_at, cursor_template_id = decode_cursor(cursor)
            clauses.append(
                "(created_at, template_id) > (:cursor_created_at, :cursor_template_id)"
            )
            params["cursor_created_at"] = cursor_created_at
            params["cursor_template_id"] = cursor_template_id

        statement = (
            f"SELECT {SELECT_TEMPLATE_COLUMNS} FROM mapping_templates WHERE "
            + " AND ".join(clauses)
            + " ORDER BY created_at, template_id LIMIT :row_limit"
        )
        with _connection(write=False) as connection:
            rows = connection.execute(text(statement), params).all()
        records = [_template_from_row(row) for row in rows]
        has_more = len(records) > int(limit)
        page = records[: int(limit)]
        next_cursor = (
            encode_cursor(page[-1].created_at, page[-1].template_id)
            if has_more and page
            else None
        )
        return page, next_cursor


_DEFAULT_BACKEND = DatabaseImportBackend()
_BACKEND: Any | None = None


def use_backend(backend: Any | None) -> None:
    """替换持久化后端；传入 None 恢复数据库实现（契约测试使用内存替身）。"""
    global _BACKEND
    _BACKEND = backend


def _backend() -> Any:
    return _BACKEND if _BACKEND is not None else _DEFAULT_BACKEND


def generate_preview_id() -> str:
    return f"prv-{uuid.uuid4().hex}"


def generate_template_id() -> str:
    return f"tpl-{uuid.uuid4().hex}"


def create_preview(
    scope_id: str,
    supplier_id: str,
    asset_id: str,
    mode: str,
    header_fingerprint: str,
    columns: list[dict[str, Any]],
    asset_ids: list[str] | None = None,
    context_digest: str = "",
) -> PreviewRecord:
    """登记一次预览；不写入任何商品、SKU 或批次。

    ``asset_ids`` 省略时按单份报价表处理（向后兼容任务 11 与 15 的调用方）。
    """
    backend = _backend()
    revision = backend.next_preview_revision(scope_id, supplier_id, asset_id)
    record = PreviewRecord(
        preview_id=generate_preview_id(),
        scope_id=scope_id,
        supplier_id=supplier_id,
        asset_id=asset_id,
        mode=mode,
        header_fingerprint=header_fingerprint,
        revision=revision,
        columns=tuple(columns),
        created_at=datetime.now(timezone.utc),
        asset_ids=tuple(str(item) for item in (asset_ids or [])),
        context_digest=str(context_digest or ""),
    )
    return backend.insert_preview(record)


def get_preview(scope_id: str, preview_id: str) -> PreviewRecord | None:
    return _backend().get_preview(scope_id, preview_id)


def next_preview_revision(
    scope_id: str, supplier_id: str, asset_id: str
) -> int:
    """同一份资料上的下一个预检修订号；确认导入据此判断旧预检是否已失效。"""
    return int(_backend().next_preview_revision(scope_id, supplier_id, asset_id))


def reusable_template(
    scope_id: str, supplier_id: str, header_fingerprint: str
) -> TemplateRecord | None:
    """按供应商、表头指纹与已确认版本取可复用模板。"""
    return _backend().latest_template(scope_id, supplier_id, header_fingerprint)


def comparable_template(scope_id: str, supplier_id: str) -> TemplateRecord | None:
    """取该供应商最近确认的模板，用于缺列、新增列与改名列的重新提示。"""
    return _backend().latest_template_for_supplier(scope_id, supplier_id)


def find_template_by_mapping(
    scope_id: str, supplier_id: str, header_fingerprint: str, resolved: list[dict[str, Any]]
) -> TemplateRecord | None:
    """同一供应商、同一指纹、同一映射时返回既有模板（不新增版本）。"""
    wanted = sorted(
        (
            item["sheet"],
            int(item["column"]),
            item["raw_header"],
            item.get("target_field"),
        )
        for item in resolved
    )
    for record in _backend().templates_for_fingerprint(
        scope_id, supplier_id, header_fingerprint
    ):
        current = sorted(
            (
                item["sheet"],
                int(item["column"]),
                item["raw_header"],
                item.get("target_field"),
            )
            for item in record.resolved
        )
        if current == wanted:
            return record
    return None


def create_template(
    scope_id: str,
    supplier_id: str,
    header_fingerprint: str,
    mapping: dict[str, Any],
    columns: list[dict[str, Any]],
    resolved: list[dict[str, Any]],
) -> TemplateRecord:
    """写入新版本模板；旧版本保留可查。"""
    backend = _backend()
    version = backend.next_template_version(scope_id, supplier_id, header_fingerprint)
    record = TemplateRecord(
        template_id=generate_template_id(),
        scope_id=scope_id,
        supplier_id=supplier_id,
        header_fingerprint=header_fingerprint,
        version=version,
        status=CONFIRMED_STATUS,
        mapping=dict(mapping),
        columns=tuple(columns),
        resolved=tuple(resolved),
        created_at=datetime.now(timezone.utc),
    )
    return backend.insert_template(record)


def list_templates(
    scope_id: str,
    supplier_id: str,
    header_fingerprint: str | None = None,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> tuple[list[TemplateRecord], str | None]:
    return _backend().list_templates(
        scope_id, supplier_id, header_fingerprint, cursor, limit
    )
