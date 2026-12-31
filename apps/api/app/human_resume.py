"""人工等待后安全恢复原工作流（任务 23）。

本模块是**恢复协调器**，不是核实入口：

- 等待节点只做中断。``hold_for_human`` 在重跑同一（任务、线程、输入代次）时命中
  已持久化的等待记录即**纯中断**：不写决定、不调用模型、不创建文件，也不产生任何
  存储写入。首次进入等待时先把检查点确认已持久化，再记录等待并**释放租约与执行槽**
  （``lease_owner`` / ``lease_until`` 置空、``slot_released`` 为真）。
- 恢复只在**决定与检查点都持久化之后**发生，且始终以**原线程**重新入队：不新建线程、
  不换输入代次。``human_resume_requests`` 上（范围、任务、线程、决定）唯一索引是
  「一次有效继续」的硬锚点 —— 重复请求、决定早到与恢复失败都收敛到同一行。
- 恢复前重读输入、问题与事实修订：仍有阻断项、等待中的问题、待复核观测或待复核事实
  时继续等待；新资料让旧路径失效时**停止旧路径并提示重新核实**。
- **恢复不等于确认。** 本模块对 ``#22`` 的核实存储只有读调用（``list_*``），没有任何
  写入口；``confirmed`` 仍然只能由 ``evidence_review.apply_decision`` 里的人工
  ``accept`` / ``correct`` 置真。``AUTO_CONFIRM`` 恒为 ``False``。
- **不覆盖人工结果。** 本模块不写 ``review_facts``，也不改 ``review_resume_intents``；
  新资料只让旧路径停止并给出「重新核实」提示，已确认取值原样保留。

表结构与迁移 ``0023_human_resume`` 保持一致；缺失时按需补建。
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
from typing import Any, Callable, Iterator

from sqlalchemy import text

from . import evidence_review, understanding_workflow
from .db import create_database_engine

LOGGER = logging.getLogger("listai.human_resume")

CAPABILITY = "human_resume"
RESUME_VERSION = "human-resume-v1"
RESUME_MODE = "replay"

# 机器永远不能替人确认；本模块只恢复执行，不核实事实。
HUMAN_ONLY = True
AUTO_CONFIRM = False

# --- 等待状态 -----------------------------------------------------------

WAIT_WAITING = "WAITING"
WAIT_RESUMED = "RESUMED"
WAIT_STOPPED = "STOPPED"
WAIT_SUPERSEDED = "SUPERSEDED"

VALID_WAIT_STATUSES: tuple[str, ...] = (
    WAIT_WAITING,
    WAIT_RESUMED,
    WAIT_STOPPED,
    WAIT_SUPERSEDED,
)

WAIT_STATUS_LABELS: dict[str, str] = {
    WAIT_WAITING: "等待人工",
    WAIT_RESUMED: "已恢复",
    WAIT_STOPPED: "旧路径已停止",
    WAIT_SUPERSEDED: "已被新代次取代",
}

# --- 恢复请求状态 -------------------------------------------------------

REQ_PENDING = "PENDING"
REQ_ENQUEUED = "ENQUEUED"
REQ_REJECTED = "REJECTED"
REQ_FAILED = "FAILED"

VALID_REQUEST_STATUSES: tuple[str, ...] = (
    REQ_PENDING,
    REQ_ENQUEUED,
    REQ_REJECTED,
    REQ_FAILED,
)

REQUEST_STATUS_LABELS: dict[str, str] = {
    REQ_PENDING: "已受理",
    REQ_ENQUEUED: "已重新入队",
    REQ_REJECTED: "已明确拒绝",
    REQ_FAILED: "入队失败，可重试",
}

# --- 事件种类（只追加，历史完整） ---------------------------------------

EVENT_WAIT_ENTERED = "wait_entered"
EVENT_LEASE_RELEASED = "lease_released"
EVENT_RESUME_REQUESTED = "resume_requested"
EVENT_RESUME_ENQUEUED = "resume_enqueued"
EVENT_RESUME_STILL_WAITING = "resume_still_waiting"
EVENT_RESUME_REJECTED = "resume_rejected"
EVENT_RESUME_FAILED = "resume_failed"
EVENT_PATH_STOPPED = "path_stopped"

VALID_EVENT_KINDS: tuple[str, ...] = (
    EVENT_WAIT_ENTERED,
    EVENT_LEASE_RELEASED,
    EVENT_RESUME_REQUESTED,
    EVENT_RESUME_ENQUEUED,
    EVENT_RESUME_STILL_WAITING,
    EVENT_RESUME_REJECTED,
    EVENT_RESUME_FAILED,
    EVENT_PATH_STOPPED,
)

# --- 错误码 -------------------------------------------------------------

THREAD_NOT_FOUND_CODE = "THREAD_NOT_FOUND"
WAIT_NOT_FOUND_CODE = "WAIT_NOT_FOUND"
CHECKPOINT_NOT_PERSISTED_CODE = "CHECKPOINT_NOT_PERSISTED"
DECISION_NOT_PERSISTED_CODE = "DECISION_NOT_PERSISTED"
STILL_WAITING_CODE = "STILL_WAITING"
INPUT_CHANGED_STOP_CODE = "INPUT_CHANGED_STOP"
RESULT_SUPERSEDED_CODE = "RESULT_SUPERSEDED"
PATH_ALREADY_STOPPED_CODE = "PATH_ALREADY_STOPPED"
RESUME_CONFLICT_CODE = "RESUME_CONFLICT"
RESUME_KEY_REQUIRED_CODE = "RESUME_KEY_REQUIRED"
RESUME_FAILED_CODE = "RESUME_FAILED"
RESUME_STATE_CHANGED_CODE = "RESUME_STATE_CHANGED"
RESUME_ENQUEUED_CODE = "RESUME_ENQUEUED"

MAX_REASON_LENGTH = 500
MAX_KEY_LENGTH = 200
MAX_DETAIL_LENGTH = 500

DEFAULT_HISTORY_LIMIT = 200
MAX_HISTORY_LIMIT = 500

# 与迁移 0023_human_resume 保持一致；使用 IF NOT EXISTS，
# 迁移未执行时按需补建，应用先于迁移建表后迁移仍可重复执行。
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS human_resume_waits (
        wait_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        thread_id TEXT NOT NULL,
        input_generation INTEGER NOT NULL,
        input_version TEXT NOT NULL,
        checkpoint_id TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'WAITING'
            CHECK (status IN ('WAITING', 'RESUMED', 'STOPPED', 'SUPERSEDED')),
        waiting_reason TEXT,
        lease_owner TEXT,
        lease_until TIMESTAMPTZ,
        slot_released BOOLEAN NOT NULL DEFAULT TRUE,
        released_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, task_id, thread_id, input_generation)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_human_resume_waits_product "
    "ON human_resume_waits (scope_id, product_id, status)",
    """
    CREATE TABLE IF NOT EXISTS human_resume_requests (
        request_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        thread_id TEXT NOT NULL,
        input_generation INTEGER NOT NULL,
        decision_id TEXT NOT NULL,
        resume_key TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'PENDING'
            CHECK (status IN ('PENDING', 'ENQUEUED', 'REJECTED', 'FAILED')),
        outcome_code TEXT,
        detail TEXT NOT NULL DEFAULT '{}',
        enqueued_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, resume_key),
        UNIQUE (scope_id, task_id, thread_id, decision_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_human_resume_requests_task "
    "ON human_resume_requests (scope_id, task_id, status)",
    """
    CREATE TABLE IF NOT EXISTS human_resume_events (
        event_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        thread_id TEXT NOT NULL,
        wait_id TEXT,
        request_id TEXT,
        kind TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '{}',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_human_resume_events_task "
    "ON human_resume_events (scope_id, task_id, created_at, event_id)",
)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False


class ResumeStoreError(RuntimeError):
    """恢复存储不可用；调用方应返回通用错误，不泄漏细节。"""


class WaitStateChangedError(RuntimeError):
    """等待记录的状态已被别处改写：本次协调必须放弃，不能覆盖。"""

    def __init__(self, wait_id: str, expected_status: str) -> None:
        super().__init__("human resume wait state changed")
        self.wait_id = wait_id
        self.expected_status = expected_status


class RequestStateChangedError(RuntimeError):
    """恢复请求的状态已被别处改写：本次协调必须放弃，不能重复入队。"""

    def __init__(self, request_id: str, expected_status: str) -> None:
        super().__init__("human resume request state changed")
        self.request_id = request_id
        self.expected_status = expected_status


class DuplicateResumeError(RuntimeError):
    """同一条决定已经有一次有效继续：不允许产生第二次。"""


# --- 小工具 -------------------------------------------------------------


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    return str(value)


def _loads_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    try:
        parsed = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _text(value: Any, limit: int) -> str:
    if value is None:
        return ""
    return str(value).strip()[:limit]


_TIMESTAMP_FIELDS = (
    "lease_until",
    "released_at",
    "enqueued_at",
    "created_at",
    "updated_at",
)


def _normalize_stored(record: dict[str, Any]) -> dict[str, Any]:
    """内存替身读回时与 PostgreSQL 行映射保持一致：时间列一律输出 ISO 字符串。"""
    for name in _TIMESTAMP_FIELDS:
        if name in record:
            record[name] = _iso(record[name])
    return record


# --- 存储表面 -----------------------------------------------------------

_WAIT_COLUMNS = (
    "wait_id, scope_id, product_id, task_id, thread_id, input_generation, "
    "input_version, checkpoint_id, status, waiting_reason, lease_owner, lease_until, "
    "slot_released, released_at, created_at, updated_at"
)
_REQUEST_COLUMNS = (
    "request_id, scope_id, product_id, task_id, thread_id, input_generation, "
    "decision_id, resume_key, request_fingerprint, status, outcome_code, detail, "
    "enqueued_at, created_at, updated_at"
)
_EVENT_COLUMNS = (
    "event_id, scope_id, product_id, task_id, thread_id, wait_id, request_id, kind, "
    "detail, created_at"
)


def _wait_row(row: Any) -> dict[str, Any]:
    keys = _WAIT_COLUMNS.split(", ")
    record = dict(zip(keys, row))
    record["input_generation"] = int(record["input_generation"])
    record["slot_released"] = bool(record["slot_released"])
    record["lease_until"] = _iso(record["lease_until"])
    record["released_at"] = _iso(record["released_at"])
    record["created_at"] = _iso(record["created_at"])
    record["updated_at"] = _iso(record["updated_at"])
    return record


def _request_row(row: Any) -> dict[str, Any]:
    keys = _REQUEST_COLUMNS.split(", ")
    record = dict(zip(keys, row))
    record["input_generation"] = int(record["input_generation"])
    record["detail"] = _loads_dict(record["detail"])
    record["enqueued_at"] = _iso(record["enqueued_at"])
    record["created_at"] = _iso(record["created_at"])
    record["updated_at"] = _iso(record["updated_at"])
    return record


def _event_row(row: Any) -> dict[str, Any]:
    keys = _EVENT_COLUMNS.split(", ")
    record = dict(zip(keys, row))
    record["detail"] = _loads_dict(record["detail"])
    record["created_at"] = _iso(record["created_at"])
    return record


class ResumeStore:
    """恢复协调存储的读写表面。

    PostgreSQL 实现与内存替身实现同一组方法；服务层只依赖这一组方法。
    ``commit`` 是唯一的写入口：等待记录、恢复请求与历史事件在**同一个事务**里提交。
    """

    def find_wait(
        self, scope_id: str, task_id: str, thread_id: str, input_generation: int
    ) -> dict[str, Any] | None:
        raise NotImplementedError

    def list_waits(
        self, scope_id: str, product_id: str | None = None, task_id: str | None = None
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def find_request(self, scope_id: str, resume_key: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def find_request_by_decision(
        self, scope_id: str, task_id: str, thread_id: str, decision_id: str
    ) -> dict[str, Any] | None:
        raise NotImplementedError

    def list_requests(
        self, scope_id: str, product_id: str | None = None, task_id: str | None = None
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def list_events(
        self, scope_id: str, product_id: str | None = None, task_id: str | None = None
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError


_WAIT_INSERT = (
    "INSERT INTO human_resume_waits (wait_id, scope_id, product_id, task_id, "
    "thread_id, input_generation, input_version, checkpoint_id, status, "
    "waiting_reason, lease_owner, lease_until, slot_released, released_at) "
    "VALUES (:wait_id, :scope_id, :product_id, :task_id, :thread_id, "
    ":input_generation, :input_version, :checkpoint_id, :status, :waiting_reason, "
    ":lease_owner, :lease_until, :slot_released, :released_at)"
)
_REQUEST_INSERT = (
    "INSERT INTO human_resume_requests (request_id, scope_id, product_id, task_id, "
    "thread_id, input_generation, decision_id, resume_key, request_fingerprint, "
    "status, outcome_code, detail, enqueued_at) "
    "VALUES (:request_id, :scope_id, :product_id, :task_id, :thread_id, "
    ":input_generation, :decision_id, :resume_key, :request_fingerprint, :status, "
    ":outcome_code, :detail, :enqueued_at)"
)
_EVENT_INSERT = (
    "INSERT INTO human_resume_events (event_id, scope_id, product_id, task_id, "
    "thread_id, wait_id, request_id, kind, detail) "
    "VALUES (:event_id, :scope_id, :product_id, :task_id, :thread_id, :wait_id, "
    ":request_id, :kind, :detail)"
)

_WAIT_UPDATE_FIELDS = (
    "status",
    "waiting_reason",
    "lease_owner",
    "lease_until",
    "slot_released",
    "released_at",
)
_REQUEST_UPDATE_FIELDS = ("status", "outcome_code", "detail", "enqueued_at")


class PostgresResumeStore(ResumeStore):
    """PostgreSQL 恢复存储；表结构与迁移 0023 一致。

    ``commit`` 把整束写入放进**一个** ``engine.begin()`` 事务：任何一步失败整束回滚，
    不留半套。等待与请求的状态推进都带 ``status = :expected`` 条件，影响行数为 0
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
                raise ResumeStoreError("human resume storage unavailable") from exc
            try:
                with engine.begin() as connection:
                    for statement in SCHEMA_STATEMENTS:
                        connection.execute(text(statement))
            except ResumeStoreError:
                raise
            except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
                raise ResumeStoreError("human resume storage unavailable") from exc
            finally:
                engine.dispose()
            _SCHEMA_READY = True

    @contextmanager
    def _connection(self, *, write: bool) -> Iterator[Any]:
        self._prepare_schema()
        try:
            engine = create_database_engine()
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
            raise ResumeStoreError("human resume storage unavailable") from exc
        try:
            if write:
                with engine.begin() as connection:
                    yield connection
            else:
                with engine.connect() as connection:
                    yield connection
        except (
            ResumeStoreError,
            WaitStateChangedError,
            RequestStateChangedError,
            DuplicateResumeError,
        ):
            raise
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
            raise ResumeStoreError("human resume storage unavailable") from exc
        finally:
            engine.dispose()

    def find_wait(
        self, scope_id: str, task_id: str, thread_id: str, input_generation: int
    ) -> dict[str, Any] | None:
        with self._connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {_WAIT_COLUMNS} FROM human_resume_waits "
                    "WHERE scope_id = :scope_id AND task_id = :task_id "
                    "AND thread_id = :thread_id AND input_generation = :generation"
                ),
                {
                    "scope_id": scope_id,
                    "task_id": task_id,
                    "thread_id": thread_id,
                    "generation": int(input_generation),
                },
            ).first()
        return None if row is None else _wait_row(row)

    def _list(
        self,
        table: str,
        columns: str,
        scope_id: str,
        product_id: str | None,
        task_id: str | None,
        order: str,
    ) -> list[Any]:
        clause = "WHERE scope_id = :scope_id"
        params: dict[str, Any] = {"scope_id": scope_id}
        if product_id is not None:
            clause += " AND product_id = :product_id"
            params["product_id"] = product_id
        if task_id is not None:
            clause += " AND task_id = :task_id"
            params["task_id"] = task_id
        with self._connection(write=False) as connection:
            return connection.execute(
                text(f"SELECT {columns} FROM {table} {clause} ORDER BY {order}"),
                params,
            ).all()

    def list_waits(
        self, scope_id: str, product_id: str | None = None, task_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._list(
            "human_resume_waits",
            _WAIT_COLUMNS,
            scope_id,
            product_id,
            task_id,
            "created_at, wait_id",
        )
        return [_wait_row(row) for row in rows]

    def find_request(self, scope_id: str, resume_key: str) -> dict[str, Any] | None:
        with self._connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {_REQUEST_COLUMNS} FROM human_resume_requests "
                    "WHERE scope_id = :scope_id AND resume_key = :resume_key"
                ),
                {"scope_id": scope_id, "resume_key": resume_key},
            ).first()
        return None if row is None else _request_row(row)

    def find_request_by_decision(
        self, scope_id: str, task_id: str, thread_id: str, decision_id: str
    ) -> dict[str, Any] | None:
        with self._connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {_REQUEST_COLUMNS} FROM human_resume_requests "
                    "WHERE scope_id = :scope_id AND task_id = :task_id "
                    "AND thread_id = :thread_id AND decision_id = :decision_id"
                ),
                {
                    "scope_id": scope_id,
                    "task_id": task_id,
                    "thread_id": thread_id,
                    "decision_id": decision_id,
                },
            ).first()
        return None if row is None else _request_row(row)

    def list_requests(
        self, scope_id: str, product_id: str | None = None, task_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._list(
            "human_resume_requests",
            _REQUEST_COLUMNS,
            scope_id,
            product_id,
            task_id,
            "created_at, request_id",
        )
        return [_request_row(row) for row in rows]

    def list_events(
        self, scope_id: str, product_id: str | None = None, task_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._list(
            "human_resume_events",
            _EVENT_COLUMNS,
            scope_id,
            product_id,
            task_id,
            "created_at, event_id",
        )
        return [_event_row(row) for row in rows]

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        with self._connection(write=True) as connection:
            for row in bundle.get("waits") or []:
                connection.execute(text(_WAIT_INSERT), dict(row))

            for update in bundle.get("wait_updates") or []:
                fields = dict(update.get("fields") or {})
                assignments = ", ".join(
                    f"{name} = :{name}" for name in _WAIT_UPDATE_FIELDS if name in fields
                )
                if not assignments:
                    continue
                params = {name: fields[name] for name in _WAIT_UPDATE_FIELDS if name in fields}
                params.update(
                    {
                        "wait_id": update["wait_id"],
                        "expected": update["expected_status"],
                        "now": _now(),
                    }
                )
                result = connection.execute(
                    text(
                        f"UPDATE human_resume_waits SET {assignments}, "
                        "updated_at = :now WHERE wait_id = :wait_id "
                        "AND status = :expected"
                    ),
                    params,
                )
                if not (result.rowcount and result.rowcount > 0):
                    raise WaitStateChangedError(
                        update["wait_id"], update["expected_status"]
                    )

            for row in bundle.get("requests") or []:
                params = dict(row)
                params["detail"] = _canonical_json(row.get("detail") or {})
                try:
                    connection.execute(text(_REQUEST_INSERT), params)
                except Exception as exc:  # noqa: BLE001 - 唯一锚点冲突即重复继续
                    if "duplicate key" in str(exc).lower() or "unique" in str(exc).lower():
                        raise DuplicateResumeError("resume already coordinated") from exc
                    raise

            for update in bundle.get("request_updates") or []:
                fields = dict(update.get("fields") or {})
                if "detail" in fields:
                    fields["detail"] = _canonical_json(fields["detail"] or {})
                assignments = ", ".join(
                    f"{name} = :{name}"
                    for name in _REQUEST_UPDATE_FIELDS
                    if name in fields
                )
                if not assignments:
                    continue
                params = {
                    name: fields[name]
                    for name in _REQUEST_UPDATE_FIELDS
                    if name in fields
                }
                params.update(
                    {
                        "request_id": update["request_id"],
                        "expected": update["expected_status"],
                        "now": _now(),
                    }
                )
                result = connection.execute(
                    text(
                        f"UPDATE human_resume_requests SET {assignments}, "
                        "updated_at = :now WHERE request_id = :request_id "
                        "AND status = :expected"
                    ),
                    params,
                )
                if not (result.rowcount and result.rowcount > 0):
                    raise RequestStateChangedError(
                        update["request_id"], update["expected_status"]
                    )

            for row in bundle.get("events") or []:
                params = dict(row)
                params["detail"] = _canonical_json(row.get("detail") or {})
                connection.execute(text(_EVENT_INSERT), params)
        return {"committed": True}


class InMemoryResumeStore(ResumeStore):
    """内存替身：语义与 PostgreSQL 实现逐条对应，供契约测试注入。

    ``commit`` 先整体校验（唯一锚点与期望状态）再整体落库：任何一步不满足都不产生
    半套写入。``writes`` 记录每一次写调用，供「等待节点重跑路径零副作用」的断言使用。
    生产路径只使用 ``PostgresResumeStore``；本实现不替代落库。
    """

    def __init__(self) -> None:
        self.waits: dict[tuple[str, str, str, int], dict[str, Any]] = {}
        self.requests: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.writes: list[str] = []

    def find_wait(
        self, scope_id: str, task_id: str, thread_id: str, input_generation: int
    ) -> dict[str, Any] | None:
        found = self.waits.get((scope_id, task_id, thread_id, int(input_generation)))
        return None if found is None else _normalize_stored(dict(found))

    @staticmethod
    def _scoped(
        rows: list[dict[str, Any]],
        scope_id: str,
        product_id: str | None,
        task_id: str | None,
    ) -> list[dict[str, Any]]:
        return [
            _normalize_stored(dict(row))
            for row in rows
            if row["scope_id"] == scope_id
            and (product_id is None or row["product_id"] == product_id)
            and (task_id is None or row["task_id"] == task_id)
        ]

    def list_waits(
        self, scope_id: str, product_id: str | None = None, task_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._scoped(list(self.waits.values()), scope_id, product_id, task_id)
        rows.sort(key=lambda row: (row["created_at"] or "", row["wait_id"]))
        return rows

    def find_request(self, scope_id: str, resume_key: str) -> dict[str, Any] | None:
        for row in self.requests.values():
            if row["scope_id"] == scope_id and row["resume_key"] == resume_key:
                return _normalize_stored(dict(row))
        return None

    def find_request_by_decision(
        self, scope_id: str, task_id: str, thread_id: str, decision_id: str
    ) -> dict[str, Any] | None:
        for row in self.requests.values():
            if (
                row["scope_id"] == scope_id
                and row["task_id"] == task_id
                and row["thread_id"] == thread_id
                and row["decision_id"] == decision_id
            ):
                return _normalize_stored(dict(row))
        return None

    def list_requests(
        self, scope_id: str, product_id: str | None = None, task_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._scoped(list(self.requests.values()), scope_id, product_id, task_id)
        rows.sort(key=lambda row: (row["created_at"] or "", row["request_id"]))
        return rows

    def list_events(
        self, scope_id: str, product_id: str | None = None, task_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._scoped(list(self.events), scope_id, product_id, task_id)
        rows.sort(key=lambda row: (row["created_at"] or "", row["event_id"]))
        return rows

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        self.writes.append("commit")
        waits = list(bundle.get("waits") or [])
        wait_updates = list(bundle.get("wait_updates") or [])
        requests = list(bundle.get("requests") or [])
        request_updates = list(bundle.get("request_updates") or [])
        events = list(bundle.get("events") or [])

        # 1. 整体校验：任何一条不满足就整束不写，内存替身同样不留半套。
        for row in waits:
            key = (
                row["scope_id"],
                row["task_id"],
                row["thread_id"],
                int(row["input_generation"]),
            )
            if key in self.waits:
                raise DuplicateResumeError("wait already recorded")

        for update in wait_updates:
            current = next(
                (row for row in self.waits.values() if row["wait_id"] == update["wait_id"]),
                None,
            )
            if current is None or current["status"] != update["expected_status"]:
                raise WaitStateChangedError(update["wait_id"], update["expected_status"])

        for row in requests:
            if self.find_request(row["scope_id"], row["resume_key"]) is not None:
                raise DuplicateResumeError("resume key already used")
            if (
                self.find_request_by_decision(
                    row["scope_id"], row["task_id"], row["thread_id"], row["decision_id"]
                )
                is not None
            ):
                raise DuplicateResumeError("decision already coordinated")

        for update in request_updates:
            current = self.requests.get(update["request_id"])
            if current is None or current["status"] != update["expected_status"]:
                raise RequestStateChangedError(
                    update["request_id"], update["expected_status"]
                )

        # 2. 全部校验通过后才开始落库。
        for row in waits:
            key = (
                row["scope_id"],
                row["task_id"],
                row["thread_id"],
                int(row["input_generation"]),
            )
            self.waits[key] = {
                "wait_id": row["wait_id"],
                "scope_id": row["scope_id"],
                "product_id": row["product_id"],
                "task_id": row["task_id"],
                "thread_id": row["thread_id"],
                "input_generation": int(row["input_generation"]),
                "input_version": row["input_version"],
                "checkpoint_id": row["checkpoint_id"],
                "status": row["status"],
                "waiting_reason": row.get("waiting_reason"),
                "lease_owner": row.get("lease_owner"),
                "lease_until": row.get("lease_until"),
                "slot_released": bool(row.get("slot_released")),
                "released_at": row.get("released_at"),
                "created_at": _iso(_now()),
                "updated_at": _iso(_now()),
            }

        for update in wait_updates:
            for row in self.waits.values():
                if row["wait_id"] == update["wait_id"]:
                    row.update(dict(update.get("fields") or {}))
                    row["updated_at"] = _iso(_now())
                    break

        for row in requests:
            self.requests[row["request_id"]] = {
                "request_id": row["request_id"],
                "scope_id": row["scope_id"],
                "product_id": row["product_id"],
                "task_id": row["task_id"],
                "thread_id": row["thread_id"],
                "input_generation": int(row["input_generation"]),
                "decision_id": row["decision_id"],
                "resume_key": row["resume_key"],
                "request_fingerprint": row["request_fingerprint"],
                "status": row["status"],
                "outcome_code": row.get("outcome_code"),
                "detail": dict(row.get("detail") or {}),
                "enqueued_at": row.get("enqueued_at"),
                "created_at": _iso(_now()),
                "updated_at": _iso(_now()),
            }

        for update in request_updates:
            current = self.requests[update["request_id"]]
            current.update(dict(update.get("fields") or {}))
            current["updated_at"] = _iso(_now())

        for row in events:
            self.events.append(
                {
                    "event_id": row["event_id"],
                    "scope_id": row["scope_id"],
                    "product_id": row["product_id"],
                    "task_id": row["task_id"],
                    "thread_id": row["thread_id"],
                    "wait_id": row.get("wait_id"),
                    "request_id": row.get("request_id"),
                    "kind": row["kind"],
                    "detail": dict(row.get("detail") or {}),
                    "created_at": _iso(_now()),
                }
            )
        return {"committed": True}


_STORE: ResumeStore | None = None


def bind_store(store: ResumeStore | None) -> None:
    """测试注入内存替身；传 ``None`` 恢复按需解析。"""
    global _STORE
    _STORE = store


def _resolve_store() -> ResumeStore:
    if _STORE is not None:
        return _STORE
    return PostgresResumeStore()


def _resolve_workflow_store(workflow_store: Any | None) -> Any:
    return (
        workflow_store
        if workflow_store is not None
        else understanding_workflow._resolve_store()
    )


def _resolve_review_store(review_store: Any | None) -> Any:
    return review_store if review_store is not None else evidence_review._resolve_store()


# --- 结果与视图 ---------------------------------------------------------


@dataclass
class ResumeOutcome:
    """一次恢复协调的完整结果：HTTP 状态码、响应体与是否已重新入队。"""

    status_code: int
    body: dict[str, Any]
    succeeded: bool


def _guarantees() -> dict[str, Any]:
    """结构性保证：恢复只推进执行，不确认事实，也不覆盖人工结果。"""
    return {
        "auto_confirm": AUTO_CONFIRM,
        "human_only": HUMAN_ONLY,
        "machine_may_confirm": False,
        "may_overwrite_human_results": False,
        "resumes_original_thread": True,
        "restarts_only_unfinished_work": True,
        "single_effective_continuation": True,
        "releases_lease_while_waiting": True,
        "wait_node_is_pure_interrupt": True,
        "claims_single_billing": False,
    }


def _wait_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "wait_id": row["wait_id"],
        "scope_id": row["scope_id"],
        "product_id": row["product_id"],
        "task_id": row["task_id"],
        "thread_id": row["thread_id"],
        "input_generation": int(row["input_generation"]),
        "input_version": row["input_version"],
        "checkpoint_id": row["checkpoint_id"],
        "status": row["status"],
        "status_label": WAIT_STATUS_LABELS.get(row["status"], row["status"]),
        "waiting_reason": row.get("waiting_reason"),
        "lease_owner": row.get("lease_owner"),
        "lease_until": row.get("lease_until"),
        "slot_released": bool(row.get("slot_released")),
        "released_at": row.get("released_at"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _request_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "request_id": row["request_id"],
        "scope_id": row["scope_id"],
        "product_id": row["product_id"],
        "task_id": row["task_id"],
        "thread_id": row["thread_id"],
        "input_generation": int(row["input_generation"]),
        "decision_id": row["decision_id"],
        "resume_key": row["resume_key"],
        "status": row["status"],
        "status_label": REQUEST_STATUS_LABELS.get(row["status"], row["status"]),
        "outcome_code": row.get("outcome_code"),
        "detail": dict(row.get("detail") or {}),
        "enqueued_at": row.get("enqueued_at"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _event_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "event_id": row["event_id"],
        "scope_id": row["scope_id"],
        "product_id": row["product_id"],
        "task_id": row["task_id"],
        "thread_id": row["thread_id"],
        "wait_id": row.get("wait_id"),
        "request_id": row.get("request_id"),
        "kind": row["kind"],
        "detail": dict(row.get("detail") or {}),
        "created_at": row.get("created_at"),
    }


def _latest_issue_states(states: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """每个（商品、issue_key）取最后一次出现；历史出现仍留在原列表里。"""
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for row in states:
        key = (row["product_id"], row["issue_key"])
        current = latest.get(key)
        if current is None or int(row["occurrence"]) > int(current["occurrence"]):
            latest[key] = row
    return list(latest.values())


def _pending_work(
    states: list[dict[str, Any]],
    facts: list[dict[str, Any]],
    observations: list[dict[str, Any]],
) -> dict[str, Any]:
    """恢复前重读问题、事实与观测：仍待补充就继续等待，不重新入队。"""
    latest = _latest_issue_states(states)
    open_rows = [row for row in latest if row["status"] not in evidence_review.RESOLVED_STATUSES]
    blocking_open = [row for row in open_rows if bool(row["blocking"])]
    waiting = [row for row in latest if row["status"] == evidence_review.ISSUE_WAITING]
    pending_observations = [
        row
        for row in observations
        if row["status"] == evidence_review.OBS_STATUS_PENDING_REVIEW
    ]
    facts_needing_recheck = [row for row in facts if bool(row["needs_recheck"])]
    return {
        "blocking_open": len(blocking_open),
        "waiting": len(waiting),
        "pending_observations": len(pending_observations),
        "facts_needing_recheck": len(facts_needing_recheck),
        "blocking_issue_keys": sorted({str(row["issue_key"]) for row in blocking_open}),
        "waiting_issue_keys": sorted({str(row["issue_key"]) for row in waiting}),
        "ready": not (
            blocking_open or waiting or pending_observations or facts_needing_recheck
        ),
    }


def _event(
    *,
    scope_id: str,
    product_id: str,
    task_id: str,
    thread_id: str,
    kind: str,
    wait_id: str | None = None,
    request_id: str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "event_id": f"hre-{uuid.uuid4().hex[:16]}",
        "scope_id": scope_id,
        "product_id": product_id,
        "task_id": task_id,
        "thread_id": thread_id,
        "wait_id": wait_id,
        "request_id": request_id,
        "kind": kind,
        "detail": dict(detail or {}),
    }


def _history(
    active_store: ResumeStore,
    scope_id: str,
    product_id: str,
    task_id: str,
    limit: int = DEFAULT_HISTORY_LIMIT,
) -> list[dict[str, Any]]:
    rows = active_store.list_events(scope_id, product_id, task_id)
    return [_event_view(row) for row in rows[-int(limit) :]]


def _body(
    *,
    scope_id: str,
    product_id: str,
    task_id: str,
    thread_id: str,
    wait: dict[str, Any] | None,
    request: dict[str, Any] | None,
    events: list[dict[str, Any]],
    **extra: Any,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "resume_version": RESUME_VERSION,
        "capability": CAPABILITY,
        "mode": RESUME_MODE,
        "scope_id": scope_id,
        "product_id": product_id,
        "task_id": task_id,
        "thread_id": thread_id,
        "wait": None if wait is None else _wait_view(wait),
        "request": None if request is None else _request_view(request),
        "history": events,
        "guarantees": _guarantees(),
    }
    # 调用方用 ``**detail`` 展开补充字段：先合并再更新，避免与固定键撞名。
    body.update(dict(extra.pop("detail", {}) or {}))
    body.update(extra)
    return body


# --- 等待节点：只做中断 -------------------------------------------------


def hold_for_human(
    *,
    scope_id: str,
    product_id: str,
    task_id: str,
    thread_id: str,
    checkpoint_id: str,
    waiting_reason: str,
    input_generation: int | None = None,
    lease_owner: str | None = None,
    lease_until: Any = None,
    store: ResumeStore | None = None,
    workflow_store: Any | None = None,
) -> ResumeOutcome:
    """等待节点：把一次运行中断在人工等待上，并释放租约与执行槽。

    **重跑路径是纯中断**：同一（任务、线程、输入代次）已有等待记录时直接返回原记录，
    不写决定、不调用模型、不创建文件，也不产生任何存储写入 —— 这是本函数唯一的
    早退闸门，任何重试或重放都从这里短路。

    首次进入等待时先确认检查点**已持久化**，再在同一个事务里记录等待、释放租约与
    执行槽并追加历史。
    """
    try:
        return _hold_for_human(
            scope_id=scope_id,
            product_id=product_id,
            task_id=task_id,
            thread_id=thread_id,
            checkpoint_id=checkpoint_id,
            waiting_reason=waiting_reason,
            input_generation=input_generation,
            lease_owner=lease_owner,
            lease_until=lease_until,
            store=store,
            workflow_store=workflow_store,
        )
    except DuplicateResumeError:
        # 另一处已经记录了同一次等待：按纯中断处理，不产生第二次写入。
        active_store = store if store is not None else _resolve_store()
        active_workflow = _resolve_workflow_store(workflow_store)
        thread = active_workflow.get_thread(thread_id)
        generation = (
            int(thread["input_generation"])
            if thread is not None
            else int(input_generation or 0)
        )
        existing = active_store.find_wait(scope_id, task_id, thread_id, generation)
        return ResumeOutcome(
            200,
            _body(
                scope_id=scope_id,
                product_id=product_id,
                task_id=task_id,
                thread_id=thread_id,
                wait=existing,
                request=None,
                events=_history(active_store, scope_id, product_id, task_id),
                rerun=True,
                interrupted=True,
                resumed=False,
                side_effects=[],
                writes=0,
            ),
            False,
        )
    except (WaitStateChangedError, RequestStateChangedError):
        return ResumeOutcome(
            409,
            {
                "code": RESUME_STATE_CHANGED_CODE,
                "message": "等待记录已被别处改写，本次未写入。",
            },
            False,
        )


def _hold_for_human(
    *,
    scope_id: str,
    product_id: str,
    task_id: str,
    thread_id: str,
    checkpoint_id: str,
    waiting_reason: str,
    input_generation: int | None = None,
    lease_owner: str | None = None,
    lease_until: Any = None,
    store: ResumeStore | None = None,
    workflow_store: Any | None = None,
) -> ResumeOutcome:
    active_store = store if store is not None else _resolve_store()
    active_workflow = _resolve_workflow_store(workflow_store)

    thread = active_workflow.get_thread(thread_id)
    if (
        thread is None
        or thread["scope_id"] != scope_id
        or thread["product_id"] != product_id
        or thread["task_id"] != task_id
    ):
        return ResumeOutcome(
            404,
            {
                "code": THREAD_NOT_FOUND_CODE,
                "message": "指定的工作流线程不存在",
            },
            False,
        )

    generation = int(thread["input_generation"])
    if input_generation is not None and int(input_generation) != generation:
        return ResumeOutcome(
            422,
            {
                "code": CHECKPOINT_NOT_PERSISTED_CODE,
                "message": "输入代次与线程不一致，不能在中途改写等待记录",
            },
            False,
        )

    existing = active_store.find_wait(scope_id, task_id, thread_id, generation)
    if existing is not None:
        # 纯中断闸门：重跑同一代次不产生任何写入、模型调用或文件。
        return ResumeOutcome(
            200,
            _body(
                scope_id=scope_id,
                product_id=product_id,
                task_id=task_id,
                thread_id=thread_id,
                wait=existing,
                request=None,
                events=_history(active_store, scope_id, product_id, task_id),
                rerun=True,
                interrupted=True,
                resumed=False,
                side_effects=[],
                writes=0,
            ),
            False,
        )

    checkpoint = next(
        (
            row
            for row in active_workflow.list_checkpoints(thread_id)
            if row["checkpoint_id"] == checkpoint_id
        ),
        None,
    )
    if checkpoint is None or checkpoint["status"] == understanding_workflow.CHECKPOINT_RUNNING:
        # 检查点还没持久化：不能进入等待，也不能入队。
        return ResumeOutcome(
            409,
            {
                "code": CHECKPOINT_NOT_PERSISTED_CODE,
                "message": "检查点尚未持久化，不能进入人工等待",
                "thread_id": thread_id,
                "checkpoint_id": checkpoint_id,
            },
            False,
        )

    if active_workflow.newer_thread(task_id, generation) is not None:
        return ResumeOutcome(
            409,
            {
                "code": RESULT_SUPERSEDED_CODE,
                "message": "已有更新的输入代次，旧线程不再进入等待",
                "thread_id": thread_id,
            },
            False,
        )

    wait_row = {
        "wait_id": f"hrw-{uuid.uuid4().hex[:16]}",
        "scope_id": scope_id,
        "product_id": product_id,
        "task_id": task_id,
        "thread_id": thread_id,
        "input_generation": generation,
        "input_version": thread["input_version"],
        "checkpoint_id": checkpoint_id,
        "status": WAIT_WAITING,
        "waiting_reason": _text(waiting_reason, MAX_REASON_LENGTH) or None,
        # 进入等待即释放租约与执行槽：等待中的任务不参与领取。
        "lease_owner": None,
        "lease_until": None,
        "slot_released": True,
        "released_at": _iso(_now()),
    }
    released = {
        "released_lease_owner": _text(lease_owner, MAX_KEY_LENGTH) or None,
        "released_lease_until": _iso(lease_until),
        "slot_released": True,
    }
    active_store.commit(
        {
            "waits": [wait_row],
            "events": [
                _event(
                    scope_id=scope_id,
                    product_id=product_id,
                    task_id=task_id,
                    thread_id=thread_id,
                    kind=EVENT_WAIT_ENTERED,
                    wait_id=wait_row["wait_id"],
                    detail={
                        "checkpoint_id": checkpoint_id,
                        "input_generation": generation,
                        "waiting_reason": wait_row["waiting_reason"],
                    },
                ),
                _event(
                    scope_id=scope_id,
                    product_id=product_id,
                    task_id=task_id,
                    thread_id=thread_id,
                    kind=EVENT_LEASE_RELEASED,
                    wait_id=wait_row["wait_id"],
                    detail=released,
                ),
            ],
        }
    )

    stored = active_store.find_wait(scope_id, task_id, thread_id, generation) or wait_row
    return ResumeOutcome(
        200,
        _body(
            scope_id=scope_id,
            product_id=product_id,
            task_id=task_id,
            thread_id=thread_id,
            wait=stored,
            request=None,
            events=_history(active_store, scope_id, product_id, task_id),
            rerun=False,
            interrupted=True,
            resumed=False,
            side_effects=["wait_recorded", "lease_released", "slot_released"],
            writes=1,
        ),
        True,
    )


# --- 恢复协调 -----------------------------------------------------------


def _stop_path(
    *,
    active_store: ResumeStore,
    scope_id: str,
    product_id: str,
    task_id: str,
    thread_id: str,
    wait: dict[str, Any],
    decision_id: str,
    resume_key: str,
    fingerprint: str,
    generation: int,
    existing_request: dict[str, Any] | None,
    wait_status: str,
    code: str,
    message: str,
    detail: dict[str, Any],
    status_code: int,
) -> ResumeOutcome:
    """停止旧路径并明确拒绝：历史留痕，人工结果原样保留。"""
    request_id = (
        existing_request["request_id"]
        if existing_request is not None
        else f"hrq-{uuid.uuid4().hex[:16]}"
    )
    events = [
        _event(
            scope_id=scope_id,
            product_id=product_id,
            task_id=task_id,
            thread_id=thread_id,
            kind=EVENT_PATH_STOPPED,
            wait_id=wait["wait_id"],
            request_id=request_id,
            detail=dict(detail, code=code),
        ),
        _event(
            scope_id=scope_id,
            product_id=product_id,
            task_id=task_id,
            thread_id=thread_id,
            kind=EVENT_RESUME_REJECTED,
            wait_id=wait["wait_id"],
            request_id=request_id,
            detail=dict(detail, code=code),
        ),
    ]
    if existing_request is None:
        active_store.commit(
            {
                "requests": [
                    {
                        "request_id": request_id,
                        "scope_id": scope_id,
                        "product_id": product_id,
                        "task_id": task_id,
                        "thread_id": thread_id,
                        "input_generation": generation,
                        "decision_id": decision_id,
                        "resume_key": resume_key,
                        "request_fingerprint": fingerprint,
                        "status": REQ_REJECTED,
                        "outcome_code": code,
                        "detail": dict(detail),
                        "enqueued_at": None,
                    }
                ],
                "wait_updates": [
                    {
                        "wait_id": wait["wait_id"],
                        "expected_status": wait["status"],
                        "fields": {"status": wait_status},
                    }
                ],
                "events": events,
            }
        )
    else:
        active_store.commit(
            {
                "request_updates": [
                    {
                        "request_id": request_id,
                        "expected_status": existing_request["status"],
                        "fields": {
                            "status": REQ_REJECTED,
                            "outcome_code": code,
                            "detail": dict(detail),
                        },
                    }
                ],
                "wait_updates": [
                    {
                        "wait_id": wait["wait_id"],
                        "expected_status": wait["status"],
                        "fields": {"status": wait_status},
                    }
                ],
                "events": events,
            }
        )

    stored_wait = active_store.find_wait(
        scope_id, task_id, thread_id, generation
    ) or wait
    stored_request = active_store.find_request(scope_id, resume_key)
    return ResumeOutcome(
        status_code,
        _body(
            scope_id=scope_id,
            product_id=product_id,
            task_id=task_id,
            thread_id=thread_id,
            wait=stored_wait,
            request=stored_request,
            events=_history(active_store, scope_id, product_id, task_id),
            resumed=False,
            rejected=True,
            retryable=False,
            code=code,
            message=message,
            detail=detail,
        ),
        False,
    )


def coordinate_resume(
    *,
    scope_id: str,
    product_id: str,
    task_id: str,
    thread_id: str,
    decision_id: str,
    resume_key: str,
    current_input_version: str | None = None,
    enqueue: Callable[[dict[str, Any]], Any] | None = None,
    store: ResumeStore | None = None,
    workflow_store: Any | None = None,
    review_store: Any | None = None,
) -> ResumeOutcome:
    """恢复协调：决定与检查点都持久化之后，才以**原线程**重新入队一次。

    - 决定早到（决定已存、检查点未存）或检查点早到（等待已记录、决定未存）：继续等待，
      不入队；两者都就绪后只产生一次有效继续。
    - 重复请求：同一 ``resume_key`` 重放首次结果；同一决定换键重发时收敛到已有那一行。
    - 恢复失败：请求行先落库再入队；入队失败记为可重试，重试仍然只推进这一行。
    - 恢复前重读输入、问题与事实修订：仍待补充则继续等待；新资料让旧路径失效时
      **停止旧路径并提示重新核实**，不覆盖任何人工结果。
    """
    try:
        return _coordinate_resume(
            scope_id=scope_id,
            product_id=product_id,
            task_id=task_id,
            thread_id=thread_id,
            decision_id=decision_id,
            resume_key=resume_key,
            current_input_version=current_input_version,
            enqueue=enqueue,
            store=store,
            workflow_store=workflow_store,
            review_store=review_store,
        )
    except DuplicateResumeError:
        # 唯一锚点已被别处占用：收敛到已有那一行，不产生第二次继续。
        active_store = store if store is not None else _resolve_store()
        active_workflow = _resolve_workflow_store(workflow_store)
        thread = active_workflow.get_thread(thread_id)
        existing = active_store.find_request_by_decision(
            scope_id, task_id, thread_id, _text(decision_id, MAX_KEY_LENGTH)
        )
        wait = (
            None
            if thread is None
            else active_store.find_wait(
                scope_id, task_id, thread_id, int(thread["input_generation"])
            )
        )
        return ResumeOutcome(
            200,
            _body(
                scope_id=scope_id,
                product_id=product_id,
                task_id=task_id,
                thread_id=thread_id,
                wait=wait,
                request=existing,
                events=_history(active_store, scope_id, product_id, task_id),
                resumed=existing is not None and existing["status"] == REQ_ENQUEUED,
                rejected=existing is not None and existing["status"] == REQ_REJECTED,
                replayed=True,
                coordinated=True,
                still_waiting=False,
                code=(existing or {}).get("outcome_code"),
            ),
            existing is not None and existing["status"] == REQ_ENQUEUED,
        )
    except (WaitStateChangedError, RequestStateChangedError):
        return ResumeOutcome(
            409,
            {
                "code": RESUME_STATE_CHANGED_CODE,
                "message": "恢复状态已被别处改写，本次未入队；请按同一 resume_key 重试。",
                "retryable": True,
                "guarantees": _guarantees(),
            },
            False,
        )


def _coordinate_resume(
    *,
    scope_id: str,
    product_id: str,
    task_id: str,
    thread_id: str,
    decision_id: str,
    resume_key: str,
    current_input_version: str | None = None,
    enqueue: Callable[[dict[str, Any]], Any] | None = None,
    store: ResumeStore | None = None,
    workflow_store: Any | None = None,
    review_store: Any | None = None,
) -> ResumeOutcome:
    active_store = store if store is not None else _resolve_store()
    active_workflow = _resolve_workflow_store(workflow_store)
    active_review = _resolve_review_store(review_store)

    resume_key = _text(resume_key, MAX_KEY_LENGTH)
    decision_id = _text(decision_id, MAX_KEY_LENGTH)
    if not resume_key:
        return ResumeOutcome(
            422,
            {"code": RESUME_KEY_REQUIRED_CODE, "message": "缺少恢复标识 resume_key"},
            False,
        )
    if not decision_id:
        return ResumeOutcome(
            422,
            {
                "code": DECISION_NOT_PERSISTED_CODE,
                "message": "缺少决定标识 decision_id",
            },
            False,
        )

    # 指纹只标识「这一次继续的身份」，不含世界状态：资料变化不会变成键冲突。
    fingerprint = _digest(
        _canonical_json(
            {
                "scope_id": scope_id,
                "product_id": product_id,
                "task_id": task_id,
                "thread_id": thread_id,
                "decision_id": decision_id,
            }
        ).encode("utf-8")
    )

    thread = active_workflow.get_thread(thread_id)
    if (
        thread is None
        or thread["scope_id"] != scope_id
        or thread["product_id"] != product_id
        or thread["task_id"] != task_id
    ):
        return ResumeOutcome(
            404,
            {
                "code": THREAD_NOT_FOUND_CODE,
                "message": "指定的工作流线程不存在",
            },
            False,
        )
    generation = int(thread["input_generation"])

    # --- 幂等与去重：重复请求收敛为一次有效继续 -------------------------
    existing = active_store.find_request(scope_id, resume_key)
    if existing is not None and existing["request_fingerprint"] != fingerprint:
        return ResumeOutcome(
            409,
            {
                "code": RESUME_CONFLICT_CODE,
                "message": "相同 resume_key 的请求与首次提交不一致",
                "resume_key": resume_key,
            },
            False,
        )
    if existing is not None and existing["status"] in (REQ_ENQUEUED, REQ_REJECTED):
        stored_wait = active_store.find_wait(scope_id, task_id, thread_id, generation)
        return ResumeOutcome(
            200,
            _body(
                scope_id=scope_id,
                product_id=product_id,
                task_id=task_id,
                thread_id=thread_id,
                wait=stored_wait,
                request=existing,
                events=_history(active_store, scope_id, product_id, task_id),
                resumed=existing["status"] == REQ_ENQUEUED,
                rejected=existing["status"] == REQ_REJECTED,
                replayed=True,
                coordinated=True,
                still_waiting=False,
                code=existing.get("outcome_code"),
            ),
            existing["status"] == REQ_ENQUEUED,
        )

    by_decision = active_store.find_request_by_decision(
        scope_id, task_id, thread_id, decision_id
    )
    if by_decision is not None and (
        existing is None or by_decision["request_id"] != existing["request_id"]
    ):
        # 同一决定换了键重发：不再产生第二次继续，收敛到已有那一行。
        stored_wait = active_store.find_wait(scope_id, task_id, thread_id, generation)
        return ResumeOutcome(
            200,
            _body(
                scope_id=scope_id,
                product_id=product_id,
                task_id=task_id,
                thread_id=thread_id,
                wait=stored_wait,
                request=by_decision,
                events=_history(active_store, scope_id, product_id, task_id),
                resumed=by_decision["status"] == REQ_ENQUEUED,
                rejected=by_decision["status"] == REQ_REJECTED,
                replayed=True,
                coordinated=True,
                still_waiting=False,
                code=by_decision.get("outcome_code"),
            ),
            by_decision["status"] == REQ_ENQUEUED,
        )

    wait = active_store.find_wait(scope_id, task_id, thread_id, generation)
    if wait is None:
        # 等待节点还没落库（检查点未持久化）：决定早到也不能入队。
        return ResumeOutcome(
            409,
            {
                "code": CHECKPOINT_NOT_PERSISTED_CODE,
                "message": "等待记录尚未持久化，继续等待；两者都就绪后才会恢复",
                "thread_id": thread_id,
                "decision_id": decision_id,
                "still_waiting": True,
                "resumed": False,
                "guarantees": _guarantees(),
            },
            False,
        )

    if wait["status"] != WAIT_WAITING:
        stored_request = existing or by_decision
        return ResumeOutcome(
            409,
            _body(
                scope_id=scope_id,
                product_id=product_id,
                task_id=task_id,
                thread_id=thread_id,
                wait=wait,
                request=stored_request,
                events=_history(active_store, scope_id, product_id, task_id),
                resumed=False,
                rejected=True,
                retryable=False,
                code=PATH_ALREADY_STOPPED_CODE,
                message="这条路径已经结束，不能再次恢复",
            ),
            False,
        )

    # --- 恢复前重读输入：旧代次与新资料都会让旧路径停止 -----------------
    newer = active_workflow.newer_thread(task_id, generation)
    if newer is not None:
        return _stop_path(
            active_store=active_store,
            scope_id=scope_id,
            product_id=product_id,
            task_id=task_id,
            thread_id=thread_id,
            wait=wait,
            decision_id=decision_id,
            resume_key=resume_key,
            fingerprint=fingerprint,
            generation=generation,
            existing_request=existing,
            wait_status=WAIT_SUPERSEDED,
            code=RESULT_SUPERSEDED_CODE,
            message="已有更新的输入代次：旧路径已停止，请基于新代次重新核实。",
            detail={
                "newer_thread_id": newer["thread_id"],
                "newer_input_generation": int(newer["input_generation"]),
                "recheck_required": True,
                "overwrites_human_results": False,
            },
            status_code=409,
        )

    if (
        current_input_version is not None
        and str(current_input_version) != str(thread["input_version"])
    ):
        return _stop_path(
            active_store=active_store,
            scope_id=scope_id,
            product_id=product_id,
            task_id=task_id,
            thread_id=thread_id,
            wait=wait,
            decision_id=decision_id,
            resume_key=resume_key,
            fingerprint=fingerprint,
            generation=generation,
            existing_request=existing,
            wait_status=WAIT_STOPPED,
            code=INPUT_CHANGED_STOP_CODE,
            message="资料已更新：旧路径已停止，请重新核实后再恢复；已确认的事实不会被覆盖。",
            detail={
                "persisted_input_version": thread["input_version"],
                "current_input_version": str(current_input_version),
                "recheck_required": True,
                "overwrites_human_results": False,
            },
            status_code=409,
        )

    # --- 恢复前重读决定与检查点：两者都持久化后才继续 -------------------
    decisions = active_review.list_decisions(scope_id, product_id)
    decision = next(
        (row for row in decisions if row["decision_id"] == decision_id), None
    )
    if decision is None:
        return _still_waiting(
            active_store=active_store,
            scope_id=scope_id,
            product_id=product_id,
            task_id=task_id,
            thread_id=thread_id,
            wait=wait,
            code=DECISION_NOT_PERSISTED_CODE,
            message="人工决定尚未持久化，继续等待。",
            detail={"decision_id": decision_id},
        )

    checkpoints = active_workflow.list_checkpoints(thread_id)
    checkpoint = next(
        (
            row
            for row in checkpoints
            if row["checkpoint_id"] == wait["checkpoint_id"]
        ),
        None,
    )
    if checkpoint is None or checkpoint["status"] == understanding_workflow.CHECKPOINT_RUNNING:
        return _still_waiting(
            active_store=active_store,
            scope_id=scope_id,
            product_id=product_id,
            task_id=task_id,
            thread_id=thread_id,
            wait=wait,
            code=CHECKPOINT_NOT_PERSISTED_CODE,
            message="检查点尚未持久化，继续等待。",
            detail={"checkpoint_id": wait["checkpoint_id"]},
        )

    # --- 恢复前重读问题、事实与观测：仍待补充则继续等待 -----------------
    states = active_review.list_issue_states(scope_id, product_id)
    facts = active_review.list_facts(scope_id, product_id)
    observations = active_review.list_observations(scope_id, product_id)
    pending = _pending_work(states, facts, observations)
    if not pending["ready"]:
        return _still_waiting(
            active_store=active_store,
            scope_id=scope_id,
            product_id=product_id,
            task_id=task_id,
            thread_id=thread_id,
            wait=wait,
            code=STILL_WAITING_CODE,
            message="仍有待补充或待复核的内容，继续等待，不重新入队。",
            detail={"pending": pending},
        )

    # --- 两阶段：先落库「一次有效继续」的锚点，再入队 -------------------
    request_id = (
        existing["request_id"] if existing is not None else f"hrq-{uuid.uuid4().hex[:16]}"
    )
    anchor_detail = {
        "decision_id": decision_id,
        "checkpoint_id": wait["checkpoint_id"],
        "input_generation": generation,
        "pending": pending,
    }
    if existing is None:
        active_store.commit(
            {
                "requests": [
                    {
                        "request_id": request_id,
                        "scope_id": scope_id,
                        "product_id": product_id,
                        "task_id": task_id,
                        "thread_id": thread_id,
                        "input_generation": generation,
                        "decision_id": decision_id,
                        "resume_key": resume_key,
                        "request_fingerprint": fingerprint,
                        "status": REQ_PENDING,
                        "outcome_code": None,
                        "detail": dict(anchor_detail),
                        "enqueued_at": None,
                    }
                ],
                "events": [
                    _event(
                        scope_id=scope_id,
                        product_id=product_id,
                        task_id=task_id,
                        thread_id=thread_id,
                        kind=EVENT_RESUME_REQUESTED,
                        wait_id=wait["wait_id"],
                        request_id=request_id,
                        detail=dict(anchor_detail),
                    )
                ],
            }
        )
    else:
        active_store.commit(
            {
                "request_updates": [
                    {
                        "request_id": request_id,
                        "expected_status": existing["status"],
                        "fields": {
                            "status": REQ_PENDING,
                            "outcome_code": None,
                            "detail": dict(anchor_detail),
                        },
                    }
                ],
                "events": [
                    _event(
                        scope_id=scope_id,
                        product_id=product_id,
                        task_id=task_id,
                        thread_id=thread_id,
                        kind=EVENT_RESUME_REQUESTED,
                        wait_id=wait["wait_id"],
                        request_id=request_id,
                        detail=dict(anchor_detail),
                    )
                ],
            }
        )

    stored_request = active_store.find_request(scope_id, resume_key)
    if stored_request is None:  # pragma: no cover - 上面已确保落库
        raise ResumeStoreError("human resume storage unavailable")

    failure: str | None = None
    if enqueue is not None:
        # 入队回调必须按 request_id 幂等：重试只推进这一行，不产生第二次继续。
        try:
            enqueue(dict(stored_request))
        except Exception as exc:  # noqa: BLE001 - 入队失败记为可重试，不吞掉原因
            failure = _text(str(exc), MAX_DETAIL_LENGTH) or "enqueue failed"

    if failure is not None:
        active_store.commit(
            {
                "request_updates": [
                    {
                        "request_id": request_id,
                        "expected_status": REQ_PENDING,
                        "fields": {
                            "status": REQ_FAILED,
                            "outcome_code": RESUME_FAILED_CODE,
                            "detail": dict(anchor_detail, error=failure),
                        },
                    }
                ],
                "events": [
                    _event(
                        scope_id=scope_id,
                        product_id=product_id,
                        task_id=task_id,
                        thread_id=thread_id,
                        kind=EVENT_RESUME_FAILED,
                        wait_id=wait["wait_id"],
                        request_id=request_id,
                        detail={"error": failure},
                    )
                ],
            }
        )
        stored_wait = active_store.find_wait(scope_id, task_id, thread_id, generation)
        return ResumeOutcome(
            503,
            _body(
                scope_id=scope_id,
                product_id=product_id,
                task_id=task_id,
                thread_id=thread_id,
                wait=stored_wait or wait,
                request=active_store.find_request(scope_id, resume_key),
                events=_history(active_store, scope_id, product_id, task_id),
                resumed=False,
                rejected=False,
                retryable=True,
                code=RESUME_FAILED_CODE,
                message="重新入队失败：已保留这一行，可按同一 resume_key 重试。",
            ),
            False,
        )

    active_store.commit(
        {
            "request_updates": [
                {
                    "request_id": request_id,
                    "expected_status": REQ_PENDING,
                    "fields": {
                        "status": REQ_ENQUEUED,
                        "outcome_code": RESUME_ENQUEUED_CODE,
                        "detail": dict(anchor_detail),
                        "enqueued_at": _now(),
                    },
                }
            ],
            "wait_updates": [
                {
                    "wait_id": wait["wait_id"],
                    "expected_status": WAIT_WAITING,
                    "fields": {"status": WAIT_RESUMED},
                }
            ],
            "events": [
                _event(
                    scope_id=scope_id,
                    product_id=product_id,
                    task_id=task_id,
                    thread_id=thread_id,
                    kind=EVENT_RESUME_ENQUEUED,
                    wait_id=wait["wait_id"],
                    request_id=request_id,
                    detail={"thread_id": thread_id, "input_generation": generation},
                )
            ],
        }
    )

    stored_wait = active_store.find_wait(scope_id, task_id, thread_id, generation)
    return ResumeOutcome(
        200,
        _body(
            scope_id=scope_id,
            product_id=product_id,
            task_id=task_id,
            thread_id=thread_id,
            wait=stored_wait or wait,
            request=active_store.find_request(scope_id, resume_key),
            events=_history(active_store, scope_id, product_id, task_id),
            resumed=True,
            rejected=False,
            replayed=False,
            coordinated=True,
            still_waiting=False,
            pending=pending,
            code=None,
        ),
        True,
    )


def _still_waiting(
    *,
    active_store: ResumeStore,
    scope_id: str,
    product_id: str,
    task_id: str,
    thread_id: str,
    wait: dict[str, Any],
    code: str,
    message: str,
    detail: dict[str, Any],
) -> ResumeOutcome:
    """继续等待：等待记录原样保留，不入队，也不产生恢复请求。"""
    active_store.commit(
        {
            "events": [
                _event(
                    scope_id=scope_id,
                    product_id=product_id,
                    task_id=task_id,
                    thread_id=thread_id,
                    kind=EVENT_RESUME_STILL_WAITING,
                    wait_id=wait["wait_id"],
                    detail=dict(detail, code=code),
                )
            ]
        }
    )
    stored_wait = active_store.find_wait(
        scope_id, task_id, thread_id, int(wait["input_generation"])
    )
    return ResumeOutcome(
        200,
        _body(
            scope_id=scope_id,
            product_id=product_id,
            task_id=task_id,
            thread_id=thread_id,
            wait=stored_wait or wait,
            request=None,
            events=_history(active_store, scope_id, product_id, task_id),
            resumed=False,
            rejected=False,
            still_waiting=True,
            retryable=True,
            code=code,
            message=message,
            detail=detail,
        ),
        False,
    )


# --- 只读历史 -----------------------------------------------------------


def read_resume_state(
    *,
    scope_id: str,
    product_id: str,
    task_id: str | None = None,
    limit: int = DEFAULT_HISTORY_LIMIT,
    store: ResumeStore | None = None,
) -> dict[str, Any]:
    """读取等待、恢复请求与完整历史；只读，不推进任何状态。"""
    active_store = store if store is not None else _resolve_store()
    bounded = max(1, min(int(limit), MAX_HISTORY_LIMIT))
    waits = active_store.list_waits(scope_id, product_id, task_id)
    requests = active_store.list_requests(scope_id, product_id, task_id)
    events = active_store.list_events(scope_id, product_id, task_id)
    return {
        "resume_version": RESUME_VERSION,
        "capability": CAPABILITY,
        "mode": RESUME_MODE,
        "scope_id": scope_id,
        "product_id": product_id,
        "task_id": task_id,
        "waits": [_wait_view(row) for row in waits],
        "requests": [_request_view(row) for row in requests],
        "history": [_event_view(row) for row in events[-bounded:]],
        "history_truncated": len(events) > bounded,
        "guarantees": _guarantees(),
    }
