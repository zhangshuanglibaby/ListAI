"""模型调用记录持久化（任务 14）。

记录只保存请求标识、模式、模型、模板摘要、耗时、结束原因、可获用量与状态；
不保存输入全文、口令、密钥或完整报价。表结构与迁移
``0007_model_call_records`` 一致；缺失时按需补建。
"""

from __future__ import annotations

import json
import logging
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator

from sqlalchemy import text

from .db import create_database_engine

LOGGER = logging.getLogger("listai.extractions")

DEFAULT_LIMIT = 20
MAX_LIMIT = 100

SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS model_call_records (
        id BIGSERIAL PRIMARY KEY,
        request_id TEXT NOT NULL,
        trace_id TEXT NOT NULL,
        mode TEXT NOT NULL,
        model TEXT NOT NULL,
        capability TEXT NOT NULL,
        sample_id TEXT NOT NULL,
        template_digest TEXT NOT NULL,
        duration_ms INTEGER NOT NULL DEFAULT 0,
        finish_reason TEXT NOT NULL,
        usage TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False


class ExtractionStoreError(RuntimeError):
    """调用记录存储不可用；调用方应返回通用错误，不泄漏细节。"""


class InvalidCursorError(ValueError):
    """游标非法。"""


@dataclass(frozen=True)
class CallRecord:
    """一条模型调用记录。"""

    payload: dict[str, Any]


def _prepare_schema() -> None:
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
            raise ExtractionStoreError("extraction storage unavailable") from exc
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
    except ExtractionStoreError:
        raise
    except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
        raise ExtractionStoreError("extraction storage unavailable") from exc
    finally:
        engine.dispose()


def record_call(record: dict[str, Any]) -> None:
    """保存一条调用记录；只写入允许的字段。"""
    usage = record.get("usage") or {}
    with _connection(write=True) as connection:
        connection.execute(
            text(
                "INSERT INTO model_call_records "
                "(request_id, trace_id, mode, model, capability, sample_id, "
                "template_digest, duration_ms, finish_reason, usage, status) "
                "VALUES (:request_id, :trace_id, :mode, :model, :capability, "
                ":sample_id, :template_digest, :duration_ms, :finish_reason, "
                ":usage, :status)"
            ),
            {
                "request_id": str(record.get("request_id") or ""),
                "trace_id": str(record.get("trace_id") or ""),
                "mode": str(record.get("mode") or ""),
                "model": str(record.get("model") or ""),
                "capability": str(record.get("capability") or ""),
                "sample_id": str(record.get("sample_id") or ""),
                "template_digest": str(record.get("template_digest") or ""),
                "duration_ms": int(record.get("duration_ms") or 0),
                "finish_reason": str(record.get("finish_reason") or ""),
                "usage": json.dumps(usage, ensure_ascii=False, sort_keys=True),
                "status": str(record.get("status") or ""),
            },
        )


def _row_payload(row: Any) -> dict[str, Any]:
    try:
        usage = json.loads(row[9])
    except (TypeError, ValueError):
        usage = {}
    if not isinstance(usage, dict):
        usage = {}
    return {
        "request_id": row[0],
        "trace_id": row[1],
        "mode": row[2],
        "model": row[3],
        "capability": row[4],
        "sample_id": row[5],
        "template_digest": row[6],
        "duration_ms": int(row[7] or 0),
        "finish_reason": row[8],
        "usage": usage,
        "status": row[10],
        "created_at": row[11].isoformat() if row[11] is not None else None,
    }


def _parse_cursor(cursor: str | None) -> int | None:
    candidate = (cursor or "").strip()
    if not candidate:
        return None
    try:
        value = int(candidate)
    except ValueError as exc:
        raise InvalidCursorError("invalid cursor") from exc
    return value if value > 0 else None


def list_calls(
    cursor: str | None = None, limit: int = DEFAULT_LIMIT
) -> tuple[list[dict[str, Any]], str | None]:
    """按记录标识倒序分页；下一页游标为最后一条记录的标识。"""
    cursor_value = _parse_cursor(cursor)
    bounded = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    with _connection(write=False) as connection:
        if cursor_value is None:
            rows = connection.execute(
                text(
                    "SELECT request_id, trace_id, mode, model, capability, sample_id, "
                    "template_digest, duration_ms, finish_reason, usage, status, "
                    "created_at, id FROM model_call_records ORDER BY id DESC LIMIT :limit"
                ),
                {"limit": bounded + 1},
            ).all()
        else:
            rows = connection.execute(
                text(
                    "SELECT request_id, trace_id, mode, model, capability, sample_id, "
                    "template_digest, duration_ms, finish_reason, usage, status, "
                    "created_at, id FROM model_call_records "
                    "WHERE id < :cursor ORDER BY id DESC LIMIT :limit"
                ),
                {"cursor": cursor_value, "limit": bounded + 1},
            ).all()

    has_more = len(rows) > bounded
    page = rows[:bounded]
    items = [_row_payload(row) for row in page]
    next_cursor = str(page[-1][12]) if has_more and page else None
    return items, next_cursor
