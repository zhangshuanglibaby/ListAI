"""#28 依据已确认事实生成英文刊登稿的接口契约测试（不需要 Docker）。

用内存替身替换会话、工作台、商品、SKU、图片与任务存储；生成存储、#22 的核实存储与
#21 的检查点存储都使用模块自带的内存替身（PostgreSQL 实现与之逐条对应，真实迁移未在
本机执行）。#21 的三个节点复用 #16 / #18 / #19 的真实实现，全部候选与语义判断只来自
内置回放，不联网、不调用付费模型。

本文件同时钉住四条边界：

- **输入只能是人工已确认的事实**：生成输入只来自 ``review_facts`` 里 ``confirmed=true``
  的行，``confirmed`` 的唯一置真点仍是 #22 的人工采纳与修正；本模块对核实存储只有读
  调用；
- **生成不等于获批**：产物是待核验候选版本，``approved`` / ``listing_approved`` /
  ``approved_for_export`` 恒为假，机器不能确认也不能批准；
- **不得越界表述**：具体规格的取值不得写成整款，范围未知的取值不进生成输入，声明强度
  不得超过已确认的那一档；越界引用或残缺结构不作为可用结果；
- **不得改 SKU、价格或人工决定**：本模块不写刊登、不写售价、不写事实，采购报价与未核实
  的营销承诺不进生成输入。
"""

from __future__ import annotations

import importlib.util
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.listing_generation as listing_generation
import app.main as main
import app.tasks as tasks_module
from app import conflict_analysis, evidence_review, understanding_workflow
from test_image_contract import (  # 复用 #10 的假存储与登录夹具
    ALLOWED_ORIGIN,
    Admin,
    FakeProducts,
    LARGE_PNG,
    admin,  # noqa: F401  pytest 夹具
    fake_assets,  # noqa: F401  pytest 夹具
    fake_images,  # noqa: F401  pytest 夹具
    fake_products,  # noqa: F401  pytest 夹具
    fake_skus,  # noqa: F401  pytest 夹具
    private_root,  # noqa: F401  pytest 夹具
)

PRODUCTS_PATH = "/api/v1/products"
DRAFTS_PATH = PRODUCTS_PATH + "/{product_id}/listing-generation/drafts"
IMPACT_PATH = PRODUCTS_PATH + "/{product_id}/listing-generation/impact"
SESSIONS_PATH = PRODUCTS_PATH + "/{product_id}/evidence-review/sessions"
DECISIONS_PATH = PRODUCTS_PATH + "/{product_id}/evidence-review/decisions"
WORKFLOW_PATH = PRODUCTS_PATH + "/{product_id}/understanding-workflow"

COMPLETE_SAMPLE_ID = conflict_analysis.COMPLETE_SAMPLE_ID
TEMPLATE_VERSION = conflict_analysis.FIXTURE_TEMPLATE_VERSION
OUTPUT_CONTRACT_VERSION = conflict_analysis.FIXTURE_OUTPUT_CONTRACT_VERSION

SCOPE_ID = "normal"
PRODUCT_ID = "prd-listing-generation"
TASK_ID = "tsk-0001"
IMAGE_ID = "img-size-chart"
LISTING_ID = "lst-0001"

CANDIDATE_FABRIC = "nrm:fabric_type:not_applicable:牛津布:-:product"
CANDIDATE_FIBER = "nrm:fiber_composition:not_applicable:100% 聚酯纤维:-:product"
CANDIDATE_520 = "nrm:weight:net:520:g:sku"
CANDIDATE_680 = "nrm:weight:net:680:g:sku"
CANDIDATE_650 = "nrm:weight:unknown:650:g:unknown"
CANDIDATE_CAP20 = "nrm:capacity:not_applicable:20:L:sku"
CANDIDATE_CAP30 = "nrm:capacity:not_applicable:30:L:sku"
CANDIDATE_CLAIM = "clm:water_resistance:防泼水:product"

FORBIDDEN_KEYS = (
    "password",
    "secret",
    "token",
    "cookie",
    "api_key",
    "access_key",
    "credential",
    "authorization",
    "raw_file",
    "file_bytes",
    "file_path",
    "disk_path",
    "storage_key",
)

# 本模块源码层面不得出现的写入口与外呼入口。
FORBIDDEN_SOURCE_TOKENS = (
    "apply_decision",
    "write_variant_prices",
    "create_listing",
    "insert_observation",
    "ingest_observation",
    "listing_prices",
    "record_call",
    "ReplayNodeRunner",
    "extractions",
    "open(",
    "write_text",
    "write_bytes",
    "Path(",
    "mkdir",
    "requests",
    "httpx",
    "urllib",
)


# --- 替身 ---------------------------------------------------------------


@dataclass
class FakeSku:
    sku_id: str
    options: list[dict[str, str]] = field(default_factory=list)


DEFAULT_SKUS = [
    FakeSku("sku-small", [{"name": "Color", "value": "黑色"}, {"name": "Size", "value": "小号"}]),
    FakeSku("sku-large", [{"name": "Color", "value": "黑色"}, {"name": "Size", "value": "大号"}]),
]


@dataclass
class FakeListingRecord:
    """模拟 #26 的刊登记录；``price`` 故意带上，用来证明生成输入不含任何金额。"""

    listing_id: str = LISTING_ID
    scope_id: str = SCOPE_ID
    product_id: str = PRODUCT_ID
    handle: str = "backpack-prd-listing-generation"
    market: str = "US"
    channel: str = "shopify_simulated"
    status: str = "DRAFT"
    price: str | None = "38.00"
    revision: int = 3
    variants: tuple[dict[str, Any], ...] = (
        {
            "sku_id": "sku-small",
            "options": [
                {"name": "Color", "value": "黑色"},
                {"name": "Size", "value": "小号"},
            ],
        },
        {
            "sku_id": "sku-large",
            "options": [
                {"name": "Color", "value": "黑色"},
                {"name": "Size", "value": "大号"},
            ],
        },
    )
    created_at: datetime = datetime(2027, 1, 1, tzinfo=timezone.utc)
    updated_at: datetime = datetime(2027, 1, 1, tzinfo=timezone.utc)


_NO_RECORD = object()


class FakeListingSource:
    """只读刊登来源：#28 不得创建或修改任何刊登。"""

    ListingStoreError = listing_generation.listings.ListingStoreError

    def __init__(self, record: Any = _NO_RECORD) -> None:
        self.record = FakeListingRecord() if record is _NO_RECORD else record
        self.variants: list[dict[str, Any]] | None = None
        self.calls = 0

    def find_listing_by_product(self, scope_id: str, product_id: str) -> Any | None:
        self.calls += 1
        record = self.record
        if record is None or record.scope_id != scope_id:
            return None
        if self.variants is None:
            return record
        return FakeListingRecord(
            listing_id=record.listing_id,
            scope_id=record.scope_id,
            product_id=record.product_id,
            handle=record.handle,
            market=record.market,
            channel=record.channel,
            status=record.status,
            price=record.price,
            revision=record.revision,
            variants=tuple(self.variants),
            created_at=record.created_at,
            updated_at=record.updated_at,
        )


class ListableProducts(FakeProducts):
    """补上只读商品列表：生成不得创建或修改任何正式商品。"""

    def list_products(self, scope_id, archive_status, internal_code, q, cursor, limit):
        items = [
            record
            for record in self.rows.values()
            if record.scope_id == scope_id
            and (archive_status in (None, "", "ALL") or record.archive_status == archive_status)
        ]
        items.sort(key=lambda record: (record.created_at, record.product_id))
        return items[: int(limit)], None


class _TaskPayload:
    def __init__(self, task_id: str) -> None:
        self._task_id = task_id

    def to_payload(self) -> dict[str, Any]:
        return {"task_id": self._task_id, "status": "PENDING"}


class FakeTasks:
    """内存任务存储：生成不得创建或修改任何任务。"""

    TaskStoreError = tasks_module.TaskStoreError
    InvalidCursorError = tasks_module.InvalidCursorError
    DEFAULT_LIMIT = tasks_module.DEFAULT_LIMIT
    MAX_LIMIT = tasks_module.MAX_LIMIT
    VALID_STATUSES = tasks_module.VALID_STATUSES
    ACTIVE_STATUSES = tasks_module.ACTIVE_STATUSES
    FAILED_STATUS = tasks_module.FAILED_STATUS

    def __init__(self) -> None:
        self.items = [_TaskPayload(TASK_ID)]

    def count_by_status(self, scope_id: str) -> dict[str, int]:
        return {status: 0 for status in self.VALID_STATUSES}

    def list_tasks(self, scope_id, status=None, product_id=None, cursor=None, limit=20):
        return list(self.items), None


class ReadOnlyReviewStore:
    """#28 对核实存储只有读权限：任何写调用都直接失败。"""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def list_decisions(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.list_decisions(*args, **kwargs)

    def list_facts(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.list_facts(*args, **kwargs)

    def list_issue_states(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.list_issue_states(*args, **kwargs)

    def list_observations(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.list_observations(*args, **kwargs)

    def list_intents(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.list_intents(*args, **kwargs)

    def get_profile(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.get_profile(*args, **kwargs)

    def find_decision(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.find_decision(*args, **kwargs)

    def ensure_profile(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.ensure_profile(*args, **kwargs)

    def commit(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover - 必须不被调用
        raise AssertionError("#28 不允许写入核实存储：生成不等于确认")


@pytest.fixture()
def workflow_store() -> Any:
    memory = understanding_workflow.InMemoryWorkflowStore()
    understanding_workflow.bind_store(memory)
    try:
        yield memory
    finally:
        understanding_workflow.bind_store(None)


@pytest.fixture()
def review_store() -> Any:
    memory = evidence_review.InMemoryReviewStore()
    evidence_review.bind_store(memory)
    try:
        yield memory
    finally:
        evidence_review.bind_store(None)


@pytest.fixture()
def generation_store() -> Any:
    memory = listing_generation.InMemoryGenerationStore()
    listing_generation.bind_store(memory)
    try:
        yield memory
    finally:
        listing_generation.bind_store(None)


@pytest.fixture()
def listing_source() -> Any:
    return FakeListingSource()


@pytest.fixture()
def generation_admin(
    admin: Admin,  # noqa: F811
    fake_products: FakeProducts,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    workflow_store: Any,  # noqa: F811
    review_store: Any,  # noqa: F811
    generation_store: Any,  # noqa: F811
) -> Admin:
    monkeypatch.setattr(main, "products", ListableProducts())
    monkeypatch.setattr(main, "tasks", FakeTasks())
    monkeypatch.setattr(listing_generation, "listings", FakeListingSource())
    return admin


# --- 直接调用 -----------------------------------------------------------


def seed_workflow(
    workflow_store: Any,
    *,
    task_id: str = TASK_ID,
    generation: int = 1,
    sample_id: str = COMPLETE_SAMPLE_ID,
) -> dict[str, Any]:
    """跑一次 #21 工作流，返回线程快照（含候选与问题）。"""
    outcome = understanding_workflow.run_workflow(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        task_id=task_id,
        input_generation=generation,
        input_revision=1,
        materials=list(conflict_analysis.fixture_materials(sample_id)),
        image_id=IMAGE_ID,
        active_skus=list(DEFAULT_SKUS),
        sample_id=sample_id,
        template_version=TEMPLATE_VERSION,
        output_contract_version=OUTPUT_CONTRACT_VERSION,
        store=workflow_store,
        record_call=lambda row: None,
    )
    assert outcome.status_code == 200, outcome.body
    return outcome.body


def issue_by_code(snapshot: dict[str, Any], code: str) -> dict[str, Any]:
    hits = [item for item in snapshot["issues"] if item["code"] == code]
    assert hits, f"未找到问题 {code}"
    return hits[0]


def register(review_store: Any, workflow_store: Any, thread_id: str) -> dict[str, Any]:
    outcome = evidence_review.register_session(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        thread_id=thread_id,
        store=review_store,
        workflow_store=workflow_store,
    )
    assert outcome.status_code == 200, outcome.body
    return outcome.body


def decide(
    review_store: Any,
    workflow_store: Any,
    *,
    thread_id: str,
    issue_key: str,
    decision: str,
    decision_key: str,
    expected_revision: int,
    reason: str = "证据一致，按证据核实。",
    **extra: Any,
):
    return evidence_review.apply_decision(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        thread_id=thread_id,
        issue_key=issue_key,
        decision=decision,
        decision_key=decision_key,
        expected_revision=expected_revision,
        reason=reason,
        actor="admin",
        store=review_store,
        workflow_store=workflow_store,
        **extra,
    )


def seed_confirmed(
    review_store: Any,
    workflow_store: Any,
    snapshot: dict[str, Any],
    *,
    skip: tuple[str, ...] = (),
) -> int:
    """用 #22 的人工采纳路径把完整样本确认成事实，返回最终档案修订号。

    ``confirmed`` 的唯一置真点就是 ``evidence_review.apply_decision`` 的人工
    ``accept`` 分支；本模块不新增任何置真路径。
    """
    revision = 0
    carrier = issue_by_code(snapshot, "SCOPE_DIFFERS")["issue_key"]
    unknown_issue = issue_by_code(snapshot, "SCOPE_UNKNOWN")["issue_key"]
    claim_issue = issue_by_code(snapshot, "CLAIM_SEMANTIC_DIFFERENCE")["issue_key"]
    steps = (
        ("fabric", CANDIDATE_FABRIC, carrier),
        ("fiber", CANDIDATE_FIBER, carrier),
        ("w520", CANDIDATE_520, carrier),
        ("w680", CANDIDATE_680, carrier),
        ("cap20", CANDIDATE_CAP20, carrier),
        ("cap30", CANDIDATE_CAP30, carrier),
        ("w650", CANDIDATE_650, unknown_issue),
    )
    for name, candidate_id, issue_key in steps:
        if name in skip:
            continue
        outcome = decide(
            review_store,
            workflow_store,
            thread_id=snapshot["thread_id"],
            issue_key=issue_key,
            decision="accept",
            decision_key=f"dk-{name}",
            expected_revision=revision,
            candidate_id=candidate_id,
        )
        assert outcome.status_code == 200, outcome.body
        revision = int(outcome.body["revision"])

    if "claim" not in skip:
        outcome = decide(
            review_store,
            workflow_store,
            thread_id=snapshot["thread_id"],
            issue_key=claim_issue,
            decision="accept",
            decision_key="dk-claim",
            expected_revision=revision,
            candidate_id=CANDIDATE_CLAIM,
            reason="只确认面料表面防泼水这一档，不确认整款防水。",
        )
        assert outcome.status_code == 200, outcome.body
        revision = int(outcome.body["revision"])
        outcome = decide(
            review_store,
            workflow_store,
            thread_id=snapshot["thread_id"],
            issue_key=claim_issue,
            decision="recheck",
            decision_key="dk-claim-recheck",
            expected_revision=revision,
            recheck_passed=True,
            reason="复查通过：整款防水声明已从正文移除。",
        )
        assert outcome.status_code == 200, outcome.body
        revision = int(outcome.body["revision"])
    return revision


def ready(
    review_store: Any, workflow_store: Any, *, skip: tuple[str, ...] = ()
) -> tuple[dict[str, Any], int]:
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    revision = seed_confirmed(review_store, workflow_store, snapshot, skip=skip)
    return snapshot, revision


def generate(
    generation_store: Any,
    review_store: Any,
    listing_source: Any,
    **extra: Any,
):
    return listing_generation.generate_listing_draft(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        store=generation_store,
        review_store=review_store,
        listing_source=listing_source,
        **extra,
    )


def plan(
    generation_store: Any,
    review_store: Any,
    listing_source: Any,
    **extra: Any,
):
    return listing_generation.plan_generation(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        store=generation_store,
        review_store=review_store,
        listing_source=listing_source,
        **extra,
    )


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


def fact_by_attribute(review_store: Any, attribute: str, value: str) -> dict[str, Any]:
    rows = [
        row
        for row in review_store.list_facts(SCOPE_ID, PRODUCT_ID)
        if row["attribute"] == attribute and row["value"] == value
    ]
    assert rows, f"未找到事实 {attribute}={value}"
    return rows[-1]


# --- 路由、迁移与行映射 -------------------------------------------------


def test_routes_are_registered() -> None:
    paths = main.app.openapi()["paths"]
    drafts = DRAFTS_PATH.format(product_id="{product_id}")
    impact = IMPACT_PATH.format(product_id="{product_id}")
    assert drafts in paths
    assert impact in paths
    assert "post" in paths[drafts]
    assert "get" in paths[drafts]
    assert "post" in paths[impact]
    assert "get" in paths[impact]


def test_migration_matches_module_schema() -> None:
    """迁移与模块按需补建语句必须覆盖同一组表，避免应用先建表后迁移漂移。"""
    path = (
        Path(__file__).resolve().parents[1]
        / "apps"
        / "api"
        / "migrations"
        / "versions"
        / "0024_listing_generation.py"
    )
    spec = importlib.util.spec_from_file_location("m0024", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    names = (
        "listing_generation_drafts",
        "listing_generation_citations",
        "listing_generation_impacts",
        "listing_generation_events",
    )

    def tables(statements: tuple[str, ...]) -> set[str]:
        return {
            name
            for statement in statements
            for name in names
            if f"CREATE TABLE IF NOT EXISTS {name}" in statement
        }

    assert tables(module.UPGRADE_STATEMENTS) == set(names)
    assert tables(listing_generation.SCHEMA_STATEMENTS) == set(names)
    assert module.down_revision == "0023_human_resume"


def test_module_has_no_duplicate_top_level_names() -> None:
    """#21 踩过的坑：同名函数互相覆盖，PostgreSQL 路径 TypeError 而测试全绿。"""
    source = Path(listing_generation.__file__).read_text(encoding="utf-8")
    names = re.findall(r"^(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)", source, re.MULTILINE)
    duplicates = sorted({name for name in names if names.count(name) > 1})
    assert duplicates == []


def test_postgres_row_mappers_match_the_select_columns() -> None:
    """PostgreSQL 路径本机跑不了：至少钉住行映射与 SELECT 列顺序一致。"""
    now = datetime.now(timezone.utc)
    assert len(listing_generation._DRAFT_COLUMNS.split(", ")) == 27
    assert len(listing_generation._CITATION_COLUMNS.split(", ")) == 20
    assert len(listing_generation._IMPACT_COLUMNS.split(", ")) == 17
    assert len(listing_generation._EVENT_COLUMNS.split(", ")) == 8

    draft = listing_generation._draft_row(
        (
            "lgd-1", "normal", "prd", "lst-1", 2, "CANDIDATE", True, False, False,
            False, "replay", "US", "en", "neutral", "listing-copy-v1",
            "listing-copy-v1", "backpack-v1", "iv-1", 7, 3, "digest",
            '{"facts": []}', '{"title": "x"}', "[]", None, now, now,
        )
    )
    assert draft["version"] == 2
    assert draft["usable"] is True
    assert draft["approved"] is False
    assert draft["listing_approved"] is False
    assert draft["approved_for_export"] is False
    assert draft["fact_revision"] == 7
    assert draft["generation_input"] == {"facts": []}
    assert draft["content"] == {"title": "x"}
    assert draft["violations"] == []
    assert draft["created_at"] is not None

    citation = listing_generation._citation_row(
        (
            "lgc-1", "normal", "prd", "lst-1", "lgd-1", "bullets", 0, "Large: 30 L.",
            "sku", '["sku-large"]', "fct-1", 5, "capacity", "not_applicable", "sku",
            "sku:sku-large", '["sku-large"]', "30", "L", now,
        )
    )
    assert citation["position"] == 0
    assert citation["fact_revision"] == 5
    assert citation["applies_to_sku_ids"] == ["sku-large"]
    assert citation["applicable_sku_ids"] == ["sku-large"]
    assert citation["unit"] == "L"

    impact = listing_generation._impact_row(
        (
            "lgi-1", "normal", "prd", "lst-1", "lgd-1", "bullets", "fct-1", 5,
            "weight", "net", "sku:sku-small", "reimport_observation", "aob-1",
            "新证据待复核", "PENDING", now, now,
        )
    )
    assert impact["fact_revision"] == 5
    assert impact["status"] == "PENDING"

    event = listing_generation._event_row(
        ("lge-1", "normal", "prd", "lst-1", "lgd-1", "draft_generated", '{"version": 1}', now)
    )
    assert event["kind"] == "draft_generated"
    assert event["detail"] == {"version": 1}


def test_source_never_writes_facts_listings_prices_or_calls_a_model() -> None:
    """源码层面钉住：本模块不写事实、不写刊登、不写售价、不落文件、不联网。"""
    source = Path(listing_generation.__file__).read_text(encoding="utf-8")
    hits = [token for token in FORBIDDEN_SOURCE_TOKENS if token in source]
    assert hits == []
    assert listing_generation.AUTO_CONFIRM is False
    assert listing_generation.AUTO_APPROVE is False
    assert listing_generation.HUMAN_ONLY is True
    assert listing_generation.REPLAY_MODEL_ID is None


# --- AC1：生成前校验必要事实与阻断项 ------------------------------------


def test_generation_refuses_while_a_blocking_issue_is_open(
    workflow_store: Any, review_store: Any, generation_store: Any, listing_source: Any
) -> None:
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    outcome = generate(generation_store, review_store, listing_source)
    assert outcome.status_code == 409
    assert outcome.body["code"] == listing_generation.BLOCKING_ISSUES_OPEN_CODE
    assert outcome.body["gate"]["blocking_open"] >= 1
    assert generation_store.writes == []


def test_generation_refuses_without_a_listing(
    workflow_store: Any, review_store: Any, generation_store: Any
) -> None:
    ready(review_store, workflow_store)
    outcome = generate(generation_store, review_store, FakeListingSource(None))
    assert outcome.status_code == 404
    assert outcome.body["code"] == listing_generation.LISTING_NOT_FOUND_CODE
    assert generation_store.writes == []


def test_generation_refuses_when_a_required_fact_is_missing(
    workflow_store: Any, review_store: Any, generation_store: Any, listing_source: Any
) -> None:
    ready(review_store, workflow_store, skip=("fabric",))
    outcome = generate(generation_store, review_store, listing_source)
    assert outcome.status_code == 422
    assert outcome.body["code"] == listing_generation.REQUIRED_FACTS_MISSING_CODE
    missing = {item["field_code"] for item in outcome.body["coverage"]["missing"]}
    assert "fabric_type" in missing
    assert generation_store.writes == []


def test_generation_refuses_when_a_sku_level_fact_does_not_cover_every_variant(
    workflow_store: Any, review_store: Any, generation_store: Any, listing_source: Any
) -> None:
    ready(review_store, workflow_store, skip=("w680",))
    outcome = generate(generation_store, review_store, listing_source)
    assert outcome.status_code == 422
    assert outcome.body["code"] == listing_generation.REQUIRED_FACTS_MISSING_CODE
    gaps = {
        item["field_code"]: item["missing_sku_ids"]
        for item in outcome.body["coverage"]["missing"]
    }
    assert gaps["net_weight"] == ["sku-large"]
    assert generation_store.writes == []


def test_generation_input_only_carries_allowed_fields_and_no_purchase_quote(
    workflow_store: Any, review_store: Any, generation_store: Any, listing_source: Any
) -> None:
    ready(review_store, workflow_store)
    planned = plan(generation_store, review_store, listing_source)
    assert planned.status_code == 200, planned.body
    payload = planned.body["plan"]["generation_input"]

    assert payload["capability"] == listing_generation.CAPABILITY
    assert payload["mode"] == listing_generation.GENERATION_MODE
    assert payload["market"] == "US"
    assert payload["language"] == "en"
    assert payload["prompt_template_version"] == listing_generation.PROMPT_TEMPLATE_VERSION
    assert (
        payload["output_contract_version"] == listing_generation.OUTPUT_CONTRACT_VERSION
    )
    assert payload["attribute_template_version"] == "backpack-v1"
    assert payload["fact_revision"] == planned.body["plan"]["fact_revision"]
    # 选项与版本齐备。
    assert {item["sku_id"] for item in payload["options"]} == {"sku-small", "sku-large"}
    assert payload["listing"]["revision"] == 3

    # 事实全部是已确认、当前修订、允许字段。
    for row in payload["facts"]:
        assert row["field_code"] in listing_generation.ALLOWED_FIELD_CODES or (
            row["attribute"] in listing_generation.ALLOWED_CLAIM_ATTRIBUTES
        )
        assert row["evidence_count"] >= 1

    # 采购报价、供货与库存条件一律不在生成输入里；连刊登自带的价格也不传。
    assert listing_generation._forbidden_keys(payload) == []
    flat = str(payload).lower()
    for token in ("price", "cost", "quote", "stock", "inventory", "38.00"):
        assert token not in flat


def test_generation_input_excludes_unknown_scope_and_unconfirmed_claims(
    workflow_store: Any, review_store: Any, generation_store: Any, listing_source: Any
) -> None:
    ready(review_store, workflow_store)
    planned = plan(generation_store, review_store, listing_source)
    assert planned.status_code == 200, planned.body
    excluded = {
        item["value"]: item["reason"] for item in planned.body["plan"]["excluded_facts"]
    }
    # 范围未知的 650 g 不进生成输入，也不许说成全款。
    assert excluded["650"] == listing_generation.EXCLUDE_SCOPE_UNKNOWN
    # 未确认的「防水」声明不是事实，不进生成输入。
    values = {row["value"] for row in planned.body["plan"]["generation_input"]["facts"]}
    assert "650" not in values
    assert "防水" not in values
    assert "防泼水" in values


def test_forbidden_input_fields_are_rejected_before_generation() -> None:
    """白名单之外再做一次禁用键扫描：带采购报价的事实整束不构造。"""
    poisoned = {
        "fact_id": "fct-x",
        "revision": 1,
        "field_code": "net_weight",
        "attribute": "weight",
        "caliber": "net",
        "scope": "sku",
        "scope_key": "sku:sku-small",
        "applicable_sku_ids": ["sku-small"],
        "value": "520",
        "unit": "g",
        "evidence_count": 1,
        "purchase_quote": "38.00",
    }
    assert listing_generation._forbidden_keys({"facts": [poisoned]}) == ["purchase_quote"]
    assert (
        listing_generation._fact_exclusion(
            dict(poisoned, confirmed=True, needs_recheck=False, evidence=[{"a": 1}])
        )
        == listing_generation.EXCLUDE_FORBIDDEN_FIELD
    )


def test_generation_never_writes_to_the_review_store(
    workflow_store: Any, review_store: Any, generation_store: Any, listing_source: Any
) -> None:
    ready(review_store, workflow_store)
    before = len(review_store.list_facts(SCOPE_ID, PRODUCT_ID))
    outcome = generate(
        generation_store, ReadOnlyReviewStore(review_store), listing_source
    )
    assert outcome.status_code == 200, outcome.body
    assert len(review_store.list_facts(SCOPE_ID, PRODUCT_ID)) == before


# --- AC2：产物是待核验候选版本 -----------------------------------------


def test_result_is_a_candidate_version_with_sources_template_and_fact_basis(
    workflow_store: Any, review_store: Any, generation_store: Any, listing_source: Any
) -> None:
    ready(review_store, workflow_store)
    outcome = generate(generation_store, review_store, listing_source)
    assert outcome.status_code == 200, outcome.body
    body = outcome.body

    assert body["usable"] is True
    assert body["approved"] is False
    assert body["listing_approved"] is False
    assert body["approved_for_export"] is False
    assert body["guarantees"]["machine_may_confirm"] is False
    assert body["guarantees"]["machine_may_approve"] is False
    assert body["guarantees"]["may_change_sku"] is False
    assert body["guarantees"]["may_change_price"] is False
    assert body["guarantees"]["may_overwrite_human_decisions"] is False

    draft = body["draft"]
    assert draft["status"] == listing_generation.DRAFT_CANDIDATE
    assert draft["status_label"] == "待核验候选版本"
    assert draft["prompt_template_version"] == listing_generation.PROMPT_TEMPLATE_VERSION
    assert draft["output_contract_version"] == listing_generation.OUTPUT_CONTRACT_VERSION
    assert draft["attribute_template_version"] == "backpack-v1"
    assert draft["mode"] == "replay"

    # 展示来源、模板与事实依据：每条句子都能逐条核对引用的事实修订与适用范围。
    assert body["citations"], "候选版本必须带逐条引用"
    for citation in body["citations"]:
        assert citation["fact_id"]
        assert citation["fact_revision"] >= 1
        assert citation["field"] in ("title", "body", "bullets")
        assert citation["applies_to_kind"] in ("product", "sku")
        if citation["applies_to_kind"] == "sku":
            assert citation["applies_to_sku_ids"]
            assert set(citation["applies_to_sku_ids"]) <= set(
                citation["applicable_sku_ids"]
            )

    content = draft["content"]
    assert content["title"]
    assert content["body"]
    assert content["bullets"]


def test_generation_does_not_change_sku_price_or_human_decisions(
    workflow_store: Any, review_store: Any, generation_store: Any, listing_source: Any
) -> None:
    ready(review_store, workflow_store)
    facts_before = review_store.list_facts(SCOPE_ID, PRODUCT_ID)
    decisions_before = review_store.list_decisions(SCOPE_ID, PRODUCT_ID)
    record = listing_source.record
    variants_before = tuple(record.variants)
    price_before = record.price

    outcome = generate(generation_store, review_store, listing_source)
    assert outcome.status_code == 200, outcome.body

    assert review_store.list_facts(SCOPE_ID, PRODUCT_ID) == facts_before
    assert review_store.list_decisions(SCOPE_ID, PRODUCT_ID) == decisions_before
    assert tuple(record.variants) == variants_before
    assert record.price == price_before
    assert listing_source.calls >= 1


def test_state_view_exposes_citations_and_the_current_candidate(
    workflow_store: Any, review_store: Any, generation_store: Any, listing_source: Any
) -> None:
    ready(review_store, workflow_store)
    generate(generation_store, review_store, listing_source)
    state = listing_generation.read_generation_state(
        scope_id=SCOPE_ID, product_id=PRODUCT_ID, store=generation_store
    )
    assert state["current_draft"] is not None
    assert state["current_draft"]["usable"] is True
    assert state["current_draft"]["citations"]
    assert state["history_truncated"] is False
    assert state["guarantees"]["auto_approve"] is False


# --- AC3：不得越界表述 --------------------------------------------------


def test_large_capacity_is_never_written_as_whole_product_capacity(
    workflow_store: Any, review_store: Any, generation_store: Any, listing_source: Any
) -> None:
    ready(review_store, workflow_store)
    outcome = generate(generation_store, review_store, listing_source)
    assert outcome.status_code == 200, outcome.body
    content = outcome.body["draft"]["content"]

    # 30 L 只出现在大号那一条里，且明确带规格标注。
    for line in content["bullets"]:
        if "30 L" in line:
            assert "sku-large" in line
    assert "30 L" not in content["title"]
    assert "30 L" not in content["body"]

    capacity_30 = fact_by_attribute(review_store, "capacity", "30")
    for citation in outcome.body["citations"]:
        if citation["fact_id"] == capacity_30["fact_id"]:
            assert citation["applies_to_kind"] == "sku"
            assert citation["applies_to_sku_ids"] == ["sku-large"]


def test_out_of_scope_citation_is_rejected_and_not_usable(
    workflow_store: Any, review_store: Any, generation_store: Any, listing_source: Any
) -> None:
    """把大号 30 L 写成整款容量：越界引用不作为可用结果。"""
    ready(review_store, workflow_store)
    planned = plan(generation_store, review_store, listing_source)
    assert planned.status_code == 200, planned.body
    plan_object = planned.plan
    assert plan_object is not None

    capacity_30 = fact_by_attribute(review_store, "capacity", "30")
    plan_object.fields = [
        {
            "field": "title",
            "statements": [
                {
                    "text": "30 L backpack",
                    "fact_ids": [capacity_30["fact_id"]],
                    "applies_to_kind": "product",
                    "applies_to_sku_ids": [],
                }
            ],
        },
        {
            "field": "body",
            "statements": [
                {
                    "text": "Capacity 30 L.",
                    "fact_ids": [capacity_30["fact_id"]],
                    "applies_to_kind": "product",
                    "applies_to_sku_ids": [],
                }
            ],
        },
        {
            "field": "bullets",
            "statements": [
                {
                    "text": "Large (sku-large): Capacity 30 L.",
                    "fact_ids": [capacity_30["fact_id"]],
                    "applies_to_kind": "sku",
                    "applies_to_sku_ids": ["sku-large"],
                }
            ],
        },
    ]

    outcome = listing_generation.commit_generation(
        plan_object, store=generation_store, review_store=review_store
    )
    assert outcome.status_code == 422
    codes = {item["code"] for item in outcome.body["violations"]}
    assert listing_generation.SCOPE_OVERREACH_CODE in codes
    assert outcome.body["usable"] is False
    assert outcome.body["draft"]["status"] == listing_generation.DRAFT_REJECTED
    assert outcome.body["draft"]["usable"] is False
    assert outcome.body["approved"] is False

    state = listing_generation.read_generation_state(
        scope_id=SCOPE_ID, product_id=PRODUCT_ID, store=generation_store
    )
    assert state["current_draft"] is None


def test_water_repellent_is_never_upgraded_to_waterproof(
    workflow_store: Any, review_store: Any, generation_store: Any, listing_source: Any
) -> None:
    ready(review_store, workflow_store)
    outcome = generate(generation_store, review_store, listing_source)
    assert outcome.status_code == 200, outcome.body
    text = " ".join(
        [outcome.body["draft"]["content"]["title"], outcome.body["draft"]["content"]["body"]]
        + outcome.body["draft"]["content"]["bullets"]
    ).lower()
    assert "water-repellent" in text
    assert "waterproof" not in text


def test_claim_upgrade_is_rejected_and_not_usable(
    workflow_store: Any, review_store: Any, generation_store: Any, listing_source: Any
) -> None:
    """把已确认的防泼水升级成完全防水：越界表述不作为可用结果。"""
    ready(review_store, workflow_store)
    planned = plan(generation_store, review_store, listing_source)
    assert planned.status_code == 200, planned.body
    plan_object = planned.plan
    assert plan_object is not None

    claim = fact_by_attribute(review_store, "water_resistance", "防泼水")
    plan_object.fields = [
        {
            "field": "title",
            "statements": [
                {
                    "text": "Oxford fabric backpack, fully waterproof finish",
                    "fact_ids": [claim["fact_id"]],
                    "applies_to_kind": "product",
                    "applies_to_sku_ids": [],
                }
            ],
        },
        {
            "field": "body",
            "statements": [
                {
                    "text": "Surface protection: waterproof.",
                    "fact_ids": [claim["fact_id"]],
                    "applies_to_kind": "product",
                    "applies_to_sku_ids": [],
                }
            ],
        },
        {
            "field": "bullets",
            "statements": [
                {
                    "text": "Large (sku-large): Net weight 680 g.",
                    "fact_ids": [
                        fact_by_attribute(review_store, "weight", "680")["fact_id"]
                    ],
                    "applies_to_kind": "sku",
                    "applies_to_sku_ids": ["sku-large"],
                }
            ],
        },
    ]

    outcome = listing_generation.commit_generation(
        plan_object, store=generation_store, review_store=review_store
    )
    assert outcome.status_code == 422
    codes = {item["code"] for item in outcome.body["violations"]}
    assert listing_generation.CLAIM_OVERREACH_CODE in codes
    assert outcome.body["usable"] is False
    assert outcome.body["draft"]["status"] == listing_generation.DRAFT_REJECTED


def test_uncited_claim_and_unsupported_marketing_are_rejected(
    workflow_store: Any, review_store: Any, generation_store: Any, listing_source: Any
) -> None:
    ready(review_store, workflow_store)
    planned = plan(generation_store, review_store, listing_source)
    plan_object = planned.plan
    assert plan_object is not None
    fabric = fact_by_attribute(review_store, "fabric_type", "牛津布")
    weight = fact_by_attribute(review_store, "weight", "680")
    plan_object.fields = [
        {
            "field": "title",
            "statements": [
                {
                    "text": "Oxford fabric backpack, waterproof",
                    "fact_ids": [fabric["fact_id"]],
                    "applies_to_kind": "product",
                    "applies_to_sku_ids": [],
                }
            ],
        },
        {
            "field": "body",
            "statements": [
                {
                    "text": "Fabric: Oxford fabric. Lifetime warranty included.",
                    "fact_ids": [fabric["fact_id"]],
                    "applies_to_kind": "product",
                    "applies_to_sku_ids": [],
                }
            ],
        },
        {
            "field": "bullets",
            "statements": [
                {
                    "text": "Large (sku-large): Net weight 680 g.",
                    "fact_ids": [weight["fact_id"]],
                    "applies_to_kind": "sku",
                    "applies_to_sku_ids": ["sku-large"],
                }
            ],
        },
    ]
    outcome = listing_generation.commit_generation(
        plan_object, store=generation_store, review_store=review_store
    )
    assert outcome.status_code == 422
    codes = {item["code"] for item in outcome.body["violations"]}
    assert listing_generation.UNCITED_CLAIM_CODE in codes
    assert listing_generation.UNSUPPORTED_MARKETING_CODE in codes


def test_price_in_copy_is_rejected(
    workflow_store: Any, review_store: Any, generation_store: Any, listing_source: Any
) -> None:
    ready(review_store, workflow_store)
    planned = plan(generation_store, review_store, listing_source)
    plan_object = planned.plan
    assert plan_object is not None
    fabric = fact_by_attribute(review_store, "fabric_type", "牛津布")
    weight = fact_by_attribute(review_store, "weight", "680")
    plan_object.fields = [
        {
            "field": "title",
            "statements": [
                {
                    "text": "Oxford fabric backpack",
                    "fact_ids": [fabric["fact_id"]],
                    "applies_to_kind": "product",
                    "applies_to_sku_ids": [],
                }
            ],
        },
        {
            "field": "body",
            "statements": [
                {
                    "text": "Fabric: Oxford fabric. Only $38.00.",
                    "fact_ids": [fabric["fact_id"]],
                    "applies_to_kind": "product",
                    "applies_to_sku_ids": [],
                }
            ],
        },
        {
            "field": "bullets",
            "statements": [
                {
                    "text": "Large (sku-large): Net weight 680 g.",
                    "fact_ids": [weight["fact_id"]],
                    "applies_to_kind": "sku",
                    "applies_to_sku_ids": ["sku-large"],
                }
            ],
        },
    ]
    outcome = listing_generation.commit_generation(
        plan_object, store=generation_store, review_store=review_store
    )
    assert outcome.status_code == 422
    codes = {item["code"] for item in outcome.body["violations"]}
    assert listing_generation.PRICE_IN_COPY_CODE in codes


def test_incomplete_structure_is_rejected_and_not_usable(
    workflow_store: Any, review_store: Any, generation_store: Any, listing_source: Any
) -> None:
    """残缺结构不作为可用结果：缺字段、缺引用、空句子都拒绝。"""
    ready(review_store, workflow_store)
    planned = plan(generation_store, review_store, listing_source)
    plan_object = planned.plan
    assert plan_object is not None
    plan_object.fields = [
        {
            "field": "title",
            "statements": [
                {
                    "text": "Oxford fabric backpack",
                    "fact_ids": [],
                    "applies_to_kind": "product",
                    "applies_to_sku_ids": [],
                }
            ],
        }
    ]
    outcome = listing_generation.commit_generation(
        plan_object, store=generation_store, review_store=review_store
    )
    assert outcome.status_code == 422
    codes = {item["code"] for item in outcome.body["violations"]}
    assert listing_generation.INCOMPLETE_STRUCTURE_CODE in codes
    assert outcome.body["draft"]["status"] == listing_generation.DRAFT_REJECTED
    assert outcome.body["draft"]["usable"] is False


def test_citation_outside_the_current_revision_is_rejected(
    workflow_store: Any, review_store: Any, generation_store: Any, listing_source: Any
) -> None:
    ready(review_store, workflow_store)
    planned = plan(generation_store, review_store, listing_source)
    plan_object = planned.plan
    assert plan_object is not None
    plan_object.fields = [
        {
            "field": "title",
            "statements": [
                {
                    "text": "Oxford fabric backpack",
                    "fact_ids": ["fct-not-current"],
                    "applies_to_kind": "product",
                    "applies_to_sku_ids": [],
                }
            ],
        },
        {"field": "body", "statements": []},
        {"field": "bullets", "statements": []},
    ]
    outcome = listing_generation.commit_generation(
        plan_object, store=generation_store, review_store=review_store
    )
    # 计划里引用的未知事实在提交前重读时就被拦下，零写入。
    assert outcome.status_code == 409
    assert outcome.body["code"] == listing_generation.FACTS_CHANGED_CODE
    assert outcome.body["overwrites_newer_values"] is False
    assert generation_store.writes == []


# --- AC4：重导入新重量 --------------------------------------------------


def test_reimport_marks_affected_listings_and_fields_without_rewriting(
    workflow_store: Any, review_store: Any, generation_store: Any, listing_source: Any
) -> None:
    snapshot, revision = ready(review_store, workflow_store)
    drafted = generate(generation_store, review_store, listing_source)
    assert drafted.status_code == 200, drafted.body
    draft = drafted.body["draft"]
    content_before = dict(draft["content"])

    ingested = evidence_review.ingest_observation(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        attribute_code="weight",
        caliber="net",
        scope="sku",
        value="580",
        unit="g",
        expected_revision=revision,
        thread_id=snapshot["thread_id"],
        applicable_sku_ids=["sku-small"],
        store=review_store,
    )
    assert ingested.status_code == 200, ingested.body

    marked = listing_generation.mark_impacts(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        store=generation_store,
        review_store=review_store,
    )
    assert marked.status_code == 200, marked.body
    assert marked.body["content_rewritten"] is False
    assert marked.body["affected_listings"], "必须标出受影响刊登"
    affected = marked.body["affected_listings"][0]
    assert affected["listing_id"] == LISTING_ID
    assert "bullets" in affected["affected_fields"]
    assert affected["status"] == listing_generation.DRAFT_NEEDS_UPDATE

    # 旧稿保留并标记待更新；内容一字不改。
    stored = next(
        row for row in marked.body["drafts"] if row["draft_id"] == draft["draft_id"]
    )
    assert stored["status"] == listing_generation.DRAFT_NEEDS_UPDATE
    assert stored["usable"] is False
    assert stored["content"] == content_before

    impacts = marked.body["impacts"]
    assert impacts
    assert all(item["listing_id"] == LISTING_ID for item in impacts)
    assert {item["attribute"] for item in impacts} == {"weight"}

    # 受影响之后不能再生成：闸门拦住新证据带来的阻断项与待复核观测。
    blocked = generate(generation_store, review_store, listing_source)
    assert blocked.status_code == 409
    assert blocked.body["code"] == listing_generation.BLOCKING_ISSUES_OPEN_CODE
    assert blocked.body["gate"]["pending_observations"] == 1
    assert blocked.body["gate"]["facts_needing_recheck"] == 1


def test_supply_only_change_never_rewrites_content(
    workflow_store: Any, review_store: Any, generation_store: Any, listing_source: Any
) -> None:
    ready(review_store, workflow_store)
    drafted = generate(generation_store, review_store, listing_source)
    assert drafted.status_code == 200, drafted.body
    draft = drafted.body["draft"]
    content_before = dict(draft["content"])

    marked = listing_generation.mark_impacts(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        supply_changes=[
            {"field": "price", "old": "38", "new": "42"},
            {"field": "stock", "old": "100", "new": "80"},
        ],
        store=generation_store,
        review_store=review_store,
    )
    assert marked.status_code == 200, marked.body
    assert marked.body["supply_content_rewritten"] is False
    assert marked.body["content_rewritten"] is False
    assert marked.body["affected_listings"] == []
    assert marked.body["supply_changes"][0]["field"] == "price"

    stored = next(
        row for row in marked.body["drafts"] if row["draft_id"] == draft["draft_id"]
    )
    # 纯供货变动既不改内容，也不改状态。
    assert stored["status"] == listing_generation.DRAFT_CANDIDATE
    assert stored["usable"] is True
    assert stored["content"] == content_before


def test_impact_view_is_read_only(
    workflow_store: Any, review_store: Any, generation_store: Any, listing_source: Any
) -> None:
    ready(review_store, workflow_store)
    generate(generation_store, review_store, listing_source)
    writes_before = len(generation_store.writes)
    view = listing_generation.read_impact_state(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        store=generation_store,
        review_store=review_store,
    )
    assert view["impacts"] == []
    assert view["affected_listings"] == []
    assert view["supply_content_rewritten"] is False
    assert len(generation_store.writes) == writes_before


# --- AC5：自动验证三场演练 ---------------------------------------------


def test_drill_normal_citations_belong_to_the_current_revision(
    workflow_store: Any, review_store: Any, generation_store: Any, listing_source: Any
) -> None:
    """第一场：正常回放。引用属于当前修订，且未自动批准。"""
    ready(review_store, workflow_store)
    outcome = generate(generation_store, review_store, listing_source)
    assert outcome.status_code == 200, outcome.body

    effective = listing_generation._effective_facts(
        review_store.list_facts(SCOPE_ID, PRODUCT_ID)
    )
    current_ids = {str(row["fact_id"]) for row in effective.values()}
    for citation in outcome.body["citations"]:
        assert citation["fact_id"] in current_ids
        row = next(
            item
            for item in review_store.list_facts(SCOPE_ID, PRODUCT_ID)
            if item["fact_id"] == citation["fact_id"]
        )
        assert int(row["revision"]) == int(citation["fact_revision"])
        assert row["confirmed"] is True
        assert row["needs_recheck"] is False

    assert outcome.body["approved"] is False
    assert outcome.body["listing_approved"] is False
    assert outcome.body["approved_for_export"] is False
    assert outcome.body["draft"]["approved"] is False


def test_drill_missing_basis_writes_nothing(
    workflow_store: Any, review_store: Any, generation_store: Any, listing_source: Any
) -> None:
    """第二场：缺依据。闸门在只读阶段就返回，零写入。"""
    ready(review_store, workflow_store, skip=("fiber", "cap30"))
    outcome = generate(generation_store, review_store, listing_source)
    assert outcome.status_code == 422
    assert outcome.body["code"] == listing_generation.REQUIRED_FACTS_MISSING_CODE
    assert generation_store.writes == []
    assert generation_store.list_drafts(SCOPE_ID, PRODUCT_ID) == []


def test_drill_fact_changed_during_generation_does_not_overwrite(
    workflow_store: Any, review_store: Any, generation_store: Any, listing_source: Any
) -> None:
    """第三场：生成期间事实变更。旧结果作废，不覆盖新值，零写入。"""
    snapshot, revision = ready(review_store, workflow_store)
    planned = plan(generation_store, review_store, listing_source)
    assert planned.status_code == 200, planned.body
    plan_object = planned.plan
    assert plan_object is not None

    # 生成期间：人工修正了小号净重，产生新的当前修订。
    corrected = decide(
        review_store,
        workflow_store,
        thread_id=snapshot["thread_id"],
        issue_key=issue_by_code(snapshot, "SCOPE_DIFFERS")["issue_key"],
        decision="correct",
        decision_key="dk-drill-correct",
        expected_revision=revision,
        candidate_id=CANDIDATE_520,
        corrected_value="560",
        corrected_unit="g",
        reason="复核后改用新证据的取值。",
    )
    assert corrected.status_code == 200, corrected.body

    outcome = listing_generation.commit_generation(
        plan_object, store=generation_store, review_store=review_store
    )
    assert outcome.status_code == 409
    assert outcome.body["code"] == listing_generation.FACTS_CHANGED_CODE
    assert outcome.body["overwrites_newer_values"] is False
    assert outcome.body["writes"] == 0
    assert generation_store.writes == []

    # 新值原样保留；旧计划没有把它改回去。
    effective = listing_generation._effective_facts(
        review_store.list_facts(SCOPE_ID, PRODUCT_ID)
    )
    small = next(
        row
        for row in effective.values()
        if row["attribute"] == "weight" and row["scope_key"] == "sku:sku-small"
    )
    assert small["value"] == "560"


def test_drill_fact_needing_recheck_during_generation_aborts(
    workflow_store: Any, review_store: Any, generation_store: Any, listing_source: Any
) -> None:
    snapshot, revision = ready(review_store, workflow_store)
    planned = plan(generation_store, review_store, listing_source)
    plan_object = planned.plan
    assert plan_object is not None

    ingested = evidence_review.ingest_observation(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        attribute_code="weight",
        caliber="net",
        scope="sku",
        value="580",
        unit="g",
        expected_revision=revision,
        thread_id=snapshot["thread_id"],
        applicable_sku_ids=["sku-small"],
        store=review_store,
    )
    assert ingested.status_code == 200, ingested.body

    outcome = listing_generation.commit_generation(
        plan_object, store=generation_store, review_store=review_store
    )
    assert outcome.status_code == 409
    assert outcome.body["code"] == listing_generation.FACTS_CHANGED_CODE
    assert outcome.body["drift"]["reason"] in (
        "profile_revision_changed",
        "gate_no_longer_ready",
    )
    assert outcome.body["overwrites_newer_values"] is False
    assert generation_store.writes == []


def test_history_is_complete_and_append_only(
    workflow_store: Any, review_store: Any, generation_store: Any, listing_source: Any
) -> None:
    ready(review_store, workflow_store)
    generate(generation_store, review_store, listing_source)
    state = listing_generation.read_generation_state(
        scope_id=SCOPE_ID, product_id=PRODUCT_ID, store=generation_store
    )
    kinds = [item["kind"] for item in state["history"]]
    assert listing_generation.EVENT_DRAFT_GENERATED in kinds
    assert not (keys_of(state) & set(FORBIDDEN_KEYS))


def test_store_error_becomes_503(
    generation_admin: Admin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """存储不可用必须转成 503，不能漏成 500。"""

    class BrokenStore(listing_generation.GenerationStore):
        def find_draft(self, scope_id, draft_id):
            raise listing_generation.GenerationStoreError("broken")

        def find_draft_version(self, scope_id, listing_id, version):
            raise listing_generation.GenerationStoreError("broken")

        def list_drafts(self, scope_id, product_id=None, listing_id=None):
            raise listing_generation.GenerationStoreError("broken")

        def list_citations(self, scope_id, draft_id):
            raise listing_generation.GenerationStoreError("broken")

        def list_impacts(self, scope_id, product_id=None, listing_id=None):
            raise listing_generation.GenerationStoreError("broken")

        def list_events(self, scope_id, product_id=None, listing_id=None):
            raise listing_generation.GenerationStoreError("broken")

        def commit(self, bundle):
            raise listing_generation.GenerationStoreError("broken")

    monkeypatch.setattr(listing_generation, "_STORE", BrokenStore())
    response = generation_admin.get(DRAFTS_PATH.format(product_id="prd-any"))
    assert response.status_code == 503


# --- HTTP --------------------------------------------------------------


def create_product(admin: Admin, name: str, code: str, key: str) -> dict[str, Any]:
    response = admin.post(PRODUCTS_PATH, {"name": name, "internal_code": code}, key)
    assert response.status_code == 201, response.text
    return response.json()


def create_sku_with_options(
    admin: Admin, product_id: str, color: str, size: str, key: str
) -> dict[str, Any]:
    response = admin.post(
        f"{PRODUCTS_PATH}/{product_id}/skus",
        {
            "options": [
                {"name": "Color", "value": color},
                {"name": "Size", "value": size},
            ],
            "registration_basis": "devflow 验收：刊登生成夹具",
        },
        key,
    )
    assert response.status_code == 201, response.text
    return response.json()


def upload_sample_materials(admin: Admin, sample_id: str, key: str) -> list[str]:
    materials = conflict_analysis.fixture_materials(sample_id)
    assert materials, f"样本 {sample_id} 没有夹具资料"
    asset_ids: list[str] = []
    for index, material in enumerate(materials, start=1):
        uploaded = admin.upload(
            filename=material.title,
            content=material.data,
            content_type=material.mime_type,
            idem_key=f"{key}-{index}",
        )
        assert uploaded.status_code == 201, uploaded.text
        asset_ids.append(uploaded.json()["asset_id"])
    return asset_ids


def attach_size_chart(admin: Admin, product_id: str, key: str) -> str:
    uploaded = admin.upload(
        filename="规格参数表.png",
        content=LARGE_PNG,
        content_type="image/png",
        idem_key=f"{key}-asset",
    )
    assert uploaded.status_code == 201, uploaded.text
    linked = admin.post(
        f"{PRODUCTS_PATH}/{product_id}/images",
        {
            "asset_id": uploaded.json()["asset_id"],
            "target_type": "product",
            "sku_id": None,
            "purpose": "size_chart",
        },
        f"{key}-image",
    )
    assert linked.status_code == 201, linked.text
    return linked.json()["image_id"]


def http_setup(
    admin: Admin, key: str = "idem"
) -> tuple[str, str, list[str], list[dict[str, Any]]]:
    product = create_product(
        admin, "devflow-listing-backpack", "devflow-listing-product", f"{key}-product"
    )
    product_id = product["product_id"]
    small = create_sku_with_options(admin, product_id, "黑色", "小号", f"{key}-sku-small")
    large = create_sku_with_options(admin, product_id, "黑色", "大号", f"{key}-sku-large")
    image_id = attach_size_chart(admin, product_id, f"{key}-size-chart")
    asset_ids = upload_sample_materials(admin, COMPLETE_SAMPLE_ID, f"{key}-material")
    variants = [
        {"sku_id": small["sku_id"], "options": small["options"]},
        {"sku_id": large["sku_id"], "options": large["options"]},
    ]
    listing_generation.listings.variants = variants
    return product_id, image_id, asset_ids, variants


def run_http_workflow(
    admin: Admin, product_id: str, image_id: str, asset_ids: list[str], key: str
) -> dict[str, Any]:
    response = admin.post(
        WORKFLOW_PATH.format(product_id=product_id),
        {
            "asset_ids": asset_ids,
            "image_id": image_id,
            "sample_id": COMPLETE_SAMPLE_ID,
            "template_version": TEMPLATE_VERSION,
            "output_contract_version": OUTPUT_CONTRACT_VERSION,
            "task_id": TASK_ID,
            "input_generation": 1,
            "input_revision": 1,
        },
        key,
    )
    assert response.status_code == 200, response.text
    return response.json()


def http_seed_confirmed(admin: Admin, product_id: str, snapshot: dict[str, Any]) -> int:
    """走 HTTP 的人工采纳路径把完整样本确认成事实。"""
    carrier = issue_by_code(snapshot, "SCOPE_DIFFERS")["issue_key"]
    unknown_issue = issue_by_code(snapshot, "SCOPE_UNKNOWN")["issue_key"]
    claim_issue = issue_by_code(snapshot, "CLAIM_SEMANTIC_DIFFERENCE")["issue_key"]
    revision = 0
    steps = (
        ("fabric", CANDIDATE_FABRIC, carrier),
        ("fiber", CANDIDATE_FIBER, carrier),
        ("w520", CANDIDATE_520, carrier),
        ("w680", CANDIDATE_680, carrier),
        ("cap20", CANDIDATE_CAP20, carrier),
        ("cap30", CANDIDATE_CAP30, carrier),
        ("w650", CANDIDATE_650, unknown_issue),
    )
    for name, candidate_id, issue_key in steps:
        response = admin.post(
            DECISIONS_PATH.format(product_id=product_id),
            {
                "thread_id": snapshot["thread_id"],
                "issue_key": issue_key,
                "decision": "accept",
                "candidate_id": candidate_id,
                "reason": "证据一致，按证据核实。",
                "expected_revision": revision,
            },
            f"http-seed-{name}",
        )
        assert response.status_code == 200, response.text
        revision = int(response.json()["revision"])

    response = admin.post(
        DECISIONS_PATH.format(product_id=product_id),
        {
            "thread_id": snapshot["thread_id"],
            "issue_key": claim_issue,
            "decision": "accept",
            "candidate_id": CANDIDATE_CLAIM,
            "reason": "只确认面料表面防泼水这一档。",
            "expected_revision": revision,
        },
        "http-seed-claim",
    )
    assert response.status_code == 200, response.text
    revision = int(response.json()["revision"])

    response = admin.post(
        DECISIONS_PATH.format(product_id=product_id),
        {
            "thread_id": snapshot["thread_id"],
            "issue_key": claim_issue,
            "decision": "recheck",
            "recheck_passed": True,
            "reason": "复查通过：整款防水声明已从正文移除。",
            "expected_revision": revision,
        },
        "http-seed-claim-recheck",
    )
    assert response.status_code == 200, response.text
    return int(response.json()["revision"])


def test_http_generate_read_and_impact(generation_admin: Admin) -> None:
    product_id, image_id, asset_ids, _variants = http_setup(generation_admin, "http-g")
    snapshot = run_http_workflow(
        generation_admin, product_id, image_id, asset_ids, "http-g-run"
    )
    opened = generation_admin.post(
        SESSIONS_PATH.format(product_id=product_id),
        {"thread_id": snapshot["thread_id"]},
        "http-g-session",
    )
    assert opened.status_code == 200, opened.text
    http_seed_confirmed(generation_admin, product_id, snapshot)

    drafts_path = DRAFTS_PATH.format(product_id=product_id)
    generated = generation_admin.post(drafts_path, {}, "http-g-draft")
    assert generated.status_code == 200, generated.text
    body = generated.json()
    assert body["usable"] is True
    assert body["approved"] is False
    assert body["listing_approved"] is False
    assert body["approved_for_export"] is False
    assert body["guarantees"]["machine_may_confirm"] is False
    assert body["citations"]
    assert not (keys_of(body) & set(FORBIDDEN_KEYS))

    # 重放同一请求：HTTP 幂等记录直接返回原结果，不再写第二份草稿。
    replayed = generation_admin.post(drafts_path, {}, "http-g-draft")
    assert replayed.status_code == 200, replayed.text
    assert replayed.json()["draft"]["draft_id"] == body["draft"]["draft_id"]

    listed = generation_admin.get(drafts_path)
    assert listed.status_code == 200, listed.text
    assert listed.json()["current_draft"]["draft_id"] == body["draft"]["draft_id"]

    impact_path = IMPACT_PATH.format(product_id=product_id)
    marked = generation_admin.post(
        impact_path,
        {"supply_changes": [{"field": "price", "old": "38", "new": "42"}]},
        "http-g-impact",
    )
    assert marked.status_code == 200, marked.text
    assert marked.json()["supply_content_rewritten"] is False
    assert marked.json()["content_rewritten"] is False

    viewed = generation_admin.get(impact_path)
    assert viewed.status_code == 200, viewed.text
    assert viewed.json()["supply_content_rewritten"] is False


def test_http_auth_csrf_and_validation(generation_admin: Admin) -> None:
    product_id, image_id, asset_ids, _variants = http_setup(generation_admin, "http-v")
    snapshot = run_http_workflow(
        generation_admin, product_id, image_id, asset_ids, "http-v-run"
    )
    opened = generation_admin.post(
        SESSIONS_PATH.format(product_id=product_id),
        {"thread_id": snapshot["thread_id"]},
        "http-v-session",
    )
    assert opened.status_code == 200, opened.text
    path = DRAFTS_PATH.format(product_id=product_id)
    body: dict[str, Any] = {}

    anonymous = TestClient(main.app)
    unauthenticated = anonymous.post(path, json=body, headers={"Origin": ALLOWED_ORIGIN})
    assert unauthenticated.status_code == 401

    missing_key = generation_admin.post(path, body, None)
    assert missing_key.status_code == 400

    no_csrf = generation_admin.client.post(
        path,
        json=body,
        headers={
            "Origin": ALLOWED_ORIGIN,
            main.IDEMPOTENCY_HEADER_NAME: "http-v-nocsrf",
        },
    )
    assert no_csrf.status_code == 403

    bad_origin = generation_admin.client.post(
        path,
        json=body,
        headers={
            "Origin": "http://evil.example",
            main.CSRF_HEADER_NAME: generation_admin.csrf,
            main.IDEMPOTENCY_HEADER_NAME: "http-v-origin",
        },
    )
    assert bad_origin.status_code == 403

    # 阻断项未处理：只读阶段拒绝，不写任何记录。
    blocked = generation_admin.post(path, body, "http-v-blocked")
    assert blocked.status_code == 409
    assert blocked.json()["code"] == listing_generation.BLOCKING_ISSUES_OPEN_CODE

    # 未知风格在只读阶段拒绝。
    bad_style = generation_admin.post(path, {"style": "salesy"}, "http-v-style")
    assert bad_style.status_code == 422
    assert bad_style.json()["code"] == listing_generation.OUTPUT_INVALID_CODE
    assert snapshot["thread_id"]
