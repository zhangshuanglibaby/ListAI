"""通过本地只读协议面查询商品与问题（任务 50）。

本模块是一个**本地、只读、默认停用**的协议服务面，只通过标准输入输出与本机客户端
对话：不监听任何端口，不建立任何网络连接，也不向任何外部服务发送资料。

- **只暴露三个工具。** ``search_products``、``get_product_detail`` 与
  ``get_product_issues``；最后一项在内部映射到诊断面的问题列表工具。工具注册表是本
  模块唯一的分派入口，**没有通用查询入口**：没有语句入口、没有文件入口、没有网络
  入口，也没有任何写工具。
- **零写入。** 本模块只调用上游模块的只读读取函数；不改价、不确认事实、不批准、
  不导出、不下载、不发布、不删除、不重置，也不置真任何业务标志。
- **身份与范围由后端复查。** 握手时校验会话与范围，每一次工具调用都重新校验；
  会话失效、身份不明与范围不存在一律明确拒绝，**不降级成空结果**。
- **响应受控。** 只回显白名单字段，并再过一道脱敏闸门：凭据键整键剔除，磁盘路径
  样式的值一律剔除。响应里没有本地路径、没有凭据、没有无关资料。
- **可完全停用。** 未显式启用时每个请求都回 ``SERVICE_DISABLED``；核心应用不导入本
  模块的任何运行路径，停用与否都不影响主应用。

默认回放：不联网、不调用付费模型。
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from . import assistant, assistant_diagnosis, sessions, settings, skus, workspace
from .security import digest_token

LOGGER = logging.getLogger("listai.readonly_mcp")

CAPABILITY = "readonly_mcp"
SERVER_NAME = "listai-readonly-mcp"
SERVER_VERSION = "readonly-mcp-v1"
PROTOCOL_VERSION = "2025-06-18"
TRANSPORT = "stdio"
MODE = "replay"
READ_ONLY = True
HUMAN_ONLY = True

# --- 启用与注入 -------------------------------------------------------

ENABLED_ENV = "LISTAI_READONLY_MCP_ENABLED"
SESSION_TOKEN_ENV = "LISTAI_READONLY_MCP_SESSION_TOKEN"
SCOPE_ENV = "LISTAI_READONLY_MCP_SCOPE_ID"
ENABLED_VALUES: tuple[str, ...] = ("1", "true", "yes", "on")

# --- 工具白名单 ---------------------------------------------------------

TOOL_SEARCH_PRODUCTS = "search_products"
TOOL_GET_PRODUCT_DETAIL = "get_product_detail"
TOOL_GET_PRODUCT_ISSUES = "get_product_issues"
INTERNAL_TOOL_LIST_ISSUES = "list_product_issues"

EXPOSED_TOOLS: tuple[str, ...] = (
    TOOL_SEARCH_PRODUCTS,
    TOOL_GET_PRODUCT_DETAIL,
    TOOL_GET_PRODUCT_ISSUES,
)
# 外部工具名到内部工具名的映射；只有这一项需要映射，其余两项与内部同名。
EXTERNAL_TO_INTERNAL_TOOL: dict[str, str] = {
    TOOL_SEARCH_PRODUCTS: TOOL_SEARCH_PRODUCTS,
    TOOL_GET_PRODUCT_DETAIL: TOOL_GET_PRODUCT_DETAIL,
    TOOL_GET_PRODUCT_ISSUES: INTERNAL_TOOL_LIST_ISSUES,
}

METHOD_INITIALIZE = "initialize"
METHOD_INITIALIZED = "notifications/initialized"
METHOD_TOOLS_LIST = "tools/list"
METHOD_TOOLS_CALL = "tools/call"
SUPPORTED_METHODS: tuple[str, ...] = (
    METHOD_INITIALIZE,
    METHOD_INITIALIZED,
    METHOD_TOOLS_LIST,
    METHOD_TOOLS_CALL,
)

# --- 参数与条数上限 -----------------------------------------------------

DEFAULT_LIMIT = 20
MAX_LIMIT = 50
MAX_SKUS = 100
MAX_ISSUES = 50
MAX_ID_LENGTH = 100
MAX_QUERY_LENGTH = 200
MAX_CURSOR_LENGTH = 400
MAX_ENUM_LENGTH = 40
MAX_MESSAGE_BYTES = 65536

# 商品标识沿用上游查询工具的形状：比通用标识更窄，边界上直接拒绝。
PRODUCT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
SCOPE_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{1,100}$")

SEARCH_PARAM_KEYS: frozenset[str] = frozenset(
    {"query", "internal_code", "archive_status", "cursor", "limit"}
)
DETAIL_PARAM_KEYS: frozenset[str] = frozenset({"product_id"})
ISSUES_PARAM_KEYS: frozenset[str] = frozenset({"product_id", "level", "status"})
PARAM_KEYS_BY_TOOL: dict[str, frozenset[str]] = {
    TOOL_SEARCH_PRODUCTS: SEARCH_PARAM_KEYS,
    TOOL_GET_PRODUCT_DETAIL: DETAIL_PARAM_KEYS,
    TOOL_GET_PRODUCT_ISSUES: ISSUES_PARAM_KEYS,
}

VALID_ARCHIVE_STATUSES: tuple[str, ...] = (
    "DRAFT",
    "INCOMPLETE",
    "NEEDS_REVIEW",
    "READY",
    "ARCHIVED",
    "ALL",
)
VALID_ISSUE_LEVELS: tuple[str, ...] = ("blocking", "warning", "advisory")
VALID_ISSUE_STATUSES: tuple[str, ...] = (
    "OPEN",
    "WAITING",
    "RECHECK_REQUIRED",
    "RESOLVED",
    "DISMISSED",
)

INITIALIZE_PARAM_KEYS: frozenset[str] = frozenset(
    {"protocolVersion", "capabilities", "clientInfo", "session_token", "scope_id"}
)
CALL_PARAM_KEYS: frozenset[str] = frozenset({"name", "arguments"})

# --- 脱敏 ---------------------------------------------------------------

# 响应里永不出现这些键；凭据与磁盘定位一律整键剔除。
FORBIDDEN_PAYLOAD_KEYS: frozenset[str] = frozenset(
    {
        "password",
        "secret",
        "token",
        "cookie",
        "api_key",
        "access_key",
        "credential",
        "credentials",
        "authorization",
        "session_token",
        "token_digest",
        "raw_file",
        "file_bytes",
        "file_path",
        "disk_path",
        "storage_key",
        "absolute_path",
        "local_path",
        "private_path",
        "source_path",
    }
)

# 不透明的受控令牌：游标与追踪标识由后端生成并校验，不承载磁盘定位。
OPAQUE_KEYS: frozenset[str] = frozenset({"next_cursor", "cursor", "trace_id"})

_PATH_LIKE = re.compile(
    r"(?:[A-Za-z]:[\\/])"
    r"|(?:^|[\s\"'=])/(?:[\w.\-]+/)+"
    r"|(?:^|[\s\"'=])[\w.\-]+\.(?:png|jpe?g|gif|webp|xlsx|xls|csv|pdf|txt|json|zip)$",
    re.IGNORECASE,
)

# --- 错误码 -------------------------------------------------------------

# JSON-RPC 保留段之外的自定义段；每个名字对应一个固定数值，测试逐条钉住。
ERROR_CODES: dict[str, int] = {
    "PARSE_ERROR": -32700,
    "INVALID_REQUEST": -32600,
    "METHOD_NOT_FOUND": -32601,
    "INVALID_PARAMS": -32602,
    "INTERNAL_ERROR": -32603,
    "UNAUTHENTICATED": -32001,
    "SESSION_STORE_UNAVAILABLE": -32002,
    "SCOPE_NOT_FOUND": -32003,
    "SERVICE_DISABLED": -32004,
    "NOT_INITIALIZED": -32005,
    "TOOL_FORBIDDEN": -32006,
    "RESOURCE_NOT_FOUND": -32007,
    "READER_UNAVAILABLE": -32008,
    "RESULT_INVALID": -32009,
    "IDENTITY_AMBIGUOUS": -32010,
}

# 上游只读工具的错误码到本面错误码的映射；未列出的上游错误一律按读取不可用处理，
# 不把上游细节透给客户端。
UPSTREAM_ERROR_MAP: dict[str, str] = {
    "TOOL_FORBIDDEN": "TOOL_FORBIDDEN",
    "MANUAL_ENTRY_REQUIRED": "TOOL_FORBIDDEN",
    "INVALID_TOOL_PARAMS": "INVALID_PARAMS",
    "INVALID_CURSOR": "INVALID_PARAMS",
    "RESOURCE_NOT_FOUND": "RESOURCE_NOT_FOUND",
    "IDENTITY_REQUIRED": "INVALID_PARAMS",
    "IDENTITY_NOT_FOUND": "RESOURCE_NOT_FOUND",
    "IDENTITY_AMBIGUOUS": "IDENTITY_AMBIGUOUS",
    "EVIDENCE_OUT_OF_SCOPE": "RESOURCE_NOT_FOUND",
    "TASK_OUT_OF_SCOPE": "RESOURCE_NOT_FOUND",
    "EVIDENCE_NOT_FOUND": "RESOURCE_NOT_FOUND",
    "TOOL_RESULT_INVALID": "RESULT_INVALID",
    "TOOL_FAILED": "READER_UNAVAILABLE",
}

INSTRUCTIONS = (
    "本服务面只提供三个只读查询工具：search_products、get_product_detail 与 "
    "get_product_issues。没有任何写工具，也没有通用查询入口；会话失效、身份不明或"
    "范围不存在时一律明确拒绝，不会返回空结果冒充成功。"
)


class ProtocolError(Exception):
    """一次协议层拒绝；只带错误名、通用说明与受控附加字段。"""

    def __init__(self, name: str, message: str, data: dict[str, Any] | None = None):
        super().__init__(message)
        self.name = name
        self.message = message
        self.data = dict(data or {})


# --- 读取来源 -----------------------------------------------------------


@dataclass
class Readers:
    """全部只读来源；每一项都只调用上游模块的读取函数，没有任何写入回调。"""

    load_session: Callable[[str], Any] | None = None
    resolve_scope: Callable[[Any], Any] | None = None
    call_read_tool: Callable[..., Any] | None = None
    call_diagnosis_tool: Callable[..., Any] | None = None
    read_skus: Callable[..., Any] | None = None


_BOUND_READERS: Readers = Readers()


def bind_readers(readers: Readers | None) -> None:
    """绑定模块级默认来源；传 None 恢复为各模块的公开只读入口。"""
    global _BOUND_READERS
    _BOUND_READERS = readers if readers is not None else Readers()


def _default_load_session(token_digest: str) -> Any:
    return sessions.load_session(token_digest)


def _default_resolve_scope(scope_id: Any) -> Any:
    return workspace.resolve_scope(scope_id)


def _default_call_read_tool(
    tool_name: str, params: dict[str, Any], *, scope_id: str, trace_id: str, revision: int
) -> Any:
    return assistant.call_tool(
        tool_name, params, scope_id=scope_id, trace_id=trace_id, revision=revision
    )


def _default_call_diagnosis_tool(
    tool_name: str, params: dict[str, Any], *, scope_id: str, trace_id: str, revision: int
) -> Any:
    return assistant_diagnosis.call_tool(
        tool_name, params, scope_id=scope_id, trace_id=trace_id, revision=revision
    )


def _default_read_skus(scope_id: str, product_id: str, limit: int) -> list[Any]:
    rows, _cursor = skus.list_skus(scope_id, product_id, limit=limit)
    return list(rows)


def _resolve_readers(readers: Readers | None) -> Readers:
    active = readers if readers is not None else _BOUND_READERS
    return Readers(
        load_session=active.load_session or _default_load_session,
        resolve_scope=active.resolve_scope or _default_resolve_scope,
        call_read_tool=active.call_read_tool or _default_call_read_tool,
        call_diagnosis_tool=active.call_diagnosis_tool or _default_call_diagnosis_tool,
        read_skus=active.read_skus or _default_read_skus,
    )


# --- 会话状态 -----------------------------------------------------------


@dataclass
class ServerState:
    """一次本机协议会话的握手结果；范围在握手时绑定，调用时重新校验。"""

    token: str = ""
    scope_id: str = ""
    initialized: bool = False
    trace_seq: int = 0

    def next_trace_id(self) -> str:
        self.trace_seq += 1
        return f"mcp-{self.trace_seq:04d}"


# --- 小工具 -------------------------------------------------------------


def service_enabled(enabled: bool | None = None) -> bool:
    """服务面是否启用；默认停用，必须显式打开。"""
    if enabled is not None:
        return bool(enabled)
    return os.environ.get(ENABLED_ENV, "").strip().lower() in ENABLED_VALUES


def _clean(value: Any, limit: int = MAX_ID_LENGTH) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:limit]


def _opt_str(value: Any, limit: int, field_name: str) -> str | None:
    """可选文本：缺失或空白保持 None，超长或类型不对明确拒绝。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ProtocolError("INVALID_PARAMS", f"{field_name} 必须是字符串。")
    candidate = value.strip()
    if not candidate:
        return None
    if len(candidate) > limit:
        raise ProtocolError("INVALID_PARAMS", f"{field_name} 超过长度上限。")
    return candidate


def _require_product_id(value: Any) -> str:
    candidate = _opt_str(value, MAX_ID_LENGTH, "product_id")
    if candidate is None or not PRODUCT_ID_PATTERN.fullmatch(candidate):
        raise ProtocolError("INVALID_PARAMS", "product_id 不是合法的商品标识。")
    return candidate


def _opt_enum(
    value: Any,
    allowed: tuple[str, ...],
    field_name: str,
    *,
    case: str = "exact",
) -> str | None:
    candidate = _opt_str(value, MAX_ENUM_LENGTH, field_name)
    if candidate is None:
        return None
    if case == "upper":
        candidate = candidate.upper()
    elif case == "lower":
        candidate = candidate.lower()
    if candidate not in allowed:
        raise ProtocolError("INVALID_PARAMS", f"{field_name} 不在允许取值内。")
    return candidate


def _opt_limit(value: Any) -> int:
    if value is None:
        return DEFAULT_LIMIT
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProtocolError("INVALID_PARAMS", "limit 必须是整数。")
    if not (1 <= value <= MAX_LIMIT):
        raise ProtocolError("INVALID_PARAMS", "limit 超出允许范围。")
    return value


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _looks_like_path(value: str) -> bool:
    return bool(_PATH_LIKE.search(value))


def _scrub(value: Any, key: str = "") -> Any:
    """脱敏闸门：凭据键整键剔除，磁盘路径样式的值剔除，受控令牌原样保留。"""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for raw_key, item in value.items():
            name = str(raw_key)
            if name.lower() in FORBIDDEN_PAYLOAD_KEYS:
                continue
            cleaned[name] = _scrub(item, name)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_scrub(item, key) for item in value]
    if isinstance(value, str) and key not in OPAQUE_KEYS and _looks_like_path(value):
        return None
    return value


def _error_response(
    message_id: Any, name: str, message: str, data: dict[str, Any] | None = None
) -> dict[str, Any]:
    merged: dict[str, Any] = {"code": name}
    merged.update(data or {})
    return {
        "jsonrpc": "2.0",
        "id": message_id,
        "error": {
            "code": ERROR_CODES[name],
            "message": message,
            "data": merged,
        },
    }


def _upstream_error(error_code: str, tool_name: str) -> ProtocolError:
    name = UPSTREAM_ERROR_MAP.get(error_code, "READER_UNAVAILABLE")
    messages = {
        "TOOL_FORBIDDEN": "该工具不在只读白名单内。",
        "INVALID_PARAMS": "工具参数不合法。",
        "RESOURCE_NOT_FOUND": "当前授权范围内未找到该资源。",
        "IDENTITY_AMBIGUOUS": "商品身份需要先澄清。",
        "RESULT_INVALID": "读取结果超出本次允许的条数。",
        "READER_UNAVAILABLE": "读取来源暂不可用。",
    }
    return ProtocolError(
        name,
        messages.get(name, "读取来源暂不可用。"),
        {"tool": tool_name, "upstream_code": error_code},
    )


def _error_code_of(result: Any) -> str | None:
    """把上游工具结果归一成错误码；无错误返回 None。

    读取来源必须返回带权限结论的结果对象；形状不对一律按读取不可用处理，
    绝不把「读不到」当成「没有匹配」。
    """
    if not hasattr(result, "permission_verdict"):
        return "TOOL_FAILED"
    code = getattr(result, "error_code", None)
    if isinstance(code, str) and code:
        return code
    if getattr(result, "ok", False):
        return None
    if str(getattr(result, "permission_verdict", "") or "") == "denied":
        return "TOOL_FAILED"
    return None


def _invoke(
    reader: Callable[..., Any],
    tool_name: str,
    params: dict[str, Any],
    *,
    scope_id: str,
    trace_id: str,
) -> Any:
    try:
        return reader(
            tool_name, params, scope_id=scope_id, trace_id=trace_id, revision=1
        )
    except ProtocolError:
        raise
    except Exception:  # noqa: BLE001 - 读取异常不得泄漏任何商品事实
        LOGGER.warning("readonly protocol reader failed: %s", tool_name)
        raise ProtocolError("READER_UNAVAILABLE", "读取来源暂不可用。") from None


# --- 身份与范围 ---------------------------------------------------------


def _require_session(token: Any, readers: Readers) -> None:
    """复用 admin 会话校验；会话失效或身份不明一律明确拒绝。"""
    if not isinstance(token, str) or not token.strip():
        raise ProtocolError("UNAUTHENTICATED", "缺少会话令牌，无法核实身份。")
    try:
        digest = digest_token(token.strip())
    except Exception:  # noqa: BLE001 - 令牌形状异常按未认证处理
        raise ProtocolError("UNAUTHENTICATED", "会话令牌无效。") from None
    try:
        record = readers.load_session(digest)
    except Exception:  # noqa: BLE001 - 存储异常不泄漏细节
        LOGGER.warning("readonly protocol session lookup failed")
        raise ProtocolError("SESSION_STORE_UNAVAILABLE", "会话存储暂不可用。") from None
    if record is None:
        raise ProtocolError("UNAUTHENTICATED", "会话无效或已过期。")
    username = _clean(getattr(record, "username", ""))
    if not username:
        raise ProtocolError("UNAUTHENTICATED", "会话身份不明。")
    credentials = settings.load_admin_credentials()
    if credentials is not None and username != credentials.username:
        raise ProtocolError("UNAUTHENTICATED", "会话身份不是当前唯一管理员。")


def _require_scope(scope_id: Any, readers: Readers) -> str:
    """复用资源范围校验；范围不存在一律明确拒绝，不降级成空结果。"""
    candidate = scope_id.strip() if isinstance(scope_id, str) else ""
    if not candidate:
        candidate = workspace.NORMAL_SCOPE_ID
    if not SCOPE_PATTERN.fullmatch(candidate):
        raise ProtocolError("SCOPE_NOT_FOUND", "指定的范围不存在或不在授权范围内。")
    try:
        record = readers.resolve_scope(candidate)
    except Exception:  # noqa: BLE001 - 存储异常不泄漏细节
        LOGGER.warning("readonly protocol scope lookup failed")
        raise ProtocolError("READER_UNAVAILABLE", "范围存储暂不可用。") from None
    if record is None:
        raise ProtocolError("SCOPE_NOT_FOUND", "指定的范围不存在或不在授权范围内。")
    resolved = _clean(getattr(record, "scope_id", ""))
    if not resolved:
        raise ProtocolError("SCOPE_NOT_FOUND", "指定的范围不存在或不在授权范围内。")
    return resolved


def _require_ready(state: ServerState, readers: Readers) -> str:
    if not state.initialized or not state.token:
        raise ProtocolError("NOT_INITIALIZED", "必须先完成初始化握手。")
    _require_session(state.token, readers)
    return _require_scope(state.scope_id, readers)


# --- 三个只读工具 -------------------------------------------------------


def _tool_search_products(
    arguments: dict[str, Any], *, scope_id: str, trace_id: str, readers: Readers
) -> dict[str, Any]:
    limit = _opt_limit(arguments.get("limit"))
    params: dict[str, Any] = {"limit": limit}
    query = _opt_str(arguments.get("query"), MAX_QUERY_LENGTH, "query")
    if query is not None:
        params["query"] = query
    internal_code = _opt_str(
        arguments.get("internal_code"), MAX_ID_LENGTH, "internal_code"
    )
    if internal_code is not None:
        params["internal_code"] = internal_code
    archive_status = _opt_enum(
        arguments.get("archive_status"),
        VALID_ARCHIVE_STATUSES,
        "archive_status",
        case="upper",
    )
    if archive_status is not None:
        params["archive_status"] = archive_status
    cursor = _opt_str(arguments.get("cursor"), MAX_CURSOR_LENGTH, "cursor")
    if cursor is not None:
        params["cursor"] = cursor

    result = _invoke(
        readers.call_read_tool,
        TOOL_SEARCH_PRODUCTS,
        params,
        scope_id=scope_id,
        trace_id=trace_id,
    )
    code = _error_code_of(result)
    if code is not None:
        raise _upstream_error(code, TOOL_SEARCH_PRODUCTS)
    payload = getattr(result, "payload", None) or {}
    raw_items = payload.get("items") or []
    if len(raw_items) > limit:
        raise ProtocolError("RESULT_INVALID", "读取结果超出本次允许的条数。")
    items = [
        {
            "product_id": _clean(row.get("product_id")),
            "name": _clean(row.get("name"), MAX_QUERY_LENGTH),
            "internal_code": _clean(row.get("internal_code")),
            "archive_status": _clean(row.get("archive_status"), MAX_ENUM_LENGTH),
        }
        for row in raw_items
        if isinstance(row, dict)
    ]
    if len(items) > limit:
        raise ProtocolError("RESULT_INVALID", "读取结果超出本次允许的条数。")
    view = {
        "scope_id": scope_id,
        "items": items,
        "total": len(items),
        "limit": limit,
        "next_cursor": _clean(payload.get("next_cursor"), MAX_CURSOR_LENGTH) or None,
    }
    return _scrub(view)


def _sku_views(readers: Readers, scope_id: str, product_id: str) -> list[dict[str, Any]]:
    try:
        rows = readers.read_skus(scope_id, product_id, MAX_SKUS)
    except Exception:  # noqa: BLE001 - 读取异常不得泄漏任何商品事实
        LOGGER.warning("readonly protocol sku reader failed")
        raise ProtocolError("READER_UNAVAILABLE", "读取来源暂不可用。") from None
    rows = list(rows or [])
    if len(rows) > MAX_SKUS:
        raise ProtocolError("RESULT_INVALID", "读取结果超出本次允许的条数。")
    views: list[dict[str, Any]] = []
    for row in rows:
        if isinstance(row, dict):
            record = row
        else:
            payload = getattr(row, "to_payload", None)
            record = payload() if callable(payload) else {}
        if not isinstance(record, dict):
            continue
        options = record.get("options") or []
        views.append(
            {
                "sku_id": _clean(record.get("sku_id")),
                "internal_code": _clean(record.get("internal_code")),
                "external_code": _clean(record.get("external_code")) or None,
                "status": _clean(record.get("status"), MAX_ENUM_LENGTH),
                "revision": _int(record.get("revision")),
                "options": [
                    {
                        "name": _clean(item.get("name"), MAX_ENUM_LENGTH),
                        "value": _clean(item.get("value"), MAX_QUERY_LENGTH),
                    }
                    for item in options
                    if isinstance(item, dict)
                ],
            }
        )
    return views


def _tool_get_product_detail(
    arguments: dict[str, Any], *, scope_id: str, trace_id: str, readers: Readers
) -> dict[str, Any]:
    product_id = _require_product_id(arguments.get("product_id"))
    result = _invoke(
        readers.call_read_tool,
        TOOL_GET_PRODUCT_DETAIL,
        {"product_id": product_id},
        scope_id=scope_id,
        trace_id=trace_id,
    )
    code = _error_code_of(result)
    if code is not None:
        raise _upstream_error(code, TOOL_GET_PRODUCT_DETAIL)
    card = getattr(result, "card", None) or {}
    raw = card.get("payload") if isinstance(card, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    if not _clean(raw.get("product_id")):
        raise ProtocolError("RESOURCE_NOT_FOUND", "当前授权范围内未找到该商品。")
    view = {
        "scope_id": scope_id,
        "product_id": _clean(raw.get("product_id")),
        "name": _clean(raw.get("name"), MAX_QUERY_LENGTH),
        "internal_code": _clean(raw.get("internal_code")),
        "archive_status": _clean(raw.get("archive_status"), MAX_ENUM_LENGTH),
        "revision": _int(raw.get("revision")),
        "skus": _sku_views(readers, scope_id, product_id),
    }
    view["sku_total"] = len(view["skus"])
    return _scrub(view)


def _tool_get_product_issues(
    arguments: dict[str, Any], *, scope_id: str, trace_id: str, readers: Readers
) -> dict[str, Any]:
    product_id = _require_product_id(arguments.get("product_id"))
    level = _opt_enum(arguments.get("level"), VALID_ISSUE_LEVELS, "level", case="lower")
    status = _opt_enum(
        arguments.get("status"), VALID_ISSUE_STATUSES, "status", case="upper"
    )

    # 先确认商品确实在当前范围内；否则宁可拒绝，也不返回空问题列表冒充成功。
    guard = _invoke(
        readers.call_read_tool,
        TOOL_GET_PRODUCT_DETAIL,
        {"product_id": product_id},
        scope_id=scope_id,
        trace_id=trace_id,
    )
    guard_code = _error_code_of(guard)
    if guard_code is not None:
        raise _upstream_error(guard_code, TOOL_GET_PRODUCT_ISSUES)

    params: dict[str, Any] = {"product_id": product_id}
    if level is not None:
        params["level"] = level
    if status is not None:
        params["status"] = status
    result = _invoke(
        readers.call_diagnosis_tool,
        INTERNAL_TOOL_LIST_ISSUES,
        params,
        scope_id=scope_id,
        trace_id=trace_id,
    )
    code = _error_code_of(result)
    if code is not None:
        raise _upstream_error(code, TOOL_GET_PRODUCT_ISSUES)
    payload = getattr(result, "payload", None) or {}
    raw_items = list(payload.get("items") or [])
    if len(raw_items) > MAX_ISSUES:
        raise ProtocolError("RESULT_INVALID", "读取结果超出本次允许的条数。")
    items: list[dict[str, Any]] = []
    for row in raw_items:
        if not isinstance(row, dict):
            continue
        items.append(
            {
                "issue_key": _clean(row.get("issue_key"), MAX_QUERY_LENGTH),
                "rule": _clean(row.get("rule")),
                "category": _clean(row.get("category"), MAX_ENUM_LENGTH),
                "category_label": _clean(row.get("category_label"), MAX_QUERY_LENGTH),
                "level": _clean(row.get("level"), MAX_ENUM_LENGTH),
                "level_label": _clean(row.get("level_label"), MAX_QUERY_LENGTH),
                "blocking": bool(row.get("blocking")),
                "code": _clean(row.get("code")),
                "status": _clean(row.get("status"), MAX_ENUM_LENGTH),
                "status_label": _clean(row.get("status_label"), MAX_QUERY_LENGTH),
                "resolved": bool(row.get("resolved")),
                "reason": _clean(row.get("reason"), MAX_QUERY_LENGTH),
                "issue_reason": _clean(row.get("issue_reason"), MAX_QUERY_LENGTH),
                "remediation": _clean(row.get("remediation"), MAX_QUERY_LENGTH),
                "candidate_ids": [
                    _clean(item) for item in (row.get("candidate_ids") or []) if _clean(item)
                ],
                "related_sku_ids": [
                    _clean(item)
                    for item in (row.get("related_sku_ids") or [])
                    if _clean(item)
                ],
                "related_sku_labels": [
                    _clean(item, MAX_QUERY_LENGTH)
                    for item in (row.get("related_sku_labels") or [])
                    if _clean(item)
                ],
                "thread_id": _clean(row.get("thread_id")),
                "occurrence": _int(row.get("occurrence")),
                "locate": row.get("locate") or {},
            }
        )
    if len(items) > MAX_ISSUES:
        raise ProtocolError("RESULT_INVALID", "读取结果超出本次允许的条数。")
    blocking_open = [item for item in items if item["blocking"] and not item["resolved"]]
    view = {
        "scope_id": scope_id,
        "product_id": product_id,
        "items": items,
        "total": len(items),
        "blocking_open_count": len(blocking_open),
    }
    return _scrub(view)


# 唯一的分派入口：只有这三项，字典之外的名字一律拒绝。
TOOL_HANDLERS: dict[str, Callable[..., dict[str, Any]]] = {
    TOOL_SEARCH_PRODUCTS: _tool_search_products,
    TOOL_GET_PRODUCT_DETAIL: _tool_get_product_detail,
    TOOL_GET_PRODUCT_ISSUES: _tool_get_product_issues,
}


def tool_catalogue() -> list[dict[str, Any]]:
    """工具清单：只读、只有三项、参数一律不接受额外字段。"""
    return [
        {
            "name": TOOL_SEARCH_PRODUCTS,
            "description": "在当前授权范围内按名称或内部编码只读检索商品",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "maxLength": MAX_QUERY_LENGTH},
                    "internal_code": {"type": "string", "maxLength": MAX_ID_LENGTH},
                    "archive_status": {
                        "type": "string",
                        "enum": list(VALID_ARCHIVE_STATUSES),
                    },
                    "cursor": {"type": "string", "maxLength": MAX_CURSOR_LENGTH},
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": MAX_LIMIT,
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": TOOL_GET_PRODUCT_DETAIL,
            "description": "在当前授权范围内按商品标识只读读取商品详情与规格",
            "inputSchema": {
                "type": "object",
                "properties": {"product_id": {"type": "string", "maxLength": MAX_ID_LENGTH}},
                "required": ["product_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": TOOL_GET_PRODUCT_ISSUES,
            "description": "在当前授权范围内按商品标识只读读取商品问题与阻断项",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "product_id": {"type": "string", "maxLength": MAX_ID_LENGTH},
                    "level": {"type": "string", "enum": list(VALID_ISSUE_LEVELS)},
                    "status": {"type": "string", "enum": list(VALID_ISSUE_STATUSES)},
                },
                "required": ["product_id"],
                "additionalProperties": False,
            },
        },
    ]


def guarantees() -> dict[str, Any]:
    """结构性保证：只读、零写入、只暴露三个工具、身份与范围由后端复查。"""
    return {
        "read_only": READ_ONLY,
        "human_only": HUMAN_ONLY,
        "mode": MODE,
        "transport": TRANSPORT,
        "writes": 0,
        "exposed_tool_count": len(EXPOSED_TOOLS),
        "exposes_only_three_tools": len(EXPOSED_TOOLS) == 3,
        "no_write_tools": True,
        "no_generic_query_entry": True,
        "no_statement_entry": True,
        "no_file_entry": True,
        "no_network_entry": True,
        "no_external_calls": True,
        "binds_local_stdio_only": True,
        "identity_rechecked_per_call": True,
        "scope_rechecked_per_call": True,
        "scope_bound_at_handshake": True,
        "out_of_scope_is_refused_not_empty": True,
        "no_local_paths_in_payload": True,
        "no_credentials_in_payload": True,
        "no_unrelated_material_in_payload": True,
        "disabled_by_default": True,
        "core_application_unaffected_when_disabled": True,
        "may_change_price": False,
        "may_confirm_facts": False,
        "may_approve": False,
        "may_export": False,
        "may_download": False,
        "may_publish": False,
        "may_delete": False,
        "may_reset": False,
    }


# --- 协议处理 -----------------------------------------------------------


def _handle_initialize(
    params: dict[str, Any], state: ServerState, readers: Readers
) -> dict[str, Any]:
    if not set(params.keys()).issubset(INITIALIZE_PARAM_KEYS):
        raise ProtocolError("INVALID_PARAMS", "初始化参数包含未声明的字段。")
    token = params.get("session_token")
    if token is not None and not isinstance(token, str):
        raise ProtocolError("INVALID_PARAMS", "session_token 必须是字符串。")
    if not isinstance(token, str) or not token.strip():
        token = os.environ.get(SESSION_TOKEN_ENV, "")
    scope_id = params.get("scope_id")
    if scope_id is not None and not isinstance(scope_id, str):
        raise ProtocolError("INVALID_PARAMS", "scope_id 必须是字符串。")
    if not isinstance(scope_id, str) or not scope_id.strip():
        scope_id = os.environ.get(SCOPE_ENV, "")
    _require_session(token, readers)
    resolved_scope = _require_scope(scope_id, readers)
    state.token = token.strip()
    state.scope_id = resolved_scope
    state.initialized = True
    return {
        "protocolVersion": PROTOCOL_VERSION,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        "instructions": INSTRUCTIONS,
        "scope_id": resolved_scope,
    }


def _handle_tools_list(state: ServerState, readers: Readers) -> dict[str, Any]:
    _require_ready(state, readers)
    return {"tools": tool_catalogue()}


def _handle_tools_call(
    params: dict[str, Any], state: ServerState, readers: Readers
) -> dict[str, Any]:
    if not set(params.keys()).issubset(CALL_PARAM_KEYS):
        raise ProtocolError("INVALID_PARAMS", "调用参数包含未声明的字段。")
    name = params.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ProtocolError("INVALID_PARAMS", "缺少工具名。")
    # 身份与范围先于一切业务判断：失效即拒绝，不会走到任何读取。
    scope_id = _require_ready(state, readers)
    handler = TOOL_HANDLERS.get(name)
    if handler is None:
        raise ProtocolError(
            "TOOL_FORBIDDEN",
            "该工具不在只读白名单内。",
            {"tool": name},
        )
    arguments = params.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise ProtocolError("INVALID_PARAMS", "工具参数必须是对象。")
    if not set(arguments.keys()).issubset(PARAM_KEYS_BY_TOOL[name]):
        raise ProtocolError("INVALID_PARAMS", "工具参数包含未声明的字段。")
    payload = handler(
        arguments,
        scope_id=scope_id,
        trace_id=state.next_trace_id(),
        readers=readers,
    )
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False, sort_keys=True),
            }
        ],
        "structuredContent": payload,
        "isError": False,
    }


def handle_message(
    message: Any,
    state: ServerState,
    *,
    readers: Readers | None = None,
    enabled: bool | None = None,
) -> dict[str, Any] | None:
    """处理一条协议消息；通知类消息不产生响应。"""
    if not isinstance(message, dict):
        return _error_response(None, "INVALID_REQUEST", "请求必须是 JSON 对象。")
    message_id = message.get("id")
    is_notification = "id" not in message
    if message.get("jsonrpc") != "2.0":
        return _error_response(message_id, "INVALID_REQUEST", "只接受 JSON-RPC 2.0。")
    method = message.get("method")
    if not isinstance(method, str) or not method:
        return _error_response(message_id, "INVALID_REQUEST", "缺少方法名。")
    params = message.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return _error_response(message_id, "INVALID_PARAMS", "参数必须是对象。")

    active = _resolve_readers(readers)
    try:
        if not service_enabled(enabled):
            raise ProtocolError("SERVICE_DISABLED", "只读协议服务未启用。")
        if method not in SUPPORTED_METHODS:
            raise ProtocolError("METHOD_NOT_FOUND", "不支持的方法。")
        if method == METHOD_INITIALIZE:
            result = _handle_initialize(params, state, active)
        elif method == METHOD_INITIALIZED:
            result = {}
        elif method == METHOD_TOOLS_LIST:
            result = _handle_tools_list(state, active)
        else:
            result = _handle_tools_call(params, state, active)
    except ProtocolError as exc:
        if is_notification:
            return None
        return _error_response(message_id, exc.name, exc.message, exc.data)
    except Exception:  # noqa: BLE001 - 任何意外都不得泄漏内部细节
        LOGGER.warning("readonly protocol request failed")
        if is_notification:
            return None
        return _error_response(message_id, "INTERNAL_ERROR", "服务内部错误。")
    if is_notification:
        return None
    return {"jsonrpc": "2.0", "id": message_id, "result": result}


def serve(
    lines: Iterable[str],
    emit: Callable[[str], None],
    *,
    state: ServerState | None = None,
    readers: Readers | None = None,
    enabled: bool | None = None,
) -> int:
    """按行处理协议消息；返回处理过的消息条数。"""
    active_state = state if state is not None else ServerState()
    handled = 0
    for raw in lines:
        line = (raw or "").strip()
        if not line:
            continue
        handled += 1
        if len(line.encode("utf-8")) > MAX_MESSAGE_BYTES:
            emit(
                json.dumps(
                    _error_response(None, "INVALID_REQUEST", "单条消息超过长度上限。"),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )
            continue
        try:
            message = json.loads(line)
        except ValueError:
            emit(
                json.dumps(
                    _error_response(None, "PARSE_ERROR", "消息不是合法 JSON。"),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )
            continue
        response = handle_message(
            message, active_state, readers=readers, enabled=enabled
        )
        if response is not None:
            emit(
                json.dumps(
                    response,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )
    return handled


def serve_stdio(
    stdin: Any,
    stdout: Any,
    *,
    state: ServerState | None = None,
    readers: Readers | None = None,
    enabled: bool | None = None,
) -> int:
    """标准输入输出传输：逐行读入、逐条写出，不监听任何端口。"""

    def _emit(line: str) -> None:
        stdout.write(line + "\n")
        stdout.flush()

    return serve(
        iter(stdin.readline, ""),
        _emit,
        state=state,
        readers=readers,
        enabled=enabled,
    )


def main() -> int:
    """本机入口：只在标准输入输出上提供只读协议面。"""
    return serve_stdio(sys.stdin, sys.stdout)


if __name__ == "__main__":  # pragma: no cover - 本机手动启动入口
    raise SystemExit(main())
