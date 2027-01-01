"""可选接入 Langfuse 脱敏追踪（任务 49）。

本模块是**默认关闭、零外发实现**的外部追踪关联台：它把一条**已经存在于本地追踪里的跨度**
整理成一份极小的脱敏载荷，交给调用方注入的追踪客户端；未启用、未授权、已撤销、无凭据、
无客户端、范围不在白名单内、或载荷里出现任何禁止外发的内容时，**一个字都不发送**，本地
追踪照旧完整可用。

结构上钉死的八条边界：

1. **默认关闭，且默认不授权外发。** 服务开关、外发授权与专用凭据是三个互相独立的闸门，
   都必须显式打开；外发范围另有**环境级**与**调用级**两层白名单，两层默认都是空集。
   任一条件不满足时**不发起任何调用**。
2. **撤销是可判定的运行时状态。** 撤销后即使环境变量仍然开着、即使调用方显式声明授权，
   也一律不发送；撤销同时清空已登记的授权范围，不留残余。
3. **本模块不实现任何客户端。** 仓库不新增依赖，本模块也不含任何网络实现：没有端点地址、
   没有传输层代码、没有读取任何密钥明文。追踪客户端由调用方注入；本轮只用**接收替身**
   验证，替身表现一律不写成真实交付。
4. **只有获准的脱敏业务标识与诊断摘要可以离开。** 业务标识一律换成摘要假名；诊断摘要按
   **字段白名单**挑选，明细再按**键白名单**过滤。原文、图片、采购资料、密钥、会话、隐藏
   推理六类在结构上进不了载荷 —— 不靠调用方自觉。
5. **脱敏在本模块出站前完成，并且可机械验证。** 先复用本地追踪模块的脱敏，再叠加本模块
   自己的禁止键与禁止取值闸门；最后一轮校验只要命中任何一项就在**发起调用之前**拒绝。
6. **外部超时或失败只降级，不改业务。** 任何失败路径都返回一个结构化的降级结果并写明
   原因码，绝不抛异常；本模块不写任何业务记录、不读也不改重试预算、不改变任何工作流决定，
   也不触碰本地追踪的写入面。
7. **本地追踪始终完整。** 未启用或外部服务不可用时，本地追踪不受任何影响；本模块对本地
   追踪模块只有只读调用。
8. **不把替身表现当作真实成果。** 报告里真实外发恒为「未测」，外发费用一律未知不填零，
   延迟标注入客户端墙钟。

独立标注、内部标识与任何业务资料都不进入外发载荷。
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields as dataclass_fields
from typing import Any, Protocol

from . import local_tracing

LOGGER = logging.getLogger("listai.langfuse_tracing")

CAPABILITY = "langfuse_tracing"
TRACING_VERSION = "langfuse-tracing-v1"
PAYLOAD_VERSION = "langfuse-outbound-v1"
MODE = "replay"
PROVIDER = "langfuse"

# --- 开关与授权（三个环境变量互相独立） ---------------------------------

ENABLED_ENV = "LISTAI_LANGFUSE_TRACING_ENABLED"
OUTBOUND_ENV = "LISTAI_LANGFUSE_OUTBOUND_AUTHORIZED"
CREDENTIAL_ENV = "LISTAI_LANGFUSE_CREDENTIAL"
SCOPE_ENV = "LISTAI_LANGFUSE_ALLOWED_SCOPES"
ENABLED_VALUES = frozenset({"1", "true", "yes", "on"})

# --- 本模块自己的上限 ---------------------------------------------------

MAX_ID_LENGTH = 64
MAX_REF_LENGTH = 96
MAX_NAME_LENGTH = 120
MAX_SCOPE_CHARS = 64
MAX_SCOPES = 64
DEFAULT_TIMEOUT_SECONDS = 5.0
MAX_TIMEOUT_SECONDS = 30.0
DIGEST_PREFIX = "lf-ref-"
DIGEST_CHARS = 24

# --- 禁止外发的六类（结构性排除，不靠调用方自觉） -----------------------

CATEGORY_RAW_TEXT = "raw_text"
CATEGORY_IMAGES = "images"
CATEGORY_PURCHASE = "purchase_materials"
CATEGORY_SECRETS = "secrets"
CATEGORY_SESSIONS = "sessions"
CATEGORY_REASONING = "hidden_reasoning"

FORBIDDEN_CATEGORIES: tuple[str, ...] = (
    CATEGORY_RAW_TEXT,
    CATEGORY_IMAGES,
    CATEGORY_PURCHASE,
    CATEGORY_SECRETS,
    CATEGORY_SESSIONS,
    CATEGORY_REASONING,
)

#: 第七道闸门：原始内部标识一律不得出现（业务标识只以摘要假名离开）。
CATEGORY_INTERNAL_IDENTIFIER = "internal_identifiers"

EXTRA_GATES: tuple[str, ...] = (CATEGORY_INTERNAL_IDENTIFIER,)

#: 明细里既不在键白名单内、也没命中禁止类的键；单独计数，便于解释「为什么少了」。
DROPPED_NOT_ALLOWLISTED = "not_allowlisted"

ALL_DROP_REASONS: tuple[str, ...] = (
    FORBIDDEN_CATEGORIES + EXTRA_GATES + (DROPPED_NOT_ALLOWLISTED,)
)

CATEGORY_LABELS: dict[str, str] = {
    CATEGORY_RAW_TEXT: "原文与证据引用",
    CATEGORY_IMAGES: "图片与图链",
    CATEGORY_PURCHASE: "采购资料与供应商信息",
    CATEGORY_SECRETS: "密钥与凭据",
    CATEGORY_SESSIONS: "会话与令牌",
    CATEGORY_REASONING: "模型隐藏推理",
    CATEGORY_INTERNAL_IDENTIFIER: "原始内部标识",
    DROPPED_NOT_ALLOWLISTED: "不在明细键白名单内",
}

#: 本模块的六类与本地追踪脱敏类别的对应关系（由契约测试逐项钉住）。
UPSTREAM_CATEGORY_BY_NAME: dict[str, str] = {
    CATEGORY_SECRETS: local_tracing.REDACTION_SECRET,
    CATEGORY_SESSIONS: local_tracing.REDACTION_SESSION,
    CATEGORY_RAW_TEXT: local_tracing.REDACTION_QUOTE,
    CATEGORY_REASONING: local_tracing.REDACTION_REASONING,
}

_RAW_TEXT_KEYS = frozenset(
    {
        "quote",
        "quotes",
        "raw_quote",
        "raw_quotes",
        "text",
        "body",
        "content",
        "contents",
        "snippet",
        "excerpt",
        "passage",
        "document",
        "documents",
    }
)

_IMAGE_KEYS = frozenset(
    {
        "image",
        "images",
        "image_url",
        "image_urls",
        "image_bytes",
        "image_base64",
        "image_data",
        "image_id",
        "image_ids",
        "thumbnail",
        "thumbnails",
        "photo",
        "photos",
        "picture",
        "pictures",
        "media",
        "asset",
        "assets",
        "screenshot",
        "icon",
    }
)

_PURCHASE_KEYS = frozenset(
    {
        "supplier",
        "suppliers",
        "supplier_name",
        "supplier_id",
        "supplier_price",
        "purchase",
        "purchase_order",
        "purchase_price",
        "procurement",
        "factory",
        "factories",
        "quotation",
        "quotations",
        "invoice",
        "invoices",
        "moq",
        "lead_time",
        "cost_price",
    }
)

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
        "public_key",
        "credential",
        "credentials",
        "authorization",
        "auth",
        "bearer",
        "signature",
        "signed_url",
        "presigned_url",
        "token_value",
    }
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

FORBIDDEN_KEYS_BY_CATEGORY: dict[str, frozenset[str]] = {
    CATEGORY_RAW_TEXT: _RAW_TEXT_KEYS,
    CATEGORY_IMAGES: _IMAGE_KEYS,
    CATEGORY_PURCHASE: _PURCHASE_KEYS,
    CATEGORY_SECRETS: _SECRET_KEYS,
    CATEGORY_SESSIONS: _SESSION_KEYS,
    CATEGORY_REASONING: _REASONING_KEYS,
}

#: 禁止外发的取值形态；命中即在发起调用之前拒绝整份载荷。
FORBIDDEN_VALUE_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"(?i)data:image/", CATEGORY_IMAGES),
    (r"(?i)\.(?:png|jpe?g|gif|webp|bmp|svg|tiff|heic)\b", CATEGORY_IMAGES),
    (r"(?i)\b(?:s3|gs|oss|cos|ftp)://", CATEGORY_IMAGES),
    (r"(?i)\bhttps?://", CATEGORY_IMAGES),
    (r"(?i)\bsk-[A-Za-z0-9_\-]{8,}", CATEGORY_SECRETS),
    (r"(?i)\bbearer\s+[A-Za-z0-9._\-]{8,}", CATEGORY_SECRETS),
    (r"-----BEGIN [A-Z ]{2,}-----", CATEGORY_SECRETS),
    (r"\bAKIA[0-9A-Z]{12,}\b", CATEGORY_SECRETS),
    (r"eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}", CATEGORY_SESSIONS),
    (r"(?i)[?&](?:signature|token|access_key|api_key|secret|session)=[^&\s]+", CATEGORY_SECRETS),
    (r"「[^」]{8,}」", CATEGORY_RAW_TEXT),
    (r"\"[^\"]{16,}\"", CATEGORY_RAW_TEXT),
    (
        r"\b(?:spn|trc|prd|bat|tsk|thr|req|scp)-[A-Za-z0-9][A-Za-z0-9_\-]*\b",
        CATEGORY_INTERNAL_IDENTIFIER,
    ),
)

#: 原始内部标识的外形；业务标识只以摘要假名离开。
INTERNAL_IDENTIFIER_PATTERN = re.compile(
    r"\b(?:spn|trc|prd|bat|tsk|thr|req|scp)-[A-Za-z0-9][A-Za-z0-9_\-]*\b"
)

# --- 外发载荷的字段白名单 -----------------------------------------------

#: 业务标识：只以摘要假名离开，原始取值永远不进载荷。
DIGESTED_IDENTIFIERS: tuple[str, ...] = ("scope_id", "trace_id", "span_id", "product_id")

#: 诊断摘要直接从本地跨度读的字段（都是枚举、数值或摘要，不是业务资料）。
DIAGNOSTIC_SOURCE_FIELDS: tuple[str, ...] = (
    "kind",
    "status",
    "name",
    "wait_kind",
    "error_code",
    "error_category",
    "attempt",
    "duration_ms",
    "input_generation",
    "model",
    "model_version",
    "template_digest",
    "schema_digest",
)

#: 诊断摘要里由本模块派生的字段。
DIAGNOSTIC_DERIVED_FIELDS: tuple[str, ...] = (
    "usage",
    "cost_known",
    "cost_kind",
    "detail",
)

DIAGNOSTIC_FIELDS: tuple[str, ...] = DIAGNOSTIC_SOURCE_FIELDS + DIAGNOSTIC_DERIVED_FIELDS

#: 本地跨度里**不外发、也不转摘要**的字段（原始内部标识、时间戳与重试标记）。
DROPPED_SOURCE_FIELDS: tuple[str, ...] = (
    "parent_span_id",
    "batch_id",
    "task_id",
    "thread_id",
    "request_id",
    "input_version",
    "started_at",
    "ended_at",
    "created_at",
    "retryable",
    "redaction",
)

#: 明细键白名单：只有这些键可以随诊断摘要离开，其余一律剔除。
ALLOWED_DETAIL_KEYS: frozenset[str] = frozenset(
    {
        "reason",
        "code",
        "outcome",
        "result",
        "count",
        "total",
        "note",
        "step",
        "stage",
        "state",
        "flag",
        "degraded",
        "cached",
        "warning_count",
        "error_count",
        "retry_count",
        "skipped_count",
        "matched_count",
        "elapsed_ms",
        "queue_ms",
        "wait_ms",
    }
)

# --- 回包契约 -----------------------------------------------------------

RESULT_KEYS: frozenset[str] = frozenset({"accepted", "external_ref", "receipt_version"})

# --- 降级原因码（全部只描述本模块这一侧） -------------------------------

SERVICE_DISABLED = "SERVICE_DISABLED"
OUTBOUND_NOT_AUTHORIZED = "OUTBOUND_NOT_AUTHORIZED"
AUTHORIZATION_REVOKED = "AUTHORIZATION_REVOKED"
CREDENTIAL_NOT_CONFIGURED = "CREDENTIAL_NOT_CONFIGURED"
CLIENT_UNAVAILABLE = "CLIENT_UNAVAILABLE"
SPAN_NOT_ELIGIBLE = "SPAN_NOT_ELIGIBLE"
SCOPE_NOT_ALLOWLISTED = "SCOPE_NOT_ALLOWLISTED"
PAYLOAD_REJECTED = "PAYLOAD_REJECTED"
REQUEST_INVALID = "REQUEST_INVALID"
PUBLISH_TIMEOUT = "PUBLISH_TIMEOUT"
PUBLISH_DISCONNECTED = "PUBLISH_DISCONNECTED"
PUBLISH_UNAVAILABLE = "PUBLISH_UNAVAILABLE"
RESULT_MISSING = "RESULT_MISSING"
RESULT_INVALID = "RESULT_INVALID"
RESULT_OUT_OF_SCOPE = "RESULT_OUT_OF_SCOPE"
EXTERNAL_REJECTED = "EXTERNAL_REJECTED"

DEGRADATION_MESSAGES: dict[str, str] = {
    SERVICE_DISABLED: "外部追踪默认关闭；本次未发送任何资料，本地追踪照旧完整。",
    OUTBOUND_NOT_AUTHORIZED: "未取得外发授权；本次未发送任何资料，本地追踪照旧完整。",
    AUTHORIZATION_REVOKED: "外发授权已被撤销；本次未发送任何资料，本地追踪照旧完整。",
    CREDENTIAL_NOT_CONFIGURED: "未配置外部追踪专用凭据；本次未发送任何资料。",
    CLIENT_UNAVAILABLE: "没有可用的外部追踪客户端；本次未发送任何资料。",
    SPAN_NOT_ELIGIBLE: "本地跨度缺少必需标识或形状不对；本次未发送任何资料。",
    SCOPE_NOT_ALLOWLISTED: "本次范围不在外发白名单内；本次未发送任何资料。",
    PAYLOAD_REJECTED: "载荷命中禁止外发的内容；已在发起调用之前整份拒绝。",
    REQUEST_INVALID: "调用参数不合法；本次未发送任何资料。",
    PUBLISH_TIMEOUT: "外部追踪服务超时；结果未知，已降级为仅本地追踪。",
    PUBLISH_DISCONNECTED: "与外部追踪服务的连接中断；已降级为仅本地追踪。",
    PUBLISH_UNAVAILABLE: "外部追踪服务不可用；已降级为仅本地追踪。",
    RESULT_MISSING: "外部追踪服务没有返回结果；已降级为仅本地追踪。",
    RESULT_INVALID: "外部追踪回包不是合法结果；已拒绝并降级为仅本地追踪。",
    RESULT_OUT_OF_SCOPE: "外部追踪回包越界、出现未声明字段或携带内部标识；已拒绝。",
    EXTERNAL_REJECTED: "外部追踪服务明确拒绝接收；已降级为仅本地追踪。",
}

OUTBOUND_COST: dict[str, Any] = {
    "known": False,
    "amount": None,
    "currency": None,
    "reason": "本轮未授权真实外发；外部追踪服务的计价与用量未知，不填零。",
}

LATENCY_SOURCE = "injected_client_wall_clock"


class PublishTimeout(TimeoutError):
    """追踪客户端在约定时间内没有返回。"""


class PayloadRejected(ValueError):
    """构造出的载荷命中禁止外发的内容；必须在发起任何调用之前抛出。"""


@dataclass(frozen=True)
class TraceRequest:
    """一次外发载荷；刻意不含任何原始内部标识、标注或业务资料。"""

    payload_version: str
    capability: str
    scope_ref: str
    trace_ref: str
    span_ref: str
    product_ref: str | None
    diagnostic: dict[str, Any]
    timeout_seconds: float


class TraceClient(Protocol):
    """注入的外部追踪客户端契约；本模块不提供任何实现。"""

    def publish(self, request: TraceRequest) -> Any:  # pragma: no cover - 协议声明
        ...


# --- 客户端注入 ---------------------------------------------------------

_BOUND_CLIENT: Any = None


def bind_client(client: Any | None) -> None:
    """绑定模块级默认客户端；传 None 恢复为「没有客户端」。"""
    global _BOUND_CLIENT
    _BOUND_CLIENT = client


def _resolve_client(client: Any | None) -> Any:
    return client if client is not None else _BOUND_CLIENT


def _client_kind(client: Any) -> str:
    kind = getattr(client, "client_kind", "unknown")
    return kind if isinstance(kind, str) and kind else "unknown"


# --- 开关、授权与撤销 ---------------------------------------------------

_REVOKED = False
_GRANTED_SCOPES: frozenset[str] = frozenset()


def service_enabled(enabled: bool | None = None) -> bool:
    """外部追踪是否启用；默认关闭，必须显式打开。"""
    if enabled is not None:
        return bool(enabled)
    return os.environ.get(ENABLED_ENV, "").strip().lower() in ENABLED_VALUES


def authorization_revoked() -> bool:
    """外发授权是否已被撤销；撤销是运行时状态，与环境变量无关。"""
    return _REVOKED


def outbound_authorized(authorized: bool | None = None) -> bool:
    """是否取得外发授权；默认不授权，撤销优先于任何环境变量与显式声明。"""
    if _REVOKED:
        return False
    if authorized is not None:
        return bool(authorized)
    return os.environ.get(OUTBOUND_ENV, "").strip().lower() in ENABLED_VALUES


def credential_configured() -> bool:
    """外部追踪专用凭据是否已配置；**只判断存在性，从不读取或回显取值**。"""
    return bool((os.environ.get(CREDENTIAL_ENV) or "").strip())


def _scope_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, bytes, Mapping)):
        raise ValueError("范围白名单必须是字符串序列，不能是单个字符串或映射。")
    try:
        items = list(value)
    except TypeError as error:
        raise ValueError("范围白名单必须是字符串序列。") from error
    selected: list[str] = []
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("范围必须是非空字符串。")
        name = item.strip()
        if len(name) > MAX_SCOPE_CHARS:
            raise ValueError("范围超长。")
        if name not in selected:
            selected.append(name)
    if len(selected) > MAX_SCOPES:
        raise ValueError("范围数量超限。")
    return selected


def _env_allowed_scopes() -> list[str]:
    raw = os.environ.get(SCOPE_ENV) or ""
    selected: list[str] = []
    for chunk in raw.split(","):
        name = chunk.strip()
        if not name or len(name) > MAX_SCOPE_CHARS or name in selected:
            continue
        selected.append(name)
        if len(selected) >= MAX_SCOPES:
            break
    return selected


def grant_authorization(scopes: Any = None) -> dict[str, Any]:
    """显式登记本次运行获准外发的范围，并解除撤销状态。"""
    global _REVOKED, _GRANTED_SCOPES
    _GRANTED_SCOPES = frozenset(_scope_list(scopes))
    _REVOKED = False
    return authorization_state()


def revoke_authorization() -> dict[str, Any]:
    """撤销外发授权：清空已登记范围并置撤销标志；此后零发送。"""
    global _REVOKED, _GRANTED_SCOPES
    _GRANTED_SCOPES = frozenset()
    _REVOKED = True
    return authorization_state()


def authorization_state() -> dict[str, Any]:
    """当前授权状态；撤销后已登记范围一律为空。"""
    return {
        "service_enabled": service_enabled(),
        "outbound_authorized": outbound_authorized(),
        "revoked": _REVOKED,
        "granted_scopes": sorted(_GRANTED_SCOPES),
        "env_allowed_scopes": sorted(_env_allowed_scopes()),
        "credential_configured": credential_configured(),
    }


def readiness(client: Any | None = None) -> dict[str, Any]:
    """发车前的闸门与本模块**无法核实**的事实；无法核实的一律标未测。"""
    active = _resolve_client(client)
    blockers: list[str] = []
    if not service_enabled():
        blockers.append(SERVICE_DISABLED)
    if not outbound_authorized():
        blockers.append(AUTHORIZATION_REVOKED if _REVOKED else OUTBOUND_NOT_AUTHORIZED)
    if not credential_configured():
        blockers.append(CREDENTIAL_NOT_CONFIGURED)
    if active is None:
        blockers.append(CLIENT_UNAVAILABLE)
    return {
        "provider": PROVIDER,
        "payload_version": PAYLOAD_VERSION,
        "service_enabled": service_enabled(),
        "outbound_authorized": outbound_authorized(),
        "authorization_revoked": _REVOKED,
        "credential_configured": credential_configured(),
        "credential_env": CREDENTIAL_ENV,
        "client_bound": active is not None,
        "client_kind": _client_kind(active) if active is not None else "",
        "ready": not blockers,
        "blockers": blockers,
        # 下面四项本模块**无法**自行核实，一律如实标未测/未知。
        "permission_verified": "untested",
        "pricing": "unknown",
        "service_availability": "untested",
        "ark_credentials_reused": False,
    }


# --- 小工具 -------------------------------------------------------------


def _clean(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:limit]


def _opt_clean(value: Any, limit: int) -> str | None:
    cleaned = _clean(value, limit)
    return cleaned or None


def _opt_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def digest_token(value: Any) -> str:
    """把内部标识换成不可逆的摘要假名；同一取值恒得同一假名，便于关联同一次执行。"""
    material = f"{CAPABILITY}:{_clean(value, MAX_ID_LENGTH)}"
    return DIGEST_PREFIX + hashlib.sha256(material.encode("utf-8")).hexdigest()[:DIGEST_CHARS]


def _timeout(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("超时必须是数值。")
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0 or seconds > MAX_TIMEOUT_SECONDS:
        raise ValueError("超时必须落在 (0, 30] 秒内。")
    return seconds


def forbidden_category_of_key(key: Any) -> str | None:
    """键名是否属于禁止外发的类别；按归一化整键匹配，不做子串匹配。"""
    if not isinstance(key, str):
        return None
    name = re.sub(r"[^a-z0-9]+", "_", key.strip().lower()).strip("_")
    if not name:
        return None
    for category, keys in FORBIDDEN_KEYS_BY_CATEGORY.items():
        if name in keys:
            return category
    return None


def forbidden_category_of_value(value: Any) -> str | None:
    """取值是否命中禁止外发的形态；命中即整份载荷在出站前被拒绝。"""
    if not isinstance(value, str) or not value:
        return None
    for pattern, category in FORBIDDEN_VALUE_PATTERNS:
        if re.search(pattern, value):
            return category
    return None


def _first_violation(node: Any) -> str | None:
    if isinstance(node, Mapping):
        for raw_key, value in node.items():
            hit = forbidden_category_of_key(raw_key)
            if hit is not None:
                return hit
            nested = _first_violation(value)
            if nested is not None:
                return nested
        return None
    if isinstance(node, (list, tuple)):
        for item in node:
            nested = _first_violation(item)
            if nested is not None:
                return nested
        return None
    if isinstance(node, str):
        return forbidden_category_of_value(node)
    return None


def _empty_dropped() -> dict[str, int]:
    return {name: 0 for name in ALL_DROP_REASONS}


def _enum(value: Any, allowed: Sequence[str], limit: int = 40) -> str | None:
    cleaned = _clean(value, limit)
    return cleaned if cleaned in allowed else None


def _detail_summary(
    raw: Any, dropped: dict[str, int]
) -> tuple[dict[str, Any], dict[str, int]]:
    """明细摘要：先过本地追踪的脱敏，再按本模块的键白名单与禁止键过滤。"""
    safe, counter = local_tracing.redact_detail(raw)
    kept: dict[str, Any] = {}
    for name, value in safe.items():
        category = forbidden_category_of_key(name)
        if category is not None:
            dropped[category] += 1
            continue
        if name not in ALLOWED_DETAIL_KEYS:
            dropped[DROPPED_NOT_ALLOWLISTED] += 1
            continue
        kept[name] = value
    return kept, counter


def _diagnostic(
    span: Mapping[str, Any], dropped: dict[str, int]
) -> tuple[dict[str, Any], dict[str, int]]:
    usage = local_tracing.normalize_usage(span.get("usage"))
    cost = span.get("cost")
    cost_known = bool(cost.get("known")) if isinstance(cost, Mapping) else False
    cost_kind = _enum(
        cost.get("kind") if isinstance(cost, Mapping) else None,
        local_tracing.VALID_COST_KINDS,
    )
    detail, redaction = _detail_summary(span.get("detail"), dropped)
    diagnostic: dict[str, Any] = {
        "kind": _enum(span.get("kind"), local_tracing.VALID_KINDS),
        "status": _enum(span.get("status"), local_tracing.VALID_STATUSES),
        "name": _opt_clean(span.get("name"), MAX_NAME_LENGTH),
        "wait_kind": _enum(span.get("wait_kind"), local_tracing.VALID_WAIT_KINDS),
        "error_code": _opt_clean(span.get("error_code"), MAX_NAME_LENGTH),
        "error_category": _enum(span.get("error_category"), local_tracing.VALID_CATEGORIES),
        "attempt": _opt_int(span.get("attempt")),
        "duration_ms": _opt_int(span.get("duration_ms")),
        "input_generation": _opt_int(span.get("input_generation")),
        "model": _opt_clean(span.get("model"), MAX_NAME_LENGTH),
        "model_version": _opt_clean(span.get("model_version"), MAX_NAME_LENGTH),
        "template_digest": _opt_clean(span.get("template_digest"), MAX_NAME_LENGTH),
        "schema_digest": _opt_clean(span.get("schema_digest"), MAX_NAME_LENGTH),
        "usage": usage,
        "cost_known": cost_known,
        "cost_kind": cost_kind,
        "detail": detail,
    }
    return diagnostic, redaction


def build_outbound_request(
    span: Any,
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[TraceRequest, dict[str, int], dict[str, int]]:
    """从一条本地跨度构造外发载荷；**只读，不发起任何调用**。

    返回（载荷，本模块闸门的剔除计数，本地追踪脱敏计数）。载荷命中任何禁止外发的键或取值时
    抛 ``PayloadRejected`` —— 调用方必须在发起调用之前处理掉，因此越界内容永远没有机会离开。
    """
    if not isinstance(span, Mapping):
        raise PayloadRejected(SPAN_NOT_ELIGIBLE)
    for name in ("scope_id", "trace_id", "span_id"):
        if not _clean(span.get(name), MAX_ID_LENGTH):
            raise PayloadRejected(SPAN_NOT_ELIGIBLE)
    seconds = _timeout(timeout_seconds)
    dropped = _empty_dropped()
    product_id = _opt_clean(span.get("product_id"), MAX_ID_LENGTH)
    diagnostic, redaction = _diagnostic(span, dropped)
    request = TraceRequest(
        payload_version=PAYLOAD_VERSION,
        capability=CAPABILITY,
        scope_ref=digest_token(span.get("scope_id")),
        trace_ref=digest_token(span.get("trace_id")),
        span_ref=digest_token(span.get("span_id")),
        product_ref=digest_token(product_id) if product_id else None,
        diagnostic=diagnostic,
        timeout_seconds=seconds,
    )
    violation = _first_violation(_request_payload(request))
    if violation is not None:
        raise PayloadRejected(violation)
    return request, dropped, redaction


def _request_payload(request: TraceRequest) -> dict[str, Any]:
    return {item.name: getattr(request, item.name) for item in dataclass_fields(request)}


def outbound_catalogue() -> dict[str, Any]:
    """可导出的外发清单：授权范围、允许传输的字段，以及明确禁止的类别。"""
    return {
        "capability": CAPABILITY,
        "payload_version": PAYLOAD_VERSION,
        "provider": PROVIDER,
        "mode": MODE,
        "request_fields": tuple(item.name for item in dataclass_fields(TraceRequest)),
        "digested_identifiers": DIGESTED_IDENTIFIERS,
        "diagnostic_fields": DIAGNOSTIC_FIELDS,
        "allowed_detail_keys": tuple(sorted(ALLOWED_DETAIL_KEYS)),
        "dropped_source_fields": DROPPED_SOURCE_FIELDS,
        "result_keys": tuple(sorted(RESULT_KEYS)),
        "forbidden_categories": FORBIDDEN_CATEGORIES,
        "extra_gates": EXTRA_GATES,
        "forbidden_category_labels": {
            name: CATEGORY_LABELS[name] for name in FORBIDDEN_CATEGORIES + EXTRA_GATES
        },
        "forbidden_keys": {
            name: tuple(sorted(keys)) for name, keys in FORBIDDEN_KEYS_BY_CATEGORY.items()
        },
        "forbidden_value_patterns": tuple(pattern for pattern, _ in FORBIDDEN_VALUE_PATTERNS),
        "upstream_category_by_name": dict(UPSTREAM_CATEGORY_BY_NAME),
        "identifiers_are_digested": True,
        "redaction_layer": "本地追踪脱敏 + 本模块出站前闸门",
        "redaction_happens_before_dispatch": True,
        "authorization": authorization_state(),
    }


# --- 结果装配 -----------------------------------------------------------


def _result(
    *,
    dispatched: bool,
    reason: str | None,
    client: Any = None,
    correlation: dict[str, Any] | None = None,
    redaction: dict[str, int] | None = None,
    dropped: dict[str, int] | None = None,
    latency_ms: int | None = None,
) -> dict[str, Any]:
    delivered = dispatched and reason is None
    return {
        "capability": CAPABILITY,
        "tracing_version": TRACING_VERSION,
        "payload_version": PAYLOAD_VERSION,
        "mode": MODE,
        "dispatched": dispatched,
        "delivered": delivered,
        "degraded": not delivered,
        "reason": reason,
        "message": DEGRADATION_MESSAGES.get(reason, "") if reason else "",
        "correlation": correlation or {},
        "redaction": redaction or {},
        "dropped": dropped or _empty_dropped(),
        "outbound_cost": dict(OUTBOUND_COST),
        "latency_ms": latency_ms,
        "latency_source": LATENCY_SOURCE,
        # 外部失败一律不影响业务侧；这四项是结构性事实，不是声明。
        "business_records_unchanged": True,
        "retry_budget_unchanged": True,
        "workflow_decision_unchanged": True,
        "local_tracing_untouched": True,
        "evidence": {
            "client_kind": _client_kind(client) if client is not None else "",
            "client_injected": client is not None,
            "module_ships_no_client": True,
            "real_service_called": False,
            "counts_as_real_delivery": False,
            "delivery_claim": "not_measured",
        },
    }


def _validate_result(raw: Any) -> tuple[str | None, dict[str, Any]]:
    """核对回包；返回（原因码，关联信息）。原因码为 None 表示通过。"""
    if raw is None:
        return RESULT_MISSING, {}
    if not isinstance(raw, Mapping):
        return RESULT_INVALID, {}
    keys = {str(name) for name in raw}
    if keys - RESULT_KEYS:
        return RESULT_OUT_OF_SCOPE, {}
    accepted = raw.get("accepted")
    if not isinstance(accepted, bool):
        return RESULT_INVALID, {}
    if not accepted:
        return EXTERNAL_REJECTED, {}
    external_ref = raw.get("external_ref")
    if not isinstance(external_ref, str) or not external_ref.strip():
        return RESULT_INVALID, {}
    reference = external_ref.strip()
    if len(reference) > MAX_REF_LENGTH:
        return RESULT_OUT_OF_SCOPE, {}
    if INTERNAL_IDENTIFIER_PATTERN.search(reference) or forbidden_category_of_value(reference):
        return RESULT_OUT_OF_SCOPE, {}
    receipt = raw.get("receipt_version")
    if receipt is not None and not isinstance(receipt, str):
        return RESULT_INVALID, {}
    return None, {
        "external_ref": reference,
        "receipt_version": _opt_clean(receipt, MAX_NAME_LENGTH),
    }


def _eligible(span: Any) -> bool:
    if not isinstance(span, Mapping):
        return False
    return all(_clean(span.get(name), MAX_ID_LENGTH) for name in ("scope_id", "trace_id", "span_id"))


def _publish(
    span: Any,
    *,
    client: Any | None,
    outbound_allowed_scopes: Any,
    timeout_seconds: Any,
) -> dict[str, Any]:
    active = _resolve_client(client)
    if not service_enabled():
        return _result(dispatched=False, reason=SERVICE_DISABLED, client=active)
    if not outbound_authorized():
        reason = AUTHORIZATION_REVOKED if _REVOKED else OUTBOUND_NOT_AUTHORIZED
        return _result(dispatched=False, reason=reason, client=active)
    if not credential_configured():
        return _result(dispatched=False, reason=CREDENTIAL_NOT_CONFIGURED, client=active)
    if active is None:
        return _result(dispatched=False, reason=CLIENT_UNAVAILABLE, client=active)
    if not _eligible(span):
        return _result(dispatched=False, reason=SPAN_NOT_ELIGIBLE, client=active)

    allowed = _scope_list(outbound_allowed_scopes)
    scope_id = _clean(span.get("scope_id"), MAX_ID_LENGTH)
    if (
        scope_id not in _env_allowed_scopes()
        or scope_id not in allowed
        or scope_id not in _GRANTED_SCOPES
    ):
        return _result(dispatched=False, reason=SCOPE_NOT_ALLOWLISTED, client=active)

    try:
        request, dropped, redaction = build_outbound_request(
            span, timeout_seconds=timeout_seconds
        )
    except PayloadRejected as error:
        detail = str(error.args[0]) if error.args else ""
        reason = detail if detail in DEGRADATION_MESSAGES else PAYLOAD_REJECTED
        return _result(dispatched=False, reason=reason, client=active)
    except ValueError:
        return _result(dispatched=False, reason=REQUEST_INVALID, client=active)

    correlation = {
        "scope_ref": request.scope_ref,
        "trace_ref": request.trace_ref,
        "span_ref": request.span_ref,
        "product_ref": request.product_ref,
    }
    started = time.monotonic()
    try:
        raw = active.publish(request)
    except (PublishTimeout, TimeoutError):
        reason = PUBLISH_TIMEOUT
    except ConnectionError:
        reason = PUBLISH_DISCONNECTED
    except Exception as exc:  # noqa: BLE001 - 外部故障只降级，不改业务
        LOGGER.warning("外部追踪客户端故障：%s", type(exc).__name__)
        reason = PUBLISH_UNAVAILABLE
    else:
        reason, accepted = _validate_result(raw)
        correlation.update(accepted)
    return _result(
        dispatched=True,
        reason=reason,
        client=active,
        correlation=correlation,
        redaction=redaction,
        dropped=dropped,
        latency_ms=int((time.monotonic() - started) * 1000),
    )


def publish_span(
    span: Any,
    *,
    client: Any | None = None,
    outbound_allowed_scopes: Any = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """把一条本地跨度关联到外部追踪。

    **任何普通故障都不抛异常。** 未启用、未授权、已撤销、无凭据、无客户端、范围不在白名单内、
    载荷越界、超时、断连、回包非法都只让返回值里的 ``degraded`` 变成 ``True`` 并写明原因码；
    业务记录、重试预算与工作流决定一律不变，本地追踪照旧完整。进程级中断（``BaseException``）
    不吞。
    """
    try:
        return _publish(
            span,
            client=client,
            outbound_allowed_scopes=outbound_allowed_scopes,
            timeout_seconds=timeout_seconds,
        )
    except Exception as exc:  # noqa: BLE001 - 外部追踪故障不改变任何业务决定
        LOGGER.warning("外部追踪关联失败：%s", type(exc).__name__)
        return _result(dispatched=False, reason=REQUEST_INVALID, client=_resolve_client(client))


def guarantees() -> dict[str, Any]:
    """结构性保证：默认关闭、撤销即停、零外发实现、出站前脱敏、失败不改业务。"""
    return {
        "disabled_by_default": True,
        "outbound_not_authorized_by_default": True,
        "scope_allowlists_empty_by_default": True,
        "authorization_is_revocable_at_runtime": True,
        "revocation_stops_every_send": True,
        "revocation_clears_granted_scopes": True,
        "revocation_overrides_environment_and_caller": True,
        "ships_no_client_implementation": True,
        "module_performs_no_external_call": True,
        "no_business_module_imported": True,
        "no_database_engine": True,
        "no_business_store_writes": True,
        "no_file_writes": True,
        "ark_credentials_not_reused": True,
        "credential_value_never_read": True,
        "only_allowlisted_scopes_may_leave": True,
        "forbidden_categories_are_structurally_excluded": True,
        "redaction_happens_before_dispatch": True,
        "outbound_payload_is_verified_before_dispatch": True,
        "identifiers_are_digested": True,
        "no_raw_text_in_outbound_payload": True,
        "no_images_in_outbound_payload": True,
        "no_purchase_materials_in_outbound_payload": True,
        "no_secrets_in_outbound_payload": True,
        "no_sessions_in_outbound_payload": True,
        "no_hidden_reasoning_in_outbound_payload": True,
        "no_internal_identifiers_in_outbound_payload": True,
        "annotations_never_enter_outbound_payload": True,
        "degradation_never_raises": True,
        "degradation_reason_is_always_reported": True,
        "failure_never_changes_business_records": True,
        "failure_never_changes_retry_budget": True,
        "failure_never_changes_workflow_decisions": True,
        "local_tracing_is_never_affected": True,
        "local_tracing_is_read_only_here": True,
        "stand_in_result_is_never_reported_as_real_delivery": True,
        "upstream_tracing_module_unmodified": True,
        "real_service_called": False,
        "external_trace_link_measured": False,
        "may_change_price": False,
        "may_confirm_facts": False,
        "may_approve": False,
        "may_export": False,
        "may_download": False,
        "may_publish": False,
    }


def untested_items() -> list[dict[str, str]]:
    """本轮没有覆盖、也无法由本模块自行核实的项目。"""
    return [
        {
            "item": "真实外部追踪服务",
            "reason": "本轮零真实外发；接收替身只在契约测试文件里，不构成真实交付证据。",
        },
        {
            "item": "授权与凭据在服务端的保管",
            "reason": "本模块只判断专用凭据是否存在，从不读取或回显取值。",
        },
        {
            "item": "真实延迟分布",
            "reason": "本模块记录的耗时是注入客户端的墙钟时间，不代表真实服务延迟。",
        },
        {
            "item": "真实数据库与迁移",
            "reason": "本模块不建引擎、不落库、不写文件、不迁移任何数据。",
        },
        {
            "item": "并发与背压",
            "reason": "本轮只验证单条跨度的串行关联，没有并发与背压测试。",
        },
        {
            "item": "真实回包形状",
            "reason": "回包契约只用构造回包验证，未与真实服务联调。",
        },
    ]
