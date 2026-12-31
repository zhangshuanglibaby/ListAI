"""#31 本地模拟预览与整款导出预检的接口契约测试（不需要 Docker）。

用内存替身替换会话、工作台、商品、SKU、图片与任务存储；#30 的审批存储、#29 的修订存储、
#28 的生成存储、#22 的核实存储与 #21 的检查点存储都使用模块自带的内存替身
（PostgreSQL 实现与之逐条对应，本模块不新增任何落库表面，真实迁移未在本机执行）。
全部候选与语义判断只来自内置回放，不联网、不调用付费模型。

本文件同时钉住四条边界：

- **不新增置真路径**：本模块对审批存储、核实存储、刊登与售价只有读权限；
  ``approved`` 仍只能由 #30 的人工 ``approve`` 置真，``confirmed`` 仍只能由 #22 的人工
  ``accept`` / ``correct`` 置真，``approved_for_export`` 恒为假；
- **预检复用 #30 的同一套时效判定**：``claim_review._approval_currency`` 被原样调用，
  本模块不另写一份「批准是否还有效」的逻辑；
- **只用受控本地图片**：预览只输出受控读取入口，不拼公开图链，不访问外部服务；
- **本任务不写文件**：不生成任何导出文件，也不落任何预检记录。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.claim_review as claim_review
import app.evidence_review as evidence_review
import app.listing_generation as listing_generation
import app.listing_revisions as listing_revisions
import app.local_preview as local_preview
import app.main as main
import app.understanding_workflow as understanding_workflow
from app import conflict_analysis, listings
from test_claim_review_contract import PriceRecord
from test_image_contract import ALLOWED_ORIGIN, Admin
from test_listing_generation_contract import (  # 复用 #28 的夹具与人工确认路径
    CANDIDATE_520,
    CANDIDATE_650,
    CANDIDATE_680,
    CANDIDATE_CAP20,
    CANDIDATE_CAP30,
    CANDIDATE_CLAIM,
    CANDIDATE_FABRIC,
    CANDIDATE_FIBER,
    COMPLETE_SAMPLE_ID,
    IMAGE_ID,
    OUTPUT_CONTRACT_VERSION,
    TEMPLATE_VERSION,
    FakeListingRecord,
    FakeSku,
    FakeTasks,
    ListableProducts,
    admin,  # noqa: F401  pytest 夹具
    fake_assets,  # noqa: F401  pytest 夹具
    fake_images,  # noqa: F401  pytest 夹具
    fake_products,  # noqa: F401  pytest 夹具
    fake_skus,  # noqa: F401  pytest 夹具
    generation_store,  # noqa: F401  pytest 夹具
    issue_by_code,
    private_root,  # noqa: F401  pytest 夹具
    review_store,  # noqa: F401  pytest 夹具
    workflow_store,  # noqa: F401  pytest 夹具
)

SCOPE_ID = "normal"
PRODUCT_A = "prd-preview-a"
PRODUCT_B = "prd-preview-b"
LISTING_A = "lst-preview-a"
LISTING_B = "lst-preview-b"
TASK_A = "tsk-preview-a"
TASK_B = "tsk-preview-b"

EXPORTS_PREVIEW_PATH = "/api/v1/exports/preview"
EXPORTS_SELECTION_PATH = "/api/v1/exports/preview/selection"

WARNING_REASON = "该重量适用范围未知且未被文案采用，按企业规范记录理由后继续。"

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

# 本模块源码层面不得出现的写入口、外呼入口与历史改写入口。
FORBIDDEN_SOURCE_TOKENS = (
    "apply_decision",
    "write_variant_prices",
    "create_listing",
    "insert_observation",
    "ingest_observation",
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
    "socket",
    "http://",
    "https://",
    ".commit(",
    "UPDATE ",
    "DELETE ",
    "INSERT ",
    "approved_for_export\": True",
    "approved_for_export=True",
)

FIVE_SKUS = [
    FakeSku("sku-a-small", [{"name": "Color", "value": "黑色"}, {"name": "Size", "value": "小号"}]),
    FakeSku("sku-a-large", [{"name": "Color", "value": "黑色"}, {"name": "Size", "value": "大号"}]),
    FakeSku("sku-a-medium", [{"name": "Color", "value": "黑色"}, {"name": "Size", "value": "中号"}]),
    FakeSku(
        "sku-a-blue-small", [{"name": "Color", "value": "蓝色"}, {"name": "Size", "value": "小号"}]
    ),
    FakeSku(
        "sku-a-blue-large", [{"name": "Color", "value": "蓝色"}, {"name": "Size", "value": "大号"}]
    ),
]
TWO_SKUS = [
    FakeSku("sku-b-small", [{"name": "Color", "value": "黑色"}, {"name": "Size", "value": "小号"}]),
    FakeSku("sku-b-large", [{"name": "Color", "value": "黑色"}, {"name": "Size", "value": "大号"}]),
]
A_EXTRA_SKUS = ["sku-a-medium", "sku-a-blue-small", "sku-a-blue-large"]


# --- 替身 ---------------------------------------------------------------


class MultiListingSource:
    """只读刊登来源：按商品给出刊登记录与变体售价；#31 不得创建或修改任何刊登或金额。"""

    ListingStoreError = listings.ListingStoreError

    def __init__(self) -> None:
        self.records: dict[str, FakeListingRecord] = {}
        self.prices: dict[str, list[PriceRecord]] = {}
        self.price_reads = 0
        self.find_calls = 0

    def add(self, product_id: str, record: FakeListingRecord, prices: list[PriceRecord]) -> None:
        self.records[product_id] = record
        self.prices[product_id] = list(prices)

    def find_listing_by_product(self, scope_id: str, product_id: str) -> Any | None:
        self.find_calls += 1
        record = self.records.get(product_id)
        if record is None or record.scope_id != scope_id:
            return None
        return record

    def get_variant_prices(self, scope_id: str, listing_id: str) -> tuple[PriceRecord, ...]:
        self.price_reads += 1
        for product_id, record in self.records.items():
            if record.listing_id == listing_id and record.scope_id == scope_id:
                return tuple(self.prices.get(product_id) or [])
        return ()


def _listing_record(product_id: str, listing_id: str, skus: list[FakeSku]) -> FakeListingRecord:
    return FakeListingRecord(
        listing_id=listing_id,
        scope_id=SCOPE_ID,
        product_id=product_id,
        handle=f"backpack-{product_id}",
        variants=tuple(
            {"sku_id": sku.sku_id, "options": [dict(option) for option in sku.options]}
            for sku in skus
        ),
    )


def _prices(skus: list[FakeSku], *, skip: set[str] | None = None) -> list[PriceRecord]:
    skip = skip or set()
    return [
        PriceRecord(sku.sku_id, f"{38 + index}.00")
        for index, sku in enumerate(skus)
        if sku.sku_id not in skip
    ]


# --- 夹具 ---------------------------------------------------------------


@pytest.fixture()
def claim_store() -> Any:
    memory = claim_review.InMemoryClaimReviewStore()
    claim_review.bind_store(memory)
    try:
        yield memory
    finally:
        claim_review.bind_store(None)


@pytest.fixture()
def revision_store() -> Any:
    memory = listing_revisions.InMemoryRevisionStore()
    listing_revisions.bind_store(memory)
    try:
        yield memory
    finally:
        listing_revisions.bind_store(None)


@pytest.fixture()
def listing_source() -> MultiListingSource:
    return MultiListingSource()


@pytest.fixture()
def preview_admin(
    admin: Admin,  # noqa: F811
    fake_products: Any,  # noqa: F811
    fake_images: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    workflow_store: Any,  # noqa: F811
    review_store: Any,  # noqa: F811
    generation_store: Any,  # noqa: F811
    revision_store: Any,  # noqa: F811
    claim_store: Any,  # noqa: F811
    listing_source: MultiListingSource,
) -> Admin:
    monkeypatch.setattr(main, "products", ListableProducts())
    monkeypatch.setattr(main, "tasks", FakeTasks())
    monkeypatch.setattr(listing_generation, "listings", listing_source)
    monkeypatch.setattr(listing_revisions, "listings", listing_source)
    monkeypatch.setattr(claim_review, "listings", listing_source)
    return admin


# --- 播种：走真实的人工路径 ---------------------------------------------


def _decide(
    review_store: Any,
    workflow_store: Any,
    *,
    product_id: str,
    thread_id: str,
    issue_key: str,
    decision: str,
    decision_key: str,
    expected_revision: int,
    **extra: Any,
):
    outcome = evidence_review.apply_decision(
        scope_id=SCOPE_ID,
        product_id=product_id,
        thread_id=thread_id,
        issue_key=issue_key,
        decision=decision,
        decision_key=decision_key,
        expected_revision=expected_revision,
        reason="证据一致，按证据核实。",
        actor="admin",
        store=review_store,
        workflow_store=workflow_store,
        **extra,
    )
    assert outcome.status_code == 200, outcome.body
    return int(outcome.body["revision"])


def seed_product(
    *,
    product_id: str,
    listing_id: str,
    task_id: str,
    skus: list[FakeSku],
    extra_sku_ids: list[str],
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    listing_source: MultiListingSource,
) -> dict[str, Any]:
    """确认事实 → 生成候选 → 建立第一版手稿；全部走真实的人工与业务入口。"""
    outcome = understanding_workflow.run_workflow(
        scope_id=SCOPE_ID,
        product_id=product_id,
        task_id=task_id,
        input_generation=1,
        input_revision=1,
        materials=list(conflict_analysis.fixture_materials(COMPLETE_SAMPLE_ID)),
        image_id=IMAGE_ID,
        active_skus=list(skus),
        sample_id=COMPLETE_SAMPLE_ID,
        template_version=TEMPLATE_VERSION,
        output_contract_version=OUTPUT_CONTRACT_VERSION,
        store=workflow_store,
        record_call=lambda row: None,
    )
    assert outcome.status_code == 200, outcome.body
    snapshot = outcome.body

    registered = evidence_review.register_session(
        scope_id=SCOPE_ID,
        product_id=product_id,
        thread_id=snapshot["thread_id"],
        store=review_store,
        workflow_store=workflow_store,
    )
    assert registered.status_code == 200, registered.body

    carrier = issue_by_code(snapshot, "SCOPE_DIFFERS")["issue_key"]
    unknown_issue = issue_by_code(snapshot, "SCOPE_UNKNOWN")["issue_key"]
    claim_issue = issue_by_code(snapshot, "CLAIM_SEMANTIC_DIFFERENCE")["issue_key"]

    revision = 0
    for name, candidate_id, issue_key in (
        ("fabric", CANDIDATE_FABRIC, carrier),
        ("fiber", CANDIDATE_FIBER, carrier),
        ("w520", CANDIDATE_520, carrier),
        ("w680", CANDIDATE_680, carrier),
        ("cap20", CANDIDATE_CAP20, carrier),
        ("cap30", CANDIDATE_CAP30, carrier),
        ("w650", CANDIDATE_650, unknown_issue),
    ):
        revision = _decide(
            review_store,
            workflow_store,
            product_id=product_id,
            thread_id=snapshot["thread_id"],
            issue_key=issue_key,
            decision="accept",
            decision_key=f"{product_id}-{name}",
            expected_revision=revision,
            candidate_id=candidate_id,
        )

    if extra_sku_ids:
        # 夹具只覆盖两个规格；其余规格的净重用人工修正路径挂在必填缺失问题上，
        # 再补一条复查通过。``confirmed`` 仍然只由 apply_decision 的人工分支置真。
        required_issue = issue_by_code(snapshot, "REQUIRED_MISSING")["issue_key"]
        revision = _decide(
            review_store,
            workflow_store,
            product_id=product_id,
            thread_id=snapshot["thread_id"],
            issue_key=required_issue,
            decision="correct",
            decision_key=f"{product_id}-extra-weight",
            expected_revision=revision,
            candidate_id=CANDIDATE_520,
            corrected_value="520",
            corrected_unit="g",
            corrected_scope="sku",
            applicable_sku_ids=list(extra_sku_ids),
        )
        revision = _decide(
            review_store,
            workflow_store,
            product_id=product_id,
            thread_id=snapshot["thread_id"],
            issue_key=required_issue,
            decision="recheck",
            decision_key=f"{product_id}-extra-weight-recheck",
            expected_revision=revision,
            recheck_passed=True,
        )

    revision = _decide(
        review_store,
        workflow_store,
        product_id=product_id,
        thread_id=snapshot["thread_id"],
        issue_key=claim_issue,
        decision="accept",
        decision_key=f"{product_id}-claim",
        expected_revision=revision,
        candidate_id=CANDIDATE_CLAIM,
    )
    revision = _decide(
        review_store,
        workflow_store,
        product_id=product_id,
        thread_id=snapshot["thread_id"],
        issue_key=claim_issue,
        decision="recheck",
        decision_key=f"{product_id}-claim-recheck",
        expected_revision=revision,
        recheck_passed=True,
    )

    listing_source.add(
        product_id, _listing_record(product_id, listing_id, skus), _prices(skus)
    )

    draft = listing_generation.generate_listing_draft(
        scope_id=SCOPE_ID,
        product_id=product_id,
        store=generation_store,
        review_store=review_store,
        listing_source=listing_source,
    )
    assert draft.status_code == 200, draft.body

    seeded = listing_revisions.create_seed_revision(
        scope_id=SCOPE_ID,
        product_id=product_id,
        draft_id=draft.body["draft"]["draft_id"],
        store=revision_store,
        generation_store=generation_store,
        review_store=review_store,
        listing_source=listing_source,
    )
    assert seeded.status_code == 201, seeded.body
    return {"revision": seeded.body["revision"], "fact_revision": revision}


def approve(
    *,
    product_id: str,
    claim_store: Any,
    revision_store: Any,
    review_store: Any,
    listing_source: MultiListingSource,
    key: str,
):
    """走 #30 的唯一人工批准路径；``approved`` 只在这里被置真。"""
    state = claim_review.read_review_state(
        scope_id=SCOPE_ID,
        product_id=product_id,
        store=claim_store,
        revision_store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
    )
    verification = state["review"]
    reasons = {item["finding_id"]: WARNING_REASON for item in verification["warnings"]}
    outcome = claim_review.record_decision(
        scope_id=SCOPE_ID,
        product_id=product_id,
        decision="approve",
        idempotency_key=key,
        actor="admin",
        expected_version=int(verification["current_version"]),
        store=claim_store,
        revision_store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
        warning_reasons=reasons,
    )
    return outcome, verification


@dataclass
class Scene:
    listing_source: MultiListingSource
    claim_store: Any
    revision_store: Any
    review_store: Any
    generation_store: Any
    workflow_store: Any
    a: dict[str, Any]
    b: dict[str, Any]


def seed_scene(
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    *,
    skip_a_prices: set[str] | None = None,
) -> Scene:
    a = seed_product(
        product_id=PRODUCT_A,
        listing_id=LISTING_A,
        task_id=TASK_A,
        skus=FIVE_SKUS,
        extra_sku_ids=A_EXTRA_SKUS,
        workflow_store=workflow_store,
        review_store=review_store,
        generation_store=generation_store,
        revision_store=revision_store,
        listing_source=listing_source,
    )
    b = seed_product(
        product_id=PRODUCT_B,
        listing_id=LISTING_B,
        task_id=TASK_B,
        skus=TWO_SKUS,
        extra_sku_ids=[],
        workflow_store=workflow_store,
        review_store=review_store,
        generation_store=generation_store,
        revision_store=revision_store,
        listing_source=listing_source,
    )
    if skip_a_prices:
        listing_source.prices[PRODUCT_A] = _prices(FIVE_SKUS, skip=skip_a_prices)
    return Scene(
        listing_source=listing_source,
        claim_store=claim_store,
        revision_store=revision_store,
        review_store=review_store,
        generation_store=generation_store,
        workflow_store=workflow_store,
        a=a,
        b=b,
    )


def preview_of(scene: Scene, **extra: Any):
    return local_preview.read_preview(
        scope_id=SCOPE_ID,
        targets=[
            {"product_id": PRODUCT_A, "listing_id": LISTING_A},
            {"product_id": PRODUCT_B, "listing_id": LISTING_B},
        ],
        store=scene.claim_store,
        revision_store=scene.revision_store,
        review_store=scene.review_store,
        listing_source=scene.listing_source,
        **extra,
    )


def select_of(scene: Scene, preview: dict[str, Any], selection: Any, ack: Any = True):
    return local_preview.verify_selection(
        scope_id=SCOPE_ID,
        targets=[
            {"product_id": PRODUCT_A, "listing_id": LISTING_A},
            {"product_id": PRODUCT_B, "listing_id": LISTING_B},
        ],
        preview_id=preview["preview_id"],
        preview_digest=preview["preview_digest"],
        selection=selection,
        ack_no_images=ack,
        store=scene.claim_store,
        revision_store=scene.revision_store,
        review_store=scene.review_store,
        listing_source=scene.listing_source,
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


def product_of(preview: dict[str, Any], product_id: str) -> dict[str, Any]:
    for item in preview["products"]:
        if item["product_id"] == product_id:
            return item
    raise AssertionError(f"预检里没有商品 {product_id}")


# --- 路由与源码边界 -----------------------------------------------------


def test_routes_are_registered() -> None:
    paths = main.app.openapi()["paths"]
    assert EXPORTS_PREVIEW_PATH in paths
    assert EXPORTS_SELECTION_PATH in paths
    assert "post" in paths[EXPORTS_PREVIEW_PATH]
    assert "post" in paths[EXPORTS_SELECTION_PATH]


def test_module_has_no_duplicate_top_level_names() -> None:
    source = open(local_preview.__file__, encoding="utf-8").read()
    names = re.findall(r"^(?:def|class) (\w+)", source, re.MULTILINE)
    duplicates = sorted({name for name in names if names.count(name) > 1})
    assert duplicates == []


def test_source_never_writes_or_calls_out() -> None:
    source = open(local_preview.__file__, encoding="utf-8").read()
    for token in FORBIDDEN_SOURCE_TOKENS:
        assert token not in source, f"源码里不得出现 {token!r}"


def test_preview_and_selection_never_set_any_approval_or_confirmation_flag(
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
) -> None:
    scene = seed_scene(
        workflow_store,
        review_store,
        generation_store,
        revision_store,
        claim_store,
        listing_source,
    )
    approve(
        product_id=PRODUCT_B,
        claim_store=claim_store,
        revision_store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
        key="approve-b",
    )
    facts_before = len(review_store.list_facts(SCOPE_ID, PRODUCT_B))
    records_before = len(claim_store.list_records(SCOPE_ID, PRODUCT_B, LISTING_B))
    revisions_before = len(revision_store.list_revisions(SCOPE_ID, PRODUCT_B, LISTING_B))
    writes_before = list(claim_store.writes)

    outcome = preview_of(scene)
    assert outcome.succeeded
    preview = outcome.body
    selection = select_of(
        scene, preview, [{"product_id": PRODUCT_B, "sku_ids": ["sku-b-small", "sku-b-large"]}]
    )
    assert selection.succeeded

    # 预检与选择都不写任何东西。
    assert claim_store.writes == writes_before
    assert len(claim_store.list_records(SCOPE_ID, PRODUCT_B, LISTING_B)) == records_before
    assert len(review_store.list_facts(SCOPE_ID, PRODUCT_B)) == facts_before
    assert len(revision_store.list_revisions(SCOPE_ID, PRODUCT_B, LISTING_B)) == revisions_before

    # 任何路径都不会把导出批准置真。
    assert preview["guarantees"]["approved_for_export"] is False
    assert preview["guarantees"]["may_set_approved"] is False
    assert preview["guarantees"]["may_set_approved_for_export"] is False
    assert preview["guarantees"]["may_set_confirmed"] is False
    assert preview["guarantees"]["no_file_written"] is True
    assert preview["guarantees"]["no_export_generated"] is True
    assert selection.body["guarantees"]["approved_for_export"] is False
    assert selection.body["export_written"] is False
    assert selection.body["file_created"] is False
    assert selection.body["export_id"] is None
    for item in preview["products"]:
        assert item["approval"] is None or item["approval"]["approved_for_export"] is False
    assert not (keys_of(preview) & set(FORBIDDEN_KEYS))


def test_preview_reuses_the_claim_review_approval_currency(
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
) -> None:
    scene = seed_scene(
        workflow_store,
        review_store,
        generation_store,
        revision_store,
        claim_store,
        listing_source,
    )
    approve(
        product_id=PRODUCT_B,
        claim_store=claim_store,
        revision_store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
        key="approve-b",
    )
    preview = preview_of(scene).body
    item = product_of(preview, PRODUCT_B)

    # 预检输出的时效结论就是 #30 的那一套：逐维比对七个绑定维度。
    records = claim_store.list_records(SCOPE_ID, PRODUCT_B, LISTING_B)
    current = max(
        revision_store.list_revisions(SCOPE_ID, PRODUCT_B, LISTING_B),
        key=lambda row: int(row["version"]),
    )
    view = listing_generation._listing_view(
        listing_source.find_listing_by_product(SCOPE_ID, PRODUCT_B)
    )
    context = claim_review._context(
        listing_source, review_store, SCOPE_ID, PRODUCT_B, view
    )
    expected = claim_review._approval_currency(records[-1], current, context)
    assert item["approval_currency"] == expected
    assert expected["current"] is True
    assert expected["rule"] == claim_review.RULE_REVIEW_CURRENT

    # 逐维绑定都在预检的上下文里可查。
    for dimension in (
        "fact_revision",
        "listing_revision",
        "rule_set_digest",
        "variant_set_digest",
        "price_digest",
    ):
        assert dimension in item["context"]
    assert item["binding"]["content_digest"]
    assert item["binding"]["approval_context_digest"]


# --- 验收条件 1：本地模拟与受控本地图片 ---------------------------------


def test_local_simulation_and_no_export_notices_are_shown(
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
) -> None:
    scene = seed_scene(
        workflow_store,
        review_store,
        generation_store,
        revision_store,
        claim_store,
        listing_source,
    )
    preview = preview_of(scene).body
    assert preview["notices"]["local_simulation"] == "本地模拟 · 非店铺页面"
    assert preview["notices"]["images"] == "仅预览，不随 CSV 导出"
    assert preview["notices"]["final_status_label"] == "本地校验通过 · 无图草稿"
    for item in preview["products"]:
        assert item["image_notice"] == "仅预览，不随 CSV 导出"
    assert preview["export_contract"]["written"] is False
    assert preview["export_contract"]["preview_only"] is True
    assert preview["export_contract"]["image_columns"] == []
    assert preview["export_contract"]["contains_image_links"] is False
    assert preview["export_contract"]["contains_local_paths"] is False
    assert preview["no_image_confirmation"]["csv_contains_images"] is False


def test_preview_only_uses_controlled_local_images_and_placeholders(
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    admin: Admin,  # noqa: F811
    fake_images: Any,  # noqa: F811
) -> None:
    scene = seed_scene(
        workflow_store,
        review_store,
        generation_store,
        revision_store,
        claim_store,
        listing_source,
    )
    # 没有任何图片关联时：只有占位说明，没有虚构图片。
    empty = preview_of(scene).body
    for item in empty["products"]:
        assert item["images"] == []
        assert item["image_count"] == 0
        assert item["image_placeholders"]
        reasons = {entry["reason"] for entry in item["image_placeholders"]}
        assert "NO_PRODUCT_IMAGE" in reasons
        assert "NO_SKU_IMAGE" in reasons
        for entry in item["image_placeholders"]:
            assert entry["placeholder"] == local_preview.IMAGE_PLACEHOLDER_TEXT

    # 关联一张受控本地图片后：输出受控读取入口，不含任何公开图链或磁盘地址。
    from test_image_contract import build_png, upload_image  # noqa: PLC0415

    uploaded = upload_image(
        admin, build_png(1200, 1200), "pv-img", filename="preview-main.png"
    )
    assert uploaded["asset_id"]
    from app import product_images  # noqa: PLC0415

    product_images.create_image_link(
        SCOPE_ID,
        PRODUCT_B,
        product_images.TARGET_PRODUCT,
        None,
        uploaded["asset_id"],
        product_images.PURPOSE_MAIN,
        uploaded["digest"],
        uploaded["mime_type"],
        uploaded["original_filename"],
        1200,
        1200,
        (),
        False,
    )

    with_image = preview_of(scene).body
    item = product_of(with_image, PRODUCT_B)
    assert item["image_count"] == 1
    image = item["images"][0]
    assert image["available"] is True
    assert image["content_path"] == f"/api/v1/assets/{uploaded['asset_id']}/content"
    assert image["content_scope"] == "controlled_local"
    assert image["notice"] == "仅预览，不随 CSV 导出"
    assert image["exported"] is False
    assert "storage_key" not in keys_of(item)
    # 有商品级图片后，规格级仍给占位说明。
    assert {entry["reason"] for entry in item["image_placeholders"]} == {"NO_SKU_IMAGE"}


# --- 验收条件 2：逐款重查与完整清单 -------------------------------------


def test_preview_reruns_approval_and_lists_every_variant_and_blocking_source(
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
) -> None:
    scene = seed_scene(
        workflow_store,
        review_store,
        generation_store,
        revision_store,
        claim_store,
        listing_source,
        skip_a_prices={"sku-a-medium"},
    )
    approve(
        product_id=PRODUCT_B,
        claim_store=claim_store,
        revision_store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
        key="approve-b",
    )
    preview = preview_of(scene).body
    a = product_of(preview, PRODUCT_A)
    b = product_of(preview, PRODUCT_B)

    # A：五个在册变体一个都不能省，缺价的那一个被单独点名。
    assert a["variant_count"] == 5
    assert [item["sku_id"] for item in a["variants"]] == [sku.sku_id for sku in FIVE_SKUS]
    assert a["eligible"] is False
    price_blocking = [
        item for item in a["blocking"] if item["source"] == local_preview.SOURCE_PRICE_REQUIRED
    ]
    assert [item["sku_ids"] for item in price_blocking] == [["sku-a-medium"]]
    assert price_blocking[0]["rule"] == claim_review.RULE_PRICE_REQUIRED
    assert price_blocking[0]["rule_source"]
    assert price_blocking[0]["rule_version"]
    assert a["blocked_sku_ids"] == ["sku-a-medium"]
    assert local_preview.SOURCE_APPROVAL_MISSING in a["blocking_sources"]
    assert local_preview.SOURCE_REQUIRED_CHECK_FAILED in a["blocking_sources"]
    assert "PRICE_REQUIRED" in a["blocking_rules"]
    assert "REVIEW_CURRENT" in a["blocking_rules"]
    medium = next(item for item in a["variants"] if item["sku_id"] == "sku-a-medium")
    assert medium["blocking"] is True
    assert medium["price"] is None
    assert medium["price_confirmed"] is False
    assert medium["problems"][0]["reason"] == "PRICE_MISSING"

    # B：合格，全部变体与批准都在。
    assert b["eligible"] is True
    assert b["blocking"] == []
    assert b["variant_count"] == 2
    assert b["approval"]["approved"] is True
    assert b["approval"]["approved_for_export"] is False
    assert b["required_checks_passed"] is True

    # 计数与排除清单。
    assert preview["counts"]["products"] == 2
    assert preview["counts"]["skus"] == 7
    assert preview["counts"]["eligible_products"] == 1
    assert preview["counts"]["excluded_products"] == 1
    assert preview["counts"]["eligible_skus"] == 2
    assert preview["counts"]["excluded_skus"] == 5
    assert preview["eligible_product_ids"] == [PRODUCT_B]
    assert [item["product_id"] for item in preview["excluded"]] == [PRODUCT_A]
    excluded = preview["excluded"][0]
    assert excluded["sources"]
    assert excluded["sku_ids"] == ["sku-a-medium"]
    assert excluded["variant_sku_ids"] == [sku.sku_id for sku in FIVE_SKUS]


def test_preview_reports_non_exported_fields_and_counts(
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
) -> None:
    scene = seed_scene(
        workflow_store,
        review_store,
        generation_store,
        revision_store,
        claim_store,
        listing_source,
    )
    preview = preview_of(scene).body
    item = product_of(preview, PRODUCT_B)
    fields = {entry["field"] for entry in item["non_exported_fields"]}
    for expected in (
        "supplier_quote",
        "inventory",
        "private_links",
        "local_paths",
        "seo_and_internal_editing",
        "listing_price",
        "field_sources",
        "revision_metadata",
    ):
        assert expected in fields
    for entry in item["non_exported_fields"]:
        assert entry["exported"] is False
        assert entry["reason"]
    assert item["exported_columns"] == list(local_preview.EXPORT_COLUMNS)
    assert preview["export_contract"]["columns"] == list(local_preview.EXPORT_COLUMNS)
    assert preview["counts"]["products"] == 2
    assert preview["counts"]["skus"] == 7


def test_preview_does_not_trust_stored_conclusions(
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
) -> None:
    """落库的手稿被改写后，预检仍然整束重跑并把它排除。"""
    scene = seed_scene(
        workflow_store,
        review_store,
        generation_store,
        revision_store,
        claim_store,
        listing_source,
    )
    approve(
        product_id=PRODUCT_B,
        claim_store=claim_store,
        revision_store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
        key="approve-b",
    )
    rows = revision_store.list_revisions(SCOPE_ID, PRODUCT_B, LISTING_B)
    latest = max(rows, key=lambda row: int(row["version"]))
    tampered = dict(latest)
    fields = [dict(block) for block in latest["fields"]]
    for block in fields:
        if block["field"] == "bullets":
            statements = [dict(item) for item in block["statements"]]
            statements[0] = {
                **statements[0],
                "text": "Fully waterproof for life.",
            }
            block["statements"] = statements
    tampered["fields"] = fields
    tampered["content_digest"] = listing_revisions._digest(
        listing_revisions._canonical_json(fields).encode("utf-8")
    )
    revision_store.revisions[tampered["revision_id"]] = tampered

    preview = preview_of(scene).body
    item = product_of(preview, PRODUCT_B)
    assert item["eligible"] is False
    assert local_preview.SOURCE_BLOCKING_FINDING in item["blocking_sources"]
    assert claim_review.RULE_CLAIM_SUPPORT in item["blocking_rules"]


# --- 验收条件 3：显式选择、无图确认与预检标识 ---------------------------


def test_selection_requires_explicit_eligible_subset_and_no_image_ack(
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
) -> None:
    scene = seed_scene(
        workflow_store,
        review_store,
        generation_store,
        revision_store,
        claim_store,
        listing_source,
        skip_a_prices={"sku-a-medium"},
    )
    approve(
        product_id=PRODUCT_B,
        claim_store=claim_store,
        revision_store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
        key="approve-b",
    )
    preview = preview_of(scene).body
    b_skus = [sku.sku_id for sku in TWO_SKUS]

    # 未选：不能继续。
    empty = select_of(scene, preview, [])
    assert empty.status_code == 422
    assert empty.body["code"] == local_preview.EMPTY_SELECTION_CODE
    missing = select_of(scene, preview, None)
    assert missing.status_code == 422

    # 未确认无图：不能继续。
    no_ack = select_of(scene, preview, [{"product_id": PRODUCT_B, "sku_ids": b_skus}], ack=False)
    assert no_ack.status_code == 422
    assert no_ack.body["code"] == local_preview.NO_IMAGE_ACK_REQUIRED_CODE
    assert no_ack.body["no_image_confirmation"]["required"] is True
    assert no_ack.body["no_image_confirmation"]["label"] == local_preview.NO_IMAGE_ACK_LABEL

    # 选了被排除的 A：拒绝。
    blocked = select_of(
        scene, preview, [{"product_id": PRODUCT_A, "sku_ids": [sku.sku_id for sku in FIVE_SKUS]}]
    )
    assert blocked.status_code == 409
    assert blocked.body["code"] == local_preview.SELECTION_NOT_ELIGIBLE_CODE
    assert blocked.body["not_eligible_product_ids"] == [PRODUCT_A]
    assert blocked.body["eligible_product_ids"] == [PRODUCT_B]

    # 显式选 B 并确认无图：通过，但仍然不写文件。
    ok = select_of(scene, preview, [{"product_id": PRODUCT_B, "sku_ids": b_skus}])
    assert ok.succeeded
    body = ok.body
    assert body["selection"]["product_ids"] == [PRODUCT_B]
    assert body["selection"]["sku_count"] == 2
    assert body["selection"]["explicit"] is True
    assert body["no_image_confirmation"]["acknowledged"] is True
    assert body["no_image_confirmation"]["csv_contains_images"] is False
    assert body["ready_for_export"] is True
    assert body["export_written"] is False
    assert body["file_created"] is False
    assert body["status_label"] == local_preview.PRECHECK_STATUS_LABEL


def test_selection_cannot_omit_a_registered_variant(
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
) -> None:
    scene = seed_scene(
        workflow_store,
        review_store,
        generation_store,
        revision_store,
        claim_store,
        listing_source,
    )
    approve(
        product_id=PRODUCT_B,
        claim_store=claim_store,
        revision_store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
        key="approve-b",
    )
    preview = preview_of(scene).body
    partial = select_of(scene, preview, [{"product_id": PRODUCT_B, "sku_ids": ["sku-b-small"]}])
    assert partial.status_code == 409
    assert partial.body["code"] == local_preview.VARIANT_SET_INCOMPLETE_CODE
    assert partial.body["missing_sku_ids"] == ["sku-b-large"]

    unknown = select_of(
        scene, preview, [{"product_id": PRODUCT_B, "sku_ids": ["sku-b-small", "sku-b-large", "sku-x"]}]
    )
    assert unknown.status_code == 409
    assert unknown.body["unexpected_sku_ids"] == ["sku-x"]

    not_in_preview = select_of(scene, preview, [{"product_id": "prd-unknown", "sku_ids": []}])
    assert not_in_preview.status_code == 422
    assert not_in_preview.body["code"] == local_preview.SELECTION_UNKNOWN_PRODUCT_CODE


def test_preview_identity_binds_target_versions_full_set_and_exclusions(
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
) -> None:
    scene = seed_scene(
        workflow_store,
        review_store,
        generation_store,
        revision_store,
        claim_store,
        listing_source,
        skip_a_prices={"sku-a-medium"},
    )
    approve(
        product_id=PRODUCT_B,
        claim_store=claim_store,
        revision_store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
        key="approve-b",
    )
    preview = preview_of(scene).body
    binding = preview["binding"]
    assert binding["targets"] == [
        {
            "product_id": PRODUCT_A,
            "listing_id": LISTING_A,
            "revision_id": None,
            "revision_version": None,
        },
        {
            "product_id": PRODUCT_B,
            "listing_id": LISTING_B,
            "revision_id": None,
            "revision_version": None,
        },
    ]
    assert binding["full_set"] == {
        PRODUCT_A: [sku.sku_id for sku in FIVE_SKUS],
        PRODUCT_B: [sku.sku_id for sku in TWO_SKUS],
    }
    assert [item["product_id"] for item in binding["exclusions"]] == [PRODUCT_A]
    for item in binding["bindings"]:
        assert item["target_revision_id"]
        assert item["target_revision_version"] == 1
        assert item["variant_set_digest"]
        assert item["price_digest"]
        assert item["content_digest"]
    assert preview["preview_id"].startswith("prv-")
    assert preview["preview_digest"]
    # 同一上下文重复预检：同一个标识（确定性推导，不落库）。
    again = preview_of(scene).body
    assert again["preview_id"] == preview["preview_id"]
    assert again["preview_digest"] == preview["preview_digest"]

    # 预检标识绑定目标版本：换一个目标版本，标识就变。
    other = local_preview.read_preview(
        scope_id=SCOPE_ID,
        targets=[{"product_id": PRODUCT_B, "listing_id": LISTING_B, "revision_version": 1}],
        store=scene.claim_store,
        revision_store=scene.revision_store,
        review_store=scene.review_store,
        listing_source=scene.listing_source,
    ).body
    assert other["preview_id"] != preview["preview_id"]
    assert other["binding"]["targets"][0]["revision_version"] == 1


def test_no_eligible_product_cannot_continue(
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
) -> None:
    scene = seed_scene(
        workflow_store,
        review_store,
        generation_store,
        revision_store,
        claim_store,
        listing_source,
    )
    preview = preview_of(scene).body
    assert preview["eligible_product_ids"] == []
    assert preview["can_continue"] is False
    outcome = select_of(scene, preview, [{"product_id": PRODUCT_B, "sku_ids": []}])
    assert outcome.status_code == 409
    assert outcome.body["code"] == local_preview.NO_ELIGIBLE_PRODUCT_CODE
    assert outcome.body["excluded"]


def test_unknown_listing_is_not_found(
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
) -> None:
    scene = seed_scene(
        workflow_store,
        review_store,
        generation_store,
        revision_store,
        claim_store,
        listing_source,
    )
    outcome = local_preview.read_preview(
        scope_id=SCOPE_ID,
        targets=[{"product_id": "prd-missing"}],
        store=scene.claim_store,
        revision_store=scene.revision_store,
        review_store=scene.review_store,
        listing_source=scene.listing_source,
    )
    assert outcome.status_code == 404
    assert outcome.body["code"] == local_preview.LISTING_NOT_FOUND_CODE

    empty = local_preview.read_preview(
        scope_id=SCOPE_ID,
        targets=[],
        store=scene.claim_store,
        revision_store=scene.revision_store,
        review_store=scene.review_store,
        listing_source=scene.listing_source,
    )
    assert empty.status_code == 422
    assert empty.body["code"] == local_preview.TARGETS_REQUIRED_CODE


# --- 验收条件 4：自动验证 -----------------------------------------------


def test_only_the_eligible_product_can_be_selected_then_price_fix_shows_five_rows(
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
) -> None:
    """A 缺一个售价、B 合格 → 只允许显式选 B；补价复审后显示 A 五条。"""
    scene = seed_scene(
        workflow_store,
        review_store,
        generation_store,
        revision_store,
        claim_store,
        listing_source,
        skip_a_prices={"sku-a-medium"},
    )
    approve(
        product_id=PRODUCT_B,
        claim_store=claim_store,
        revision_store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
        key="approve-b",
    )

    before = preview_of(scene).body
    assert before["eligible_product_ids"] == [PRODUCT_B]
    assert product_of(before, PRODUCT_A)["eligible"] is False
    only_b = select_of(
        scene, before, [{"product_id": PRODUCT_B, "sku_ids": [sku.sku_id for sku in TWO_SKUS]}]
    )
    assert only_b.succeeded
    with_a = select_of(
        scene, before, [{"product_id": PRODUCT_A, "sku_ids": [sku.sku_id for sku in FIVE_SKUS]}]
    )
    assert with_a.status_code == 409
    assert with_a.body["code"] == local_preview.SELECTION_NOT_ELIGIBLE_CODE

    # 补价后复审：A 的人工批准仍然走 #30 的唯一路径。
    listing_source.prices[PRODUCT_A] = _prices(FIVE_SKUS)
    approved, verification = approve(
        product_id=PRODUCT_A,
        claim_store=claim_store,
        revision_store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
        key="approve-a",
    )
    assert approved.status_code == 201, approved.body
    assert approved.body["record"]["approved"] is True
    assert approved.body["record"]["approved_for_export"] is False
    assert verification["blocking_count"] == 0

    after = preview_of(scene).body
    a = product_of(after, PRODUCT_A)
    assert a["eligible"] is True
    assert a["blocking"] == []
    assert a["variant_count"] == 5
    assert [item["sku_id"] for item in a["variants"]] == [sku.sku_id for sku in FIVE_SKUS]
    assert all(item["price_confirmed"] for item in a["variants"])
    assert all(item["blocking"] is False for item in a["variants"])
    assert sorted(after["eligible_product_ids"]) == sorted([PRODUCT_A, PRODUCT_B])
    assert after["counts"]["eligible_skus"] == 7
    assert after["preview_digest"] != before["preview_digest"]


def test_price_change_after_preview_changes_eligibility_and_digest(
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
) -> None:
    """改价再预检：资格变化、摘要不同，旧预检被拒绝。"""
    scene = seed_scene(
        workflow_store,
        review_store,
        generation_store,
        revision_store,
        claim_store,
        listing_source,
    )
    approve(
        product_id=PRODUCT_B,
        claim_store=claim_store,
        revision_store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
        key="approve-b",
    )
    before = preview_of(scene).body
    assert product_of(before, PRODUCT_B)["eligible"] is True

    # 改价：B 的批准绑定的价格集合变化。
    listing_source.prices[PRODUCT_B] = [
        PriceRecord(sku.sku_id, "99.00") for sku in TWO_SKUS
    ]
    after = preview_of(scene).body
    item = product_of(after, PRODUCT_B)
    assert item["eligible"] is False
    assert local_preview.SOURCE_REVIEW_CURRENT in item["blocking_sources"]
    assert "prices" in item["approval_currency"]["drift_dimensions"]
    assert after["preview_digest"] != before["preview_digest"]
    assert after["preview_id"] != before["preview_id"]
    assert after["counts"]["eligible_products"] != before["counts"]["eligible_products"]

    # 用旧预检继续：拒绝，并回显当前预检。
    stale = select_of(
        scene, before, [{"product_id": PRODUCT_B, "sku_ids": [sku.sku_id for sku in TWO_SKUS]}]
    )
    assert stale.status_code == 409
    assert stale.body["code"] == local_preview.STALE_PREVIEW_CODE
    assert stale.body["current_preview_id"] == after["preview_id"]
    assert stale.body["current_preview"]["counts"]["eligible_products"] == 0

    # 改回原价：摘要回到原值（确定性推导）。
    listing_source.prices[PRODUCT_B] = _prices(TWO_SKUS)
    restored = preview_of(scene).body
    assert restored["preview_digest"] == before["preview_digest"]
    assert product_of(restored, PRODUCT_B)["eligible"] is True


def test_stale_preview_is_rejected_after_a_new_revision(
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
) -> None:
    scene = seed_scene(
        workflow_store,
        review_store,
        generation_store,
        revision_store,
        claim_store,
        listing_source,
    )
    approve(
        product_id=PRODUCT_B,
        claim_store=claim_store,
        revision_store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
        key="approve-b",
    )
    before = preview_of(scene).body

    latest = max(
        revision_store.list_revisions(SCOPE_ID, PRODUCT_B, LISTING_B),
        key=lambda row: int(row["version"]),
    )
    bullets = next(
        block for block in latest["fields"] if block["field"] == "bullets"
    )
    statements = [dict(item) for item in bullets["statements"]]
    statements[0] = {**statements[0], "text": f"{statements[0]['text']} Lightweight."}
    edited = listing_revisions.apply_manual_edit(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_B,
        expected_version=1,
        edits=[{"field": "bullets", "statements": statements}],
        edit_id="edit-b-1",
        store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
    )
    assert edited.status_code == 201, edited.body

    stale = select_of(
        scene, before, [{"product_id": PRODUCT_B, "sku_ids": [sku.sku_id for sku in TWO_SKUS]}]
    )
    assert stale.status_code == 409
    assert stale.body["code"] == local_preview.STALE_PREVIEW_CODE

    after = preview_of(scene).body
    assert after["preview_digest"] != before["preview_digest"]
    item = product_of(after, PRODUCT_B)
    assert item["current"]["revision_version"] == 2
    assert item["target"]["revision_version"] == 2
    assert item["eligible"] is False


# --- HTTP ---------------------------------------------------------------


def test_http_preview_and_selection(preview_admin: Admin) -> None:  # noqa: F811
    scene = seed_scene(
        understanding_workflow._resolve_store(),
        evidence_review._resolve_store(),
        listing_generation._resolve_store(),
        listing_revisions._resolve_store(),
        claim_review._resolve_store(),
        claim_review.listings,
        skip_a_prices={"sku-a-medium"},
    )
    approve(
        product_id=PRODUCT_B,
        claim_store=scene.claim_store,
        revision_store=scene.revision_store,
        review_store=scene.review_store,
        listing_source=scene.listing_source,
        key="http-approve-b",
    )
    targets = [
        {"product_id": PRODUCT_A, "listing_id": LISTING_A},
        {"product_id": PRODUCT_B, "listing_id": LISTING_B},
    ]
    body = {"targets": targets}

    anonymous = TestClient(main.app)
    unauthenticated = anonymous.post(
        EXPORTS_PREVIEW_PATH, json=body, headers={"Origin": ALLOWED_ORIGIN}
    )
    assert unauthenticated.status_code == 401

    no_csrf = preview_admin.client.post(
        EXPORTS_PREVIEW_PATH, json=body, headers={"Origin": ALLOWED_ORIGIN}
    )
    assert no_csrf.status_code == 403

    bad_origin = preview_admin.client.post(
        EXPORTS_PREVIEW_PATH,
        json=body,
        headers={"Origin": "http://evil.example", main.CSRF_HEADER_NAME: preview_admin.csrf},
    )
    assert bad_origin.status_code == 403

    response = preview_admin.post(EXPORTS_PREVIEW_PATH, body, None)
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["notices"]["local_simulation"] == "本地模拟 · 非店铺页面"
    assert preview["eligible_product_ids"] == [PRODUCT_B]
    assert not (keys_of(preview) & set(FORBIDDEN_KEYS))

    # 预检是纯读：不要求幂等键，也不写任何幂等记录。
    again = preview_admin.post(EXPORTS_PREVIEW_PATH, body, None)
    assert again.status_code == 200
    assert again.json()["preview_id"] == preview["preview_id"]

    empty = preview_admin.post(EXPORTS_PREVIEW_PATH, {"targets": []}, None)
    assert empty.status_code == 422
    assert empty.json()["code"] == local_preview.TARGETS_REQUIRED_CODE

    selection_body = {
        "targets": targets,
        "preview_id": preview["preview_id"],
        "preview_digest": preview["preview_digest"],
        "selection": [
            {"product_id": PRODUCT_B, "sku_ids": [sku.sku_id for sku in TWO_SKUS]}
        ],
        "ack_no_images": True,
    }
    selected = preview_admin.post(EXPORTS_SELECTION_PATH, selection_body, None)
    assert selected.status_code == 200, selected.text
    assert selected.json()["export_written"] is False
    assert selected.json()["file_created"] is False

    no_ack = preview_admin.post(
        EXPORTS_SELECTION_PATH, {**selection_body, "ack_no_images": False}, None
    )
    assert no_ack.status_code == 422
    assert no_ack.json()["code"] == local_preview.NO_IMAGE_ACK_REQUIRED_CODE

    blocked = preview_admin.post(
        EXPORTS_SELECTION_PATH,
        {
            **selection_body,
            "selection": [
                {"product_id": PRODUCT_A, "sku_ids": [sku.sku_id for sku in FIVE_SKUS]}
            ],
        },
        None,
    )
    assert blocked.status_code == 409
    assert blocked.json()["code"] == local_preview.SELECTION_NOT_ELIGIBLE_CODE

    unknown = preview_admin.post(
        EXPORTS_PREVIEW_PATH, {"targets": [{"product_id": "prd-missing"}]}, None
    )
    assert unknown.status_code == 404
    assert unknown.json()["code"] == local_preview.LISTING_NOT_FOUND_CODE


def test_store_error_becomes_503(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
) -> None:
    seed_scene(
        workflow_store,
        review_store,
        generation_store,
        revision_store,
        claim_store,
        listing_source,
    )

    class BrokenStore:
        def list_records(self, *args: Any, **kwargs: Any) -> Any:
            raise claim_review.ClaimReviewStoreError("boom")

    claim_review.bind_store(BrokenStore())
    try:
        response = preview_admin.post(
            EXPORTS_PREVIEW_PATH, {"targets": [{"product_id": PRODUCT_A}]}, None
        )
    finally:
        claim_review.bind_store(None)
    assert response.status_code == 503
