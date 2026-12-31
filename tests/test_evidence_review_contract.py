"""#22 在三栏工作区核实商品事实的接口契约测试（不需要 Docker）。

用内存替身替换会话、工作台、商品、SKU、图片与任务存储；核实存储与 #21 的检查点存储
都使用模块自带的内存替身（PostgreSQL 实现与之逐条对应，真实迁移未在本机执行）。
#21 的三个节点分别复用 #16 / #18 / #19 的真实实现，全部候选与语义判断只来自内置回放，
不联网、不调用付费模型。

本文件同时钉住三条边界：
- 只有人工「采纳」与「修正」会把 ``confirmed`` 置真；
- 机器、模型与工作流在任何路径上都不能自己置真；
- 决定、事实修订、问题状态与待恢复意图由同一次 ``commit`` 提交。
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
QUEUE_PATH = "/api/v1/evidence-review/queue"
SESSIONS_PATH = PRODUCTS_PATH + "/{product_id}/evidence-review/sessions"
WORKSPACE_PATH = PRODUCTS_PATH + "/{product_id}/evidence-review/threads/{thread_id}"
DECISIONS_PATH = PRODUCTS_PATH + "/{product_id}/evidence-review/decisions"
OBSERVATIONS_PATH = PRODUCTS_PATH + "/{product_id}/evidence-review/observations"

COMPLETE_SAMPLE_ID = conflict_analysis.COMPLETE_SAMPLE_ID
TEMPLATE_VERSION = conflict_analysis.FIXTURE_TEMPLATE_VERSION
OUTPUT_CONTRACT_VERSION = conflict_analysis.FIXTURE_OUTPUT_CONTRACT_VERSION

SCOPE_ID = "normal"
PRODUCT_ID = "prd-evidence-review"
TASK_ID = "tsk-0001"
IMAGE_ID = "img-size-chart"

# 完整样本里三条重量候选：520 g 小号、680 g 大号、650 g 范围未知。
CANDIDATE_520 = "nrm:weight:net:520:g:sku"
CANDIDATE_680 = "nrm:weight:net:680:g:sku"
CANDIDATE_650 = "nrm:weight:unknown:650:g:unknown"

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


# --- 替身 ---------------------------------------------------------------


@dataclass
class FakeSku:
    sku_id: str
    options: list[dict[str, str]] = field(default_factory=list)


DEFAULT_SKUS = [
    FakeSku("sku-small", [{"name": "Color", "value": "黑色"}, {"name": "Size", "value": "小号"}]),
    FakeSku("sku-large", [{"name": "Color", "value": "黑色"}, {"name": "Size", "value": "大号"}]),
]


class ListableProducts(FakeProducts):
    """补上只读商品列表：核实不得创建或修改任何正式商品。"""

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
    """内存任务存储：核实不得创建或修改任何任务。"""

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
def review_admin(
    admin: Admin,  # noqa: F811
    fake_products: FakeProducts,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    workflow_store: Any,  # noqa: F811
    review_store: Any,  # noqa: F811
) -> Admin:
    monkeypatch.setattr(main, "products", ListableProducts())
    monkeypatch.setattr(main, "tasks", FakeTasks())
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


def decide(
    review_store: Any,
    workflow_store: Any,
    *,
    issue_key: str,
    decision: str,
    decision_key: str,
    expected_revision: int,
    reason: str = "证据一致，按证据核实。",
    thread_id: str = "uwf-test",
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


# --- 路由、迁移与行映射 -------------------------------------------------


def test_routes_are_registered() -> None:
    paths = main.app.openapi()["paths"]
    assert QUEUE_PATH in paths
    assert SESSIONS_PATH.format(product_id="{product_id}") in paths
    assert WORKSPACE_PATH.format(product_id="{product_id}", thread_id="{thread_id}") in paths
    assert DECISIONS_PATH.format(product_id="{product_id}") in paths
    assert OBSERVATIONS_PATH.format(product_id="{product_id}") in paths


def test_migration_matches_module_schema() -> None:
    """迁移与模块按需补建语句必须覆盖同一组表，避免应用先建表后迁移漂移。"""
    path = (
        Path(__file__).resolve().parents[1]
        / "apps"
        / "api"
        / "migrations"
        / "versions"
        / "0022_evidence_review.py"
    )
    spec = importlib.util.spec_from_file_location("m0022", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    names = (
        "review_profiles",
        "review_decisions",
        "review_facts",
        "review_issue_states",
        "review_resume_intents",
        "review_observations",
    )

    def tables(statements: tuple[str, ...]) -> set[str]:
        return {
            name
            for statement in statements
            for name in names
            if f"CREATE TABLE IF NOT EXISTS {name}" in statement
        }

    assert tables(module.UPGRADE_STATEMENTS) == set(names)
    assert tables(evidence_review.SCHEMA_STATEMENTS) == set(names)
    assert module.down_revision == "0021_understanding_workflow"


def test_module_has_no_duplicate_top_level_names() -> None:
    """#21 踩过的坑：同名函数互相覆盖，PostgreSQL 路径 TypeError 而测试全绿。"""
    source = Path(evidence_review.__file__).read_text(encoding="utf-8")
    names = re.findall(r"^(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)", source, re.MULTILINE)
    duplicates = sorted({name for name in names if names.count(name) > 1})
    assert duplicates == []


def test_postgres_row_mappers_match_the_select_columns() -> None:
    """PostgreSQL 路径本机跑不了：至少钉住行映射与 SELECT 列顺序一致。"""
    now = datetime.now(timezone.utc)
    columns = {
        "profile": evidence_review._PROFILE_COLUMNS,
        "decision": evidence_review._DECISION_COLUMNS,
        "fact": evidence_review._FACT_COLUMNS,
        "issue_state": evidence_review._ISSUE_STATE_COLUMNS,
        "intent": evidence_review._INTENT_COLUMNS,
        "observation": evidence_review._OBSERVATION_COLUMNS,
    }
    assert len(columns["profile"].split(", ")) == 5
    assert len(columns["decision"].split(", ")) == 23
    assert len(columns["fact"].split(", ")) == 18
    assert len(columns["issue_state"].split(", ")) == 17
    assert len(columns["intent"].split(", ")) == 9
    assert len(columns["observation"].split(", ")) == 18

    profile = evidence_review._profile_row(("normal", "prd", 3, "NEEDS_REVIEW", now))
    assert profile["revision"] == 3
    assert profile["profile_status"] == "NEEDS_REVIEW"

    decision = evidence_review._decision_row(
        (
            "dcn-1", "normal", "prd", "uwf-1", "key", "dkey", "fp", "accept",
            "cand-1", None, None, None, None, '["sku-small"]', "理由",
            '[{"source_kind": "spec_table"}]', 1, 2, "RESOLVED", 1, "fct-1",
            "admin", now,
        )
    )
    assert decision["applicable_sku_ids"] == ["sku-small"]
    assert decision["evidence"] == [{"source_kind": "spec_table"}]
    assert decision["expected_revision"] == 1
    assert decision["result_revision"] == 2
    assert decision["occurrence"] == 1

    fact = evidence_review._fact_row(
        (
            "fct-1", "normal", "prd", 2, "net_weight", "weight", "net", "sku",
            "sku:sku-small", '["sku-small"]', "520", "g", "CONFIRMED", True,
            False, "dcn-1", "[]", now,
        )
    )
    assert fact["confirmed"] is True
    assert fact["needs_recheck"] is False
    assert fact["applicable_sku_ids"] == ["sku-small"]
    assert fact["revision"] == 2

    state = evidence_review._issue_state_row(
        (
            "rst-1", "normal", "prd", "key", 2, "uwf-1", "FACT_SCOPE",
            "scope_difference", "blocking", True, "NEW_EVIDENCE", "OPEN", None,
            None, '{"code": "X"}', now, now,
        )
    )
    assert state["occurrence"] == 2
    assert state["blocking"] is True
    assert state["payload"] == {"code": "X"}

    intent = evidence_review._intent_row(
        ("rsi-1", "normal", "prd", "tsk-1", "uwf-1", "dcn-1", "PENDING", "可恢复", now)
    )
    assert intent["status"] == "PENDING"

    observation = evidence_review._observation_row(
        (
            "aob-1", "normal", "prd", "uwf-1", "weight", "net_weight", "net",
            "sku", "sku:sku-small", '["sku-small"]', "580", "g", "pending_review",
            "fct-1", "asset-1", "D2", "reimport", now,
        )
    )
    assert observation["status"] == "pending_review"
    assert observation["conflicts_with"] == "fct-1"
    assert observation["applicable_sku_ids"] == ["sku-small"]


# --- AC1：三栏、筛选、定位与联动 ---------------------------------------


def test_workspace_locates_650_520_and_680(
    review_store: Any, workflow_store: Any
) -> None:
    """AC03 / AC5：核对 650 g 不明范围、520 g 小号、680 g 大号，三条证据可见。"""
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    outcome = evidence_review.build_workspace(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        thread_id=snapshot["thread_id"],
        candidate_id=CANDIDATE_520,
        store=review_store,
        workflow_store=workflow_store,
    )
    assert outcome.status_code == 200, outcome.body
    body = outcome.body
    assert body["columns"]["candidates"]
    assert body["focus"]["candidate_id"] == CANDIDATE_520

    # 520 g：文字偏移 + 单元格 D2 + 图片区域，三条证据都可定位。
    focus_locate = body["focus"]["locate"]
    assert {item["cell"] for item in focus_locate["cells"]} == {"D2"}
    assert focus_locate["regions"], "520 g 应带图片区域坐标"
    assert focus_locate["text_offsets"], "520 g 应带文字偏移"
    assert focus_locate["sku_ids"] == ["sku-small"]

    # 680 g 与 650 g 只作对照，不进入焦点定位。
    contrast_ids = set(body["focus"]["contrast_candidate_ids"])
    assert CANDIDATE_680 in contrast_ids
    assert CANDIDATE_650 in contrast_ids

    # 680 g 的单元格 D3 与 650 g 的文字偏移在对照候选里仍然可见。
    by_id = {item["candidate_id"]: item for item in body["columns"]["candidates"]}
    assert by_id[CANDIDATE_680]["role"] == "contrast"
    assert by_id[CANDIDATE_650]["role"] == "contrast"
    assert by_id[CANDIDATE_520]["role"] == "focus"

    evidence = body["columns"]["evidence"]
    assert any(item["role"] == "focus" for item in evidence)
    assert any(item["role"] == "contrast" for item in evidence)
    assert body["narrow_screen_collapsible"] is True
    assert not (keys_of(body) & set(FORBIDDEN_KEYS))


def test_selected_spec_links_cells_and_image_others_contrast(
    review_store: Any, workflow_store: Any
) -> None:
    """选定 680 g 时联动单元格 D3；520 g 的图片区域退为对照。"""
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    outcome = evidence_review.build_workspace(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        thread_id=snapshot["thread_id"],
        candidate_id=CANDIDATE_680,
        store=review_store,
        workflow_store=workflow_store,
    )
    assert outcome.status_code == 200, outcome.body
    focus = outcome.body["focus"]
    assert [item["cell"] for item in focus["locate"]["cells"]] == ["D3"]
    assert focus["locate"]["regions"] == []
    assert focus["applicable_sku_ids"] == ["sku-large"]
    assert CANDIDATE_520 in focus["contrast_candidate_ids"]


def test_evidence_without_region_keeps_quote_and_no_fake_box(
    review_store: Any, workflow_store: Any
) -> None:
    """缺少图片坐标时只给原图与证据文字，不伪造框选位置。"""
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    outcome = evidence_review.build_workspace(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        thread_id=snapshot["thread_id"],
        candidate_id=CANDIDATE_650,
        store=review_store,
        workflow_store=workflow_store,
    )
    assert outcome.status_code == 200, outcome.body
    focus_evidence = [
        item for item in outcome.body["columns"]["evidence"] if item["role"] == "focus"
    ]
    assert focus_evidence
    for item in focus_evidence:
        assert item["region"] is None
        assert item["region_available"] is False
        assert item["quote"]


def test_queue_filters_by_level_type_and_product(
    review_store: Any, workflow_store: Any
) -> None:
    """按级别、类型、商品筛选；筛选条件原样回显。"""
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])

    everything = evidence_review.build_queue(scope_id=SCOPE_ID, store=review_store)
    assert everything.status_code == 200
    assert everything.body["total"] == len(snapshot["issues"])
    assert everything.body["filters"] == {
        "level": None,
        "category": None,
        "product_id": None,
        "status": None,
    }

    blocking = evidence_review.build_queue(
        scope_id=SCOPE_ID, level="blocking", store=review_store
    )
    assert blocking.body["total"] == 1
    assert blocking.body["filters"]["level"] == "blocking"
    assert all(item["level"] == "blocking" for item in blocking.body["items"])

    by_category = evidence_review.build_queue(
        scope_id=SCOPE_ID, category="scope_difference", store=review_store
    )
    assert by_category.body["total"] == 1
    assert by_category.body["items"][0]["code"] == "SCOPE_DIFFERS"

    other_product = evidence_review.build_queue(
        scope_id=SCOPE_ID, product_id="prd-other", store=review_store
    )
    assert other_product.body["total"] == 0

    same_product = evidence_review.build_queue(
        scope_id=SCOPE_ID, product_id=PRODUCT_ID, store=review_store
    )
    assert same_product.body["total"] == len(snapshot["issues"])


def test_queue_keeps_filters_and_locates_next_item(
    review_store: Any, workflow_store: Any
) -> None:
    """处理后保持筛选并定位下一项。"""
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    issue = issue_by_code(snapshot, "SCOPE_UNKNOWN")
    outcome = decide(
        review_store,
        workflow_store,
        issue_key=issue["issue_key"],
        decision="dismiss",
        decision_key="dk-next",
        expected_revision=0,
        thread_id=snapshot["thread_id"],
        reason="本次不采用该未知范围取值，记录理由后继续。",
        filters={"level": "warning", "category": None, "product_id": PRODUCT_ID},
    )
    assert outcome.status_code == 200, outcome.body
    assert outcome.body["filters"]["level"] == "warning"
    assert outcome.body["filters"]["product_id"] == PRODUCT_ID
    # 同一组筛选下已无剩余待审项。
    assert outcome.body["next"] is None
    assert outcome.body["remaining"] == 0

    other = decide(
        review_store,
        workflow_store,
        issue_key=issue_by_code(snapshot, "SCOPE_DIFFERS")["issue_key"],
        decision="dismiss",
        decision_key="dk-next-2",
        expected_revision=1,
        thread_id=snapshot["thread_id"],
        reason="两个规格适用范围不同，不构成冲突，记录理由后继续。",
        filters={"level": "advisory"},
    )
    assert other.status_code == 200, other.body
    assert other.body["filters"]["level"] == "advisory"
    assert other.body["next"] is None


# --- AC2：采纳、修正、等待补充、驳回与复查 -----------------------------


def test_accept_confirms_fact_with_reason_and_evidence(
    review_store: Any, workflow_store: Any
) -> None:
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    issue = issue_by_code(snapshot, "SCOPE_UNKNOWN")
    outcome = decide(
        review_store,
        workflow_store,
        issue_key=issue["issue_key"],
        decision="accept",
        decision_key="dk-accept",
        expected_revision=0,
        thread_id=snapshot["thread_id"],
        candidate_id=CANDIDATE_650,
        reason="供应商确认 650 g 为整款参考值，按证据采纳。",
    )
    assert outcome.status_code == 200, outcome.body
    body = outcome.body
    assert body["applied"] is True
    assert body["replayed"] is False
    assert body["fact"]["confirmed"] is True
    assert body["fact"]["value"] == "650"
    assert body["fact"]["caliber"] == "unknown"
    assert body["fact"]["evidence"], "已确认事实必须带证据"
    assert body["issue"]["status"] == evidence_review.ISSUE_RESOLVED
    assert body["issue"]["resolved"] is True
    assert body["guarantees"]["facts_confirmed"] is True
    assert body["guarantees"]["auto_confirm"] is False
    assert body["guarantees"]["machine_may_confirm"] is False
    assert body["guarantees"]["listing_approved"] is False
    assert body["guarantees"]["approved_for_export"] is False


def test_correct_writes_the_corrected_value(
    review_store: Any, workflow_store: Any
) -> None:
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    issue = issue_by_code(snapshot, "SCOPE_UNKNOWN")
    outcome = decide(
        review_store,
        workflow_store,
        issue_key=issue["issue_key"],
        decision="correct",
        decision_key="dk-correct",
        expected_revision=0,
        thread_id=snapshot["thread_id"],
        candidate_id=CANDIDATE_650,
        corrected_value="650",
        corrected_unit="g",
        corrected_caliber="net",
        corrected_scope="sku",
        applicable_sku_ids=["sku-small"],
        reason="补充说明确认 650 g 是小号净重，修正口径与适用范围。",
    )
    assert outcome.status_code == 200, outcome.body
    fact = outcome.body["fact"]
    assert fact["confirmed"] is True
    assert fact["caliber"] == "net"
    assert fact["scope"] == "sku"
    assert fact["scope_key"] == "sku:sku-small"
    assert fact["applicable_sku_ids"] == ["sku-small"]
    assert fact["field_code"] == "net_weight"


def test_correct_requires_a_corrected_value(
    review_store: Any, workflow_store: Any
) -> None:
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    issue = issue_by_code(snapshot, "SCOPE_UNKNOWN")
    outcome = decide(
        review_store,
        workflow_store,
        issue_key=issue["issue_key"],
        decision="correct",
        decision_key="dk-correct-empty",
        expected_revision=0,
        thread_id=snapshot["thread_id"],
        candidate_id=CANDIDATE_650,
        reason="想修正但没给值。",
    )
    assert outcome.status_code == 422
    assert outcome.body["code"] == evidence_review.CORRECTION_REQUIRED_CODE


def test_every_decision_requires_a_reason(
    review_store: Any, workflow_store: Any
) -> None:
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    issue = issue_by_code(snapshot, "SCOPE_UNKNOWN")
    outcome = decide(
        review_store,
        workflow_store,
        issue_key=issue["issue_key"],
        decision="wait",
        decision_key="dk-no-reason",
        expected_revision=0,
        thread_id=snapshot["thread_id"],
        reason="   ",
    )
    assert outcome.status_code == 422
    assert outcome.body["code"] == evidence_review.REASON_REQUIRED_CODE


def test_wait_is_not_resolved_and_keeps_blocking(
    review_store: Any, workflow_store: Any
) -> None:
    """等待补充不等于解决：状态不是已解决，阻断计数不变。"""
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    issue = issue_by_code(snapshot, "CLAIM_SEMANTIC_DIFFERENCE")
    assert issue["blocking"] is True

    before = evidence_review.build_queue(scope_id=SCOPE_ID, store=review_store).body["counts"]
    outcome = decide(
        review_store,
        workflow_store,
        issue_key=issue["issue_key"],
        decision="wait",
        decision_key="dk-wait",
        expected_revision=0,
        thread_id=snapshot["thread_id"],
        reason="等供应商补充防水等级依据后再处理。",
    )
    assert outcome.status_code == 200, outcome.body
    assert outcome.body["issue"]["status"] == evidence_review.ISSUE_WAITING
    assert outcome.body["issue"]["resolved"] is False
    assert outcome.body["fact"] is None
    assert outcome.body["guarantees"]["facts_confirmed"] is False
    after = outcome.body["counts"]
    assert after["blocking_open"] == before["blocking_open"]
    assert after["waiting"] == 1
    assert outcome.body["resume_intent"]["status"] == evidence_review.INTENT_BLOCKED


def test_blocking_issue_cannot_be_dismissed(
    review_store: Any, workflow_store: Any
) -> None:
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    issue = issue_by_code(snapshot, "CLAIM_SEMANTIC_DIFFERENCE")
    outcome = decide(
        review_store,
        workflow_store,
        issue_key=issue["issue_key"],
        decision="dismiss",
        decision_key="dk-dismiss-blocking",
        expected_revision=0,
        thread_id=snapshot["thread_id"],
        reason="想直接忽略阻断项。",
    )
    assert outcome.status_code == 422
    assert outcome.body["code"] == evidence_review.BLOCKING_CANNOT_BE_DISMISSED_CODE


def test_warning_can_be_dismissed_with_a_reason(
    review_store: Any, workflow_store: Any
) -> None:
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    issue = issue_by_code(snapshot, "SCOPE_UNKNOWN")
    assert issue["blocking"] is False
    outcome = decide(
        review_store,
        workflow_store,
        issue_key=issue["issue_key"],
        decision="dismiss",
        decision_key="dk-dismiss-warning",
        expected_revision=0,
        thread_id=snapshot["thread_id"],
        reason="非必填且本次不采用，记录理由后继续。",
    )
    assert outcome.status_code == 200, outcome.body
    assert outcome.body["issue"]["status"] == evidence_review.ISSUE_DISMISSED
    assert outcome.body["issue"]["reason"]


def test_blocking_issue_is_only_cleared_by_recheck(
    review_store: Any, workflow_store: Any
) -> None:
    """阻断项：驳回只能进入待复查，复查通过才消除。"""
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    issue = issue_by_code(snapshot, "CLAIM_SEMANTIC_DIFFERENCE")
    rejected = decide(
        review_store,
        workflow_store,
        issue_key=issue["issue_key"],
        decision="reject",
        decision_key="dk-reject",
        expected_revision=0,
        thread_id=snapshot["thread_id"],
        candidate_id="clm:water_resistance:防水:product",
        reason="本次资料不足以支持防水，驳回该候选。",
    )
    assert rejected.status_code == 200, rejected.body
    assert rejected.body["issue"]["status"] == evidence_review.ISSUE_RECHECK_REQUIRED
    assert rejected.body["issue"]["resolved"] is False
    assert rejected.body["counts"]["blocking_open"] == 1
    assert rejected.body["fact"] is None

    missing_result = decide(
        review_store,
        workflow_store,
        issue_key=issue["issue_key"],
        decision="recheck",
        decision_key="dk-recheck-missing",
        expected_revision=1,
        thread_id=snapshot["thread_id"],
        reason="复查但没给结论。",
    )
    assert missing_result.status_code == 422
    assert missing_result.body["code"] == evidence_review.RECHECK_RESULT_REQUIRED_CODE

    failed = decide(
        review_store,
        workflow_store,
        issue_key=issue["issue_key"],
        decision="recheck",
        decision_key="dk-recheck-fail",
        expected_revision=1,
        thread_id=snapshot["thread_id"],
        recheck_passed=False,
        reason="复查未通过：防水声明仍无依据。",
    )
    assert failed.status_code == 200, failed.body
    assert failed.body["issue"]["status"] == evidence_review.ISSUE_OPEN
    assert failed.body["counts"]["blocking_open"] == 1

    passed = decide(
        review_store,
        workflow_store,
        issue_key=issue["issue_key"],
        decision="recheck",
        decision_key="dk-recheck-pass",
        expected_revision=2,
        thread_id=snapshot["thread_id"],
        recheck_passed=True,
        reason="复查通过：防水声明已从正文移除。",
    )
    assert passed.status_code == 200, passed.body
    assert passed.body["issue"]["status"] == evidence_review.ISSUE_RESOLVED
    assert passed.body["counts"]["blocking_open"] == 0
    assert passed.body["resume_intent"]["status"] == evidence_review.INTENT_PENDING


# --- AC3：原子保存、幂等与旧页冲突 -------------------------------------


def test_decision_saves_all_four_parts_in_one_commit(
    review_store: Any, workflow_store: Any
) -> None:
    """决定、事实修订、问题状态与待恢复意图由同一次 commit 提交。"""
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    issue = issue_by_code(snapshot, "SCOPE_UNKNOWN")
    commits: list[dict[str, Any]] = []
    original = review_store.commit

    def spy(bundle: dict[str, Any]) -> dict[str, Any]:
        commits.append(bundle)
        return original(bundle)

    review_store.commit = spy  # type: ignore[method-assign]
    try:
        outcome = decide(
            review_store,
            workflow_store,
            issue_key=issue["issue_key"],
            decision="accept",
            decision_key="dk-atomic",
            expected_revision=0,
            thread_id=snapshot["thread_id"],
            candidate_id=CANDIDATE_650,
            reason="按证据采纳。",
        )
    finally:
        review_store.commit = original  # type: ignore[method-assign]

    assert outcome.status_code == 200, outcome.body
    assert len(commits) == 1, "四件事必须在同一次提交里"
    bundle = commits[0]
    assert len(bundle["decisions"]) == 1
    assert len(bundle["facts"]) == 1
    assert len(bundle["issue_states"]) == 1
    assert len(bundle["intents"]) == 1
    assert bundle["profile"]["expected_revision"] == 0

    assert len(review_store.list_decisions(SCOPE_ID, PRODUCT_ID)) == 1
    assert len(review_store.list_facts(SCOPE_ID, PRODUCT_ID)) == 1
    assert len(review_store.list_intents(SCOPE_ID, PRODUCT_ID)) == 1
    assert outcome.body["revision"] == 1
    assert outcome.body["profile"]["revision"] == 1


def test_same_decision_applies_only_once(
    review_store: Any, workflow_store: Any
) -> None:
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    issue = issue_by_code(snapshot, "SCOPE_UNKNOWN")
    first = decide(
        review_store,
        workflow_store,
        issue_key=issue["issue_key"],
        decision="accept",
        decision_key="dk-once",
        expected_revision=0,
        thread_id=snapshot["thread_id"],
        candidate_id=CANDIDATE_650,
        reason="按证据采纳。",
    )
    assert first.status_code == 200, first.body
    second = decide(
        review_store,
        workflow_store,
        issue_key=issue["issue_key"],
        decision="accept",
        decision_key="dk-once",
        expected_revision=0,
        thread_id=snapshot["thread_id"],
        candidate_id=CANDIDATE_650,
        reason="按证据采纳。",
    )
    assert second.status_code == 200, second.body
    assert second.body["replayed"] is True
    assert second.body["applied"] is False
    assert second.body["revision"] == first.body["revision"]
    assert len(review_store.list_facts(SCOPE_ID, PRODUCT_ID)) == 1
    assert len(review_store.list_decisions(SCOPE_ID, PRODUCT_ID)) == 1


def test_same_decision_key_with_a_different_body_conflicts(
    review_store: Any, workflow_store: Any
) -> None:
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    issue = issue_by_code(snapshot, "SCOPE_UNKNOWN")
    decide(
        review_store,
        workflow_store,
        issue_key=issue["issue_key"],
        decision="accept",
        decision_key="dk-conflict",
        expected_revision=0,
        thread_id=snapshot["thread_id"],
        candidate_id=CANDIDATE_650,
        reason="按证据采纳。",
    )
    conflict = decide(
        review_store,
        workflow_store,
        issue_key=issue["issue_key"],
        decision="accept",
        decision_key="dk-conflict",
        expected_revision=0,
        thread_id=snapshot["thread_id"],
        candidate_id=CANDIDATE_650,
        reason="换了理由，载荷不同。",
    )
    assert conflict.status_code == 409
    assert conflict.body["code"] == evidence_review.DECISION_CONFLICT_CODE


def test_stale_page_conflict_keeps_unsubmitted_content(
    review_store: Any, workflow_store: Any
) -> None:
    """旧页写入冲突：拒绝写入并原样回显未提交内容。"""
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    issue = issue_by_code(snapshot, "SCOPE_UNKNOWN")
    other = issue_by_code(snapshot, "SCOPE_DIFFERS")

    # 另一个窗口先保存了一次，档案修订推进到 1。
    first = decide(
        review_store,
        workflow_store,
        issue_key=other["issue_key"],
        decision="dismiss",
        decision_key="dk-window-a",
        expected_revision=0,
        thread_id=snapshot["thread_id"],
        reason="窗口 A 先保存。",
    )
    assert first.status_code == 200, first.body

    # 本页仍拿旧修订号提交：必须 409，并保留草稿。
    stale = decide(
        review_store,
        workflow_store,
        issue_key=issue["issue_key"],
        decision="correct",
        decision_key="dk-window-b",
        expected_revision=0,
        thread_id=snapshot["thread_id"],
        candidate_id=CANDIDATE_650,
        corrected_value="650",
        corrected_unit="g",
        corrected_caliber="net",
        corrected_scope="sku",
        applicable_sku_ids=["sku-small"],
        reason="窗口 B 的草稿理由，不能丢。",
    )
    assert stale.status_code == 409
    assert stale.body["code"] == evidence_review.STALE_REVISION_CODE
    assert stale.body["current_revision"] == 1
    assert stale.body["expected_revision"] == 0
    assert stale.body["retryable"] is False
    unsubmitted = stale.body["unsubmitted"]
    assert unsubmitted["decision"] == "correct"
    assert unsubmitted["corrected_value"] == "650"
    assert unsubmitted["corrected_caliber"] == "net"
    assert unsubmitted["applicable_sku_ids"] == ["sku-small"]
    assert unsubmitted["reason"] == "窗口 B 的草稿理由，不能丢。"

    # 冲突不得留下半套写入。
    assert len(review_store.list_facts(SCOPE_ID, PRODUCT_ID)) == 0
    assert len(review_store.list_decisions(SCOPE_ID, PRODUCT_ID)) == 1
    assert review_store.get_profile(SCOPE_ID, PRODUCT_ID)["revision"] == 1


def test_two_windows_then_replay_yields_one_revision(
    review_store: Any, workflow_store: Any
) -> None:
    """AC5：双窗口并发确认后重放同一请求，只产生一次修订。"""
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    issue = issue_by_code(snapshot, "SCOPE_UNKNOWN")

    window_a = decide(
        review_store,
        workflow_store,
        issue_key=issue["issue_key"],
        decision="accept",
        decision_key="dk-two-a",
        expected_revision=0,
        thread_id=snapshot["thread_id"],
        candidate_id=CANDIDATE_650,
        reason="窗口 A 确认。",
    )
    assert window_a.status_code == 200, window_a.body

    window_b = decide(
        review_store,
        workflow_store,
        issue_key=issue["issue_key"],
        decision="accept",
        decision_key="dk-two-b",
        expected_revision=0,
        thread_id=snapshot["thread_id"],
        candidate_id=CANDIDATE_650,
        reason="窗口 B 用同一页确认。",
    )
    assert window_b.status_code == 409
    assert window_b.body["code"] == evidence_review.STALE_REVISION_CODE
    assert window_b.body["unsubmitted"]["reason"] == "窗口 B 用同一页确认。"

    replay = decide(
        review_store,
        workflow_store,
        issue_key=issue["issue_key"],
        decision="accept",
        decision_key="dk-two-a",
        expected_revision=0,
        thread_id=snapshot["thread_id"],
        candidate_id=CANDIDATE_650,
        reason="窗口 A 确认。",
    )
    assert replay.status_code == 200, replay.body
    assert replay.body["replayed"] is True
    assert replay.body["revision"] == 1

    assert len(review_store.list_facts(SCOPE_ID, PRODUCT_ID)) == 1
    assert len(review_store.list_decisions(SCOPE_ID, PRODUCT_ID)) == 1
    assert review_store.get_profile(SCOPE_ID, PRODUCT_ID)["revision"] == 1


def test_workbench_counts_follow_decisions(
    review_store: Any, workflow_store: Any
) -> None:
    """重算工作台数量：待审、阻断与已确认事实。"""
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    before = evidence_review.workbench_summary(SCOPE_ID, store=review_store)
    assert before["available"] is True
    assert before["counts"]["open"] == len(snapshot["issues"])
    assert before["counts"]["blocking_open"] == 1
    assert len(before["items"]) == len(snapshot["issues"])

    issue = issue_by_code(snapshot, "SCOPE_UNKNOWN")
    decide(
        review_store,
        workflow_store,
        issue_key=issue["issue_key"],
        decision="accept",
        decision_key="dk-workbench",
        expected_revision=0,
        thread_id=snapshot["thread_id"],
        candidate_id=CANDIDATE_650,
        reason="按证据采纳。",
    )
    after = evidence_review.workbench_summary(SCOPE_ID, store=review_store)
    assert after["counts"]["open"] == before["counts"]["open"] - 1
    assert after["counts"]["confirmed_facts"] == 1
    assert len(after["items"]) == before["counts"]["open"] - 1


# --- AC4：再次导入 580 g、两种口径与问题复发 ---------------------------


def test_reimport_580_keeps_confirmed_520_and_marks_pending(
    review_store: Any, workflow_store: Any
) -> None:
    """重导入 580 g：保留已确认 520 g，新证据待复核。"""
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    issue = issue_by_code(snapshot, "SCOPE_DIFFERS")

    confirmed = decide(
        review_store,
        workflow_store,
        issue_key=issue["issue_key"],
        decision="accept",
        decision_key="dk-confirm-520",
        expected_revision=0,
        thread_id=snapshot["thread_id"],
        candidate_id=CANDIDATE_520,
        reason="小号净重 520 g 三条证据一致，确认。",
    )
    assert confirmed.status_code == 200, confirmed.body
    fact_id = confirmed.body["fact"]["fact_id"]
    assert confirmed.body["fact"]["value"] == "520"

    outcome = evidence_review.ingest_observation(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        attribute_code="weight",
        caliber="net",
        scope="sku",
        value="580",
        unit="g",
        expected_revision=1,
        thread_id=snapshot["thread_id"],
        applicable_sku_ids=["sku-small"],
        asset_id="asset-reimport",
        locator="报价表!D2",
        store=review_store,
    )
    assert outcome.status_code == 200, outcome.body
    body = outcome.body
    assert body["observation"]["status"] == evidence_review.OBS_STATUS_PENDING_REVIEW
    assert body["observation"]["conflicts_with"] == fact_id

    preserved = {item["fact_id"]: item for item in body["preserved_facts"]}
    assert fact_id in preserved, "已确认的 520 g 必须保留"
    assert preserved[fact_id]["value"] == "520"
    assert preserved[fact_id]["confirmed"] is True
    assert preserved[fact_id]["needs_recheck"] is True
    assert [item["fact_id"] for item in body["facts_needing_recheck"]] == [fact_id]
    assert body["counts"]["pending_observations"] == 1
    assert body["profile"]["profile_status"] == evidence_review.PROFILE_NEEDS_REVIEW


def test_packaging_caliber_keeps_both_calibers(
    review_store: Any, workflow_store: Any
) -> None:
    """确认为包装重量时保留两种口径：净重 520 g 与包装重量 580 g 同时在册。"""
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    issue = issue_by_code(snapshot, "SCOPE_DIFFERS")

    confirmed = decide(
        review_store,
        workflow_store,
        issue_key=issue["issue_key"],
        decision="accept",
        decision_key="dk-net-520",
        expected_revision=0,
        thread_id=snapshot["thread_id"],
        candidate_id=CANDIDATE_520,
        reason="小号净重 520 g 确认。",
    )
    assert confirmed.status_code == 200, confirmed.body

    observed = evidence_review.ingest_observation(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        attribute_code="weight",
        caliber="net",
        scope="sku",
        value="580",
        unit="g",
        expected_revision=1,
        thread_id=snapshot["thread_id"],
        applicable_sku_ids=["sku-small"],
        asset_id="asset-reimport",
        store=review_store,
    )
    assert observed.status_code == 200, observed.body
    new_issue = observed.body["issue"]
    assert new_issue is not None
    assert new_issue["blocking"] is True
    observation_id = observed.body["observation"]["observation_id"]

    packaging = decide(
        review_store,
        workflow_store,
        issue_key=new_issue["issue_key"],
        decision="correct",
        decision_key="dk-packaging-580",
        expected_revision=2,
        thread_id=snapshot["thread_id"],
        observation_id=observation_id,
        corrected_value="580",
        corrected_unit="g",
        corrected_caliber="packaging",
        corrected_scope="sku",
        applicable_sku_ids=["sku-small"],
        reason="580 g 实为含包装重量，按包装口径记录，净重保持不变。",
    )
    assert packaging.status_code == 200, packaging.body
    assert packaging.body["fact"]["caliber"] == "packaging"
    assert packaging.body["fact"]["field_code"] == "package_weight"
    assert packaging.body["fact"]["value"] == "580"

    facts = {(item["caliber"], item["value"]): item for item in packaging.body["facts"]}
    assert ("net", "520") in facts, "净重口径必须保留"
    assert ("packaging", "580") in facts, "包装重量口径必须同时保留"
    assert facts[("net", "520")]["confirmed"] is True
    assert facts[("packaging", "580")]["confirmed"] is True
    assert facts[("net", "520")]["field_code"] == "net_weight"
    assert facts[("packaging", "580")]["field_code"] == "package_weight"


def test_recurring_issue_opens_a_new_occurrence_and_keeps_history(
    review_store: Any, workflow_store: Any
) -> None:
    """相同问题复发：新开一次出现并保留历史。"""
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    issue = issue_by_code(snapshot, "SCOPE_UNKNOWN")
    key = issue["issue_key"]

    resolved = decide(
        review_store,
        workflow_store,
        issue_key=key,
        decision="dismiss",
        decision_key="dk-first",
        expected_revision=0,
        thread_id=snapshot["thread_id"],
        reason="首次出现：本次不采用，记录理由。",
    )
    assert resolved.status_code == 200, resolved.body
    assert resolved.body["issue"]["occurrence"] == 1
    assert resolved.body["issue"]["status"] == evidence_review.ISSUE_DISMISSED

    # 同一问题再次被登记：必须新开一次出现，历史保留。
    reopened = register(review_store, workflow_store, snapshot["thread_id"])
    assert key in reopened["opened"]

    states = review_store.list_issue_states(SCOPE_ID, PRODUCT_ID)
    occurrences = sorted(
        int(row["occurrence"]) for row in states if row["issue_key"] == key
    )
    assert occurrences == [1, 2]

    workspace = evidence_review.build_workspace(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        thread_id=snapshot["thread_id"],
        issue_key=key,
        store=review_store,
        workflow_store=workflow_store,
    )
    assert workspace.status_code == 200, workspace.body
    state = next(
        item for item in workspace.body["issue_states"] if item["issue_key"] == key
    )
    assert state["occurrence"] == 2
    assert state["status"] == evidence_review.ISSUE_OPEN
    history = state["history"]
    assert [item["occurrence"] for item in history] == [1, 2]
    assert history[0]["status"] == evidence_review.ISSUE_DISMISSED
    assert history[1]["status"] == evidence_review.ISSUE_OPEN


def test_recurring_observation_issue_reopens_with_history(
    review_store: Any, workflow_store: Any
) -> None:
    """新证据问题解决后再次出现：同样新开并保留历史。"""
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    issue = issue_by_code(snapshot, "SCOPE_DIFFERS")
    decide(
        review_store,
        workflow_store,
        issue_key=issue["issue_key"],
        decision="accept",
        decision_key="dk-obs-base",
        expected_revision=0,
        thread_id=snapshot["thread_id"],
        candidate_id=CANDIDATE_520,
        reason="小号净重确认。",
    )
    first = evidence_review.ingest_observation(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        attribute_code="weight",
        caliber="net",
        scope="sku",
        value="580",
        unit="g",
        expected_revision=1,
        thread_id=snapshot["thread_id"],
        applicable_sku_ids=["sku-small"],
        store=review_store,
    )
    assert first.status_code == 200, first.body
    key = first.body["issue"]["issue_key"]
    assert first.body["reopened"] is False

    cleared = decide(
        review_store,
        workflow_store,
        issue_key=key,
        decision="recheck",
        decision_key="dk-obs-recheck",
        expected_revision=2,
        thread_id=snapshot["thread_id"],
        recheck_passed=True,
        reason="复查通过：580 g 已按包装口径单独记录。",
    )
    assert cleared.status_code == 200, cleared.body
    assert cleared.body["issue"]["status"] == evidence_review.ISSUE_RESOLVED

    second = evidence_review.ingest_observation(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        attribute_code="weight",
        caliber="net",
        scope="sku",
        value="600",
        unit="g",
        expected_revision=3,
        thread_id=snapshot["thread_id"],
        applicable_sku_ids=["sku-small"],
        store=review_store,
    )
    assert second.status_code == 200, second.body
    assert second.body["reopened"] is True
    assert second.body["issue"]["occurrence"] == 2
    assert [item["occurrence"] for item in second.body["issue"]["history"]] == [1, 2]


# --- 边界：confirmed 只能由人置真 --------------------------------------


def test_machine_paths_never_confirm(review_store: Any, workflow_store: Any) -> None:
    """#16 / #18 / #19 / #21 的产物与本模块的读接口都不确认任何事实。"""
    snapshot = seed_workflow(workflow_store)
    assert snapshot["confirmed"] is False
    assert snapshot["guarantees"]["facts_confirmed"] is False
    assert snapshot["guarantees"]["listing_approved"] is False
    assert snapshot["guarantees"]["approved_for_export"] is False
    assert snapshot["guarantees"]["auto_confirm"] is False
    for candidate in snapshot["candidates"]:
        assert candidate["confirmed"] is False
    for issue in snapshot["issues"]:
        assert issue["confirmed"] is False

    register(review_store, workflow_store, snapshot["thread_id"])
    workspace = evidence_review.build_workspace(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        thread_id=snapshot["thread_id"],
        store=review_store,
        workflow_store=workflow_store,
    )
    assert workspace.body["guarantees"]["facts_confirmed"] is False
    assert workspace.body["guarantees"]["auto_confirm"] is False
    assert workspace.body["guarantees"]["machine_may_confirm"] is False
    for candidate in workspace.body["columns"]["candidates"]:
        assert candidate["confirmed"] is False

    queue = evidence_review.build_queue(scope_id=SCOPE_ID, store=review_store)
    assert queue.body["guarantees"]["facts_confirmed"] is False

    assert evidence_review.AUTO_CONFIRM is False
    assert evidence_review.HUMAN_ONLY is True


def test_only_accept_and_correct_confirm_facts(
    review_store: Any, workflow_store: Any
) -> None:
    """等待补充、驳回、忽略与复查都不写入已确认事实。"""
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    non_confirming = {
        "wait": issue_by_code(snapshot, "SCOPE_UNKNOWN")["issue_key"],
        "reject": issue_by_code(snapshot, "SCOPE_DIFFERS")["issue_key"],
        "dismiss": None,
        "recheck": None,
    }
    revision = 0
    for decision, key in non_confirming.items():
        if key is None:
            continue
        extra: dict[str, Any] = {}
        if decision == "reject":
            extra["candidate_id"] = CANDIDATE_680
        outcome = decide(
            review_store,
            workflow_store,
            issue_key=key,
            decision=decision,
            decision_key=f"dk-nonconfirm-{decision}",
            expected_revision=revision,
            thread_id=snapshot["thread_id"],
            reason=f"{decision} 不应确认任何事实。",
            **extra,
        )
        assert outcome.status_code == 200, outcome.body
        assert outcome.body["fact"] is None
        assert outcome.body["guarantees"]["facts_confirmed"] is False
        revision = outcome.body["revision"]

    assert review_store.list_facts(SCOPE_ID, PRODUCT_ID) == []
    assert evidence_review.CONFIRMING_DECISIONS == ("accept", "correct")


def test_accept_requires_evidence(review_store: Any, workflow_store: Any) -> None:
    """已确认事实必须至少引用一条证据。"""
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    issue = issue_by_code(snapshot, "SCOPE_UNKNOWN")
    outcome = decide(
        review_store,
        workflow_store,
        issue_key=issue["issue_key"],
        decision="accept",
        decision_key="dk-no-evidence",
        expected_revision=0,
        thread_id=snapshot["thread_id"],
        candidate_id=CANDIDATE_650,
        evidence=[],
        reason="想采纳但没有任何证据。",
    )
    assert outcome.status_code == 422
    assert outcome.body["code"] == evidence_review.EVIDENCE_REQUIRED_CODE


def test_accept_requires_a_known_candidate(
    review_store: Any, workflow_store: Any
) -> None:
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    issue = issue_by_code(snapshot, "SCOPE_UNKNOWN")
    outcome = decide(
        review_store,
        workflow_store,
        issue_key=issue["issue_key"],
        decision="accept",
        decision_key="dk-unknown-candidate",
        expected_revision=0,
        thread_id=snapshot["thread_id"],
        candidate_id="nrm:does-not-exist",
        reason="引用了不存在的候选。",
    )
    assert outcome.status_code == 422
    assert outcome.body["code"] == evidence_review.CANDIDATE_NOT_FOUND_CODE


def test_unknown_thread_is_rejected(review_store: Any, workflow_store: Any) -> None:
    outcome = evidence_review.build_workspace(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        thread_id="uwf-missing",
        store=review_store,
        workflow_store=workflow_store,
    )
    assert outcome.status_code == 404
    assert outcome.body["code"] == understanding_workflow.THREAD_NOT_FOUND_CODE


# --- HTTP ---------------------------------------------------------------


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
            "registration_basis": "devflow 验收：证据核实夹具",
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


def http_setup(admin: Admin, key: str = "idem") -> tuple[str, str, list[str]]:
    product = create_product(admin, "devflow-evidence-backpack", "devflow-evidence-product", f"{key}-product")
    product_id = product["product_id"]
    create_sku_with_options(admin, product_id, "黑色", "小号", f"{key}-sku-small")
    create_sku_with_options(admin, product_id, "黑色", "大号", f"{key}-sku-large")
    image_id = attach_size_chart(admin, product_id, f"{key}-size-chart")
    asset_ids = upload_sample_materials(admin, COMPLETE_SAMPLE_ID, f"{key}-material")
    return product_id, image_id, asset_ids


def run_http_workflow(
    admin: Admin, product_id: str, image_id: str, asset_ids: list[str], key: str
) -> dict[str, Any]:
    response = admin.post(
        f"{PRODUCTS_PATH}/{product_id}/understanding-workflow",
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


def test_http_session_workspace_and_queue(review_admin: Admin) -> None:
    product_id, image_id, asset_ids = http_setup(review_admin, "http-a")
    snapshot = run_http_workflow(review_admin, product_id, image_id, asset_ids, "http-a-run")
    thread_id = snapshot["thread_id"]

    session = review_admin.post(
        SESSIONS_PATH.format(product_id=product_id),
        {"thread_id": thread_id},
        "http-a-session",
    )
    assert session.status_code == 200, session.text
    assert session.json()["opened_count"] == len(snapshot["issues"])

    workspace = review_admin.get(
        WORKSPACE_PATH.format(product_id=product_id, thread_id=thread_id),
        {"candidate_id": CANDIDATE_520},
    )
    assert workspace.status_code == 200, workspace.text
    body = workspace.json()
    assert body["focus"]["candidate_id"] == CANDIDATE_520
    assert body["profile"]["revision"] == 0
    assert not (keys_of(body) & set(FORBIDDEN_KEYS))

    queue = review_admin.get(QUEUE_PATH, {"level": "blocking"})
    assert queue.status_code == 200, queue.text
    assert queue.json()["total"] == 1
    assert queue.json()["filters"]["level"] == "blocking"


def test_http_decision_is_idempotent_and_reports_stale_page(
    review_admin: Admin,
) -> None:
    product_id, image_id, asset_ids = http_setup(review_admin, "http-b")
    snapshot = run_http_workflow(review_admin, product_id, image_id, asset_ids, "http-b-run")
    thread_id = snapshot["thread_id"]
    review_admin.post(
        SESSIONS_PATH.format(product_id=product_id),
        {"thread_id": thread_id},
        "http-b-session",
    )
    issue = issue_by_code(snapshot, "SCOPE_UNKNOWN")
    body = {
        "thread_id": thread_id,
        "issue_key": issue["issue_key"],
        "decision": "accept",
        "candidate_id": CANDIDATE_650,
        "reason": "按证据采纳。",
        "expected_revision": 0,
    }
    first = review_admin.post(
        DECISIONS_PATH.format(product_id=product_id), body, "http-b-decide"
    )
    assert first.status_code == 200, first.text
    assert first.json()["applied"] is True
    assert first.json()["fact"]["confirmed"] is True

    # 重放同一请求：HTTP 幂等记录直接返回原结果。
    replay = review_admin.post(
        DECISIONS_PATH.format(product_id=product_id), body, "http-b-decide"
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["revision"] == first.json()["revision"]

    # 旧页：换一个新的幂等键但仍带旧修订号，必须 409 并保留未提交内容。
    stale_body = dict(body, reason="另一个窗口的草稿理由。")
    stale = review_admin.post(
        DECISIONS_PATH.format(product_id=product_id), stale_body, "http-b-stale"
    )
    assert stale.status_code == 409, stale.text
    payload = stale.json()
    assert payload["code"] == evidence_review.STALE_REVISION_CODE
    assert payload["current_revision"] == 1
    assert payload["unsubmitted"]["reason"] == "另一个窗口的草稿理由。"


def test_http_observation_keeps_confirmed_fact(review_admin: Admin) -> None:
    product_id, image_id, asset_ids = http_setup(review_admin, "http-c")
    snapshot = run_http_workflow(review_admin, product_id, image_id, asset_ids, "http-c-run")
    thread_id = snapshot["thread_id"]
    review_admin.post(
        SESSIONS_PATH.format(product_id=product_id),
        {"thread_id": thread_id},
        "http-c-session",
    )
    issue = issue_by_code(snapshot, "SCOPE_DIFFERS")
    confirmed = review_admin.post(
        DECISIONS_PATH.format(product_id=product_id),
        {
            "thread_id": thread_id,
            "issue_key": issue["issue_key"],
            "decision": "accept",
            "candidate_id": CANDIDATE_520,
            "reason": "小号净重 520 g 确认。",
            "expected_revision": 0,
        },
        "http-c-confirm",
    )
    assert confirmed.status_code == 200, confirmed.text
    fact_id = confirmed.json()["fact"]["fact_id"]
    small_sku_ids = confirmed.json()["fact"]["applicable_sku_ids"]
    assert small_sku_ids, "已确认事实必须带适用范围"

    observed = review_admin.post(
        OBSERVATIONS_PATH.format(product_id=product_id),
        {
            "attribute_code": "weight",
            "caliber": "net",
            "scope": "sku",
            "value": "580",
            "unit": "g",
            # 适用范围必须用本次线程里真实的小号 SKU 标识，否则不会命中已确认事实。
            "applicable_sku_ids": small_sku_ids,
            "thread_id": thread_id,
            "expected_revision": 1,
        },
        "http-c-observe",
    )
    assert observed.status_code == 200, observed.text
    payload = observed.json()
    preserved = {item["fact_id"]: item for item in payload["preserved_facts"]}
    assert preserved[fact_id]["value"] == "520"
    assert preserved[fact_id]["needs_recheck"] is True
    assert payload["observation"]["status"] == "pending_review"


def test_http_auth_csrf_and_validation(review_admin: Admin) -> None:
    product_id, image_id, asset_ids = http_setup(review_admin, "http-d")
    snapshot = run_http_workflow(review_admin, product_id, image_id, asset_ids, "http-d-run")
    thread_id = snapshot["thread_id"]
    issue = issue_by_code(snapshot, "SCOPE_UNKNOWN")
    path = DECISIONS_PATH.format(product_id=product_id)
    body = {
        "thread_id": thread_id,
        "issue_key": issue["issue_key"],
        "decision": "accept",
        "candidate_id": CANDIDATE_650,
        "reason": "按证据采纳。",
        "expected_revision": 0,
    }

    anonymous = TestClient(main.app)
    unauthenticated = anonymous.post(
        path, json=body, headers={"Origin": ALLOWED_ORIGIN}
    )
    assert unauthenticated.status_code == 401

    missing_key = review_admin.post(path, body, None)
    assert missing_key.status_code == 400

    no_csrf = review_admin.client.post(
        path,
        json=body,
        headers={
            "Origin": ALLOWED_ORIGIN,
            main.IDEMPOTENCY_HEADER_NAME: "http-d-nocsrf",
        },
    )
    assert no_csrf.status_code == 403

    bad_origin = review_admin.client.post(
        path,
        json=body,
        headers={
            "Origin": "http://evil.example",
            main.CSRF_HEADER_NAME: review_admin.csrf,
            main.IDEMPOTENCY_HEADER_NAME: "http-d-origin",
        },
    )
    assert bad_origin.status_code == 403

    invalid = review_admin.post(
        path, dict(body, decision="approve"), "http-d-invalid"
    )
    assert invalid.status_code == 422
    assert invalid.json()["code"] == evidence_review.DECISION_INVALID_CODE

    no_reason = review_admin.post(
        path, dict(body, reason=""), "http-d-no-reason"
    )
    assert no_reason.status_code == 422
    assert no_reason.json()["code"] == evidence_review.REASON_REQUIRED_CODE

    missing_fields = review_admin.post(path, {"thread_id": thread_id}, "http-d-missing")
    assert missing_fields.status_code == 422


def test_store_error_becomes_503(
    review_admin: Admin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """存储不可用必须转成 503，不能漏成 500。"""

    class BrokenStore(evidence_review.ReviewStore):
        def ensure_profile(self, scope_id: str, product_id: str) -> dict[str, Any]:
            raise evidence_review.ReviewStoreError("broken")

        def get_profile(self, scope_id: str, product_id: str) -> dict[str, Any] | None:
            raise evidence_review.ReviewStoreError("broken")

        def find_decision(self, scope_id: str, decision_key: str) -> dict[str, Any] | None:
            raise evidence_review.ReviewStoreError("broken")

        def list_decisions(self, scope_id: str, product_id: str | None = None):
            raise evidence_review.ReviewStoreError("broken")

        def list_facts(self, scope_id: str, product_id: str | None = None):
            raise evidence_review.ReviewStoreError("broken")

        def list_issue_states(self, scope_id: str, product_id: str | None = None):
            raise evidence_review.ReviewStoreError("broken")

        def list_intents(self, scope_id: str, product_id: str | None = None):
            raise evidence_review.ReviewStoreError("broken")

        def list_observations(self, scope_id: str, product_id: str | None = None):
            raise evidence_review.ReviewStoreError("broken")

        def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
            raise evidence_review.ReviewStoreError("broken")

    monkeypatch.setattr(evidence_review, "_STORE", BrokenStore())
    response = review_admin.get(QUEUE_PATH)
    assert response.status_code == 503
