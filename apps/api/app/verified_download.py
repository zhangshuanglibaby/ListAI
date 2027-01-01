"""#33 回读校验、历史下载与失败恢复。

本模块只做一件事：**对 #32 已经写进本地私有卷的那个文件做逐列回读校验，
在交付前重查批准与版本，通过后同卷原子改名并登记成功，登记成功后才提供受控下载**。

**回读必须重算，不能信任落库结论。** 本模块重新读取磁盘上的字节、重新计算文件摘要并与
#32 登记的 ``file.digest`` 比对；重新解析 CSV；重新跑 #31 的整款预检与选择闸门
（其内部复用 #30 的 ``_approval_currency`` 七维判定）；再用 #32 的同一个渲染器重算
期望行，与回读行**逐列**比对。任何一项不符都不提供下载。

**不新增置真路径。** ``approved`` 仍只能由 #30 的人工 ``approve`` 置真，
``confirmed`` 仍只能由 #22 的人工 ``accept`` / ``correct`` 置真，
``approved_for_export`` 仍只能由 #32 的人工导出端点在自己的导出记录表上置真。
本模块对审批存储、核实存储、刊登、售价与 #32 的导出记录表**只有读权限**。
本模块唯一能置真的是**自己两张表**上的 ``readback_verified`` 与 ``downloadable``，
且库层用 ``CHECK (= TRUE)`` 钉死：只有回读真的通过、且由人工 admin 会话触发时才会写入。

**只写本地私有卷，零外部请求。** 读取与改名都发生在 #32 的导出目录内（同一卷），
不写云对象存储、不拼公开图链、不发布到任何平台、不调用任何模型。
响应体只给摘要、行数与受控信息，**不含存储键、磁盘地址或任何外链**。

**失败不留半套。** 缺件、摘要不符、校验失败或改名后登记失败时都**不提供下载**：
下载只认数据库里的成功记录且摘要必须匹配。改名后登记失败时按原导出 ID 恢复孤立文件
（核验摘要后改回原路径）；摘要不符的孤立文件按原导出 ID 隔离。成功记录表对
``export_id`` 唯一，**重试不产生重复成功记录**。

**EXPORTED 只表示当前已批版本有成功记录。** 历史成功记录关联**当时的**审批、事实、
模板与文件摘要；上下文变化后旧记录变成历史版本，仍然可下载但不再代表当前版本。
"""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import os
import secrets
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from sqlalchemy import text

from . import claim_review, draft_csv, listing_prices, local_preview
from .db import create_database_engine

LOGGER = logging.getLogger("listai.verified_download")

CAPABILITY = "verified_download"
DELIVERY_VERSION = "verified-download-v1"
MODE = "replay"
REPLAY_MODEL_ID: str | None = None
REPLAY_DISPLAY_NAME: str | None = None

# 本模块不做任何自动确认、自动批准、自动导出或自动下载；交付只能由人工 admin 触发。
HUMAN_ONLY = True
AUTO_CONFIRM = False
AUTO_APPROVE = False
AUTO_EXPORT = False
AUTO_DOWNLOAD = False

VERIFIED_SUBDIR = "verified"
ISOLATED_SUBDIR = "isolated"

# --- 页面必须显示的声明 -------------------------------------------------

FINAL_STATUS_LABEL = local_preview.FINAL_STATUS_LABEL
LOCAL_SIMULATION_NOTICE = local_preview.LOCAL_SIMULATION_NOTICE
IMAGE_PREVIEW_NOTICE = local_preview.IMAGE_PREVIEW_NOTICE
NO_IMAGE_ACK_LABEL = local_preview.NO_IMAGE_ACK_LABEL
LOCAL_CHECK_NOTICE = (
    "本地校验：仅覆盖所选字段、版本与项目规则；不代表平台导入成功、正式发布或真实店铺展示效果"
)
NOT_VERIFIED_NOTICE = "未通过回读校验前不提供下载入口"
NO_EXTERNAL_NOTICE = "全程零 Shopify、对象存储与真实模型请求；文件只写本地私有卷"

EXPORTED_STATE = "EXPORTED"
HISTORICAL_STATE = "HISTORICAL"
STATE_LABELS = {
    EXPORTED_STATE: "当前已批版本有成功记录",
    HISTORICAL_STATE: "历史版本（上下文已变化，不再代表当前版本）",
}

# --- 契约常量（复用 #32 与 #31，不重新定义） ---------------------------

TEMPLATE_VERSION = draft_csv.TEMPLATE_VERSION
EXPORT_COLUMNS: tuple[str, ...] = draft_csv.EXPORT_COLUMNS
PRODUCT_LEVEL_COLUMNS: tuple[str, ...] = draft_csv.PRODUCT_LEVEL_COLUMNS
COLUMN_TITLE = draft_csv.COLUMN_TITLE
COLUMN_DESCRIPTION = draft_csv.COLUMN_DESCRIPTION
COLUMN_HANDLE = draft_csv.COLUMN_HANDLE
COLUMN_STATUS = draft_csv.COLUMN_STATUS
COLUMN_PUBLISHED = draft_csv.COLUMN_PUBLISHED
COLUMN_SKU = draft_csv.COLUMN_SKU
COLUMN_PRICE = draft_csv.COLUMN_PRICE
COLUMN_OPTION1_NAME = draft_csv.COLUMN_OPTION1_NAME
COLUMN_OPTION1_VALUE = draft_csv.COLUMN_OPTION1_VALUE
COLUMN_OPTION2_NAME = draft_csv.COLUMN_OPTION2_NAME
COLUMN_OPTION2_VALUE = draft_csv.COLUMN_OPTION2_VALUE
OPTION_COLUMNS: tuple[str, ...] = (
    COLUMN_OPTION1_NAME,
    COLUMN_OPTION1_VALUE,
    COLUMN_OPTION2_NAME,
    COLUMN_OPTION2_VALUE,
)
CONTENT_COLUMNS: tuple[str, ...] = (COLUMN_TITLE, COLUMN_DESCRIPTION)
FIRST_ROW_COLUMNS: tuple[str, ...] = (COLUMN_STATUS, COLUMN_PUBLISHED)
STATUS_VALUE = draft_csv.STATUS_VALUE
PUBLISHED_VALUE = draft_csv.PUBLISHED_VALUE
CSV_ENCODING = draft_csv.CSV_ENCODING
MAX_OPTION_GROUPS = draft_csv.MAX_OPTION_GROUPS
STORAGE_KEY_PATTERN = draft_csv.STORAGE_KEY_PATTERN
EXPORT_ID_PATTERN = draft_csv.EXPORT_ID_PATTERN
HANDLE_PATTERN = draft_csv.HANDLE_PATTERN

# --- 错误码 -------------------------------------------------------------

IDEMPOTENCY_KEY_REQUIRED_CODE = "IDEMPOTENCY_KEY_REQUIRED"
IDEMPOTENCY_CONFLICT_CODE = "IDEMPOTENCY_CONFLICT"
EXPORT_NOT_FOUND_CODE = "EXPORT_NOT_FOUND"
FILE_MISSING_CODE = "EXPORT_FILE_MISSING"
DIGEST_MISMATCH_CODE = "EXPORT_DIGEST_MISMATCH"
SIZE_MISMATCH_CODE = "EXPORT_SIZE_MISMATCH"
TEMPLATE_MISMATCH_CODE = "TEMPLATE_MISMATCH"
ROW_COUNT_MISMATCH_CODE = "READBACK_ROW_COUNT_MISMATCH"
CONTENT_MISMATCH_CODE = "READBACK_CONTENT_MISMATCH"
OPTION_MISMATCH_CODE = "OPTION_DEFINITION_INCONSISTENT"
SKU_MISMATCH_CODE = "CSV_IDENTITY_VIOLATION"
HANDLE_MISMATCH_CODE = "CSV_IDENTITY_VIOLATION"
FIRST_ROW_VIOLATION_CODE = "CSV_DRAFT_VIOLATION"
DRAFT_VIOLATION_CODE = "CSV_DRAFT_VIOLATION"
LOCAL_ONLY_VIOLATION_CODE = "LOCAL_ONLY_VIOLATION"
FORMULA_RISK_CODE = "FORMULA_RISK"
PRICE_VIOLATION_CODE = "PRICE_NOT_EXPORTABLE"
APPROVAL_STALE_CODE = "APPROVAL_STALE"
REGISTRATION_FAILED_CODE = "EXPORT_REGISTRATION_FAILED"
DOWNLOAD_NOT_AVAILABLE_CODE = "DOWNLOAD_NOT_AVAILABLE"
STORAGE_UNAVAILABLE_CODE = "VERIFIED_DOWNLOAD_STORAGE_UNAVAILABLE"
INVALID_QUERY_CODE = "INVALID_QUERY"

MAX_IDEMPOTENCY_KEY_LENGTH = 128
MAX_ID_LENGTH = 64
MAX_LIST_LIMIT = 50
DEFAULT_LIST_LIMIT = 20
MAX_REPORT_ITEMS = 200

# 回读报告里的检查项名称；每一条都对应验收条件里的一个维度。
CHECK_FILE_PRESENT = "file_present"
CHECK_DIGEST = "file_digest"
CHECK_SIZE = "file_size"
CHECK_TEMPLATE = "template_columns"
CHECK_ROW_COUNT = "row_count"
CHECK_APPROVAL = "approval_and_version"
CHECK_CONTENT = "frozen_content"
CHECK_OPTIONS = "options"
CHECK_SKUS = "skus"
CHECK_AMOUNTS = "amounts"
CHECK_HANDLE = "handle"
CHECK_FIRST_ROW = "first_row_flags"
CHECK_NO_IMAGE = "no_image_limit"
CHECK_RENAME = "atomic_rename"

READBACK_CHECKS: tuple[str, ...] = (
    CHECK_FILE_PRESENT,
    CHECK_DIGEST,
    CHECK_SIZE,
    CHECK_TEMPLATE,
    CHECK_ROW_COUNT,
    CHECK_APPROVAL,
    CHECK_CONTENT,
    CHECK_OPTIONS,
    CHECK_SKUS,
    CHECK_AMOUNTS,
    CHECK_HANDLE,
    CHECK_FIRST_ROW,
    CHECK_NO_IMAGE,
    CHECK_RENAME,
)

RULE_CSV_IDENTITY = draft_csv.RULE_CSV_IDENTITY
RULE_CSV_DRAFT = draft_csv.RULE_CSV_DRAFT
RULE_LOCAL_ONLY = draft_csv.RULE_LOCAL_ONLY
RULE_PRICE_REQUIRED = draft_csv.RULE_PRICE_REQUIRED
RULE_REVIEW_CURRENT = draft_csv.RULE_REVIEW_CURRENT

# --- 存储 ---------------------------------------------------------------

_READBACK_COLUMNS_SQL = (
    "readback_id, scope_id, export_id, idempotency_key, request_fingerprint, actor, "
    "outcome, expected_digest, actual_digest, file_present, size_bytes, row_count, "
    "report, created_at"
)

_DOWNLOAD_COLUMNS_SQL = (
    "download_id, scope_id, export_id, readback_id, idempotency_key, "
    "request_fingerprint, actor, file_digest, file_size_bytes, storage_key, encoding, "
    "template_version, template_columns, included, excluded, approval_snapshot, "
    "product_count, sku_count, row_count, status_label, readback_verified, "
    "downloadable, created_at"
)

# 与迁移 0028_verified_download 保持一致；使用 IF NOT EXISTS，迁移未执行时按需补建。
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS export_readback_reports (
        readback_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        export_id TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL,
        actor TEXT NOT NULL,
        outcome TEXT NOT NULL CHECK (outcome IN ('verified', 'failed')),
        expected_digest TEXT NOT NULL,
        actual_digest TEXT,
        file_present BOOLEAN NOT NULL DEFAULT FALSE,
        size_bytes BIGINT,
        row_count INTEGER,
        report TEXT NOT NULL DEFAULT '{}',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, idempotency_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_export_readback_reports_export "
    "ON export_readback_reports (scope_id, export_id, created_at, readback_id)",
    """
    CREATE TABLE IF NOT EXISTS export_download_records (
        download_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        export_id TEXT NOT NULL,
        readback_id TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL,
        actor TEXT NOT NULL,
        file_digest TEXT NOT NULL,
        file_size_bytes BIGINT NOT NULL CHECK (file_size_bytes >= 0),
        storage_key TEXT NOT NULL,
        encoding TEXT NOT NULL DEFAULT 'UTF-8',
        template_version TEXT NOT NULL,
        template_columns TEXT NOT NULL DEFAULT '[]',
        included TEXT NOT NULL DEFAULT '[]',
        excluded TEXT NOT NULL DEFAULT '[]',
        approval_snapshot TEXT NOT NULL DEFAULT '[]',
        product_count INTEGER NOT NULL DEFAULT 0,
        sku_count INTEGER NOT NULL DEFAULT 0,
        row_count INTEGER NOT NULL DEFAULT 0,
        status_label TEXT NOT NULL,
        readback_verified BOOLEAN NOT NULL CHECK (readback_verified = TRUE),
        downloadable BOOLEAN NOT NULL CHECK (downloadable = TRUE),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, idempotency_key),
        UNIQUE (export_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_export_download_records_scope "
    "ON export_download_records (scope_id, created_at, download_id)",
)

_READBACK_INSERT = (
    "INSERT INTO export_readback_reports (readback_id, scope_id, export_id, "
    "idempotency_key, request_fingerprint, actor, outcome, expected_digest, "
    "actual_digest, file_present, size_bytes, row_count, report) "
    "VALUES (:readback_id, :scope_id, :export_id, :idempotency_key, "
    ":request_fingerprint, :actor, :outcome, :expected_digest, :actual_digest, "
    ":file_present, :size_bytes, :row_count, :report)"
)

_DOWNLOAD_INSERT = (
    "INSERT INTO export_download_records (download_id, scope_id, export_id, readback_id, "
    "idempotency_key, request_fingerprint, actor, file_digest, file_size_bytes, "
    "storage_key, encoding, template_version, template_columns, included, excluded, "
    "approval_snapshot, product_count, sku_count, row_count, status_label, "
    "readback_verified, downloadable) "
    "VALUES (:download_id, :scope_id, :export_id, :readback_id, :idempotency_key, "
    ":request_fingerprint, :actor, :file_digest, :file_size_bytes, :storage_key, "
    ":encoding, :template_version, :template_columns, :included, :excluded, "
    ":approval_snapshot, :product_count, :sku_count, :row_count, :status_label, "
    ":readback_verified, :downloadable)"
)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False


class VerifiedDownloadStoreError(RuntimeError):
    """回读与下载记录存储不可用；调用方应返回通用错误，不泄漏细节。"""


class DownloadKeyTakenError(RuntimeError):
    """同一范围下的幂等键或同一导出 ID 已被占用：本次不写入任何成功记录。"""

    def __init__(self, scope_id: str, export_id: str, idempotency_key: str) -> None:
        super().__init__("verified download record already exists")
        self.scope_id = scope_id
        self.export_id = export_id
        self.idempotency_key = idempotency_key


class ExportFileError(RuntimeError):
    """本地私有卷读取或改名失败；不产生成功回执。"""


# --- 小工具 -------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )


def _digest_of(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return str(value)


def _text(value: Any, limit: int) -> str:
    if value is None:
        return ""
    return str(value).strip()[:limit]


def _loads_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return list(value)
    if isinstance(value, str) and value.strip():
        try:
            loaded = json.loads(value)
        except (TypeError, ValueError):
            return []
        return list(loaded) if isinstance(loaded, list) else []
    return []


def _loads_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            loaded = json.loads(value)
        except (TypeError, ValueError):
            return {}
        return dict(loaded) if isinstance(loaded, dict) else {}
    return {}


_TIMESTAMP_FIELDS = ("created_at",)


def _normalize_stored(record: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    """内存替身读回时与 PostgreSQL 行映射保持一致：时间列一律输出 ISO 字符串。"""
    for name in fields:
        if name in record:
            record[name] = _iso(record[name])
    return record


def _readback_row(row: Any) -> dict[str, Any]:
    keys = _READBACK_COLUMNS_SQL.split(", ")
    record = dict(zip(keys, row))
    record["file_present"] = bool(record["file_present"])
    record["size_bytes"] = None if record["size_bytes"] is None else int(record["size_bytes"])
    record["row_count"] = None if record["row_count"] is None else int(record["row_count"])
    record["report"] = _loads_dict(record["report"])
    record["created_at"] = _iso(record["created_at"])
    return record


def _download_row(row: Any) -> dict[str, Any]:
    keys = _DOWNLOAD_COLUMNS_SQL.split(", ")
    record = dict(zip(keys, row))
    record["template_columns"] = [str(item) for item in _loads_list(record["template_columns"])]
    record["included"] = _loads_list(record["included"])
    record["excluded"] = _loads_list(record["excluded"])
    record["approval_snapshot"] = _loads_list(record["approval_snapshot"])
    for name in ("product_count", "sku_count", "row_count", "file_size_bytes"):
        record[name] = int(record[name])
    for name in ("readback_verified", "downloadable"):
        record[name] = bool(record[name])
    record["created_at"] = _iso(record["created_at"])
    return record


# --- 存储表面 -----------------------------------------------------------


class VerifiedDownloadStore:
    """回读报告与成功下载记录的读写表面。

    PostgreSQL 实现与内存替身实现同一组方法；服务层只依赖这一组方法。
    ``commit`` 是唯一的写入口，且**只有插入路径**：本表面不提供任何更新方法，
    历史回读报告与历史成功记录永远保留。``delete_scope_data`` 只在演示重置时使用。
    """

    def find_readback_by_key(self, scope_id: str, idempotency_key: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def find_download_by_key(self, scope_id: str, idempotency_key: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def find_download(self, scope_id: str, export_id: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def list_readbacks(self, scope_id: str, export_id: str, limit: int) -> list[dict[str, Any]]:
        raise NotImplementedError

    def list_downloads(self, scope_id: str, limit: int) -> list[dict[str, Any]]:
        raise NotImplementedError

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def delete_scope_data(self, scope_id: str) -> int:
        raise NotImplementedError


class PostgresVerifiedDownloadStore(VerifiedDownloadStore):
    """PostgreSQL 存储；表结构与迁移 0028 一致。

    ``commit`` 把整束写入放进**一个** ``engine.begin()`` 事务：回读报告与成功记录
    要么同时落库，要么都不落库。唯一锚点冲突即判定为重复提交，本次不写任何记录。
    """

    def _prepare_schema(self) -> None:
        global _SCHEMA_READY
        if _SCHEMA_READY:
            return
        with _SCHEMA_LOCK:
            if _SCHEMA_READY:
                return
            # 引擎创建本身可能抛异常（本机无 pq wrapper 时是 ImportError）：
            # 必须一并转成存储不可用，否则端点会漏成 500。
            try:
                engine = create_database_engine()
            except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
                raise VerifiedDownloadStoreError("verified download storage unavailable") from exc
            try:
                with engine.begin() as connection:
                    for statement in SCHEMA_STATEMENTS:
                        connection.execute(text(statement))
            except VerifiedDownloadStoreError:
                raise
            except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
                raise VerifiedDownloadStoreError("verified download storage unavailable") from exc
            finally:
                engine.dispose()
            _SCHEMA_READY = True

    @contextmanager
    def _connection(self, *, write: bool) -> Iterator[Any]:
        self._prepare_schema()
        try:
            engine = create_database_engine()
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
            raise VerifiedDownloadStoreError("verified download storage unavailable") from exc
        try:
            if write:
                with engine.begin() as connection:
                    yield connection
            else:
                with engine.connect() as connection:
                    yield connection
        except (VerifiedDownloadStoreError, DownloadKeyTakenError):
            raise
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
            raise VerifiedDownloadStoreError("verified download storage unavailable") from exc
        finally:
            engine.dispose()

    def find_readback_by_key(self, scope_id: str, idempotency_key: str) -> dict[str, Any] | None:
        with self._connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {_READBACK_COLUMNS_SQL} FROM export_readback_reports "
                    "WHERE scope_id = :scope_id AND idempotency_key = :idempotency_key"
                ),
                {"scope_id": scope_id, "idempotency_key": idempotency_key},
            ).first()
        return None if row is None else _readback_row(row)

    def find_download_by_key(self, scope_id: str, idempotency_key: str) -> dict[str, Any] | None:
        with self._connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {_DOWNLOAD_COLUMNS_SQL} FROM export_download_records "
                    "WHERE scope_id = :scope_id AND idempotency_key = :idempotency_key"
                ),
                {"scope_id": scope_id, "idempotency_key": idempotency_key},
            ).first()
        return None if row is None else _download_row(row)

    def find_download(self, scope_id: str, export_id: str) -> dict[str, Any] | None:
        with self._connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {_DOWNLOAD_COLUMNS_SQL} FROM export_download_records "
                    "WHERE scope_id = :scope_id AND export_id = :export_id"
                ),
                {"scope_id": scope_id, "export_id": export_id},
            ).first()
        return None if row is None else _download_row(row)

    def list_readbacks(self, scope_id: str, export_id: str, limit: int) -> list[dict[str, Any]]:
        with self._connection(write=False) as connection:
            rows = connection.execute(
                text(
                    f"SELECT {_READBACK_COLUMNS_SQL} FROM export_readback_reports "
                    "WHERE scope_id = :scope_id AND export_id = :export_id "
                    "ORDER BY created_at DESC, readback_id DESC LIMIT :limit"
                ),
                {"scope_id": scope_id, "export_id": export_id, "limit": int(limit)},
            ).all()
        return [_readback_row(row) for row in rows]

    def list_downloads(self, scope_id: str, limit: int) -> list[dict[str, Any]]:
        with self._connection(write=False) as connection:
            rows = connection.execute(
                text(
                    f"SELECT {_DOWNLOAD_COLUMNS_SQL} FROM export_download_records "
                    "WHERE scope_id = :scope_id "
                    "ORDER BY created_at DESC, download_id DESC LIMIT :limit"
                ),
                {"scope_id": scope_id, "limit": int(limit)},
            ).all()
        return [_download_row(row) for row in rows]

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        with self._connection(write=True) as connection:
            for row in bundle.get("readbacks") or []:
                params = dict(row)
                params["report"] = _canonical_json(row.get("report") or {})
                try:
                    connection.execute(text(_READBACK_INSERT), params)
                except Exception as exc:  # noqa: BLE001 - 幂等键唯一锚点冲突
                    message = str(exc).lower()
                    if "duplicate key" in message or "unique" in message:
                        raise DownloadKeyTakenError(
                            row["scope_id"], row["export_id"], row["idempotency_key"]
                        ) from exc
                    raise
            for row in bundle.get("downloads") or []:
                params = dict(row)
                params["template_columns"] = _canonical_json(row.get("template_columns") or [])
                params["included"] = _canonical_json(row.get("included") or [])
                params["excluded"] = _canonical_json(row.get("excluded") or [])
                params["approval_snapshot"] = _canonical_json(row.get("approval_snapshot") or [])
                try:
                    connection.execute(text(_DOWNLOAD_INSERT), params)
                except Exception as exc:  # noqa: BLE001 - 幂等键或导出 ID 唯一锚点冲突
                    message = str(exc).lower()
                    if "duplicate key" in message or "unique" in message:
                        raise DownloadKeyTakenError(
                            row["scope_id"], row["export_id"], row["idempotency_key"]
                        ) from exc
                    raise
        return {"committed": True}

    def delete_scope_data(self, scope_id: str) -> int:
        with self._connection(write=True) as connection:
            removed = connection.execute(
                text("SELECT storage_key FROM export_download_records WHERE scope_id = :scope_id"),
                {"scope_id": scope_id},
            ).all()
            connection.execute(
                text("DELETE FROM export_download_records WHERE scope_id = :scope_id"),
                {"scope_id": scope_id},
            )
            connection.execute(
                text("DELETE FROM export_readback_reports WHERE scope_id = :scope_id"),
                {"scope_id": scope_id},
            )
        keys = [str(row[0]) for row in removed]
        for storage_key in keys:
            _unlink(_verified_path(storage_key))
        _purge_isolated(scope_id)
        return len(keys)


class InMemoryVerifiedDownloadStore(VerifiedDownloadStore):
    """内存替身：语义与 PostgreSQL 实现逐条对应，供契约测试注入。

    ``commit`` 先整体校验（幂等键、导出 ID 与主键都必须唯一）再整体落库：
    任何一步不满足都不产生半套写入。``writes`` 记录每一次写调用。
    生产路径只使用 ``PostgresVerifiedDownloadStore``；本实现不替代落库。
    """

    def __init__(self) -> None:
        self.readbacks: dict[str, dict[str, Any]] = {}
        self.downloads: dict[str, dict[str, Any]] = {}
        self.writes: list[str] = []

    def find_readback_by_key(self, scope_id: str, idempotency_key: str) -> dict[str, Any] | None:
        for row in self.readbacks.values():
            if row["scope_id"] == scope_id and row["idempotency_key"] == idempotency_key:
                return _normalize_stored(dict(row), _TIMESTAMP_FIELDS)
        return None

    def find_download_by_key(self, scope_id: str, idempotency_key: str) -> dict[str, Any] | None:
        for row in self.downloads.values():
            if row["scope_id"] == scope_id and row["idempotency_key"] == idempotency_key:
                return _normalize_stored(dict(row), _TIMESTAMP_FIELDS)
        return None

    def find_download(self, scope_id: str, export_id: str) -> dict[str, Any] | None:
        for row in self.downloads.values():
            if row["scope_id"] == scope_id and row["export_id"] == export_id:
                return _normalize_stored(dict(row), _TIMESTAMP_FIELDS)
        return None

    def list_readbacks(self, scope_id: str, export_id: str, limit: int) -> list[dict[str, Any]]:
        rows = [
            _normalize_stored(dict(row), _TIMESTAMP_FIELDS)
            for row in self.readbacks.values()
            if row["scope_id"] == scope_id and row["export_id"] == export_id
        ]
        rows.sort(key=lambda row: (row["created_at"] or "", row["readback_id"]), reverse=True)
        return rows[: max(0, int(limit))]

    def list_downloads(self, scope_id: str, limit: int) -> list[dict[str, Any]]:
        rows = [
            _normalize_stored(dict(row), _TIMESTAMP_FIELDS)
            for row in self.downloads.values()
            if row["scope_id"] == scope_id
        ]
        rows.sort(key=lambda row: (row["created_at"] or "", row["download_id"]), reverse=True)
        return rows[: max(0, int(limit))]

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        self.writes.append("commit")
        readbacks = list(bundle.get("readbacks") or [])
        downloads = list(bundle.get("downloads") or [])

        # 1. 整体校验：任何一条冲突都整束不写。
        for row in readbacks:
            if self.find_readback_by_key(row["scope_id"], row["idempotency_key"]) is not None:
                raise DownloadKeyTakenError(
                    row["scope_id"], row["export_id"], row["idempotency_key"]
                )
            if row["readback_id"] in self.readbacks:
                raise DownloadKeyTakenError(
                    row["scope_id"], row["export_id"], row["idempotency_key"]
                )
        for row in downloads:
            if self.find_download_by_key(row["scope_id"], row["idempotency_key"]) is not None:
                raise DownloadKeyTakenError(
                    row["scope_id"], row["export_id"], row["idempotency_key"]
                )
            if self.find_download(row["scope_id"], row["export_id"]) is not None:
                raise DownloadKeyTakenError(
                    row["scope_id"], row["export_id"], row["idempotency_key"]
                )
            if row["download_id"] in self.downloads:
                raise DownloadKeyTakenError(
                    row["scope_id"], row["export_id"], row["idempotency_key"]
                )

        # 2. 全部校验通过后才开始落库；记录只插入，没有任何更新路径。
        for row in readbacks:
            self.readbacks[row["readback_id"]] = {
                "readback_id": row["readback_id"],
                "scope_id": row["scope_id"],
                "export_id": row["export_id"],
                "idempotency_key": row["idempotency_key"],
                "request_fingerprint": row["request_fingerprint"],
                "actor": row["actor"],
                "outcome": row["outcome"],
                "expected_digest": row["expected_digest"],
                "actual_digest": row.get("actual_digest"),
                "file_present": bool(row.get("file_present")),
                "size_bytes": row.get("size_bytes"),
                "row_count": row.get("row_count"),
                "report": dict(row.get("report") or {}),
                "created_at": _iso(_now()),
            }
        for row in downloads:
            self.downloads[row["download_id"]] = {
                "download_id": row["download_id"],
                "scope_id": row["scope_id"],
                "export_id": row["export_id"],
                "readback_id": row["readback_id"],
                "idempotency_key": row["idempotency_key"],
                "request_fingerprint": row["request_fingerprint"],
                "actor": row["actor"],
                "file_digest": row["file_digest"],
                "file_size_bytes": int(row["file_size_bytes"]),
                "storage_key": row["storage_key"],
                "encoding": row.get("encoding") or CSV_ENCODING,
                "template_version": row["template_version"],
                "template_columns": list(row.get("template_columns") or []),
                "included": list(row.get("included") or []),
                "excluded": list(row.get("excluded") or []),
                "approval_snapshot": list(row.get("approval_snapshot") or []),
                "product_count": int(row.get("product_count") or 0),
                "sku_count": int(row.get("sku_count") or 0),
                "row_count": int(row.get("row_count") or 0),
                "status_label": row.get("status_label") or FINAL_STATUS_LABEL,
                "readback_verified": bool(row.get("readback_verified")),
                "downloadable": bool(row.get("downloadable")),
                "created_at": _iso(_now()),
            }
        return {"committed": True}

    def delete_scope_data(self, scope_id: str) -> int:
        self.writes.append("delete_scope_data")
        keys = [
            str(row["storage_key"])
            for row in self.downloads.values()
            if row["scope_id"] == scope_id
        ]
        removed = len(keys)
        self.downloads = {
            key: row for key, row in self.downloads.items() if row["scope_id"] != scope_id
        }
        self.readbacks = {
            key: row for key, row in self.readbacks.items() if row["scope_id"] != scope_id
        }
        for storage_key in keys:
            _unlink(_verified_path(storage_key))
        _purge_isolated(scope_id)
        return removed


_STORE: VerifiedDownloadStore | None = None


def bind_store(store: VerifiedDownloadStore | None) -> None:
    """测试注入内存替身；传 ``None`` 恢复按需解析。"""
    global _STORE
    _STORE = store


def _resolve_store(store: VerifiedDownloadStore | None = None) -> VerifiedDownloadStore:
    if store is not None:
        return store
    if _STORE is not None:
        return _STORE
    return PostgresVerifiedDownloadStore()


# --- 本地私有卷 ---------------------------------------------------------


def exports_dir() -> Path:
    """导出目录：复用 #32 的私有卷目录，本模块的改名与隔离都发生在这里（同卷）。"""
    return draft_csv.exports_dir()


def verified_dir() -> Path:
    return exports_dir() / VERIFIED_SUBDIR


def isolated_dir() -> Path:
    return exports_dir() / ISOLATED_SUBDIR


def _candidate_path(storage_key: str) -> Path:
    return exports_dir() / draft_csv._target_name(storage_key)


def _verified_path(storage_key: str) -> Path:
    return verified_dir() / draft_csv._target_name(storage_key)


def _scope_prefix(scope_id: str) -> str:
    return hashlib.sha256(str(scope_id).encode("utf-8")).hexdigest()[:16]


def _isolated_path(scope_id: str, export_id: str) -> Path:
    return isolated_dir() / f"{_scope_prefix(scope_id)}-{export_id}.csv"


def _unlink(path: Path) -> None:
    try:
        os.unlink(str(path))
    except OSError:
        pass


def _ensure_directory(path: Path) -> None:
    try:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        raise ExportFileError("export storage unavailable") from exc
    if path.is_symlink():
        raise ExportFileError("export storage unavailable")


def read_private_file(path: Path) -> bytes | None:
    """读取私有卷上的文件；不存在、是符号链接或不可读时返回 ``None``。"""
    try:
        if path.is_symlink() or not path.exists():
            return None
    except OSError:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(str(path), flags)
    except OSError:
        return None
    try:
        chunks: list[bytes] = []
        while True:
            chunk = os.read(descriptor, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(descriptor)


def atomic_rename(source: Path, target: Path) -> None:
    """同卷原子改名：源与目标都在导出目录内，因此必然同卷。"""
    _ensure_directory(target.parent)
    try:
        os.replace(str(source), str(target))
    except OSError as exc:
        raise ExportFileError("export storage unavailable") from exc
    try:
        directory_descriptor = os.open(str(target.parent), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(directory_descriptor)
    except OSError:  # pragma: no cover - 目录 fsync 在部分文件系统上不可用
        pass
    finally:
        os.close(directory_descriptor)


def _purge_isolated(scope_id: str) -> None:
    """演示重置时只清理该范围自己的隔离文件；其他实例的隔离文件不受影响。"""
    directory = isolated_dir()
    prefix = f"{_scope_prefix(scope_id)}-"
    try:
        entries = list(directory.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.name.startswith(prefix):
            _unlink(entry)


# --- 结果与保证 ---------------------------------------------------------


@dataclass
class DeliveryOutcome:
    """一次回读交付的完整结果：HTTP 状态码、响应体与是否成功。"""

    status_code: int
    body: dict[str, Any]
    succeeded: bool
    data: bytes | None = None
    filename: str | None = None
    media_type: str | None = None


@dataclass
class _Checks:
    """回读报告的检查项累加器：每一条对应验收条件里的一个维度。"""

    items: list[dict[str, Any]] = field(default_factory=list)

    def add(
        self,
        check: str,
        rule: str,
        passed: bool,
        detail: str,
        items: list[dict[str, Any]] | None = None,
    ) -> None:
        self.items.append(
            {
                "check": check,
                "rule": rule,
                "passed": bool(passed),
                "detail": detail,
                "items": list(items or [])[:MAX_REPORT_ITEMS],
            }
        )

    def failed(self) -> list[dict[str, Any]]:
        return [item for item in self.items if not item["passed"]]


def _guarantees() -> dict[str, Any]:
    """结构性保证：不新增置真路径、只写本地私有卷、零外部请求。"""
    return {
        "auto_confirm": AUTO_CONFIRM,
        "auto_approve": AUTO_APPROVE,
        "auto_export": AUTO_EXPORT,
        "auto_download": AUTO_DOWNLOAD,
        "human_only": HUMAN_ONLY,
        "machine_may_confirm": False,
        "machine_may_approve": False,
        "machine_may_export": False,
        "machine_may_download": False,
        "may_set_approved": False,
        "may_set_confirmed": False,
        "may_set_approved_for_export": False,
        "may_set_readback_verified": True,
        "may_set_downloadable": True,
        "readback_verified_scope": "export_download_records",
        "downloadable_scope": "export_download_records",
        "readback_verified_requires_admin_session": True,
        "readback_verified_requires_passed_readback": True,
        "draft_csv_exports_read_only": True,
        "approval_records_untouched": True,
        "may_change_price": False,
        "may_change_sku": False,
        "may_change_copy": False,
        "approval_content_rewritten": False,
        "local_only": True,
        "no_external_calls": True,
        "no_public_image_urls": True,
        "no_cloud_storage": True,
        "no_platform_publish": True,
        "no_model_calls": True,
        "csv_contains_image_columns": False,
        "csv_contains_local_paths": False,
        "csv_contains_image_links": False,
        "temp_and_target_same_volume": True,
        "atomic_rename": True,
        "digest_recomputed_on_readback": True,
        "digest_recomputed_on_download": True,
        "approval_rechecked_before_delivery": True,
        "download_requires_registered_success": True,
        "retry_creates_no_duplicate_success": True,
    }


def _notices() -> dict[str, Any]:
    return {
        "local_simulation": LOCAL_SIMULATION_NOTICE,
        "images": IMAGE_PREVIEW_NOTICE,
        "no_image_ack_label": NO_IMAGE_ACK_LABEL,
        "local_check": LOCAL_CHECK_NOTICE,
        "no_download": NOT_VERIFIED_NOTICE,
        "no_external": NO_EXTERNAL_NOTICE,
        "status_label": FINAL_STATUS_LABEL,
        "final_status_label": FINAL_STATUS_LABEL,
        "exported_state": EXPORTED_STATE,
        "exported_state_label": STATE_LABELS[EXPORTED_STATE],
        "historical_state": HISTORICAL_STATE,
        "historical_state_label": STATE_LABELS[HISTORICAL_STATE],
    }


def _error(code: str, message: str, status_code: int, **extra: Any) -> DeliveryOutcome:
    body: dict[str, Any] = {"code": code, "message": message}
    body.update(extra)
    body["notices"] = _notices()
    body["guarantees"] = _guarantees()
    body["readback_verified"] = False
    body["download_available"] = False
    body["final_status_reached"] = False
    return DeliveryOutcome(status_code, body, False)


# --- 回读比对 -----------------------------------------------------------


def _block_of(
    rows: list[list[str]], entry: dict[str, Any]
) -> tuple[int, list[list[str]]]:
    """按冻结的 ``first_row`` 与 ``row_count`` 取出某一款在回读行里的那一段。"""
    start = int(entry.get("first_row") or 1) - 1
    count = int(entry.get("row_count") or 0)
    return start, rows[start : start + count]


def _row_owners(included: list[dict[str, Any]]) -> list[tuple[str, str]]:
    owners: list[tuple[str, str]] = []
    for entry in included:
        for sku_id in list(entry.get("sku_ids") or []):
            owners.append((str(entry.get("product_id") or ""), str(sku_id)))
    return owners


def _column_mismatches(
    expected: list[list[str]],
    actual: list[list[str]],
    included: list[dict[str, Any]],
    columns: tuple[str, ...],
) -> list[dict[str, Any]]:
    """逐列比对期望行与回读行；只列不一致的单元格。"""
    owners = _row_owners(included)
    found: list[dict[str, Any]] = []
    for index in range(min(len(expected), len(actual))):
        product_id, sku_id = owners[index] if index < len(owners) else ("", "")
        want = dict(zip(EXPORT_COLUMNS, expected[index]))
        got = dict(zip(EXPORT_COLUMNS, actual[index]))
        for column in columns:
            if want.get(column, "") != got.get(column, ""):
                found.append(
                    {
                        "row": index + 1,
                        "column": column,
                        "product_id": product_id,
                        "sku_id": sku_id,
                        "expected": want.get(column, ""),
                        "actual": got.get(column, ""),
                    }
                )
    return found


def _price_violations(rows: list[list[str]], included: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Price 只能是十进制美元金额：形状、位数与正数重新核一遍，不含货币符号。"""
    owners = _row_owners(included)
    found: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        values = dict(zip(EXPORT_COLUMNS, row))
        price = values.get(COLUMN_PRICE, "")
        product_id, sku_id = owners[index] if index < len(owners) else ("", "")
        reason = listing_prices.classify_amount(price)
        if reason:
            found.append(
                {
                    "row": index + 1,
                    "column": COLUMN_PRICE,
                    "product_id": product_id,
                    "sku_id": sku_id,
                    "reason": reason,
                }
            )
    return found


def _sku_violations(rows: list[list[str]], included: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """每行与一个 SKU 对应：回读的 SKU 序列必须与冻结的 SKU 序列逐字一致。"""
    found: list[dict[str, Any]] = []
    for entry in included:
        start, block = _block_of(rows, entry)
        wanted = [str(item) for item in list(entry.get("sku_ids") or [])]
        got = [dict(zip(EXPORT_COLUMNS, row)).get(COLUMN_SKU, "") for row in block]
        if got != wanted:
            found.append(
                {
                    "product_id": str(entry.get("product_id") or ""),
                    "first_row": start + 1,
                    "expected": wanted,
                    "actual": got,
                }
            )
    return found


def _handle_violations(rows: list[list[str]], included: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同款所有行必须复用同一个 handle，且必须等于冻结的 handle。"""
    found: list[dict[str, Any]] = []
    for entry in included:
        start, block = _block_of(rows, entry)
        wanted = str(entry.get("handle") or "")
        for offset, row in enumerate(block):
            got = dict(zip(EXPORT_COLUMNS, row)).get(COLUMN_HANDLE, "")
            if got != wanted or not HANDLE_PATTERN.fullmatch(got or ""):
                found.append(
                    {
                        "product_id": str(entry.get("product_id") or ""),
                        "row": start + offset + 1,
                        "column": COLUMN_HANDLE,
                        "expected": wanted,
                        "actual": got,
                    }
                )
    return found


def _option_violations(rows: list[list[str]], included: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同款所有行必须使用同一组选项定义与顺序，且不超过两组。"""
    found: list[dict[str, Any]] = []
    for entry in included:
        start, block = _block_of(rows, entry)
        wanted = [str(item) for item in list(entry.get("option_names") or [])]
        if len(wanted) > MAX_OPTION_GROUPS:
            found.append(
                {
                    "product_id": str(entry.get("product_id") or ""),
                    "reason": "冻结的选项维度超过本地 v1 契约支持的两组",
                    "option_names": wanted,
                }
            )
            continue
        for offset, row in enumerate(block):
            values = dict(zip(EXPORT_COLUMNS, row))
            names = [
                values.get(COLUMN_OPTION1_NAME, ""),
                values.get(COLUMN_OPTION2_NAME, ""),
            ]
            actual = [name for name in names if name]
            if actual != wanted:
                found.append(
                    {
                        "product_id": str(entry.get("product_id") or ""),
                        "row": start + offset + 1,
                        "expected": wanted,
                        "actual": actual,
                    }
                )
    return found


def _first_row_violations(
    rows: list[list[str]], included: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """首行标志：每款首行必须显式写 draft 与 false；后续行商品级列必须留空。"""
    found: list[dict[str, Any]] = []
    for entry in included:
        start, block = _block_of(rows, entry)
        for offset, row in enumerate(block):
            values = dict(zip(EXPORT_COLUMNS, row))
            if offset == 0:
                if values.get(COLUMN_STATUS, "") != STATUS_VALUE:
                    found.append(
                        {
                            "product_id": str(entry.get("product_id") or ""),
                            "row": start + 1,
                            "column": COLUMN_STATUS,
                            "reason": "首行必须显式写 draft",
                            "actual": values.get(COLUMN_STATUS, ""),
                        }
                    )
                if values.get(COLUMN_PUBLISHED, "") != PUBLISHED_VALUE:
                    found.append(
                        {
                            "product_id": str(entry.get("product_id") or ""),
                            "row": start + 1,
                            "column": COLUMN_PUBLISHED,
                            "reason": "首行必须显式写 false",
                            "actual": values.get(COLUMN_PUBLISHED, ""),
                        }
                    )
                if not values.get(COLUMN_TITLE, ""):
                    found.append(
                        {
                            "product_id": str(entry.get("product_id") or ""),
                            "row": start + 1,
                            "column": COLUMN_TITLE,
                            "reason": "首行必须有标题",
                        }
                    )
            else:
                for column in PRODUCT_LEVEL_COLUMNS:
                    if values.get(column, ""):
                        found.append(
                            {
                                "product_id": str(entry.get("product_id") or ""),
                                "row": start + offset + 1,
                                "column": column,
                                "reason": "同款后续行的商品级列必须留空",
                                "actual": values.get(column, ""),
                            }
                        )
    return found


def _approval_snapshot(product: dict[str, Any]) -> dict[str, Any]:
    """交付时关联**当时的**审批：只留可解释的绑定维度，不留任何敏感信息。"""
    approval = dict(product.get("approval") or {})
    return {
        "product_id": str(product.get("product_id") or ""),
        "listing_id": str(product.get("listing_id") or ""),
        "handle": str(product.get("handle") or ""),
        "binding": dict(product.get("binding") or {}),
        "approval": {
            "review_id": approval.get("review_id"),
            "revision_id": approval.get("revision_id"),
            "revision_version": approval.get("revision_version"),
            "decision": approval.get("decision"),
            "decision_label": approval.get("decision_label"),
            "approved": bool(approval.get("approved")),
            "approved_for_export": bool(approval.get("approved_for_export")),
            "actor": approval.get("actor"),
            "fact_revision": approval.get("fact_revision"),
            "listing_revision": approval.get("listing_revision"),
            "rule_set_version": approval.get("rule_set_version"),
            "rule_set_digest": approval.get("rule_set_digest"),
            "variant_set_digest": approval.get("variant_set_digest"),
            "price_digest": approval.get("price_digest"),
            "content_digest": approval.get("content_digest"),
            "context_digest": approval.get("context_digest"),
            "created_at": approval.get("created_at"),
        },
    }


def _frozen_targets(included: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "product_id": str(entry.get("product_id") or ""),
            "listing_id": str(entry.get("listing_id") or ""),
            "revision_id": entry.get("revision_id"),
            "revision_version": entry.get("revision_version"),
        }
        for entry in included
    ]


def _frozen_selection(included: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "product_id": str(entry.get("product_id") or ""),
            "sku_ids": [str(item) for item in list(entry.get("sku_ids") or [])],
        }
        for entry in included
    ]


_BINDING_DIMENSIONS: tuple[str, ...] = (
    "target_revision_id",
    "target_revision_version",
    "current_revision_id",
    "current_revision_version",
    "fact_revision",
    "listing_revision",
    "rule_set_version",
    "rule_set_digest",
    "variant_set_digest",
    "price_digest",
    "content_digest",
    "approval_context_digest",
    "variant_sku_ids",
    "eligible",
)


def _binding_drift(frozen: dict[str, Any], current: dict[str, Any]) -> list[dict[str, Any]]:
    drift: list[dict[str, Any]] = []
    for dimension in _BINDING_DIMENSIONS:
        want = frozen.get(dimension)
        got = current.get(dimension)
        if want != got:
            drift.append({"dimension": dimension, "frozen": want, "current": got})
    return drift


# --- 视图 ---------------------------------------------------------------


def _readback_view(record: dict[str, Any]) -> dict[str, Any]:
    """回读报告视图：只给检查项与摘要，**不含存储键、磁盘地址或任何外链**。"""
    return {
        "readback_id": record["readback_id"],
        "scope_id": record["scope_id"],
        "export_id": record["export_id"],
        "actor": record["actor"],
        "outcome": record["outcome"],
        "verified": record["outcome"] == "verified",
        "expected_digest": record["expected_digest"],
        "actual_digest": record.get("actual_digest"),
        "file_present": bool(record["file_present"]),
        "size_bytes": record.get("size_bytes"),
        "row_count": record.get("row_count"),
        "report": dict(record.get("report") or {}),
        "created_at": record.get("created_at"),
    }


def _download_view(record: dict[str, Any], current: bool | None) -> dict[str, Any]:
    """成功下载记录视图：关联当时的审批、事实、模板与文件摘要；不含任何磁盘地址。"""
    return {
        "download_id": record["download_id"],
        "scope_id": record["scope_id"],
        "export_id": record["export_id"],
        "readback_id": record["readback_id"],
        "actor": record["actor"],
        "status_label": record["status_label"],
        "state": EXPORTED_STATE if current else HISTORICAL_STATE,
        "state_label": STATE_LABELS[EXPORTED_STATE if current else HISTORICAL_STATE],
        "exported_current": bool(current),
        "current": bool(current),
        "template": {
            "version": record["template_version"],
            "columns": list(record["template_columns"]),
            "encoding": record["encoding"],
        },
        "file": {
            "digest": record["file_digest"],
            "size_bytes": int(record["file_size_bytes"]),
            "row_count": int(record["row_count"]),
            "encoding": record["encoding"],
            "local_private_volume": True,
            "readback_verified": bool(record["readback_verified"]),
            "download_available": bool(record["downloadable"]),
        },
        "included": list(record["included"]),
        "excluded": list(record["excluded"]),
        "approval_snapshot": list(record["approval_snapshot"]),
        "counts": {
            "products": int(record["product_count"]),
            "skus": int(record["sku_count"]),
            "rows": int(record["row_count"]),
            "excluded_products": len(record["excluded"]),
        },
        "readback_verified": bool(record["readback_verified"]),
        "download_available": bool(record["downloadable"]),
        "final_status_reached": True,
        "created_at": record.get("created_at"),
    }


def _delivery_view(
    export_record: dict[str, Any],
    download_record: dict[str, Any] | None,
    current: bool | None,
) -> dict[str, Any]:
    verified = download_record is not None
    return {
        "delivery_version": DELIVERY_VERSION,
        "capability": CAPABILITY,
        "mode": MODE,
        "model": REPLAY_MODEL_ID,
        "display_name": REPLAY_DISPLAY_NAME,
        "export_id": export_record["export_id"],
        "scope_id": export_record["scope_id"],
        "actor": export_record["actor"],
        "status": "delivered" if verified else "written",
        "status_label": FINAL_STATUS_LABEL if verified else draft_csv.DRAFT_WRITTEN_LABEL,
        "notices": _notices(),
        "preview_id": export_record["preview_id"],
        "preview_digest": export_record["preview_digest"],
        "selection_digest": export_record["selection_digest"],
        "template": {
            "version": export_record["template_version"],
            "columns": list(export_record["template_columns"]),
            "encoding": export_record["encoding"],
        },
        "included": list(export_record["included"]),
        "excluded": list(export_record["excluded"]),
        "counts": {
            "products": int(export_record["product_count"]),
            "skus": int(export_record["sku_count"]),
            "rows": int(export_record["row_count"]),
            "excluded_products": len(export_record["excluded"]),
        },
        "file": {
            "digest": export_record["file_digest"],
            "size_bytes": int(export_record["file_size_bytes"]),
            "row_count": int(export_record["row_count"]),
            "encoding": export_record["encoding"],
            "local_private_volume": True,
            "readback_verified": verified,
            "download_available": verified,
        },
        "readback_verified": verified,
        "download_available": verified,
        "final_status_reached": verified,
        "download_id": None if download_record is None else download_record["download_id"],
        "readback_id": None if download_record is None else download_record["readback_id"],
        "exported_current": bool(verified and current),
        "state": (
            EXPORTED_STATE
            if verified and current
            else (HISTORICAL_STATE if verified else None)
        ),
        "delivery": None if download_record is None else _download_view(download_record, current),
        "created_at": export_record.get("created_at"),
        "guarantees": _guarantees(),
    }


# --- 当前性判定（EXPORTED 只表示当前已批版本有成功记录） ----------------


def _current_bindings(
    *,
    scope_id: str,
    included: list[dict[str, Any]],
    claim_store: Any | None,
    revision_store: Any | None,
    review_store: Any | None,
    listing_source: Any | None,
) -> dict[str, dict[str, Any]] | None:
    """重新预检冻结目标，取回每款当前的绑定；无法解析时返回 ``None``。"""
    if not included:
        return {}
    outcome = local_preview.read_preview(
        scope_id=scope_id,
        targets=_frozen_targets(included),
        store=claim_store,
        revision_store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
    )
    if not outcome.succeeded:
        return None
    return {
        str(item["product_id"]): dict(item.get("binding") or {})
        for item in list(outcome.body.get("products") or [])
    }


def _is_current(
    included: list[dict[str, Any]], bindings: dict[str, dict[str, Any]] | None
) -> bool:
    if bindings is None:
        return False
    for entry in included:
        product_id = str(entry.get("product_id") or "")
        current = bindings.get(product_id)
        if current is None:
            return False
        if _binding_drift(dict(entry.get("binding") or {}), current):
            return False
    return True


# --- 回读交付 -----------------------------------------------------------


def _request_fingerprint(scope_id: str, export_id: str) -> str:
    return _digest_of({"scope_id": scope_id, "export_id": export_id, "operation": "readback"})


def _generate_readback_id() -> str:
    return f"rbk-{secrets.token_hex(16)}"


def _generate_download_id() -> str:
    return f"dwn-{secrets.token_hex(16)}"


def _recover_orphan(record: dict[str, Any], scope_id: str) -> tuple[bytes | None, str | None]:
    """按原导出 ID 恢复或隔离孤立文件。

    上一次改名后登记失败会留下「已改名但没有成功记录」的文件：摘要仍匹配就改回原路径
    （可安全重试），摘要不匹配就按原导出 ID 隔离，绝不提供下载。
    """
    storage_key = str(record["storage_key"])
    candidate = _candidate_path(storage_key)
    verified = _verified_path(storage_key)
    if candidate.exists():
        return None, None
    if not verified.exists():
        return None, None
    data = read_private_file(verified)
    if data is None:
        return None, "unreadable"
    if hashlib.sha256(data).hexdigest() != str(record["file_digest"]):
        try:
            atomic_rename(verified, _isolated_path(scope_id, str(record["export_id"])))
        except ExportFileError:
            return None, "isolated_failed"
        return None, "isolated"
    try:
        atomic_rename(verified, candidate)
    except ExportFileError:
        return None, "restore_failed"
    return data, "restored"


def _readback_report(
    *,
    checks: _Checks,
    expected_digest: str,
    actual_digest: str | None,
    file_present: bool,
    size_bytes: int | None,
    row_count: int | None,
    compared_cells: int,
    orphan_state: str | None,
    code: str | None = None,
    message: str | None = None,
    status_code: int | None = None,
) -> dict[str, Any]:
    return {
        "report_version": DELIVERY_VERSION,
        "checks": list(checks.items),
        "failed_checks": [item["check"] for item in checks.failed()],
        "passed": not checks.failed(),
        "code": code,
        "message": message,
        "status_code": status_code,
        "file": {
            "present": bool(file_present),
            "expected_digest": expected_digest,
            "actual_digest": actual_digest,
            "digest_match": actual_digest == expected_digest,
            "size_bytes": size_bytes,
        },
        "rows": {"count": row_count},
        "compared_cells": int(compared_cells),
        "orphan_state": orphan_state,
        "readback_checks": list(READBACK_CHECKS),
    }


def _fail_with_report(
    *,
    scope_id: str,
    export_id: str,
    idem_key: str,
    fingerprint: str,
    actor: str,
    code: str,
    message: str,
    status_code: int,
    checks: _Checks,
    expected_digest: str,
    actual_digest: str | None,
    file_present: bool,
    size_bytes: int | None,
    row_count: int | None,
    compared_cells: int,
    orphan_state: str | None,
    store: VerifiedDownloadStore,
    **extra: Any,
) -> DeliveryOutcome:
    """校验失败：登记一份失败回读报告（只追加），不提供下载。"""
    requires_new_preview = bool(extra.pop("requires_new_preview", False))
    report = _readback_report(
        checks=checks,
        expected_digest=expected_digest,
        actual_digest=actual_digest,
        file_present=file_present,
        size_bytes=size_bytes,
        row_count=row_count,
        compared_cells=compared_cells,
        orphan_state=orphan_state,
        code=code,
        message=message,
        status_code=status_code,
    )
    report["requires_new_preview"] = requires_new_preview
    record = {
        "readback_id": _generate_readback_id(),
        "scope_id": scope_id,
        "export_id": export_id,
        "idempotency_key": idem_key,
        "request_fingerprint": fingerprint,
        "actor": _text(actor, MAX_ID_LENGTH) or "admin",
        "outcome": "failed",
        "expected_digest": expected_digest,
        "actual_digest": actual_digest,
        "file_present": bool(file_present),
        "size_bytes": size_bytes,
        "row_count": row_count,
        "report": report,
    }
    try:
        store.commit({"readbacks": [record]})
    except (VerifiedDownloadStoreError, DownloadKeyTakenError):
        # 报告写不进去不影响「不提供下载」这条边界：没有成功记录就没有下载入口。
        LOGGER.error("verified download rejected: readback report could not be stored")
    outcome = _error(
        code,
        message,
        status_code,
        export_id=export_id,
        readback_report=report,
        failed_checks=report["failed_checks"],
        requires_new_preview=requires_new_preview,
        **extra,
    )
    return outcome


def _replayed_failure(record: dict[str, Any]) -> DeliveryOutcome:
    """同一幂等键重试：返回已登记的同一份失败结论，不新建任何记录、不动任何文件。"""
    report = dict(record.get("report") or {})
    outcome = _error(
        str(report.get("code") or REGISTRATION_FAILED_CODE),
        str(report.get("message") or "回读校验未通过：不提供下载。"),
        int(report.get("status_code") or 409),
        export_id=record["export_id"],
        readback_report=report,
        failed_checks=list(report.get("failed_checks") or []),
        requires_new_preview=bool(report.get("requires_new_preview")),
    )
    outcome.body["replayed"] = True
    outcome.body["readback_id"] = record["readback_id"]
    outcome.body["message"] = (
        f"{outcome.body['message']}（同一幂等键重试：返回原结论；修复后请换新的 Idempotency-Key 重试。）"
    )
    return outcome


def deliver(
    *,
    scope_id: str,
    export_id: Any,
    idempotency_key: Any,
    actor: str,
    download_store: VerifiedDownloadStore | None = None,
    export_store: Any | None = None,
    claim_store: Any | None = None,
    revision_store: Any | None = None,
    review_store: Any | None = None,
    listing_source: Any | None = None,
) -> DeliveryOutcome:
    """回读校验 → 交付前重查批准与版本 → 同卷原子改名 → 登记成功。

    顺序：幂等键查重 → 已有成功记录直接重放 → 读取 #32 记录 → 按原导出 ID 恢复或隔离
    孤立文件 → 重算文件摘要与大小 → 重新解析并核对表头与行数 → 重跑 #31 预检与选择闸门
    （内部复用 #30 的 ``_approval_currency``）→ 用 #32 的同一个渲染器重算期望行并逐列比对
    → 对回读内容重跑草稿、无图、公式与金额扫描 → 同卷原子改名 → 登记成功记录。

    任何一步失败都不提供下载；改名后登记失败时按原导出 ID 恢复孤立文件。
    """
    active_store = _resolve_store(download_store)
    active_exports = draft_csv._resolve_store(export_store)
    active_listings = claim_review._resolve_listing_source(listing_source)

    identifier = _text(export_id, MAX_ID_LENGTH)
    if not identifier or not EXPORT_ID_PATTERN.fullmatch(identifier):
        return _error(EXPORT_NOT_FOUND_CODE, "指定的导出不存在", 404)

    idem_key = _text(idempotency_key, MAX_IDEMPOTENCY_KEY_LENGTH)
    if not idem_key:
        return _error(
            IDEMPOTENCY_KEY_REQUIRED_CODE, "回读校验必须携带 Idempotency-Key 请求头", 400
        )

    fingerprint = _request_fingerprint(scope_id, identifier)

    # 同键重试：返回已登记的同一个结果，不写任何新记录、不动任何文件。
    try:
        existing = active_store.find_download_by_key(scope_id, idem_key)
    except VerifiedDownloadStoreError:
        LOGGER.error("verified download rejected: storage unavailable")
        return _error(STORAGE_UNAVAILABLE_CODE, "回读记录存储暂不可用；未产生任何成功记录", 503)
    if existing is not None:
        if existing["request_fingerprint"] != fingerprint:
            return _error(
                IDEMPOTENCY_CONFLICT_CODE,
                "相同 Idempotency-Key 的请求体与首次请求不一致",
                409,
            )
        return _replayed(existing)

    # 同一幂等键已经登记过一份回读报告：直接重放原结论（成功或失败），不重复校验。
    try:
        previous = active_store.find_readback_by_key(scope_id, idem_key)
    except VerifiedDownloadStoreError:
        LOGGER.error("verified download rejected: storage unavailable")
        return _error(STORAGE_UNAVAILABLE_CODE, "回读记录存储暂不可用；未产生任何成功记录", 503)
    if previous is not None:
        if previous["request_fingerprint"] != fingerprint:
            return _error(
                IDEMPOTENCY_CONFLICT_CODE,
                "相同 Idempotency-Key 的请求体与首次请求不一致",
                409,
            )
        if previous["outcome"] == "verified":
            try:
                stored_success = active_store.find_download(scope_id, identifier)
            except VerifiedDownloadStoreError:
                return _error(
                    STORAGE_UNAVAILABLE_CODE, "回读记录存储暂不可用；未产生任何成功记录", 503
                )
            if stored_success is not None:
                return _replayed(stored_success)
        return _replayed_failure(previous)

    # 该导出已经有成功记录：换键重试也只返回同一个成功记录，不产生重复成功记录。
    try:
        registered = active_store.find_download(scope_id, identifier)
    except VerifiedDownloadStoreError:
        LOGGER.error("verified download rejected: storage unavailable")
        return _error(STORAGE_UNAVAILABLE_CODE, "回读记录存储暂不可用；未产生任何成功记录", 503)
    if registered is not None:
        return _replayed(registered)

    try:
        record = active_exports.find_export(scope_id, identifier)
    except draft_csv.DraftCsvStoreError:
        LOGGER.error("verified download rejected: export storage unavailable")
        return _error(STORAGE_UNAVAILABLE_CODE, "导出记录存储暂不可用；未产生任何成功记录", 503)
    if record is None:
        return _error(EXPORT_NOT_FOUND_CODE, "指定的导出不存在", 404)

    storage_key = str(record["storage_key"])
    if not STORAGE_KEY_PATTERN.fullmatch(storage_key):
        return _error(EXPORT_NOT_FOUND_CODE, "指定的导出不存在", 404)

    included = [dict(item) for item in list(record.get("included") or [])]
    expected_digest = str(record["file_digest"])
    expected_size = int(record["file_size_bytes"])
    expected_rows = int(record["row_count"])

    checks = _Checks()
    compared_cells = 0
    actual_digest: str | None = None
    size_bytes: int | None = None
    row_count: int | None = None
    file_present = False
    orphan_state: str | None = None

    # 上一次改名后登记失败留下的孤立文件：按原导出 ID 核验后恢复或隔离。
    recovered, orphan_state = _recover_orphan(record, scope_id)
    if orphan_state in {"isolated", "isolated_failed", "restore_failed", "unreadable"}:
        checks.add(
            CHECK_FILE_PRESENT,
            RULE_LOCAL_ONLY,
            False,
            "已改名的孤立文件无法按原导出 ID 恢复：已隔离，不提供下载。",
            [{"orphan_state": orphan_state}],
        )
        return _fail_with_report(
            scope_id=scope_id,
            export_id=identifier,
            idem_key=idem_key,
            fingerprint=fingerprint,
            actor=actor,
            code=FILE_MISSING_CODE,
            message="导出文件缺失，且孤立文件无法按原导出 ID 恢复：已隔离，不提供下载。",
            status_code=409,
            checks=checks,
            expected_digest=expected_digest,
            actual_digest=None,
            file_present=False,
            size_bytes=None,
            row_count=None,
            compared_cells=0,
            orphan_state=orphan_state,
            store=active_store,
        )

    data = recovered if recovered is not None else read_private_file(_candidate_path(storage_key))
    if data is None:
        checks.add(
            CHECK_FILE_PRESENT,
            RULE_LOCAL_ONLY,
            False,
            "本地私有卷上找不到这次导出的文件：缺件不提供下载。",
            [],
        )
        return _fail_with_report(
            scope_id=scope_id,
            export_id=identifier,
            idem_key=idem_key,
            fingerprint=fingerprint,
            actor=actor,
            code=FILE_MISSING_CODE,
            message="导出文件缺失：不提供下载，请重新导出。",
            status_code=409,
            checks=checks,
            expected_digest=expected_digest,
            actual_digest=None,
            file_present=False,
            size_bytes=None,
            row_count=None,
            compared_cells=0,
            orphan_state=orphan_state,
            store=active_store,
        )

    file_present = True
    size_bytes = len(data)
    actual_digest = hashlib.sha256(data).hexdigest()
    checks.add(CHECK_FILE_PRESENT, RULE_LOCAL_ONLY, True, "导出文件在本地私有卷上可读。", [])

    if actual_digest != expected_digest:
        checks.add(
            CHECK_DIGEST,
            RULE_LOCAL_ONLY,
            False,
            "重新计算的文件摘要与导出记录登记的摘要不一致。",
            [{"expected": expected_digest, "actual": actual_digest}],
        )
        return _fail_with_report(
            scope_id=scope_id,
            export_id=identifier,
            idem_key=idem_key,
            fingerprint=fingerprint,
            actor=actor,
            code=DIGEST_MISMATCH_CODE,
            message="文件摘要与登记摘要不符：不提供下载，请重新导出。",
            status_code=409,
            checks=checks,
            expected_digest=expected_digest,
            actual_digest=actual_digest,
            file_present=True,
            size_bytes=size_bytes,
            row_count=None,
            compared_cells=0,
            orphan_state=orphan_state,
            store=active_store,
        )
    checks.add(CHECK_DIGEST, RULE_LOCAL_ONLY, True, "重新计算的文件摘要与登记摘要一致。", [])

    if size_bytes != expected_size:
        checks.add(
            CHECK_SIZE,
            RULE_LOCAL_ONLY,
            False,
            "文件字节数与导出记录登记的字节数不一致。",
            [{"expected": expected_size, "actual": size_bytes}],
        )
        return _fail_with_report(
            scope_id=scope_id,
            export_id=identifier,
            idem_key=idem_key,
            fingerprint=fingerprint,
            actor=actor,
            code=SIZE_MISMATCH_CODE,
            message="文件大小与登记大小不符：不提供下载，请重新导出。",
            status_code=409,
            checks=checks,
            expected_digest=expected_digest,
            actual_digest=actual_digest,
            file_present=True,
            size_bytes=size_bytes,
            row_count=None,
            compared_cells=0,
            orphan_state=orphan_state,
            store=active_store,
        )
    checks.add(CHECK_SIZE, RULE_LOCAL_ONLY, True, "文件字节数与登记字节数一致。", [])

    try:
        parsed = draft_csv.parse_csv(data)
    except (UnicodeDecodeError, ValueError, csv.Error):
        parsed = []
    if not parsed:
        checks.add(
            CHECK_TEMPLATE,
            RULE_CSV_IDENTITY,
            False,
            "回读内容无法按本地 CSV 方言解析。",
            [],
        )
        return _fail_with_report(
            scope_id=scope_id,
            export_id=identifier,
            idem_key=idem_key,
            fingerprint=fingerprint,
            actor=actor,
            code=TEMPLATE_MISMATCH_CODE,
            message="回读内容无法解析：不提供下载，请重新导出。",
            status_code=409,
            checks=checks,
            expected_digest=expected_digest,
            actual_digest=actual_digest,
            file_present=True,
            size_bytes=size_bytes,
            row_count=None,
            compared_cells=0,
            orphan_state=orphan_state,
            store=active_store,
        )

    header = list(parsed[0])
    actual_rows = [list(row) for row in parsed[1:]]
    row_count = len(actual_rows)

    if tuple(header) != EXPORT_COLUMNS or header != list(record["template_columns"]):
        checks.add(
            CHECK_TEMPLATE,
            RULE_CSV_IDENTITY,
            False,
            "回读表头与本地 v1 的 11 列顺序不一致。",
            [
                {
                    "expected": list(EXPORT_COLUMNS),
                    "actual": header,
                    "registered": list(record["template_columns"]),
                }
            ],
        )
        return _fail_with_report(
            scope_id=scope_id,
            export_id=identifier,
            idem_key=idem_key,
            fingerprint=fingerprint,
            actor=actor,
            code=TEMPLATE_MISMATCH_CODE,
            message="回读表头与登记模板不一致：不提供下载，请重新导出。",
            status_code=409,
            checks=checks,
            expected_digest=expected_digest,
            actual_digest=actual_digest,
            file_present=True,
            size_bytes=size_bytes,
            row_count=row_count,
            compared_cells=0,
            orphan_state=orphan_state,
            store=active_store,
        )
    checks.add(CHECK_TEMPLATE, RULE_CSV_IDENTITY, True, "回读表头与本地 v1 的 11 列顺序一致。", [])

    if row_count != expected_rows:
        checks.add(
            CHECK_ROW_COUNT,
            RULE_CSV_IDENTITY,
            False,
            "回读行数与导出记录登记的行数不一致。",
            [{"expected": expected_rows, "actual": row_count}],
        )
        return _fail_with_report(
            scope_id=scope_id,
            export_id=identifier,
            idem_key=idem_key,
            fingerprint=fingerprint,
            actor=actor,
            code=ROW_COUNT_MISMATCH_CODE,
            message="回读行数与登记行数不符：不提供下载，请重新导出。",
            status_code=409,
            checks=checks,
            expected_digest=expected_digest,
            actual_digest=actual_digest,
            file_present=True,
            size_bytes=size_bytes,
            row_count=row_count,
            compared_cells=0,
            orphan_state=orphan_state,
            store=active_store,
        )
    checks.add(CHECK_ROW_COUNT, RULE_CSV_IDENTITY, True, "回读行数与登记行数一致。", [])

    # --- 交付前重查批准与版本（复用 #30 的 _approval_currency 七维判定） ---
    targets = _frozen_targets(included)
    selection = _frozen_selection(included)
    try:
        fresh = local_preview.read_preview(
            scope_id=scope_id,
            targets=targets,
            store=claim_store,
            revision_store=revision_store,
            review_store=review_store,
            listing_source=listing_source,
        )
    except Exception as exc:  # noqa: BLE001 - 上下文读不到一律按过期处理
        LOGGER.warning("verified download rejected: context unreadable (%s)", type(exc).__name__)
        fresh = None

    if fresh is None or not fresh.succeeded:
        checks.add(
            CHECK_APPROVAL,
            RULE_REVIEW_CURRENT,
            False,
            "冻结的目标版本已无法解析：必须重新预检。",
            [{"gate_code": None if fresh is None else fresh.body.get("code")}],
        )
        return _fail_with_report(
            scope_id=scope_id,
            export_id=identifier,
            idem_key=idem_key,
            fingerprint=fingerprint,
            actor=actor,
            code=APPROVAL_STALE_CODE,
            message="交付前重查失败：目标版本或上下文已变化，必须重新预检。",
            status_code=409,
            checks=checks,
            expected_digest=expected_digest,
            actual_digest=actual_digest,
            file_present=True,
            size_bytes=size_bytes,
            row_count=row_count,
            compared_cells=0,
            orphan_state=orphan_state,
            store=active_store,
            requires_new_preview=True,
        )

    preview = fresh.body
    products_by_id = {
        str(item["product_id"]): item for item in list(preview.get("products") or [])
    }
    drift: list[dict[str, Any]] = []
    for entry in included:
        product_id = str(entry.get("product_id") or "")
        product = products_by_id.get(product_id)
        if product is None:
            drift.append({"product_id": product_id, "dimension": "product", "reason": "商品已不在预检范围"})
            continue
        currency = product.get("approval_currency")
        if not bool(product.get("eligible")):
            drift.append(
                {
                    "product_id": product_id,
                    "dimension": "eligible",
                    "reason": "该商品当前不再合格",
                    "blocking_sources": list(product.get("blocking_sources") or []),
                }
            )
        if currency is None or not bool(currency.get("current")):
            drift.append(
                {
                    "product_id": product_id,
                    "dimension": "approval_currency",
                    "reason": "既有批准绑定的上下文已变化",
                    "drift": list((currency or {}).get("drift") or []),
                }
            )
        approval = product.get("approval")
        if approval is None or not bool(approval.get("approved")):
            drift.append(
                {
                    "product_id": product_id,
                    "dimension": "approval",
                    "reason": "这一版当前没有生效的人工批准",
                }
            )
        for item in _binding_drift(
            dict(entry.get("binding") or {}), dict(product.get("binding") or {})
        ):
            drift.append({"product_id": product_id, **item})

    if drift:
        checks.add(
            CHECK_APPROVAL,
            RULE_REVIEW_CURRENT,
            False,
            "交付前重查：批准、事实、规则、变体或价格任一维度已变化，必须重新预检。",
            drift,
        )
        return _fail_with_report(
            scope_id=scope_id,
            export_id=identifier,
            idem_key=idem_key,
            fingerprint=fingerprint,
            actor=actor,
            code=APPROVAL_STALE_CODE,
            message="交付前重查失败：批准或版本已变化，必须重新预检并重新导出。",
            status_code=409,
            checks=checks,
            expected_digest=expected_digest,
            actual_digest=actual_digest,
            file_present=True,
            size_bytes=size_bytes,
            row_count=row_count,
            compared_cells=0,
            orphan_state=orphan_state,
            store=active_store,
            requires_new_preview=True,
            drift=drift[:MAX_REPORT_ITEMS],
        )

    # 再跑一次 #31 的选择闸门：空集、漏变体、非法范围、未确认无图一律拒绝。
    try:
        gate = local_preview.verify_selection(
            scope_id=scope_id,
            targets=targets,
            preview_id=str(preview["preview_id"]),
            preview_digest=str(preview["preview_digest"]),
            selection=selection,
            ack_no_images=True,
            store=claim_store,
            revision_store=revision_store,
            review_store=review_store,
            listing_source=listing_source,
        )
    except Exception as exc:  # noqa: BLE001 - 闸门读不到一律按过期处理
        LOGGER.warning("verified download rejected: gate unreadable (%s)", type(exc).__name__)
        gate = None

    if gate is None or not gate.succeeded:
        checks.add(
            CHECK_APPROVAL,
            RULE_REVIEW_CURRENT,
            False,
            "冻结的选择集合已无法通过当前的整款闸门：必须重新预检。",
            [{"gate_code": None if gate is None else gate.body.get("code")}],
        )
        return _fail_with_report(
            scope_id=scope_id,
            export_id=identifier,
            idem_key=idem_key,
            fingerprint=fingerprint,
            actor=actor,
            code=APPROVAL_STALE_CODE,
            message="交付前重查失败：选择集合已不满足当前闸门，必须重新预检。",
            status_code=409,
            checks=checks,
            expected_digest=expected_digest,
            actual_digest=actual_digest,
            file_present=True,
            size_bytes=size_bytes,
            row_count=row_count,
            compared_cells=0,
            orphan_state=orphan_state,
            store=active_store,
            requires_new_preview=True,
        )
    checks.add(
        CHECK_APPROVAL,
        RULE_REVIEW_CURRENT,
        True,
        "交付前重查通过：批准、事实、规则、变体与价格七个维度均未漂移。",
        [],
    )

    # --- 用 #32 的同一个渲染器重算期望行，与回读行逐列比对 ---------------
    expected, rebuilt, failure = draft_csv._build_rows(
        scope_id=scope_id,
        preview=preview,
        selection=gate.body["selection"],
        listing_source=active_listings,
    )
    if failure is not None:
        checks.add(
            CHECK_CONTENT,
            RULE_CSV_IDENTITY,
            False,
            "按当前上下文重算期望行失败：必须重新预检。",
            [{"gate_code": failure.body.get("code")}],
        )
        return _fail_with_report(
            scope_id=scope_id,
            export_id=identifier,
            idem_key=idem_key,
            fingerprint=fingerprint,
            actor=actor,
            code=APPROVAL_STALE_CODE,
            message="交付前重查失败：当前上下文已无法重算同一份内容，必须重新预检。",
            status_code=409,
            checks=checks,
            expected_digest=expected_digest,
            actual_digest=actual_digest,
            file_present=True,
            size_bytes=size_bytes,
            row_count=row_count,
            compared_cells=0,
            orphan_state=orphan_state,
            store=active_store,
            requires_new_preview=True,
        )

    compared_cells = len(expected) * len(EXPORT_COLUMNS)

    content_problems = _column_mismatches(expected, actual_rows, included, CONTENT_COLUMNS)
    if content_problems:
        checks.add(
            CHECK_CONTENT,
            RULE_CSV_IDENTITY,
            False,
            "回读的标题或正文与当前上下文重算的冻结内容不一致。",
            content_problems,
        )
        return _fail_with_report(
            scope_id=scope_id,
            export_id=identifier,
            idem_key=idem_key,
            fingerprint=fingerprint,
            actor=actor,
            code=CONTENT_MISMATCH_CODE,
            message="回读内容与冻结内容不一致：不提供下载，请重新预检并重新导出。",
            status_code=409,
            checks=checks,
            expected_digest=expected_digest,
            actual_digest=actual_digest,
            file_present=True,
            size_bytes=size_bytes,
            row_count=row_count,
            compared_cells=compared_cells,
            orphan_state=orphan_state,
            store=active_store,
            requires_new_preview=True,
            field_errors=content_problems[:MAX_REPORT_ITEMS],
        )
    checks.add(CHECK_CONTENT, RULE_CSV_IDENTITY, True, "回读的标题与正文逐列一致。", [])

    option_problems = _option_violations(actual_rows, included) + _column_mismatches(
        expected, actual_rows, included, OPTION_COLUMNS
    )
    if option_problems:
        checks.add(
            CHECK_OPTIONS,
            RULE_CSV_IDENTITY,
            False,
            "回读的选项定义或取值与冻结内容不一致。",
            option_problems,
        )
        return _fail_with_report(
            scope_id=scope_id,
            export_id=identifier,
            idem_key=idem_key,
            fingerprint=fingerprint,
            actor=actor,
            code=OPTION_MISMATCH_CODE,
            message="回读选项与冻结内容不一致：不提供下载，请重新预检并重新导出。",
            status_code=409,
            checks=checks,
            expected_digest=expected_digest,
            actual_digest=actual_digest,
            file_present=True,
            size_bytes=size_bytes,
            row_count=row_count,
            compared_cells=compared_cells,
            orphan_state=orphan_state,
            store=active_store,
            requires_new_preview=True,
            field_errors=option_problems[:MAX_REPORT_ITEMS],
        )
    checks.add(CHECK_OPTIONS, RULE_CSV_IDENTITY, True, "回读的选项定义与取值逐列一致。", [])

    sku_problems = _sku_violations(actual_rows, included)
    if sku_problems:
        checks.add(
            CHECK_SKUS,
            RULE_CSV_IDENTITY,
            False,
            "回读的 SKU 序列与冻结的 SKU 序列不一致。",
            sku_problems,
        )
        return _fail_with_report(
            scope_id=scope_id,
            export_id=identifier,
            idem_key=idem_key,
            fingerprint=fingerprint,
            actor=actor,
            code=SKU_MISMATCH_CODE,
            message="回读 SKU 与冻结集合不一致：不提供下载，请重新预检并重新导出。",
            status_code=409,
            checks=checks,
            expected_digest=expected_digest,
            actual_digest=actual_digest,
            file_present=True,
            size_bytes=size_bytes,
            row_count=row_count,
            compared_cells=compared_cells,
            orphan_state=orphan_state,
            store=active_store,
            requires_new_preview=True,
            field_errors=sku_problems[:MAX_REPORT_ITEMS],
        )
    checks.add(CHECK_SKUS, RULE_CSV_IDENTITY, True, "回读的 SKU 序列逐行一致。", [])

    amount_problems = _price_violations(actual_rows, included) + _column_mismatches(
        expected, actual_rows, included, (COLUMN_PRICE,)
    )
    if amount_problems:
        checks.add(
            CHECK_AMOUNTS,
            RULE_PRICE_REQUIRED,
            False,
            "回读的金额与人工确认的美元金额不一致，或不是合法的十进制金额。",
            amount_problems,
        )
        return _fail_with_report(
            scope_id=scope_id,
            export_id=identifier,
            idem_key=idem_key,
            fingerprint=fingerprint,
            actor=actor,
            code=PRICE_VIOLATION_CODE,
            message="回读金额与冻结金额不一致：不提供下载，请重新预检并重新导出。",
            status_code=409,
            checks=checks,
            expected_digest=expected_digest,
            actual_digest=actual_digest,
            file_present=True,
            size_bytes=size_bytes,
            row_count=row_count,
            compared_cells=compared_cells,
            orphan_state=orphan_state,
            store=active_store,
            requires_new_preview=True,
            field_errors=amount_problems[:MAX_REPORT_ITEMS],
        )
    checks.add(CHECK_AMOUNTS, RULE_PRICE_REQUIRED, True, "回读的金额逐行一致。", [])

    handle_problems = _handle_violations(actual_rows, included)
    if handle_problems:
        checks.add(
            CHECK_HANDLE,
            RULE_CSV_IDENTITY,
            False,
            "回读的 URL handle 与冻结的 handle 不一致，或不是稳定句柄。",
            handle_problems,
        )
        return _fail_with_report(
            scope_id=scope_id,
            export_id=identifier,
            idem_key=idem_key,
            fingerprint=fingerprint,
            actor=actor,
            code=HANDLE_MISMATCH_CODE,
            message="回读 handle 与冻结内容不一致：不提供下载，请重新预检并重新导出。",
            status_code=409,
            checks=checks,
            expected_digest=expected_digest,
            actual_digest=actual_digest,
            file_present=True,
            size_bytes=size_bytes,
            row_count=row_count,
            compared_cells=compared_cells,
            orphan_state=orphan_state,
            store=active_store,
            requires_new_preview=True,
            field_errors=handle_problems[:MAX_REPORT_ITEMS],
        )
    checks.add(CHECK_HANDLE, RULE_CSV_IDENTITY, True, "回读的 handle 逐行一致。", [])

    first_row_problems = _first_row_violations(actual_rows, included)
    if first_row_problems:
        checks.add(
            CHECK_FIRST_ROW,
            RULE_CSV_DRAFT,
            False,
            "回读的首行草稿标志不满足契约：首行必须显式 draft 与 false。",
            first_row_problems,
        )
        return _fail_with_report(
            scope_id=scope_id,
            export_id=identifier,
            idem_key=idem_key,
            fingerprint=fingerprint,
            actor=actor,
            code=FIRST_ROW_VIOLATION_CODE,
            message="回读首行草稿标志不符：不提供下载，请重新预检并重新导出。",
            status_code=409,
            checks=checks,
            expected_digest=expected_digest,
            actual_digest=actual_digest,
            file_present=True,
            size_bytes=size_bytes,
            row_count=row_count,
            compared_cells=compared_cells,
            orphan_state=orphan_state,
            store=active_store,
            requires_new_preview=True,
            field_errors=first_row_problems[:MAX_REPORT_ITEMS],
        )
    checks.add(CHECK_FIRST_ROW, RULE_CSV_DRAFT, True, "回读的首行草稿标志符合契约。", [])

    draft_problems = draft_csv._draft_violations(actual_rows, rebuilt)
    formula_problems = draft_csv._formula_violations(actual_rows, rebuilt)
    local_only_problems = draft_csv._local_only_violations(actual_rows, rebuilt)
    column_problems = draft_csv._column_violations()
    no_image_problems = local_only_problems + column_problems
    if draft_problems or formula_problems or no_image_problems:
        checks.add(
            CHECK_NO_IMAGE,
            RULE_LOCAL_ONLY,
            False,
            "回读内容命中无图限制、草稿字段或公式风险：已定位，不提供下载。",
            no_image_problems + draft_problems + formula_problems,
        )
        code = LOCAL_ONLY_VIOLATION_CODE
        if not no_image_problems:
            code = FORMULA_RISK_CODE if formula_problems else DRAFT_VIOLATION_CODE
        return _fail_with_report(
            scope_id=scope_id,
            export_id=identifier,
            idem_key=idem_key,
            fingerprint=fingerprint,
            actor=actor,
            code=code,
            message="回读内容违反无图草稿契约：不提供下载，请重新预检并重新导出。",
            status_code=409,
            checks=checks,
            expected_digest=expected_digest,
            actual_digest=actual_digest,
            file_present=True,
            size_bytes=size_bytes,
            row_count=row_count,
            compared_cells=compared_cells,
            orphan_state=orphan_state,
            store=active_store,
            requires_new_preview=True,
            field_errors=(no_image_problems + draft_problems + formula_problems)[:MAX_REPORT_ITEMS],
        )
    checks.add(
        CHECK_NO_IMAGE,
        RULE_LOCAL_ONLY,
        True,
        "回读内容没有图像列、本地路径、图链、私有链接、报价或库存。",
        [],
    )

    # --- 同卷原子改名 ---------------------------------------------------
    candidate = _candidate_path(storage_key)
    verified = _verified_path(storage_key)
    try:
        atomic_rename(candidate, verified)
    except ExportFileError:
        LOGGER.error("verified download rejected: atomic rename failed")
        checks.add(
            CHECK_RENAME,
            RULE_LOCAL_ONLY,
            False,
            "同卷原子改名失败：未产生成功回执，也没有可下载的残片。",
            [],
        )
        return _fail_with_report(
            scope_id=scope_id,
            export_id=identifier,
            idem_key=idem_key,
            fingerprint=fingerprint,
            actor=actor,
            code=REGISTRATION_FAILED_CODE,
            message="同卷原子改名失败：未产生成功回执；可安全重试。",
            status_code=503,
            checks=checks,
            expected_digest=expected_digest,
            actual_digest=actual_digest,
            file_present=True,
            size_bytes=size_bytes,
            row_count=row_count,
            compared_cells=compared_cells,
            orphan_state="rename_failed",
            store=active_store,
        )

    # --- 登记成功 -------------------------------------------------------
    checks.add(
        CHECK_RENAME,
        RULE_LOCAL_ONLY,
        True,
        "同卷原子改名完成：临时路径与目标路径都在导出目录内。",
        [],
    )
    readback_id = _generate_readback_id()
    download_id = _generate_download_id()
    report = _readback_report(
        checks=checks,
        expected_digest=expected_digest,
        actual_digest=actual_digest,
        file_present=True,
        size_bytes=size_bytes,
        row_count=row_count,
        compared_cells=compared_cells,
        orphan_state=orphan_state,
    )
    readback_record = {
        "readback_id": readback_id,
        "scope_id": scope_id,
        "export_id": identifier,
        "idempotency_key": idem_key,
        "request_fingerprint": fingerprint,
        "actor": _text(actor, MAX_ID_LENGTH) or "admin",
        "outcome": "verified",
        "expected_digest": expected_digest,
        "actual_digest": actual_digest,
        "file_present": True,
        "size_bytes": size_bytes,
        "row_count": row_count,
        "report": report,
    }
    download_record = {
        "download_id": download_id,
        "scope_id": scope_id,
        "export_id": identifier,
        "readback_id": readback_id,
        "idempotency_key": idem_key,
        "request_fingerprint": fingerprint,
        "actor": _text(actor, MAX_ID_LENGTH) or "admin",
        "file_digest": expected_digest,
        "file_size_bytes": expected_size,
        "storage_key": storage_key,
        "encoding": str(record.get("encoding") or CSV_ENCODING),
        "template_version": str(record["template_version"]),
        "template_columns": list(record["template_columns"]),
        "included": included,
        "excluded": list(record.get("excluded") or []),
        "approval_snapshot": [
            _approval_snapshot(products_by_id[str(entry.get("product_id") or "")])
            for entry in included
            if str(entry.get("product_id") or "") in products_by_id
        ],
        "product_count": int(record["product_count"]),
        "sku_count": int(record["sku_count"]),
        "row_count": expected_rows,
        "status_label": FINAL_STATUS_LABEL,
        # 只有回读真的通过、且由人工 admin 会话触发时才会写这两个标志。
        "readback_verified": True,
        "downloadable": True,
    }

    try:
        active_store.commit({"readbacks": [readback_record], "downloads": [download_record]})
    except (VerifiedDownloadStoreError, DownloadKeyTakenError):
        LOGGER.error("verified download rejected: registration failed after rename")
        _restore_or_isolate(verified, candidate, scope_id, identifier)
        return _error(
            REGISTRATION_FAILED_CODE,
            "改名后登记失败：未产生成功回执，孤立文件已按原导出 ID 恢复；可安全重试。",
            503,
            export_id=identifier,
            orphan_state="restored",
            readback_report=report,
        )

    # 响应体用从存储读回的记录，不用刚构造的字典。
    try:
        stored = active_store.find_download(scope_id, identifier)
    except VerifiedDownloadStoreError:
        LOGGER.error("verified download rejected: storage unavailable after commit")
        _restore_or_isolate(verified, candidate, scope_id, identifier)
        return _error(
            REGISTRATION_FAILED_CODE,
            "登记后读取失败：未产生成功回执，孤立文件已按原导出 ID 恢复；可安全重试。",
            503,
            export_id=identifier,
            orphan_state="restored",
        )
    if stored is None:  # pragma: no cover - 提交成功后必然读得到
        _restore_or_isolate(verified, candidate, scope_id, identifier)
        return _error(
            REGISTRATION_FAILED_CODE,
            "登记后读取不到成功记录：未产生成功回执，孤立文件已按原导出 ID 恢复。",
            503,
            export_id=identifier,
            orphan_state="restored",
        )

    body = _delivery_view(record, stored, True)
    body["readback_report"] = report
    body["replayed"] = False
    body["message"] = (
        "本地校验通过 · 无图草稿：回读逐列一致，交付前重查通过，同卷原子改名并登记成功。"
    )
    return DeliveryOutcome(201, body, True)


def _restore_or_isolate(
    verified: Path, candidate: Path, scope_id: str, export_id: str
) -> str:
    """改名后登记失败：优先按原导出 ID 恢复回原路径，恢复不了就隔离。"""
    try:
        atomic_rename(verified, candidate)
        return "restored"
    except ExportFileError:
        pass
    try:
        atomic_rename(verified, _isolated_path(scope_id, export_id))
        return "isolated"
    except ExportFileError:
        return "unresolved"


def _replayed(record: dict[str, Any]) -> DeliveryOutcome:
    body = _download_view(record, True)
    body["delivery_version"] = DELIVERY_VERSION
    body["capability"] = CAPABILITY
    body["mode"] = MODE
    body["model"] = REPLAY_MODEL_ID
    body["display_name"] = REPLAY_DISPLAY_NAME
    body["notices"] = _notices()
    body["guarantees"] = _guarantees()
    body["replayed"] = True
    body["message"] = "该导出已有成功记录：返回同一个成功记录，未新建任何记录，也未重复登记。"
    return DeliveryOutcome(200, body, True)


# --- 只读：回读报告与历史 -----------------------------------------------


def read_readback(
    *,
    scope_id: str,
    export_id: Any,
    limit: Any = DEFAULT_LIST_LIMIT,
    download_store: VerifiedDownloadStore | None = None,
    export_store: Any | None = None,
    claim_store: Any | None = None,
    revision_store: Any | None = None,
    review_store: Any | None = None,
    listing_source: Any | None = None,
) -> DeliveryOutcome:
    """单条导出的回读报告、排除原因与交付状态；只读，不推进任何状态。"""
    active_store = _resolve_store(download_store)
    active_exports = draft_csv._resolve_store(export_store)
    identifier = _text(export_id, MAX_ID_LENGTH)
    if not identifier or not EXPORT_ID_PATTERN.fullmatch(identifier):
        return _error(EXPORT_NOT_FOUND_CODE, "指定的导出不存在", 404)
    try:
        bounded = int(limit) if limit is not None else DEFAULT_LIST_LIMIT
    except (TypeError, ValueError):
        return _error(INVALID_QUERY_CODE, "查询参数不合法", 422)
    if bounded < 1 or bounded > MAX_LIST_LIMIT:
        return _error(INVALID_QUERY_CODE, "查询参数不合法", 422)

    try:
        record = active_exports.find_export(scope_id, identifier)
    except draft_csv.DraftCsvStoreError:
        LOGGER.error("verified download rejected: export storage unavailable")
        return _error(STORAGE_UNAVAILABLE_CODE, "导出记录存储暂不可用", 503)
    if record is None:
        return _error(EXPORT_NOT_FOUND_CODE, "指定的导出不存在", 404)

    try:
        reports = active_store.list_readbacks(scope_id, identifier, bounded)
        stored = active_store.find_download(scope_id, identifier)
    except VerifiedDownloadStoreError:
        LOGGER.error("verified download rejected: storage unavailable")
        return _error(STORAGE_UNAVAILABLE_CODE, "回读记录存储暂不可用", 503)

    current: bool | None = None
    if stored is not None:
        try:
            bindings = _current_bindings(
                scope_id=scope_id,
                included=list(stored["included"]),
                claim_store=claim_store,
                revision_store=revision_store,
                review_store=review_store,
                listing_source=listing_source,
            )
            current = _is_current(list(stored["included"]), bindings)
        except Exception:  # noqa: BLE001 - 当前性只是展示标志，读不到按历史版本处理
            current = False

    body = _delivery_view(record, stored, current)
    body["readbacks"] = [_readback_view(item) for item in reports]
    body["latest_readback"] = _readback_view(reports[0]) if reports else None
    body["message"] = (
        "回读报告与交付状态（只读）；未通过回读校验前不提供下载入口。"
    )
    return DeliveryOutcome(200, body, True)


def list_downloads(
    *,
    scope_id: str,
    limit: Any = DEFAULT_LIST_LIMIT,
    download_store: VerifiedDownloadStore | None = None,
    claim_store: Any | None = None,
    revision_store: Any | None = None,
    review_store: Any | None = None,
    listing_source: Any | None = None,
) -> DeliveryOutcome:
    """成功下载历史：每条关联当时的审批、事实、模板与文件摘要；只读。"""
    active_store = _resolve_store(download_store)
    try:
        bounded = int(limit) if limit is not None else DEFAULT_LIST_LIMIT
    except (TypeError, ValueError):
        return _error(INVALID_QUERY_CODE, "查询参数不合法", 422)
    if bounded < 1 or bounded > MAX_LIST_LIMIT:
        return _error(INVALID_QUERY_CODE, "查询参数不合法", 422)
    try:
        records = active_store.list_downloads(scope_id, bounded)
    except VerifiedDownloadStoreError:
        LOGGER.error("verified download rejected: storage unavailable")
        return _error(STORAGE_UNAVAILABLE_CODE, "回读记录存储暂不可用", 503)

    items: list[dict[str, Any]] = []
    for record in records:
        try:
            bindings = _current_bindings(
                scope_id=scope_id,
                included=list(record["included"]),
                claim_store=claim_store,
                revision_store=revision_store,
                review_store=review_store,
                listing_source=listing_source,
            )
            current = _is_current(list(record["included"]), bindings)
        except Exception:  # noqa: BLE001 - 当前性只是展示标志，读不到按历史版本处理
            current = False
        items.append(_download_view(record, current))

    return DeliveryOutcome(
        200,
        {
            "delivery_version": DELIVERY_VERSION,
            "capability": CAPABILITY,
            "mode": MODE,
            "model": REPLAY_MODEL_ID,
            "display_name": REPLAY_DISPLAY_NAME,
            "scope_id": scope_id,
            "items": items,
            "next_cursor": None,
            "notices": _notices(),
            "guarantees": _guarantees(),
            "exported_state": EXPORTED_STATE,
            "exported_state_label": STATE_LABELS[EXPORTED_STATE],
            "message": "成功下载历史：EXPORTED 只表示当前已批版本有成功记录。",
        },
        True,
    )


# --- 受控下载 -----------------------------------------------------------


def download(
    *,
    scope_id: str,
    export_id: Any,
    download_store: VerifiedDownloadStore | None = None,
    export_store: Any | None = None,
) -> DeliveryOutcome:
    """受控下载：只认数据库里的成功记录，且必须重新计算摘要并与登记摘要一致。

    下载**不重查批准时效**：已导出的历史保持不变。上下文变化后旧文件仍然可下载，
    但它不再代表当前版本（列表里显示为历史版本）。
    """
    active_store = _resolve_store(download_store)
    active_exports = draft_csv._resolve_store(export_store)
    identifier = _text(export_id, MAX_ID_LENGTH)
    if not identifier or not EXPORT_ID_PATTERN.fullmatch(identifier):
        return _error(EXPORT_NOT_FOUND_CODE, "指定的导出不存在", 404)

    try:
        stored = active_store.find_download(scope_id, identifier)
    except VerifiedDownloadStoreError:
        LOGGER.error("verified download rejected: storage unavailable")
        return _error(STORAGE_UNAVAILABLE_CODE, "回读记录存储暂不可用", 503)
    if stored is None:
        return _error(
            DOWNLOAD_NOT_AVAILABLE_CODE,
            "这次导出还没有通过回读校验的成功记录：不提供下载。",
            409,
            export_id=identifier,
        )

    try:
        record = active_exports.find_export(scope_id, identifier)
    except draft_csv.DraftCsvStoreError:
        LOGGER.error("verified download rejected: export storage unavailable")
        return _error(STORAGE_UNAVAILABLE_CODE, "导出记录存储暂不可用", 503)
    if record is None:
        return _error(EXPORT_NOT_FOUND_CODE, "指定的导出不存在", 404)

    storage_key = str(stored["storage_key"])
    if not STORAGE_KEY_PATTERN.fullmatch(storage_key):
        return _error(DOWNLOAD_NOT_AVAILABLE_CODE, "不提供下载。", 409, export_id=identifier)

    data = read_private_file(_verified_path(storage_key))
    if data is None:
        return _error(
            FILE_MISSING_CODE,
            "已登记的成功文件缺失：不提供下载，请重新导出。",
            409,
            export_id=identifier,
        )

    digest = hashlib.sha256(data).hexdigest()
    if digest != str(stored["file_digest"]) or digest != str(record["file_digest"]):
        return _error(
            DIGEST_MISMATCH_CODE,
            "重新计算的文件摘要与登记摘要不符：不提供下载。",
            409,
            export_id=identifier,
            expected_digest=str(stored["file_digest"]),
            actual_digest=digest,
        )
    if len(data) != int(stored["file_size_bytes"]):
        return _error(
            SIZE_MISMATCH_CODE,
            "文件大小与登记大小不符：不提供下载。",
            409,
            export_id=identifier,
        )

    body = {
        "delivery_version": DELIVERY_VERSION,
        "capability": CAPABILITY,
        "mode": MODE,
        "model": REPLAY_MODEL_ID,
        "display_name": REPLAY_DISPLAY_NAME,
        "export_id": identifier,
        "scope_id": scope_id,
        "status_label": FINAL_STATUS_LABEL,
        "notices": _notices(),
        "guarantees": _guarantees(),
        "file": {
            "digest": digest,
            "size_bytes": len(data),
            "row_count": int(stored["row_count"]),
            "encoding": str(stored["encoding"]),
            "local_private_volume": True,
            "readback_verified": True,
            "download_available": True,
        },
        "readback_verified": True,
        "download_available": True,
        "final_status_reached": True,
        "message": "本地校验通过 · 无图草稿：附件流来自本地私有卷，不含任何磁盘地址或外链。",
    }
    return DeliveryOutcome(
        200,
        body,
        True,
        data=data,
        filename=f"{identifier}.csv",
        media_type="text/csv; charset=utf-8",
    )


# --- 演示重置 -----------------------------------------------------------


def delete_scope_data(scope_id: str, store: VerifiedDownloadStore | None = None) -> int:
    """只清理该演示实例自己的回读报告、成功记录与已交付文件；其他范围不受影响。"""
    active_store = _resolve_store(store)
    return int(active_store.delete_scope_data(scope_id) or 0)
