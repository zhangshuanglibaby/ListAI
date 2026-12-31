"""#29 逐字段编辑、重生成与比较版本的接口契约测试（不需要 Docker）。

用内存替身替换会话、工作台、商品、SKU、图片与任务存储；#29 的修订存储、#28 的生成
存储、#22 的核实存储与 #21 的检查点存储都使用模块自带的内存替身（PostgreSQL 实现与之
逐条对应，真实迁移未在本机执行）。#21 的三个节点复用 #16 / #18 / #19 的真实实现，全部
候选与语义判断只来自内置回放，不联网、不调用付费模型。

本文件同时钉住四条边界：

- **编辑不等于批准**：每次编辑或采纳都产生新修订，历史修订只读；
  ``approved`` / ``listing_approved`` / ``approved_for_export`` 恒为假；
- **只改英文内容**：中文货源资料、已确认事实、SKU 与金额都不被文案编辑改动；变体与
  金额只以只读快照随修订留档；
- **重生成走 #28 同一套越界校验**：候选与合并后的整篇都必须过
  ``listing_generation._verify_fields``，本模块不另写一份；
- **候选不自动生效**：明确字段与风格后异步受理，结果只回候选差异；未采纳、拒绝、失败
  与迟到候选都保留当前手稿。
"""

from __future__ import annotations

import importlib.util
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.listing_generation as listing_generation
import app.listing_revisions as listing_revisions
import app.main as main
from app import conflict_analysis
from test_image_contract import ALLOWED_ORIGIN, Admin
from test_listing_generation_contract import (  # 复用 #28 的夹具与人工确认路径
    CANDIDATE_CLAIM,
    COMPLETE_SAMPLE_ID,
    DEFAULT_SKUS,
    IMAGE_ID,
    LISTING_ID,
    OUTPUT_CONTRACT_VERSION,
    PRODUCT_ID,
    SCOPE_ID,
    TASK_ID,
    TEMPLATE_VERSION,
    FakeListingSource,
    FakeTasks,
    ListableProducts,
    ReadOnlyReviewStore,
    _NO_RECORD,
    admin,  # noqa: F401  pytest 夹具
    fake_assets,  # noqa: F401  pytest 夹具
    fake_images,  # noqa: F401  pytest 夹具
    fake_products,  # noqa: F401  pytest 夹具
    fake_skus,  # noqa: F401  pytest 夹具
    generate as generate_draft,
    generation_store,  # noqa: F401  pytest 夹具
    http_seed_confirmed,
    http_setup,
    private_root,  # noqa: F401  pytest 夹具
    ready,
    review_store,  # noqa: F401  pytest 夹具
    run_http_workflow,
    workflow_store,  # noqa: F401  pytest 夹具,
)

PRODUCTS_PATH = "/api/v1/products"
REVISIONS_PATH = PRODUCTS_PATH + "/{product_id}/listing-revisions"
EDITS_PATH = REVISIONS_PATH + "/edits"
COMPARE_PATH = REVISIONS_PATH + "/compare"
REGENERATIONS_PATH = REVISIONS_PATH + "/regenerations"
CANDIDATE_PATH = REGENERATIONS_PATH + "/{candidate_id}"
RUN_PATH = CANDIDATE_PATH + "/run"
DECISION_PATH = CANDIDATE_PATH + "/decision"
DRAFTS_PATH = PRODUCTS_PATH + "/{product_id}/listing-generation/drafts"
SESSIONS_PATH = PRODUCTS_PATH + "/{product_id}/evidence-review/sessions"
WORKFLOW_PATH = PRODUCTS_PATH + "/{product_id}/understanding-workflow"

HAND_EDIT_SUFFIX = " Light and compact for daily carry."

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
    "UPDATE listing_revision_versions",
    "DELETE FROM listing_revision_versions",
    "UPDATE listing_revision_events",
    "DELETE FROM listing_revision_events",
)


# --- 替身 ---------------------------------------------------------------


@dataclass
class FakePriceRecord:
    """#26 的变体美元售价记录：只读，供快照证明金额保持原值。"""

    sku_id: str
    price: str
    currency: str = "USD"

    def to_payload(self) -> dict[str, Any]:
        return {"sku_id": self.sku_id, "price": self.price, "currency": self.currency}


class PricedListingSource(FakeListingSource):
    """只读刊登来源，外加只读的变体售价读取；#29 不得创建或修改任何刊登或金额。"""

    def __init__(self, record: Any = _NO_RECORD) -> None:
        super().__init__(record)
        self.price_reads = 0
        self.writes = 0

    def get_variant_prices(self, scope_id: str, listing_id: str) -> tuple[FakePriceRecord, ...]:
        self.price_reads += 1
        if self.variants is None:
            sku_ids = [item.sku_id for item in DEFAULT_SKUS]
        else:
            sku_ids = [str(item.get("sku_id") or "") for item in self.variants]
        return tuple(
            FakePriceRecord(sku_id, f"{38 + index}.00")
            for index, sku_id in enumerate(sorted(sku_ids))
        )


class BlockingReviewStore:
    """在只读核实存储之上多出一条未处理的阻断项：用于验证执行失败保留手稿。"""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def get_profile(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.get_profile(*args, **kwargs)

    def list_facts(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.list_facts(*args, **kwargs)

    def list_observations(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.list_observations(*args, **kwargs)

    def list_issue_states(self, *args: Any, **kwargs: Any) -> Any:
        rows = list(self._inner.list_issue_states(*args, **kwargs))
        rows.append(
            {
                "product_id": PRODUCT_ID,
                "issue_key": "NEW_BLOCKING",
                "occurrence": 99,
                "status": "OPEN",
                "blocking": True,
            }
        )
        return rows


@pytest.fixture()
def revision_store() -> Any:
    memory = listing_revisions.InMemoryRevisionStore()
    listing_revisions.bind_store(memory)
    try:
        yield memory
    finally:
        listing_revisions.bind_store(None)


@pytest.fixture()
def listing_source() -> Any:
    return PricedListingSource()


@pytest.fixture()
def revision_admin(
    admin: Admin,  # noqa: F811
    fake_products: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    workflow_store: Any,  # noqa: F811
    review_store: Any,  # noqa: F811
    generation_store: Any,  # noqa: F811
    revision_store: Any,  # noqa: F811
) -> Admin:
    source = PricedListingSource()
    monkeypatch.setattr(main, "products", ListableProducts())
    monkeypatch.setattr(main, "tasks", FakeTasks())
    monkeypatch.setattr(listing_generation, "listings", source)
    monkeypatch.setattr(listing_revisions, "listings", source)
    return admin


# --- 直接调用 -----------------------------------------------------------


def make_draft(generation_store: Any, review_store: Any, listing_source: Any) -> dict[str, Any]:
    outcome = generate_draft(generation_store, review_store, listing_source)
    assert outcome.status_code == 200, outcome.body
    return outcome.body["draft"]


def seed_revision(
    revision_store: Any,
    generation_store: Any,
    review_store: Any,
    listing_source: Any,
    draft: dict[str, Any],
) -> dict[str, Any]:
    outcome = listing_revisions.create_seed_revision(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        draft_id=draft["draft_id"],
        store=revision_store,
        generation_store=generation_store,
        review_store=review_store,
        listing_source=listing_source,
    )
    assert outcome.status_code == 201, outcome.body
    return outcome.body["revision"]


def statements_of(revision: dict[str, Any], field: str) -> list[dict[str, Any]]:
    for block in revision["fields"]:
        if block["field"] == field:
            return list(block["statements"])
    raise AssertionError(f"修订缺少字段 {field}")


def hand_edited_bullets(revision: dict[str, Any]) -> list[dict[str, Any]]:
    """只改第一条卖点的英文措辞，引用与适用范围保持不变。"""
    statements = [dict(item) for item in statements_of(revision, "bullets")]
    statements[0] = dict(statements[0])
    statements[0]["text"] = f"{statements[0]['text']}{HAND_EDIT_SUFFIX}"
    return statements


def edit(
    revision_store: Any,
    review_store: Any,
    listing_source: Any,
    *,
    expected_version: int,
    edits: list[dict[str, Any]],
    edit_id: str = "edit-1",
):
    return listing_revisions.apply_manual_edit(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        expected_version=expected_version,
        edits=edits,
        edit_id=edit_id,
        store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
    )


def request_regen(
    revision_store: Any,
    listing_source: Any,
    *,
    expected_version: int,
    field: str = "title",
    style: str = "neutral",
):
    return listing_revisions.request_regeneration(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        field=field,
        style=style,
        expected_version=expected_version,
        store=revision_store,
        listing_source=listing_source,
    )


def run_regen(
    revision_store: Any,
    generation_store: Any,
    review_store: Any,
    listing_source: Any,
    candidate_id: str,
):
    return listing_revisions.run_regeneration(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        candidate_id=candidate_id,
        store=revision_store,
        generation_store=generation_store,
        review_store=review_store,
        listing_source=listing_source,
    )


def decide(
    revision_store: Any,
    review_store: Any,
    listing_source: Any,
    *,
    candidate_id: str,
    decision: str,
    expected_version: int,
):
    return listing_revisions.decide_candidate(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        candidate_id=candidate_id,
        decision=decision,
        expected_version=expected_version,
        store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
    )


def current_of(revision_store: Any) -> dict[str, Any]:
    state = listing_revisions.read_revision_state(
        scope_id=SCOPE_ID, product_id=PRODUCT_ID, store=revision_store
    )
    assert state["current_revision"] is not None
    return state["current_revision"]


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


def citation_fact_id(generation_store: Any, draft: dict[str, Any], attribute: str) -> str:
    rows = [
        row
        for row in generation_store.list_citations(SCOPE_ID, draft["draft_id"])
        if str(row["attribute"]) == attribute
    ]
    assert rows, f"未找到属性 {attribute} 的引用"
    return str(rows[0]["fact_id"])


# --- 路由、迁移与行映射 -------------------------------------------------


def test_routes_are_registered() -> None:
    paths = main.app.openapi()["paths"]
    revisions = REVISIONS_PATH.format(product_id="{product_id}")
    edits = EDITS_PATH.format(product_id="{product_id}")
    compare = COMPARE_PATH.format(product_id="{product_id}")
    regenerations = REGENERATIONS_PATH.format(product_id="{product_id}")
    candidate = CANDIDATE_PATH.format(product_id="{product_id}", candidate_id="{candidate_id}")
    run = RUN_PATH.format(product_id="{product_id}", candidate_id="{candidate_id}")
    decision = DECISION_PATH.format(product_id="{product_id}", candidate_id="{candidate_id}")
    for path in (revisions, edits, compare, regenerations, candidate, run, decision):
        assert path in paths, path
    assert "post" in paths[revisions]
    assert "get" in paths[revisions]
    assert "post" in paths[edits]
    assert "get" in paths[compare]
    assert "post" in paths[regenerations]
    assert "get" in paths[candidate]
    assert "post" in paths[run]
    assert "post" in paths[decision]


def test_migration_matches_module_schema() -> None:
    """迁移与模块按需补建语句必须覆盖同一组表，避免应用先建表后迁移漂移。"""
    path = (
        Path(__file__).resolve().parents[1]
        / "apps"
        / "api"
        / "migrations"
        / "versions"
        / "0025_listing_revisions.py"
    )
    spec = importlib.util.spec_from_file_location("m0025", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    names = (
        "listing_revision_versions",
        "listing_revision_candidates",
        "listing_revision_events",
    )

    def tables(statements: tuple[str, ...]) -> set[str]:
        return {
            name
            for statement in statements
            for name in names
            if f"CREATE TABLE IF NOT EXISTS {name}" in statement
        }

    assert tables(module.UPGRADE_STATEMENTS) == set(names)
    assert tables(listing_revisions.SCHEMA_STATEMENTS) == set(names)
    assert module.down_revision == "0024_listing_generation"


def test_module_has_no_duplicate_top_level_names() -> None:
    """#21 踩过的坑：同名函数互相覆盖，PostgreSQL 路径 TypeError 而测试全绿。"""
    source = Path(listing_revisions.__file__).read_text(encoding="utf-8")
    names = re.findall(r"^(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)", source, re.MULTILINE)
    duplicates = sorted({name for name in names if names.count(name) > 1})
    assert duplicates == []


def test_postgres_row_mappers_match_the_select_columns() -> None:
    """PostgreSQL 路径本机跑不了：至少钉住行映射、SELECT 列顺序与 INSERT 列一致。"""
    now = datetime.now(timezone.utc)
    assert len(listing_revisions._REVISION_COLUMNS.split(", ")) == 21
    assert len(listing_revisions._CANDIDATE_COLUMNS.split(", ")) == 25
    assert len(listing_revisions._EVENT_COLUMNS.split(", ")) == 9

    revision = listing_revisions._revision_row(
        (
            "lrv-1", "normal", "prd", "lst-1", 2, "lrv-0", 1, "manual_edit", "edit-1",
            7, 3, "iv-1", '[{"field": "title", "statements": []}]', '{"title": {}}',
            '["bullets"]', '{"variants": []}', "digest", False, False, False, now,
        )
    )
    assert revision["version"] == 2
    assert revision["parent_version"] == 1
    assert revision["fields"] == [{"field": "title", "statements": []}]
    assert revision["changed_fields"] == ["bullets"]
    assert revision["approved"] is False
    assert revision["listing_approved"] is False
    assert revision["approved_for_export"] is False
    assert revision["created_at"] is not None

    candidate = listing_revisions._candidate_row(
        (
            "lrc-1", "normal", "prd", "lst-1", "title", "neutral", "CANDIDATE",
            "lrv-1", 2, 7, 3, "iv-1", "digest", '{"field": "title", "statements": []}',
            '{"field": "title", "changed": true}', "[]", None, None, None, None,
            now, now, None, now, now,
        )
    )
    assert candidate["base_version"] == 2
    assert candidate["fact_revision"] == 7
    assert candidate["candidate_fields"] == {"field": "title", "statements": []}
    assert candidate["diff"] == {"field": "title", "changed": True}
    assert candidate["violations"] == []
    assert candidate["resolved_at"] is not None
    assert candidate["decided_at"] is None

    event = listing_revisions._event_row(
        (
            "lre-1", "normal", "prd", "lst-1", "lrv-1", "lrc-1", "revision_created",
            '{"version": 1}', now,
        )
    )
    assert event["kind"] == "revision_created"
    assert event["detail"] == {"version": 1}

    def insert_columns(statement: str) -> list[str]:
        match = re.search(r"INSERT INTO \w+ \(([^)]*)\)", statement)
        assert match is not None
        return [name.strip() for name in match.group(1).split(",")]

    revision_columns = listing_revisions._REVISION_COLUMNS.split(", ")
    assert insert_columns(listing_revisions._REVISION_INSERT) == [
        name for name in revision_columns if name != "created_at"
    ]
    candidate_columns = listing_revisions._CANDIDATE_COLUMNS.split(", ")
    assert insert_columns(listing_revisions._CANDIDATE_INSERT) == [
        name
        for name in candidate_columns
        if name not in ("resolved_at", "decided_at", "created_at", "updated_at")
    ]
    event_columns = listing_revisions._EVENT_COLUMNS.split(", ")
    assert insert_columns(listing_revisions._EVENT_INSERT) == [
        name for name in event_columns if name != "created_at"
    ]


def test_source_never_writes_facts_listings_prices_or_updates_history() -> None:
    """源码层面钉住：不写事实、不写刊登、不写售价、不联网、不改写历史修订。"""
    source = Path(listing_revisions.__file__).read_text(encoding="utf-8")
    hits = [token for token in FORBIDDEN_SOURCE_TOKENS if token in source]
    assert hits == []
    assert listing_revisions.AUTO_CONFIRM is False
    assert listing_revisions.AUTO_APPROVE is False
    assert listing_revisions.HUMAN_ONLY is True
    assert listing_revisions.REPLAY_MODEL_ID is None
    # 存储表面没有任何更新或删除历史修订的方法。
    surface = [
        name
        for name in dir(listing_revisions.RevisionStore)
        if not name.startswith("__")
    ]
    assert surface == [
        "commit",
        "find_candidate",
        "find_revision",
        "find_version",
        "list_candidates",
        "list_events",
        "list_revisions",
    ]
    # 候选状态机可以推进；历史修订与历史事件没有任何 UPDATE / DELETE 语句。
    assert "status" in listing_revisions._CANDIDATE_UPDATE_FIELDS
    for line in source.splitlines():
        if "UPDATE " in line or "DELETE " in line:
            assert "listing_revision_versions" not in line, line
            assert "listing_revision_events" not in line, line


# --- AC1：父版本、编辑来源、事实版本与时间；历史只读 --------------------


def test_seed_revision_keeps_parent_source_fact_revision_and_time(
    workflow_store: Any, review_store: Any, generation_store: Any, revision_store: Any,
    listing_source: Any,
) -> None:
    _snapshot, fact_revision = ready(review_store, workflow_store)
    draft = make_draft(generation_store, review_store, listing_source)
    outcome = listing_revisions.create_seed_revision(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        draft_id=draft["draft_id"],
        store=revision_store,
        generation_store=generation_store,
        review_store=review_store,
        listing_source=listing_source,
    )
    assert outcome.status_code == 201, outcome.body
    revision = outcome.body["revision"]
    assert revision["version"] == 1
    assert revision["parent_revision_id"] is None
    assert revision["parent_version"] is None
    assert revision["source_kind"] == listing_revisions.SOURCE_DRAFT_SEED
    assert revision["source_id"] == draft["draft_id"]
    assert revision["fact_revision"] == fact_revision
    assert revision["listing_revision"] == 3
    assert revision["created_at"]
    assert revision["read_only"] is True
    assert revision["approved"] is False
    assert revision["listing_approved"] is False
    assert revision["approved_for_export"] is False
    for name in ("title", "body", "bullets"):
        assert revision["field_sources"][name]["source_kind"] == (
            listing_revisions.SOURCE_DRAFT_SEED
        )
        assert revision["field_sources"][name]["fact_revision"] == fact_revision
    # 手稿内容与候选版本一致：取用不是改写。
    assert revision["content"]["title"] == draft["content"]["title"]
    assert revision["content"]["bullets"] == draft["content"]["bullets"]

    # 重复取用不会产生第二版：手稿只能靠编辑或采纳推进。
    again = listing_revisions.create_seed_revision(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        draft_id=draft["draft_id"],
        store=revision_store,
        generation_store=generation_store,
        review_store=review_store,
        listing_source=listing_source,
    )
    assert again.status_code == 409
    assert again.body["code"] == listing_revisions.REVISION_ALREADY_EXISTS_CODE
    assert len(revision_store.list_revisions(SCOPE_ID, PRODUCT_ID)) == 1


def test_history_revisions_are_read_only(
    workflow_store: Any, review_store: Any, generation_store: Any, revision_store: Any,
    listing_source: Any,
) -> None:
    ready(review_store, workflow_store)
    draft = make_draft(generation_store, review_store, listing_source)
    first = seed_revision(
        revision_store, generation_store, review_store, listing_source, draft
    )
    frozen = dict(first)

    edited = edit(
        revision_store,
        review_store,
        listing_source,
        expected_version=1,
        edits=[{"field": "bullets", "statements": hand_edited_bullets(first)}],
    )
    assert edited.status_code == 201, edited.body

    state = listing_revisions.read_revision_state(
        scope_id=SCOPE_ID, product_id=PRODUCT_ID, store=revision_store
    )
    assert len(state["revisions"]) == 2
    old = next(item for item in state["revisions"] if item["version"] == 1)
    assert old == frozen
    assert old["content_digest"] == first["content_digest"]
    assert state["current_revision"]["version"] == 2
    assert state["history_read_only"] is True
    assert state["guarantees"]["history_read_only"] is True
    assert state["guarantees"]["revision_update_path"] == "none"
    # 新修订记录父版本与编辑来源。
    newest = state["current_revision"]
    assert newest["parent_revision_id"] == first["revision_id"]
    assert newest["parent_version"] == 1
    assert newest["source_kind"] == listing_revisions.SOURCE_MANUAL_EDIT
    assert newest["field_sources"]["bullets"]["source_kind"] == (
        listing_revisions.SOURCE_MANUAL_EDIT
    )
    assert newest["field_sources"]["title"]["source_kind"] == (
        listing_revisions.SOURCE_DRAFT_SEED
    )


def test_edit_only_changes_english_copy_and_never_touches_source_or_facts(
    workflow_store: Any, review_store: Any, generation_store: Any, revision_store: Any,
    listing_source: Any,
) -> None:
    ready(review_store, workflow_store)
    draft = make_draft(generation_store, review_store, listing_source)
    first = seed_revision(
        revision_store, generation_store, review_store, listing_source, draft
    )
    facts_before = review_store.list_facts(SCOPE_ID, PRODUCT_ID)
    profile_before = review_store.get_profile(SCOPE_ID, PRODUCT_ID)
    read_only_review = ReadOnlyReviewStore(review_store)

    edited = edit(
        revision_store,
        read_only_review,
        listing_source,
        expected_version=1,
        edits=[{"field": "bullets", "statements": hand_edited_bullets(first)}],
    )
    assert edited.status_code == 201, edited.body
    assert review_store.list_facts(SCOPE_ID, PRODUCT_ID) == facts_before
    assert review_store.get_profile(SCOPE_ID, PRODUCT_ID) == profile_before
    assert listing_source.writes == 0
    assert listing_source.calls >= 1
    revision = edited.body["revision"]
    # 中文货源资料原样保留在快照里：文案编辑不改中文选项取值。
    options = [
        option["value"]
        for variant in revision["listing_snapshot"]["variants"]
        for option in variant["options"]
    ]
    assert "黑色" in options
    assert "小号" in options
    assert edited.body["guarantees"]["may_change_chinese_source"] is False
    assert edited.body["guarantees"]["may_change_facts"] is False
    assert edited.body["guarantees"]["may_change_sku"] is False
    assert edited.body["guarantees"]["may_change_price"] is False


def test_edit_rejects_chinese_text_and_unverified_copy(
    workflow_store: Any, review_store: Any, generation_store: Any, revision_store: Any,
    listing_source: Any,
) -> None:
    ready(review_store, workflow_store)
    draft = make_draft(generation_store, review_store, listing_source)
    first = seed_revision(
        revision_store, generation_store, review_store, listing_source, draft
    )
    writes_before = len(revision_store.writes)

    chinese = [dict(item) for item in statements_of(first, "bullets")]
    chinese[0]["text"] = "黑色小号：净重 520 g。"
    outcome = edit(
        revision_store,
        review_store,
        listing_source,
        expected_version=1,
        edits=[{"field": "bullets", "statements": chinese}],
    )
    assert outcome.status_code == 422
    assert outcome.body["code"] == listing_revisions.NON_ENGLISH_TEXT_CODE
    assert len(revision_store.writes) == writes_before

    # 手改也不能把规格取值说成整款：与重生成走同一套校验。
    capacity_fact = citation_fact_id(generation_store, draft, "capacity")
    overreach = [
        {
            "text": "Capacity: 30 L.",
            "fact_ids": [capacity_fact],
            "applies_to_kind": "product",
            "applies_to_sku_ids": [],
        }
    ]
    outcome = edit(
        revision_store,
        review_store,
        listing_source,
        expected_version=1,
        edits=[{"field": "body", "statements": overreach}],
    )
    assert outcome.status_code == 422
    assert outcome.body["code"] == listing_revisions.COPY_NOT_VERIFIED_CODE
    assert any(
        item["code"] == listing_generation.SCOPE_OVERREACH_CODE
        for item in outcome.body["violations"]
    )
    assert outcome.body["draft_preserved"] is True
    assert len(revision_store.writes) == writes_before
    assert current_of(revision_store)["version"] == 1


# --- AC2：异步受理、只显示候选差异、未采纳/拒绝/失败保留手稿 ------------


def test_regeneration_requires_explicit_field_and_style(
    workflow_store: Any, review_store: Any, generation_store: Any, revision_store: Any,
    listing_source: Any,
) -> None:
    ready(review_store, workflow_store)
    draft = make_draft(generation_store, review_store, listing_source)
    seed_revision(revision_store, generation_store, review_store, listing_source, draft)
    writes_before = len(revision_store.writes)

    missing_field = request_regen(revision_store, listing_source, expected_version=1, field="")
    assert missing_field.status_code == 422
    assert missing_field.body["code"] == listing_revisions.FIELD_REQUIRED_CODE

    missing_style = request_regen(
        revision_store, listing_source, expected_version=1, style=""
    )
    assert missing_style.status_code == 422
    assert missing_style.body["code"] == listing_revisions.STYLE_REQUIRED_CODE

    unknown_field = request_regen(
        revision_store, listing_source, expected_version=1, field="price"
    )
    assert unknown_field.status_code == 422
    assert unknown_field.body["code"] == listing_revisions.UNSUPPORTED_FIELD_CODE

    unknown_style = request_regen(
        revision_store, listing_source, expected_version=1, style="salesy"
    )
    assert unknown_style.status_code == 422
    assert unknown_style.body["code"] == listing_revisions.UNSUPPORTED_STYLE_CODE

    assert len(revision_store.writes) == writes_before
    assert revision_store.list_candidates(SCOPE_ID, PRODUCT_ID) == []


def test_regeneration_is_accepted_asynchronously_and_shows_diff_only(
    workflow_store: Any, review_store: Any, generation_store: Any, revision_store: Any,
    listing_source: Any,
) -> None:
    ready(review_store, workflow_store)
    draft = make_draft(generation_store, review_store, listing_source)
    first = seed_revision(
        revision_store, generation_store, review_store, listing_source, draft
    )

    accepted = request_regen(revision_store, listing_source, expected_version=1)
    assert accepted.status_code == 202, accepted.body
    body = accepted.body
    assert body["accepted"] is True
    assert body["auto_adopted"] is False
    assert body["trace_id"] is None
    assert body["task_id"] == body["candidate"]["candidate_id"]
    assert body["query_path"].endswith(body["candidate"]["candidate_id"])
    candidate = body["candidate"]
    assert candidate["status"] == listing_revisions.CANDIDATE_QUEUED
    assert candidate["field"] == "title"
    assert candidate["style"] == "neutral"
    assert candidate["base_version"] == 1
    # 受理只落队列行：不产生候选内容，也不产生新修订。
    assert candidate["candidate_fields"] is None
    assert candidate["diff"] is None
    assert len(revision_store.list_revisions(SCOPE_ID, PRODUCT_ID)) == 1
    assert current_of(revision_store) == first

    resolved = run_regen(
        revision_store, generation_store, review_store, listing_source,
        candidate["candidate_id"],
    )
    assert resolved.status_code == 200, resolved.body
    assert resolved.body["manuscript_rewritten"] is False
    assert resolved.body["auto_adopted"] is False
    assert resolved.body["usable"] is True
    diff = resolved.body["diff"]
    assert diff["field"] == "title"
    assert diff["changed"] is True
    assert diff["full_content_included"] is False
    assert set(diff) >= {"current_text", "candidate_text", "added", "removed"}
    assert diff["current_text"] != diff["candidate_text"]
    # 结果只回候选差异：候选只带目标字段，不带整篇。
    stored = resolved.body["candidate"]
    assert stored["status"] == listing_revisions.CANDIDATE_READY
    assert stored["candidate_fields"]["field"] == "title"
    assert all(
        item["field"] == "title" for item in [stored["candidate_fields"]]
    )
    assert len(revision_store.list_revisions(SCOPE_ID, PRODUCT_ID)) == 1
    assert current_of(revision_store) == first


def test_rejected_candidate_keeps_current_manuscript(
    workflow_store: Any, review_store: Any, generation_store: Any, revision_store: Any,
    listing_source: Any,
) -> None:
    ready(review_store, workflow_store)
    draft = make_draft(generation_store, review_store, listing_source)
    first = seed_revision(
        revision_store, generation_store, review_store, listing_source, draft
    )
    accepted = request_regen(revision_store, listing_source, expected_version=1)
    candidate_id = accepted.body["candidate"]["candidate_id"]
    run_regen(
        revision_store, generation_store, review_store, listing_source, candidate_id
    )

    rejected = decide(
        revision_store,
        review_store,
        listing_source,
        candidate_id=candidate_id,
        decision="reject",
        expected_version=1,
    )
    assert rejected.status_code == 200, rejected.body
    assert rejected.body["decision"] == listing_revisions.DECISION_REJECT
    assert rejected.body["revision"] is None
    assert rejected.body["manuscript_rewritten"] is False
    assert rejected.body["draft_preserved"] is True
    assert rejected.body["current_revision"] == first
    assert rejected.body["candidate"]["status"] == listing_revisions.CANDIDATE_DISCARDED
    assert len(revision_store.list_revisions(SCOPE_ID, PRODUCT_ID)) == 1


def test_failed_candidate_keeps_current_manuscript(
    workflow_store: Any, review_store: Any, generation_store: Any, revision_store: Any,
    listing_source: Any,
) -> None:
    ready(review_store, workflow_store)
    draft = make_draft(generation_store, review_store, listing_source)
    first = seed_revision(
        revision_store, generation_store, review_store, listing_source, draft
    )
    accepted = request_regen(revision_store, listing_source, expected_version=1)
    candidate_id = accepted.body["candidate"]["candidate_id"]

    blocked = run_regen(
        revision_store,
        generation_store,
        BlockingReviewStore(review_store),
        listing_source,
        candidate_id,
    )
    assert blocked.status_code == 200, blocked.body
    assert blocked.body["usable"] is False
    assert blocked.body["diff"] is None
    assert blocked.body["manuscript_rewritten"] is False
    assert blocked.body["candidate"]["status"] == listing_revisions.CANDIDATE_FAILED
    assert blocked.body["candidate"]["failure_code"] == (
        listing_generation.BLOCKING_ISSUES_OPEN_CODE
    )
    assert blocked.body["current_revision"] == first
    assert len(revision_store.list_revisions(SCOPE_ID, PRODUCT_ID)) == 1

    # 失败的候选不能被采纳。
    adopted = decide(
        revision_store,
        review_store,
        listing_source,
        candidate_id=candidate_id,
        decision="adopt",
        expected_version=1,
    )
    assert adopted.status_code == 409
    assert adopted.body["code"] == listing_revisions.CANDIDATE_STATE_CHANGED_CODE
    assert current_of(revision_store) == first


def test_out_of_scope_candidate_is_rejected_and_not_usable(
    workflow_store: Any, review_store: Any, generation_store: Any, revision_store: Any,
    listing_source: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """大号 30 L 不能说成全款容量：候选必须被 #28 的校验拦下。"""
    ready(review_store, workflow_store)
    draft = make_draft(generation_store, review_store, listing_source)
    first = seed_revision(
        revision_store, generation_store, review_store, listing_source, draft
    )
    capacity_fact = citation_fact_id(generation_store, draft, "capacity")
    original = listing_generation._compose

    def overreaching(payload: dict[str, Any]) -> list[dict[str, Any]]:
        blocks = original(payload)
        for block in blocks:
            if block["field"] == "title":
                block["statements"] = [
                    {
                        "text": "Capacity: 30 L.",
                        "fact_ids": [capacity_fact],
                        "applies_to_kind": "product",
                        "applies_to_sku_ids": [],
                    }
                ]
        return blocks

    monkeypatch.setattr(listing_generation, "_compose", overreaching)
    accepted = request_regen(revision_store, listing_source, expected_version=1)
    resolved = run_regen(
        revision_store, generation_store, review_store, listing_source,
        accepted.body["candidate"]["candidate_id"],
    )
    assert resolved.status_code == 200, resolved.body
    assert resolved.body["usable"] is False
    assert resolved.body["diff"] is None
    assert resolved.body["candidate"]["status"] == listing_revisions.CANDIDATE_REJECTED
    codes = {item["code"] for item in resolved.body["violations"]}
    assert listing_generation.SCOPE_OVERREACH_CODE in codes
    assert resolved.body["current_revision"] == first
    assert len(revision_store.list_revisions(SCOPE_ID, PRODUCT_ID)) == 1


def test_claim_upgrade_candidate_is_rejected_and_not_usable(
    workflow_store: Any, review_store: Any, generation_store: Any, revision_store: Any,
    listing_source: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """防泼水不能升级成完全防水：候选必须被 #28 的强度阶梯拦下。"""
    ready(review_store, workflow_store)
    draft = make_draft(generation_store, review_store, listing_source)
    first = seed_revision(
        revision_store, generation_store, review_store, listing_source, draft
    )
    claim_fact = citation_fact_id(
        generation_store, draft, conflict_analysis.CLAIM_WATER_RESISTANCE
    )
    original = listing_generation._compose

    def upgraded(payload: dict[str, Any]) -> list[dict[str, Any]]:
        blocks = original(payload)
        for block in blocks:
            if block["field"] == "title":
                block["statements"] = [
                    {
                        "text": "Fully waterproof backpack",
                        "fact_ids": [claim_fact],
                        "applies_to_kind": "product",
                        "applies_to_sku_ids": [],
                    }
                ]
        return blocks

    monkeypatch.setattr(listing_generation, "_compose", upgraded)
    accepted = request_regen(revision_store, listing_source, expected_version=1)
    resolved = run_regen(
        revision_store, generation_store, review_store, listing_source,
        accepted.body["candidate"]["candidate_id"],
    )
    assert resolved.body["usable"] is False
    codes = {item["code"] for item in resolved.body["violations"]}
    assert listing_generation.CLAIM_OVERREACH_CODE in codes
    assert resolved.body["current_revision"] == first
    assert len(revision_store.list_revisions(SCOPE_ID, PRODUCT_ID)) == 1


def test_regeneration_reuses_the_generation_verifier(
    workflow_store: Any, review_store: Any, generation_store: Any, revision_store: Any,
    listing_source: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重生成不另写一份校验：#28 的 _verify_fields 必须被调用。"""
    ready(review_store, workflow_store)
    draft = make_draft(generation_store, review_store, listing_source)
    seed_revision(revision_store, generation_store, review_store, listing_source, draft)
    calls: list[int] = []
    original = listing_generation._verify_fields

    def spy(fields: Any, facts_by_id: Any, allowed: Any) -> list[dict[str, Any]]:
        calls.append(len(fields))
        return original(fields, facts_by_id, allowed)

    monkeypatch.setattr(listing_generation, "_verify_fields", spy)
    accepted = request_regen(revision_store, listing_source, expected_version=1)
    run_regen(
        revision_store, generation_store, review_store, listing_source,
        accepted.body["candidate"]["candidate_id"],
    )
    assert calls, "重生成候选没有走 #28 的校验"
    source = Path(listing_revisions.__file__).read_text(encoding="utf-8")
    assert "listing_generation._verify_fields" in source
    assert "def _verify_fields" not in source


# --- AC3：采纳只更新指定字段；并发冲突提示并保留草稿 -------------------


def test_adopt_updates_only_the_selected_field_and_creates_a_new_revision(
    workflow_store: Any, review_store: Any, generation_store: Any, revision_store: Any,
    listing_source: Any,
) -> None:
    ready(review_store, workflow_store)
    draft = make_draft(generation_store, review_store, listing_source)
    first = seed_revision(
        revision_store, generation_store, review_store, listing_source, draft
    )
    accepted = request_regen(revision_store, listing_source, expected_version=1)
    candidate_id = accepted.body["candidate"]["candidate_id"]
    run_regen(revision_store, generation_store, review_store, listing_source, candidate_id)

    adopted = decide(
        revision_store,
        review_store,
        listing_source,
        candidate_id=candidate_id,
        decision="adopt",
        expected_version=1,
    )
    assert adopted.status_code == 201, adopted.body
    revision = adopted.body["revision"]
    assert revision["version"] == 2
    assert revision["parent_version"] == 1
    assert revision["parent_revision_id"] == first["revision_id"]
    assert revision["source_kind"] == listing_revisions.SOURCE_ADOPT_CANDIDATE
    assert revision["source_id"] == candidate_id
    assert revision["changed_fields"] == ["title"]
    assert revision["approved"] is False
    assert adopted.body["candidate"]["status"] == listing_revisions.CANDIDATE_ADOPTED
    assert adopted.body["candidate"]["adopted_revision_id"] == revision["revision_id"]
    # 标题按候选改写；正文与卖点逐字保留。
    assert revision["content"]["title"] != first["content"]["title"]
    assert revision["content"]["body"] == first["content"]["body"]
    assert revision["content"]["bullets"] == first["content"]["bullets"]
    assert adopted.body["unchanged"]["body_unchanged"] is True
    assert adopted.body["unchanged"]["bullets_unchanged"] is True
    assert adopted.body["unchanged"]["variants_unchanged"] is True
    assert adopted.body["unchanged"]["amounts_unchanged"] is True
    # 同一候选不能被采纳第二次。
    again = decide(
        revision_store,
        review_store,
        listing_source,
        candidate_id=candidate_id,
        decision="adopt",
        expected_version=2,
    )
    assert again.status_code == 409
    assert again.body["code"] == listing_revisions.CANDIDATE_STATE_CHANGED_CODE
    assert len(revision_store.list_revisions(SCOPE_ID, PRODUCT_ID)) == 2


def test_unselected_body_variants_and_amounts_keep_their_values(
    workflow_store: Any, review_store: Any, generation_store: Any, revision_store: Any,
    listing_source: Any,
) -> None:
    ready(review_store, workflow_store)
    draft = make_draft(generation_store, review_store, listing_source)
    first = seed_revision(
        revision_store, generation_store, review_store, listing_source, draft
    )
    accepted = request_regen(revision_store, listing_source, expected_version=1)
    candidate_id = accepted.body["candidate"]["candidate_id"]
    run_regen(revision_store, generation_store, review_store, listing_source, candidate_id)
    adopted = decide(
        revision_store,
        review_store,
        listing_source,
        candidate_id=candidate_id,
        decision="adopt",
        expected_version=1,
    )
    assert adopted.status_code == 201, adopted.body
    second = adopted.body["revision"]

    assert statements_of(second, "body") == statements_of(first, "body")
    assert statements_of(second, "bullets") == statements_of(first, "bullets")
    assert second["listing_snapshot"]["variants"] == first["listing_snapshot"]["variants"]
    assert second["listing_snapshot"]["amounts"] == first["listing_snapshot"]["amounts"]
    assert second["listing_snapshot"]["listing_price"] == (
        first["listing_snapshot"]["listing_price"]
    )
    assert second["listing_snapshot"]["amounts"]
    assert second["listing_snapshot"]["read_only"] is True
    assert listing_source.writes == 0


def test_concurrent_change_reports_conflict_and_keeps_the_draft(
    workflow_store: Any, review_store: Any, generation_store: Any, revision_store: Any,
    listing_source: Any,
) -> None:
    ready(review_store, workflow_store)
    draft = make_draft(generation_store, review_store, listing_source)
    first = seed_revision(
        revision_store, generation_store, review_store, listing_source, draft
    )
    edited = edit(
        revision_store,
        review_store,
        listing_source,
        expected_version=1,
        edits=[{"field": "bullets", "statements": hand_edited_bullets(first)}],
    )
    assert edited.status_code == 201
    second = edited.body["revision"]
    writes_before = len(revision_store.writes)

    stale = edit(
        revision_store,
        review_store,
        listing_source,
        expected_version=1,
        edits=[{"field": "title", "statements": statements_of(first, "title")}],
        edit_id="edit-stale",
    )
    assert stale.status_code == 409
    assert stale.body["code"] == listing_revisions.VERSION_CONFLICT_CODE
    assert stale.body["expected_version"] == 1
    assert stale.body["current_version"] == 2
    assert stale.body["draft_preserved"] is True
    assert stale.body["current_revision"] == second
    assert len(revision_store.writes) == writes_before
    assert current_of(revision_store) == second

    # 缺期望版本直接拒绝，不猜测。
    missing = listing_revisions.apply_manual_edit(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        expected_version=None,
        edits=[{"field": "title", "statements": statements_of(first, "title")}],
        store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
    )
    assert missing.status_code == 422
    assert missing.body["code"] == listing_revisions.EXPECTED_VERSION_REQUIRED_CODE


def test_late_candidate_is_stale_when_it_runs_after_the_manuscript_moved(
    workflow_store: Any, review_store: Any, generation_store: Any, revision_store: Any,
    listing_source: Any,
) -> None:
    ready(review_store, workflow_store)
    draft = make_draft(generation_store, review_store, listing_source)
    first = seed_revision(
        revision_store, generation_store, review_store, listing_source, draft
    )
    accepted = request_regen(revision_store, listing_source, expected_version=1)
    candidate_id = accepted.body["candidate"]["candidate_id"]
    edited = edit(
        revision_store,
        review_store,
        listing_source,
        expected_version=1,
        edits=[{"field": "bullets", "statements": hand_edited_bullets(first)}],
    )
    assert edited.status_code == 201

    late = run_regen(
        revision_store, generation_store, review_store, listing_source, candidate_id
    )
    assert late.status_code == 200, late.body
    assert late.body["stale"] is True
    assert late.body["usable"] is False
    assert late.body["diff"] is None
    assert late.body["candidate"]["status"] == listing_revisions.CANDIDATE_STALE
    assert late.body["candidate"]["candidate_fields"] is None
    assert late.body["current_revision"]["version"] == 2
    assert len(revision_store.list_revisions(SCOPE_ID, PRODUCT_ID)) == 2


def test_late_candidate_conflicts_on_adopt_and_keeps_the_draft(
    workflow_store: Any, review_store: Any, generation_store: Any, revision_store: Any,
    listing_source: Any,
) -> None:
    ready(review_store, workflow_store)
    draft = make_draft(generation_store, review_store, listing_source)
    first = seed_revision(
        revision_store, generation_store, review_store, listing_source, draft
    )
    accepted = request_regen(revision_store, listing_source, expected_version=1)
    candidate_id = accepted.body["candidate"]["candidate_id"]
    run_regen(revision_store, generation_store, review_store, listing_source, candidate_id)
    edited = edit(
        revision_store,
        review_store,
        listing_source,
        expected_version=1,
        edits=[{"field": "bullets", "statements": hand_edited_bullets(first)}],
    )
    assert edited.status_code == 201
    second = edited.body["revision"]

    conflict = decide(
        revision_store,
        review_store,
        listing_source,
        candidate_id=candidate_id,
        decision="adopt",
        expected_version=2,
    )
    assert conflict.status_code == 409
    assert conflict.body["code"] == listing_revisions.CANDIDATE_BASE_CONFLICT_CODE
    assert conflict.body["draft_preserved"] is True
    assert conflict.body["manuscript_rewritten"] is False
    assert conflict.body["current_version"] == 2
    assert conflict.body["current_revision"] == second
    assert conflict.body["candidate"]["status"] == listing_revisions.CANDIDATE_STALE
    assert current_of(revision_store) == second
    assert len(revision_store.list_revisions(SCOPE_ID, PRODUCT_ID)) == 2


# --- AC4：自动验证剧本 -------------------------------------------------


def test_drill_edit_bullets_then_rewrite_only_title(
    workflow_store: Any, review_store: Any, generation_store: Any, revision_store: Any,
    listing_source: Any,
) -> None:
    """手改卖点后仅重写标题，依次验证拒绝、采纳与迟到候选，并逐字段比较版本。"""
    _snapshot, fact_revision = ready(review_store, workflow_store)
    draft = make_draft(generation_store, review_store, listing_source)
    first = seed_revision(
        revision_store, generation_store, review_store, listing_source, draft
    )

    # 1) 手改卖点：只产生新修订，标题与正文不动。
    edited = edit(
        revision_store,
        review_store,
        listing_source,
        expected_version=1,
        edits=[{"field": "bullets", "statements": hand_edited_bullets(first)}],
    )
    assert edited.status_code == 201, edited.body
    second = edited.body["revision"]
    assert second["changed_fields"] == ["bullets"]
    assert second["content"]["title"] == first["content"]["title"]
    assert second["content"]["body"] == first["content"]["body"]
    assert HAND_EDIT_SUFFIX in second["content"]["bullets"][0]

    # 2) 只重写标题：异步受理，结果只显示候选差异。
    first_request = request_regen(revision_store, listing_source, expected_version=2)
    assert first_request.status_code == 202
    first_candidate = first_request.body["candidate"]["candidate_id"]
    resolved = run_regen(
        revision_store, generation_store, review_store, listing_source, first_candidate
    )
    assert resolved.body["diff"]["field"] == "title"
    assert resolved.body["diff"]["changed"] is True
    assert len(revision_store.list_revisions(SCOPE_ID, PRODUCT_ID)) == 2

    # 3) 拒绝：手稿保留，仍是手改后的第二版。
    rejected = decide(
        revision_store,
        review_store,
        listing_source,
        candidate_id=first_candidate,
        decision="reject",
        expected_version=2,
    )
    assert rejected.status_code == 200
    assert rejected.body["current_revision"] == second
    assert len(revision_store.list_revisions(SCOPE_ID, PRODUCT_ID)) == 2

    # 4) 采纳：只更新标题并产生第三版；手改卖点与正文保持原值。
    #    迟到候选在第二版仍是当前版本时受理，采纳之后才变成迟到。
    second_request = request_regen(revision_store, listing_source, expected_version=2)
    second_candidate = second_request.body["candidate"]["candidate_id"]
    late_request = request_regen(revision_store, listing_source, expected_version=2)
    late_candidate = late_request.body["candidate"]["candidate_id"]
    run_regen(
        revision_store, generation_store, review_store, listing_source, second_candidate
    )
    run_regen(
        revision_store, generation_store, review_store, listing_source, late_candidate
    )
    adopted = decide(
        revision_store,
        review_store,
        listing_source,
        candidate_id=second_candidate,
        decision="adopt",
        expected_version=2,
    )
    assert adopted.status_code == 201, adopted.body
    third = adopted.body["revision"]
    assert third["version"] == 3
    assert third["changed_fields"] == ["title"]
    assert third["content"]["title"] != second["content"]["title"]
    assert third["content"]["body"] == second["content"]["body"]
    assert third["content"]["bullets"] == second["content"]["bullets"]
    assert HAND_EDIT_SUFFIX in third["content"]["bullets"][0]
    assert third["listing_snapshot"]["variants"] == second["listing_snapshot"]["variants"]
    assert third["listing_snapshot"]["amounts"] == second["listing_snapshot"]["amounts"]
    assert third["fact_revision"] == fact_revision
    assert third["approved"] is False

    # 5) 迟到候选：基准版本已变化，采纳被拒并保留草稿。
    late = decide(
        revision_store,
        review_store,
        listing_source,
        candidate_id=late_candidate,
        decision="adopt",
        expected_version=3,
    )
    assert late.status_code == 409
    assert late.body["code"] == listing_revisions.CANDIDATE_BASE_CONFLICT_CODE
    assert late.body["current_revision"] == third
    assert len(revision_store.list_revisions(SCOPE_ID, PRODUCT_ID)) == 3

    # 6) 逐字段比较历史与当前版本。
    compared = listing_revisions.compare_revisions(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        left_version=1,
        right_version=3,
        store=revision_store,
    )
    assert compared["changed_fields"] == ["bullets", "title"]
    by_field = {item["field"]: item for item in compared["fields"]}
    assert by_field["title"]["changed"] is True
    assert by_field["bullets"]["changed"] is True
    assert by_field["body"]["changed"] is False
    assert by_field["bullets"]["left"]["source"]["source_kind"] == (
        listing_revisions.SOURCE_DRAFT_SEED
    )
    assert by_field["bullets"]["right"]["source"]["source_kind"] == (
        listing_revisions.SOURCE_MANUAL_EDIT
    )
    assert by_field["title"]["right"]["source"]["source_kind"] == (
        listing_revisions.SOURCE_ADOPT_CANDIDATE
    )
    assert compared["left"]["version"] == 1
    assert compared["right"]["version"] == 3
    assert compared["right"]["parent_version"] == 2
    assert compared["left"]["fact_revision"] == fact_revision
    assert compared["right"]["fact_revision"] == fact_revision
    assert compared["left"]["created_at"]
    assert compared["right"]["created_at"]
    assert compared["variants_unchanged"] is True
    assert compared["amounts_unchanged"] is True
    assert compared["history_read_only"] is True


def test_compare_reports_missing_versions(
    workflow_store: Any, review_store: Any, generation_store: Any, revision_store: Any,
    listing_source: Any,
) -> None:
    ready(review_store, workflow_store)
    draft = make_draft(generation_store, review_store, listing_source)
    seed_revision(revision_store, generation_store, review_store, listing_source, draft)
    compared = listing_revisions.compare_revisions(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        left_version=1,
        right_version=9,
        store=revision_store,
    )
    assert compared["code"] == listing_revisions.REVISION_NOT_FOUND_CODE
    assert compared["missing_versions"] == [9]
    assert compared["available_versions"] == [1]


def test_history_is_complete_and_append_only(
    workflow_store: Any, review_store: Any, generation_store: Any, revision_store: Any,
    listing_source: Any,
) -> None:
    ready(review_store, workflow_store)
    draft = make_draft(generation_store, review_store, listing_source)
    first = seed_revision(
        revision_store, generation_store, review_store, listing_source, draft
    )
    edit(
        revision_store,
        review_store,
        listing_source,
        expected_version=1,
        edits=[{"field": "bullets", "statements": hand_edited_bullets(first)}],
    )
    accepted = request_regen(revision_store, listing_source, expected_version=2)
    candidate_id = accepted.body["candidate"]["candidate_id"]
    run_regen(revision_store, generation_store, review_store, listing_source, candidate_id)
    decide(
        revision_store,
        review_store,
        listing_source,
        candidate_id=candidate_id,
        decision="reject",
        expected_version=2,
    )

    state = listing_revisions.read_revision_state(
        scope_id=SCOPE_ID, product_id=PRODUCT_ID, store=revision_store
    )
    kinds = [item["kind"] for item in state["history"]]
    assert kinds == [
        listing_revisions.EVENT_REVISION_CREATED,
        listing_revisions.EVENT_MANUAL_EDIT_APPLIED,
        listing_revisions.EVENT_REGENERATION_REQUESTED,
        listing_revisions.EVENT_REGENERATION_RESOLVED,
        listing_revisions.EVENT_CANDIDATE_DISCARDED,
    ]
    assert state["history_truncated"] is False
    assert [item["version"] for item in state["revisions"]] == [1, 2]
    assert state["candidates"][0]["status"] == listing_revisions.CANDIDATE_DISCARDED


def test_store_error_becomes_503(
    revision_admin: Admin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """存储不可用必须转成 503，不能漏成 500。"""

    class BrokenStore(listing_revisions.RevisionStore):
        def find_revision(self, scope_id, revision_id):
            raise listing_revisions.RevisionStoreError("broken")

        def find_version(self, scope_id, listing_id, version):
            raise listing_revisions.RevisionStoreError("broken")

        def list_revisions(self, scope_id, product_id=None, listing_id=None):
            raise listing_revisions.RevisionStoreError("broken")

        def find_candidate(self, scope_id, candidate_id):
            raise listing_revisions.RevisionStoreError("broken")

        def list_candidates(self, scope_id, product_id=None, listing_id=None):
            raise listing_revisions.RevisionStoreError("broken")

        def list_events(self, scope_id, product_id=None, listing_id=None):
            raise listing_revisions.RevisionStoreError("broken")

        def commit(self, bundle):
            raise listing_revisions.RevisionStoreError("broken")

    monkeypatch.setattr(listing_revisions, "_STORE", BrokenStore())
    response = revision_admin.get(REVISIONS_PATH.format(product_id="prd-any"))
    assert response.status_code == 503


# --- HTTP --------------------------------------------------------------


def test_http_seed_edit_regenerate_and_adopt(revision_admin: Admin) -> None:
    product_id, image_id, asset_ids, _variants = http_setup(revision_admin, "http-r")
    snapshot = run_http_workflow(
        revision_admin, product_id, image_id, asset_ids, "http-r-run"
    )
    opened = revision_admin.post(
        SESSIONS_PATH.format(product_id=product_id),
        {"thread_id": snapshot["thread_id"]},
        "http-r-session",
    )
    assert opened.status_code == 200, opened.text
    http_seed_confirmed(revision_admin, product_id, snapshot)

    generated = revision_admin.post(
        DRAFTS_PATH.format(product_id=product_id), {}, "http-r-draft"
    )
    assert generated.status_code == 200, generated.text
    draft = generated.json()["draft"]

    revisions_path = REVISIONS_PATH.format(product_id=product_id)
    seeded = revision_admin.post(
        revisions_path, {"draft_id": draft["draft_id"]}, "http-r-seed"
    )
    assert seeded.status_code == 201, seeded.text
    first = seeded.json()["revision"]
    assert first["approved"] is False
    assert first["listing_approved"] is False
    assert first["approved_for_export"] is False
    assert not (keys_of(seeded.json()) & set(FORBIDDEN_KEYS))

    # 重放同一请求：HTTP 幂等记录直接返回原结果，不再写第二版。
    replayed = revision_admin.post(
        revisions_path, {"draft_id": draft["draft_id"]}, "http-r-seed"
    )
    assert replayed.status_code == 201
    assert replayed.json()["revision"]["revision_id"] == first["revision_id"]

    bullets = [
        dict(item)
        for block in first["fields"]
        if block["field"] == "bullets"
        for item in block["statements"]
    ]
    bullets[0]["text"] = f"{bullets[0]['text']}{HAND_EDIT_SUFFIX}"
    edited = revision_admin.post(
        EDITS_PATH.format(product_id=product_id),
        {"expected_version": 1, "edits": [{"field": "bullets", "statements": bullets}]},
        "http-r-edit",
    )
    assert edited.status_code == 201, edited.text
    second = edited.json()["revision"]
    assert second["version"] == 2
    assert second["changed_fields"] == ["bullets"]

    regenerations_path = REGENERATIONS_PATH.format(product_id=product_id)
    accepted = revision_admin.post(
        regenerations_path,
        {"field": "title", "style": "neutral", "expected_version": 2},
        "http-r-regen",
    )
    assert accepted.status_code == 202, accepted.text
    candidate_id = accepted.json()["candidate"]["candidate_id"]
    assert accepted.json()["auto_adopted"] is False

    polled = revision_admin.get(
        CANDIDATE_PATH.format(product_id=product_id, candidate_id=candidate_id)
    )
    assert polled.status_code == 200, polled.text
    assert polled.json()["candidate"]["status"] == listing_revisions.CANDIDATE_QUEUED

    resolved = revision_admin.post(
        RUN_PATH.format(product_id=product_id, candidate_id=candidate_id), {}, "http-r-run2"
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["diff"]["field"] == "title"
    assert resolved.json()["manuscript_rewritten"] is False

    adopted = revision_admin.post(
        DECISION_PATH.format(product_id=product_id, candidate_id=candidate_id),
        {"decision": "adopt", "expected_version": 2},
        "http-r-adopt",
    )
    assert adopted.status_code == 201, adopted.text
    third = adopted.json()["revision"]
    assert third["version"] == 3
    assert third["changed_fields"] == ["title"]
    assert third["content"]["bullets"] == second["content"]["bullets"]

    listed = revision_admin.get(revisions_path)
    assert listed.status_code == 200, listed.text
    assert listed.json()["current_revision"]["version"] == 3
    assert len(listed.json()["revisions"]) == 3

    compared = revision_admin.get(
        COMPARE_PATH.format(product_id=product_id),
        params={"left_version": 1, "right_version": 3},
    )
    assert compared.status_code == 200, compared.text
    assert compared.json()["changed_fields"] == ["bullets", "title"]
    assert compared.json()["variants_unchanged"] is True
    assert compared.json()["amounts_unchanged"] is True


def test_http_auth_csrf_and_validation(revision_admin: Admin) -> None:
    product_id, image_id, asset_ids, _variants = http_setup(revision_admin, "http-v")
    snapshot = run_http_workflow(
        revision_admin, product_id, image_id, asset_ids, "http-v-run"
    )
    opened = revision_admin.post(
        SESSIONS_PATH.format(product_id=product_id),
        {"thread_id": snapshot["thread_id"]},
        "http-v-session",
    )
    assert opened.status_code == 200, opened.text
    path = REVISIONS_PATH.format(product_id=product_id)
    body: dict[str, Any] = {"draft_id": "lgd-missing"}

    anonymous = TestClient(main.app)
    unauthenticated = anonymous.post(path, json=body, headers={"Origin": ALLOWED_ORIGIN})
    assert unauthenticated.status_code == 401

    missing_key = revision_admin.post(path, body, None)
    assert missing_key.status_code == 400

    no_csrf = revision_admin.client.post(
        path,
        json=body,
        headers={
            "Origin": ALLOWED_ORIGIN,
            main.IDEMPOTENCY_HEADER_NAME: "http-v-nocsrf",
        },
    )
    assert no_csrf.status_code == 403

    bad_origin = revision_admin.client.post(
        path,
        json=body,
        headers={
            "Origin": "http://evil.example",
            main.CSRF_HEADER_NAME: revision_admin.csrf,
            main.IDEMPOTENCY_HEADER_NAME: "http-v-origin",
        },
    )
    assert bad_origin.status_code == 403

    # 缺候选版本标识：只读阶段拒绝，不写任何记录。
    missing_draft = revision_admin.post(path, {}, "http-v-nodraft")
    assert missing_draft.status_code == 422
    assert missing_draft.json()["code"] == listing_revisions.DRAFT_REQUIRED_CODE

    # 候选版本不存在：404。
    unknown = revision_admin.post(path, body, "http-v-unknown")
    assert unknown.status_code == 404
    assert unknown.json()["code"] == listing_revisions.DRAFT_NOT_FOUND_CODE

    # 重生成缺字段或风格：422，不受理。
    regenerations_path = REGENERATIONS_PATH.format(product_id=product_id)
    no_field = revision_admin.post(
        regenerations_path, {"style": "neutral", "expected_version": 1}, "http-v-nofield"
    )
    assert no_field.status_code == 422
    assert no_field.json()["code"] == listing_revisions.FIELD_REQUIRED_CODE
    no_style = revision_admin.post(
        regenerations_path, {"field": "title", "expected_version": 1}, "http-v-nostyle"
    )
    assert no_style.status_code == 422
    assert no_style.json()["code"] == listing_revisions.STYLE_REQUIRED_CODE
