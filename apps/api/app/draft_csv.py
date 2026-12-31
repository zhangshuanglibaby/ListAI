"""#32 按冻结清单生成私有无图草稿 CSV（第一个真正写文件的任务）。

本模块只做一件事：**把 #31 预检通过的那个冻结集合渲染成本地私有的无图草稿 CSV**。

**冻结清单就是 #31 预检通过的那个集合。** 本模块不重新挑选商品、不重新判断资格：
它原样调用 ``local_preview.verify_selection``（空集、漏变体、非法范围、未确认无图、
过期摘要全部由 #31 的同一套判定拒绝），再调用 ``local_preview.read_preview`` 取回
逐款数据。因此「预检后改价再用旧摘要导出」必然被 ``STALE_PREVIEW`` 拒绝，
导出内容不可能超出预检通过的集合。

**不新增置真路径。** ``approved`` 仍然只能由 #30 的人工 ``approve`` 置真，
``confirmed`` 仍然只能由 #22 的人工 ``accept`` / ``correct`` 置真；本模块对审批存储、
核实存储、刊登与售价只有读权限。``approved_for_export`` 只在**本模块自己的导出记录表**
上置真，且只能由人工 admin 会话触发（会话 + 来源校验 + CSRF + 幂等键）；
#30 审批记录表上的同名标志不被本模块写入，仍由 #30 的库层约束钉死为假。

**只写本地私有卷。** 目标文件写在 ``LISTAI_PRIVATE_DATA_DIR`` 下的私有目录里，
存储键由服务端随机生成；响应体只给摘要、行数与受控信息，**不含存储键、磁盘地址或任何外链**。
不写云对象存储、不拼公开图链、不发布到任何平台。

**无图草稿。** 固定本地 v1 的 11 列顺序，**没有图片列、没有本地路径、没有图链、
没有私有链接、没有供应商报价与库存**；表头在写盘前逐字校验，内容在写盘前扫描，
命中即定位并拒绝，**绝不静默改写已审批内容**。

**未通过回读前不可下载。** 本模块不提供任何下载入口；记录里的 ``readback_verified``
与 ``downloadable`` 在库层被钉死为假。回读校验属于后续任务。

**临时文件与目标文件同卷。** 临时文件与目标文件在同一目录（同一卷）内生成，
写完 ``fsync`` 后用 ``os.replace`` 原子改名；任何一步失败都清理残片，
不产生成功回执。
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import os
import re
import secrets
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from sqlalchemy import text

from . import claim_review, listing_prices, local_preview
from .db import create_database_engine

LOGGER = logging.getLogger("listai.draft_csv")

CAPABILITY = "draft_csv"
EXPORT_VERSION = "draft-csv-v1"
MODE = "replay"
REPLAY_MODEL_ID: str | None = None
REPLAY_DISPLAY_NAME: str | None = None

# 本模块不做任何自动确认、自动批准或自动导出；导出只能由人工 admin 触发。
HUMAN_ONLY = True
AUTO_CONFIRM = False
AUTO_APPROVE = False
AUTO_EXPORT = False

PRIVATE_DATA_DIR_ENV = "LISTAI_PRIVATE_DATA_DIR"
DEFAULT_PRIVATE_DATA_DIR = "/data/private"
EXPORTS_SUBDIR = "exports"

# --- 页面必须显示的声明 -------------------------------------------------

LOCAL_SIMULATION_NOTICE = local_preview.LOCAL_SIMULATION_NOTICE
IMAGE_PREVIEW_NOTICE = local_preview.IMAGE_PREVIEW_NOTICE
NO_IMAGE_ACK_LABEL = local_preview.NO_IMAGE_ACK_LABEL
FINAL_STATUS_LABEL = local_preview.FINAL_STATUS_LABEL
# 最终状态只在真正导出并回读成功后使用；本任务不产生该状态。
DRAFT_WRITTEN_LABEL = "本地草稿已生成 · 未回读 · 不可下载"
LOCAL_CHECK_NOTICE = "本地校验：仅完成本地生成，未回读，未下载；不代表平台导入成功"
NO_DOWNLOAD_NOTICE = "未通过回读校验前不提供下载入口"

# --- 本地 CSV 契约（建议快照 v1） ---------------------------------------

TEMPLATE_VERSION = local_preview.EXPORT_CONTRACT_VERSION

COLUMN_TITLE = "Title"
COLUMN_DESCRIPTION = "Description"
COLUMN_HANDLE = "URL handle"
COLUMN_STATUS = "Status"
COLUMN_PUBLISHED = "Published on online store"
COLUMN_SKU = "SKU"
COLUMN_PRICE = "Price"
COLUMN_OPTION1_NAME = "Option1 name"
COLUMN_OPTION1_VALUE = "Option1 value"
COLUMN_OPTION2_NAME = "Option2 name"
COLUMN_OPTION2_VALUE = "Option2 value"

# 固定本地表头及顺序；与 #31 的预检契约逐字一致，写盘前再校验一次。
EXPORT_COLUMNS: tuple[str, ...] = (
    COLUMN_TITLE,
    COLUMN_DESCRIPTION,
    COLUMN_HANDLE,
    COLUMN_STATUS,
    COLUMN_PUBLISHED,
    COLUMN_SKU,
    COLUMN_PRICE,
    COLUMN_OPTION1_NAME,
    COLUMN_OPTION1_VALUE,
    COLUMN_OPTION2_NAME,
    COLUMN_OPTION2_VALUE,
)

# 商品级列：只有每款首行填写，同款后续行留空。
PRODUCT_LEVEL_COLUMNS: tuple[str, ...] = (
    COLUMN_TITLE,
    COLUMN_DESCRIPTION,
    COLUMN_STATUS,
    COLUMN_PUBLISHED,
)

STATUS_VALUE = "draft"
PUBLISHED_VALUE = "false"
MAX_OPTION_GROUPS = local_preview.MAX_EXPORTED_OPTIONS
CSV_ENCODING = "UTF-8"
CSV_DELIMITER = ","
CSV_QUOTECHAR = '"'
CSV_LINETERMINATOR = "\r\n"

HANDLE_PATTERN = re.compile(r"^[A-Za-z0-9-]+$")
STORAGE_KEY_PATTERN = re.compile(r"^[0-9a-f]{32}$")
EXPORT_ID_PATTERN = re.compile(r"^exp-[0-9a-f]{32}$")

# --- 公式风险 -----------------------------------------------------------

# 可能被电子表格解释为公式的字段首字符；命中即定位并拒绝，不静默改写。
FORMULA_PREFIXES: tuple[str, ...] = ("=", "+", "-", "@")
FORMULA_STRIP_CHARS = " \t\r\n"

# --- LOCAL_ONLY 内容扫描 ------------------------------------------------

# 扫描用的是正则而不是字面量，避免把外呼入口写进本模块源码。
LINK_PATTERN = re.compile(r"(?:https?|ftp|file)://", re.IGNORECASE)
DATA_URI_PATTERN = re.compile(r"data:image/", re.IGNORECASE)
WINDOWS_PATH_PATTERN = re.compile(r"[A-Za-z]:\\")
POSIX_PATH_PATTERN = re.compile(
    r"(?<![\w./])/(?:data|Users|home|var|tmp|private|etc|opt|mnt|srv|Volumes)(?:/|\b)"
)
IMAGE_SUFFIX_PATTERN = re.compile(
    r"\.(?:jpe?g|png|gif|webp|svg|bmp|tiff?)\b", re.IGNORECASE
)

LOCAL_ONLY_SCANNERS: tuple[tuple[str, str, Any], ...] = (
    ("image_link", "字段里出现链接", LINK_PATTERN),
    ("image_data_uri", "字段里出现内嵌图像数据", DATA_URI_PATTERN),
    ("local_path", "字段里出现本地路径", WINDOWS_PATH_PATTERN),
    ("local_path", "字段里出现本地路径", POSIX_PATH_PATTERN),
    ("image_reference", "字段里出现图像文件名", IMAGE_SUFFIX_PATTERN),
)

# 契约里显式省略的列：表头里出现即违反 LOCAL_ONLY / CSV_DRAFT。
# 契约里显式省略的列名（按整列名匹配，不做子串匹配，避免误伤合法的 ``URL handle``）。
FORBIDDEN_COLUMN_NAMES: frozenset[str] = frozenset(
    {
        "image",
        "images",
        "image src",
        "image alt text",
        "image position",
        "image url",
        "variant image",
        "photo",
        "picture",
        "link",
        "private link",
        "path",
        "file path",
        "local path",
        "inventory",
        "inventory quantity",
        "inventory policy",
        "stock",
        "quantity",
        "supplier quote",
        "cost per item",
        "quote",
    }
)

# --- 错误码 -------------------------------------------------------------

IDEMPOTENCY_KEY_REQUIRED_CODE = "IDEMPOTENCY_KEY_REQUIRED"
IDEMPOTENCY_CONFLICT_CODE = "IDEMPOTENCY_CONFLICT"
TEMPLATE_MISMATCH_CODE = "TEMPLATE_MISMATCH"
PREVIEW_CHANGED_CODE = local_preview.STALE_PREVIEW_CODE
CSV_IDENTITY_VIOLATION_CODE = "CSV_IDENTITY_VIOLATION"
CSV_DRAFT_VIOLATION_CODE = "CSV_DRAFT_VIOLATION"
PRICE_NOT_EXPORTABLE_CODE = "PRICE_NOT_EXPORTABLE"
OPTION_DEFINITION_INCONSISTENT_CODE = "OPTION_DEFINITION_INCONSISTENT"
FORMULA_RISK_CODE = "FORMULA_RISK"
LOCAL_ONLY_VIOLATION_CODE = "LOCAL_ONLY_VIOLATION"
EXPORT_NOT_FOUND_CODE = "EXPORT_NOT_FOUND"
EXPORT_WRITE_FAILED_CODE = "EXPORT_WRITE_FAILED"

MAX_IDEMPOTENCY_KEY_LENGTH = 128
MAX_ID_LENGTH = 64
MAX_EXPORT_ROWS = 5000
MAX_LIST_LIMIT = 50
DEFAULT_LIST_LIMIT = 20

RULE_CSV_IDENTITY = "CSV_IDENTITY"
RULE_CSV_DRAFT = "CSV_DRAFT"
RULE_LOCAL_ONLY = "LOCAL_ONLY"
RULE_PRICE_REQUIRED = "PRICE_REQUIRED"
RULE_REVIEW_CURRENT = "REVIEW_CURRENT"

# --- 存储 ---------------------------------------------------------------

_EXPORT_COLUMNS_SQL = (
    "export_id, scope_id, idempotency_key, request_fingerprint, actor, "
    "preview_id, preview_digest, selection_digest, template_version, "
    "template_columns, included, excluded, product_count, sku_count, row_count, "
    "file_digest, file_size_bytes, storage_key, encoding, status, ack_no_images, "
    "approved_for_export, readback_verified, downloadable, created_at"
)

# 与迁移 0027_draft_csv_exports 保持一致；使用 IF NOT EXISTS，迁移未执行时按需补建。
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS draft_csv_exports (
        export_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL,
        actor TEXT NOT NULL,
        preview_id TEXT NOT NULL,
        preview_digest TEXT NOT NULL,
        selection_digest TEXT NOT NULL,
        template_version TEXT NOT NULL,
        template_columns TEXT NOT NULL DEFAULT '[]',
        included TEXT NOT NULL DEFAULT '[]',
        excluded TEXT NOT NULL DEFAULT '[]',
        product_count INTEGER NOT NULL DEFAULT 0,
        sku_count INTEGER NOT NULL DEFAULT 0,
        row_count INTEGER NOT NULL DEFAULT 0,
        file_digest TEXT NOT NULL,
        file_size_bytes BIGINT NOT NULL CHECK (file_size_bytes >= 0),
        storage_key TEXT NOT NULL UNIQUE,
        encoding TEXT NOT NULL DEFAULT 'UTF-8',
        status TEXT NOT NULL DEFAULT 'written' CHECK (status IN ('written')),
        ack_no_images BOOLEAN NOT NULL CHECK (ack_no_images = TRUE),
        approved_for_export BOOLEAN NOT NULL CHECK (approved_for_export = TRUE),
        readback_verified BOOLEAN NOT NULL DEFAULT FALSE
            CHECK (readback_verified = FALSE),
        downloadable BOOLEAN NOT NULL DEFAULT FALSE CHECK (downloadable = FALSE),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, idempotency_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_draft_csv_exports_scope "
    "ON draft_csv_exports (scope_id, created_at, export_id)",
)

_EXPORT_INSERT = (
    "INSERT INTO draft_csv_exports (export_id, scope_id, idempotency_key, "
    "request_fingerprint, actor, preview_id, preview_digest, selection_digest, "
    "template_version, template_columns, included, excluded, product_count, "
    "sku_count, row_count, file_digest, file_size_bytes, storage_key, encoding, "
    "status, ack_no_images, approved_for_export, readback_verified, downloadable) "
    "VALUES (:export_id, :scope_id, :idempotency_key, :request_fingerprint, :actor, "
    ":preview_id, :preview_digest, :selection_digest, :template_version, "
    ":template_columns, :included, :excluded, :product_count, :sku_count, :row_count, "
    ":file_digest, :file_size_bytes, :storage_key, :encoding, :status, "
    ":ack_no_images, :approved_for_export, :readback_verified, :downloadable)"
)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False


class DraftCsvStoreError(RuntimeError):
    """导出存储不可用；调用方应返回通用错误，不泄漏细节。"""


class ExportKeyTakenError(RuntimeError):
    """同一范围下的幂等键已被占用：本次不写入任何记录。"""

    def __init__(self, scope_id: str, idempotency_key: str) -> None:
        super().__init__("draft csv export key already used")
        self.scope_id = scope_id
        self.idempotency_key = idempotency_key


class ExportFileError(RuntimeError):
    """目标卷写入失败；不产生成功回执，也不留残片。"""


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


_EXPORT_TIMESTAMP_FIELDS = ("created_at",)


def _normalize_stored(record: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    """内存替身读回时与 PostgreSQL 行映射保持一致：时间列一律输出 ISO 字符串。"""
    for name in fields:
        if name in record:
            record[name] = _iso(record[name])
    return record


def _export_row(row: Any) -> dict[str, Any]:
    keys = _EXPORT_COLUMNS_SQL.split(", ")
    record = dict(zip(keys, row))
    record["template_columns"] = [str(item) for item in _loads_list(record["template_columns"])]
    record["included"] = _loads_list(record["included"])
    record["excluded"] = _loads_list(record["excluded"])
    for name in ("product_count", "sku_count", "row_count"):
        record[name] = int(record[name])
    record["file_size_bytes"] = int(record["file_size_bytes"])
    for name in ("ack_no_images", "approved_for_export", "readback_verified", "downloadable"):
        record[name] = bool(record[name])
    record["created_at"] = _iso(record["created_at"])
    return record


# --- 存储表面 -----------------------------------------------------------


class DraftCsvStore:
    """导出记录的读写表面。

    PostgreSQL 实现与内存替身实现同一组方法；服务层只依赖这一组方法。
    ``commit`` 是唯一的写入口，且**只有插入路径**：本表面不提供任何更新或删除方法，
    历史导出永远保留。
    """

    def find_export(self, scope_id: str, export_id: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def find_by_key(self, scope_id: str, idempotency_key: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def list_exports(self, scope_id: str, limit: int) -> list[dict[str, Any]]:
        raise NotImplementedError

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError


class PostgresDraftCsvStore(DraftCsvStore):
    """PostgreSQL 导出存储；表结构与迁移 0027 一致。

    ``commit`` 把整束写入放进**一个** ``engine.begin()`` 事务：任何一步失败整束回滚。
    记录表只有 ``INSERT``；幂等键唯一锚点冲突即判定为重复提交，本次不写任何记录。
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
                raise DraftCsvStoreError("draft csv storage unavailable") from exc
            try:
                with engine.begin() as connection:
                    for statement in SCHEMA_STATEMENTS:
                        connection.execute(text(statement))
            except DraftCsvStoreError:
                raise
            except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
                raise DraftCsvStoreError("draft csv storage unavailable") from exc
            finally:
                engine.dispose()
            _SCHEMA_READY = True

    @contextmanager
    def _connection(self, *, write: bool) -> Iterator[Any]:
        self._prepare_schema()
        try:
            engine = create_database_engine()
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
            raise DraftCsvStoreError("draft csv storage unavailable") from exc
        try:
            if write:
                with engine.begin() as connection:
                    yield connection
            else:
                with engine.connect() as connection:
                    yield connection
        except (DraftCsvStoreError, ExportKeyTakenError):
            raise
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
            raise DraftCsvStoreError("draft csv storage unavailable") from exc
        finally:
            engine.dispose()

    def find_export(self, scope_id: str, export_id: str) -> dict[str, Any] | None:
        with self._connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {_EXPORT_COLUMNS_SQL} FROM draft_csv_exports "
                    "WHERE scope_id = :scope_id AND export_id = :export_id"
                ),
                {"scope_id": scope_id, "export_id": export_id},
            ).first()
        return None if row is None else _export_row(row)

    def find_by_key(self, scope_id: str, idempotency_key: str) -> dict[str, Any] | None:
        with self._connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {_EXPORT_COLUMNS_SQL} FROM draft_csv_exports "
                    "WHERE scope_id = :scope_id AND idempotency_key = :idempotency_key"
                ),
                {"scope_id": scope_id, "idempotency_key": idempotency_key},
            ).first()
        return None if row is None else _export_row(row)

    def list_exports(self, scope_id: str, limit: int) -> list[dict[str, Any]]:
        with self._connection(write=False) as connection:
            rows = connection.execute(
                text(
                    f"SELECT {_EXPORT_COLUMNS_SQL} FROM draft_csv_exports "
                    "WHERE scope_id = :scope_id ORDER BY created_at DESC, export_id DESC "
                    "LIMIT :limit"
                ),
                {"scope_id": scope_id, "limit": int(limit)},
            ).all()
        return [_export_row(row) for row in rows]

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        with self._connection(write=True) as connection:
            for row in bundle.get("records") or []:
                params = dict(row)
                params["template_columns"] = _canonical_json(row.get("template_columns") or [])
                params["included"] = _canonical_json(row.get("included") or [])
                params["excluded"] = _canonical_json(row.get("excluded") or [])
                try:
                    connection.execute(text(_EXPORT_INSERT), params)
                except Exception as exc:  # noqa: BLE001 - 幂等键唯一锚点冲突
                    message = str(exc).lower()
                    if "duplicate key" in message or "unique" in message:
                        raise ExportKeyTakenError(
                            row["scope_id"], row["idempotency_key"]
                        ) from exc
                    raise
        return {"committed": True}


class InMemoryDraftCsvStore(DraftCsvStore):
    """内存替身：语义与 PostgreSQL 实现逐条对应，供契约测试注入。

    ``commit`` 先整体校验（幂等键与主键都必须唯一）再整体落库：任何一步不满足都不产生半套写入。
    ``writes`` 记录每一次写调用，供「拒绝路径零副作用」的断言使用。
    生产路径只使用 ``PostgresDraftCsvStore``；本实现不替代落库。
    """

    def __init__(self) -> None:
        self.records: dict[str, dict[str, Any]] = {}
        self.writes: list[str] = []

    def find_export(self, scope_id: str, export_id: str) -> dict[str, Any] | None:
        found = self.records.get(export_id)
        if found is None or found["scope_id"] != scope_id:
            return None
        return _normalize_stored(dict(found), _EXPORT_TIMESTAMP_FIELDS)

    def find_by_key(self, scope_id: str, idempotency_key: str) -> dict[str, Any] | None:
        for row in self.records.values():
            if row["scope_id"] == scope_id and row["idempotency_key"] == idempotency_key:
                return _normalize_stored(dict(row), _EXPORT_TIMESTAMP_FIELDS)
        return None

    def list_exports(self, scope_id: str, limit: int) -> list[dict[str, Any]]:
        rows = [
            _normalize_stored(dict(row), _EXPORT_TIMESTAMP_FIELDS)
            for row in self.records.values()
            if row["scope_id"] == scope_id
        ]
        rows.sort(key=lambda row: (row["created_at"] or "", row["export_id"]), reverse=True)
        return rows[: max(0, int(limit))]

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        self.writes.append("commit")
        records = list(bundle.get("records") or [])

        # 1. 整体校验：幂等键与主键都必须唯一，任何一条不满足就整束不写。
        for row in records:
            if self.find_by_key(row["scope_id"], row["idempotency_key"]) is not None:
                raise ExportKeyTakenError(row["scope_id"], row["idempotency_key"])
            if row["export_id"] in self.records:
                raise ExportKeyTakenError(row["scope_id"], row["idempotency_key"])

        # 2. 全部校验通过后才开始落库；记录只插入，没有任何更新或删除路径。
        for row in records:
            self.records[row["export_id"]] = {
                "export_id": row["export_id"],
                "scope_id": row["scope_id"],
                "idempotency_key": row["idempotency_key"],
                "request_fingerprint": row["request_fingerprint"],
                "actor": row["actor"],
                "preview_id": row["preview_id"],
                "preview_digest": row["preview_digest"],
                "selection_digest": row["selection_digest"],
                "template_version": row["template_version"],
                "template_columns": list(row.get("template_columns") or []),
                "included": list(row.get("included") or []),
                "excluded": list(row.get("excluded") or []),
                "product_count": int(row.get("product_count") or 0),
                "sku_count": int(row.get("sku_count") or 0),
                "row_count": int(row.get("row_count") or 0),
                "file_digest": row["file_digest"],
                "file_size_bytes": int(row["file_size_bytes"]),
                "storage_key": row["storage_key"],
                "encoding": row.get("encoding") or CSV_ENCODING,
                "status": row.get("status") or "written",
                "ack_no_images": bool(row.get("ack_no_images")),
                "approved_for_export": bool(row.get("approved_for_export")),
                "readback_verified": bool(row.get("readback_verified")),
                "downloadable": bool(row.get("downloadable")),
                "created_at": _iso(_now()),
            }
        return {"committed": True}


_STORE: DraftCsvStore | None = None


def bind_store(store: DraftCsvStore | None) -> None:
    """测试注入内存替身；传 ``None`` 恢复按需解析。"""
    global _STORE
    _STORE = store


def _resolve_store(store: DraftCsvStore | None = None) -> DraftCsvStore:
    if store is not None:
        return store
    if _STORE is not None:
        return _STORE
    return PostgresDraftCsvStore()


# --- 本地私有卷 ---------------------------------------------------------


def _private_root() -> Path:
    return Path(os.environ.get(PRIVATE_DATA_DIR_ENV) or DEFAULT_PRIVATE_DATA_DIR)


def exports_dir() -> Path:
    """导出目录：私有卷下的独立子目录；临时文件与目标文件都在这里，因此同卷。"""
    return _private_root() / EXPORTS_SUBDIR


def generate_storage_key() -> str:
    return secrets.token_hex(16)


def generate_export_id() -> str:
    return f"exp-{secrets.token_hex(16)}"


def _target_name(storage_key: str) -> str:
    return f"{storage_key}.csv"


def write_export_file(storage_key: str, data: bytes) -> None:
    """把内容写进私有卷：同目录临时文件 → fsync → 原子改名。

    临时文件与目标文件在同一目录，因此必然同卷；``os.replace`` 在同卷内是原子改名。
    任何一步失败都清理残片，不留可下载的半成品。
    """
    if not STORAGE_KEY_PATTERN.fullmatch(storage_key or ""):
        raise ExportFileError("export storage unavailable")
    directory = exports_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        raise ExportFileError("export storage unavailable") from exc
    if directory.is_symlink():
        raise ExportFileError("export storage unavailable")

    target = directory / _target_name(storage_key)
    if target.exists() or target.is_symlink():
        raise ExportFileError("export storage unavailable")
    temp = directory / f".tmp-{storage_key}-{secrets.token_hex(8)}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(str(temp), flags, 0o600)
    except OSError as exc:
        raise ExportFileError("export storage unavailable") from exc
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        _discard(temp)
        raise ExportFileError("export storage unavailable") from exc

    try:
        # 同卷原子改名：目标要么不存在，要么是完整内容。
        os.replace(str(temp), str(target))
    except OSError as exc:
        _discard(temp)
        raise ExportFileError("export storage unavailable") from exc

    try:
        directory_descriptor = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(directory_descriptor)
    except OSError:  # pragma: no cover - 目录 fsync 在部分文件系统上不可用
        pass
    finally:
        os.close(directory_descriptor)


def _discard(path: Path) -> None:
    try:
        os.unlink(str(path))
    except OSError:
        pass


def discard_export_file(storage_key: str) -> None:
    """登记失败时回收已改名的目标文件，避免留下无记录的残片。"""
    if not STORAGE_KEY_PATTERN.fullmatch(storage_key or ""):
        return
    _discard(exports_dir() / _target_name(storage_key))


# --- 结果与保证 ---------------------------------------------------------


@dataclass
class ExportOutcome:
    """一次导出协调的完整结果：HTTP 状态码、响应体与是否成功。"""

    status_code: int
    body: dict[str, Any]
    succeeded: bool


def _guarantees() -> dict[str, Any]:
    """结构性保证：只写本地私有卷，不新增置真路径，不提供下载入口。"""
    return {
        "auto_confirm": AUTO_CONFIRM,
        "auto_approve": AUTO_APPROVE,
        "auto_export": AUTO_EXPORT,
        "human_only": HUMAN_ONLY,
        "machine_may_confirm": False,
        "machine_may_approve": False,
        "machine_may_export": False,
        "may_set_approved": False,
        "may_set_confirmed": False,
        "may_set_approved_for_export": True,
        "approved_for_export_scope": "draft_csv_exports",
        "approved_for_export_requires_admin_session": True,
        "claim_review_approved_for_export_untouched": True,
        "may_change_price": False,
        "may_change_sku": False,
        "may_change_copy": False,
        "approval_content_rewritten": False,
        "local_only": True,
        "no_external_calls": True,
        "no_public_image_urls": True,
        "no_cloud_storage": True,
        "no_platform_publish": True,
        "csv_contains_image_columns": False,
        "csv_contains_local_paths": False,
        "csv_contains_image_links": False,
        "csv_contains_private_links": False,
        "csv_contains_supplier_quote": False,
        "csv_contains_inventory": False,
        "temp_and_target_same_volume": True,
        "atomic_rename": True,
        "readback_verified": False,
        "downloadable": False,
        "download_entry_provided": False,
        "preview_digest_consumed": True,
    }


def _notices() -> dict[str, Any]:
    return {
        "local_simulation": LOCAL_SIMULATION_NOTICE,
        "images": IMAGE_PREVIEW_NOTICE,
        "no_image_ack_label": NO_IMAGE_ACK_LABEL,
        "local_check": LOCAL_CHECK_NOTICE,
        "no_download": NO_DOWNLOAD_NOTICE,
        "status_label": DRAFT_WRITTEN_LABEL,
        "final_status_label": FINAL_STATUS_LABEL,
        "final_status_note": "最终状态只在真正导出并回读成功后使用；本任务不产生该状态。",
    }


def _error(code: str, message: str, status_code: int, **extra: Any) -> ExportOutcome:
    body: dict[str, Any] = {"code": code, "message": message}
    body.update(extra)
    body["guarantees"] = _guarantees()
    body["file_created"] = False
    body["export_id"] = None
    return ExportOutcome(status_code, body, False)


def _gate_failure(outcome: Any) -> ExportOutcome:
    """把 #31 闸门的失败结果原样转成导出失败：补上「未建文件、未建导出」的显式声明。"""
    body = dict(outcome.body)
    body["guarantees"] = {**dict(body.get("guarantees") or {}), **_guarantees()}
    body["file_created"] = False
    body["export_id"] = None
    return ExportOutcome(outcome.status_code, body, False)


# --- 行渲染 -------------------------------------------------------------


def _option_pairs(variant: dict[str, Any]) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for option in list(variant.get("options") or []):
        if not isinstance(option, dict):
            continue
        name = _text(option.get("name"), MAX_ID_LENGTH)
        value = _text(option.get("value"), MAX_ID_LENGTH)
        if not name:
            continue
        pairs.append((name, value))
    return pairs


def _description_of(content: dict[str, Any] | None) -> str:
    """卖点合入正文：正文在前，卖点逐条换行追加；不改动任何已审批取值。"""
    if not isinstance(content, dict):
        return ""
    parts: list[str] = []
    body = str(content.get("body") or "").strip()
    if body:
        parts.append(body)
    for bullet in list(content.get("bullets") or []):
        text_value = str(bullet or "").strip()
        if text_value:
            parts.append(text_value)
    return "\n".join(parts)


def _row(
    *,
    title: str,
    description: str,
    handle: str,
    status: str,
    published: str,
    sku_id: str,
    price: str,
    options: list[tuple[str, str]],
) -> list[str]:
    option1_name = options[0][0] if len(options) > 0 else ""
    option1_value = options[0][1] if len(options) > 0 else ""
    option2_name = options[1][0] if len(options) > 1 else ""
    option2_value = options[1][1] if len(options) > 1 else ""
    return [
        title,
        description,
        handle,
        status,
        published,
        sku_id,
        price,
        option1_name,
        option1_value,
        option2_name,
        option2_value,
    ]


def render_csv(rows: list[list[str]]) -> bytes:
    """按固定表头与顺序渲染；UTF-8、逗号分隔、标准 CSV 引号转义。"""
    buffer = io.StringIO(newline="")
    writer = csv.writer(
        buffer,
        delimiter=CSV_DELIMITER,
        quotechar=CSV_QUOTECHAR,
        quoting=csv.QUOTE_MINIMAL,
        lineterminator=CSV_LINETERMINATOR,
    )
    writer.writerow(list(EXPORT_COLUMNS))
    for row in rows:
        writer.writerow(row)
    return buffer.getvalue().encode("utf-8")


def parse_csv(data: bytes) -> list[list[str]]:
    """按同一套方言回读；换行、双引号与逗号必须逐字一致。"""
    text_value = data.decode("utf-8")
    return [list(row) for row in csv.reader(io.StringIO(text_value, newline=""))]


# --- 校验 ---------------------------------------------------------------


def _formula_risk(value: str) -> bool:
    stripped = value.lstrip(FORMULA_STRIP_CHARS)
    return bool(stripped) and stripped[0] in FORMULA_PREFIXES


def _column_violations() -> list[str]:
    """表头必须逐字等于固定 11 列，且不得出现图像、路径、链接、报价或库存列。"""
    return [
        column
        for column in EXPORT_COLUMNS
        if " ".join(column.lower().split()) in FORBIDDEN_COLUMN_NAMES
    ]


def _price_of(variant: dict[str, Any], raw_currency: str | None) -> str | None:
    """Price 只写十进制美元金额：形状、位数、正数与币种全部重新核一遍。"""
    price = variant.get("price")
    if listing_prices.classify_amount(price):
        return None
    if not bool(variant.get("price_confirmed")):
        return None
    if list(variant.get("problems") or []):
        return None
    # summarize 不读行上的币种（条目里硬编码 USD），因此币种必须从原始行重新取。
    if (raw_currency or "").upper() != listing_prices.PRICE_CURRENCY:
        return None
    return str(price).strip()


def _build_rows(
    *,
    scope_id: str,
    preview: dict[str, Any],
    selection: dict[str, Any],
    listing_source: Any,
) -> tuple[list[list[str]], list[dict[str, Any]], ExportOutcome | None]:
    """把冻结集合渲染成行；同时完成 CSV_IDENTITY、CSV_DRAFT 与 PRICE_REQUIRED 校验。"""
    products_by_id = {str(item["product_id"]): item for item in preview["products"]}
    ordered_ids = [str(item) for item in selection["product_ids"]]
    declared_skus: dict[str, list[str]] = {
        str(key): [str(value) for value in values]
        for key, values in dict(selection["sku_ids"]).items()
    }

    rows: list[list[str]] = []
    included: list[dict[str, Any]] = []
    seen_handles: dict[str, str] = {}
    seen_skus: dict[str, str] = {}

    for product_id in ordered_ids:
        product = products_by_id.get(product_id)
        if product is None:  # pragma: no cover - verify_selection 已排除未知商品
            return [], [], _error(
                local_preview.SELECTION_UNKNOWN_PRODUCT_CODE,
                "选择集合里有不在本次预检范围内的商品。",
                422,
                unknown_product_ids=[product_id],
            )
        if not bool(product.get("eligible")):
            return [], [], _error(
                local_preview.SELECTION_NOT_ELIGIBLE_CODE,
                "选择集合里有被排除的商品：只能显式选择合格子集。",
                409,
                not_eligible_product_ids=[product_id],
            )

        handle = str(product.get("handle") or "")
        if not handle or not HANDLE_PATTERN.fullmatch(handle):
            return [], [], _error(
                CSV_IDENTITY_VIOLATION_CODE,
                "URL handle 必须稳定、非空，且只含字母数字和连字符。",
                422,
                product_id=product_id,
                handle=handle,
            )
        if handle in seen_handles:
            return [], [], _error(
                CSV_IDENTITY_VIOLATION_CODE,
                "不同商品之间不得共用同一个 URL handle。",
                422,
                product_id=product_id,
                conflicting_product_id=seen_handles[handle],
                handle=handle,
            )
        seen_handles[handle] = product_id

        content = product.get("content")
        title = str((content or {}).get("title") or "").strip()
        if not title:
            return [], [], _error(
                CSV_IDENTITY_VIOLATION_CODE,
                "新建商品首行必须有标题。",
                422,
                product_id=product_id,
            )
        description = _description_of(content)

        variants_by_id = {
            str(item["sku_id"]): item for item in list(product.get("variants") or [])
        }
        wanted = declared_skus.get(product_id) or []
        if sorted(wanted) != sorted(variants_by_id):
            return [], [], _error(
                local_preview.VARIANT_SET_INCOMPLETE_CODE,
                "选择集合必须覆盖该商品的全部在册变体：不能漏掉任何一个 SKU。",
                409,
                product_id=product_id,
                missing_sku_ids=sorted(set(variants_by_id) - set(wanted)),
                unexpected_sku_ids=sorted(set(wanted) - set(variants_by_id)),
            )

        raw_rows = claim_review._price_rows(listing_source, scope_id, str(product["listing_id"]))
        currency_by_sku = {
            str(getattr(row, "sku_id", "") or ""): str(getattr(row, "currency", "") or "")
            for row in raw_rows
        }

        option_names: list[str] | None = None
        first_row = len(rows) + 1
        product_rows = 0
        for variant in list(product.get("variants") or []):
            sku_id = str(variant["sku_id"])
            if sku_id in seen_skus:
                return [], [], _error(
                    CSV_IDENTITY_VIOLATION_CODE,
                    "每行与一个 SKU 对应：同一个 SKU 不能出现在两款商品里。",
                    422,
                    sku_id=sku_id,
                    product_id=product_id,
                    conflicting_product_id=seen_skus[sku_id],
                )
            seen_skus[sku_id] = product_id

            pairs = _option_pairs(variant)
            if len(pairs) > MAX_OPTION_GROUPS:
                return [], [], _error(
                    OPTION_DEFINITION_INCONSISTENT_CODE,
                    "变体维度超过本地 v1 契约支持的两组选项。",
                    422,
                    product_id=product_id,
                    sku_id=sku_id,
                    option_names=[name for name, _ in pairs],
                    max_option_groups=MAX_OPTION_GROUPS,
                )
            names = [name for name, _ in pairs]
            if option_names is None:
                option_names = names
            elif names != option_names:
                return [], [], _error(
                    OPTION_DEFINITION_INCONSISTENT_CODE,
                    "同款的所有行必须使用同一组选项定义与顺序。",
                    422,
                    product_id=product_id,
                    sku_id=sku_id,
                    expected_option_names=option_names,
                    given_option_names=names,
                )

            price = _price_of(variant, currency_by_sku.get(sku_id))
            if price is None:
                return [], [], _error(
                    PRICE_NOT_EXPORTABLE_CODE,
                    "Price 只能写人工确认的十进制美元金额。",
                    422,
                    product_id=product_id,
                    sku_id=sku_id,
                )

            is_first = product_rows == 0
            rows.append(
                _row(
                    title=title if is_first else "",
                    description=description if is_first else "",
                    handle=handle,
                    status=STATUS_VALUE if is_first else "",
                    published=PUBLISHED_VALUE if is_first else "",
                    sku_id=sku_id,
                    price=price,
                    options=pairs,
                )
            )
            product_rows += 1

        if product_rows == 0:
            return [], [], _error(
                CSV_IDENTITY_VIOLATION_CODE,
                "每款至少要有一行：一个 SKU 对应一行。",
                422,
                product_id=product_id,
            )

        included.append(
            {
                "product_id": product_id,
                "listing_id": str(product["listing_id"]),
                "revision_id": product["target"]["revision_id"],
                "revision_version": product["target"]["revision_version"],
                "handle": handle,
                "sku_ids": [str(item["sku_id"]) for item in list(product.get("variants") or [])],
                "option_names": list(option_names or []),
                "row_count": product_rows,
                "first_row": first_row,
                "binding": dict(product.get("binding") or {}),
                "context": dict(product.get("context") or {}),
            }
        )

    if not rows:
        return [], [], _error(
            local_preview.EMPTY_SELECTION_CODE, "必须显式选择要导出的合格商品", 422
        )
    if len(rows) > MAX_EXPORT_ROWS:
        return [], [], _error(
            CSV_IDENTITY_VIOLATION_CODE,
            "一次导出的行数超出上限。",
            422,
            max_rows=MAX_EXPORT_ROWS,
            given=len(rows),
        )
    return rows, included, None


def _formula_violations(rows: list[list[str]], included: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """定位可能被电子表格解释为公式的字段；只定位，不改写。"""
    owners: list[tuple[str, str]] = []
    for entry in included:
        for sku_id in entry["sku_ids"]:
            owners.append((str(entry["product_id"]), str(sku_id)))
    found: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        product_id, sku_id = owners[index] if index < len(owners) else ("", "")
        for column, value in zip(EXPORT_COLUMNS, row):
            if _formula_risk(value):
                found.append(
                    {
                        "row": index + 1,
                        "column": column,
                        "product_id": product_id,
                        "sku_id": sku_id,
                        "leading_character": value.lstrip(FORMULA_STRIP_CHARS)[0],
                    }
                )
    return found


def _local_only_violations(rows: list[list[str]], included: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """写盘前扫描：路径、图链、内嵌图像与图像文件名一律定位并拒绝。"""
    owners: list[tuple[str, str]] = []
    for entry in included:
        for sku_id in entry["sku_ids"]:
            owners.append((str(entry["product_id"]), str(sku_id)))
    found: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        product_id, sku_id = owners[index] if index < len(owners) else ("", "")
        for column, value in zip(EXPORT_COLUMNS, row):
            for kind, reason, pattern in LOCAL_ONLY_SCANNERS:
                if pattern.search(value or ""):
                    found.append(
                        {
                            "row": index + 1,
                            "column": column,
                            "product_id": product_id,
                            "sku_id": sku_id,
                            "kind": kind,
                            "reason": reason,
                        }
                    )
    return found


def _draft_violations(rows: list[list[str]], included: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """CSV_DRAFT：每款首行显式 draft 与 false；后续行商品级列留空。"""
    found: list[dict[str, Any]] = []
    cursor = 0
    for entry in included:
        count = int(entry["row_count"])
        block = rows[cursor : cursor + count]
        cursor += count
        for offset, row in enumerate(block):
            values = dict(zip(EXPORT_COLUMNS, row))
            if offset == 0:
                if values[COLUMN_STATUS] != STATUS_VALUE:
                    found.append(
                        {
                            "row": cursor - count + 1,
                            "column": COLUMN_STATUS,
                            "product_id": entry["product_id"],
                            "reason": "首行必须显式写 draft",
                        }
                    )
                if values[COLUMN_PUBLISHED] != PUBLISHED_VALUE:
                    found.append(
                        {
                            "row": cursor - count + 1,
                            "column": COLUMN_PUBLISHED,
                            "product_id": entry["product_id"],
                            "reason": "首行必须显式写 false",
                        }
                    )
                if not values[COLUMN_TITLE]:
                    found.append(
                        {
                            "row": cursor - count + 1,
                            "column": COLUMN_TITLE,
                            "product_id": entry["product_id"],
                            "reason": "首行必须有标题",
                        }
                    )
                if not values[COLUMN_DESCRIPTION]:
                    found.append(
                        {
                            "row": cursor - count + 1,
                            "column": COLUMN_DESCRIPTION,
                            "product_id": entry["product_id"],
                            "reason": "首行正文必须含卖点",
                        }
                    )
            else:
                for column in PRODUCT_LEVEL_COLUMNS:
                    if values[column]:
                        found.append(
                            {
                                "row": cursor - count + offset + 1,
                                "column": column,
                                "product_id": entry["product_id"],
                                "reason": "同款后续行的商品级列必须留空",
                            }
                        )
            if values[COLUMN_HANDLE] != entry["handle"]:
                found.append(
                    {
                        "row": cursor - count + offset + 1,
                        "column": COLUMN_HANDLE,
                        "product_id": entry["product_id"],
                        "reason": "同款所有行必须复用同一个 handle",
                    }
                )
    return found


# --- 视图 ---------------------------------------------------------------


def _export_view(record: dict[str, Any]) -> dict[str, Any]:
    """响应体：只给摘要、行数与冻结明细；**不含存储键、磁盘地址或任何外链**。"""
    return {
        "export_version": EXPORT_VERSION,
        "capability": CAPABILITY,
        "mode": MODE,
        "model": REPLAY_MODEL_ID,
        "display_name": REPLAY_DISPLAY_NAME,
        "export_id": record["export_id"],
        "scope_id": record["scope_id"],
        "actor": record["actor"],
        "status": record["status"],
        "status_label": DRAFT_WRITTEN_LABEL,
        "notices": _notices(),
        "preview_id": record["preview_id"],
        "preview_digest": record["preview_digest"],
        "selection_digest": record["selection_digest"],
        "template": {
            "version": record["template_version"],
            "columns": list(record["template_columns"]),
            "max_option_groups": MAX_OPTION_GROUPS,
            "status_value": STATUS_VALUE,
            "published_on_online_store": False,
            "encoding": record["encoding"],
        },
        "included": list(record["included"]),
        "excluded": list(record["excluded"]),
        "counts": {
            "products": int(record["product_count"]),
            "skus": int(record["sku_count"]),
            "rows": int(record["row_count"]),
            "excluded_products": len(record["excluded"]),
        },
        "file": {
            "written": True,
            "digest": record["file_digest"],
            "size_bytes": int(record["file_size_bytes"]),
            "row_count": int(record["row_count"]),
            "encoding": record["encoding"],
            "local_private_volume": True,
            "readback_verified": bool(record["readback_verified"]),
            "download_available": bool(record["downloadable"]),
        },
        "no_image_confirmation": {
            "acknowledged": bool(record["ack_no_images"]),
            "label": NO_IMAGE_ACK_LABEL,
            "notice": IMAGE_PREVIEW_NOTICE,
            "csv_contains_images": False,
            "exported_image_columns": [],
        },
        "approved_for_export": bool(record["approved_for_export"]),
        "readback_verified": bool(record["readback_verified"]),
        "download_available": bool(record["downloadable"]),
        "final_status_reached": False,
        "created_at": record.get("created_at"),
        "guarantees": _guarantees(),
    }


def _replay_body(record: dict[str, Any]) -> dict[str, Any]:
    body = _export_view(record)
    body["replayed"] = True
    body["message"] = "同一幂等键重试：返回已登记的同一个导出，未新建任何文件。"
    return body


# --- 导出 ---------------------------------------------------------------


def _request_fingerprint(payload: dict[str, Any]) -> str:
    return _digest_of(payload)


def create_export(
    *,
    scope_id: str,
    targets: Any,
    preview_id: Any,
    preview_digest: Any,
    selection: Any,
    ack_no_images: Any,
    idempotency_key: Any,
    actor: str,
    export_store: DraftCsvStore | None = None,
    claim_store: Any | None = None,
    revision_store: Any | None = None,
    review_store: Any | None = None,
    listing_source: Any | None = None,
) -> ExportOutcome:
    """按冻结清单写出本地私有无图草稿 CSV。

    顺序：幂等键查重 → #31 的选择与时效闸门 → 取回逐款数据 → 渲染与校验 →
    同卷临时文件 + 原子改名 → 登记记录。任何一步失败都不产生成功回执，也不留残片。

    ``export_store`` 是本模块自己的导出记录存储；``claim_store`` 是 #30 的审批存储，
    本模块对它只有读权限。
    """
    active_store = _resolve_store(export_store)
    active_listings = claim_review._resolve_listing_source(listing_source)

    idem_key = _text(idempotency_key, MAX_IDEMPOTENCY_KEY_LENGTH)
    if not idem_key:
        return _error(
            IDEMPOTENCY_KEY_REQUIRED_CODE, "导出必须携带 Idempotency-Key 请求头", 400
        )

    fingerprint = _request_fingerprint(
        {
            "scope_id": scope_id,
            "targets": targets,
            "preview_id": _text(preview_id, MAX_ID_LENGTH),
            "preview_digest": _text(preview_digest, 128),
            "selection": selection,
            "ack_no_images": ack_no_images,
        }
    )

    # 同键重试只建一个导出 ID：已有记录直接重放，不写任何新文件。
    try:
        existing = active_store.find_by_key(scope_id, idem_key)
    except DraftCsvStoreError:
        LOGGER.error("draft csv rejected: export storage unavailable")
        return _error(EXPORT_WRITE_FAILED_CODE, "导出存储暂不可用；未产生任何文件", 503)
    if existing is not None:
        if existing["request_fingerprint"] != fingerprint:
            return _error(
                IDEMPOTENCY_CONFLICT_CODE,
                "相同 Idempotency-Key 的请求体与首次请求不一致",
                409,
            )
        return ExportOutcome(200, _replay_body(existing), True)

    gate = local_preview.verify_selection(
        scope_id=scope_id,
        targets=targets,
        preview_id=_text(preview_id, MAX_ID_LENGTH),
        preview_digest=_text(preview_digest, 128),
        selection=selection,
        ack_no_images=ack_no_images,
        store=claim_store,
        revision_store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
    )
    if not gate.succeeded:
        # 预检过期、空集、漏变体、非法范围、未确认无图：一律不写文件、不建记录。
        return _gate_failure(gate)

    outcome = local_preview.read_preview(
        scope_id=scope_id,
        targets=targets,
        store=claim_store,
        revision_store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
    )
    if not outcome.succeeded:
        return _gate_failure(outcome)
    preview = outcome.body

    # 两次读取之间上下文可能变化：摘要对不上就按过期拒绝，绝不拿旧预检导出。
    if (
        preview["preview_id"] != gate.body["preview_id"]
        or preview["preview_digest"] != gate.body["preview_digest"]
    ):
        return _error(
            PREVIEW_CHANGED_CODE,
            "预检已过期：目标版本、在册集合或排除项已变化，必须重新预检。",
            409,
            requested_preview_id=gate.body["preview_id"],
            requested_preview_digest=gate.body["preview_digest"],
            current_preview_id=preview["preview_id"],
            current_preview_digest=preview["preview_digest"],
        )

    if tuple(preview["export_contract"]["columns"]) != EXPORT_COLUMNS:
        return _error(
            TEMPLATE_MISMATCH_CODE,
            "预检使用的模板版本与本地 v1 的 11 列顺序不一致：必须先对齐模板版本。",
            409,
            template_version=TEMPLATE_VERSION,
            preview_columns=list(preview["export_contract"]["columns"]),
            expected_columns=list(EXPORT_COLUMNS),
        )
    if str(preview["export_contract"]["version"]) != TEMPLATE_VERSION:
        return _error(
            TEMPLATE_MISMATCH_CODE,
            "预检使用的模板版本与本地 v1 不一致：必须先对齐模板版本。",
            409,
            template_version=TEMPLATE_VERSION,
            preview_template_version=str(preview["export_contract"]["version"]),
        )

    column_problems = _column_violations()
    if column_problems:  # pragma: no cover - 固定表头是模块内的封闭集合
        return _error(
            local_preview.RULE_LOCAL_ONLY,
            "表头出现图像、路径、链接、报价或库存列：违反本地无图草稿契约。",
            422,
            columns=column_problems,
        )

    rows, included, failure = _build_rows(
        scope_id=scope_id,
        preview=preview,
        selection=gate.body["selection"],
        listing_source=active_listings,
    )
    if failure is not None:
        return failure

    draft_problems = _draft_violations(rows, included)
    if draft_problems:
        return _error(
            CSV_DRAFT_VIOLATION_CODE,
            "首行必须显式设置草稿与在线商店不可见，后续行商品级列必须留空。",
            422,
            field_errors=draft_problems,
        )

    formula_problems = _formula_violations(rows, included)
    if formula_problems:
        return _error(
            FORMULA_RISK_CODE,
            "有字段可能被电子表格解释为公式：已定位，未改写任何已审批内容。",
            422,
            field_errors=formula_problems,
        )

    local_only_problems = _local_only_violations(rows, included)
    if local_only_problems:
        return _error(
            LOCAL_ONLY_VIOLATION_CODE,
            "字段里出现本地路径、图链或图像引用：已定位，未改写任何已审批内容。",
            422,
            field_errors=local_only_problems,
        )

    data = render_csv(rows)
    # 写盘前自检：渲染结果按同一套方言回读必须逐字一致（换行、双引号、逗号）。
    if parse_csv(data) != [list(EXPORT_COLUMNS)] + rows:  # pragma: no cover - 渲染是确定性的
        return _error(
            EXPORT_WRITE_FAILED_CODE,
            "渲染结果回读不一致：未写出任何文件。",
            500,
        )

    export_id = generate_export_id()
    storage_key = generate_storage_key()
    try:
        write_export_file(storage_key, data)
    except ExportFileError:
        LOGGER.error("draft csv rejected: private volume write failed")
        return _error(
            EXPORT_WRITE_FAILED_CODE,
            "本地私有卷写入失败：未产生成功回执，也没有可下载的残片；可安全重试。",
            503,
        )

    record = {
        "export_id": export_id,
        "scope_id": scope_id,
        "idempotency_key": idem_key,
        "request_fingerprint": fingerprint,
        "actor": _text(actor, MAX_ID_LENGTH) or "admin",
        "preview_id": str(preview["preview_id"]),
        "preview_digest": str(preview["preview_digest"]),
        "selection_digest": str(gate.body["selection"]["selection_digest"]),
        "template_version": TEMPLATE_VERSION,
        "template_columns": list(EXPORT_COLUMNS),
        "included": included,
        "excluded": list(preview["excluded"]),
        "product_count": len(included),
        "sku_count": len(rows),
        "row_count": len(rows),
        "file_digest": hashlib.sha256(data).hexdigest(),
        "file_size_bytes": len(data),
        "storage_key": storage_key,
        "encoding": CSV_ENCODING,
        "status": "written",
        "ack_no_images": True,
        # 只有人工 admin 会话能走到这里；机器不能替人导出。
        "approved_for_export": True,
        "readback_verified": False,
        "downloadable": False,
    }

    try:
        active_store.commit({"records": [record]})
    except ExportKeyTakenError:
        # 并发同键：本次不写任何记录，回收刚写出的文件，返回先写入的那个导出。
        discard_export_file(storage_key)
        try:
            stored = active_store.find_by_key(scope_id, idem_key)
        except DraftCsvStoreError:
            return _error(EXPORT_WRITE_FAILED_CODE, "导出登记失败", 503)
        if stored is None:  # pragma: no cover - 唯一锚点冲突必然有记录
            return _error(EXPORT_WRITE_FAILED_CODE, "导出登记失败", 503)
        if stored["request_fingerprint"] != fingerprint:
            return _error(
                IDEMPOTENCY_CONFLICT_CODE,
                "相同 Idempotency-Key 的请求体与首次请求不一致",
                409,
            )
        return ExportOutcome(200, _replay_body(stored), True)
    except DraftCsvStoreError:
        discard_export_file(storage_key)
        LOGGER.error("draft csv rejected: export storage unavailable")
        return _error(
            EXPORT_WRITE_FAILED_CODE,
            "导出登记失败：未产生成功回执，也没有可下载的残片；可安全重试。",
            503,
        )

    # 响应体用从存储读回的记录，不用刚构造的字典。
    try:
        stored = active_store.find_export(scope_id, export_id)
    except DraftCsvStoreError:
        discard_export_file(storage_key)
        LOGGER.error("draft csv rejected: export storage unavailable")
        return _error(
            EXPORT_WRITE_FAILED_CODE,
            "导出登记失败：未产生成功回执，也没有可下载的残片；可安全重试。",
            503,
        )
    if stored is None:  # pragma: no cover - 提交成功后必然读得到
        discard_export_file(storage_key)
        return _error(EXPORT_WRITE_FAILED_CODE, "导出登记失败", 503)

    body = _export_view(stored)
    body["replayed"] = False
    body["message"] = "本地草稿已生成：只写本地私有卷，未回读，未提供下载入口。"
    return ExportOutcome(202, body, True)


def read_export(
    *, scope_id: str, export_id: Any, export_store: DraftCsvStore | None = None
) -> ExportOutcome:
    """读取单条导出记录：冻结的纳入与排除明细、模板版本与文件摘要。"""
    active_store = _resolve_store(export_store)
    identifier = _text(export_id, MAX_ID_LENGTH)
    if not identifier or not EXPORT_ID_PATTERN.fullmatch(identifier):
        return _error(EXPORT_NOT_FOUND_CODE, "指定的导出不存在", 404)
    record = active_store.find_export(scope_id, identifier)
    if record is None:
        return _error(EXPORT_NOT_FOUND_CODE, "指定的导出不存在", 404)
    return ExportOutcome(200, _export_view(record), True)


def list_exports(
    *,
    scope_id: str,
    limit: Any = DEFAULT_LIST_LIMIT,
    export_store: DraftCsvStore | None = None,
) -> ExportOutcome:
    """导出历史：按创建时间倒序，只返回本范围的记录。"""
    active_store = _resolve_store(export_store)
    try:
        bounded = int(limit) if limit is not None else DEFAULT_LIST_LIMIT
    except (TypeError, ValueError):
        return _error("INVALID_QUERY", "查询参数不合法", 422)
    if bounded < 1 or bounded > MAX_LIST_LIMIT:
        return _error("INVALID_QUERY", "查询参数不合法", 422)
    records = active_store.list_exports(scope_id, bounded)
    return ExportOutcome(
        200,
        {
            "export_version": EXPORT_VERSION,
            "capability": CAPABILITY,
            "mode": MODE,
            "scope_id": scope_id,
            "items": [_export_view(record) for record in records],
            "next_cursor": None,
            "notices": _notices(),
            "guarantees": _guarantees(),
        },
        True,
    )
