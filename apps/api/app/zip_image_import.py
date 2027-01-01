# -*- coding: utf-8 -*-
"""按货号批量导入 ZIP 图片（任务 46）。

- 上传的包只在**本地私有目录**里按服务端生成的存储键暂存：不做云对象存储、
  不生成公开图链、不接入任何店铺或平台发布；成功文案只声明本地校验；
- 四道结构性闸门在任何暂存动作之前判定，命中即**整包拒绝**：条目数、展开后总大小、
  压缩比与处理时间四项上限，越界路径、符号链接与嵌套压缩包；
  图片格式按「扩展名白名单 + 真实文件头」双重校验，不符的条目逐条拒绝并给原因码；
- 匹配只做**字面包含**：文件名里出现哪个既有货号就归到哪一款；出现多个货号、
  同号多款、多个规格编码或「一款多规格且文件名未指明规格」一律标为歧义，
  **保持歧义直到操作员显式给出目标**；货号解析不出既有款式时一律归孤立，
  **绝不据此新增任何规格**；
- 同名、歧义、孤立、重复四类问题各自成块逐项列出；确认只处理操作员显式选中的条目，
  目标必须是当前范围内**已存在**的款式与规格，本模块不创建任何商品或规格；
- 确认后复用本地私有访问与既有质量检查；取消与失败只回收**本次运行**新建、
  仍未被引用且仍是暂存状态的内容，绝不触碰其他运行、共享内容与已引用内容。
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import stat
import threading
import time
import uuid
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterator, Sequence

from sqlalchemy import text

from . import assets, image_quality, product_images, products, skus, supplier_links
from .db import create_database_engine

LOGGER = logging.getLogger("listai.zip_image_import")

CAPABILITY = "zip_image_import"
IMPORT_VERSION = "zip-image-import-v1"

# --- 上限（四个都必须有，且都可配置、可测试） -------------------------

MAX_ARCHIVE_BYTES = 32 * 1024 * 1024
MAX_ENTRIES = 200
MAX_TOTAL_UNCOMPRESSED_BYTES = 64 * 1024 * 1024
MAX_ENTRY_BYTES = 10_485_760
MAX_COMPRESSION_RATIO = 100
MIN_RATIO_CHECK_BYTES = 4096
MAX_PROCESS_SECONDS = 10.0

MAX_NAME_LENGTH = 255
MAX_PATH_LENGTH = 1024
MAX_RUN_ID_LENGTH = 64
MAX_CATALOG_PAGES = 200
READ_CHUNK_BYTES = 64 * 1024

# --- 格式白名单 -------------------------------------------------------

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff"

SUPPORTED_EXTENSIONS: dict[str, str] = {
    ".png": assets.PNG_MIME,
    ".jpg": assets.JPEG_MIME,
    ".jpeg": assets.JPEG_MIME,
}
SUPPORTED_MIME_TYPES: tuple[str, ...] = (assets.PNG_MIME, assets.JPEG_MIME)

ARCHIVE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".7z",
        ".apk",
        ".ar",
        ".bz2",
        ".cab",
        ".cpio",
        ".deb",
        ".dmg",
        ".docx",
        ".ear",
        ".epub",
        ".gz",
        ".iso",
        ".jar",
        ".lz",
        ".lzma",
        ".msi",
        ".odp",
        ".ods",
        ".odt",
        ".pptx",
        ".rar",
        ".rpm",
        ".tar",
        ".tgz",
        ".war",
        ".xlsm",
        ".xlsx",
        ".xz",
        ".zip",
        ".zst",
    }
)
ARCHIVE_MAGICS: tuple[bytes, ...] = (
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"PK\x07\x08",
    b"\x1f\x8b",
    b"BZh",
    b"\xfd7zXZ\x00",
    b"7z\xbc\xaf\x27\x1c",
    b"Rar!\x1a\x07",
    b"\x04\x22\x4d\x18",
)
TAR_MAGIC_OFFSET = 257
TAR_MAGIC = b"ustar"

# --- 原因码 -----------------------------------------------------------

# 结构性闸门：命中即整包拒绝。
REASON_ARCHIVE_INVALID = "ARCHIVE_INVALID"
REASON_TOO_MANY_ENTRIES = "TOO_MANY_ENTRIES"
REASON_UNSAFE_PATH = "UNSAFE_PATH"
REASON_SYMLINK_ENTRY = "SYMLINK_ENTRY"
REASON_SPECIAL_ENTRY = "SPECIAL_ENTRY"
REASON_NESTED_ARCHIVE = "NESTED_ARCHIVE"
REASON_UNCOMPRESSED_TOO_LARGE = "UNCOMPRESSED_TOO_LARGE"
REASON_COMPRESSION_RATIO_EXCEEDED = "COMPRESSION_RATIO_EXCEEDED"
REASON_PROCESS_TIMEOUT = "PROCESS_TIMEOUT"

STRUCTURAL_REASONS: tuple[str, ...] = (
    REASON_ARCHIVE_INVALID,
    REASON_TOO_MANY_ENTRIES,
    REASON_UNSAFE_PATH,
    REASON_SYMLINK_ENTRY,
    REASON_SPECIAL_ENTRY,
    REASON_NESTED_ARCHIVE,
    REASON_UNCOMPRESSED_TOO_LARGE,
    REASON_COMPRESSION_RATIO_EXCEEDED,
    REASON_PROCESS_TIMEOUT,
)

# 逐条拒绝：只影响该条目。
REASON_UNSUPPORTED_FORMAT = "UNSUPPORTED_FORMAT"
REASON_FORMAT_MISMATCH = "FORMAT_MISMATCH"
REASON_ENTRY_TOO_LARGE = "ENTRY_TOO_LARGE"
REASON_ENTRY_UNREADABLE = "ENTRY_UNREADABLE"
REASON_ASSET_UNAVAILABLE = "ASSET_UNAVAILABLE"

REASON_LABELS: dict[str, str] = {
    REASON_ARCHIVE_INVALID: "压缩包无法按 ZIP 结构读取",
    REASON_TOO_MANY_ENTRIES: "条目数超过上限",
    REASON_UNSAFE_PATH: "条目路径越界或形态不安全",
    REASON_SYMLINK_ENTRY: "条目是符号链接",
    REASON_SPECIAL_ENTRY: "条目是设备、管道或套接字等特殊文件",
    REASON_NESTED_ARCHIVE: "包内含嵌套压缩包",
    REASON_UNCOMPRESSED_TOO_LARGE: "展开后总大小超过上限",
    REASON_COMPRESSION_RATIO_EXCEEDED: "压缩比超过上限",
    REASON_PROCESS_TIMEOUT: "处理时间超过上限",
    REASON_UNSUPPORTED_FORMAT: "扩展名不在支持的图片白名单内",
    REASON_FORMAT_MISMATCH: "真实文件头与扩展名声明的图片类型不符",
    REASON_ENTRY_TOO_LARGE: "单张图片超过单份资料上限",
    REASON_ENTRY_UNREADABLE: "条目无法解压读取",
    REASON_ASSET_UNAVAILABLE: "暂存内容在本地私有目录中不可读",
}

# --- 问题块 -----------------------------------------------------------

ISSUE_DUPLICATE_FILENAME = "DUPLICATE_FILENAME"
ISSUE_AMBIGUOUS = "AMBIGUOUS"
ISSUE_ORPHAN = "ORPHAN"
ISSUE_DUPLICATE_CONTENT = "DUPLICATE_CONTENT"

ISSUE_BLOCKS: tuple[str, ...] = (
    ISSUE_DUPLICATE_FILENAME,
    ISSUE_AMBIGUOUS,
    ISSUE_ORPHAN,
    ISSUE_DUPLICATE_CONTENT,
)

ISSUE_BLOCK_LABELS: dict[str, str] = {
    ISSUE_DUPLICATE_FILENAME: "同名图片",
    ISSUE_AMBIGUOUS: "歧义图片",
    ISSUE_ORPHAN: "孤立图片",
    ISSUE_DUPLICATE_CONTENT: "重复图片",
}

AMBIGUOUS_PRODUCT_NO = "AMBIGUOUS_PRODUCT_NO"
AMBIGUOUS_SUPPLIER_PRODUCT_NO = "AMBIGUOUS_SUPPLIER_PRODUCT_NO"
AMBIGUOUS_SPEC_CODE = "AMBIGUOUS_SPEC_CODE"
AMBIGUOUS_MULTIPLE_SPECS = "AMBIGUOUS_MULTIPLE_SPECS"

ORPHAN_NO_PRODUCT_NO = "NO_PRODUCT_NO_IN_FILENAME"

AMBIGUITY_LABELS: dict[str, str] = {
    AMBIGUOUS_PRODUCT_NO: "文件名同时命中多个既有货号",
    AMBIGUOUS_SUPPLIER_PRODUCT_NO: "同一货号在范围内对应多个款式",
    AMBIGUOUS_SPEC_CODE: "文件名同时命中多个规格编码",
    AMBIGUOUS_MULTIPLE_SPECS: "该款式有多个规格，文件名未指明规格",
}

ORPHAN_LABELS: dict[str, str] = {
    ORPHAN_NO_PRODUCT_NO: "文件名里没有任何既有货号；不猜配，也不新增规格",
}

LEVEL_STYLE = "style"
LEVEL_SPEC = "spec"
LEVEL_UNRESOLVED = "unresolved"

# --- 运行状态（刻意不使用任何业务确认语义） ---------------------------

STATUS_PREVIEWED = "previewed"
STATUS_APPLIED = "applied"
STATUS_CANCELLED = "cancelled"
STATUS_FAILED = "failed"
VALID_STATUSES: tuple[str, ...] = (
    STATUS_PREVIEWED,
    STATUS_APPLIED,
    STATUS_CANCELLED,
    STATUS_FAILED,
)

# --- 选择与运行级错误码 -----------------------------------------------

SELECTION_EMPTY = "EMPTY_SELECTION"
SELECTION_DUPLICATE_ENTRY = "DUPLICATE_ENTRY_SELECTION"
SELECTION_ENTRY_NOT_FOUND = "ENTRY_NOT_IN_PLAN"
SELECTION_INVALID_TARGET = "INVALID_TARGET"
SELECTION_PRODUCT_NOT_FOUND = "PRODUCT_NOT_FOUND"
SELECTION_SKU_NOT_FOUND = "SKU_NOT_FOUND"
SELECTION_SKU_MISMATCH = "SKU_PRODUCT_MISMATCH"

RUN_NOT_FOUND = "RUN_NOT_FOUND"
RUN_STATE_CHANGED = "RUN_STATE_CHANGED"
STALE_REVISION = "STALE_REVISION"
CONTEXT_CHANGED = "CONTEXT_CHANGED"

LOCAL_ONLY_NOTE = (
    "本地校验：图片只写入本地私有目录，不接入任何店铺、云对象存储或平台发布，"
    "也不生成公开图片链接。"
)

SELECT_COLUMNS = (
    "run_id, scope_id, supplier_id, status, revision, archive_digest, "
    "context_digest, plan_json, created_at, updated_at"
)

# 与迁移 0032_zip_image_imports 保持一致；使用 IF NOT EXISTS，迁移未执行时按需补建。
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS zip_image_import_runs (
        run_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        supplier_id TEXT,
        status TEXT NOT NULL
            CHECK (status IN ('previewed', 'applied', 'cancelled', 'failed')),
        revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
        archive_digest TEXT NOT NULL,
        context_digest TEXT NOT NULL,
        plan_json TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_zip_image_import_runs_scope "
    "ON zip_image_import_runs (scope_id, created_at, run_id)",
)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False


# --- 异常 -------------------------------------------------------------


class RunStoreError(RuntimeError):
    """运行记录存储不可用；调用方应返回通用错误，不泄漏细节。"""


class ZipImportError(RuntimeError):
    """本模块的业务错误基类。"""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


class ArchiveRejected(ZipImportError):
    """整包拒绝：结构性闸门命中，此时没有暂存任何内容。"""

    def __init__(self, reason: str, message: str, detail: dict[str, Any] | None = None):
        super().__init__(reason, message)
        self.detail = dict(detail or {})

    def to_payload(self) -> dict[str, Any]:
        return {
            "code": self.reason,
            "message": self.message,
            "reason": self.reason,
            "reason_label": REASON_LABELS.get(self.reason, self.reason),
            "detail": dict(self.detail),
            "staged_nothing": True,
            "guarantees": guarantees(),
        }


class SelectionError(ZipImportError):
    """确认请求不合法：此时没有写入任何关联。"""


class RunNotFound(ZipImportError):
    """运行不存在或不属于该范围。"""


class RunStateError(ZipImportError):
    """运行状态或修订与请求不一致。"""


class ApplyFailed(ZipImportError):
    """确认中途失败：本次新建的关联已补偿删除，未污染其他商品。"""

    def __init__(self, reason: str, message: str, report: dict[str, Any]):
        super().__init__(reason, message)
        self.report = dict(report)


# --- 记录 -------------------------------------------------------------


@dataclass(frozen=True)
class RunRecord:
    """一次导入运行；``plan`` 里带本次暂存范围标识。"""

    run_id: str
    scope_id: str
    supplier_id: str | None
    status: str
    revision: int
    archive_digest: str
    context_digest: str
    plan: dict[str, Any]
    created_at: datetime
    updated_at: datetime

    def to_payload(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "scope_id": self.scope_id,
            "supplier_id": self.supplier_id,
            "status": self.status,
            "revision": int(self.revision),
            "archive_digest": self.archive_digest,
            "context_digest": self.context_digest,
            "plan": json.loads(json.dumps(self.plan, ensure_ascii=False)),
            "created_at": _iso_utc(self.created_at),
            "updated_at": _iso_utc(self.updated_at),
        }


def _iso_utc(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest_of(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def generate_run_id() -> str:
    """服务端生成的不可猜测运行标识。"""
    return f"zip-{uuid.uuid4().hex[:16]}"


# --- 处理时间预算 -----------------------------------------------------


class _Deadline:
    """处理时间预算；在检查点超时抛出 ``ArchiveRejected``。"""

    def __init__(self, seconds: float) -> None:
        self._deadline = time.monotonic() + float(seconds)

    def check(self, stage: str) -> None:
        if time.monotonic() > self._deadline:
            raise ArchiveRejected(
                REASON_PROCESS_TIMEOUT,
                "处理时间超过上限，整包拒绝，未暂存任何内容",
                {"stage": stage},
            )


# --- 结构性闸门（读元数据，零解压） -----------------------------------


def _unsafe_path_reason(name: Any) -> str | None:
    """越界与不安全路径判定；安全返回 None。"""
    if not isinstance(name, str) or not name:
        return "entry name is empty or not text"
    if "\x00" in name:
        return "entry name contains a NUL byte"
    if "\\" in name:
        return "entry name contains a backslash"
    if name.startswith("/") or name.startswith("~"):
        return "entry name is an absolute path"
    if len(name) >= 2 and name[1] == ":" and name[0].isalpha():
        return "entry name carries a drive letter"
    if len(name) > MAX_PATH_LENGTH:
        return "entry path is too long"
    candidate = name[:-1] if name.endswith("/") else name
    if candidate.endswith("/"):
        return "entry path has an empty segment"
    for part in candidate.split("/"):
        if part == "..":
            return "entry path escapes the package root"
        if part == "":
            return "entry path has an empty segment"
        if len(part) > MAX_NAME_LENGTH:
            return "entry path segment is too long"
        if any(ord(char) < 32 for char in part):
            return "entry path segment contains a control character"
    return None


def _entry_mode(info: zipfile.ZipInfo) -> int:
    return (int(info.external_attr) >> 16) & 0xFFFF


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    return stat.S_ISLNK(_entry_mode(info))


def _is_special(info: zipfile.ZipInfo) -> bool:
    mode = _entry_mode(info)
    return bool(
        stat.S_ISCHR(mode)
        or stat.S_ISBLK(mode)
        or stat.S_ISFIFO(mode)
        or stat.S_ISSOCK(mode)
    )


def _extension_of(name: str) -> str:
    base = name.rsplit("/", 1)[-1]
    if "." not in base:
        return ""
    return "." + base.rsplit(".", 1)[-1].lower()


def _looks_like_archive(data: bytes) -> bool:
    if any(data.startswith(magic) for magic in ARCHIVE_MAGICS):
        return True
    if len(data) >= TAR_MAGIC_OFFSET + len(TAR_MAGIC):
        return data[TAR_MAGIC_OFFSET : TAR_MAGIC_OFFSET + len(TAR_MAGIC)] == TAR_MAGIC
    return False


def _scan_structure(
    infos: Sequence[zipfile.ZipInfo], deadline: _Deadline
) -> int:
    """结构性闸门：命中即抛 ``ArchiveRejected``；返回展开后声明总大小。"""
    if len(infos) > MAX_ENTRIES:
        raise ArchiveRejected(
            REASON_TOO_MANY_ENTRIES,
            f"条目数 {len(infos)} 超过上限 {MAX_ENTRIES}，整包拒绝，未暂存任何内容",
            {"entry_count": len(infos), "limit": MAX_ENTRIES},
        )

    declared_total = 0
    for info in infos:
        deadline.check("structure")
        name = info.filename
        path_reason = _unsafe_path_reason(name)
        if path_reason is not None:
            raise ArchiveRejected(
                REASON_UNSAFE_PATH,
                "条目路径越界或形态不安全，整包拒绝，未暂存任何内容",
                {"entry": str(name)[:MAX_PATH_LENGTH], "why": path_reason},
            )
        if _is_symlink(info):
            raise ArchiveRejected(
                REASON_SYMLINK_ENTRY,
                "条目是符号链接，整包拒绝，未暂存任何内容",
                {"entry": str(name)[:MAX_PATH_LENGTH]},
            )
        if _is_special(info):
            raise ArchiveRejected(
                REASON_SPECIAL_ENTRY,
                "条目是设备、管道或套接字等特殊文件，整包拒绝，未暂存任何内容",
                {"entry": str(name)[:MAX_PATH_LENGTH]},
            )
        if info.is_dir():
            continue
        if _extension_of(name) in ARCHIVE_EXTENSIONS:
            raise ArchiveRejected(
                REASON_NESTED_ARCHIVE,
                "包内含嵌套压缩包，整包拒绝，未暂存任何内容",
                {"entry": str(name)[:MAX_PATH_LENGTH]},
            )

        size = max(0, int(info.file_size))
        compressed = max(0, int(info.compress_size))
        if size > 0 and compressed <= 0:
            raise ArchiveRejected(
                REASON_COMPRESSION_RATIO_EXCEEDED,
                "条目声明的大小与压缩后大小不成比例，整包拒绝，未暂存任何内容",
                {"entry": str(name)[:MAX_PATH_LENGTH]},
            )
        if (
            size >= MIN_RATIO_CHECK_BYTES
            and compressed > 0
            and (size / compressed) > MAX_COMPRESSION_RATIO
        ):
            raise ArchiveRejected(
                REASON_COMPRESSION_RATIO_EXCEEDED,
                f"条目压缩比超过上限 {MAX_COMPRESSION_RATIO}，整包拒绝，未暂存任何内容",
                {
                    "entry": str(name)[:MAX_PATH_LENGTH],
                    "declared_size": size,
                    "compressed_size": compressed,
                },
            )

        declared_total += size
        if declared_total > MAX_TOTAL_UNCOMPRESSED_BYTES:
            raise ArchiveRejected(
                REASON_UNCOMPRESSED_TOO_LARGE,
                f"展开后总大小超过上限 {MAX_TOTAL_UNCOMPRESSED_BYTES}，整包拒绝，未暂存任何内容",
                {"declared_total": declared_total, "limit": MAX_TOTAL_UNCOMPRESSED_BYTES},
            )
    return declared_total


def _read_entry(
    handle: Any, deadline: _Deadline, limit: int
) -> bytes:
    """按字节上限与时间预算读取一个条目；超限抛 ``ValueError``。"""
    chunks: list[bytes] = []
    total = 0
    while True:
        deadline.check("read")
        chunk = handle.read(READ_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise ValueError("entry exceeds size limit")
        chunks.append(chunk)
    return b"".join(chunks)


# --- 目录（既有款式与规格，只读） -------------------------------------


def _load_catalog(scope_id: str, supplier_id: str | None) -> dict[str, Any]:
    """读取当前范围内既有的货号→款式与款式→规格；只读，不写入任何记录。"""
    styles: dict[str, list[dict[str, str]]] = {}
    cursor: str | None = None
    pages = 0
    while True:
        pages += 1
        if pages > MAX_CATALOG_PAGES:
            raise RunStoreError("catalog too large")
        records, cursor = supplier_links.list_supplier_products(
            scope_id,
            supplier_id=supplier_id,
            cursor=cursor,
            limit=supplier_links.MAX_LIMIT,
        )
        for record in records:
            product_no = str(record.supplier_product_no or "").strip()
            if not product_no:
                continue
            styles.setdefault(product_no, []).append(
                {
                    "supplier_product_id": str(record.supplier_product_id),
                    "supplier_id": str(record.supplier_id),
                    "product_id": str(record.product_id),
                    "supplier_product_no": product_no,
                }
            )
        if not cursor:
            break

    product_ids = sorted(
        {
            str(candidate["product_id"])
            for candidates in styles.values()
            for candidate in candidates
        }
    )
    specs: dict[str, list[dict[str, Any]]] = {}
    for product_id in product_ids:
        items: list[dict[str, Any]] = []
        sku_cursor: str | None = None
        sku_pages = 0
        while True:
            sku_pages += 1
            if sku_pages > MAX_CATALOG_PAGES:
                raise RunStoreError("catalog too large")
            sku_records, sku_cursor = skus.list_skus(
                scope_id,
                product_id,
                cursor=sku_cursor,
                limit=skus.MAX_LIMIT,
            )
            for sku in sku_records:
                items.append(
                    {
                        "sku_id": str(sku.sku_id),
                        "product_id": str(sku.product_id),
                        "internal_code": str(sku.internal_code),
                        "external_code": (
                            str(sku.external_code)
                            if sku.external_code is not None
                            else None
                        ),
                        "options": [dict(option) for option in sku.options],
                        "status": str(sku.status),
                    }
                )
            if not sku_cursor:
                break
        specs[product_id] = items

    return {"styles": styles, "specs": specs}


def context_digest(scope_id: str, supplier_id: str | None) -> str:
    """既有款式与规格的摘要；确认前重算，不一致即拒绝（避免对着过期清单建关联）。"""
    catalog = _load_catalog(scope_id, supplier_id)
    return _digest_of(catalog)


# --- 匹配（只做字面包含，绝不猜配） -----------------------------------


def _match_entry(
    filename: str, catalog: dict[str, Any]
) -> dict[str, Any]:
    """把一个文件名匹配到既有款式与规格；歧义与孤立一律保持未解析。"""
    styles: dict[str, list[dict[str, str]]] = catalog["styles"]
    specs: dict[str, list[dict[str, Any]]] = catalog["specs"]

    matched_nos = sorted(no for no in styles if no and no in filename)
    if not matched_nos:
        return {
            "level": LEVEL_UNRESOLVED,
            "issue": ISSUE_ORPHAN,
            "reason": ORPHAN_NO_PRODUCT_NO,
            "supplier_product_no": None,
            "product_id": None,
            "sku_id": None,
            "product_no_candidates": [],
            "product_candidates": [],
            "spec_candidates": [],
        }

    if len(matched_nos) > 1:
        candidates: list[dict[str, str]] = []
        for product_no in matched_nos:
            candidates.extend(styles[product_no])
        return {
            "level": LEVEL_UNRESOLVED,
            "issue": ISSUE_AMBIGUOUS,
            "reason": AMBIGUOUS_PRODUCT_NO,
            "supplier_product_no": None,
            "product_id": None,
            "sku_id": None,
            "product_no_candidates": list(matched_nos),
            "product_candidates": candidates,
            "spec_candidates": [],
        }

    product_no = matched_nos[0]
    style_candidates = list(styles[product_no])
    if len(style_candidates) > 1:
        spec_candidates: list[dict[str, Any]] = []
        for candidate in style_candidates:
            spec_candidates.extend(specs.get(candidate["product_id"], []))
        return {
            "level": LEVEL_UNRESOLVED,
            "issue": ISSUE_AMBIGUOUS,
            "reason": AMBIGUOUS_SUPPLIER_PRODUCT_NO,
            "supplier_product_no": product_no,
            "product_id": None,
            "sku_id": None,
            "product_no_candidates": [product_no],
            "product_candidates": style_candidates,
            "spec_candidates": spec_candidates,
        }

    style = style_candidates[0]
    product_id = style["product_id"]
    product_specs = list(specs.get(product_id, []))

    matched_specs = [
        spec
        for spec in product_specs
        if spec["external_code"] and str(spec["external_code"]) in filename
    ]
    if len(matched_specs) > 1:
        return {
            "level": LEVEL_UNRESOLVED,
            "issue": ISSUE_AMBIGUOUS,
            "reason": AMBIGUOUS_SPEC_CODE,
            "supplier_product_no": product_no,
            "product_id": product_id,
            "sku_id": None,
            "product_no_candidates": [product_no],
            "product_candidates": style_candidates,
            "spec_candidates": matched_specs,
        }
    if len(matched_specs) == 1:
        return {
            "level": LEVEL_SPEC,
            "issue": None,
            "reason": None,
            "supplier_product_no": product_no,
            "product_id": product_id,
            "sku_id": matched_specs[0]["sku_id"],
            "product_no_candidates": [product_no],
            "product_candidates": style_candidates,
            "spec_candidates": matched_specs,
        }
    if len(product_specs) > 1:
        return {
            "level": LEVEL_UNRESOLVED,
            "issue": ISSUE_AMBIGUOUS,
            "reason": AMBIGUOUS_MULTIPLE_SPECS,
            "supplier_product_no": product_no,
            "product_id": product_id,
            "sku_id": None,
            "product_no_candidates": [product_no],
            "product_candidates": style_candidates,
            "spec_candidates": product_specs,
        }
    return {
        "level": LEVEL_STYLE,
        "issue": None,
        "reason": None,
        "supplier_product_no": product_no,
        "product_id": product_id,
        "sku_id": None,
        "product_no_candidates": [product_no],
        "product_candidates": style_candidates,
        "spec_candidates": product_specs,
    }


# --- 运行记录存储 -----------------------------------------------------


def _prepare_schema() -> None:
    """按需补建表结构；每个进程只执行一次，失败时不缓存成功状态。"""
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return
    with _SCHEMA_LOCK:
        if _SCHEMA_READY:
            return
        try:
            engine = create_database_engine()
        except Exception as exc:  # noqa: BLE001 - 引擎创建本身也会失败
            raise RunStoreError("zip import storage unavailable") from exc
        try:
            with engine.begin() as connection:
                for statement in SCHEMA_STATEMENTS:
                    connection.execute(text(statement))
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
            raise RunStoreError("zip import storage unavailable") from exc
        finally:
            engine.dispose()
        _SCHEMA_READY = True


@contextmanager
def _connection(*, write: bool) -> Iterator[Any]:
    _prepare_schema()
    try:
        engine = create_database_engine()
    except Exception as exc:  # noqa: BLE001 - 引擎创建本身也会失败
        raise RunStoreError("zip import storage unavailable") from exc
    try:
        if write:
            with engine.begin() as connection:
                yield connection
        else:
            with engine.connect() as connection:
                yield connection
    except (RunStoreError, RunNotFound, RunStateError):
        raise
    except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
        raise RunStoreError("zip import storage unavailable") from exc
    finally:
        engine.dispose()


def _row_to_record(row: Any) -> RunRecord:
    try:
        plan = json.loads(row[7])
    except (TypeError, ValueError) as exc:
        raise RunStoreError("zip import storage unavailable") from exc
    if not isinstance(plan, dict):
        raise RunStoreError("zip import storage unavailable")
    return RunRecord(
        run_id=row[0],
        scope_id=row[1],
        supplier_id=row[2],
        status=row[3],
        revision=int(row[4]),
        archive_digest=row[5],
        context_digest=row[6],
        plan=plan,
        created_at=row[8],
        updated_at=row[9],
    )


class DatabaseRunStore:
    """基于 PostgreSQL 的运行记录后端。"""

    def insert(self, record: RunRecord) -> RunRecord:
        with _connection(write=True) as connection:
            row = connection.execute(
                text(
                    "INSERT INTO zip_image_import_runs (run_id, scope_id, supplier_id, "
                    "status, revision, archive_digest, context_digest, plan_json, "
                    "created_at, updated_at) VALUES (:run_id, :scope_id, :supplier_id, "
                    ":status, :revision, :archive_digest, :context_digest, :plan_json, "
                    ":created_at, :updated_at) "
                    f"RETURNING {SELECT_COLUMNS}"
                ),
                {
                    "run_id": record.run_id,
                    "scope_id": record.scope_id,
                    "supplier_id": record.supplier_id,
                    "status": record.status,
                    "revision": int(record.revision),
                    "archive_digest": record.archive_digest,
                    "context_digest": record.context_digest,
                    "plan_json": _canonical(record.plan),
                    "created_at": record.created_at,
                    "updated_at": record.updated_at,
                },
            ).first()
        if row is None:
            raise RunStoreError("zip import storage unavailable")
        return _row_to_record(row)

    def get(self, scope_id: str, run_id: str) -> RunRecord | None:
        with _connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {SELECT_COLUMNS} FROM zip_image_import_runs "
                    "WHERE run_id = :run_id AND scope_id = :scope_id"
                ),
                {"run_id": run_id, "scope_id": scope_id},
            ).first()
        if row is None:
            return None
        return _row_to_record(row)

    def save(self, record: RunRecord, expected_status: str) -> RunRecord:
        """按期望状态推进；影响行数为 0 视为别处已改写。"""
        with _connection(write=True) as connection:
            row = connection.execute(
                text(
                    "UPDATE zip_image_import_runs SET status = :status, "
                    "revision = :revision, plan_json = :plan_json, "
                    "updated_at = :updated_at "
                    "WHERE run_id = :run_id AND scope_id = :scope_id "
                    "AND status = :expected_status "
                    f"RETURNING {SELECT_COLUMNS}"
                ),
                {
                    "run_id": record.run_id,
                    "scope_id": record.scope_id,
                    "status": record.status,
                    "revision": int(record.revision),
                    "plan_json": _canonical(record.plan),
                    "updated_at": record.updated_at,
                    "expected_status": expected_status,
                },
            ).first()
        if row is None:
            raise RunStateError(RUN_STATE_CHANGED, "运行状态已被别处改写")
        return _row_to_record(row)

    def delete_scope_data(self, scope_id: str) -> int:
        with _connection(write=True) as connection:
            rows = connection.execute(
                text(
                    "DELETE FROM zip_image_import_runs WHERE scope_id = :scope_id "
                    "RETURNING run_id"
                ),
                {"scope_id": scope_id},
            ).all()
        return len(rows)


_DEFAULT_STORE: Any = DatabaseRunStore()
_STORE: Any | None = None


def use_store(store: Any | None) -> None:
    """替换运行记录后端；传入 None 恢复数据库实现（契约测试使用内存替身）。"""
    global _STORE
    _STORE = store


def _store() -> Any:
    return _STORE if _STORE is not None else _DEFAULT_STORE


def delete_scope_data(scope_id: str) -> int:
    """只删除该范围内的运行记录；演示重置使用，不触碰其他范围。"""
    candidate = (scope_id or "").strip()
    if not candidate:
        return 0
    return int(_store().delete_scope_data(candidate) or 0)


# --- 结构性保证与上限目录 ---------------------------------------------


def limits() -> dict[str, Any]:
    """四项上限与格式白名单；调用方与测试都从这里读，不各自硬编码。"""
    return {
        "max_archive_bytes": int(MAX_ARCHIVE_BYTES),
        "max_entries": int(MAX_ENTRIES),
        "max_total_uncompressed_bytes": int(MAX_TOTAL_UNCOMPRESSED_BYTES),
        "max_entry_bytes": int(min(MAX_ENTRY_BYTES, assets.MAX_BYTES)),
        "max_compression_ratio": int(MAX_COMPRESSION_RATIO),
        "max_process_seconds": float(MAX_PROCESS_SECONDS),
        "supported_extensions": sorted(SUPPORTED_EXTENSIONS),
        "supported_mime_types": list(SUPPORTED_MIME_TYPES),
    }


def guarantees() -> dict[str, Any]:
    """结构性保证；每一条都由代码结构而不是声明保证。"""
    return {
        "local_private_only": True,
        "no_external_calls": True,
        "no_cloud_storage": True,
        "no_public_image_links": True,
        "no_platform_publish": True,
        "never_creates_products_or_specs": True,
        "never_guesses_a_match": True,
        "links_require_explicit_selection": True,
        "structural_gates_run_before_any_staging": True,
        "reclaim_limited_to_this_run": True,
        "reclaim_skips_referenced_content": True,
        "no_business_fact_writes": True,
    }


def catalogue() -> dict[str, Any]:
    """上限、格式白名单、原因码与保证；只读。"""
    return {
        "capability": CAPABILITY,
        "import_version": IMPORT_VERSION,
        "limits": limits(),
        "structural_reasons": [
            {"reason": reason, "label": REASON_LABELS[reason]}
            for reason in STRUCTURAL_REASONS
        ],
        "entry_reasons": [
            {"reason": reason, "label": REASON_LABELS[reason]}
            for reason in (
                REASON_UNSUPPORTED_FORMAT,
                REASON_FORMAT_MISMATCH,
                REASON_ENTRY_TOO_LARGE,
                REASON_ENTRY_UNREADABLE,
                REASON_ASSET_UNAVAILABLE,
            )
        ],
        "issue_blocks": [
            {"issue": name, "label": ISSUE_BLOCK_LABELS[name]} for name in ISSUE_BLOCKS
        ],
        "guarantees": guarantees(),
        "note": LOCAL_ONLY_NOTE,
    }


# --- 预览 -------------------------------------------------------------


def _reject_entry(name: str, reason: str, message: str) -> dict[str, Any]:
    return {
        "archive_name": str(name)[:MAX_PATH_LENGTH],
        "reason": reason,
        "reason_label": REASON_LABELS.get(reason, reason),
        "message": message,
    }


def _parse_archive(
    archive: bytes, deadline: _Deadline
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """解析并校验压缩包；返回（可接受条目, 逐条拒绝项, 归档统计）。"""
    if not isinstance(archive, (bytes, bytearray)) or not archive:
        raise ArchiveRejected(
            REASON_ARCHIVE_INVALID, "上传内容为空，整包拒绝，未暂存任何内容", {}
        )
    payload = bytes(archive)
    if len(payload) > MAX_ARCHIVE_BYTES:
        raise ArchiveRejected(
            REASON_UNCOMPRESSED_TOO_LARGE,
            f"上传包超过上限 {MAX_ARCHIVE_BYTES} 字节，整包拒绝，未暂存任何内容",
            {"archive_bytes": len(payload), "limit": MAX_ARCHIVE_BYTES},
        )

    try:
        handle = zipfile.ZipFile(io.BytesIO(payload))
    except (zipfile.BadZipFile, ValueError, OSError) as exc:
        raise ArchiveRejected(
            REASON_ARCHIVE_INVALID,
            "压缩包无法按 ZIP 结构读取，整包拒绝，未暂存任何内容",
            {"why": type(exc).__name__},
        ) from exc

    with handle:
        infos = handle.infolist()
        declared_total = _scan_structure(infos, deadline)

        entry_limit = min(MAX_ENTRY_BYTES, assets.MAX_BYTES)
        accepted: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        actual_total = 0

        for info in infos:
            deadline.check("entry")
            if info.is_dir():
                continue
            name = info.filename
            display = assets.normalize_original_filename(name)

            try:
                with handle.open(info) as stream:
                    data = _read_entry(stream, deadline, entry_limit)
            except ArchiveRejected:
                raise
            except ValueError:
                rejected.append(
                    _reject_entry(
                        name,
                        REASON_ENTRY_TOO_LARGE,
                        f"单张图片超过单份资料上限 {entry_limit} 字节",
                    )
                )
                continue
            except (
                zipfile.BadZipFile,
                RuntimeError,
                EOFError,
                NotImplementedError,
                OSError,
            ) as exc:
                rejected.append(
                    _reject_entry(
                        name,
                        REASON_ENTRY_UNREADABLE,
                        f"条目无法解压读取（{type(exc).__name__}）",
                    )
                )
                continue

            # 嵌套压缩包按真实文件头再判一次：扩展名可以伪装。
            if _looks_like_archive(data):
                raise ArchiveRejected(
                    REASON_NESTED_ARCHIVE,
                    "包内含嵌套压缩包，整包拒绝，未暂存任何内容",
                    {"entry": str(name)[:MAX_PATH_LENGTH]},
                )

            actual_total += len(data)
            if actual_total > MAX_TOTAL_UNCOMPRESSED_BYTES:
                raise ArchiveRejected(
                    REASON_UNCOMPRESSED_TOO_LARGE,
                    f"展开后总大小超过上限 {MAX_TOTAL_UNCOMPRESSED_BYTES}，整包拒绝，未暂存任何内容",
                    {"actual_total": actual_total, "limit": MAX_TOTAL_UNCOMPRESSED_BYTES},
                )

            extension = _extension_of(name)
            declared_mime = SUPPORTED_EXTENSIONS.get(extension)
            if declared_mime is None:
                rejected.append(
                    _reject_entry(
                        name,
                        REASON_UNSUPPORTED_FORMAT,
                        "扩展名不在支持的图片白名单内",
                    )
                )
                continue

            try:
                mime_type = assets.validate_upload(declared_mime, data)
            except assets.AssetTooLarge:
                rejected.append(
                    _reject_entry(
                        name,
                        REASON_ENTRY_TOO_LARGE,
                        f"单张图片超过单份资料上限 {entry_limit} 字节",
                    )
                )
                continue
            except assets.AssetFormatRejected:
                rejected.append(
                    _reject_entry(
                        name,
                        REASON_FORMAT_MISMATCH,
                        "真实文件头与扩展名声明的图片类型不符",
                    )
                )
                continue

            accepted.append(
                {
                    "archive_name": str(name),
                    "display_name": display,
                    "mime_type": mime_type,
                    "data": data,
                    "digest": assets.compute_digest(data),
                }
            )

    stats = {
        "entry_count": len(infos),
        "declared_uncompressed_bytes": int(declared_total),
        "actual_uncompressed_bytes": int(actual_total),
        "accepted": len(accepted),
        "rejected": len(rejected),
    }
    return accepted, rejected, stats


def preview_archive(
    archive: bytes,
    scope_id: str,
    supplier_id: str | None = None,
) -> dict[str, Any]:
    """解析压缩包、暂存可接受的图片并生成匹配清单；不建立任何关联。

    结构性闸门命中时整包拒绝且**不暂存任何内容**；本模块从不新增商品或规格。
    """
    scope_value = (scope_id or "").strip()
    if not assets.is_valid_scope_id(scope_value):
        raise SelectionError(SELECTION_INVALID_TARGET, "范围标识不合法")
    supplier_value = (supplier_id or "").strip() or None

    deadline = _Deadline(MAX_PROCESS_SECONDS)
    accepted, rejected, stats = _parse_archive(archive, deadline)

    # 目录先读：读不到既有款式与规格时不应该留下任何暂存内容。
    catalog = _load_catalog(scope_value, supplier_value)
    digest = assets.compute_digest(bytes(archive))

    staged: list[dict[str, Any]] = []
    entries: list[dict[str, Any]] = []
    try:
        for index, item in enumerate(accepted, start=1):
            deadline.check("stage")
            record, created = assets.stage_asset(
                scope_value,
                assets.PURPOSE_IMPORT_SOURCE,
                item["display_name"],
                item["mime_type"],
                item["data"],
            )
            staged.append(
                {"asset_id": record.asset_id, "created_by_this_run": bool(created)}
            )
            # 去重命中已有记录时必须确认内容仍可读，否则该条目按不可用拒绝，
            # 绝不让清单指向一份读不到的内容。
            if assets.read_asset_content(record) is None:
                rejected.append(
                    _reject_entry(
                        item["archive_name"],
                        REASON_ASSET_UNAVAILABLE,
                        "暂存内容在本地私有目录中不可读",
                    )
                )
                continue

            dimensions = image_quality.probe_image_dimensions(item["data"])
            width, height = dimensions if dimensions is not None else (0, 0)
            # 货号可能出现在目录名里：按包内完整路径做字面包含匹配，不只看文件名。
            match = _match_entry(item["archive_name"], catalog)
            entries.append(
                {
                    "entry_id": f"ent-{index:04d}",
                    "asset_id": record.asset_id,
                    "archive_name": item["archive_name"],
                    "original_filename": record.original_filename,
                    "digest": record.digest,
                    "mime_type": record.mime_type,
                    "size_bytes": int(record.size_bytes),
                    "width": int(width),
                    "height": int(height),
                    "dimensions_known": dimensions is not None,
                    "level": match["level"],
                    "issue": match["issue"],
                    "reason": match["reason"],
                    "supplier_product_no": match["supplier_product_no"],
                    "product_id": match["product_id"],
                    "sku_id": match["sku_id"],
                    "product_no_candidates": match["product_no_candidates"],
                    "product_candidates": match["product_candidates"],
                    "spec_candidates": match["spec_candidates"],
                    "issues": [],
                    "requires_explicit_target": True,
                }
            )
    except Exception:
        _reclaim(scope_value, staged)
        raise

    plan = _build_plan(
        scope_value, supplier_value, digest, stats, entries, rejected, staged
    )
    now = datetime.now(timezone.utc)
    record = RunRecord(
        run_id=generate_run_id(),
        scope_id=scope_value,
        supplier_id=supplier_value,
        status=STATUS_PREVIEWED,
        revision=1,
        archive_digest=digest,
        context_digest=_digest_of(catalog),
        plan=plan,
        created_at=now,
        updated_at=now,
    )
    try:
        stored = _store().insert(record)
    except Exception:
        _reclaim(scope_value, staged)
        raise
    return _plan_payload(stored)


def _build_plan(
    scope_id: str,
    supplier_id: str | None,
    archive_digest: str,
    stats: dict[str, Any],
    entries: list[dict[str, Any]],
    rejected: list[dict[str, Any]],
    staged: list[dict[str, Any]],
) -> dict[str, Any]:
    """把条目按同名、歧义、孤立、重复四类问题各自成块。"""
    by_name: dict[str, list[dict[str, Any]]] = {}
    by_digest: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        by_name.setdefault(str(entry["original_filename"]), []).append(entry)
        by_digest.setdefault(str(entry["digest"]), []).append(entry)

    duplicate_filenames: list[dict[str, Any]] = []
    for name in sorted(by_name):
        group = by_name[name]
        if len(group) < 2:
            continue
        entry_ids = [str(item["entry_id"]) for item in group]
        for item in group:
            item["issues"].append(ISSUE_DUPLICATE_FILENAME)
        duplicate_filenames.append(
            {
                "issue": ISSUE_DUPLICATE_FILENAME,
                "original_filename": name,
                "entry_ids": entry_ids,
                "message": f"包内有 {len(group)} 份同名图片，必须逐项确认后才能建立关联。",
            }
        )

    duplicate_contents: list[dict[str, Any]] = []
    for content_digest in sorted(by_digest):
        group = by_digest[content_digest]
        if len(group) < 2:
            continue
        entry_ids = [str(item["entry_id"]) for item in group]
        for item in group:
            item["issues"].append(ISSUE_DUPLICATE_CONTENT)
        duplicate_contents.append(
            {
                "issue": ISSUE_DUPLICATE_CONTENT,
                "digest": content_digest,
                "entry_ids": entry_ids,
                "message": f"包内有 {len(group)} 份内容完全相同的图片，必须逐项确认。",
            }
        )

    ambiguous: list[dict[str, Any]] = []
    orphans: list[dict[str, Any]] = []
    for entry in entries:
        if entry["issue"] == ISSUE_AMBIGUOUS:
            entry["issues"].append(ISSUE_AMBIGUOUS)
            ambiguous.append(
                {
                    "issue": ISSUE_AMBIGUOUS,
                    "entry_id": entry["entry_id"],
                    "original_filename": entry["original_filename"],
                    "reason": entry["reason"],
                    "reason_label": AMBIGUITY_LABELS.get(entry["reason"], entry["reason"]),
                    "product_no_candidates": entry["product_no_candidates"],
                    "product_candidates": entry["product_candidates"],
                    "spec_candidates": entry["spec_candidates"],
                    "message": "一张图可配多个目标；保持歧义，直到操作员显式给出目标。",
                }
            )
        elif entry["issue"] == ISSUE_ORPHAN:
            entry["issues"].append(ISSUE_ORPHAN)
            orphans.append(
                {
                    "issue": ISSUE_ORPHAN,
                    "entry_id": entry["entry_id"],
                    "original_filename": entry["original_filename"],
                    "reason": entry["reason"],
                    "reason_label": ORPHAN_LABELS.get(entry["reason"], entry["reason"]),
                    "message": "货号解析不出既有款式；不猜配，也不据此新增任何规格。",
                }
            )

    counts = {
        "entries": len(entries),
        "rejected_entries": len(rejected),
        "matched_style": sum(1 for item in entries if item["level"] == LEVEL_STYLE),
        "matched_spec": sum(1 for item in entries if item["level"] == LEVEL_SPEC),
        "unresolved": sum(1 for item in entries if item["level"] == LEVEL_UNRESOLVED),
        "duplicate_filenames": len(duplicate_filenames),
        "ambiguous": len(ambiguous),
        "orphans": len(orphans),
        "duplicate_contents": len(duplicate_contents),
    }

    return {
        "capability": CAPABILITY,
        "import_version": IMPORT_VERSION,
        "scope_id": scope_id,
        "supplier_id": supplier_id,
        "archive": {"digest": archive_digest, **dict(stats)},
        "limits": limits(),
        "counts": counts,
        "entries": entries,
        "issues": {
            "duplicate_filenames": duplicate_filenames,
            "ambiguous": ambiguous,
            "orphans": orphans,
            "duplicate_contents": duplicate_contents,
        },
        "rejected_entries": rejected,
        "staged": staged,
        "guarantees": guarantees(),
        "note": LOCAL_ONLY_NOTE,
    }


def _plan_payload(record: RunRecord) -> dict[str, Any]:
    plan = json.loads(json.dumps(record.plan, ensure_ascii=False))
    payload = {
        "run_id": record.run_id,
        "scope_id": record.scope_id,
        "supplier_id": record.supplier_id,
        "status": record.status,
        "revision": int(record.revision),
        "context_digest": record.context_digest,
    }
    payload.update(plan)
    return payload


# --- 回收（只限本次运行） ---------------------------------------------


def _reclaim(scope_id: str, staged: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """只回收本次运行新建、仍未被引用且仍是暂存状态的内容。"""
    reclaimed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    seen: set[str] = set()

    for item in staged:
        asset_id = str(item.get("asset_id") or "")
        if not asset_id or asset_id in seen:
            continue
        seen.add(asset_id)
        if not item.get("created_by_this_run"):
            skipped.append({"asset_id": asset_id, "reason": "NOT_CREATED_BY_THIS_RUN"})
            continue
        try:
            record = assets.get_asset(scope_id, asset_id)
        except Exception:  # noqa: BLE001 - 读不到就跳过，绝不误删
            skipped.append({"asset_id": asset_id, "reason": "LOOKUP_FAILED"})
            continue
        if record is None:
            skipped.append({"asset_id": asset_id, "reason": "MISSING"})
            continue
        if record.status != assets.STAGED_STATUS:
            skipped.append({"asset_id": asset_id, "reason": "NOT_STAGED"})
            continue
        if record.referenced:
            skipped.append({"asset_id": asset_id, "reason": "REFERENCED_FLAG"})
            continue
        try:
            links = product_images.count_asset_links(scope_id, asset_id)
        except Exception:  # noqa: BLE001 - 判不出引用就跳过，绝不误删
            skipped.append({"asset_id": asset_id, "reason": "LINK_COUNT_UNAVAILABLE"})
            continue
        if links > 0:
            skipped.append({"asset_id": asset_id, "reason": "REFERENCED"})
            continue
        try:
            removed = assets.remove_blob(record.storage_key)
        except Exception:  # noqa: BLE001 - 删除失败只登记，不影响其他内容
            skipped.append({"asset_id": asset_id, "reason": "REMOVE_FAILED"})
            continue
        if removed:
            reclaimed.append({"asset_id": asset_id})
        else:
            skipped.append({"asset_id": asset_id, "reason": "REMOVE_DEFERRED"})

    return {"reclaimed": reclaimed, "skipped": skipped}


# --- 读取、确认与取消 -------------------------------------------------


def read_run(scope_id: str, run_id: str) -> dict[str, Any] | None:
    """按范围与身份读取运行清单；不存在返回 None。"""
    candidate = (run_id or "").strip()
    if not candidate or len(candidate) > MAX_RUN_ID_LENGTH:
        return None
    record = _store().get((scope_id or "").strip(), candidate)
    if record is None:
        return None
    return _plan_payload(record)


def _load_run(scope_id: str, run_id: str) -> RunRecord:
    candidate = (run_id or "").strip()
    if not candidate or len(candidate) > MAX_RUN_ID_LENGTH:
        raise RunNotFound(RUN_NOT_FOUND, "指定的导入运行不存在")
    record = _store().get((scope_id or "").strip(), candidate)
    if record is None:
        raise RunNotFound(RUN_NOT_FOUND, "指定的导入运行不存在")
    return record


def _normalized_selections(
    selections: Any, entries: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    if not isinstance(selections, (list, tuple)) or not selections:
        raise SelectionError(SELECTION_EMPTY, "确认必须至少显式选择一个条目")

    by_entry = {str(entry["entry_id"]): entry for entry in entries}
    seen: set[str] = set()
    normalized: list[dict[str, Any]] = []

    for item in selections:
        if not isinstance(item, dict):
            raise SelectionError(SELECTION_INVALID_TARGET, "选择项必须是对象")
        entry_id = str(item.get("entry_id") or "").strip()
        if not entry_id or entry_id not in by_entry:
            raise SelectionError(SELECTION_ENTRY_NOT_FOUND, "选择的条目不在本次清单中")
        if entry_id in seen:
            raise SelectionError(SELECTION_DUPLICATE_ENTRY, "同一条目不能被选择两次")
        seen.add(entry_id)

        product_id = str(item.get("product_id") or "").strip()
        if not product_id:
            raise SelectionError(SELECTION_INVALID_TARGET, "必须显式给出目标款式")
        raw_sku = item.get("sku_id")
        sku_id = str(raw_sku).strip() if isinstance(raw_sku, str) else None
        if sku_id == "":
            sku_id = None

        entry = by_entry[entry_id]
        candidate_products = {
            str(candidate["product_id"]) for candidate in entry["product_candidates"]
        }
        candidate_skus = {
            str(candidate["sku_id"]) for candidate in entry["spec_candidates"]
        }
        normalized.append(
            {
                "entry_id": entry_id,
                "asset_id": str(entry["asset_id"]),
                "product_id": product_id,
                "sku_id": sku_id,
                "outside_candidates": (
                    product_id not in candidate_products
                    or (sku_id is not None and sku_id not in candidate_skus)
                ),
            }
        )
    return normalized


def confirm_run(
    scope_id: str,
    run_id: str,
    selections: Any,
    expected_revision: int | None = None,
) -> dict[str, Any]:
    """按操作员显式给出的目标建立图片关联；任何一步失败都补偿删除本次新建的关联。"""
    scope_value = (scope_id or "").strip()
    record = _load_run(scope_value, run_id)

    if record.status != STATUS_PREVIEWED:
        raise RunStateError(RUN_STATE_CHANGED, "该运行已不处于可确认状态")
    if expected_revision is not None and int(expected_revision) != int(record.revision):
        raise RunStateError(STALE_REVISION, "清单修订已变化，请重新预览")

    current_digest = context_digest(scope_value, record.supplier_id)
    if current_digest != record.context_digest:
        raise RunStateError(CONTEXT_CHANGED, "既有款式与规格已变化，请重新预览")

    # 被逐条拒绝的条目不会进入 entries，因此选择它们必然落在「不在本次清单中」。
    entries = list(record.plan.get("entries") or [])
    normalized = _normalized_selections(selections, entries)

    # 目标必须是当前范围内已存在的款式与规格；本模块从不新建任何商品或规格。
    for item in normalized:
        try:
            product = products.get_product(scope_value, item["product_id"])
        except Exception as exc:  # noqa: BLE001 - 存储不可用按目标不可用处理
            raise RunStoreError("product storage unavailable") from exc
        if product is None:
            raise SelectionError(SELECTION_PRODUCT_NOT_FOUND, "目标款式在当前范围内不存在")
        if item["sku_id"] is not None:
            try:
                sku = skus.get_sku(scope_value, item["sku_id"])
            except Exception as exc:  # noqa: BLE001 - 存储不可用按目标不可用处理
                raise RunStoreError("sku storage unavailable") from exc
            if sku is None:
                raise SelectionError(SELECTION_SKU_NOT_FOUND, "目标规格在当前范围内不存在")
            if str(sku.product_id) != item["product_id"]:
                raise SelectionError(SELECTION_SKU_MISMATCH, "目标规格不属于该款式")

    created_image_ids: list[str] = []
    touched_asset_ids: list[str] = []
    linked: list[dict[str, Any]] = []
    failure: ZipImportError | None = None

    try:
        for item in normalized:
            asset_id = item["asset_id"]
            touched_asset_ids.append(asset_id)
            asset = assets.get_asset(scope_value, asset_id)
            data = assets.read_asset_content(asset) if asset is not None else None
            if asset is None or data is None:
                raise ZipImportError(
                    REASON_ASSET_UNAVAILABLE, "暂存内容在本地私有目录中不可读"
                )
            if asset.mime_type not in SUPPORTED_MIME_TYPES:
                raise ZipImportError(REASON_UNSUPPORTED_FORMAT, "暂存内容不是支持的图片")

            digest = assets.compute_digest(data)
            dimensions = image_quality.probe_image_dimensions(data)
            width, height = dimensions if dimensions is not None else (0, 0)
            duplicate = product_images.product_has_digest(
                scope_value, item["product_id"], digest
            )
            warnings = image_quality.build_quality_warnings(
                width,
                height,
                duplicate=duplicate,
                dimensions_known=dimensions is not None,
            )
            target_type = (
                product_images.TARGET_SKU
                if item["sku_id"] is not None
                else product_images.TARGET_PRODUCT
            )
            image = product_images.create_image_link(
                scope_value,
                item["product_id"],
                target_type,
                item["sku_id"],
                asset_id,
                product_images.PURPOSE_MAIN,
                digest,
                asset.mime_type,
                asset.original_filename,
                width,
                height,
                warnings,
                False,
            )
            created_image_ids.append(image.image_id)
            linked.append(
                {
                    "entry_id": item["entry_id"],
                    "asset_id": asset_id,
                    "product_id": item["product_id"],
                    "sku_id": item["sku_id"],
                    "target_type": target_type,
                    "image_id": image.image_id,
                    "warnings": [dict(warning) for warning in image.warnings],
                    "outside_candidates": bool(item["outside_candidates"]),
                }
            )

        # 关联全部建好之后才把资料转为持久：失败时资料仍是暂存状态，可被本次回收。
        for asset_id in dict.fromkeys(touched_asset_ids):
            assets.promote_asset(scope_value, asset_id)
            _sync_reference(scope_value, asset_id)
    except Exception as exc:  # noqa: BLE001 - 统一进入补偿删除
        failure = exc if isinstance(exc, ZipImportError) else None
        residual = _rollback(scope_value, created_image_ids, touched_asset_ids)
        reclaim = _reclaim(scope_value, list(record.plan.get("staged") or []))
        failed_plan = json.loads(json.dumps(record.plan, ensure_ascii=False))
        failed_plan["outcome"] = {
            "residual": residual,
            "reclaimed": reclaim,
            "failed_entry_ids": [
                item["entry_id"] for item in normalized if item["entry_id"] not in
                {str(row["entry_id"]) for row in linked}
            ],
        }
        now = datetime.now(timezone.utc)
        try:
            _store().save(
                RunRecord(
                    run_id=record.run_id,
                    scope_id=record.scope_id,
                    supplier_id=record.supplier_id,
                    status=STATUS_FAILED,
                    revision=int(record.revision) + 1,
                    archive_digest=record.archive_digest,
                    context_digest=record.context_digest,
                    plan=failed_plan,
                    created_at=record.created_at,
                    updated_at=now,
                ),
                STATUS_PREVIEWED,
            )
        except Exception:  # noqa: BLE001 - 状态登记失败不掩盖原始失败
            LOGGER.error("zip import run could not be marked failed (run=%s)", record.run_id)
        reason = failure.reason if failure is not None else "APPLY_FAILED"
        message = failure.message if failure is not None else type(exc).__name__
        raise ApplyFailed(
            reason,
            f"确认失败：{message}；本次新建的关联已补偿删除，未污染其他商品。",
            {
                "run_id": record.run_id,
                "scope_id": record.scope_id,
                "status": STATUS_FAILED,
                "residual": residual,
                "reclaimed": reclaim,
                "guarantees": guarantees(),
                "note": LOCAL_ONLY_NOTE,
            },
        ) from exc

    applied_plan = json.loads(json.dumps(record.plan, ensure_ascii=False))
    applied_plan["outcome"] = {"linked": linked}
    now = datetime.now(timezone.utc)
    stored = _store().save(
        RunRecord(
            run_id=record.run_id,
            scope_id=record.scope_id,
            supplier_id=record.supplier_id,
            status=STATUS_APPLIED,
            revision=int(record.revision) + 1,
            archive_digest=record.archive_digest,
            context_digest=record.context_digest,
            plan=applied_plan,
            created_at=record.created_at,
            updated_at=now,
        ),
        STATUS_PREVIEWED,
    )
    return {
        "capability": CAPABILITY,
        "import_version": IMPORT_VERSION,
        "run_id": stored.run_id,
        "scope_id": stored.scope_id,
        "status": stored.status,
        "revision": int(stored.revision),
        "linked": linked,
        "counts": {"linked": len(linked)},
        "guarantees": guarantees(),
        "note": LOCAL_ONLY_NOTE,
    }


def _sync_reference(scope_id: str, asset_id: str) -> None:
    """关联变化后同步资料引用状态；同步失败不影响本次结果。"""
    try:
        remaining = product_images.count_asset_links(scope_id, asset_id)
    except Exception:  # noqa: BLE001 - 同步失败只记录
        LOGGER.warning("asset reference sync skipped: image storage unavailable")
        return
    try:
        assets.mark_referenced(scope_id, asset_id, remaining > 0)
    except Exception:  # noqa: BLE001 - 同步失败只记录
        LOGGER.warning("asset reference sync skipped: asset storage unavailable")


def _rollback(
    scope_id: str, created_image_ids: Sequence[str], touched_asset_ids: Sequence[str]
) -> list[str]:
    """按相反顺序删除本次新建的关联；返回未能删除的残留标识。"""
    residual: list[str] = []
    for image_id in reversed(list(created_image_ids)):
        try:
            removed = product_images.delete_image(scope_id, image_id)
        except Exception:  # noqa: BLE001 - 补偿失败只登记残留
            residual.append(image_id)
            continue
        if not removed:
            residual.append(image_id)
    for asset_id in dict.fromkeys(touched_asset_ids):
        _sync_reference(scope_id, asset_id)
    return residual


def cancel_run(scope_id: str, run_id: str) -> dict[str, Any]:
    """取消一次预览：只回收本次运行新建且仍未被引用的暂存内容。"""
    scope_value = (scope_id or "").strip()
    record = _load_run(scope_value, run_id)
    if record.status != STATUS_PREVIEWED:
        raise RunStateError(RUN_STATE_CHANGED, "该运行已不处于可取消状态")

    reclaim = _reclaim(scope_value, list(record.plan.get("staged") or []))
    cancelled_plan = json.loads(json.dumps(record.plan, ensure_ascii=False))
    cancelled_plan["outcome"] = {"reclaimed": reclaim}
    now = datetime.now(timezone.utc)
    stored = _store().save(
        RunRecord(
            run_id=record.run_id,
            scope_id=record.scope_id,
            supplier_id=record.supplier_id,
            status=STATUS_CANCELLED,
            revision=int(record.revision) + 1,
            archive_digest=record.archive_digest,
            context_digest=record.context_digest,
            plan=cancelled_plan,
            created_at=record.created_at,
            updated_at=now,
        ),
        STATUS_PREVIEWED,
    )
    return {
        "capability": CAPABILITY,
        "import_version": IMPORT_VERSION,
        "run_id": stored.run_id,
        "scope_id": stored.scope_id,
        "status": stored.status,
        "revision": int(stored.revision),
        "reclaimed": reclaim,
        "guarantees": guarantees(),
        "note": LOCAL_ONLY_NOTE,
    }
