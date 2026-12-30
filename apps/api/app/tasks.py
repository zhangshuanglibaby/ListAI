"""单款档案检查任务的持久化与状态机（任务 20）。

- 入队只写入一条 PENDING 任务与一条入队事件，返回任务与追踪标识；
  任务结果只能由独立 Worker 进程写回，入队请求内不做任何检查；
- 领取使用 PostgreSQL 短事务行锁并跳过已锁任务（FOR UPDATE SKIP LOCKED），
  领取后立即提交，规则检查都在锁外进行；
- 心跳与租约保护执行者：租约 30 秒、心跳 5 秒；过期运行中任务按预算回收重新入队；
- 结果写回要求任务仍在运行、领取代次匹配、租约持有者匹配、输入修订未变且任务未被取消；
  任何一项不满足时结果只留作诊断，不推进业务状态；
- 幂等：同一 Idempotency-Key 与相同请求体返回原结果且不产生第二个任务，
  相同键但请求体不同返回冲突；占位与任务写入在同一事务内完成。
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
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

from sqlalchemy import text

from .db import create_database_engine

LOGGER = logging.getLogger("listai.tasks")

PENDING_STATUS = "PENDING"
RUNNING_STATUS = "RUNNING"
WAITING_HUMAN_STATUS = "WAITING_HUMAN"
SUCCEEDED_STATUS = "SUCCEEDED"
FAILED_STATUS = "FAILED"
CANCELLED_STATUS = "CANCELLED"

VALID_STATUSES: tuple[str, ...] = (
    PENDING_STATUS,
    RUNNING_STATUS,
    WAITING_HUMAN_STATUS,
    SUCCEEDED_STATUS,
    FAILED_STATUS,
    CANCELLED_STATUS,
)
TERMINAL_STATUSES: tuple[str, ...] = (
    SUCCEEDED_STATUS,
    FAILED_STATUS,
    CANCELLED_STATUS,
)
ACTIVE_STATUSES: tuple[str, ...] = (
    PENDING_STATUS,
    RUNNING_STATUS,
    WAITING_HUMAN_STATUS,
)

PROFILE_CHECK_OPERATION = "profile_check"
VALID_OPERATIONS: tuple[str, ...] = (PROFILE_CHECK_OPERATION,)

EVENT_NODE_FINISHED = "node_finished"
EVENT_WAITING_HUMAN = "waiting_human"
EVENT_FAILED = "failed"
EVENT_COMPLETED = "completed"
VALID_EVENT_TYPES: tuple[str, ...] = (
    EVENT_NODE_FINISHED,
    EVENT_WAITING_HUMAN,
    EVENT_FAILED,
    EVENT_COMPLETED,
)

DEFAULT_LIMIT = 20
MAX_LIMIT = 100
MAX_ATTEMPTS = 3
LEASE_SECONDS = 30
HEARTBEAT_SECONDS = 5
MAX_NOTE_LENGTH = 500

# 事件历史只补发有限的公开摘要；超出窗口或历史已清理时要求客户端重取快照。
TASK_EVENTS_RETENTION_SECONDS = 3600
TASK_EVENTS_MAX_REPLAY = 500
FORBIDDEN_PAYLOAD_KEYS: frozenset[str] = frozenset(
    {
        "password",
        "secret",
        "token",
        "cookie",
        "api_key",
        "access_key",
        "credential",
        "raw_file",
        "file_bytes",
        "purchase_price",
        "supplier_purchase_price",
        "reasoning",
        "chain_of_thought",
        "hidden_reasoning",
    }
)

FAILURE_TECHNICAL = "technical"
FAILURE_INPUT_CHANGED = "input_revision_changed"
FAILURE_PRODUCT_MISSING = "product_missing"
FAILURE_LEASE_EXPIRED = "lease_expired"

SELECT_COLUMNS = (
    "task_id, trace_id, scope_id, product_id, operation, status, attempt, "
    "max_attempts, input_revision, execution_generation, retryable, "
    "failure_category, lease_until, revision, created_at, updated_at"
)

# 与迁移 0008_tasks 保持一致；使用 IF NOT EXISTS，迁移未执行时按需补建。
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS tasks (
        task_id TEXT PRIMARY KEY,
        trace_id TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        operation TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'PENDING'
            CHECK (status IN (
                'PENDING', 'RUNNING', 'WAITING_HUMAN',
                'SUCCEEDED', 'FAILED', 'CANCELLED'
            )),
        attempt INTEGER NOT NULL DEFAULT 1,
        max_attempts INTEGER NOT NULL DEFAULT 3,
        input_revision INTEGER NOT NULL,
        execution_generation INTEGER NOT NULL DEFAULT 1,
        retryable BOOLEAN NOT NULL DEFAULT FALSE,
        failure_category TEXT,
        lease_owner TEXT,
        lease_until TIMESTAMPTZ,
        heartbeat_at TIMESTAMPTZ,
        note TEXT,
        result TEXT,
        revision INTEGER NOT NULL DEFAULT 1,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_tasks_scope_created "
    "ON tasks (scope_id, created_at, task_id)",
    "CREATE INDEX IF NOT EXISTS ix_tasks_status_lease "
    "ON tasks (status, lease_until)",
    """
    CREATE TABLE IF NOT EXISTS task_events (
        id BIGSERIAL PRIMARY KEY,
        task_id TEXT NOT NULL,
        event_type TEXT NOT NULL
            CHECK (event_type IN (
                'node_finished', 'waiting_human', 'failed', 'completed'
            )),
        revision INTEGER NOT NULL,
        trace_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_task_events_task "
    "ON task_events (task_id, id)",
    """
    CREATE TABLE IF NOT EXISTS task_diagnostics (
        id BIGSERIAL PRIMARY KEY,
        task_id TEXT NOT NULL,
        trace_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        detail TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    # 入队与幂等占位在同一事务内写入；与迁移 0003_workspace_scopes 的
    # 定义保持一致，避免只补建任务表时入队因缺少幂等表而失败。
    """
    CREATE TABLE IF NOT EXISTS idempotency_records (
        id BIGSERIAL PRIMARY KEY,
        namespace TEXT NOT NULL,
        idem_key TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL,
        status_code INTEGER NOT NULL,
        response_body TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (namespace, idem_key)
    )
    """,
)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False


class TaskStoreError(RuntimeError):
    """任务存储不可用；调用方应返回通用错误，不泄漏细节。"""


class InvalidCursorError(ValueError):
    """分页游标无法解析；调用方应返回参数错误。"""


class IdempotencyConflictError(RuntimeError):
    """相同 Idempotency-Key 的请求体与首次请求不一致；此时没有创建任何任务。"""


class TaskRevisionConflictError(RuntimeError):
    """任务的期望修订与当前修订不一致；此时没有写入任何修改。"""

    def __init__(self, current: "TaskRecord") -> None:
        super().__init__("task revision conflict")
        self.current = current


class TaskNotRetryableError(RuntimeError):
    """任务当前状态不允许重试；此时没有写入任何修改。"""

    def __init__(self, current: "TaskRecord") -> None:
        super().__init__("task is not retryable")
        self.current = current


class TaskNotCancellableError(RuntimeError):
    """任务已处于终态，不能取消；此时没有写入任何修改。"""

    def __init__(self, current: "TaskRecord") -> None:
        super().__init__("task is not cancellable")
        self.current = current


@dataclass(frozen=True)
class TaskRecord:
    """一条任务记录；身份是 task_id，结果只能由当前执行者写回。"""

    task_id: str
    trace_id: str
    scope_id: str
    product_id: str
    operation: str
    status: str
    attempt: int
    max_attempts: int
    input_revision: int
    execution_generation: int
    retryable: bool
    failure_category: str | None
    lease_until: datetime | None
    revision: int
    created_at: datetime
    updated_at: datetime

    def to_payload(self) -> dict[str, Any]:
        """任务对象；不含口令、密钥、Cookie、磁盘路径或完整报价。"""
        retryable = (
            bool(self.retryable)
            and self.status == FAILED_STATUS
            and int(self.attempt) < int(self.max_attempts)
        )
        return {
            "task_id": self.task_id,
            "trace_id": self.trace_id,
            "scope_id": self.scope_id,
            "product_id": self.product_id,
            "operation": self.operation,
            "status": self.status,
            "attempt": int(self.attempt),
            "max_attempts": int(self.max_attempts),
            "input_revision": int(self.input_revision),
            "execution_generation": int(self.execution_generation),
            "retryable": retryable,
            "failure_category": self.failure_category,
            "lease_until": _iso_utc(self.lease_until) if self.lease_until else None,
            "revision": int(self.revision),
            "created_at": _iso_utc(self.created_at),
            "updated_at": _iso_utc(self.updated_at),
        }


@dataclass(frozen=True)
class TaskCreation:
    """入队结果：首次创建或同键重放。"""

    body: dict[str, Any]
    status_code: int
    replayed: bool


@dataclass(frozen=True)
class ClaimedTask:
    """Worker 领取到的任务；持有者与代次共同标识当前执行者。"""

    task: TaskRecord
    owner: str


def _iso_utc(value: datetime) -> str:
    """统一输出 UTC ISO 8601 时间戳。"""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _row_to_record(row: Any) -> TaskRecord:
    return TaskRecord(
        task_id=row[0],
        trace_id=row[1],
        scope_id=row[2],
        product_id=row[3],
        operation=row[4],
        status=row[5],
        attempt=int(row[6]),
        max_attempts=int(row[7]),
        input_revision=int(row[8]),
        execution_generation=int(row[9]),
        retryable=bool(row[10]),
        failure_category=row[11],
        lease_until=row[12],
        revision=int(row[13]),
        created_at=row[14],
        updated_at=row[15],
    )


def encode_cursor(record: TaskRecord) -> str:
    """把排序位置编码为不透明的游标。"""
    payload = json.dumps(
        {"created_at": _iso_utc(record.created_at), "task_id": record.task_id},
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
        task_id = str(data["task_id"])
    except (binascii.Error, ValueError, KeyError, TypeError) as exc:
        raise InvalidCursorError("invalid cursor") from exc
    if not task_id:
        raise InvalidCursorError("invalid cursor")
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return created_at.astimezone(timezone.utc), task_id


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
            raise TaskStoreError("task storage unavailable") from exc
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
        TaskStoreError,
        InvalidCursorError,
        IdempotencyConflictError,
        TaskRevisionConflictError,
        TaskNotRetryableError,
        TaskNotCancellableError,
    ):
        raise
    except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
        raise TaskStoreError("task storage unavailable") from exc
    finally:
        engine.dispose()


def _append_event(
    connection: Any,
    task_id: str,
    event_type: str,
    revision: int,
    trace_id: str,
    payload: dict[str, Any],
) -> None:
    """在当前事务内追加一条事件；事件只带最小载荷。"""
    connection.execute(
        text(
            "INSERT INTO task_events (task_id, event_type, revision, trace_id, payload) "
            "VALUES (:task_id, :event_type, :revision, :trace_id, :payload)"
        ),
        {
            "task_id": task_id,
            "event_type": event_type,
            "revision": int(revision),
            "trace_id": trace_id,
            "payload": json.dumps(payload, ensure_ascii=False, sort_keys=True),
        },
    )


def _enqueue_body(record: TaskRecord) -> dict[str, Any]:
    """入队响应：只表示已受理，不宣称已完成。"""
    return {
        "task_id": record.task_id,
        "trace_id": record.trace_id,
        "status": PENDING_STATUS,
        "operation": record.operation,
        "product_id": record.product_id,
        "input_revision": int(record.input_revision),
        "task_url": f"/api/v1/tasks/{record.task_id}",
        "events_url": f"/api/v1/tasks/{record.task_id}/events",
    }


def create_task(
    scope_id: str,
    product_id: str,
    operation: str,
    input_revision: int,
    idem_namespace: str,
    idem_key: str,
    fingerprint: str,
    note: str | None = None,
) -> TaskCreation:
    """入队一条任务；幂等占位与任务写入在同一事务内完成。

    同键同请求体返回首次结果且不产生第二个任务；同键异载荷抛出
    IdempotencyConflictError，此时没有创建任何任务。
    """
    task_id = f"tsk-{uuid.uuid4().hex[:16]}"
    trace_id = f"trc-{uuid.uuid4().hex[:16]}"
    now = datetime.now(timezone.utc)

    with _connection(write=True) as connection:
        claimed = connection.execute(
            text(
                "INSERT INTO idempotency_records "
                "(namespace, idem_key, request_fingerprint, status_code, response_body) "
                "VALUES (:namespace, :idem_key, :fingerprint, 202, '{}') "
                "ON CONFLICT (namespace, idem_key) DO NOTHING RETURNING id"
            ),
            {
                "namespace": idem_namespace,
                "idem_key": idem_key,
                "fingerprint": fingerprint,
            },
        ).first()

        if claimed is None:
            stored = connection.execute(
                text(
                    "SELECT request_fingerprint, status_code, response_body "
                    "FROM idempotency_records "
                    "WHERE namespace = :namespace AND idem_key = :idem_key"
                ),
                {"namespace": idem_namespace, "idem_key": idem_key},
            ).first()
            if stored is None:
                raise TaskStoreError("task storage unavailable")
            if stored[0] != fingerprint:
                raise IdempotencyConflictError("idempotency conflict")
            try:
                body = json.loads(stored[2])
            except (TypeError, ValueError) as exc:
                raise TaskStoreError("task storage unavailable") from exc
            if not isinstance(body, dict):
                raise TaskStoreError("task storage unavailable")
            return TaskCreation(body=body, status_code=int(stored[1]), replayed=True)

        row = connection.execute(
            text(
                "INSERT INTO tasks "
                "(task_id, trace_id, scope_id, product_id, operation, status, attempt, "
                "max_attempts, input_revision, execution_generation, retryable, note, "
                "revision, created_at, updated_at) "
                "VALUES (:task_id, :trace_id, :scope_id, :product_id, :operation, "
                ":status, :attempt, :max_attempts, :input_revision, "
                ":execution_generation, FALSE, :note, :revision, :created_at, :updated_at) "
                f"RETURNING {SELECT_COLUMNS}"
            ),
            {
                "task_id": task_id,
                "trace_id": trace_id,
                "scope_id": scope_id,
                "product_id": product_id,
                "operation": operation,
                "status": PENDING_STATUS,
                "attempt": 1,
                "max_attempts": MAX_ATTEMPTS,
                "input_revision": int(input_revision),
                "execution_generation": 1,
                "note": note,
                "revision": 1,
                "created_at": now,
                "updated_at": now,
            },
        ).first()
        if row is None:
            raise TaskStoreError("task storage unavailable")
        record = _row_to_record(row)

        _append_event(
            connection,
            task_id,
            EVENT_NODE_FINISHED,
            record.revision,
            trace_id,
            {"node": "enqueue", "status": PENDING_STATUS},
        )

        body = _enqueue_body(record)
        connection.execute(
            text(
                "UPDATE idempotency_records SET status_code = :status_code, "
                "response_body = :response_body "
                "WHERE namespace = :namespace AND idem_key = :idem_key"
            ),
            {
                "status_code": 202,
                "response_body": json.dumps(body, ensure_ascii=False, sort_keys=True),
                "namespace": idem_namespace,
                "idem_key": idem_key,
            },
        )

    return TaskCreation(body=body, status_code=202, replayed=False)


def get_task(scope_id: str, task_id: str) -> TaskRecord | None:
    """按身份读取任务；不属于该范围时返回 None。"""
    candidate = (task_id or "").strip()
    if not candidate:
        return None
    with _connection(write=False) as connection:
        row = connection.execute(
            text(
                f"SELECT {SELECT_COLUMNS} FROM tasks "
                "WHERE task_id = :task_id AND scope_id = :scope_id"
            ),
            {"task_id": candidate, "scope_id": scope_id},
        ).first()
    if row is None:
        return None
    return _row_to_record(row)


def list_tasks(
    scope_id: str,
    status: str | None = None,
    product_id: str | None = None,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> tuple[list[TaskRecord], str | None]:
    """按范围、状态与商品分页列出任务；结果按 created_at 与 task_id 稳定排序。"""
    clauses = ["scope_id = :scope_id"]
    params: dict[str, Any] = {"scope_id": scope_id, "row_limit": int(limit) + 1}

    status_value = (status or "").strip().upper()
    if status_value:
        clauses.append("status = :status")
        params["status"] = status_value

    product_value = (product_id or "").strip()
    if product_value:
        clauses.append("product_id = :product_id")
        params["product_id"] = product_value

    if cursor:
        cursor_created_at, cursor_task_id = decode_cursor(cursor)
        clauses.append("(created_at, task_id) > (:cursor_created_at, :cursor_task_id)")
        params["cursor_created_at"] = cursor_created_at
        params["cursor_task_id"] = cursor_task_id

    statement = (
        f"SELECT {SELECT_COLUMNS} FROM tasks WHERE "
        + " AND ".join(clauses)
        + " ORDER BY created_at, task_id LIMIT :row_limit"
    )
    with _connection(write=False) as connection:
        rows = connection.execute(text(statement), params).all()

    records = [_row_to_record(row) for row in rows]
    has_more = len(records) > int(limit)
    page = records[: int(limit)]
    next_cursor = encode_cursor(page[-1]) if has_more and page else None
    return page, next_cursor


def _public_payload(value: Any) -> Any:
    """只保留可公开的业务摘要，剔除凭据、原始文件、价格与推理类字段。"""
    if isinstance(value, dict):
        return {
            key: _public_payload(item)
            for key, item in value.items()
            if str(key).lower() not in FORBIDDEN_PAYLOAD_KEYS
        }
    if isinstance(value, list):
        return [_public_payload(item) for item in value]
    return value


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _event_payload(row: Any) -> dict[str, Any]:
    try:
        payload = json.loads(row[4])
    except (TypeError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    return {
        "id": int(row[6]),
        "type": row[1],
        "revision": int(row[2]),
        "trace_id": row[3],
        "task_id": row[5],
        "payload": _public_payload(payload),
    }


def get_last_event_id(task_id: str) -> int:
    """当前任务的最大可见事件 id；没有事件时为 0，只增不减。"""
    candidate = (task_id or "").strip()
    if not candidate:
        return 0
    with _connection(write=False) as connection:
        value = connection.execute(
            text("SELECT count(*) FROM task_events WHERE task_id = :task_id"),
            {"task_id": candidate},
        ).scalar()
    return int(value or 0)


def get_event_history_state(
    task_id: str, after_id: int | None
) -> tuple[str, int]:
    """核对重连游标：返回 (ok | gap | expired, 当前最大可见事件 id)。

    可见事件 id 在同一任务内从 1 开始严格递增；重连游标大于当前最大 id
    表示事件缺口，历史被清理或超出补发窗口则表示已过期，两者都要求客户端
    重取任务快照，不回退已完成状态。
    """
    candidate = (task_id or "").strip()
    if not candidate:
        return "gap", 0
    with _connection(write=False) as connection:
        row = connection.execute(
            text(
                "SELECT count(*), min(id), max(id), min(created_at) "
                "FROM task_events WHERE task_id = :task_id"
            ),
            {"task_id": candidate},
        ).first()
    if row is None:
        return "gap", 0
    count = int(row[0] or 0)
    if after_id is None:
        return "ok", count
    cursor = int(after_id)
    if cursor > count:
        return "gap", count
    if cursor < count:
        compacted = count > 0 and (
            int(row[2] or 0) - int(row[1] or 0) + 1 > count
        )
        oldest = row[3]
        expired_ttl = oldest is not None and (
            datetime.now(timezone.utc) - _as_utc(oldest)
        ).total_seconds() > TASK_EVENTS_RETENTION_SECONDS
        too_far = cursor > 0 and (count - cursor) > TASK_EVENTS_MAX_REPLAY
        if compacted or expired_ttl or too_far:
            return "expired", count
    return "ok", count


def list_events(task_id: str, after_id: int | None = None) -> list[dict[str, Any]]:
    """按同一任务内从 1 开始递增的可见标识返回事件；after_id 存在时只补发其后事件。"""
    candidate = (task_id or "").strip()
    if not candidate:
        return []
    statement = (
        "SELECT seq, event_type, revision, trace_id, payload, task_id, event_id FROM ("
        "SELECT id AS seq, event_type, revision, trace_id, payload, task_id, "
        "row_number() OVER (PARTITION BY task_id ORDER BY id) AS event_id "
        "FROM task_events WHERE task_id = :task_id"
        ") ranked "
    )
    params: dict[str, Any] = {"task_id": candidate}
    if after_id is None:
        statement += "ORDER BY event_id"
    else:
        statement += "WHERE event_id > :after_id ORDER BY event_id"
        params["after_id"] = int(after_id)
    with _connection(write=False) as connection:
        rows = connection.execute(text(statement), params).all()
    return [_event_payload(row) for row in rows]


def count_by_status(scope_id: str) -> dict[str, int]:
    """按状态统计该范围内的任务数量；只读。"""
    with _connection(write=False) as connection:
        rows = connection.execute(
            text(
                "SELECT status, count(*) FROM tasks WHERE scope_id = :scope_id "
                "GROUP BY status"
            ),
            {"scope_id": scope_id},
        ).all()
    counts = {status: 0 for status in VALID_STATUSES}
    for row in rows:
        if row[0] in counts:
            counts[row[0]] = int(row[1] or 0)
    return counts


def has_active_tasks(scope_id: str) -> bool:
    """该范围是否存在进行中的任务（排队、运行或等待人工）。"""
    with _connection(write=False) as connection:
        total = connection.execute(
            text(
                "SELECT count(*) FROM tasks WHERE scope_id = :scope_id "
                "AND status IN ('PENDING', 'RUNNING', 'WAITING_HUMAN')"
            ),
            {"scope_id": scope_id},
        ).scalar()
    return int(total or 0) > 0


def reap_expired(now: datetime | None = None) -> int:
    """回收过期运行中任务：预算内重新入队，超出预算标记为失败。

    回收时递增领取代次并清空租约，旧持有者的迟到结果因此无法写回。
    """
    reference = now or datetime.now(timezone.utc)
    with _connection(write=True) as connection:
        requeued = connection.execute(
            text(
                "UPDATE tasks SET status = 'PENDING', attempt = attempt + 1, "
                "execution_generation = execution_generation + 1, "
                "lease_owner = NULL, lease_until = NULL, heartbeat_at = NULL, "
                "revision = revision + 1, updated_at = :now "
                "WHERE status = 'RUNNING' AND lease_until IS NOT NULL "
                "AND lease_until < :now AND attempt < max_attempts "
                "RETURNING task_id, trace_id, revision"
            ),
            {"now": reference},
        ).all()
        for row in requeued:
            _append_event(
                connection,
                row[0],
                EVENT_NODE_FINISHED,
                int(row[2]),
                row[1],
                {"node": "requeue", "status": PENDING_STATUS},
            )

        exhausted = connection.execute(
            text(
                "UPDATE tasks SET status = 'FAILED', retryable = FALSE, "
                "failure_category = :category, lease_owner = NULL, "
                "lease_until = NULL, heartbeat_at = NULL, "
                "revision = revision + 1, updated_at = :now "
                "WHERE status = 'RUNNING' AND lease_until IS NOT NULL "
                "AND lease_until < :now AND attempt >= max_attempts "
                "RETURNING task_id, trace_id, revision"
            ),
            {"now": reference, "category": FAILURE_LEASE_EXPIRED},
        ).all()
        for row in exhausted:
            _append_event(
                connection,
                row[0],
                EVENT_FAILED,
                int(row[2]),
                row[1],
                {"node": "requeue", "status": FAILED_STATUS},
            )
    return len(requeued) + len(exhausted)


def claim_task(owner: str, now: datetime | None = None) -> ClaimedTask | None:
    """短事务内锁定一条排队任务并立即提交；已锁任务直接跳过。

    领取只改状态与租约，检查本身在事务外执行。
    """
    reference = now or datetime.now(timezone.utc)
    lease_until = reference + timedelta(seconds=LEASE_SECONDS)
    with _connection(write=True) as connection:
        row = connection.execute(
            text(
                "SELECT task_id FROM tasks WHERE status = 'PENDING' "
                "ORDER BY created_at, task_id "
                "FOR UPDATE SKIP LOCKED LIMIT 1"
            )
        ).first()
        if row is None:
            return None
        claimed = connection.execute(
            text(
                "UPDATE tasks SET status = 'RUNNING', lease_owner = :owner, "
                "lease_until = :lease_until, heartbeat_at = :now, "
                "revision = revision + 1, updated_at = :now "
                "WHERE task_id = :task_id AND status = 'PENDING' "
                f"RETURNING {SELECT_COLUMNS}"
            ),
            {
                "owner": owner,
                "lease_until": lease_until,
                "now": reference,
                "task_id": row[0],
            },
        ).first()
        if claimed is None:
            return None
        record = _row_to_record(claimed)
        _append_event(
            connection,
            record.task_id,
            EVENT_NODE_FINISHED,
            record.revision,
            record.trace_id,
            {"node": "claim", "status": RUNNING_STATUS},
        )
    return ClaimedTask(task=record, owner=owner)


def heartbeat(task_id: str, owner: str, generation: int) -> bool:
    """续租：只有当前执行者可以延长租约；失去租约时返回 False。"""
    now = datetime.now(timezone.utc)
    with _connection(write=True) as connection:
        result = connection.execute(
            text(
                "UPDATE tasks SET lease_until = :lease_until, heartbeat_at = :now, "
                "updated_at = :now "
                "WHERE task_id = :task_id AND status = 'RUNNING' "
                "AND lease_owner = :owner AND execution_generation = :generation"
            ),
            {
                "lease_until": now + timedelta(seconds=LEASE_SECONDS),
                "now": now,
                "task_id": task_id,
                "owner": owner,
                "generation": int(generation),
            },
        )
    return bool(result.rowcount and result.rowcount > 0)


def _write_result(
    task_id: str,
    owner: str,
    generation: int,
    status: str,
    result: dict[str, Any] | None,
    failure_category: str | None,
    retryable: bool,
) -> bool:
    """条件写回：任务仍在运行、代次与持有者匹配、输入修订未变且未被取消。

    条件不满足时不写入任何业务结果，调用方只能把结果留作诊断。
    """
    now = datetime.now(timezone.utc)
    with _connection(write=True) as connection:
        row = connection.execute(
            text(
                "UPDATE tasks AS t SET status = :status, result = :result, "
                "retryable = :retryable, failure_category = :failure_category, "
                "lease_owner = NULL, lease_until = NULL, heartbeat_at = NULL, "
                "revision = t.revision + 1, updated_at = :now "
                "WHERE t.task_id = :task_id AND t.status = 'RUNNING' "
                "AND t.execution_generation = :generation "
                "AND t.lease_owner = :owner "
                "AND EXISTS (SELECT 1 FROM products p "
                "WHERE p.product_id = t.product_id AND p.scope_id = t.scope_id "
                "AND p.revision = t.input_revision) "
                "RETURNING t.revision, t.trace_id"
            ),
            {
                "status": status,
                "result": json.dumps(result, ensure_ascii=False, sort_keys=True)
                if result is not None
                else None,
                "retryable": bool(retryable),
                "failure_category": failure_category,
                "now": now,
                "task_id": task_id,
                "generation": int(generation),
                "owner": owner,
            },
        ).first()
        if row is None:
            return False
        event_type = (
            EVENT_COMPLETED if status == SUCCEEDED_STATUS else EVENT_FAILED
        )
        _append_event(
            connection,
            task_id,
            event_type,
            int(row[0]),
            row[1],
            {"node": "profile_check", "status": status},
        )
    return True


def complete_task(
    task_id: str, owner: str, generation: int, result: dict[str, Any]
) -> bool:
    """写回成功结果；条件不满足时返回 False，不推进业务状态。"""
    return _write_result(
        task_id,
        owner,
        generation,
        SUCCEEDED_STATUS,
        result,
        None,
        False,
    )


def fail_task(
    task_id: str,
    owner: str,
    generation: int,
    failure_category: str,
    retryable: bool,
) -> bool:
    """写回失败结果；技术故障在预算内保持可重试。"""
    return _write_result(
        task_id,
        owner,
        generation,
        FAILED_STATUS,
        None,
        failure_category,
        retryable,
    )


def abandon_task(
    task_id: str,
    owner: str,
    generation: int,
    failure_category: str,
    retryable: bool = False,
) -> bool:
    """在无法写回业务结果时收尾任务：只改状态，不写入任何结果。

    用于输入修订已变或商品不可读的场景：业务结果必须保持未写回，
    但任务不能一直停留在运行中。仍然要求任务在运行且代次与持有者匹配。
    """
    now = datetime.now(timezone.utc)
    with _connection(write=True) as connection:
        row = connection.execute(
            text(
                "UPDATE tasks SET status = 'FAILED', result = NULL, "
                "retryable = :retryable, failure_category = :failure_category, "
                "lease_owner = NULL, lease_until = NULL, heartbeat_at = NULL, "
                "revision = revision + 1, updated_at = :now "
                "WHERE task_id = :task_id AND status = 'RUNNING' "
                "AND execution_generation = :generation AND lease_owner = :owner "
                "RETURNING revision, trace_id"
            ),
            {
                "retryable": bool(retryable),
                "failure_category": failure_category,
                "now": now,
                "task_id": task_id,
                "generation": int(generation),
                "owner": owner,
            },
        ).first()
        if row is None:
            return False
        _append_event(
            connection,
            task_id,
            EVENT_FAILED,
            int(row[0]),
            row[1],
            {"node": "profile_check", "status": FAILED_STATUS},
        )
    return True


def record_diagnostic(
    task_id: str, trace_id: str, kind: str, detail: dict[str, Any]
) -> None:
    """把迟到或被拒的结果留作诊断；不改变任何业务状态。"""
    with _connection(write=True) as connection:
        connection.execute(
            text(
                "INSERT INTO task_diagnostics (task_id, trace_id, kind, detail) "
                "VALUES (:task_id, :trace_id, :kind, :detail)"
            ),
            {
                "task_id": task_id,
                "trace_id": trace_id,
                "kind": kind,
                "detail": json.dumps(detail, ensure_ascii=False, sort_keys=True),
            },
        )


def retry_task(
    scope_id: str, task_id: str, expected_revision: int
) -> TaskRecord | None:
    """重试可重试的失败任务；只增加该任务的尝试次数与领取代次。

    不重跑其他任务，也不覆盖已有的人工确认内容。
    """
    candidate = (task_id or "").strip()
    if not candidate:
        return None
    now = datetime.now(timezone.utc)
    with _connection(write=True) as connection:
        current_row = connection.execute(
            text(
                f"SELECT {SELECT_COLUMNS} FROM tasks "
                "WHERE task_id = :task_id AND scope_id = :scope_id "
                "FOR UPDATE"
            ),
            {"task_id": candidate, "scope_id": scope_id},
        ).first()
        if current_row is None:
            return None
        current = _row_to_record(current_row)
        if (
            current.status != FAILED_STATUS
            or not current.retryable
            or int(current.attempt) >= int(current.max_attempts)
        ):
            raise TaskNotRetryableError(current)
        if int(current.revision) != int(expected_revision):
            raise TaskRevisionConflictError(current)

        row = connection.execute(
            text(
                "UPDATE tasks SET status = 'PENDING', attempt = attempt + 1, "
                "execution_generation = execution_generation + 1, "
                "retryable = FALSE, failure_category = NULL, result = NULL, "
                "lease_owner = NULL, lease_until = NULL, heartbeat_at = NULL, "
                "revision = revision + 1, updated_at = :now "
                "WHERE task_id = :task_id AND scope_id = :scope_id "
                "AND revision = :expected_revision "
                f"RETURNING {SELECT_COLUMNS}"
            ),
            {
                "now": now,
                "task_id": candidate,
                "scope_id": scope_id,
                "expected_revision": int(expected_revision),
            },
        ).first()
        if row is None:
            raise TaskRevisionConflictError(current)
        record = _row_to_record(row)
        _append_event(
            connection,
            record.task_id,
            EVENT_NODE_FINISHED,
            record.revision,
            record.trace_id,
            {"node": "retry", "status": PENDING_STATUS},
        )
    return record


def cancel_task(scope_id: str, task_id: str) -> TaskRecord | None:
    """取消未终结的任务；被取消的任务不得再写回结果。"""
    candidate = (task_id or "").strip()
    if not candidate:
        return None
    now = datetime.now(timezone.utc)
    with _connection(write=True) as connection:
        current_row = connection.execute(
            text(
                f"SELECT {SELECT_COLUMNS} FROM tasks "
                "WHERE task_id = :task_id AND scope_id = :scope_id "
                "FOR UPDATE"
            ),
            {"task_id": candidate, "scope_id": scope_id},
        ).first()
        if current_row is None:
            return None
        current = _row_to_record(current_row)
        if current.status in TERMINAL_STATUSES:
            raise TaskNotCancellableError(current)

        row = connection.execute(
            text(
                "UPDATE tasks SET status = 'CANCELLED', retryable = FALSE, "
                "lease_owner = NULL, lease_until = NULL, heartbeat_at = NULL, "
                "revision = revision + 1, updated_at = :now "
                "WHERE task_id = :task_id AND scope_id = :scope_id "
                "AND status IN ('PENDING', 'RUNNING', 'WAITING_HUMAN') "
                f"RETURNING {SELECT_COLUMNS}"
            ),
            {"now": now, "task_id": candidate, "scope_id": scope_id},
        ).first()
        if row is None:
            raise TaskNotCancellableError(current)
        record = _row_to_record(row)
        _append_event(
            connection,
            record.task_id,
            EVENT_NODE_FINISHED,
            record.revision,
            record.trace_id,
            {"node": "cancel", "status": CANCELLED_STATUS},
        )
    return record


def delete_task(scope_id: str, task_id: str) -> bool:
    """物理删除一条任务及其事件；只用于导入确认的逐款回滚。

    任务尚未被 Worker 领取时才可以删除；已领取或已终态的任务不可删除，
    此时导入确认按失败上报，由人工复核。
    """
    candidate = (task_id or "").strip()
    if not candidate:
        return False
    with _connection(write=True) as connection:
        row = connection.execute(
            text(
                "DELETE FROM tasks WHERE task_id = :task_id AND scope_id = :scope_id "
                "AND status = :status RETURNING task_id"
            ),
            {"task_id": candidate, "scope_id": scope_id, "status": PENDING_STATUS},
        ).first()
        if row is None:
            return False
        connection.execute(
            text("DELETE FROM task_events WHERE task_id = :task_id"),
            {"task_id": candidate},
        )
        connection.execute(
            text("DELETE FROM task_diagnostics WHERE task_id = :task_id"),
            {"task_id": candidate},
        )
    return True
