"""按款执行可恢复的商品理解工作流（任务 21）。

本模块在仓库内实现一个最小图执行器，不引入任何第三方编排库：

- 图是线性的三节点：``extract_text`` → ``normalize_candidates`` → ``analyze_conflicts``；
  边由 ``NODES`` 的顺序决定，节点之间只通过已提交的检查点产物传递状态；
- 按（任务、输入代次）分配**稳定线程**：``thread_id`` 只由 ``task_id`` 与
  ``input_generation`` 决定，恢复同一代次必然落回同一线程；明确的新代次使用新线程，
  旧线程被标记为 SUPERSEDED；
- 每次尝试写一行检查点：模式、输入版本、节点、Trace、预算归属、失败分类与已完成产物，
  尝试记录只追加不覆盖；
- 重启只补未完成的工作：已提交产物的节点直接跳过，其副作用由副作用账本去重，
  不再重复执行；
- 证据缺口（缺图、关键参数不可辨认）先幂等保存问题再进入等待，**不消耗重试预算、
  不循环猜测**；技术失败与格式失败各自单列，并与 SDK 重试、Worker 重试**共用同一份
  线程级预算**，避免次数相乘；
- 结果未知（超时、进程中断、迟到响应）单独标记，``may_have_been_billed`` 如实保留，
  本模块**不作「只计费一次」的断言**；
- 迟到结果在写回前复核线程是否已被更新的代次取代；被取代时只写诊断，不覆盖新版本；
- 工作流执行成功**不代表**事实被确认、不代表刊登获批：全部产物 ``confirmed`` 恒为
  ``false``，响应体结构性声明 ``facts_confirmed`` / ``listing_approved`` 为 ``false``。

表结构与迁移 ``0021_understanding_workflow`` 保持一致；缺失时按需补建。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterator

from sqlalchemy import text

from . import conflict_analysis, extractions, normalize_candidates as nc, text_candidates
from .db import create_database_engine

LOGGER = logging.getLogger("listai.understanding_workflow")

CAPABILITY = "understanding_workflow"
REPLAY_MODE = "replay"
WORKFLOW_VERSION = "understanding-workflow-v1"

# --- 图：节点与边 -------------------------------------------------------

NODE_EXTRACT = "extract_text"
NODE_NORMALIZE = "normalize_candidates"
NODE_ANALYZE = "analyze_conflicts"

# 边即顺序：每个节点只消费上一个节点已提交的产物，不做并行与回边。
NODES: tuple[str, ...] = (NODE_EXTRACT, NODE_NORMALIZE, NODE_ANALYZE)
NODE_LABELS: dict[str, str] = {
    NODE_EXTRACT: "文本提取",
    NODE_NORMALIZE: "规范化与分组",
    NODE_ANALYZE: "语义冲突与待核实问题",
}

# --- 线程状态 -----------------------------------------------------------

THREAD_PENDING = "PENDING"
THREAD_RUNNING = "RUNNING"
THREAD_WAITING_HUMAN = "WAITING_HUMAN"
THREAD_SUCCEEDED = "SUCCEEDED"
THREAD_FAILED = "FAILED"
THREAD_SUPERSEDED = "SUPERSEDED"
VALID_THREAD_STATUSES: tuple[str, ...] = (
    THREAD_PENDING,
    THREAD_RUNNING,
    THREAD_WAITING_HUMAN,
    THREAD_SUCCEEDED,
    THREAD_FAILED,
    THREAD_SUPERSEDED,
)

# --- 尝试（检查点）状态 -------------------------------------------------

CHECKPOINT_RUNNING = "RUNNING"
ATTEMPT_SUCCEEDED = "SUCCEEDED"
ATTEMPT_EVIDENCE_GAP = "EVIDENCE_GAP"
ATTEMPT_TECHNICAL = "TECHNICAL_FAILURE"
ATTEMPT_SCHEMA = "SCHEMA_FAILURE"
ATTEMPT_UNSUPPORTED = "UNSUPPORTED"
ATTEMPT_UNKNOWN = "UNKNOWN_RESULT"
ATTEMPT_DISCARDED_STALE = "DISCARDED_STALE"
VALID_ATTEMPT_STATUSES: tuple[str, ...] = (
    CHECKPOINT_RUNNING,
    ATTEMPT_SUCCEEDED,
    ATTEMPT_EVIDENCE_GAP,
    ATTEMPT_TECHNICAL,
    ATTEMPT_SCHEMA,
    ATTEMPT_UNSUPPORTED,
    ATTEMPT_UNKNOWN,
    ATTEMPT_DISCARDED_STALE,
)

# 失败分类：业务缺口与技��失败必须分开统计。
FAILURE_EVIDENCE = "evidence_gap"
FAILURE_TECHNICAL = "technical"
FAILURE_SCHEMA = "schema"
FAILURE_UNSUPPORTED = "unsupported"
FAILURE_UNKNOWN = "unknown_request"
FAILURE_STALE = "stale_input"

# --- 重试预算 -----------------------------------------------------------

BUDGET_TECHNICAL = "technical"
BUDGET_SCHEMA = "schema"
# 架构 06：临时故障默认最多 2 次额外重试；格式不合格最多 1 次纠正。
TECHNICAL_ATTEMPT_LIMIT = 3
SCHEMA_ATTEMPT_LIMIT = 2
# 单次运行内 SDK 最多立即重试一次，其余预算留给 Worker；两者共用同一计数器。
MAX_SDK_RETRIES_PER_RUN = 1

BUDGET_OWNER_INITIAL = "initial"
BUDGET_OWNER_SDK = "sdk"
BUDGET_OWNER_WORKER = "worker"

# --- 副作用账本 ---------------------------------------------------------

EFFECT_MODEL_CALL = "model_call"
EFFECT_LATE_RESULT = "late_result"
EFFECT_INTERRUPTED = "interrupted_call"
EFFECT_STATUS_APPLIED = "APPLIED"
EFFECT_STATUS_UNKNOWN = "UNKNOWN"
EFFECT_STATUS_DISCARDED = "STALE_DISCARDED"

# --- 错误码 -------------------------------------------------------------

INPUT_VERSION_CHANGED_CODE = "INPUT_VERSION_CHANGED"
RESULT_SUPERSEDED_CODE = "RESULT_SUPERSEDED"
THREAD_NOT_FOUND_CODE = "THREAD_NOT_FOUND"
IMAGE_EVIDENCE_MISSING_CODE = "IMAGE_EVIDENCE_MISSING"

MAX_NOTE_LENGTH = 500

# 与迁移 0021_understanding_workflow 保持一致；使用 IF NOT EXISTS，
# 迁移未执行时按需补建，应用先于迁移建表后迁移仍可重复执行。
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS understanding_threads (
        thread_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        input_generation INTEGER NOT NULL,
        input_revision INTEGER NOT NULL,
        input_version TEXT NOT NULL,
        mode TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'PENDING'
            CHECK (status IN (
                'PENDING', 'RUNNING', 'WAITING_HUMAN',
                'SUCCEEDED', 'FAILED', 'SUPERSEDED'
            )),
        current_node TEXT,
        next_node TEXT,
        trace_id TEXT NOT NULL,
        waiting_reason TEXT,
        failure_category TEXT,
        failure_code TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (task_id, input_generation)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_understanding_threads_task "
    "ON understanding_threads (scope_id, product_id, task_id, input_generation DESC)",
    """
    CREATE TABLE IF NOT EXISTS understanding_checkpoints (
        checkpoint_id TEXT PRIMARY KEY,
        thread_id TEXT NOT NULL,
        node TEXT NOT NULL,
        attempt INTEGER NOT NULL,
        mode TEXT NOT NULL,
        input_version TEXT NOT NULL,
        trace_id TEXT NOT NULL,
        status TEXT NOT NULL
            CHECK (status IN (
                'RUNNING', 'SUCCEEDED', 'EVIDENCE_GAP', 'TECHNICAL_FAILURE',
                'SCHEMA_FAILURE', 'UNSUPPORTED', 'UNKNOWN_RESULT', 'DISCARDED_STALE'
            )),
        budget_kind TEXT,
        budget_owner TEXT,
        artifact TEXT NOT NULL DEFAULT '{}',
        failure_category TEXT,
        failure_code TEXT,
        detail TEXT,
        request_id TEXT,
        started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        finished_at TIMESTAMPTZ,
        UNIQUE (thread_id, node, attempt)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_understanding_checkpoints_thread "
    "ON understanding_checkpoints (thread_id, node, attempt)",
    """
    CREATE TABLE IF NOT EXISTS understanding_issues (
        thread_id TEXT NOT NULL,
        issue_key TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        issue_id TEXT NOT NULL,
        rule TEXT NOT NULL,
        category TEXT NOT NULL,
        level TEXT NOT NULL,
        blocking BOOLEAN NOT NULL DEFAULT FALSE,
        status TEXT NOT NULL DEFAULT 'OPEN',
        confirmed BOOLEAN NOT NULL DEFAULT FALSE,
        payload TEXT NOT NULL DEFAULT '{}',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (thread_id, issue_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_understanding_issues_thread "
    "ON understanding_issues (thread_id, level)",
    """
    CREATE TABLE IF NOT EXISTS understanding_effects (
        effect_id TEXT PRIMARY KEY,
        thread_id TEXT NOT NULL,
        effect_key TEXT NOT NULL,
        node TEXT NOT NULL,
        kind TEXT NOT NULL,
        status TEXT NOT NULL,
        request_id TEXT,
        may_have_been_billed BOOLEAN NOT NULL DEFAULT FALSE,
        detail TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (thread_id, effect_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_understanding_effects_thread "
    "ON understanding_effects (thread_id, created_at)",
)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False


class WorkflowStoreError(RuntimeError):
    """检查点存储不可用；调用方应返回通用错误，不泄漏细节。"""


class WorkflowInputChangedError(RuntimeError):
    """同一输入代次下的输入版本发生变化；必须改用新的代次。"""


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


def _note(value: str | None) -> str | None:
    if value is None:
        return None
    return str(value)[:MAX_NOTE_LENGTH]


def _thread_id(task_id: str, input_generation: int) -> str:
    """稳定线程：只由任务与输入代次决定，与尝试次数、进程和时间无关。"""
    return "uwf-" + _digest(f"{task_id}|{int(input_generation)}".encode("utf-8"))[:16]


def _input_version(sections: list[Any], image_id: str | None) -> str:
    """输入版本：只由资料内容与是否附带规格参数表图片决定。"""
    return nc._input_digest(sections, bool(image_id))


# --- 存储表面 -----------------------------------------------------------


class WorkflowStore:
    """检查点存储的读写表面。

    PostgreSQL 实现与内存替身实现同一组方法；执行器只依赖这一组方法，
    不直接接触 SQL。
    """

    def ensure_thread(self, record: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def get_thread(self, thread_id: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def newer_thread(self, task_id: str, input_generation: int) -> dict[str, Any] | None:
        raise NotImplementedError

    def update_thread(self, thread_id: str, fields: dict[str, Any]) -> None:
        raise NotImplementedError

    def next_attempt(self, thread_id: str, node: str) -> int:
        raise NotImplementedError

    def begin_checkpoint(self, row: dict[str, Any]) -> None:
        raise NotImplementedError

    def finish_checkpoint(
        self, thread_id: str, node: str, attempt: int, fields: dict[str, Any]
    ) -> None:
        raise NotImplementedError

    def list_checkpoints(self, thread_id: str) -> list[dict[str, Any]]:
        raise NotImplementedError

    def committed(self, thread_id: str, node: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def save_issue(self, row: dict[str, Any]) -> bool:
        raise NotImplementedError

    def list_issues(self, thread_id: str) -> list[dict[str, Any]]:
        raise NotImplementedError

    def save_effect(self, row: dict[str, Any]) -> bool:
        raise NotImplementedError

    def list_effects(self, thread_id: str) -> list[dict[str, Any]]:
        raise NotImplementedError


_THREAD_COLUMNS = (
    "thread_id, scope_id, product_id, task_id, input_generation, input_revision, "
    "input_version, mode, status, current_node, next_node, trace_id, "
    "waiting_reason, failure_category, failure_code, created_at, updated_at"
)
_CHECKPOINT_COLUMNS = (
    "checkpoint_id, thread_id, node, attempt, mode, input_version, trace_id, status, "
    "budget_kind, budget_owner, artifact, failure_category, failure_code, detail, "
    "request_id, started_at, finished_at"
)
_ISSUE_COLUMNS = (
    "thread_id, issue_key, scope_id, product_id, issue_id, rule, category, level, "
    "blocking, status, confirmed, payload, created_at"
)
_EFFECT_COLUMNS = (
    "effect_id, thread_id, effect_key, node, kind, status, request_id, "
    "may_have_been_billed, detail, created_at"
)


def _loads(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _thread_row(row: Any) -> dict[str, Any]:
    keys = _THREAD_COLUMNS.split(", ")
    record = dict(zip(keys, row))
    record["input_generation"] = int(record["input_generation"])
    record["input_revision"] = int(record["input_revision"])
    record["created_at"] = _iso(record["created_at"])
    record["updated_at"] = _iso(record["updated_at"])
    return record


def _checkpoint_row(row: Any) -> dict[str, Any]:
    keys = _CHECKPOINT_COLUMNS.split(", ")
    record = dict(zip(keys, row))
    record["attempt"] = int(record["attempt"])
    record["artifact"] = _loads(record["artifact"])
    record["started_at"] = _iso(record["started_at"])
    record["finished_at"] = _iso(record["finished_at"])
    return record


def _issue_db_row(row: Any) -> dict[str, Any]:
    keys = _ISSUE_COLUMNS.split(", ")
    record = dict(zip(keys, row))
    record["blocking"] = bool(record["blocking"])
    record["confirmed"] = bool(record["confirmed"])
    record["payload"] = _loads(record["payload"])
    record["created_at"] = _iso(record["created_at"])
    return record


def _effect_row(row: Any) -> dict[str, Any]:
    keys = _EFFECT_COLUMNS.split(", ")
    record = dict(zip(keys, row))
    record["may_have_been_billed"] = bool(record["may_have_been_billed"])
    record["created_at"] = _iso(record["created_at"])
    return record


class PostgresWorkflowStore(WorkflowStore):
    """PostgreSQL 检查点存储；表结构与迁移 0021 一致。"""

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
                raise WorkflowStoreError(
                    "understanding workflow storage unavailable"
                ) from exc
            try:
                with engine.begin() as connection:
                    for statement in SCHEMA_STATEMENTS:
                        connection.execute(text(statement))
            except WorkflowStoreError:
                raise
            except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
                raise WorkflowStoreError("understanding workflow storage unavailable") from exc
            finally:
                engine.dispose()
            _SCHEMA_READY = True

    @contextmanager
    def _connection(self, *, write: bool) -> Iterator[Any]:
        self._prepare_schema()
        try:
            engine = create_database_engine()
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
            raise WorkflowStoreError("understanding workflow storage unavailable") from exc
        try:
            if write:
                with engine.begin() as connection:
                    yield connection
            else:
                with engine.connect() as connection:
                    yield connection
        except WorkflowStoreError:
            raise
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
            raise WorkflowStoreError("understanding workflow storage unavailable") from exc
        finally:
            engine.dispose()

    def ensure_thread(self, record: dict[str, Any]) -> dict[str, Any]:
        thread_id = record["thread_id"]
        with self._connection(write=True) as connection:
            connection.execute(
                text(
                    "INSERT INTO understanding_threads "
                    "(thread_id, scope_id, product_id, task_id, input_generation, "
                    "input_revision, input_version, mode, status, current_node, "
                    "next_node, trace_id) "
                    "VALUES (:thread_id, :scope_id, :product_id, :task_id, "
                    ":input_generation, :input_revision, :input_version, :mode, "
                    ":status, :current_node, :next_node, :trace_id) "
                    "ON CONFLICT (task_id, input_generation) DO NOTHING"
                ),
                {
                    "thread_id": thread_id,
                    "scope_id": record["scope_id"],
                    "product_id": record["product_id"],
                    "task_id": record["task_id"],
                    "input_generation": int(record["input_generation"]),
                    "input_revision": int(record["input_revision"]),
                    "input_version": record["input_version"],
                    "mode": record["mode"],
                    "status": record.get("status", THREAD_PENDING),
                    "current_node": record.get("current_node"),
                    "next_node": record.get("next_node", NODES[0]),
                    "trace_id": record["trace_id"],
                },
            )
            # 明确的新代次使用新线程：更早的代次整体标记为已被取代。
            connection.execute(
                text(
                    "UPDATE understanding_threads SET status = :superseded, "
                    "updated_at = now() "
                    "WHERE task_id = :task_id AND input_generation < :input_generation "
                    "AND status <> :superseded"
                ),
                {
                    "superseded": THREAD_SUPERSEDED,
                    "task_id": record["task_id"],
                    "input_generation": int(record["input_generation"]),
                },
            )
            row = connection.execute(
                text(
                    f"SELECT {_THREAD_COLUMNS} FROM understanding_threads "
                    "WHERE thread_id = :thread_id"
                ),
                {"thread_id": thread_id},
            ).first()
        if row is None:
            raise WorkflowStoreError("understanding workflow storage unavailable")
        return _thread_row(row)

    def get_thread(self, thread_id: str) -> dict[str, Any] | None:
        with self._connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {_THREAD_COLUMNS} FROM understanding_threads "
                    "WHERE thread_id = :thread_id"
                ),
                {"thread_id": thread_id},
            ).first()
        return None if row is None else _thread_row(row)

    def newer_thread(self, task_id: str, input_generation: int) -> dict[str, Any] | None:
        with self._connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {_THREAD_COLUMNS} FROM understanding_threads "
                    "WHERE task_id = :task_id AND input_generation > :input_generation "
                    "ORDER BY input_generation DESC LIMIT 1"
                ),
                {"task_id": task_id, "input_generation": int(input_generation)},
            ).first()
        return None if row is None else _thread_row(row)

    def update_thread(self, thread_id: str, fields: dict[str, Any]) -> None:
        if not fields:
            return
        assignments = ", ".join(f"{key} = :{key}" for key in sorted(fields))
        params = dict(fields)
        params["thread_id"] = thread_id
        with self._connection(write=True) as connection:
            connection.execute(
                text(
                    "UPDATE understanding_threads SET "
                    f"{assignments}, updated_at = now() WHERE thread_id = :thread_id"
                ),
                params,
            )

    def next_attempt(self, thread_id: str, node: str) -> int:
        with self._connection(write=False) as connection:
            row = connection.execute(
                text(
                    "SELECT COALESCE(MAX(attempt), 0) FROM understanding_checkpoints "
                    "WHERE thread_id = :thread_id AND node = :node"
                ),
                {"thread_id": thread_id, "node": node},
            ).first()
        return int(row[0] or 0) + 1

    def begin_checkpoint(self, row: dict[str, Any]) -> None:
        with self._connection(write=True) as connection:
            connection.execute(
                text(
                    "INSERT INTO understanding_checkpoints "
                    "(checkpoint_id, thread_id, node, attempt, mode, input_version, "
                    "trace_id, status, budget_owner, request_id) "
                    "VALUES (:checkpoint_id, :thread_id, :node, :attempt, :mode, "
                    ":input_version, :trace_id, :status, :budget_owner, :request_id)"
                ),
                {
                    "checkpoint_id": row["checkpoint_id"],
                    "thread_id": row["thread_id"],
                    "node": row["node"],
                    "attempt": int(row["attempt"]),
                    "mode": row["mode"],
                    "input_version": row["input_version"],
                    "trace_id": row["trace_id"],
                    "status": row.get("status", CHECKPOINT_RUNNING),
                    "budget_owner": row.get("budget_owner"),
                    "request_id": row.get("request_id"),
                },
            )

    def finish_checkpoint(
        self, thread_id: str, node: str, attempt: int, fields: dict[str, Any]
    ) -> None:
        payload = dict(fields)
        if "artifact" in payload:
            payload["artifact"] = _canonical_json(payload["artifact"])
        payload["thread_id"] = thread_id
        payload["node"] = node
        payload["attempt"] = int(attempt)
        assignments = ", ".join(f"{key} = :{key}" for key in sorted(payload) if key not in {"thread_id", "node", "attempt"})
        with self._connection(write=True) as connection:
            connection.execute(
                text(
                    "UPDATE understanding_checkpoints SET "
                    f"{assignments}, finished_at = now() "
                    "WHERE thread_id = :thread_id AND node = :node AND attempt = :attempt"
                ),
                payload,
            )

    def list_checkpoints(self, thread_id: str) -> list[dict[str, Any]]:
        with self._connection(write=False) as connection:
            rows = connection.execute(
                text(
                    f"SELECT {_CHECKPOINT_COLUMNS} FROM understanding_checkpoints "
                    "WHERE thread_id = :thread_id ORDER BY node, attempt"
                ),
                {"thread_id": thread_id},
            ).all()
        return [_checkpoint_row(row) for row in rows]

    def committed(self, thread_id: str, node: str) -> dict[str, Any] | None:
        with self._connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {_CHECKPOINT_COLUMNS} FROM understanding_checkpoints "
                    "WHERE thread_id = :thread_id AND node = :node "
                    "AND status = :status ORDER BY attempt DESC LIMIT 1"
                ),
                {"thread_id": thread_id, "node": node, "status": ATTEMPT_SUCCEEDED},
            ).first()
        return None if row is None else _checkpoint_row(row)

    def save_issue(self, row: dict[str, Any]) -> bool:
        with self._connection(write=True) as connection:
            result = connection.execute(
                text(
                    "INSERT INTO understanding_issues "
                    "(thread_id, issue_key, scope_id, product_id, issue_id, rule, "
                    "category, level, blocking, status, confirmed, payload) "
                    "VALUES (:thread_id, :issue_key, :scope_id, :product_id, :issue_id, "
                    ":rule, :category, :level, :blocking, :status, :confirmed, :payload) "
                    "ON CONFLICT (thread_id, issue_key) DO NOTHING"
                ),
                {
                    "thread_id": row["thread_id"],
                    "issue_key": row["issue_key"],
                    "scope_id": row["scope_id"],
                    "product_id": row["product_id"],
                    "issue_id": row["issue_id"],
                    "rule": row["rule"],
                    "category": row["category"],
                    "level": row["level"],
                    "blocking": bool(row["blocking"]),
                    "status": row.get("status", "OPEN"),
                    "confirmed": False,
                    "payload": _canonical_json(row.get("payload") or {}),
                },
            )
        return bool(getattr(result, "rowcount", 0))

    def list_issues(self, thread_id: str) -> list[dict[str, Any]]:
        with self._connection(write=False) as connection:
            rows = connection.execute(
                text(
                    f"SELECT {_ISSUE_COLUMNS} FROM understanding_issues "
                    "WHERE thread_id = :thread_id ORDER BY level, issue_key"
                ),
                {"thread_id": thread_id},
            ).all()
        return [_issue_db_row(row) for row in rows]

    def save_effect(self, row: dict[str, Any]) -> bool:
        with self._connection(write=True) as connection:
            result = connection.execute(
                text(
                    "INSERT INTO understanding_effects "
                    "(effect_id, thread_id, effect_key, node, kind, status, "
                    "request_id, may_have_been_billed, detail) "
                    "VALUES (:effect_id, :thread_id, :effect_key, :node, :kind, "
                    ":status, :request_id, :may_have_been_billed, :detail) "
                    "ON CONFLICT (thread_id, effect_key) DO NOTHING"
                ),
                {
                    "effect_id": row["effect_id"],
                    "thread_id": row["thread_id"],
                    "effect_key": row["effect_key"],
                    "node": row["node"],
                    "kind": row["kind"],
                    "status": row["status"],
                    "request_id": row.get("request_id"),
                    "may_have_been_billed": bool(row.get("may_have_been_billed")),
                    "detail": _note(row.get("detail")),
                },
            )
        return bool(getattr(result, "rowcount", 0))

    def list_effects(self, thread_id: str) -> list[dict[str, Any]]:
        with self._connection(write=False) as connection:
            rows = connection.execute(
                text(
                    f"SELECT {_EFFECT_COLUMNS} FROM understanding_effects "
                    "WHERE thread_id = :thread_id ORDER BY created_at, effect_id"
                ),
                {"thread_id": thread_id},
            ).all()
        return [_effect_row(row) for row in rows]


class InMemoryWorkflowStore(WorkflowStore):
    """内存替身：语义与 PostgreSQL 实现逐条对应，供契约测试注入。

    生产路径只使用 ``PostgresWorkflowStore``；本实现不替代落库。
    """

    def __init__(self) -> None:
        self.threads: dict[str, dict[str, Any]] = {}
        self.checkpoints: list[dict[str, Any]] = []
        self.issues: dict[tuple[str, str], dict[str, Any]] = {}
        self.effects: dict[tuple[str, str], dict[str, Any]] = {}

    def ensure_thread(self, record: dict[str, Any]) -> dict[str, Any]:
        thread_id = record["thread_id"]
        existing = self.threads.get(thread_id)
        if existing is None:
            existing = {
                "thread_id": thread_id,
                "scope_id": record["scope_id"],
                "product_id": record["product_id"],
                "task_id": record["task_id"],
                "input_generation": int(record["input_generation"]),
                "input_revision": int(record["input_revision"]),
                "input_version": record["input_version"],
                "mode": record["mode"],
                "status": record.get("status", THREAD_PENDING),
                "current_node": record.get("current_node"),
                "next_node": record.get("next_node", NODES[0]),
                "trace_id": record["trace_id"],
                "waiting_reason": None,
                "failure_category": None,
                "failure_code": None,
                "created_at": _iso(_now()),
                "updated_at": _iso(_now()),
            }
            self.threads[thread_id] = existing
        for other in self.threads.values():
            if (
                other["task_id"] == record["task_id"]
                and other["input_generation"] < int(record["input_generation"])
                and other["status"] != THREAD_SUPERSEDED
            ):
                other["status"] = THREAD_SUPERSEDED
        return dict(existing)

    def get_thread(self, thread_id: str) -> dict[str, Any] | None:
        found = self.threads.get(thread_id)
        return None if found is None else dict(found)

    def newer_thread(self, task_id: str, input_generation: int) -> dict[str, Any] | None:
        candidates = [
            item
            for item in self.threads.values()
            if item["task_id"] == task_id
            and item["input_generation"] > int(input_generation)
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda item: item["input_generation"], reverse=True)
        return dict(candidates[0])

    def update_thread(self, thread_id: str, fields: dict[str, Any]) -> None:
        thread = self.threads.get(thread_id)
        if thread is None:
            return
        thread.update(fields)
        thread["updated_at"] = _iso(_now())

    def next_attempt(self, thread_id: str, node: str) -> int:
        used = [
            row["attempt"]
            for row in self.checkpoints
            if row["thread_id"] == thread_id and row["node"] == node
        ]
        return (max(used) if used else 0) + 1

    def begin_checkpoint(self, row: dict[str, Any]) -> None:
        self.checkpoints.append(
            {
                "checkpoint_id": row["checkpoint_id"],
                "thread_id": row["thread_id"],
                "node": row["node"],
                "attempt": int(row["attempt"]),
                "mode": row["mode"],
                "input_version": row["input_version"],
                "trace_id": row["trace_id"],
                "status": row.get("status", CHECKPOINT_RUNNING),
                "budget_kind": None,
                "budget_owner": row.get("budget_owner"),
                "artifact": {},
                "failure_category": None,
                "failure_code": None,
                "detail": None,
                "request_id": row.get("request_id"),
                "started_at": _iso(_now()),
                "finished_at": None,
            }
        )

    def finish_checkpoint(
        self, thread_id: str, node: str, attempt: int, fields: dict[str, Any]
    ) -> None:
        for row in self.checkpoints:
            if (
                row["thread_id"] == thread_id
                and row["node"] == node
                and row["attempt"] == int(attempt)
            ):
                row.update(fields)
                row["finished_at"] = _iso(_now())
                return

    def list_checkpoints(self, thread_id: str) -> list[dict[str, Any]]:
        rows = [dict(row) for row in self.checkpoints if row["thread_id"] == thread_id]
        rows.sort(key=lambda row: (NODES.index(row["node"]), row["attempt"]))
        return rows

    def committed(self, thread_id: str, node: str) -> dict[str, Any] | None:
        rows = [
            row
            for row in self.checkpoints
            if row["thread_id"] == thread_id
            and row["node"] == node
            and row["status"] == ATTEMPT_SUCCEEDED
        ]
        if not rows:
            return None
        rows.sort(key=lambda row: row["attempt"], reverse=True)
        return dict(rows[0])

    def save_issue(self, row: dict[str, Any]) -> bool:
        key = (row["thread_id"], row["issue_key"])
        if key in self.issues:
            return False
        self.issues[key] = {
            "thread_id": row["thread_id"],
            "issue_key": row["issue_key"],
            "scope_id": row["scope_id"],
            "product_id": row["product_id"],
            "issue_id": row["issue_id"],
            "rule": row["rule"],
            "category": row["category"],
            "level": row["level"],
            "blocking": bool(row["blocking"]),
            "status": row.get("status", "OPEN"),
            "confirmed": False,
            "payload": dict(row.get("payload") or {}),
            "created_at": _iso(_now()),
        }
        return True

    def list_issues(self, thread_id: str) -> list[dict[str, Any]]:
        rows = [
            dict(item)
            for (owner, _key), item in self.issues.items()
            if owner == thread_id
        ]
        rows.sort(key=lambda row: (row["level"], row["issue_key"]))
        return rows

    def save_effect(self, row: dict[str, Any]) -> bool:
        key = (row["thread_id"], row["effect_key"])
        if key in self.effects:
            return False
        self.effects[key] = {
            "effect_id": row["effect_id"],
            "thread_id": row["thread_id"],
            "effect_key": row["effect_key"],
            "node": row["node"],
            "kind": row["kind"],
            "status": row["status"],
            "request_id": row.get("request_id"),
            "may_have_been_billed": bool(row.get("may_have_been_billed")),
            "detail": _note(row.get("detail")),
            "created_at": _iso(_now()),
        }
        return True

    def list_effects(self, thread_id: str) -> list[dict[str, Any]]:
        rows = [
            dict(item)
            for (owner, _key), item in self.effects.items()
            if owner == thread_id
        ]
        rows.sort(key=lambda row: (row["created_at"] or "", row["effect_id"]))
        return rows


_STORE: WorkflowStore | None = None


def bind_store(store: WorkflowStore | None) -> None:
    """绑定检查点存储；``None`` 恢复默认的 PostgreSQL 实现。"""
    global _STORE
    _STORE = store


def _resolve_store() -> WorkflowStore:
    return _STORE if _STORE is not None else PostgresWorkflowStore()


# --- 节点执行 -----------------------------------------------------------


@dataclass(frozen=True)
class NodeContext:
    """一次节点尝试的输入；节点只读，不直接写存储。"""

    scope_id: str
    product_id: str
    thread_id: str
    task_id: str
    input_generation: int
    input_version: str
    sample_id: str
    template_version: str
    output_contract_version: str
    materials: list[Any]
    image_id: str | None
    active_skus: list[Any]
    trace_id: str
    attempt: int


@dataclass(frozen=True)
class NodeResult:
    """一次节点尝试的结果。

    ``status`` 取 ``ATTEMPT_*``；``usage_known`` 为 ``False`` 表示本次请求结果未知，
    只能记为「可能已计费」。
    """

    status: str
    artifact: dict[str, Any] = field(default_factory=dict)
    code: str | None = None
    message: str | None = None
    issues: list[dict[str, Any]] = field(default_factory=list)
    request_id: str | None = None
    usage_known: bool = True
    detail: str | None = None


class ReplayNodeRunner:
    """回放节点执行器：三个节点分别复用 #16 / #18 / #19 的既有实现。

    只走内置回放夹具，不联网、不调用付费模型；本类不写任何存储。
    """

    def run(self, node: str, ctx: NodeContext) -> NodeResult:
        if node == NODE_EXTRACT:
            outcome = text_candidates.run_replay(
                sample_id=ctx.sample_id,
                template_version=text_candidates.FIXTURE_TEMPLATE_VERSION,
                output_contract_version=text_candidates.FIXTURE_OUTPUT_CONTRACT_VERSION,
                product_id=ctx.product_id,
                materials=list(ctx.materials),
                active_skus=list(ctx.active_skus),
            )
            return _classify(node, ctx, outcome.status_code, outcome.body, outcome.succeeded)
        if node == NODE_NORMALIZE:
            outcome = nc.run_replay(
                sample_id=ctx.sample_id,
                template_version=nc.FIXTURE_TEMPLATE_VERSION,
                output_contract_version=nc.FIXTURE_OUTPUT_CONTRACT_VERSION,
                product_id=ctx.product_id,
                materials=list(ctx.materials),
                image_id=ctx.image_id,
                active_skus=list(ctx.active_skus),
            )
            return _classify(node, ctx, outcome.status_code, outcome.body, outcome.succeeded)
        if node == NODE_ANALYZE:
            outcome = conflict_analysis.run_replay(
                sample_id=ctx.sample_id,
                template_version=conflict_analysis.FIXTURE_TEMPLATE_VERSION,
                output_contract_version=conflict_analysis.FIXTURE_OUTPUT_CONTRACT_VERSION,
                product_id=ctx.product_id,
                materials=list(ctx.materials),
                image_id=ctx.image_id,
                active_skus=list(ctx.active_skus),
            )
            result = _classify(
                node, ctx, outcome.status_code, outcome.body, outcome.succeeded
            )
            if result.status == ATTEMPT_SUCCEEDED:
                return NodeResult(
                    status=ATTEMPT_SUCCEEDED,
                    artifact=result.artifact,
                    request_id=result.request_id,
                    issues=list(outcome.body.get("issues") or []),
                )
            return result
        raise ValueError(f"unknown node: {node}")


def _request_id(thread_id: str, node: str, attempt: int) -> str:
    return "req-" + _digest(f"{thread_id}|{node}|{attempt}".encode("utf-8"))[:16]


def _missing_image(ctx: NodeContext) -> bool:
    """本次输入缺图，而回放样本声明需要规格参数表图片。"""
    return ctx.image_id is None and conflict_analysis.fixture_requires_image(ctx.sample_id)


def _classify(
    node: str,
    ctx: NodeContext,
    status_code: int,
    body: dict[str, Any],
    succeeded: bool,
) -> NodeResult:
    """把下游模块的结果映射成工作流的尝试状态；业务缺口与技��失败分开。"""
    request_id = _request_id(ctx.thread_id, node, ctx.attempt)
    if succeeded:
        return NodeResult(status=ATTEMPT_SUCCEEDED, artifact=body, request_id=request_id)

    code = str(body.get("code") or "UNKNOWN")
    message = str(body.get("message") or "")
    if code in (
        text_candidates.NO_MATERIAL_CODE,
        text_candidates.UNSUPPORTED_MATERIAL_CODE,
        IMAGE_EVIDENCE_MISSING_CODE,
    ):
        return NodeResult(
            status=ATTEMPT_EVIDENCE_GAP,
            code=code,
            message=message,
            request_id=request_id,
            detail=message,
        )
    if code == text_candidates.REPLAY_MISS_CODE:
        # 缺图导致回放未命中属于证据缺口：按现有证据处理，不重试、不猜答案。
        if _missing_image(ctx):
            return NodeResult(
                status=ATTEMPT_EVIDENCE_GAP,
                code=IMAGE_EVIDENCE_MISSING_CODE,
                message="本次资料缺少规格参数表图片；已按现有证据处理，缺口转人工",
                request_id=request_id,
                detail=message,
            )
        return NodeResult(
            status=ATTEMPT_UNSUPPORTED,
            code=code,
            message=message,
            request_id=request_id,
            detail=message,
        )
    if code in (text_candidates.OUTPUT_INVALID_CODE, nc.OUTPUT_INVALID_CODE):
        return NodeResult(
            status=ATTEMPT_SCHEMA,
            code=code,
            message=message,
            request_id=request_id,
            detail=message,
        )
    if status_code >= 500:
        return NodeResult(
            status=ATTEMPT_TECHNICAL,
            code=code,
            message=message,
            request_id=request_id,
            detail=message,
        )
    # 输入超预算、参数不合法等：不重试，保留已完成部分并提示。
    return NodeResult(
        status=ATTEMPT_UNSUPPORTED,
        code=code,
        message=message,
        request_id=request_id,
        detail=message,
    )


# --- 夹具登记 -----------------------------------------------------------


def _text_fixture_raw(sample: Any) -> dict[str, Any]:
    """由 #19 的规范化夹具推导文本提取夹具：图片来源的条目不属于文本提取。"""
    items: list[dict[str, Any]] = []
    for item in (sample.normalize_raw or {}).get("candidates", []):
        if item.get("source_kind") == nc.SOURCE_IMAGE:
            continue
        items.append(
            text_candidates._item(
                item["attribute"],
                raw_value=item.get("raw_value"),
                value=item.get("value"),
                unit=item.get("unit"),
                caliber=item.get("caliber"),
                scope=item.get("scope", text_candidates.SCOPE_UNKNOWN),
                size=item.get("size"),
                color=item.get("color"),
                confidence=item.get("confidence", 0.8),
                evidence=item.get("evidence"),
            )
        )
    return {"candidates": items}


def _register_into_text() -> None:
    """把工作流样本登记到 #16 的夹具表；只消费其输出，不改其签名。"""
    for sample_id in conflict_analysis.FIXTURE_SAMPLE_IDS:
        if sample_id in text_candidates._FIXTURE_CACHE:
            continue
        sample = conflict_analysis._sample(sample_id)
        if sample is None:
            continue
        sections, error = text_candidates._assemble(list(sample.materials))
        if error is not None:
            continue
        text_candidates._FIXTURE_CACHE[sample_id] = text_candidates._Fixture(
            materials=tuple(sample.materials),
            raw_output=_text_fixture_raw(sample),
            input_digest=text_candidates._input_digest(sections),
        )


_register_into_text()


# --- 问题 ---------------------------------------------------------------


def _gap_issue(node: str, result: NodeResult, thread_id: str) -> dict[str, Any]:
    """证据缺口问题：沿用 #19 的 ``issue_key`` 幂等语义，不重造。"""
    rule = conflict_analysis.RULE_FACT_SCOPE
    rule_record = conflict_analysis.RULE_BY_NAME[rule]
    category = conflict_analysis.CATEGORY_MATERIAL_GAP
    level = conflict_analysis.LEVEL_BLOCKING
    code = f"{node}:{result.code or 'EVIDENCE_GAP'}"
    key = conflict_analysis._issue_key(rule, category, code, None, None, [], [])
    return {
        "issue_id": f"iss-{key[:16]}",
        "issue_key": key,
        "rule": rule,
        "rule_version": rule_record["version"],
        "rule_source": rule_record["source"],
        "rule_source_kind": rule_record["source_kind"],
        "rule_declared_level": rule_record["declared_level"],
        "level": level,
        "level_label": conflict_analysis.LEVEL_LABELS[level],
        "blocking": True,
        "category": category,
        "category_label": conflict_analysis.CATEGORY_LABELS[category],
        "code": code,
        "attribute": None,
        "attribute_label": None,
        "caliber": None,
        "caliber_label": None,
        "related_sku_ids": [],
        "candidate_ids": [],
        "evidence": [],
        "knowledge_refs": [],
        "reason": result.message or "关键证据不足，无法继续自动处理。",
        "remediation": "补件后以新的输入代次重新执行；不得由系统猜测缺失的关键参数。",
        "recheck": "补件后重新执行本工作流，确认该问题不再出现。",
        "status": conflict_analysis.STATUS_OPEN,
        "confirmed": False,
        "node": node,
        "locate": {"node": node, "code": result.code, "thread_id": thread_id},
    }


def _issue_record(issue: dict[str, Any], ctx_scope: str, ctx_product: str, thread_id: str) -> dict[str, Any]:
    return {
        "thread_id": thread_id,
        "issue_key": issue["issue_key"],
        "scope_id": ctx_scope,
        "product_id": ctx_product,
        "issue_id": issue["issue_id"],
        "rule": issue["rule"],
        "category": issue["category"],
        "level": issue["level"],
        "blocking": bool(issue.get("blocking")),
        "status": issue.get("status", "OPEN"),
        "payload": issue,
    }


# --- 预算 ---------------------------------------------------------------


def _budget(checkpoints: list[dict[str, Any]]) -> dict[str, Any]:
    technical = [row for row in checkpoints if row.get("budget_kind") == BUDGET_TECHNICAL]
    schema = [row for row in checkpoints if row.get("budget_kind") == BUDGET_SCHEMA]
    consumed_by = {
        BUDGET_OWNER_SDK: sum(1 for row in technical + schema if row.get("budget_owner") == BUDGET_OWNER_SDK),
        BUDGET_OWNER_WORKER: sum(
            1 for row in technical + schema if row.get("budget_owner") == BUDGET_OWNER_WORKER
        ),
    }
    return {
        "shared_across": ["sdk", "worker"],
        "technical": {
            "limit": TECHNICAL_ATTEMPT_LIMIT,
            "used": len(technical),
            "remaining": max(0, TECHNICAL_ATTEMPT_LIMIT - len(technical)),
        },
        "schema": {
            "limit": SCHEMA_ATTEMPT_LIMIT,
            "used": len(schema),
            "remaining": max(0, SCHEMA_ATTEMPT_LIMIT - len(schema)),
        },
        "consumed_by": consumed_by,
        "evidence_gap_consumes_budget": False,
        "note": "SDK 与 Worker 共用同一份线程级预算；证据缺口不计入技术失败次数。",
    }


def _budget_exhausted(checkpoints: list[dict[str, Any]], kind: str) -> bool:
    budget = _budget(checkpoints)
    return int(budget[kind]["remaining"]) <= 0


# --- 执行器 -------------------------------------------------------------


@dataclass(frozen=True)
class WorkflowOutcome:
    """一次工作流运行的完整结果：HTTP 状态码、响应体与是否执行完成。"""

    status_code: int
    body: dict[str, Any]
    succeeded: bool


def run_workflow(
    *,
    scope_id: str,
    product_id: str,
    task_id: str,
    input_generation: int,
    input_revision: int,
    materials: list[Any],
    image_id: str | None,
    active_skus: list[Any],
    sample_id: str,
    template_version: str,
    output_contract_version: str,
    trace_id: str | None = None,
    store: WorkflowStore | None = None,
    runner: Any | None = None,
    record_call: Callable[[dict[str, Any]], None] | None = None,
) -> WorkflowOutcome:
    """按款执行（或恢复）一次商品理解工作流。

    同一（任务、输入代次、输入版本）重复调用只补未完成的工作；输入版本变化时必须
    改用新的输入代次，旧代次的结果不会被覆盖。
    """
    active_store = store if store is not None else _resolve_store()
    active_runner = runner if runner is not None else ReplayNodeRunner()
    recorder = record_call if record_call is not None else extractions.record_call
    trace = trace_id or f"trc-{uuid.uuid4().hex}"

    if not materials:
        return WorkflowOutcome(
            422,
            {"code": text_candidates.NO_MATERIAL_CODE, "message": "工作流至少需要一份本次资料"},
            False,
        )

    sections, error = text_candidates._assemble(list(materials))
    if error is not None:
        return WorkflowOutcome(422, {"code": error[0], "message": error[1]}, False)

    input_version = _input_version(sections, image_id)
    thread_id = _thread_id(task_id, input_generation)

    existing = active_store.get_thread(thread_id)
    if existing is not None and existing["input_version"] != input_version:
        return WorkflowOutcome(
            409,
            {
                "code": INPUT_VERSION_CHANGED_CODE,
                "message": "同一输入代次下的资料已变化；请使用新的输入代次，旧结果不会被覆盖",
                "thread_id": thread_id,
                "input_generation": int(input_generation),
            },
            False,
        )

    thread = active_store.ensure_thread(
        {
            "thread_id": thread_id,
            "scope_id": scope_id,
            "product_id": product_id,
            "task_id": task_id,
            "input_generation": int(input_generation),
            "input_revision": int(input_revision),
            "input_version": input_version,
            "mode": REPLAY_MODE,
            "status": THREAD_PENDING,
            "current_node": None,
            "next_node": NODES[0],
            "trace_id": trace,
        }
    )

    # 恢复前先回收上一轮留下的未完成尝试：结果未知，单独标记，不承诺只计费一次。
    _recover_interrupted(active_store, thread_id)

    if thread["status"] != THREAD_SUPERSEDED:
        active_store.update_thread(
            thread_id,
            {"status": THREAD_RUNNING, "failure_category": None, "failure_code": None},
        )

    for node in NODES:
        # 重启只补未完成的工作：已提交产物的节点直接跳过，副作用不重复。
        if active_store.committed(thread_id, node) is not None:
            continue
        blocked = _blocked_attempt(active_store, thread_id, node)
        if blocked is not None:
            # 证据缺口与不可重试的失败不循环猜测：保持原状，等待补件或新的输入代次。
            return _hold(
                store=active_store,
                thread_id=thread_id,
                node=node,
                attempt=blocked,
                scope_id=scope_id,
                product_id=product_id,
                trace_id=trace,
            )
        outcome = _run_node(
            node=node,
            store=active_store,
            runner=active_runner,
            recorder=recorder,
            thread_id=thread_id,
            task_id=task_id,
            scope_id=scope_id,
            product_id=product_id,
            input_generation=int(input_generation),
            input_version=input_version,
            sample_id=sample_id,
            template_version=template_version,
            output_contract_version=output_contract_version,
            materials=list(materials),
            image_id=image_id,
            active_skus=list(active_skus),
            trace_id=trace,
        )
        if outcome is not None:
            return outcome

    return _finalize(
        store=active_store,
        thread_id=thread_id,
        scope_id=scope_id,
        product_id=product_id,
        trace_id=trace,
    )


def _blocked_attempt(
    store: WorkflowStore, thread_id: str, node: str
) -> dict[str, Any] | None:
    """该节点是否已有不再重试的尝试；证据缺口不消耗预算，也不循环猜测。"""
    rows = [row for row in store.list_checkpoints(thread_id) if row["node"] == node]
    if not rows:
        return None
    rows.sort(key=lambda row: row["attempt"])
    last = rows[-1]
    if last["status"] in (ATTEMPT_EVIDENCE_GAP, ATTEMPT_UNSUPPORTED):
        return last
    kind = last.get("budget_kind")
    if kind and _budget_exhausted(store.list_checkpoints(thread_id), kind):
        return last
    return None


def _hold(
    *,
    store: WorkflowStore,
    thread_id: str,
    node: str,
    attempt: dict[str, Any],
    scope_id: str,
    product_id: str,
    trace_id: str,
) -> WorkflowOutcome:
    """保持上一次尝试的结论：等待人工或等待新的输入代次，不重跑同一节点。"""
    if attempt["status"] == ATTEMPT_EVIDENCE_GAP:
        store.update_thread(
            thread_id,
            {
                "status": THREAD_WAITING_HUMAN,
                "next_node": node,
                "waiting_reason": "关键证据不足：已幂等保存问题，等待人工补件或核实",
                "failure_category": FAILURE_EVIDENCE,
                "failure_code": attempt["failure_code"],
            },
        )
    else:
        store.update_thread(
            thread_id,
            {
                "status": THREAD_FAILED,
                "next_node": node,
                "waiting_reason": None,
                "failure_category": attempt["failure_category"],
                "failure_code": attempt["failure_code"],
            },
        )
    return WorkflowOutcome(
        200, _snapshot(store, thread_id, scope_id, product_id, trace_id), False
    )


def _recover_interrupted(store: WorkflowStore, thread_id: str) -> None:
    """把仍停在 RUNNING 的尝试标记为结果未知，并保留诊断。"""
    for row in store.list_checkpoints(thread_id):
        if row["status"] != CHECKPOINT_RUNNING:
            continue
        store.finish_checkpoint(
            thread_id,
            row["node"],
            row["attempt"],
            {
                "status": ATTEMPT_UNKNOWN,
                "failure_category": FAILURE_UNKNOWN,
                "failure_code": "INTERRUPTED",
                "detail": "进程在本次尝试期间中断，结果未知",
                "budget_kind": BUDGET_TECHNICAL,
                "budget_owner": row.get("budget_owner") or BUDGET_OWNER_WORKER,
            },
        )
        store.save_effect(
            {
                "effect_id": f"eff-{uuid.uuid4().hex}",
                "thread_id": thread_id,
                "effect_key": f"{row['node']}:interrupted:{row['attempt']}",
                "node": row["node"],
                "kind": EFFECT_INTERRUPTED,
                "status": EFFECT_STATUS_UNKNOWN,
                "request_id": row.get("request_id"),
                "may_have_been_billed": True,
                "detail": "调用结果未知，可能已计费；本地不作只计费一次的断言",
            }
        )


def _run_node(
    *,
    node: str,
    store: WorkflowStore,
    runner: Any,
    recorder: Callable[[dict[str, Any]], None],
    thread_id: str,
    task_id: str,
    scope_id: str,
    product_id: str,
    input_generation: int,
    input_version: str,
    sample_id: str,
    template_version: str,
    output_contract_version: str,
    materials: list[Any],
    image_id: str | None,
    active_skus: list[Any],
    trace_id: str,
) -> WorkflowOutcome | None:
    """执行一个节点；返回非 ``None`` 表示本次运行到此为止。"""
    sdk_retries = 0
    while True:
        prior = [
            row
            for row in store.list_checkpoints(thread_id)
            if row["node"] == node
        ]
        owner = BUDGET_OWNER_INITIAL if not prior else (
            BUDGET_OWNER_SDK if sdk_retries > 0 else BUDGET_OWNER_WORKER
        )
        attempt = store.next_attempt(thread_id, node)
        request_id = _request_id(thread_id, node, attempt)
        store.begin_checkpoint(
            {
                "checkpoint_id": f"ckpt-{uuid.uuid4().hex}",
                "thread_id": thread_id,
                "node": node,
                "attempt": attempt,
                "mode": REPLAY_MODE,
                "input_version": input_version,
                "trace_id": trace_id,
                "status": CHECKPOINT_RUNNING,
                "budget_owner": owner,
                "request_id": request_id,
            }
        )
        store.update_thread(thread_id, {"current_node": node, "next_node": node})

        ctx = NodeContext(
            scope_id=scope_id,
            product_id=product_id,
            thread_id=thread_id,
            task_id=task_id,
            input_generation=input_generation,
            input_version=input_version,
            sample_id=sample_id,
            template_version=template_version,
            output_contract_version=output_contract_version,
            materials=materials,
            image_id=image_id,
            active_skus=active_skus,
            trace_id=trace_id,
            attempt=attempt,
        )
        try:
            result = runner.run(node, ctx)
        except Exception as exc:  # noqa: BLE001 - 调用结果未知，按未知请求处理
            result = NodeResult(
                status=ATTEMPT_UNKNOWN,
                code="CALL_INTERRUPTED",
                message="本次调用结果未知",
                request_id=request_id,
                usage_known=False,
                detail=str(exc)[:MAX_NOTE_LENGTH],
            )

        # 写回前复核：输入代次是否已被更新的代次取代。
        newer = store.newer_thread(task_id, input_generation)
        if newer is not None:
            store.finish_checkpoint(
                thread_id,
                node,
                attempt,
                {
                    "status": ATTEMPT_DISCARDED_STALE,
                    "failure_category": FAILURE_STALE,
                    "failure_code": RESULT_SUPERSEDED_CODE,
                    "detail": f"输入代次已推进到 {newer['input_generation']}，本次迟到结果只留诊断",
                    "artifact": {},
                },
            )
            store.save_effect(
                {
                    "effect_id": f"eff-{uuid.uuid4().hex}",
                    "thread_id": thread_id,
                    "effect_key": f"{node}:late:{attempt}",
                    "node": node,
                    "kind": EFFECT_LATE_RESULT,
                    "status": EFFECT_STATUS_DISCARDED,
                    "request_id": result.request_id or request_id,
                    "may_have_been_billed": not result.usage_known,
                    "detail": "迟到结果不覆盖新版本；仅保留诊断",
                }
            )
            store.update_thread(
                thread_id,
                {
                    "status": THREAD_SUPERSEDED,
                    "failure_category": FAILURE_STALE,
                    "failure_code": RESULT_SUPERSEDED_CODE,
                },
            )
            return WorkflowOutcome(
                409,
                {
                    "code": RESULT_SUPERSEDED_CODE,
                    "message": "输入代次已推进，迟到结果未写入；旧结果不覆盖新版本",
                    "thread": _snapshot(store, thread_id, scope_id, product_id, trace_id),
                },
                False,
            )

        current = store.get_thread(thread_id)
        if current is not None and current["input_version"] != input_version:
            store.finish_checkpoint(
                thread_id,
                node,
                attempt,
                {
                    "status": ATTEMPT_DISCARDED_STALE,
                    "failure_category": FAILURE_STALE,
                    "failure_code": INPUT_VERSION_CHANGED_CODE,
                    "detail": "线程输入版本已变化，本次结果不写入",
                    "artifact": {},
                },
            )
            return WorkflowOutcome(
                409,
                {
                    "code": INPUT_VERSION_CHANGED_CODE,
                    "message": "输入版本已变化，本次结果不写入",
                    "thread": _snapshot(store, thread_id, scope_id, product_id, trace_id),
                },
                False,
            )

        decision = _commit_node(
            node=node,
            attempt=attempt,
            result=result,
            store=store,
            recorder=recorder,
            thread_id=thread_id,
            scope_id=scope_id,
            product_id=product_id,
            trace_id=trace_id,
            owner=owner,
            sample_id=sample_id,
            allow_sdk_retry=sdk_retries < MAX_SDK_RETRIES_PER_RUN,
        )
        if decision == "retry":
            # SDK 立即重试；预算仍从同一份线程级计数器里扣，不会与 Worker 相乘。
            sdk_retries += 1
            continue
        return decision


def _commit_node(
    *,
    node: str,
    attempt: int,
    result: NodeResult,
    store: WorkflowStore,
    recorder: Callable[[dict[str, Any]], None],
    thread_id: str,
    scope_id: str,
    product_id: str,
    trace_id: str,
    owner: str,
    sample_id: str,
    allow_sdk_retry: bool,
) -> WorkflowOutcome | str | None:
    """写回一次尝试。

    返回 ``None`` 表示节点已提交、继续下一个节点；返回 ``"retry"`` 表示 SDK 可在本次
    运行内立即重试；返回 ``WorkflowOutcome`` 表示本次运行到此为止。
    """
    request_id = result.request_id or _request_id(thread_id, node, attempt)

    if result.status == ATTEMPT_SUCCEEDED:
        store.finish_checkpoint(
            thread_id,
            node,
            attempt,
            {
                "status": ATTEMPT_SUCCEEDED,
                "artifact": result.artifact,
                "failure_category": None,
                "failure_code": None,
                "detail": None,
            },
        )
        created = store.save_effect(
            {
                "effect_id": f"eff-{uuid.uuid4().hex}",
                "thread_id": thread_id,
                "effect_key": f"{node}:model_call:{attempt}",
                "node": node,
                "kind": EFFECT_MODEL_CALL,
                "status": EFFECT_STATUS_APPLIED,
                "request_id": request_id,
                "may_have_been_billed": False,
                "detail": "回放模式不产生本次模型费用",
            }
        )
        if created:
            _record(recorder, request_id, trace_id, node, sample_id, "succeeded", result)
        for issue in result.issues:
            store.save_issue(_issue_record(issue, scope_id, product_id, thread_id))
        store.update_thread(thread_id, {"next_node": _next_node(node)})
        return None

    if result.status == ATTEMPT_EVIDENCE_GAP:
        # 关键证据不足：先幂等保存问题，再进入等待；不消耗预算，不循环猜测。
        store.finish_checkpoint(
            thread_id,
            node,
            attempt,
            {
                "status": ATTEMPT_EVIDENCE_GAP,
                "artifact": {},
                "failure_category": FAILURE_EVIDENCE,
                "failure_code": result.code,
                "detail": _note(result.detail or result.message),
            },
        )
        created = store.save_effect(
            {
                "effect_id": f"eff-{uuid.uuid4().hex}",
                "thread_id": thread_id,
                "effect_key": f"{node}:model_call:{attempt}",
                "node": node,
                "kind": EFFECT_MODEL_CALL,
                "status": EFFECT_STATUS_APPLIED,
                "request_id": request_id,
                "may_have_been_billed": False,
                "detail": "回放模式不产生本次模型费用",
            }
        )
        if created:
            _record(recorder, request_id, trace_id, node, sample_id, "evidence_gap", result)
        store.save_issue(
            _issue_record(_gap_issue(node, result, thread_id), scope_id, product_id, thread_id)
        )
        store.update_thread(
            thread_id,
            {
                "status": THREAD_WAITING_HUMAN,
                "next_node": node,
                "waiting_reason": "关键证据不足：已幂等保存问题，等待人工补件或核实",
                "failure_category": FAILURE_EVIDENCE,
                "failure_code": result.code,
            },
        )
        return WorkflowOutcome(
            200,
            _snapshot(store, thread_id, scope_id, product_id, trace_id),
            False,
        )

    if result.status == ATTEMPT_UNSUPPORTED:
        store.finish_checkpoint(
            thread_id,
            node,
            attempt,
            {
                "status": ATTEMPT_UNSUPPORTED,
                "artifact": {},
                "failure_category": FAILURE_UNSUPPORTED,
                "failure_code": result.code,
                "detail": _note(result.detail or result.message),
            },
        )
        store.update_thread(
            thread_id,
            {
                "status": THREAD_FAILED,
                "next_node": node,
                "failure_category": FAILURE_UNSUPPORTED,
                "failure_code": result.code,
                "waiting_reason": None,
            },
        )
        return WorkflowOutcome(
            200,
            _snapshot(store, thread_id, scope_id, product_id, trace_id),
            False,
        )

    kind = BUDGET_SCHEMA if result.status == ATTEMPT_SCHEMA else BUDGET_TECHNICAL
    unknown = result.status == ATTEMPT_UNKNOWN
    store.finish_checkpoint(
        thread_id,
        node,
        attempt,
        {
            "status": result.status,
            "artifact": {},
            "budget_kind": kind,
            "budget_owner": owner,
            "failure_category": FAILURE_UNKNOWN if unknown else (
                FAILURE_SCHEMA if kind == BUDGET_SCHEMA else FAILURE_TECHNICAL
            ),
            "failure_code": result.code,
            "detail": _note(result.detail or result.message),
        },
    )
    created = store.save_effect(
        {
            "effect_id": f"eff-{uuid.uuid4().hex}",
            "thread_id": thread_id,
            "effect_key": f"{node}:model_call:{attempt}",
            "node": node,
            "kind": EFFECT_MODEL_CALL,
            "status": EFFECT_STATUS_UNKNOWN if unknown else EFFECT_STATUS_APPLIED,
            "request_id": request_id,
            "may_have_been_billed": unknown,
            "detail": (
                "请求结果未知，可能已计费；本地不作只计费一次的断言"
                if unknown
                else "回放模式不产生本次模型费用"
            ),
        }
    )
    if created:
        _record(
            recorder,
            request_id,
            trace_id,
            node,
            sample_id,
            "unknown" if unknown else "failed",
            result,
        )

    checkpoints = store.list_checkpoints(thread_id)
    if _budget_exhausted(checkpoints, kind):
        store.update_thread(
            thread_id,
            {
                "status": THREAD_FAILED,
                "next_node": node,
                "failure_category": FAILURE_UNKNOWN if unknown else (
                    FAILURE_SCHEMA if kind == BUDGET_SCHEMA else FAILURE_TECHNICAL
                ),
                "failure_code": result.code,
                "waiting_reason": None,
            },
        )
        return WorkflowOutcome(
            200,
            _snapshot(store, thread_id, scope_id, product_id, trace_id),
            False,
        )

    # 预算仍有余量：SDK 立即重试一次，其余留给 Worker；两者共用同一计数器。
    if allow_sdk_retry:
        return "retry"

    store.update_thread(
        thread_id,
        {
            "status": THREAD_PENDING,
            "next_node": node,
            "failure_category": FAILURE_UNKNOWN if unknown else (
                FAILURE_SCHEMA if kind == BUDGET_SCHEMA else FAILURE_TECHNICAL
            ),
            "failure_code": result.code,
            "waiting_reason": None,
        },
    )
    return WorkflowOutcome(
        200,
        _snapshot(store, thread_id, scope_id, product_id, trace_id),
        False,
    )


def _record(
    recorder: Callable[[dict[str, Any]], None],
    request_id: str,
    trace_id: str,
    node: str,
    sample_id: str,
    status: str,
    result: NodeResult,
) -> None:
    try:
        recorder(
            {
                "request_id": request_id,
                "trace_id": trace_id,
                "mode": REPLAY_MODE,
                "model": text_candidates.REPLAY_MODEL_ID,
                "capability": f"{CAPABILITY}:{node}",
                "sample_id": sample_id,
                "template_digest": _digest(WORKFLOW_VERSION.encode("utf-8")),
                "duration_ms": 0,
                "finish_reason": result.code or "stop",
                "usage": {},
                "status": status,
            }
        )
    except Exception:  # noqa: BLE001 - 观测失败不改变业务结果
        LOGGER.warning("model call record failed: node=%s", node)


def _next_node(node: str) -> str | None:
    index = NODES.index(node)
    return NODES[index + 1] if index + 1 < len(NODES) else None


def _finalize(
    *,
    store: WorkflowStore,
    thread_id: str,
    scope_id: str,
    product_id: str,
    trace_id: str,
) -> WorkflowOutcome:
    """全部节点已提交：按已保存的问题决定等待还是完成。"""
    issues = store.list_issues(thread_id)
    blocking = [issue for issue in issues if issue["blocking"]]
    if blocking:
        store.update_thread(
            thread_id,
            {
                "status": THREAD_WAITING_HUMAN,
                "next_node": None,
                "waiting_reason": "存在阻断问题，等待人工核实；执行完成不代表事实或刊登获批",
                "failure_category": FAILURE_EVIDENCE,
                "failure_code": "BLOCKING_ISSUES",
            },
        )
    else:
        store.update_thread(
            thread_id,
            {
                "status": THREAD_SUCCEEDED,
                "next_node": None,
                "waiting_reason": None,
                "failure_category": None,
                "failure_code": None,
            },
        )
    body = _snapshot(store, thread_id, scope_id, product_id, trace_id)
    return WorkflowOutcome(200, body, body["status"] == THREAD_SUCCEEDED)


# --- 快照 ---------------------------------------------------------------


def _node_view(
    node: str, checkpoints: list[dict[str, Any]], committed: dict[str, Any] | None
) -> dict[str, Any]:
    rows = [row for row in checkpoints if row["node"] == node]
    failures = [row for row in rows if row["status"] not in (ATTEMPT_SUCCEEDED, CHECKPOINT_RUNNING)]
    latest_failure = failures[-1] if failures else None
    return {
        "node": node,
        "label": NODE_LABELS[node],
        "status": (
            ATTEMPT_SUCCEEDED
            if committed is not None
            else (latest_failure["status"] if latest_failure else "PENDING")
        ),
        "committed": committed is not None,
        "attempt_count": len(rows),
        "committed_attempt": committed["attempt"] if committed is not None else None,
        "input_version": committed["input_version"] if committed is not None else None,
        "trace_id": committed["trace_id"] if committed is not None else None,
        "failure": (
            None
            if latest_failure is None
            else {
                "attempt": latest_failure["attempt"],
                "status": latest_failure["status"],
                "category": latest_failure["failure_category"],
                "code": latest_failure["failure_code"],
                "detail": latest_failure["detail"],
                "checkpoint_id": latest_failure["checkpoint_id"],
            }
        ),
    }


def _failure_point(nodes: list[dict[str, Any]]) -> dict[str, Any] | None:
    for view in nodes:
        if view["failure"] is not None:
            return {
                "node": view["node"],
                "label": view["label"],
                **view["failure"],
            }
    return None


def _billing(effects: list[dict[str, Any]]) -> dict[str, Any]:
    known = sum(
        1
        for effect in effects
        if effect["kind"] == EFFECT_MODEL_CALL and effect["status"] == EFFECT_STATUS_APPLIED
    )
    unknown = sum(1 for effect in effects if effect["status"] == EFFECT_STATUS_UNKNOWN)
    return {
        "known_calls": known,
        "unknown_calls": unknown,
        "may_have_been_billed": unknown,
        "claims_single_billing": False,
        "note": "未知请求（超时、迟到响应或进程中断）可能已计费；本地不作「只计费一次」的断言。",
    }


def _snapshot(
    store: WorkflowStore,
    thread_id: str,
    scope_id: str,
    product_id: str,
    trace_id: str,
) -> dict[str, Any]:
    thread = store.get_thread(thread_id)
    if thread is None:  # pragma: no cover - 执行器保证线程已存在
        raise WorkflowStoreError("understanding workflow storage unavailable")
    checkpoints = store.list_checkpoints(thread_id)
    issues = [dict(row["payload"], node=row["payload"].get("node")) for row in store.list_issues(thread_id)]
    issues.sort(key=lambda item: (item.get("position", 0), item.get("issue_key", "")))
    effects = store.list_effects(thread_id)

    artifacts: dict[str, dict[str, Any]] = {}
    nodes: list[dict[str, Any]] = []
    for node in NODES:
        committed = store.committed(thread_id, node)
        if committed is not None:
            artifacts[node] = committed["artifact"]
        nodes.append(_node_view(node, checkpoints, committed))

    extract = artifacts.get(NODE_EXTRACT) or {}
    normalize = artifacts.get(NODE_NORMALIZE) or {}
    analyze = artifacts.get(NODE_ANALYZE) or {}

    blocking_count = sum(1 for issue in issues if issue.get("blocking"))
    return {
        "workflow_version": WORKFLOW_VERSION,
        "capability": CAPABILITY,
        "mode": REPLAY_MODE,
        "model": text_candidates.REPLAY_MODEL_ID,
        "thread_id": thread_id,
        "task_id": thread["task_id"],
        "scope_id": scope_id,
        "product_id": product_id,
        "input_generation": thread["input_generation"],
        "input_revision": thread["input_revision"],
        "input_version": thread["input_version"],
        "trace_id": trace_id,
        "status": thread["status"],
        "current_node": thread["current_node"],
        "next_node": thread["next_node"],
        "waiting_reason": thread["waiting_reason"],
        "failure_category": thread["failure_category"],
        "failure_code": thread["failure_code"],
        "nodes": nodes,
        "attempts": [
            {
                "checkpoint_id": row["checkpoint_id"],
                "node": row["node"],
                "attempt": row["attempt"],
                "mode": row["mode"],
                "input_version": row["input_version"],
                "trace_id": row["trace_id"],
                "status": row["status"],
                "budget_kind": row["budget_kind"],
                "budget_owner": row["budget_owner"],
                "failure_category": row["failure_category"],
                "failure_code": row["failure_code"],
                "detail": row["detail"],
                "request_id": row["request_id"],
                "started_at": row["started_at"],
                "finished_at": row["finished_at"],
            }
            for row in checkpoints
        ],
        "failure_point": _failure_point(nodes),
        "text_candidates": list(extract.get("candidates") or []),
        "normalize_groups": list(normalize.get("groups") or []),
        "candidates": list(analyze.get("candidates") or []),
        "issues": issues,
        "issue_count": len(issues),
        "blocking_count": blocking_count,
        "effects": effects,
        "retry_budget": _budget(checkpoints),
        "billing": _billing(effects),
        "needs_more_material": blocking_count > 0,
        "scope_expansion": "none",
        "confirmed": False,
        "guarantees": {
            "auto_confirm": False,
            "facts_confirmed": False,
            "listing_approved": False,
            "approved_for_export": False,
            "scope_expansion": "none",
            "retry_budget_shared": True,
            "restarts_only_unfinished_work": True,
            "claims_single_billing": False,
        },
    }


def get_thread_snapshot(
    *, scope_id: str, product_id: str, thread_id: str, store: WorkflowStore | None = None
) -> dict[str, Any] | None:
    """读取线程详情：节点、尝试、问题、副作用与失败点。"""
    active_store = store if store is not None else _resolve_store()
    thread = active_store.get_thread(thread_id)
    if thread is None:
        return None
    if thread["scope_id"] != scope_id or thread["product_id"] != product_id:
        return None
    return _snapshot(active_store, thread_id, scope_id, product_id, thread["trace_id"])
