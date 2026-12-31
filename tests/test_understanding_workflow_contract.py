"""#21 按款执行可恢复的商品理解工作流的接口契约测试（不需要 Docker）。

用内存替身替换会话、工作台、商品、SKU、图片与任务存储；检查点存储使用模块自带的
内存替身（PostgreSQL 实现与之逐条对应，真实迁移未在本机执行）。三个节点分别复用
#16 / #18 / #19 的真实实现，全部候选与语义判断只来自内置回放，不联网、不调用付费模型。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.main as main
import app.tasks as tasks_module
from app import conflict_analysis, extractions, understanding_workflow
from app.understanding_workflow import (
    ATTEMPT_EVIDENCE_GAP,
    ATTEMPT_TECHNICAL,
    ATTEMPT_UNKNOWN,
    NODE_ANALYZE,
    NODE_EXTRACT,
    NODE_NORMALIZE,
    NODES,
    NodeContext,
    NodeResult,
    ReplayNodeRunner,
)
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

WORKFLOW_PATH = "/api/v1/products/{product_id}/understanding-workflow"
DETAIL_PATH = WORKFLOW_PATH + "/{thread_id}"
PRODUCTS_PATH = "/api/v1/products"

COMPLETE_SAMPLE_ID = "devflow-conflict-complete"
SAMESCOPE_SAMPLE_ID = "devflow-conflict-samescope"
MISSING_SAMPLE_ID = "devflow-conflict-missing"
BLURRY_SAMPLE_ID = "devflow-conflict-blurry"

TEMPLATE_VERSION = conflict_analysis.FIXTURE_TEMPLATE_VERSION
OUTPUT_CONTRACT_VERSION = conflict_analysis.FIXTURE_OUTPUT_CONTRACT_VERSION

SCOPE_ID = "scope-understanding"
PRODUCT_ID = "prd-understanding"
TASK_ID = "tsk-0001"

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
    """补上只读商品列表：工作流不得创建或修改任何正式商品。"""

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
    """内存任务存储：工作流不得创建或修改任何任务。"""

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


class SimulatedProcessDeath(BaseException):
    """模拟进程在调用中途被杀：不属于 Exception，执行器不得吞掉。"""


class CrashingRunner:
    """在指定节点上模拟进程中断；检查点停在 RUNNING。"""

    def __init__(self, inner: Any, crash_node: str) -> None:
        self.inner = inner
        self.crash_node = crash_node
        self.calls: list[str] = []

    def run(self, node: str, ctx: NodeContext) -> NodeResult:
        self.calls.append(node)
        if node == self.crash_node:
            raise SimulatedProcessDeath(node)
        return self.inner.run(node, ctx)


class FlakyRunner:
    """在指定节点上返回固定次数的技术失败。"""

    def __init__(self, inner: Any, node: str, failures: int) -> None:
        self.inner = inner
        self.node = node
        self.remaining = failures
        self.calls: list[str] = []

    def run(self, node: str, ctx: NodeContext) -> NodeResult:
        self.calls.append(node)
        if node == self.node and self.remaining > 0:
            self.remaining -= 1
            return NodeResult(
                status=ATTEMPT_TECHNICAL,
                code="RATE_LIMITED",
                message="模拟 429",
                request_id=f"req-flaky-{ctx.attempt}",
                usage_known=True,
                detail="模拟 429",
            )
        return self.inner.run(node, ctx)


class SupersedingRunner:
    """在指定节点执行期间，另一条路径推进了输入代次；本次结果属于迟到响应。"""

    def __init__(self, inner: Any, store: Any, node: str, generation: int) -> None:
        self.inner = inner
        self.store = store
        self.node = node
        self.generation = generation
        self.triggered = False

    def run(self, node: str, ctx: NodeContext) -> NodeResult:
        if node == self.node and not self.triggered:
            self.triggered = True
            self.store.ensure_thread(
                {
                    "thread_id": understanding_workflow._thread_id(
                        ctx.task_id, self.generation
                    ),
                    "scope_id": ctx.scope_id,
                    "product_id": ctx.product_id,
                    "task_id": ctx.task_id,
                    "input_generation": self.generation,
                    "input_revision": ctx.input_generation + 1,
                    "input_version": ctx.input_version,
                    "mode": "replay",
                    "status": "PENDING",
                    "current_node": None,
                    "next_node": NODES[0],
                    "trace_id": "trc-newer",
                }
            )
        return self.inner.run(node, ctx)


class CleanAnalyzeRunner:
    """分析节点不产出任何问题：用于覆盖「无阻断问题」的完成路径。"""

    def __init__(self, inner: Any) -> None:
        self.inner = inner

    def run(self, node: str, ctx: NodeContext) -> NodeResult:
        result = self.inner.run(node, ctx)
        if node != NODE_ANALYZE or result.status != "SUCCEEDED":
            return result
        return NodeResult(
            status=result.status,
            artifact=result.artifact,
            request_id=result.request_id,
            issues=[],
        )


@pytest.fixture()
def store() -> Any:
    memory = understanding_workflow.InMemoryWorkflowStore()
    understanding_workflow.bind_store(memory)
    try:
        yield memory
    finally:
        understanding_workflow.bind_store(None)


@pytest.fixture()
def calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr(extractions, "record_call", recorded.append)
    return recorded


@pytest.fixture()
def workflow_admin(
    admin: Admin,  # noqa: F811
    fake_products: FakeProducts,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    store: Any,  # noqa: F811
    calls: list[dict[str, Any]],  # noqa: F811
) -> Admin:
    monkeypatch.setattr(main, "products", ListableProducts())
    monkeypatch.setattr(main, "tasks", FakeTasks())
    return admin


# --- 直接调用执行器 -----------------------------------------------------


def run_direct(
    store: Any,
    *,
    sample_id: str = SAMESCOPE_SAMPLE_ID,
    image_id: str | None = None,
    task_id: str = TASK_ID,
    generation: int = 1,
    revision: int = 1,
    runner: Any | None = None,
    materials: list[Any] | None = None,
    active_skus: list[Any] | None = None,
    product_id: str = PRODUCT_ID,
    scope_id: str = SCOPE_ID,
):
    return understanding_workflow.run_workflow(
        scope_id=scope_id,
        product_id=product_id,
        task_id=task_id,
        input_generation=generation,
        input_revision=revision,
        materials=list(
            materials
            if materials is not None
            else conflict_analysis.fixture_materials(sample_id)
        ),
        image_id=image_id,
        active_skus=list(active_skus if active_skus is not None else DEFAULT_SKUS),
        sample_id=sample_id,
        template_version=TEMPLATE_VERSION,
        output_contract_version=OUTPUT_CONTRACT_VERSION,
        store=store,
        runner=runner,
        record_call=lambda row: None,
    )


def node_view(body: dict[str, Any], node: str) -> dict[str, Any]:
    hits = [item for item in body["nodes"] if item["node"] == node]
    assert hits, f"未找到节点 {node}"
    return hits[0]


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


# --- HTTP 助手 ----------------------------------------------------------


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
            # 销售选项名固定为 Color / Size；资料里的中文取值按值匹配。
            "options": [
                {"name": "Color", "value": color},
                {"name": "Size", "value": size},
            ],
            "registration_basis": "devflow 验收：理解工作流夹具",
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


def workflow_body(
    asset_ids: list[str],
    *,
    sample_id: str = SAMESCOPE_SAMPLE_ID,
    image_id: str | None = None,
    task_id: str = TASK_ID,
    generation: int = 1,
    revision: int = 1,
) -> dict[str, Any]:
    return {
        "asset_ids": asset_ids,
        "image_id": image_id,
        "sample_id": sample_id,
        "template_version": TEMPLATE_VERSION,
        "output_contract_version": OUTPUT_CONTRACT_VERSION,
        "task_id": task_id,
        "input_generation": generation,
        "input_revision": revision,
    }


def setup(admin: Admin, key: str = "idem") -> tuple[str, str, list[str]]:
    product = create_product(
        admin, "devflow-understanding-backpack", "devflow-understanding-product", f"{key}-product"
    )
    product_id = product["product_id"]
    create_sku_with_options(admin, product_id, "黑色", "小号", f"{key}-sku-small")
    create_sku_with_options(admin, product_id, "黑色", "大号", f"{key}-sku-large")
    image_id = attach_size_chart(admin, product_id, f"{key}-size-chart")
    asset_ids = upload_sample_materials(admin, SAMESCOPE_SAMPLE_ID, f"{key}-material")
    return product_id, image_id, asset_ids


# --- 路由与迁移 ---------------------------------------------------------


def test_route_is_registered() -> None:
    paths = main.app.openapi()["paths"]
    assert WORKFLOW_PATH.format(product_id="{product_id}") in paths
    assert DETAIL_PATH.format(product_id="{product_id}", thread_id="{thread_id}") in paths


def test_migration_matches_module_schema() -> None:
    """迁移与模块按需补建语句必须覆盖同一组表，避免应用先建表后迁移漂移。"""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "apps"
        / "api"
        / "migrations"
        / "versions"
        / "0021_understanding_workflow.py"
    )
    spec = importlib.util.spec_from_file_location("m0021", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def tables(statements: tuple[str, ...]) -> set[str]:
        found: set[str] = set()
        for statement in statements:
            for name in (
                "understanding_threads",
                "understanding_checkpoints",
                "understanding_issues",
                "understanding_effects",
            ):
                if f"CREATE TABLE IF NOT EXISTS {name}" in statement:
                    found.add(name)
        return found

    expected = {
        "understanding_threads",
        "understanding_checkpoints",
        "understanding_issues",
        "understanding_effects",
    }
    assert tables(module.UPGRADE_STATEMENTS) == expected
    assert tables(understanding_workflow.SCHEMA_STATEMENTS) == expected
    assert module.down_revision == "0020_reimport_diff"


def test_postgres_row_mappers_match_the_select_columns() -> None:
    """PostgreSQL 路径本机跑不了：至少钉住行映射与 SELECT 列顺序一致。"""
    now = datetime.now(timezone.utc)
    columns = {
        "thread": understanding_workflow._THREAD_COLUMNS,
        "checkpoint": understanding_workflow._CHECKPOINT_COLUMNS,
        "issue": understanding_workflow._ISSUE_COLUMNS,
        "effect": understanding_workflow._EFFECT_COLUMNS,
    }
    assert len(columns["thread"].split(", ")) == 17
    assert len(columns["checkpoint"].split(", ")) == 17
    assert len(columns["issue"].split(", ")) == 13
    assert len(columns["effect"].split(", ")) == 10

    thread = understanding_workflow._thread_row(
        (
            "uwf-1", "scope", "prd", "tsk", 1, 2, "ver", "replay", "PENDING",
            None, NODE_EXTRACT, "trc", None, None, None, now, now,
        )
    )
    assert thread["thread_id"] == "uwf-1"
    assert thread["input_generation"] == 1
    assert thread["next_node"] == NODE_EXTRACT

    checkpoint = understanding_workflow._checkpoint_row(
        (
            "ckpt-1", "uwf-1", NODE_EXTRACT, 1, "replay", "ver", "trc",
            "SUCCEEDED", None, "initial", '{"a": 1}', None, None, None,
            "req-1", now, now,
        )
    )
    assert checkpoint["artifact"] == {"a": 1}
    assert checkpoint["attempt"] == 1
    assert checkpoint["budget_owner"] == "initial"

    issue = understanding_workflow._issue_db_row(
        (
            "uwf-1", "key", "scope", "prd", "iss-1", "FACT_SCOPE",
            "material_gap", "blocking", True, "OPEN", False, '{"code": "X"}', now,
        )
    )
    assert issue["payload"] == {"code": "X"}
    assert issue["confirmed"] is False
    assert issue["blocking"] is True

    effect = understanding_workflow._effect_row(
        (
            "eff-1", "uwf-1", f"{NODE_EXTRACT}:model_call:1", NODE_EXTRACT,
            "model_call", "UNKNOWN", "req-1", True, "detail", now,
        )
    )
    assert effect["may_have_been_billed"] is True
    assert effect["status"] == "UNKNOWN"


# --- 检查点、稳定线程与尝试留痕 ----------------------------------------


def test_run_persists_thread_checkpoints_and_every_attempt(store: Any, calls: Any) -> None:
    outcome = run_direct(store)
    assert outcome.status_code == 200, outcome.body
    body = outcome.body

    assert body["thread_id"] == understanding_workflow._thread_id(TASK_ID, 1)
    assert body["task_id"] == TASK_ID
    assert body["input_generation"] == 1
    assert body["mode"] == "replay"
    assert body["input_version"]

    # 每次尝试都保留模式、输入版本、节点、Trace 与已完成产物。
    for node in NODES:
        view = node_view(body, node)
        assert view["committed"] is True
        assert view["attempt_count"] == 1
        assert view["input_version"] == body["input_version"]
        assert view["trace_id"]

    attempts = body["attempts"]
    assert len(attempts) == 3
    for attempt in attempts:
        assert attempt["mode"] == "replay"
        assert attempt["input_version"] == body["input_version"]
        assert attempt["node"] in NODES
        assert attempt["trace_id"]
        assert attempt["checkpoint_id"]
        assert attempt["request_id"]

    # 已完成产物确实落在检查点里，重启时可直接读取。
    committed = store.committed(body["thread_id"], NODE_ANALYZE)
    assert committed is not None
    assert committed["artifact"]["issues"]


def test_thread_is_stable_for_the_same_task_and_generation(store: Any) -> None:
    first = run_direct(store)
    second = run_direct(store)
    assert first.body["thread_id"] == second.body["thread_id"]
    assert second.body["input_version"] == first.body["input_version"]


def test_repeated_run_only_fills_unfinished_work(store: Any) -> None:
    first = run_direct(store)
    thread_id = first.body["thread_id"]
    effects_before = len(store.list_effects(thread_id))
    attempts_before = len(store.list_checkpoints(thread_id))

    second = run_direct(store)
    assert second.status_code == 200
    # 已完成节点不重跑：尝试与副作用都不增加。
    assert len(store.list_checkpoints(thread_id)) == attempts_before
    assert len(store.list_effects(thread_id)) == effects_before
    for node in NODES:
        assert node_view(second.body, node)["attempt_count"] == 1


def test_restart_after_interruption_resumes_and_keeps_unknown_call(store: Any) -> None:
    crashing = CrashingRunner(ReplayNodeRunner(), NODE_NORMALIZE)
    with pytest.raises(SimulatedProcessDeath):
        run_direct(store, runner=crashing)

    thread_id = understanding_workflow._thread_id(TASK_ID, 1)
    running = [
        row for row in store.list_checkpoints(thread_id) if row["status"] == "RUNNING"
    ]
    assert len(running) == 1 and running[0]["node"] == NODE_NORMALIZE

    resumed = run_direct(store)
    assert resumed.status_code == 200, resumed.body

    # 提取节点不重跑；中断的尝试被标记为结果未知。
    assert node_view(resumed.body, NODE_EXTRACT)["attempt_count"] == 1
    assert node_view(resumed.body, NODE_NORMALIZE)["attempt_count"] == 2
    unknown = [
        row
        for row in store.list_checkpoints(thread_id)
        if row["status"] == ATTEMPT_UNKNOWN
    ]
    assert len(unknown) == 1
    assert unknown[0]["failure_category"] == "unknown_request"

    # 未知请求保留诊断，且不宣称只计费一次。
    assert resumed.body["billing"]["unknown_calls"] == 1
    assert resumed.body["billing"]["claims_single_billing"] is False
    assert resumed.body["guarantees"]["claims_single_billing"] is False
    unknown_effects = [
        effect
        for effect in store.list_effects(thread_id)
        if effect["status"] == "UNKNOWN"
    ]
    assert unknown_effects and unknown_effects[0]["may_have_been_billed"] is True


# --- 缺图与证据缺口 -----------------------------------------------------


def test_missing_image_uses_existing_evidence_then_waits(store: Any) -> None:
    assert conflict_analysis.fixture_requires_image(COMPLETE_SAMPLE_ID) is True
    outcome = run_direct(store, sample_id=COMPLETE_SAMPLE_ID, image_id=None)
    assert outcome.status_code == 200, outcome.body
    body = outcome.body

    # 缺图时按现有证据处理：文本提取照常完成并提交。
    assert node_view(body, NODE_EXTRACT)["committed"] is True
    assert body["text_candidates"]

    # 关键证据不足：先幂等保存问题，再进入等待；不重试、不循环猜测。
    assert body["status"] == "WAITING_HUMAN"
    assert node_view(body, NODE_NORMALIZE)["attempt_count"] == 1
    assert node_view(body, NODE_NORMALIZE)["status"] == ATTEMPT_EVIDENCE_GAP
    gap = [issue for issue in body["issues"] if issue["category"] == "material_gap"]
    assert gap and gap[0]["blocking"] is True
    assert gap[0]["confirmed"] is False
    assert gap[0]["status"] == "OPEN"

    # 证据缺口不计入技术失败次数。
    assert body["retry_budget"]["technical"]["used"] == 0
    assert body["retry_budget"]["evidence_gap_consumes_budget"] is False


def test_evidence_gap_issues_are_idempotent(store: Any) -> None:
    first = run_direct(store, sample_id=COMPLETE_SAMPLE_ID, image_id=None)
    thread_id = first.body["thread_id"]
    issues_before = len(store.list_issues(thread_id))
    attempts_before = len(store.list_checkpoints(thread_id))

    second = run_direct(store, sample_id=COMPLETE_SAMPLE_ID, image_id=None)
    assert second.status_code == 200
    # 同一代次重复执行：问题不重复开，也不重跑缺口节点。
    assert len(store.list_issues(thread_id)) == issues_before
    assert len(store.list_checkpoints(thread_id)) == attempts_before
    assert second.body["status"] == "WAITING_HUMAN"


def test_no_image_sample_still_completes_all_nodes(store: Any) -> None:
    assert conflict_analysis.fixture_requires_image(SAMESCOPE_SAMPLE_ID) is False
    outcome = run_direct(store, sample_id=SAMESCOPE_SAMPLE_ID, image_id=None)
    assert outcome.status_code == 200
    for node in NODES:
        assert node_view(outcome.body, node)["committed"] is True


# --- 输入代次与迟到结果 -------------------------------------------------


def test_late_result_does_not_overwrite_new_generation(store: Any) -> None:
    thread_one = understanding_workflow._thread_id(TASK_ID, 1)
    thread_two = understanding_workflow._thread_id(TASK_ID, 2)
    assert thread_one != thread_two

    runner = SupersedingRunner(ReplayNodeRunner(), store, NODE_NORMALIZE, 2)
    outcome = run_direct(store, runner=runner)
    assert outcome.status_code == 409
    assert outcome.body["code"] == "RESULT_SUPERSEDED"

    # 迟到结果只进诊断：旧线程没有提交规范化产物，也不再推进。
    assert store.committed(thread_one, NODE_NORMALIZE) is None
    assert store.get_thread(thread_one)["status"] == "SUPERSEDED"
    discarded = [
        row
        for row in store.list_checkpoints(thread_one)
        if row["status"] == "DISCARDED_STALE"
    ]
    assert discarded and discarded[0]["failure_category"] == "stale_input"
    late = [
        effect
        for effect in store.list_effects(thread_one)
        if effect["kind"] == "late_result"
    ]
    assert late and late[0]["status"] == "STALE_DISCARDED"

    # 新代次使用新线程，其结果不被旧结果覆盖。
    newer = run_direct(store, generation=2, revision=2)
    assert newer.status_code == 200, newer.body
    assert newer.body["thread_id"] == thread_two
    assert store.committed(thread_two, NODE_NORMALIZE) is not None
    assert store.get_thread(thread_one)["status"] == "SUPERSEDED"


def test_new_generation_uses_a_new_thread(store: Any) -> None:
    first = run_direct(store, generation=1)
    second = run_direct(store, generation=2, revision=2)
    assert first.body["thread_id"] != second.body["thread_id"]
    assert store.get_thread(first.body["thread_id"])["status"] == "SUPERSEDED"
    assert second.body["input_generation"] == 2


def test_same_generation_with_changed_input_is_rejected(store: Any) -> None:
    first = run_direct(store, sample_id=SAMESCOPE_SAMPLE_ID)
    assert first.status_code == 200
    other = conflict_analysis.fixture_materials(MISSING_SAMPLE_ID)
    second = run_direct(store, sample_id=MISSING_SAMPLE_ID, materials=list(other))
    assert second.status_code == 409
    assert second.body["code"] == "INPUT_VERSION_CHANGED"


# --- 重试预算 -----------------------------------------------------------


def test_sdk_and_worker_share_one_retry_budget(store: Any) -> None:
    flaky = FlakyRunner(ReplayNodeRunner(), NODE_NORMALIZE, failures=3)

    first = run_direct(store, runner=flaky)
    assert first.status_code == 200
    # SDK 在本次运行内立即重试一次，其余预算留给 Worker。
    assert first.body["retry_budget"]["technical"]["used"] == 2
    assert first.body["retry_budget"]["consumed_by"]["sdk"] == 1
    assert first.body["status"] == "PENDING"
    assert first.body["next_node"] == NODE_NORMALIZE

    second = run_direct(store, runner=flaky)
    assert second.status_code == 200
    budget = second.body["retry_budget"]
    # 共用总预算：技术失败合计 3 次即耗尽，不会因 SDK × Worker 相乘。
    assert budget["technical"]["used"] == understanding_workflow.TECHNICAL_ATTEMPT_LIMIT
    assert budget["technical"]["remaining"] == 0
    assert budget["consumed_by"]["sdk"] == 1
    assert budget["consumed_by"]["worker"] == 1
    assert budget["shared_across"] == ["sdk", "worker"]
    assert second.body["status"] == "FAILED"
    assert second.body["failure_category"] == "technical"

    # 预算耗尽后不再重跑同一节点。
    attempts = len(store.list_checkpoints(second.body["thread_id"]))
    third = run_direct(store, runner=flaky)
    assert len(store.list_checkpoints(third.body["thread_id"])) == attempts


def test_technical_failure_is_listed_separately_from_evidence_gap(store: Any) -> None:
    flaky = FlakyRunner(ReplayNodeRunner(), NODE_EXTRACT, failures=1)
    outcome = run_direct(store, runner=flaky)
    assert outcome.status_code == 200
    failure = node_view(outcome.body, NODE_EXTRACT)["failure"]
    assert failure is not None
    assert failure["category"] == "technical"
    assert failure["code"] == "RATE_LIMITED"
    # 技术失败单列：不消耗问题账本，也不产生任何证据缺口问题。
    assert outcome.body["retry_budget"]["technical"]["used"] == 1
    assert outcome.body["retry_budget"]["schema"]["used"] == 0
    assert not [
        issue for issue in outcome.body["issues"] if issue.get("node") == NODE_EXTRACT
    ]
    assert not [
        issue for issue in outcome.body["issues"] if issue["category"] == "material_gap"
    ]


# --- 不确认、不获批 -----------------------------------------------------


def test_blocking_issues_move_the_thread_to_waiting_human(store: Any) -> None:
    outcome = run_direct(store, sample_id=SAMESCOPE_SAMPLE_ID)
    body = outcome.body
    assert body["blocking_count"] > 0
    assert body["status"] == "WAITING_HUMAN"
    assert body["needs_more_material"] is True
    assert body["waiting_reason"]


def test_completed_run_never_confirms_facts_or_approves_listing(store: Any) -> None:
    outcome = run_direct(store, runner=CleanAnalyzeRunner(ReplayNodeRunner()))
    body = outcome.body
    assert body["status"] == "SUCCEEDED"
    assert body["confirmed"] is False
    guarantees = body["guarantees"]
    assert guarantees["auto_confirm"] is False
    assert guarantees["facts_confirmed"] is False
    assert guarantees["listing_approved"] is False
    assert guarantees["approved_for_export"] is False
    assert guarantees["claims_single_billing"] is False
    assert guarantees["scope_expansion"] == "none"
    for issue in body["issues"]:
        assert issue["confirmed"] is False
        assert issue["status"] == "OPEN"
    for candidate in body["candidates"]:
        assert candidate.get("confirmed", False) is False


def test_candidates_and_issues_are_not_duplicated(store: Any) -> None:
    first = run_direct(store)
    thread_id = first.body["thread_id"]
    candidate_ids = [item["candidate_id"] for item in first.body["candidates"]]
    assert len(candidate_ids) == len(set(candidate_ids))
    issue_keys = [item["issue_key"] for item in first.body["issues"]]
    assert len(issue_keys) == len(set(issue_keys))

    second = run_direct(store)
    assert [item["candidate_id"] for item in second.body["candidates"]] == candidate_ids
    assert [item["issue_key"] for item in second.body["issues"]] == issue_keys


# --- HTTP 契约 ----------------------------------------------------------


def test_http_run_and_detail(workflow_admin: Admin) -> None:
    product_id, _image_id, asset_ids = setup(workflow_admin)
    response = workflow_admin.post(
        WORKFLOW_PATH.format(product_id=product_id),
        workflow_body(asset_ids),
        "wf-run",
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["task_id"] == TASK_ID
    assert body["status"] in ("WAITING_HUMAN", "SUCCEEDED")
    assert body["confirmed"] is False
    assert body["guarantees"]["facts_confirmed"] is False
    assert body["guarantees"]["listing_approved"] is False
    assert not (keys_of(body) & set(FORBIDDEN_KEYS))

    detail = workflow_admin.get(
        DETAIL_PATH.format(product_id=product_id, thread_id=body["thread_id"])
    )
    assert detail.status_code == 200, detail.text
    snapshot = detail.json()
    assert snapshot["thread_id"] == body["thread_id"]
    assert len(snapshot["attempts"]) == 3
    # 详情可定位失败点：没有失败时为空，有失败时带节点与检查点标识。
    assert "failure_point" in snapshot


def test_http_detail_locates_the_failure_point(workflow_admin: Admin, store: Any) -> None:
    product_id, _image_id, asset_ids = setup(workflow_admin)
    # 先在同一商品、同一范围下制造一个耗尽预算的技术失败，再从详情读取失败点。
    flaky = FlakyRunner(ReplayNodeRunner(), NODE_EXTRACT, failures=3)
    first = run_direct(
        store,
        runner=flaky,
        product_id=product_id,
        scope_id=main.NORMAL_SCOPE_ID,
    )
    assert first.status_code == 200
    assert first.body["status"] == "PENDING"
    outcome = run_direct(
        store,
        runner=flaky,
        product_id=product_id,
        scope_id=main.NORMAL_SCOPE_ID,
    )
    assert outcome.status_code == 200
    assert outcome.body["status"] == "FAILED"
    thread_id = outcome.body["thread_id"]

    detail = workflow_admin.get(
        DETAIL_PATH.format(product_id=product_id, thread_id=thread_id)
    )
    assert detail.status_code == 200, detail.text
    snapshot = detail.json()
    point = snapshot["failure_point"]
    assert point is not None
    assert point["node"] == NODE_EXTRACT
    assert point["category"] == "technical"
    assert point["code"] == "RATE_LIMITED"
    assert point["checkpoint_id"]
    assert point["attempt"] >= 1
    # 详情同时保留每次尝试与重试预算，便于定位最早出错的步骤。
    assert len(snapshot["attempts"]) == snapshot["retry_budget"]["technical"]["used"]
    assert snapshot["retry_budget"]["technical"]["remaining"] == 0


def test_http_missing_image_waits_without_retrying(workflow_admin: Admin) -> None:
    product_id, _image_id, asset_ids = setup(workflow_admin)
    response = workflow_admin.post(
        WORKFLOW_PATH.format(product_id=product_id),
        workflow_body(asset_ids, sample_id=COMPLETE_SAMPLE_ID, image_id=None),
        "wf-no-image",
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "WAITING_HUMAN"
    assert body["retry_budget"]["technical"]["used"] == 0
    assert any(issue["category"] == "material_gap" for issue in body["issues"])


def test_http_idempotent_replay_and_conflict(workflow_admin: Admin) -> None:
    product_id, _image_id, asset_ids = setup(workflow_admin)
    first = workflow_admin.post(
        WORKFLOW_PATH.format(product_id=product_id), workflow_body(asset_ids), "wf-idem"
    )
    assert first.status_code == 200
    replay = workflow_admin.post(
        WORKFLOW_PATH.format(product_id=product_id), workflow_body(asset_ids), "wf-idem"
    )
    assert replay.status_code == 200
    assert replay.json()["thread_id"] == first.json()["thread_id"]

    conflict = workflow_admin.post(
        WORKFLOW_PATH.format(product_id=product_id),
        workflow_body(asset_ids, generation=2),
        "wf-idem",
    )
    assert conflict.status_code == 409


def test_http_auth_csrf_and_validation(workflow_admin: Admin) -> None:
    product_id, _image_id, asset_ids = setup(workflow_admin)
    path = WORKFLOW_PATH.format(product_id=product_id)

    anonymous = TestClient(main.app).post(
        path, json=workflow_body(asset_ids), headers={"Origin": ALLOWED_ORIGIN}
    )
    assert anonymous.status_code == 401

    no_key = workflow_admin.post(path, workflow_body(asset_ids), None)
    assert no_key.status_code == 400

    bad_csrf = workflow_admin.post(
        path,
        workflow_body(asset_ids),
        "wf-csrf",
        headers={main.CSRF_HEADER_NAME: "forged"},
    )
    assert bad_csrf.status_code == 403

    missing_task = workflow_admin.post(
        path, workflow_body(asset_ids, task_id=""), "wf-invalid"
    )
    assert missing_task.status_code == 422

    unknown_product = workflow_admin.post(
        WORKFLOW_PATH.format(product_id="prd-absent"),
        workflow_body(asset_ids),
        "wf-unknown",
    )
    assert unknown_product.status_code == 404


def test_http_detail_is_scoped_to_the_product(workflow_admin: Admin) -> None:
    product_id, _image_id, asset_ids = setup(workflow_admin)
    response = workflow_admin.post(
        WORKFLOW_PATH.format(product_id=product_id), workflow_body(asset_ids), "wf-scope"
    )
    assert response.status_code == 200
    thread_id = response.json()["thread_id"]

    other = create_product(
        workflow_admin, "devflow-other", "devflow-other-code", "wf-other-product"
    )
    detail = workflow_admin.get(
        DETAIL_PATH.format(product_id=other["product_id"], thread_id=thread_id)
    )
    assert detail.status_code == 404
