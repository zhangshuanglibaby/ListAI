# -*- coding: utf-8 -*-
"""知识文档、版本与结构化片段（任务 34）。

- 文档来源如实标注：平台快照不代表店铺级验证，企业规范不得冒充平台规则，
  领域术语不替代原始商品证据；来源地址只作标注，运行时不访问任何外部地址；
- 文档内容只按资料保存：文档中的操作指令不会被执行；
- 新版本初始为 ``review_ready``：未核对的新版本不作为可用规则，
  ``active_version_id`` 仍指向旧版本，只有激活成功才原子切换；
- 激活失败（版本冲突、解析失败、版本未就绪）不改变已有激活版本；
- 片段按文档与版本隔离：不同文档或不同版本的片段不得混合，同名文档各自独立；
- 解析失败（全文没有任何标题行或内容不是可解析的纯文本）时 status 为 ``failed``，
  失败原因非空，且不产生任何片段。

任务 35 的关键词检索在同一个存储上读取：

- 检索前过滤数据范围、授权范围、有效版本、平台、市场与类目；平台/市场/类目未标注的
  文档视为适用通用规范，任何过滤条件下都保留；
- 缺省只读取各文档的激活版本；历史复盘必须显式指定旧快照版本；
- 激活前先验证新索引（目标版本必须有可用片段），验证不通过时激活版本保持不变。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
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

LOGGER = logging.getLogger("listai.knowledge")

# --- 取值 -------------------------------------------------------------

SOURCE_PLATFORM_SNAPSHOT = "platform_snapshot"
SOURCE_ENTERPRISE_SPEC = "enterprise_spec"
SOURCE_DOMAIN_TERMS = "domain_terms"
VALID_SOURCE_TYPES: tuple[str, ...] = (
    SOURCE_PLATFORM_SNAPSHOT,
    SOURCE_ENTERPRISE_SPEC,
    SOURCE_DOMAIN_TERMS,
)

REVIEW_READY_STATUS = "review_ready"
ACTIVE_STATUS = "active"
FAILED_STATUS = "failed"
SUPERSEDED_STATUS = "superseded"
VALID_STATUSES: tuple[str, ...] = (
    REVIEW_READY_STATUS,
    ACTIVE_STATUS,
    FAILED_STATUS,
    SUPERSEDED_STATUS,
)

DEFAULT_LIMIT = 20
MAX_LIMIT = 100

MAX_TITLE_LENGTH = 200
MAX_VERSION_LABEL_LENGTH = 100
MAX_LANGUAGE_LENGTH = 40
MAX_ACCESS_SCOPE_LENGTH = 100
MAX_SHORT_FIELD_LENGTH = 100
MAX_SOURCE_URL_LENGTH = 2000

DOCUMENT_COLUMNS = (
    "document_id, scope_id, title, source_type, language, platform, market, "
    "category, access_scope, effective_from, source_url, active_version_id, "
    "created_at, updated_at"
)
VERSION_COLUMNS = (
    "version_id, document_id, scope_id, version_number, version_label, status, "
    "content_digest, failure_reason, asset_id, created_at, updated_at"
)
CHUNK_COLUMNS = (
    "chunk_id, document_id, version_id, scope_id, chunk_index, parent_section, "
    "content, language, source_type, source_url, rule_number, term, created_at"
)
# 检索用列：片段原文与文档标注、版本标签一起取出，过滤条件在数据库侧完成。
RETRIEVAL_COLUMNS = (
    "c.chunk_id, c.document_id, c.version_id, c.scope_id, c.chunk_index, "
    "c.parent_section, c.content, c.language, c.source_type, c.source_url, "
    "c.rule_number, c.term, d.title, v.version_label"
)

# 与迁移 0016_knowledge_documents 保持一致；使用 IF NOT EXISTS，迁移未执行时按需补建。
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS knowledge_documents (
        document_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        title TEXT NOT NULL,
        source_type TEXT NOT NULL
            CHECK (source_type IN ('platform_snapshot', 'enterprise_spec', 'domain_terms')),
        language TEXT NOT NULL,
        platform TEXT,
        market TEXT,
        category TEXT,
        access_scope TEXT NOT NULL,
        effective_from TEXT,
        source_url TEXT,
        active_version_id TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS knowledge_document_versions (
        version_id TEXT PRIMARY KEY,
        document_id TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        version_number INTEGER NOT NULL DEFAULT 1,
        version_label TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'review_ready'
            CHECK (status IN ('review_ready', 'active', 'failed', 'superseded')),
        content_digest TEXT NOT NULL,
        failure_reason TEXT,
        asset_id TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (document_id, version_number)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS knowledge_document_chunks (
        chunk_id TEXT PRIMARY KEY,
        document_id TEXT NOT NULL,
        version_id TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        chunk_index INTEGER NOT NULL,
        parent_section TEXT NOT NULL,
        content TEXT NOT NULL,
        language TEXT NOT NULL,
        source_type TEXT NOT NULL,
        source_url TEXT,
        rule_number TEXT,
        term TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (version_id, chunk_index)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_knowledge_documents_scope_created "
    "ON knowledge_documents (scope_id, created_at, document_id)",
    "CREATE INDEX IF NOT EXISTS ix_knowledge_document_versions_document "
    "ON knowledge_document_versions (document_id, version_number)",
    "CREATE INDEX IF NOT EXISTS ix_knowledge_document_chunks_version "
    "ON knowledge_document_chunks (version_id, chunk_index)",
)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False

# 编号只含大写字母、数字与下划线；术语行是其余带冒号的行。
RULE_LINE_PATTERN = re.compile(r"^([A-Z0-9_]+)\s*[:：]\s*(.+)$")
TERM_LINE_PATTERN = re.compile(r"^([^\s:：][^:：]{0,119}?)\s*[:：]\s*(.+)$")


# --- 异常 -------------------------------------------------------------


class KnowledgeStoreError(RuntimeError):
    """知识文档存储不可用；调用方应返回通用错误，不泄漏细节。"""


class InvalidCursorError(ValueError):
    """分页游标无法解析；调用方应返回参数错误。"""


class DocumentNotFoundError(RuntimeError):
    """给已有文档追加版本时，文档不存在或不属于该范围。"""


class RevisionConflictError(RuntimeError):
    """期望的激活版本与当前激活版本不一致；激活版本不得改变。"""

    def __init__(self, current_active_version_id: str | None) -> None:
        super().__init__("active version conflict")
        self.current_active_version_id = current_active_version_id


class VersionNotReadyError(RuntimeError):
    """目标版本不存在或尚未就绪；激活版本不得改变。"""


class DocumentParseFailedError(RuntimeError):
    """目标版本解析失败；激活版本不得改变。"""


class IndexNotVerifiedError(RuntimeError):
    """目标版本的新索引未通过验证；激活版本不得改变。"""


# --- 记录 -------------------------------------------------------------


@dataclass(frozen=True)
class DocumentRecord:
    """一份知识文档；版本信息随版本给出，文档本身只保存标注与激活版本。"""

    document_id: str
    scope_id: str
    title: str
    source_type: str
    language: str
    platform: str | None
    market: str | None
    category: str | None
    access_scope: str
    effective_from: str | None
    source_url: str | None
    active_version_id: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class VersionRecord:
    """文档的一个版本；解析失败的版本不产生任何片段。"""

    version_id: str
    document_id: str
    scope_id: str
    version_number: int
    version_label: str
    status: str
    content_digest: str
    failure_reason: str | None
    asset_id: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class ChunkRecord:
    """一个结构化片段；按文档与版本隔离。"""

    chunk_id: str
    document_id: str
    version_id: str
    scope_id: str
    chunk_index: int
    parent_section: str
    content: str
    language: str
    source_type: str
    source_url: str | None
    rule_number: str | None
    term: str | None
    created_at: datetime


@dataclass(frozen=True)
class RetrievalRow:
    """一条可检索的片段；附带文档标题与版本标签，出处信息随候选一起返回。"""

    chunk_id: str
    document_id: str
    version_id: str
    scope_id: str
    chunk_index: int
    parent_section: str
    content: str
    language: str
    source_type: str
    source_url: str | None
    rule_number: str | None
    term: str | None
    document_title: str
    version_label: str


@dataclass(frozen=True)
class ParsedChunk:
    """解析出的片段内容；rule_number 与 term 只在对应行出现时给出。"""

    parent_section: str
    content: str
    rule_number: str | None = None
    term: str | None = None


@dataclass(frozen=True)
class ParseOutcome:
    """解析结果；失败时 chunks 为空且 failure_reason 非空。"""

    chunks: tuple[ParsedChunk, ...]
    failure_reason: str | None


@dataclass(frozen=True)
class ActivationResult:
    """一次成功激活的结果。"""

    document_id: str
    active_version_id: str
    previous_active_version_id: str | None
    status: str


def _iso_utc(value: datetime) -> str:
    """统一输出 UTC ISO 8601 时间戳。"""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def compute_content_digest(content: bytes) -> str:
    """文档内容摘要：sha256 的 64 位小写十六进制。"""
    return hashlib.sha256(content).hexdigest()


# --- 纯函数：解析与切分 -----------------------------------------------


def _is_heading(line: str) -> bool:
    return line.startswith("#")


def _heading_text(line: str) -> str:
    """父章节名取标题文本；标题本身不进入片段内容。"""
    text_value = line.lstrip("#").strip()
    return text_value or line.strip()


def parse_document_text(raw_text: str) -> ParseOutcome:
    """把本地纯文本切成结构化片段。

    - 标题行（以 # 开头）开启新的父章节，标题本身不进入片段内容；
    - 连续的以 | 开头的表格行合成一个片段，表头与分隔行保留在同一片段内；
    - 「编号: 内容」且编号只含大写字母、数字与下划线的行单独成片，rule_number 为该编号；
    - 「术语: 定义」的行单独成片，term 为该术语；
    - 其他非空行合成当前章节的一个正文片段，空行只作分隔；
    - 全文没有任何标题行时判为解析失败，不产生任何片段。
    """
    lines = raw_text.split("\n")
    normalized = [
        line[:-1] if line.endswith("\r") else line for line in lines
    ]
    stripped_lines = [line.strip() for line in normalized]

    if not any(_is_heading(line) for line in stripped_lines):
        return ParseOutcome(
            chunks=(),
            failure_reason="文档中没有任何标题行，无法识别父章节，解析失败",
        )

    chunks: list[ParsedChunk] = []
    section: str | None = None
    body: list[str] = []
    table: list[str] = []

    def flush_body() -> None:
        nonlocal body
        if body and section is not None:
            chunks.append(ParsedChunk(parent_section=section, content="\n".join(body)))
        body = []

    def flush_table() -> None:
        nonlocal table
        if table and section is not None:
            chunks.append(ParsedChunk(parent_section=section, content="\n".join(table)))
        table = []

    for line in stripped_lines:
        if not line:
            # 空行只作分隔，不进入片段内容。
            flush_body()
            flush_table()
            continue

        if _is_heading(line):
            flush_body()
            flush_table()
            section = _heading_text(line)
            continue

        if section is None:
            # 首个标题之前的内容没有父章节，不产生片段。
            continue

        if line.startswith("|"):
            flush_body()
            table.append(line)
            continue

        flush_table()

        rule_match = RULE_LINE_PATTERN.match(line)
        if rule_match is not None:
            flush_body()
            chunks.append(
                ParsedChunk(
                    parent_section=section,
                    content=line,
                    rule_number=rule_match.group(1),
                )
            )
            continue

        term_match = TERM_LINE_PATTERN.match(line)
        if term_match is not None:
            flush_body()
            chunks.append(
                ParsedChunk(
                    parent_section=section,
                    content=line,
                    term=term_match.group(1).strip(),
                )
            )
            continue

        body.append(line)

    flush_body()
    flush_table()
    return ParseOutcome(chunks=tuple(chunks), failure_reason=None)


def parse_document_content(content: bytes | None) -> ParseOutcome:
    """按字节解析文档内容；无法解码或没有标题行都判为解析失败。"""
    if content is None:
        return ParseOutcome(chunks=(), failure_reason="文档内容不可读取，解析失败")
    try:
        raw_text = content.decode("utf-8")
    except UnicodeDecodeError:
        return ParseOutcome(
            chunks=(),
            failure_reason="文档内容不是可解析的 UTF-8 纯文本，解析失败",
        )
    return parse_document_text(raw_text)


# --- 纯函数：游标 -----------------------------------------------------


def encode_document_cursor(document: DocumentRecord) -> str:
    payload = json.dumps(
        {
            "created_at": _iso_utc(document.created_at),
            "document_id": document.document_id,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    encoded = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")
    return encoded.rstrip("=")


def decode_document_cursor(raw: str) -> tuple[datetime, str]:
    candidate = (raw or "").strip()
    if not candidate:
        raise InvalidCursorError("empty cursor")
    padding = "=" * (-len(candidate) % 4)
    try:
        decoded = base64.urlsafe_b64decode(candidate + padding).decode("utf-8")
        data = json.loads(decoded)
        created_at = datetime.fromisoformat(str(data["created_at"]))
        document_id = str(data["document_id"])
    except (binascii.Error, ValueError, KeyError, TypeError) as exc:
        raise InvalidCursorError("invalid cursor") from exc
    if not document_id:
        raise InvalidCursorError("invalid cursor")
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return created_at.astimezone(timezone.utc), document_id


def encode_chunk_cursor(chunk: ChunkRecord) -> str:
    payload = json.dumps(
        {"version_id": chunk.version_id, "chunk_index": int(chunk.chunk_index)},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    encoded = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")
    return encoded.rstrip("=")


def decode_chunk_cursor(raw: str) -> tuple[str, int]:
    candidate = (raw or "").strip()
    if not candidate:
        raise InvalidCursorError("empty cursor")
    padding = "=" * (-len(candidate) % 4)
    try:
        decoded = base64.urlsafe_b64decode(candidate + padding).decode("utf-8")
        data = json.loads(decoded)
        version_id = str(data["version_id"])
        chunk_index = int(data["chunk_index"])
    except (binascii.Error, ValueError, KeyError, TypeError) as exc:
        raise InvalidCursorError("invalid cursor") from exc
    if not version_id or chunk_index < 0:
        raise InvalidCursorError("invalid cursor")
    return version_id, chunk_index


# --- 纯函数：对外载荷 -------------------------------------------------


def version_payload(version: VersionRecord) -> dict[str, Any]:
    return {
        "version_id": version.version_id,
        "document_id": version.document_id,
        "version_number": int(version.version_number),
        "version_label": version.version_label,
        "status": version.status,
        "content_digest": version.content_digest,
        "failure_reason": version.failure_reason,
        "created_at": _iso_utc(version.created_at),
        "updated_at": _iso_utc(version.updated_at),
    }


def document_payload(
    document: DocumentRecord,
    version: VersionRecord | None,
    versions: list[VersionRecord] | None = None,
) -> dict[str, Any]:
    """文档对象：标注字段原样回传，未知生效日期保持为 null。"""
    return {
        "document_id": document.document_id,
        "version_id": version.version_id if version is not None else None,
        "status": version.status if version is not None else REVIEW_READY_STATUS,
        "title": document.title,
        "source_type": document.source_type,
        "version_label": version.version_label if version is not None else None,
        "content_digest": version.content_digest if version is not None else None,
        "language": document.language,
        "platform": document.platform,
        "market": document.market,
        "category": document.category,
        "access_scope": document.access_scope,
        "scope_id": document.scope_id,
        "effective_from": document.effective_from,
        "source_url": document.source_url,
        "failure_reason": version.failure_reason if version is not None else None,
        "active_version_id": document.active_version_id,
        "created_at": _iso_utc(document.created_at),
        "updated_at": _iso_utc(document.updated_at),
        "versions": [version_payload(item) for item in (versions or [])],
    }


def chunk_payload(chunk: ChunkRecord, before: str, after: str) -> dict[str, Any]:
    return {
        "chunk_id": chunk.chunk_id,
        "document_id": chunk.document_id,
        "version_id": chunk.version_id,
        "chunk_index": int(chunk.chunk_index),
        "parent_section": chunk.parent_section,
        "content": chunk.content,
        "context": {"before": before, "after": after},
        "language": chunk.language,
        "source_type": chunk.source_type,
        "source_url": chunk.source_url,
        "rule_number": chunk.rule_number,
        "term": chunk.term,
    }


# --- 持久化 -----------------------------------------------------------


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
            raise KnowledgeStoreError("knowledge storage unavailable") from exc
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
        KnowledgeStoreError,
        InvalidCursorError,
        DocumentNotFoundError,
        RevisionConflictError,
        VersionNotReadyError,
        DocumentParseFailedError,
        IndexNotVerifiedError,
    ):
        raise
    except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
        raise KnowledgeStoreError("knowledge storage unavailable") from exc
    finally:
        engine.dispose()


def _row_to_document(row: Any) -> DocumentRecord:
    return DocumentRecord(
        document_id=row[0],
        scope_id=row[1],
        title=row[2],
        source_type=row[3],
        language=row[4],
        platform=row[5],
        market=row[6],
        category=row[7],
        access_scope=row[8],
        effective_from=row[9],
        source_url=row[10],
        active_version_id=row[11],
        created_at=row[12],
        updated_at=row[13],
    )


def _row_to_version(row: Any) -> VersionRecord:
    return VersionRecord(
        version_id=row[0],
        document_id=row[1],
        scope_id=row[2],
        version_number=int(row[3]),
        version_label=row[4],
        status=row[5],
        content_digest=row[6],
        failure_reason=row[7],
        asset_id=row[8],
        created_at=row[9],
        updated_at=row[10],
    )


def _row_to_chunk(row: Any) -> ChunkRecord:
    return ChunkRecord(
        chunk_id=row[0],
        document_id=row[1],
        version_id=row[2],
        scope_id=row[3],
        chunk_index=int(row[4]),
        parent_section=row[5],
        content=row[6],
        language=row[7],
        source_type=row[8],
        source_url=row[9],
        rule_number=row[10],
        term=row[11],
        created_at=row[12],
    )


def _row_to_retrieval(row: Any) -> RetrievalRow:
    return RetrievalRow(
        chunk_id=row[0],
        document_id=row[1],
        version_id=row[2],
        scope_id=row[3],
        chunk_index=int(row[4]),
        parent_section=row[5],
        content=row[6],
        language=row[7],
        source_type=row[8],
        source_url=row[9],
        rule_number=row[10],
        term=row[11],
        document_title=row[12],
        version_label=row[13],
    )


def _select_document(connection: Any, scope_id: str, document_id: str) -> DocumentRecord | None:
    row = connection.execute(
        text(
            f"SELECT {DOCUMENT_COLUMNS} FROM knowledge_documents "
            "WHERE document_id = :document_id AND scope_id = :scope_id"
        ),
        {"document_id": document_id, "scope_id": scope_id},
    ).first()
    if row is None:
        return None
    return _row_to_document(row)


def _select_latest_version(connection: Any, document_id: str) -> VersionRecord | None:
    row = connection.execute(
        text(
            f"SELECT {VERSION_COLUMNS} FROM knowledge_document_versions "
            "WHERE document_id = :document_id "
            "ORDER BY version_number DESC LIMIT 1"
        ),
        {"document_id": document_id},
    ).first()
    if row is None:
        return None
    return _row_to_version(row)


def create_document_version(
    scope_id: str,
    *,
    asset_id: str,
    title: str,
    source_type: str,
    version_label: str,
    language: str,
    platform: str | None,
    market: str | None,
    category: str | None,
    access_scope: str,
    effective_from: str | None,
    source_url: str | None,
    document_id: str | None,
    content: bytes | None,
) -> tuple[DocumentRecord, VersionRecord]:
    """创建文档或给已有文档追加一个新版本。

    新版本初始为 ``review_ready``（解析失败为 ``failed``）；已有激活版本不变，
    未核对的新版本不作为可用规则。文档内容只按资料保存，不执行其中的任何指令。
    """
    digest = compute_content_digest(content or b"")
    outcome = parse_document_content(content)
    now = datetime.now(timezone.utc)

    with _connection(write=True) as connection:
        if document_id:
            existing = _select_document(connection, scope_id, document_id)
            if existing is None:
                raise DocumentNotFoundError("document not found")
            connection.execute(
                text(
                    "UPDATE knowledge_documents SET title = :title, "
                    "source_type = :source_type, language = :language, "
                    "platform = :platform, market = :market, category = :category, "
                    "access_scope = :access_scope, effective_from = :effective_from, "
                    "source_url = :source_url, updated_at = :updated_at "
                    "WHERE document_id = :document_id AND scope_id = :scope_id"
                ),
                {
                    "title": title,
                    "source_type": source_type,
                    "language": language,
                    "platform": platform,
                    "market": market,
                    "category": category,
                    "access_scope": access_scope,
                    "effective_from": effective_from,
                    "source_url": source_url,
                    "updated_at": now,
                    "document_id": document_id,
                    "scope_id": scope_id,
                },
            )
            target_document_id = existing.document_id
            next_number_row = connection.execute(
                text(
                    "SELECT coalesce(max(version_number), 0) "
                    "FROM knowledge_document_versions WHERE document_id = :document_id"
                ),
                {"document_id": target_document_id},
            ).first()
            version_number = int(next_number_row[0]) + 1
        else:
            target_document_id = f"doc-{uuid.uuid4().hex[:16]}"
            version_number = 1
            connection.execute(
                text(
                    "INSERT INTO knowledge_documents (document_id, scope_id, title, "
                    "source_type, language, platform, market, category, access_scope, "
                    "effective_from, source_url, active_version_id, created_at, updated_at) "
                    "VALUES (:document_id, :scope_id, :title, :source_type, :language, "
                    ":platform, :market, :category, :access_scope, :effective_from, "
                    ":source_url, NULL, :created_at, :updated_at)"
                ),
                {
                    "document_id": target_document_id,
                    "scope_id": scope_id,
                    "title": title,
                    "source_type": source_type,
                    "language": language,
                    "platform": platform,
                    "market": market,
                    "category": category,
                    "access_scope": access_scope,
                    "effective_from": effective_from,
                    "source_url": source_url,
                    "created_at": now,
                    "updated_at": now,
                },
            )

        version_id = f"ver-{uuid.uuid4().hex[:16]}"
        status = FAILED_STATUS if outcome.failure_reason else REVIEW_READY_STATUS
        connection.execute(
            text(
                "INSERT INTO knowledge_document_versions (version_id, document_id, "
                "scope_id, version_number, version_label, status, content_digest, "
                "failure_reason, asset_id, created_at, updated_at) "
                "VALUES (:version_id, :document_id, :scope_id, :version_number, "
                ":version_label, :status, :content_digest, :failure_reason, "
                ":asset_id, :created_at, :updated_at)"
            ),
            {
                "version_id": version_id,
                "document_id": target_document_id,
                "scope_id": scope_id,
                "version_number": version_number,
                "version_label": version_label,
                "status": status,
                "content_digest": digest,
                "failure_reason": outcome.failure_reason,
                "asset_id": asset_id,
                "created_at": now,
                "updated_at": now,
            },
        )

        # 解析失败的版本不得产生任何可用片段。
        if not outcome.failure_reason:
            for index, parsed in enumerate(outcome.chunks):
                connection.execute(
                    text(
                        "INSERT INTO knowledge_document_chunks (chunk_id, document_id, "
                        "version_id, scope_id, chunk_index, parent_section, content, "
                        "language, source_type, source_url, rule_number, term, created_at) "
                        "VALUES (:chunk_id, :document_id, :version_id, :scope_id, "
                        ":chunk_index, :parent_section, :content, :language, "
                        ":source_type, :source_url, :rule_number, :term, :created_at)"
                    ),
                    {
                        "chunk_id": f"chk-{uuid.uuid4().hex[:16]}",
                        "document_id": target_document_id,
                        "version_id": version_id,
                        "scope_id": scope_id,
                        "chunk_index": index,
                        "parent_section": parsed.parent_section,
                        "content": parsed.content,
                        "language": language,
                        "source_type": source_type,
                        "source_url": source_url,
                        "rule_number": parsed.rule_number,
                        "term": parsed.term,
                        "created_at": now,
                    },
                )

        document = _select_document(connection, scope_id, target_document_id)
        version_row = connection.execute(
            text(
                f"SELECT {VERSION_COLUMNS} FROM knowledge_document_versions "
                "WHERE version_id = :version_id"
            ),
            {"version_id": version_id},
        ).first()

    if document is None or version_row is None:
        raise KnowledgeStoreError("knowledge storage unavailable")
    return document, _row_to_version(version_row)


def get_document(scope_id: str, document_id: str) -> DocumentRecord | None:
    candidate = (document_id or "").strip()
    if not candidate:
        return None
    with _connection(write=False) as connection:
        return _select_document(connection, scope_id, candidate)


def get_version(
    scope_id: str, document_id: str, version_id: str
) -> VersionRecord | None:
    candidate = (version_id or "").strip()
    if not candidate:
        return None
    with _connection(write=False) as connection:
        row = connection.execute(
            text(
                f"SELECT {VERSION_COLUMNS} FROM knowledge_document_versions "
                "WHERE version_id = :version_id AND document_id = :document_id "
                "AND scope_id = :scope_id"
            ),
            {
                "version_id": candidate,
                "document_id": document_id,
                "scope_id": scope_id,
            },
        ).first()
    if row is None:
        return None
    return _row_to_version(row)


def list_versions(scope_id: str, document_id: str) -> list[VersionRecord]:
    with _connection(write=False) as connection:
        rows = connection.execute(
            text(
                f"SELECT {VERSION_COLUMNS} FROM knowledge_document_versions "
                "WHERE document_id = :document_id AND scope_id = :scope_id "
                "ORDER BY version_number"
            ),
            {"document_id": document_id, "scope_id": scope_id},
        ).all()
    return [_row_to_version(row) for row in rows]


def list_documents(
    scope_id: str,
    source_type: str | None = None,
    status: str | None = None,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> tuple[list[tuple[DocumentRecord, VersionRecord | None]], str | None]:
    """按范围、来源与状态分页列出文档；结果按 created_at 与 document_id 稳定排序。"""
    clauses = ["scope_id = :scope_id"]
    params: dict[str, Any] = {
        "scope_id": scope_id,
        "row_limit": int(limit) + 1,
    }
    if source_type:
        clauses.append("source_type = :source_type")
        params["source_type"] = source_type
    if status:
        clauses.append(
            "document_id IN ("
            "SELECT v.document_id FROM knowledge_document_versions v "
            "WHERE v.version_number = ("
            "SELECT max(v2.version_number) FROM knowledge_document_versions v2 "
            "WHERE v2.document_id = v.document_id"
            ") AND v.status = :status)"
        )
        params["status"] = status
    if cursor:
        cursor_created_at, cursor_document_id = decode_document_cursor(cursor)
        clauses.append(
            "(created_at, document_id) > (:cursor_created_at, :cursor_document_id)"
        )
        params["cursor_created_at"] = cursor_created_at
        params["cursor_document_id"] = cursor_document_id

    statement = (
        f"SELECT {DOCUMENT_COLUMNS} FROM knowledge_documents WHERE "
        + " AND ".join(clauses)
        + " ORDER BY created_at, document_id LIMIT :row_limit"
    )
    with _connection(write=False) as connection:
        rows = connection.execute(text(statement), params).all()
        documents = [_row_to_document(row) for row in rows]
        has_more = len(documents) > int(limit)
        page = documents[: int(limit)]
        items = [
            (document, _select_latest_version(connection, document.document_id))
            for document in page
        ]
    next_cursor = encode_document_cursor(page[-1]) if has_more and page else None
    return items, next_cursor


def list_chunks(
    scope_id: str,
    document_id: str,
    version_id: str,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> tuple[list[ChunkRecord], str | None]:
    """按版本列出片段；只返回该文档该版本的片段，不混入其他文档或版本。"""
    clauses = [
        "scope_id = :scope_id",
        "document_id = :document_id",
        "version_id = :version_id",
    ]
    params: dict[str, Any] = {
        "scope_id": scope_id,
        "document_id": document_id,
        "version_id": version_id,
        "row_limit": int(limit) + 1,
    }
    if cursor:
        cursor_version_id, cursor_index = decode_chunk_cursor(cursor)
        if cursor_version_id != version_id:
            raise InvalidCursorError("invalid cursor")
        clauses.append("chunk_index > :cursor_index")
        params["cursor_index"] = cursor_index

    statement = (
        f"SELECT {CHUNK_COLUMNS} FROM knowledge_document_chunks WHERE "
        + " AND ".join(clauses)
        + " ORDER BY chunk_index LIMIT :row_limit"
    )
    with _connection(write=False) as connection:
        rows = connection.execute(text(statement), params).all()

    records = [_row_to_chunk(row) for row in rows]
    has_more = len(records) > int(limit)
    page = records[: int(limit)]
    next_cursor = encode_chunk_cursor(page[-1]) if has_more and page else None
    return page, next_cursor


def get_chunk_by_index(
    scope_id: str, version_id: str, chunk_index: int
) -> ChunkRecord | None:
    """读取同一文档同一版本中指定序号片段的原文，用于返回相邻上下文。"""
    if chunk_index < 0:
        return None
    with _connection(write=False) as connection:
        row = connection.execute(
            text(
                f"SELECT {CHUNK_COLUMNS} FROM knowledge_document_chunks "
                "WHERE version_id = :version_id AND scope_id = :scope_id "
                "AND chunk_index = :chunk_index"
            ),
            {
                "version_id": version_id,
                "scope_id": scope_id,
                "chunk_index": int(chunk_index),
            },
        ).first()
    if row is None:
        return None
    return _row_to_chunk(row)


def list_retrieval_rows(
    scope_id: str,
    *,
    access_scope: str,
    platform: str | None = None,
    market: str | None = None,
    category: str | None = None,
    snapshot_version_id: str | None = None,
) -> list[RetrievalRow]:
    """按授权范围、有效版本、平台、市场与类目取出可检索片段。

    - 缺省只读取各文档的激活版本；显式给出 ``snapshot_version_id`` 时只读取该旧快照；
    - 平台、市场与类目未标注的文档视为适用通用规范，任何过滤条件下都保留；
    - 解析失败的版本没有任何片段，天然不会出现在结果里。
    """
    clauses = [
        "c.scope_id = :scope_id",
        "d.scope_id = :scope_id",
        "d.access_scope = :access_scope",
        "v.status <> :failed_status",
    ]
    params: dict[str, Any] = {
        "scope_id": scope_id,
        "access_scope": access_scope,
        "failed_status": FAILED_STATUS,
    }

    snapshot = (snapshot_version_id or "").strip()
    if snapshot:
        clauses.append("c.version_id = :snapshot_version_id")
        params["snapshot_version_id"] = snapshot
    else:
        clauses.append("d.active_version_id IS NOT NULL")
        clauses.append("c.version_id = d.active_version_id")

    for column, value in (
        ("platform", platform),
        ("market", market),
        ("category", category),
    ):
        candidate = (value or "").strip()
        if not candidate:
            continue
        # 未标注的文档是适用通用规范，任何过滤条件下都必须保留。
        clauses.append(
            f"(d.{column} IS NULL OR lower(d.{column}) = lower(:filter_{column}))"
        )
        params[f"filter_{column}"] = candidate

    statement = (
        f"SELECT {RETRIEVAL_COLUMNS} FROM knowledge_document_chunks c "
        "JOIN knowledge_documents d "
        "ON d.document_id = c.document_id AND d.scope_id = c.scope_id "
        "JOIN knowledge_document_versions v "
        "ON v.version_id = c.version_id AND v.scope_id = c.scope_id "
        "WHERE "
        + " AND ".join(clauses)
        + " ORDER BY c.document_id, c.version_id, c.chunk_index"
    )

    with _connection(write=False) as connection:
        rows = connection.execute(text(statement), params).all()
    return [_row_to_retrieval(row) for row in rows]


def list_documents_pending_review(scope_id: str, *, access_scope: str) -> list[str]:
    """列出存在比激活版本更新的待核对版本的文档；只用于提示复查执行规则。"""
    statement = (
        "SELECT d.document_id FROM knowledge_documents d "
        "WHERE d.scope_id = :scope_id AND d.access_scope = :access_scope "
        "AND EXISTS ("
        "SELECT 1 FROM knowledge_document_versions v "
        "WHERE v.document_id = d.document_id AND v.scope_id = d.scope_id "
        "AND (d.active_version_id IS NULL OR v.version_number > ("
        "SELECT va.version_number FROM knowledge_document_versions va "
        "WHERE va.version_id = d.active_version_id AND va.scope_id = d.scope_id"
        ")))"
        " ORDER BY d.document_id"
    )
    with _connection(write=False) as connection:
        rows = connection.execute(
            text(statement),
            {"scope_id": scope_id, "access_scope": access_scope},
        ).all()
    return [str(row[0]) for row in rows]


def verify_version_snapshot(
    scope_id: str, snapshot_version_id: str
) -> VersionRecord | None:
    """确认显式指定的旧快照版本存在且属于该范围。"""
    candidate = (snapshot_version_id or "").strip()
    if not candidate:
        return None
    with _connection(write=False) as connection:
        row = connection.execute(
            text(
                f"SELECT {VERSION_COLUMNS} FROM knowledge_document_versions "
                "WHERE version_id = :version_id AND scope_id = :scope_id"
            ),
            {"version_id": candidate, "scope_id": scope_id},
        ).first()
    if row is None:
        return None
    return _row_to_version(row)


def activate_version(
    scope_id: str,
    document_id: str,
    version_id: str,
    expected_active_version_id: str | None,
) -> ActivationResult | None:
    """原子切换激活版本；任何失败都不改变已有激活版本。

    文档不存在返回 None；期望版本与当前激活版本不一致抛 RevisionConflictError；
    目标版本解析失败抛 DocumentParseFailedError；目标版本不存在或尚未就绪抛
    VersionNotReadyError；新索引没有任何可用片段时抛 IndexNotVerifiedError。
    切换前先验证新索引，验证通过才在同一个事务里原子切换。
    """
    expected = (expected_active_version_id or "").strip() or None
    target = (version_id or "").strip()

    with _connection(write=True) as connection:
        row = connection.execute(
            text(
                f"SELECT {DOCUMENT_COLUMNS} FROM knowledge_documents "
                "WHERE document_id = :document_id AND scope_id = :scope_id "
                "FOR UPDATE"
            ),
            {"document_id": document_id, "scope_id": scope_id},
        ).first()
        if row is None:
            return None
        document = _row_to_document(row)

        current = document.active_version_id
        if current != expected:
            raise RevisionConflictError(current)

        version_row = connection.execute(
            text(
                f"SELECT {VERSION_COLUMNS} FROM knowledge_document_versions "
                "WHERE version_id = :version_id AND document_id = :document_id "
                "AND scope_id = :scope_id"
            ),
            {
                "version_id": target,
                "document_id": document_id,
                "scope_id": scope_id,
            },
        ).first()
        if version_row is None:
            raise VersionNotReadyError("version not found")
        version = _row_to_version(version_row)

        if version.status == FAILED_STATUS:
            raise DocumentParseFailedError("version parse failed")
        if version.status not in (
            REVIEW_READY_STATUS,
            ACTIVE_STATUS,
            SUPERSEDED_STATUS,
        ):
            raise VersionNotReadyError("version not ready")

        # 先验证新索引：没有任何可用片段的版本不得成为激活版本，激活版本保持不变。
        chunk_count_row = connection.execute(
            text(
                "SELECT count(*) FROM knowledge_document_chunks "
                "WHERE scope_id = :scope_id AND document_id = :document_id "
                "AND version_id = :version_id"
            ),
            {
                "scope_id": scope_id,
                "document_id": document_id,
                "version_id": target,
            },
        ).first()
        if chunk_count_row is None or int(chunk_count_row[0]) <= 0:
            raise IndexNotVerifiedError("new index has no usable chunks")

        now = datetime.now(timezone.utc)
        updated = connection.execute(
            text(
                "UPDATE knowledge_documents SET active_version_id = :version_id, "
                "updated_at = :updated_at "
                "WHERE document_id = :document_id AND scope_id = :scope_id "
                "AND active_version_id IS NOT DISTINCT FROM :expected "
                f"RETURNING {DOCUMENT_COLUMNS}"
            ),
            {
                "version_id": target,
                "updated_at": now,
                "document_id": document_id,
                "scope_id": scope_id,
                "expected": expected,
            },
        ).first()
        if updated is None:
            latest = _select_document(connection, scope_id, document_id)
            raise RevisionConflictError(
                latest.active_version_id if latest is not None else None
            )

        if current is not None and current != target:
            connection.execute(
                text(
                    "UPDATE knowledge_document_versions SET status = :status, "
                    "updated_at = :updated_at WHERE version_id = :version_id"
                ),
                {"status": SUPERSEDED_STATUS, "updated_at": now, "version_id": current},
            )
        connection.execute(
            text(
                "UPDATE knowledge_document_versions SET status = :status, "
                "updated_at = :updated_at WHERE version_id = :version_id"
            ),
            {"status": ACTIVE_STATUS, "updated_at": now, "version_id": target},
        )

    return ActivationResult(
        document_id=document_id,
        active_version_id=target,
        previous_active_version_id=current,
        status=ACTIVE_STATUS,
    )
