"""#23 人工等待后安全恢复原工作流的接口契约测试（不需要 Docker）。

用内存替身替换会话、工作台、商品、SKU、图片与任务存储；恢复存储、#22 的核实存储与
#21 的检查点存储都使用模块自带的内存替身（PostgreSQL 实现与之逐条对应，真实迁移未在
本机执行）。#21 的三个节点复用 #16 / #18 / #19 的真实实现，全部候选与语义判断只来自
内置回放，不联网、不调用付费模型。

本文件同时钉住四条边界：

- 等待节点的重跑路径是**纯中断**：不写决定、不调用模型、不创建文件、零存储写入；
- 决定与检查点都持久化之后才以**原线程**重新入队，重复请求只产生一次有效继续；
- 恢复前重读输入、问题与事实修订：仍待补充则继续等待，新资料让旧路径停止并提示
  重新核实；
- **恢复不等于确认**：本模块对核实存储只有读调用，``confirmed`` 仍然只能由 #22 的
  人工采纳或修正置真，任何自动路径都不写 ``review_facts``。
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
from app import conflict_analysis, evidence_review, human_resume, understanding_workflow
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
HUMAN_RESUME_PATH = PRODUCTS_PATH + "/{product_id}/human-resume"
WAITS_PATH = HUMAN_RESUME_PATH + "/waits"
SESSIONS_PATH = PRODUCTS_PATH + "/{product_id}/evidence-review/sessions"
DECISIONS_PATH = PRODUCTS_PATH + "/{product_id}/evidence-review/decisions"

COMPLETE_SAMPLE_ID = conflict_analysis.COMPLETE_SAMPLE_ID
TEMPLATE_VERSION = conflict_analysis.FIXTURE_TEMPLATE_VERSION
OUTPUT_CONTRACT_VERSION = conflict_analysis.FIXTURE_OUTPUT_CONTRACT_VERSION

SCOPE_ID = "normal"
PRODUCT_ID = "prd-human-resume"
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

# 等待节点的重跑路径必须既不调用模型也不落文件：源码层面钉住。
FORBIDDEN_SOURCE_TOKENS = (
    "record_call",
    "ReplayNodeRunner",
    "extractions",
    "runner",
    "open(",
    "write_text",
    "write_bytes",
    "Path(",
    "mkdir",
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
    """补上只读商品列表：恢复协调不得创建或修改任何正式商品。"""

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
    """内存任务存储：恢复协调不得创建或修改任何任务。"""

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
    """#23 对核实存储只有读权限：任何写调用都直接失败。"""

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
        raise AssertionError("#23 不允许写入核实存储：恢复不等于确认")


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
def resume_store() -> Any:
    memory = human_resume.InMemoryResumeStore()
    human_resume.bind_store(memory)
    try:
        yield memory
    finally:
        human_resume.bind_store(None)


@pytest.fixture()
def resume_admin(
    admin: Admin,  # noqa: F811
    fake_products: FakeProducts,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    workflow_store: Any,  # noqa: F811
    review_store: Any,  # noqa: F811
    resume_store: Any,  # noqa: F811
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


def last_checkpoint_id(workflow_store: Any, thread_id: str) -> str:
    rows = workflow_store.list_checkpoints(thread_id)
    assert rows, "线程必须已有持久化检查点"
    return rows[-1]["checkpoint_id"]


def hold(
    resume_store: Any,
    workflow_store: Any,
    *,
    thread_id: str,
    checkpoint_id: str | None = None,
    task_id: str = TASK_ID,
    waiting_reason: str = "三条重量证据待审，等待人工核实。",
    lease_owner: str | None = "worker-1",
    lease_until: str | None = "2027-01-01T00:00:30+00:00",
    **extra: Any,
):
    return human_resume.hold_for_human(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        task_id=task_id,
        thread_id=thread_id,
        checkpoint_id=checkpoint_id or last_checkpoint_id(workflow_store, thread_id),
        waiting_reason=waiting_reason,
        lease_owner=lease_owner,
        lease_until=lease_until,
        store=resume_store,
        workflow_store=workflow_store,
        **extra,
    )


def resume(
    resume_store: Any,
    workflow_store: Any,
    review_store: Any,
    *,
    thread_id: str,
    decision_id: str,
    resume_key: str,
    task_id: str = TASK_ID,
    **extra: Any,
):
    return human_resume.coordinate_resume(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        task_id=task_id,
        thread_id=thread_id,
        decision_id=decision_id,
        resume_key=resume_key,
        store=resume_store,
        workflow_store=workflow_store,
        review_store=review_store,
        **extra,
    )


def clear_blocking(
    review_store: Any, workflow_store: Any, snapshot: dict[str, Any], *, revision: int
) -> tuple[int, str]:
    """复查通过消除唯一阻断项，返回（修订号，决定标识）。"""
    blocking = issue_by_code(snapshot, "CLAIM_SEMANTIC_DIFFERENCE")
    outcome = decide(
        review_store,
        workflow_store,
        thread_id=snapshot["thread_id"],
        issue_key=blocking["issue_key"],
        decision="recheck",
        decision_key=f"dk-clear-{revision}",
        expected_revision=revision,
        recheck_passed=True,
        reason="复查通过：防水声明已从正文移除。",
    )
    assert outcome.status_code == 200, outcome.body
    assert outcome.body["counts"]["blocking_open"] == 0
    return int(outcome.body["revision"]), str(outcome.body["decision_id"])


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


# --- 路由、迁移与行映射 -------------------------------------------------


def test_routes_are_registered() -> None:
    paths = main.app.openapi()["paths"]
    assert HUMAN_RESUME_PATH.format(product_id="{product_id}") in paths
    assert WAITS_PATH.format(product_id="{product_id}") in paths
    assert "post" in paths[HUMAN_RESUME_PATH.format(product_id="{product_id}")]
    assert "get" in paths[HUMAN_RESUME_PATH.format(product_id="{product_id}")]
    assert "post" in paths[WAITS_PATH.format(product_id="{product_id}")]


def test_migration_matches_module_schema() -> None:
    """迁移与模块按需补建语句必须覆盖同一组表，避免应用先建表后迁移漂移。"""
    path = (
        Path(__file__).resolve().parents[1]
        / "apps"
        / "api"
        / "migrations"
        / "versions"
        / "0023_human_resume.py"
    )
    spec = importlib.util.spec_from_file_location("m0023", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    names = (
        "human_resume_waits",
        "human_resume_requests",
        "human_resume_events",
    )

    def tables(statements: tuple[str, ...]) -> set[str]:
        return {
            name
            for statement in statements
            for name in names
            if f"CREATE TABLE IF NOT EXISTS {name}" in statement
        }

    assert tables(module.UPGRADE_STATEMENTS) == set(names)
    assert tables(human_resume.SCHEMA_STATEMENTS) == set(names)
    assert module.down_revision == "0022_evidence_review"


def test_module_has_no_duplicate_top_level_names() -> None:
    """#21 踩过的坑：同名函数互相覆盖，PostgreSQL 路径 TypeError 而测试全绿。"""
    source = Path(human_resume.__file__).read_text(encoding="utf-8")
    names = re.findall(r"^(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)", source, re.MULTILINE)
    duplicates = sorted({name for name in names if names.count(name) > 1})
    assert duplicates == []


def test_postgres_row_mappers_match_the_select_columns() -> None:
    """PostgreSQL 路径本机跑不了：至少钉住行映射与 SELECT 列顺序一致。"""
    now = datetime.now(timezone.utc)
    columns = {
        "wait": human_resume._WAIT_COLUMNS,
        "request": human_resume._REQUEST_COLUMNS,
        "event": human_resume._EVENT_COLUMNS,
    }
    assert len(columns["wait"].split(", ")) == 16
    assert len(columns["request"].split(", ")) == 15
    assert len(columns["event"].split(", ")) == 10

    wait = human_resume._wait_row(
        (
            "hrw-1", "normal", "prd", "tsk-1", "uwf-1", 2, "iv-1", "ckpt-1",
            "WAITING", "等待人工", None, None, True, now, now, now,
        )
    )
    assert wait["input_generation"] == 2
    assert wait["slot_released"] is True
    assert wait["lease_owner"] is None
    assert wait["status"] == "WAITING"
    assert wait["released_at"] is not None

    request = human_resume._request_row(
        (
            "hrq-1", "normal", "prd", "tsk-1", "uwf-1", 2, "dcn-1", "rk-1", "fp-1",
            "ENQUEUED", "RESUME_ENQUEUED", '{"decision_id": "dcn-1"}', now, now, now,
        )
    )
    assert request["input_generation"] == 2
    assert request["detail"] == {"decision_id": "dcn-1"}
    assert request["status"] == "ENQUEUED"
    assert request["enqueued_at"] is not None

    event = human_resume._event_row(
        (
            "hre-1", "normal", "prd", "tsk-1", "uwf-1", "hrw-1", "hrq-1",
            "resume_enqueued", '{"thread_id": "uwf-1"}', now,
        )
    )
    assert event["kind"] == "resume_enqueued"
    assert event["detail"] == {"thread_id": "uwf-1"}
    assert event["wait_id"] == "hrw-1"


# --- AC1：等待节点只中断，并释放租约与执行槽 ---------------------------


def test_wait_node_records_the_wait_and_releases_lease_and_slot(
    resume_store: Any, workflow_store: Any
) -> None:
    """进入等待即释放租约与执行槽：等待中的任务不参与领取。"""
    snapshot = seed_workflow(workflow_store)
    outcome = hold(resume_store, workflow_store, thread_id=snapshot["thread_id"])
    assert outcome.status_code == 200, outcome.body
    body = outcome.body
    assert body["rerun"] is False
    assert body["interrupted"] is True
    assert body["resumed"] is False
    assert body["wait"]["status"] == human_resume.WAIT_WAITING
    assert body["wait"]["lease_owner"] is None
    assert body["wait"]["lease_until"] is None
    assert body["wait"]["slot_released"] is True
    assert body["wait"]["released_at"] is not None
    assert body["side_effects"] == ["wait_recorded", "lease_released", "slot_released"]
    assert body["guarantees"]["releases_lease_while_waiting"] is True

    kinds = [item["kind"] for item in body["history"]]
    assert human_resume.EVENT_WAIT_ENTERED in kinds
    assert human_resume.EVENT_LEASE_RELEASED in kinds
    released = next(
        item for item in body["history"] if item["kind"] == human_resume.EVENT_LEASE_RELEASED
    )
    assert released["detail"]["released_lease_owner"] == "worker-1"
    assert released["detail"]["slot_released"] is True


def test_wait_node_rerun_is_a_pure_interrupt_without_writes(
    resume_store: Any, workflow_store: Any, review_store: Any
) -> None:
    """重跑同一代次：零存储写入、不写决定、不产生第二次等待。"""
    snapshot = seed_workflow(workflow_store)
    thread_id = snapshot["thread_id"]
    register(review_store, workflow_store, thread_id)
    first = hold(resume_store, workflow_store, thread_id=thread_id)
    assert first.status_code == 200, first.body
    assert first.body["rerun"] is False

    writes_before = len(resume_store.writes)
    events_before = len(resume_store.events)
    decisions_before = len(review_store.list_decisions(SCOPE_ID, PRODUCT_ID))
    checkpoints_before = len(workflow_store.list_checkpoints(thread_id))
    effects_before = len(workflow_store.list_effects(thread_id))

    rerun = hold(resume_store, workflow_store, thread_id=thread_id)
    assert rerun.status_code == 200, rerun.body
    assert rerun.body["rerun"] is True
    assert rerun.body["interrupted"] is True
    assert rerun.body["resumed"] is False
    assert rerun.body["side_effects"] == []
    assert rerun.body["writes"] == 0
    assert rerun.body["wait"]["wait_id"] == first.body["wait"]["wait_id"]

    assert len(resume_store.writes) == writes_before, "重跑路径不允许任何存储写入"
    assert len(resume_store.events) == events_before, "重跑路径不允许追加历史"
    assert len(review_store.list_decisions(SCOPE_ID, PRODUCT_ID)) == decisions_before
    assert len(workflow_store.list_checkpoints(thread_id)) == checkpoints_before
    assert len(workflow_store.list_effects(thread_id)) == effects_before
    assert len(resume_store.list_waits(SCOPE_ID, PRODUCT_ID, TASK_ID)) == 1


def test_wait_node_source_never_calls_a_model_or_writes_a_file() -> None:
    """等待节点不能调用模型，也不能创建文件：源码层面钉住。"""
    source = Path(human_resume.__file__).read_text(encoding="utf-8")
    hits = [token for token in FORBIDDEN_SOURCE_TOKENS if token in source]
    assert hits == [], f"恢复模块不得出现这些调用：{hits}"


def test_wait_node_requires_a_persisted_checkpoint(
    resume_store: Any, workflow_store: Any
) -> None:
    """检查点没持久化就不能进入等待，也不能写入任何记录。"""
    snapshot = seed_workflow(workflow_store)
    outcome = hold(
        resume_store,
        workflow_store,
        thread_id=snapshot["thread_id"],
        checkpoint_id="ckpt-not-persisted",
    )
    assert outcome.status_code == 409
    assert outcome.body["code"] == human_resume.CHECKPOINT_NOT_PERSISTED_CODE
    assert resume_store.list_waits(SCOPE_ID, PRODUCT_ID, TASK_ID) == []
    assert resume_store.writes == []


def test_wait_node_refuses_a_superseded_generation(
    resume_store: Any, workflow_store: Any
) -> None:
    """已有更新代次时，旧线程不再进入等待。"""
    old = seed_workflow(workflow_store, generation=1)
    seed_workflow(workflow_store, generation=2)
    outcome = hold(resume_store, workflow_store, thread_id=old["thread_id"])
    assert outcome.status_code == 409
    assert outcome.body["code"] == human_resume.RESULT_SUPERSEDED_CODE
    assert resume_store.list_waits(SCOPE_ID, PRODUCT_ID, TASK_ID) == []


def test_wait_node_keeps_the_original_thread_and_generation(
    resume_store: Any, workflow_store: Any
) -> None:
    """等待记录绑定原线程与原输入代次，恢复时不会换线程。"""
    snapshot = seed_workflow(workflow_store)
    outcome = hold(resume_store, workflow_store, thread_id=snapshot["thread_id"])
    assert outcome.status_code == 200, outcome.body
    wait = outcome.body["wait"]
    assert wait["thread_id"] == snapshot["thread_id"]
    assert wait["input_generation"] == snapshot["input_generation"]
    assert wait["input_version"] == snapshot["input_version"]
    assert wait["task_id"] == TASK_ID


# --- AC2：决定与检查点都持久化后才以原线程重新入队 ---------------------


def test_resume_requires_a_persisted_decision(
    resume_store: Any, workflow_store: Any, review_store: Any
) -> None:
    """决定还没持久化：继续等待，不入队。"""
    snapshot = seed_workflow(workflow_store)
    thread_id = snapshot["thread_id"]
    register(review_store, workflow_store, thread_id)
    hold(resume_store, workflow_store, thread_id=thread_id)

    outcome = resume(
        resume_store,
        workflow_store,
        review_store,
        thread_id=thread_id,
        decision_id="dcn-not-persisted",
        resume_key="rk-missing-decision",
    )
    assert outcome.status_code == 200, outcome.body
    assert outcome.body["still_waiting"] is True
    assert outcome.body["resumed"] is False
    assert outcome.body["code"] == human_resume.DECISION_NOT_PERSISTED_CODE
    assert outcome.body["wait"]["status"] == human_resume.WAIT_WAITING
    assert resume_store.list_requests(SCOPE_ID, PRODUCT_ID, TASK_ID) == []


def test_resume_requires_a_persisted_checkpoint(
    resume_store: Any, workflow_store: Any, review_store: Any
) -> None:
    """等待记录还没落库（检查点未持久化）：决定早到也不能入队。"""
    snapshot = seed_workflow(workflow_store)
    thread_id = snapshot["thread_id"]
    register(review_store, workflow_store, thread_id)
    _revision, decision_id = clear_blocking(
        review_store, workflow_store, snapshot, revision=0
    )

    outcome = resume(
        resume_store,
        workflow_store,
        review_store,
        thread_id=thread_id,
        decision_id=decision_id,
        resume_key="rk-early",
    )
    assert outcome.status_code == 409
    assert outcome.body["code"] == human_resume.CHECKPOINT_NOT_PERSISTED_CODE
    assert outcome.body["still_waiting"] is True
    assert outcome.body["resumed"] is False
    assert resume_store.list_requests(SCOPE_ID, PRODUCT_ID, TASK_ID) == []


def test_resume_keeps_waiting_while_blocking_issues_are_open(
    resume_store: Any, workflow_store: Any, review_store: Any
) -> None:
    """仍有阻断项：继续等待，不重新入队。"""
    snapshot = seed_workflow(workflow_store)
    thread_id = snapshot["thread_id"]
    register(review_store, workflow_store, thread_id)
    hold(resume_store, workflow_store, thread_id=thread_id)
    warning = issue_by_code(snapshot, "SCOPE_UNKNOWN")
    decided = decide(
        review_store,
        workflow_store,
        thread_id=thread_id,
        issue_key=warning["issue_key"],
        decision="accept",
        decision_key="dk-650",
        expected_revision=0,
        candidate_id=CANDIDATE_650,
        reason="650 g 适用范围未知，先按证据采纳。",
    )
    assert decided.status_code == 200, decided.body

    outcome = resume(
        resume_store,
        workflow_store,
        review_store,
        thread_id=thread_id,
        decision_id=str(decided.body["decision_id"]),
        resume_key="rk-blocking",
    )
    assert outcome.status_code == 200, outcome.body
    assert outcome.body["still_waiting"] is True
    assert outcome.body["resumed"] is False
    assert outcome.body["code"] == human_resume.STILL_WAITING_CODE
    assert outcome.body["pending"]["blocking_open"] == 1
    assert outcome.body["wait"]["status"] == human_resume.WAIT_WAITING


def test_resume_keeps_waiting_while_an_issue_waits_for_material(
    resume_store: Any, workflow_store: Any, review_store: Any
) -> None:
    """人工选择「等待补充」：继续等待，不重新入队。"""
    snapshot = seed_workflow(workflow_store)
    thread_id = snapshot["thread_id"]
    register(review_store, workflow_store, thread_id)
    hold(resume_store, workflow_store, thread_id=thread_id)
    revision, decision_id = clear_blocking(
        review_store, workflow_store, snapshot, revision=0
    )
    warning = issue_by_code(snapshot, "SCOPE_UNKNOWN")
    waited = decide(
        review_store,
        workflow_store,
        thread_id=thread_id,
        issue_key=warning["issue_key"],
        decision="wait",
        decision_key="dk-wait-650",
        expected_revision=revision,
        reason="650 g 缺适用范围，等供应商补件。",
    )
    assert waited.status_code == 200, waited.body
    assert waited.body["issue"]["status"] == evidence_review.ISSUE_WAITING

    outcome = resume(
        resume_store,
        workflow_store,
        review_store,
        thread_id=thread_id,
        decision_id=decision_id,
        resume_key="rk-waiting-issue",
    )
    assert outcome.status_code == 200, outcome.body
    assert outcome.body["still_waiting"] is True
    assert outcome.body["resumed"] is False
    assert outcome.body["pending"]["waiting"] == 1
    assert outcome.body["pending"]["waiting_issue_keys"] == [warning["issue_key"]]


def test_resume_keeps_waiting_while_observations_are_pending(
    resume_store: Any, workflow_store: Any, review_store: Any
) -> None:
    """新证据待复核、已确认事实被标待复核：继续等待，且不覆盖人工结果。"""
    snapshot = seed_workflow(workflow_store)
    thread_id = snapshot["thread_id"]
    register(review_store, workflow_store, thread_id)
    hold(resume_store, workflow_store, thread_id=thread_id)
    differs = issue_by_code(snapshot, "SCOPE_DIFFERS")
    confirmed = decide(
        review_store,
        workflow_store,
        thread_id=thread_id,
        issue_key=differs["issue_key"],
        decision="accept",
        decision_key="dk-520",
        expected_revision=0,
        candidate_id=CANDIDATE_520,
        reason="小号净重 520 g 三条证据一致，确认。",
    )
    assert confirmed.status_code == 200, confirmed.body
    fact_id = confirmed.body["fact"]["fact_id"]
    revision, decision_id = clear_blocking(
        review_store, workflow_store, snapshot, revision=int(confirmed.body["revision"])
    )

    observed = evidence_review.ingest_observation(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        attribute_code="weight",
        caliber="net",
        scope="sku",
        value="580",
        unit="g",
        expected_revision=revision,
        thread_id=thread_id,
        applicable_sku_ids=["sku-small"],
        asset_id="asset-reimport",
        locator="报价表!D2",
        store=review_store,
    )
    assert observed.status_code == 200, observed.body

    outcome = resume(
        resume_store,
        workflow_store,
        review_store,
        thread_id=thread_id,
        decision_id=decision_id,
        resume_key="rk-pending-observation",
    )
    assert outcome.status_code == 200, outcome.body
    assert outcome.body["still_waiting"] is True
    assert outcome.body["resumed"] is False
    assert outcome.body["pending"]["pending_observations"] == 1
    assert outcome.body["pending"]["facts_needing_recheck"] == 1

    facts = {row["fact_id"]: row for row in review_store.list_facts(SCOPE_ID, PRODUCT_ID)}
    assert facts[fact_id]["value"] == "520", "已确认取值不得被新资料覆盖"
    assert facts[fact_id]["confirmed"] is True


def test_resume_enqueues_once_with_the_original_thread(
    resume_store: Any, workflow_store: Any, review_store: Any
) -> None:
    """阻断项消除后：以原线程重新入队一次，等待记录转为已恢复。"""
    snapshot = seed_workflow(workflow_store)
    thread_id = snapshot["thread_id"]
    register(review_store, workflow_store, thread_id)
    hold(resume_store, workflow_store, thread_id=thread_id)
    _revision, decision_id = clear_blocking(
        review_store, workflow_store, snapshot, revision=0
    )

    enqueued: list[dict[str, Any]] = []
    outcome = resume(
        resume_store,
        workflow_store,
        review_store,
        thread_id=thread_id,
        decision_id=decision_id,
        resume_key="rk-once",
        enqueue=lambda row: enqueued.append(row),
    )
    assert outcome.status_code == 200, outcome.body
    assert outcome.body["resumed"] is True
    assert outcome.body["replayed"] is False
    assert outcome.body["coordinated"] is True
    assert outcome.body["wait"]["status"] == human_resume.WAIT_RESUMED
    assert outcome.body["request"]["status"] == human_resume.REQ_ENQUEUED
    assert outcome.body["request"]["thread_id"] == thread_id
    assert outcome.body["request"]["input_generation"] == snapshot["input_generation"]
    assert outcome.body["request"]["enqueued_at"] is not None
    assert len(enqueued) == 1, "只允许一次有效继续"
    assert enqueued[0]["request_id"] == outcome.body["request"]["request_id"]
    # 恢复的是原线程：没有新建线程。
    assert len(workflow_store.threads) == 1


def test_duplicate_resume_requests_coordinate_into_one_continuation(
    resume_store: Any, workflow_store: Any, review_store: Any
) -> None:
    """同一 resume_key 重放、同一决定换键重发：都收敛为一次有效继续。"""
    snapshot = seed_workflow(workflow_store)
    thread_id = snapshot["thread_id"]
    register(review_store, workflow_store, thread_id)
    hold(resume_store, workflow_store, thread_id=thread_id)
    _revision, decision_id = clear_blocking(
        review_store, workflow_store, snapshot, revision=0
    )

    enqueued: list[dict[str, Any]] = []
    first = resume(
        resume_store,
        workflow_store,
        review_store,
        thread_id=thread_id,
        decision_id=decision_id,
        resume_key="rk-dup",
        enqueue=lambda row: enqueued.append(row),
    )
    assert first.status_code == 200, first.body
    assert first.body["resumed"] is True

    same_key = resume(
        resume_store,
        workflow_store,
        review_store,
        thread_id=thread_id,
        decision_id=decision_id,
        resume_key="rk-dup",
        enqueue=lambda row: enqueued.append(row),
    )
    assert same_key.status_code == 200, same_key.body
    assert same_key.body["replayed"] is True
    assert same_key.body["resumed"] is True
    assert same_key.body["request"]["request_id"] == first.body["request"]["request_id"]

    other_key = resume(
        resume_store,
        workflow_store,
        review_store,
        thread_id=thread_id,
        decision_id=decision_id,
        resume_key="rk-dup-other",
        enqueue=lambda row: enqueued.append(row),
    )
    assert other_key.status_code == 200, other_key.body
    assert other_key.body["replayed"] is True
    assert other_key.body["coordinated"] is True
    assert other_key.body["request"]["request_id"] == first.body["request"]["request_id"]

    assert len(enqueued) == 1, "重复请求不得产生第二次入队"
    assert len(resume_store.list_requests(SCOPE_ID, PRODUCT_ID, TASK_ID)) == 1


def test_same_resume_key_with_a_different_body_conflicts(
    resume_store: Any, workflow_store: Any, review_store: Any
) -> None:
    """相同 resume_key 换了决定：明确拒绝，不覆盖首次结果。"""
    snapshot = seed_workflow(workflow_store)
    thread_id = snapshot["thread_id"]
    register(review_store, workflow_store, thread_id)
    hold(resume_store, workflow_store, thread_id=thread_id)
    _revision, decision_id = clear_blocking(
        review_store, workflow_store, snapshot, revision=0
    )
    first = resume(
        resume_store,
        workflow_store,
        review_store,
        thread_id=thread_id,
        decision_id=decision_id,
        resume_key="rk-conflict",
    )
    assert first.status_code == 200, first.body

    conflict = resume(
        resume_store,
        workflow_store,
        review_store,
        thread_id=thread_id,
        decision_id="dcn-other",
        resume_key="rk-conflict",
    )
    assert conflict.status_code == 409
    assert conflict.body["code"] == human_resume.RESUME_CONFLICT_CODE
    assert len(resume_store.list_requests(SCOPE_ID, PRODUCT_ID, TASK_ID)) == 1


def test_early_decision_waits_for_the_checkpoint_then_resumes_once(
    resume_store: Any, workflow_store: Any, review_store: Any
) -> None:
    """决定早到：先继续等待，检查点落库后只恢复一次。"""
    snapshot = seed_workflow(workflow_store)
    thread_id = snapshot["thread_id"]
    register(review_store, workflow_store, thread_id)
    _revision, decision_id = clear_blocking(
        review_store, workflow_store, snapshot, revision=0
    )

    early = resume(
        resume_store,
        workflow_store,
        review_store,
        thread_id=thread_id,
        decision_id=decision_id,
        resume_key="rk-early-once",
    )
    assert early.status_code == 409
    assert early.body["still_waiting"] is True
    assert resume_store.list_requests(SCOPE_ID, PRODUCT_ID, TASK_ID) == []

    hold(resume_store, workflow_store, thread_id=thread_id)

    enqueued: list[dict[str, Any]] = []
    first = resume(
        resume_store,
        workflow_store,
        review_store,
        thread_id=thread_id,
        decision_id=decision_id,
        resume_key="rk-early-once",
        enqueue=lambda row: enqueued.append(row),
    )
    assert first.status_code == 200, first.body
    assert first.body["resumed"] is True

    again = resume(
        resume_store,
        workflow_store,
        review_store,
        thread_id=thread_id,
        decision_id=decision_id,
        resume_key="rk-early-once",
        enqueue=lambda row: enqueued.append(row),
    )
    assert again.status_code == 200, again.body
    assert again.body["replayed"] is True
    assert len(enqueued) == 1
    assert len(resume_store.list_requests(SCOPE_ID, PRODUCT_ID, TASK_ID)) == 1


def test_resume_failure_is_retryable_without_a_second_continuation(
    resume_store: Any, workflow_store: Any, review_store: Any
) -> None:
    """入队失败：记为可重试；重试仍然只推进同一行，不产生第二次继续。"""
    snapshot = seed_workflow(workflow_store)
    thread_id = snapshot["thread_id"]
    register(review_store, workflow_store, thread_id)
    hold(resume_store, workflow_store, thread_id=thread_id)
    _revision, decision_id = clear_blocking(
        review_store, workflow_store, snapshot, revision=0
    )

    def boom(_row: dict[str, Any]) -> None:
        raise RuntimeError("队列暂时不可用")

    failed = resume(
        resume_store,
        workflow_store,
        review_store,
        thread_id=thread_id,
        decision_id=decision_id,
        resume_key="rk-retry",
        enqueue=boom,
    )
    assert failed.status_code == 503
    assert failed.body["code"] == human_resume.RESUME_FAILED_CODE
    assert failed.body["retryable"] is True
    assert failed.body["resumed"] is False
    assert failed.body["request"]["status"] == human_resume.REQ_FAILED
    assert failed.body["wait"]["status"] == human_resume.WAIT_WAITING

    enqueued: list[dict[str, Any]] = []
    retried = resume(
        resume_store,
        workflow_store,
        review_store,
        thread_id=thread_id,
        decision_id=decision_id,
        resume_key="rk-retry",
        enqueue=lambda row: enqueued.append(row),
    )
    assert retried.status_code == 200, retried.body
    assert retried.body["resumed"] is True
    assert retried.body["request"]["request_id"] == failed.body["request"]["request_id"]
    assert len(enqueued) == 1
    assert len(resume_store.list_requests(SCOPE_ID, PRODUCT_ID, TASK_ID)) == 1


# --- AC3：恢复前重读输入、问题与事实修订 -------------------------------


def test_new_material_stops_the_old_path_and_asks_for_recheck(
    resume_store: Any, workflow_store: Any, review_store: Any
) -> None:
    """资料已更新：旧路径停止并提示重新核实，人工结果原样保留。"""
    snapshot = seed_workflow(workflow_store)
    thread_id = snapshot["thread_id"]
    register(review_store, workflow_store, thread_id)
    hold(resume_store, workflow_store, thread_id=thread_id)
    differs = issue_by_code(snapshot, "SCOPE_DIFFERS")
    confirmed = decide(
        review_store,
        workflow_store,
        thread_id=thread_id,
        issue_key=differs["issue_key"],
        decision="accept",
        decision_key="dk-520-stop",
        expected_revision=0,
        candidate_id=CANDIDATE_520,
        reason="小号净重 520 g 三条证据一致，确认。",
    )
    assert confirmed.status_code == 200, confirmed.body
    fact_id = confirmed.body["fact"]["fact_id"]
    revision, decision_id = clear_blocking(
        review_store, workflow_store, snapshot, revision=int(confirmed.body["revision"])
    )

    outcome = resume(
        resume_store,
        workflow_store,
        review_store,
        thread_id=thread_id,
        decision_id=decision_id,
        resume_key="rk-new-material",
        current_input_version="sha256:new-materials",
    )
    assert outcome.status_code == 409
    assert outcome.body["code"] == human_resume.INPUT_CHANGED_STOP_CODE
    assert outcome.body["rejected"] is True
    assert outcome.body["resumed"] is False
    assert outcome.body["recheck_required"] is True
    assert outcome.body["overwrites_human_results"] is False
    assert outcome.body["wait"]["status"] == human_resume.WAIT_STOPPED
    assert outcome.body["request"]["status"] == human_resume.REQ_REJECTED
    assert outcome.body["persisted_input_version"] == snapshot["input_version"]

    facts = {row["fact_id"]: row for row in review_store.list_facts(SCOPE_ID, PRODUCT_ID)}
    assert facts[fact_id]["value"] == "520"
    assert facts[fact_id]["confirmed"] is True
    assert facts[fact_id]["needs_recheck"] is False, "恢复模块不得改写事实列"

    # 同一决定换键重发：收敛到已有那一行，重放这次明确拒绝。
    again = resume(
        resume_store,
        workflow_store,
        review_store,
        thread_id=thread_id,
        decision_id=decision_id,
        resume_key="rk-new-material-again",
    )
    assert again.status_code == 200, again.body
    assert again.body["replayed"] is True
    assert again.body["rejected"] is True
    assert again.body["resumed"] is False
    assert again.body["code"] == human_resume.INPUT_CHANGED_STOP_CODE

    # 另一条决定：旧路径已停止，明确拒绝，不再入队。
    other = resume(
        resume_store,
        workflow_store,
        review_store,
        thread_id=thread_id,
        decision_id="dcn-other-stop",
        resume_key="rk-new-material-other",
    )
    assert other.status_code == 409
    assert other.body["code"] == human_resume.PATH_ALREADY_STOPPED_CODE
    assert len(resume_store.list_requests(SCOPE_ID, PRODUCT_ID, TASK_ID)) == 1


def test_newer_generation_supersedes_the_old_path(
    resume_store: Any, workflow_store: Any, review_store: Any
) -> None:
    """已有更新代次：旧路径停止，不覆盖新版本。"""
    snapshot = seed_workflow(workflow_store, generation=1)
    thread_id = snapshot["thread_id"]
    register(review_store, workflow_store, thread_id)
    hold(resume_store, workflow_store, thread_id=thread_id)
    _revision, decision_id = clear_blocking(
        review_store, workflow_store, snapshot, revision=0
    )
    newer = seed_workflow(workflow_store, generation=2)
    assert newer["thread_id"] != thread_id

    outcome = resume(
        resume_store,
        workflow_store,
        review_store,
        thread_id=thread_id,
        decision_id=decision_id,
        resume_key="rk-superseded",
    )
    assert outcome.status_code == 409
    assert outcome.body["code"] == human_resume.RESULT_SUPERSEDED_CODE
    assert outcome.body["recheck_required"] is True
    assert outcome.body["newer_thread_id"] == newer["thread_id"]
    assert outcome.body["wait"]["status"] == human_resume.WAIT_SUPERSEDED


def test_resume_never_writes_to_the_review_store(
    resume_store: Any, workflow_store: Any, review_store: Any
) -> None:
    """恢复协调对核实存储只有读调用：任何写入口都会让本测试失败。"""
    snapshot = seed_workflow(workflow_store)
    thread_id = snapshot["thread_id"]
    register(review_store, workflow_store, thread_id)
    hold(resume_store, workflow_store, thread_id=thread_id)
    _revision, decision_id = clear_blocking(
        review_store, workflow_store, snapshot, revision=0
    )

    read_only = ReadOnlyReviewStore(review_store)
    outcome = resume(
        resume_store,
        workflow_store,
        read_only,
        thread_id=thread_id,
        decision_id=decision_id,
        resume_key="rk-read-only",
    )
    assert outcome.status_code == 200, outcome.body
    assert outcome.body["resumed"] is True
    assert outcome.body["guarantees"]["machine_may_confirm"] is False
    assert outcome.body["guarantees"]["may_overwrite_human_results"] is False


def test_resume_never_confirms_and_never_overwrites_human_results(
    resume_store: Any, workflow_store: Any, review_store: Any
) -> None:
    """恢复前后 confirmed 集合完全一致：恢复不等于确认。"""
    snapshot = seed_workflow(workflow_store)
    thread_id = snapshot["thread_id"]
    register(review_store, workflow_store, thread_id)
    hold(resume_store, workflow_store, thread_id=thread_id)
    differs = issue_by_code(snapshot, "SCOPE_DIFFERS")
    confirmed = decide(
        review_store,
        workflow_store,
        thread_id=thread_id,
        issue_key=differs["issue_key"],
        decision="accept",
        decision_key="dk-520-guard",
        expected_revision=0,
        candidate_id=CANDIDATE_520,
        reason="小号净重 520 g 三条证据一致，确认。",
    )
    assert confirmed.status_code == 200, confirmed.body
    _revision, decision_id = clear_blocking(
        review_store, workflow_store, snapshot, revision=int(confirmed.body["revision"])
    )

    before = [
        (row["fact_id"], row["value"], row["confirmed"], row["needs_recheck"])
        for row in review_store.list_facts(SCOPE_ID, PRODUCT_ID)
    ]
    outcome = resume(
        resume_store,
        workflow_store,
        review_store,
        thread_id=thread_id,
        decision_id=decision_id,
        resume_key="rk-guard",
    )
    assert outcome.status_code == 200, outcome.body
    after = [
        (row["fact_id"], row["value"], row["confirmed"], row["needs_recheck"])
        for row in review_store.list_facts(SCOPE_ID, PRODUCT_ID)
    ]
    assert after == before
    assert human_resume.AUTO_CONFIRM is False
    assert human_resume.HUMAN_ONLY is True
    assert outcome.body["guarantees"]["auto_confirm"] is False
    assert outcome.body["guarantees"]["human_only"] is True
    assert outcome.body["guarantees"]["machine_may_confirm"] is False
    # 核实存储里的待恢复意图不被改写：#23 只读它。
    intents = review_store.list_intents(SCOPE_ID, PRODUCT_ID)
    assert intents and all(
        item["status"] in (evidence_review.INTENT_PENDING, evidence_review.INTENT_BLOCKED)
        for item in intents
    )


# --- AC4：停在三条重量证据待审时重启的三场演练 ------------------------


def _fresh_drill() -> tuple[Any, Any, Any, dict[str, Any]]:
    """一场独立演练：全新的检查点、核实与恢复存储，互不串状态。"""
    workflow = understanding_workflow.InMemoryWorkflowStore()
    review = evidence_review.InMemoryReviewStore()
    resume_memory = human_resume.InMemoryResumeStore()
    snapshot = seed_workflow(workflow)
    register(review, workflow, snapshot["thread_id"])
    weight_candidates = sorted(
        item["candidate_id"]
        for item in snapshot["candidates"]
        if str(item["candidate_id"]).startswith("nrm:weight:")
    )
    assert weight_candidates == sorted([CANDIDATE_520, CANDIDATE_680, CANDIDATE_650]), (
        "演练必须停在三条重量证据待审"
    )
    return workflow, review, resume_memory, snapshot


def _restarted(resume_memory: Any) -> Any:
    """模拟进程重启：模块不保留内存状态，只带持久化行继续。"""
    restarted = human_resume.InMemoryResumeStore()
    restarted.waits = {key: dict(row) for key, row in resume_memory.waits.items()}
    restarted.requests = {key: dict(row) for key, row in resume_memory.requests.items()}
    restarted.events = [dict(row) for row in resume_memory.events]
    return restarted


def test_restart_rehearsal_covers_the_three_drills() -> None:
    """重复确认、决定早到、更新资料后恢复：一次继续或明确拒绝，历史完整。"""

    # --- 演练一：重复确认 → 一次继续 -----------------------------------
    workflow, review, resume_memory, snapshot = _fresh_drill()
    thread_id = snapshot["thread_id"]
    hold(resume_memory, workflow, thread_id=thread_id)
    restarted = _restarted(resume_memory)

    differs = issue_by_code(snapshot, "SCOPE_DIFFERS")
    first = decide(
        review,
        workflow,
        thread_id=thread_id,
        issue_key=differs["issue_key"],
        decision="accept",
        decision_key="dk-drill-520",
        expected_revision=0,
        candidate_id=CANDIDATE_520,
        reason="小号净重 520 g 三条证据一致，确认。",
    )
    assert first.status_code == 200, first.body
    assert first.body["applied"] is True
    duplicate = decide(
        review,
        workflow,
        thread_id=thread_id,
        issue_key=differs["issue_key"],
        decision="accept",
        decision_key="dk-drill-520",
        expected_revision=0,
        candidate_id=CANDIDATE_520,
        reason="小号净重 520 g 三条证据一致，确认。",
    )
    assert duplicate.status_code == 200, duplicate.body
    assert duplicate.body["replayed"] is True
    assert duplicate.body["revision"] == first.body["revision"]
    assert len(review.list_facts(SCOPE_ID, PRODUCT_ID)) == 1
    assert len(review.list_decisions(SCOPE_ID, PRODUCT_ID)) == 1

    _revision, decision_id = clear_blocking(
        review, workflow, snapshot, revision=int(first.body["revision"])
    )
    enqueued: list[dict[str, Any]] = []
    continued = resume(
        restarted,
        workflow,
        review,
        thread_id=thread_id,
        decision_id=decision_id,
        resume_key="rk-drill-duplicate",
        enqueue=lambda row: enqueued.append(row),
    )
    assert continued.status_code == 200, continued.body
    assert continued.body["resumed"] is True
    assert len(enqueued) == 1, "重复确认只允许一次有效继续"
    assert len(restarted.list_requests(SCOPE_ID, PRODUCT_ID, TASK_ID)) == 1
    kinds = [item["kind"] for item in restarted.list_events(SCOPE_ID, PRODUCT_ID, TASK_ID)]
    assert kinds == [
        human_resume.EVENT_WAIT_ENTERED,
        human_resume.EVENT_LEASE_RELEASED,
        human_resume.EVENT_RESUME_REQUESTED,
        human_resume.EVENT_RESUME_ENQUEUED,
    ]

    # --- 演练二：决定早到 → 先等待，检查点落库后一次继续 ---------------
    workflow, review, resume_memory, snapshot = _fresh_drill()
    thread_id = snapshot["thread_id"]
    _revision, decision_id = clear_blocking(review, workflow, snapshot, revision=0)

    early = resume(
        resume_memory,
        workflow,
        review,
        thread_id=thread_id,
        decision_id=decision_id,
        resume_key="rk-drill-early",
    )
    assert early.status_code == 409
    assert early.body["still_waiting"] is True
    assert resume_memory.list_requests(SCOPE_ID, PRODUCT_ID, TASK_ID) == []

    hold(resume_memory, workflow, thread_id=thread_id)
    restarted = _restarted(resume_memory)
    enqueued = []
    continued = resume(
        restarted,
        workflow,
        review,
        thread_id=thread_id,
        decision_id=decision_id,
        resume_key="rk-drill-early",
        enqueue=lambda row: enqueued.append(row),
    )
    assert continued.status_code == 200, continued.body
    assert continued.body["resumed"] is True
    assert len(enqueued) == 1
    replayed = resume(
        restarted,
        workflow,
        review,
        thread_id=thread_id,
        decision_id=decision_id,
        resume_key="rk-drill-early",
        enqueue=lambda row: enqueued.append(row),
    )
    assert replayed.status_code == 200, replayed.body
    assert replayed.body["replayed"] is True
    assert len(enqueued) == 1, "重放不得产生第二次继续"

    # --- 演练三：更新资料后恢复 → 明确拒绝并提示重新核实 ---------------
    workflow, review, resume_memory, snapshot = _fresh_drill()
    thread_id = snapshot["thread_id"]
    hold(resume_memory, workflow, thread_id=thread_id)
    differs = issue_by_code(snapshot, "SCOPE_DIFFERS")
    confirmed = decide(
        review,
        workflow,
        thread_id=thread_id,
        issue_key=differs["issue_key"],
        decision="accept",
        decision_key="dk-drill-520-stop",
        expected_revision=0,
        candidate_id=CANDIDATE_520,
        reason="小号净重 520 g 三条证据一致，确认。",
    )
    assert confirmed.status_code == 200, confirmed.body
    fact_id = confirmed.body["fact"]["fact_id"]
    _revision, decision_id = clear_blocking(
        review, workflow, snapshot, revision=int(confirmed.body["revision"])
    )
    restarted = _restarted(resume_memory)

    stopped = resume(
        restarted,
        workflow,
        review,
        thread_id=thread_id,
        decision_id=decision_id,
        resume_key="rk-drill-new-material",
        current_input_version="sha256:updated-materials",
    )
    assert stopped.status_code == 409
    assert stopped.body["code"] == human_resume.INPUT_CHANGED_STOP_CODE
    assert stopped.body["rejected"] is True
    assert stopped.body["resumed"] is False
    assert stopped.body["recheck_required"] is True
    assert stopped.body["overwrites_human_results"] is False
    assert stopped.body["wait"]["status"] == human_resume.WAIT_STOPPED

    facts = {row["fact_id"]: row for row in review.list_facts(SCOPE_ID, PRODUCT_ID)}
    assert facts[fact_id]["value"] == "520", "人工已确认的取值不得被覆盖"
    assert facts[fact_id]["confirmed"] is True
    assert facts[fact_id]["needs_recheck"] is False

    kinds = [item["kind"] for item in restarted.list_events(SCOPE_ID, PRODUCT_ID, TASK_ID)]
    assert human_resume.EVENT_WAIT_ENTERED in kinds
    assert human_resume.EVENT_LEASE_RELEASED in kinds
    assert human_resume.EVENT_PATH_STOPPED in kinds
    assert human_resume.EVENT_RESUME_REJECTED in kinds
    # 历史只追加：读两次不改变行数。
    assert len(restarted.list_events(SCOPE_ID, PRODUCT_ID, TASK_ID)) == len(kinds)


def test_history_is_complete_and_append_only(
    resume_store: Any, workflow_store: Any, review_store: Any
) -> None:
    """只读历史接口返回全部等待、请求与事件，不推进任何状态。"""
    snapshot = seed_workflow(workflow_store)
    thread_id = snapshot["thread_id"]
    register(review_store, workflow_store, thread_id)
    hold(resume_store, workflow_store, thread_id=thread_id)
    _revision, decision_id = clear_blocking(
        review_store, workflow_store, snapshot, revision=0
    )
    resume(
        resume_store,
        workflow_store,
        review_store,
        thread_id=thread_id,
        decision_id=decision_id,
        resume_key="rk-history",
    )

    writes_before = len(resume_store.writes)
    state = human_resume.read_resume_state(
        scope_id=SCOPE_ID, product_id=PRODUCT_ID, task_id=TASK_ID, store=resume_store
    )
    assert len(resume_store.writes) == writes_before, "只读接口不得写入"
    assert state["waits"] and state["waits"][0]["status"] == human_resume.WAIT_RESUMED
    assert state["requests"] and state["requests"][0]["status"] == human_resume.REQ_ENQUEUED
    assert state["history_truncated"] is False
    assert [item["kind"] for item in state["history"]] == [
        human_resume.EVENT_WAIT_ENTERED,
        human_resume.EVENT_LEASE_RELEASED,
        human_resume.EVENT_RESUME_REQUESTED,
        human_resume.EVENT_RESUME_ENQUEUED,
    ]
    assert not (keys_of(state) & set(FORBIDDEN_KEYS))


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
            "registration_basis": "devflow 验收：恢复协调夹具",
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
    product = create_product(
        admin, "devflow-resume-backpack", "devflow-resume-product", f"{key}-product"
    )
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


def http_clear_blocking(
    admin: Admin, product_id: str, snapshot: dict[str, Any], *, revision: int, key: str
) -> tuple[int, str]:
    blocking = issue_by_code(snapshot, "CLAIM_SEMANTIC_DIFFERENCE")
    response = admin.post(
        DECISIONS_PATH.format(product_id=product_id),
        {
            "thread_id": snapshot["thread_id"],
            "issue_key": blocking["issue_key"],
            "decision": "recheck",
            "recheck_passed": True,
            "reason": "复查通过：防水声明已从正文移除。",
            "expected_revision": revision,
        },
        key,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["counts"]["blocking_open"] == 0
    return int(body["revision"]), str(body["decision_id"])


def test_http_wait_resume_and_history(resume_admin: Admin) -> None:
    product_id, image_id, asset_ids = http_setup(resume_admin, "http-r")
    snapshot = run_http_workflow(
        resume_admin, product_id, image_id, asset_ids, "http-r-run"
    )
    thread_id = snapshot["thread_id"]
    checkpoint_id = last_checkpoint_id(understanding_workflow._resolve_store(), thread_id)

    opened = resume_admin.post(
        SESSIONS_PATH.format(product_id=product_id),
        {"thread_id": thread_id},
        "http-r-session",
    )
    assert opened.status_code == 200, opened.text

    waited = resume_admin.post(
        WAITS_PATH.format(product_id=product_id),
        {
            "task_id": TASK_ID,
            "thread_id": thread_id,
            "checkpoint_id": checkpoint_id,
            "waiting_reason": "三条重量证据待审，等待人工核实。",
            "lease_owner": "worker-1",
        },
        "http-r-wait",
    )
    assert waited.status_code == 200, waited.text
    assert waited.json()["wait"]["lease_owner"] is None
    assert waited.json()["wait"]["slot_released"] is True
    assert waited.json()["rerun"] is False

    # 重放同一请求：HTTP 幂等记录直接返回原结果，不再写第二次。
    replayed = resume_admin.post(
        WAITS_PATH.format(product_id=product_id),
        {
            "task_id": TASK_ID,
            "thread_id": thread_id,
            "checkpoint_id": checkpoint_id,
            "waiting_reason": "三条重量证据待审，等待人工核实。",
            "lease_owner": "worker-1",
        },
        "http-r-wait",
    )
    assert replayed.status_code == 200, replayed.text
    assert replayed.json()["wait"]["wait_id"] == waited.json()["wait"]["wait_id"]

    _revision, decision_id = http_clear_blocking(
        resume_admin, product_id, snapshot, revision=0, key="http-r-clear"
    )

    still = resume_admin.post(
        HUMAN_RESUME_PATH.format(product_id=product_id),
        {"task_id": TASK_ID, "thread_id": thread_id, "decision_id": "dcn-missing"},
        "http-r-still",
    )
    assert still.status_code == 200, still.text
    assert still.json()["still_waiting"] is True

    resumed = resume_admin.post(
        HUMAN_RESUME_PATH.format(product_id=product_id),
        {"task_id": TASK_ID, "thread_id": thread_id, "decision_id": decision_id},
        "http-r-resume",
    )
    assert resumed.status_code == 200, resumed.text
    body = resumed.json()
    assert body["resumed"] is True
    assert body["wait"]["status"] == human_resume.WAIT_RESUMED
    assert body["guarantees"]["machine_may_confirm"] is False
    assert not (keys_of(body) & set(FORBIDDEN_KEYS))

    state = resume_admin.get(
        HUMAN_RESUME_PATH.format(product_id=product_id), {"task_id": TASK_ID}
    )
    assert state.status_code == 200, state.text
    assert state.json()["requests"][0]["status"] == human_resume.REQ_ENQUEUED
    assert state.json()["history_truncated"] is False


def test_http_auth_csrf_and_validation(resume_admin: Admin) -> None:
    product_id, image_id, asset_ids = http_setup(resume_admin, "http-v")
    snapshot = run_http_workflow(
        resume_admin, product_id, image_id, asset_ids, "http-v-run"
    )
    thread_id = snapshot["thread_id"]
    path = HUMAN_RESUME_PATH.format(product_id=product_id)
    body = {"task_id": TASK_ID, "thread_id": thread_id, "decision_id": "dcn-1"}

    anonymous = TestClient(main.app)
    unauthenticated = anonymous.post(path, json=body, headers={"Origin": ALLOWED_ORIGIN})
    assert unauthenticated.status_code == 401

    missing_key = resume_admin.post(path, body, None)
    assert missing_key.status_code == 400

    no_csrf = resume_admin.client.post(
        path,
        json=body,
        headers={
            "Origin": ALLOWED_ORIGIN,
            main.IDEMPOTENCY_HEADER_NAME: "http-v-nocsrf",
        },
    )
    assert no_csrf.status_code == 403

    bad_origin = resume_admin.client.post(
        path,
        json=body,
        headers={
            "Origin": "http://evil.example",
            main.CSRF_HEADER_NAME: resume_admin.csrf,
            main.IDEMPOTENCY_HEADER_NAME: "http-v-origin",
        },
    )
    assert bad_origin.status_code == 403

    missing_fields = resume_admin.post(path, {"task_id": TASK_ID}, "http-v-missing")
    assert missing_fields.status_code == 422

    wait_path = WAITS_PATH.format(product_id=product_id)
    missing_wait = resume_admin.post(
        wait_path, {"task_id": TASK_ID}, "http-v-wait-missing"
    )
    assert missing_wait.status_code == 422


def test_store_error_becomes_503(
    resume_admin: Admin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """存储不可用必须转成 503，不能漏成 500。"""

    class BrokenStore(human_resume.ResumeStore):
        def find_wait(self, scope_id, task_id, thread_id, input_generation):
            raise human_resume.ResumeStoreError("broken")

        def list_waits(self, scope_id, product_id=None, task_id=None):
            raise human_resume.ResumeStoreError("broken")

        def find_request(self, scope_id, resume_key):
            raise human_resume.ResumeStoreError("broken")

        def find_request_by_decision(self, scope_id, task_id, thread_id, decision_id):
            raise human_resume.ResumeStoreError("broken")

        def list_requests(self, scope_id, product_id=None, task_id=None):
            raise human_resume.ResumeStoreError("broken")

        def list_events(self, scope_id, product_id=None, task_id=None):
            raise human_resume.ResumeStoreError("broken")

        def commit(self, bundle):
            raise human_resume.ResumeStoreError("broken")

    monkeypatch.setattr(human_resume, "_STORE", BrokenStore())
    response = resume_admin.get(HUMAN_RESUME_PATH.format(product_id="prd-any"))
    assert response.status_code == 503
