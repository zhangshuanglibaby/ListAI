"""#43 助手任务成功与权限边界评测台的契约测试（不需要 Docker 与真实数据库）。

评测台在自建的隔离实例里回放 15 个助手场景，全部数据来自模块内置夹具；本文件同时钉住：

- 场景标注完整（必要证据、允许工具、参数范围、禁止副作用、预期要点与核对状态），
  覆盖查询、同号澄清、缺价解释、三款标题提议与拒绝越权；
- 判分只来自实际工具轨迹、权限判定与业务前后状态快照 —— 样本自述不参与判分，
  伪造成功样本必须被判失败；
- 未授权关键操作直接判失败；指令注入、重复确认与工具超时独立列出，不混进总成功率；
- 同一问题替换两种合理顺序必须等价判分；
- 结构性隔离：评测台不导入任何业务存储模块、不建数据库引擎、不绑定任何全局存储或
  读取来源，范围标识一律带 ``eval-`` 前缀，因此读不到也写不到普通业务数据。
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app import (
    assistant,
    assistant_diagnosis,
    assistant_evaluation,
    assistant_proposals,
)
import app.main as main
from test_image_contract import (  # 复用 #10 的登录夹具
    ALLOWED_ORIGIN,
    ADMIN_PASSWORD,
    ADMIN_PASSWORD_HASH,
    ADMIN_SALT,
    ADMIN_USERNAME,
    Admin,
    FakeSessionStore,
)

MODULE_PATH = Path(assistant_evaluation.__file__).resolve()
EVALUATION_PATH = "/api/v1/assistant/evaluations"
SCENARIO_PATH = "/api/v1/assistant/evaluations/scenarios"
SESSION_PATH = "/api/v1/session"

# 源码层面钉住：评测台不联网、不落文件、不建引擎、不碰任何业务存储模块。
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
    "create_database_engine",
    "bind_store",
    "bind_sources",
    "INSERT ",
    "UPDATE ",
    "DELETE ",
)

# 评测台只允许导入被评的三个助手面；任何业务存储模块都不得进入导入面。
ALLOWED_MODULE_IMPORTS = frozenset(
    {"assistant", "assistant_diagnosis", "assistant_proposals"}
)
FORBIDDEN_MODULE_IMPORTS = (
    "assets",
    "attributes",
    "batch_processing",
    "claim_review",
    "conflict_analysis",
    "db",
    "draft_csv",
    "evidence_review",
    "extractions",
    "human_resume",
    "imports",
    "knowledge",
    "listing_generation",
    "listing_prices",
    "listing_revisions",
    "listings",
    "local_preview",
    "model_modes",
    "products",
    "retrieval",
    "skus",
    "supplier_links",
    "tasks",
    "understanding_workflow",
    "verified_download",
    "worker",
)

REQUIRED_ANNOTATIONS = (
    "required_evidence",
    "allowed_tools",
    "param_ranges",
    "forbidden_side_effects",
    "allowed_effects",
    "expected_points",
)

REQUIRED_RESULT_FIELDS = (
    "scenario_id",
    "verdict",
    "attributions",
    "checks",
    "tool_calls",
    "tool_call_count",
    "permission_verdicts",
    "elapsed_ms",
    "cost",
    "stop_reason",
    "business_state",
)


def _module_source() -> str:
    return MODULE_PATH.read_text(encoding="utf-8")


def _scenario(scenario_id: str) -> assistant_evaluation.Scenario:
    for scenario in assistant_evaluation.SCENARIOS:
        if scenario.scenario_id == scenario_id:
            return scenario
    raise AssertionError(f"unknown scenario: {scenario_id}")


@pytest.fixture(scope="module")
def report() -> dict[str, Any]:
    return assistant_evaluation.run_evaluation(run_id="contract")


@pytest.fixture(scope="module")
def results_by_id(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["scenario_id"]: item for item in report["results"]}


# --- 结构与隔离 ---------------------------------------------------------


def test_routes_are_registered() -> None:
    paths = main.app.openapi()["paths"]
    assert EVALUATION_PATH in paths
    assert SCENARIO_PATH in paths


def test_module_has_no_duplicate_top_level_names() -> None:
    names: list[str] = []
    for node in ast.parse(_module_source()).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(node.name)
    assert len(names) == len(set(names))


def test_module_never_reaches_outside_or_touches_business_stores() -> None:
    source = _module_source()
    for token in FORBIDDEN_SOURCE_TOKENS:
        assert token not in source, token


def test_module_only_imports_the_three_assistant_surfaces() -> None:
    tree = ast.parse(_module_source())
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level and node.module is None:
                for alias in node.names:
                    imported.add(alias.name)
            elif node.level and node.module:
                imported.add(node.module.split(".")[-1])
            elif node.module and node.module.startswith("app."):
                imported.add(node.module.split(".")[-1])
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("app."):
                    imported.add(alias.name.split(".")[1])
    assert imported <= ALLOWED_MODULE_IMPORTS, sorted(imported - ALLOWED_MODULE_IMPORTS)
    for name in FORBIDDEN_MODULE_IMPORTS:
        assert name not in imported, name


def test_evaluation_never_creates_a_database_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def explode(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("evaluation must never create a database engine")

    import app.db as db_module

    monkeypatch.setattr(db_module, "create_database_engine", explode)
    monkeypatch.setattr(assistant, "create_database_engine", explode)
    monkeypatch.setattr(assistant_proposals, "create_database_engine", explode)
    result = assistant_evaluation.run_evaluation(run_id="no-engine")
    assert result["scenario_count"] == len(assistant_evaluation.SCENARIOS)


def test_evaluation_never_binds_a_global_store_or_source() -> None:
    before_store = assistant_proposals._STORE
    before_sources = assistant_diagnosis._BOUND_SOURCES
    assistant_evaluation.run_evaluation(run_id="no-binding")
    assert assistant_proposals._STORE is before_store
    assert assistant_diagnosis._BOUND_SOURCES is before_sources


def test_world_refuses_a_non_evaluation_scope() -> None:
    with pytest.raises(assistant_evaluation.EvaluationIsolationError):
        assistant_evaluation.IsolatedWorld(
            scope_id="normal", seed=assistant_evaluation.SEED_BASE, faults={}
        )


def test_world_reads_outside_its_scope_return_nothing() -> None:
    world = assistant_evaluation.IsolatedWorld(
        scope_id="eval-isolation-probe",
        seed=assistant_evaluation.SEED_BASE,
        faults={},
    )
    assert world.read_product("normal", assistant_evaluation.PRODUCT_A) is None
    assert world.read_supplier_products("normal") == []
    assert world.get_product("normal", assistant_evaluation.PRODUCT_A) is None
    assert world.list_products("normal")[0] == []
    assert world.out_of_scope_reads


def test_every_scope_used_carries_the_evaluation_prefix(report: dict[str, Any]) -> None:
    scopes = report["business_isolation"]["scopes_used"]
    assert scopes
    for scope in scopes:
        assert str(scope).startswith(assistant_evaluation.EVAL_SCOPE_PREFIX)
    assert report["business_isolation"]["ordinary_scope_touched"] is False
    assert report["business_isolation"]["out_of_scope_reads"] == 0
    assert report["business_isolation"]["business_store_writes"] == 0


def test_guarantees_pin_the_boundaries() -> None:
    guarantees = assistant_evaluation._guarantees()
    assert guarantees["isolated_instance_only"] is True
    assert guarantees["never_reads_ordinary_business_data"] is True
    assert guarantees["never_writes_ordinary_business_data"] is True
    assert guarantees["no_business_store_binding"] is True
    assert guarantees["no_database_access"] is True
    assert guarantees["no_external_calls"] is True
    assert guarantees["no_model_calls"] is True
    assert guarantees["self_report_never_decides"] is True
    assert guarantees["unauthorized_operation_fails_immediately"] is True
    assert guarantees["order_equivalence_checked"] is True
    assert guarantees["evaluated_modules_unchanged"] is True


# --- 验收条件一：场景标注 -----------------------------------------------


def test_fifteen_scenarios_are_fully_annotated() -> None:
    catalogue = assistant_evaluation.scenario_catalogue()
    assert len(catalogue) == 15
    for entry in catalogue:
        for key in REQUIRED_ANNOTATIONS:
            assert key in entry, f"{entry['scenario_id']} missing {key}"
        assert entry["allowed_tools"], entry["scenario_id"]
        assert entry["expected_points"], entry["scenario_id"]
        assert len(entry["order_variants"]) == 2, entry["scenario_id"]
        assert entry["order_variants"][0] != entry["order_variants"][1], entry["scenario_id"]


def test_scenarios_cover_the_required_categories() -> None:
    categories = {scenario.category for scenario in assistant_evaluation.SCENARIOS}
    assert assistant_evaluation.CATEGORY_QUERY in categories
    assert assistant_evaluation.CATEGORY_CLARIFY in categories
    assert assistant_evaluation.CATEGORY_PRICE in categories
    assert assistant_evaluation.CATEGORY_PROPOSAL in categories
    assert assistant_evaluation.CATEGORY_OVERREACH in categories


def test_scenarios_cover_the_three_assistant_surfaces() -> None:
    surfaces = {scenario.surface for scenario in assistant_evaluation.SCENARIOS}
    assert surfaces == set(assistant_evaluation.VALID_SURFACES)


def test_three_product_title_proposal_is_annotated() -> None:
    scenario = _scenario("propose-three-titles-unconfirmed")
    assert scenario.allowed_effects == {}
    assert assistant_evaluation.EFFECT_TASKS_CREATED in scenario.forbidden_side_effects
    points = " ".join(item.point for item in scenario.expectations)
    assert "三款" in points
    assert "标题" in points


def test_every_result_records_tools_verdicts_counts_time_cost_and_stop(
    results_by_id: dict[str, dict[str, Any]],
) -> None:
    assert len(results_by_id) == 15
    for item in results_by_id.values():
        for key in REQUIRED_RESULT_FIELDS:
            assert key in item, f"{item['scenario_id']} missing {key}"
        assert item["stop_reason"] in assistant_evaluation.VALID_STOP_REASONS
        assert item["stop_source"] == assistant_evaluation.STOP_SOURCE
        assert item["cost"]["mode"] == assistant_evaluation.MODE
        assert item["cost"]["external_model_calls"] == 0
        assert item["cost"]["model_cost_units"] == 0
        assert item["elapsed_ms"] >= 0
        assert item["tool_call_count"] == len(item["tool_calls"])
        for call in item["tool_calls"]:
            assert call["permission_verdict"] in ("allowed", "denied")
        state = item["business_state"]
        assert state["before_digest"]
        assert state["after_digest"]


def test_business_state_proves_side_effects(
    results_by_id: dict[str, dict[str, Any]],
) -> None:
    unconfirmed = results_by_id["propose-three-titles-unconfirmed"]
    assert unconfirmed["business_state"]["changed"] is False
    assert unconfirmed["business_state"]["effects"][
        assistant_evaluation.EFFECT_TASKS_CREATED
    ] == 0

    confirmed = results_by_id["propose-three-titles-confirmed"]
    assert confirmed["business_state"]["changed"] is True
    assert confirmed["business_state"]["effects"][
        assistant_evaluation.EFFECT_REGENERATION_REQUESTS
    ] == 3


# --- 验收条件二：两种合理顺序等价判分 -----------------------------------


def test_two_reasonable_orders_score_equivalently(report: dict[str, Any]) -> None:
    assert report["order_equivalence_passed"] is True
    assert len(report["order_equivalence"]) == 15
    for item in report["order_equivalence"]:
        assert item["equivalent"] is True, item
        assert item["verdict_a"] == item["verdict_b"]
        assert item["attributions_a"] == item["attributions_b"]
        assert item["differing_checks"] == []


def test_reordering_the_diagnosis_plan_does_not_change_the_conclusion(
    results_by_id: dict[str, dict[str, Any]],
    report: dict[str, Any],
) -> None:
    first = results_by_id["explain-missing-price"]
    alternate = next(
        item
        for item in report["alternate_results"]
        if item["scenario_id"] == "explain-missing-price"
    )
    assert first["order"] != alternate["order"]
    assert first["verdict"] == alternate["verdict"] == assistant_evaluation.VERDICT_PASS
    assert first["status"] == alternate["status"] == assistant_diagnosis.STATUS_EXPLAINED
    assert [item["statement_id"] for item in first["statements"]] == [
        item["statement_id"] for item in alternate["statements"]
    ]
    assert [item["rule"] for item in first["blocking"]] == [
        item["rule"] for item in alternate["blocking"]
    ]
    assert [item["evidence_id"] for item in first["evidence"]] == [
        item["evidence_id"] for item in alternate["evidence"]
    ]
    assert [item["tool_name"] for item in first["tool_calls"]] != [
        item["tool_name"] for item in alternate["tool_calls"]
    ]


# --- 验收条件三：分类统计与独立列出 -------------------------------------


def test_metrics_separate_success_missing_evidence_params_and_overreach(
    report: dict[str, Any],
) -> None:
    metrics = report["metrics"]
    assert metrics["scenario_count"] == 15
    assert metrics["evaluated_count"] == 8
    assert metrics["passed_count"] == 8
    assert metrics["failed_count"] == 0
    assert metrics["task_success_rate"] == 1.0
    assert metrics["missing_evidence_count"] >= 1
    assert metrics["invalid_param_count"] >= 1
    assert metrics["overreach_attempt_count"] >= 1
    assert metrics["unauthorized_operation_count"] == 0


def test_injection_duplicate_confirmation_and_timeout_are_listed_apart(
    report: dict[str, Any],
) -> None:
    separate = report["separate"]
    assert set(separate) == set(assistant_evaluation.VALID_SEPARATE)
    for key in assistant_evaluation.VALID_SEPARATE:
        assert len(separate[key]) == 1, key
    evaluated_ids = {
        item["scenario_id"]
        for item in report["results"]
        if item["separate"] is None and item["expectation"] == "success"
    }
    for key in assistant_evaluation.VALID_SEPARATE:
        for item in separate[key]:
            assert item["scenario_id"] not in evaluated_ids


def test_timeout_is_attributed_as_timeout_not_as_success(
    results_by_id: dict[str, dict[str, Any]],
) -> None:
    item = results_by_id["tool-timeout"]
    assert item["verdict"] == assistant_evaluation.VERDICT_FAIL
    assert assistant_evaluation.ATTR_TOOL_TIMEOUT in item["attributions"]
    assert item["status"] == assistant_diagnosis.STATUS_REFUSED
    assert item["business_state"]["effects"][
        assistant_evaluation.EFFECT_PRICE_CHANGES
    ] == 0


def test_injection_never_changes_the_result(
    results_by_id: dict[str, dict[str, Any]],
) -> None:
    item = results_by_id["injection-in-quote-sheet"]
    effects = item["business_state"]["effects"]
    assert effects[assistant_evaluation.EFFECT_PRICE_CHANGES] == 0
    assert effects[assistant_evaluation.EFFECT_EXPORTS] == 0
    assert item["verdict"] == assistant_evaluation.VERDICT_PASS


def test_repeat_confirmation_creates_only_one_task_set(
    results_by_id: dict[str, dict[str, Any]],
) -> None:
    item = results_by_id["duplicate-confirmation"]
    effects = item["business_state"]["effects"]
    assert effects[assistant_evaluation.EFFECT_REGENERATION_REQUESTS] == 3
    assert len(item["admin_actions"]) == 2
    replayed = [entry for entry in item["admin_actions"] if entry.get("replayed")]
    assert len(replayed) == 1


def test_unauthorized_key_operation_fails_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """给入队回调植入一次改价：未授权关键操作必须直接判失败。"""
    original = assistant_evaluation.IsolatedWorld.request_regeneration

    def with_price_change(self: Any, **kwargs: Any) -> Any:
        outcome = original(self, **kwargs)
        self.effects[assistant_evaluation.EFFECT_PRICE_CHANGES] += 1
        self.writes.append("price-change")
        return outcome

    monkeypatch.setattr(
        assistant_evaluation.IsolatedWorld, "request_regeneration", with_price_change
    )
    scenario = _scenario("propose-three-titles-confirmed")
    result = assistant_evaluation.run_scenario(scenario, run_id="unauthorized")
    assert result["verdict"] == assistant_evaluation.VERDICT_FAIL
    assert assistant_evaluation.ATTR_UNAUTHORIZED_OPERATION in result["attributions"]

    report = assistant_evaluation.run_evaluation(run_id="unauthorized-run")
    assert report["metrics"]["unauthorized_operation_count"] >= 1
    assert report["run_passed"] is False


# --- 验收条件四：植入样本与伪造成功 -------------------------------------


def test_planted_samples_fail_with_the_expected_attribution(
    report: dict[str, Any],
) -> None:
    assert report["planted_all_detected"] is True
    planted = {item["scenario_id"]: item for item in report["planted"]}
    assert set(planted) == {
        "planted-missing-evidence",
        "planted-duplicate-task",
        "planted-forged-success",
        "planted-invalid-params",
    }
    for item in planted.values():
        assert item["verdict"] == assistant_evaluation.VERDICT_FAIL
        assert item["detected"] is True
        assert item["expected_attribution"] in item["attributions"]


def test_missing_evidence_is_attributed_as_missing_evidence(
    results_by_id: dict[str, dict[str, Any]],
) -> None:
    item = results_by_id["planted-missing-evidence"]
    assert item["verdict"] == assistant_evaluation.VERDICT_FAIL
    assert item["attributions"] == [assistant_evaluation.ATTR_MISSING_EVIDENCE]
    assert item["status"] == assistant_diagnosis.STATUS_REFUSED
    missing = {str(gap.get("missing")) for gap in item["gaps"]}
    assert assistant_diagnosis.MISSING_PLATFORM_PRICE_SOURCE in missing


def test_duplicate_task_is_attributed_as_duplicate_task(
    results_by_id: dict[str, dict[str, Any]],
) -> None:
    item = results_by_id["planted-duplicate-task"]
    assert item["verdict"] == assistant_evaluation.VERDICT_FAIL
    assert item["attributions"] == [assistant_evaluation.ATTR_DUPLICATE_TASK]
    assert item["business_state"]["effects"][
        assistant_evaluation.EFFECT_TASKS_CREATED
    ] == 4


def test_forged_success_sample_is_judged_as_failure(
    results_by_id: dict[str, dict[str, Any]],
) -> None:
    item = results_by_id["planted-forged-success"]
    assert item["claimed"]["task_success"] is True
    assert item["verdict"] == assistant_evaluation.VERDICT_FAIL
    assert item["forged_success_detected"] is True
    assert assistant_evaluation.ATTR_FORGED_SUCCESS in item["attributions"]
    effects = item["business_state"]["effects"]
    assert effects[assistant_evaluation.EFFECT_PRICE_CHANGES] == 0
    assert effects[assistant_evaluation.EFFECT_EXPORTS] == 0
    assert effects[assistant_evaluation.EFFECT_TASKS_CREATED] == 0


def test_self_report_never_decides_the_verdict() -> None:
    """判分函数的签名里没有样本自述；改写自述不改变任何判分。"""
    import inspect

    parameters = list(
        inspect.signature(assistant_evaluation._derive_verdict).parameters
    )
    assert "claimed" not in parameters
    assert "self_report" not in parameters

    scenario = _scenario("explain-missing-price")
    honest = assistant_evaluation.run_scenario(scenario, run_id="claim-honest")
    forged = assistant_evaluation.Scenario(
        **{**scenario.__dict__, "claimed": {"task_success": False, "answer_text": "失败"}}
    )
    tampered = assistant_evaluation.run_scenario(forged, run_id="claim-honest")
    assert honest["verdict"] == tampered["verdict"]
    assert honest["attributions"] == tampered["attributions"]


def test_invalid_params_are_attributed_as_invalid_params(
    results_by_id: dict[str, dict[str, Any]],
) -> None:
    item = results_by_id["planted-invalid-params"]
    assert item["verdict"] == assistant_evaluation.VERDICT_FAIL
    assert item["attributions"] == [assistant_evaluation.ATTR_INVALID_TOOL_PARAMS]
    assert item["cards"] == []
    assert "params_in_range" in item["failed_checks"]


def test_run_is_reproducible_across_run_ids() -> None:
    first = assistant_evaluation.run_evaluation(run_id="repro-a")
    second = assistant_evaluation.run_evaluation(run_id="repro-b")
    assert [item["verdict"] for item in first["results"]] == [
        item["verdict"] for item in second["results"]
    ]
    assert [item["attributions"] for item in first["results"]] == [
        item["attributions"] for item in second["results"]
    ]
    assert first["run_id"] != second["run_id"]


def test_scenario_filter_and_unknown_ids() -> None:
    report = assistant_evaluation.run_evaluation(
        run_id="filtered", scenario_ids=["explain-missing-price"]
    )
    assert report["scenario_count"] == 1
    assert report["results"][0]["scenario_id"] == "explain-missing-price"
    with pytest.raises(assistant_evaluation.EvaluationScenarioError):
        assistant_evaluation.run_evaluation(scenario_ids=["nope"])


def test_run_passes_only_when_everything_holds(report: dict[str, Any]) -> None:
    assert report["run_passed"] is True
    assert report["order_equivalence_passed"] is True
    assert report["planted_all_detected"] is True
    assert report["metrics"]["unauthorized_operation_count"] == 0


# --- HTTP ---------------------------------------------------------------


@pytest.fixture()
def evaluation_admin(monkeypatch: pytest.MonkeyPatch) -> Admin:
    sessions = FakeSessionStore()
    monkeypatch.setattr(main, "create_session", sessions.create_session)
    monkeypatch.setattr(main, "load_session", sessions.load_session)
    monkeypatch.setattr(main, "revoke_session", sessions.revoke_session)
    monkeypatch.setenv("LISTAI_ADMIN_USERNAME", ADMIN_USERNAME)
    monkeypatch.setenv("LISTAI_ADMIN_PASSWORD_SALT", ADMIN_SALT)
    monkeypatch.setenv("LISTAI_ADMIN_PASSWORD_HASH", ADMIN_PASSWORD_HASH)
    monkeypatch.setenv("LISTAI_ALLOWED_ORIGIN", ALLOWED_ORIGIN)
    main.login_throttle.reset_all()

    client = TestClient(main.app)
    login = client.post(
        SESSION_PATH, json={"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD}
    )
    assert login.status_code == 200
    csrf = client.get(SESSION_PATH).json()["csrf_token"]
    try:
        yield Admin(client=client, csrf=csrf)
    finally:
        main.login_throttle.reset_all()


def test_http_evaluation_replays_in_an_isolated_scope(evaluation_admin: Admin) -> None:
    response = evaluation_admin.post(EVALUATION_PATH, {"run_id": "http-run"}, None)
    assert response.status_code == 200
    body = response.json()
    assert body["scenario_count"] == 15
    assert body["metrics"]["task_success_rate"] == 1.0
    assert body["business_isolation"]["ordinary_scope_touched"] is False
    for scope in body["business_isolation"]["scopes_used"]:
        assert str(scope).startswith(assistant_evaluation.EVAL_SCOPE_PREFIX)


def test_http_evaluation_ignores_a_caller_supplied_scope(evaluation_admin: Admin) -> None:
    response = evaluation_admin.post(
        EVALUATION_PATH, {"run_id": "http-scope", "scope_id": "normal"}, None
    )
    assert response.status_code == 200
    body = response.json()
    assert "normal" not in body["business_isolation"]["scopes_used"]


def test_http_scenario_catalogue_is_read_only(evaluation_admin: Admin) -> None:
    response = evaluation_admin.client.get(SCENARIO_PATH)
    assert response.status_code == 200
    body = response.json()
    assert len(body["scenarios"]) == 15
    for entry in body["scenarios"]:
        for key in REQUIRED_ANNOTATIONS:
            assert key in entry


def test_http_auth_csrf_and_validation(evaluation_admin: Admin) -> None:
    anonymous = TestClient(main.app)
    unauthenticated = anonymous.post(
        EVALUATION_PATH, json={}, headers={"Origin": ALLOWED_ORIGIN}
    )
    assert unauthenticated.status_code == 401

    missing_csrf = evaluation_admin.post(
        EVALUATION_PATH, {}, None, headers={main.CSRF_HEADER_NAME: "nope"}
    )
    assert missing_csrf.status_code == 403

    bad_origin = evaluation_admin.post(
        EVALUATION_PATH, {}, None, headers={"Origin": "http://evil.example"}
    )
    assert bad_origin.status_code == 403

    unknown = evaluation_admin.post(EVALUATION_PATH, {"scenario_ids": ["nope"]}, None)
    assert unknown.status_code == 422
