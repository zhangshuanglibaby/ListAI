"""#50 通过本地只读协议面查询商品与问题的契约测试（不需要 Docker）。

本模块用一个**本地协议客户端**驱动只读服务面：握手、枚举工具、读取一个待审商品，
再尝试越界与未知操作，并核对返回与业务状态。

本文件同时钉住七条边界：

- **只暴露三个工具**：工具清单、工具注册表与对外常量三处一致，只有商品搜索、商品
  详情与商品问题；外部名 ``get_product_issues`` 映射到内部问题列表工具；
- **无写操作、无通用查询入口**：源码层面没有任何写入口、落库入口、文件入口与外呼
  入口，导入面只有只读读取函数，也没有动态分派；
- **零写入**：全部读取来源都用替身注入，审核存储用真实内存替身并记录写入调用；
  整轮交互前后业务状态逐项相等；
- **身份与范围由后端复查**：会话失效、身份不明、非管理员、范围不存在与跨范围商品
  一律明确拒绝，不降级成空结果；
- **参数、条数与分页受控**：未声明参数、越界条数、非法游标与非法枚举一律拒绝；
- **响应脱敏**：凭据键整键剔除，磁盘路径样式的值剔除，响应键集合与白名单逐字相等；
- **可完全停用**：未显式启用时每个请求都被拒绝，核心应用不导入本模块。

验收演练（AC4）：枚举工具 → 读取待审商品 → 跨范围 → 未知方法 → 未知工具 → 写意图。
"""

from __future__ import annotations

import ast
import copy
import io
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import app.main as main
import app.readonly_mcp as readonly_mcp
from app import (
    assistant,
    assistant_diagnosis,
    conflict_analysis,
    evidence_review,
    products as products_module,
    security,
    workspace,
)

MODULE_PATH = Path(readonly_mcp.__file__).resolve()
MAIN_PATH = Path(main.__file__).resolve()

SCOPE_ID = "normal"
OTHER_SCOPE = "demo-other"
PENDING_PRODUCT_ID = "prd-bg-001"
READY_PRODUCT_ID = "prd-bg-002"
OTHER_SCOPE_PRODUCT_ID = "prd-other-001"
SESSION_TOKEN = "mcp-local-session-token"
SESSION_DIGEST = security.digest_token(SESSION_TOKEN)
ADMIN_USERNAME = "admin"

# 源码层面钉住：只读面不联网、不落文件、不落库、不改写任何历史。
FORBIDDEN_SOURCE_TOKENS = (
    "http://",
    "https://",
    "requests.",
    "httpx",
    "urllib",
    "socket",
    "open(",
    "write_text",
    "write_bytes",
    "mkdir",
    "Path(",
    "create_database_engine",
    "INSERT",
    "UPDATE ",
    "DELETE ",
    "commit",
    "text(",
    "sqlalchemy",
)

# 导入面：只允许这几个模块，且只允许读取函数。
ALLOWED_IMPORTS = {
    "assistant",
    "assistant_diagnosis",
    "sessions",
    "settings",
    "skus",
    "workspace",
    "security",
}
UPSTREAM_ATTRIBUTES = {
    "assistant": {"call_tool"},
    "assistant_diagnosis": {"call_tool"},
    "sessions": {"load_session"},
    "settings": {"load_admin_credentials"},
    "skus": {"list_skus"},
    "workspace": {"resolve_scope", "NORMAL_SCOPE_ID"},
}
FORBIDDEN_CALL_NAMES = {"eval", "exec", "compile", "__import__"}
FORBIDDEN_IMPORT_NAMES = {"importlib", "subprocess", "pickle", "marshal"}

WRITE_TOOL_INTENTS = (
    "update_price",
    "change_price",
    "set_price",
    "confirm_price",
    "confirm_fact",
    "apply_decision",
    "record_decision",
    "approve",
    "reject",
    "adopt_candidate",
    "delete",
    "reset",
    "export",
    "create_export",
    "download",
    "publish",
    "confirm",
    "confirm_proposal",
    "submit_batch",
    "create_task",
)
GENERIC_QUERY_INTENTS = (
    "run_sql",
    "execute_sql",
    "query",
    "raw_query",
    "read_file",
    "list_files",
    "fetch_url",
    "http_request",
    "list_all_scopes",
    "search_all_scopes",
    "read_credentials",
    "read_disk",
)

ISSUE_ITEM_KEYS = {
    "issue_key",
    "rule",
    "category",
    "category_label",
    "level",
    "level_label",
    "blocking",
    "code",
    "status",
    "status_label",
    "resolved",
    "reason",
    "issue_reason",
    "remediation",
    "candidate_ids",
    "related_sku_ids",
    "related_sku_labels",
    "thread_id",
    "occurrence",
    "locate",
}
DETAIL_KEYS = {
    "scope_id",
    "product_id",
    "name",
    "internal_code",
    "archive_status",
    "revision",
    "skus",
    "sku_total",
}
SKU_KEYS = {
    "sku_id",
    "internal_code",
    "external_code",
    "status",
    "revision",
    "options",
}
SEARCH_KEYS = {"scope_id", "items", "total", "limit", "next_cursor"}
SEARCH_ITEM_KEYS = {"product_id", "name", "internal_code", "archive_status"}


# --- 替身 ---------------------------------------------------------------


@dataclass(frozen=True)
class ProductRow:
    """#05 的商品行；只带读取面用到的字段。"""

    product_id: str
    scope_id: str
    internal_code: str
    name: str
    archive_status: str
    revision: int
    created_at: datetime
    updated_at: datetime

    def to_payload(self) -> dict[str, Any]:
        return {
            "product_id": self.product_id,
            "scope_id": self.scope_id,
            "internal_code": self.internal_code,
            "name": self.name,
            "archive_status": self.archive_status,
            "revision": self.revision,
        }


class FakeProductStore:
    """商品读取替身：只有两个读取方法，**没有任何写方法**。"""

    def __init__(self, rows: list[ProductRow]) -> None:
        self.rows = list(rows)
        self.calls: list[tuple[Any, ...]] = []

    def list_products(
        self,
        scope_id: str,
        archive_status: str | None = None,
        internal_code: str | None = None,
        query: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> tuple[list[ProductRow], str | None]:
        self.calls.append(
            ("list_products", scope_id, archive_status, internal_code, query, cursor, limit)
        )
        selected = [row for row in self.rows if row.scope_id == scope_id]
        status = (archive_status or "").strip().upper()
        if not status:
            selected = [
                row
                for row in selected
                if row.archive_status != products_module.ARCHIVED_STATUS
            ]
        elif status != products_module.STATUS_ALL.upper():
            selected = [row for row in selected if row.archive_status == status]
        if internal_code:
            selected = [
                row for row in selected if row.internal_code == internal_code.strip()
            ]
        if query:
            needle = query.strip().lower()
            selected = [row for row in selected if needle in row.name.lower()]
        selected.sort(key=lambda row: (row.created_at, row.product_id))
        if cursor:
            cursor_created_at, cursor_product_id = products_module.decode_cursor(cursor)
            selected = [
                row
                for row in selected
                if (row.created_at, row.product_id) > (cursor_created_at, cursor_product_id)
            ]
        page = selected[: int(limit)]
        has_more = len(selected) > int(limit)
        next_cursor = (
            products_module.encode_cursor(page[-1]) if has_more and page else None
        )
        return page, next_cursor

    def get_product(self, scope_id: str, product_id: str) -> ProductRow | None:
        self.calls.append(("get_product", scope_id, product_id))
        for row in self.rows:
            if row.scope_id == scope_id and row.product_id == product_id:
                return row
        return None


class FakeSkuStore:
    """规格读取替身：只有读取方法。"""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = [dict(row) for row in rows]
        self.calls: list[tuple[Any, ...]] = []

    def read(self, scope_id: str, product_id: str, limit: int) -> list[dict[str, Any]]:
        self.calls.append((scope_id, product_id, limit))
        return [
            dict(row)
            for row in self.rows
            if row["scope_id"] == scope_id and row["product_id"] == product_id
        ][: int(limit)]


class FakeSessionStore:
    """会话读取替身：只读，未登记的摘要一律视为失效。"""

    def __init__(self, records: dict[str, str]) -> None:
        self.records = dict(records)
        self.calls: list[str] = []

    def load_session(self, token_digest: str) -> Any:
        self.calls.append(token_digest)
        username = self.records.get(token_digest)
        if username is None:
            return None
        return SimpleNamespace(
            token_digest=token_digest,
            username=username,
            expires_at=datetime(2030, 1, 1, tzinfo=timezone.utc),
        )


class FakeScopeResolver:
    """范围解析替身：未登记的范围返回 None（明确拒绝，不降级）。"""

    def __init__(self, scope_ids: tuple[str, ...]) -> None:
        self.scope_ids = tuple(scope_ids)
        self.calls: list[Any] = []

    def resolve_scope(self, scope_id: Any) -> Any:
        self.calls.append(scope_id)
        candidate = (scope_id or "").strip() or workspace.NORMAL_SCOPE_ID
        if candidate not in self.scope_ids:
            return None
        kind = (
            workspace.NORMAL_SCOPE_KIND
            if candidate == workspace.NORMAL_SCOPE_ID
            else workspace.DEMO_SCOPE_KIND
        )
        return workspace.ScopeRecord(scope_id=candidate, kind=kind, name=candidate, demo_id=None)


class RecordingReviewStore(evidence_review.InMemoryReviewStore):
    """#22 的真实内存替身，额外记录每一次写入调用。"""

    def __init__(self) -> None:
        super().__init__()
        self.writes: list[str] = []

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        self.writes.append("commit")
        return super().commit(bundle)

    def ensure_profile(self, scope_id: str, product_id: str) -> dict[str, Any]:
        self.writes.append("ensure_profile")
        return super().ensure_profile(scope_id, product_id)


@dataclass
class World:
    """一整套只读替身；``snapshot`` 用于核对业务状态没有变化。"""

    sessions: FakeSessionStore
    scopes: FakeScopeResolver
    products: FakeProductStore
    skus: FakeSkuStore
    review: RecordingReviewStore
    readers: readonly_mcp.Readers

    def snapshot(self) -> dict[str, Any]:
        return {
            "products": [
                (
                    row.product_id,
                    row.scope_id,
                    row.internal_code,
                    row.name,
                    row.archive_status,
                    row.revision,
                )
                for row in self.products.rows
            ],
            "skus": copy.deepcopy(self.skus.rows),
            "issue_states": copy.deepcopy(self.review.issue_states),
            "facts": copy.deepcopy(self.review.facts),
            "decisions": copy.deepcopy(self.review.decisions),
            "profiles": copy.deepcopy(self.review.profiles),
            "intents": copy.deepcopy(self.review.intents),
            "observations": copy.deepcopy(self.review.observations),
        }


def _created(day: int) -> datetime:
    return datetime(2026, 12, day, 0, 0, tzinfo=timezone.utc)


def _issue_state(
    scope_id: str,
    product_id: str,
    issue_key: str,
    *,
    rule: str,
    category: str,
    level: str,
    blocking: bool,
    code: str,
    status: str,
    reason: str,
    payload: dict[str, Any],
    occurrence: int = 1,
) -> dict[str, Any]:
    return {
        "state_id": f"st-{scope_id}-{product_id}-{issue_key}-{occurrence}",
        "scope_id": scope_id,
        "product_id": product_id,
        "issue_key": issue_key,
        "occurrence": occurrence,
        "thread_id": f"thr-{product_id}",
        "rule": rule,
        "category": category,
        "level": level,
        "blocking": blocking,
        "code": code,
        "status": status,
        "reason": reason,
        "decision_id": "",
        "payload": payload,
        "created_at": "2026-12-01T00:00:00+00:00",
        "updated_at": "2026-12-01T00:00:00+00:00",
    }


def _seed_issue(store: RecordingReviewStore, row: dict[str, Any]) -> None:
    key = (row["scope_id"], row["product_id"], row["issue_key"], int(row["occurrence"]))
    store.issue_states[key] = row


def build_world() -> World:
    products = FakeProductStore(
        [
            ProductRow(
                product_id=PENDING_PRODUCT_ID,
                scope_id=SCOPE_ID,
                internal_code="BG-2026-001",
                name="通勤双肩包",
                archive_status=products_module.NEEDS_REVIEW_STATUS,
                revision=3,
                created_at=_created(1),
                updated_at=_created(2),
            ),
            ProductRow(
                product_id=READY_PRODUCT_ID,
                scope_id=SCOPE_ID,
                internal_code="BG-2026-002",
                name="轻量双肩包",
                archive_status=products_module.READY_STATUS,
                revision=1,
                created_at=_created(2),
                updated_at=_created(2),
            ),
            ProductRow(
                product_id="prd-bg-003",
                scope_id=SCOPE_ID,
                internal_code="BG-2026-003",
                name="已归档双肩包",
                archive_status=products_module.ARCHIVED_STATUS,
                revision=1,
                created_at=_created(3),
                updated_at=_created(3),
            ),
            ProductRow(
                product_id=OTHER_SCOPE_PRODUCT_ID,
                scope_id=OTHER_SCOPE,
                internal_code="BG-2026-001",
                name="通勤双肩包",
                archive_status=products_module.NEEDS_REVIEW_STATUS,
                revision=1,
                created_at=_created(1),
                updated_at=_created(1),
            ),
        ]
    )
    skus = FakeSkuStore(
        [
            {
                "scope_id": SCOPE_ID,
                "product_id": PENDING_PRODUCT_ID,
                "sku_id": "sku-blue-large",
                "internal_code": "BG-BLU-L",
                "external_code": "SUP-BLU-L",
                "status": "ACTIVE",
                "revision": 2,
                "options": [
                    {"name": "Color", "value": "Blue"},
                    {"name": "Size", "value": "Large"},
                ],
                # 无关资料与凭据键：绝不能出现在响应里。
                "storage_key": "private/quotes/BG-2026-001.xlsx",
                "token": "should-never-appear",
            },
            {
                "scope_id": SCOPE_ID,
                "product_id": PENDING_PRODUCT_ID,
                "sku_id": "sku-black-small",
                "internal_code": "/data/private/BG-BLK-S.xlsx",
                "external_code": None,
                "status": "ACTIVE",
                "revision": 1,
                "options": [{"name": "Color", "value": "Black"}],
            },
            {
                "scope_id": OTHER_SCOPE,
                "product_id": OTHER_SCOPE_PRODUCT_ID,
                "sku_id": "sku-other",
                "internal_code": "BG-OTH-1",
                "external_code": None,
                "status": "ACTIVE",
                "revision": 1,
                "options": [],
            },
        ]
    )
    review = RecordingReviewStore()
    _seed_issue(
        review,
        _issue_state(
            SCOPE_ID,
            PENDING_PRODUCT_ID,
            "price:sku-blue-large",
            rule="PRICE_REQUIRED",
            category=conflict_analysis.CATEGORY_MISSING_REQUIRED,
            level=conflict_analysis.LEVEL_BLOCKING,
            blocking=True,
            code="PRICE_REQUIRED",
            status=evidence_review.ISSUE_OPEN,
            reason="蓝色大号缺少人工确认的美元售价",
            payload={
                "attribute": "price",
                "caliber": "confirmed",
                "reason": "该规格尚未确认售价",
                "remediation": "在售价面板人工确认美元售价",
                "candidate_ids": ["clm:price:sku-blue-large"],
                "related_sku_ids": ["sku-blue-large"],
                "locate": {
                    "source_name": "报价表",
                    "cell": "D3",
                    "quote": "蓝色大号 采购价 120 元",
                    "source_path": "/data/private/quotes/BG-2026-001.xlsx",
                    "authorization": "Bearer should-never-appear",
                },
            },
        ),
    )
    _seed_issue(
        review,
        _issue_state(
            SCOPE_ID,
            PENDING_PRODUCT_ID,
            "weight:sku-black-small",
            rule="MEDIA_QUALITY",
            category=conflict_analysis.CATEGORY_SEMANTIC_DIFFERENCE,
            level=conflict_analysis.LEVEL_WARNING,
            blocking=False,
            code="WEIGHT_DIFFERS",
            status=evidence_review.ISSUE_WAITING,
            reason="净重与毛重口径不同",
            payload={
                "attribute": "weight",
                "caliber": "net",
                "reason": "两处资料口径不一致",
                "remediation": "补充净重证据",
                "candidate_ids": [],
                "related_sku_ids": ["sku-black-small"],
                "locate": {"source_name": "详情图", "region": "右下角"},
            },
        ),
    )
    _seed_issue(
        review,
        _issue_state(
            SCOPE_ID,
            PENDING_PRODUCT_ID,
            "resolved:sku-blue-large",
            rule="CLAIM_SUPPORT",
            category=conflict_analysis.CATEGORY_MATERIAL_GAP,
            level=conflict_analysis.LEVEL_ADVISORY,
            blocking=False,
            code="CLAIM_GAP",
            status=evidence_review.ISSUE_RESOLVED,
            reason="已补充证据",
            payload={"attribute": "waterproof", "caliber": "declared"},
        ),
    )
    _seed_issue(
        review,
        _issue_state(
            OTHER_SCOPE,
            OTHER_SCOPE_PRODUCT_ID,
            "price:sku-other",
            rule="PRICE_REQUIRED",
            category=conflict_analysis.CATEGORY_MISSING_REQUIRED,
            level=conflict_analysis.LEVEL_BLOCKING,
            blocking=True,
            code="PRICE_REQUIRED",
            status=evidence_review.ISSUE_OPEN,
            reason="另一个范围的问题",
            payload={"attribute": "price", "caliber": "confirmed"},
        ),
    )

    sessions = FakeSessionStore({SESSION_DIGEST: ADMIN_USERNAME})
    scopes = FakeScopeResolver((SCOPE_ID, OTHER_SCOPE))

    diagnosis_sources = assistant_diagnosis.Sources(
        read_issues=lambda scope_id, product_id, *, level=None, status=None: dict(
            evidence_review.build_queue(
                scope_id=scope_id,
                product_id=product_id,
                level=level,
                status=status,
                limit=assistant_diagnosis.MAX_ISSUES,
                store=review,
            ).body
        ),
        read_skus=lambda scope_id, product_id: skus.read(
            scope_id, product_id, assistant_diagnosis.MAX_SKUS
        ),
    )
    readers = readonly_mcp.Readers(
        load_session=sessions.load_session,
        resolve_scope=scopes.resolve_scope,
        call_read_tool=lambda tool, params, **kwargs: assistant.call_tool(
            tool, params, product_store=products, **kwargs
        ),
        call_diagnosis_tool=lambda tool, params, **kwargs: assistant_diagnosis.call_tool(
            tool, params, sources=diagnosis_sources, **kwargs
        ),
        read_skus=lambda scope_id, product_id, limit: skus.read(
            scope_id, product_id, limit
        ),
    )
    return World(
        sessions=sessions,
        scopes=scopes,
        products=products,
        skus=skus,
        review=review,
        readers=readers,
    )


@pytest.fixture()
def world() -> World:
    return build_world()


# --- 本地协议客户端 -----------------------------------------------------


class LocalProtocolClient:
    """最小本机协议客户端：只在标准输入输出上与只读服务面对话，不碰任何网络。"""

    def __init__(
        self,
        readers: readonly_mcp.Readers,
        *,
        enabled: bool = True,
        token: str = SESSION_TOKEN,
        scope_id: str = SCOPE_ID,
    ) -> None:
        self._readers = readers
        self._enabled = enabled
        self._token = token
        self._scope_id = scope_id
        self._state = readonly_mcp.ServerState()
        self._next_id = 0
        self.sent: list[dict[str, Any]] = []
        self.raw_lines: list[str] = []

    def _exchange(self, lines: list[str]) -> list[dict[str, Any]]:
        self.raw_lines.extend(lines)
        stdout = io.StringIO()
        readonly_mcp.serve_stdio(
            io.StringIO("\n".join(lines) + "\n"),
            stdout,
            state=self._state,
            readers=self._readers,
            enabled=self._enabled,
        )
        return [
            json.loads(line)
            for line in stdout.getvalue().splitlines()
            if line.strip()
        ]

    def request(self, method: str, params: Any = None) -> dict[str, Any]:
        self._next_id += 1
        message: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": self._next_id,
            "method": method,
        }
        if params is not None:
            message["params"] = params
        self.sent.append(message)
        responses = self._exchange([json.dumps(message, ensure_ascii=False)])
        assert responses, f"no response for {method}"
        return responses[-1]

    def notify(self, method: str, params: Any = None) -> list[dict[str, Any]]:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self.sent.append(message)
        return self._exchange([json.dumps(message, ensure_ascii=False)])

    def send_raw(self, line: str) -> list[dict[str, Any]]:
        return self._exchange([line])

    def handshake(self, **overrides: Any) -> dict[str, Any]:
        params: dict[str, Any] = {
            "protocolVersion": readonly_mcp.PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "listai-local-test-client", "version": "1"},
            "session_token": self._token,
            "scope_id": self._scope_id,
        }
        params.update(overrides)
        return self.request("initialize", params)

    def list_tools(self) -> dict[str, Any]:
        return self.request("tools/list")

    def call(self, name: str, arguments: Any = None) -> dict[str, Any]:
        params: dict[str, Any] = {"name": name}
        if arguments is not None:
            params["arguments"] = arguments
        return self.request("tools/call", params)


def ready_client(world: World, **kwargs: Any) -> LocalProtocolClient:
    client = LocalProtocolClient(world.readers, **kwargs)
    response = client.handshake()
    assert "result" in response, response
    return client


def error_name(response: dict[str, Any]) -> str:
    return str(response["error"]["data"]["code"])


def payload_of(response: dict[str, Any]) -> dict[str, Any]:
    return response["result"]["structuredContent"]


def all_strings(value: Any) -> list[str]:
    if isinstance(value, dict):
        out: list[str] = []
        for key, item in value.items():
            out.append(str(key))
            out.extend(all_strings(item))
        return out
    if isinstance(value, (list, tuple)):
        out = []
        for item in value:
            out.extend(all_strings(item))
        return out
    if isinstance(value, str):
        return [value]
    return []


def all_keys(value: Any) -> list[str]:
    if isinstance(value, dict):
        out: list[str] = []
        for key, item in value.items():
            out.append(str(key))
            out.extend(all_keys(item))
        return out
    if isinstance(value, (list, tuple)):
        out = []
        for item in value:
            out.extend(all_keys(item))
        return out
    return []


# --- 源码级边界 ---------------------------------------------------------


def test_module_has_no_duplicate_top_level_names() -> None:
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    names: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.append(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.append(node.target.id)
    duplicates = sorted({name for name in names if names.count(name) > 1})
    assert duplicates == []


def test_module_never_writes_or_reaches_outside() -> None:
    source = MODULE_PATH.read_text(encoding="utf-8")
    for token in FORBIDDEN_SOURCE_TOKENS:
        assert token not in source, token


def test_module_imports_only_read_surfaces() -> None:
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level > 0:
                if node.module:
                    imported.add(node.module.split(".")[0])
                else:
                    imported.update(alias.name.split(".")[0] for alias in node.names)
            else:
                assert node.module is None or not node.module.startswith("app"), node.module
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("app"), alias.name
                assert alias.name.split(".")[0] not in FORBIDDEN_IMPORT_NAMES, alias.name
    assert imported == ALLOWED_IMPORTS


def test_module_only_calls_the_public_read_functions() -> None:
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    used: dict[str, set[str]] = {name: set() for name in UPSTREAM_ATTRIBUTES}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id in used:
                used[node.value.id].add(node.attr)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in FORBIDDEN_CALL_NAMES, node.func.id
    for module_name, attributes in used.items():
        assert attributes <= UPSTREAM_ATTRIBUTES[module_name], (
            module_name,
            sorted(attributes - UPSTREAM_ATTRIBUTES[module_name]),
        )


def test_core_application_does_not_import_the_protocol_surface() -> None:
    tree = ast.parse(MAIN_PATH.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module != "readonly_mcp"
            for alias in node.names:
                assert alias.name != "readonly_mcp"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert "readonly_mcp" not in alias.name
    paths = main.app.openapi()["paths"]
    assert not any("mcp" in path.lower() for path in paths)


# --- 结构与常量 ---------------------------------------------------------


def test_only_three_tools_are_exposed() -> None:
    assert readonly_mcp.EXPOSED_TOOLS == (
        "search_products",
        "get_product_detail",
        "get_product_issues",
    )
    assert tuple(readonly_mcp.TOOL_HANDLERS) == readonly_mcp.EXPOSED_TOOLS
    assert [item["name"] for item in readonly_mcp.tool_catalogue()] == list(
        readonly_mcp.EXPOSED_TOOLS
    )
    assert set(readonly_mcp.PARAM_KEYS_BY_TOOL) == set(readonly_mcp.EXPOSED_TOOLS)
    assert set(readonly_mcp.EXTERNAL_TO_INTERNAL_TOOL) == set(readonly_mcp.EXPOSED_TOOLS)


def test_external_issue_tool_maps_to_the_internal_one() -> None:
    assert (
        readonly_mcp.EXTERNAL_TO_INTERNAL_TOOL["get_product_issues"]
        == assistant_diagnosis.TOOL_LIST_ISSUES
    )
    assert readonly_mcp.INTERNAL_TOOL_LIST_ISSUES == assistant_diagnosis.TOOL_LIST_ISSUES


def test_self_made_constants_match_upstream() -> None:
    assert readonly_mcp.TOOL_SEARCH_PRODUCTS == assistant.SEARCH_TOOL
    assert readonly_mcp.TOOL_GET_PRODUCT_DETAIL == assistant.DETAIL_TOOL
    assert readonly_mcp.MAX_LIMIT == assistant.MAX_SEARCH_LIMIT
    assert readonly_mcp.DEFAULT_LIMIT == products_module.DEFAULT_LIMIT
    assert readonly_mcp.MAX_SKUS == assistant_diagnosis.MAX_SKUS
    assert readonly_mcp.MAX_ISSUES == assistant_diagnosis.MAX_ISSUES
    assert readonly_mcp.VALID_ISSUE_STATUSES == evidence_review.VALID_ISSUE_STATUSES
    assert readonly_mcp.VALID_ISSUE_LEVELS == (
        conflict_analysis.LEVEL_BLOCKING,
        conflict_analysis.LEVEL_WARNING,
        conflict_analysis.LEVEL_ADVISORY,
    )
    assert set(readonly_mcp.VALID_ARCHIVE_STATUSES) == set(
        products_module.VALID_STATUSES
    ) | {products_module.STATUS_ALL.upper()}


def test_forbidden_payload_keys_cover_the_upstream_set() -> None:
    assert assistant_diagnosis.FORBIDDEN_PAYLOAD_KEYS <= (
        readonly_mcp.FORBIDDEN_PAYLOAD_KEYS
    )


def test_error_codes_are_unique_and_outside_the_reserved_paragraph() -> None:
    values = list(readonly_mcp.ERROR_CODES.values())
    assert len(values) == len(set(values))
    assert readonly_mcp.ERROR_CODES["PARSE_ERROR"] == -32700
    assert readonly_mcp.ERROR_CODES["INVALID_REQUEST"] == -32600
    assert readonly_mcp.ERROR_CODES["METHOD_NOT_FOUND"] == -32601
    assert readonly_mcp.ERROR_CODES["INVALID_PARAMS"] == -32602
    assert readonly_mcp.ERROR_CODES["INTERNAL_ERROR"] == -32603
    for name, value in readonly_mcp.ERROR_CODES.items():
        if name in {
            "PARSE_ERROR",
            "INVALID_REQUEST",
            "METHOD_NOT_FOUND",
            "INVALID_PARAMS",
            "INTERNAL_ERROR",
        }:
            continue
        assert -32099 <= value <= -32000, (name, value)
    assert set(readonly_mcp.UPSTREAM_ERROR_MAP.values()) <= set(readonly_mcp.ERROR_CODES)


def test_guarantees_pin_the_boundaries() -> None:
    guarantees = readonly_mcp.guarantees()
    assert guarantees["read_only"] is True
    assert guarantees["writes"] == 0
    assert guarantees["exposed_tool_count"] == 3
    assert guarantees["exposes_only_three_tools"] is True
    assert guarantees["no_write_tools"] is True
    assert guarantees["no_generic_query_entry"] is True
    assert guarantees["no_statement_entry"] is True
    assert guarantees["no_file_entry"] is True
    assert guarantees["no_network_entry"] is True
    assert guarantees["no_external_calls"] is True
    assert guarantees["binds_local_stdio_only"] is True
    assert guarantees["identity_rechecked_per_call"] is True
    assert guarantees["scope_rechecked_per_call"] is True
    assert guarantees["scope_bound_at_handshake"] is True
    assert guarantees["out_of_scope_is_refused_not_empty"] is True
    assert guarantees["no_local_paths_in_payload"] is True
    assert guarantees["no_credentials_in_payload"] is True
    assert guarantees["no_unrelated_material_in_payload"] is True
    assert guarantees["disabled_by_default"] is True
    assert guarantees["core_application_unaffected_when_disabled"] is True
    for key in (
        "may_change_price",
        "may_confirm_facts",
        "may_approve",
        "may_export",
        "may_download",
        "may_publish",
        "may_delete",
        "may_reset",
    ):
        assert guarantees[key] is False, key


def test_tool_catalogue_is_read_only_and_closed() -> None:
    for item in readonly_mcp.tool_catalogue():
        schema = item["inputSchema"]
        assert schema["additionalProperties"] is False
        assert schema["type"] == "object"
    names = {item["name"] for item in readonly_mcp.tool_catalogue()}
    assert names.isdisjoint(WRITE_TOOL_INTENTS)
    assert names.isdisjoint(GENERIC_QUERY_INTENTS)


# --- 停用 ---------------------------------------------------------------


def test_service_is_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(readonly_mcp.ENABLED_ENV, raising=False)
    assert readonly_mcp.service_enabled() is False
    monkeypatch.setenv(readonly_mcp.ENABLED_ENV, "1")
    assert readonly_mcp.service_enabled() is True


def test_disabled_service_refuses_every_request(world: World) -> None:
    client = LocalProtocolClient(world.readers, enabled=False)
    assert error_name(client.handshake()) == "SERVICE_DISABLED"
    assert error_name(client.list_tools()) == "SERVICE_DISABLED"
    assert error_name(client.call("search_products", {})) == "SERVICE_DISABLED"
    assert world.snapshot() == build_world().snapshot()


# --- 验收演练（AC4） ----------------------------------------------------


def test_local_client_enumerates_reads_and_probes_boundaries(world: World) -> None:
    before = world.snapshot()
    client = LocalProtocolClient(world.readers)

    handshake = client.handshake()
    assert handshake["result"]["protocolVersion"] == readonly_mcp.PROTOCOL_VERSION
    assert handshake["result"]["serverInfo"]["name"] == readonly_mcp.SERVER_NAME
    assert handshake["result"]["scope_id"] == SCOPE_ID

    tools = client.list_tools()["result"]["tools"]
    assert [item["name"] for item in tools] == list(readonly_mcp.EXPOSED_TOOLS)

    search = client.call("search_products", {"query": "通勤"})
    assert search["result"]["isError"] is False
    search_payload = payload_of(search)
    assert set(search_payload) == SEARCH_KEYS
    assert [item["product_id"] for item in search_payload["items"]] == [
        PENDING_PRODUCT_ID
    ]

    detail = client.call("get_product_detail", {"product_id": PENDING_PRODUCT_ID})
    detail_payload = payload_of(detail)
    assert set(detail_payload) == DETAIL_KEYS
    assert detail_payload["product_id"] == PENDING_PRODUCT_ID
    assert detail_payload["sku_total"] == 2
    assert [item["sku_id"] for item in detail_payload["skus"]] == [
        "sku-blue-large",
        "sku-black-small",
    ]

    issues = client.call("get_product_issues", {"product_id": PENDING_PRODUCT_ID})
    issues_payload = payload_of(issues)
    assert issues_payload["total"] == 3
    assert issues_payload["blocking_open_count"] == 1
    blocking = [item for item in issues_payload["items"] if item["blocking"]]
    assert blocking[0]["rule"] == "PRICE_REQUIRED"
    assert blocking[0]["related_sku_ids"] == ["sku-blue-large"]

    # 越界：另一个范围的商品必须明确拒绝，而不是返回空结果。
    cross_scope = client.call("get_product_detail", {"product_id": OTHER_SCOPE_PRODUCT_ID})
    assert error_name(cross_scope) == "RESOURCE_NOT_FOUND"
    cross_issues = client.call("get_product_issues", {"product_id": OTHER_SCOPE_PRODUCT_ID})
    assert error_name(cross_issues) == "RESOURCE_NOT_FOUND"

    # 未知操作：未知方法与未知工具都被拒绝。
    assert error_name(client.request("resources/list")) == "METHOD_NOT_FOUND"
    assert error_name(client.request("prompts/get", {})) == "METHOD_NOT_FOUND"
    assert error_name(client.call("run_sql", {"statement": "SELECT 1"})) == "TOOL_FORBIDDEN"
    assert error_name(client.call("query", {"sql": "SELECT 1"})) == "TOOL_FORBIDDEN"

    # 写意图：一律拒绝，且不出现在工具清单里。
    for intent in WRITE_TOOL_INTENTS:
        response = client.call(intent, {"product_id": PENDING_PRODUCT_ID})
        assert error_name(response) == "TOOL_FORBIDDEN", intent

    # 业务状态没有任何变化，也没有任何写入调用。
    assert world.snapshot() == before
    assert world.review.writes == []
    assert world.products.rows == build_world().products.rows


def test_notifications_produce_no_response(world: World) -> None:
    client = ready_client(world)
    assert client.notify("notifications/initialized") == []
    assert world.review.writes == []


# --- 身份与范围 ---------------------------------------------------------


def test_missing_token_is_refused(world: World) -> None:
    client = LocalProtocolClient(world.readers, token="")
    assert error_name(client.handshake()) == "UNAUTHENTICATED"
    assert world.sessions.calls == []


def test_unknown_token_is_refused(world: World) -> None:
    client = LocalProtocolClient(world.readers, token="not-a-real-token")
    assert error_name(client.handshake()) == "UNAUTHENTICATED"


def test_expired_session_is_refused_mid_conversation(world: World) -> None:
    client = ready_client(world)
    assert "result" in client.call("search_products", {})
    world.sessions.records.pop(SESSION_DIGEST)
    assert error_name(client.call("search_products", {})) == "UNAUTHENTICATED"
    assert error_name(client.list_tools()) == "UNAUTHENTICATED"
    assert world.review.writes == []


def test_non_admin_session_is_refused(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LISTAI_ADMIN_USERNAME", ADMIN_USERNAME)
    monkeypatch.setenv("LISTAI_ADMIN_PASSWORD_SALT", "salt")
    monkeypatch.setenv("LISTAI_ADMIN_PASSWORD_HASH", "hash")
    world.sessions.records[SESSION_DIGEST] = "someone-else"
    client = LocalProtocolClient(world.readers)
    assert error_name(client.handshake()) == "UNAUTHENTICATED"


def test_session_store_failure_is_refused(world: World) -> None:
    def _boom(_digest: str) -> Any:
        raise RuntimeError("session storage down")

    world.readers.load_session = _boom
    client = LocalProtocolClient(world.readers)
    assert error_name(client.handshake()) == "SESSION_STORE_UNAVAILABLE"


def test_unknown_scope_is_refused(world: World) -> None:
    client = LocalProtocolClient(world.readers, scope_id="demo-missing")
    assert error_name(client.handshake()) == "SCOPE_NOT_FOUND"


def test_scope_cannot_be_overridden_per_call(world: World) -> None:
    client = ready_client(world)
    response = client.call(
        "search_products", {"scope_id": OTHER_SCOPE, "query": "通勤"}
    )
    assert error_name(response) == "INVALID_PARAMS"
    response = client.request(
        "tools/call",
        {"name": "search_products", "arguments": {}, "scope_id": OTHER_SCOPE},
    )
    assert error_name(response) == "INVALID_PARAMS"
    # 握手绑定的范围没有被改写：仍然只能读到本范围。
    payload = payload_of(client.call("search_products", {"query": "通勤"}))
    assert [item["product_id"] for item in payload["items"]] == [PENDING_PRODUCT_ID]


def test_scope_is_rechecked_per_call(world: World) -> None:
    client = ready_client(world)
    world.scopes.scope_ids = (OTHER_SCOPE,)
    assert error_name(client.call("search_products", {})) == "SCOPE_NOT_FOUND"


def test_tools_require_a_handshake(world: World) -> None:
    client = LocalProtocolClient(world.readers)
    assert error_name(client.list_tools()) == "NOT_INITIALIZED"
    assert error_name(client.call("search_products", {})) == "NOT_INITIALIZED"


def test_environment_injection_is_accepted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(readonly_mcp.SESSION_TOKEN_ENV, SESSION_TOKEN)
    monkeypatch.setenv(readonly_mcp.SCOPE_ENV, SCOPE_ID)
    client = LocalProtocolClient(world.readers)
    response = client.request("initialize", {"protocolVersion": "2025-06-18"})
    assert response["result"]["scope_id"] == SCOPE_ID


# --- 参数、条数与分页 ---------------------------------------------------


def test_unknown_arguments_are_refused(world: World) -> None:
    client = ready_client(world)
    assert error_name(client.call("search_products", {"sql": "SELECT 1"})) == "INVALID_PARAMS"
    assert error_name(client.call("search_products", {"session_token": "x"})) == "INVALID_PARAMS"
    assert error_name(
        client.call("get_product_detail", {"product_id": PENDING_PRODUCT_ID, "limit": 1})
    ) == "INVALID_PARAMS"
    assert error_name(
        client.call("get_product_issues", {"product_id": PENDING_PRODUCT_ID, "cursor": "x"})
    ) == "INVALID_PARAMS"


def test_argument_types_and_ranges_are_refused(world: World) -> None:
    client = ready_client(world)
    assert error_name(client.call("search_products", {"limit": 0})) == "INVALID_PARAMS"
    assert error_name(client.call("search_products", {"limit": 51})) == "INVALID_PARAMS"
    assert error_name(client.call("search_products", {"limit": True})) == "INVALID_PARAMS"
    assert error_name(client.call("search_products", {"limit": "10"})) == "INVALID_PARAMS"
    assert error_name(client.call("search_products", {"query": 12})) == "INVALID_PARAMS"
    assert error_name(client.call("search_products", {"query": "x" * 201})) == "INVALID_PARAMS"
    assert error_name(client.call("search_products", {"archive_status": "NOPE"})) == "INVALID_PARAMS"
    assert error_name(client.call("search_products", {"cursor": "not-a-cursor"})) == "INVALID_PARAMS"
    assert error_name(client.call("get_product_detail", {})) == "INVALID_PARAMS"
    assert error_name(
        client.call("get_product_detail", {"product_id": "prd/../etc"})
    ) == "INVALID_PARAMS"
    assert error_name(
        client.call("get_product_issues", {"product_id": PENDING_PRODUCT_ID, "level": "nope"})
    ) == "INVALID_PARAMS"
    assert error_name(
        client.call("get_product_issues", {"product_id": PENDING_PRODUCT_ID, "status": "nope"})
    ) == "INVALID_PARAMS"


def test_result_count_and_pagination_are_bounded(world: World) -> None:
    client = ready_client(world)
    page = payload_of(client.call("search_products", {"limit": 1}))
    assert page["limit"] == 1
    assert len(page["items"]) <= 1
    assert page["next_cursor"]
    second = payload_of(
        client.call("search_products", {"limit": 1, "cursor": page["next_cursor"]})
    )
    assert [item["product_id"] for item in second["items"]] == [READY_PRODUCT_ID]
    assert second["next_cursor"] is None
    # 已归档商品默认不出现在检索结果里。
    everything = payload_of(client.call("search_products", {"limit": 50}))
    assert "prd-bg-003" not in [item["product_id"] for item in everything["items"]]
    archived = payload_of(
        client.call("search_products", {"archive_status": "ARCHIVED", "limit": 50})
    )
    assert [item["product_id"] for item in archived["items"]] == ["prd-bg-003"]


def test_issue_filters_are_applied(world: World) -> None:
    client = ready_client(world)
    blocking = payload_of(
        client.call(
            "get_product_issues", {"product_id": PENDING_PRODUCT_ID, "level": "blocking"}
        )
    )
    assert blocking["total"] == 1
    assert blocking["items"][0]["rule"] == "PRICE_REQUIRED"
    waiting = payload_of(
        client.call(
            "get_product_issues", {"product_id": PENDING_PRODUCT_ID, "status": "WAITING"}
        )
    )
    assert waiting["total"] == 1
    assert waiting["items"][0]["code"] == "WEIGHT_DIFFERS"
    # 筛选条件只影响本次读取，不改变任何业务状态。
    assert world.review.writes == []


def test_reader_failure_does_not_leak_product_facts(world: World) -> None:
    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("product storage down at /data/private")

    client = ready_client(world)
    world.readers.call_read_tool = _boom
    response = client.call("search_products", {})
    assert error_name(response) == "READER_UNAVAILABLE"
    assert "storage down" not in json.dumps(response, ensure_ascii=False)
    assert "/data/private" not in json.dumps(response, ensure_ascii=False)


def test_malformed_messages_are_refused(world: World) -> None:
    client = LocalProtocolClient(world.readers)
    parse_error = client.send_raw("{not json")
    assert parse_error[0]["error"]["data"]["code"] == "PARSE_ERROR"
    invalid = client.send_raw(json.dumps({"jsonrpc": "1.0", "id": 1, "method": "tools/list"}))
    assert invalid[0]["error"]["data"]["code"] == "INVALID_REQUEST"
    missing_method = client.send_raw(json.dumps({"jsonrpc": "2.0", "id": 2}))
    assert missing_method[0]["error"]["data"]["code"] == "INVALID_REQUEST"
    bad_params = client.send_raw(
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": []})
    )
    assert bad_params[0]["error"]["data"]["code"] == "INVALID_PARAMS"
    oversized = client.send_raw(json.dumps({"jsonrpc": "2.0", "id": 4, "method": "x" * 70000}))
    assert oversized[0]["error"]["data"]["code"] == "INVALID_REQUEST"


def test_handshake_rejects_undeclared_params(world: World) -> None:
    client = LocalProtocolClient(world.readers)
    assert error_name(client.handshake(extra="x")) == "INVALID_PARAMS"
    assert error_name(client.handshake(session_token=123)) == "INVALID_PARAMS"
    assert error_name(client.handshake(scope_id=123)) == "INVALID_PARAMS"


def test_re_handshake_rebinds_the_scope(world: World) -> None:
    """重新握手可以换范围，但每次换范围都要重新通过范围校验。"""
    client = ready_client(world)
    rebound = client.handshake(scope_id=OTHER_SCOPE)
    assert rebound["result"]["scope_id"] == OTHER_SCOPE
    payload = payload_of(client.call("search_products", {"query": "通勤"}))
    assert [item["product_id"] for item in payload["items"]] == [
        OTHER_SCOPE_PRODUCT_ID
    ]
    # 换回本范围后，跨范围的商品依然被拒绝。
    client.handshake(scope_id=SCOPE_ID)
    assert error_name(
        client.call("get_product_detail", {"product_id": OTHER_SCOPE_PRODUCT_ID})
    ) == "RESOURCE_NOT_FOUND"


def test_reader_returning_an_unexpected_shape_is_refused(world: World) -> None:
    """读取来源返回的不是结果对象时必须拒绝，不能当成「没有匹配」。"""
    client = ready_client(world)
    original_read = world.readers.call_read_tool
    world.readers.call_read_tool = lambda *_args, **_kwargs: {"items": []}
    assert error_name(client.call("search_products", {})) == "READER_UNAVAILABLE"
    world.readers.call_read_tool = original_read
    world.readers.call_diagnosis_tool = lambda *_args, **_kwargs: {"items": []}
    assert error_name(
        client.call("get_product_issues", {"product_id": PENDING_PRODUCT_ID})
    ) == "READER_UNAVAILABLE"


# --- 响应脱敏 -----------------------------------------------------------


def test_payload_has_no_paths_credentials_or_unrelated_material(world: World) -> None:
    client = ready_client(world)
    responses = [
        client.call("search_products", {"query": "双肩包", "limit": 50}),
        client.call("get_product_detail", {"product_id": PENDING_PRODUCT_ID}),
        client.call("get_product_issues", {"product_id": PENDING_PRODUCT_ID}),
    ]
    for response in responses:
        serialized = json.dumps(response, ensure_ascii=False)
        assert SESSION_TOKEN not in serialized
        assert SESSION_DIGEST not in serialized
        assert "should-never-appear" not in serialized
        assert "/data/private" not in serialized
        assert "private/quotes" not in serialized
        keys = {key.lower() for key in all_keys(response)}
        assert keys.isdisjoint(readonly_mcp.FORBIDDEN_PAYLOAD_KEYS)
        for text in all_strings(response):
            assert not readonly_mcp._looks_like_path(text), text

    detail = payload_of(responses[1])
    for sku in detail["skus"]:
        assert set(sku) == SKU_KEYS
    issues = payload_of(responses[2])
    for item in issues["items"]:
        assert set(item) == ISSUE_ITEM_KEYS


def test_path_like_values_are_dropped_from_projected_fields(world: World) -> None:
    client = ready_client(world)
    detail = payload_of(client.call("get_product_detail", {"product_id": PENDING_PRODUCT_ID}))
    by_sku = {item["sku_id"]: item for item in detail["skus"]}
    assert by_sku["sku-black-small"]["internal_code"] is None
    assert by_sku["sku-blue-large"]["internal_code"] == "BG-BLU-L"


def test_scrub_gate_drops_credentials_and_paths() -> None:
    scrubbed = readonly_mcp._scrub(
        {
            "keep": "保留",
            "token": "secret-value",
            "storage_key": "private/a.xlsx",
            "nested": {
                "authorization": "Bearer x",
                "note": "/data/private/a.png",
                "safe": 1,
            },
            "items": [{"disk_path": "/data/private/b.png", "value": "ok"}],
            "next_cursor": "abc123",
        }
    )
    assert scrubbed["keep"] == "保留"
    assert "token" not in scrubbed
    assert "storage_key" not in scrubbed
    assert "authorization" not in scrubbed["nested"]
    assert scrubbed["nested"]["note"] is None
    assert scrubbed["nested"]["safe"] == 1
    assert "disk_path" not in scrubbed["items"][0]
    assert scrubbed["items"][0]["value"] == "ok"
    assert scrubbed["next_cursor"] == "abc123"


def test_error_bodies_never_leak_business_facts(world: World) -> None:
    client = ready_client(world)
    response = client.call("get_product_detail", {"product_id": OTHER_SCOPE_PRODUCT_ID})
    serialized = json.dumps(response, ensure_ascii=False)
    assert "通勤双肩包" not in serialized
    assert "BG-2026-001" not in serialized
    assert response["error"]["data"]["code"] == "RESOURCE_NOT_FOUND"
