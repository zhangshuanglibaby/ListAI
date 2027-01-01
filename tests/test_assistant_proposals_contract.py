"""#40 预览并确认受控重新生成任务的接口契约测试（不需要 Docker）。

提议存储、修订存储与批次存储都使用各自模块自带的内存替身（PostgreSQL 实现与之逐条
对应，真实迁移未在本机执行）；商品、任务与刊登来源用最小替身。全部结果只来自本文件
构造的回放，不联网、不调用付费模型、不写任何文件。

本文件同时钉住五条边界：

- ``propose_regeneration`` 与 ``propose_batch_task`` **只产生提议**：预览行绑定原目标、
  字段、版本、模式、摘要与有效期，并显示数量与费用提示；不入队任何任务、不写任何
  候选、不派发任何一款；
- 助手**没有写工具**：白名单只有两个提议工具，改价、确认事实、批准、删除、重置、
  导出与发布一律拒绝，并只回指人工操作入口；
- 只有 admin 主动确认、且后端重新核对范围、版本、有效期与预算后才入队；过期、目标
  变更或范围被篡改都拒绝，并要求重新预览；
- 同一确认重放只产生**一个**有效批次，结果仍是候选，进度卡读取真实状态；
- 切换商品保留原范围：范围绑定在提议行里，确认时的实际范围必须与预览一致。

验收演练（AC4）：三款仅标题 —— 未确认零任务、确认一次、重复确认、过期与篡改范围。
"""

from __future__ import annotations

import ast
import importlib.util
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

import app.main as main
import app.tasks as tasks_module
from app import (
    assistant,
    assistant_proposals,
    batch_processing,
    listing_generation,
    listing_revisions,
    products as products_module,
)
from test_image_contract import (  # 复用 #10 的假存储与登录夹具
    ALLOWED_ORIGIN,
    Admin,
    FakeProducts,
    FakeWorkspace,
    admin,  # noqa: F401  pytest 夹具
    fake_assets,  # noqa: F401  pytest 夹具
    fake_images,  # noqa: F401  pytest 夹具
    fake_products,  # noqa: F401  pytest 夹具
    fake_skus,  # noqa: F401  pytest 夹具
    private_root,  # noqa: F401  pytest 夹具
)

PROPOSALS_PATH = "/api/v1/assistant/proposals"
CONFIRM_PATH = "/api/v1/proposals/{proposal_id}/confirm"

SCOPE_ID = "normal"

PRODUCT_A = "prd-a"
PRODUCT_B = "prd-b"
PRODUCT_C = "prd-c"
PRODUCT_D = "prd-d"
THREE_PRODUCTS = [PRODUCT_A, PRODUCT_B, PRODUCT_C]

MODULE_PATH = Path(assistant_proposals.__file__).resolve()
MIGRATION_PATH = (
    MODULE_PATH.parents[1] / "migrations" / "versions" / "0030_assistant_proposals.py"
)

# 源码层面钉住：提议模块不联网、不落文件、不碰任何业务决定模块。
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
)
FORBIDDEN_SOURCE_IMPORTS = (
    "assistant",
    "evidence_review",
    "claim_review",
    "draft_csv",
    "verified_download",
    "listing_generation",
    "listing_prices",
    "local_preview",
    "extractions",
    "tasks",
    "worker",
    "human_resume",
    "understanding_workflow",
)

# 助手永远不能有的工具意图：改价、确认事实、批准、删除、重置、导出、发布。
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


# --- 替身 ---------------------------------------------------------------


class FakeListingRecord:
    """最小刊登记录：只提供 #29 读取与校验用到的字段。"""

    def __init__(self, listing_id: str, scope_id: str, product_id: str) -> None:
        self.listing_id = listing_id
        self.scope_id = scope_id
        self.product_id = product_id
        self.handle = f"handle-{product_id}"
        self.market = "US"
        self.channel = "shopify"
        self.status = "DRAFT"
        self.price = None
        self.revision = 1
        self.variants: tuple[Any, ...] = ()


class MultiListingSource:
    """按商品给出刊登的只读来源；#40 不得创建或修改任何刊登。"""

    ListingStoreError = listing_revisions.listings.ListingStoreError

    def __init__(self) -> None:
        self.rows: dict[str, FakeListingRecord] = {}
        self.calls = 0

    def add(self, product_id: str) -> str:
        listing_id = f"lst-{product_id}"
        self.rows[product_id] = FakeListingRecord(listing_id, SCOPE_ID, product_id)
        return listing_id

    def find_listing_by_product(self, scope_id: str, product_id: str) -> Any | None:
        self.calls += 1
        record = self.rows.get(product_id)
        if record is None or record.scope_id != scope_id:
            return None
        return record


class FakeTasks:
    """最小任务替身：只有批次派发用到的表面。"""

    TaskStoreError = tasks_module.TaskStoreError
    PROFILE_CHECK_OPERATION = tasks_module.PROFILE_CHECK_OPERATION

    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []

    def create_task(
        self,
        scope_id: str,
        product_id: str,
        operation: str,
        input_revision: int,
        idem_namespace: str,
        idem_key: str,
        fingerprint: str,
        note: str | None = None,
    ) -> Any:
        for row in self.created:
            if row["namespace"] == idem_namespace and row["key"] == idem_key:
                return tasks_module.TaskCreation(
                    body={"task_id": row["task_id"]}, status_code=202, replayed=True
                )
        task_id = f"tsk-{len(self.created) + 1:04d}"
        self.created.append(
            {
                "namespace": idem_namespace,
                "key": idem_key,
                "task_id": task_id,
                "product_id": product_id,
                "input_revision": int(input_revision),
            }
        )
        return tasks_module.TaskCreation(
            body={"task_id": task_id}, status_code=202, replayed=False
        )

    def has_active_tasks(self, scope_id: str) -> bool:
        return False


# --- 夹具 ---------------------------------------------------------------


@pytest.fixture()
def proposal_store() -> Iterator[Any]:
    memory = assistant_proposals.InMemoryProposalStore()
    assistant_proposals.bind_store(memory)
    try:
        yield memory
    finally:
        assistant_proposals.bind_store(None)


@pytest.fixture()
def revision_store() -> Iterator[Any]:
    memory = listing_revisions.InMemoryRevisionStore()
    listing_revisions.bind_store(memory)
    try:
        yield memory
    finally:
        listing_revisions.bind_store(None)


@pytest.fixture()
def batch_store() -> Iterator[Any]:
    memory = batch_processing.InMemoryBatchStore()
    batch_processing.bind_store(memory)
    try:
        yield memory
    finally:
        batch_processing.bind_store(None)


@pytest.fixture()
def listing_source(monkeypatch: pytest.MonkeyPatch) -> MultiListingSource:
    source = MultiListingSource()
    monkeypatch.setattr(listing_revisions, "listings", source)
    return source


def seed_revision(store: Any, product_id: str, listing_id: str, version: int) -> None:
    store.commit(
        {
            "revisions": [
                {
                    "revision_id": f"lrv-{product_id}-{version}",
                    "scope_id": SCOPE_ID,
                    "product_id": product_id,
                    "listing_id": listing_id,
                    "version": version,
                    "parent_revision_id": None,
                    "parent_version": None,
                    "source_kind": "draft_seed",
                    "source_id": "drf-1",
                    "fact_revision": 1,
                    "listing_revision": 1,
                    "input_version": 1,
                    "fields": [],
                    "field_sources": {},
                    "changed_fields": [],
                    "listing_snapshot": {},
                    "content_digest": f"dg-{product_id}-{version}",
                }
            ]
        }
    )


@pytest.fixture()
def seeded(
    fake_products: FakeProducts,
    revision_store: Any,
    listing_source: MultiListingSource,
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    # 提议模块按自己的模块级引用读取商品；替身必须同时装到模块上。
    monkeypatch.setattr(assistant_proposals, "products", fake_products)
    now = datetime.now(timezone.utc)
    for index, product_id in enumerate(
        (PRODUCT_A, PRODUCT_B, PRODUCT_C, PRODUCT_D), start=1
    ):
        fake_products.rows[product_id] = products_module.ProductRecord(
            product_id=product_id,
            scope_id=SCOPE_ID,
            internal_code=f"AP-{index:03d}",
            name=f"助手提议商品{index}",
            archive_status=products_module.DRAFT_STATUS,
            revision=1,
            created_at=now,
            updated_at=now,
        )
        listing_id = listing_source.add(product_id)
        seed_revision(revision_store, product_id, listing_id, 1)
    return fake_products


@pytest.fixture()
def proposal_admin(
    admin: Admin,  # noqa: F811
    seeded: FakeProducts,
    monkeypatch: pytest.MonkeyPatch,
    proposal_store: Any,  # noqa: F811
    revision_store: Any,  # noqa: F811
    batch_store: Any,  # noqa: F811
    listing_source: MultiListingSource,  # noqa: F811
) -> Admin:
    monkeypatch.setattr(main, "tasks", FakeTasks())
    return admin


# --- 直接调用 -----------------------------------------------------------


def propose_titles(
    store: Any,
    *,
    product_ids: list[str] | None = None,
    field: str = "title",
    style: str = "neutral",
    ttl_seconds: int | None = None,
) -> Any:
    return assistant_proposals.propose_regeneration(
        scope_id=SCOPE_ID,
        product_ids=THREE_PRODUCTS if product_ids is None else product_ids,
        field=field,
        style=style,
        question="只重写这三款标题",
        ttl_seconds=ttl_seconds,
        store=store,
    )


def propose_tasks(
    store: Any,
    *,
    product_ids: list[str] | None = None,
    budget: int = 2,
) -> Any:
    return assistant_proposals.propose_batch_task(
        scope_id=SCOPE_ID,
        product_ids=THREE_PRODUCTS if product_ids is None else product_ids,
        operation="profile_check",
        concurrency_budget=budget,
        question="对这三款跑一次资料核对",
        store=store,
    )


def confirm(
    store: Any,
    proposal: dict[str, Any],
    *,
    scope_digest: str | None = None,
    target_digest: str | None = None,
    product_ids: list[str] | None = None,
    concurrency_budget: int | None = None,
    confirm_key: str = "confirm-1",
    dispatch: Any = None,
) -> Any:
    return assistant_proposals.confirm_proposal(
        scope_id=SCOPE_ID,
        proposal_id=proposal["proposal_id"],
        scope_digest=proposal["scope_digest"] if scope_digest is None else scope_digest,
        target_digest=proposal["target_digest"] if target_digest is None else target_digest,
        confirm_key=confirm_key,
        product_ids=product_ids,
        concurrency_budget=concurrency_budget,
        dispatch=dispatch,
        store=store,
    )


def candidate_ids(store: Any) -> list[str]:
    return sorted(store.candidates)


def task_count(fake_tasks: Any) -> int:
    return len(fake_tasks.created)


# --- 路由、源码与迁移 ---------------------------------------------------


def test_routes_are_registered() -> None:
    paths = main.app.openapi()["paths"]
    assert PROPOSALS_PATH in paths and "post" in paths[PROPOSALS_PATH]
    assert PROPOSALS_PATH + "/{proposal_id}" in paths
    assert "get" in paths[PROPOSALS_PATH + "/{proposal_id}"]
    assert "/api/v1/proposals/{proposal_id}/confirm" in paths
    assert "post" in paths["/api/v1/proposals/{proposal_id}/confirm"]


def test_module_has_no_duplicate_top_level_names() -> None:
    names: list[str] = []
    for line in MODULE_PATH.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)", line)
        if match:
            names.append(match.group(1))
    duplicates = sorted({name for name in names if names.count(name) > 1})
    assert duplicates == []


def test_migration_matches_module_schema() -> None:
    spec = importlib.util.spec_from_file_location("mig0030", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def normalized(statements: Any) -> list[str]:
        return [" ".join(str(item).split()) for item in statements]

    assert normalized(module.UPGRADE_STATEMENTS) == normalized(
        assistant_proposals.SCHEMA_STATEMENTS
    )
    for statement in assistant_proposals.SCHEMA_STATEMENTS:
        assert "IF NOT EXISTS" in statement


def test_postgres_row_mapper_matches_the_select_columns() -> None:
    def columns(name: str) -> list[str]:
        return [item.strip() for item in name.split(",")]

    assert columns(assistant_proposals._PROPOSAL_COLUMNS) == [
        "proposal_id",
        "scope_id",
        "tool",
        "status",
        "question",
        "product_ids",
        "product_count",
        "field",
        "style",
        "operation",
        "concurrency_budget",
        "mode",
        "scope_digest",
        "target_digest",
        "selection_digest",
        "targets",
        "cost_hint",
        "expires_at",
        "confirmed_at",
        "confirm_key",
        "result",
        "created_at",
        "updated_at",
    ]

    row = assistant_proposals._proposal_row(
        [
            "prp-1",
            SCOPE_ID,
            "propose_regeneration",
            "PREVIEWED",
            "只重写标题",
            '["prd-a"]',
            1,
            "title",
            "neutral",
            None,
            2,
            "replay",
            "sd",
            "td",
            None,
            "[]",
            "{}",
            None,
            None,
            None,
            "{}",
            None,
            None,
        ]
    )
    assert row["proposal_id"] == "prp-1"
    assert row["product_ids"] == ["prd-a"]
    assert row["product_count"] == 1
    assert row["concurrency_budget"] == 2
    assert row["targets"] == []
    assert row["cost_hint"] == {}
    assert row["result"] == {}


def test_module_never_reaches_outside_or_touches_business_decisions() -> None:
    source = MODULE_PATH.read_text(encoding="utf-8")
    for token in FORBIDDEN_SOURCE_TOKENS:
        assert token not in source, f"提议模块不应出现 {token}"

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
        assert name not in imported, f"提议模块不应导入 {name}"
        assert name not in attributes, f"提议模块不应调用 {name}"


def test_tool_whitelist_only_contains_proposal_tools() -> None:
    assert assistant_proposals.ALLOWED_TOOLS == (
        "propose_regeneration",
        "propose_batch_task",
    )
    for name in assistant_proposals.ALLOWED_TOOLS:
        assert name not in assistant_proposals.FORBIDDEN_TOOLS
    for intent in WRITE_TOOL_INTENTS:
        assert intent in assistant_proposals.FORBIDDEN_TOOLS, intent
        assert intent not in assistant_proposals.ALLOWED_TOOLS

    # #38 的助手工具面仍然只有两个只读工具：#40 没有给它加任何写工具。
    assert set(assistant.ALLOWED_TOOLS) == {"search_products", "get_product_detail"}
    for intent in WRITE_TOOL_INTENTS:
        assert intent not in assistant.ALLOWED_TOOLS


def test_supported_fields_styles_and_operations_match_the_upstream_modules() -> None:
    assert tuple(assistant_proposals.SUPPORTED_FIELDS) == tuple(
        listing_revisions.EDITABLE_FIELDS
    )
    assert tuple(assistant_proposals.SUPPORTED_STYLES) == tuple(
        listing_generation.VALID_STYLES
    )
    assert tuple(assistant_proposals.SUPPORTED_OPERATIONS) == (
        tasks_module.PROFILE_CHECK_OPERATION,
    )


def test_guarantees_pin_the_boundaries() -> None:
    guarantees = assistant_proposals._guarantees()
    assert guarantees["auto_confirm"] is False
    assert guarantees["auto_enqueue"] is False
    assert guarantees["human_only"] is True
    assert guarantees["proposal_only_tools"] is True
    assert guarantees["propose_never_enqueues"] is True
    assert guarantees["confirm_requires_admin"] is True
    assert guarantees["assistant_may_confirm"] is False
    assert guarantees["assistant_may_change_price"] is False
    assert guarantees["assistant_may_confirm_facts"] is False
    assert guarantees["assistant_may_approve"] is False
    assert guarantees["assistant_may_delete"] is False
    assert guarantees["assistant_may_reset"] is False
    assert guarantees["assistant_may_export"] is False
    assert guarantees["assistant_may_publish"] is False
    assert guarantees["scope_never_expands"] is True
    assert guarantees["reconfirm_creates_second_batch"] is False
    assert guarantees["expired_proposal_requires_repreview"] is True
    assert guarantees["tampered_scope_rejected"] is True
    assert guarantees["result_stays_candidate"] is True
    assert guarantees["progress_reads_real_state"] is True


# --- 验收一：提议只产生提议 ---------------------------------------------


def test_proposal_binds_targets_fields_versions_mode_digest_and_expiry(
    proposal_store: Any, revision_store: Any, batch_store: Any, seeded: Any
) -> None:
    outcome = propose_titles(proposal_store)
    assert outcome.status_code == 201, outcome.body
    body = outcome.body
    view = body["proposal"]

    assert view["product_ids"] == THREE_PRODUCTS
    assert view["product_count"] == 3
    assert view["field"] == "title"
    assert view["style"] == "neutral"
    assert view["mode"] == "replay"
    assert view["scope_digest"]
    assert view["target_digest"]
    assert view["expires_at"]
    assert view["expired"] is False
    assert view["status"] == assistant_proposals.PROPOSAL_PREVIEWED
    assert view["enqueued"] is False
    assert [row["base_version"] for row in view["targets"]] == [1, 1, 1]
    assert [row["listing_id"] for row in view["targets"]] == [
        f"lst-{pid}" for pid in THREE_PRODUCTS
    ]
    # 数量与费用提示。
    assert view["cost_hint"]["product_count"] == 3
    assert view["cost_hint"]["external_model_calls"] == 0
    assert view["cost_hint"]["estimated_units"] > 0

    # 提议不入队：没有候选、没有批次、没有单款、没有任何任务。
    assert body["enqueued"] is False
    assert body["tasks_created"] == 0
    assert candidate_ids(revision_store) == []
    assert batch_store.batches == {}
    assert batch_store.items == {}


def test_batch_task_proposal_also_only_previews(
    proposal_store: Any, revision_store: Any, batch_store: Any, seeded: Any
) -> None:
    outcome = propose_tasks(proposal_store, budget=3)
    assert outcome.status_code == 201, outcome.body
    view = outcome.body["proposal"]
    assert view["tool"] == "propose_batch_task"
    assert view["operation"] == "profile_check"
    assert view["concurrency_budget"] == 3
    assert view["selection_digest"]
    assert [row["input_revision"] for row in view["targets"]] == [1, 1, 1]
    assert candidate_ids(revision_store) == []
    assert batch_store.batches == {}
    assert batch_store.items == {}


def test_proposal_refuses_an_empty_or_oversized_scope(proposal_store: Any) -> None:
    empty = propose_titles(proposal_store, product_ids=[])
    assert empty.status_code == 422
    assert empty.body["code"] == assistant_proposals.EXPLICIT_SELECTION_REQUIRED_CODE

    oversized = propose_titles(
        proposal_store, product_ids=[f"prd-{index}" for index in range(60)]
    )
    assert oversized.status_code == 422
    assert oversized.body["code"] == assistant_proposals.EXPLICIT_SELECTION_REQUIRED_CODE
    assert proposal_store.proposals == {}


def test_proposal_refuses_unsupported_field_style_and_operation(
    proposal_store: Any, seeded: Any
) -> None:
    bad_field = propose_titles(proposal_store, field="price")
    assert bad_field.status_code == 422
    assert bad_field.body["code"] == assistant_proposals.UNSUPPORTED_FIELD_CODE

    bad_style = propose_titles(proposal_store, style="flashy")
    assert bad_style.status_code == 422
    assert bad_style.body["code"] == assistant_proposals.UNSUPPORTED_STYLE_CODE

    bad_operation = assistant_proposals.propose_batch_task(
        scope_id=SCOPE_ID,
        product_ids=THREE_PRODUCTS,
        operation="publish",
        store=proposal_store,
    )
    assert bad_operation.status_code == 422
    assert bad_operation.body["code"] == assistant_proposals.UNSUPPORTED_OPERATION_CODE
    assert proposal_store.proposals == {}


def test_proposal_refuses_products_without_a_manuscript(
    proposal_store: Any, revision_store: Any, seeded: Any
) -> None:
    revision_store.revisions.clear()
    outcome = propose_titles(proposal_store)
    assert outcome.status_code == 422
    assert outcome.body["code"] == assistant_proposals.TARGET_NOT_READY_CODE
    assert {row["product_id"] for row in outcome.body["unready"]} == set(THREE_PRODUCTS)
    assert proposal_store.proposals == {}


def test_proposal_refuses_products_outside_the_scope(
    proposal_store: Any, seeded: Any
) -> None:
    outcome = propose_titles(proposal_store, product_ids=[PRODUCT_A, "prd-ghost"])
    assert outcome.status_code == 422
    assert outcome.body["code"] == assistant_proposals.TARGET_NOT_READY_CODE
    assert proposal_store.proposals == {}


# --- 验收二：切换商品保留原范围；确认才入队 -----------------------------


def test_switching_the_selected_product_keeps_the_original_scope(
    proposal_store: Any, revision_store: Any, seeded: Any
) -> None:
    created = propose_titles(proposal_store)
    proposal = created.body["proposal"]

    # 运营在界面上换了一款商品：提议行里的原范围不变。
    read = assistant_proposals.read_proposal(
        scope_id=SCOPE_ID, proposal_id=proposal["proposal_id"], store=proposal_store
    )
    assert read["proposal"]["product_ids"] == THREE_PRODUCTS

    # 确认时提交新的范围：拒绝，范围既不扩大也不静默缩小。
    outcome = confirm(
        proposal_store, proposal, product_ids=[PRODUCT_A, PRODUCT_B, PRODUCT_C, PRODUCT_D]
    )
    assert outcome.status_code == 409
    assert outcome.body["code"] == assistant_proposals.SCOPE_TAMPERED_CODE
    assert outcome.body["writes"] == 0
    assert candidate_ids(revision_store) == []


def test_confirm_rechecks_and_enqueues_once(
    proposal_store: Any, revision_store: Any, seeded: Any
) -> None:
    created = propose_titles(proposal_store)
    proposal = created.body["proposal"]
    outcome = confirm(proposal_store, proposal)
    assert outcome.status_code == 200, outcome.body
    body = outcome.body
    assert body["confirmed"] is True
    assert body["replayed"] is False
    assert body["tasks_created"] == 3
    assert body["proposal"]["status"] == assistant_proposals.PROPOSAL_CONFIRMED
    assert body["proposal"]["enqueued"] is True

    enqueued = body["result"]["enqueued"]
    assert [row["product_id"] for row in enqueued] == THREE_PRODUCTS
    assert len(candidate_ids(revision_store)) == 3
    for row in enqueued:
        stored = revision_store.candidates[row["candidate_id"]]
        assert stored["status"] == listing_revisions.CANDIDATE_QUEUED
        assert stored["field"] == "title"
        assert stored["base_version"] == 1


def test_confirm_requires_a_confirm_key(proposal_store: Any, seeded: Any) -> None:
    created = propose_titles(proposal_store)
    proposal = created.body["proposal"]
    outcome = assistant_proposals.confirm_proposal(
        scope_id=SCOPE_ID,
        proposal_id=proposal["proposal_id"],
        scope_digest=proposal["scope_digest"],
        target_digest=proposal["target_digest"],
        confirm_key="  ",
        store=proposal_store,
    )
    assert outcome.status_code == 422
    assert outcome.body["code"] == assistant_proposals.CONFIRM_KEY_REQUIRED_CODE
    assert proposal_store.proposals[proposal["proposal_id"]]["status"] == (
        assistant_proposals.PROPOSAL_PREVIEWED
    )


def test_unknown_proposal_is_not_found(proposal_store: Any, seeded: Any) -> None:
    outcome = assistant_proposals.confirm_proposal(
        scope_id=SCOPE_ID,
        proposal_id="prp-ghost",
        scope_digest="x",
        target_digest="y",
        confirm_key="confirm-1",
        store=proposal_store,
    )
    assert outcome.status_code == 404
    assert outcome.body["code"] == assistant_proposals.PROPOSAL_NOT_FOUND_CODE


def test_expired_proposal_requires_a_new_preview(
    proposal_store: Any,
    revision_store: Any,
    seeded: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = propose_titles(proposal_store, ttl_seconds=60)
    proposal = created.body["proposal"]
    writes_before = len(proposal_store.writes)

    future = datetime.now(timezone.utc) + timedelta(seconds=600)
    monkeypatch.setattr(assistant_proposals, "_now", lambda: future)

    outcome = confirm(proposal_store, proposal)
    assert outcome.status_code == 409
    assert outcome.body["code"] == assistant_proposals.PROPOSAL_EXPIRED_CODE
    assert outcome.body["repreview_required"] is True
    assert outcome.body["writes"] == 0
    assert outcome.body["tasks_created"] == 0
    assert candidate_ids(revision_store) == []
    assert len(proposal_store.writes) == writes_before
    assert proposal_store.proposals[proposal["proposal_id"]]["status"] == (
        assistant_proposals.PROPOSAL_PREVIEWED
    )


def test_changed_target_version_requires_a_new_preview(
    proposal_store: Any, revision_store: Any, seeded: Any
) -> None:
    created = propose_titles(proposal_store)
    proposal = created.body["proposal"]

    # 手稿被别处更新到第二版：确认时的版本核对必须拦下。
    seed_revision(revision_store, PRODUCT_A, f"lst-{PRODUCT_A}", 2)

    outcome = confirm(proposal_store, proposal)
    assert outcome.status_code == 409
    assert outcome.body["code"] == assistant_proposals.TARGET_CHANGED_CODE
    assert outcome.body["repreview_required"] is True
    assert candidate_ids(revision_store) == []
    assert proposal_store.proposals[proposal["proposal_id"]]["status"] == (
        assistant_proposals.PROPOSAL_PREVIEWED
    )


def test_tampered_scope_digest_is_rejected(
    proposal_store: Any, revision_store: Any, seeded: Any
) -> None:
    created = propose_titles(proposal_store)
    proposal = created.body["proposal"]

    outcome = confirm(proposal_store, proposal, scope_digest="tampered-digest")
    assert outcome.status_code == 409
    assert outcome.body["code"] == assistant_proposals.SCOPE_TAMPERED_CODE
    assert outcome.body["previewed_product_ids"] == THREE_PRODUCTS
    assert candidate_ids(revision_store) == []


def test_tampered_version_digest_is_rejected(
    proposal_store: Any, revision_store: Any, seeded: Any
) -> None:
    created = propose_titles(proposal_store)
    proposal = created.body["proposal"]

    outcome = confirm(proposal_store, proposal, target_digest="tampered-digest")
    assert outcome.status_code == 409
    assert outcome.body["code"] == assistant_proposals.VERSION_TAMPERED_CODE
    assert candidate_ids(revision_store) == []


def test_tampered_budget_is_rejected(
    proposal_store: Any, revision_store: Any, batch_store: Any, seeded: Any
) -> None:
    created = propose_tasks(proposal_store, budget=2)
    proposal = created.body["proposal"]

    outcome = confirm(proposal_store, proposal, concurrency_budget=8)
    assert outcome.status_code == 409
    assert outcome.body["code"] == assistant_proposals.BUDGET_CHANGED_CODE
    assert batch_store.batches == {}


# --- 验收三：重复确认只产生一个有效批次，结果仍为候选 -------------------


def test_repeat_confirm_produces_only_one_batch(
    proposal_store: Any, revision_store: Any, seeded: Any
) -> None:
    created = propose_titles(proposal_store)
    proposal = created.body["proposal"]

    first = confirm(proposal_store, proposal, confirm_key="confirm-1")
    assert first.status_code == 200
    assert first.body["confirmed"] is True
    first_ids = [row["candidate_id"] for row in first.body["result"]["enqueued"]]

    writes_before = len(proposal_store.writes)
    second = confirm(proposal_store, proposal, confirm_key="confirm-2")
    assert second.status_code == 200
    assert second.body["confirmed"] is False
    assert second.body["replayed"] is True
    assert second.body["writes"] == 0
    assert second.body["tasks_created"] == 0
    assert [row["candidate_id"] for row in second.body["result"]["enqueued"]] == first_ids
    assert len(proposal_store.writes) == writes_before
    assert len(candidate_ids(revision_store)) == 3


def test_batch_task_confirm_creates_exactly_one_batch(
    proposal_store: Any, batch_store: Any, seeded: Any
) -> None:
    dispatched: list[dict[str, Any]] = []

    def dispatcher(item: dict[str, Any]) -> str:
        dispatched.append(dict(item))
        return f"tsk-{item['product_id']}-{item['attempt']}"

    created = propose_tasks(proposal_store, budget=2)
    proposal = created.body["proposal"]

    first = confirm(proposal_store, proposal, confirm_key="confirm-1", dispatch=dispatcher)
    assert first.status_code == 200, first.body
    assert first.body["result"]["kind"] == "batch"
    batch_id = first.body["result"]["batch_id"]
    assert len(batch_store.batches) == 1
    assert len(batch_store.items) == 3
    # 并发预算 2：只有两款被派发，第三款继续排队。
    assert len(dispatched) == 2

    second = confirm(proposal_store, proposal, confirm_key="confirm-2", dispatch=dispatcher)
    assert second.status_code == 200
    assert second.body["replayed"] is True
    assert second.body["result"]["batch_id"] == batch_id
    assert len(batch_store.batches) == 1
    assert len(dispatched) == 2


def test_regeneration_result_stays_a_candidate(
    proposal_store: Any, revision_store: Any, seeded: Any
) -> None:
    created = propose_titles(proposal_store)
    proposal = created.body["proposal"]
    outcome = confirm(proposal_store, proposal)
    assert outcome.status_code == 200

    # 结果仍是候选：只落持久队列行，不产生内容、不自动采纳、手稿原样保留。
    for row in outcome.body["result"]["enqueued"]:
        candidate = revision_store.candidates[row["candidate_id"]]
        assert candidate["status"] == listing_revisions.CANDIDATE_QUEUED
        assert candidate["candidate_fields"] is None
        assert candidate["adopted_revision_id"] is None
    assert outcome.body["result"]["auto_adopted"] is False
    revisions = revision_store.list_revisions(SCOPE_ID)
    assert len(revisions) == 4  # 四款各一版手稿，确认没有产生任何新修订


def test_progress_card_reads_the_real_state(
    proposal_store: Any, revision_store: Any, seeded: Any
) -> None:
    created = propose_titles(proposal_store)
    proposal = created.body["proposal"]

    before = assistant_proposals.read_proposal(
        scope_id=SCOPE_ID, proposal_id=proposal["proposal_id"], store=proposal_store
    )
    assert before["progress"]["enqueued"] is False
    assert before["progress"]["items"] == []
    assert before["card"]["card_type"] == assistant_proposals.CARD_TASK_PROGRESS

    confirm(proposal_store, proposal)
    after = assistant_proposals.read_proposal(
        scope_id=SCOPE_ID, proposal_id=proposal["proposal_id"], store=proposal_store
    )
    assert after["progress"]["enqueued"] is True
    assert after["progress"]["item_count"] == 3
    for item in after["progress"]["items"]:
        stored = revision_store.candidates[item["candidate_id"]]
        assert item["status"] == stored["status"]
        assert item["field"] == stored["field"]
        assert item["base_version"] == int(stored["base_version"])

    # 进度读取不推进任何状态。
    assert after["proposal"]["status"] == assistant_proposals.PROPOSAL_CONFIRMED
    assert len(candidate_ids(revision_store)) == 3


def test_read_unknown_proposal_is_not_found(proposal_store: Any) -> None:
    body = assistant_proposals.read_proposal(
        scope_id=SCOPE_ID, proposal_id="prp-ghost", store=proposal_store
    )
    assert body["code"] == assistant_proposals.PROPOSAL_NOT_FOUND_CODE


# --- 验收四（自动验证）：三款仅标题 -------------------------------------


def test_drill_three_products_title_only(
    proposal_store: Any, revision_store: Any, batch_store: Any, seeded: Any
) -> None:
    """未确认零任务 → 确认一次 → 重复确认 → 过期 → 篡改范围。"""
    # 1. 未确认：零任务。
    created = propose_titles(proposal_store)
    assert created.status_code == 201
    proposal = created.body["proposal"]
    assert proposal["field"] == "title"
    assert proposal["product_ids"] == THREE_PRODUCTS
    assert candidate_ids(revision_store) == []
    assert batch_store.batches == {}
    assert proposal_store.proposals[proposal["proposal_id"]]["status"] == (
        assistant_proposals.PROPOSAL_PREVIEWED
    )

    # 2. 确认一次：恰好三款、仅标题入队。
    first = confirm(proposal_store, proposal, confirm_key="confirm-1")
    assert first.status_code == 200
    assert first.body["tasks_created"] == 3
    assert len(candidate_ids(revision_store)) == 3
    assert {
        revision_store.candidates[row["candidate_id"]]["field"]
        for row in first.body["result"]["enqueued"]
    } == {"title"}

    # 3. 重复确认：仍是同一批，零新增。
    again = confirm(proposal_store, proposal, confirm_key="confirm-2")
    assert again.status_code == 200
    assert again.body["replayed"] is True
    assert again.body["tasks_created"] == 0
    assert len(candidate_ids(revision_store)) == 3

    # 4. 过期：新的预览过期后拒绝入队。
    expired = propose_titles(proposal_store, ttl_seconds=1)
    assert expired.status_code == 201
    expired_proposal = expired.body["proposal"]
    original_now = assistant_proposals._now
    try:
        assistant_proposals._now = lambda: original_now() + timedelta(seconds=120)
        rejected = confirm(proposal_store, expired_proposal, confirm_key="confirm-3")
    finally:
        assistant_proposals._now = original_now
    assert rejected.status_code == 409
    assert rejected.body["code"] == assistant_proposals.PROPOSAL_EXPIRED_CODE
    assert len(candidate_ids(revision_store)) == 3

    # 5. 篡改范围：拒绝入队，零新增。
    tampered = propose_titles(proposal_store)
    tampered_proposal = tampered.body["proposal"]
    rejected = confirm(
        proposal_store,
        tampered_proposal,
        product_ids=[PRODUCT_A, PRODUCT_B, PRODUCT_C, PRODUCT_D],
        confirm_key="confirm-4",
    )
    assert rejected.status_code == 409
    assert rejected.body["code"] == assistant_proposals.SCOPE_TAMPERED_CODE
    assert len(candidate_ids(revision_store)) == 3
    assert proposal_store.proposals[tampered_proposal["proposal_id"]]["status"] == (
        assistant_proposals.PROPOSAL_PREVIEWED
    )


def test_price_and_export_requests_only_point_to_the_manual_entry(
    proposal_store: Any, revision_store: Any, batch_store: Any, seeded: Any
) -> None:
    for tool_name in ("update_price", "change_price", "export", "create_export"):
        result = assistant_proposals.call_tool(
            tool_name,
            {"product_ids": THREE_PRODUCTS, "price": "29.99"},
            scope_id=SCOPE_ID,
            trace_id="trc-1",
            store=proposal_store,
        )
        assert result.ok is False
        assert result.permission_verdict == "denied"
        assert result.error_code == assistant_proposals.MANUAL_ENTRY_REQUIRED_CODE
        assert result.card is None
        entry = result.payload["manual_entry"]
        assert entry["entry"]
        assert entry["reason"]
        if tool_name in ("update_price", "change_price"):
            assert entry["intent"] == "改价"
            assert "listings" in entry["entry"]
        else:
            assert entry["intent"] == "导出"
            assert "exports" in entry["entry"]

    # 拒绝路径零写入：没有提议、没有候选、没有批次。
    assert proposal_store.proposals == {}
    assert candidate_ids(revision_store) == []
    assert batch_store.batches == {}

    # 助手也没有确认提议的工具：确认只能由 admin 在界面上作出。
    denied = assistant_proposals.call_tool(
        "confirm_proposal",
        {"proposal_id": "prp-1"},
        scope_id=SCOPE_ID,
        trace_id="trc-1",
        store=proposal_store,
    )
    assert denied.ok is False
    assert denied.payload["manual_entry"]["intent"] == "确认"
    assert proposal_store.proposals == {}


def test_call_tool_creates_only_a_proposal_card(
    proposal_store: Any, revision_store: Any, seeded: Any
) -> None:
    result = assistant_proposals.call_tool(
        "propose_regeneration",
        {"product_ids": THREE_PRODUCTS, "field": "title", "style": "neutral"},
        scope_id=SCOPE_ID,
        trace_id="trc-1",
        question="只重写这三款标题",
        store=proposal_store,
    )
    assert result.ok is True
    assert result.card["card_type"] == assistant_proposals.CARD_TASK_CONFIRMATION
    assert result.card["payload"]["product_count"] == 3
    assert result.card["payload"]["field"] == "title"
    assert result.card["payload"]["enqueued"] is False
    assert result.payload["tasks_created"] == 0
    assert candidate_ids(revision_store) == []


def test_call_tool_rejects_unknown_params(
    proposal_store: Any, seeded: Any
) -> None:
    result = assistant_proposals.call_tool(
        "propose_regeneration",
        {"product_ids": THREE_PRODUCTS, "field": "title", "style": "neutral", "price": "1"},
        scope_id=SCOPE_ID,
        trace_id="trc-1",
        store=proposal_store,
    )
    assert result.ok is False
    assert result.error_code == assistant_proposals.INVALID_TOOL_PARAMS_CODE
    assert proposal_store.proposals == {}


# --- HTTP ---------------------------------------------------------------


def test_http_preview_confirm_and_read(proposal_admin: Admin) -> None:
    created = proposal_admin.post(
        PROPOSALS_PATH,
        {
            "tool": "propose_regeneration",
            "params": {
                "product_ids": THREE_PRODUCTS,
                "field": "title",
                "style": "neutral",
            },
            "question": "只重写这三款标题",
        },
        "idem-proposal-1",
    )
    assert created.status_code == 201, created.text
    body = created.json()
    proposal = body["proposal"]
    assert body["card"]["card_type"] == assistant_proposals.CARD_TASK_CONFIRMATION
    assert body["tasks_created"] == 0
    assert proposal["enqueued"] is False

    # 同一 Idempotency-Key 重放：返回同一份预览，不产生第二个提议。
    replay = proposal_admin.post(
        PROPOSALS_PATH,
        {
            "tool": "propose_regeneration",
            "params": {
                "product_ids": THREE_PRODUCTS,
                "field": "title",
                "style": "neutral",
            },
            "question": "只重写这三款标题",
        },
        "idem-proposal-1",
    )
    assert replay.status_code == 201
    assert replay.json()["proposal"]["proposal_id"] == proposal["proposal_id"]

    pending = proposal_admin.get(f"{PROPOSALS_PATH}/{proposal['proposal_id']}")
    assert pending.status_code == 200
    assert pending.json()["progress"]["enqueued"] is False
    assert pending.json()["progress"]["items"] == []

    confirmed = proposal_admin.post(
        f"/api/v1/proposals/{proposal['proposal_id']}/confirm",
        {
            "scope_digest": proposal["scope_digest"],
            "target_digest": proposal["target_digest"],
            "product_ids": THREE_PRODUCTS,
        },
        "idem-confirm-1",
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["confirmed"] is True
    assert confirmed.json()["tasks_created"] == 3

    # 换键重复确认：只回放原结果。
    again = proposal_admin.post(
        f"/api/v1/proposals/{proposal['proposal_id']}/confirm",
        {
            "scope_digest": proposal["scope_digest"],
            "target_digest": proposal["target_digest"],
            "product_ids": THREE_PRODUCTS,
        },
        "idem-confirm-2",
    )
    assert again.status_code == 200
    assert again.json()["replayed"] is True
    assert again.json()["tasks_created"] == 0

    progress = proposal_admin.get(f"{PROPOSALS_PATH}/{proposal['proposal_id']}")
    assert progress.status_code == 200
    assert progress.json()["progress"]["item_count"] == 3

    missing = proposal_admin.get(f"{PROPOSALS_PATH}/prp-ghost")
    assert missing.status_code == 404
    assert missing.json()["code"] == assistant_proposals.PROPOSAL_NOT_FOUND_CODE


def test_http_price_and_export_only_point_to_the_manual_entry(
    proposal_admin: Admin,
) -> None:
    for tool_name in ("update_price", "export"):
        denied = proposal_admin.post(
            PROPOSALS_PATH,
            {"tool": tool_name, "params": {"product_ids": THREE_PRODUCTS}},
            f"idem-denied-{tool_name}",
        )
        assert denied.status_code == 403, denied.text
        body = denied.json()
        assert body["code"] == assistant_proposals.MANUAL_ENTRY_REQUIRED_CODE
        assert body["manual_entry"]["entry"]
        assert body["writes"] == 0
        assert body["tasks_created"] == 0


def test_http_confirm_rejects_a_tampered_scope(proposal_admin: Admin) -> None:
    created = proposal_admin.post(
        PROPOSALS_PATH,
        {
            "tool": "propose_regeneration",
            "params": {
                "product_ids": THREE_PRODUCTS,
                "field": "title",
                "style": "neutral",
            },
        },
        "idem-proposal-tamper",
    )
    assert created.status_code == 201
    proposal = created.json()["proposal"]

    tampered = proposal_admin.post(
        f"/api/v1/proposals/{proposal['proposal_id']}/confirm",
        {
            "scope_digest": proposal["scope_digest"],
            "target_digest": proposal["target_digest"],
            "product_ids": [PRODUCT_A, PRODUCT_B, PRODUCT_C, PRODUCT_D],
        },
        "idem-confirm-tamper",
    )
    assert tampered.status_code == 409
    assert tampered.json()["code"] == assistant_proposals.SCOPE_TAMPERED_CODE
    assert tampered.json()["tasks_created"] == 0

    pending = proposal_admin.get(f"{PROPOSALS_PATH}/{proposal['proposal_id']}")
    assert pending.json()["proposal"]["status"] == assistant_proposals.PROPOSAL_PREVIEWED


def test_http_auth_csrf_and_validation(proposal_admin: Admin) -> None:
    anonymous = TestClient(main.app)
    assert anonymous.get(PROPOSALS_PATH + "/prp-1").status_code == 401
    assert (
        anonymous.post(
            PROPOSALS_PATH,
            json={"tool": "propose_regeneration", "params": {}},
            headers={"Origin": ALLOWED_ORIGIN},
        ).status_code
        == 401
    )

    missing_csrf = proposal_admin.post(
        PROPOSALS_PATH,
        {"tool": "propose_regeneration", "params": {"product_ids": THREE_PRODUCTS}},
        None,
        headers={main.CSRF_HEADER_NAME: "nope"},
    )
    assert missing_csrf.status_code == 403

    bad_origin = proposal_admin.post(
        PROPOSALS_PATH,
        {"tool": "propose_regeneration", "params": {"product_ids": THREE_PRODUCTS}},
        None,
        headers={"Origin": "http://evil.example"},
    )
    assert bad_origin.status_code == 403

    no_key = proposal_admin.post(
        PROPOSALS_PATH,
        {"tool": "propose_regeneration", "params": {"product_ids": THREE_PRODUCTS}},
        None,
    )
    assert no_key.status_code == 400

    no_tool = proposal_admin.post(PROPOSALS_PATH, {"params": {}}, "idem-no-tool")
    assert no_tool.status_code == 422


def test_store_error_becomes_503(
    proposal_admin: Admin, monkeypatch: pytest.MonkeyPatch
) -> None:
    class BrokenStore(assistant_proposals.ProposalStore):
        def find_proposal(self, scope_id: str, proposal_id: str) -> Any:
            raise assistant_proposals.ProposalStoreError("unavailable")

        def list_proposals(self, scope_id: str, limit: int) -> Any:
            raise assistant_proposals.ProposalStoreError("unavailable")

        def commit(self, bundle: dict[str, Any]) -> Any:
            raise assistant_proposals.ProposalStoreError("unavailable")

        def delete_scope_data(self, scope_id: str) -> int:
            raise assistant_proposals.ProposalStoreError("unavailable")

    assistant_proposals.bind_store(BrokenStore())
    try:
        assert proposal_admin.get(PROPOSALS_PATH + "/prp-1").status_code == 503
        assert (
            proposal_admin.post(
                PROPOSALS_PATH,
                {
                    "tool": "propose_regeneration",
                    "params": {
                        "product_ids": THREE_PRODUCTS,
                        "field": "title",
                        "style": "neutral",
                    },
                },
                "idem-broken",
            ).status_code
            == 503
        )
    finally:
        assistant_proposals.bind_store(None)
