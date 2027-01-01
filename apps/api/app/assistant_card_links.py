"""助手卡片的跨页联动：把卡片上的建议目标解析成受控业务页面。

三条硬边界：

1. 目标不是自由链接。目标类型只有四种枚举取值，标识必须先过结构闸门
   （字符白名单 + 协议前缀黑名单）。模块从不产出地址、路径或脚本，也从不
   执行调用方给定的任何内容；它只回显受控页面键与受控标识。
2. 只读。模块不含任何写库语句，也不调用任何写入、确认、批准、导出或入队入口；
   联动不会替用户确认任务，也不会创建任务。
3. 上下文逐字往返。调用方带来的原对话上下文与建议目标原样回显，解析过程
   绝不改写它们；前端据此在切换页面后回到原对话。

四种失效各自可判定：目标不存在、目标不属于当前范围、目标类型不匹配、
目标版本已过期。读取失败一律归为「不可访问」，不冒充成功。
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Callable

from . import products, skus, tasks, understanding_workflow

LOGGER = logging.getLogger("listai.assistant_card_links")

CAPABILITY = "assistant_card_links"
LINK_VERSION = "assistant-card-links-v1"
MODE = "replay"
HUMAN_ONLY = True
READ_ONLY = True
AUTO_CONFIRM = False
AUTO_ENQUEUE = False

# --- 受控目标类型 -------------------------------------------------------

TARGET_KIND_PRODUCT = "product"
TARGET_KIND_SKU = "sku"
TARGET_KIND_TASK = "task"
TARGET_KIND_EVIDENCE = "evidence"
TARGET_KINDS: tuple[str, ...] = (
    TARGET_KIND_PRODUCT,
    TARGET_KIND_SKU,
    TARGET_KIND_TASK,
    TARGET_KIND_EVIDENCE,
)

# --- 受控业务页面（枚举键，不是地址） -----------------------------------

PAGE_PRODUCT_DETAIL = "product_detail"
PAGE_SKU_DETAIL = "sku_detail"
PAGE_TASK_DETAIL = "task_detail"
PAGE_EVIDENCE_SOURCE = "evidence_source"

_CONTROLLED_PAGES: dict[str, dict[str, str]] = {
    TARGET_KIND_PRODUCT: {
        "page": PAGE_PRODUCT_DETAIL,
        "module_key": "products",
        "panel": "products",
        "label": "商品详情",
    },
    TARGET_KIND_SKU: {
        "page": PAGE_SKU_DETAIL,
        "module_key": "products",
        "panel": "products",
        "label": "规格详情",
    },
    TARGET_KIND_TASK: {
        "page": PAGE_TASK_DETAIL,
        "module_key": "workspace",
        "panel": "task",
        "label": "实时任务",
    },
    TARGET_KIND_EVIDENCE: {
        "page": PAGE_EVIDENCE_SOURCE,
        "module_key": "products",
        "panel": "evidence_review",
        "label": "证据原文",
    },
}

# --- 判定状态 -----------------------------------------------------------

STATUS_OK = "ok"
STATUS_INVALID = "invalid"
STATUS_NOT_FOUND = "not_found"
STATUS_OUT_OF_SCOPE = "out_of_scope"
STATUS_KIND_MISMATCH = "kind_mismatch"
STATUS_STALE = "stale"
STATUS_UNAVAILABLE = "unavailable"
STATUSES: tuple[str, ...] = (
    STATUS_OK,
    STATUS_INVALID,
    STATUS_NOT_FOUND,
    STATUS_OUT_OF_SCOPE,
    STATUS_KIND_MISMATCH,
    STATUS_STALE,
    STATUS_UNAVAILABLE,
)

LINK_OK_CODE = "LINK_OK"
TARGET_KIND_UNKNOWN_CODE = "TARGET_KIND_UNKNOWN"
TARGET_ID_INVALID_CODE = "TARGET_ID_INVALID"
QUALIFIER_REQUIRED_CODE = "QUALIFIER_REQUIRED"
QUALIFIER_INVALID_CODE = "QUALIFIER_INVALID"
SCOPE_INVALID_CODE = "SCOPE_INVALID"
REVISION_INVALID_CODE = "REVISION_INVALID"
ORIGIN_INVALID_CODE = "ORIGIN_INVALID"
ORIGIN_TOO_LARGE_CODE = "ORIGIN_TOO_LARGE"
CURSOR_INVALID_CODE = "CURSOR_INVALID"
TARGET_NOT_FOUND_CODE = "TARGET_NOT_FOUND"
TARGET_OUT_OF_SCOPE_CODE = "TARGET_OUT_OF_SCOPE"
TARGET_KIND_MISMATCH_CODE = "TARGET_KIND_MISMATCH"
TARGET_VERSION_STALE_CODE = "TARGET_VERSION_STALE"
READER_UNAVAILABLE_CODE = "READER_UNAVAILABLE"

REASON_LABELS: dict[str, str] = {
    LINK_OK_CODE: "目标可访问。",
    TARGET_KIND_UNKNOWN_CODE: "目标类型不在受控清单内，联动已拒绝。",
    TARGET_ID_INVALID_CODE: "目标标识不是受控业务标识，联动已拒绝。",
    QUALIFIER_REQUIRED_CODE: "该目标类型缺少必需的限定标识。",
    QUALIFIER_INVALID_CODE: "限定标识不是受控业务标识，联动已拒绝。",
    SCOPE_INVALID_CODE: "范围标识不是受控业务标识，联动已拒绝。",
    REVISION_INVALID_CODE: "版本号不是非负整数，联动已拒绝。",
    ORIGIN_INVALID_CODE: "原对话上下文不是对象，联动已拒绝。",
    ORIGIN_TOO_LARGE_CODE: "原对话上下文超出大小上限，联动已拒绝。",
    CURSOR_INVALID_CODE: "重连游标不是非负整数，联动已拒绝。",
    TARGET_NOT_FOUND_CODE: "目标不存在或已被删除。",
    TARGET_OUT_OF_SCOPE_CODE: "目标不属于当前范围，不可访问。",
    TARGET_KIND_MISMATCH_CODE: "目标标识的类型与建议类型不匹配。",
    TARGET_VERSION_STALE_CODE: "目标版本已过期，需要重新核对后再联动。",
    READER_UNAVAILABLE_CODE: "读取来源暂不可用，本次不给出任何目标。",
}

# --- 上限 ---------------------------------------------------------------

MAX_ID_LENGTH = 200
MAX_ORIGIN_BYTES = 8192
MAX_ORIGIN_KEYS = 64
MAX_EVIDENCE_ENTRIES = 20
MAX_QUOTE_LENGTH = 400
MAX_SKU_IDS = 100
DEFAULT_EVENT_LIMIT = 50
MAX_EVENT_LIMIT = 200

# 标识白名单：字母数字、下划线、点、冒号、连字符与中日韩文字。
# 斜杠、反斜杠、尖括号、括号、引号、空白、百分号、问号、井号、等号与
# 分号一律不在其中，因此地址、标签与脚本片段在结构上无法通过。
ID_PATTERN = re.compile(r"^[\w.:-]{1,200}$", re.UNICODE)

# 协议前缀黑名单：即使白名单允许冒号，也不接受任何已知协议前缀。
FORBIDDEN_SCHEMES: frozenset[str] = frozenset(
    {
        "about",
        "blob",
        "chrome",
        "data",
        "file",
        "ftp",
        "http",
        "https",
        "javascript",
        "mailto",
        "tel",
        "vbscript",
        "view-source",
        "ws",
        "wss",
    }
)

# 任何磁盘路径样式的值都不进入解析结果；受控定位字段原样保留。
_PATH_LIKE = re.compile(
    r"(?:[A-Za-z]:[\\/])"
    r"|(?:^|[\s\"'=])/(?:[\w.\-]+/)+"
    r"|(?:^|[\s\"'=])[\w.\-]+\.(?:png|jpe?g|gif|webp|xlsx|xls|csv|pdf|txt|json|zip)$",
    re.IGNORECASE,
)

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
        "raw_file",
        "file_bytes",
        "purchase_price",
        "supplier_purchase_price",
        "html",
        "script",
    }
)

PRODUCT_VIEW_KEYS: tuple[str, ...] = (
    "product_id",
    "scope_id",
    "internal_code",
    "name",
    "archive_status",
    "revision",
)
SKU_VIEW_KEYS: tuple[str, ...] = (
    "sku_id",
    "product_id",
    "scope_id",
    "internal_code",
    "external_code",
    "options",
    "status",
    "revision",
)
TASK_VIEW_KEYS: tuple[str, ...] = (
    "task_id",
    "trace_id",
    "scope_id",
    "product_id",
    "operation",
    "status",
    "attempt",
    "max_attempts",
    "input_revision",
    "execution_generation",
    "retryable",
    "failure_category",
    "lease_until",
    "revision",
    "created_at",
    "updated_at",
)
CANDIDATE_VIEW_KEYS: tuple[str, ...] = (
    "candidate_id",
    "kind",
    "attribute",
    "label",
    "caliber",
    "caliber_label",
    "value",
    "unit",
    "scope",
    "scope_label",
    "applicable_sku_ids",
    "evidence_count",
)
EVIDENCE_VIEW_KEYS: tuple[str, ...] = (
    "source_kind",
    "asset_id",
    "image_id",
    "locator",
    "region",
    "quote",
    "verified",
)
EVENT_VIEW_KEYS: tuple[str, ...] = ("id", "type", "revision", "trace_id", "task_id")


# --- 读取来源 -----------------------------------------------------------


@dataclass(frozen=True)
class Readers:
    """读取来源注入点；全部为只读入口，替身只需实现读取。"""

    read_product: Callable[[str, str], Any] | None = None
    read_product_scope: Callable[[str], Any] | None = None
    read_sku: Callable[[str, str], Any] | None = None
    read_sku_any_scope: Callable[[str], Any] | None = None
    read_task: Callable[[str, str], Any] | None = None
    read_task_events: Callable[[str, int | None], Any] | None = None
    read_event_state: Callable[[str, int | None], Any] | None = None
    read_task_counts: Callable[[str], Any] | None = None
    read_thread: Callable[[str, str, str], Any] | None = None


_BOUND_READERS: Readers | None = None
_UNAVAILABLE = object()


def _default_read_product(scope_id: str, product_id: str) -> Any:
    return products.get_product(scope_id, product_id)


def _default_read_product_scope(product_id: str) -> Any:
    return products.get_product_scope(product_id)


def _default_read_sku(scope_id: str, sku_id: str) -> Any:
    return skus.get_sku(scope_id, sku_id)


def _default_read_sku_any_scope(sku_id: str) -> Any:
    return skus.get_sku_any_scope(sku_id)


def _default_read_task(scope_id: str, task_id: str) -> Any:
    return tasks.get_task(scope_id, task_id)


def _default_read_task_events(task_id: str, after_id: int | None) -> Any:
    return tasks.list_events(task_id, after_id)


def _default_read_event_state(task_id: str, after_id: int | None) -> Any:
    return tasks.get_event_history_state(task_id, after_id)


def _default_read_task_counts(scope_id: str) -> Any:
    return tasks.count_by_status(scope_id)


def _default_read_thread(scope_id: str, product_id: str, thread_id: str) -> Any:
    return understanding_workflow.get_thread_snapshot(
        scope_id=scope_id, product_id=product_id, thread_id=thread_id
    )


def bind_readers(readers: Readers | None) -> None:
    """登记读取来源；传 None 恢复默认只读入口。"""
    global _BOUND_READERS
    _BOUND_READERS = readers


def _resolve_readers(readers: Readers | None = None) -> Readers:
    active = readers if readers is not None else _BOUND_READERS
    if active is None:
        return Readers(
            read_product=_default_read_product,
            read_product_scope=_default_read_product_scope,
            read_sku=_default_read_sku,
            read_sku_any_scope=_default_read_sku_any_scope,
            read_task=_default_read_task,
            read_task_events=_default_read_task_events,
            read_event_state=_default_read_event_state,
            read_task_counts=_default_read_task_counts,
            read_thread=_default_read_thread,
        )
    return Readers(
        read_product=active.read_product or _default_read_product,
        read_product_scope=active.read_product_scope or _default_read_product_scope,
        read_sku=active.read_sku or _default_read_sku,
        read_sku_any_scope=active.read_sku_any_scope or _default_read_sku_any_scope,
        read_task=active.read_task or _default_read_task,
        read_task_events=active.read_task_events or _default_read_task_events,
        read_event_state=active.read_event_state or _default_read_event_state,
        read_task_counts=active.read_task_counts or _default_read_task_counts,
        read_thread=active.read_thread or _default_read_thread,
    )


def _read(reader: Callable[..., Any], *args: Any) -> Any:
    """读取失败一律归为不可访问，绝不冒充成功或空结果。"""
    try:
        return reader(*args)
    except Exception:  # noqa: BLE001 - 读取失败统一按不可访问处理，不泄漏细节
        LOGGER.error("card link reader failed: source unavailable")
        return _UNAVAILABLE


# --- 小工具 -------------------------------------------------------------


def _as_dict(record: Any) -> dict[str, Any]:
    if record is None:
        return {}
    if isinstance(record, dict):
        return dict(record)
    getter = getattr(record, "to_payload", None)
    if callable(getter):
        try:
            payload = getter()
        except Exception:  # noqa: BLE001 - 形状不对按空处理，由上层判不可访问
            payload = None
        if isinstance(payload, dict):
            return dict(payload)
    if dataclasses.is_dataclass(record) and not isinstance(record, type):
        try:
            return dataclasses.asdict(record)
        except Exception:  # noqa: BLE001 - 形状不对按空处理
            return {}
    attributes = getattr(record, "__dict__", None)
    if isinstance(attributes, dict):
        return {str(key): item for key, item in attributes.items() if not str(key).startswith("_")}
    return {}


def _text(value: Any, limit: int = MAX_ID_LENGTH) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:limit]


def _looks_like_path(value: str) -> bool:
    return bool(_PATH_LIKE.search(value))


def _scrub(value: Any) -> Any:
    """剔除凭据类键名与任何磁盘路径样式的值；受控定位字段原样保留。"""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if str(key).lower() in FORBIDDEN_PAYLOAD_KEYS:
                continue
            cleaned[str(key)] = _scrub(item)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_scrub(item) for item in value]
    if isinstance(value, str) and _looks_like_path(value):
        return None
    return value


def _whitelist(payload: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {key: _scrub(payload.get(key)) for key in keys if key in payload}


def _scheme_of(value: str) -> str:
    head, separator, _rest = value.partition(":")
    if not separator:
        return ""
    return head.lower()


def _controlled_id(value: Any) -> bool:
    """结构闸门：只接受受控业务标识，地址、标签与脚本片段一律拒绝。"""
    if not isinstance(value, str):
        return False
    candidate = value.strip()
    if not candidate or len(candidate) > MAX_ID_LENGTH:
        return False
    if not ID_PATTERN.fullmatch(candidate):
        return False
    if _scheme_of(candidate) in FORBIDDEN_SCHEMES:
        return False
    return True


def _revision(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def context_digest(origin: dict[str, Any] | None) -> str:
    """原对话上下文的确定性摘要；同一上下文往返后摘要不变。"""
    if origin is None:
        return hashlib.sha256(b"null").hexdigest()
    try:
        encoded = _canonical(origin)
    except (TypeError, ValueError):
        return hashlib.sha256(b"unserializable").hexdigest()
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def guarantees() -> dict[str, Any]:
    """结构性保证；每一条都由实现与契约测试共同钉住。"""
    return {
        "read_only": True,
        "targets_are_enumerated": True,
        "never_executes_supplied_links": True,
        "never_executes_supplied_scripts": True,
        "emits_no_addresses": True,
        "emits_no_markup": True,
        "never_writes_business_records": True,
        "never_creates_tasks": True,
        "never_confirms_tasks": True,
        "never_confirms_facts": True,
        "never_approves_anything": True,
        "never_exports_or_publishes": True,
        "never_expands_scope": True,
        "echoes_origin_verbatim": True,
        "never_rewrites_proposed_target": True,
        "reports_latest_task_snapshot": True,
        "deduplicates_reconnect_events": True,
        "unavailable_never_reads_as_success": True,
    }


def catalogue() -> dict[str, Any]:
    """受控目标类型、受控页面、判定状态、原因码与上限；只读。"""
    return {
        "capability": CAPABILITY,
        "version": LINK_VERSION,
        "mode": MODE,
        "target_kinds": list(TARGET_KINDS),
        "pages": {kind: dict(page) for kind, page in _CONTROLLED_PAGES.items()},
        "statuses": list(STATUSES),
        "reason_codes": dict(REASON_LABELS),
        "limits": {
            "max_id_length": MAX_ID_LENGTH,
            "max_origin_bytes": MAX_ORIGIN_BYTES,
            "max_origin_keys": MAX_ORIGIN_KEYS,
            "max_evidence_entries": MAX_EVIDENCE_ENTRIES,
            "max_quote_length": MAX_QUOTE_LENGTH,
            "max_sku_ids": MAX_SKU_IDS,
            "default_event_limit": DEFAULT_EVENT_LIMIT,
            "max_event_limit": MAX_EVENT_LIMIT,
        },
        "forbidden_schemes": sorted(FORBIDDEN_SCHEMES),
        "guarantees": guarantees(),
    }


# --- 请求与结果 ---------------------------------------------------------


@dataclass(frozen=True)
class LinkRequest:
    """一次联动解析请求；字段原样回显，解析过程不改写。"""

    scope_id: str
    target_kind: str
    target_id: str
    product_id: str | None = None
    thread_id: str | None = None
    expected_revision: int | None = None
    origin: dict[str, Any] | None = None


@dataclass(frozen=True)
class TaskSyncRequest:
    """一次断线恢复请求：按游标补发事件，并同步最新任务快照。"""

    scope_id: str
    task_id: str
    after_event_id: int | None = None
    limit: int = DEFAULT_EVENT_LIMIT


@dataclass(frozen=True)
class LinkOutcome:
    status_code: int
    body: dict[str, Any]


def _requested(request: LinkRequest) -> dict[str, Any]:
    """建议目标的逐字回显；切换页面或解析失败都不得改写它。"""
    return {
        "scope_id": request.scope_id,
        "target_kind": request.target_kind,
        "target_id": request.target_id,
        "product_id": request.product_id,
        "thread_id": request.thread_id,
        "expected_revision": request.expected_revision,
    }


def _base_body(request: LinkRequest) -> dict[str, Any]:
    return {
        "capability": CAPABILITY,
        "version": LINK_VERSION,
        "mode": MODE,
        "requested": _requested(request),
        "origin": request.origin,
        "origin_digest": context_digest(request.origin),
        "page": None,
        "target": None,
        "current_revision": None,
        "read_only": True,
        "guarantees": guarantees(),
    }


def _outcome(
    request: LinkRequest,
    status: str,
    code: str,
    message: str,
    status_code: int,
    **extra: Any,
) -> LinkOutcome:
    body = _base_body(request)
    body["status"] = status
    body["code"] = code
    body["message"] = message
    body.update(extra)
    return LinkOutcome(status_code, body)


def _reject(request: LinkRequest, code: str, status_code: int = 400) -> LinkOutcome:
    return _outcome(
        request,
        STATUS_INVALID,
        code,
        REASON_LABELS[code],
        status_code,
    )


def _page_descriptor(
    request: LinkRequest, kind: str, *, product_id: str | None, thread_id: str | None
) -> dict[str, Any]:
    page = dict(_CONTROLLED_PAGES[kind])
    page.update(
        {
            "scope_id": request.scope_id,
            "target_kind": kind,
            "target_id": request.target_id,
            "product_id": product_id,
            "thread_id": thread_id,
        }
    )
    return page


# --- 失效判定 -----------------------------------------------------------


def _exists_in_scope(kind: str, scope_id: str, target_id: str, active: Readers) -> Any:
    """该标识是否以另一种受控类型存在于当前范围；返回读取结果或不可访问标记。"""
    if kind == TARGET_KIND_PRODUCT:
        return _read(active.read_product, scope_id, target_id)
    if kind == TARGET_KIND_SKU:
        return _read(active.read_sku, scope_id, target_id)
    if kind == TARGET_KIND_TASK:
        return _read(active.read_task, scope_id, target_id)
    return None


def _exists_any_scope(kind: str, target_id: str, active: Readers) -> Any:
    if kind == TARGET_KIND_PRODUCT:
        return _read(active.read_product_scope, target_id)
    if kind == TARGET_KIND_SKU:
        return _read(active.read_sku_any_scope, target_id)
    return None


def _classify_miss(
    request: LinkRequest, active: Readers
) -> tuple[str, str, str] | Any:
    """主查落空时判定：类型不匹配 / 不在当前范围 / 不存在 / 不可访问。"""
    for kind in TARGET_KINDS:
        if kind == request.target_kind or kind == TARGET_KIND_EVIDENCE:
            continue
        found = _exists_in_scope(kind, request.scope_id, request.target_id, active)
        if found is _UNAVAILABLE:
            return _UNAVAILABLE
        if found is not None:
            return (
                STATUS_KIND_MISMATCH,
                TARGET_KIND_MISMATCH_CODE,
                "该标识在当前范围内属于另一种受控类型，与建议的目标类型不匹配。",
            )
    for kind in (TARGET_KIND_PRODUCT, TARGET_KIND_SKU):
        found = _exists_any_scope(kind, request.target_id, active)
        if found is _UNAVAILABLE:
            return _UNAVAILABLE
        if found is not None:
            return (
                STATUS_OUT_OF_SCOPE,
                TARGET_OUT_OF_SCOPE_CODE,
                REASON_LABELS[TARGET_OUT_OF_SCOPE_CODE],
            )
    return (
        STATUS_NOT_FOUND,
        TARGET_NOT_FOUND_CODE,
        REASON_LABELS[TARGET_NOT_FOUND_CODE],
    )


# --- 证据候选 -----------------------------------------------------------


def _evidence_view(entry: Any) -> dict[str, Any]:
    payload = _as_dict(entry)
    view = _whitelist(payload, EVIDENCE_VIEW_KEYS)
    quote = view.get("quote")
    if isinstance(quote, str):
        view["quote"] = quote[:MAX_QUOTE_LENGTH]
    return view


def _candidate_view(candidate: dict[str, Any]) -> dict[str, Any]:
    view = _whitelist(candidate, CANDIDATE_VIEW_KEYS)
    sku_ids = view.get("applicable_sku_ids")
    if isinstance(sku_ids, (list, tuple)):
        view["applicable_sku_ids"] = [
            _text(item) for item in list(sku_ids)[:MAX_SKU_IDS] if _text(item)
        ]
    else:
        view["applicable_sku_ids"] = []
    entries = candidate.get("evidence")
    rows: list[dict[str, Any]] = []
    if isinstance(entries, (list, tuple)):
        for entry in list(entries)[:MAX_EVIDENCE_ENTRIES]:
            if isinstance(entry, dict):
                rows.append(_evidence_view(entry))
    view["evidence"] = rows
    view["evidence_count"] = len(rows)
    return view


def _resolve_evidence(
    request: LinkRequest, active: Readers
) -> tuple[str, str, str, dict[str, Any] | None, int | None] | Any:
    product_id = _text(request.product_id)
    thread_id = _text(request.thread_id)
    product = _read(active.read_product, request.scope_id, product_id)
    if product is _UNAVAILABLE:
        return _UNAVAILABLE
    if product is None:
        other = _read(active.read_product_scope, product_id)
        if other is _UNAVAILABLE:
            return _UNAVAILABLE
        if other is not None:
            return (
                STATUS_OUT_OF_SCOPE,
                TARGET_OUT_OF_SCOPE_CODE,
                REASON_LABELS[TARGET_OUT_OF_SCOPE_CODE],
                None,
                None,
            )
        return (
            STATUS_NOT_FOUND,
            TARGET_NOT_FOUND_CODE,
            "限定的那件商品在当前范围内不存在，证据目标不可访问。",
            None,
            None,
        )
    product_view = _as_dict(product)
    current_revision = _revision(product_view.get("revision"))

    snapshot = _read(active.read_thread, request.scope_id, product_id, thread_id)
    if snapshot is _UNAVAILABLE:
        return _UNAVAILABLE
    if not isinstance(snapshot, dict):
        return (
            STATUS_NOT_FOUND,
            TARGET_NOT_FOUND_CODE,
            "当前范围内没有这条证据线程，或它已被删除。",
            None,
            current_revision,
        )
    thread_input_revision = _revision(snapshot.get("input_revision"))
    for raw in snapshot.get("candidates") or []:
        if not isinstance(raw, dict):
            continue
        if _text(raw.get("candidate_id")) != request.target_id:
            continue
        view = _candidate_view(raw)
        view["product_id"] = product_id
        view["thread_id"] = thread_id
        view["thread_input_revision"] = thread_input_revision
        view["outdated"] = (
            current_revision is not None
            and thread_input_revision is not None
            and thread_input_revision != current_revision
        )
        return (STATUS_OK, LINK_OK_CODE, REASON_LABELS[LINK_OK_CODE], view, current_revision)
    return (
        STATUS_NOT_FOUND,
        TARGET_NOT_FOUND_CODE,
        "这条证据候选不在当前线程里，或已被删除。",
        None,
        current_revision,
    )


# --- 主入口：解析联动目标 -----------------------------------------------


def resolve_link(
    request: LinkRequest, readers: Readers | None = None
) -> LinkOutcome:
    """把建议目标解析成受控业务页面；只读，不写任何记录，不替用户确认。"""
    active = _resolve_readers(readers)

    if not _controlled_id(request.scope_id):
        return _reject(request, SCOPE_INVALID_CODE)
    if request.target_kind not in TARGET_KINDS:
        return _reject(request, TARGET_KIND_UNKNOWN_CODE)
    if not _controlled_id(request.target_id):
        return _reject(request, TARGET_ID_INVALID_CODE)
    for qualifier in (request.product_id, request.thread_id):
        if qualifier is not None and not _controlled_id(qualifier):
            return _reject(request, QUALIFIER_INVALID_CODE)
    if request.expected_revision is not None and _revision(request.expected_revision) is None:
        return _reject(request, REVISION_INVALID_CODE)
    if request.origin is not None:
        if not isinstance(request.origin, dict):
            return _reject(request, ORIGIN_INVALID_CODE)
        if len(request.origin) > MAX_ORIGIN_KEYS:
            return _reject(request, ORIGIN_TOO_LARGE_CODE)
        try:
            encoded = _canonical(request.origin).encode("utf-8")
        except (TypeError, ValueError):
            return _reject(request, ORIGIN_INVALID_CODE)
        if len(encoded) > MAX_ORIGIN_BYTES:
            return _reject(request, ORIGIN_TOO_LARGE_CODE)

    if request.target_kind == TARGET_KIND_EVIDENCE:
        if not _controlled_id(request.product_id) or not _controlled_id(request.thread_id):
            return _reject(request, QUALIFIER_REQUIRED_CODE)
        resolved = _resolve_evidence(request, active)
        if resolved is _UNAVAILABLE:
            return _outcome(
                request,
                STATUS_UNAVAILABLE,
                READER_UNAVAILABLE_CODE,
                REASON_LABELS[READER_UNAVAILABLE_CODE],
                503,
            )
        status, code, message, view, current_revision = resolved
        if status != STATUS_OK:
            return _outcome(request, status, code, message, 200, current_revision=current_revision)
        expected = _revision(request.expected_revision)
        if expected is not None and current_revision is not None and expected != current_revision:
            return _outcome(
                request,
                STATUS_STALE,
                TARGET_VERSION_STALE_CODE,
                REASON_LABELS[TARGET_VERSION_STALE_CODE],
                200,
                current_revision=current_revision,
            )
        return _outcome(
            request,
            STATUS_OK,
            LINK_OK_CODE,
            REASON_LABELS[LINK_OK_CODE],
            200,
            page=_page_descriptor(
                request,
                TARGET_KIND_EVIDENCE,
                product_id=_text(request.product_id),
                thread_id=_text(request.thread_id),
            ),
            target=view,
            current_revision=current_revision,
        )

    if request.target_kind == TARGET_KIND_PRODUCT:
        record = _read(active.read_product, request.scope_id, request.target_id)
    elif request.target_kind == TARGET_KIND_SKU:
        record = _read(active.read_sku, request.scope_id, request.target_id)
    else:
        record = _read(active.read_task, request.scope_id, request.target_id)

    if record is _UNAVAILABLE:
        return _outcome(
            request,
            STATUS_UNAVAILABLE,
            READER_UNAVAILABLE_CODE,
            REASON_LABELS[READER_UNAVAILABLE_CODE],
            503,
        )

    if record is None:
        classified = _classify_miss(request, active)
        if classified is _UNAVAILABLE:
            return _outcome(
                request,
                STATUS_UNAVAILABLE,
                READER_UNAVAILABLE_CODE,
                REASON_LABELS[READER_UNAVAILABLE_CODE],
                503,
            )
        status, code, message = classified
        return _outcome(request, status, code, message, 200)

    payload = _as_dict(record)
    if request.target_kind == TARGET_KIND_PRODUCT:
        view = _whitelist(payload, PRODUCT_VIEW_KEYS)
    elif request.target_kind == TARGET_KIND_SKU:
        view = _whitelist(payload, SKU_VIEW_KEYS)
    else:
        view = _whitelist(payload, TASK_VIEW_KEYS)
    current_revision = _revision(payload.get("revision"))
    if not view:
        # 读取到的对象形状不对：按不可访问处理，绝不冒充成功。
        return _outcome(
            request,
            STATUS_UNAVAILABLE,
            READER_UNAVAILABLE_CODE,
            REASON_LABELS[READER_UNAVAILABLE_CODE],
            503,
        )

    wanted_product = _text(request.product_id) or None
    owner_product = _text(view.get("product_id")) or None
    if wanted_product and owner_product and wanted_product != owner_product:
        return _outcome(
            request,
            STATUS_OUT_OF_SCOPE,
            TARGET_OUT_OF_SCOPE_CODE,
            "该目标不属于限定的那件商品，不可访问。",
            200,
            current_revision=current_revision,
        )

    expected = _revision(request.expected_revision)
    if expected is not None and current_revision is not None and expected != current_revision:
        return _outcome(
            request,
            STATUS_STALE,
            TARGET_VERSION_STALE_CODE,
            REASON_LABELS[TARGET_VERSION_STALE_CODE],
            200,
            current_revision=current_revision,
        )

    return _outcome(
        request,
        STATUS_OK,
        LINK_OK_CODE,
        REASON_LABELS[LINK_OK_CODE],
        200,
        page=_page_descriptor(
            request,
            request.target_kind,
            product_id=owner_product or wanted_product,
            thread_id=_text(request.thread_id) or None,
        ),
        target=view,
        current_revision=current_revision,
    )


# --- 主入口：断线恢复 ---------------------------------------------------


def _dedup_events(rows: Any, after_event_id: int | None, limit: int) -> tuple[list[dict[str, Any]], int]:
    """按事件序号去重并保持严格递增；重连不重复计入同一批事件。"""
    kept: list[dict[str, Any]] = []
    seen: set[int] = set()
    dropped = 0
    if not isinstance(rows, (list, tuple)):
        return kept, dropped
    for raw in rows:
        payload = _as_dict(raw)
        identifier = payload.get("id")
        if isinstance(identifier, bool) or not isinstance(identifier, int):
            dropped += 1
            continue
        if after_event_id is not None and identifier <= after_event_id:
            dropped += 1
            continue
        if identifier in seen:
            dropped += 1
            continue
        seen.add(identifier)
        kept.append(_whitelist(payload, EVENT_VIEW_KEYS))
    kept.sort(key=lambda item: int(item["id"]))
    return kept[:limit], dropped


def sync_task(
    request: TaskSyncRequest, readers: Readers | None = None
) -> LinkOutcome:
    """断线恢复：同步最新任务快照并按游标补发事件；只读，不触发任何新操作。"""
    active = _resolve_readers(readers)
    anchor = LinkRequest(
        scope_id=request.scope_id,
        target_kind=TARGET_KIND_TASK,
        target_id=request.task_id,
    )

    if not _controlled_id(request.scope_id):
        return _reject(anchor, SCOPE_INVALID_CODE)
    if not _controlled_id(request.task_id):
        return _reject(anchor, TARGET_ID_INVALID_CODE)
    if request.after_event_id is not None and _revision(request.after_event_id) is None:
        return _reject(anchor, CURSOR_INVALID_CODE)
    limit = request.limit
    if isinstance(limit, bool) or not isinstance(limit, int):
        limit = DEFAULT_EVENT_LIMIT
    limit = max(1, min(int(limit), MAX_EVENT_LIMIT))

    record = _read(active.read_task, request.scope_id, request.task_id)
    if record is _UNAVAILABLE:
        return _outcome(
            anchor,
            STATUS_UNAVAILABLE,
            READER_UNAVAILABLE_CODE,
            REASON_LABELS[READER_UNAVAILABLE_CODE],
            503,
        )
    if record is None:
        classified = _classify_miss(anchor, active)
        if classified is _UNAVAILABLE:
            return _outcome(
                anchor,
                STATUS_UNAVAILABLE,
                READER_UNAVAILABLE_CODE,
                REASON_LABELS[READER_UNAVAILABLE_CODE],
                503,
            )
        status, code, message = classified
        return _outcome(anchor, status, code, message, 200)

    snapshot = _whitelist(_as_dict(record), TASK_VIEW_KEYS)
    state = _read(active.read_event_state, request.task_id, request.after_event_id)
    if state is _UNAVAILABLE:
        return _outcome(
            anchor,
            STATUS_UNAVAILABLE,
            READER_UNAVAILABLE_CODE,
            REASON_LABELS[READER_UNAVAILABLE_CODE],
            503,
        )
    cursor_state = "ok"
    max_event_id = 0
    if isinstance(state, (list, tuple)) and len(state) == 2:
        cursor_state = str(state[0] or "gap")
        raw_max = state[1]
        if not isinstance(raw_max, bool) and isinstance(raw_max, int):
            max_event_id = raw_max
    else:
        cursor_state = "gap"

    rows = _read(active.read_task_events, request.task_id, request.after_event_id)
    if rows is _UNAVAILABLE:
        return _outcome(
            anchor,
            STATUS_UNAVAILABLE,
            READER_UNAVAILABLE_CODE,
            REASON_LABELS[READER_UNAVAILABLE_CODE],
            503,
        )
    events, dropped = _dedup_events(rows, request.after_event_id, limit)

    counts = _read(active.read_task_counts, request.scope_id)
    if counts is _UNAVAILABLE:
        return _outcome(
            anchor,
            STATUS_UNAVAILABLE,
            READER_UNAVAILABLE_CODE,
            REASON_LABELS[READER_UNAVAILABLE_CODE],
            503,
        )
    task_counts = (
        {str(key): int(value) for key, value in counts.items() if isinstance(value, int)}
        if isinstance(counts, dict)
        else {}
    )

    last_event_id = max([int(item["id"]) for item in events] + [max_event_id, 0])
    return _outcome(
        anchor,
        STATUS_OK,
        LINK_OK_CODE,
        REASON_LABELS[LINK_OK_CODE],
        200,
        page=_page_descriptor(
            anchor,
            TARGET_KIND_TASK,
            product_id=_text(snapshot.get("product_id")) or None,
            thread_id=None,
        ),
        target=snapshot,
        current_revision=_revision(snapshot.get("revision")),
        snapshot=snapshot,
        events=events,
        event_count=len(events),
        dropped_event_count=dropped,
        last_event_id=last_event_id,
        cursor_state=cursor_state,
        resync_required=cursor_state in ("gap", "expired"),
        task_counts=task_counts,
        task_total=sum(task_counts.values()),
    )
