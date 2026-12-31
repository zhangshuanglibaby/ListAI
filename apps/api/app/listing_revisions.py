"""逐字段编辑、重生成与比较版本（任务 29）。

本模块是**文案层的编辑器**，不是核实入口，也不是审批入口：

- **编辑不等于批准。** 每次编辑或采纳都产生**新修订**，历史修订**只读**：
  ``listing_revision_versions`` 只有 ``INSERT``，没有任何更新或删除路径。
  ``approved`` / ``listing_approved`` / ``approved_for_export`` 恒为假，审批属于 ``#30``。
  ``AUTO_CONFIRM`` 与 ``AUTO_APPROVE`` 恒为 ``False``。
- **只改英文内容。** 本模块不写核实存储、不写刊登、不写变体售价：中文货源资料、
  已确认事实、SKU 与金额都不被文案编辑改动。变体与金额只以**只读快照**随修订留档，
  供比较版本时证明「未选变体与金额保持原值」。
- **重生成必须过 #28 同一套越界校验。** 候选稿在受理后由本地确定性回放渲染，
  提交前用 ``listing_generation._verify_fields`` 整束重跑（不信任上游）：
  ``SCOPE_OVERREACH`` / ``CLAIM_OVERREACH`` / ``UNCITED_CLAIM`` / ``PRICE_IN_COPY`` /
  ``INCOMPLETE_STRUCTURE`` 任一不过即不可用。手改文案同样过这一套校验。
- **候选不自动生效。** 明确字段与风格后异步受理（持久队列行 + 状态机），结果只回候选
  差异；未采纳、拒绝、失败与迟到候选都保留当前手稿。采纳只更新指定字段并产生新修订。
- **并发变化提示冲突并保留草稿。** 期望版本与当前版本不一致时零写入，冲突响应原样
  回显当前手稿。

表结构与迁移 ``0025_listing_revisions`` 保持一致；缺失时按需补建。
回放模式下没有模型：重生成 = 用当前已确认事实重新渲染该字段，并按「先事实陈述、
后性能声明」重排句子，不新增、不改写任何取值。
"""

from __future__ import annotations

import logging
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterator

from sqlalchemy import text

from . import evidence_review, listing_generation, listings
from .db import create_database_engine

LOGGER = logging.getLogger("listai.listing_revisions")

CAPABILITY = "listing_revisions"
REVISION_VERSION = "listing-revisions-v1"
MODE = "replay"
REPLAY_MODEL_ID: str | None = None
REPLAY_DISPLAY_NAME: str | None = None

# 机器永远不能替人确认，也不能替人批准。
HUMAN_ONLY = True
AUTO_CONFIRM = False
AUTO_APPROVE = False

# --- 可编辑字段 -------------------------------------------------------

FIELD_TITLE = "title"
FIELD_BODY = "body"
FIELD_BULLETS = "bullets"
EDITABLE_FIELDS: tuple[str, ...] = (FIELD_TITLE, FIELD_BODY, FIELD_BULLETS)

FIELD_LABELS: dict[str, str] = {
    FIELD_TITLE: "标题",
    FIELD_BODY: "正文",
    FIELD_BULLETS: "卖点",
}

# --- 修订来源 ---------------------------------------------------------

SOURCE_DRAFT_SEED = "draft_seed"
SOURCE_MANUAL_EDIT = "manual_edit"
SOURCE_ADOPT_CANDIDATE = "adopt_candidate"
VALID_SOURCES: tuple[str, ...] = (
    SOURCE_DRAFT_SEED,
    SOURCE_MANUAL_EDIT,
    SOURCE_ADOPT_CANDIDATE,
)

SOURCE_LABELS: dict[str, str] = {
    SOURCE_DRAFT_SEED: "取自待核验候选版本",
    SOURCE_MANUAL_EDIT: "人工逐字段编辑",
    SOURCE_ADOPT_CANDIDATE: "采纳重生成候选",
}

# --- 重生成候选状态（持久队列行 + 状态机） -----------------------------

CANDIDATE_QUEUED = "QUEUED"
CANDIDATE_READY = "CANDIDATE"
CANDIDATE_REJECTED = "REJECTED"
CANDIDATE_FAILED = "FAILED"
CANDIDATE_STALE = "STALE"
CANDIDATE_ADOPTED = "ADOPTED"
CANDIDATE_DISCARDED = "DISCARDED"

VALID_CANDIDATE_STATUSES: tuple[str, ...] = (
    CANDIDATE_QUEUED,
    CANDIDATE_READY,
    CANDIDATE_REJECTED,
    CANDIDATE_FAILED,
    CANDIDATE_STALE,
    CANDIDATE_ADOPTED,
    CANDIDATE_DISCARDED,
)

CANDIDATE_STATUS_LABELS: dict[str, str] = {
    CANDIDATE_QUEUED: "已受理，等待执行",
    CANDIDATE_READY: "候选已就绪，等待人工决定",
    CANDIDATE_REJECTED: "越界或残缺，已拒绝",
    CANDIDATE_FAILED: "执行失败，未产生候选",
    CANDIDATE_STALE: "迟到候选：基准版本已变化",
    CANDIDATE_ADOPTED: "已采纳并产生新修订",
    CANDIDATE_DISCARDED: "未采纳，当前手稿保留",
}

# 只有就绪的候选可以被采纳。
ADOPTABLE_STATUSES: tuple[str, ...] = (CANDIDATE_READY,)

# --- 事件种类（只追加，历史完整） -------------------------------------

EVENT_REVISION_CREATED = "revision_created"
EVENT_MANUAL_EDIT_APPLIED = "manual_edit_applied"
EVENT_REGENERATION_REQUESTED = "regeneration_requested"
EVENT_REGENERATION_RESOLVED = "regeneration_resolved"
EVENT_REGENERATION_REJECTED = "regeneration_rejected"
EVENT_REGENERATION_FAILED = "regeneration_failed"
EVENT_REGENERATION_STALE = "regeneration_stale"
EVENT_CANDIDATE_ADOPTED = "candidate_adopted"
EVENT_CANDIDATE_DISCARDED = "candidate_discarded"
EVENT_CANDIDATE_CONFLICT = "candidate_conflict"

VALID_EVENT_KINDS: tuple[str, ...] = (
    EVENT_REVISION_CREATED,
    EVENT_MANUAL_EDIT_APPLIED,
    EVENT_REGENERATION_REQUESTED,
    EVENT_REGENERATION_RESOLVED,
    EVENT_REGENERATION_REJECTED,
    EVENT_REGENERATION_FAILED,
    EVENT_REGENERATION_STALE,
    EVENT_CANDIDATE_ADOPTED,
    EVENT_CANDIDATE_DISCARDED,
    EVENT_CANDIDATE_CONFLICT,
)

# --- 错误码 -----------------------------------------------------------

LISTING_NOT_FOUND_CODE = "LISTING_NOT_FOUND"
DRAFT_NOT_FOUND_CODE = "DRAFT_NOT_FOUND"
DRAFT_REQUIRED_CODE = "DRAFT_REQUIRED"
DRAFT_NOT_USABLE_CODE = "DRAFT_NOT_USABLE"
REVISION_NOT_FOUND_CODE = "REVISION_NOT_FOUND"
REVISION_ALREADY_EXISTS_CODE = "REVISION_ALREADY_EXISTS"
EXPECTED_VERSION_REQUIRED_CODE = "EXPECTED_VERSION_REQUIRED"
VERSION_CONFLICT_CODE = "REVISION_VERSION_CONFLICT"
FIELD_REQUIRED_CODE = "FIELD_REQUIRED"
STYLE_REQUIRED_CODE = "STYLE_REQUIRED"
UNSUPPORTED_FIELD_CODE = "UNSUPPORTED_FIELD"
UNSUPPORTED_STYLE_CODE = "UNSUPPORTED_STYLE"
EDIT_INVALID_CODE = "EDIT_INVALID"
NON_ENGLISH_TEXT_CODE = "NON_ENGLISH_TEXT"
COPY_NOT_VERIFIED_CODE = "COPY_NOT_VERIFIED"
CANDIDATE_NOT_FOUND_CODE = "CANDIDATE_NOT_FOUND"
CANDIDATE_STATE_CHANGED_CODE = "CANDIDATE_STATE_CHANGED"
CANDIDATE_BASE_CONFLICT_CODE = "CANDIDATE_BASE_CONFLICT"
DECISION_INVALID_CODE = "DECISION_INVALID"
FACTS_CHANGED_CODE = "FACTS_CHANGED"
REVISION_NUMBER_TAKEN_CODE = "REVISION_NUMBER_TAKEN"

DECISION_ADOPT = "adopt"
DECISION_REJECT = "reject"
VALID_DECISIONS: tuple[str, ...] = (DECISION_ADOPT, DECISION_REJECT)

MAX_REASON_LENGTH = 500
MAX_NOTE_LENGTH = 200

DEFAULT_HISTORY_LIMIT = 200
MAX_HISTORY_LIMIT = 500

# 与迁移 0025_listing_revisions 保持一致；使用 IF NOT EXISTS，
# 迁移未执行时按需补建，应用先于迁移建表后迁移仍可重复执行。
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS listing_revision_versions (
        revision_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        listing_id TEXT NOT NULL,
        version INTEGER NOT NULL,
        parent_revision_id TEXT,
        parent_version INTEGER,
        source_kind TEXT NOT NULL
            CHECK (source_kind IN ('draft_seed', 'manual_edit', 'adopt_candidate')),
        source_id TEXT NOT NULL,
        fact_revision INTEGER NOT NULL,
        listing_revision INTEGER NOT NULL,
        input_version TEXT,
        fields TEXT NOT NULL DEFAULT '[]',
        field_sources TEXT NOT NULL DEFAULT '{}',
        changed_fields TEXT NOT NULL DEFAULT '[]',
        listing_snapshot TEXT NOT NULL DEFAULT '{}',
        content_digest TEXT NOT NULL,
        approved BOOLEAN NOT NULL DEFAULT FALSE,
        listing_approved BOOLEAN NOT NULL DEFAULT FALSE,
        approved_for_export BOOLEAN NOT NULL DEFAULT FALSE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, listing_id, version)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_listing_revision_versions_product "
    "ON listing_revision_versions (scope_id, product_id, listing_id, version)",
    """
    CREATE TABLE IF NOT EXISTS listing_revision_candidates (
        candidate_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        listing_id TEXT NOT NULL,
        field TEXT NOT NULL
            CHECK (field IN ('title', 'body', 'bullets')),
        style TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'QUEUED'
            CHECK (status IN ('QUEUED', 'CANDIDATE', 'REJECTED', 'FAILED', 'STALE',
                              'ADOPTED', 'DISCARDED')),
        base_revision_id TEXT NOT NULL,
        base_version INTEGER NOT NULL,
        fact_revision INTEGER,
        listing_revision INTEGER,
        input_version TEXT,
        input_digest TEXT,
        candidate_fields TEXT,
        diff TEXT,
        violations TEXT NOT NULL DEFAULT '[]',
        rejected_reason TEXT,
        failure_code TEXT,
        failure_message TEXT,
        adopted_revision_id TEXT,
        requested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        resolved_at TIMESTAMPTZ,
        decided_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_listing_revision_candidates_product "
    "ON listing_revision_candidates (scope_id, product_id, listing_id, status)",
    """
    CREATE TABLE IF NOT EXISTS listing_revision_events (
        event_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        listing_id TEXT,
        revision_id TEXT,
        candidate_id TEXT,
        kind TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '{}',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_listing_revision_events_product "
    "ON listing_revision_events (scope_id, product_id, created_at, event_id)",
)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False


class RevisionStoreError(RuntimeError):
    """修订存储不可用；调用方应返回通用错误，不泄漏细节。"""


class RevisionNumberTakenError(RuntimeError):
    """同一刊登的同一版本号已被占用：本次不写入任何记录。"""

    def __init__(self, listing_id: str, version: int) -> None:
        super().__init__("listing revision number already used")
        self.listing_id = listing_id
        self.version = int(version)


class CandidateStateChangedError(RuntimeError):
    """候选状态已被别处改写：本次协调必须放弃，不能覆盖。"""

    def __init__(self, candidate_id: str, expected_status: str) -> None:
        super().__init__("listing revision candidate state changed")
        self.candidate_id = candidate_id
        self.expected_status = expected_status


# --- 小工具 -----------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _digest(data: bytes) -> str:
    return listing_generation._digest(data)


def _canonical_json(value: Any) -> str:
    return listing_generation._canonical_json(value)


def _iso(value: Any) -> str | None:
    return listing_generation._iso(value)


def _text(value: Any, limit: int) -> str:
    return listing_generation._text(value, limit)


def _sku_ids(values: Any) -> list[str]:
    return listing_generation._sku_ids(values)


def _loads_dict(value: Any) -> dict[str, Any]:
    return listing_generation._loads_dict(value)


def _loads_list(value: Any) -> list[Any]:
    return listing_generation._loads_list(value)


_REVISION_TIMESTAMP_FIELDS = ("created_at",)
_CANDIDATE_TIMESTAMP_FIELDS = (
    "requested_at",
    "resolved_at",
    "decided_at",
    "created_at",
    "updated_at",
)
_EVENT_TIMESTAMP_FIELDS = ("created_at",)


def _normalize_stored(record: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    """内存替身读回时与 PostgreSQL 行映射保持一致：时间列一律输出 ISO 字符串。"""
    for name in fields:
        if name in record:
            record[name] = _iso(record[name])
    return record


# --- 存储表面 ---------------------------------------------------------

_REVISION_COLUMNS = (
    "revision_id, scope_id, product_id, listing_id, version, parent_revision_id, "
    "parent_version, source_kind, source_id, fact_revision, listing_revision, "
    "input_version, fields, field_sources, changed_fields, listing_snapshot, "
    "content_digest, approved, listing_approved, approved_for_export, created_at"
)
_CANDIDATE_COLUMNS = (
    "candidate_id, scope_id, product_id, listing_id, field, style, status, "
    "base_revision_id, base_version, fact_revision, listing_revision, input_version, "
    "input_digest, candidate_fields, diff, violations, rejected_reason, failure_code, "
    "failure_message, adopted_revision_id, requested_at, resolved_at, decided_at, "
    "created_at, updated_at"
)
_EVENT_COLUMNS = (
    "event_id, scope_id, product_id, listing_id, revision_id, candidate_id, kind, "
    "detail, created_at"
)


def _revision_row(row: Any) -> dict[str, Any]:
    keys = _REVISION_COLUMNS.split(", ")
    record = dict(zip(keys, row))
    record["version"] = int(record["version"])
    record["parent_version"] = (
        None if record["parent_version"] is None else int(record["parent_version"])
    )
    record["fact_revision"] = int(record["fact_revision"])
    record["listing_revision"] = int(record["listing_revision"])
    record["fields"] = _loads_list(record["fields"])
    record["field_sources"] = _loads_dict(record["field_sources"])
    record["changed_fields"] = _loads_list(record["changed_fields"])
    record["listing_snapshot"] = _loads_dict(record["listing_snapshot"])
    record["approved"] = bool(record["approved"])
    record["listing_approved"] = bool(record["listing_approved"])
    record["approved_for_export"] = bool(record["approved_for_export"])
    record["created_at"] = _iso(record["created_at"])
    return record


def _candidate_row(row: Any) -> dict[str, Any]:
    keys = _CANDIDATE_COLUMNS.split(", ")
    record = dict(zip(keys, row))
    record["base_version"] = int(record["base_version"])
    record["fact_revision"] = (
        None if record["fact_revision"] is None else int(record["fact_revision"])
    )
    record["listing_revision"] = (
        None if record["listing_revision"] is None else int(record["listing_revision"])
    )
    record["candidate_fields"] = (
        None if record["candidate_fields"] is None else _loads_dict(record["candidate_fields"])
    )
    record["diff"] = None if record["diff"] is None else _loads_dict(record["diff"])
    record["violations"] = _loads_list(record["violations"])
    for name in _CANDIDATE_TIMESTAMP_FIELDS:
        record[name] = _iso(record[name])
    return record


def _event_row(row: Any) -> dict[str, Any]:
    keys = _EVENT_COLUMNS.split(", ")
    record = dict(zip(keys, row))
    record["detail"] = _loads_dict(record["detail"])
    record["created_at"] = _iso(record["created_at"])
    return record


class RevisionStore:
    """修订存储的读写表面。

    PostgreSQL 实现与内存替身实现同一组方法；服务层只依赖这一组方法。
    ``commit`` 是唯一的写入口：修订、候选与历史事件在**同一个事务**里提交。
    **历史修订只有插入路径**：本表面不提供任何更新或删除修订的方法。
    """

    def find_revision(self, scope_id: str, revision_id: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def find_version(
        self, scope_id: str, listing_id: str, version: int
    ) -> dict[str, Any] | None:
        raise NotImplementedError

    def list_revisions(
        self, scope_id: str, product_id: str | None = None, listing_id: str | None = None
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def find_candidate(self, scope_id: str, candidate_id: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def list_candidates(
        self, scope_id: str, product_id: str | None = None, listing_id: str | None = None
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def list_events(
        self, scope_id: str, product_id: str | None = None, listing_id: str | None = None
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError


_REVISION_INSERT = (
    "INSERT INTO listing_revision_versions (revision_id, scope_id, product_id, "
    "listing_id, version, parent_revision_id, parent_version, source_kind, source_id, "
    "fact_revision, listing_revision, input_version, fields, field_sources, "
    "changed_fields, listing_snapshot, content_digest, approved, listing_approved, "
    "approved_for_export) "
    "VALUES (:revision_id, :scope_id, :product_id, :listing_id, :version, "
    ":parent_revision_id, :parent_version, :source_kind, :source_id, :fact_revision, "
    ":listing_revision, :input_version, :fields, :field_sources, :changed_fields, "
    ":listing_snapshot, :content_digest, :approved, :listing_approved, "
    ":approved_for_export)"
)
_CANDIDATE_INSERT = (
    "INSERT INTO listing_revision_candidates (candidate_id, scope_id, product_id, "
    "listing_id, field, style, status, base_revision_id, base_version, fact_revision, "
    "listing_revision, input_version, input_digest, candidate_fields, diff, violations, "
    "rejected_reason, failure_code, failure_message, adopted_revision_id, requested_at) "
    "VALUES (:candidate_id, :scope_id, :product_id, :listing_id, :field, :style, "
    ":status, :base_revision_id, :base_version, :fact_revision, :listing_revision, "
    ":input_version, :input_digest, :candidate_fields, :diff, :violations, "
    ":rejected_reason, :failure_code, :failure_message, :adopted_revision_id, "
    ":requested_at)"
)
_EVENT_INSERT = (
    "INSERT INTO listing_revision_events (event_id, scope_id, product_id, listing_id, "
    "revision_id, candidate_id, kind, detail) "
    "VALUES (:event_id, :scope_id, :product_id, :listing_id, :revision_id, "
    ":candidate_id, :kind, :detail)"
)

# 候选行是状态机，可以推进；历史修订没有任何更新字段。
_CANDIDATE_UPDATE_FIELDS = (
    "status",
    "fact_revision",
    "listing_revision",
    "input_version",
    "input_digest",
    "candidate_fields",
    "diff",
    "violations",
    "rejected_reason",
    "failure_code",
    "failure_message",
    "adopted_revision_id",
    "resolved_at",
    "decided_at",
)
_CANDIDATE_JSON_FIELDS = ("candidate_fields", "diff", "violations")


class PostgresRevisionStore(RevisionStore):
    """PostgreSQL 修订存储；表结构与迁移 0025 一致。

    ``commit`` 把整束写入放进**一个** ``engine.begin()`` 事务：任何一步失败整束回滚。
    修订表只有 ``INSERT``；候选状态推进带 ``status = :expected`` 条件，影响行数为 0
    即判定为别处已改写，本次协调放弃。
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
                raise RevisionStoreError("listing revision storage unavailable") from exc
            try:
                with engine.begin() as connection:
                    for statement in SCHEMA_STATEMENTS:
                        connection.execute(text(statement))
            except RevisionStoreError:
                raise
            except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
                raise RevisionStoreError("listing revision storage unavailable") from exc
            finally:
                engine.dispose()
            _SCHEMA_READY = True

    @contextmanager
    def _connection(self, *, write: bool) -> Iterator[Any]:
        self._prepare_schema()
        try:
            engine = create_database_engine()
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
            raise RevisionStoreError("listing revision storage unavailable") from exc
        try:
            if write:
                with engine.begin() as connection:
                    yield connection
            else:
                with engine.connect() as connection:
                    yield connection
        except (
            RevisionStoreError,
            RevisionNumberTakenError,
            CandidateStateChangedError,
        ):
            raise
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
            raise RevisionStoreError("listing revision storage unavailable") from exc
        finally:
            engine.dispose()

    def find_revision(self, scope_id: str, revision_id: str) -> dict[str, Any] | None:
        with self._connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {_REVISION_COLUMNS} FROM listing_revision_versions "
                    "WHERE scope_id = :scope_id AND revision_id = :revision_id"
                ),
                {"scope_id": scope_id, "revision_id": revision_id},
            ).first()
        return None if row is None else _revision_row(row)

    def find_version(
        self, scope_id: str, listing_id: str, version: int
    ) -> dict[str, Any] | None:
        with self._connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {_REVISION_COLUMNS} FROM listing_revision_versions "
                    "WHERE scope_id = :scope_id AND listing_id = :listing_id "
                    "AND version = :version"
                ),
                {"scope_id": scope_id, "listing_id": listing_id, "version": int(version)},
            ).first()
        return None if row is None else _revision_row(row)

    def _list(
        self,
        table: str,
        columns: str,
        scope_id: str,
        product_id: str | None,
        listing_id: str | None,
        order: str,
    ) -> list[Any]:
        clause = "WHERE scope_id = :scope_id"
        params: dict[str, Any] = {"scope_id": scope_id}
        if product_id is not None:
            clause += " AND product_id = :product_id"
            params["product_id"] = product_id
        if listing_id is not None:
            clause += " AND listing_id = :listing_id"
            params["listing_id"] = listing_id
        with self._connection(write=False) as connection:
            return connection.execute(
                text(f"SELECT {columns} FROM {table} {clause} ORDER BY {order}"),
                params,
            ).all()

    def list_revisions(
        self, scope_id: str, product_id: str | None = None, listing_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._list(
            "listing_revision_versions",
            _REVISION_COLUMNS,
            scope_id,
            product_id,
            listing_id,
            "listing_id, version, revision_id",
        )
        return [_revision_row(row) for row in rows]

    def find_candidate(self, scope_id: str, candidate_id: str) -> dict[str, Any] | None:
        with self._connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {_CANDIDATE_COLUMNS} FROM listing_revision_candidates "
                    "WHERE scope_id = :scope_id AND candidate_id = :candidate_id"
                ),
                {"scope_id": scope_id, "candidate_id": candidate_id},
            ).first()
        return None if row is None else _candidate_row(row)

    def list_candidates(
        self, scope_id: str, product_id: str | None = None, listing_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._list(
            "listing_revision_candidates",
            _CANDIDATE_COLUMNS,
            scope_id,
            product_id,
            listing_id,
            "listing_id, requested_at, candidate_id",
        )
        return [_candidate_row(row) for row in rows]

    def list_events(
        self, scope_id: str, product_id: str | None = None, listing_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._list(
            "listing_revision_events",
            _EVENT_COLUMNS,
            scope_id,
            product_id,
            listing_id,
            "created_at, event_id",
        )
        return [_event_row(row) for row in rows]

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        with self._connection(write=True) as connection:
            for row in bundle.get("revisions") or []:
                params = dict(row)
                params["fields"] = _canonical_json(row.get("fields") or [])
                params["field_sources"] = _canonical_json(row.get("field_sources") or {})
                params["changed_fields"] = _canonical_json(row.get("changed_fields") or [])
                params["listing_snapshot"] = _canonical_json(
                    row.get("listing_snapshot") or {}
                )
                try:
                    connection.execute(text(_REVISION_INSERT), params)
                except Exception as exc:  # noqa: BLE001 - 版本号唯一锚点冲突
                    message = str(exc).lower()
                    if "duplicate key" in message or "unique" in message:
                        raise RevisionNumberTakenError(
                            row["listing_id"], int(row["version"])
                        ) from exc
                    raise

            for row in bundle.get("candidates") or []:
                params = dict(row)
                params["candidate_fields"] = (
                    None
                    if row.get("candidate_fields") is None
                    else _canonical_json(row.get("candidate_fields") or {})
                )
                params["diff"] = (
                    None
                    if row.get("diff") is None
                    else _canonical_json(row.get("diff") or {})
                )
                params["violations"] = _canonical_json(row.get("violations") or [])
                connection.execute(text(_CANDIDATE_INSERT), params)

            for update in bundle.get("candidate_updates") or []:
                fields = dict(update.get("fields") or {})
                names = [name for name in _CANDIDATE_UPDATE_FIELDS if name in fields]
                if not names:
                    continue
                params: dict[str, Any] = {}
                for name in names:
                    value = fields[name]
                    if name in _CANDIDATE_JSON_FIELDS and value is not None:
                        value = _canonical_json(value)
                    params[name] = value
                assignments = ", ".join(f"{name} = :{name}" for name in names)
                params.update(
                    {
                        "candidate_id": update["candidate_id"],
                        "scope_id": update["scope_id"],
                        "expected": update["expected_status"],
                        "now": _now(),
                    }
                )
                result = connection.execute(
                    text(
                        f"UPDATE listing_revision_candidates SET {assignments}, "
                        "updated_at = :now WHERE candidate_id = :candidate_id "
                        "AND scope_id = :scope_id AND status = :expected"
                    ),
                    params,
                )
                if not (result.rowcount and result.rowcount > 0):
                    raise CandidateStateChangedError(
                        update["candidate_id"], update["expected_status"]
                    )

            for row in bundle.get("events") or []:
                params = dict(row)
                params["detail"] = _canonical_json(row.get("detail") or {})
                connection.execute(text(_EVENT_INSERT), params)
        return {"committed": True}


class InMemoryRevisionStore(RevisionStore):
    """内存替身：语义与 PostgreSQL 实现逐条对应，供契约测试注入。

    ``commit`` 先整体校验（版本号唯一与期望状态）再整体落库：任何一步不满足都不产生
    半套写入。``writes`` 记录每一次写调用，供「拒绝路径零副作用」的断言使用。
    生产路径只使用 ``PostgresRevisionStore``；本实现不替代落库。
    """

    def __init__(self) -> None:
        self.revisions: dict[str, dict[str, Any]] = {}
        self.candidates: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.writes: list[str] = []

    def find_revision(self, scope_id: str, revision_id: str) -> dict[str, Any] | None:
        found = self.revisions.get(revision_id)
        if found is None or found["scope_id"] != scope_id:
            return None
        return _normalize_stored(dict(found), _REVISION_TIMESTAMP_FIELDS)

    def find_version(
        self, scope_id: str, listing_id: str, version: int
    ) -> dict[str, Any] | None:
        for row in self.revisions.values():
            if (
                row["scope_id"] == scope_id
                and row["listing_id"] == listing_id
                and int(row["version"]) == int(version)
            ):
                return _normalize_stored(dict(row), _REVISION_TIMESTAMP_FIELDS)
        return None

    @staticmethod
    def _scoped(
        rows: list[dict[str, Any]],
        scope_id: str,
        product_id: str | None,
        listing_id: str | None,
        fields: tuple[str, ...],
    ) -> list[dict[str, Any]]:
        return [
            _normalize_stored(dict(row), fields)
            for row in rows
            if row["scope_id"] == scope_id
            and (product_id is None or row["product_id"] == product_id)
            and (listing_id is None or row.get("listing_id") == listing_id)
        ]

    def list_revisions(
        self, scope_id: str, product_id: str | None = None, listing_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._scoped(
            list(self.revisions.values()),
            scope_id,
            product_id,
            listing_id,
            _REVISION_TIMESTAMP_FIELDS,
        )
        rows.sort(key=lambda row: (row["listing_id"], int(row["version"]), row["revision_id"]))
        return rows

    def find_candidate(self, scope_id: str, candidate_id: str) -> dict[str, Any] | None:
        found = self.candidates.get(candidate_id)
        if found is None or found["scope_id"] != scope_id:
            return None
        return _normalize_stored(dict(found), _CANDIDATE_TIMESTAMP_FIELDS)

    def list_candidates(
        self, scope_id: str, product_id: str | None = None, listing_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._scoped(
            list(self.candidates.values()),
            scope_id,
            product_id,
            listing_id,
            _CANDIDATE_TIMESTAMP_FIELDS,
        )
        rows.sort(
            key=lambda row: (row["listing_id"], row["requested_at"] or "", row["candidate_id"])
        )
        return rows

    def list_events(
        self, scope_id: str, product_id: str | None = None, listing_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._scoped(
            list(self.events),
            scope_id,
            product_id,
            listing_id,
            _EVENT_TIMESTAMP_FIELDS,
        )
        rows.sort(key=lambda row: (row["created_at"] or "", row["event_id"]))
        return rows

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        self.writes.append("commit")
        revisions = list(bundle.get("revisions") or [])
        candidates = list(bundle.get("candidates") or [])
        candidate_updates = list(bundle.get("candidate_updates") or [])
        events = list(bundle.get("events") or [])

        # 1. 整体校验：任何一条不满足就整束不写，内存替身同样不留半套。
        for row in revisions:
            if self.find_version(
                row["scope_id"], row["listing_id"], int(row["version"])
            ) is not None:
                raise RevisionNumberTakenError(row["listing_id"], int(row["version"]))

        for update in candidate_updates:
            current = self.candidates.get(update["candidate_id"])
            if current is None or current["status"] != update["expected_status"]:
                raise CandidateStateChangedError(
                    update["candidate_id"], update["expected_status"]
                )

        # 2. 全部校验通过后才开始落库；修订只插入，没有任何更新路径。
        for row in revisions:
            self.revisions[row["revision_id"]] = {
                "revision_id": row["revision_id"],
                "scope_id": row["scope_id"],
                "product_id": row["product_id"],
                "listing_id": row["listing_id"],
                "version": int(row["version"]),
                "parent_revision_id": row.get("parent_revision_id"),
                "parent_version": row.get("parent_version"),
                "source_kind": row["source_kind"],
                "source_id": row["source_id"],
                "fact_revision": int(row["fact_revision"]),
                "listing_revision": int(row["listing_revision"]),
                "input_version": row.get("input_version"),
                "fields": list(row.get("fields") or []),
                "field_sources": dict(row.get("field_sources") or {}),
                "changed_fields": list(row.get("changed_fields") or []),
                "listing_snapshot": dict(row.get("listing_snapshot") or {}),
                "content_digest": row["content_digest"],
                # 批准永远为假：编辑不等于批准，审批属于 #30。
                "approved": False,
                "listing_approved": False,
                "approved_for_export": False,
                "created_at": _iso(_now()),
            }

        for row in candidates:
            self.candidates[row["candidate_id"]] = {
                "candidate_id": row["candidate_id"],
                "scope_id": row["scope_id"],
                "product_id": row["product_id"],
                "listing_id": row["listing_id"],
                "field": row["field"],
                "style": row["style"],
                "status": row["status"],
                "base_revision_id": row["base_revision_id"],
                "base_version": int(row["base_version"]),
                "fact_revision": row.get("fact_revision"),
                "listing_revision": row.get("listing_revision"),
                "input_version": row.get("input_version"),
                "input_digest": row.get("input_digest"),
                "candidate_fields": row.get("candidate_fields"),
                "diff": row.get("diff"),
                "violations": list(row.get("violations") or []),
                "rejected_reason": row.get("rejected_reason"),
                "failure_code": row.get("failure_code"),
                "failure_message": row.get("failure_message"),
                "adopted_revision_id": row.get("adopted_revision_id"),
                "requested_at": _iso(row.get("requested_at") or _now()),
                "resolved_at": _iso(row.get("resolved_at")),
                "decided_at": _iso(row.get("decided_at")),
                "created_at": _iso(_now()),
                "updated_at": _iso(_now()),
            }

        for update in candidate_updates:
            current = self.candidates[update["candidate_id"]]
            for name, value in dict(update.get("fields") or {}).items():
                if name not in _CANDIDATE_UPDATE_FIELDS:
                    continue
                current[name] = _iso(value) if name in ("resolved_at", "decided_at") else value
            current["updated_at"] = _iso(_now())

        for row in events:
            self.events.append(
                {
                    "event_id": row["event_id"],
                    "scope_id": row["scope_id"],
                    "product_id": row["product_id"],
                    "listing_id": row.get("listing_id"),
                    "revision_id": row.get("revision_id"),
                    "candidate_id": row.get("candidate_id"),
                    "kind": row["kind"],
                    "detail": dict(row.get("detail") or {}),
                    "created_at": _iso(_now()),
                }
            )
        return {"committed": True}


_STORE: RevisionStore | None = None


def bind_store(store: RevisionStore | None) -> None:
    """测试注入内存替身；传 ``None`` 恢复按需解析。"""
    global _STORE
    _STORE = store


def _resolve_store(store: RevisionStore | None = None) -> RevisionStore:
    if store is not None:
        return store
    if _STORE is not None:
        return _STORE
    return PostgresRevisionStore()


def _resolve_generation_store(generation_store: Any | None) -> Any:
    return (
        generation_store
        if generation_store is not None
        else listing_generation._resolve_store()
    )


def _resolve_review_store(review_store: Any | None) -> Any:
    return review_store if review_store is not None else evidence_review._resolve_store()


def _resolve_listing_source(listing_source: Any | None) -> Any:
    return listing_source if listing_source is not None else listings


# --- 结果与视图 -------------------------------------------------------


@dataclass
class RevisionOutcome:
    """一次协调的完整结果：HTTP 状态码、响应体与是否成功。"""

    status_code: int
    body: dict[str, Any]
    succeeded: bool


def _guarantees() -> dict[str, Any]:
    """结构性保证：编辑不等于批准，历史只读，采纳只更新指定字段。"""
    return {
        "auto_confirm": AUTO_CONFIRM,
        "auto_approve": AUTO_APPROVE,
        "human_only": HUMAN_ONLY,
        "machine_may_confirm": False,
        "machine_may_approve": False,
        "approved": False,
        "listing_approved": False,
        "approved_for_export": False,
        "edit_is_approval": False,
        "history_read_only": True,
        "revision_update_path": "none",
        "may_change_sku": False,
        "may_change_price": False,
        "may_change_chinese_source": False,
        "may_change_facts": False,
        "adopt_updates_only_selected_field": True,
        "regeneration_uses_generation_verifier": True,
        "candidate_auto_adopted": False,
        "rejected_candidate_keeps_manuscript": True,
        "failed_candidate_keeps_manuscript": True,
        "late_candidate_keeps_manuscript": True,
        "conflict_keeps_draft": True,
        "candidate_shows_diff_only": True,
    }


def _content(fields: list[dict[str, Any]]) -> dict[str, Any]:
    return listing_generation._content_from_fields(fields)


def _revision_view(row: dict[str, Any]) -> dict[str, Any]:
    fields = list(row.get("fields") or [])
    return {
        "revision_id": row["revision_id"],
        "scope_id": row["scope_id"],
        "product_id": row["product_id"],
        "listing_id": row["listing_id"],
        "version": int(row["version"]),
        "parent_revision_id": row.get("parent_revision_id"),
        "parent_version": row.get("parent_version"),
        "source_kind": row["source_kind"],
        "source_label": SOURCE_LABELS.get(row["source_kind"], row["source_kind"]),
        "source_id": row["source_id"],
        "fact_revision": int(row["fact_revision"]),
        "listing_revision": int(row["listing_revision"]),
        "input_version": row.get("input_version"),
        "fields": fields,
        "content": _content(fields),
        "field_sources": dict(row.get("field_sources") or {}),
        "changed_fields": list(row.get("changed_fields") or []),
        "listing_snapshot": dict(row.get("listing_snapshot") or {}),
        "content_digest": row["content_digest"],
        "approved": bool(row["approved"]),
        "listing_approved": bool(row["listing_approved"]),
        "approved_for_export": bool(row["approved_for_export"]),
        "read_only": True,
        "created_at": row.get("created_at"),
    }


def _candidate_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "candidate_id": row["candidate_id"],
        "scope_id": row["scope_id"],
        "product_id": row["product_id"],
        "listing_id": row["listing_id"],
        "field": row["field"],
        "field_label": FIELD_LABELS.get(row["field"], row["field"]),
        "style": row["style"],
        "status": row["status"],
        "status_label": CANDIDATE_STATUS_LABELS.get(row["status"], row["status"]),
        "base_revision_id": row["base_revision_id"],
        "base_version": int(row["base_version"]),
        "fact_revision": row.get("fact_revision"),
        "listing_revision": row.get("listing_revision"),
        "input_version": row.get("input_version"),
        "input_digest": row.get("input_digest"),
        "candidate_fields": row.get("candidate_fields"),
        "diff": row.get("diff"),
        "violations": list(row.get("violations") or []),
        "rejected_reason": row.get("rejected_reason"),
        "failure_code": row.get("failure_code"),
        "failure_message": row.get("failure_message"),
        "adopted_revision_id": row.get("adopted_revision_id"),
        "requested_at": row.get("requested_at"),
        "resolved_at": row.get("resolved_at"),
        "decided_at": row.get("decided_at"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _event_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "event_id": row["event_id"],
        "scope_id": row["scope_id"],
        "product_id": row["product_id"],
        "listing_id": row.get("listing_id"),
        "revision_id": row.get("revision_id"),
        "candidate_id": row.get("candidate_id"),
        "kind": row["kind"],
        "detail": dict(row.get("detail") or {}),
        "created_at": row.get("created_at"),
    }


def _error(code: str, message: str, status_code: int, **extra: Any) -> RevisionOutcome:
    body: dict[str, Any] = {"code": code, "message": message}
    body.update(extra)
    body["guarantees"] = _guarantees()
    return RevisionOutcome(status_code, body, False)


def _event(
    *,
    scope_id: str,
    product_id: str,
    kind: str,
    listing_id: str | None = None,
    revision_id: str | None = None,
    candidate_id: str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "event_id": f"lre-{uuid.uuid4().hex[:16]}",
        "scope_id": scope_id,
        "product_id": product_id,
        "listing_id": listing_id,
        "revision_id": revision_id,
        "candidate_id": candidate_id,
        "kind": kind,
        "detail": dict(detail or {}),
    }


def _history(
    active_store: RevisionStore,
    scope_id: str,
    product_id: str,
    listing_id: str | None = None,
    limit: int = DEFAULT_HISTORY_LIMIT,
) -> list[dict[str, Any]]:
    rows = active_store.list_events(scope_id, product_id, listing_id)
    return [_event_view(row) for row in rows[-int(limit) :]]


# --- 字段结构 ---------------------------------------------------------


def _block(fields: list[dict[str, Any]], name: str) -> dict[str, Any]:
    for item in fields:
        if isinstance(item, dict) and item.get("field") == name:
            return item
    return {"field": name, "statements": []}


def _statements(block: dict[str, Any]) -> list[dict[str, Any]]:
    return [item for item in (block.get("statements") or []) if isinstance(item, dict)]


def _replace_field(
    fields: list[dict[str, Any]], name: str, statements: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """只替换指定字段的句子；其余字段逐字保留。"""
    return [
        {"field": name, "statements": list(statements)}
        if item.get("field") == name
        else {
            "field": item.get("field"),
            "statements": [dict(statement) for statement in _statements(item)],
        }
        for item in fields
        if isinstance(item, dict)
    ]


def _fields_from_draft(draft: dict[str, Any], citations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """从 #28 的草稿与逐条引用还原分字段结构；引用即句子的出处。"""
    grouped: dict[str, dict[int, dict[str, Any]]] = {}
    for row in citations:
        name = str(row["field"])
        position = int(row["position"])
        bucket = grouped.setdefault(name, {})
        entry = bucket.get(position)
        if entry is None:
            entry = {
                "text": str(row["statement"]),
                "fact_ids": [],
                "applies_to_kind": str(row["applies_to_kind"]),
                "applies_to_sku_ids": [],
            }
            bucket[position] = entry
        fact_id = str(row["fact_id"])
        if fact_id not in entry["fact_ids"]:
            entry["fact_ids"].append(fact_id)
        for sku_id in _sku_ids(row.get("applies_to_sku_ids")):
            if sku_id not in entry["applies_to_sku_ids"]:
                entry["applies_to_sku_ids"].append(sku_id)
    blocks: list[dict[str, Any]] = []
    for name in EDITABLE_FIELDS:
        bucket = grouped.get(name, {})
        statements = []
        for position in sorted(bucket):
            entry = bucket[position]
            statements.append(
                {
                    "text": entry["text"],
                    "fact_ids": list(entry["fact_ids"]),
                    "applies_to_kind": entry["applies_to_kind"],
                    "applies_to_sku_ids": _sku_ids(entry["applies_to_sku_ids"]),
                }
            )
        blocks.append({"field": name, "statements": statements})
    return blocks


def _normalize_statements(raw: Any) -> list[dict[str, Any]] | None:
    """人工编辑的句子必须自带出处与适用范围；结构不对即拒绝，不猜测。"""
    if not isinstance(raw, (list, tuple)) or not raw:
        return None
    normalized: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            return None
        text_value = str(item.get("text") or "").strip()
        if not text_value:
            return None
        fact_ids: list[str] = []
        for fact_id in item.get("fact_ids") or []:
            candidate = str(fact_id).strip()
            if candidate and candidate not in fact_ids:
                fact_ids.append(candidate)
        if not fact_ids:
            return None
        kind = str(item.get("applies_to_kind") or "").strip()
        if kind not in ("product", "sku"):
            return None
        sku_ids = _sku_ids(item.get("applies_to_sku_ids"))
        if kind == "product" and sku_ids:
            return None
        if kind == "sku" and not sku_ids:
            return None
        normalized.append(
            {
                "text": text_value,
                "fact_ids": fact_ids,
                "applies_to_kind": kind,
                "applies_to_sku_ids": sku_ids,
            }
        )
    return normalized


def _has_cjk(value: str) -> bool:
    return bool(listing_generation._CJK_RE.search(str(value or "")))


def _current_facts(
    review_store: Any, scope_id: str, product_id: str
) -> tuple[int, list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """当前已确认事实的生成输入形态；过滤规则直接复用 #28，不另写一份。"""
    profile = review_store.get_profile(scope_id, product_id)
    fact_revision = int((profile or {}).get("revision") or 0)
    facts = review_store.list_facts(scope_id, product_id)
    effective = listing_generation._effective_facts(facts)
    allowed = [
        listing_generation._fact_payload(row)
        for row in sorted(effective.values(), key=lambda item: str(item["fact_id"]))
        if listing_generation._fact_exclusion(row) is None
    ]
    by_id = {str(row["fact_id"]): row for row in allowed}
    return fact_revision, allowed, by_id


def _verify(
    fields: list[dict[str, Any]],
    facts_by_id: dict[str, dict[str, Any]],
    allowed: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """整束重跑 #28 的越界与结构校验；本模块不另写一份。"""
    return listing_generation._verify_fields(fields, facts_by_id, allowed)


def _reason_of(violations: list[dict[str, Any]]) -> str:
    return "；".join(sorted({str(item.get("code")) for item in violations}))[
        :MAX_REASON_LENGTH
    ]


def _rewrite_block(
    name: str, block: dict[str, Any], facts_by_id: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    """本地确定性回放重写：去重并把性能声明排到该字段末尾，不新增、不改写取值。"""
    seen: set[str] = set()
    kept: list[tuple[int, dict[str, Any]]] = []
    for index, statement in enumerate(_statements(block)):
        key = _canonical_json(
            [
                statement.get("text"),
                sorted(str(item) for item in (statement.get("fact_ids") or [])),
                statement.get("applies_to_kind"),
                sorted(str(item) for item in (statement.get("applies_to_sku_ids") or [])),
            ]
        )
        if key in seen:
            continue
        seen.add(key)
        kept.append((index, statement))

    def is_claim(statement: dict[str, Any]) -> int:
        for fact_id in statement.get("fact_ids") or []:
            row = facts_by_id.get(str(fact_id))
            if row is not None and str(row["attribute"]) in listing_generation.ALLOWED_CLAIM_ATTRIBUTES:
                return 1
        return 0

    kept.sort(key=lambda pair: (is_claim(pair[1]), pair[0]))
    return {
        "field": name,
        "statements": [
            {
                "text": str(statement.get("text") or ""),
                "fact_ids": [str(item) for item in (statement.get("fact_ids") or [])],
                "applies_to_kind": str(statement.get("applies_to_kind") or "product"),
                "applies_to_sku_ids": _sku_ids(statement.get("applies_to_sku_ids")),
            }
            for _index, statement in kept
        ],
    }


def _field_diff(
    name: str, current_block: dict[str, Any], candidate_block: dict[str, Any]
) -> dict[str, Any]:
    """只回候选差异：当前字段与候选字段的逐句对照，不回整篇内容。"""
    current_statements = _statements(current_block)
    candidate_statements = _statements(candidate_block)
    current_texts = [str(item.get("text") or "") for item in current_statements]
    candidate_texts = [str(item.get("text") or "") for item in candidate_statements]
    return {
        "field": name,
        "field_label": FIELD_LABELS.get(name, name),
        "changed": current_texts != candidate_texts,
        "current_text": _text(_content([current_block]).get(name, ""), 5000),
        "candidate_text": _text(_content([candidate_block]).get(name, ""), 5000),
        "current_statements": current_statements,
        "candidate_statements": candidate_statements,
        "added": [item for item in candidate_texts if item not in current_texts],
        "removed": [item for item in current_texts if item not in candidate_texts],
        "full_content_included": False,
    }


# --- 刊登只读快照 -----------------------------------------------------


def _listing_snapshot(listing_source: Any, record: Any, scope_id: str) -> dict[str, Any]:
    """变体与金额的只读快照：只读不改，供比较版本时证明未选变体与金额保持原值。"""
    listing_id = str(getattr(record, "listing_id", ""))
    variants = [
        {
            "sku_id": str(variant.get("sku_id") or ""),
            "options": [
                {"name": str(option.get("name") or ""), "value": str(option.get("value") or "")}
                for option in (variant.get("options") or [])
                if isinstance(option, dict)
            ],
        }
        for variant in (getattr(record, "variants", ()) or ())
        if isinstance(variant, dict)
    ]
    amounts: list[dict[str, Any]] = []
    reader = getattr(listing_source, "get_variant_prices", None)
    if callable(reader):
        for row in reader(scope_id, listing_id) or ():
            payload = row.to_payload() if hasattr(row, "to_payload") else dict(row)
            amounts.append(
                {
                    "sku_id": str(payload.get("sku_id") or ""),
                    "price": payload.get("price"),
                    "currency": payload.get("currency"),
                }
            )
    listing_price = getattr(record, "price", None)
    return {
        "listing_id": listing_id,
        "listing_revision": int(getattr(record, "revision", 0) or 0),
        "variants": variants,
        "amounts": amounts,
        "listing_price": None if listing_price is None else str(listing_price),
        "read_only": True,
    }


def _snapshots_equal(left: dict[str, Any], right: dict[str, Any]) -> dict[str, bool]:
    return {
        "variants_unchanged": left.get("variants") == right.get("variants"),
        "amounts_unchanged": left.get("amounts") == right.get("amounts")
        and left.get("listing_price") == right.get("listing_price"),
    }


# --- 只读阶段：定位当前手稿 -------------------------------------------


def _listing_or_error(
    listing_source: Any, scope_id: str, product_id: str, listing_id: str | None
) -> tuple[Any | None, dict[str, Any] | None, RevisionOutcome | None]:
    """返回（刊登记录, 刊登视图, 错误）；记录用于只读快照，视图用于字段比对。"""
    record = listing_source.find_listing_by_product(scope_id, product_id)
    if record is None:
        return None, None, _error(LISTING_NOT_FOUND_CODE, "该商品还没有模拟美国站刊登", 404)
    view = listing_generation._listing_view(record)
    if listing_id is not None and str(listing_id) != view["listing_id"]:
        return None, None, _error(LISTING_NOT_FOUND_CODE, "指定的刊登不属于该商品", 404)
    return record, view, None


def _current_revision(
    active_store: RevisionStore, scope_id: str, product_id: str, listing_id: str
) -> dict[str, Any] | None:
    rows = [
        row
        for row in active_store.list_revisions(scope_id, product_id, listing_id)
        if row["listing_id"] == listing_id
    ]
    if not rows:
        return None
    return max(rows, key=lambda row: int(row["version"]))


def _unchanged_proof(
    parent: dict[str, Any] | None,
    child_fields: list[dict[str, Any]],
    changed: list[str],
    child_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """逐字段证明：未选字段与变体、金额保持原值。"""
    proof: dict[str, Any] = {"changed_fields": list(changed)}
    for name in EDITABLE_FIELDS:
        proof[name] = name in changed
    if parent is not None:
        parent_fields = list(parent.get("fields") or [])
        for name in EDITABLE_FIELDS:
            if name in changed:
                continue
            proof[f"{name}_unchanged"] = _statements(
                _block(parent_fields, name)
            ) == _statements(_block(child_fields, name))
        proof.update(
            _snapshots_equal(
                dict(parent.get("listing_snapshot") or {}),
                dict(child_snapshot or parent.get("listing_snapshot") or {}),
            )
        )
    return proof


def _revision_row_payload(
    *,
    scope_id: str,
    product_id: str,
    listing_id: str,
    version: int,
    parent: dict[str, Any] | None,
    source_kind: str,
    source_id: str,
    fact_revision: int,
    listing_revision: int,
    input_version: str | None,
    fields: list[dict[str, Any]],
    field_sources: dict[str, Any],
    changed_fields: list[str],
    listing_snapshot: dict[str, Any],
) -> dict[str, Any]:
    return {
        "revision_id": f"lrv-{uuid.uuid4().hex[:16]}",
        "scope_id": scope_id,
        "product_id": product_id,
        "listing_id": listing_id,
        "version": int(version),
        "parent_revision_id": None if parent is None else parent["revision_id"],
        "parent_version": None if parent is None else int(parent["version"]),
        "source_kind": source_kind,
        "source_id": source_id,
        "fact_revision": int(fact_revision),
        "listing_revision": int(listing_revision),
        "input_version": input_version,
        "fields": fields,
        "field_sources": field_sources,
        "changed_fields": list(changed_fields),
        "listing_snapshot": listing_snapshot,
        "content_digest": _digest(_canonical_json(fields).encode("utf-8")),
        # 编辑不等于批准：审批属于 #30。
        "approved": False,
        "listing_approved": False,
        "approved_for_export": False,
    }


def _field_source(
    source_kind: str, source_id: str, fact_revision: int, source_version: int | None
) -> dict[str, Any]:
    return {
        "source_kind": source_kind,
        "source_label": SOURCE_LABELS.get(source_kind, source_kind),
        "source_id": source_id,
        "source_version": source_version,
        "fact_revision": int(fact_revision),
        "at": _iso(_now()),
    }


# --- 写阶段：建立手稿 -------------------------------------------------


def create_seed_revision(
    *,
    scope_id: str,
    product_id: str,
    draft_id: str | None = None,
    listing_id: str | None = None,
    store: RevisionStore | None = None,
    generation_store: Any | None = None,
    review_store: Any | None = None,
    listing_source: Any | None = None,
) -> RevisionOutcome:
    """从 #28 的待核验候选版本建立第一版手稿；不修改草稿，也不触碰事实。"""
    active_store = _resolve_store(store)
    active_generation = _resolve_generation_store(generation_store)
    active_review = _resolve_review_store(review_store)
    active_listings = _resolve_listing_source(listing_source)

    if draft_id is None or not str(draft_id).strip():
        return _error(DRAFT_REQUIRED_CODE, "必须指定要取用的候选版本", 422)

    record, view, failure = _listing_or_error(active_listings, scope_id, product_id, listing_id)
    if failure is not None or view is None or record is None:
        return failure if failure is not None else _error(LISTING_NOT_FOUND_CODE, "刊登不存在", 404)

    draft = active_generation.find_draft(scope_id, str(draft_id).strip())
    if draft is None or str(draft.get("product_id")) != product_id:
        return _error(DRAFT_NOT_FOUND_CODE, "指定的候选版本不存在", 404)
    if str(draft.get("listing_id")) != view["listing_id"]:
        return _error(DRAFT_NOT_FOUND_CODE, "指定的候选版本不属于该刊登", 404)
    if str(draft.get("status")) != listing_generation.DRAFT_CANDIDATE or not bool(
        draft.get("usable")
    ):
        return _error(DRAFT_NOT_USABLE_CODE, "只有可用的待核验候选版本可以取用", 422)

    existing = _current_revision(active_store, scope_id, product_id, view["listing_id"])
    if existing is not None:
        return _error(
            REVISION_ALREADY_EXISTS_CODE,
            "该刊登已有手稿：请用逐字段编辑或采纳候选产生新修订",
            409,
            current_version=int(existing["version"]),
            current_revision=_revision_view(existing),
        )

    citations = active_generation.list_citations(scope_id, str(draft["draft_id"]))
    fields = _fields_from_draft(draft, citations)

    fact_revision, allowed, facts_by_id = _current_facts(active_review, scope_id, product_id)
    if int(draft["fact_revision"]) != int(fact_revision):
        return _error(
            FACTS_CHANGED_CODE,
            "事实已变更：旧候选版本不能作为手稿起点",
            409,
            planned_fact_revision=int(draft["fact_revision"]),
            current_fact_revision=fact_revision,
            writes=0,
        )

    violations = _verify(fields, facts_by_id, allowed)
    if violations:
        return _error(
            COPY_NOT_VERIFIED_CODE,
            "候选版本未通过越界与结构校验，不能作为手稿起点",
            422,
            violations=violations,
            writes=0,
        )

    snapshot = _listing_snapshot(active_listings, record, scope_id)
    row = _revision_row_payload(
        scope_id=scope_id,
        product_id=product_id,
        listing_id=view["listing_id"],
        version=1,
        parent=None,
        source_kind=SOURCE_DRAFT_SEED,
        source_id=str(draft["draft_id"]),
        fact_revision=fact_revision,
        listing_revision=int(view["revision"]),
        input_version=draft.get("input_version"),
        fields=fields,
        field_sources={
            name: _field_source(
                SOURCE_DRAFT_SEED,
                str(draft["draft_id"]),
                fact_revision,
                int(draft["version"]),
            )
            for name in EDITABLE_FIELDS
        },
        changed_fields=list(EDITABLE_FIELDS),
        listing_snapshot=snapshot,
    )
    try:
        active_store.commit(
            {
                "revisions": [row],
                "events": [
                    _event(
                        scope_id=scope_id,
                        product_id=product_id,
                        listing_id=view["listing_id"],
                        revision_id=row["revision_id"],
                        kind=EVENT_REVISION_CREATED,
                        detail={
                            "version": 1,
                            "source_kind": SOURCE_DRAFT_SEED,
                            "source_id": str(draft["draft_id"]),
                            "fact_revision": fact_revision,
                            "approved": False,
                        },
                    )
                ],
            }
        )
    except RevisionNumberTakenError as exc:
        return _error(
            REVISION_NUMBER_TAKEN_CODE,
            "同一刊登的该版本号已被占用，本次未写入。",
            409,
            listing_id=exc.listing_id,
            version=exc.version,
            retryable=True,
        )

    stored = active_store.find_revision(scope_id, row["revision_id"])
    if stored is None:  # pragma: no cover - 提交成功后必然可读回
        return _error(REVISION_NOT_FOUND_CODE, "修订写入后无法读回", 503)
    return RevisionOutcome(
        201,
        {
            "revision_version": REVISION_VERSION,
            "capability": CAPABILITY,
            "mode": MODE,
            "scope_id": scope_id,
            "product_id": product_id,
            "listing_id": view["listing_id"],
            "revision": _revision_view(stored),
            "approved": False,
            "listing_approved": False,
            "approved_for_export": False,
            "history": _history(active_store, scope_id, product_id, view["listing_id"]),
            "guarantees": _guarantees(),
        },
        True,
    )


# --- 写阶段：逐字段人工编辑 -------------------------------------------


def apply_manual_edit(
    *,
    scope_id: str,
    product_id: str,
    expected_version: int | None,
    edits: Any,
    edit_id: str | None = None,
    listing_id: str | None = None,
    store: RevisionStore | None = None,
    review_store: Any | None = None,
    listing_source: Any | None = None,
) -> RevisionOutcome:
    """人工改写指定字段并产生新修订；只改英文内容，其余字段逐字保留。"""
    active_store = _resolve_store(store)
    active_review = _resolve_review_store(review_store)
    active_listings = _resolve_listing_source(listing_source)

    record, view, failure = _listing_or_error(active_listings, scope_id, product_id, listing_id)
    if failure is not None or view is None or record is None:
        return failure if failure is not None else _error(LISTING_NOT_FOUND_CODE, "刊登不存在", 404)

    current = _current_revision(active_store, scope_id, product_id, view["listing_id"])
    if current is None:
        return _error(
            REVISION_NOT_FOUND_CODE,
            "该刊登还没有手稿：请先从待核验候选版本建立第一版",
            404,
        )

    if expected_version is None:
        return _error(
            EXPECTED_VERSION_REQUIRED_CODE,
            "必须给出期望版本，避免覆盖别处的新修订",
            422,
            current_version=int(current["version"]),
        )
    if int(expected_version) != int(current["version"]):
        return _error(
            VERSION_CONFLICT_CODE,
            "手稿已被别处更新：本次编辑未写入，草稿原样保留。",
            409,
            expected_version=int(expected_version),
            current_version=int(current["version"]),
            current_revision=_revision_view(current),
            draft_preserved=True,
            writes=0,
        )

    if not isinstance(edits, (list, tuple)) or not edits:
        return _error(EDIT_INVALID_CODE, "必须给出至少一个字段的编辑内容", 422)

    normalized: dict[str, list[dict[str, Any]]] = {}
    for item in edits:
        if not isinstance(item, dict):
            return _error(EDIT_INVALID_CODE, "编辑条目格式不正确", 422)
        name = str(item.get("field") or "").strip()
        if name not in EDITABLE_FIELDS:
            return _error(
                UNSUPPORTED_FIELD_CODE,
                "只能编辑标题、正文或卖点",
                422,
                field=name,
            )
        if name in normalized:
            return _error(EDIT_INVALID_CODE, "同一字段重复提交", 422, field=name)
        statements = _normalize_statements(item.get("statements"))
        if statements is None:
            return _error(
                EDIT_INVALID_CODE,
                "每条句子都必须给出英文文本、引用的事实与适用范围",
                422,
                field=name,
            )
        if any(_has_cjk(statement["text"]) for statement in statements):
            return _error(
                NON_ENGLISH_TEXT_CODE,
                "只改英文内容：编辑文本不得夹带中文",
                422,
                field=name,
            )
        normalized[name] = statements

    parent_fields = list(current.get("fields") or [])
    fields = parent_fields
    for name in sorted(normalized):
        fields = _replace_field(fields, name, normalized[name])

    fact_revision, allowed, facts_by_id = _current_facts(active_review, scope_id, product_id)
    violations = _verify(fields, facts_by_id, allowed)
    if violations:
        return _error(
            COPY_NOT_VERIFIED_CODE,
            "编辑后的文案未通过越界与结构校验：本次编辑未写入，手稿原样保留。",
            422,
            violations=violations,
            current_revision=_revision_view(current),
            draft_preserved=True,
            writes=0,
        )

    changed = sorted(normalized)
    source_id = _text(edit_id, MAX_NOTE_LENGTH) or f"edit-{uuid.uuid4().hex[:12]}"
    field_sources = dict(current.get("field_sources") or {})
    for name in changed:
        field_sources[name] = _field_source(
            SOURCE_MANUAL_EDIT, source_id, fact_revision, None
        )
    snapshot = _listing_snapshot(active_listings, record, scope_id)
    row = _revision_row_payload(
        scope_id=scope_id,
        product_id=product_id,
        listing_id=view["listing_id"],
        version=int(current["version"]) + 1,
        parent=current,
        source_kind=SOURCE_MANUAL_EDIT,
        source_id=source_id,
        fact_revision=fact_revision,
        listing_revision=int(view["revision"]),
        input_version=current.get("input_version"),
        fields=fields,
        field_sources=field_sources,
        changed_fields=changed,
        listing_snapshot=snapshot,
    )
    try:
        active_store.commit(
            {
                "revisions": [row],
                "events": [
                    _event(
                        scope_id=scope_id,
                        product_id=product_id,
                        listing_id=view["listing_id"],
                        revision_id=row["revision_id"],
                        kind=EVENT_MANUAL_EDIT_APPLIED,
                        detail={
                            "version": int(row["version"]),
                            "parent_version": int(current["version"]),
                            "changed_fields": changed,
                            "source_id": source_id,
                            "fact_revision": fact_revision,
                            "approved": False,
                        },
                    )
                ],
            }
        )
    except RevisionNumberTakenError as exc:
        return _error(
            REVISION_NUMBER_TAKEN_CODE,
            "同一刊登的该版本号已被占用，本次未写入。",
            409,
            listing_id=exc.listing_id,
            version=exc.version,
            current_revision=_revision_view(current),
            draft_preserved=True,
            retryable=True,
        )

    stored = active_store.find_revision(scope_id, row["revision_id"])
    if stored is None:  # pragma: no cover - 提交成功后必然可读回
        return _error(REVISION_NOT_FOUND_CODE, "修订写入后无法读回", 503)
    return RevisionOutcome(
        201,
        {
            "revision_version": REVISION_VERSION,
            "capability": CAPABILITY,
            "mode": MODE,
            "scope_id": scope_id,
            "product_id": product_id,
            "listing_id": view["listing_id"],
            "revision": _revision_view(stored),
            "parent_version": int(current["version"]),
            "unchanged": _unchanged_proof(current, fields, changed, snapshot),
            "approved": False,
            "listing_approved": False,
            "approved_for_export": False,
            "history": _history(active_store, scope_id, product_id, view["listing_id"]),
            "guarantees": _guarantees(),
        },
        True,
    )


# --- 异步受理：重生成队列行 -------------------------------------------


def request_regeneration(
    *,
    scope_id: str,
    product_id: str,
    field: str | None,
    style: str | None,
    expected_version: int | None,
    listing_id: str | None = None,
    store: RevisionStore | None = None,
    listing_source: Any | None = None,
) -> RevisionOutcome:
    """明确字段与风格后受理：只落一条持久队列行，不产生候选内容，不自动采纳。"""
    active_store = _resolve_store(store)
    active_listings = _resolve_listing_source(listing_source)

    if field is None or not str(field).strip():
        return _error(FIELD_REQUIRED_CODE, "必须明确要重新生成的字段", 422)
    if style is None or not str(style).strip():
        return _error(STYLE_REQUIRED_CODE, "必须明确文案风格", 422)
    name = str(field).strip()
    if name not in EDITABLE_FIELDS:
        return _error(UNSUPPORTED_FIELD_CODE, "只能重新生成标题、正文或卖点", 422, field=name)
    chosen_style = str(style).strip()
    if chosen_style not in listing_generation.VALID_STYLES:
        return _error(
            UNSUPPORTED_STYLE_CODE,
            "不支持的文案风格",
            422,
            style=chosen_style,
            supported=list(listing_generation.VALID_STYLES),
        )

    record, view, failure = _listing_or_error(active_listings, scope_id, product_id, listing_id)
    if failure is not None or view is None or record is None:
        return failure if failure is not None else _error(LISTING_NOT_FOUND_CODE, "刊登不存在", 404)

    current = _current_revision(active_store, scope_id, product_id, view["listing_id"])
    if current is None:
        return _error(
            REVISION_NOT_FOUND_CODE,
            "该刊登还没有手稿：请先从待核验候选版本建立第一版",
            404,
        )
    if expected_version is None:
        return _error(
            EXPECTED_VERSION_REQUIRED_CODE,
            "必须给出基准版本，避免针对旧手稿重生成",
            422,
            current_version=int(current["version"]),
        )
    if int(expected_version) != int(current["version"]):
        return _error(
            CANDIDATE_BASE_CONFLICT_CODE,
            "手稿已被别处更新：本次重生成未受理，草稿原样保留。",
            409,
            expected_version=int(expected_version),
            current_version=int(current["version"]),
            current_revision=_revision_view(current),
            draft_preserved=True,
            writes=0,
        )

    candidate_id = f"lrc-{uuid.uuid4().hex[:16]}"
    row = {
        "candidate_id": candidate_id,
        "scope_id": scope_id,
        "product_id": product_id,
        "listing_id": view["listing_id"],
        "field": name,
        "style": chosen_style,
        "status": CANDIDATE_QUEUED,
        "base_revision_id": current["revision_id"],
        "base_version": int(current["version"]),
        "fact_revision": None,
        "listing_revision": None,
        "input_version": None,
        "input_digest": None,
        "candidate_fields": None,
        "diff": None,
        "violations": [],
        "rejected_reason": None,
        "failure_code": None,
        "failure_message": None,
        "adopted_revision_id": None,
        "requested_at": _now(),
    }
    active_store.commit(
        {
            "candidates": [row],
            "events": [
                _event(
                    scope_id=scope_id,
                    product_id=product_id,
                    listing_id=view["listing_id"],
                    revision_id=current["revision_id"],
                    candidate_id=candidate_id,
                    kind=EVENT_REGENERATION_REQUESTED,
                    detail={
                        "field": name,
                        "style": chosen_style,
                        "base_version": int(current["version"]),
                        "auto_adopted": False,
                    },
                )
            ],
        }
    )
    stored = active_store.find_candidate(scope_id, candidate_id)
    return RevisionOutcome(
        202,
        {
            "revision_version": REVISION_VERSION,
            "capability": CAPABILITY,
            "mode": MODE,
            "scope_id": scope_id,
            "product_id": product_id,
            "listing_id": view["listing_id"],
            "accepted": True,
            "task_id": candidate_id,
            "trace_id": None,
            "query_path": (
                f"/api/v1/products/{product_id}/listing-revisions/regenerations/{candidate_id}"
            ),
            "candidate": None if stored is None else _candidate_view(stored),
            "auto_adopted": False,
            "current_version": int(current["version"]),
            "guarantees": _guarantees(),
        },
        True,
    )


def _candidate_or_error(
    active_store: RevisionStore, scope_id: str, candidate_id: str, product_id: str
) -> tuple[dict[str, Any] | None, RevisionOutcome | None]:
    row = active_store.find_candidate(scope_id, str(candidate_id).strip())
    if row is None or str(row.get("product_id")) != product_id:
        return None, _error(CANDIDATE_NOT_FOUND_CODE, "指定的重生成候选不存在", 404)
    return row, None


def run_regeneration(
    *,
    scope_id: str,
    product_id: str,
    candidate_id: str,
    store: RevisionStore | None = None,
    generation_store: Any | None = None,
    review_store: Any | None = None,
    listing_source: Any | None = None,
) -> RevisionOutcome:
    """本地确定性回放执行：只产出该字段的候选差异，不改手稿、不自动采纳。"""
    active_store = _resolve_store(store)
    active_generation = _resolve_generation_store(generation_store)
    active_review = _resolve_review_store(review_store)
    active_listings = _resolve_listing_source(listing_source)

    candidate, failure = _candidate_or_error(active_store, scope_id, candidate_id, product_id)
    if failure is not None or candidate is None:
        return failure if failure is not None else _error(CANDIDATE_NOT_FOUND_CODE, "候选不存在", 404)
    if str(candidate["status"]) != CANDIDATE_QUEUED:
        return _error(
            CANDIDATE_STATE_CHANGED_CODE,
            "该候选不在待执行状态：本次不重复执行。",
            409,
            status=str(candidate["status"]),
            candidate=_candidate_view(candidate),
        )

    listing_key = str(candidate["listing_id"])
    current = _current_revision(active_store, scope_id, product_id, listing_key)
    if current is None:
        return _error(REVISION_NOT_FOUND_CODE, "该刊登还没有手稿", 404)

    def finish(fields: dict[str, Any], detail: dict[str, Any], kind: str, body: dict[str, Any]) -> RevisionOutcome:
        try:
            active_store.commit(
                {
                    "candidate_updates": [
                        {
                            "candidate_id": candidate["candidate_id"],
                            "scope_id": scope_id,
                            "expected_status": CANDIDATE_QUEUED,
                            "fields": fields,
                        }
                    ],
                    "events": [
                        _event(
                            scope_id=scope_id,
                            product_id=product_id,
                            listing_id=listing_key,
                            revision_id=current["revision_id"],
                            candidate_id=candidate["candidate_id"],
                            kind=kind,
                            detail=detail,
                        )
                    ],
                }
            )
        except CandidateStateChangedError:
            return _error(
                CANDIDATE_STATE_CHANGED_CODE,
                "候选状态已被别处改写，本次未写入。",
                409,
                retryable=True,
            )
        stored = active_store.find_candidate(scope_id, candidate["candidate_id"])
        payload = {
            "revision_version": REVISION_VERSION,
            "capability": CAPABILITY,
            "mode": MODE,
            "scope_id": scope_id,
            "product_id": product_id,
            "listing_id": listing_key,
            "candidate": None if stored is None else _candidate_view(stored),
            "current_version": int(current["version"]),
            "current_revision": _revision_view(current),
            "manuscript_rewritten": False,
            "auto_adopted": False,
            "draft_preserved": True,
            "guarantees": _guarantees(),
        }
        payload.update(body)
        return RevisionOutcome(200, payload, True)

    # 迟到候选：基准版本已变化，直接作废，不产生候选内容。
    if int(candidate["base_version"]) != int(current["version"]):
        return finish(
            {
                "status": CANDIDATE_STALE,
                "rejected_reason": "基准版本已变化：迟到候选作废",
                "resolved_at": _now(),
            },
            {
                "base_version": int(candidate["base_version"]),
                "current_version": int(current["version"]),
                "content_produced": False,
            },
            EVENT_REGENERATION_STALE,
            {"stale": True, "usable": False, "diff": None},
        )

    planned = listing_generation.plan_generation(
        scope_id=scope_id,
        product_id=product_id,
        listing_id=listing_key,
        style=str(candidate["style"]),
        store=active_generation,
        review_store=active_review,
        listing_source=active_listings,
    )
    if not planned.succeeded or planned.plan is None:
        return finish(
            {
                "status": CANDIDATE_FAILED,
                "failure_code": str(planned.body.get("code") or "GENERATION_FAILED"),
                "failure_message": _text(planned.body.get("message"), MAX_REASON_LENGTH),
                "resolved_at": _now(),
            },
            {"failure_code": str(planned.body.get("code") or "GENERATION_FAILED")},
            EVENT_REGENERATION_FAILED,
            {
                "usable": False,
                "diff": None,
                "failure": {
                    "code": str(planned.body.get("code") or "GENERATION_FAILED"),
                    "message": _text(planned.body.get("message"), MAX_REASON_LENGTH),
                },
            },
        )

    plan = planned.plan
    allowed = list(plan.generation_input.get("facts") or [])
    facts_by_id = {str(row["fact_id"]): row for row in allowed}
    name = str(candidate["field"])
    rewritten = _rewrite_block(name, _block(list(plan.fields), name), facts_by_id)
    parent_fields = list(current.get("fields") or [])
    merged = _replace_field(parent_fields, name, _statements(rewritten))

    # 提交前整束重跑 #28 的校验：候选与合并后的整篇都必须过。
    violations = _verify(merged, facts_by_id, allowed)
    if violations:
        return finish(
            {
                "status": CANDIDATE_REJECTED,
                "fact_revision": int(plan.fact_revision),
                "listing_revision": int(plan.listing_revision),
                "input_version": plan.input_version,
                "input_digest": plan.input_digest,
                "violations": violations,
                "rejected_reason": _reason_of(violations),
                "resolved_at": _now(),
            },
            {
                "field": name,
                "violation_codes": sorted({str(item.get("code")) for item in violations}),
                "usable": False,
            },
            EVENT_REGENERATION_REJECTED,
            {"usable": False, "diff": None, "violations": violations},
        )

    diff = _field_diff(name, _block(parent_fields, name), rewritten)
    return finish(
        {
            "status": CANDIDATE_READY,
            "fact_revision": int(plan.fact_revision),
            "listing_revision": int(plan.listing_revision),
            "input_version": plan.input_version,
            "input_digest": plan.input_digest,
            "candidate_fields": rewritten,
            "diff": diff,
            "violations": [],
            "resolved_at": _now(),
        },
        {
            "field": name,
            "changed": bool(diff["changed"]),
            "base_version": int(candidate["base_version"]),
            "usable": True,
        },
        EVENT_REGENERATION_RESOLVED,
        {"usable": True, "diff": diff},
    )


# --- 写阶段：采纳或拒绝候选 -------------------------------------------


def decide_candidate(
    *,
    scope_id: str,
    product_id: str,
    candidate_id: str,
    decision: str | None,
    expected_version: int | None,
    store: RevisionStore | None = None,
    review_store: Any | None = None,
    listing_source: Any | None = None,
) -> RevisionOutcome:
    """采纳只更新指定字段并产生新修订；拒绝不产生任何修订，当前手稿保留。"""
    active_store = _resolve_store(store)
    active_review = _resolve_review_store(review_store)
    active_listings = _resolve_listing_source(listing_source)

    candidate, failure = _candidate_or_error(active_store, scope_id, candidate_id, product_id)
    if failure is not None or candidate is None:
        return failure if failure is not None else _error(CANDIDATE_NOT_FOUND_CODE, "候选不存在", 404)

    if decision is None or str(decision).strip() not in VALID_DECISIONS:
        return _error(DECISION_INVALID_CODE, "决定只能是采纳或拒绝", 422, decision=decision)
    chosen = str(decision).strip()

    listing_key = str(candidate["listing_id"])
    current = _current_revision(active_store, scope_id, product_id, listing_key)
    if current is None:
        return _error(REVISION_NOT_FOUND_CODE, "该刊登还没有手稿", 404)

    if chosen == DECISION_REJECT:
        if str(candidate["status"]) not in (CANDIDATE_QUEUED, CANDIDATE_READY):
            return _error(
                CANDIDATE_STATE_CHANGED_CODE,
                "该候选已不在可决定状态：本次不写入。",
                409,
                status=str(candidate["status"]),
                candidate=_candidate_view(candidate),
            )
        try:
            active_store.commit(
                {
                    "candidate_updates": [
                        {
                            "candidate_id": candidate["candidate_id"],
                            "scope_id": scope_id,
                            "expected_status": str(candidate["status"]),
                            "fields": {"status": CANDIDATE_DISCARDED, "decided_at": _now()},
                        }
                    ],
                    "events": [
                        _event(
                            scope_id=scope_id,
                            product_id=product_id,
                            listing_id=listing_key,
                            revision_id=current["revision_id"],
                            candidate_id=candidate["candidate_id"],
                            kind=EVENT_CANDIDATE_DISCARDED,
                            detail={
                                "field": str(candidate["field"]),
                                "manuscript_rewritten": False,
                            },
                        )
                    ],
                }
            )
        except CandidateStateChangedError:
            return _error(
                CANDIDATE_STATE_CHANGED_CODE,
                "候选状态已被别处改写，本次未写入。",
                409,
                retryable=True,
            )
        stored = active_store.find_candidate(scope_id, candidate["candidate_id"])
        return RevisionOutcome(
            200,
            {
                "revision_version": REVISION_VERSION,
                "capability": CAPABILITY,
                "mode": MODE,
                "scope_id": scope_id,
                "product_id": product_id,
                "listing_id": listing_key,
                "decision": DECISION_REJECT,
                "candidate": None if stored is None else _candidate_view(stored),
                "revision": None,
                "current_revision": _revision_view(current),
                "current_version": int(current["version"]),
                "manuscript_rewritten": False,
                "draft_preserved": True,
                "guarantees": _guarantees(),
            },
            True,
        )

    # --- 采纳 ---
    if str(candidate["status"]) not in ADOPTABLE_STATUSES:
        return _error(
            CANDIDATE_STATE_CHANGED_CODE,
            "只有就绪的候选可以采纳：本次未写入，手稿原样保留。",
            409,
            status=str(candidate["status"]),
            candidate=_candidate_view(candidate),
            current_revision=_revision_view(current),
            draft_preserved=True,
        )
    if expected_version is None:
        return _error(
            EXPECTED_VERSION_REQUIRED_CODE,
            "必须给出期望版本，避免覆盖别处的新修订",
            422,
            current_version=int(current["version"]),
        )
    if int(expected_version) != int(current["version"]):
        return _error(
            VERSION_CONFLICT_CODE,
            "手稿已被别处更新：本次采纳未写入，草稿原样保留。",
            409,
            expected_version=int(expected_version),
            current_version=int(current["version"]),
            current_revision=_revision_view(current),
            draft_preserved=True,
            writes=0,
        )

    name = str(candidate["field"])
    stale_fields = {"status": CANDIDATE_STALE, "decided_at": _now()}

    def mark_stale(reason: str) -> RevisionOutcome:
        try:
            active_store.commit(
                {
                    "candidate_updates": [
                        {
                            "candidate_id": candidate["candidate_id"],
                            "scope_id": scope_id,
                            "expected_status": CANDIDATE_READY,
                            "fields": dict(stale_fields, rejected_reason=reason),
                        }
                    ],
                    "events": [
                        _event(
                            scope_id=scope_id,
                            product_id=product_id,
                            listing_id=listing_key,
                            revision_id=current["revision_id"],
                            candidate_id=candidate["candidate_id"],
                            kind=EVENT_CANDIDATE_CONFLICT,
                            detail={
                                "field": name,
                                "base_version": int(candidate["base_version"]),
                                "current_version": int(current["version"]),
                                "reason": reason,
                                "manuscript_rewritten": False,
                            },
                        )
                    ],
                }
            )
        except CandidateStateChangedError:
            return _error(
                CANDIDATE_STATE_CHANGED_CODE,
                "候选状态已被别处改写，本次未写入。",
                409,
                retryable=True,
            )
        stored = active_store.find_candidate(scope_id, candidate["candidate_id"])
        return _error(
            CANDIDATE_BASE_CONFLICT_CODE,
            "迟到候选：手稿已变化，本次采纳未写入，草稿原样保留。",
            409,
            candidate=None if stored is None else _candidate_view(stored),
            base_version=int(candidate["base_version"]),
            current_version=int(current["version"]),
            current_revision=_revision_view(current),
            draft_preserved=True,
            manuscript_rewritten=False,
            writes=0,
        )

    if int(candidate["base_version"]) != int(current["version"]):
        return mark_stale("基准版本已变化：迟到候选不能采纳")

    fact_revision, allowed, facts_by_id = _current_facts(active_review, scope_id, product_id)
    if candidate.get("fact_revision") is not None and int(candidate["fact_revision"]) != int(
        fact_revision
    ):
        return mark_stale("事实已变更：候选作废")

    candidate_block = candidate.get("candidate_fields") or {"field": name, "statements": []}
    parent_fields = list(current.get("fields") or [])
    merged = _replace_field(parent_fields, name, _statements(candidate_block))

    # 采纳前再整束重跑一次 #28 的校验：不信任候选落库时的结论。
    violations = _verify(merged, facts_by_id, allowed)
    if violations:
        try:
            active_store.commit(
                {
                    "candidate_updates": [
                        {
                            "candidate_id": candidate["candidate_id"],
                            "scope_id": scope_id,
                            "expected_status": CANDIDATE_READY,
                            "fields": {
                                "status": CANDIDATE_REJECTED,
                                "violations": violations,
                                "rejected_reason": _reason_of(violations),
                                "decided_at": _now(),
                            },
                        }
                    ],
                    "events": [
                        _event(
                            scope_id=scope_id,
                            product_id=product_id,
                            listing_id=listing_key,
                            revision_id=current["revision_id"],
                            candidate_id=candidate["candidate_id"],
                            kind=EVENT_REGENERATION_REJECTED,
                            detail={
                                "field": name,
                                "violation_codes": sorted(
                                    {str(item.get("code")) for item in violations}
                                ),
                                "manuscript_rewritten": False,
                            },
                        )
                    ],
                }
            )
        except CandidateStateChangedError:
            return _error(
                CANDIDATE_STATE_CHANGED_CODE,
                "候选状态已被别处改写，本次未写入。",
                409,
                retryable=True,
            )
        stored = active_store.find_candidate(scope_id, candidate["candidate_id"])
        return _error(
            COPY_NOT_VERIFIED_CODE,
            "候选未通过越界与结构校验：本次采纳未写入，手稿原样保留。",
            422,
            candidate=None if stored is None else _candidate_view(stored),
            violations=violations,
            current_revision=_revision_view(current),
            draft_preserved=True,
            manuscript_rewritten=False,
            writes=0,
        )

    view_record = active_listings.find_listing_by_product(scope_id, product_id)
    snapshot = (
        _listing_snapshot(active_listings, view_record, scope_id)
        if view_record is not None
        else dict(current.get("listing_snapshot") or {})
    )
    source_id = str(candidate["candidate_id"])
    field_sources = dict(current.get("field_sources") or {})
    field_sources[name] = _field_source(
        SOURCE_ADOPT_CANDIDATE, source_id, fact_revision, int(candidate["base_version"])
    )
    row = _revision_row_payload(
        scope_id=scope_id,
        product_id=product_id,
        listing_id=listing_key,
        version=int(current["version"]) + 1,
        parent=current,
        source_kind=SOURCE_ADOPT_CANDIDATE,
        source_id=source_id,
        fact_revision=fact_revision,
        listing_revision=int(snapshot.get("listing_revision") or current["listing_revision"]),
        input_version=current.get("input_version"),
        fields=merged,
        field_sources=field_sources,
        changed_fields=[name],
        listing_snapshot=snapshot,
    )
    try:
        active_store.commit(
            {
                "revisions": [row],
                "candidate_updates": [
                    {
                        "candidate_id": candidate["candidate_id"],
                        "scope_id": scope_id,
                        "expected_status": CANDIDATE_READY,
                        "fields": {
                            "status": CANDIDATE_ADOPTED,
                            "adopted_revision_id": row["revision_id"],
                            "decided_at": _now(),
                        },
                    }
                ],
                "events": [
                    _event(
                        scope_id=scope_id,
                        product_id=product_id,
                        listing_id=listing_key,
                        revision_id=row["revision_id"],
                        candidate_id=candidate["candidate_id"],
                        kind=EVENT_CANDIDATE_ADOPTED,
                        detail={
                            "version": int(row["version"]),
                            "parent_version": int(current["version"]),
                            "changed_fields": [name],
                            "fact_revision": fact_revision,
                            "approved": False,
                        },
                    )
                ],
            }
        )
    except RevisionNumberTakenError as exc:
        return _error(
            REVISION_NUMBER_TAKEN_CODE,
            "同一刊登的该版本号已被占用，本次未写入。",
            409,
            listing_id=exc.listing_id,
            version=exc.version,
            current_revision=_revision_view(current),
            draft_preserved=True,
            retryable=True,
        )
    except CandidateStateChangedError:
        return _error(
            CANDIDATE_STATE_CHANGED_CODE,
            "候选状态已被别处改写，本次未写入。",
            409,
            current_revision=_revision_view(current),
            draft_preserved=True,
            retryable=True,
        )

    stored_revision = active_store.find_revision(scope_id, row["revision_id"])
    stored_candidate = active_store.find_candidate(scope_id, candidate["candidate_id"])
    if stored_revision is None:  # pragma: no cover - 提交成功后必然可读回
        return _error(REVISION_NOT_FOUND_CODE, "修订写入后无法读回", 503)
    return RevisionOutcome(
        201,
        {
            "revision_version": REVISION_VERSION,
            "capability": CAPABILITY,
            "mode": MODE,
            "scope_id": scope_id,
            "product_id": product_id,
            "listing_id": listing_key,
            "decision": DECISION_ADOPT,
            "revision": _revision_view(stored_revision),
            "candidate": None if stored_candidate is None else _candidate_view(stored_candidate),
            "parent_version": int(current["version"]),
            "unchanged": _unchanged_proof(current, merged, [name], snapshot),
            "approved": False,
            "listing_approved": False,
            "approved_for_export": False,
            "history": _history(active_store, scope_id, product_id, listing_key),
            "guarantees": _guarantees(),
        },
        True,
    )


# --- 只读视图 ---------------------------------------------------------


def read_revision_state(
    *,
    scope_id: str,
    product_id: str,
    listing_id: str | None = None,
    limit: int = DEFAULT_HISTORY_LIMIT,
    store: RevisionStore | None = None,
) -> dict[str, Any]:
    """读取全部修订、候选与完整历史；只读，不推进任何状态。"""
    active_store = _resolve_store(store)
    bounded = max(1, min(int(limit), MAX_HISTORY_LIMIT))
    revisions = active_store.list_revisions(scope_id, product_id, listing_id)
    views = [_revision_view(row) for row in revisions]
    candidates = [
        _candidate_view(row)
        for row in active_store.list_candidates(scope_id, product_id, listing_id)
    ]
    events = active_store.list_events(scope_id, product_id, listing_id)
    current = max(views, key=lambda item: int(item["version"])) if views else None
    return {
        "revision_version": REVISION_VERSION,
        "capability": CAPABILITY,
        "mode": MODE,
        "model": REPLAY_MODEL_ID,
        "display_name": REPLAY_DISPLAY_NAME,
        "scope_id": scope_id,
        "product_id": product_id,
        "listing_id": listing_id,
        "revisions": views,
        "current_revision": current,
        "candidates": candidates,
        "history": [_event_view(row) for row in events[-bounded:]],
        "history_truncated": len(events) > bounded,
        "history_read_only": True,
        "guarantees": _guarantees(),
    }


def read_candidate_state(
    *,
    scope_id: str,
    product_id: str,
    candidate_id: str,
    store: RevisionStore | None = None,
) -> dict[str, Any]:
    """读取单条重生成候选：只读，不推进任何状态。"""
    active_store = _resolve_store(store)
    row = active_store.find_candidate(scope_id, str(candidate_id).strip())
    if row is None or str(row.get("product_id")) != product_id:
        return {
            "code": CANDIDATE_NOT_FOUND_CODE,
            "message": "指定的重生成候选不存在",
            "guarantees": _guarantees(),
        }
    return {
        "revision_version": REVISION_VERSION,
        "capability": CAPABILITY,
        "mode": MODE,
        "scope_id": scope_id,
        "product_id": product_id,
        "listing_id": str(row["listing_id"]),
        "candidate": _candidate_view(row),
        "guarantees": _guarantees(),
    }


def compare_revisions(
    *,
    scope_id: str,
    product_id: str,
    left_version: int,
    right_version: int,
    listing_id: str | None = None,
    store: RevisionStore | None = None,
) -> dict[str, Any]:
    """逐字段比较两个修订：内容、来源、事实版本、时间，以及变体与金额是否保持原值。"""
    active_store = _resolve_store(store)
    revisions = active_store.list_revisions(scope_id, product_id, listing_id)
    by_version = {int(row["version"]): row for row in revisions}
    missing = [
        int(version)
        for version in (left_version, right_version)
        if int(version) not in by_version
    ]
    if missing:
        return {
            "code": REVISION_NOT_FOUND_CODE,
            "message": "指定的修订版本不存在",
            "missing_versions": sorted(set(missing)),
            "available_versions": sorted(by_version),
            "guarantees": _guarantees(),
        }

    left = by_version[int(left_version)]
    right = by_version[int(right_version)]
    left_fields = list(left.get("fields") or [])
    right_fields = list(right.get("fields") or [])
    left_sources = dict(left.get("field_sources") or {})
    right_sources = dict(right.get("field_sources") or {})
    left_content = _content(left_fields)
    right_content = _content(right_fields)

    fields = []
    for name in EDITABLE_FIELDS:
        left_block = _block(left_fields, name)
        right_block = _block(right_fields, name)
        left_texts = [str(item.get("text") or "") for item in _statements(left_block)]
        right_texts = [str(item.get("text") or "") for item in _statements(right_block)]
        fields.append(
            {
                "field": name,
                "field_label": FIELD_LABELS.get(name, name),
                "changed": left_texts != right_texts,
                "left": {
                    "text": left_content.get(name),
                    "statements": _statements(left_block),
                    "source": left_sources.get(name),
                },
                "right": {
                    "text": right_content.get(name),
                    "statements": _statements(right_block),
                    "source": right_sources.get(name),
                },
                "added": [item for item in right_texts if item not in left_texts],
                "removed": [item for item in left_texts if item not in right_texts],
            }
        )

    changed_fields = sorted(item["field"] for item in fields if item["changed"])
    left_snapshot = dict(left.get("listing_snapshot") or {})
    right_snapshot = dict(right.get("listing_snapshot") or {})
    unchanged = _snapshots_equal(left_snapshot, right_snapshot)
    return {
        "revision_version": REVISION_VERSION,
        "capability": CAPABILITY,
        "mode": MODE,
        "scope_id": scope_id,
        "product_id": product_id,
        "listing_id": str(left["listing_id"]),
        "left": {
            "version": int(left["version"]),
            "revision_id": left["revision_id"],
            "parent_version": left.get("parent_version"),
            "source_kind": left["source_kind"],
            "source_label": SOURCE_LABELS.get(left["source_kind"], left["source_kind"]),
            "source_id": left["source_id"],
            "fact_revision": int(left["fact_revision"]),
            "listing_revision": int(left["listing_revision"]),
            "created_at": left.get("created_at"),
        },
        "right": {
            "version": int(right["version"]),
            "revision_id": right["revision_id"],
            "parent_version": right.get("parent_version"),
            "source_kind": right["source_kind"],
            "source_label": SOURCE_LABELS.get(right["source_kind"], right["source_kind"]),
            "source_id": right["source_id"],
            "fact_revision": int(right["fact_revision"]),
            "listing_revision": int(right["listing_revision"]),
            "created_at": right.get("created_at"),
        },
        "fields": fields,
        "changed_fields": changed_fields,
        "variants_unchanged": unchanged["variants_unchanged"],
        "amounts_unchanged": unchanged["amounts_unchanged"],
        "history_read_only": True,
        "guarantees": _guarantees(),
    }
