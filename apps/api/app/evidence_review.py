"""在三栏工作区核实商品事实（任务 22）。

本模块是**人工核实入口**，是仓库内唯一允许把 ``confirmed`` 置为 ``true`` 的地方：

- 机器产物（#16 文本候选、#18 规范分组、#19 冲突分析、#21 理解工作流）全部
  ``confirmed=false``；本模块只**读**它们的产物，不重写、不重算；
- 只有「采纳」与「修正」两种**人工决定**会写入一条 ``confirmed=true`` 的事实修订；
  等待补充、驳回、忽略、复查都不会确认任何事实；
- 本模块没有任何由模型、工作流或助手触发的写入口：决定必须由 admin 会话在
  写接口上显式提交，``AUTO_CONFIRM`` 恒为 ``False``；
- 决定、事实修订、问题状态与待恢复意图在 PostgreSQL 存储里由**同一个事务**提交，
  档案修订号用带条件的 ``UPDATE`` 做乐观并发；旧页写入冲突时返回 409 并**原样回显
  未提交内容**，不丢弃草稿；
- 同一 ``decision_key`` 只生效一次：重复提交返回首次结果，不产生第二条事实修订；
- 再次导入的新证据只追加观测并把已确认事实标为待复核，**不覆盖**已确认取值；
  确认为包装重量时净重与包装重量按口径分列，两种口径同时保留；
- 相同问题复发时新开一次出现（occurrence），历史出现与历史决定全部保留。

表结构与迁移 ``0022_evidence_review`` 保持一致；缺失时按需补建。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterator

from sqlalchemy import text

from . import (
    attributes,
    conflict_analysis,
    normalize_candidates as nc,
    reimport_diff,
    understanding_workflow,
)
from .db import create_database_engine

LOGGER = logging.getLogger("listai.evidence_review")

CAPABILITY = "evidence_review"
REVIEW_VERSION = "evidence-review-v1"
REVIEW_MODE = "human"

# 结构性边界：确认只能由人完成，机器不得替人确认。
HUMAN_ONLY = True
AUTO_CONFIRM = False

# --- 决定 ---------------------------------------------------------------

DECISION_ACCEPT = "accept"
DECISION_CORRECT = "correct"
DECISION_WAIT = "wait"
DECISION_REJECT = "reject"
DECISION_DISMISS = "dismiss"
DECISION_RECHECK = "recheck"

VALID_DECISIONS: tuple[str, ...] = (
    DECISION_ACCEPT,
    DECISION_CORRECT,
    DECISION_WAIT,
    DECISION_REJECT,
    DECISION_DISMISS,
    DECISION_RECHECK,
)

DECISION_LABELS: dict[str, str] = {
    DECISION_ACCEPT: "采纳",
    DECISION_CORRECT: "修正",
    DECISION_WAIT: "等待补充",
    DECISION_REJECT: "驳回",
    DECISION_DISMISS: "忽略",
    DECISION_RECHECK: "复查",
}

# 只有这两种决定会写入已确认事实。
CONFIRMING_DECISIONS: tuple[str, ...] = (DECISION_ACCEPT, DECISION_CORRECT)

# 必须给出理由的决定；采纳与等待补充的理由于记录完整性同样要求非空。
REASON_REQUIRED_DECISIONS: tuple[str, ...] = VALID_DECISIONS

# --- 问题状态 -----------------------------------------------------------

ISSUE_OPEN = "OPEN"
ISSUE_WAITING = "WAITING"
ISSUE_RECHECK_REQUIRED = "RECHECK_REQUIRED"
ISSUE_RESOLVED = "RESOLVED"
ISSUE_DISMISSED = "DISMISSED"

VALID_ISSUE_STATUSES: tuple[str, ...] = (
    ISSUE_OPEN,
    ISSUE_WAITING,
    ISSUE_RECHECK_REQUIRED,
    ISSUE_RESOLVED,
    ISSUE_DISMISSED,
)

ISSUE_STATUS_LABELS: dict[str, str] = {
    ISSUE_OPEN: "待处理",
    ISSUE_WAITING: "等待补充",
    ISSUE_RECHECK_REQUIRED: "待复查",
    ISSUE_RESOLVED: "已解决",
    ISSUE_DISMISSED: "已忽略",
}

# 「等待补充」明确不等于解决：只有这两种状态才算问题不再阻断。
RESOLVED_STATUSES: tuple[str, ...] = (ISSUE_RESOLVED, ISSUE_DISMISSED)

# --- 事实与观测状态 -----------------------------------------------------

FACT_CONFIRMED = "CONFIRMED"
FACT_PENDING_REVIEW = "PENDING_REVIEW"

OBS_STATUS_PENDING_REVIEW = reimport_diff.OBS_STATUS_PENDING_REVIEW
OBS_STATUS_RECORDED = reimport_diff.OBS_STATUS_RECORDED

# --- 档案状态 -----------------------------------------------------------

PROFILE_DRAFT = "DRAFT"
PROFILE_INCOMPLETE = "INCOMPLETE"
PROFILE_NEEDS_REVIEW = "NEEDS_REVIEW"
PROFILE_READY = "READY"

VALID_PROFILE_STATUSES: tuple[str, ...] = (
    PROFILE_DRAFT,
    PROFILE_INCOMPLETE,
    PROFILE_NEEDS_REVIEW,
    PROFILE_READY,
)

PROFILE_STATUS_LABELS: dict[str, str] = {
    PROFILE_DRAFT: "草稿",
    PROFILE_INCOMPLETE: "缺关键材料",
    PROFILE_NEEDS_REVIEW: "待复核",
    PROFILE_READY: "就绪",
}

# --- 待恢复意图 ---------------------------------------------------------

INTENT_PENDING = "PENDING"
INTENT_BLOCKED = "BLOCKED"

# --- 错误码 -------------------------------------------------------------

ISSUE_NOT_FOUND_CODE = "ISSUE_NOT_FOUND"
THREAD_NOT_FOUND_CODE = "THREAD_NOT_FOUND"
DECISION_INVALID_CODE = "DECISION_INVALID"
REASON_REQUIRED_CODE = "REASON_REQUIRED"
CORRECTION_REQUIRED_CODE = "CORRECTION_REQUIRED"
CANDIDATE_NOT_FOUND_CODE = "CANDIDATE_NOT_FOUND"
OBSERVATION_NOT_FOUND_CODE = "OBSERVATION_NOT_FOUND"
EVIDENCE_REQUIRED_CODE = "EVIDENCE_REQUIRED"
BLOCKING_CANNOT_BE_DISMISSED_CODE = "BLOCKING_CANNOT_BE_DISMISSED"
BLOCKING_REQUIRES_RECHECK_CODE = "BLOCKING_REQUIRES_RECHECK"
RECHECK_RESULT_REQUIRED_CODE = "RECHECK_RESULT_REQUIRED"
STALE_REVISION_CODE = "STALE_REVISION"
DECISION_CONFLICT_CODE = "DECISION_CONFLICT"
REVIEW_PROFILE_NOT_FOUND_CODE = "REVIEW_PROFILE_NOT_FOUND"

MAX_REASON_LENGTH = 1000
MAX_VALUE_LENGTH = reimport_diff.MAX_VALUE_LENGTH
MAX_UNIT_LENGTH = reimport_diff.MAX_UNIT_LENGTH
MAX_LOCATOR_LENGTH = reimport_diff.MAX_LOCATOR_LENGTH
MAX_ATTRIBUTE_CODE_LENGTH = reimport_diff.MAX_ATTRIBUTE_CODE_LENGTH

DEFAULT_QUEUE_LIMIT = 20
MAX_QUEUE_LIMIT = 100

# 与迁移 0022_evidence_review 保持一致；使用 IF NOT EXISTS，
# 迁移未执行时按需补建，应用先于迁移建表后迁移仍可重复执行。
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS review_profiles (
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 0,
        profile_status TEXT NOT NULL DEFAULT 'DRAFT'
            CHECK (profile_status IN ('DRAFT', 'INCOMPLETE', 'NEEDS_REVIEW', 'READY')),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (scope_id, product_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS review_decisions (
        decision_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        thread_id TEXT NOT NULL,
        issue_key TEXT NOT NULL,
        decision_key TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL,
        decision TEXT NOT NULL,
        candidate_id TEXT,
        corrected_value TEXT,
        corrected_unit TEXT,
        corrected_caliber TEXT,
        corrected_scope TEXT,
        applicable_sku_ids TEXT NOT NULL DEFAULT '[]',
        reason TEXT NOT NULL,
        evidence TEXT NOT NULL DEFAULT '[]',
        expected_revision INTEGER NOT NULL,
        result_revision INTEGER NOT NULL,
        issue_status TEXT NOT NULL,
        occurrence INTEGER NOT NULL,
        fact_id TEXT,
        actor TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, decision_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_review_decisions_product "
    "ON review_decisions (scope_id, product_id, created_at)",
    """
    CREATE TABLE IF NOT EXISTS review_facts (
        fact_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        revision INTEGER NOT NULL,
        field_code TEXT,
        attribute TEXT NOT NULL,
        caliber TEXT NOT NULL,
        scope TEXT NOT NULL,
        scope_key TEXT NOT NULL,
        applicable_sku_ids TEXT NOT NULL DEFAULT '[]',
        value TEXT NOT NULL,
        unit TEXT,
        status TEXT NOT NULL DEFAULT 'CONFIRMED'
            CHECK (status IN ('CONFIRMED', 'PENDING_REVIEW')),
        confirmed BOOLEAN NOT NULL DEFAULT FALSE,
        needs_recheck BOOLEAN NOT NULL DEFAULT FALSE,
        decision_id TEXT,
        evidence TEXT NOT NULL DEFAULT '[]',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, product_id, revision, attribute, caliber, scope_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_review_facts_product "
    "ON review_facts (scope_id, product_id, attribute, caliber, scope_key)",
    """
    CREATE TABLE IF NOT EXISTS review_issue_states (
        state_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        issue_key TEXT NOT NULL,
        occurrence INTEGER NOT NULL,
        thread_id TEXT NOT NULL,
        rule TEXT NOT NULL,
        category TEXT NOT NULL,
        level TEXT NOT NULL,
        blocking BOOLEAN NOT NULL DEFAULT FALSE,
        code TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'OPEN'
            CHECK (status IN ('OPEN', 'WAITING', 'RECHECK_REQUIRED', 'RESOLVED', 'DISMISSED')),
        reason TEXT,
        decision_id TEXT,
        payload TEXT NOT NULL DEFAULT '{}',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, product_id, issue_key, occurrence)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_review_issue_states_scope "
    "ON review_issue_states (scope_id, status, level, product_id, issue_key)",
    """
    CREATE TABLE IF NOT EXISTS review_resume_intents (
        intent_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        thread_id TEXT NOT NULL,
        decision_id TEXT NOT NULL,
        status TEXT NOT NULL
            CHECK (status IN ('PENDING', 'BLOCKED')),
        reason TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, decision_id, task_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_review_resume_intents_product "
    "ON review_resume_intents (scope_id, product_id, status)",
    """
    CREATE TABLE IF NOT EXISTS review_observations (
        observation_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        thread_id TEXT,
        attribute_code TEXT NOT NULL,
        field_code TEXT,
        caliber TEXT NOT NULL,
        scope TEXT NOT NULL,
        scope_key TEXT NOT NULL,
        applicable_sku_ids TEXT NOT NULL DEFAULT '[]',
        value TEXT NOT NULL,
        unit TEXT,
        status TEXT NOT NULL DEFAULT 'pending_review',
        conflicts_with TEXT,
        asset_id TEXT,
        locator TEXT,
        source TEXT NOT NULL DEFAULT 'reimport',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_review_observations_product "
    "ON review_observations (scope_id, product_id, status, created_at)",
)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False


class ReviewStoreError(RuntimeError):
    """核实存储不可用；调用方应返回通用错误，不泄漏细节。"""


class StaleRevisionError(RuntimeError):
    """档案修订号已变化：这一页的写入必须被拒绝，未提交内容由调用方原样回显。"""

    def __init__(self, current_revision: int) -> None:
        super().__init__("evidence review revision changed")
        self.current_revision = int(current_revision)


class DecisionConflictError(RuntimeError):
    """相同 decision_key 的请求体与首次提交不一致。"""


# --- 小工具 -------------------------------------------------------------


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    return None if value is None else str(value)


def _loads(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value or "null")
    except (TypeError, ValueError):
        return None


def _loads_dict(value: Any) -> dict[str, Any]:
    parsed = _loads(value)
    return parsed if isinstance(parsed, dict) else {}


def _loads_list(value: Any) -> list[Any]:
    parsed = _loads(value)
    return parsed if isinstance(parsed, list) else []


def _text(value: Any, limit: int) -> str:
    return str(value if value is not None else "").strip()[:limit]


def _reason(value: Any) -> str:
    return _text(value, MAX_REASON_LENGTH)


def _sku_ids(values: Any) -> list[str]:
    if not isinstance(values, (list, tuple, set)):
        return []
    return sorted({str(item).strip() for item in values if str(item).strip()})


def _scope_key(scope: str, sku_ids: list[str]) -> str:
    """适用范围键：同属性、同口径、同适用范围只有一个生效值。"""
    if scope == nc.SCOPE_PRODUCT:
        return "product"
    if scope in (nc.SCOPE_SKU, nc.SCOPE_SKU_SUBSET):
        return "sku:" + ",".join(sorted(set(sku_ids)))
    return "unknown"


def _field_code(attribute: str | None, caliber: str | None) -> str | None:
    if not attribute or not caliber:
        return None
    return conflict_analysis.FIELD_BY_MEANING.get((attribute, caliber))


def _evidence_id(candidate_id: str, evidence: dict[str, Any]) -> str:
    payload = _canonical_json(
        {
            "candidate_id": candidate_id,
            "source_kind": evidence.get("source_kind"),
            "asset_id": evidence.get("asset_id"),
            "image_id": evidence.get("image_id"),
            "locator": evidence.get("locator"),
            "region": evidence.get("region"),
            "quote": evidence.get("quote"),
        }
    )
    return "evd-" + _digest(payload.encode("utf-8"))[:16]


def _normalize_evidence(items: Any) -> list[dict[str, Any]]:
    """证据条目规范化；缺少图片坐标时保留 ``region=None``，不伪造框选位置。"""
    if not isinstance(items, (list, tuple)):
        return []
    normalized: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        locator = item.get("locator")
        region = item.get("region")
        normalized.append(
            {
                "source_kind": item.get("source_kind"),
                "asset_id": item.get("asset_id"),
                "image_id": item.get("image_id"),
                "locator": locator if isinstance(locator, dict) else None,
                "region": region if isinstance(region, dict) else None,
                "quote": item.get("quote"),
                "verified": item.get("verified"),
            }
        )
    return normalized


def _required_field_codes() -> list[str]:
    return [
        str(field["attribute_code"])
        for field in attributes.TEMPLATE_FIELDS
        if bool(field["required"])
    ]


# --- 存储表面 -----------------------------------------------------------

_PROFILE_COLUMNS = "scope_id, product_id, revision, profile_status, updated_at"
_DECISION_COLUMNS = (
    "decision_id, scope_id, product_id, thread_id, issue_key, decision_key, "
    "request_fingerprint, decision, candidate_id, corrected_value, corrected_unit, "
    "corrected_caliber, corrected_scope, applicable_sku_ids, reason, evidence, "
    "expected_revision, result_revision, issue_status, occurrence, fact_id, actor, "
    "created_at"
)
_FACT_COLUMNS = (
    "fact_id, scope_id, product_id, revision, field_code, attribute, caliber, scope, "
    "scope_key, applicable_sku_ids, value, unit, status, confirmed, needs_recheck, "
    "decision_id, evidence, created_at"
)
_ISSUE_STATE_COLUMNS = (
    "state_id, scope_id, product_id, issue_key, occurrence, thread_id, rule, category, "
    "level, blocking, code, status, reason, decision_id, payload, created_at, updated_at"
)
_INTENT_COLUMNS = (
    "intent_id, scope_id, product_id, task_id, thread_id, decision_id, status, reason, "
    "created_at"
)
_OBSERVATION_COLUMNS = (
    "observation_id, scope_id, product_id, thread_id, attribute_code, field_code, "
    "caliber, scope, scope_key, applicable_sku_ids, value, unit, status, conflicts_with, "
    "asset_id, locator, source, created_at"
)


def _profile_row(row: Any) -> dict[str, Any]:
    keys = _PROFILE_COLUMNS.split(", ")
    record = dict(zip(keys, row))
    record["revision"] = int(record["revision"])
    record["updated_at"] = _iso(record["updated_at"])
    return record


def _decision_row(row: Any) -> dict[str, Any]:
    keys = _DECISION_COLUMNS.split(", ")
    record = dict(zip(keys, row))
    record["applicable_sku_ids"] = _loads_list(record["applicable_sku_ids"])
    record["evidence"] = _loads_list(record["evidence"])
    record["expected_revision"] = int(record["expected_revision"])
    record["result_revision"] = int(record["result_revision"])
    record["occurrence"] = int(record["occurrence"])
    record["created_at"] = _iso(record["created_at"])
    return record


def _fact_row(row: Any) -> dict[str, Any]:
    keys = _FACT_COLUMNS.split(", ")
    record = dict(zip(keys, row))
    record["revision"] = int(record["revision"])
    record["applicable_sku_ids"] = _loads_list(record["applicable_sku_ids"])
    record["evidence"] = _loads_list(record["evidence"])
    record["confirmed"] = bool(record["confirmed"])
    record["needs_recheck"] = bool(record["needs_recheck"])
    record["created_at"] = _iso(record["created_at"])
    return record


def _issue_state_row(row: Any) -> dict[str, Any]:
    keys = _ISSUE_STATE_COLUMNS.split(", ")
    record = dict(zip(keys, row))
    record["occurrence"] = int(record["occurrence"])
    record["blocking"] = bool(record["blocking"])
    record["payload"] = _loads_dict(record["payload"])
    record["created_at"] = _iso(record["created_at"])
    record["updated_at"] = _iso(record["updated_at"])
    return record


def _intent_row(row: Any) -> dict[str, Any]:
    keys = _INTENT_COLUMNS.split(", ")
    record = dict(zip(keys, row))
    record["created_at"] = _iso(record["created_at"])
    return record


def _observation_row(row: Any) -> dict[str, Any]:
    keys = _OBSERVATION_COLUMNS.split(", ")
    record = dict(zip(keys, row))
    record["applicable_sku_ids"] = _loads_list(record["applicable_sku_ids"])
    record["created_at"] = _iso(record["created_at"])
    return record


class ReviewStore:
    """核实存储的读写表面。

    PostgreSQL 实现与内存替身实现同一组方法；服务层只依赖这一组方法。
    ``commit`` 是唯一的写入口：决定、事实修订、问题状态、待恢复意图与档案修订号
    在**同一个事务**里提交。
    """

    def ensure_profile(self, scope_id: str, product_id: str) -> dict[str, Any]:
        raise NotImplementedError

    def get_profile(self, scope_id: str, product_id: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def find_decision(self, scope_id: str, decision_key: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def list_decisions(
        self, scope_id: str, product_id: str | None = None
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def list_facts(
        self, scope_id: str, product_id: str | None = None
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def list_issue_states(
        self, scope_id: str, product_id: str | None = None
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def list_intents(
        self, scope_id: str, product_id: str | None = None
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def list_observations(
        self, scope_id: str, product_id: str | None = None
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError


class PostgresReviewStore(ReviewStore):
    """PostgreSQL 核实存储；表结构与迁移 0022 一致。

    ``commit`` 把整束写入放进**一个** ``engine.begin()`` 事务：任何一步失败整束回滚，
    不留半套；档案修订号用带 ``revision = :expected`` 条件的 ``UPDATE`` 做乐观并发，
    影响行数为 0 即判定为旧页写入冲突。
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
                raise ReviewStoreError("evidence review storage unavailable") from exc
            try:
                with engine.begin() as connection:
                    for statement in SCHEMA_STATEMENTS:
                        connection.execute(text(statement))
            except ReviewStoreError:
                raise
            except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
                raise ReviewStoreError("evidence review storage unavailable") from exc
            finally:
                engine.dispose()
            _SCHEMA_READY = True

    @contextmanager
    def _connection(self, *, write: bool) -> Iterator[Any]:
        self._prepare_schema()
        try:
            engine = create_database_engine()
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
            raise ReviewStoreError("evidence review storage unavailable") from exc
        try:
            if write:
                with engine.begin() as connection:
                    yield connection
            else:
                with engine.connect() as connection:
                    yield connection
        except (ReviewStoreError, StaleRevisionError, DecisionConflictError):
            raise
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
            raise ReviewStoreError("evidence review storage unavailable") from exc
        finally:
            engine.dispose()

    def _profile_in(self, connection: Any, scope_id: str, product_id: str) -> dict[str, Any] | None:
        row = connection.execute(
            text(
                f"SELECT {_PROFILE_COLUMNS} FROM review_profiles "
                "WHERE scope_id = :scope_id AND product_id = :product_id"
            ),
            {"scope_id": scope_id, "product_id": product_id},
        ).first()
        return None if row is None else _profile_row(row)

    def ensure_profile(self, scope_id: str, product_id: str) -> dict[str, Any]:
        with self._connection(write=True) as connection:
            connection.execute(
                text(
                    "INSERT INTO review_profiles (scope_id, product_id, revision, "
                    "profile_status) VALUES (:scope_id, :product_id, 0, :status) "
                    "ON CONFLICT (scope_id, product_id) DO NOTHING"
                ),
                {
                    "scope_id": scope_id,
                    "product_id": product_id,
                    "status": PROFILE_DRAFT,
                },
            )
            profile = self._profile_in(connection, scope_id, product_id)
        if profile is None:  # pragma: no cover - 上面已确保存在
            raise ReviewStoreError("evidence review storage unavailable")
        return profile

    def get_profile(self, scope_id: str, product_id: str) -> dict[str, Any] | None:
        with self._connection(write=False) as connection:
            return self._profile_in(connection, scope_id, product_id)

    def find_decision(self, scope_id: str, decision_key: str) -> dict[str, Any] | None:
        with self._connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {_DECISION_COLUMNS} FROM review_decisions "
                    "WHERE scope_id = :scope_id AND decision_key = :decision_key"
                ),
                {"scope_id": scope_id, "decision_key": decision_key},
            ).first()
        return None if row is None else _decision_row(row)

    def _list(
        self, table: str, columns: str, scope_id: str, product_id: str | None, order: str
    ) -> list[Any]:
        clause = "WHERE scope_id = :scope_id"
        params: dict[str, Any] = {"scope_id": scope_id}
        if product_id is not None:
            clause += " AND product_id = :product_id"
            params["product_id"] = product_id
        with self._connection(write=False) as connection:
            return connection.execute(
                text(f"SELECT {columns} FROM {table} {clause} ORDER BY {order}"),
                params,
            ).all()

    def list_decisions(
        self, scope_id: str, product_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._list(
            "review_decisions",
            _DECISION_COLUMNS,
            scope_id,
            product_id,
            "created_at, decision_id",
        )
        return [_decision_row(row) for row in rows]

    def list_facts(
        self, scope_id: str, product_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._list(
            "review_facts",
            _FACT_COLUMNS,
            scope_id,
            product_id,
            "revision, attribute, caliber, scope_key, fact_id",
        )
        return [_fact_row(row) for row in rows]

    def list_issue_states(
        self, scope_id: str, product_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._list(
            "review_issue_states",
            _ISSUE_STATE_COLUMNS,
            scope_id,
            product_id,
            "product_id, issue_key, occurrence",
        )
        return [_issue_state_row(row) for row in rows]

    def list_intents(
        self, scope_id: str, product_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._list(
            "review_resume_intents",
            _INTENT_COLUMNS,
            scope_id,
            product_id,
            "created_at, intent_id",
        )
        return [_intent_row(row) for row in rows]

    def list_observations(
        self, scope_id: str, product_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._list(
            "review_observations",
            _OBSERVATION_COLUMNS,
            scope_id,
            product_id,
            "created_at, observation_id",
        )
        return [_observation_row(row) for row in rows]

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        profile = bundle.get("profile")
        with self._connection(write=True) as connection:
            # 1. 幂等：同一 decision_key 已生效过就不再产生第二条修订。
            replayed: dict[str, Any] | None = None
            for row in bundle.get("decisions") or []:
                existing = connection.execute(
                    text(
                        f"SELECT {_DECISION_COLUMNS} FROM review_decisions "
                        "WHERE scope_id = :scope_id AND decision_key = :decision_key"
                    ),
                    {
                        "scope_id": row["scope_id"],
                        "decision_key": row["decision_key"],
                    },
                ).first()
                if existing is not None:
                    replayed = _decision_row(existing)
                    break
            if replayed is not None:
                if replayed["request_fingerprint"] != bundle["request_fingerprint"]:
                    raise DecisionConflictError("decision payload changed")
                return {"replayed": replayed, "profile": None, "revision": replayed["result_revision"]}

            # 2. 乐观并发：只有修订号仍等于预期时才推进，0 行即旧页冲突。
            if profile is not None:
                result = connection.execute(
                    text(
                        "UPDATE review_profiles SET revision = revision + 1, "
                        "profile_status = :profile_status, updated_at = now() "
                        "WHERE scope_id = :scope_id AND product_id = :product_id "
                        "AND revision = :expected_revision"
                    ),
                    {
                        "scope_id": profile["scope_id"],
                        "product_id": profile["product_id"],
                        "profile_status": profile["profile_status"],
                        "expected_revision": int(profile["expected_revision"]),
                    },
                )
                if not getattr(result, "rowcount", 0):
                    current = self._profile_in(
                        connection, profile["scope_id"], profile["product_id"]
                    )
                    raise StaleRevisionError(
                        int(current["revision"]) if current else int(profile["expected_revision"]) + 1
                    )

            # 3. 已确认事实只标记待复核，取值与状态永不被覆盖。
            for update in bundle.get("fact_updates") or []:
                connection.execute(
                    text(
                        "UPDATE review_facts SET needs_recheck = :needs_recheck "
                        "WHERE fact_id = :fact_id AND scope_id = :scope_id"
                    ),
                    {
                        "fact_id": update["fact_id"],
                        "scope_id": update["scope_id"],
                        "needs_recheck": bool(update["needs_recheck"]),
                    },
                )

            # 4. 问题状态：同一次出现原地更新，复发时新开一次出现。
            for row in bundle.get("issue_states") or []:
                connection.execute(
                    text(
                        "INSERT INTO review_issue_states (state_id, scope_id, product_id, "
                        "issue_key, occurrence, thread_id, rule, category, level, blocking, "
                        "code, status, reason, decision_id, payload) "
                        "VALUES (:state_id, :scope_id, :product_id, :issue_key, :occurrence, "
                        ":thread_id, :rule, :category, :level, :blocking, :code, :status, "
                        ":reason, :decision_id, :payload) "
                        "ON CONFLICT (scope_id, product_id, issue_key, occurrence) DO UPDATE SET "
                        "thread_id = EXCLUDED.thread_id, rule = EXCLUDED.rule, "
                        "category = EXCLUDED.category, level = EXCLUDED.level, "
                        "blocking = EXCLUDED.blocking, code = EXCLUDED.code, "
                        "status = EXCLUDED.status, reason = EXCLUDED.reason, "
                        "decision_id = EXCLUDED.decision_id, payload = EXCLUDED.payload, "
                        "updated_at = now()"
                    ),
                    {
                        "state_id": row["state_id"],
                        "scope_id": row["scope_id"],
                        "product_id": row["product_id"],
                        "issue_key": row["issue_key"],
                        "occurrence": int(row["occurrence"]),
                        "thread_id": row["thread_id"],
                        "rule": row["rule"],
                        "category": row["category"],
                        "level": row["level"],
                        "blocking": bool(row["blocking"]),
                        "code": row["code"],
                        "status": row["status"],
                        "reason": row.get("reason"),
                        "decision_id": row.get("decision_id"),
                        "payload": _canonical_json(row.get("payload") or {}),
                    },
                )

            # 5. 事实修订：只有人工采纳与修正会写入，confirmed 只在这里为真。
            for row in bundle.get("facts") or []:
                connection.execute(
                    text(
                        "INSERT INTO review_facts (fact_id, scope_id, product_id, revision, "
                        "field_code, attribute, caliber, scope, scope_key, applicable_sku_ids, "
                        "value, unit, status, confirmed, needs_recheck, decision_id, evidence) "
                        "VALUES (:fact_id, :scope_id, :product_id, :revision, :field_code, "
                        ":attribute, :caliber, :scope, :scope_key, :applicable_sku_ids, :value, "
                        ":unit, :status, :confirmed, :needs_recheck, :decision_id, :evidence)"
                    ),
                    {
                        "fact_id": row["fact_id"],
                        "scope_id": row["scope_id"],
                        "product_id": row["product_id"],
                        "revision": int(row["revision"]),
                        "field_code": row.get("field_code"),
                        "attribute": row["attribute"],
                        "caliber": row["caliber"],
                        "scope": row["scope"],
                        "scope_key": row["scope_key"],
                        "applicable_sku_ids": _canonical_json(row["applicable_sku_ids"]),
                        "value": row["value"],
                        "unit": row.get("unit"),
                        "status": row["status"],
                        "confirmed": bool(row["confirmed"]),
                        "needs_recheck": bool(row.get("needs_recheck")),
                        "decision_id": row.get("decision_id"),
                        "evidence": _canonical_json(row["evidence"]),
                    },
                )

            # 6. 决定记录（审核记录）。
            for row in bundle.get("decisions") or []:
                connection.execute(
                    text(
                        "INSERT INTO review_decisions (decision_id, scope_id, product_id, "
                        "thread_id, issue_key, decision_key, request_fingerprint, decision, "
                        "candidate_id, corrected_value, corrected_unit, corrected_caliber, "
                        "corrected_scope, applicable_sku_ids, reason, evidence, "
                        "expected_revision, result_revision, issue_status, occurrence, "
                        "fact_id, actor) "
                        "VALUES (:decision_id, :scope_id, :product_id, :thread_id, "
                        ":issue_key, :decision_key, :request_fingerprint, :decision, "
                        ":candidate_id, :corrected_value, :corrected_unit, :corrected_caliber, "
                        ":corrected_scope, :applicable_sku_ids, :reason, :evidence, "
                        ":expected_revision, :result_revision, :issue_status, :occurrence, "
                        ":fact_id, :actor)"
                    ),
                    {
                        "decision_id": row["decision_id"],
                        "scope_id": row["scope_id"],
                        "product_id": row["product_id"],
                        "thread_id": row["thread_id"],
                        "issue_key": row["issue_key"],
                        "decision_key": row["decision_key"],
                        "request_fingerprint": row["request_fingerprint"],
                        "decision": row["decision"],
                        "candidate_id": row.get("candidate_id"),
                        "corrected_value": row.get("corrected_value"),
                        "corrected_unit": row.get("corrected_unit"),
                        "corrected_caliber": row.get("corrected_caliber"),
                        "corrected_scope": row.get("corrected_scope"),
                        "applicable_sku_ids": _canonical_json(row["applicable_sku_ids"]),
                        "reason": row["reason"],
                        "evidence": _canonical_json(row["evidence"]),
                        "expected_revision": int(row["expected_revision"]),
                        "result_revision": int(row["result_revision"]),
                        "issue_status": row["issue_status"],
                        "occurrence": int(row["occurrence"]),
                        "fact_id": row.get("fact_id"),
                        "actor": row["actor"],
                    },
                )

            # 7. 待恢复意图。
            for row in bundle.get("intents") or []:
                connection.execute(
                    text(
                        "INSERT INTO review_resume_intents (intent_id, scope_id, product_id, "
                        "task_id, thread_id, decision_id, status, reason) "
                        "VALUES (:intent_id, :scope_id, :product_id, :task_id, :thread_id, "
                        ":decision_id, :status, :reason) "
                        "ON CONFLICT (scope_id, decision_id, task_id) DO NOTHING"
                    ),
                    {
                        "intent_id": row["intent_id"],
                        "scope_id": row["scope_id"],
                        "product_id": row["product_id"],
                        "task_id": row["task_id"],
                        "thread_id": row["thread_id"],
                        "decision_id": row["decision_id"],
                        "status": row["status"],
                        "reason": row.get("reason"),
                    },
                )

            # 8. 新证据观测：只追加，永不覆盖既有观测。
            for row in bundle.get("observations") or []:
                connection.execute(
                    text(
                        "INSERT INTO review_observations (observation_id, scope_id, "
                        "product_id, thread_id, attribute_code, field_code, caliber, scope, "
                        "scope_key, applicable_sku_ids, value, unit, status, conflicts_with, "
                        "asset_id, locator, source) "
                        "VALUES (:observation_id, :scope_id, :product_id, :thread_id, "
                        ":attribute_code, :field_code, :caliber, :scope, :scope_key, "
                        ":applicable_sku_ids, :value, :unit, :status, :conflicts_with, "
                        ":asset_id, :locator, :source)"
                    ),
                    {
                        "observation_id": row["observation_id"],
                        "scope_id": row["scope_id"],
                        "product_id": row["product_id"],
                        "thread_id": row.get("thread_id"),
                        "attribute_code": row["attribute_code"],
                        "field_code": row.get("field_code"),
                        "caliber": row["caliber"],
                        "scope": row["scope"],
                        "scope_key": row["scope_key"],
                        "applicable_sku_ids": _canonical_json(row["applicable_sku_ids"]),
                        "value": row["value"],
                        "unit": row.get("unit"),
                        "status": row["status"],
                        "conflicts_with": row.get("conflicts_with"),
                        "asset_id": row.get("asset_id"),
                        "locator": row.get("locator"),
                        "source": row.get("source") or "reimport",
                    },
                )

            stored_profile = (
                self._profile_in(connection, profile["scope_id"], profile["product_id"])
                if profile is not None
                else None
            )
        revision = (
            int(stored_profile["revision"])
            if stored_profile is not None
            else int(profile["expected_revision"]) + 1
            if profile is not None
            else 0
        )
        return {"replayed": None, "profile": stored_profile, "revision": revision}


class InMemoryReviewStore(ReviewStore):
    """内存替身：语义与 PostgreSQL 实现逐条对应，供契约测试注入。

    ``commit`` 先整体校验（幂等与修订号）再整体落库：任何一步不满足都不产生半套写入。
    生产路径只使用 ``PostgresReviewStore``；本实现不替代落库。
    """

    def __init__(self) -> None:
        self.profiles: dict[tuple[str, str], dict[str, Any]] = {}
        self.decisions: dict[tuple[str, str], dict[str, Any]] = {}
        self.facts: dict[str, dict[str, Any]] = {}
        self.issue_states: dict[tuple[str, str, str, int], dict[str, Any]] = {}
        self.intents: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.observations: dict[str, dict[str, Any]] = {}

    def ensure_profile(self, scope_id: str, product_id: str) -> dict[str, Any]:
        key = (scope_id, product_id)
        if key not in self.profiles:
            self.profiles[key] = {
                "scope_id": scope_id,
                "product_id": product_id,
                "revision": 0,
                "profile_status": PROFILE_DRAFT,
                "updated_at": _iso(_now()),
            }
        return dict(self.profiles[key])

    def get_profile(self, scope_id: str, product_id: str) -> dict[str, Any] | None:
        found = self.profiles.get((scope_id, product_id))
        return None if found is None else dict(found)

    def find_decision(self, scope_id: str, decision_key: str) -> dict[str, Any] | None:
        found = self.decisions.get((scope_id, decision_key))
        return None if found is None else dict(found)

    @staticmethod
    def _scoped(rows: list[dict[str, Any]], scope_id: str, product_id: str | None) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in rows
            if row["scope_id"] == scope_id
            and (product_id is None or row["product_id"] == product_id)
        ]

    def list_decisions(
        self, scope_id: str, product_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._scoped(list(self.decisions.values()), scope_id, product_id)
        rows.sort(key=lambda row: (row["created_at"] or "", row["decision_id"]))
        return rows

    def list_facts(
        self, scope_id: str, product_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._scoped(list(self.facts.values()), scope_id, product_id)
        rows.sort(
            key=lambda row: (
                row["revision"],
                row["attribute"],
                row["caliber"],
                row["scope_key"],
                row["fact_id"],
            )
        )
        return rows

    def list_issue_states(
        self, scope_id: str, product_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._scoped(list(self.issue_states.values()), scope_id, product_id)
        rows.sort(
            key=lambda row: (row["product_id"], row["issue_key"], row["occurrence"])
        )
        return rows

    def list_intents(
        self, scope_id: str, product_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._scoped(list(self.intents.values()), scope_id, product_id)
        rows.sort(key=lambda row: (row["created_at"] or "", row["intent_id"]))
        return rows

    def list_observations(
        self, scope_id: str, product_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._scoped(list(self.observations.values()), scope_id, product_id)
        rows.sort(key=lambda row: (row["created_at"] or "", row["observation_id"]))
        return rows

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        # 1. 幂等：先整体校验，任何一条决定已生效就整束不写。
        for row in bundle.get("decisions") or []:
            existing = self.decisions.get((row["scope_id"], row["decision_key"]))
            if existing is not None:
                if existing["request_fingerprint"] != bundle["request_fingerprint"]:
                    raise DecisionConflictError("decision payload changed")
                return {
                    "replayed": dict(existing),
                    "profile": None,
                    "revision": int(existing["result_revision"]),
                }

        profile = bundle.get("profile")
        revision = 0
        if profile is not None:
            key = (profile["scope_id"], profile["product_id"])
            current = self.profiles.get(key)
            if current is None:
                current = self.ensure_profile(profile["scope_id"], profile["product_id"])
                self.profiles[key] = current
            if int(current["revision"]) != int(profile["expected_revision"]):
                raise StaleRevisionError(int(current["revision"]))
            revision = int(current["revision"]) + 1

        # 2. 全部校验通过后才开始落库：内存替身同样不留半套。
        if profile is not None:
            self.profiles[(profile["scope_id"], profile["product_id"])] = {
                "scope_id": profile["scope_id"],
                "product_id": profile["product_id"],
                "revision": revision,
                "profile_status": profile["profile_status"],
                "updated_at": _iso(_now()),
            }

        for update in bundle.get("fact_updates") or []:
            fact = self.facts.get(update["fact_id"])
            if fact is not None and fact["scope_id"] == update["scope_id"]:
                fact["needs_recheck"] = bool(update["needs_recheck"])

        for row in bundle.get("issue_states") or []:
            key = (
                row["scope_id"],
                row["product_id"],
                row["issue_key"],
                int(row["occurrence"]),
            )
            existing = self.issue_states.get(key)
            self.issue_states[key] = {
                "state_id": row["state_id"],
                "scope_id": row["scope_id"],
                "product_id": row["product_id"],
                "issue_key": row["issue_key"],
                "occurrence": int(row["occurrence"]),
                "thread_id": row["thread_id"],
                "rule": row["rule"],
                "category": row["category"],
                "level": row["level"],
                "blocking": bool(row["blocking"]),
                "code": row["code"],
                "status": row["status"],
                "reason": row.get("reason"),
                "decision_id": row.get("decision_id"),
                "payload": dict(row.get("payload") or {}),
                "created_at": (existing or {}).get("created_at") or _iso(_now()),
                "updated_at": _iso(_now()),
            }

        for row in bundle.get("facts") or []:
            self.facts[row["fact_id"]] = {
                "fact_id": row["fact_id"],
                "scope_id": row["scope_id"],
                "product_id": row["product_id"],
                "revision": int(row["revision"]),
                "field_code": row.get("field_code"),
                "attribute": row["attribute"],
                "caliber": row["caliber"],
                "scope": row["scope"],
                "scope_key": row["scope_key"],
                "applicable_sku_ids": list(row["applicable_sku_ids"]),
                "value": row["value"],
                "unit": row.get("unit"),
                "status": row["status"],
                "confirmed": bool(row["confirmed"]),
                "needs_recheck": bool(row.get("needs_recheck")),
                "decision_id": row.get("decision_id"),
                "evidence": list(row["evidence"]),
                "created_at": _iso(_now()),
            }

        for row in bundle.get("decisions") or []:
            self.decisions[(row["scope_id"], row["decision_key"])] = {
                "decision_id": row["decision_id"],
                "scope_id": row["scope_id"],
                "product_id": row["product_id"],
                "thread_id": row["thread_id"],
                "issue_key": row["issue_key"],
                "decision_key": row["decision_key"],
                "request_fingerprint": row["request_fingerprint"],
                "decision": row["decision"],
                "candidate_id": row.get("candidate_id"),
                "corrected_value": row.get("corrected_value"),
                "corrected_unit": row.get("corrected_unit"),
                "corrected_caliber": row.get("corrected_caliber"),
                "corrected_scope": row.get("corrected_scope"),
                "applicable_sku_ids": list(row["applicable_sku_ids"]),
                "reason": row["reason"],
                "evidence": list(row["evidence"]),
                "expected_revision": int(row["expected_revision"]),
                "result_revision": int(row["result_revision"]),
                "issue_status": row["issue_status"],
                "occurrence": int(row["occurrence"]),
                "fact_id": row.get("fact_id"),
                "actor": row["actor"],
                "created_at": _iso(_now()),
            }

        for row in bundle.get("intents") or []:
            key = (row["scope_id"], row["decision_id"], row["task_id"])
            if key in self.intents:
                continue
            self.intents[key] = {
                "intent_id": row["intent_id"],
                "scope_id": row["scope_id"],
                "product_id": row["product_id"],
                "task_id": row["task_id"],
                "thread_id": row["thread_id"],
                "decision_id": row["decision_id"],
                "status": row["status"],
                "reason": row.get("reason"),
                "created_at": _iso(_now()),
            }

        for row in bundle.get("observations") or []:
            self.observations[row["observation_id"]] = {
                "observation_id": row["observation_id"],
                "scope_id": row["scope_id"],
                "product_id": row["product_id"],
                "thread_id": row.get("thread_id"),
                "attribute_code": row["attribute_code"],
                "field_code": row.get("field_code"),
                "caliber": row["caliber"],
                "scope": row["scope"],
                "scope_key": row["scope_key"],
                "applicable_sku_ids": list(row["applicable_sku_ids"]),
                "value": row["value"],
                "unit": row.get("unit"),
                "status": row["status"],
                "conflicts_with": row.get("conflicts_with"),
                "asset_id": row.get("asset_id"),
                "locator": row.get("locator"),
                "source": row.get("source") or "reimport",
                "created_at": _iso(_now()),
            }

        stored = (
            dict(self.profiles[(profile["scope_id"], profile["product_id"])])
            if profile is not None
            else None
        )
        return {"replayed": None, "profile": stored, "revision": revision}


_STORE: ReviewStore | None = None


def bind_store(store: ReviewStore | None) -> None:
    """绑定核实存储；``None`` 恢复默认的 PostgreSQL 实现。"""
    global _STORE
    _STORE = store


def _resolve_store() -> ReviewStore:
    return _STORE if _STORE is not None else PostgresReviewStore()


# --- 结果 ---------------------------------------------------------------


@dataclass(frozen=True)
class ReviewOutcome:
    """一次核实请求的完整结果：HTTP 状态码、响应体与是否成功。"""

    status_code: int
    body: dict[str, Any]
    succeeded: bool


def _error(code: str, message: str, **extra: Any) -> ReviewOutcome:
    body: dict[str, Any] = {"code": code, "message": message}
    body.update(extra)
    return ReviewOutcome(422, body, False)


def _guarantees(facts_confirmed: bool) -> dict[str, Any]:
    """结构性保证：确认只能由人完成；刊登与导出批准永远不由本模块产生。"""
    return {
        "auto_confirm": AUTO_CONFIRM,
        "human_only": HUMAN_ONLY,
        "facts_confirmed": bool(facts_confirmed),
        "listing_approved": False,
        "approved_for_export": False,
        "scope_expansion": "none",
        "machine_may_confirm": False,
    }


# --- 读取与派生 ---------------------------------------------------------


def _latest_states(states: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    """每个（商品、issue_key）取最后一次出现；历史出现保留在原列表里。"""
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for row in states:
        key = (row["product_id"], row["issue_key"])
        current = latest.get(key)
        if current is None or int(row["occurrence"]) > int(current["occurrence"]):
            latest[key] = row
    return latest


def _history(states: list[dict[str, Any]], product_id: str, issue_key: str) -> list[dict[str, Any]]:
    rows = [
        row
        for row in states
        if row["product_id"] == product_id and row["issue_key"] == issue_key
    ]
    rows.sort(key=lambda row: int(row["occurrence"]))
    return [
        {
            "occurrence": int(row["occurrence"]),
            "status": row["status"],
            "status_label": ISSUE_STATUS_LABELS.get(row["status"], row["status"]),
            "reason": row["reason"],
            "decision_id": row["decision_id"],
            "thread_id": row["thread_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        for row in rows
    ]


def _counts(
    states: list[dict[str, Any]],
    facts: list[dict[str, Any]],
    observations: list[dict[str, Any]],
) -> dict[str, int]:
    latest = list(_latest_states(states).values())
    open_rows = [row for row in latest if row["status"] not in RESOLVED_STATUSES]
    return {
        "open": len(open_rows),
        "waiting": sum(1 for row in latest if row["status"] == ISSUE_WAITING),
        "recheck_required": sum(
            1 for row in latest if row["status"] == ISSUE_RECHECK_REQUIRED
        ),
        "resolved": sum(1 for row in latest if row["status"] == ISSUE_RESOLVED),
        "dismissed": sum(1 for row in latest if row["status"] == ISSUE_DISMISSED),
        "blocking_open": sum(1 for row in open_rows if row["blocking"]),
        "warning_open": sum(
            1 for row in open_rows if row["level"] == conflict_analysis.LEVEL_WARNING
        ),
        "advisory_open": sum(
            1 for row in open_rows if row["level"] == conflict_analysis.LEVEL_ADVISORY
        ),
        "confirmed_facts": sum(1 for row in facts if row["confirmed"]),
        "facts_needing_recheck": sum(1 for row in facts if row["needs_recheck"]),
        "pending_observations": sum(
            1 for row in observations if row["status"] == OBS_STATUS_PENDING_REVIEW
        ),
    }


def _profile_status(
    counts: dict[str, int],
    facts: list[dict[str, Any]],
    decisions: list[dict[str, Any]],
) -> str:
    if not decisions:
        return PROFILE_DRAFT
    if (
        counts["blocking_open"]
        or counts["pending_observations"]
        or counts["facts_needing_recheck"]
    ):
        return PROFILE_NEEDS_REVIEW
    covered = {
        str(row["field_code"])
        for row in facts
        if row["confirmed"] and row.get("field_code")
    }
    missing = [code for code in _required_field_codes() if code not in covered]
    if missing:
        return PROFILE_INCOMPLETE
    return PROFILE_READY


def _state_view(row: dict[str, Any]) -> dict[str, Any]:
    payload = dict(row.get("payload") or {})
    return {
        "state_id": row["state_id"],
        "scope_id": row["scope_id"],
        "product_id": row["product_id"],
        "issue_key": row["issue_key"],
        "occurrence": int(row["occurrence"]),
        "thread_id": row["thread_id"],
        "rule": row["rule"],
        "category": row["category"],
        "category_label": conflict_analysis.CATEGORY_LABELS.get(
            row["category"], row["category"]
        ),
        "level": row["level"],
        "level_label": conflict_analysis.LEVEL_LABELS.get(row["level"], row["level"]),
        "blocking": bool(row["blocking"]),
        "code": row["code"],
        "status": row["status"],
        "status_label": ISSUE_STATUS_LABELS.get(row["status"], row["status"]),
        "resolved": row["status"] in RESOLVED_STATUSES,
        "reason": row["reason"],
        "decision_id": row["decision_id"],
        "attribute": payload.get("attribute"),
        "attribute_label": payload.get("attribute_label"),
        "caliber": payload.get("caliber"),
        "caliber_label": payload.get("caliber_label"),
        "issue_reason": payload.get("reason"),
        "remediation": payload.get("remediation"),
        "recheck": payload.get("recheck"),
        "candidate_ids": list(payload.get("candidate_ids") or []),
        "related_sku_ids": list(payload.get("related_sku_ids") or []),
        "locate": payload.get("locate") or {},
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _fact_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "fact_id": row["fact_id"],
        "scope_id": row["scope_id"],
        "product_id": row["product_id"],
        "revision": int(row["revision"]),
        "field_code": row.get("field_code"),
        "attribute": row["attribute"],
        "caliber": row["caliber"],
        "caliber_label": nc.CALIBER_LABELS.get(row["caliber"], row["caliber"]),
        "scope": row["scope"],
        "scope_label": nc.SCOPE_LABELS.get(row["scope"], row["scope"]),
        "scope_key": row["scope_key"],
        "applicable_sku_ids": list(row["applicable_sku_ids"]),
        "value": row["value"],
        "unit": row["unit"],
        "status": row["status"],
        "confirmed": bool(row["confirmed"]),
        "needs_recheck": bool(row["needs_recheck"]),
        "decision_id": row["decision_id"],
        "evidence": list(row["evidence"]),
        "created_at": row["created_at"],
    }


def _observation_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "observation_id": row["observation_id"],
        "scope_id": row["scope_id"],
        "product_id": row["product_id"],
        "thread_id": row["thread_id"],
        "attribute_code": row["attribute_code"],
        "field_code": row.get("field_code"),
        "caliber": row["caliber"],
        "caliber_label": nc.CALIBER_LABELS.get(row["caliber"], row["caliber"]),
        "scope": row["scope"],
        "scope_key": row["scope_key"],
        "applicable_sku_ids": list(row["applicable_sku_ids"]),
        "value": row["value"],
        "unit": row["unit"],
        "status": row["status"],
        "conflicts_with": row["conflicts_with"],
        "asset_id": row["asset_id"],
        "locator": row["locator"],
        "source": row["source"],
        "created_at": row["created_at"],
    }


def _intent_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "intent_id": row["intent_id"],
        "scope_id": row["scope_id"],
        "product_id": row["product_id"],
        "task_id": row["task_id"],
        "thread_id": row["thread_id"],
        "decision_id": row["decision_id"],
        "status": row["status"],
        "reason": row["reason"],
        "created_at": row["created_at"],
    }


def _filters(level: Any, category: Any, product_id: Any, status: Any) -> dict[str, Any]:
    return {
        "level": _text(level, 40) or None,
        "category": _text(category, 60) or None,
        "product_id": _text(product_id, 80) or None,
        "status": _text(status, 40) or None,
    }


def _queue_items(
    states: list[dict[str, Any]],
    filters: dict[str, Any],
    *,
    exclude: tuple[str, str] | None = None,
) -> list[dict[str, Any]]:
    """按级别、类型、商品与状态筛选待审列表；排序稳定，筛选条件原样保留。"""
    latest = _latest_states(states)
    items: list[dict[str, Any]] = []
    for row in latest.values():
        if exclude is not None and (row["product_id"], row["issue_key"]) == exclude:
            continue
        if filters["level"] and row["level"] != filters["level"]:
            continue
        if filters["category"] and row["category"] != filters["category"]:
            continue
        if filters["product_id"] and row["product_id"] != filters["product_id"]:
            continue
        if filters["status"] and row["status"] != filters["status"]:
            continue
        items.append(_state_view(row))
    items.sort(
        key=lambda item: (
            conflict_analysis.LEVEL_ORDER.get(item["level"], 9),
            item["product_id"],
            item["issue_key"],
            item["occurrence"],
        )
    )
    return items


def build_queue(
    *,
    scope_id: str,
    level: Any = None,
    category: Any = None,
    product_id: Any = None,
    status: Any = None,
    cursor: Any = None,
    limit: Any = DEFAULT_QUEUE_LIMIT,
    store: ReviewStore | None = None,
) -> ReviewOutcome:
    """待审列表（P08）：按阻断级别、商品及问题类型筛选，处理后保留筛选并定位下一项。"""
    active_store = store if store is not None else _resolve_store()
    filters = _filters(level, category, product_id, status)
    states = active_store.list_issue_states(scope_id)
    facts = active_store.list_facts(scope_id)
    observations = active_store.list_observations(scope_id)
    items = _queue_items(states, filters)

    try:
        size = int(limit)
    except (TypeError, ValueError):
        size = DEFAULT_QUEUE_LIMIT
    size = max(1, min(size, MAX_QUEUE_LIMIT))
    start = 0
    raw_cursor = _text(cursor, 200)
    if raw_cursor:
        try:
            start = max(0, int(raw_cursor))
        except (TypeError, ValueError):
            start = 0
    page = items[start : start + size]
    next_cursor = str(start + size) if start + size < len(items) else None

    counts = _counts(states, facts, observations)
    return ReviewOutcome(
        200,
        {
            "review_version": REVIEW_VERSION,
            "capability": CAPABILITY,
            "mode": REVIEW_MODE,
            "scope_id": scope_id,
            "filters": filters,
            "items": page,
            "total": len(items),
            "next_cursor": next_cursor,
            "counts": counts,
            "levels": [
                {"level": level_key, "label": conflict_analysis.LEVEL_LABELS[level_key]}
                for level_key in (
                    conflict_analysis.LEVEL_BLOCKING,
                    conflict_analysis.LEVEL_WARNING,
                    conflict_analysis.LEVEL_ADVISORY,
                )
            ],
            "categories": [
                {"category": key, "label": label}
                for key, label in sorted(conflict_analysis.CATEGORY_LABELS.items())
            ],
            "statuses": [
                {"status": key, "label": ISSUE_STATUS_LABELS[key]}
                for key in VALID_ISSUE_STATUSES
            ],
            "guarantees": _guarantees(False),
        },
        True,
    )


def _candidate_view(candidate: dict[str, Any], role: str) -> dict[str, Any]:
    return {
        "candidate_id": candidate["candidate_id"],
        "kind": candidate.get("kind"),
        "attribute": candidate["attribute"],
        "label": candidate.get("label"),
        "caliber": candidate["caliber"],
        "caliber_label": candidate.get("caliber_label"),
        "value": candidate["value"],
        "unit": candidate.get("unit"),
        "scope": candidate["scope"],
        "scope_label": candidate.get("scope_label"),
        "applicable_sku_ids": list(candidate.get("applicable_sku_ids") or []),
        "evidence_count": candidate.get("evidence_count"),
        "source": candidate.get("source"),
        # 机器产物永远不是已确认事实；确认状态只来自 review_facts。
        "confirmed": False,
        "role": role,
    }


def _evidence_column(
    candidates: list[dict[str, Any]], focus_id: str | None
) -> list[dict[str, Any]]:
    """证据栏：选定规格的证据标 focus，其他规格的证据标 contrast。"""
    entries: list[dict[str, Any]] = []
    for candidate in candidates:
        role = "focus" if candidate["candidate_id"] == focus_id else "contrast"
        for evidence in candidate.get("evidence") or []:
            if not isinstance(evidence, dict):
                continue
            region = evidence.get("region")
            locator = evidence.get("locator")
            entries.append(
                {
                    "evidence_id": _evidence_id(candidate["candidate_id"], evidence),
                    "candidate_id": candidate["candidate_id"],
                    "role": role,
                    "source_kind": evidence.get("source_kind"),
                    "asset_id": evidence.get("asset_id"),
                    "image_id": evidence.get("image_id"),
                    "locator": locator if isinstance(locator, dict) else None,
                    "region": region if isinstance(region, dict) else None,
                    # 缺少图片坐标时只显示原图与证据文字，不伪造框选位置。
                    "region_available": isinstance(region, dict),
                    "quote": evidence.get("quote"),
                    "verified": evidence.get("verified"),
                }
            )
    entries.sort(key=lambda item: (item["role"] != "focus", item["evidence_id"]))
    return entries


def build_workspace(
    *,
    scope_id: str,
    product_id: str,
    thread_id: str,
    issue_key: Any = None,
    candidate_id: Any = None,
    level: Any = None,
    category: Any = None,
    status: Any = None,
    store: ReviewStore | None = None,
    workflow_store: Any | None = None,
) -> ReviewOutcome:
    """证据工作区（P09）：左栏证据、中栏候选、右栏问题与可执行操作。"""
    active_store = store if store is not None else _resolve_store()
    snapshot = understanding_workflow.get_thread_snapshot(
        scope_id=scope_id,
        product_id=product_id,
        thread_id=thread_id,
        store=workflow_store,
    )
    if snapshot is None:
        return ReviewOutcome(
            404,
            {
                "code": understanding_workflow.THREAD_NOT_FOUND_CODE,
                "message": "指定的工作流线程不存在",
            },
            False,
        )

    candidates = [item for item in snapshot.get("candidates") or []]
    issues = [item for item in snapshot.get("issues") or []]
    states = active_store.list_issue_states(scope_id, product_id)
    facts = active_store.list_facts(scope_id, product_id)
    observations = active_store.list_observations(scope_id, product_id)
    decisions = active_store.list_decisions(scope_id, product_id)
    intents = active_store.list_intents(scope_id, product_id)
    profile = active_store.get_profile(scope_id, product_id) or active_store.ensure_profile(
        scope_id, product_id
    )

    wanted_issue = _text(issue_key, 200) or None
    wanted_candidate = _text(candidate_id, 200) or None
    issue_view = next(
        (item for item in issues if item.get("issue_key") == wanted_issue), None
    )
    if wanted_issue and issue_view is None:
        return ReviewOutcome(
            404,
            {"code": ISSUE_NOT_FOUND_CODE, "message": "指定的问题不在本次线程中"},
            False,
        )

    focus_id = wanted_candidate
    if focus_id is None and issue_view is not None:
        focus_ids = list(issue_view.get("candidate_ids") or [])
        focus_id = focus_ids[0] if focus_ids else None
    focus = next(
        (item for item in candidates if item.get("candidate_id") == focus_id), None
    )
    if focus_id and focus is None:
        return ReviewOutcome(
            404,
            {"code": CANDIDATE_NOT_FOUND_CODE, "message": "指定的候选不在本次线程中"},
            False,
        )

    contrast = [
        item
        for item in candidates
        if focus is not None
        and item.get("candidate_id") != focus["candidate_id"]
        and item.get("attribute") == focus.get("attribute")
    ]
    ordered = ([focus] if focus is not None else []) + contrast + [
        item
        for item in candidates
        if focus is None or item.get("candidate_id") != focus.get("candidate_id")
    ]
    seen: set[str] = set()
    candidate_column: list[dict[str, Any]] = []
    for item in ordered:
        cid = str(item.get("candidate_id"))
        if cid in seen:
            continue
        seen.add(cid)
        role = "focus" if focus is not None and cid == focus["candidate_id"] else "contrast"
        candidate_column.append(_candidate_view(item, role))

    filters = _filters(level, category, product_id, status)
    issue_column = _queue_items(states, filters)
    latest = _latest_states(states)
    issue_states = [
        dict(_state_view(row), history=_history(states, product_id, row["issue_key"]))
        for row in sorted(
            (item for item in latest.values()),
            key=lambda item: (item["issue_key"], int(item["occurrence"])),
        )
    ]

    focus_locate = (
        conflict_analysis._locate([focus], list(focus.get("applicable_sku_ids") or []))
        if focus is not None
        else None
    )
    counts = _counts(states, facts, observations)

    return ReviewOutcome(
        200,
        {
            "review_version": REVIEW_VERSION,
            "capability": CAPABILITY,
            "mode": REVIEW_MODE,
            "scope_id": scope_id,
            "product_id": product_id,
            "thread_id": thread_id,
            "task_id": snapshot.get("task_id"),
            "input_generation": snapshot.get("input_generation"),
            "input_version": snapshot.get("input_version"),
            "profile": {
                "revision": int(profile["revision"]),
                "profile_status": profile["profile_status"],
                "profile_status_label": PROFILE_STATUS_LABELS.get(
                    profile["profile_status"], profile["profile_status"]
                ),
            },
            "filters": filters,
            "columns": {
                "evidence": _evidence_column(
                    ([focus] if focus is not None else []) + contrast, focus_id
                ),
                "candidates": candidate_column,
                "issues": issue_column,
            },
            "focus": (
                None
                if focus is None
                else {
                    "candidate_id": focus["candidate_id"],
                    "attribute": focus["attribute"],
                    "label": focus.get("label"),
                    "caliber": focus["caliber"],
                    "caliber_label": focus.get("caliber_label"),
                    "value": focus["value"],
                    "unit": focus.get("unit"),
                    "scope": focus["scope"],
                    "scope_label": focus.get("scope_label"),
                    "applicable_sku_ids": list(focus.get("applicable_sku_ids") or []),
                    "locate": focus_locate,
                    "contrast_candidate_ids": [
                        item["candidate_id"] for item in contrast
                    ],
                }
            ),
            "issue": issue_view,
            "issue_states": issue_states,
            "facts": [_fact_view(row) for row in facts],
            "observations": [_observation_view(row) for row in observations],
            "decisions": [
                {
                    "decision_id": row["decision_id"],
                    "issue_key": row["issue_key"],
                    "decision": row["decision"],
                    "decision_label": DECISION_LABELS.get(row["decision"], row["decision"]),
                    "candidate_id": row["candidate_id"],
                    "reason": row["reason"],
                    "result_revision": int(row["result_revision"]),
                    "issue_status": row["issue_status"],
                    "occurrence": int(row["occurrence"]),
                    "fact_id": row["fact_id"],
                    "actor": row["actor"],
                    "created_at": row["created_at"],
                }
                for row in decisions
            ],
            "resume_intents": [_intent_view(row) for row in intents],
            "counts": counts,
            "decisions_available": list(VALID_DECISIONS),
            "decision_labels": dict(DECISION_LABELS),
            "narrow_screen_collapsible": True,
            "guarantees": _guarantees(any(row["confirmed"] for row in facts)),
        },
        True,
    )


# --- 会话登记（把 #21 的问题落到核实存储） ------------------------------


def register_session(
    *,
    scope_id: str,
    product_id: str,
    thread_id: str,
    store: ReviewStore | None = None,
    workflow_store: Any | None = None,
) -> ReviewOutcome:
    """把 #21 线程里的待核实问题登记为待审项；同一问题重复登记不重复开。

    相同问题复发（最近一次出现已解决或已忽略）时**新开一次出现并保留历史**。
    """
    active_store = store if store is not None else _resolve_store()
    snapshot = understanding_workflow.get_thread_snapshot(
        scope_id=scope_id,
        product_id=product_id,
        thread_id=thread_id,
        store=workflow_store,
    )
    if snapshot is None:
        return ReviewOutcome(
            404,
            {
                "code": understanding_workflow.THREAD_NOT_FOUND_CODE,
                "message": "指定的工作流线程不存在",
            },
            False,
        )

    active_store.ensure_profile(scope_id, product_id)
    states = active_store.list_issue_states(scope_id, product_id)
    latest = _latest_states(states)
    issue_states: list[dict[str, Any]] = []
    opened: list[str] = []
    for issue in snapshot.get("issues") or []:
        key = str(issue.get("issue_key"))
        current = latest.get((product_id, key))
        if current is not None and current["status"] not in RESOLVED_STATUSES:
            # 仍未解决：不重复开问题。
            continue
        occurrence = 1 if current is None else int(current["occurrence"]) + 1
        issue_states.append(
            {
                "state_id": f"rst-{uuid.uuid4().hex[:16]}",
                "scope_id": scope_id,
                "product_id": product_id,
                "issue_key": key,
                "occurrence": occurrence,
                "thread_id": thread_id,
                "rule": str(issue.get("rule") or conflict_analysis.RULE_FACT_SCOPE),
                "category": str(
                    issue.get("category") or conflict_analysis.CATEGORY_MATERIAL_GAP
                ),
                "level": str(issue.get("level") or conflict_analysis.LEVEL_WARNING),
                "blocking": bool(issue.get("blocking")),
                "code": str(issue.get("code") or "UNKNOWN"),
                "status": ISSUE_OPEN,
                "reason": None,
                "decision_id": None,
                "payload": dict(issue),
            }
        )
        opened.append(key)

    if issue_states:
        active_store.commit(
            {
                "profile": None,
                "request_fingerprint": "",
                "issue_states": issue_states,
            }
        )

    states = active_store.list_issue_states(scope_id, product_id)
    facts = active_store.list_facts(scope_id, product_id)
    observations = active_store.list_observations(scope_id, product_id)
    return ReviewOutcome(
        200,
        {
            "review_version": REVIEW_VERSION,
            "capability": CAPABILITY,
            "mode": REVIEW_MODE,
            "scope_id": scope_id,
            "product_id": product_id,
            "thread_id": thread_id,
            "opened": opened,
            "opened_count": len(opened),
            "counts": _counts(states, facts, observations),
            "guarantees": _guarantees(False),
        },
        True,
    )


# --- 决定 ---------------------------------------------------------------


def _next_issue_status(
    decision: str, blocking: bool, recheck_passed: bool | None
) -> tuple[str, str | None]:
    """决定 → 问题状态；阻断项只能由复查消除，等待补充不等于解决。"""
    if decision == DECISION_WAIT:
        return ISSUE_WAITING, None
    if decision == DECISION_DISMISS:
        return ISSUE_DISMISSED, None
    if decision == DECISION_RECHECK:
        if recheck_passed is None:
            return ISSUE_OPEN, RECHECK_RESULT_REQUIRED_CODE
        if recheck_passed:
            return ISSUE_RESOLVED, None
        return ISSUE_OPEN, None
    if blocking:
        # 采纳、修正、驳回都不能直接消除阻断项：只能进入待复查。
        return ISSUE_RECHECK_REQUIRED, None
    return ISSUE_RESOLVED, None


def _draft_echo(payload: dict[str, Any]) -> dict[str, Any]:
    """旧页冲突时原样回显未提交内容，前端据此保留草稿。"""
    return {
        "decision": payload.get("decision"),
        "candidate_id": payload.get("candidate_id"),
        "observation_id": payload.get("observation_id"),
        "corrected_value": payload.get("corrected_value"),
        "corrected_unit": payload.get("corrected_unit"),
        "corrected_caliber": payload.get("corrected_caliber"),
        "corrected_scope": payload.get("corrected_scope"),
        "applicable_sku_ids": _sku_ids(payload.get("applicable_sku_ids")),
        "reason": payload.get("reason"),
        "evidence": payload.get("evidence"),
        "recheck_passed": payload.get("recheck_passed"),
    }


def _observation_candidate(observation: dict[str, Any]) -> dict[str, Any]:
    """把一条新证据观测折成可核实的候选；缺少图片坐标时不伪造框选位置。"""
    locator = observation.get("locator")
    return {
        "candidate_id": f"obs:{observation['observation_id']}",
        "kind": "observation",
        "attribute": observation["attribute_code"],
        "label": observation["attribute_code"],
        "caliber": observation["caliber"],
        "caliber_label": nc.CALIBER_LABELS.get(
            observation["caliber"], observation["caliber"]
        ),
        "value": observation["value"],
        "unit": observation.get("unit"),
        "scope": observation["scope"],
        "scope_label": nc.SCOPE_LABELS.get(observation["scope"], observation["scope"]),
        "applicable_sku_ids": list(observation["applicable_sku_ids"]),
        "evidence": [
            {
                "source_kind": "reimport",
                "asset_id": observation.get("asset_id"),
                "image_id": None,
                "locator": {"kind": "observation", "locator": locator}
                if locator
                else None,
                "region": None,
                "quote": observation["value"],
                "verified": False,
            }
        ],
        "source": observation.get("source") or "reimport",
        "confirmed": False,
    }


def apply_decision(
    *,
    scope_id: str,
    product_id: str,
    thread_id: str,
    issue_key: str,
    decision: str,
    decision_key: str,
    expected_revision: int,
    reason: str,
    actor: str,
    candidate_id: str | None = None,
    observation_id: str | None = None,
    corrected_value: str | None = None,
    corrected_unit: str | None = None,
    corrected_caliber: str | None = None,
    corrected_scope: str | None = None,
    applicable_sku_ids: Any = None,
    evidence: Any = None,
    recheck_passed: bool | None = None,
    filters: dict[str, Any] | None = None,
    store: ReviewStore | None = None,
    workflow_store: Any | None = None,
) -> ReviewOutcome:
    """保存一条人工核实决定：决定、事实修订、问题状态与待恢复意图原子提交。"""
    active_store = store if store is not None else _resolve_store()
    decision = _text(decision, 40)
    if decision not in VALID_DECISIONS:
        return _error(DECISION_INVALID_CODE, "不支持的核实决定")
    decision_key = _text(decision_key, 200)
    if not decision_key:
        return _error(DECISION_INVALID_CODE, "缺少决定标识 decision_key")
    reason_text = _reason(reason)
    if not reason_text:
        return _error(REASON_REQUIRED_CODE, "每条决定都必须记录理由")
    issue_key = _text(issue_key, 200)
    if not issue_key:
        return _error(ISSUE_NOT_FOUND_CODE, "缺少问题标识")

    draft = {
        "decision": decision,
        "candidate_id": candidate_id,
        "observation_id": observation_id,
        "corrected_value": corrected_value,
        "corrected_unit": corrected_unit,
        "corrected_caliber": corrected_caliber,
        "corrected_scope": corrected_scope,
        "applicable_sku_ids": applicable_sku_ids,
        "reason": reason,
        "evidence": evidence,
        "recheck_passed": recheck_passed,
    }
    fingerprint = _digest(
        _canonical_json(
            {
                "scope_id": scope_id,
                "product_id": product_id,
                "thread_id": thread_id,
                "issue_key": issue_key,
                "decision": decision,
                "candidate_id": candidate_id,
                "observation_id": observation_id,
                "corrected_value": corrected_value,
                "corrected_unit": corrected_unit,
                "corrected_caliber": corrected_caliber,
                "corrected_scope": corrected_scope,
                "applicable_sku_ids": _sku_ids(applicable_sku_ids),
                "reason": reason_text,
                "evidence": _normalize_evidence(evidence),
                "recheck_passed": recheck_passed,
            }
        ).encode("utf-8")
    )

    # 幂等：同一决定已生效过，直接返回首次结果，不再产生第二条修订。
    existing = active_store.find_decision(scope_id, decision_key)
    if existing is not None:
        if existing["request_fingerprint"] != fingerprint:
            return ReviewOutcome(
                409,
                {
                    "code": DECISION_CONFLICT_CODE,
                    "message": "相同 decision_key 的请求体与首次提交不一致",
                },
                False,
            )
        return _decision_response(
            active_store,
            scope_id=scope_id,
            product_id=product_id,
            decision_row=existing,
            replayed=True,
            filters=filters,
        )

    snapshot = understanding_workflow.get_thread_snapshot(
        scope_id=scope_id,
        product_id=product_id,
        thread_id=thread_id,
        store=workflow_store,
    )
    thread_candidates = list((snapshot or {}).get("candidates") or [])
    thread_issues = list((snapshot or {}).get("issues") or [])
    task_id = str((snapshot or {}).get("task_id") or "")

    issue = next(
        (item for item in thread_issues if item.get("issue_key") == issue_key), None
    )
    if issue is None:
        # 再次导入的新证据问题不在 #21 线程里：回落到核实存储里的问题状态。
        stored_state = _latest_states(
            active_store.list_issue_states(scope_id, product_id)
        ).get((product_id, issue_key))
        if stored_state is None:
            if snapshot is None:
                return ReviewOutcome(
                    404,
                    {
                        "code": understanding_workflow.THREAD_NOT_FOUND_CODE,
                        "message": "指定的工作流线程不存在",
                    },
                    False,
                )
            return ReviewOutcome(
                404,
                {"code": ISSUE_NOT_FOUND_CODE, "message": "指定的问题不在本次线程中"},
                False,
            )
        issue = dict(stored_state.get("payload") or {})
        issue.setdefault("issue_key", issue_key)
        issue.setdefault("rule", stored_state["rule"])
        issue.setdefault("category", stored_state["category"])
        issue.setdefault("level", stored_state["level"])
        issue.setdefault("code", stored_state["code"])
        issue["blocking"] = bool(stored_state["blocking"])

    blocking = bool(issue.get("blocking"))
    if decision == DECISION_DISMISS and blocking:
        return _error(
            BLOCKING_CANNOT_BE_DISMISSED_CODE,
            "阻断项不能忽略，只能修复后复查消除",
        )
    if decision == DECISION_RECHECK and recheck_passed is None:
        return _error(RECHECK_RESULT_REQUIRED_CODE, "复查必须给出通过或不通过的结论")

    observation: dict[str, Any] | None = None
    if observation_id:
        wanted_observation = _text(observation_id, 200)
        observation = next(
            (
                row
                for row in active_store.list_observations(scope_id, product_id)
                if row["observation_id"] == wanted_observation
            ),
            None,
        )
        if observation is None:
            return _error(OBSERVATION_NOT_FOUND_CODE, "指定的观测不存在")

    candidate: dict[str, Any] | None = None
    if decision in (DECISION_ACCEPT, DECISION_CORRECT, DECISION_REJECT):
        if observation is not None:
            candidate = _observation_candidate(observation)
        else:
            wanted = _text(candidate_id, 200)
            candidate = next(
                (
                    item
                    for item in thread_candidates
                    if item.get("candidate_id") == wanted
                ),
                None,
            )
            if candidate is None:
                return _error(
                    CANDIDATE_NOT_FOUND_CODE,
                    "采纳、修正与驳回必须指定本次线程中的候选或一条新证据观测",
                )

    fact_row: dict[str, Any] | None = None
    fact_evidence: list[dict[str, Any]] = []
    if decision in CONFIRMING_DECISIONS:
        if candidate is None:  # pragma: no cover - 上面已校验
            return _error(CANDIDATE_NOT_FOUND_CODE, "缺少候选")
        # 显式给出空证据列表时不得回落到候选证据：已确认事实必须至少引用一条证据。
        fact_evidence = _normalize_evidence(
            evidence if evidence is not None else candidate.get("evidence")
        )
        if not fact_evidence:
            return _error(EVIDENCE_REQUIRED_CODE, "已确认事实必须至少引用一条证据")
        if decision == DECISION_ACCEPT:
            attribute = str(candidate["attribute"])
            caliber = str(candidate["caliber"])
            scope = str(candidate["scope"])
            value = str(candidate["value"])
            unit = candidate.get("unit")
            sku_ids = _sku_ids(candidate.get("applicable_sku_ids"))
        else:
            value = _text(corrected_value, MAX_VALUE_LENGTH)
            if not value:
                return _error(CORRECTION_REQUIRED_CODE, "修正必须给出修正后的取值")
            attribute = str(candidate["attribute"])
            caliber = _text(corrected_caliber, 40) or str(candidate["caliber"])
            scope = _text(corrected_scope, 40) or str(candidate["scope"])
            unit = _text(corrected_unit, MAX_UNIT_LENGTH) or candidate.get("unit")
            sku_ids = (
                _sku_ids(applicable_sku_ids)
                if applicable_sku_ids is not None
                else _sku_ids(candidate.get("applicable_sku_ids"))
            )
        normalized_value, normalized_unit = reimport_diff.normalize_observation_value(
            value, unit
        )
        fact_row = {
            "fact_id": f"fct-{uuid.uuid4().hex[:16]}",
            "scope_id": scope_id,
            "product_id": product_id,
            "revision": int(expected_revision) + 1,
            "field_code": _field_code(attribute, caliber),
            "attribute": attribute,
            "caliber": caliber,
            "scope": scope,
            "scope_key": _scope_key(scope, sku_ids),
            "applicable_sku_ids": sku_ids,
            "value": normalized_value,
            "unit": normalized_unit or None,
            "status": FACT_CONFIRMED,
            # 只有人工采纳与修正会把 confirmed 置真；机器路径永远到不了这里。
            "confirmed": True,
            "needs_recheck": False,
            "decision_id": None,
            "evidence": fact_evidence,
        }

    next_status, status_error = _next_issue_status(decision, blocking, recheck_passed)
    if status_error is not None:
        return _error(status_error, "复查必须给出通过或不通过的结论")

    profile = active_store.get_profile(scope_id, product_id) or active_store.ensure_profile(
        scope_id, product_id
    )
    states = active_store.list_issue_states(scope_id, product_id)
    facts = active_store.list_facts(scope_id, product_id)
    observations = active_store.list_observations(scope_id, product_id)
    decisions = active_store.list_decisions(scope_id, product_id)
    latest = _latest_states(states)
    current = latest.get((product_id, issue_key))
    occurrence = 1 if current is None else int(current["occurrence"])
    if current is not None and current["status"] in RESOLVED_STATUSES:
        # 相同问题复发：新开一次出现，历史出现全部保留。
        occurrence = int(current["occurrence"]) + 1

    decision_id = f"dcn-{uuid.uuid4().hex[:16]}"
    if fact_row is not None:
        fact_row["decision_id"] = decision_id

    issue_state = {
        "state_id": f"rst-{uuid.uuid4().hex[:16]}",
        "scope_id": scope_id,
        "product_id": product_id,
        "issue_key": issue_key,
        "occurrence": occurrence,
        "thread_id": thread_id,
        "rule": str(issue.get("rule") or conflict_analysis.RULE_FACT_SCOPE),
        "category": str(issue.get("category") or conflict_analysis.CATEGORY_MATERIAL_GAP),
        "level": str(issue.get("level") or conflict_analysis.LEVEL_WARNING),
        "blocking": blocking,
        "code": str(issue.get("code") or "UNKNOWN"),
        "status": next_status,
        "reason": reason_text,
        "decision_id": decision_id,
        "payload": dict(issue),
    }

    # 模拟本次提交后的状态，用于重算档案状态与工作台数量（不写库）。
    projected_states = [
        row
        for row in states
        if not (
            row["product_id"] == product_id
            and row["issue_key"] == issue_key
            and int(row["occurrence"]) == occurrence
        )
    ] + [issue_state]
    projected_facts = facts + ([fact_row] if fact_row is not None else [])
    projected_decisions = decisions + [{"decision": decision}]
    counts = _counts(projected_states, projected_facts, observations)
    profile_status = _profile_status(counts, projected_facts, projected_decisions)

    intents: list[dict[str, Any]] = []
    if task_id:
        intents.append(
            {
                "intent_id": f"rsi-{uuid.uuid4().hex[:16]}",
                "scope_id": scope_id,
                "product_id": product_id,
                "task_id": task_id,
                "thread_id": thread_id,
                "decision_id": decision_id,
                "status": INTENT_BLOCKED if counts["blocking_open"] else INTENT_PENDING,
                "reason": (
                    "仍有未消除的阻断项，暂不恢复任务。"
                    if counts["blocking_open"]
                    else "本款已无未消除的阻断项，可恢复任务继续处理。"
                ),
            }
        )

    decision_row = {
        "decision_id": decision_id,
        "scope_id": scope_id,
        "product_id": product_id,
        "thread_id": thread_id,
        "issue_key": issue_key,
        "decision_key": decision_key,
        "request_fingerprint": fingerprint,
        "decision": decision,
        "candidate_id": _text(candidate_id, 200)
        or (str(candidate["candidate_id"]) if candidate is not None else None),
        "corrected_value": _text(corrected_value, MAX_VALUE_LENGTH) or None,
        "corrected_unit": _text(corrected_unit, MAX_UNIT_LENGTH) or None,
        "corrected_caliber": _text(corrected_caliber, 40) or None,
        "corrected_scope": _text(corrected_scope, 40) or None,
        "applicable_sku_ids": _sku_ids(applicable_sku_ids),
        "reason": reason_text,
        "evidence": fact_evidence,
        "expected_revision": int(expected_revision),
        "result_revision": int(expected_revision) + 1,
        "issue_status": next_status,
        "occurrence": occurrence,
        "fact_id": fact_row["fact_id"] if fact_row is not None else None,
        "actor": _text(actor, 80) or "admin",
    }

    bundle: dict[str, Any] = {
        "request_fingerprint": fingerprint,
        "profile": {
            "scope_id": scope_id,
            "product_id": product_id,
            "expected_revision": int(expected_revision),
            "profile_status": profile_status,
        },
        "decisions": [decision_row],
        "issue_states": [issue_state],
        "facts": [fact_row] if fact_row is not None else [],
        "intents": intents,
    }

    try:
        active_store.commit(bundle)
    except StaleRevisionError as exc:
        # 旧页写入冲突：拒绝写入，并原样回显未提交内容，不让用户丢草稿。
        return ReviewOutcome(
            409,
            {
                "code": STALE_REVISION_CODE,
                "message": "本页已过期：另一处已保存了新的修订，本次内容未提交。",
                "current_revision": exc.current_revision,
                "expected_revision": int(expected_revision),
                "retryable": False,
                "unsubmitted": _draft_echo(draft),
                "hint": "未提交内容已保留；请刷新最新修订后基于它重新提交。",
            },
            False,
        )
    except DecisionConflictError:
        return ReviewOutcome(
            409,
            {
                "code": DECISION_CONFLICT_CODE,
                "message": "相同 decision_key 的请求体与首次提交不一致",
            },
            False,
        )
    except ReviewStoreError:
        raise

    stored = active_store.find_decision(scope_id, decision_key) or decision_row
    return _decision_response(
        active_store,
        scope_id=scope_id,
        product_id=product_id,
        decision_row=stored,
        replayed=False,
        filters=filters,
    )


def _decision_response(
    active_store: ReviewStore,
    *,
    scope_id: str,
    product_id: str,
    decision_row: dict[str, Any],
    replayed: bool,
    filters: dict[str, Any] | None,
) -> ReviewOutcome:
    states = active_store.list_issue_states(scope_id, product_id)
    facts = active_store.list_facts(scope_id, product_id)
    observations = active_store.list_observations(scope_id, product_id)
    decisions = active_store.list_decisions(scope_id, product_id)
    intents = active_store.list_intents(scope_id, product_id)
    profile = active_store.get_profile(scope_id, product_id) or {
        "revision": int(decision_row["result_revision"]),
        "profile_status": PROFILE_DRAFT,
    }
    counts = _counts(states, facts, observations)
    issue_key = decision_row["issue_key"]
    state = _latest_states(states).get((product_id, issue_key))
    fact = next(
        (row for row in facts if row["fact_id"] == decision_row.get("fact_id")), None
    )
    resolved_filters = _filters(
        (filters or {}).get("level"),
        (filters or {}).get("category"),
        (filters or {}).get("product_id"),
        (filters or {}).get("status"),
    )
    # 审核后保持筛选并定位下一项：同一组筛选下排除刚处理完的这一项。
    remaining = _queue_items(
        states, resolved_filters, exclude=(product_id, issue_key)
    )
    return ReviewOutcome(
        200,
        {
            "review_version": REVIEW_VERSION,
            "capability": CAPABILITY,
            "mode": REVIEW_MODE,
            "scope_id": scope_id,
            "product_id": product_id,
            "thread_id": decision_row["thread_id"],
            "issue_key": issue_key,
            "decision": decision_row["decision"],
            "decision_label": DECISION_LABELS.get(
                decision_row["decision"], decision_row["decision"]
            ),
            "decision_id": decision_row["decision_id"],
            "decision_key": decision_row["decision_key"],
            "applied": not replayed,
            "replayed": bool(replayed),
            "previous_revision": int(decision_row["expected_revision"]),
            "revision": int(decision_row["result_revision"]),
            "issue": (
                None
                if state is None
                else dict(
                    _state_view(state),
                    history=_history(states, product_id, issue_key),
                )
            ),
            "fact": None if fact is None else _fact_view(fact),
            "facts": [_fact_view(row) for row in facts],
            "resume_intent": (
                next(
                    (
                        _intent_view(row)
                        for row in intents
                        if row["decision_id"] == decision_row["decision_id"]
                    ),
                    None,
                )
            ),
            "profile": {
                "revision": int(profile["revision"]),
                "profile_status": profile["profile_status"],
                "profile_status_label": PROFILE_STATUS_LABELS.get(
                    profile["profile_status"], profile["profile_status"]
                ),
            },
            "counts": counts,
            "filters": resolved_filters,
            "next": remaining[0] if remaining else None,
            "remaining": len(remaining),
            "guarantees": _guarantees(fact is not None and bool(fact["confirmed"])),
        },
        True,
    )


# --- 新证据（再次导入） -------------------------------------------------


def _observation_issue_key(
    attribute: str, caliber: str, scope_key: str, sku_ids: list[str]
) -> str:
    """新证据触发的复核问题标识：沿用 #19 的 issue_key 幂等语义。"""
    return conflict_analysis._issue_key(
        conflict_analysis.RULE_FACT_SCOPE,
        conflict_analysis.CATEGORY_SCOPE_DIFFERENCE,
        f"NEW_EVIDENCE:{scope_key}",
        attribute,
        caliber,
        [],
        sku_ids,
    )


def ingest_observation(
    *,
    scope_id: str,
    product_id: str,
    attribute_code: str,
    caliber: str,
    scope: str,
    value: str,
    unit: str | None,
    expected_revision: int,
    thread_id: str | None = None,
    applicable_sku_ids: Any = None,
    asset_id: str | None = None,
    locator: str | None = None,
    source: str = "reimport",
    store: ReviewStore | None = None,
) -> ReviewOutcome:
    """再次导入的新证据：保留已确认取值，新证据待复核，相同问题复发新开并保留历史。

    确认为包装重量时净重与包装重量按口径分列：已确认的净重事实不会被覆盖，
    两种口径同时保留在事实列表里。
    """
    active_store = store if store is not None else _resolve_store()
    attribute = reimport_diff.normalize_attribute_code(attribute_code)
    caliber_text = _text(caliber, 40)
    scope_text = _text(scope, 40)
    if not attribute or not caliber_text or not scope_text:
        return _error(DECISION_INVALID_CODE, "新证据必须给出属性、口径与适用范围")
    normalized_value, normalized_unit = reimport_diff.normalize_observation_value(
        value, unit
    )
    if not normalized_value:
        return _error(DECISION_INVALID_CODE, "新证据必须给进取值")

    sku_ids = _sku_ids(applicable_sku_ids)
    scope_key = _scope_key(scope_text, sku_ids)
    field_code = _field_code(attribute, caliber_text)

    facts = active_store.list_facts(scope_id, product_id)
    states = active_store.list_issue_states(scope_id, product_id)
    observations = active_store.list_observations(scope_id, product_id)
    decisions = active_store.list_decisions(scope_id, product_id)

    # 已确认事实永不被覆盖：只把它标记为待复核，并记录冲突指向。
    conflicting = [
        row
        for row in facts
        if row["confirmed"]
        and row["attribute"] == attribute
        and row["caliber"] == caliber_text
        and row["scope_key"] == scope_key
        and row["value"] != normalized_value
    ]
    fact_updates = [
        {"fact_id": row["fact_id"], "scope_id": scope_id, "needs_recheck": True}
        for row in conflicting
    ]

    issue_key = _observation_issue_key(attribute, caliber_text, scope_key, sku_ids)
    latest = _latest_states(states)
    current = latest.get((product_id, issue_key))
    occurrence = 1
    issue_states: list[dict[str, Any]] = []
    reopened = False
    if current is not None and current["status"] in RESOLVED_STATUSES:
        # 相同问题复发：新开一次出现，历史出现全部保留。
        occurrence = int(current["occurrence"]) + 1
        reopened = True
    if current is None or reopened:
        issue_states.append(
            {
                "state_id": f"rst-{uuid.uuid4().hex[:16]}",
                "scope_id": scope_id,
                "product_id": product_id,
                "issue_key": issue_key,
                "occurrence": occurrence,
                "thread_id": thread_id or "",
                "rule": conflict_analysis.RULE_FACT_SCOPE,
                "category": conflict_analysis.CATEGORY_SCOPE_DIFFERENCE,
                "level": (
                    conflict_analysis.LEVEL_BLOCKING
                    if conflicting
                    else conflict_analysis.LEVEL_WARNING
                ),
                "blocking": bool(conflicting),
                "code": "NEW_EVIDENCE",
                "status": ISSUE_OPEN,
                "reason": None,
                "decision_id": None,
                "payload": {
                    "issue_id": f"iss-{issue_key[:16]}",
                    "issue_key": issue_key,
                    "rule": conflict_analysis.RULE_FACT_SCOPE,
                    "category": conflict_analysis.CATEGORY_SCOPE_DIFFERENCE,
                    "level": (
                        conflict_analysis.LEVEL_BLOCKING
                        if conflicting
                        else conflict_analysis.LEVEL_WARNING
                    ),
                    "blocking": bool(conflicting),
                    "code": "NEW_EVIDENCE",
                    "attribute": attribute,
                    "attribute_label": attribute,
                    "caliber": caliber_text,
                    "caliber_label": nc.CALIBER_LABELS.get(caliber_text, caliber_text),
                    "related_sku_ids": sku_ids,
                    "candidate_ids": [],
                    "reason": (
                        f"再次导入的资料给出「{attribute}」{normalized_value}"
                        f"{normalized_unit or ''}，与已确认取值不一致，需复核。"
                        if conflicting
                        else f"再次导入的资料补充了「{attribute}」{normalized_value}"
                        f"{normalized_unit or ''}，需复核后才能采用。"
                    ),
                    "remediation": "复核新证据；确认为其他口径时按口径分列保留两种口径。",
                    "recheck": "复核后重新计算档案状态，才可继续生成与审批。",
                    "status": ISSUE_OPEN,
                    "confirmed": False,
                    "locate": {
                        "candidate_ids": [],
                        "group_ids": [],
                        "asset_ids": [asset_id] if asset_id else [],
                        "image_ids": [],
                        "cells": [],
                        "text_offsets": [],
                        "regions": [],
                        "sku_ids": sku_ids,
                    },
                },
            }
        )

    observation = {
        "observation_id": f"aob-{uuid.uuid4().hex[:16]}",
        "scope_id": scope_id,
        "product_id": product_id,
        "thread_id": thread_id,
        "attribute_code": attribute,
        "field_code": field_code,
        "caliber": caliber_text,
        "scope": scope_text,
        "scope_key": scope_key,
        "applicable_sku_ids": sku_ids,
        "value": normalized_value,
        "unit": normalized_unit or None,
        "status": OBS_STATUS_PENDING_REVIEW,
        "conflicts_with": conflicting[0]["fact_id"] if conflicting else None,
        "asset_id": _text(asset_id, 120) or None,
        "locator": _text(locator, MAX_LOCATOR_LENGTH) or None,
        "source": _text(source, 40) or "reimport",
    }

    projected_states = states + issue_states
    projected_facts = [dict(row) for row in facts]
    for update in fact_updates:
        for row in projected_facts:
            if row["fact_id"] == update["fact_id"]:
                row["needs_recheck"] = True
    projected_observations = observations + [observation]
    counts = _counts(projected_states, projected_facts, projected_observations)
    profile_status = _profile_status(counts, projected_facts, decisions)

    bundle = {
        "request_fingerprint": "",
        "profile": {
            "scope_id": scope_id,
            "product_id": product_id,
            "expected_revision": int(expected_revision),
            "profile_status": profile_status,
        },
        "observations": [observation],
        "fact_updates": fact_updates,
        "issue_states": issue_states,
    }
    try:
        result = active_store.commit(bundle)
    except StaleRevisionError as exc:
        return ReviewOutcome(
            409,
            {
                "code": STALE_REVISION_CODE,
                "message": "本页已过期：另一处已保存了新的修订，本次内容未提交。",
                "current_revision": exc.current_revision,
                "expected_revision": int(expected_revision),
                "retryable": False,
                "unsubmitted": {
                    "attribute_code": attribute,
                    "caliber": caliber_text,
                    "scope": scope_text,
                    "value": normalized_value,
                    "unit": normalized_unit or None,
                    "applicable_sku_ids": sku_ids,
                },
                "hint": "未提交内容已保留；请刷新最新修订后基于它重新提交。",
            },
            False,
        )

    stored_states = active_store.list_issue_states(scope_id, product_id)
    stored_facts = active_store.list_facts(scope_id, product_id)
    stored_observations = active_store.list_observations(scope_id, product_id)
    stored_observation = next(
        (
            row
            for row in stored_observations
            if row["observation_id"] == observation["observation_id"]
        ),
        observation,
    )
    stored_issue = (
        next(
            (
                row
                for row in stored_states
                if row["issue_key"] == issue_key
                and int(row["occurrence"]) == occurrence
            ),
            None,
        )
        if issue_states
        else None
    )
    return ReviewOutcome(
        200,
        {
            "review_version": REVIEW_VERSION,
            "capability": CAPABILITY,
            "mode": REVIEW_MODE,
            "scope_id": scope_id,
            "product_id": product_id,
            "observation": _observation_view(stored_observation),
            "revision": int(result["revision"]),
            "previous_revision": int(expected_revision),
            "preserved_facts": [_fact_view(row) for row in stored_facts],
            "facts_needing_recheck": [
                _fact_view(row) for row in stored_facts if row["needs_recheck"]
            ],
            "issue": (
                None
                if stored_issue is None
                else dict(
                    _state_view(stored_issue),
                    history=_history(stored_states, product_id, issue_key),
                )
            ),
            "reopened": reopened,
            "counts": _counts(stored_states, stored_facts, stored_observations),
            "profile": {
                "revision": int(result["revision"]),
                "profile_status": profile_status,
                "profile_status_label": PROFILE_STATUS_LABELS.get(
                    profile_status, profile_status
                ),
            },
            "guarantees": _guarantees(False),
        },
        True,
    )


def workbench_summary(scope_id: str, store: ReviewStore | None = None) -> dict[str, Any]:
    """工作台数量：当前范围的待审、阻断与已确认事实计数；存储不可用时如实返回 0。"""
    active_store = store if store is not None else _resolve_store()
    try:
        states = active_store.list_issue_states(scope_id)
        facts = active_store.list_facts(scope_id)
        observations = active_store.list_observations(scope_id)
    except ReviewStoreError:
        LOGGER.warning("evidence review summary unavailable (scope=%s)", scope_id)
        return {"available": False, "counts": {}, "items": []}
    counts = _counts(states, facts, observations)
    items = [
        {
            "kind": "evidence_review",
            "product_id": row["product_id"],
            "issue_key": row["issue_key"],
            "level": row["level"],
            "level_label": conflict_analysis.LEVEL_LABELS.get(row["level"], row["level"]),
            "blocking": bool(row["blocking"]),
            "code": row["code"],
            "status": row["status"],
            "status_label": ISSUE_STATUS_LABELS.get(row["status"], row["status"]),
        }
        for row in sorted(
            (item for item in _latest_states(states).values() if item["status"] not in RESOLVED_STATUSES),
            key=lambda item: (
                conflict_analysis.LEVEL_ORDER.get(item["level"], 9),
                item["product_id"],
                item["issue_key"],
            ),
        )
    ]
    return {"available": True, "counts": counts, "items": items}
