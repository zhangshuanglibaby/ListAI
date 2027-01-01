"""#24 按商品隔离批量执行与重试的接口契约测试（不需要 Docker）。

批次存储使用模块自带的内存替身（PostgreSQL 实现与之逐条对应，真实迁移未在本机执行）；
商品、任务与导入批次用最小替身，全部执行结果只来自本文件构造的回放，不联网、
不调用付费模型、不写任何文件。

本文件同时钉住六条边界：

- 提交前展示的**实际选择集合**是确定的：``select_all`` 与空选择直接拒绝，跨页勾选
  不会被扩大；提交时重算摘要，不一致即 ``SELECTION_CHANGED``；
- 同一来源再次提交**复用已有批次**，零写入、不重复启动；导入批次里已带任务标识的
  明细复用原任务，不新建第二个任务；
- 每款独立：等待人工的一款释放执行槽，不占并发预算，也不阻塞其他款；
- 重试只增加**被选中**失败款的尝试次数；证据缺口不是技术失败，不消耗重试预算；
- 取消只能来自显式入口；关闭浏览器、断开连接与请求结束都不会取消批次；
- 批次只协调执行顺序：不确认事实、不批准刊登、不导出、不下载。

验收演练（AC4）：A 待审、B 正常、C 技术失败的回放批次 —— B 独立完成、C 单独重试、
A 仍保留待审证据。
"""

from __future__ import annotations

import ast
import importlib.util
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

import app.main as main
import app.tasks as tasks_module
from app import batch_processing, evidence_review, products as products_module, workspace as workspace_module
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

PRODUCTS_PATH = "/api/v1/products"
BATCHES_PATH = "/api/v1/batches"
PLAN_PATH = BATCHES_PATH + "/plan"

SCOPE_ID = "normal"
DEMO_SCOPE_ID = "demo-batch"
DEMO_ID = "demo-batch"

PRODUCT_A = "prd-a"  # 待审
PRODUCT_B = "prd-b"  # 正常
PRODUCT_C = "prd-c"  # 技术失败
DEMO_PRODUCT = "prd-demo"

MODULE_PATH = Path(batch_processing.__file__).resolve()
MIGRATION_PATH = (
    MODULE_PATH.parents[1] / "migrations" / "versions" / "0029_batch_processing.py"
)

# 源码层面钉住：批次只协调执行顺序，不联网、不落文件、不碰任何业务决定模块。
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
    "evidence_review",
    "claim_review",
    "draft_csv",
    "verified_download",
    "listing_generation",
    "listing_prices",
    "listing_revisions",
    "local_preview",
    "extractions",
)


# --- 替身 ---------------------------------------------------------------


class RecordingDispatcher:
    """派发回调：记录每一次派发，并按（商品、尝试次数）给出稳定的任务标识。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_for: set[str] = set()

    def __call__(self, item: dict[str, Any]) -> str:
        self.calls.append(dict(item))
        if item["product_id"] in self.fail_for:
            raise RuntimeError("dispatch unavailable")
        return f"tsk-{item['product_id']}-{item['attempt']}"


class FakeTasks:
    """最小任务替身：只有批次派发与重置闸门用到的表面。"""

    TaskStoreError = tasks_module.TaskStoreError
    PROFILE_CHECK_OPERATION = tasks_module.PROFILE_CHECK_OPERATION

    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        self.active = False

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
                # 同一（批次、商品、尝试次数）重放：返回同一个任务，不产生第二个。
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
        return self.active


class FakeImportConfirm:
    """导入批次替身：按（批次、范围）给出明细。"""

    ConfirmStoreError = main.import_confirm.ConfirmStoreError

    def __init__(self, rows: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.rows = rows or {}

    def list_batch_items(self, batch_id: str, scope_id: str) -> list[dict[str, Any]]:
        return list(self.rows.get(batch_id) or [])

    def delete_scope_data(self, scope_id: str) -> int:
        return 0


class DemoWorkspace(FakeWorkspace):
    """在 #10 的幂等替身上补一个演示实例，供重置闸门使用。"""

    def __init__(self) -> None:
        super().__init__()
        self.reset_calls = 0

    def get_demo(self, demo_id: str) -> Any:
        if demo_id != DEMO_ID:
            return None
        return workspace_module.ScopeRecord(
            scope_id=DEMO_SCOPE_ID,
            kind=workspace_module.DEMO_SCOPE_KIND,
            name="演示实例（批次）",
            demo_id=DEMO_ID,
        )

    def count_scope_data(self, scope_id: str) -> dict[str, int]:
        return {field: 0 for field in workspace_module.IMPACT_FIELDS}

    def reset_scope(self, scope_id: str) -> dict[str, int]:
        self.reset_calls += 1
        return self.count_scope_data(scope_id)


# --- 夹具 ---------------------------------------------------------------


@pytest.fixture()
def batch_store() -> Iterator[Any]:
    memory = batch_processing.InMemoryBatchStore()
    batch_processing.bind_store(memory)
    try:
        yield memory
    finally:
        batch_processing.bind_store(None)


@pytest.fixture()
def review_store() -> Iterator[Any]:
    memory = evidence_review.InMemoryReviewStore()
    evidence_review.bind_store(memory)
    try:
        yield memory
    finally:
        evidence_review.bind_store(None)


@pytest.fixture()
def dispatcher() -> RecordingDispatcher:
    return RecordingDispatcher()


@pytest.fixture()
def known_products() -> Any:
    def _resolve(scope_id: str, product_ids: list[str]) -> set[str]:
        return {pid for pid in product_ids if pid in {PRODUCT_A, PRODUCT_B, PRODUCT_C}}

    return _resolve


@pytest.fixture()
def batch_admin(
    admin: Admin,  # noqa: F811
    fake_products: FakeProducts,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    batch_store: Any,  # noqa: F811
) -> Admin:
    monkeypatch.setattr(main, "tasks", FakeTasks())
    monkeypatch.setattr(main, "import_confirm", FakeImportConfirm())
    now = datetime.now(timezone.utc)
    for index, product_id in enumerate((PRODUCT_A, PRODUCT_B, PRODUCT_C), start=1):
        fake_products.rows[product_id] = products_module.ProductRecord(
            product_id=product_id,
            scope_id=SCOPE_ID,
            internal_code=f"BP-{index:03d}",
            name=f"批次商品{index}",
            archive_status=products_module.DRAFT_STATUS,
            revision=1,
            created_at=now,
            updated_at=now,
        )
    # 演示实例里另有一款，用于「演示批次仍在运行时拒绝重置」。
    fake_products.rows[DEMO_PRODUCT] = products_module.ProductRecord(
        product_id=DEMO_PRODUCT,
        scope_id=DEMO_SCOPE_ID,
        internal_code="BP-DEMO",
        name="演示批次商品",
        archive_status=products_module.DRAFT_STATUS,
        revision=1,
        created_at=now,
        updated_at=now,
    )
    return admin


# --- 直接调用 -----------------------------------------------------------


def plan(
    store: Any,
    known: Any,
    *,
    product_ids: list[str] | None = None,
    import_batch_id: str | None = None,
    select_all: bool = False,
    import_items: Any = None,
) -> Any:
    return batch_processing.plan_selection(
        scope_id=SCOPE_ID,
        product_ids=product_ids,
        import_batch_id=import_batch_id,
        select_all=select_all,
        resolve_products=known,
        resolve_import_items=import_items,
        store=store,
    )


def submit(
    store: Any,
    known: Any,
    *,
    digest: str,
    product_ids: list[str] | None = None,
    import_batch_id: str | None = None,
    budget: int = 2,
    dispatch: Any = None,
    import_items: Any = None,
    submit_key: str = "submit-1",
) -> Any:
    return batch_processing.submit_batch(
        scope_id=SCOPE_ID,
        selection_digest=digest,
        submit_key=submit_key,
        product_ids=product_ids,
        import_batch_id=import_batch_id,
        concurrency_budget=budget,
        resolve_products=known,
        resolve_import_items=import_items,
        dispatch=dispatch,
        store=store,
    )


def items_of(store: Any, batch_id: str) -> dict[str, dict[str, Any]]:
    return {row["product_id"]: row for row in store.list_items(SCOPE_ID, batch_id)}


# --- 路由、源码与迁移 ---------------------------------------------------


def test_routes_are_registered() -> None:
    paths = main.app.openapi()["paths"]
    assert PLAN_PATH in paths and "post" in paths[PLAN_PATH]
    assert BATCHES_PATH in paths
    assert "post" in paths[BATCHES_PATH] and "get" in paths[BATCHES_PATH]
    assert BATCHES_PATH + "/{batch_id}" in paths
    assert "get" in paths[BATCHES_PATH + "/{batch_id}"]
    for suffix in ("dispatch", "retry", "cancel"):
        assert BATCHES_PATH + "/{batch_id}/" + suffix in paths


def test_module_has_no_duplicate_top_level_names() -> None:
    names: list[str] = []
    for line in MODULE_PATH.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)", line)
        if match:
            names.append(match.group(1))
    duplicates = sorted({name for name in names if names.count(name) > 1})
    assert duplicates == []


def test_migration_matches_module_schema() -> None:
    spec = importlib.util.spec_from_file_location("mig0029", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def normalized(statements: Any) -> list[str]:
        return [" ".join(str(item).split()) for item in statements]

    assert normalized(module.UPGRADE_STATEMENTS) == normalized(
        batch_processing.SCHEMA_STATEMENTS
    )
    for statement in batch_processing.SCHEMA_STATEMENTS:
        assert "IF NOT EXISTS" in statement


def test_postgres_row_mappers_match_the_select_columns() -> None:
    def columns(name: str) -> list[str]:
        return [item.strip() for item in name.split(",")]

    assert columns(batch_processing._BATCH_COLUMNS) == [
        "batch_id",
        "scope_id",
        "source",
        "source_key",
        "import_batch_id",
        "selection_digest",
        "product_count",
        "concurrency_budget",
        "submit_key",
        "created_at",
        "updated_at",
    ]
    assert columns(batch_processing._ITEM_COLUMNS) == [
        "item_id",
        "batch_id",
        "scope_id",
        "product_id",
        "task_id",
        "status",
        "attempt",
        "max_attempts",
        "failure_category",
        "waiting_reason",
        "slot_released",
        "cancel_result",
        "reused_task",
        "detail",
        "created_at",
        "updated_at",
    ]
    assert columns(batch_processing._EVENT_COLUMNS) == [
        "event_id",
        "scope_id",
        "batch_id",
        "product_id",
        "item_id",
        "kind",
        "detail",
        "created_at",
    ]

    # 行映射器按同一顺序取列：用一个假行验证不会错位。
    batch_row = batch_processing._batch_row(
        ["bat-1", SCOPE_ID, "explicit_selection", "selection:x", None, "d", 3, 2, "k", None, None]
    )
    assert batch_row["batch_id"] == "bat-1"
    assert batch_row["product_count"] == 3
    assert batch_row["concurrency_budget"] == 2
    item_row = batch_processing._item_row(
        [
            "bpi-1",
            "bat-1",
            SCOPE_ID,
            PRODUCT_A,
            "tsk-1",
            "RUNNING",
            2,
            3,
            None,
            None,
            False,
            None,
            False,
            "{}",
            None,
            None,
        ]
    )
    assert item_row["product_id"] == PRODUCT_A
    assert item_row["attempt"] == 2
    assert item_row["slot_released"] is False
    assert item_row["detail"] == {}


def test_module_never_reaches_outside_or_touches_business_decisions() -> None:
    source = MODULE_PATH.read_text(encoding="utf-8")
    for token in FORBIDDEN_SOURCE_TOKENS:
        assert token not in source, f"批次模块不应出现 {token}"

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
        assert name not in imported, f"批次模块不应导入 {name}"
        assert name not in attributes, f"批次模块不应调用 {name}"


def test_guarantees_pin_the_boundaries() -> None:
    guarantees = batch_processing._guarantees()
    assert guarantees["auto_confirm"] is False
    assert guarantees["human_only"] is True
    assert guarantees["machine_may_confirm"] is False
    assert guarantees["may_overwrite_human_results"] is False
    assert guarantees["waiting_items_do_not_block_others"] is True
    assert guarantees["waiting_releases_slot"] is True
    assert guarantees["retry_only_touches_targets"] is True
    assert guarantees["evidence_gap_is_not_technical_failure"] is True
    assert guarantees["selection_never_expands"] is True
    assert guarantees["reuses_existing_batch"] is True
    assert guarantees["browser_close_cancels_batch"] is False
    assert guarantees["cancels_only_on_explicit_request"] is True


# --- 验收一：提交前展示实际选择集合 -------------------------------------


def test_plan_shows_the_actual_selection_and_never_expands(
    batch_store: Any, known_products: Any
) -> None:
    outcome = plan(
        batch_store, known_products, product_ids=[PRODUCT_C, PRODUCT_A, PRODUCT_A]
    )
    assert outcome.status_code == 200
    body = outcome.body
    # 去重并排序：范围与顺序都确定，跨页勾选不会把没选中的款带进来。
    assert body["product_ids"] == [PRODUCT_A, PRODUCT_C]
    assert body["product_count"] == 2
    assert body["source"] == batch_processing.SOURCE_EXPLICIT_SELECTION
    assert body["would_reuse"] is False
    assert body["reused_batch"] is None
    assert body["writes"] == 0
    assert batch_store.writes == []


def test_plan_refuses_select_all_and_empty_selection(
    batch_store: Any, known_products: Any
) -> None:
    everything = plan(batch_store, known_products, select_all=True)
    assert everything.status_code == 422
    assert everything.body["code"] == batch_processing.EXPLICIT_SELECTION_REQUIRED_CODE

    empty = plan(batch_store, known_products, product_ids=[])
    assert empty.status_code == 422
    assert empty.body["code"] == batch_processing.EXPLICIT_SELECTION_REQUIRED_CODE

    both = plan(
        batch_store,
        known_products,
        product_ids=[PRODUCT_A],
        import_batch_id="imp-1",
        import_items=lambda scope, key: [],
    )
    assert both.status_code == 422
    assert batch_store.writes == []


def test_plan_refuses_products_outside_the_scope(
    batch_store: Any, known_products: Any
) -> None:
    outcome = plan(batch_store, known_products, product_ids=[PRODUCT_A, "prd-ghost"])
    assert outcome.status_code == 422
    assert outcome.body["code"] == batch_processing.SELECTION_UNKNOWN_PRODUCTS_CODE
    assert outcome.body["unknown_product_ids"] == ["prd-ghost"]


def test_submit_refuses_a_selection_that_differs_from_the_preview(
    batch_store: Any, known_products: Any, dispatcher: RecordingDispatcher
) -> None:
    preview = plan(batch_store, known_products, product_ids=[PRODUCT_A, PRODUCT_B])
    digest = preview.body["selection_digest"]

    # 展示的是两款，提交时偷偷多带一款：范围不得扩大。
    expanded = submit(
        batch_store,
        known_products,
        digest=digest,
        product_ids=[PRODUCT_A, PRODUCT_B, PRODUCT_C],
        dispatch=dispatcher,
    )
    assert expanded.status_code == 409
    assert expanded.body["code"] == batch_processing.SELECTION_CHANGED_CODE
    assert expanded.body["actual_selection_digest"] != digest
    assert batch_store.writes == []
    assert dispatcher.calls == []


# --- 验收二：复用已有批次，不重复启动 -----------------------------------


def test_same_import_batch_is_reused_without_a_second_start(
    batch_store: Any, known_products: Any, dispatcher: RecordingDispatcher
) -> None:
    rows = [
        {"product_id": PRODUCT_A, "task_id": "tsk-import-a", "supplier_product_no": "A"},
        {"product_id": PRODUCT_B, "task_id": None, "supplier_product_no": "B"},
    ]
    import_items = lambda scope, key: rows  # noqa: E731

    preview = plan(batch_store, known_products, import_batch_id="imp-1", import_items=import_items)
    assert preview.status_code == 200
    assert preview.body["source"] == batch_processing.SOURCE_IMPORT_BATCH
    assert preview.body["product_ids"] == [PRODUCT_A, PRODUCT_B]
    assert preview.body["existing_task_ids"] == {PRODUCT_A: "tsk-import-a"}

    created = submit(
        batch_store,
        known_products,
        digest=preview.body["selection_digest"],
        import_batch_id="imp-1",
        import_items=import_items,
        dispatch=dispatcher,
        submit_key="submit-1",
    )
    assert created.status_code == 201
    assert created.body["created"] is True
    batch_id = created.body["batch"]["batch_id"]

    # 已有同一导入任务：复用，零写入、不派发第二遍。
    writes_before = len(batch_store.writes)
    calls_before = len(dispatcher.calls)
    reused = submit(
        batch_store,
        known_products,
        digest=preview.body["selection_digest"],
        import_batch_id="imp-1",
        import_items=import_items,
        dispatch=dispatcher,
        submit_key="submit-2",
    )
    assert reused.status_code == 200
    assert reused.body["reused"] is True
    assert reused.body["created"] is False
    assert reused.body["batch"]["batch_id"] == batch_id
    assert len(batch_store.writes) == writes_before
    assert len(dispatcher.calls) == calls_before

    # 导入批次里已带任务标识的款复用原任务，不新建第二个任务。
    stored = items_of(batch_store, batch_id)
    assert stored[PRODUCT_A]["task_id"] == "tsk-import-a"
    assert stored[PRODUCT_A]["reused_task"] is True
    assert [call["product_id"] for call in dispatcher.calls] == [PRODUCT_B]


def test_plan_reports_items_without_a_product_instead_of_dropping_them(
    batch_store: Any, known_products: Any
) -> None:
    rows = [
        {"product_id": PRODUCT_A, "task_id": None, "supplier_product_no": "A"},
        {"product_id": None, "task_id": None, "supplier_product_no": "B"},
    ]
    outcome = plan(
        batch_store,
        known_products,
        import_batch_id="imp-2",
        import_items=lambda scope, key: rows,
    )
    assert outcome.status_code == 200
    assert outcome.body["product_ids"] == [PRODUCT_A]
    assert outcome.body["excluded"] == [
        {
            "product_id": None,
            "supplier_product_no": "B",
            "reason": "IMPORT_ITEM_WITHOUT_PRODUCT",
        }
    ]


def test_unknown_import_batch_is_not_found(batch_store: Any, known_products: Any) -> None:
    outcome = plan(
        batch_store,
        known_products,
        import_batch_id="imp-ghost",
        import_items=lambda scope, key: [],
    )
    assert outcome.status_code == 404
    assert outcome.body["code"] == batch_processing.IMPORT_BATCH_NOT_FOUND_CODE


# --- 验收三：并发预算、排队与取消结果 -----------------------------------


def test_budget_queues_the_rest_and_waiting_frees_a_slot(
    batch_store: Any, known_products: Any, dispatcher: RecordingDispatcher
) -> None:
    preview = plan(batch_store, known_products, product_ids=[PRODUCT_A, PRODUCT_B, PRODUCT_C])
    created = submit(
        batch_store,
        known_products,
        digest=preview.body["selection_digest"],
        product_ids=[PRODUCT_A, PRODUCT_B, PRODUCT_C],
        budget=2,
        dispatch=dispatcher,
    )
    assert created.status_code == 201
    batch_id = created.body["batch"]["batch_id"]
    summary = created.body["summary"]
    # 预算 2：三款里只有两款开始，第三款排队。
    assert summary["running"] == 2
    assert summary["queued"] == 1
    assert summary["slots_in_use"] == 2
    assert summary["slots_available"] == 0
    assert created.body["budget_reached"] is True
    assert created.body["still_queued_product_ids"] == [PRODUCT_C]

    # 等待人工的一款释放执行槽：其他款可以继续，不被阻塞。
    waiting = batch_processing.record_outcome(
        scope_id=SCOPE_ID,
        batch_id=batch_id,
        product_id=PRODUCT_A,
        outcome=batch_processing.ITEM_WAITING_HUMAN,
        waiting_reason="关键证据待审，等待人工核实。",
        store=batch_store,
    )
    assert waiting.status_code == 200
    assert waiting.body["summary"]["slots_available"] == 1
    assert waiting.body["summary"]["waiting_human"] == 1

    advanced = batch_processing.dispatch_batch(
        scope_id=SCOPE_ID, batch_id=batch_id, dispatch=dispatcher, store=batch_store
    )
    assert advanced.status_code == 200
    assert advanced.body["dispatched_product_ids"] == [PRODUCT_C]
    assert advanced.body["summary"]["running"] == 2
    assert advanced.body["summary"]["queued"] == 0


def test_dispatch_failure_keeps_the_item_queued_without_a_phantom_failure(
    batch_store: Any, known_products: Any, dispatcher: RecordingDispatcher
) -> None:
    dispatcher.fail_for = {PRODUCT_A}
    preview = plan(batch_store, known_products, product_ids=[PRODUCT_A, PRODUCT_B])
    created = submit(
        batch_store,
        known_products,
        digest=preview.body["selection_digest"],
        product_ids=[PRODUCT_A, PRODUCT_B],
        budget=2,
        dispatch=dispatcher,
    )
    assert created.status_code == 201
    assert created.body["dispatch_errors"] == [
        {"product_id": PRODUCT_A, "error": "dispatch unavailable"}
    ]
    stored = items_of(batch_store, created.body["batch"]["batch_id"])
    # 派发失败不消耗尝试次数，也不产生技术失败。
    assert stored[PRODUCT_A]["status"] == batch_processing.ITEM_QUEUED
    assert stored[PRODUCT_A]["attempt"] == 1
    assert stored[PRODUCT_A]["failure_category"] is None


def test_cancel_is_explicit_only_and_reports_the_result(
    batch_store: Any, known_products: Any, dispatcher: RecordingDispatcher
) -> None:
    preview = plan(batch_store, known_products, product_ids=[PRODUCT_A, PRODUCT_B, PRODUCT_C])
    created = submit(
        batch_store,
        known_products,
        digest=preview.body["selection_digest"],
        product_ids=[PRODUCT_A, PRODUCT_B, PRODUCT_C],
        budget=1,
        dispatch=dispatcher,
    )
    batch_id = created.body["batch"]["batch_id"]
    batch_processing.record_outcome(
        scope_id=SCOPE_ID,
        batch_id=batch_id,
        product_id=PRODUCT_A,
        outcome=batch_processing.ITEM_WAITING_HUMAN,
        waiting_reason="等待人工核实。",
        store=batch_store,
    )

    cancelled = batch_processing.cancel_items(
        scope_id=SCOPE_ID,
        batch_id=batch_id,
        product_ids=[PRODUCT_A, PRODUCT_C],
        store=batch_store,
    )
    assert cancelled.status_code == 200
    views = {row["product_id"]: row for row in cancelled.body["items"]}
    assert views[PRODUCT_A]["status"] == batch_processing.ITEM_CANCELLED
    assert views[PRODUCT_A]["cancel_result"] == batch_processing.CANCEL_WHILE_WAITING
    assert views[PRODUCT_A]["cancel_label"]
    assert views[PRODUCT_C]["cancel_result"] == batch_processing.CANCEL_BEFORE_START
    # 未被选中的款原样保留：取消只作用于请求里列出的商品。
    assert views[PRODUCT_B]["status"] == batch_processing.ITEM_QUEUED

    # 已终结的款不可取消：整束拒绝，不产生部分写入。
    batch_processing.record_outcome(
        scope_id=SCOPE_ID,
        batch_id=batch_id,
        product_id=PRODUCT_B,
        outcome=batch_processing.ITEM_SUCCEEDED,
        store=batch_store,
    )
    refused = batch_processing.cancel_items(
        scope_id=SCOPE_ID,
        batch_id=batch_id,
        product_ids=[PRODUCT_B, PRODUCT_A],
        store=batch_store,
    )
    assert refused.status_code == 409
    assert refused.body["code"] == batch_processing.ITEM_NOT_CANCELLABLE_CODE
    assert items_of(batch_store, batch_id)[PRODUCT_A]["status"] == batch_processing.ITEM_CANCELLED


def test_batch_survives_without_any_session_and_has_no_cancel_on_disconnect(
    batch_store: Any, known_products: Any, dispatcher: RecordingDispatcher
) -> None:
    preview = plan(batch_store, known_products, product_ids=[PRODUCT_A, PRODUCT_B])
    created = submit(
        batch_store,
        known_products,
        digest=preview.body["selection_digest"],
        product_ids=[PRODUCT_A, PRODUCT_B],
        dispatch=dispatcher,
    )
    batch_id = created.body["batch"]["batch_id"]
    # 没有会话、没有连接：状态完全来自持久化行，重新读取得到同一批。
    reread = batch_processing.read_batch(scope_id=SCOPE_ID, batch_id=batch_id, store=batch_store)
    assert reread["status"] == "ACTIVE"
    assert reread["summary"]["running"] == 2
    assert reread["guarantees"]["browser_close_cancels_batch"] is False
    assert batch_processing.has_active_batch(SCOPE_ID, store=batch_store) is True


# --- 验收四：重试只增加目标款尝试 ---------------------------------------


def test_evidence_gap_is_not_a_technical_failure_and_never_consumes_budget(
    batch_store: Any, known_products: Any, dispatcher: RecordingDispatcher
) -> None:
    preview = plan(batch_store, known_products, product_ids=[PRODUCT_A])
    created = submit(
        batch_store,
        known_products,
        digest=preview.body["selection_digest"],
        product_ids=[PRODUCT_A],
        dispatch=dispatcher,
    )
    batch_id = created.body["batch"]["batch_id"]
    gap = batch_processing.record_outcome(
        scope_id=SCOPE_ID,
        batch_id=batch_id,
        product_id=PRODUCT_A,
        outcome=batch_processing.ITEM_FAILED,
        failure_category=batch_processing.FAILURE_EVIDENCE_GAP,
        store=batch_store,
    )
    assert gap.status_code == 200
    summary = gap.body["summary"]
    assert summary["technical_failed"] == 0
    assert summary["evidence_blocked"] == 1
    assert summary["retry_eligible"] == 0
    view = gap.body["items"][0]
    assert view["retry_eligible"] is False
    assert view["retry_ineligible_reason"] == "evidence_gap_waits_for_human"
    assert view["attempts_remaining"] == 2

    refused = batch_processing.retry_items(
        scope_id=SCOPE_ID, batch_id=batch_id, product_ids=[PRODUCT_A], store=batch_store
    )
    assert refused.status_code == 409
    assert refused.body["code"] == batch_processing.ITEM_NOT_RETRYABLE_CODE
    assert refused.body["rejected"][0]["reason"] == "evidence_gap_waits_for_human"
    # 预算没有被消耗。
    assert items_of(batch_store, batch_id)[PRODUCT_A]["attempt"] == 1


def test_retry_refuses_the_whole_selection_when_one_item_is_not_retryable(
    batch_store: Any, known_products: Any, dispatcher: RecordingDispatcher
) -> None:
    preview = plan(batch_store, known_products, product_ids=[PRODUCT_A, PRODUCT_B])
    created = submit(
        batch_store,
        known_products,
        digest=preview.body["selection_digest"],
        product_ids=[PRODUCT_A, PRODUCT_B],
        dispatch=dispatcher,
    )
    batch_id = created.body["batch"]["batch_id"]
    batch_processing.record_outcome(
        scope_id=SCOPE_ID,
        batch_id=batch_id,
        product_id=PRODUCT_A,
        outcome=batch_processing.ITEM_FAILED,
        failure_category=batch_processing.FAILURE_TECHNICAL,
        store=batch_store,
    )
    # B 还在运行：不是失败款，不可重试；整束拒绝，A 的尝试次数不变。
    refused = batch_processing.retry_items(
        scope_id=SCOPE_ID,
        batch_id=batch_id,
        product_ids=[PRODUCT_A, PRODUCT_B],
        store=batch_store,
    )
    assert refused.status_code == 409
    stored = items_of(batch_store, batch_id)
    assert stored[PRODUCT_A]["status"] == batch_processing.ITEM_FAILED
    assert stored[PRODUCT_A]["attempt"] == 1


def test_retry_budget_is_derived_from_the_persisted_row(
    batch_store: Any, known_products: Any, dispatcher: RecordingDispatcher
) -> None:
    preview = plan(batch_store, known_products, product_ids=[PRODUCT_C])
    created = submit(
        batch_store,
        known_products,
        digest=preview.body["selection_digest"],
        product_ids=[PRODUCT_C],
        dispatch=dispatcher,
    )
    batch_id = created.body["batch"]["batch_id"]
    for expected_attempt in (2, 3):
        batch_processing.record_outcome(
            scope_id=SCOPE_ID,
            batch_id=batch_id,
            product_id=PRODUCT_C,
            outcome=batch_processing.ITEM_FAILED,
            failure_category=batch_processing.FAILURE_TECHNICAL,
            store=batch_store,
        )
        retried = batch_processing.retry_items(
            scope_id=SCOPE_ID, batch_id=batch_id, product_ids=[PRODUCT_C], store=batch_store
        )
        assert retried.status_code == 200
        assert items_of(batch_store, batch_id)[PRODUCT_C]["attempt"] == expected_attempt
        batch_processing.dispatch_batch(
            scope_id=SCOPE_ID, batch_id=batch_id, dispatch=dispatcher, store=batch_store
        )

    batch_processing.record_outcome(
        scope_id=SCOPE_ID,
        batch_id=batch_id,
        product_id=PRODUCT_C,
        outcome=batch_processing.ITEM_FAILED,
        failure_category=batch_processing.FAILURE_TECHNICAL,
        store=batch_store,
    )
    exhausted = batch_processing.retry_items(
        scope_id=SCOPE_ID, batch_id=batch_id, product_ids=[PRODUCT_C], store=batch_store
    )
    assert exhausted.status_code == 409
    assert exhausted.body["rejected"][0]["reason"] == "attempts_exhausted"
    view = batch_processing.read_batch(scope_id=SCOPE_ID, batch_id=batch_id, store=batch_store)
    assert view["items"][0]["attempts_remaining"] == 0
    assert view["items"][0]["retry_eligible"] is False


def test_retrying_an_import_batch_item_creates_a_new_attempt_task(
    batch_store: Any, known_products: Any, dispatcher: RecordingDispatcher
) -> None:
    rows = [{"product_id": PRODUCT_A, "task_id": "tsk-import-a", "supplier_product_no": "A"}]
    import_items = lambda scope, key: rows  # noqa: E731
    preview = plan(
        batch_store, known_products, import_batch_id="imp-3", import_items=import_items
    )
    created = submit(
        batch_store,
        known_products,
        digest=preview.body["selection_digest"],
        import_batch_id="imp-3",
        import_items=import_items,
        dispatch=dispatcher,
    )
    batch_id = created.body["batch"]["batch_id"]
    # 首次派发复用导入批次里的原任务，不新建第二个。
    assert dispatcher.calls == []
    assert items_of(batch_store, batch_id)[PRODUCT_A]["task_id"] == "tsk-import-a"

    batch_processing.record_outcome(
        scope_id=SCOPE_ID,
        batch_id=batch_id,
        product_id=PRODUCT_A,
        outcome=batch_processing.ITEM_FAILED,
        failure_category=batch_processing.FAILURE_TECHNICAL,
        store=batch_store,
    )
    retried = batch_processing.retry_items(
        scope_id=SCOPE_ID, batch_id=batch_id, product_ids=[PRODUCT_A], store=batch_store
    )
    assert retried.status_code == 200
    assert items_of(batch_store, batch_id)[PRODUCT_A]["reused_task"] is False

    batch_processing.dispatch_batch(
        scope_id=SCOPE_ID, batch_id=batch_id, dispatch=dispatcher, store=batch_store
    )
    # 重试是新的尝试：派发一次，并按（商品、尝试次数）拿到新的任务标识。
    assert [call["attempt"] for call in dispatcher.calls] == [2]
    assert items_of(batch_store, batch_id)[PRODUCT_A]["task_id"] == "tsk-prd-a-2"


# --- 验收演练（AC4）：A 待审、B 正常、C 技术失败 ------------------------


def test_replay_batch_drill_isolates_each_product(
    batch_store: Any,
    known_products: Any,
    dispatcher: RecordingDispatcher,
    review_store: Any,
) -> None:
    # A 的待审证据先落在核实存储里：批次不得触碰它。
    review_store.issue_states[(SCOPE_ID, PRODUCT_A, "thr-a", 1)] = {
        "state_id": "ris-a-1",
        "scope_id": SCOPE_ID,
        "product_id": PRODUCT_A,
        "issue_key": "CLAIM_SEMANTIC_DIFFERENCE",
        "occurrence": 1,
        "thread_id": "thr-a",
        "rule": "CLAIM_SUPPORT",
        "category": "claim",
        "level": "blocking",
        "blocking": True,
        "code": "CLAIM_SEMANTIC_DIFFERENCE",
        "status": evidence_review.ISSUE_OPEN,
        "reason": "关键证据待审",
        "decision_id": None,
        "payload": {},
        "created_at": "2027-01-01T00:00:00+00:00",
        "updated_at": "2027-01-01T00:00:00+00:00",
    }
    before = review_store.list_issue_states(SCOPE_ID, PRODUCT_A)
    assert before, "演练前 A 必须有待审证据"

    preview = plan(
        batch_store, known_products, product_ids=[PRODUCT_A, PRODUCT_B, PRODUCT_C]
    )
    created = submit(
        batch_store,
        known_products,
        digest=preview.body["selection_digest"],
        product_ids=[PRODUCT_A, PRODUCT_B, PRODUCT_C],
        budget=2,
        dispatch=dispatcher,
    )
    assert created.status_code == 201
    batch_id = created.body["batch"]["batch_id"]

    # A 进入人工等待：释放执行槽，不阻塞其他款。
    batch_processing.record_outcome(
        scope_id=SCOPE_ID,
        batch_id=batch_id,
        product_id=PRODUCT_A,
        outcome=batch_processing.ITEM_WAITING_HUMAN,
        waiting_reason="关键证据待审，等待人工核实。",
        store=batch_store,
    )
    # 预算腾出一个槽：C 继续排队推进。
    batch_processing.dispatch_batch(
        scope_id=SCOPE_ID, batch_id=batch_id, dispatch=dispatcher, store=batch_store
    )

    # B 独立完成。
    finished_b = batch_processing.record_outcome(
        scope_id=SCOPE_ID,
        batch_id=batch_id,
        product_id=PRODUCT_B,
        outcome=batch_processing.ITEM_SUCCEEDED,
        store=batch_store,
    )
    assert finished_b.status_code == 200
    assert finished_b.body["summary"]["succeeded"] == 1
    assert finished_b.body["summary"]["waiting_human"] == 1

    # C 技术失败。
    failed_c = batch_processing.record_outcome(
        scope_id=SCOPE_ID,
        batch_id=batch_id,
        product_id=PRODUCT_C,
        outcome=batch_processing.ITEM_FAILED,
        failure_category=batch_processing.FAILURE_TECHNICAL,
        store=batch_store,
    )
    summary = failed_c.body["summary"]
    assert summary["technical_failed"] == 1
    assert summary["retry_eligible"] == 1
    assert summary["waiting_human"] == 1
    assert summary["succeeded"] == 1
    views = {row["product_id"]: row for row in failed_c.body["items"]}
    assert views[PRODUCT_C]["failure_label"]
    assert views[PRODUCT_C]["attempts_remaining"] == 2

    # C 单独重试：只有 C 的尝试次数加一。
    snapshot_before = {
        pid: (row["status"], row["attempt"]) for pid, row in items_of(batch_store, batch_id).items()
    }
    retried = batch_processing.retry_items(
        scope_id=SCOPE_ID, batch_id=batch_id, product_ids=[PRODUCT_C], store=batch_store
    )
    assert retried.status_code == 200
    assert retried.body["retried_product_ids"] == [PRODUCT_C]
    snapshot_after = {
        pid: (row["status"], row["attempt"]) for pid, row in items_of(batch_store, batch_id).items()
    }
    assert snapshot_after[PRODUCT_C] == (batch_processing.ITEM_QUEUED, 2)
    assert snapshot_after[PRODUCT_A] == snapshot_before[PRODUCT_A]
    assert snapshot_after[PRODUCT_B] == snapshot_before[PRODUCT_B]
    assert snapshot_before[PRODUCT_A][0] == batch_processing.ITEM_WAITING_HUMAN

    # 重试后重新派发并成功：批次只剩 A 仍在等待人工。
    batch_processing.dispatch_batch(
        scope_id=SCOPE_ID, batch_id=batch_id, dispatch=dispatcher, store=batch_store
    )
    done_c = batch_processing.record_outcome(
        scope_id=SCOPE_ID,
        batch_id=batch_id,
        product_id=PRODUCT_C,
        outcome=batch_processing.ITEM_SUCCEEDED,
        store=batch_store,
    )
    final = done_c.body["summary"]
    assert final["succeeded"] == 2
    assert final["waiting_human"] == 1
    assert final["active"] is True
    assert final["complete"] is False

    # A 仍保留待审证据：核实存储一行未变。
    after = review_store.list_issue_states(SCOPE_ID, PRODUCT_A)
    assert after == before
    final_views = {row["product_id"]: row for row in done_c.body["items"]}
    assert final_views[PRODUCT_A]["status"] == batch_processing.ITEM_WAITING_HUMAN
    assert final_views[PRODUCT_A]["waiting_reason"] == "关键证据待审，等待人工核实。"
    assert final_views[PRODUCT_A]["slot_released"] is True

    # 历史只追加：派发、等待、成功、失败、重试都留痕。
    kinds = [row["kind"] for row in done_c.body["history"]]
    assert kinds[0] == batch_processing.EVENT_BATCH_CREATED
    for kind in (
        batch_processing.EVENT_ITEM_DISPATCHED,
        batch_processing.EVENT_ITEM_WAITING,
        batch_processing.EVENT_ITEM_SUCCEEDED,
        batch_processing.EVENT_ITEM_FAILED,
        batch_processing.EVENT_ITEM_RETRIED,
    ):
        assert kind in kinds


def test_record_outcome_only_advances_a_running_item(
    batch_store: Any, known_products: Any, dispatcher: RecordingDispatcher
) -> None:
    preview = plan(batch_store, known_products, product_ids=[PRODUCT_A])
    created = submit(
        batch_store,
        known_products,
        digest=preview.body["selection_digest"],
        product_ids=[PRODUCT_A],
        dispatch=dispatcher,
    )
    batch_id = created.body["batch"]["batch_id"]
    batch_processing.record_outcome(
        scope_id=SCOPE_ID,
        batch_id=batch_id,
        product_id=PRODUCT_A,
        outcome=batch_processing.ITEM_SUCCEEDED,
        store=batch_store,
    )
    late = batch_processing.record_outcome(
        scope_id=SCOPE_ID,
        batch_id=batch_id,
        product_id=PRODUCT_A,
        outcome=batch_processing.ITEM_FAILED,
        failure_category=batch_processing.FAILURE_TECHNICAL,
        store=batch_store,
    )
    assert late.status_code == 409
    assert late.body["code"] == batch_processing.ITEM_STATE_CHANGED_CODE
    assert items_of(batch_store, batch_id)[PRODUCT_A]["status"] == batch_processing.ITEM_SUCCEEDED


# --- HTTP --------------------------------------------------------------


def http_plan(admin: Admin, body: dict[str, Any]) -> Any:
    return admin.post(PLAN_PATH, body, None)


def test_http_plan_submit_read_and_retry(batch_admin: Admin) -> None:
    preview = http_plan(batch_admin, {"product_ids": [PRODUCT_A, PRODUCT_B, PRODUCT_C]})
    assert preview.status_code == 200, preview.text
    digest = preview.json()["selection_digest"]
    assert preview.json()["product_ids"] == [PRODUCT_A, PRODUCT_B, PRODUCT_C]

    created = batch_admin.post(
        BATCHES_PATH,
        {
            "product_ids": [PRODUCT_A, PRODUCT_B, PRODUCT_C],
            "selection_digest": digest,
            "concurrency_budget": 2,
        },
        "idem-batch-1",
    )
    assert created.status_code == 201, created.text
    body = created.json()
    batch_id = body["batch"]["batch_id"]
    assert body["summary"]["running"] == 2
    assert body["summary"]["queued"] == 1

    # 同一 Idempotency-Key 重放：返回首次结果，不产生第二个批次。
    replay = batch_admin.post(
        BATCHES_PATH,
        {
            "product_ids": [PRODUCT_A, PRODUCT_B, PRODUCT_C],
            "selection_digest": digest,
            "concurrency_budget": 2,
        },
        "idem-batch-1",
    )
    assert replay.status_code == 201
    assert replay.json()["batch"]["batch_id"] == batch_id

    listed = batch_admin.get(BATCHES_PATH)
    assert listed.status_code == 200
    assert [row["batch"]["batch_id"] for row in listed.json()["batches"]] == [batch_id]

    detail = batch_admin.get(f"{BATCHES_PATH}/{batch_id}")
    assert detail.status_code == 200
    assert detail.json()["summary"]["total"] == 3

    missing = batch_admin.get(f"{BATCHES_PATH}/bat-ghost")
    assert missing.status_code == 404
    assert missing.json()["code"] == batch_processing.BATCH_NOT_FOUND_CODE

    cancelled = batch_admin.post(
        f"{BATCHES_PATH}/{batch_id}/cancel",
        {"product_ids": [PRODUCT_C]},
        "idem-cancel-1",
    )
    assert cancelled.status_code == 200, cancelled.text
    views = {row["product_id"]: row for row in cancelled.json()["items"]}
    assert views[PRODUCT_C]["status"] == batch_processing.ITEM_CANCELLED
    assert views[PRODUCT_C]["cancel_label"]


def test_http_submit_requires_matching_digest_and_key(batch_admin: Admin) -> None:
    no_key = batch_admin.post(
        BATCHES_PATH,
        {"product_ids": [PRODUCT_A], "selection_digest": "whatever"},
        None,
    )
    assert no_key.status_code == 400

    mismatch = batch_admin.post(
        BATCHES_PATH,
        {"product_ids": [PRODUCT_A], "selection_digest": "not-the-previewed-digest"},
        "idem-mismatch",
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["code"] == batch_processing.SELECTION_CHANGED_CODE

    expanded = batch_admin.post(
        PLAN_PATH,
        {"product_ids": [PRODUCT_A], "select_all": True},
        None,
    )
    assert expanded.status_code == 422
    assert expanded.json()["code"] == batch_processing.EXPLICIT_SELECTION_REQUIRED_CODE


def test_http_auth_csrf_and_validation(batch_admin: Admin) -> None:
    anonymous = TestClient(main.app)
    assert anonymous.get(BATCHES_PATH).status_code == 401
    assert (
        anonymous.post(
            PLAN_PATH,
            json={"product_ids": [PRODUCT_A]},
            headers={"Origin": ALLOWED_ORIGIN},
        ).status_code
        == 401
    )

    missing_csrf = batch_admin.post(
        PLAN_PATH,
        {"product_ids": [PRODUCT_A]},
        None,
        headers={main.CSRF_HEADER_NAME: "nope"},
    )
    assert missing_csrf.status_code == 403

    bad_origin = batch_admin.post(
        PLAN_PATH,
        {"product_ids": [PRODUCT_A]},
        None,
        headers={"Origin": "http://evil.example"},
    )
    assert bad_origin.status_code == 403


def test_http_demo_reset_is_rejected_while_a_batch_is_active(
    batch_admin: Admin,
    batch_store: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = DemoWorkspace()
    monkeypatch.setattr(main, "workspace", workspace)
    fake_tasks = FakeTasks()
    monkeypatch.setattr(main, "tasks", fake_tasks)

    preview = batch_admin.post(
        PLAN_PATH, {"product_ids": [DEMO_PRODUCT], "scope_id": DEMO_SCOPE_ID}, None
    )
    assert preview.status_code == 200, preview.text
    created = batch_admin.post(
        BATCHES_PATH,
        {
            "product_ids": [DEMO_PRODUCT],
            "selection_digest": preview.json()["selection_digest"],
            "scope_id": DEMO_SCOPE_ID,
        },
        "idem-demo-batch",
    )
    assert created.status_code == 201, created.text
    batch_id = created.json()["batch"]["batch_id"]
    assert batch_processing.has_active_batch(DEMO_SCOPE_ID, store=batch_store) is True

    rejected = batch_admin.post(
        f"/api/v1/demos/{DEMO_ID}/reset",
        {"confirm": True, "scope_id": DEMO_SCOPE_ID},
        "idem-demo-reset-1",
    )
    assert rejected.status_code == 409
    assert rejected.json()["code"] == "DEMO_HAS_ACTIVE_TASK"
    assert workspace.reset_calls == 0

    # 批次结束后才允许重置。
    batch_processing.cancel_items(
        scope_id=DEMO_SCOPE_ID,
        batch_id=batch_id,
        product_ids=[DEMO_PRODUCT],
        store=batch_store,
    )
    allowed = batch_admin.post(
        f"/api/v1/demos/{DEMO_ID}/reset",
        {"confirm": True, "scope_id": DEMO_SCOPE_ID},
        "idem-demo-reset-2",
    )
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["status"] == "reset"
    assert workspace.reset_calls == 1


def test_store_error_becomes_503(
    batch_admin: Admin, monkeypatch: pytest.MonkeyPatch
) -> None:
    class BrokenStore(batch_processing.BatchStore):
        def find_batch(self, scope_id: str, batch_id: str) -> Any:
            raise batch_processing.BatchStoreError("unavailable")

        def find_batch_by_source(self, scope_id: str, source_key: str) -> Any:
            raise batch_processing.BatchStoreError("unavailable")

        def list_batches(self, scope_id: str, limit: int) -> Any:
            raise batch_processing.BatchStoreError("unavailable")

        def list_items(self, scope_id: str, batch_id: str) -> Any:
            raise batch_processing.BatchStoreError("unavailable")

        def list_events(self, scope_id: str, batch_id: str) -> Any:
            raise batch_processing.BatchStoreError("unavailable")

        def count_active_items(self, scope_id: str) -> int:
            raise batch_processing.BatchStoreError("unavailable")

        def commit(self, bundle: dict[str, Any]) -> Any:
            raise batch_processing.BatchStoreError("unavailable")

        def delete_scope_data(self, scope_id: str) -> int:
            raise batch_processing.BatchStoreError("unavailable")

    batch_processing.bind_store(BrokenStore())
    try:
        assert batch_admin.get(BATCHES_PATH).status_code == 503
        assert (
            batch_admin.post(PLAN_PATH, {"product_ids": [PRODUCT_A]}, None).status_code == 503
        )
    finally:
        batch_processing.bind_store(None)
