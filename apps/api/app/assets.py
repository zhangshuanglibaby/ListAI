# -*- coding: utf-8 -*-
"""本地资料暂存与受控读取（任务 09）。

- 身份由服务端生成的 ``asset_id`` 决定；原文件名只用于展示，永远不参与存储路径；
- 存储键由服务端随机生成且不可猜测，磁盘地址不出现在任何响应中；
- 上传按（范围, 内容摘要, 用途）去重：同一范围内内容完全相同的资料不重复建档，
  但去重不替代 Idempotency-Key——请求重放仍由幂等记录决定；
- 格式、尺寸、解析规模与解析时间都有上限：只接受 XLSX、纯文本、PNG 与 JPEG；
  声明类型与实际内容不符（伪造格式）、文本含主动脚本标记一律拒绝；
- 只做结构探测：不打开表格引擎，不执行公式、宏或外链，也不解压任何部件到磁盘；
- 读取按范围过滤：跨范围读取查不到（404），内容流必须经过会话认证；
- 暂存过期与演示重置只清理范围内未被引用且用途不是 ``test_set`` 的文件；
  删除失败时写入 ``asset_cleanup_tasks`` 记录为待清理，可追踪且不影响其他数据。
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import re
import secrets
import threading
import time
import zipfile
import zlib
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote

from sqlalchemy import text

from .db import create_database_engine

LOGGER = logging.getLogger("listai.assets")

PRIVATE_DATA_DIR_ENV = "LISTAI_PRIVATE_DATA_DIR"
DEFAULT_PRIVATE_DATA_DIR = "/data/private"

# --- 上限 -------------------------------------------------------------

MAX_BYTES = 10_485_760
MULTIPART_OVERHEAD_BYTES = 1_048_576
MAX_MULTIPART_PARTS = 16
MAX_PART_HEADER_BYTES = 8_192
MAX_FIELD_VALUE_BYTES = 1_024

MAX_ORIGINAL_FILENAME_LENGTH = 255
MAX_SCOPE_ID_LENGTH = 128
MAX_ARCHIVE_ENTRIES = 512
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 64 * 1024 * 1024
MAX_PART_PROBE_BYTES = 256 * 1024
PARSE_DEADLINE_SECONDS = 5.0
READ_DEADLINE_SECONDS = 15.0
STAGED_TTL_SECONDS = 24 * 60 * 60
CLEANUP_BATCH_LIMIT = 200

# --- 取值 -------------------------------------------------------------

PURPOSE_IMPORT_SOURCE = "import_source"
PURPOSE_TEST_SET = "test_set"
VALID_PURPOSES: tuple[str, ...] = (PURPOSE_IMPORT_SOURCE, PURPOSE_TEST_SET)

STAGED_STATUS = "staged"
PERSISTED_STATUS = "persisted"
VALID_STATUSES: tuple[str, ...] = (STAGED_STATUS, PERSISTED_STATUS)

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
TEXT_MIME = "text/plain"
PNG_MIME = "image/png"
JPEG_MIME = "image/jpeg"
ALLOWED_MIME_TYPES: tuple[str, ...] = (XLSX_MIME, TEXT_MIME, PNG_MIME, JPEG_MIME)

DEFAULT_FILENAME = "未命名文件"

ASSET_ID_PATTERN = re.compile(r"^ast-[0-9a-f]{32}$")
STORAGE_KEY_PATTERN = re.compile(r"^[0-9a-f]{32}$")
SCOPE_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
SHEET_TAG_PATTERN = re.compile(rb"<\s*(?:[A-Za-z0-9_.-]+:)?sheet[\s/>]")
NAME_PARAM_PATTERN = re.compile(rb'name\s*=\s*"([^"]*)"')
NAME_PARAM_BARE_PATTERN = re.compile(rb"name\s*=\s*([^;\s]+)")
FILENAME_PARAM_PATTERN = re.compile(rb'filename\s*=\s*"([^"]*)"')
FILENAME_PARAM_BARE_PATTERN = re.compile(rb"filename\s*=\s*([^;\s]+)")

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
PNG_IHDR_OFFSET = 12
PNG_IHDR = b"IHDR"
JPEG_MAGIC = b"\xff\xd8\xff"
ACTIVE_SCRIPT_MARKER = b"<script"

SELECT_COLUMNS = (
    "asset_id, scope_id, purpose, digest, original_filename, size_bytes, "
    "mime_type, storage_key, status, referenced, created_at, expires_at"
)

# 与迁移 0006_assets 保持一致；使用 IF NOT EXISTS，迁移未执行时按需补建。
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS assets (
        asset_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        purpose TEXT NOT NULL CHECK (purpose IN ('import_source', 'test_set')),
        digest TEXT NOT NULL,
        original_filename TEXT NOT NULL,
        size_bytes BIGINT NOT NULL CHECK (size_bytes >= 0),
        mime_type TEXT NOT NULL,
        storage_key TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL DEFAULT 'staged'
            CHECK (status IN ('staged', 'persisted')),
        referenced BOOLEAN NOT NULL DEFAULT FALSE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        expires_at TIMESTAMPTZ,
        UNIQUE (scope_id, digest, purpose)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_assets_scope_created "
    "ON assets (scope_id, created_at, asset_id)",
    """
    CREATE TABLE IF NOT EXISTS asset_cleanup_tasks (
        id BIGSERIAL PRIMARY KEY,
        asset_id TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        storage_key TEXT NOT NULL,
        reason TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending', 'done')),
        last_error TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_asset_cleanup_tasks_scope "
    "ON asset_cleanup_tasks (scope_id, status)",
)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False


# --- 异常 -------------------------------------------------------------


class AssetStoreError(RuntimeError):
    """资料存储不可用；调用方应返回通用错误，不泄漏细节。"""


class AssetFormatRejected(ValueError):
    """格式不支持、声明类型与内容不符或含主动脚本标记。"""


class AssetTooLarge(ValueError):
    """内容超过大小上限。"""


class AssetReadTimeout(RuntimeError):
    """读取或解析超出时间预算。"""


class ParseDeadlineExceeded(Exception):
    """解析检查点超时；调用方按格式拒绝处理。"""


class InvalidMultipart(ValueError):
    """请求体不是可解析的 multipart/form-data。"""


# --- 记录 -------------------------------------------------------------


@dataclass(frozen=True)
class AssetRecord:
    """一份暂存资料；身份是 asset_id，原文件名只是展示属性。"""

    asset_id: str
    scope_id: str
    purpose: str
    digest: str
    original_filename: str
    size_bytes: int
    mime_type: str
    storage_key: str
    status: str
    referenced: bool
    created_at: datetime
    expires_at: datetime | None

    def to_payload(self) -> dict[str, Any]:
        """对外元数据：只包含身份、摘要与展示字段，不含存储键或磁盘地址。"""
        return {
            "asset_id": self.asset_id,
            "digest": self.digest,
            "purpose": self.purpose,
            "original_filename": self.original_filename,
            "size_bytes": int(self.size_bytes),
            "mime_type": self.mime_type,
            "scope_id": self.scope_id,
            "status": self.status,
        }


@dataclass(frozen=True)
class MultipartPart:
    """multipart/form-data 的一个部件。"""

    name: str
    filename: str | None
    content_type: str | None
    data: bytes

    @property
    def is_file(self) -> bool:
        return self.filename is not None


# --- 纯函数：身份与命名 -----------------------------------------------


def generate_asset_id() -> str:
    """服务端生成的不可猜测身份。"""
    return f"ast-{secrets.token_hex(16)}"


def generate_storage_key() -> str:
    """服务端生成的存储键；与原文件名、身份标识都无关。"""
    return secrets.token_hex(16)


def is_valid_asset_id(value: Any) -> bool:
    """只接受服务端生成的标识格式。

    任何含路径分隔符、反斜杠或 ``..`` 的值都不是合法身份，一律按不存在处理。
    """
    if not isinstance(value, str):
        return False
    candidate = value.strip()
    if not candidate or len(candidate) > 64:
        return False
    if "/" in candidate or "\\" in candidate or ".." in candidate:
        return False
    return bool(ASSET_ID_PATTERN.fullmatch(candidate))


def is_valid_scope_id(value: Any) -> bool:
    """范围标识只用于过滤，不参与存储路径；仍然拒绝分隔符与 ``..``。"""
    if not isinstance(value, str):
        return False
    candidate = value.strip()
    if not candidate or len(candidate) > MAX_SCOPE_ID_LENGTH:
        return False
    if "/" in candidate or "\\" in candidate or ".." in candidate:
        return False
    return bool(SCOPE_ID_PATTERN.fullmatch(candidate))


def normalize_original_filename(value: Any) -> str:
    """原文件名只用于展示：去掉目录部分与控制字符，并限制长度。"""
    candidate = value if isinstance(value, str) else ""
    candidate = candidate.replace("\\", "/")
    candidate = candidate.split("/")[-1]
    candidate = "".join(char for char in candidate if char.isprintable()).strip()
    if candidate in ("", ".", ".."):
        return DEFAULT_FILENAME
    if len(candidate) > MAX_ORIGINAL_FILENAME_LENGTH:
        candidate = candidate[:MAX_ORIGINAL_FILENAME_LENGTH]
    return candidate


def normalize_mime(value: Any) -> str:
    """去掉参数并统一大小写。"""
    candidate = value if isinstance(value, str) else ""
    return candidate.split(";")[0].strip().lower()


def compute_digest(data: bytes) -> str:
    """内容摘要：sha256 的 64 位小写十六进制。"""
    return hashlib.sha256(data).hexdigest()


def content_disposition(filename: str) -> str:
    """下载响应头：只带展示用文件名，不含任何磁盘地址。"""
    safe = normalize_original_filename(filename)
    fallback = re.sub(r"[^A-Za-z0-9._-]", "_", safe) or "asset"
    encoded = quote(safe, safe="")
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{encoded}"


# --- 解析预算 ---------------------------------------------------------


class ParseDeadline:
    """解析时间预算；在检查点超时时抛出 ParseDeadlineExceeded。"""

    def __init__(self, seconds: float = PARSE_DEADLINE_SECONDS) -> None:
        self._deadline = time.monotonic() + float(seconds)

    def check(self) -> None:
        if time.monotonic() > self._deadline:
            raise ParseDeadlineExceeded("parse deadline exceeded")


# --- 内容探测 ---------------------------------------------------------


def contains_active_script(data: bytes) -> bool:
    """主动脚本标记（<script），不区分大小写。"""
    return ACTIVE_SCRIPT_MARKER in data.lower()


def _looks_like_text(data: bytes) -> bool:
    if b"\x00" in data:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _read_archive_part(
    archive: zipfile.ZipFile, name: str, deadline: ParseDeadline
) -> bytes | None:
    """只读取有限字节用于结构探测；不落盘、不解压到文件系统。"""
    try:
        info = archive.getinfo(name)
    except KeyError:
        return None
    if info.file_size < 0 or info.file_size > MAX_PART_PROBE_BYTES:
        return None
    deadline.check()
    try:
        with archive.open(info, "r") as handle:
            data = handle.read(MAX_PART_PROBE_BYTES + 1)
    except (zipfile.BadZipFile, OSError, ValueError, zlib.error):
        return None
    if len(data) > MAX_PART_PROBE_BYTES:
        return None
    return data


def _looks_like_xlsx(data: bytes, deadline: ParseDeadline) -> bool:
    """XLSX 结构探测：必须是 ZIP 容器，且同时具备内容类型部件、工作簿部件与工作表声明。"""
    if not data.startswith(b"PK"):
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            deadline.check()
            if not infos or len(infos) > MAX_ARCHIVE_ENTRIES:
                return False

            names: set[str] = set()
            total_uncompressed = 0
            for info in infos:
                deadline.check()
                name = info.filename
                normalized = name.replace("\\", "/")
                if normalized.startswith("/") or ".." in normalized.split("/"):
                    return False
                if info.file_size < 0:
                    return False
                total_uncompressed += info.file_size
                if total_uncompressed > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                    return False
                names.add(normalized)

            if "[Content_Types].xml" not in names:
                return False
            if "xl/workbook.xml" not in names:
                return False
            if not any(
                name.startswith("xl/worksheets/") and name.endswith(".xml")
                for name in names
            ):
                return False
            # 宏部件不作为 XLSX 接受：本任务不执行宏，也不暂存带宏的工作簿。
            if any(name.lower().endswith("vbaproject.bin") for name in names):
                return False

            content_types = _read_archive_part(archive, "[Content_Types].xml", deadline)
            workbook = _read_archive_part(archive, "xl/workbook.xml", deadline)
            if content_types is None or workbook is None:
                return False
            if b"spreadsheetml" not in content_types.lower():
                return False
            if not SHEET_TAG_PATTERN.search(workbook):
                return False
            if contains_active_script(content_types) or contains_active_script(workbook):
                return False
            return True
    except ParseDeadlineExceeded:
        raise
    except (zipfile.BadZipFile, OSError, ValueError, zlib.error):
        return False


def detect_mime(data: bytes, deadline: ParseDeadline) -> str | None:
    """按内容判断真实类型；无法识别返回 None。"""
    deadline.check()
    if data.startswith(PNG_MAGIC):
        if len(data) < PNG_IHDR_OFFSET + len(PNG_IHDR):
            return None
        if data[PNG_IHDR_OFFSET : PNG_IHDR_OFFSET + len(PNG_IHDR)] != PNG_IHDR:
            return None
        return PNG_MIME
    if data.startswith(JPEG_MAGIC):
        return JPEG_MIME
    if _looks_like_xlsx(data, deadline):
        return XLSX_MIME
    if _looks_like_text(data):
        return TEXT_MIME
    return None


def validate_upload(declared_mime: Any, data: bytes) -> str:
    """校验格式与内容；通过时返回登记用的 mime_type。

    尺寸超限抛 AssetTooLarge；格式不支持、伪造格式或含主动脚本标记抛
    AssetFormatRejected。校验在任何建档动作之前完成，被拒的请求不会建档。
    """
    if len(data) > MAX_BYTES:
        raise AssetTooLarge("asset exceeds size limit")

    deadline = ParseDeadline()
    declared = normalize_mime(declared_mime)
    if declared not in ALLOWED_MIME_TYPES:
        raise AssetFormatRejected("declared type is not supported")

    try:
        detected = detect_mime(data, deadline)
    except ParseDeadlineExceeded as exc:
        raise AssetFormatRejected("content inspection exceeded time budget") from exc

    if detected is None or detected != declared:
        raise AssetFormatRejected("declared type does not match content")

    if detected == TEXT_MIME and contains_active_script(data):
        raise AssetFormatRejected("active script marker in text")

    return declared


# --- multipart 解析（标准库实现，不依赖第三方解析器） -----------------


def _extract_boundary(content_type: str) -> bytes | None:
    candidate = content_type or ""
    if not candidate.lower().startswith("multipart/form-data"):
        return None
    for chunk in candidate.split(";")[1:]:
        key, _, raw_value = chunk.partition("=")
        if key.strip().lower() != "boundary":
            continue
        value = raw_value.strip()
        if value.startswith('"') and value.endswith('"') and len(value) >= 2:
            value = value[1:-1]
        if not value:
            return None
        return value.encode("utf-8", errors="strict")
    return None


def _decode_header_value(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace").strip()


def _parse_part_headers(head: bytes) -> dict[str, str]:
    headers: dict[str, str] = {}
    for line in head.split(b"\n"):
        line = line.rstrip(b"\r")
        if not line:
            continue
        key, sep, value = line.partition(b":")
        if not sep:
            continue
        headers[_decode_header_value(key).lower()] = _decode_header_value(value)
    return headers


def _disposition_param(raw: bytes, quoted: re.Pattern[bytes], bare: re.Pattern[bytes]) -> str | None:
    match = quoted.search(raw) or bare.search(raw)
    if match is None:
        return None
    return _decode_header_value(match.group(1))


def parse_multipart(body: bytes, content_type: str) -> list[MultipartPart]:
    """解析 multipart/form-data；只按分隔符切分，不改动部件的原始字节。"""
    boundary = _extract_boundary(content_type)
    if boundary is None:
        raise InvalidMultipart("content type is not multipart/form-data")

    delimiter = b"--" + boundary
    segments = body.split(delimiter)
    if len(segments) < 2:
        raise InvalidMultipart("multipart body has no parts")

    parts: list[MultipartPart] = []
    for segment in segments[1:]:
        if segment.startswith(b"--"):
            break
        if segment.startswith(b"\r\n"):
            segment = segment[2:]
        elif segment.startswith(b"\n"):
            segment = segment[1:]

        head, separator, data = segment.partition(b"\r\n\r\n")
        if not separator:
            head, separator, data = segment.partition(b"\n\n")
        if not separator:
            raise InvalidMultipart("multipart part has no header block")
        if len(head) > MAX_PART_HEADER_BYTES:
            raise InvalidMultipart("multipart part headers are too large")

        if data.endswith(b"\r\n"):
            data = data[:-2]
        elif data.endswith(b"\n"):
            data = data[:-1]

        headers = _parse_part_headers(head)
        disposition = headers.get("content-disposition", "")
        raw_disposition = head
        name = _disposition_param(
            raw_disposition, NAME_PARAM_PATTERN, NAME_PARAM_BARE_PATTERN
        )
        filename = _disposition_param(
            raw_disposition, FILENAME_PARAM_PATTERN, FILENAME_PARAM_BARE_PATTERN
        )
        if not name:
            continue
        if filename is not None and len(data) > MAX_BYTES:
            raise AssetTooLarge("asset exceeds size limit")
        if filename is None and len(data) > MAX_FIELD_VALUE_BYTES:
            raise InvalidMultipart("form field value is too large")

        parts.append(
            MultipartPart(
                name=name,
                filename=filename,
                content_type=headers.get("content-type"),
                data=data,
            )
        )
        if len(parts) > MAX_MULTIPART_PARTS:
            raise InvalidMultipart("too many multipart parts")

    if not parts:
        raise InvalidMultipart("multipart body has no usable parts")
    return parts


async def read_request_body(request: Any, max_bytes: int, deadline_seconds: float) -> bytes:
    """按字节预算与时间预算读取请求体。"""
    chunks: list[bytes] = []
    total = 0
    started = time.monotonic()
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise AssetTooLarge("request body exceeds budget")
        if time.monotonic() - started > deadline_seconds:
            raise AssetReadTimeout("request body read exceeded time budget")
        chunks.append(chunk)
    return b"".join(chunks)


# --- 本地私有存储 -----------------------------------------------------


def _private_root() -> Path:
    return Path(os.environ.get(PRIVATE_DATA_DIR_ENV) or DEFAULT_PRIVATE_DATA_DIR)


def _assets_dir() -> Path:
    return _private_root() / "assets"


def _blob_path(storage_key: str) -> Path:
    return _assets_dir() / storage_key


def write_blob(storage_key: str, data: bytes) -> None:
    """把内容写入服务端生成的存储键；不跟随符号链接，不复用已有文件。"""
    if not STORAGE_KEY_PATTERN.fullmatch(storage_key or ""):
        raise AssetStoreError("asset storage unavailable")
    directory = _assets_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        raise AssetStoreError("asset storage unavailable") from exc
    if directory.is_symlink():
        raise AssetStoreError("asset storage unavailable")

    target = _blob_path(storage_key)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(str(target), flags, 0o600)
    except OSError as exc:
        raise AssetStoreError("asset storage unavailable") from exc
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        try:
            os.unlink(str(target))
        except OSError:
            pass
        raise AssetStoreError("asset storage unavailable") from exc


def read_blob(storage_key: str) -> bytes | None:
    """读取内容；缺失、是符号链接或超出上限时返回 None（不触达其他文件）。"""
    if not STORAGE_KEY_PATTERN.fullmatch(storage_key or ""):
        return None
    target = _blob_path(storage_key)
    try:
        if target.is_symlink():
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(str(target), flags)
    except OSError:
        return None
    try:
        with os.fdopen(descriptor, "rb") as handle:
            data = handle.read(MAX_BYTES + 1)
    except OSError:
        return None
    if len(data) > MAX_BYTES:
        return None
    return data


def remove_blob(storage_key: str) -> bool:
    """删除文件；成功返回 True，失败返回 False（由调用方记录为待清理）。"""
    if not STORAGE_KEY_PATTERN.fullmatch(storage_key or ""):
        return False
    target = _blob_path(storage_key)
    try:
        if target.is_symlink():
            return False
        os.unlink(str(target))
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


# --- 持久化后端 -------------------------------------------------------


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
            raise AssetStoreError("asset storage unavailable") from exc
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
    except AssetStoreError:
        raise
    except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
        raise AssetStoreError("asset storage unavailable") from exc
    finally:
        engine.dispose()


def _row_to_record(row: Any) -> AssetRecord:
    return AssetRecord(
        asset_id=row[0],
        scope_id=row[1],
        purpose=row[2],
        digest=row[3],
        original_filename=row[4],
        size_bytes=int(row[5]),
        mime_type=row[6],
        storage_key=row[7],
        status=row[8],
        referenced=bool(row[9]),
        created_at=row[10],
        expires_at=row[11],
    )


class DatabaseAssetBackend:
    """基于 PostgreSQL 的资料登记后端。"""

    def find_by_digest(self, scope_id: str, digest: str, purpose: str) -> AssetRecord | None:
        with _connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {SELECT_COLUMNS} FROM assets "
                    "WHERE scope_id = :scope_id AND digest = :digest "
                    "AND purpose = :purpose"
                ),
                {"scope_id": scope_id, "digest": digest, "purpose": purpose},
            ).first()
        if row is None:
            return None
        return _row_to_record(row)

    def insert(self, record: AssetRecord) -> AssetRecord:
        """写入登记；同一（范围, 摘要, 用途）已存在时返回已有记录。"""
        params = {
            "asset_id": record.asset_id,
            "scope_id": record.scope_id,
            "purpose": record.purpose,
            "digest": record.digest,
            "original_filename": record.original_filename,
            "size_bytes": int(record.size_bytes),
            "mime_type": record.mime_type,
            "storage_key": record.storage_key,
            "status": record.status,
            "referenced": record.referenced,
            "created_at": record.created_at,
            "expires_at": record.expires_at,
        }
        with _connection(write=True) as connection:
            row = connection.execute(
                text(
                    "INSERT INTO assets (asset_id, scope_id, purpose, digest, "
                    "original_filename, size_bytes, mime_type, storage_key, status, "
                    "referenced, created_at, expires_at) "
                    "VALUES (:asset_id, :scope_id, :purpose, :digest, "
                    ":original_filename, :size_bytes, :mime_type, :storage_key, "
                    ":status, :referenced, :created_at, :expires_at) "
                    "ON CONFLICT (scope_id, digest, purpose) DO NOTHING "
                    f"RETURNING {SELECT_COLUMNS}"
                ),
                params,
            ).first()
            if row is None:
                row = connection.execute(
                    text(
                        f"SELECT {SELECT_COLUMNS} FROM assets "
                        "WHERE scope_id = :scope_id AND digest = :digest "
                        "AND purpose = :purpose"
                    ),
                    {
                        "scope_id": record.scope_id,
                        "digest": record.digest,
                        "purpose": record.purpose,
                    },
                ).first()
        if row is None:
            raise AssetStoreError("asset storage unavailable")
        return _row_to_record(row)

    def get(self, scope_id: str, asset_id: str) -> AssetRecord | None:
        with _connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {SELECT_COLUMNS} FROM assets "
                    "WHERE asset_id = :asset_id AND scope_id = :scope_id"
                ),
                {"asset_id": asset_id, "scope_id": scope_id},
            ).first()
        if row is None:
            return None
        return _row_to_record(row)

    def set_referenced(self, scope_id: str, asset_id: str, referenced: bool) -> None:
        """登记资料是否仍被引用；被引用的资料不参与暂存清理与过期清理。"""
        with _connection(write=True) as connection:
            connection.execute(
                text(
                    "UPDATE assets SET referenced = :referenced "
                    "WHERE asset_id = :asset_id AND scope_id = :scope_id"
                ),
                {
                    "referenced": bool(referenced),
                    "asset_id": asset_id,
                    "scope_id": scope_id,
                },
            )

    def set_persisted(self, scope_id: str, asset_id: str) -> None:
        """暂存转持久：状态改为 persisted，并清除暂存过期时间。"""
        with _connection(write=True) as connection:
            connection.execute(
                text(
                    "UPDATE assets SET status = :status, expires_at = NULL "
                    "WHERE asset_id = :asset_id AND scope_id = :scope_id"
                ),
                {
                    "status": PERSISTED_STATUS,
                    "asset_id": asset_id,
                    "scope_id": scope_id,
                },
            )

    def list_cleanup_candidates(self, scope_id: str) -> list[AssetRecord]:
        """该范围内可清理的暂存文件：未引用、已暂存且不是共享的 test_set。"""
        with _connection(write=False) as connection:
            rows = connection.execute(
                text(
                    f"SELECT {SELECT_COLUMNS} FROM assets "
                    "WHERE scope_id = :scope_id AND referenced = FALSE "
                    "AND status = :status AND purpose <> :shared_purpose "
                    "ORDER BY created_at, asset_id"
                ),
                {
                    "scope_id": scope_id,
                    "status": STAGED_STATUS,
                    "shared_purpose": PURPOSE_TEST_SET,
                },
            ).all()
        return [_row_to_record(row) for row in rows]

    def list_expired(self, now: datetime, limit: int) -> list[AssetRecord]:
        with _connection(write=False) as connection:
            rows = connection.execute(
                text(
                    f"SELECT {SELECT_COLUMNS} FROM assets "
                    "WHERE referenced = FALSE AND status = :status "
                    "AND purpose <> :shared_purpose "
                    "AND expires_at IS NOT NULL AND expires_at <= :now "
                    "ORDER BY expires_at, asset_id LIMIT :row_limit"
                ),
                {
                    "status": STAGED_STATUS,
                    "shared_purpose": PURPOSE_TEST_SET,
                    "now": now,
                    "row_limit": int(limit),
                },
            ).all()
        return [_row_to_record(row) for row in rows]

    def delete(self, asset_id: str) -> None:
        with _connection(write=True) as connection:
            connection.execute(
                text("DELETE FROM assets WHERE asset_id = :asset_id"),
                {"asset_id": asset_id},
            )

    def add_cleanup_task(
        self,
        asset_id: str,
        scope_id: str,
        storage_key: str,
        reason: str,
        last_error: str,
    ) -> None:
        """删除失败时登记为待清理，保留存储键以便后续追踪与重试。"""
        with _connection(write=True) as connection:
            connection.execute(
                text(
                    "INSERT INTO asset_cleanup_tasks "
                    "(asset_id, scope_id, storage_key, reason, status, last_error) "
                    "VALUES (:asset_id, :scope_id, :storage_key, :reason, 'pending', "
                    ":last_error)"
                ),
                {
                    "asset_id": asset_id,
                    "scope_id": scope_id,
                    "storage_key": storage_key,
                    "reason": reason,
                    "last_error": last_error,
                },
            )

    def count_pending_cleanup(self, scope_id: str) -> int:
        with _connection(write=False) as connection:
            total = connection.execute(
                text(
                    "SELECT count(*) FROM asset_cleanup_tasks "
                    "WHERE scope_id = :scope_id AND status = 'pending'"
                ),
                {"scope_id": scope_id},
            ).scalar()
        return int(total or 0)


_DEFAULT_BACKEND: Any = DatabaseAssetBackend()
_BACKEND: Any | None = None


def use_backend(backend: Any | None) -> None:
    """替换持久化后端；传入 None 恢复数据库实现（契约测试使用内存替身）。"""
    global _BACKEND
    _BACKEND = backend


def _backend() -> Any:
    return _BACKEND if _BACKEND is not None else _DEFAULT_BACKEND


# --- 暂存与读取 -------------------------------------------------------


def stage_asset(
    scope_id: str,
    purpose: str,
    original_filename: Any,
    mime_type: str,
    data: bytes,
) -> tuple[AssetRecord, bool]:
    """暂存资料；返回（记录, 是否新建）。

    同一范围内内容与用途都相同的资料不重复建档，直接返回已有身份；
    文件名不作为身份，同名不同内容得到不同身份与不同摘要。
    """
    digest = compute_digest(data)
    backend = _backend()

    existing = backend.find_by_digest(scope_id, digest, purpose)
    if existing is not None:
        return existing, False

    now = datetime.now(timezone.utc)
    record = AssetRecord(
        asset_id=generate_asset_id(),
        scope_id=scope_id,
        purpose=purpose,
        digest=digest,
        original_filename=normalize_original_filename(original_filename),
        size_bytes=len(data),
        mime_type=mime_type,
        storage_key=generate_storage_key(),
        status=STAGED_STATUS,
        referenced=False,
        created_at=now,
        expires_at=now + timedelta(seconds=STAGED_TTL_SECONDS),
    )

    write_blob(record.storage_key, data)
    try:
        stored = backend.insert(record)
    except Exception:
        remove_blob(record.storage_key)
        raise

    if stored.asset_id != record.asset_id:
        # 并发写入时去重命中已有记录：丢弃本次写入的文件，不重复建档。
        remove_blob(record.storage_key)
        return stored, False
    return stored, True


def get_asset(scope_id: str, asset_id: Any) -> AssetRecord | None:
    """按身份与范围读取登记；非法标识、跨范围或不存在都返回 None。"""
    if not is_valid_asset_id(asset_id):
        return None
    return _backend().get(scope_id, asset_id.strip())


def mark_referenced(scope_id: str, asset_id: str, referenced: bool) -> None:
    """登记资料是否仍被引用；后端不支持时静默跳过，不影响当前请求。"""
    setter = getattr(_backend(), "set_referenced", None)
    if setter is None:
        return
    setter(scope_id, asset_id, bool(referenced))


def read_asset_content(record: AssetRecord) -> bytes | None:
    """读取受控内容；文件缺失、是符号链接或超出上限时返回 None。"""
    return read_blob(record.storage_key)


# --- 清理 -------------------------------------------------------------


def count_scope_data(scope_id: str) -> dict[str, int]:
    """统计该范围内将被清理的资料数量（不执行任何清理）。"""
    backend = _backend()
    candidates = backend.list_cleanup_candidates(scope_id)
    return {
        "assets": len(candidates),
        "assets_cleanup_pending": backend.count_pending_cleanup(scope_id),
    }


def _cleanup_record(record: AssetRecord, reason: str) -> bool:
    backend = _backend()
    removed = remove_blob(record.storage_key)
    if not removed:
        backend.add_cleanup_task(
            record.asset_id,
            record.scope_id,
            record.storage_key,
            reason,
            "unlink_failed",
        )
        LOGGER.warning(
            "asset cleanup deferred (asset_id=%s, reason=%s)", record.asset_id, reason
        )
    try:
        backend.delete(record.asset_id)
    except AssetStoreError:
        LOGGER.error("asset cleanup could not update registry (reason=%s)", reason)
        raise
    return removed


def cleanup_scope(scope_id: str) -> dict[str, int]:
    """清理该范围内未被引用且不是共享内容的暂存文件。

    共享内容（purpose=test_set）与其他范围的资料都不受影响；
    删除失败的文件登记为待清理并计入 assets_cleanup_pending。
    """
    backend = _backend()
    candidates = backend.list_cleanup_candidates(scope_id)
    removed = 0
    for record in candidates:
        if _cleanup_record(record, "demo_reset"):
            removed += 1
    return {
        "assets": removed,
        "assets_cleanup_pending": backend.count_pending_cleanup(scope_id),
    }


def purge_expired(limit: int = CLEANUP_BATCH_LIMIT) -> dict[str, int]:
    """清理已过期且未被引用的暂存文件；共享内容永不清理。"""
    backend = _backend()
    now = datetime.now(timezone.utc)
    candidates = backend.list_expired(now, int(limit))
    removed = 0
    for record in candidates:
        if _cleanup_record(record, "expired"):
            removed += 1
    return {
        "assets": removed,
        "assets_cleanup_pending": len(candidates) - removed,
    }


def promote_asset(scope_id: str, asset_id: str) -> bool:
    """把一份暂存资料转为持久资料；只改状态与过期时间，不改动文件内容。

    确认导入后资料由暂存转持久：持久资料不再参与过期清理。
    """
    candidate = (asset_id or "").strip()
    if not candidate:
        return False
    backend = _backend()
    record = backend.get(scope_id, candidate)
    if record is None:
        return False
    if record.status == PERSISTED_STATUS:
        return True
    setter = getattr(backend, "set_persisted", None)
    if setter is None:
        return False
    setter(scope_id, candidate)
    return True
