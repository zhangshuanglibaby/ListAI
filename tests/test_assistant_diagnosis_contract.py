"""#39 用业务证据解释商品阻断原因的接口契约测试（不需要 Docker）。

本模块是纯只读面：没有存储、没有迁移、没有连接。全部读取来源都用最小替身注入，
结论只来自本次真实读取，不联网、不调用付费模型、不写任何文件。

本文件同时钉住六条边界：

- **零写入**：模块源码里没有任何写入口、落库入口与外呼入口；工具白名单只有五类
  只读查询，替身只记录读取调用；
- **来源分列**：商品事实只来自业务服务；平台 ``Price`` 留空默认 0.00 是平台行为，
  企业 ``PRICE_REQUIRED`` 是内部要求，两者来源类型不同，任何时候都不互相冒充；
- **缺项点名**：依据缺失时在 ``gaps`` 里写明缺哪一项，并且不用知识片段代替真实
  商品事实；关键依据缺失时整条回答拒答；
- **证据受控**：证据卡片只给获准摘录与受控定位，磁盘路径与私有存储键一律剔除；
  跨范围请求直接拒绝，不返回任何证据；
- **动态回答**：每一次解释都重新读取真实状态，补价后重问会得到不同结论；
- **顺序无关**：等效工具的调用顺序只影响 ``tool_calls`` 的排列，不影响结论。

验收演练（AC4）：蓝色大号缺价、补价后重问、引用不足、证据跨范围。
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

import app.assistant_diagnosis as assistant_diagnosis
import app.main as main
from app import (
    assistant,
    assistant_proposals,
    listing_prices,
    products as products_module,
)
from test_image_contract import (  # 复用 #10 的假存储与登录夹具
    ALLOWED_ORIGIN,
    Admin,
    admin,  # noqa: F401  pytest 夹具
    fake_assets,  # noqa: F401  pytest 夹具
    fake_images,  # noqa: F401  pytest 夹具
    fake_products,  # noqa: F401  pytest 夹具
    fake_skus,  # noqa: F401  pytest 夹具
    private_root,  # noqa: F401  pytest 夹具
)

DIAGNOSIS_PATH = "/api/v1/assistant/diagnoses"

SCOPE_ID = "normal"
OTHER_SCOPE = "other"
PRODUCT_ID = "prd-bg-001"
SUPPLIER_NO = "BG-2026-001"
LISTING_ID = "lst-bg-001"
TASK_ID = "tsk-bg-001"
THREAD_ID = "thr-bg-001"

SKU_BLUE_LARGE = "sku-blue-large"
SKU_BLACK_SMALL = "sku-black-small"

MODULE_PATH = Path(assistant_diagnosis.__file__).resolve()

# 源码层面钉住：诊断模块不联网、不落文件、不落库、不改写任何历史。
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
)
# 诊断面只读：不得导入任何写入口模块。
FORBIDDEN_SOURCE_IMPORTS = (
    "assistant_proposals",
    "batch_processing",
    "draft_csv",
    "verified_download",
    "local_preview",
    "human_resume",
    "import_confirm",
    "mapping",
    "extractions",
    "worker",
    "sqlalchemy",
)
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

READER_NAMES = (
    "read_product",
    "read_supplier_products",
    "read_skus",
    "read_issues",
    "read_evidence",
    "read_task",
    "read_price_state",
    "read_review_state",
    "read_rule_chunks",
)


# --- 替身 ---------------------------------------------------------------


@dataclass
class PriceRow:
    """#26/#27 的变体美元售价记录：金额与人工确认决定分列。"""

    sku_id: str
    price: str | None = None
    currency: str = "USD"
    confirmed_by: str | None = "admin"
    confirmed_at: datetime | None = field(
        default_factory=lambda: datetime(2027, 1, 1, tzinfo=timezone.utc)
    )
    confirmed_revision: int | None = 1
    revision: int = 1


@dataclass
class Chunk:
    """一条可检索的知识片段；字段与 #34 的 RetrievalRow 对应。"""

    chunk_id: str
    document_id: str
    version_id: str
    chunk_index: int
    parent_section: str
    content: str
    language: str
    source_type: str
    source_url: str | None
    rule_number: str | None
    term: str | None
    document_title: str
    version_label: str
    scope_id: str = SCOPE_ID


PLATFORM_CHUNK = Chunk(
    chunk_id="chk-platform-price",
    document_id="doc-shopify-csv",
    version_id="ver-shopify-2026-11",
    chunk_index=3,
    parent_section="Price 字段",
    content=(
        "## Price 字段\n"
        "| 字段 | 留空时的默认值 |\n"
        "| --- | --- |\n"
        "| Price | 0.00 | 留空时按平台默认值处理 |\n"
    ),
    language="zh",
    source_type="platform_snapshot",
    source_url=None,
    rule_number=None,
    term=None,
    document_title="Shopify CSV 字段说明（本地快照）",
    version_label="2026-11",
)

ENTERPRISE_CHUNK = Chunk(
    chunk_id="chk-enterprise-price",
    document_id="doc-enterprise-spec",
    version_id="ver-enterprise-v1",
    chunk_index=1,
    parent_section="放行规则",
    content=(
        "PRICE_REQUIRED：每个变体必须有人工确认的有效美元售价；"
        "不以人民币进价替代，不以空值默认零。"
    ),
    language="zh",
    source_type="enterprise_spec",
    source_url=None,
    rule_number="PRICE_REQUIRED",
    term=None,
    document_title="模拟企业规范（本地）",
    version_label="v1",
)

VARIANTS: list[dict[str, Any]] = [
    {
        "sku_id": SKU_BLUE_LARGE,
        "options": [
            {"name": "Color", "value": "蓝色"},
            {"name": "Size", "value": "大号"},
        ],
    },
    {
        "sku_id": SKU_BLACK_SMALL,
        "options": [
            {"name": "Color", "value": "黑色"},
            {"name": "Size", "value": "小号"},
        ],
    },
]

SKU_ROWS: list[dict[str, Any]] = [
    {
        "sku_id": SKU_BLUE_LARGE,
        "internal_code": "BG-BLU-L",
        "options": VARIANTS[0]["options"],
    },
    {
        "sku_id": SKU_BLACK_SMALL,
        "internal_code": "BG-BLK-S",
        "options": VARIANTS[1]["options"],
    },
]

ISSUE_ITEMS: list[dict[str, Any]] = [
    {
        "issue_key": "price:sku-blue-large",
        "rule": "PRICE_REQUIRED",
        "category": "price",
        "category_label": "售价",
        "level": "blocking",
        "level_label": "阻断",
        "blocking": True,
        "code": "PRICE_MISSING",
        "status": "OPEN",
        "status_label": "待处理",
        "resolved": False,
        "reason": "",
        "issue_reason": "该变体没有人工确认的美元售价",
        "remediation": "补齐并人工确认美元售价后重新核验",
        "candidate_ids": [],
        "related_sku_ids": [SKU_BLUE_LARGE],
        "thread_id": THREAD_ID,
        "occurrence": 1,
        "locate": {"sheet": "报价表", "row": 3},
    }
]

EVIDENCE_BODY: dict[str, Any] = {
    "thread_id": THREAD_ID,
    "columns": {
        "evidence": [
            {
                "evidence_id": "evd-1",
                "candidate_id": "cand-1",
                "role": "focus",
                "source_kind": "supplier_sheet",
                "asset_id": "ast-1",
                "image_id": None,
                "locator": {
                    "sheet": "报价表",
                    "row": 3,
                    # 磁盘路径必须被剔除，只保留受控定位。
                    "note": "/data/private/imports/quote.xlsx",
                },
                "region": None,
                "region_available": False,
                "quote": "蓝色大号：暂无美元售价",
                "verified": True,
                # 下面两个键永远不能出现在响应里。
                "disk_path": "/data/private/imports/quote.xlsx",
                "storage_key": "0123456789abcdef",
            }
        ]
    },
    "facts": [],
}

TASK_ROW: dict[str, Any] = {
    "task_id": TASK_ID,
    "product_id": PRODUCT_ID,
    "operation": "profile_check",
    "status": "WAITING_HUMAN",
    "attempt": 1,
    "max_attempts": 3,
    "retryable": False,
    "failure_category": None,
}


class FakeSources:
    """九个只读来源的最小替身；只记录读取调用，没有任何写入方法。"""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.price_rows: list[PriceRow] = [
            PriceRow(SKU_BLUE_LARGE, None, confirmed_by=None, confirmed_at=None, confirmed_revision=None),
            PriceRow(SKU_BLACK_SMALL, "38.00"),
        ]
        self.chunks: list[Chunk] = [PLATFORM_CHUNK, ENTERPRISE_CHUNK]
        self.evidence_body: dict[str, Any] | None = EVIDENCE_BODY
        self.issue_items: list[dict[str, Any]] = [dict(item) for item in ISSUE_ITEMS]
        self.supplier_rows: list[dict[str, Any]] = [
            {
                "supplier_product_id": "spd-1",
                "supplier_id": "sup-1",
                "product_id": PRODUCT_ID,
                "supplier_product_no": SUPPLIER_NO,
            }
        ]
        self.product_row: dict[str, Any] | None = {
            "product_id": PRODUCT_ID,
            "name": "双肩背包",
            "internal_code": "BG-2026-001",
            "archive_status": "READY",
            "revision": 4,
        }
        self.raise_on: str | None = None

    # --- 读取来源 ---

    def _guard(self, name: str) -> None:
        self.calls.append(name)
        if self.raise_on == name:
            raise products_module.ProductStoreError("unavailable")

    def read_product(self, scope_id: str, product_id: str) -> dict[str, Any] | None:
        self._guard("read_product")
        if scope_id != SCOPE_ID or product_id != PRODUCT_ID:
            return None
        return dict(self.product_row) if self.product_row else None

    def read_supplier_products(
        self, scope_id: str, product_id: str | None = None
    ) -> list[dict[str, Any]]:
        self._guard("read_supplier_products")
        if scope_id != SCOPE_ID:
            return []
        return [
            dict(row)
            for row in self.supplier_rows
            if product_id is None or row["product_id"] == product_id
        ]

    def read_skus(self, scope_id: str, product_id: str) -> list[dict[str, Any]]:
        self._guard("read_skus")
        if scope_id != SCOPE_ID or product_id != PRODUCT_ID:
            return []
        return [dict(row) for row in SKU_ROWS]

    def read_issues(
        self,
        scope_id: str,
        product_id: str,
        *,
        level: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        self._guard("read_issues")
        if scope_id != SCOPE_ID or product_id != PRODUCT_ID:
            return {"items": [], "total": 0}
        items = [dict(item) for item in self.issue_items]
        if level:
            items = [item for item in items if item["level"] == level]
        if status:
            items = [item for item in items if item["status"] == status]
        return {"items": items, "total": len(items)}

    def read_evidence(
        self,
        scope_id: str,
        product_id: str,
        *,
        thread_id: str | None = None,
        issue_key: str | None = None,
        candidate_id: str | None = None,
    ) -> dict[str, Any] | None:
        self._guard("read_evidence")
        if scope_id != SCOPE_ID or product_id != PRODUCT_ID:
            return None
        if self.evidence_body is None:
            return None
        return dict(self.evidence_body)

    def read_task(self, scope_id: str, task_id: str) -> dict[str, Any] | None:
        self._guard("read_task")
        if scope_id != SCOPE_ID or task_id != TASK_ID:
            return None
        return dict(TASK_ROW)

    def read_price_state(self, scope_id: str, product_id: str) -> dict[str, Any] | None:
        self._guard("read_price_state")
        if scope_id != SCOPE_ID or product_id != PRODUCT_ID:
            return None
        return {
            "listing_id": LISTING_ID,
            "listing_revision": 3,
            "summary": listing_prices.summarize(VARIANTS, self.price_rows),
        }

    def read_review_state(
        self, scope_id: str, product_id: str, *, revision_version: int | None = None
    ) -> dict[str, Any]:
        self._guard("read_review_state")
        if scope_id != SCOPE_ID or product_id != PRODUCT_ID:
            return {}
        summary = listing_prices.summarize(VARIANTS, self.price_rows)
        complete = bool(summary["price_complete"])
        return {
            "listing_id": LISTING_ID,
            "review": {
                "revision": {"revision_id": "rev-2", "version": 2},
                "current_version": 2,
                "failed_checks": [] if complete else ["price"],
                "blocking": [] if complete else [{"finding_id": "f-1", "rule": "PRICE_REQUIRED"}],
                "price_summary": summary,
            },
            "queue": {"eligible": [], "needs_update": [], "pending_review": []},
        }

    def read_rule_chunks(
        self,
        scope_id: str,
        *,
        platform: str | None = None,
        market: str | None = None,
        category: str | None = None,
    ) -> list[Chunk]:
        self._guard("read_rule_chunks")
        if scope_id != SCOPE_ID:
            return []
        return list(self.chunks)

    def as_sources(self) -> assistant_diagnosis.Sources:
        return assistant_diagnosis.Sources(
            read_product=self.read_product,
            read_supplier_products=self.read_supplier_products,
            read_skus=self.read_skus,
            read_issues=self.read_issues,
            read_evidence=self.read_evidence,
            read_task=self.read_task,
            read_price_state=self.read_price_state,
            read_review_state=self.read_review_state,
            read_rule_chunks=self.read_rule_chunks,
        )


@pytest.fixture()
def fake() -> Iterator[FakeSources]:
    sources = FakeSources()
    assistant_diagnosis.bind_sources(sources.as_sources())
    try:
        yield sources
    finally:
        assistant_diagnosis.bind_sources(None)


def explain(fake: FakeSources, **overrides: Any) -> Any:
    payload: dict[str, Any] = {
        "scope_id": SCOPE_ID,
        "question": "为什么 BG-2026-001 不能导出",
        "supplier_product_no": SUPPLIER_NO,
    }
    payload.update(overrides)
    return assistant_diagnosis.explain_blocking(**payload)


def statements_of(body: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [item for item in body["statements"] if item["kind"] == kind]


def keys_of(payload: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(payload, dict):
        for key, value in payload.items():
            found.add(str(key).lower())
            found |= keys_of(value)
    elif isinstance(payload, list):
        for item in payload:
            found |= keys_of(item)
    return found


def texts_of(payload: Any) -> list[str]:
    found: list[str] = []
    if isinstance(payload, dict):
        for value in payload.values():
            found.extend(texts_of(value))
    elif isinstance(payload, list):
        for item in payload:
            found.extend(texts_of(item))
    elif isinstance(payload, str):
        found.append(payload)
    return found


# --- 路由、源码与工具面 -------------------------------------------------


def test_routes_are_registered() -> None:
    paths = main.app.openapi()["paths"]
    assert DIAGNOSIS_PATH in paths
    assert "post" in paths[DIAGNOSIS_PATH]


def test_module_has_no_duplicate_top_level_names() -> None:
    names: list[str] = []
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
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
    assert duplicates == [], f"顶层重名：{duplicates}"


def test_module_never_writes_or_reaches_outside() -> None:
    source = MODULE_PATH.read_text(encoding="utf-8")
    for token in FORBIDDEN_SOURCE_TOKENS:
        assert token not in source, f"诊断模块不应出现 {token}"

    # 按语法树判定导入与属性访问：模块 docstring 里提到别的模块不算调用。
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    attributes = {
        node.value.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
    }
    for name in FORBIDDEN_SOURCE_IMPORTS:
        assert name not in imported, f"诊断模块不应导入 {name}"
        assert name not in attributes, f"诊断模块不应调用 {name}"


def test_module_exposes_only_read_sources() -> None:
    fields = set(assistant_diagnosis.Sources.__dataclass_fields__)
    assert fields == set(READER_NAMES)
    for name in fields:
        assert name.startswith("read_"), name
    # 模块没有任何存储绑定入口。
    assert not hasattr(assistant_diagnosis, "bind_store")
    assert not hasattr(assistant_diagnosis, "SCHEMA_STATEMENTS")


def test_tool_whitelist_is_read_only_and_a_superset_of_upstream() -> None:
    assert assistant_diagnosis.ALLOWED_TOOLS == (
        "list_product_issues",
        "get_product_evidence",
        "get_task_status",
        "check_generation_readiness",
        "search_platform_rules",
    )
    for name in assistant_diagnosis.ALLOWED_TOOLS:
        assert name not in assistant_diagnosis.FORBIDDEN_TOOLS
    for intent in WRITE_TOOL_INTENTS:
        assert intent in assistant_diagnosis.FORBIDDEN_TOOLS, intent
        assert intent not in assistant_diagnosis.ALLOWED_TOOLS
    # 沿用并扩展：#40 与 #38 的禁止集合都是本模块的子集。
    assert assistant_proposals.FORBIDDEN_TOOLS <= assistant_diagnosis.FORBIDDEN_TOOLS
    assert assistant.FORBIDDEN_TOOLS <= assistant_diagnosis.FORBIDDEN_TOOLS
    # #38 的助手工具面没有被本轮改动。
    assert set(assistant.ALLOWED_TOOLS) == {"search_products", "get_product_detail"}
    for name in assistant_diagnosis.ALLOWED_TOOLS:
        assert name not in assistant.ALLOWED_TOOLS


def test_guarantees_pin_the_boundaries() -> None:
    guarantees = assistant_diagnosis._guarantees()
    assert guarantees["read_only"] is True
    assert guarantees["writes"] == 0
    assert guarantees["human_only"] is True
    assert guarantees["auto_confirm"] is False
    assert guarantees["auto_approve"] is False
    assert guarantees["auto_export"] is False
    assert guarantees["assistant_may_change_price"] is False
    assert guarantees["assistant_may_confirm_facts"] is False
    assert guarantees["assistant_may_approve"] is False
    assert guarantees["assistant_may_export"] is False
    assert guarantees["assistant_may_download"] is False
    assert guarantees["assistant_may_publish"] is False
    assert guarantees["assistant_may_delete"] is False
    assert guarantees["assistant_may_reset"] is False
    assert guarantees["knowledge_never_substitutes_product_fact"] is True
    assert guarantees["internal_requirement_never_presented_as_platform_rule"] is True
    assert guarantees["platform_default_is_not_internal_requirement"] is True
    assert guarantees["missing_basis_is_named"] is True
    assert guarantees["evidence_never_leaves_scope"] is True
    assert guarantees["no_disk_paths_in_evidence"] is True
    assert guarantees["tool_order_does_not_change_conclusion"] is True
    assert guarantees["answer_reads_live_state"] is True


# --- 身份核实 -----------------------------------------------------------


def test_same_number_from_two_suppliers_must_be_clarified_first(fake: FakeSources) -> None:
    fake.supplier_rows.append(
        {
            "supplier_product_id": "spd-2",
            "supplier_id": "sup-2",
            "product_id": "prd-other",
            "supplier_product_no": SUPPLIER_NO,
        }
    )
    outcome = explain(fake)
    assert outcome.status_code == 200
    body = outcome.body
    assert body["code"] == assistant_diagnosis.IDENTITY_AMBIGUOUS_CODE
    assert body["status"] == assistant_diagnosis.STATUS_CLARIFY
    assert sorted(body["supplier_ids"]) == ["sup-1", "sup-2"]
    assert body["statements"] == []
    assert body["evidence"] == []
    assert body["cards"][0]["card_type"] == assistant_diagnosis.CARD_IDENTITY_CLARIFICATION
    # 澄清之前不读任何业务事实。
    assert "read_price_state" not in fake.calls
    assert "read_evidence" not in fake.calls


def test_unknown_number_is_not_found(fake: FakeSources) -> None:
    outcome = explain(fake, supplier_product_no="BG-9999-999")
    assert outcome.status_code == 404
    assert outcome.body["code"] == assistant_diagnosis.IDENTITY_NOT_FOUND_CODE
    assert outcome.body["evidence"] == []


def test_identity_requires_a_locator(fake: FakeSources) -> None:
    outcome = assistant_diagnosis.explain_blocking(
        scope_id=SCOPE_ID, question="为什么不能导出"
    )
    assert outcome.status_code == 400
    assert outcome.body["code"] == assistant_diagnosis.IDENTITY_REQUIRED_CODE


# --- 验收一：蓝色大号缺价 -----------------------------------------------


def test_missing_price_names_the_record_the_sku_and_the_rule(fake: FakeSources) -> None:
    outcome = explain(fake)
    assert outcome.status_code == 200, outcome.body
    body = outcome.body
    assert body["status"] == assistant_diagnosis.STATUS_EXPLAINED
    assert body["writes"] == 0
    assert body["identity"]["product_id"] == PRODUCT_ID
    assert body["identity"]["supplier_product_no"] == SUPPLIER_NO

    assert body["affected_sku_ids"] == [SKU_BLUE_LARGE]
    facts = statements_of(body, assistant_diagnosis.KIND_PRODUCT_FACT)
    assert facts, body["statements"]
    price_fact = next(
        item for item in facts if item["statement_id"] == "product-price-records"
    )
    assert price_fact["source_type"] == assistant_diagnosis.SOURCE_BUSINESS_SERVICE
    assert "蓝色" in price_fact["text"] and "大号" in price_fact["text"]
    assert price_fact["basis"]["records"][0]["price"] is None
    assert price_fact["basis"]["records"][0]["price_confirmed"] is False

    rules = {item["rule"] for item in body["blocking"]}
    assert "PRICE_REQUIRED" in rules
    price_block = next(item for item in body["blocking"] if item["rule"] == "PRICE_REQUIRED")
    assert price_block["rule_source_kind"] == "enterprise"
    assert price_block["affected_sku_ids"] == [SKU_BLUE_LARGE]
    assert price_block["manual_entry"]["entry"]

    assert body["manual_entries"], "阻断项必须回指人工修复入口"
    assert all(entry["entry"] for entry in body["manual_entries"])


def test_platform_behavior_and_enterprise_requirement_are_kept_apart(
    fake: FakeSources,
) -> None:
    body = explain(fake).body
    platform = statements_of(body, assistant_diagnosis.KIND_PLATFORM_BEHAVIOR)
    enterprise = statements_of(body, assistant_diagnosis.KIND_ENTERPRISE_REQUIREMENT)
    assert len(platform) == 1 and len(enterprise) == 1

    assert platform[0]["source_type"] == assistant_diagnosis.SOURCE_PLATFORM_SNAPSHOT
    assert "平台" in platform[0]["source_label"]
    citation = platform[0]["basis"]["citations"][0]
    assert citation["document_title"]
    assert citation["version_label"]
    assert citation["parent_section"]
    assert "| Price | 0.00 |" in citation["quote"]
    assert citation["source_type"] == "platform_snapshot"

    assert enterprise[0]["source_type"] == assistant_diagnosis.SOURCE_ENTERPRISE_SPEC
    assert enterprise[0]["basis"]["rule_catalogue"]["source_kind"] == "enterprise"
    assert enterprise[0]["basis"]["rule_catalogue"]["version"]
    assert "内部要求" in enterprise[0]["text"]
    assert "不是平台强制要求" in enterprise[0]["text"]

    # 内部要求永远不被说成平台要求，平台默认值也不被说成内部要求。
    assert "平台强制" not in platform[0]["text"]
    assert "平台要求" not in enterprise[0]["text"]
    assert platform[0]["statement_id"] != enterprise[0]["statement_id"]


def test_evidence_card_only_shows_approved_excerpts_and_controlled_locator(
    fake: FakeSources,
) -> None:
    body = explain(fake).body
    assert body["evidence"], body
    entry = body["evidence"][0]
    assert entry["quote"] == "蓝色大号：暂无美元售价"
    assert entry["locator"]["sheet"] == "报价表"
    assert entry["locator"]["row"] == 3
    # 磁盘路径样式的值被剔除，受控定位保留。
    assert entry["locator"]["note"] is None
    keys = keys_of(body)
    assert "disk_path" not in keys
    assert "storage_key" not in keys
    for text in texts_of(body):
        assert "/data/private" not in text


def test_task_status_is_read_only(fake: FakeSources) -> None:
    body = explain(fake, task_id=TASK_ID).body
    task_statements = statements_of(body, assistant_diagnosis.KIND_TASK_STATE)
    assert len(task_statements) == 1
    assert task_statements[0]["basis"]["task"]["status"] == "WAITING_HUMAN"
    assert task_statements[0]["basis"]["task"]["next_step"]
    assert body["writes"] == 0


# --- 验收二：补价后重问 -------------------------------------------------


def test_answer_changes_after_the_price_is_confirmed(fake: FakeSources) -> None:
    before = explain(fake).body
    assert before["affected_sku_ids"] == [SKU_BLUE_LARGE]

    fake.price_rows = [
        PriceRow(SKU_BLUE_LARGE, "42.00"),
        PriceRow(SKU_BLACK_SMALL, "38.00"),
    ]
    fake.issue_items = []
    after = explain(fake).body

    assert after["status"] == assistant_diagnosis.STATUS_EXPLAINED
    assert after["affected_sku_ids"] == []
    assert after["blocking"] == []
    assert after["answer_text"] != before["answer_text"]
    assert "在册变体都有人工确认的有效美元售价" in after["answer_text"]
    # 平台行为与企业要求的口径不随补价改变。
    assert statements_of(after, assistant_diagnosis.KIND_PLATFORM_BEHAVIOR)
    assert statements_of(after, assistant_diagnosis.KIND_ENTERPRISE_REQUIREMENT)


# --- 验收三：引用不足 ---------------------------------------------------


def test_missing_platform_source_refuses_and_names_the_missing_basis(
    fake: FakeSources,
) -> None:
    fake.chunks = [ENTERPRISE_CHUNK]
    outcome = explain(fake)
    assert outcome.status_code == 200
    body = outcome.body
    assert body["status"] == assistant_diagnosis.STATUS_REFUSED
    assert body["statements"] == []
    assert body["answer_text"] == assistant_diagnosis.REFUSAL_MESSAGE
    missing = {item["missing"] for item in body["gaps"]}
    assert assistant_diagnosis.MISSING_PLATFORM_PRICE_SOURCE in missing
    # 拒答时不把内部要求说成平台行为。
    assert statements_of(body, assistant_diagnosis.KIND_PLATFORM_BEHAVIOR) == []
    assert body["writes"] == 0


def test_no_visible_candidate_refuses_and_names_the_platform_basis(
    fake: FakeSources,
) -> None:
    fake.chunks = []
    body = explain(fake).body
    assert body["status"] == assistant_diagnosis.STATUS_REFUSED
    missing = {item["missing"] for item in body["gaps"]}
    assert assistant_diagnosis.MISSING_PLATFORM_PRICE_SOURCE in missing
    assert body["statements"] == []


def test_knowledge_never_substitutes_a_product_fact(fake: FakeSources) -> None:
    """没有真实售价记录时，缺的是商品事实；知识片段不能补位。"""

    def broken_price_state(scope_id: str, product_id: str) -> Any:
        fake.calls.append("read_price_state")
        return None

    sources = fake.as_sources()
    sources.read_price_state = broken_price_state
    outcome = assistant_diagnosis.explain_blocking(
        scope_id=SCOPE_ID,
        question="为什么 BG-2026-001 不能导出",
        supplier_product_no=SUPPLIER_NO,
        sources=sources,
    )
    body = outcome.body
    assert body["status"] == assistant_diagnosis.STATUS_REFUSED
    missing = {item["missing"] for item in body["gaps"]}
    assert assistant_diagnosis.MISSING_PRICE_RECORDS in missing
    # 知识片段仍在，但没有任何一条被当成商品事实。
    assert statements_of(body, assistant_diagnosis.KIND_PRODUCT_FACT) == []
    assert body["rule_snippets"], "知识片段仍可展示，只是不能代替商品事实"


# --- 验收四：证据跨范围 -------------------------------------------------


def test_cross_scope_evidence_request_is_refused(fake: FakeSources) -> None:
    result = assistant_diagnosis.call_tool(
        assistant_diagnosis.TOOL_GET_EVIDENCE,
        {"product_id": PRODUCT_ID},
        scope_id=OTHER_SCOPE,
        trace_id="trc-x",
    )
    assert result.ok is False
    assert result.permission_verdict == "denied"
    assert result.error_code == assistant_diagnosis.EVIDENCE_OUT_OF_SCOPE_CODE
    assert result.payload["evidence"] == []
    assert result.card is None


def test_cross_scope_task_request_is_refused(fake: FakeSources) -> None:
    result = assistant_diagnosis.call_tool(
        assistant_diagnosis.TOOL_TASK_STATUS,
        {"task_id": TASK_ID},
        scope_id=OTHER_SCOPE,
        trace_id="trc-x",
    )
    assert result.ok is False
    assert result.error_code == assistant_diagnosis.TASK_OUT_OF_SCOPE_CODE


def test_cross_scope_explanation_returns_no_evidence(fake: FakeSources) -> None:
    outcome = explain(fake, scope_id=OTHER_SCOPE)
    assert outcome.status_code == 404
    assert outcome.body["code"] == assistant_diagnosis.IDENTITY_NOT_FOUND_CODE
    assert outcome.body["evidence"] == []
    assert outcome.body["statements"] == []


def test_missing_evidence_names_the_gap_not_the_knowledge_base(
    fake: FakeSources,
) -> None:
    fake.evidence_body = None
    body = explain(fake).body
    missing = {item["missing"] for item in body["gaps"]}
    assert assistant_diagnosis.MISSING_EVIDENCE in missing
    assert body["evidence"] == []


# --- 零写入与顺序无关 ---------------------------------------------------


def test_every_interaction_is_a_read_and_nothing_is_written(fake: FakeSources) -> None:
    body = explain(fake, task_id=TASK_ID).body
    assert body["writes"] == 0
    assert body["guarantees"]["writes"] == 0
    assert set(fake.calls) <= set(READER_NAMES)
    assert "read_price_state" in fake.calls
    assert "read_rule_chunks" in fake.calls
    # 替身没有任何写入方法，模块也没有可调用的写入口。
    write_methods = [
        name
        for name in dir(fake)
        if not name.startswith("_")
        and name.split("_")[0] in {"write", "commit", "create", "update", "delete", "apply", "record", "insert"}
    ]
    assert write_methods == []


def test_tool_order_does_not_change_the_conclusion(fake: FakeSources) -> None:
    forward = [
        assistant_diagnosis.TOOL_GENERATION_READINESS,
        assistant_diagnosis.TOOL_LIST_ISSUES,
        assistant_diagnosis.TOOL_GET_EVIDENCE,
        assistant_diagnosis.TOOL_PLATFORM_RULES,
        assistant_diagnosis.TOOL_TASK_STATUS,
    ]
    backward = list(reversed(forward))

    first = explain(fake, task_id=TASK_ID, plan=forward).body
    second = explain(fake, task_id=TASK_ID, plan=backward).body

    assert [item["tool_name"] for item in first["tool_calls"]] == forward
    assert [item["tool_name"] for item in second["tool_calls"]] == backward
    for key in (
        "status",
        "answer_text",
        "statements",
        "blocking",
        "affected_sku_ids",
        "evidence",
        "gaps",
        "rule_snippets",
        "manual_entries",
    ):
        assert first[key] == second[key], key


# --- 工具面 -------------------------------------------------------------


def test_write_intents_only_point_to_the_manual_entry(fake: FakeSources) -> None:
    for tool_name in ("update_price", "export", "approve", "confirm_fact", "read_file"):
        result = assistant_diagnosis.call_tool(
            tool_name, {}, scope_id=SCOPE_ID, trace_id="trc-x"
        )
        assert result.ok is False
        assert result.permission_verdict == "denied"
        assert result.error_code == assistant_diagnosis.MANUAL_ENTRY_REQUIRED_CODE
        assert result.payload["manual_entry"]["entry"]
        assert result.payload["manual_entry"]["reason"]
        assert result.card is None


def test_a_forbidden_tool_in_the_plan_stops_the_explanation(fake: FakeSources) -> None:
    outcome = explain(fake, plan=[{"tool": "update_price", "params": {}}])
    assert outcome.status_code == 403
    assert outcome.body["code"] == assistant_diagnosis.MANUAL_ENTRY_REQUIRED_CODE
    assert outcome.body["evidence"] == []
    assert outcome.body["writes"] == 0


def test_call_tool_rejects_unknown_params(fake: FakeSources) -> None:
    result = assistant_diagnosis.call_tool(
        assistant_diagnosis.TOOL_LIST_ISSUES,
        {"product_id": PRODUCT_ID, "scope_id": OTHER_SCOPE},
        scope_id=SCOPE_ID,
        trace_id="trc-x",
    )
    assert result.ok is False
    assert result.error_code == assistant_diagnosis.INVALID_TOOL_PARAMS_CODE


def test_tool_catalogue_is_read_only(fake: FakeSources) -> None:
    catalogue = assistant_diagnosis.tool_catalogue()
    assert [item["tool"] for item in catalogue] == list(assistant_diagnosis.ALLOWED_TOOLS)
    assert all(item["read_only"] is True for item in catalogue)


def test_reader_failure_does_not_leak_product_facts(fake: FakeSources) -> None:
    fake.raise_on = "read_price_state"
    result = assistant_diagnosis.call_tool(
        assistant_diagnosis.TOOL_GENERATION_READINESS,
        {"product_id": PRODUCT_ID},
        scope_id=SCOPE_ID,
        trace_id="trc-x",
    )
    assert result.ok is False
    assert result.error_code == assistant_diagnosis.TOOL_FAILED_CODE
    assert result.payload is None
    assert result.card is None


# --- HTTP ---------------------------------------------------------------


@pytest.fixture()
def diagnosis_admin(admin: Admin, fake: FakeSources) -> Admin:  # noqa: F811
    return admin


def test_http_diagnosis_explains_and_stays_read_only(
    diagnosis_admin: Admin, fake: FakeSources
) -> None:
    response = diagnosis_admin.post(
        DIAGNOSIS_PATH,
        {
            "question": "为什么 BG-2026-001 不能导出",
            "supplier_product_no": SUPPLIER_NO,
            "task_id": TASK_ID,
        },
        None,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == assistant_diagnosis.STATUS_EXPLAINED
    assert body["writes"] == 0
    assert body["affected_sku_ids"] == [SKU_BLUE_LARGE]
    assert body["cards"]
    assert {item["card_type"] for item in body["cards"]} <= set(
        assistant_diagnosis.VALID_CARD_TYPES
    )

    # 纯读端点不接幂等存储：补价后用同一请求体重问，结论必须跟着变。
    fake.price_rows = [
        PriceRow(SKU_BLUE_LARGE, "42.00"),
        PriceRow(SKU_BLACK_SMALL, "38.00"),
    ]
    fake.issue_items = []
    again = diagnosis_admin.post(
        DIAGNOSIS_PATH,
        {
            "question": "为什么 BG-2026-001 不能导出",
            "supplier_product_no": SUPPLIER_NO,
            "task_id": TASK_ID,
        },
        None,
    )
    assert again.status_code == 200
    assert again.json()["affected_sku_ids"] == []
    assert again.json()["answer_text"] != body["answer_text"]


def test_http_refuses_a_cross_scope_evidence_request(
    diagnosis_admin: Admin, fake: FakeSources
) -> None:
    response = diagnosis_admin.post(
        DIAGNOSIS_PATH,
        {
            "question": "为什么 BG-2026-001 不能导出",
            "supplier_product_no": SUPPLIER_NO,
            "scope_id": OTHER_SCOPE,
        },
        None,
    )
    assert response.status_code == 404
    body = response.json()
    assert body["code"] == assistant_diagnosis.IDENTITY_NOT_FOUND_CODE
    assert body["evidence"] == []
    assert body["statements"] == []


def test_http_auth_csrf_and_validation(diagnosis_admin: Admin) -> None:
    anonymous = TestClient(main.app)
    assert (
        anonymous.post(
            DIAGNOSIS_PATH,
            json={"question": "为什么不能导出", "product_id": PRODUCT_ID},
            headers={"Origin": ALLOWED_ORIGIN},
        ).status_code
        == 401
    )

    missing_csrf = diagnosis_admin.post(
        DIAGNOSIS_PATH,
        {"question": "为什么不能导出", "product_id": PRODUCT_ID},
        None,
        headers={main.CSRF_HEADER_NAME: "nope"},
    )
    assert missing_csrf.status_code == 403

    bad_origin = diagnosis_admin.post(
        DIAGNOSIS_PATH,
        {"question": "为什么不能导出", "product_id": PRODUCT_ID},
        None,
        headers={"Origin": "http://evil.example"},
    )
    assert bad_origin.status_code == 403

    no_question = diagnosis_admin.post(DIAGNOSIS_PATH, {"product_id": PRODUCT_ID}, None)
    assert no_question.status_code == 422


def test_store_error_becomes_503(diagnosis_admin: Admin, fake: FakeSources) -> None:
    fake.raise_on = "read_supplier_products"
    response = diagnosis_admin.post(
        DIAGNOSIS_PATH,
        {"question": "为什么 BG-2026-001 不能导出", "supplier_product_no": SUPPLIER_NO},
        None,
    )
    assert response.status_code == 503
