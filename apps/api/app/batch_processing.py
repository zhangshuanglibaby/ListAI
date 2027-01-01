"""按商品隔离批量执行与重试（任务 24）。

本模块是**批次协调器**，不是执行器，也不是核实入口：

- **选择集合在提交前就是确定的。** ``plan_selection`` 只接受显式商品标识或一个导入
  批次标识；``select_all`` 一律拒绝，跨页勾选不会被服务端扩大成「全部商品」。计划
  返回去重排序后的实际集合与 ``selection_digest``；提交时重算一次，摘要不一致即
  ``SELECTION_CHANGED``，范围既不扩大也不静默缩小。
- **已有同一导入任务复用，不重复启动。** 批次按（范围、来源键）唯一；同来源再次
  提交直接返回已有批次，不写任何行、不派发任何一款。导入批次里已经带任务标识的
  明细在批次内复用原任务，派发时不再新建第二个任务。
- **每款独立。** 批次只汇总每款当前状态：排队、运行、等待人工、成功、技术失败、
  证据缺口与已取消。等待人工的一款**释放执行槽**，不占并发预算，也不阻塞其他款。
- **重试只增加目标款尝试。** ``retry_items`` 先整体校验再整束提交：只把被选中的
  失败款推回排队并把尝试次数加一，其他款的状态、尝试次数与人工结果一律不动。
  证据缺口不是技术失败：不消耗重试预算，也不可经批量重试（等人工）。
- **并发预算。** ``dispatch`` 只在「运行中款数 < 预算」时把排队款推进为运行中，
  超出部分继续排队。派发回调按（批次、商品、尝试次数）幂等，重放不会产生第二个任务。
- **关闭浏览器不取消批次。** 全部状态都在持久化行里，没有任何绑定会话或请求生命
  周期的取消路径；取消只能由显式的取消入口产生。
- **本模块不确认、不批准、不导出。** 对核实存储与刊登存储没有任何调用；``confirmed``
  仍然只能由 ``evidence_review.apply_decision`` 的人工采纳或修正置真。

表结构与迁移 ``0029_batch_processing`` 保持一致；缺失时按需补建。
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
from typing import Any, Callable, Iterable, Iterator, Sequence

from sqlalchemy import text

from .db import create_database_engine

LOGGER = logging.getLogger("listai.batch_processing")

CAPABILITY = "batch_processing"
BATCH_VERSION = "batch-processing-v1"
BATCH_MODE = "replay"

# 机器永远不能替人确认；本模块只协调执行顺序。
HUMAN_ONLY = True
AUTO_CONFIRM = False

# --- 来源 ---------------------------------------------------------------

SOURCE_IMPORT_BATCH = "import_batch"
SOURCE_EXPLICIT_SELECTION = "explicit_selection"

VALID_SOURCES: tuple[str, ...] = (SOURCE_IMPORT_BATCH, SOURCE_EXPLICIT_SELECTION)

SOURCE_LABELS: dict[str, str] = {
    SOURCE_IMPORT_BATCH: "导入批次",
    SOURCE_EXPLICIT_SELECTION: "显式勾选",
}

# --- 单款状态 -----------------------------------------------------------

ITEM_QUEUED = "QUEUED"
ITEM_RUNNING = "RUNNING"
ITEM_WAITING_HUMAN = "WAITING_HUMAN"
ITEM_SUCCEEDED = "SUCCEEDED"
ITEM_FAILED = "FAILED"
ITEM_CANCELLED = "CANCELLED"

VALID_ITEM_STATUSES: tuple[str, ...] = (
    ITEM_QUEUED,
    ITEM_RUNNING,
    ITEM_WAITING_HUMAN,
    ITEM_SUCCEEDED,
    ITEM_FAILED,
    ITEM_CANCELLED,
)

TERMINAL_ITEM_STATUSES: tuple[str, ...] = (
    ITEM_SUCCEEDED,
    ITEM_FAILED,
    ITEM_CANCELLED,
)

ACTIVE_ITEM_STATUSES: tuple[str, ...] = (
    ITEM_QUEUED,
    ITEM_RUNNING,
    ITEM_WAITING_HUMAN,
)

ITEM_STATUS_LABELS: dict[str, str] = {
    ITEM_QUEUED: "排队中",
    ITEM_RUNNING: "执行中",
    ITEM_WAITING_HUMAN: "等待人工",
    ITEM_SUCCEEDED: "已完成",
    ITEM_FAILED: "失败",
    ITEM_CANCELLED: "已取消",
}

# --- 失败类别 -----------------------------------------------------------

FAILURE_TECHNICAL = "technical"
FAILURE_LEASE_EXPIRED = "lease_expired"
FAILURE_EVIDENCE_GAP = "evidence_gap"
FAILURE_INPUT_CHANGED = "input_revision_changed"
FAILURE_PRODUCT_MISSING = "product_missing"

VALID_FAILURE_CATEGORIES: tuple[str, ...] = (
    FAILURE_TECHNICAL,
    FAILURE_LEASE_EXPIRED,
    FAILURE_EVIDENCE_GAP,
    FAILURE_INPUT_CHANGED,
    FAILURE_PRODUCT_MISSING,
)

# 只有技术故障消耗重试预算；证据缺口等人工，不重试也不计入技术失败。
RETRYABLE_FAILURE_CATEGORIES: tuple[str, ...] = (
    FAILURE_TECHNICAL,
    FAILURE_LEASE_EXPIRED,
)

FAILURE_LABELS: dict[str, str] = {
    FAILURE_TECHNICAL: "技术失败（可重试）",
    FAILURE_LEASE_EXPIRED: "租约过期（可重试）",
    FAILURE_EVIDENCE_GAP: "证据缺口（等人工，不重试）",
    FAILURE_INPUT_CHANGED: "输入已变更（需重新核实）",
    FAILURE_PRODUCT_MISSING: "商品不可读（需人工复核）",
}

# --- 取消结果 -----------------------------------------------------------

CANCEL_BEFORE_START = "cancelled_before_start"
CANCEL_WHILE_RUNNING = "cancelled_while_running"
CANCEL_WHILE_WAITING = "cancelled_while_waiting_human"

CANCEL_RESULT_LABELS: dict[str, str] = {
    CANCEL_BEFORE_START: "未开始即取消",
    CANCEL_WHILE_RUNNING: "运行中取消，迟到结果不会生效",
    CANCEL_WHILE_WAITING: "等待人工期间取消，待审证据原样保留",
}

# --- 事件种类（只追加，历史完整） ---------------------------------------

EVENT_BATCH_CREATED = "batch_created"
EVENT_BATCH_REUSED = "batch_reused"
EVENT_ITEM_DISPATCHED = "item_dispatched"
EVENT_DISPATCH_FAILED = "dispatch_failed"
EVENT_ITEM_WAITING = "item_waiting_human"
EVENT_ITEM_SUCCEEDED = "item_succeeded"
EVENT_ITEM_FAILED = "item_failed"
EVENT_ITEM_RETRIED = "item_retried"
EVENT_ITEM_CANCELLED = "item_cancelled"

VALID_EVENT_KINDS: tuple[str, ...] = (
    EVENT_BATCH_CREATED,
    EVENT_BATCH_REUSED,
    EVENT_ITEM_DISPATCHED,
    EVENT_DISPATCH_FAILED,
    EVENT_ITEM_WAITING,
    EVENT_ITEM_SUCCEEDED,
    EVENT_ITEM_FAILED,
    EVENT_ITEM_RETRIED,
    EVENT_ITEM_CANCELLED,
)

# --- 错误码 -------------------------------------------------------------

EXPLICIT_SELECTION_REQUIRED_CODE = "EXPLICIT_SELECTION_REQUIRED"
SELECTION_UNKNOWN_PRODUCTS_CODE = "SELECTION_UNKNOWN_PRODUCTS"
SELECTION_CHANGED_CODE = "SELECTION_CHANGED"
EMPTY_SELECTION_CODE = "EMPTY_SELECTION"
IMPORT_BATCH_NOT_FOUND_CODE = "IMPORT_BATCH_NOT_FOUND"
BATCH_NOT_FOUND_CODE = "BATCH_NOT_FOUND"
BATCH_KEY_REQUIRED_CODE = "BATCH_KEY_REQUIRED"
INVALID_CONCURRENCY_BUDGET_CODE = "INVALID_CONCURRENCY_BUDGET"
ITEM_NOT_FOUND_CODE = "ITEM_NOT_FOUND"
ITEM_NOT_RETRYABLE_CODE = "ITEM_NOT_RETRYABLE"
ITEM_NOT_CANCELLABLE_CODE = "ITEM_NOT_CANCELLABLE"
ITEM_STATE_CHANGED_CODE = "ITEM_STATE_CHANGED"
INVALID_OUTCOME_CODE = "INVALID_OUTCOME"

# --- 规模与限制 ---------------------------------------------------------

DEFAULT_CONCURRENCY_BUDGET = 2
MAX_CONCURRENCY_BUDGET = 8
DEFAULT_MAX_ATTEMPTS = 3
MAX_SELECTION_SIZE = 200
MAX_ID_LENGTH = 64
MAX_KEY_LENGTH = 200
MAX_REASON_LENGTH = 500
MAX_DETAIL_LENGTH = 500
DEFAULT_LIST_LIMIT = 20
MAX_LIST_LIMIT = 100
DEFAULT_HISTORY_LIMIT = 200
MAX_HISTORY_LIMIT = 500

# 与迁移 0029_batch_processing 保持一致；使用 IF NOT EXISTS，
# 迁移未执行时按需补建，应用先于迁移建表后迁移仍可重复执行。
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS batch_runs (
        batch_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        source TEXT NOT NULL
            CHECK (source IN ('import_batch', 'explicit_selection')),
        source_key TEXT NOT NULL,
        import_batch_id TEXT,
        selection_digest TEXT NOT NULL,
        product_count INTEGER NOT NULL CHECK (product_count >= 0),
        concurrency_budget INTEGER NOT NULL CHECK (concurrency_budget >= 1),
        submit_key TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, source_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_batch_runs_scope "
    "ON batch_runs (scope_id, created_at, batch_id)",
    """
    CREATE TABLE IF NOT EXISTS batch_run_items (
        item_id TEXT PRIMARY KEY,
        batch_id TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        task_id TEXT,
        status TEXT NOT NULL DEFAULT 'QUEUED'
            CHECK (status IN (
                'QUEUED', 'RUNNING', 'WAITING_HUMAN',
                'SUCCEEDED', 'FAILED', 'CANCELLED'
            )),
        attempt INTEGER NOT NULL DEFAULT 1,
        max_attempts INTEGER NOT NULL DEFAULT 3,
        failure_category TEXT,
        waiting_reason TEXT,
        slot_released BOOLEAN NOT NULL DEFAULT TRUE,
        cancel_result TEXT,
        reused_task BOOLEAN NOT NULL DEFAULT FALSE,
        detail TEXT NOT NULL DEFAULT '{}',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (batch_id, product_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_batch_run_items_batch "
    "ON batch_run_items (batch_id, status, created_at, item_id)",
    "CREATE INDEX IF NOT EXISTS ix_batch_run_items_scope "
    "ON batch_run_items (scope_id, status)",
    """
    CREATE TABLE IF NOT EXISTS batch_run_events (
        event_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        batch_id TEXT NOT NULL,
        product_id TEXT,
        item_id TEXT,
        kind TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '{}',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_batch_run_events_batch "
    "ON batch_run_events (scope_id, batch_id, created_at, event_id)",
)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False


class BatchStoreError(RuntimeError):
    """批次存储不可用；调用方应返回通用错误，不泄漏细节。"""


class ItemStateChangedError(RuntimeError):
    """单款状态已被别处改写：本次协调必须放弃，不能覆盖。"""

    def __init__(self, item_id: str, expected_status: str) -> None:
        super().__init__("batch item state changed")
        self.item_id = item_id
        self.expected_status = expected_status


class DuplicateBatchError(RuntimeError):
    """同一来源键已经有一个批次：不允许产生第二个。"""

    def __init__(self, source_key: str = "") -> None:
        super().__init__("batch already exists")
        self.source_key = source_key


class BatchNotFoundError(RuntimeError):
    """指定的批次不存在。"""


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


def _unique_ids(values: Iterable[Any]) -> list[str]:
    """去重并按字典序排序：选择集合的顺序不影响它的身份。"""
    seen: set[str] = set()
    for value in values:
        candidate = _text(value, MAX_ID_LENGTH)
        if candidate:
            seen.add(candidate)
    return sorted(seen)


_TIMESTAMP_FIELDS = ("created_at", "updated_at")


def _normalize_stored(record: dict[str, Any]) -> dict[str, Any]:
    """内存替身读回时与 PostgreSQL 行映射保持一致：时间列一律输出 ISO 字符串。"""
    for name in _TIMESTAMP_FIELDS:
        if name in record:
            record[name] = _iso(record[name])
    return record


# --- 存储表面 -----------------------------------------------------------

_BATCH_COLUMNS = (
    "batch_id, scope_id, source, source_key, import_batch_id, selection_digest, "
    "product_count, concurrency_budget, submit_key, created_at, updated_at"
)
_ITEM_COLUMNS = (
    "item_id, batch_id, scope_id, product_id, task_id, status, attempt, "
    "max_attempts, failure_category, waiting_reason, slot_released, cancel_result, "
    "reused_task, detail, created_at, updated_at"
)
_EVENT_COLUMNS = (
    "event_id, scope_id, batch_id, product_id, item_id, kind, detail, created_at"
)


def _batch_row(row: Any) -> dict[str, Any]:
    keys = _BATCH_COLUMNS.split(", ")
    record = dict(zip(keys, row))
    record["product_count"] = int(record["product_count"])
    record["concurrency_budget"] = int(record["concurrency_budget"])
    record["created_at"] = _iso(record["created_at"])
    record["updated_at"] = _iso(record["updated_at"])
    return record


def _item_row(row: Any) -> dict[str, Any]:
    keys = _ITEM_COLUMNS.split(", ")
    record = dict(zip(keys, row))
    record["attempt"] = int(record["attempt"])
    record["max_attempts"] = int(record["max_attempts"])
    record["slot_released"] = bool(record["slot_released"])
    record["reused_task"] = bool(record["reused_task"])
    record["detail"] = _loads_dict(record["detail"])
    record["created_at"] = _iso(record["created_at"])
    record["updated_at"] = _iso(record["updated_at"])
    return record


def _event_row(row: Any) -> dict[str, Any]:
    keys = _EVENT_COLUMNS.split(", ")
    record = dict(zip(keys, row))
    record["detail"] = _loads_dict(record["detail"])
    record["created_at"] = _iso(record["created_at"])
    return record


class BatchStore:
    """批次存储的读写表面。

    PostgreSQL 实现与内存替身实现同一组方法；服务层只依赖这一组方法。
    ``commit`` 是唯一的写入口：批次、单款与历史事件在**同一个事务**里提交。
    """

    def find_batch(self, scope_id: str, batch_id: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def find_batch_by_source(self, scope_id: str, source_key: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def list_batches(self, scope_id: str, limit: int) -> list[dict[str, Any]]:
        raise NotImplementedError

    def list_items(self, scope_id: str, batch_id: str) -> list[dict[str, Any]]:
        raise NotImplementedError

    def list_events(self, scope_id: str, batch_id: str) -> list[dict[str, Any]]:
        raise NotImplementedError

    def count_active_items(self, scope_id: str) -> int:
        raise NotImplementedError

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def delete_scope_data(self, scope_id: str) -> int:
        raise NotImplementedError


_BATCH_INSERT = (
    "INSERT INTO batch_runs (batch_id, scope_id, source, source_key, import_batch_id, "
    "selection_digest, product_count, concurrency_budget, submit_key) "
    "VALUES (:batch_id, :scope_id, :source, :source_key, :import_batch_id, "
    ":selection_digest, :product_count, :concurrency_budget, :submit_key)"
)
_ITEM_INSERT = (
    "INSERT INTO batch_run_items (item_id, batch_id, scope_id, product_id, task_id, "
    "status, attempt, max_attempts, failure_category, waiting_reason, slot_released, "
    "cancel_result, reused_task, detail) "
    "VALUES (:item_id, :batch_id, :scope_id, :product_id, :task_id, :status, "
    ":attempt, :max_attempts, :failure_category, :waiting_reason, :slot_released, "
    ":cancel_result, :reused_task, :detail)"
)
_EVENT_INSERT = (
    "INSERT INTO batch_run_events (event_id, scope_id, batch_id, product_id, item_id, "
    "kind, detail) VALUES (:event_id, :scope_id, :batch_id, :product_id, :item_id, "
    ":kind, :detail)"
)

_ITEM_UPDATE_FIELDS = (
    "task_id",
    "status",
    "attempt",
    "max_attempts",
    "failure_category",
    "waiting_reason",
    "slot_released",
    "cancel_result",
    "reused_task",
    "detail",
)


class PostgresBatchStore(BatchStore):
    """PostgreSQL 批次存储；表结构与迁移 0029 一致。

    ``commit`` 把整束写入放进**一个** ``engine.begin()`` 事务：任何一步失败整束回滚，
    不留半套。单款状态推进带 ``status = :expected`` 条件，影响行数为 0 即判定为别处
    已改写，本次协调放弃。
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
                raise BatchStoreError("batch storage unavailable") from exc
            try:
                with engine.begin() as connection:
                    for statement in SCHEMA_STATEMENTS:
                        connection.execute(text(statement))
            except BatchStoreError:
                raise
            except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
                raise BatchStoreError("batch storage unavailable") from exc
            finally:
                engine.dispose()
            _SCHEMA_READY = True

    @contextmanager
    def _connection(self, *, write: bool) -> Iterator[Any]:
        self._prepare_schema()
        try:
            engine = create_database_engine()
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
            raise BatchStoreError("batch storage unavailable") from exc
        try:
            if write:
                with engine.begin() as connection:
                    yield connection
            else:
                with engine.connect() as connection:
                    yield connection
        except (BatchStoreError, ItemStateChangedError, DuplicateBatchError):
            raise
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
            raise BatchStoreError("batch storage unavailable") from exc
        finally:
            engine.dispose()

    def find_batch(self, scope_id: str, batch_id: str) -> dict[str, Any] | None:
        with self._connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {_BATCH_COLUMNS} FROM batch_runs "
                    "WHERE scope_id = :scope_id AND batch_id = :batch_id"
                ),
                {"scope_id": scope_id, "batch_id": batch_id},
            ).first()
        return None if row is None else _batch_row(row)

    def find_batch_by_source(self, scope_id: str, source_key: str) -> dict[str, Any] | None:
        with self._connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {_BATCH_COLUMNS} FROM batch_runs "
                    "WHERE scope_id = :scope_id AND source_key = :source_key"
                ),
                {"scope_id": scope_id, "source_key": source_key},
            ).first()
        return None if row is None else _batch_row(row)

    def list_batches(self, scope_id: str, limit: int) -> list[dict[str, Any]]:
        with self._connection(write=False) as connection:
            rows = connection.execute(
                text(
                    f"SELECT {_BATCH_COLUMNS} FROM batch_runs WHERE scope_id = :scope_id "
                    "ORDER BY created_at, batch_id LIMIT :row_limit"
                ),
                {"scope_id": scope_id, "row_limit": int(limit)},
            ).all()
        return [_batch_row(row) for row in rows]

    def list_items(self, scope_id: str, batch_id: str) -> list[dict[str, Any]]:
        with self._connection(write=False) as connection:
            rows = connection.execute(
                text(
                    f"SELECT {_ITEM_COLUMNS} FROM batch_run_items "
                    "WHERE scope_id = :scope_id AND batch_id = :batch_id "
                    "ORDER BY created_at, item_id"
                ),
                {"scope_id": scope_id, "batch_id": batch_id},
            ).all()
        return [_item_row(row) for row in rows]

    def list_events(self, scope_id: str, batch_id: str) -> list[dict[str, Any]]:
        with self._connection(write=False) as connection:
            rows = connection.execute(
                text(
                    f"SELECT {_EVENT_COLUMNS} FROM batch_run_events "
                    "WHERE scope_id = :scope_id AND batch_id = :batch_id "
                    "ORDER BY created_at, event_id"
                ),
                {"scope_id": scope_id, "batch_id": batch_id},
            ).all()
        return [_event_row(row) for row in rows]

    def count_active_items(self, scope_id: str) -> int:
        with self._connection(write=False) as connection:
            total = connection.execute(
                text(
                    "SELECT count(*) FROM batch_run_items WHERE scope_id = :scope_id "
                    "AND status IN ('QUEUED', 'RUNNING', 'WAITING_HUMAN')"
                ),
                {"scope_id": scope_id},
            ).scalar()
        return int(total or 0)

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        with self._connection(write=True) as connection:
            for row in bundle.get("batches") or []:
                try:
                    connection.execute(text(_BATCH_INSERT), dict(row))
                except Exception as exc:  # noqa: BLE001 - 唯一锚点冲突即重复批次
                    if "duplicate key" in str(exc).lower() or "unique" in str(exc).lower():
                        raise DuplicateBatchError(row.get("source_key") or "") from exc
                    raise

            for row in bundle.get("items") or []:
                params = dict(row)
                params["detail"] = _canonical_json(row.get("detail") or {})
                connection.execute(text(_ITEM_INSERT), params)

            for update in bundle.get("item_updates") or []:
                fields = dict(update.get("fields") or {})
                if "detail" in fields:
                    fields["detail"] = _canonical_json(fields["detail"] or {})
                assignments = ", ".join(
                    f"{name} = :{name}" for name in _ITEM_UPDATE_FIELDS if name in fields
                )
                if not assignments:
                    continue
                params = {name: fields[name] for name in _ITEM_UPDATE_FIELDS if name in fields}
                params.update(
                    {
                        "item_id": update["item_id"],
                        "expected": update["expected_status"],
                        "now": _now(),
                    }
                )
                result = connection.execute(
                    text(
                        f"UPDATE batch_run_items SET {assignments}, updated_at = :now "
                        "WHERE item_id = :item_id AND status = :expected"
                    ),
                    params,
                )
                if not (result.rowcount and result.rowcount > 0):
                    raise ItemStateChangedError(update["item_id"], update["expected_status"])

            for row in bundle.get("events") or []:
                params = dict(row)
                params["detail"] = _canonical_json(row.get("detail") or {})
                connection.execute(text(_EVENT_INSERT), params)
        return {"committed": True}

    def delete_scope_data(self, scope_id: str) -> int:
        with self._connection(write=True) as connection:
            connection.execute(
                text("DELETE FROM batch_run_events WHERE scope_id = :scope_id"),
                {"scope_id": scope_id},
            )
            connection.execute(
                text("DELETE FROM batch_run_items WHERE scope_id = :scope_id"),
                {"scope_id": scope_id},
            )
            rows = connection.execute(
                text("DELETE FROM batch_runs WHERE scope_id = :scope_id RETURNING batch_id"),
                {"scope_id": scope_id},
            ).all()
        return len(rows)


class InMemoryBatchStore(BatchStore):
    """内存替身：语义与 PostgreSQL 实现逐条对应，供契约测试注入。

    ``commit`` 先整体校验（唯一锚点与期望状态）再整体落库：任何一步不满足都不产生
    半套写入。``writes`` 记录每一次写调用，供「复用已有批次零写入」的断言使用。
    生产路径只使用 ``PostgresBatchStore``；本实现不替代落库。
    """

    def __init__(self) -> None:
        self.batches: dict[str, dict[str, Any]] = {}
        self.items: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.writes: list[str] = []

    def find_batch(self, scope_id: str, batch_id: str) -> dict[str, Any] | None:
        found = self.batches.get(batch_id)
        if found is None or found["scope_id"] != scope_id:
            return None
        return _normalize_stored(dict(found))

    def find_batch_by_source(self, scope_id: str, source_key: str) -> dict[str, Any] | None:
        for row in self.batches.values():
            if row["scope_id"] == scope_id and row["source_key"] == source_key:
                return _normalize_stored(dict(row))
        return None

    def list_batches(self, scope_id: str, limit: int) -> list[dict[str, Any]]:
        rows = [
            _normalize_stored(dict(row))
            for row in self.batches.values()
            if row["scope_id"] == scope_id
        ]
        rows.sort(key=lambda row: (row["created_at"] or "", row["batch_id"]))
        return rows[: int(limit)]

    def list_items(self, scope_id: str, batch_id: str) -> list[dict[str, Any]]:
        rows = [
            _normalize_stored(dict(row))
            for row in self.items.values()
            if row["scope_id"] == scope_id and row["batch_id"] == batch_id
        ]
        rows.sort(key=lambda row: (row["created_at"] or "", row["item_id"]))
        return rows

    def list_events(self, scope_id: str, batch_id: str) -> list[dict[str, Any]]:
        rows = [
            _normalize_stored(dict(row))
            for row in self.events
            if row["scope_id"] == scope_id and row["batch_id"] == batch_id
        ]
        rows.sort(key=lambda row: (row["created_at"] or "", row["event_id"]))
        return rows

    def count_active_items(self, scope_id: str) -> int:
        return sum(
            1
            for row in self.items.values()
            if row["scope_id"] == scope_id and row["status"] in ACTIVE_ITEM_STATUSES
        )

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        self.writes.append("commit")
        batches = list(bundle.get("batches") or [])
        items = list(bundle.get("items") or [])
        item_updates = list(bundle.get("item_updates") or [])
        events = list(bundle.get("events") or [])

        # 1. 整体校验：任何一条不满足就整束不写，内存替身同样不留半套。
        for row in batches:
            if row["batch_id"] in self.batches:
                raise DuplicateBatchError(row.get("source_key") or "")
            if self.find_batch_by_source(row["scope_id"], row["source_key"]) is not None:
                raise DuplicateBatchError(row["source_key"])

        for row in items:
            for existing in self.items.values():
                if (
                    existing["batch_id"] == row["batch_id"]
                    and existing["product_id"] == row["product_id"]
                ):
                    raise DuplicateBatchError("")

        for update in item_updates:
            current = self.items.get(update["item_id"])
            if current is None or current["status"] != update["expected_status"]:
                raise ItemStateChangedError(update["item_id"], update["expected_status"])

        # 2. 全部校验通过后才开始落库。
        for row in batches:
            self.batches[row["batch_id"]] = {
                "batch_id": row["batch_id"],
                "scope_id": row["scope_id"],
                "source": row["source"],
                "source_key": row["source_key"],
                "import_batch_id": row.get("import_batch_id"),
                "selection_digest": row["selection_digest"],
                "product_count": int(row["product_count"]),
                "concurrency_budget": int(row["concurrency_budget"]),
                "submit_key": row["submit_key"],
                "created_at": _iso(_now()),
                "updated_at": _iso(_now()),
            }

        for row in items:
            self.items[row["item_id"]] = {
                "item_id": row["item_id"],
                "batch_id": row["batch_id"],
                "scope_id": row["scope_id"],
                "product_id": row["product_id"],
                "task_id": row.get("task_id"),
                "status": row["status"],
                "attempt": int(row.get("attempt") or 1),
                "max_attempts": int(row.get("max_attempts") or DEFAULT_MAX_ATTEMPTS),
                "failure_category": row.get("failure_category"),
                "waiting_reason": row.get("waiting_reason"),
                "slot_released": bool(row.get("slot_released", True)),
                "cancel_result": row.get("cancel_result"),
                "reused_task": bool(row.get("reused_task")),
                "detail": dict(row.get("detail") or {}),
                "created_at": _iso(_now()),
                "updated_at": _iso(_now()),
            }

        for update in item_updates:
            current = self.items[update["item_id"]]
            current.update(dict(update.get("fields") or {}))
            current["updated_at"] = _iso(_now())

        for row in events:
            self.events.append(
                {
                    "event_id": row["event_id"],
                    "scope_id": row["scope_id"],
                    "batch_id": row["batch_id"],
                    "product_id": row.get("product_id"),
                    "item_id": row.get("item_id"),
                    "kind": row["kind"],
                    "detail": dict(row.get("detail") or {}),
                    "created_at": _iso(_now()),
                }
            )
        return {"committed": True}

    def delete_scope_data(self, scope_id: str) -> int:
        removed = [
            batch_id
            for batch_id, row in self.batches.items()
            if row["scope_id"] == scope_id
        ]
        for batch_id in removed:
            del self.batches[batch_id]
        self.items = {
            item_id: row
            for item_id, row in self.items.items()
            if row["scope_id"] != scope_id
        }
        self.events = [row for row in self.events if row["scope_id"] != scope_id]
        return len(removed)


_STORE: BatchStore | None = None


def bind_store(store: BatchStore | None) -> None:
    """测试注入内存替身；传 ``None`` 恢复按需解析。"""
    global _STORE
    _STORE = store


def _resolve_store(store: BatchStore | None = None) -> BatchStore:
    if store is not None:
        return store
    if _STORE is not None:
        return _STORE
    return PostgresBatchStore()


# --- 结果与视图 ---------------------------------------------------------


@dataclass
class BatchOutcome:
    """一次批次协调的完整结果：HTTP 状态码、响应体与是否推进了状态。"""

    status_code: int
    body: dict[str, Any]
    succeeded: bool


def _guarantees() -> dict[str, Any]:
    """结构性保证：批次只协调执行顺序，不确认事实，也不取消未完成的批次。"""
    return {
        "auto_confirm": AUTO_CONFIRM,
        "human_only": HUMAN_ONLY,
        "machine_may_confirm": False,
        "may_overwrite_human_results": False,
        "isolates_each_product": True,
        "waiting_items_do_not_block_others": True,
        "waiting_releases_slot": True,
        "retry_only_touches_targets": True,
        "evidence_gap_is_not_technical_failure": True,
        "respects_concurrency_budget": True,
        "selection_never_expands": True,
        "reuses_existing_batch": True,
        "browser_close_cancels_batch": False,
        "cancels_only_on_explicit_request": True,
    }


def _retry_state(row: dict[str, Any]) -> tuple[bool, str | None, int]:
    """剩余重试资格：只有技术故障消耗预算；证据缺口等人工，不重试。"""
    remaining = max(0, int(row["max_attempts"]) - int(row["attempt"]))
    status = row["status"]
    category = row.get("failure_category")
    if status == ITEM_CANCELLED:
        return False, "cancelled", 0
    if status != ITEM_FAILED:
        return False, "not_failed", remaining
    if category == FAILURE_EVIDENCE_GAP:
        return False, "evidence_gap_waits_for_human", remaining
    if category not in RETRYABLE_FAILURE_CATEGORIES:
        return False, "failure_not_retryable", remaining
    if remaining <= 0:
        return False, "attempts_exhausted", 0
    return True, None, remaining


def _item_view(row: dict[str, Any]) -> dict[str, Any]:
    eligible, reason, remaining = _retry_state(row)
    category = row.get("failure_category")
    cancel_result = row.get("cancel_result")
    return {
        "item_id": row["item_id"],
        "batch_id": row["batch_id"],
        "scope_id": row["scope_id"],
        "product_id": row["product_id"],
        "task_id": row.get("task_id"),
        "status": row["status"],
        "status_label": ITEM_STATUS_LABELS.get(row["status"], row["status"]),
        "attempt": int(row["attempt"]),
        "max_attempts": int(row["max_attempts"]),
        "attempts_remaining": remaining,
        "retry_eligible": eligible,
        "retry_ineligible_reason": reason,
        "failure_category": category,
        "failure_label": None if category is None else FAILURE_LABELS.get(category, category),
        "waiting_reason": row.get("waiting_reason"),
        "slot_released": bool(row.get("slot_released")),
        "cancel_result": cancel_result,
        "cancel_label": None
        if cancel_result is None
        else CANCEL_RESULT_LABELS.get(cancel_result, cancel_result),
        "reused_task": bool(row.get("reused_task")),
        "detail": dict(row.get("detail") or {}),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _event_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "event_id": row["event_id"],
        "scope_id": row["scope_id"],
        "batch_id": row["batch_id"],
        "product_id": row.get("product_id"),
        "item_id": row.get("item_id"),
        "kind": row["kind"],
        "detail": dict(row.get("detail") or {}),
        "created_at": row.get("created_at"),
    }


def _batch_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "batch_id": row["batch_id"],
        "scope_id": row["scope_id"],
        "source": row["source"],
        "source_label": SOURCE_LABELS.get(row["source"], row["source"]),
        "source_key": row["source_key"],
        "import_batch_id": row.get("import_batch_id"),
        "selection_digest": row["selection_digest"],
        "product_count": int(row["product_count"]),
        "concurrency_budget": int(row["concurrency_budget"]),
        "submit_key": row["submit_key"],
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def summarize(items: Sequence[dict[str, Any]], budget: int) -> dict[str, Any]:
    """按每款**当前**状态汇总；等待人工与技术失败分开计数。"""
    counts = {status: 0 for status in VALID_ITEM_STATUSES}
    technical_failed = 0
    evidence_blocked = 0
    other_failed = 0
    retry_eligible = 0
    for row in items:
        status = row["status"]
        counts[status] = counts.get(status, 0) + 1
        if status == ITEM_FAILED:
            category = row.get("failure_category")
            if category in RETRYABLE_FAILURE_CATEGORIES:
                technical_failed += 1
            elif category == FAILURE_EVIDENCE_GAP:
                evidence_blocked += 1
            else:
                other_failed += 1
        eligible, _reason, _remaining = _retry_state(row)
        if eligible:
            retry_eligible += 1
    running = counts[ITEM_RUNNING]
    active = sum(counts[status] for status in ACTIVE_ITEM_STATUSES)
    return {
        "total": len(items),
        "queued": counts[ITEM_QUEUED],
        "running": running,
        "waiting_human": counts[ITEM_WAITING_HUMAN],
        "succeeded": counts[ITEM_SUCCEEDED],
        "failed": counts[ITEM_FAILED],
        "technical_failed": technical_failed,
        "evidence_blocked": evidence_blocked,
        "other_failed": other_failed,
        "cancelled": counts[ITEM_CANCELLED],
        "retry_eligible": retry_eligible,
        "slots_in_use": running,
        "slots_available": max(0, int(budget) - running),
        "active_items": active,
        "active": active > 0,
        "complete": active == 0,
    }


def _batch_status(summary: dict[str, Any]) -> str:
    return "ACTIVE" if summary["active"] else "COMPLETED"


def _event(
    *,
    scope_id: str,
    batch_id: str,
    kind: str,
    product_id: str | None = None,
    item_id: str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "event_id": f"bpe-{uuid.uuid4().hex[:16]}",
        "scope_id": scope_id,
        "batch_id": batch_id,
        "product_id": product_id,
        "item_id": item_id,
        "kind": kind,
        "detail": dict(detail or {}),
    }


def _body(
    *,
    scope_id: str,
    batch: dict[str, Any] | None,
    items: Sequence[dict[str, Any]],
    events: Sequence[dict[str, Any]],
    **extra: Any,
) -> dict[str, Any]:
    budget = int(batch["concurrency_budget"]) if batch is not None else 0
    summary = summarize(items, budget)
    body: dict[str, Any] = {
        "batch_version": BATCH_VERSION,
        "capability": CAPABILITY,
        "mode": BATCH_MODE,
        "scope_id": scope_id,
        "batch": None if batch is None else _batch_view(batch),
        "status": _batch_status(summary),
        "summary": summary,
        "items": [_item_view(row) for row in items],
        "history": [_event_view(row) for row in events],
        "guarantees": _guarantees(),
    }
    detail = dict(extra.pop("detail", {}) or {})
    body.update(detail)
    body.update(extra)
    return body


def _history(
    active_store: BatchStore,
    scope_id: str,
    batch_id: str,
    limit: int = DEFAULT_HISTORY_LIMIT,
) -> list[dict[str, Any]]:
    rows = active_store.list_events(scope_id, batch_id)
    return rows[-int(limit) :]


# --- 选择集合 -----------------------------------------------------------


def _source_key(source: str, import_batch_id: str | None, digest: str) -> str:
    if source == SOURCE_IMPORT_BATCH:
        return f"import_batch:{import_batch_id}"
    return f"selection:{digest}"


def _selection_digest(scope_id: str, source: str, import_batch_id: str | None, ids: Sequence[str]) -> str:
    return _digest(
        _canonical_json(
            {
                "scope_id": scope_id,
                "source": source,
                "import_batch_id": import_batch_id,
                "product_ids": list(ids),
            }
        ).encode("utf-8")
    )


def _resolve_plan(
    *,
    scope_id: str,
    product_ids: Sequence[str] | None,
    import_batch_id: str | None,
    select_all: bool,
    resolve_products: Callable[[str, list[str]], Any] | None,
    resolve_import_items: Callable[[str, str], Any] | None,
) -> tuple[int, dict[str, Any]]:
    """把请求解析成实际选择集合；任何扩范围的意图都直接拒绝。"""
    if select_all:
        return 422, {
            "code": EXPLICIT_SELECTION_REQUIRED_CODE,
            "message": "不接受「全部商品」：必须显式给出商品标识或导入批次，跨页勾选不会扩大范围。",
        }

    explicit = _unique_ids(product_ids or [])
    import_key = _text(import_batch_id, MAX_ID_LENGTH)
    if not explicit and not import_key:
        return 422, {
            "code": EXPLICIT_SELECTION_REQUIRED_CODE,
            "message": "必须显式给出商品标识或导入批次标识。",
        }
    if explicit and import_key:
        return 422, {
            "code": EXPLICIT_SELECTION_REQUIRED_CODE,
            "message": "商品标识与导入批次不能同时提交：范围必须唯一。",
        }
    if len(explicit) > MAX_SELECTION_SIZE:
        return 422, {
            "code": EXPLICIT_SELECTION_REQUIRED_CODE,
            "message": f"一次最多选择 {MAX_SELECTION_SIZE} 款。",
        }

    excluded: list[dict[str, Any]] = []
    existing_tasks: dict[str, str] = {}

    if import_key:
        if resolve_import_items is None:
            return 422, {
                "code": IMPORT_BATCH_NOT_FOUND_CODE,
                "message": "指定的导入批次不存在",
            }
        rows = list(resolve_import_items(scope_id, import_key) or [])
        if not rows:
            return 404, {
                "code": IMPORT_BATCH_NOT_FOUND_CODE,
                "message": "指定的导入批次不存在",
            }
        resolved: list[str] = []
        for row in rows:
            pid = _text(row.get("product_id"), MAX_ID_LENGTH)
            if not pid:
                excluded.append(
                    {
                        "product_id": None,
                        "supplier_product_no": row.get("supplier_product_no"),
                        "reason": "IMPORT_ITEM_WITHOUT_PRODUCT",
                    }
                )
                continue
            resolved.append(pid)
            task_id = _text(row.get("task_id"), MAX_ID_LENGTH)
            if task_id:
                existing_tasks[pid] = task_id
        ids = _unique_ids(resolved)
        source = SOURCE_IMPORT_BATCH
    else:
        if resolve_products is None:
            known: set[str] = set()
        else:
            known = set(resolve_products(scope_id, list(explicit)) or set())
        unknown = [pid for pid in explicit if pid not in known]
        if unknown:
            # 静默丢弃等于静默缩小范围：一律拒绝，让提交前展示的集合保持真实。
            return 422, {
                "code": SELECTION_UNKNOWN_PRODUCTS_CODE,
                "message": "选择集合里有当前范围内不存在的商品。",
                "unknown_product_ids": unknown,
            }
        ids = explicit
        source = SOURCE_EXPLICIT_SELECTION

    if not ids:
        return 422, {
            "code": EMPTY_SELECTION_CODE,
            "message": "实际选择集合为空，没有可执行的商品。",
            "excluded": excluded,
        }

    digest = _selection_digest(scope_id, source, import_key or None, ids)
    return 200, {
        "source": source,
        "source_key": _source_key(source, import_key or None, digest),
        "import_batch_id": import_key or None,
        "product_ids": ids,
        "selection_digest": digest,
        "excluded": excluded,
        "existing_task_ids": existing_tasks,
    }


def plan_selection(
    *,
    scope_id: str,
    product_ids: Sequence[str] | None = None,
    import_batch_id: str | None = None,
    select_all: bool = False,
    resolve_products: Callable[[str, list[str]], Any] | None = None,
    resolve_import_items: Callable[[str, str], Any] | None = None,
    store: BatchStore | None = None,
) -> BatchOutcome:
    """提交前的只读计划：展示实际选择集合、摘要与是否复用已有批次。

    本函数不写任何行。跨页勾选不会被扩大：``select_all`` 与空选择都直接拒绝。
    """
    active_store = _resolve_store(store)
    status_code, resolved = _resolve_plan(
        scope_id=scope_id,
        product_ids=product_ids,
        import_batch_id=import_batch_id,
        select_all=select_all,
        resolve_products=resolve_products,
        resolve_import_items=resolve_import_items,
    )
    if status_code != 200:
        return BatchOutcome(status_code, dict(resolved), False)

    existing = active_store.find_batch_by_source(scope_id, resolved["source_key"])
    body = {
        "batch_version": BATCH_VERSION,
        "capability": CAPABILITY,
        "mode": BATCH_MODE,
        "scope_id": scope_id,
        "source": resolved["source"],
        "source_label": SOURCE_LABELS.get(resolved["source"], resolved["source"]),
        "source_key": resolved["source_key"],
        "import_batch_id": resolved["import_batch_id"],
        "product_ids": resolved["product_ids"],
        "product_count": len(resolved["product_ids"]),
        "selection_digest": resolved["selection_digest"],
        "excluded": resolved["excluded"],
        "existing_task_ids": resolved["existing_task_ids"],
        "reused_batch": None if existing is None else _batch_view(existing),
        "would_reuse": existing is not None,
        "writes": 0,
        "guarantees": _guarantees(),
    }
    return BatchOutcome(200, body, True)


# --- 提交 ---------------------------------------------------------------


def _dispatch(
    *,
    active_store: BatchStore,
    scope_id: str,
    batch: dict[str, Any],
    dispatch: Callable[[dict[str, Any]], Any] | None,
) -> dict[str, Any]:
    """按并发预算把排队款推进为运行中；超出预算的继续排队。

    派发回调在提交之前调用，并按（批次、商品、尝试次数）幂等：提交失败时重放不会
    产生第二个任务。等待人工的款已释放执行槽，不占预算。
    """
    batch_id = batch["batch_id"]
    items = active_store.list_items(scope_id, batch_id)
    budget = int(batch["concurrency_budget"])
    running = sum(1 for row in items if row["status"] == ITEM_RUNNING)
    available = max(0, budget - running)
    queued = [row for row in items if row["status"] == ITEM_QUEUED]
    candidates = queued[:available]

    updates: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    dispatched: list[str] = []
    errors: list[dict[str, Any]] = []

    for row in candidates:
        failure: str | None = None
        task_id = row.get("task_id")
        if dispatch is not None and not row.get("reused_task"):
            try:
                returned = dispatch(
                    {
                        "scope_id": scope_id,
                        "batch_id": batch_id,
                        "item_id": row["item_id"],
                        "product_id": row["product_id"],
                        "attempt": int(row["attempt"]),
                    }
                )
            except Exception as exc:  # noqa: BLE001 - 派发失败不产生幽灵失败
                failure = _text(str(exc), MAX_DETAIL_LENGTH) or "dispatch failed"
            else:
                if returned:
                    task_id = _text(returned, MAX_ID_LENGTH) or task_id
        if failure is not None:
            # 派发失败：这一款留在排队，不消耗尝试次数，也不产生技术失败。
            errors.append({"product_id": row["product_id"], "error": failure})
            events.append(
                _event(
                    scope_id=scope_id,
                    batch_id=batch_id,
                    kind=EVENT_DISPATCH_FAILED,
                    product_id=row["product_id"],
                    item_id=row["item_id"],
                    detail={"error": failure, "attempt": int(row["attempt"])},
                )
            )
            continue
        fields: dict[str, Any] = {"status": ITEM_RUNNING, "slot_released": False}
        if task_id is not None:
            fields["task_id"] = task_id
        updates.append(
            {
                "item_id": row["item_id"],
                "expected_status": ITEM_QUEUED,
                "fields": fields,
            }
        )
        dispatched.append(row["product_id"])
        events.append(
            _event(
                scope_id=scope_id,
                batch_id=batch_id,
                kind=EVENT_ITEM_DISPATCHED,
                product_id=row["product_id"],
                item_id=row["item_id"],
                detail={
                    "attempt": int(row["attempt"]),
                    "reused_task": bool(row.get("reused_task")),
                    "task_id": task_id,
                },
            )
        )

    if updates or events:
        active_store.commit({"item_updates": updates, "events": events})

    return {
        "dispatched_product_ids": dispatched,
        "dispatch_errors": errors,
        "still_queued_product_ids": [
            row["product_id"] for row in queued if row["product_id"] not in dispatched
        ],
        "budget_reached": len(queued) > len(candidates),
    }


def submit_batch(
    *,
    scope_id: str,
    selection_digest: str,
    submit_key: str,
    product_ids: Sequence[str] | None = None,
    import_batch_id: str | None = None,
    select_all: bool = False,
    concurrency_budget: int = DEFAULT_CONCURRENCY_BUDGET,
    resolve_products: Callable[[str, list[str]], Any] | None = None,
    resolve_import_items: Callable[[str, str], Any] | None = None,
    dispatch: Callable[[dict[str, Any]], Any] | None = None,
    store: BatchStore | None = None,
) -> BatchOutcome:
    """提交一个批次：范围与展示的摘要必须一致；同一来源复用已有批次。

    复用路径**零写入**：不建批次、不建单款、不派发。只有真正新建时才在同一个事务里
    写入批次与全部单款，随后按并发预算派发。
    """
    try:
        return _submit_batch(
            scope_id=scope_id,
            selection_digest=selection_digest,
            submit_key=submit_key,
            product_ids=product_ids,
            import_batch_id=import_batch_id,
            select_all=select_all,
            concurrency_budget=concurrency_budget,
            resolve_products=resolve_products,
            resolve_import_items=resolve_import_items,
            dispatch=dispatch,
            store=store,
        )
    except DuplicateBatchError as exc:
        # 唯一锚点已被别处占用：收敛到已有那一批，不产生第二个批次，也不派发。
        active_store = _resolve_store(store)
        existing = (
            active_store.find_batch_by_source(scope_id, exc.source_key)
            if exc.source_key
            else None
        )
        if existing is None:  # pragma: no cover - 并发下另一处已写入
            return BatchOutcome(
                409,
                {"code": BATCH_NOT_FOUND_CODE, "message": "批次状态已变化，请重试。"},
                False,
            )
        items = active_store.list_items(scope_id, existing["batch_id"])
        return BatchOutcome(
            200,
            _body(
                scope_id=scope_id,
                batch=existing,
                items=items,
                events=_history(active_store, scope_id, existing["batch_id"]),
                created=False,
                reused=True,
                writes=0,
                dispatched_product_ids=[],
                dispatch_errors=[],
                message="已有同一来源的批次：复用，不重复启动。",
            ),
            False,
        )
    except ItemStateChangedError:
        return BatchOutcome(
            409,
            {
                "code": ITEM_STATE_CHANGED_CODE,
                "message": "单款状态已被别处改写，本次未写入。",
                "retryable": True,
            },
            False,
        )


def _submit_batch(
    *,
    scope_id: str,
    selection_digest: str,
    submit_key: str,
    product_ids: Sequence[str] | None,
    import_batch_id: str | None,
    select_all: bool,
    concurrency_budget: int,
    resolve_products: Callable[[str, list[str]], Any] | None,
    resolve_import_items: Callable[[str, str], Any] | None,
    dispatch: Callable[[dict[str, Any]], Any] | None,
    store: BatchStore | None,
) -> BatchOutcome:
    active_store = _resolve_store(store)

    submit_key = _text(submit_key, MAX_KEY_LENGTH)
    if not submit_key:
        return BatchOutcome(
            422,
            {"code": BATCH_KEY_REQUIRED_CODE, "message": "缺少提交标识 submit_key"},
            False,
        )

    try:
        budget = int(concurrency_budget)
    except (TypeError, ValueError):
        return BatchOutcome(
            422,
            {"code": INVALID_CONCURRENCY_BUDGET_CODE, "message": "并发预算必须是不小于 1 的整数"},
            False,
        )
    if budget < 1 or budget > MAX_CONCURRENCY_BUDGET:
        return BatchOutcome(
            422,
            {
                "code": INVALID_CONCURRENCY_BUDGET_CODE,
                "message": f"并发预算必须在 1 到 {MAX_CONCURRENCY_BUDGET} 之间",
            },
            False,
        )

    status_code, resolved = _resolve_plan(
        scope_id=scope_id,
        product_ids=product_ids,
        import_batch_id=import_batch_id,
        select_all=select_all,
        resolve_products=resolve_products,
        resolve_import_items=resolve_import_items,
    )
    if status_code != 200:
        return BatchOutcome(status_code, dict(resolved), False)

    expected_digest = _text(selection_digest, MAX_KEY_LENGTH)
    if expected_digest != resolved["selection_digest"]:
        # 提交时的实际集合与展示的集合不一致：范围既不扩大也不静默缩小。
        return BatchOutcome(
            409,
            {
                "code": SELECTION_CHANGED_CODE,
                "message": "实际选择集合与提交前展示的不一致，请重新确认范围。",
                "expected_selection_digest": expected_digest or None,
                "actual_selection_digest": resolved["selection_digest"],
                "product_ids": resolved["product_ids"],
            },
            False,
        )

    existing = active_store.find_batch_by_source(scope_id, resolved["source_key"])
    if existing is not None:
        items = active_store.list_items(scope_id, existing["batch_id"])
        return BatchOutcome(
            200,
            _body(
                scope_id=scope_id,
                batch=existing,
                items=items,
                events=_history(active_store, scope_id, existing["batch_id"]),
                created=False,
                reused=True,
                writes=0,
                dispatched_product_ids=[],
                dispatch_errors=[],
                message="已有同一来源的批次：复用，不重复启动。",
            ),
            False,
        )

    batch_id = f"bat-{uuid.uuid4().hex[:16]}"
    existing_tasks: dict[str, str] = dict(resolved["existing_task_ids"])
    batch_row = {
        "batch_id": batch_id,
        "scope_id": scope_id,
        "source": resolved["source"],
        "source_key": resolved["source_key"],
        "import_batch_id": resolved["import_batch_id"],
        "selection_digest": resolved["selection_digest"],
        "product_count": len(resolved["product_ids"]),
        "concurrency_budget": budget,
        "submit_key": submit_key,
    }
    item_rows = [
        {
            "item_id": f"bpi-{uuid.uuid4().hex[:16]}",
            "batch_id": batch_id,
            "scope_id": scope_id,
            "product_id": pid,
            "task_id": existing_tasks.get(pid),
            "status": ITEM_QUEUED,
            "attempt": 1,
            "max_attempts": DEFAULT_MAX_ATTEMPTS,
            "failure_category": None,
            "waiting_reason": None,
            "slot_released": True,
            "cancel_result": None,
            "reused_task": pid in existing_tasks,
            "detail": {},
        }
        for pid in resolved["product_ids"]
    ]
    active_store.commit(
        {
            "batches": [batch_row],
            "items": item_rows,
            "events": [
                _event(
                    scope_id=scope_id,
                    batch_id=batch_id,
                    kind=EVENT_BATCH_CREATED,
                    detail={
                        "source": resolved["source"],
                        "import_batch_id": resolved["import_batch_id"],
                        "product_ids": resolved["product_ids"],
                        "selection_digest": resolved["selection_digest"],
                        "concurrency_budget": budget,
                    },
                )
            ],
        }
    )

    stored_batch = active_store.find_batch(scope_id, batch_id) or batch_row
    outcome = _dispatch(
        active_store=active_store,
        scope_id=scope_id,
        batch=stored_batch,
        dispatch=dispatch,
    )
    items = active_store.list_items(scope_id, batch_id)
    return BatchOutcome(
        201,
        _body(
            scope_id=scope_id,
            batch=active_store.find_batch(scope_id, batch_id) or stored_batch,
            items=items,
            events=_history(active_store, scope_id, batch_id),
            created=True,
            reused=False,
            writes=1,
            dispatched_product_ids=outcome["dispatched_product_ids"],
            dispatch_errors=outcome["dispatch_errors"],
            still_queued_product_ids=outcome["still_queued_product_ids"],
            budget_reached=outcome["budget_reached"],
        ),
        True,
    )


# --- 推进、结果与重试 ---------------------------------------------------


def dispatch_batch(
    *,
    scope_id: str,
    batch_id: str,
    dispatch: Callable[[dict[str, Any]], Any] | None = None,
    store: BatchStore | None = None,
) -> BatchOutcome:
    """按并发预算推进排队款；等待人工的款已释放执行槽，不阻塞其他款。"""
    active_store = _resolve_store(store)
    batch = active_store.find_batch(scope_id, batch_id)
    if batch is None:
        return BatchOutcome(
            404, {"code": BATCH_NOT_FOUND_CODE, "message": "指定的批次不存在"}, False
        )
    outcome = _dispatch(
        active_store=active_store,
        scope_id=scope_id,
        batch=batch,
        dispatch=dispatch,
    )
    items = active_store.list_items(scope_id, batch_id)
    return BatchOutcome(
        200,
        _body(
            scope_id=scope_id,
            batch=active_store.find_batch(scope_id, batch_id) or batch,
            items=items,
            events=_history(active_store, scope_id, batch_id),
            dispatched_product_ids=outcome["dispatched_product_ids"],
            dispatch_errors=outcome["dispatch_errors"],
            still_queued_product_ids=outcome["still_queued_product_ids"],
            budget_reached=outcome["budget_reached"],
        ),
        True,
    )


def record_outcome(
    *,
    scope_id: str,
    batch_id: str,
    product_id: str,
    outcome: str,
    failure_category: str | None = None,
    waiting_reason: str | None = None,
    detail: dict[str, Any] | None = None,
    store: BatchStore | None = None,
) -> BatchOutcome:
    """写回一款的执行结果；只推进这一款，不触碰其他款。

    本函数供执行器与演练使用，不作为对外写入口：结果只能来自实际执行，不能由
    客户端声称成功。等待人工即释放执行槽；证据缺口不是技术失败，不消耗重试预算。
    """
    active_store = _resolve_store(store)
    batch = active_store.find_batch(scope_id, batch_id)
    if batch is None:
        return BatchOutcome(
            404, {"code": BATCH_NOT_FOUND_CODE, "message": "指定的批次不存在"}, False
        )
    if outcome not in (ITEM_SUCCEEDED, ITEM_WAITING_HUMAN, ITEM_FAILED):
        return BatchOutcome(
            422,
            {"code": INVALID_OUTCOME_CODE, "message": "结果必须是成功、等待人工或失败之一"},
            False,
        )
    if outcome == ITEM_FAILED and failure_category not in VALID_FAILURE_CATEGORIES:
        return BatchOutcome(
            422,
            {"code": INVALID_OUTCOME_CODE, "message": "失败必须给出已知的失败类别"},
            False,
        )

    items = active_store.list_items(scope_id, batch_id)
    item = next((row for row in items if row["product_id"] == product_id), None)
    if item is None:
        return BatchOutcome(
            404, {"code": ITEM_NOT_FOUND_CODE, "message": "该批次里没有这一款"}, False
        )
    if item["status"] != ITEM_RUNNING:
        return BatchOutcome(
            409,
            {
                "code": ITEM_STATE_CHANGED_CODE,
                "message": "这一款当前不在运行中，结果未写回。",
                "current_status": item["status"],
            },
            False,
        )

    fields: dict[str, Any] = {
        "status": outcome,
        "slot_released": True,
        "detail": dict(item.get("detail") or {}, **dict(detail or {})),
    }
    if outcome == ITEM_WAITING_HUMAN:
        fields["waiting_reason"] = _text(waiting_reason, MAX_REASON_LENGTH) or None
        fields["failure_category"] = None
    elif outcome == ITEM_FAILED:
        fields["failure_category"] = failure_category
        fields["waiting_reason"] = None
    else:
        fields["failure_category"] = None
        fields["waiting_reason"] = None

    kind = {
        ITEM_SUCCEEDED: EVENT_ITEM_SUCCEEDED,
        ITEM_WAITING_HUMAN: EVENT_ITEM_WAITING,
        ITEM_FAILED: EVENT_ITEM_FAILED,
    }[outcome]
    try:
        active_store.commit(
            {
                "item_updates": [
                    {
                        "item_id": item["item_id"],
                        "expected_status": ITEM_RUNNING,
                        "fields": fields,
                    }
                ],
                "events": [
                    _event(
                        scope_id=scope_id,
                        batch_id=batch_id,
                        kind=kind,
                        product_id=product_id,
                        item_id=item["item_id"],
                        detail={
                            "attempt": int(item["attempt"]),
                            "failure_category": failure_category,
                            "waiting_reason": fields.get("waiting_reason"),
                            "slot_released": True,
                        },
                    )
                ],
            }
        )
    except ItemStateChangedError:
        return BatchOutcome(
            409,
            {
                "code": ITEM_STATE_CHANGED_CODE,
                "message": "这一款的状态已被别处改写，结果未写回。",
                "retryable": True,
            },
            False,
        )

    items = active_store.list_items(scope_id, batch_id)
    return BatchOutcome(
        200,
        _body(
            scope_id=scope_id,
            batch=active_store.find_batch(scope_id, batch_id) or batch,
            items=items,
            events=_history(active_store, scope_id, batch_id),
            recorded_product_id=product_id,
            recorded_outcome=outcome,
        ),
        True,
    )


def _select_items(
    items: Sequence[dict[str, Any]], product_ids: Sequence[str]
) -> tuple[list[dict[str, Any]], list[str]]:
    wanted = _unique_ids(product_ids)
    by_product = {row["product_id"]: row for row in items}
    found = [by_product[pid] for pid in wanted if pid in by_product]
    missing = [pid for pid in wanted if pid not in by_product]
    return found, missing


def retry_items(
    *,
    scope_id: str,
    batch_id: str,
    product_ids: Sequence[str],
    store: BatchStore | None = None,
) -> BatchOutcome:
    """只重试选中的失败款：整体校验后整束提交，其他款一律不动。

    证据缺口、已取消、非失败状态与预算耗尽的款都不可经批量重试；任何一款不满足
    就整束拒绝，不产生部分写入。重试只把目标款推回排队并把尝试次数加一 —— 派发
    仍然受并发预算约束。
    """
    active_store = _resolve_store(store)
    batch = active_store.find_batch(scope_id, batch_id)
    if batch is None:
        return BatchOutcome(
            404, {"code": BATCH_NOT_FOUND_CODE, "message": "指定的批次不存在"}, False
        )
    items = active_store.list_items(scope_id, batch_id)
    selected, missing = _select_items(items, product_ids)
    if missing:
        return BatchOutcome(
            404,
            {
                "code": ITEM_NOT_FOUND_CODE,
                "message": "该批次里没有这些商品",
                "missing_product_ids": missing,
            },
            False,
        )
    if not selected:
        return BatchOutcome(
            422,
            {"code": EMPTY_SELECTION_CODE, "message": "没有选中任何一款"},
            False,
        )

    rejected: list[dict[str, Any]] = []
    for row in selected:
        eligible, reason, _remaining = _retry_state(row)
        if not eligible:
            rejected.append(
                {
                    "product_id": row["product_id"],
                    "status": row["status"],
                    "failure_category": row.get("failure_category"),
                    "reason": reason,
                }
            )
    if rejected:
        return BatchOutcome(
            409,
            {
                "code": ITEM_NOT_RETRYABLE_CODE,
                "message": "选中的款里有不可重试项：本次没有重试任何一款。",
                "rejected": rejected,
                "guarantees": _guarantees(),
            },
            False,
        )

    updates = []
    events = []
    for row in selected:
        updates.append(
            {
                "item_id": row["item_id"],
                "expected_status": ITEM_FAILED,
                "fields": {
                    "status": ITEM_QUEUED,
                    "attempt": int(row["attempt"]) + 1,
                    "failure_category": None,
                    "waiting_reason": None,
                    "slot_released": True,
                    # 重试是新的尝试：不再复用导入批次里的原任务，派发时新建一个。
                    "reused_task": False,
                },
            }
        )
        events.append(
            _event(
                scope_id=scope_id,
                batch_id=batch_id,
                kind=EVENT_ITEM_RETRIED,
                product_id=row["product_id"],
                item_id=row["item_id"],
                detail={
                    "previous_attempt": int(row["attempt"]),
                    "new_attempt": int(row["attempt"]) + 1,
                    "previous_failure_category": row.get("failure_category"),
                },
            )
        )

    try:
        active_store.commit({"item_updates": updates, "events": events})
    except ItemStateChangedError:
        return BatchOutcome(
            409,
            {
                "code": ITEM_STATE_CHANGED_CODE,
                "message": "选中款的状态已被别处改写，本次没有重试任何一款。",
                "retryable": True,
            },
            False,
        )

    items = active_store.list_items(scope_id, batch_id)
    return BatchOutcome(
        200,
        _body(
            scope_id=scope_id,
            batch=active_store.find_batch(scope_id, batch_id) or batch,
            items=items,
            events=_history(active_store, scope_id, batch_id),
            retried_product_ids=[row["product_id"] for row in selected],
        ),
        True,
    )


def cancel_items(
    *,
    scope_id: str,
    batch_id: str,
    product_ids: Sequence[str],
    store: BatchStore | None = None,
) -> BatchOutcome:
    """显式取消选中的未终结款；已终结的款不可取消，整束拒绝。

    取消是**唯一**的取消入口：关闭浏览器、断开连接或请求结束都不会取消批次。
    等待人工的款被取消时，待审证据原样保留。
    """
    active_store = _resolve_store(store)
    batch = active_store.find_batch(scope_id, batch_id)
    if batch is None:
        return BatchOutcome(
            404, {"code": BATCH_NOT_FOUND_CODE, "message": "指定的批次不存在"}, False
        )
    items = active_store.list_items(scope_id, batch_id)
    selected, missing = _select_items(items, product_ids)
    if missing:
        return BatchOutcome(
            404,
            {
                "code": ITEM_NOT_FOUND_CODE,
                "message": "该批次里没有这些商品",
                "missing_product_ids": missing,
            },
            False,
        )
    if not selected:
        return BatchOutcome(
            422,
            {"code": EMPTY_SELECTION_CODE, "message": "没有选中任何一款"},
            False,
        )

    rejected = [
        {"product_id": row["product_id"], "status": row["status"]}
        for row in selected
        if row["status"] in TERMINAL_ITEM_STATUSES
    ]
    if rejected:
        return BatchOutcome(
            409,
            {
                "code": ITEM_NOT_CANCELLABLE_CODE,
                "message": "选中的款里有已终结项：本次没有取消任何一款。",
                "rejected": rejected,
            },
            False,
        )

    results = {
        ITEM_QUEUED: CANCEL_BEFORE_START,
        ITEM_RUNNING: CANCEL_WHILE_RUNNING,
        ITEM_WAITING_HUMAN: CANCEL_WHILE_WAITING,
    }
    updates = []
    events = []
    for row in selected:
        result = results[row["status"]]
        updates.append(
            {
                "item_id": row["item_id"],
                "expected_status": row["status"],
                "fields": {
                    "status": ITEM_CANCELLED,
                    "cancel_result": result,
                    "slot_released": True,
                },
            }
        )
        events.append(
            _event(
                scope_id=scope_id,
                batch_id=batch_id,
                kind=EVENT_ITEM_CANCELLED,
                product_id=row["product_id"],
                item_id=row["item_id"],
                detail={"previous_status": row["status"], "cancel_result": result},
            )
        )

    try:
        active_store.commit({"item_updates": updates, "events": events})
    except ItemStateChangedError:
        return BatchOutcome(
            409,
            {
                "code": ITEM_STATE_CHANGED_CODE,
                "message": "选中款的状态已被别处改写，本次没有取消任何一款。",
                "retryable": True,
            },
            False,
        )

    items = active_store.list_items(scope_id, batch_id)
    return BatchOutcome(
        200,
        _body(
            scope_id=scope_id,
            batch=active_store.find_batch(scope_id, batch_id) or batch,
            items=items,
            events=_history(active_store, scope_id, batch_id),
            cancelled_product_ids=[row["product_id"] for row in selected],
        ),
        True,
    )


# --- 只读汇总 -----------------------------------------------------------


def read_batch(
    *,
    scope_id: str,
    batch_id: str,
    limit: int = DEFAULT_HISTORY_LIMIT,
    store: BatchStore | None = None,
) -> dict[str, Any]:
    """按每款当前状态汇总；只读，不推进任何状态。"""
    active_store = _resolve_store(store)
    batch = active_store.find_batch(scope_id, batch_id)
    if batch is None:
        raise BatchNotFoundError(batch_id)
    items = active_store.list_items(scope_id, batch_id)
    bounded = max(1, min(int(limit), MAX_HISTORY_LIMIT))
    events = active_store.list_events(scope_id, batch_id)
    body = _body(
        scope_id=scope_id,
        batch=batch,
        items=items,
        events=events[-bounded:],
    )
    body["history_truncated"] = len(events) > bounded
    return body


def list_batches(
    *,
    scope_id: str,
    limit: int = DEFAULT_LIST_LIMIT,
    store: BatchStore | None = None,
) -> dict[str, Any]:
    """列出该范围内的批次及各自的当前汇总；只读。"""
    active_store = _resolve_store(store)
    bounded = max(1, min(int(limit), MAX_LIST_LIMIT))
    rows = active_store.list_batches(scope_id, bounded)
    batches = []
    for row in rows:
        items = active_store.list_items(scope_id, row["batch_id"])
        summary = summarize(items, int(row["concurrency_budget"]))
        batches.append(
            {
                "batch": _batch_view(row),
                "status": _batch_status(summary),
                "summary": summary,
            }
        )
    return {
        "batch_version": BATCH_VERSION,
        "capability": CAPABILITY,
        "mode": BATCH_MODE,
        "scope_id": scope_id,
        "batches": batches,
        "guarantees": _guarantees(),
    }


def has_active_batch(scope_id: str, store: BatchStore | None = None) -> bool:
    """该范围是否存在仍在进行的批次单款（排队、运行或等待人工）。"""
    return _resolve_store(store).count_active_items(scope_id) > 0


def delete_scope_data(scope_id: str, store: BatchStore | None = None) -> int:
    """清理该范围内的批次、单款与历史；只用于演示实例重置。"""
    return _resolve_store(store).delete_scope_data(scope_id)
