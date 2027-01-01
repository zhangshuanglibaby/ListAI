"""追踪单款执行与模型用量（任务 44）。

本模块是**观测台**，不是任何业务环节的入口，也不是审批、工作流检查点或导出记录的替代品：

- **只读业务记录，只写自己的表。** 批次、运行、步骤、模型、审核与恢复全部从既有业务记录
  **读出**（``batch_processing`` / ``understanding_workflow`` / ``human_resume`` /
  ``evidence_review`` 的只读方法），再与本地追踪表里的跨度合并。追踪表
  ``local_trace_spans`` 只承载观测，不承载任何业务决定。
- **追踪故障不改变业务决定。** 所有写入都包在 ``try`` 里：存储不可用、诊断输出关闭、
  参数不合法都只让本次记录变成「未记录」，绝不抛回业务路径。失败次数与最近一次错误码
  可读（``tracing_health``），因此故障本身仍然可观测。
- **关闭诊断输出后审核照常完成。** 诊断开关只影响追踪写入；本模块对核实存储只有
  ``list_*`` 读调用，没有任何写入口，也不给任何端点加闸门。
- **墙钟耗时不累加并行时长。** 墙钟按时间区间**并集**计算；各跨度时长之和单独列出，
  仅供对照，两者之差即并行重叠。
- **费用按尝试汇总，缺项不填零。** 估算（带日期与币种）、实付、结果未知与回放四类分开；
  缺单价或缺用量一律 ``unknown`` 且金额为 ``None``；没有成功款时不算均值。
- **脱敏。** 记录里不留密钥、原始报价、文件内容、会话与模型隐藏推理；被剔除的键按五类
  计数并写进 ``redaction``，不靠一句「已脱敏」。

表结构与迁移 ``0031_local_tracing`` 保持一致；缺失时按需补建。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Iterator, Sequence

from sqlalchemy import text

from . import batch_processing, evidence_review, human_resume, understanding_workflow
from .db import create_database_engine

LOGGER = logging.getLogger("listai.local_tracing")

CAPABILITY = "local_tracing"
TRACING_VERSION = "local-tracing-v1"
MODE = "replay"

# 观测台永远不替人做任何业务决定。
HUMAN_ONLY = True
AUTO_CONFIRM = False
AUTO_APPROVE = False
AUTO_EXPORT = False
CHANGES_BUSINESS_DECISIONS = False
OBSERVATION_ONLY = True

# --- 诊断输出开关 -------------------------------------------------------

DIAGNOSTICS_ENV = "LISTAI_TRACING_DIAGNOSTICS"

_DISABLED_VALUES = frozenset({"off", "0", "false", "no", "none", "disabled", "close", "closed"})

_DIAGNOSTICS_OVERRIDE: bool | None = None

# --- 跨度种类 -----------------------------------------------------------

KIND_BATCH = "batch"
KIND_RUN = "run"
KIND_STEP = "step"
KIND_MODEL = "model"
KIND_REVIEW = "review"
KIND_RESUME = "resume"
KIND_TOOL = "tool"

VALID_KINDS: tuple[str, ...] = (
    KIND_BATCH,
    KIND_RUN,
    KIND_STEP,
    KIND_MODEL,
    KIND_REVIEW,
    KIND_RESUME,
    KIND_TOOL,
)

KIND_LABELS: dict[str, str] = {
    KIND_BATCH: "批次",
    KIND_RUN: "运行",
    KIND_STEP: "步骤",
    KIND_MODEL: "模型调用",
    KIND_REVIEW: "人工审核",
    KIND_RESUME: "等待与恢复",
    KIND_TOOL: "工具与检索",
}

# --- 跨度状态 -----------------------------------------------------------

STATUS_RUNNING = "RUNNING"
STATUS_SUCCEEDED = "SUCCEEDED"
STATUS_FAILED = "FAILED"
STATUS_UNKNOWN = "UNKNOWN"
STATUS_WAITING_HUMAN = "WAITING_HUMAN"
STATUS_CANCELLED = "CANCELLED"

VALID_STATUSES: tuple[str, ...] = (
    STATUS_RUNNING,
    STATUS_SUCCEEDED,
    STATUS_FAILED,
    STATUS_UNKNOWN,
    STATUS_WAITING_HUMAN,
    STATUS_CANCELLED,
)

STATUS_LABELS: dict[str, str] = {
    STATUS_RUNNING: "进行中",
    STATUS_SUCCEEDED: "成功",
    STATUS_FAILED: "失败",
    STATUS_UNKNOWN: "结果未知",
    STATUS_WAITING_HUMAN: "等待人工",
    STATUS_CANCELLED: "已取消或已作废",
}

# --- 时间归属 -----------------------------------------------------------

WAIT_PROCESSING = "processing"
WAIT_QUEUE = "queue"
WAIT_HUMAN = "human_wait"

VALID_WAIT_KINDS: tuple[str, ...] = (WAIT_PROCESSING, WAIT_QUEUE, WAIT_HUMAN)

WAIT_KIND_LABELS: dict[str, str] = {
    WAIT_PROCESSING: "处理",
    WAIT_QUEUE: "排队",
    WAIT_HUMAN: "人工等待",
}

# --- 费用种类 -----------------------------------------------------------

COST_ESTIMATED = "estimated"
COST_ACTUAL = "actual"
COST_UNKNOWN = "unknown"
COST_REPLAY = "replay"

VALID_COST_KINDS: tuple[str, ...] = (
    COST_ESTIMATED,
    COST_ACTUAL,
    COST_UNKNOWN,
    COST_REPLAY,
)

COST_KIND_LABELS: dict[str, str] = {
    COST_ESTIMATED: "按带日期币种价格配置估算",
    COST_ACTUAL: "账单实付",
    COST_UNKNOWN: "结果未知",
    COST_REPLAY: "回放不产生本次模型费用",
}

# --- 错误分类与可重试范围 -----------------------------------------------

CATEGORY_NONE = "none"
CATEGORY_TIMEOUT = "timeout"
CATEGORY_RATE_LIMIT = "rate_limit"
CATEGORY_TECHNICAL = "technical"
CATEGORY_SCHEMA = "schema"
CATEGORY_EVIDENCE_GAP = "evidence_gap"
CATEGORY_CREDENTIAL = "credential"
CATEGORY_UNSUPPORTED = "unsupported"
CATEGORY_INPUT_CHANGED = "input_revision_changed"
CATEGORY_CANCELLED = "cancelled"

VALID_CATEGORIES: tuple[str, ...] = (
    CATEGORY_NONE,
    CATEGORY_TIMEOUT,
    CATEGORY_RATE_LIMIT,
    CATEGORY_TECHNICAL,
    CATEGORY_SCHEMA,
    CATEGORY_EVIDENCE_GAP,
    CATEGORY_CREDENTIAL,
    CATEGORY_UNSUPPORTED,
    CATEGORY_INPUT_CHANGED,
    CATEGORY_CANCELLED,
)

CATEGORY_LABELS: dict[str, str] = {
    CATEGORY_NONE: "无",
    CATEGORY_TIMEOUT: "超时或结果未知",
    CATEGORY_RATE_LIMIT: "限流",
    CATEGORY_TECHNICAL: "可重试技术故障",
    CATEGORY_SCHEMA: "格式或 Schema 不合格",
    CATEGORY_EVIDENCE_GAP: "证据缺失或范围冲突",
    CATEGORY_CREDENTIAL: "凭据错误",
    CATEGORY_UNSUPPORTED: "不支持所需能力",
    CATEGORY_INPUT_CHANGED: "输入版本或审核已过期",
    CATEGORY_CANCELLED: "已取消",
}

# 统一故障策略：技术故障最多 2 次额外重试；Schema 最多 1 次纠正；
# 证据缺口、凭据错误、不支持的能力与过期输入一律不自动重试。
RETRYABLE_CATEGORIES: frozenset[str] = frozenset(
    {CATEGORY_TIMEOUT, CATEGORY_RATE_LIMIT, CATEGORY_TECHNICAL}
)
CORRECTABLE_CATEGORIES: frozenset[str] = frozenset({CATEGORY_SCHEMA})
NON_RETRYABLE_CATEGORIES: frozenset[str] = frozenset(
    {
        CATEGORY_EVIDENCE_GAP,
        CATEGORY_CREDENTIAL,
        CATEGORY_UNSUPPORTED,
        CATEGORY_INPUT_CHANGED,
        CATEGORY_CANCELLED,
    }
)

MAX_EXTRA_RETRIES = 2
MAX_SCHEMA_CORRECTIONS = 1

RETRY_SCOPE_NOTE = (
    "技术故障默认最多 2 次额外重试；格式或 Schema 不合格最多 1 次纠正；"
    "证据缺口、凭据错误、不支持的能力与过期输入不自动重试。"
)

# --- 规模上限 -----------------------------------------------------------

MAX_ID_LENGTH = 64
MAX_NAME_LENGTH = 120
MAX_KEY_LENGTH = 200
MAX_DETAIL_KEYS = 40
MAX_VALUE_LENGTH = 160
DEFAULT_LIMIT = 200
MAX_LIMIT = 500
MAX_SPANS_PER_REPORT = 500

USAGE_FIELDS: tuple[str, ...] = (
    "prompt_tokens",
    "completion_tokens",
    "cached_tokens",
    "total_tokens",
)

PRICE_FIELDS: tuple[str, ...] = ("input_per_1k", "output_per_1k", "cached_per_1k")

# --- 脱敏 ---------------------------------------------------------------

REDACTION_SECRET = "secrets"
REDACTION_QUOTE = "raw_quotes"
REDACTION_FILE = "file_content"
REDACTION_SESSION = "sessions"
REDACTION_REASONING = "hidden_reasoning"
REDACTION_OVERSIZE = "oversize"

REDACTION_CATEGORIES: tuple[str, ...] = (
    REDACTION_SECRET,
    REDACTION_QUOTE,
    REDACTION_FILE,
    REDACTION_SESSION,
    REDACTION_REASONING,
    REDACTION_OVERSIZE,
)

REDACTION_LABELS: dict[str, str] = {
    REDACTION_SECRET: "密钥与凭据",
    REDACTION_QUOTE: "原始报价与原文引用",
    REDACTION_FILE: "文件内容与落盘路径",
    REDACTION_SESSION: "会话与令牌",
    REDACTION_REASONING: "模型隐藏推理",
    REDACTION_OVERSIZE: "超长取值",
}

# 键名按「归一化后整键」匹配，不做子串匹配（``total_tokens`` 必须保留）。
_SECRET_KEYS = frozenset(
    {
        "secret",
        "secrets",
        "password",
        "passwd",
        "api_key",
        "apikey",
        "access_key",
        "secret_key",
        "private_key",
        "credential",
        "credentials",
        "authorization",
        "auth",
        "bearer",
        "signature",
        "signed_url",
        "presigned_url",
    }
)
_SECRET_SUFFIXES = (
    "_secret",
    "_secrets",
    "_password",
    "_passwd",
    "_api_key",
    "_apikey",
    "_access_key",
    "_secret_key",
    "_private_key",
    "_credential",
    "_credentials",
    "_signature",
)

_SESSION_KEYS = frozenset(
    {
        "session",
        "sessions",
        "session_id",
        "session_token",
        "session_digest",
        "token",
        "tokens",
        "access_token",
        "refresh_token",
        "id_token",
        "csrf",
        "csrf_token",
        "cookie",
        "cookies",
        "set_cookie",
        "token_digest",
    }
)
_SESSION_SUFFIXES = ("_session", "_session_id", "_session_token", "_session_digest", "_csrf")

_QUOTE_KEYS = frozenset(
    {
        "quote",
        "quotes",
        "raw_quote",
        "raw_quotes",
        "quotation",
        "supplier_quote",
        "offer",
        "offer_amount",
        "offer_price",
        "purchase_price",
        "supplier_price",
        "raw_price",
        "amount",
        "price",
        "unit_price",
        "total_price",
        "currency_amount",
    }
)

_FILE_KEYS = frozenset(
    {
        "content",
        "contents",
        "file_content",
        "raw_file",
        "file_bytes",
        "bytes",
        "blob",
        "base64",
        "body",
        "text",
        "csv",
        "csv_text",
        "html",
        "markdown",
        "rows",
        "cells",
        "sheet_rows",
        "storage_key",
        "file_path",
        "disk_path",
        "path",
        "absolute_path",
    }
)

_REASONING_KEYS = frozenset(
    {
        "reasoning",
        "reasoning_content",
        "hidden_reasoning",
        "internal_reasoning",
        "thought",
        "thoughts",
        "thinking",
        "chain_of_thought",
        "cot",
        "scratchpad",
        "deliberation",
    }
)

_SECRET_VALUE_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"sk-[A-Za-z0-9_\-]{8,}", REDACTION_SECRET),
    (r"(?i)\bbearer\s+[A-Za-z0-9._\-]{8,}", REDACTION_SECRET),
    (r"eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}", REDACTION_SESSION),
    (r"-----BEGIN [A-Z ]{2,}-----", REDACTION_SECRET),
    (r"(?i)[?&](?:signature|token|access_key|api_key|secret|session)=[^&\s]+", REDACTION_SECRET),
    (r"\bAKIA[0-9A-Z]{12,}\b", REDACTION_SECRET),
)

REDACTED_MARK = "[redacted]"

# 观测台自己的表；模块里不允许出现指向其他表的写语句。
TRACE_TABLE = "local_trace_spans"

SCHEMA_STATEMENTS: tuple[str, ...] = (
    f"""
    CREATE TABLE IF NOT EXISTS {TRACE_TABLE} (
        span_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        trace_id TEXT NOT NULL,
        parent_span_id TEXT,
        kind TEXT NOT NULL
            CHECK (kind IN ('batch', 'run', 'step', 'model', 'review', 'resume', 'tool')),
        name TEXT NOT NULL,
        status TEXT NOT NULL
            CHECK (status IN ('RUNNING', 'SUCCEEDED', 'FAILED', 'UNKNOWN',
                              'WAITING_HUMAN', 'CANCELLED')),
        product_id TEXT,
        batch_id TEXT,
        task_id TEXT,
        thread_id TEXT,
        input_generation INTEGER,
        input_version TEXT,
        attempt INTEGER NOT NULL DEFAULT 1 CHECK (attempt >= 1),
        wait_kind TEXT NOT NULL DEFAULT 'processing'
            CHECK (wait_kind IN ('processing', 'queue', 'human_wait')),
        started_at TIMESTAMPTZ NOT NULL,
        ended_at TIMESTAMPTZ,
        duration_ms INTEGER,
        error_code TEXT,
        error_category TEXT,
        retryable BOOLEAN NOT NULL DEFAULT FALSE,
        request_id TEXT,
        model TEXT,
        model_version TEXT,
        template_digest TEXT,
        schema_digest TEXT,
        usage TEXT NOT NULL DEFAULT '{{}}',
        cost TEXT NOT NULL DEFAULT '{{}}',
        detail TEXT NOT NULL DEFAULT '{{}}',
        redaction TEXT NOT NULL DEFAULT '{{}}',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    f"CREATE INDEX IF NOT EXISTS ix_local_trace_spans_product "
    f"ON {TRACE_TABLE} (scope_id, product_id, started_at, span_id)",
    f"CREATE INDEX IF NOT EXISTS ix_local_trace_spans_trace "
    f"ON {TRACE_TABLE} (scope_id, trace_id, started_at, span_id)",
)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False

_HEALTH_LOCK = threading.Lock()
_FAILURE_COUNT = 0
_LAST_ERROR_CODE: str | None = None


class TraceStoreError(RuntimeError):
    """追踪存储不可用；调用方**不得**因此改变业务决定。"""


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


def _parse_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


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


def _opt_text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip()[:limit]
    return candidate or None


def _opt_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _opt_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    if isinstance(value, str):
        try:
            return Decimal(value.strip())
        except (InvalidOperation, ValueError):
            return None
    return None


def _money(value: Decimal | None) -> str | None:
    """金额一律输出字符串，避免浮点漂移；未知就是 ``None``，绝不填零。"""
    if value is None:
        return None
    return format(value.quantize(Decimal("0.000001")), "f")


def _normalize_key(name: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(name).strip().lower()).strip("_")


# --- 诊断开关与健康 -----------------------------------------------------


def bind_diagnostics(enabled: bool | None) -> None:
    """测试注入诊断开关；传 ``None`` 恢复按环境变量解析。"""
    global _DIAGNOSTICS_OVERRIDE
    _DIAGNOSTICS_OVERRIDE = enabled


def diagnostics_enabled() -> bool:
    """诊断输出是否开启；关闭只影响追踪写入，不影响任何业务路径。"""
    if _DIAGNOSTICS_OVERRIDE is not None:
        return bool(_DIAGNOSTICS_OVERRIDE)
    raw = os.environ.get(DIAGNOSTICS_ENV)
    if raw is None:
        return True
    return raw.strip().lower() not in _DISABLED_VALUES


def _note_failure(code: str) -> None:
    global _FAILURE_COUNT, _LAST_ERROR_CODE
    with _HEALTH_LOCK:
        _FAILURE_COUNT += 1
        _LAST_ERROR_CODE = code
    LOGGER.warning("local tracing degraded (%s)", code)


def reset_health() -> None:
    """清空失败计数；只用于测试与演示重置。"""
    global _FAILURE_COUNT, _LAST_ERROR_CODE
    with _HEALTH_LOCK:
        _FAILURE_COUNT = 0
        _LAST_ERROR_CODE = None


def tracing_health() -> dict[str, Any]:
    """追踪自身的健康状况：写入失败必须看得见，但不影响业务。"""
    with _HEALTH_LOCK:
        failures = _FAILURE_COUNT
        last_error = _LAST_ERROR_CODE
    return {
        "diagnostics_enabled": diagnostics_enabled(),
        "diagnostics_env": DIAGNOSTICS_ENV,
        "failure_count": failures,
        "last_error_code": last_error,
        "changes_business_decisions": False,
        "note": "追踪写入失败只计数并降级，不改变任何业务决定。",
    }


# --- 脱敏 ---------------------------------------------------------------


def _empty_redaction() -> dict[str, int]:
    return {name: 0 for name in REDACTION_CATEGORIES}


def _classify_key(key: str) -> str | None:
    if key in _SECRET_KEYS or key.endswith(_SECRET_SUFFIXES):
        return REDACTION_SECRET
    if key in _SESSION_KEYS or key.endswith(_SESSION_SUFFIXES):
        return REDACTION_SESSION
    if key in _QUOTE_KEYS:
        return REDACTION_QUOTE
    if key in _FILE_KEYS:
        return REDACTION_FILE
    if key in _REASONING_KEYS:
        return REDACTION_REASONING
    return None


def _classify_value(value: str) -> str | None:
    for pattern, category in _SECRET_VALUE_PATTERNS:
        if re.search(pattern, value):
            return category
    return None


def _redact_value(value: Any, counter: dict[str, int]) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, Decimal):
        return _money(value)
    if isinstance(value, datetime):
        return _iso(value)
    if isinstance(value, str):
        hit = _classify_value(value)
        if hit is not None:
            counter[hit] += 1
            return REDACTED_MARK
        if len(value) > MAX_VALUE_LENGTH:
            counter[REDACTION_OVERSIZE] += 1
            return REDACTED_MARK
        return value
    if isinstance(value, dict):
        return _redact_mapping(value, counter)
    if isinstance(value, (list, tuple)):
        return [_redact_value(item, counter) for item in list(value)[:MAX_DETAIL_KEYS]]
    counter[REDACTION_OVERSIZE] += 1
    return REDACTED_MARK


def _redact_mapping(raw: dict[str, Any], counter: dict[str, int]) -> dict[str, Any]:
    kept: dict[str, Any] = {}
    for name in list(raw)[:MAX_DETAIL_KEYS]:
        key = _normalize_key(name)
        if not key:
            continue
        category = _classify_key(key)
        if category is not None:
            counter[category] += 1
            continue
        kept[key] = _redact_value(raw[name], counter)
    return kept


def redact_detail(raw: Any) -> tuple[dict[str, Any], dict[str, int]]:
    """把调用方给的结构化明细脱敏；返回（脱敏后明细，按类别的剔除计数）。"""
    counter = _empty_redaction()
    if not isinstance(raw, dict):
        return {}, counter
    return _redact_mapping(raw, counter), counter


# --- 费用 ---------------------------------------------------------------


def template_digest(template_version: Any, output_contract_version: Any) -> str:
    """模板与输出契约的摘要；只留摘要，不留提示词全文。

    与模型接入模块的模板摘要逐字对齐（``"<模板>:<契约>"`` 的 SHA-256），
    因此追踪里的模板摘要可以直接与 ``model_call_records.template_digest`` 关联。
    """
    material = (
        f"{_text(template_version, MAX_KEY_LENGTH)}:"
        f"{_text(output_contract_version, MAX_KEY_LENGTH)}"
    )
    return _digest(material.encode("utf-8"))


def schema_digest(output_contract_version: Any) -> str:
    """输出契约（Schema）摘要。"""
    return _digest(_text(output_contract_version, MAX_KEY_LENGTH).encode("utf-8"))


def normalize_usage(raw: Any) -> dict[str, Any]:
    """用量只保留四个计费项；缺失一律 ``None``，不填零。"""
    source = raw if isinstance(raw, dict) else {}
    usage: dict[str, Any] = {}
    for name in USAGE_FIELDS:
        value = _opt_int(source.get(name))
        usage[name] = None if value is None or value < 0 else value
    usage["known"] = all(usage[name] is not None for name in USAGE_FIELDS)
    return usage


def normalize_unit_price(raw: Any) -> dict[str, Any]:
    """单价配置必须带币种与日期；缺项保留为 ``None``。"""
    source = raw if isinstance(raw, dict) else {}
    price: dict[str, Any] = {
        "currency": _opt_text(source.get("currency"), 8),
        "price_date": _opt_text(source.get("price_date"), 32),
    }
    for name in PRICE_FIELDS:
        price[name] = _opt_decimal(source.get(name))
    price["complete"] = bool(price["currency"] and price["price_date"]) and all(
        price[name] is not None for name in PRICE_FIELDS
    )
    return price


def _unknown_cost(reason: str, usage: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": COST_UNKNOWN,
        "kind_label": COST_KIND_LABELS[COST_UNKNOWN],
        "known": False,
        "amount": None,
        "currency": None,
        "price_date": None,
        "may_have_been_billed": True,
        "reason": reason,
        "usage": usage,
    }


def resolve_cost(
    *,
    mode: str,
    usage: Any = None,
    unit_price: Any = None,
    billed: Any = None,
    status: str = STATUS_SUCCEEDED,
    error_category: str | None = None,
) -> dict[str, Any]:
    """把一次尝试的费用归到四类之一；缺单价或缺用量一律未知，不填零。

    - 回放：``replay``，金额 ``None``，不产生本次模型费用；
    - 结果未知（超时、迟到、进程中断）：``unknown``，可能已计费但本地不认定；
    - 账单实付：``actual``，必须带币种与日期；
    - 带日期币种的价格配置 + 完整用量：``estimated``；
    - 其余（缺单价、缺用量、缺币种或缺日期）：``unknown``。
    """
    normalized_usage = normalize_usage(usage)

    if _text(mode, 20) == MODE:
        return {
            "kind": COST_REPLAY,
            "kind_label": COST_KIND_LABELS[COST_REPLAY],
            "known": False,
            "amount": None,
            "currency": None,
            "price_date": None,
            "may_have_been_billed": False,
            "reason": "回放不产生本次模型费用，也不把历史用量算成实时消耗。",
            "usage": normalized_usage,
        }

    if status == STATUS_UNKNOWN or error_category == CATEGORY_TIMEOUT:
        return _unknown_cost(
            "请求结果未知，可能已计费；本地不作「只计费一次」的断言。", normalized_usage
        )

    if billed is not None:
        source = billed if isinstance(billed, dict) else {}
        amount = _opt_decimal(source.get("amount"))
        currency = _opt_text(source.get("currency"), 8)
        price_date = _opt_text(source.get("price_date"), 32)
        if amount is None or not currency or not price_date:
            return _unknown_cost("实付记录缺金额、币种或日期，按未知处理。", normalized_usage)
        return {
            "kind": COST_ACTUAL,
            "kind_label": COST_KIND_LABELS[COST_ACTUAL],
            "known": True,
            "amount": _money(amount),
            "currency": currency,
            "price_date": price_date,
            "may_have_been_billed": True,
            "reason": None,
            "usage": normalized_usage,
        }

    price = normalize_unit_price(unit_price)
    if not price["complete"]:
        return _unknown_cost("缺单价、币种或价格日期，按未知处理，不填零。", normalized_usage)
    if not normalized_usage["known"]:
        return _unknown_cost("缺用量，按未知处理，不填零。", normalized_usage)

    total = Decimal("0")
    for usage_name, price_name in (
        ("prompt_tokens", "input_per_1k"),
        ("completion_tokens", "output_per_1k"),
        ("cached_tokens", "cached_per_1k"),
    ):
        tokens = normalized_usage[usage_name]
        unit = price[price_name]
        total += (Decimal(tokens) / Decimal(1000)) * unit
    return {
        "kind": COST_ESTIMATED,
        "kind_label": COST_KIND_LABELS[COST_ESTIMATED],
        "known": True,
        "amount": _money(total),
        "currency": price["currency"],
        "price_date": price["price_date"],
        "may_have_been_billed": True,
        "reason": None,
        "usage": normalized_usage,
    }


def retry_scope(attempt: Any, error_category: Any) -> dict[str, Any]:
    """按统一故障策略给出可重试范围；不做任何自动重试。"""
    number = _opt_int(attempt) or 1
    category = _text(error_category, 40) or CATEGORY_NONE
    if category in RETRYABLE_CATEGORIES:
        remaining = max(0, MAX_EXTRA_RETRIES - (number - 1))
        return {
            "category": category,
            "category_label": CATEGORY_LABELS.get(category, category),
            "retryable": remaining > 0,
            "remaining": remaining,
            "limit": MAX_EXTRA_RETRIES,
            "reason": None if remaining > 0 else "技术故障重试预算已用尽。",
            "note": RETRY_SCOPE_NOTE,
        }
    if category in CORRECTABLE_CATEGORIES:
        remaining = max(0, MAX_SCHEMA_CORRECTIONS - (number - 1))
        return {
            "category": category,
            "category_label": CATEGORY_LABELS.get(category, category),
            "retryable": remaining > 0,
            "remaining": remaining,
            "limit": MAX_SCHEMA_CORRECTIONS,
            "reason": None if remaining > 0 else "格式纠正次数已用尽，须明确降级到异常处理。",
            "note": RETRY_SCOPE_NOTE,
        }
    if category in NON_RETRYABLE_CATEGORIES:
        return {
            "category": category,
            "category_label": CATEGORY_LABELS.get(category, category),
            "retryable": False,
            "remaining": 0,
            "limit": 0,
            "reason": "该类别不自动重试：等待人工、停止自动重试或拒绝旧结果。",
            "note": RETRY_SCOPE_NOTE,
        }
    return {
        "category": category,
        "category_label": CATEGORY_LABELS.get(category, category),
        "retryable": False,
        "remaining": 0,
        "limit": 0,
        "reason": None,
        "note": RETRY_SCOPE_NOTE,
    }


# --- 存储表面 -----------------------------------------------------------

_SPAN_COLUMNS = (
    "span_id, scope_id, trace_id, parent_span_id, kind, name, status, product_id, "
    "batch_id, task_id, thread_id, input_generation, input_version, attempt, wait_kind, "
    "started_at, ended_at, duration_ms, error_code, error_category, retryable, "
    "request_id, model, model_version, template_digest, schema_digest, usage, cost, "
    "detail, redaction, created_at"
)

_JSON_FIELDS = ("usage", "cost", "detail", "redaction")

_TIMESTAMP_FIELDS = ("started_at", "ended_at", "created_at")

_SPAN_INSERT = (
    f"INSERT INTO {TRACE_TABLE} ({_SPAN_COLUMNS}) "
    "VALUES (:span_id, :scope_id, :trace_id, :parent_span_id, :kind, :name, :status, "
    ":product_id, :batch_id, :task_id, :thread_id, :input_generation, :input_version, "
    ":attempt, :wait_kind, :started_at, :ended_at, :duration_ms, :error_code, "
    ":error_category, :retryable, :request_id, :model, :model_version, "
    ":template_digest, :schema_digest, :usage, :cost, :detail, :redaction, :created_at) "
    "ON CONFLICT (span_id) DO NOTHING"
)


def _span_row(row: Any) -> dict[str, Any]:
    keys = _SPAN_COLUMNS.split(", ")
    record = dict(zip(keys, row))
    record["attempt"] = int(record["attempt"] or 1)
    record["retryable"] = bool(record["retryable"])
    record["input_generation"] = (
        None if record["input_generation"] is None else int(record["input_generation"])
    )
    record["duration_ms"] = (
        None if record["duration_ms"] is None else int(record["duration_ms"])
    )
    for name in _JSON_FIELDS:
        record[name] = _loads_dict(record[name])
    for name in _TIMESTAMP_FIELDS:
        record[name] = _iso(record[name])
    return record


def _normalize_stored(record: dict[str, Any]) -> dict[str, Any]:
    """内存替身读回时与 PostgreSQL 行映射保持一致：时间列一律输出 ISO 字符串。"""
    for name in _TIMESTAMP_FIELDS:
        if name in record:
            record[name] = _iso(record[name])
    return record


class TraceStore:
    """追踪存储的读写表面；只承载观测，不承载任何业务决定。"""

    def append(self, row: dict[str, Any]) -> bool:
        raise NotImplementedError

    def find_span(self, scope_id: str, span_id: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def list_spans(
        self,
        scope_id: str,
        product_id: str | None = None,
        trace_id: str | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def delete_scope_data(self, scope_id: str) -> int:
        raise NotImplementedError


class PostgresTraceStore(TraceStore):
    """PostgreSQL 追踪存储；表结构与迁移 0031 一致。

    同一 ``span_id`` 重复写入是幂等的（``ON CONFLICT DO NOTHING``），因此重放同一次记录
    不会产生第二条跨度。引擎创建本身可能抛异常，必须一并转成存储不可用。
    """

    def _prepare_schema(self) -> None:
        global _SCHEMA_READY
        if _SCHEMA_READY:
            return
        with _SCHEMA_LOCK:
            if _SCHEMA_READY:
                return
            try:
                engine = create_database_engine()
            except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
                raise TraceStoreError("trace storage unavailable") from exc
            try:
                with engine.begin() as connection:
                    for statement in SCHEMA_STATEMENTS:
                        connection.execute(text(statement))
            except TraceStoreError:
                raise
            except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
                raise TraceStoreError("trace storage unavailable") from exc
            finally:
                engine.dispose()
            _SCHEMA_READY = True

    @contextmanager
    def _connection(self, *, write: bool) -> Iterator[Any]:
        self._prepare_schema()
        try:
            engine = create_database_engine()
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
            raise TraceStoreError("trace storage unavailable") from exc
        try:
            if write:
                with engine.begin() as connection:
                    yield connection
            else:
                with engine.connect() as connection:
                    yield connection
        except TraceStoreError:
            raise
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
            raise TraceStoreError("trace storage unavailable") from exc
        finally:
            engine.dispose()

    def append(self, row: dict[str, Any]) -> bool:
        params = dict(row)
        for name in _JSON_FIELDS:
            params[name] = _canonical_json(row.get(name) or {})
        with self._connection(write=True) as connection:
            result = connection.execute(text(_SPAN_INSERT), params)
        return bool(result.rowcount and result.rowcount > 0)

    def find_span(self, scope_id: str, span_id: str) -> dict[str, Any] | None:
        with self._connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {_SPAN_COLUMNS} FROM {TRACE_TABLE} "
                    "WHERE scope_id = :scope_id AND span_id = :span_id"
                ),
                {"scope_id": scope_id, "span_id": span_id},
            ).first()
        return None if row is None else _span_row(row)

    def list_spans(
        self,
        scope_id: str,
        product_id: str | None = None,
        trace_id: str | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> list[dict[str, Any]]:
        clauses = ["scope_id = :scope_id"]
        params: dict[str, Any] = {"scope_id": scope_id, "row_limit": int(limit)}
        if product_id is not None:
            clauses.append("product_id = :product_id")
            params["product_id"] = product_id
        if trace_id is not None:
            clauses.append("trace_id = :trace_id")
            params["trace_id"] = trace_id
        statement = (
            f"SELECT {_SPAN_COLUMNS} FROM {TRACE_TABLE} "
            f"WHERE {' AND '.join(clauses)} ORDER BY started_at, span_id LIMIT :row_limit"
        )
        with self._connection(write=False) as connection:
            rows = connection.execute(text(statement), params).all()
        return [_span_row(row) for row in rows]

    def delete_scope_data(self, scope_id: str) -> int:
        with self._connection(write=True) as connection:
            rows = connection.execute(
                text(
                    f"DELETE FROM {TRACE_TABLE} WHERE scope_id = :scope_id RETURNING span_id"
                ),
                {"scope_id": scope_id},
            ).all()
        return len(rows)


class InMemoryTraceStore(TraceStore):
    """内存替身：语义与 PostgreSQL 实现逐条对应，供契约测试注入。

    ``writes`` 记录每一次写调用，供「观测台只写自己的表」的断言使用。生产路径只使用
    ``PostgresTraceStore``；本实现不替代落库。
    """

    def __init__(self) -> None:
        self.spans: dict[str, dict[str, Any]] = {}
        self.writes: list[str] = []

    def append(self, row: dict[str, Any]) -> bool:
        self.writes.append("append")
        span_id = str(row["span_id"])
        if span_id in self.spans:
            return False
        stored = {name: row.get(name) for name in _SPAN_COLUMNS.split(", ")}
        for name in _JSON_FIELDS:
            stored[name] = dict(row.get(name) or {})
        stored["attempt"] = int(row.get("attempt") or 1)
        stored["retryable"] = bool(row.get("retryable"))
        stored["input_generation"] = _opt_int(row.get("input_generation"))
        stored["duration_ms"] = _opt_int(row.get("duration_ms"))
        stored["created_at"] = _iso(row.get("created_at") or _now())
        self.spans[span_id] = _normalize_stored(stored)
        return True

    def find_span(self, scope_id: str, span_id: str) -> dict[str, Any] | None:
        found = self.spans.get(span_id)
        if found is None or found["scope_id"] != scope_id:
            return None
        return _normalize_stored(dict(found))

    def list_spans(
        self,
        scope_id: str,
        product_id: str | None = None,
        trace_id: str | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> list[dict[str, Any]]:
        rows = []
        for row in self.spans.values():
            if row["scope_id"] != scope_id:
                continue
            if product_id is not None and row.get("product_id") != product_id:
                continue
            if trace_id is not None and row.get("trace_id") != trace_id:
                continue
            rows.append(_normalize_stored(dict(row)))
        rows.sort(key=lambda row: (row["started_at"] or "", row["span_id"]))
        return rows[: int(limit)]

    def delete_scope_data(self, scope_id: str) -> int:
        removed = [key for key, row in self.spans.items() if row["scope_id"] == scope_id]
        for key in removed:
            del self.spans[key]
        return len(removed)


_STORE: TraceStore | None = None


def bind_store(store: TraceStore | None) -> None:
    """测试注入内存替身；传 ``None`` 恢复按需解析。"""
    global _STORE
    _STORE = store


def _resolve_store(store: TraceStore | None = None) -> TraceStore:
    if store is not None:
        return store
    if _STORE is not None:
        return _STORE
    return PostgresTraceStore()


# --- 记录入口（失败即降级，绝不抛回业务路径） ---------------------------


def _span_duration_ms(started_at: datetime, ended_at: datetime | None) -> int | None:
    if ended_at is None:
        return None
    delta = (ended_at - started_at).total_seconds() * 1000
    return max(0, int(delta))


def record_span(
    *,
    scope_id: str,
    kind: str,
    name: str,
    status: str,
    started_at: Any,
    ended_at: Any = None,
    span_id: str | None = None,
    trace_id: str | None = None,
    parent_span_id: str | None = None,
    product_id: str | None = None,
    batch_id: str | None = None,
    task_id: str | None = None,
    thread_id: str | None = None,
    input_generation: Any = None,
    input_version: str | None = None,
    attempt: Any = 1,
    wait_kind: str = WAIT_PROCESSING,
    duration_ms: Any = None,
    error_code: str | None = None,
    error_category: str | None = None,
    request_id: str | None = None,
    model: str | None = None,
    model_version: str | None = None,
    template_digest_value: str | None = None,
    schema_digest_value: str | None = None,
    usage: Any = None,
    cost: Any = None,
    detail: Any = None,
    store: TraceStore | None = None,
) -> dict[str, Any]:
    """记录一条跨度。

    **永不抛异常。** 诊断输出关闭、参数不合法、存储不可用都只让返回值里的
    ``recorded`` 变成 ``False`` 并给出原因；业务路径因此不会因为追踪而改变。
    """
    if not diagnostics_enabled():
        return {"recorded": False, "span_id": None, "reason": "diagnostics_disabled"}

    try:
        started = _parse_time(started_at)
        if started is None:
            _note_failure("invalid_started_at")
            return {"recorded": False, "span_id": None, "reason": "invalid_started_at"}
        finished = _parse_time(ended_at)
        kind_value = _text(kind, 40)
        status_value = _text(status, 40)
        if kind_value not in VALID_KINDS or status_value not in VALID_STATUSES:
            _note_failure("invalid_kind_or_status")
            return {"recorded": False, "span_id": None, "reason": "invalid_kind_or_status"}
        wait_value = _text(wait_kind, 40) or WAIT_PROCESSING
        if wait_value not in VALID_WAIT_KINDS:
            _note_failure("invalid_wait_kind")
            return {"recorded": False, "span_id": None, "reason": "invalid_wait_kind"}

        safe_detail, redaction = redact_detail(detail)
        category = _text(error_category, 40) or None
        if category is not None and category not in VALID_CATEGORIES:
            _note_failure("invalid_error_category")
            return {"recorded": False, "span_id": None, "reason": "invalid_error_category"}

        resolved_duration = _opt_int(duration_ms)
        if resolved_duration is None:
            resolved_duration = _span_duration_ms(started, finished)

        row = {
            "span_id": _text(span_id, MAX_ID_LENGTH) or f"spn-{uuid.uuid4().hex}",
            "scope_id": _text(scope_id, MAX_ID_LENGTH),
            "trace_id": _text(trace_id, MAX_ID_LENGTH) or f"trc-{uuid.uuid4().hex}",
            "parent_span_id": _opt_text(parent_span_id, MAX_ID_LENGTH),
            "kind": kind_value,
            "name": _text(name, MAX_NAME_LENGTH),
            "status": status_value,
            "product_id": _opt_text(product_id, MAX_ID_LENGTH),
            "batch_id": _opt_text(batch_id, MAX_ID_LENGTH),
            "task_id": _opt_text(task_id, MAX_ID_LENGTH),
            "thread_id": _opt_text(thread_id, MAX_ID_LENGTH),
            "input_generation": _opt_int(input_generation),
            "input_version": _opt_text(input_version, MAX_KEY_LENGTH),
            "attempt": max(1, _opt_int(attempt) or 1),
            "wait_kind": wait_value,
            "started_at": started,
            "ended_at": finished,
            "duration_ms": resolved_duration,
            "error_code": _opt_text(error_code, MAX_KEY_LENGTH),
            "error_category": category,
            "retryable": bool(retry_scope(attempt, category)["retryable"]),
            "request_id": _opt_text(request_id, MAX_KEY_LENGTH),
            "model": _opt_text(model, MAX_KEY_LENGTH),
            "model_version": _opt_text(model_version, MAX_KEY_LENGTH),
            "template_digest": _opt_text(template_digest_value, MAX_KEY_LENGTH),
            "schema_digest": _opt_text(schema_digest_value, MAX_KEY_LENGTH),
            "usage": normalize_usage(usage),
            "cost": dict(cost) if isinstance(cost, dict) else {},
            "detail": safe_detail,
            "redaction": redaction,
            "created_at": _now(),
        }
        if not row["scope_id"]:
            _note_failure("missing_scope")
            return {"recorded": False, "span_id": None, "reason": "missing_scope"}
    except Exception as exc:  # noqa: BLE001 - 追踪故障不改变业务决定
        _note_failure(f"invalid_payload:{type(exc).__name__}")
        return {"recorded": False, "span_id": None, "reason": "invalid_payload"}

    try:
        created = _resolve_store(store).append(row)
    except Exception as exc:  # noqa: BLE001 - 追踪故障不改变业务决定
        _note_failure(f"store_unavailable:{type(exc).__name__}")
        return {"recorded": False, "span_id": None, "reason": "store_unavailable"}

    return {
        "recorded": True,
        "span_id": row["span_id"],
        "reason": None if created else "duplicate_span_id",
        "redaction": row["redaction"],
    }


def record_model_attempt(
    *,
    scope_id: str,
    product_id: str,
    capability: str,
    attempt: Any,
    started_at: Any,
    ended_at: Any = None,
    status: str = STATUS_SUCCEEDED,
    mode: str = MODE,
    finish_reason: str | None = None,
    request_id: str | None = None,
    model: str | None = None,
    model_version: str | None = None,
    template_version: str | None = None,
    output_contract_version: str | None = None,
    usage: Any = None,
    unit_price: Any = None,
    billed: Any = None,
    error_code: str | None = None,
    error_category: str | None = None,
    span_id: str | None = None,
    trace_id: str | None = None,
    parent_span_id: str | None = None,
    batch_id: str | None = None,
    task_id: str | None = None,
    thread_id: str | None = None,
    input_generation: Any = None,
    input_version: str | None = None,
    duration_ms: Any = None,
    detail: Any = None,
    store: TraceStore | None = None,
) -> dict[str, Any]:
    """记录一次模型尝试：模板与 Schema 只留摘要，费用按四类归属。

    「可获模型版本」缺失时保持 ``None``（未知），不编造版本号。
    """
    cost = resolve_cost(
        mode=mode,
        usage=usage,
        unit_price=unit_price,
        billed=billed,
        status=status,
        error_category=error_category,
    )
    merged_detail = dict(detail) if isinstance(detail, dict) else {}
    merged_detail["capability"] = capability
    if finish_reason is not None:
        merged_detail["finish_reason"] = finish_reason
    merged_detail["mode"] = mode
    return record_span(
        scope_id=scope_id,
        kind=KIND_MODEL,
        name=f"model:{_text(capability, 80)}",
        status=status,
        started_at=started_at,
        ended_at=ended_at,
        span_id=span_id,
        trace_id=trace_id,
        parent_span_id=parent_span_id,
        product_id=product_id,
        batch_id=batch_id,
        task_id=task_id,
        thread_id=thread_id,
        input_generation=input_generation,
        input_version=input_version,
        attempt=attempt,
        wait_kind=WAIT_PROCESSING,
        duration_ms=duration_ms,
        error_code=error_code,
        error_category=error_category,
        request_id=request_id,
        model=model,
        model_version=model_version,
        template_digest_value=template_digest(template_version, output_contract_version),
        schema_digest_value=schema_digest(output_contract_version),
        usage=usage,
        cost=cost,
        detail=merged_detail,
        store=store,
    )


# --- 只读来源（默认读真实业务记录，可注入） -----------------------------


def _default_read_batch(scope_id: str, batch_id: str) -> dict[str, Any]:
    return batch_processing.read_batch(scope_id=scope_id, batch_id=batch_id)


def _default_list_batches(scope_id: str, limit: int) -> dict[str, Any]:
    return batch_processing.list_batches(scope_id=scope_id, limit=limit)


def _default_read_resume(
    scope_id: str, product_id: str, task_id: str | None, limit: int
) -> dict[str, Any]:
    return human_resume.read_resume_state(
        scope_id=scope_id, product_id=product_id, task_id=task_id, limit=limit
    )


def _default_read_thread(scope_id: str, product_id: str, thread_id: str) -> Any:
    return understanding_workflow.get_thread_snapshot(
        scope_id=scope_id, product_id=product_id, thread_id=thread_id
    )


def _default_read_review(scope_id: str, product_id: str) -> dict[str, Any]:
    """对核实存储只有 ``list_*`` 读调用：追踪不确认事实，也不改任何审核状态。"""
    store = evidence_review._resolve_store()
    return {
        "decisions": list(store.list_decisions(scope_id, product_id)),
        "facts": list(store.list_facts(scope_id, product_id)),
        "issue_states": list(store.list_issue_states(scope_id, product_id)),
        "observations": list(store.list_observations(scope_id, product_id)),
        "intents": list(store.list_intents(scope_id, product_id)),
    }


def _safe_source(name: str, reader: Callable[[], Any]) -> dict[str, Any]:
    """读一个来源；不可用时如实标为不可用，不让整份报告失败。"""
    try:
        return {"name": name, "available": True, "reason": None, "payload": reader()}
    except Exception as exc:  # noqa: BLE001 - 追踪故障不改变业务决定
        _note_failure(f"source_unavailable:{name}:{type(exc).__name__}")
        return {"name": name, "available": False, "reason": type(exc).__name__, "payload": None}


# --- 派生跨度 -----------------------------------------------------------

_ATTEMPT_STATUS_MAP: dict[str, str] = {
    understanding_workflow.CHECKPOINT_RUNNING: STATUS_RUNNING,
    understanding_workflow.ATTEMPT_SUCCEEDED: STATUS_SUCCEEDED,
    understanding_workflow.ATTEMPT_EVIDENCE_GAP: STATUS_WAITING_HUMAN,
    understanding_workflow.ATTEMPT_TECHNICAL: STATUS_FAILED,
    understanding_workflow.ATTEMPT_SCHEMA: STATUS_FAILED,
    understanding_workflow.ATTEMPT_UNSUPPORTED: STATUS_FAILED,
    understanding_workflow.ATTEMPT_UNKNOWN: STATUS_UNKNOWN,
    understanding_workflow.ATTEMPT_DISCARDED_STALE: STATUS_CANCELLED,
}

_ATTEMPT_CATEGORY_MAP: dict[str, str] = {
    understanding_workflow.ATTEMPT_EVIDENCE_GAP: CATEGORY_EVIDENCE_GAP,
    understanding_workflow.ATTEMPT_TECHNICAL: CATEGORY_TECHNICAL,
    understanding_workflow.ATTEMPT_SCHEMA: CATEGORY_SCHEMA,
    understanding_workflow.ATTEMPT_UNSUPPORTED: CATEGORY_UNSUPPORTED,
    understanding_workflow.ATTEMPT_UNKNOWN: CATEGORY_TIMEOUT,
    understanding_workflow.ATTEMPT_DISCARDED_STALE: CATEGORY_INPUT_CHANGED,
}


def _derived_span(**fields: Any) -> dict[str, Any]:
    started = _parse_time(fields.get("started_at"))
    ended = _parse_time(fields.get("ended_at"))
    return {
        "span_id": fields.get("span_id"),
        "scope_id": fields.get("scope_id"),
        "trace_id": fields.get("trace_id"),
        "parent_span_id": fields.get("parent_span_id"),
        "kind": fields.get("kind"),
        "name": fields.get("name"),
        "status": fields.get("status"),
        "product_id": fields.get("product_id"),
        "batch_id": fields.get("batch_id"),
        "task_id": fields.get("task_id"),
        "thread_id": fields.get("thread_id"),
        "input_generation": fields.get("input_generation"),
        "input_version": fields.get("input_version"),
        "attempt": int(fields.get("attempt") or 1),
        "wait_kind": fields.get("wait_kind") or WAIT_PROCESSING,
        "started_at": _iso(started),
        "ended_at": _iso(ended),
        "duration_ms": _span_duration_ms(started, ended) if started is not None else None,
        "error_code": fields.get("error_code"),
        "error_category": fields.get("error_category"),
        "retryable": bool(fields.get("retryable")),
        "request_id": fields.get("request_id"),
        "model": fields.get("model"),
        "model_version": fields.get("model_version"),
        "template_digest": fields.get("template_digest"),
        "schema_digest": fields.get("schema_digest"),
        "usage": dict(fields.get("usage") or {}),
        "cost": dict(fields.get("cost") or {}),
        "detail": dict(fields.get("detail") or {}),
        "redaction": dict(fields.get("redaction") or {}),
        "source": fields.get("source"),
    }


_THREAD_STATUS_MAP: dict[str, str] = {
    understanding_workflow.THREAD_PENDING: STATUS_RUNNING,
    understanding_workflow.THREAD_RUNNING: STATUS_RUNNING,
    understanding_workflow.THREAD_WAITING_HUMAN: STATUS_WAITING_HUMAN,
    understanding_workflow.THREAD_SUCCEEDED: STATUS_SUCCEEDED,
    understanding_workflow.THREAD_FAILED: STATUS_FAILED,
    understanding_workflow.THREAD_SUPERSEDED: STATUS_CANCELLED,
}


def _thread_bounds(attempts: Sequence[dict[str, Any]]) -> tuple[Any, Any]:
    """线程快照不带起止时间：运行跨度取最早开始与最晚结束的检查点。"""
    starts = [row.get("started_at") for row in attempts if row.get("started_at")]
    ends = [row.get("finished_at") for row in attempts if row.get("finished_at")]
    if not starts and not ends:
        return None, None
    parsed_starts = [value for value in (_parse_time(item) for item in starts) if value]
    parsed_ends = [value for value in (_parse_time(item) for item in ends) if value]
    started = min(parsed_starts) if parsed_starts else (min(parsed_ends) if parsed_ends else None)
    ended = max(parsed_ends) if parsed_ends else (max(parsed_starts) if parsed_starts else None)
    return started, ended


def _spans_from_thread(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """从 #21 线程快照派生运行跨度与步骤跨度（尝试逐条保留）。"""
    thread_id = snapshot.get("thread_id")
    trace_id = snapshot.get("trace_id")
    run_span_id = f"run:{thread_id}"
    run_started, run_ended = _thread_bounds(snapshot.get("attempts") or [])
    spans: list[dict[str, Any]] = [
        _derived_span(
            span_id=run_span_id,
            scope_id=snapshot.get("scope_id"),
            trace_id=trace_id,
            parent_span_id=None,
            kind=KIND_RUN,
            name=f"workflow:{thread_id}",
            status=_THREAD_STATUS_MAP.get(snapshot.get("status"), STATUS_UNKNOWN),
            product_id=snapshot.get("product_id"),
            task_id=snapshot.get("task_id"),
            thread_id=thread_id,
            input_generation=snapshot.get("input_generation"),
            input_version=snapshot.get("input_version"),
            started_at=run_started,
            ended_at=run_ended,
            detail={
                "thread_status": snapshot.get("status"),
                "current_node": snapshot.get("current_node"),
                "next_node": snapshot.get("next_node"),
                "waiting_reason": snapshot.get("waiting_reason"),
                "mode": snapshot.get("mode"),
                "failure_category": snapshot.get("failure_category"),
                "failure_code": snapshot.get("failure_code"),
            },
            source="understanding_workflow",
        )
    ]
    for row in snapshot.get("attempts") or []:
        status = _ATTEMPT_STATUS_MAP.get(row.get("status"), STATUS_UNKNOWN)
        category = _ATTEMPT_CATEGORY_MAP.get(row.get("status"))
        spans.append(
            _derived_span(
                span_id=row.get("checkpoint_id"),
                scope_id=snapshot.get("scope_id"),
                trace_id=row.get("trace_id") or trace_id,
                parent_span_id=run_span_id,
                kind=KIND_STEP,
                name=f"node:{row.get('node')}",
                status=status,
                product_id=snapshot.get("product_id"),
                task_id=snapshot.get("task_id"),
                thread_id=thread_id,
                input_generation=snapshot.get("input_generation"),
                input_version=row.get("input_version"),
                attempt=row.get("attempt"),
                wait_kind=WAIT_PROCESSING,
                started_at=row.get("started_at"),
                ended_at=row.get("finished_at"),
                error_code=row.get("failure_code"),
                error_category=category,
                retryable=retry_scope(row.get("attempt"), category)["retryable"],
                request_id=row.get("request_id"),
                detail={
                    "node": row.get("node"),
                    "budget_kind": row.get("budget_kind"),
                    "budget_owner": row.get("budget_owner"),
                    "failure_category": row.get("failure_category"),
                    "checkpoint_status": row.get("status"),
                },
                source="understanding_workflow",
            )
        )
    for effect in snapshot.get("effects") or []:
        kind = effect.get("kind")
        spans.append(
            _derived_span(
                span_id=effect.get("effect_id"),
                scope_id=snapshot.get("scope_id"),
                trace_id=trace_id,
                parent_span_id=run_span_id,
                kind=KIND_MODEL,
                name=f"effect:{kind}",
                status=STATUS_UNKNOWN
                if effect.get("status") == understanding_workflow.EFFECT_STATUS_UNKNOWN
                else (
                    STATUS_CANCELLED
                    if effect.get("status") == understanding_workflow.EFFECT_STATUS_DISCARDED
                    else STATUS_SUCCEEDED
                ),
                product_id=snapshot.get("product_id"),
                task_id=snapshot.get("task_id"),
                thread_id=thread_id,
                input_generation=snapshot.get("input_generation"),
                started_at=effect.get("created_at"),
                ended_at=effect.get("created_at"),
                request_id=effect.get("request_id"),
                error_category=CATEGORY_TIMEOUT
                if effect.get("status") == understanding_workflow.EFFECT_STATUS_UNKNOWN
                else None,
                cost=resolve_cost(mode=MODE),
                detail={
                    "effect_kind": kind,
                    "effect_status": effect.get("status"),
                    "may_have_been_billed": bool(effect.get("may_have_been_billed")),
                    "node": effect.get("node"),
                },
                source="understanding_workflow",
            )
        )
    return spans


def _spans_from_resume(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """从 #23 恢复状态派生人工等待跨度与恢复跨度。"""
    spans: list[dict[str, Any]] = []
    for wait in payload.get("waits") or []:
        spans.append(
            _derived_span(
                span_id=f"wait:{wait.get('wait_id')}",
                scope_id=wait.get("scope_id"),
                trace_id=f"resume:{wait.get('thread_id')}",
                parent_span_id=f"run:{wait.get('thread_id')}",
                kind=KIND_RESUME,
                name="human_wait",
                status=STATUS_WAITING_HUMAN
                if wait.get("status") == human_resume.WAIT_WAITING
                else STATUS_SUCCEEDED,
                product_id=wait.get("product_id"),
                task_id=wait.get("task_id"),
                thread_id=wait.get("thread_id"),
                input_generation=wait.get("input_generation"),
                input_version=wait.get("input_version"),
                wait_kind=WAIT_HUMAN,
                started_at=wait.get("created_at"),
                ended_at=wait.get("released_at") or wait.get("updated_at"),
                detail={
                    "wait_id": wait.get("wait_id"),
                    "wait_status": wait.get("status"),
                    "checkpoint_id": wait.get("checkpoint_id"),
                    "slot_released": bool(wait.get("slot_released")),
                    "waiting_reason_digest": _digest(
                        _text(wait.get("waiting_reason"), MAX_KEY_LENGTH).encode("utf-8")
                    ),
                    "waiting_reason_present": bool(wait.get("waiting_reason")),
                },
                source="human_resume",
            )
        )
    for request in payload.get("requests") or []:
        spans.append(
            _derived_span(
                span_id=f"resume:{request.get('request_id')}",
                scope_id=request.get("scope_id"),
                trace_id=f"resume:{request.get('thread_id')}",
                parent_span_id=f"wait:{request.get('wait_id')}"
                if request.get("wait_id")
                else f"run:{request.get('thread_id')}",
                kind=KIND_RESUME,
                name="resume_request",
                status=STATUS_SUCCEEDED
                if request.get("status") == human_resume.REQ_ENQUEUED
                else (
                    STATUS_WAITING_HUMAN
                    if request.get("status") == human_resume.REQ_PENDING
                    else STATUS_FAILED
                ),
                product_id=request.get("product_id"),
                task_id=request.get("task_id"),
                thread_id=request.get("thread_id"),
                input_generation=request.get("input_generation"),
                wait_kind=WAIT_PROCESSING,
                started_at=request.get("created_at"),
                ended_at=request.get("enqueued_at") or request.get("updated_at"),
                error_code=request.get("outcome_code"),
                detail={
                    "request_id": request.get("request_id"),
                    "decision_id": request.get("decision_id"),
                    "request_status": request.get("status"),
                    "resume_key_digest": _digest(
                        _text(request.get("resume_key"), MAX_KEY_LENGTH).encode("utf-8")
                    ),
                },
                source="human_resume",
            )
        )
    return spans


def _spans_from_batch(payload: dict[str, Any], product_id: str) -> list[dict[str, Any]]:
    """从 #24 批次派生批次跨度与单款跨度。"""
    batch = payload.get("batch") or {}
    spans: list[dict[str, Any]] = [
        _derived_span(
            span_id=f"batch:{batch.get('batch_id')}",
            scope_id=batch.get("scope_id"),
            trace_id=f"batch:{batch.get('batch_id')}",
            parent_span_id=None,
            kind=KIND_BATCH,
            name=f"batch:{batch.get('batch_id')}",
            status=STATUS_RUNNING,
            product_id=None,
            batch_id=batch.get("batch_id"),
            started_at=batch.get("created_at"),
            ended_at=batch.get("updated_at"),
            detail={
                "source": batch.get("source"),
                "product_count": batch.get("product_count"),
                "concurrency_budget": batch.get("concurrency_budget"),
                "selection_digest": batch.get("selection_digest"),
            },
            source="batch_processing",
        )
    ]
    for item in payload.get("items") or []:
        if item.get("product_id") != product_id:
            continue
        status = item.get("status")
        spans.append(
            _derived_span(
                span_id=f"item:{item.get('item_id')}",
                scope_id=item.get("scope_id"),
                trace_id=f"batch:{item.get('batch_id')}",
                parent_span_id=f"batch:{item.get('batch_id')}",
                kind=KIND_BATCH,
                name=f"batch_item:{item.get('item_id')}",
                status=STATUS_WAITING_HUMAN
                if status == batch_processing.ITEM_WAITING_HUMAN
                else (
                    STATUS_SUCCEEDED
                    if status == batch_processing.ITEM_SUCCEEDED
                    else (
                        STATUS_CANCELLED
                        if status == batch_processing.ITEM_CANCELLED
                        else (STATUS_FAILED if status == batch_processing.ITEM_FAILED else STATUS_RUNNING)
                    )
                ),
                product_id=item.get("product_id"),
                batch_id=item.get("batch_id"),
                task_id=item.get("task_id"),
                attempt=item.get("attempt"),
                wait_kind=WAIT_QUEUE
                if status == batch_processing.ITEM_QUEUED
                else WAIT_PROCESSING,
                started_at=item.get("created_at"),
                ended_at=item.get("updated_at"),
                error_code=item.get("failure_category"),
                error_category=_batch_failure_category(item.get("failure_category")),
                retryable=bool(item.get("retry_eligible")),
                detail={
                    "item_id": item.get("item_id"),
                    "item_status": status,
                    "max_attempts": item.get("max_attempts"),
                    "attempts_remaining": item.get("attempts_remaining"),
                    "retry_ineligible_reason": item.get("retry_ineligible_reason"),
                    "reused_task": bool(item.get("reused_task")),
                    "slot_released": bool(item.get("slot_released")),
                },
                source="batch_processing",
            )
        )
    return spans


def _batch_failure_category(raw: Any) -> str | None:
    value = _text(raw, 40)
    if not value:
        return None
    if value == batch_processing.FAILURE_EVIDENCE_GAP:
        return CATEGORY_EVIDENCE_GAP
    if value == batch_processing.FAILURE_INPUT_CHANGED:
        return CATEGORY_INPUT_CHANGED
    if value in (batch_processing.FAILURE_TECHNICAL, batch_processing.FAILURE_LEASE_EXPIRED):
        return CATEGORY_TECHNICAL
    if value == batch_processing.FAILURE_PRODUCT_MISSING:
        return CATEGORY_UNSUPPORTED
    return CATEGORY_TECHNICAL


def _evidence_entries(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """证据只留定位信息与业务取值摘要，**不复制原文引用**。"""
    entries: list[dict[str, Any]] = []
    for candidate in snapshot.get("candidates") or []:
        if not isinstance(candidate, dict):
            continue
        for evidence in candidate.get("evidence") or []:
            if not isinstance(evidence, dict):
                continue
            safe, _counter = redact_detail(
                {
                    "source_kind": evidence.get("source_kind"),
                    "asset_id": evidence.get("asset_id"),
                    "image_id": evidence.get("image_id"),
                    "locator": evidence.get("locator"),
                }
            )
            entries.append(
                {
                    "candidate_id": candidate.get("candidate_id"),
                    "attribute": candidate.get("attribute"),
                    "caliber": candidate.get("caliber"),
                    "scope": candidate.get("scope"),
                    "value": candidate.get("value"),
                    "unit": candidate.get("unit"),
                    "applicable_sku_ids": list(candidate.get("applicable_sku_ids") or []),
                    "evidence_id": _digest(
                        _canonical_json(
                            {
                                "candidate_id": candidate.get("candidate_id"),
                                "source_kind": safe.get("source_kind"),
                                "asset_id": safe.get("asset_id"),
                                "image_id": safe.get("image_id"),
                                "locator": safe.get("locator"),
                            }
                        ).encode("utf-8")
                    )[:16],
                    "source_kind": safe.get("source_kind"),
                    "asset_id": safe.get("asset_id"),
                    "image_id": safe.get("image_id"),
                    "locator": safe.get("locator"),
                    "quote_recorded": False,
                }
            )
    entries.sort(key=lambda item: (str(item["candidate_id"]), item["evidence_id"]))
    return entries


def _review_view(payload: dict[str, Any]) -> dict[str, Any]:
    """审核只留决定、修订与状态；理由只留摘要，不留原文。"""
    decisions = []
    for row in payload.get("decisions") or []:
        decisions.append(
            {
                "decision_id": row.get("decision_id"),
                "thread_id": row.get("thread_id"),
                "issue_key": row.get("issue_key"),
                "decision": row.get("decision"),
                "candidate_id": row.get("candidate_id"),
                "corrected_value": row.get("corrected_value"),
                "corrected_unit": row.get("corrected_unit"),
                "expected_revision": _opt_int(row.get("expected_revision")),
                "result_revision": _opt_int(row.get("result_revision")),
                "issue_status": row.get("issue_status"),
                "occurrence": _opt_int(row.get("occurrence")),
                "fact_id": row.get("fact_id"),
                "actor": row.get("actor"),
                "created_at": _iso(row.get("created_at")),
                "reason_present": bool(row.get("reason")),
                "reason_digest": _digest(
                    _text(row.get("reason"), MAX_KEY_LENGTH).encode("utf-8")
                ),
                "evidence_count": len(row.get("evidence") or []),
            }
        )
    facts = []
    for row in payload.get("facts") or []:
        facts.append(
            {
                "fact_id": row.get("fact_id"),
                "revision": _opt_int(row.get("revision")),
                "field_code": row.get("field_code"),
                "attribute": row.get("attribute"),
                "caliber": row.get("caliber"),
                "scope": row.get("scope"),
                "applicable_sku_ids": list(row.get("applicable_sku_ids") or []),
                "value": row.get("value"),
                "unit": row.get("unit"),
                "status": row.get("status"),
                "confirmed": bool(row.get("confirmed")),
                "needs_recheck": bool(row.get("needs_recheck")),
                "decision_id": row.get("decision_id"),
                "created_at": _iso(row.get("created_at")),
                "evidence_count": len(row.get("evidence") or []),
            }
        )
    states = []
    for row in payload.get("issue_states") or []:
        states.append(
            {
                "issue_key": row.get("issue_key"),
                "occurrence": _opt_int(row.get("occurrence")),
                "thread_id": row.get("thread_id"),
                "rule": row.get("rule"),
                "category": row.get("category"),
                "level": row.get("level"),
                "blocking": bool(row.get("blocking")),
                "code": row.get("code"),
                "status": row.get("status"),
                "decision_id": row.get("decision_id"),
                "created_at": _iso(row.get("created_at")),
                "updated_at": _iso(row.get("updated_at")),
            }
        )
    observations = []
    for row in payload.get("observations") or []:
        observations.append(
            {
                "observation_id": row.get("observation_id"),
                "thread_id": row.get("thread_id"),
                "attribute_code": row.get("attribute_code"),
                "caliber": row.get("caliber"),
                "scope": row.get("scope"),
                "value": row.get("value"),
                "unit": row.get("unit"),
                "status": row.get("status"),
                "asset_id": row.get("asset_id"),
                "created_at": _iso(row.get("created_at")),
            }
        )
    intents = []
    for row in payload.get("intents") or []:
        intents.append(
            {
                "intent_id": row.get("intent_id"),
                "task_id": row.get("task_id"),
                "thread_id": row.get("thread_id"),
                "decision_id": row.get("decision_id"),
                "status": row.get("status"),
                "created_at": _iso(row.get("created_at")),
            }
        )
    return {
        "decisions": decisions,
        "facts": facts,
        "issue_states": states,
        "observations": observations,
        "intents": intents,
    }


# --- 时间归属 -----------------------------------------------------------


def _intervals(spans: Sequence[dict[str, Any]]) -> list[tuple[datetime, datetime]]:
    found: list[tuple[datetime, datetime]] = []
    for span in spans:
        started = _parse_time(span.get("started_at"))
        ended = _parse_time(span.get("ended_at"))
        if started is None or ended is None:
            continue
        if ended < started:
            ended = started
        found.append((started, ended))
    return found


def interval_union_ms(spans: Sequence[dict[str, Any]]) -> int | None:
    """墙钟：按时间区间**并集**计算，绝不累加并行跨度时长。

    没有任何跨度同时具备起止时间时返回 ``None``（未知），不填零。
    """
    intervals = _intervals(spans)
    if not intervals:
        return None
    intervals.sort(key=lambda item: (item[0], item[1]))
    total = 0.0
    current_start, current_end = intervals[0]
    for started, ended in intervals[1:]:
        if started <= current_end:
            if ended > current_end:
                current_end = ended
            continue
        total += (current_end - current_start).total_seconds() * 1000
        current_start, current_end = started, ended
    total += (current_end - current_start).total_seconds() * 1000
    return max(0, int(total))


def span_duration_sum_ms(spans: Sequence[dict[str, Any]]) -> int | None:
    """各跨度时长之和；并行会重复计，仅供与墙钟对照。"""
    total = 0
    seen = False
    for span in spans:
        value = _opt_int(span.get("duration_ms"))
        if value is None:
            continue
        seen = True
        total += value
    return total if seen else None


def summarize_time(spans: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """分开展示墙钟、处理、排队与人工等待；并行重叠单独给出。"""
    wall = interval_union_ms(spans)
    processing = interval_union_ms(
        [span for span in spans if span.get("wait_kind") == WAIT_PROCESSING]
    )
    queue = interval_union_ms(
        [span for span in spans if span.get("wait_kind") == WAIT_QUEUE]
    )
    human = interval_union_ms(
        [span for span in spans if span.get("wait_kind") == WAIT_HUMAN]
    )
    total_sum = span_duration_sum_ms(spans)
    overlap = None
    if wall is not None and total_sum is not None:
        overlap = max(0, total_sum - wall)
    return {
        "wall_clock_ms": wall,
        "processing_ms": processing,
        "queue_ms": queue,
        "human_wait_ms": human,
        "span_duration_sum_ms": total_sum,
        "parallel_overlap_ms": overlap,
        "parallel_detected": bool(overlap),
        "spans_without_duration": sum(
            1 for span in spans if _opt_int(span.get("duration_ms")) is None
        ),
        "note": (
            "墙钟按时间区间并集计算，不累加并行跨度时长；"
            "span_duration_sum_ms 只供对照，两者之差即并行重叠。"
        ),
    }


# --- 费用汇总 -----------------------------------------------------------


def summarize_cost(attempts: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """按尝试汇总已知费用；估算、实付、未知与回放分列，缺项不填零。"""
    groups: dict[tuple[str, str | None, str | None], dict[str, Any]] = {}
    counts = {name: 0 for name in VALID_COST_KINDS}
    unknown_reasons: list[str] = []
    for attempt in attempts:
        cost = attempt.get("cost") or {}
        kind = _text(cost.get("kind"), 20) or COST_UNKNOWN
        if kind not in VALID_COST_KINDS:
            kind = COST_UNKNOWN
        counts[kind] += 1
        if kind == COST_UNKNOWN:
            reason = _text(cost.get("reason"), MAX_KEY_LENGTH)
            if reason and reason not in unknown_reasons:
                unknown_reasons.append(reason)
        if not cost.get("known"):
            continue
        amount = _opt_decimal(cost.get("amount"))
        if amount is None:
            continue
        key = (kind, cost.get("currency"), cost.get("price_date"))
        bucket = groups.setdefault(
            key,
            {
                "kind": kind,
                "kind_label": COST_KIND_LABELS[kind],
                "currency": cost.get("currency"),
                "price_date": cost.get("price_date"),
                "amount": Decimal("0"),
                "attempt_count": 0,
            },
        )
        bucket["amount"] += amount
        bucket["attempt_count"] += 1

    listed = []
    for key in sorted(groups, key=lambda item: (item[0], item[1] or "", item[2] or "")):
        bucket = groups[key]
        listed.append(
            {
                "kind": bucket["kind"],
                "kind_label": bucket["kind_label"],
                "currency": bucket["currency"],
                "price_date": bucket["price_date"],
                "amount": _money(bucket["amount"]),
                "attempt_count": bucket["attempt_count"],
            }
        )
    return {
        "attempt_count": len(list(attempts)),
        "known_attempt_count": sum(1 for item in attempts if (item.get("cost") or {}).get("known")),
        "unknown_attempt_count": counts[COST_UNKNOWN],
        "replay_attempt_count": counts[COST_REPLAY],
        "estimated_attempt_count": counts[COST_ESTIMATED],
        "actual_attempt_count": counts[COST_ACTUAL],
        "groups": listed,
        "unknown_reasons": unknown_reasons,
        "may_have_been_billed_count": sum(
            1 for item in attempts if (item.get("cost") or {}).get("may_have_been_billed")
        ),
        "mixed_kinds_never_summed": True,
        "missing_price_or_usage_is_unknown_not_zero": True,
        "note": (
            "估算与实付分列，不同币种与不同价格日期各自成组，绝不相加；"
            "缺单价或缺用量标未知，不填零。"
        ),
    }


def delivery_cost(
    *,
    cost_summary: dict[str, Any],
    succeeded_products: int,
    failed_products: int,
    mode: str,
) -> dict[str, Any]:
    """单款交付成本：没有成功款就不算均值。"""
    groups = []
    for group in cost_summary.get("groups") or []:
        amount = _opt_decimal(group.get("amount"))
        average = None
        if succeeded_products > 0 and amount is not None:
            average = _money(amount / Decimal(succeeded_products))
        groups.append(
            {
                "kind": group["kind"],
                "kind_label": group["kind_label"],
                "currency": group["currency"],
                "price_date": group["price_date"],
                "amount": group["amount"],
                "attempt_count": group["attempt_count"],
                "average_per_succeeded_product": average,
            }
        )
    return {
        "mode": mode,
        "succeeded_products": succeeded_products,
        "failed_products": failed_products,
        "unknown_attempt_count": cost_summary.get("unknown_attempt_count", 0),
        "replay_attempt_count": cost_summary.get("replay_attempt_count", 0),
        "groups": groups,
        "average_computed": succeeded_products > 0,
        "average_not_computed_reason": None
        if succeeded_products > 0
        else "没有成功款，不计算均值。",
        "note": "回放不产生本次模型费用；未知费用笔数与失败数单独报告。",
    }


# --- 保证与未测项 -------------------------------------------------------


def _guarantees() -> dict[str, Any]:
    return {
        "changes_business_decisions": False,
        "confirms_facts": False,
        "approves_listings": False,
        "exports": False,
        "delivers_files": False,
        "read_only_on_business_stores": True,
        "writes_only_own_table": True,
        "no_external_calls": True,
        "no_model_calls": True,
        "no_file_writes": True,
        "tracing_failure_is_fail_open": True,
        "diagnostics_can_be_disabled": True,
        "review_completes_with_diagnostics_off": True,
        "wall_clock_never_sums_parallel_spans": True,
        "missing_price_or_usage_is_unknown_not_zero": True,
        "no_average_without_succeeded_products": True,
        "replay_costs_are_not_live_costs": True,
        "records_never_hold_secrets": True,
        "records_never_hold_raw_quotes": True,
        "records_never_hold_file_content": True,
        "records_never_hold_sessions": True,
        "records_never_hold_hidden_reasoning": True,
    }


UNTESTED_ITEMS: tuple[dict[str, str], ...] = (
    {
        "item": "真实数据库迁移与真事务",
        "reason": "本机 5432 已被占用；迁移 0031 与追踪表只在内存替身上验证过。",
    },
    {
        "item": "实时模式用量与实付费用",
        "reason": "未授权调用付费模型；实时单价、账单实付与限流重试均未实测。",
    },
    {
        "item": "真实模型版本与请求标识",
        "reason": "回放不返回可获模型版本；model_version 缺失时保持未知，不编造。",
    },
    {
        "item": "worker 执行循环的自动埋点",
        "reason": "本轮不改 worker.py / tasks / batch_processing / human_resume；"
        "跨度由调用方显式记录，尚未接入执行循环。",
    },
    {
        "item": "前端浏览器端到端",
        "reason": "只过 vue-tsc 类型检查，没有浏览器端到端验证。",
    },
)


# --- 报告 ---------------------------------------------------------------


@dataclass
class TraceOutcome:
    status_code: int
    body: dict[str, Any]


def _attempt_view(span: dict[str, Any]) -> dict[str, Any]:
    cost = span.get("cost") or {}
    usage = span.get("usage") or {}
    return {
        "span_id": span.get("span_id"),
        "trace_id": span.get("trace_id"),
        "parent_span_id": span.get("parent_span_id"),
        "kind": span.get("kind"),
        "name": span.get("name"),
        "attempt": span.get("attempt"),
        "status": span.get("status"),
        "status_label": STATUS_LABELS.get(span.get("status"), span.get("status")),
        "finish_reason": (span.get("detail") or {}).get("finish_reason"),
        "error_code": span.get("error_code"),
        "error_category": span.get("error_category"),
        "retry_scope": retry_scope(span.get("attempt"), span.get("error_category")),
        "request_id": span.get("request_id"),
        "model": span.get("model"),
        "model_version": span.get("model_version"),
        "model_version_known": span.get("model_version") is not None,
        "template_digest": span.get("template_digest"),
        "schema_digest": span.get("schema_digest"),
        "started_at": span.get("started_at"),
        "ended_at": span.get("ended_at"),
        "duration_ms": span.get("duration_ms"),
        "wait_kind": span.get("wait_kind"),
        "usage": {
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "cached_tokens": usage.get("cached_tokens"),
            "total_tokens": usage.get("total_tokens"),
            "known": bool(usage.get("known")),
        },
        "cost": {
            "kind": cost.get("kind"),
            "kind_label": cost.get("kind_label"),
            "known": bool(cost.get("known")),
            "amount": cost.get("amount"),
            "currency": cost.get("currency"),
            "price_date": cost.get("price_date"),
            "may_have_been_billed": bool(cost.get("may_have_been_billed")),
            "reason": cost.get("reason"),
        },
        "source": span.get("source"),
    }


def _timeline(spans: Sequence[dict[str, Any]], resume_payload: Any) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for span in spans:
        events.append(
            {
                "at": span.get("started_at"),
                "kind": span.get("kind"),
                "kind_label": KIND_LABELS.get(span.get("kind"), span.get("kind")),
                "name": span.get("name"),
                "status": span.get("status"),
                "span_id": span.get("span_id"),
                "trace_id": span.get("trace_id"),
                "parent_span_id": span.get("parent_span_id"),
                "source": span.get("source"),
            }
        )
    if isinstance(resume_payload, dict):
        for row in resume_payload.get("history") or []:
            events.append(
                {
                    "at": row.get("created_at"),
                    "kind": KIND_RESUME,
                    "kind_label": KIND_LABELS[KIND_RESUME],
                    "name": f"resume_event:{row.get('kind')}",
                    "status": None,
                    "span_id": row.get("event_id"),
                    "trace_id": f"resume:{row.get('thread_id')}",
                    "parent_span_id": row.get("wait_id"),
                    "source": "human_resume",
                }
            )
    events.sort(key=lambda item: (item.get("at") or "", str(item.get("span_id"))))
    return events


def _identity(spans: Sequence[dict[str, Any]], extra: dict[str, Any]) -> dict[str, Any]:
    def collect(name: str) -> list[str]:
        seen = {str(span.get(name)) for span in spans if span.get(name)}
        seen |= {str(value) for value in extra.get(name) or [] if value}
        return sorted(seen)

    generations = sorted(
        {
            int(span["input_generation"])
            for span in spans
            if _opt_int(span.get("input_generation")) is not None
        }
    )
    return {
        "batch_ids": collect("batch_id"),
        "task_ids": collect("task_id"),
        "thread_ids": collect("thread_id"),
        "trace_ids": collect("trace_id"),
        "input_generations": generations,
        "product_id": extra.get("product_id"),
        "scope_id": extra.get("scope_id"),
    }


def _pause_view(resume_payload: Any) -> dict[str, Any]:
    if not isinstance(resume_payload, dict):
        return {"available": False, "reason": "resume_unavailable", "waits": []}
    waits = []
    for wait in resume_payload.get("waits") or []:
        waits.append(
            {
                "wait_id": wait.get("wait_id"),
                "thread_id": wait.get("thread_id"),
                "task_id": wait.get("task_id"),
                "input_generation": wait.get("input_generation"),
                "checkpoint_id": wait.get("checkpoint_id"),
                "status": wait.get("status"),
                "status_label": wait.get("status_label"),
                "waiting_reason": wait.get("waiting_reason"),
                "slot_released": bool(wait.get("slot_released")),
                "released_at": wait.get("released_at"),
                "created_at": wait.get("created_at"),
                "updated_at": wait.get("updated_at"),
            }
        )
    latest = waits[-1] if waits else None
    return {
        "available": True,
        "reason": None,
        "waits": waits,
        "latest_wait_id": None if latest is None else latest["wait_id"],
        "latest_waiting_reason": None if latest is None else latest["waiting_reason"],
        "latest_status": None if latest is None else latest["status"],
    }


def trace_product(
    *,
    scope_id: str,
    product_id: str,
    task_id: str | None = None,
    batch_id: str | None = None,
    thread_id: str | None = None,
    trace_id: str | None = None,
    limit: int = DEFAULT_LIMIT,
    store: TraceStore | None = None,
    read_batch: Callable[[str, str], Any] | None = None,
    list_batches: Callable[[str, int], Any] | None = None,
    read_resume: Callable[[str, str, str | None, int], Any] | None = None,
    read_thread: Callable[[str, str, str], Any] | None = None,
    read_review: Callable[[str, str], Any] | None = None,
) -> dict[str, Any]:
    """按业务标识与父 Trace 串联批次、运行、步骤、模型、审核与恢复。

    **只读。** 任何来源不可用都只让该来源标为不可用并给出原因，整份报告照常返回；
    追踪自身故障不改变任何业务决定。
    """
    bounded = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))

    batch_reader = read_batch or _default_read_batch
    batch_lister = list_batches or _default_list_batches
    resume_reader = read_resume or _default_read_resume
    thread_reader = read_thread or _default_read_thread
    review_reader = read_review or _default_read_review

    spans: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []

    # 1. 本地追踪表里的显式跨度（含模型尝试与工具）。
    recorded = _safe_source(
        "local_trace_spans",
        lambda: _resolve_store(store).list_spans(
            scope_id, product_id=product_id, trace_id=trace_id, limit=MAX_SPANS_PER_REPORT
        ),
    )
    sources.append({"name": recorded["name"], "available": recorded["available"], "reason": recorded["reason"]})
    if recorded["available"]:
        for row in recorded["payload"] or []:
            span = _derived_span(
                span_id=row.get("span_id"),
                scope_id=row.get("scope_id"),
                trace_id=row.get("trace_id"),
                parent_span_id=row.get("parent_span_id"),
                kind=row.get("kind"),
                name=row.get("name"),
                status=row.get("status"),
                product_id=row.get("product_id"),
                batch_id=row.get("batch_id"),
                task_id=row.get("task_id"),
                thread_id=row.get("thread_id"),
                input_generation=row.get("input_generation"),
                input_version=row.get("input_version"),
                attempt=row.get("attempt"),
                wait_kind=row.get("wait_kind"),
                started_at=row.get("started_at"),
                ended_at=row.get("ended_at"),
                duration_ms=row.get("duration_ms"),
                error_code=row.get("error_code"),
                error_category=row.get("error_category"),
                retryable=row.get("retryable"),
                request_id=row.get("request_id"),
                model=row.get("model"),
                model_version=row.get("model_version"),
                template_digest=row.get("template_digest"),
                schema_digest=row.get("schema_digest"),
                usage=row.get("usage"),
                cost=row.get("cost"),
                detail=row.get("detail"),
                redaction=row.get("redaction"),
                source="local_trace_spans",
            )
            spans.append(span)

    # 2. 批次与单款（#24）。
    batch_payload: Any = None
    wanted_batches: list[str] = [batch_id] if batch_id else []
    if not wanted_batches:
        listed = _safe_source(
            "batch_processing.list_batches",
            lambda: batch_lister(scope_id, MAX_LIMIT),
        )
        sources.append(
            {"name": listed["name"], "available": listed["available"], "reason": listed["reason"]}
        )
        if listed["available"]:
            for entry in (listed["payload"] or {}).get("batches") or []:
                batch_row = entry.get("batch") or {}
                items = entry.get("items") or []
                if any(item.get("product_id") == product_id for item in items):
                    wanted_batches.append(str(batch_row.get("batch_id")))
    for wanted in wanted_batches:
        read = _safe_source(
            f"batch_processing.read_batch:{wanted}",
            lambda wanted=wanted: batch_reader(scope_id, wanted),
        )
        sources.append({"name": read["name"], "available": read["available"], "reason": read["reason"]})
        if read["available"] and isinstance(read["payload"], dict):
            batch_payload = read["payload"]
            spans.extend(_spans_from_batch(read["payload"], product_id))

    # 3. 人工等待与恢复（#23）。
    resume_read = _safe_source(
        "human_resume.read_resume_state",
        lambda: resume_reader(scope_id, product_id, task_id, bounded),
    )
    sources.append(
        {
            "name": resume_read["name"],
            "available": resume_read["available"],
            "reason": resume_read["reason"],
        }
    )
    resume_payload = resume_read["payload"] if resume_read["available"] else None
    if isinstance(resume_payload, dict):
        spans.extend(_spans_from_resume(resume_payload))

    # 4. 运行与步骤（#21）：线程标识来自显式参数与恢复等待记录。
    thread_ids: list[str] = []
    if thread_id:
        thread_ids.append(thread_id)
    if isinstance(resume_payload, dict):
        for wait in resume_payload.get("waits") or []:
            candidate = _text(wait.get("thread_id"), MAX_ID_LENGTH)
            if candidate and candidate not in thread_ids:
                thread_ids.append(candidate)
    snapshots: list[dict[str, Any]] = []
    for candidate in thread_ids:
        read = _safe_source(
            f"understanding_workflow.get_thread_snapshot:{candidate}",
            lambda candidate=candidate: thread_reader(scope_id, product_id, candidate),
        )
        sources.append(
            {"name": read["name"], "available": read["available"], "reason": read["reason"]}
        )
        if read["available"] and isinstance(read["payload"], dict):
            snapshots.append(read["payload"])
            spans.extend(_spans_from_thread(read["payload"]))

    # 5. 人工审核（#22）：只读决定、事实修订与问题状态。
    review_read = _safe_source(
        "evidence_review.list_only", lambda: review_reader(scope_id, product_id)
    )
    sources.append(
        {
            "name": review_read["name"],
            "available": review_read["available"],
            "reason": review_read["reason"],
        }
    )
    review_payload = (
        _review_view(review_read["payload"])
        if review_read["available"] and isinstance(review_read["payload"], dict)
        else {"decisions": [], "facts": [], "issue_states": [], "observations": [], "intents": []}
    )

    evidence: list[dict[str, Any]] = []
    for snapshot in snapshots:
        evidence.extend(_evidence_entries(snapshot))

    spans.sort(key=lambda item: (item.get("started_at") or "", str(item.get("span_id"))))

    attempts = [_attempt_view(span) for span in spans if span.get("kind") in (KIND_MODEL, KIND_STEP)]
    model_attempts = [_attempt_view(span) for span in spans if span.get("kind") == KIND_MODEL]
    cost_summary = summarize_cost(model_attempts)
    time_summary = summarize_time(spans)

    succeeded_products = 0
    failed_products = 0
    if isinstance(batch_payload, dict):
        for item in batch_payload.get("items") or []:
            if item.get("status") == batch_processing.ITEM_SUCCEEDED:
                succeeded_products += 1
            elif item.get("status") == batch_processing.ITEM_FAILED:
                failed_products += 1
    else:
        for span in spans:
            if span.get("kind") == KIND_RUN and span.get("status") == STATUS_SUCCEEDED:
                succeeded_products = 1
        if succeeded_products == 0 and any(
            span.get("kind") == KIND_RUN for span in spans
        ):
            failed_products = 1

    redaction = _empty_redaction()
    for span in spans:
        for name, count in (span.get("redaction") or {}).items():
            if name in redaction:
                redaction[name] += int(count or 0)

    return {
        "tracing_version": TRACING_VERSION,
        "capability": CAPABILITY,
        "mode": MODE,
        "scope_id": scope_id,
        "product_id": product_id,
        "diagnostics": tracing_health(),
        "identity": _identity(
            spans,
            {
                "product_id": product_id,
                "scope_id": scope_id,
                "batch_id": [batch_id] if batch_id else [],
                "task_id": [task_id] if task_id else [],
                "thread_id": thread_ids,
                "trace_id": [trace_id] if trace_id else [],
            },
        ),
        "sources": sources,
        "spans": spans,
        "timeline": _timeline(spans, resume_payload),
        "attempts": attempts,
        "model_attempts": model_attempts,
        "pause": _pause_view(resume_payload),
        "resumes": {
            "waits": (resume_payload or {}).get("waits", []) if isinstance(resume_payload, dict) else [],
            "requests": (resume_payload or {}).get("requests", [])
            if isinstance(resume_payload, dict)
            else [],
            "history": (resume_payload or {}).get("history", [])
            if isinstance(resume_payload, dict)
            else [],
        },
        "reviews": review_payload,
        "evidence": evidence,
        "threads": [
            {
                "thread_id": snapshot.get("thread_id"),
                "task_id": snapshot.get("task_id"),
                "trace_id": snapshot.get("trace_id"),
                "input_generation": snapshot.get("input_generation"),
                "input_version": snapshot.get("input_version"),
                "status": snapshot.get("status"),
                "current_node": snapshot.get("current_node"),
                "waiting_reason": snapshot.get("waiting_reason"),
                "failure_category": snapshot.get("failure_category"),
                "failure_code": snapshot.get("failure_code"),
                "failure_point": snapshot.get("failure_point"),
                "retry_budget": snapshot.get("retry_budget"),
                "billing": snapshot.get("billing"),
            }
            for snapshot in snapshots
        ],
        "time": time_summary,
        "cost": cost_summary,
        "delivery": delivery_cost(
            cost_summary=cost_summary,
            succeeded_products=succeeded_products,
            failed_products=failed_products,
            mode=MODE,
        ),
        "redaction": {
            "categories": redaction,
            "labels": dict(REDACTION_LABELS),
            "note": "被剔除的键按类别计数；记录里不留密钥、原始报价、文件内容、会话与模型隐藏推理。",
        },
        "guarantees": _guarantees(),
        "untested": [dict(item) for item in UNTESTED_ITEMS],
    }


def read_span(
    *, scope_id: str, span_id: str, store: TraceStore | None = None
) -> dict[str, Any] | None:
    """按标识读取一条已记录跨度；只读。"""
    try:
        return _resolve_store(store).find_span(scope_id, span_id)
    except Exception as exc:  # noqa: BLE001 - 追踪故障不改变业务决定
        _note_failure(f"store_unavailable:{type(exc).__name__}")
        return None


def delete_scope_data(scope_id: str, store: TraceStore | None = None) -> int:
    """清理该范围内的追踪跨度；只用于演示实例重置。"""
    try:
        return _resolve_store(store).delete_scope_data(scope_id)
    except Exception as exc:  # noqa: BLE001 - 追踪故障不改变业务决定
        _note_failure(f"store_unavailable:{type(exc).__name__}")
        return 0
