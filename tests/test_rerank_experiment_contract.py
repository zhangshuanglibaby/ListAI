"""任务 47 的契约测试：对照 VikingDB 可选重排序。

本文件里的「重排客户端」**全部是服务替身**：它只在进程内返回可控回包，不建立任何连接、
不读取任何密钥、不调用任何模型。替身表现只用来验证本模块的闸门、回退与口径，
**不构成任何真实提升的证据**。
"""

from __future__ import annotations

import ast
import dataclasses
import inspect
import math
from pathlib import Path
from typing import Any

import pytest

from app import rerank_experiment, retrieval_evaluation
import app.main as main

MODULE_PATH = Path(rerank_experiment.__file__).resolve()
MAIN_PATH = Path(main.__file__).resolve()

# --- 源码层面钉住：不联网、不落文件、不落库、不迁移向量、不复用方舟凭据 ----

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
    "sqlalchemy",
    "pgvector",
)

# 方舟凭据与 SDK 一律不得出现在本模块里：不假设复用方舟密钥。
FORBIDDEN_CREDENTIAL_TOKENS = (
    "LISTAI_ARK_BASE_URL",
    "LISTAI_ARK_API_KEY",
    "LISTAI_ARK_MODEL",
    "volcengine",
    "ark_runtime",
)

ALLOWED_IMPORTS = {"retrieval_evaluation"}
UPSTREAM_ATTRIBUTES = {
    "retrieval_evaluation": {
        "CHUNK_BY_ID",
        "CORPUS_VERSION",
        "DATASET_VERSION",
        "EvaluationDatasetError",
        "EvaluationRequestError",
        "QUESTIONS",
        "QUESTION_BY_ID",
        "STATUS_UNTESTED",
        "STRATEGY_BY_ID",
        "VISIBLE_CHUNK_IDS",
        "run_question",
        "select_final_evidence",
    }
}
FORBIDDEN_CALL_NAMES = {"eval", "exec", "compile", "__import__"}
FORBIDDEN_IMPORT_NAMES = {
    "importlib",
    "subprocess",
    "pickle",
    "marshal",
    "socket",
    "urllib",
    "http",
    "requests",
    "httpx",
}

SECRET_VALUE = "vikingdb-dedicated-secret-value"

ALL_VISIBLE_IDS = sorted(retrieval_evaluation.VISIBLE_CHUNK_IDS)
FILTERED_OUT_IDS = sorted(retrieval_evaluation.FILTERED_OUT_CHUNK_IDS)
ANSWERABLE_IDS = [
    item.question_id
    for item in retrieval_evaluation.QUESTIONS
    if retrieval_evaluation.run_question(item.question_id, "e4_hybrid")["answerable"]
]
UNANSWERABLE_IDS = [
    item.question_id
    for item in retrieval_evaluation.QUESTIONS
    if not retrieval_evaluation.run_question(item.question_id, "e4_hybrid")["answerable"]
]
DEGRADED_IDS = [
    item.question_id
    for item in retrieval_evaluation.QUESTIONS
    if retrieval_evaluation.run_question(item.question_id, "e4_hybrid")["degraded"]
]
SINGLE_QUESTION = "Q-001"
WIDE_QUESTION = "Q-046"
UNANSWERABLE_QUESTION = UNANSWERABLE_IDS[0]
DEGRADED_QUESTION = "Q-036"


def _module_source() -> str:
    return MODULE_PATH.read_text(encoding="utf-8")


# --- 服务替身 -----------------------------------------------------------


class ServiceDouble:
    """进程内的重排服务替身；只记录收到的载荷并按预设模式回包。"""

    client_kind = "service_double"

    def __init__(self, mode: str = "reverse", response: Any = None) -> None:
        self.mode = mode
        self.response = response
        self.calls: list[rerank_experiment.RerankRequest] = []

    def rerank(self, request: rerank_experiment.RerankRequest) -> Any:
        self.calls.append(request)
        if self.mode == "timeout":
            raise rerank_experiment.RerankTimeout("替身：约定时间内没有返回")
        if self.mode == "unavailable":
            raise RuntimeError("替身：服务不可用")
        if self.mode == "fixed":
            return self.response
        count = len(request.documents)
        if self.mode == "reverse":
            return {"results": [{"index": index, "score": float(index)} for index in range(count)]}
        if self.mode == "ties":
            return {"results": [{"index": index, "score": 1.0} for index in range(count)]}
        raise AssertionError(f"未知的替身模式：{self.mode}")

    @property
    def sent_documents(self) -> list[str]:
        return [document for call in self.calls for document in call.documents]

    @property
    def sent_queries(self) -> list[str]:
        return [call.query for call in self.calls]


# --- 夹具 ---------------------------------------------------------------


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """每个用例都从「关闭 + 未授权 + 无凭据 + 无客户端」开始。"""
    for name in (
        rerank_experiment.ENABLED_ENV,
        rerank_experiment.OUTBOUND_ENV,
        rerank_experiment.CREDENTIAL_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    rerank_experiment.bind_client(None)


@pytest.fixture
def authorized(monkeypatch: pytest.MonkeyPatch) -> None:
    """打开全部三道环境闸门；片段级白名单仍由用例显式给出。"""
    monkeypatch.setenv(rerank_experiment.ENABLED_ENV, "1")
    monkeypatch.setenv(rerank_experiment.OUTBOUND_ENV, "true")
    monkeypatch.setenv(rerank_experiment.CREDENTIAL_ENV, SECRET_VALUE)


def _run(
    double: ServiceDouble | None = None,
    *,
    question_ids: list[str] | None = None,
    allowed: list[str] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    return rerank_experiment.run_experiment(
        question_ids=question_ids if question_ids is not None else [SINGLE_QUESTION],
        client=double,
        outbound_allowed_chunk_ids=allowed if allowed is not None else ALL_VISIBLE_IDS,
        **kwargs,
    )


# --- 结构：模块边界 -----------------------------------------------------


def test_module_has_no_duplicate_top_level_names() -> None:
    tree = ast.parse(_module_source())
    names: list[str] = []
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
    assert duplicates == []


def test_module_never_writes_or_reaches_outside() -> None:
    source = _module_source()
    for token in FORBIDDEN_SOURCE_TOKENS:
        assert token not in source, token


def test_module_never_reuses_the_ark_credentials() -> None:
    source = _module_source()
    for token in FORBIDDEN_CREDENTIAL_TOKENS:
        assert token not in source, token


def test_module_imports_only_the_evaluation_module() -> None:
    tree = ast.parse(_module_source())
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level > 0:
                if node.module:
                    imported.add(node.module.split(".")[0])
                else:
                    imported.update(alias.name.split(".")[0] for alias in node.names)
            else:
                assert node.module is None or not node.module.startswith("app"), node.module
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("app"), alias.name
                assert alias.name.split(".")[0] not in FORBIDDEN_IMPORT_NAMES, alias.name
    assert imported == ALLOWED_IMPORTS


def test_module_only_calls_the_public_read_functions() -> None:
    tree = ast.parse(_module_source())
    used: dict[str, set[str]] = {name: set() for name in UPSTREAM_ATTRIBUTES}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id in used:
                used[node.value.id].add(node.attr)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in FORBIDDEN_CALL_NAMES, node.func.id
    for module_name, attributes in used.items():
        assert attributes == UPSTREAM_ATTRIBUTES[module_name], (
            module_name,
            sorted(attributes ^ UPSTREAM_ATTRIBUTES[module_name]),
        )
    # 上游只用到公开面：没有任何下划线开头的属性。
    assert all(not name.startswith("_") for name in used["retrieval_evaluation"])


def test_module_ships_no_client_implementation() -> None:
    tree = ast.parse(_module_source())
    declaring: list[str] = []
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        for inner in node.body:
            if not isinstance(inner, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if inner.name != "rerank":
                continue
            declaring.append(node.name)
            # 只允许协议声明：函数体必须是省略号，没有任何实现。
            body = [item for item in inner.body if not isinstance(item, ast.Expr) or not (
                isinstance(item.value, ast.Constant) and item.value.value is Ellipsis
            )]
            assert body == [], node.name
    assert declaring == ["RerankClient"]
    assert rerank_experiment._BOUND_CLIENT is None
    assert rerank_experiment.guarantees()["ships_no_client_implementation"] is True
    assert rerank_experiment.RerankRequest.__dataclass_fields__.keys() == {
        "model_id",
        "query",
        "documents",
        "timeout_seconds",
    }


def test_core_application_does_not_import_the_experiment() -> None:
    tree = ast.parse(MAIN_PATH.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module != "rerank_experiment"
            for alias in node.names:
                assert alias.name != "rerank_experiment"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert "rerank_experiment" not in alias.name
    paths = main.app.openapi()["paths"]
    assert not any("rerank" in path.lower() for path in paths)


def test_upstream_evaluation_module_is_untouched() -> None:
    """E5 在上游评测台里仍然是未测；本模块不改动上游的任何策略状态。"""
    strategy = retrieval_evaluation.STRATEGY_BY_ID["e5_rerank"]
    assert strategy.status == retrieval_evaluation.STATUS_UNTESTED
    assert rerank_experiment.EXPERIMENT_STRATEGY_ID == "e5_rerank"


# --- 常量与保证 ---------------------------------------------------------


def test_self_made_constants_match_upstream() -> None:
    assert rerank_experiment.BASELINE_STRATEGY_ID == retrieval_evaluation.STRATEGY_E4
    assert rerank_experiment.EXPERIMENT_STRATEGY_ID == retrieval_evaluation.STRATEGY_E5
    assert rerank_experiment.RECALL_CUTOFF == retrieval_evaluation.RECALL_CUTOFF
    assert rerank_experiment.PRECISION_CUTOFF == retrieval_evaluation.PRECISION_CUTOFF
    assert rerank_experiment.NDCG_CUTOFF == retrieval_evaluation.NDCG_CUTOFF
    assert rerank_experiment.FUSED_LIMIT == retrieval_evaluation.FUSED_LIMIT
    assert rerank_experiment.FINAL_MIN_EVIDENCE == retrieval_evaluation.FINAL_MIN_EVIDENCE
    assert rerank_experiment.FINAL_MAX_EVIDENCE == retrieval_evaluation.FINAL_MAX_EVIDENCE
    assert rerank_experiment.MODEL_ID == "base-multilingual-rerank"
    assert rerank_experiment.PROVIDER == "vikingdb"


def test_fallback_codes_are_unique_and_all_documented() -> None:
    codes = [
        value
        for name, value in vars(rerank_experiment).items()
        if name.isupper()
        and isinstance(value, str)
        and value.isupper()
        and value in rerank_experiment.FALLBACK_MESSAGES
    ]
    assert sorted(set(codes)) == sorted(rerank_experiment.FALLBACK_MESSAGES)
    assert len(codes) == len(set(codes))
    for message in rerank_experiment.FALLBACK_MESSAGES.values():
        assert message


def test_guarantees_pin_the_boundaries() -> None:
    guarantees = rerank_experiment.guarantees()
    for name in (
        "disabled_by_default",
        "outbound_not_authorized_by_default",
        "ships_no_client_implementation",
        "module_performs_no_external_call",
        "no_business_module_imported",
        "no_database_engine",
        "no_business_store_writes",
        "no_file_writes",
        "no_vector_data_migration",
        "ark_credentials_not_reused",
        "credential_value_never_read",
        "only_allowlisted_fragments_may_leave",
        "fragments_outside_filter_scope_never_sent",
        "no_internal_identifiers_in_outbound_payload",
        "annotations_never_enter_outbound_payload",
        "annotations_never_enter_ranking",
        "added_candidates_are_refused",
        "out_of_scope_results_are_refused",
        "invalid_ranking_falls_back_to_rrf",
        "timeout_falls_back_to_rrf",
        "fallback_reason_is_always_reported",
        "fallback_is_never_counted_as_e5_success",
        "baseline_unchanged_when_disabled",
        "stand_in_result_is_never_reported_as_improvement",
        "upstream_evaluation_module_unmodified",
    ):
        assert guarantees[name] is True, name
    assert guarantees["real_improvement_measured"] is False
    for name in (
        "may_change_price",
        "may_confirm_facts",
        "may_approve",
        "may_export",
        "may_download",
        "may_publish",
    ):
        assert guarantees[name] is False, name


# --- 闸门 ---------------------------------------------------------------


def test_everything_is_off_by_default() -> None:
    assert rerank_experiment.service_enabled() is False
    assert rerank_experiment.outbound_authorized() is False
    assert rerank_experiment.credential_configured() is False
    assert rerank_experiment.readiness()["ready"] is False
    assert rerank_experiment.readiness()["blockers"] == [
        rerank_experiment.SERVICE_DISABLED,
        rerank_experiment.OUTBOUND_NOT_AUTHORIZED,
        rerank_experiment.CREDENTIAL_NOT_CONFIGURED,
        rerank_experiment.CLIENT_UNAVAILABLE,
    ]


def test_switch_values_are_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    for value in ("1", "true", "TRUE", "yes", "on"):
        monkeypatch.setenv(rerank_experiment.ENABLED_ENV, value)
        assert rerank_experiment.service_enabled() is True
    for value in ("", "0", "false", "no", "off", "enabled", "2"):
        monkeypatch.setenv(rerank_experiment.ENABLED_ENV, value)
        assert rerank_experiment.service_enabled() is False


def test_readiness_never_claims_permission_price_or_availability(
    authorized: None,
) -> None:
    double = ServiceDouble()
    report = rerank_experiment.readiness(double)
    assert report["ready"] is True
    assert report["blockers"] == []
    assert report["permission_verified"] == "untested"
    assert report["pricing"] == "unknown"
    assert report["model_availability"] == "untested"
    assert report["ark_credentials_reused"] is False
    assert report["credential_env"] == rerank_experiment.CREDENTIAL_ENV
    assert SECRET_VALUE not in repr(report)


def test_credential_is_checked_for_presence_only(authorized: None) -> None:
    assert rerank_experiment.credential_configured() is True
    source = inspect.getsource(rerank_experiment.credential_configured)
    assert "bool(" in source
    assert "return os.environ" not in source
    assert SECRET_VALUE not in source


def test_each_gate_alone_blocks_every_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """四道闸门任一缺失都不发送任何资料。"""
    cases = (
        ("enabled", rerank_experiment.ENABLED_ENV, rerank_experiment.SERVICE_DISABLED),
        ("outbound", rerank_experiment.OUTBOUND_ENV, rerank_experiment.OUTBOUND_NOT_AUTHORIZED),
        ("credential", rerank_experiment.CREDENTIAL_ENV, rerank_experiment.CREDENTIAL_NOT_CONFIGURED),
    )
    for _name, env_name, code in cases:
        for name in (
            rerank_experiment.ENABLED_ENV,
            rerank_experiment.OUTBOUND_ENV,
            rerank_experiment.CREDENTIAL_ENV,
        ):
            monkeypatch.setenv(name, "1")
        monkeypatch.delenv(env_name, raising=False)
        double = ServiceDouble()
        report = _run(double, question_ids=[SINGLE_QUESTION, WIDE_QUESTION])
        assert double.calls == []
        assert report["outbound"]["dispatched_question_count"] == 0
        assert report["outbound"]["dispatched_document_count"] == 0
        for item in report["results"]:
            assert item["dispatched"] is False
            assert item["outbound"]["document_count"] == 0
            assert item["outbound"]["document_ids"] == []
            assert item["rerank_applied"] is False
            assert item["fallback_reason"] == code
            assert item["counted_as_e5_success"] is False
            assert item["final_ranking"] == item["baseline_ranking"]
        monkeypatch.setenv(env_name, "1")


def test_missing_client_blocks_every_dispatch(authorized: None) -> None:
    report = _run(None, question_ids=[SINGLE_QUESTION, WIDE_QUESTION])
    assert report["outbound"]["dispatched_question_count"] == 0
    assert report["provider"]["client_bound"] is False
    for item in report["results"]:
        assert item["fallback_reason"] == rerank_experiment.CLIENT_UNAVAILABLE
        assert item["counted_as_e5_success"] is False


def test_bound_client_is_used_when_no_client_is_passed(authorized: None) -> None:
    double = ServiceDouble(mode="ties")
    rerank_experiment.bind_client(double)
    try:
        report = _run(None)
    finally:
        rerank_experiment.bind_client(None)
    assert len(double.calls) == 1
    assert report["provider"]["client_kind"] == "service_double"


# --- AC1：默认关闭、单独核实、不复用方舟密钥 ----------------------------


def test_disabled_run_sends_nothing_and_keeps_e4_usable() -> None:
    double = ServiceDouble()
    report = _run(double, question_ids=ANSWERABLE_IDS)
    assert double.calls == []
    assert double.sent_documents == []
    assert double.sent_queries == []
    assert report["outbound"]["dispatched_question_count"] == 0
    assert report["summary"]["dispatched_count"] == 0
    assert report["summary"]["e5_success_count"] == 0
    assert report["summary"]["order_changed_count"] == 0
    assert report["summary"]["fallback_reasons"] == {
        rerank_experiment.SERVICE_DISABLED: len(ANSWERABLE_IDS)
    }
    for item in report["results"]:
        assert item["final_ranking"] == item["baseline_ranking"]
        assert item["final_visible"] == item["baseline_visible"]
        assert item["metric_deltas"] == {
            "recall_at_5": 0.0,
            "precision_at_k": 0.0,
            "reciprocal_rank": 0.0,
            "ndcg": 0.0,
        }


def test_baseline_metrics_match_the_upstream_bench_on_all_fifty_questions() -> None:
    """本模块自带的指标实现必须与 #42 评测台逐字一致。"""
    for question in retrieval_evaluation.QUESTIONS:
        upstream = retrieval_evaluation.run_question(question.question_id, "e4_hybrid")
        relevant = {
            str(item["chunk_id"]): int(item["grade"]) for item in upstream["relevant"]
        }
        mine = rerank_experiment.retrieval_metrics(list(upstream["ranking"]), relevant)
        if not upstream["answerable"]:
            continue
        assert mine["hit_ranks"] == upstream["hit_ranks"], question.question_id
        assert mine["missed_chunks"] == upstream["missed_chunks"], question.question_id
        assert mine["low_rank_chunks"] == upstream["low_rank_chunks"], question.question_id
        assert mine["recall_at_5"] == upstream["recall_at_5"], question.question_id
        assert mine["precision_at_k"] == upstream["precision_at_k"], question.question_id
        assert mine["reciprocal_rank"] == upstream["reciprocal_rank"], question.question_id
        assert mine["ndcg"] == upstream["ndcg"], question.question_id


def test_untested_items_cover_permission_credential_cost_and_model() -> None:
    report = _run(None)
    items = [entry["item"] for entry in report["untested"]]
    joined = " ".join(items)
    for keyword in ("权限", "凭据", "费用", "base-multilingual-rerank", "真实重排质量", "延迟"):
        assert keyword in joined, keyword
    for entry in report["untested"]:
        assert entry["reason"]


# --- AC2：只发允许外发的候选片段，不迁移向量数据 ------------------------


def test_only_allowlisted_fragments_may_leave(authorized: None) -> None:
    double = ServiceDouble(mode="ties")
    entry = retrieval_evaluation.run_question(SINGLE_QUESTION, "e4_hybrid")
    candidates = list(entry["ranking"])
    partial = candidates[:-1]
    report = _run(double, allowed=partial)
    assert double.calls == []
    assert report["results"][0]["fallback_reason"] == rerank_experiment.OUTBOUND_SCOPE_VIOLATION
    assert report["results"][0]["outbound"]["document_count"] == 0
    assert report["outbound"]["allowed_chunk_ids"] == sorted(partial)


def test_empty_allowlist_sends_nothing(authorized: None) -> None:
    double = ServiceDouble(mode="ties")
    report = _run(double, allowed=[])
    assert double.calls == []
    assert report["results"][0]["fallback_reason"] == rerank_experiment.OUTBOUND_SCOPE_VIOLATION


def test_fragments_outside_the_filter_scope_are_never_sent() -> None:
    assert FILTERED_OUT_IDS
    for chunk_id in FILTERED_OUT_IDS:
        assert (
            rerank_experiment._outbound_gate([chunk_id], frozenset(ALL_VISIBLE_IDS))
            == rerank_experiment.OUTBOUND_SCOPE_VIOLATION
        )
    assert (
        rerank_experiment._outbound_gate([ALL_VISIBLE_IDS[0]], frozenset(ALL_VISIBLE_IDS))
        == ""
    )


def test_outbound_payload_carries_no_identifiers_or_annotations(authorized: None) -> None:
    double = ServiceDouble(mode="ties")
    report = _run(double, question_ids=[SINGLE_QUESTION, WIDE_QUESTION])
    assert len(double.calls) == 2
    for request in double.calls:
        assert isinstance(request, rerank_experiment.RerankRequest)
        assert request.model_id == rerank_experiment.MODEL_ID
        assert request.timeout_seconds == rerank_experiment.DEFAULT_TIMEOUT_SECONDS
        payload = request.query + "".join(request.documents)
        for chunk_id in ALL_VISIBLE_IDS + FILTERED_OUT_IDS:
            assert chunk_id not in payload
        assert "CHK-" not in payload
        for word in ("grade", "relevant", "annotation", "required_claim"):
            assert word not in payload
    for item in report["results"]:
        assert item["outbound"]["document_ids"] == item["baseline_ranking"]


def test_outbound_documents_are_bounded_and_truncation_is_reported(
    authorized: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rerank_experiment, "MAX_DOCUMENT_CHARS", 20)
    double = ServiceDouble(mode="ties")
    report = _run(double)
    request = double.calls[0]
    assert all(len(document) <= 20 for document in request.documents)
    entry = report["results"][0]
    assert entry["outbound"]["truncated_chunk_ids"]
    assert set(entry["outbound"]["truncated_chunk_ids"]) <= set(entry["baseline_ranking"])


def test_annotations_never_enter_the_outbound_payload_or_the_ranking(
    authorized: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    double = ServiceDouble(mode="reverse")
    before = _run(double, question_ids=ANSWERABLE_IDS)

    poisoned: dict[str, Any] = {}
    for question_id, annotation in retrieval_evaluation._ANNOTATIONS.items():
        if not annotation.answerable:
            poisoned[question_id] = annotation
            continue
        upstream = retrieval_evaluation.run_question(question_id, "e4_hybrid")
        taken = {str(item["chunk_id"]) for item in upstream["relevant"]} | set(
            upstream["ranking"]
        )
        extra = next(
            chunk_id for chunk_id in ALL_VISIBLE_IDS if chunk_id not in taken
        )
        poisoned[question_id] = dataclasses.replace(
            annotation,
            relevant_chunks=annotation.relevant_chunks + ((extra, 1),),
        )
    monkeypatch.setattr(retrieval_evaluation, "_ANNOTATIONS", poisoned)

    after_double = ServiceDouble(mode="reverse")
    after = _run(after_double, question_ids=ANSWERABLE_IDS)

    assert [call.documents for call in double.calls] == [
        call.documents for call in after_double.calls
    ]
    assert [call.query for call in double.calls] == [
        call.query for call in after_double.calls
    ]
    for left, right in zip(before["results"], after["results"], strict=True):
        assert left["outbound"]["payload_digest"] == right["outbound"]["payload_digest"]
        assert left["final_ranking"] == right["final_ranking"]
        assert left["final_visible"] == right["final_visible"]
        assert left["order_changed"] == right["order_changed"]
    # 标注确实被换掉了：指标必须跟着变。
    assert any(
        left["baseline_metrics"] != right["baseline_metrics"]
        for left, right in zip(before["results"], after["results"], strict=True)
    )


def test_no_vector_data_is_migrated_or_written() -> None:
    source = _module_source()
    for token in ("pgvector", "embedding", "create_database_engine", "alembic"):
        assert token not in source, token
    assert rerank_experiment.guarantees()["no_vector_data_migration"] is True
    assert rerank_experiment.guarantees()["no_database_engine"] is True


# --- AC3：拒绝新增候选与越界结果；异常回退且不计成功 --------------------


def test_normal_rerank_reorders_and_reports_positions(authorized: None) -> None:
    double = ServiceDouble(mode="reverse")
    report = _run(double, question_ids=[SINGLE_QUESTION, WIDE_QUESTION])
    assert len(double.calls) == 2
    for item in report["results"]:
        assert item["dispatched"] is True
        assert item["rerank_applied"] is True
        assert item["fallback_reason"] == ""
        assert item["final_ranking"] == list(reversed(item["baseline_ranking"]))
        assert item["order_changed"] is True
        assert item["top1_changed"] is True
        assert len(item["position_changes"]) == len(item["baseline_ranking"])
        assert item["counted_as_e5_success"] is True
        assert item["outbound"]["document_count"] == len(item["baseline_ranking"])
    assert report["summary"]["rerank_applied_count"] == 2
    assert report["summary"]["e5_success_count"] == 2
    assert report["summary"]["fallback_count"] == 0
    assert report["summary"]["order_changed_count"] == 2


def test_ties_preserve_the_original_rrf_order(authorized: None) -> None:
    double = ServiceDouble(mode="ties")
    report = _run(double, question_ids=[SINGLE_QUESTION, WIDE_QUESTION])
    for item in report["results"]:
        assert item["rerank_applied"] is True
        assert item["final_ranking"] == item["baseline_ranking"]
        assert item["order_changed"] is False
        assert item["position_changes"] == []


def test_final_visible_follows_the_three_to_five_rule(authorized: None) -> None:
    double = ServiceDouble(mode="reverse")
    report = _run(double, question_ids=ANSWERABLE_IDS)
    for item in report["results"]:
        expected = item["final_ranking"][: rerank_experiment.FINAL_MAX_EVIDENCE]
        assert item["final_visible"] == expected
        assert len(item["final_visible"]) <= rerank_experiment.FINAL_MAX_EVIDENCE
        assert item["final_visible"] == item["final_ranking"][: len(item["final_visible"])]


def test_timeout_falls_back_to_rrf_and_is_not_e5_success(authorized: None) -> None:
    double = ServiceDouble(mode="timeout")
    report = _run(double, question_ids=[SINGLE_QUESTION, WIDE_QUESTION])
    assert len(double.calls) == 2
    for item in report["results"]:
        assert item["dispatched"] is True
        assert item["rerank_applied"] is False
        assert item["fallback_reason"] == rerank_experiment.RERANK_TIMEOUT
        assert item["fallback_detail"]
        assert item["counted_as_e5_success"] is False
        assert item["final_ranking"] == item["baseline_ranking"]
        assert item["final_visible"] == item["baseline_visible"]
        assert item["order_changed"] is False
    assert report["summary"]["e5_success_count"] == 0
    assert report["summary"]["fallback_reasons"] == {
        rerank_experiment.RERANK_TIMEOUT: 2
    }


def test_unavailable_service_falls_back_without_leaking_upstream_detail(
    authorized: None,
) -> None:
    double = ServiceDouble(mode="unavailable")
    report = _run(double)
    item = report["results"][0]
    assert item["fallback_reason"] == rerank_experiment.RERANK_UNAVAILABLE
    assert item["counted_as_e5_success"] is False
    assert item["final_ranking"] == item["baseline_ranking"]
    assert "替身：服务不可用" not in item["fallback_detail"]
    assert "RuntimeError" in item["fallback_detail"]


@pytest.mark.parametrize(
    ("response", "code"),
    [
        ({"results": [{"index": 0, "score": 1.0}, {"index": 4, "score": 0.5}]}, "OUT_OF_SCOPE"),
        ({"results": [{"index": -1, "score": 1.0}]}, "OUT_OF_SCOPE"),
        ({"results": [{"index": 0, "score": 1.0, "chunk_id": "CHK-E01"}]}, "OUT_OF_SCOPE"),
        ({"results": [{"index": 0, "score": 1.0}], "extra": []}, "OUT_OF_SCOPE"),
        ({"results": [{"index": 0, "score": 1.0}, {"index": 0, "score": 0.5}]}, "INVALID"),
        ({"results": [{"index": 0, "score": float("nan")}]}, "INVALID"),
        ({"results": [{"index": 0, "score": float("inf")}]}, "INVALID"),
        ({"results": [{"index": 0, "score": "1.0"}]}, "INVALID"),
        ({"results": [{"index": 0.5, "score": 1.0}]}, "INVALID"),
        ({"results": [{"index": True, "score": 1.0}]}, "INVALID"),
        ({"results": [{"index": 0}]}, "INVALID"),
        ({"results": ["CHK-E01"]}, "INVALID"),
        ({"results": "CHK-E01"}, "INVALID"),
        ("CHK-E01", "INVALID"),
        ({"results": []}, "INCOMPLETE"),
        ({"results": [{"index": 0, "score": 1.0}]}, "INCOMPLETE"),
    ],
)
def test_illegal_fragments_and_rankings_are_refused(
    authorized: None, response: Any, code: str
) -> None:
    double = ServiceDouble(mode="fixed", response=response)
    report = _run(double)
    item = report["results"][0]
    expected = {
        "OUT_OF_SCOPE": rerank_experiment.RERANK_RESULT_OUT_OF_SCOPE,
        "INVALID": rerank_experiment.RERANK_RESULT_INVALID,
        "INCOMPLETE": rerank_experiment.RERANK_RESULT_INCOMPLETE,
    }[code]
    assert item["rerank_applied"] is False
    assert item["fallback_reason"] == expected
    assert item["counted_as_e5_success"] is False
    assert item["final_ranking"] == item["baseline_ranking"]
    assert item["final_visible"] == item["baseline_visible"]


def test_added_candidate_is_never_appended_to_the_ranking(authorized: None) -> None:
    """越界回包不能把候选集变大：一个都不能多。"""
    entry = retrieval_evaluation.run_question(SINGLE_QUESTION, "e4_hybrid")
    count = len(entry["ranking"])
    double = ServiceDouble(
        mode="fixed",
        response={"results": [{"index": index, "score": 1.0} for index in range(count + 3)]},
    )
    report = _run(double)
    item = report["results"][0]
    assert item["fallback_reason"] == rerank_experiment.RERANK_RESULT_OUT_OF_SCOPE
    assert len(item["final_ranking"]) == count
    assert set(item["final_ranking"]) == set(entry["ranking"])


def test_validated_order_accepts_a_bare_sequence(authorized: None) -> None:
    order, code, detail = rerank_experiment.validated_order(
        [{"index": 0, "score": 0.1}, {"index": 1, "score": 0.9}], 2
    )
    assert order == [1, 0]
    assert code == ""
    assert detail == ""


def test_unanswerable_and_degraded_questions_never_count_as_e5_success(
    authorized: None,
) -> None:
    double = ServiceDouble(mode="reverse")
    report = _run(double, question_ids=[UNANSWERABLE_QUESTION, DEGRADED_QUESTION])
    by_id = {item["question_id"]: item for item in report["results"]}
    unanswerable = by_id[UNANSWERABLE_QUESTION]
    assert unanswerable["answerable"] is False
    assert unanswerable["retrieval_applicable"] is False
    assert unanswerable["baseline_metrics"] is None
    assert unanswerable["experiment_metrics"] is None
    assert unanswerable["metric_deltas"] is None
    assert unanswerable["counted_as_e5_success"] is False
    degraded = by_id[DEGRADED_QUESTION]
    assert degraded["degraded"] is True
    assert degraded["counted_as_e5_success"] is False
    assert report["summary"]["degraded_question_ids"] == [DEGRADED_QUESTION]
    assert DEGRADED_QUESTION not in report["summary"]["comparable_question_ids"]


# --- AC4：固定相同语料比较排名，不把替身当真实提升 ----------------------


def test_same_corpus_and_same_input_give_the_same_ranking(authorized: None) -> None:
    first = _run(ServiceDouble(mode="reverse"), question_ids=ANSWERABLE_IDS)
    second = _run(ServiceDouble(mode="reverse"), question_ids=ANSWERABLE_IDS)
    assert first["corpus"]["digest"] == second["corpus"]["digest"]
    assert first["corpus"]["digest"] == rerank_experiment.corpus_digest()
    assert first["corpus"]["version"] == retrieval_evaluation.CORPUS_VERSION
    assert first["corpus"]["visible_chunk_count"] == len(ALL_VISIBLE_IDS)
    assert rerank_experiment.comparable_view(first) == rerank_experiment.comparable_view(
        second
    )


def test_corpus_digest_tracks_the_visible_corpus() -> None:
    assert rerank_experiment.corpus_digest() == rerank_experiment.corpus_digest()
    assert len(rerank_experiment.corpus_digest()) == 64


def test_report_never_claims_a_real_improvement(authorized: None) -> None:
    double = ServiceDouble(mode="reverse")
    report = _run(double, question_ids=ANSWERABLE_IDS)
    evidence = report["evidence"]
    assert evidence["client_kind"] == "service_double"
    assert evidence["client_injected"] is True
    assert evidence["module_ships_no_client"] is True
    assert evidence["module_performs_no_external_call"] is True
    assert evidence["real_service_called"] == "unknown"
    assert evidence["real_improvement_measured"] is False
    assert evidence["counts_as_real_improvement"] is False
    assert evidence["improvement_claim"] == "not_measured"
    assert "替身" in evidence["note"]
    assert report["summary"]["claims_real_improvement"] is False
    assert report["guarantees"]["real_improvement_measured"] is False
    assert report["guarantees"]["stand_in_result_is_never_reported_as_improvement"] is True


def test_cost_and_latency_are_not_fabricated(authorized: None) -> None:
    report = _run(ServiceDouble(mode="reverse"), question_ids=[SINGLE_QUESTION])
    item = report["results"][0]
    assert item["cost"]["known"] is False
    assert item["cost"]["amount"] is None
    assert item["cost"]["currency"] is None
    assert item["latency_source"] == "injected_client_wall_clock"
    assert isinstance(item["latency_ms"], float)
    disabled = _run(None, question_ids=[SINGLE_QUESTION])
    assert disabled["results"][0]["latency_ms"] is None
    assert disabled["results"][0]["latency_source"] == ""


def test_zero_denominator_is_not_applicable_both_ways() -> None:
    empty = rerank_experiment.retrieval_metrics([], {})
    assert empty["recall_at_5"]["denominator"] == 0
    assert empty["recall_at_5"]["rate"] is None
    assert empty["precision_at_k"]["rate"] is None
    assert empty["ndcg"] is None
    filled = rerank_experiment.retrieval_metrics(["CHK-E01"], {"CHK-E01": 3})
    assert filled["recall_at_5"]["denominator"] > 0
    assert filled["recall_at_5"]["rate"] is not None
    assert filled["ndcg"] is not None
    assert rerank_experiment._aggregate([])["recall_at_5"]["rate"] is None
    assert rerank_experiment._aggregate([])["reciprocal_rank"]["mean"] is None


# --- 参数校验 -----------------------------------------------------------


def test_question_selection_and_validation(authorized: None) -> None:
    double = ServiceDouble(mode="ties")
    everything = rerank_experiment.run_experiment(
        client=double, outbound_allowed_chunk_ids=ALL_VISIBLE_IDS
    )
    assert everything["summary"]["question_count"] == 50
    rejected = ServiceDouble(mode="ties")
    for bad in (["Q-999"], ["Q-001", "Q-001"], [""], [123], "Q-001", {"a": 1}, [], 42):
        with pytest.raises(rerank_experiment.ExperimentRequestError):
            rerank_experiment.run_experiment(
                question_ids=bad,
                client=rejected,
                outbound_allowed_chunk_ids=ALL_VISIBLE_IDS,
            )
    assert rejected.calls == []


def test_allowlist_validation(authorized: None) -> None:
    double = ServiceDouble(mode="ties")
    for bad in ("CHK-E01", {"CHK-E01": True}, ["CHK-NOPE"], [""], [123], 42):
        with pytest.raises(rerank_experiment.ExperimentRequestError):
            rerank_experiment.run_experiment(
                question_ids=[SINGLE_QUESTION],
                client=double,
                outbound_allowed_chunk_ids=bad,
            )
    assert double.calls == []
    # 片段级白名单默认是空的：不给就一个都不发。
    report = rerank_experiment.run_experiment(
        question_ids=[SINGLE_QUESTION], client=double
    )
    assert double.calls == []
    assert report["results"][0]["fallback_reason"] == rerank_experiment.OUTBOUND_SCOPE_VIOLATION


def test_timeout_validation(authorized: None) -> None:
    double = ServiceDouble(mode="ties")
    for bad in (0, -1, 31, float("nan"), float("inf"), "5", True, None):
        with pytest.raises(rerank_experiment.ExperimentRequestError):
            rerank_experiment.run_experiment(
                question_ids=[SINGLE_QUESTION],
                client=double,
                outbound_allowed_chunk_ids=ALL_VISIBLE_IDS,
                timeout_seconds=bad,
            )
    assert double.calls == []
    report = _run(double, timeout_seconds=1.5)
    assert report["experiment"]["timeout_seconds"] == 1.5
    assert double.calls[0].timeout_seconds == 1.5


def test_run_id_is_echoed_when_given() -> None:
    report = rerank_experiment.run_experiment(question_ids=[SINGLE_QUESTION], run_id="fixed-1")
    assert report["run_id"] == "fixed-1"
    assert len(rerank_experiment.run_experiment(question_ids=[SINGLE_QUESTION])["run_id"]) == 12


def test_report_is_json_serializable(authorized: None) -> None:
    import json

    report = _run(ServiceDouble(mode="reverse"), question_ids=ANSWERABLE_IDS)
    payload = json.dumps(report, ensure_ascii=False)
    assert SECRET_VALUE not in payload
    assert math.isfinite(report["results"][0]["latency_ms"])
