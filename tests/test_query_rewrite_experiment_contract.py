"""任务 48 的契约测试：对照跨语言查询改写。

本文件里的「改写客户端」**全部是服务替身**：它只在进程内返回可控回包，不建立任何连接、
不读取任何密钥、不调用任何模型。替身表现只用来验证本模块的闸门、范围分类、关键条件核对、
回退与口径，**不构成任何真实提升的证据**。
"""

from __future__ import annotations

import ast
import dataclasses
import inspect
import json
import math
from pathlib import Path
from typing import Any

import pytest

from app import query_rewrite_experiment, retrieval, retrieval_evaluation
import app.main as main

MODULE_PATH = Path(query_rewrite_experiment.__file__).resolve()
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

ALLOWED_IMPORTS = {"retrieval", "retrieval_evaluation"}
UPSTREAM_ATTRIBUTES = {
    "retrieval": {
        "BILINGUAL_GLOSSARY",
        "MAX_CANDIDATES",
        "MAX_QUESTION_LENGTH",
        "plan_question",
        "rank_candidates",
    },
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
    },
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

SECRET_VALUE = "rewrite-dedicated-secret-value"

ALL_QUESTION_IDS = sorted(item.question_id for item in retrieval_evaluation.QUESTIONS)
ALL_VISIBLE_IDS = sorted(retrieval_evaluation.VISIBLE_CHUNK_IDS)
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

SINGLE_QUESTION = "Q-001"  # 带规则号
FIELD_QUESTION = "Q-046"  # 带两个字段名
CROSS_LINGUAL_QUESTION = "Q-021"  # 中文问句 → 英文模板
CROSS_LINGUAL_EN_QUESTION = "Q-027"  # 英文术语 → 中文
NEGATION_QUESTION = "Q-031"  # 带否定极性
PRICE_QUESTION = "Q-041"  # 具体商品售价问句（同时是无答案题）
UNANSWERABLE_QUESTION = "Q-042"  # 纯无答案题
DEGRADED_QUESTION = "Q-036"  # 上游降级题

DEFAULT_EXPANDED = ("Status", "Published on online store")


def _module_source() -> str:
    return MODULE_PATH.read_text(encoding="utf-8")


# --- 服务替身 -----------------------------------------------------------


class ServiceDouble:
    """进程内的改写服务替身；只记录收到的载荷并按预设模式回包。"""

    client_kind = "service_double"

    def __init__(
        self,
        mode: str = "echo",
        response: Any = None,
        expanded_terms: tuple[str, ...] = DEFAULT_EXPANDED,
        version: str = "rewrite-double-v1",
    ) -> None:
        self.mode = mode
        self.response = response
        self.expanded_terms = expanded_terms
        self.version = version
        self.calls: list[query_rewrite_experiment.RewriteRequest] = []

    def rewrite(self, request: query_rewrite_experiment.RewriteRequest) -> Any:
        self.calls.append(request)
        if self.mode == "timeout":
            raise query_rewrite_experiment.RewriteTimeout("替身：约定时间内没有返回")
        if self.mode == "unavailable":
            raise RuntimeError("替身：服务不可用")
        if self.mode == "missing":
            return None
        if self.mode == "fixed":
            return self.response

        conditions = query_rewrite_experiment.key_conditions(request.question)
        original_terms = list(conditions["field_names"]) + list(conditions["rule_numbers"])
        if conditions["has_negation"]:
            original_terms.append("not")
        if self.mode == "drop_field":
            original_terms = [
                item for item in original_terms if item not in conditions["field_names"]
            ]
        if self.mode == "drop_rule":
            original_terms = [
                item for item in original_terms if item not in conditions["rule_numbers"]
            ]
        if self.mode == "drop_negation":
            original_terms = [item for item in original_terms if item != "not"]

        expanded = list(self.expanded_terms)
        if self.mode == "widen":
            expanded = expanded + ["all platforms"]
        if self.mode == "price":
            expanded = expanded + ["多少钱"]
        if self.mode == "empty":
            expanded = []
        if self.mode == "long":
            expanded = [f"{'y' * 58}{index}" for index in range(8)]
        if self.mode == "internal":
            expanded = expanded + ["CHK-E01"]
        return {
            "rewrite_version": self.version,
            "original_terms": original_terms,
            "expanded_terms": expanded,
        }

    @property
    def sent_questions(self) -> list[str]:
        return [call.question for call in self.calls]


# --- 夹具 ---------------------------------------------------------------


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """每个用例都从「关闭 + 未授权 + 无凭据 + 无客户端」开始。"""
    for name in (
        query_rewrite_experiment.ENABLED_ENV,
        query_rewrite_experiment.OUTBOUND_ENV,
        query_rewrite_experiment.CREDENTIAL_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    query_rewrite_experiment.bind_client(None)


@pytest.fixture
def authorized(monkeypatch: pytest.MonkeyPatch) -> None:
    """打开全部三道环境闸门；题号级白名单仍由用例显式给出。"""
    monkeypatch.setenv(query_rewrite_experiment.ENABLED_ENV, "1")
    monkeypatch.setenv(query_rewrite_experiment.OUTBOUND_ENV, "true")
    monkeypatch.setenv(query_rewrite_experiment.CREDENTIAL_ENV, SECRET_VALUE)


def _run(
    double: ServiceDouble | None = None,
    *,
    question_ids: list[str] | None = None,
    allowed: list[str] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    return query_rewrite_experiment.run_experiment(
        question_ids=question_ids if question_ids is not None else [SINGLE_QUESTION],
        client=double,
        outbound_allowed_question_ids=allowed if allowed is not None else ALL_QUESTION_IDS,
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


def test_module_imports_only_the_two_read_modules() -> None:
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
    for module_name in used:
        assert all(not name.startswith("_") for name in used[module_name])


def test_module_ships_no_client_implementation() -> None:
    tree = ast.parse(_module_source())
    declaring: list[str] = []
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        for inner in node.body:
            if not isinstance(inner, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if inner.name != "rewrite":
                continue
            declaring.append(node.name)
            # 只允许协议声明：函数体必须是省略号，没有任何实现。
            body = [
                item
                for item in inner.body
                if not isinstance(item, ast.Expr)
                or not (isinstance(item.value, ast.Constant) and item.value.value is Ellipsis)
            ]
            assert body == [], node.name
    assert declaring == ["RewriteClient"]
    assert query_rewrite_experiment._BOUND_CLIENT is None
    assert query_rewrite_experiment.guarantees()["ships_no_client_implementation"] is True
    assert query_rewrite_experiment.RewriteRequest.__dataclass_fields__.keys() == {
        "question",
        "source_language",
        "target_language",
        "timeout_seconds",
    }


def test_core_application_does_not_import_the_experiment() -> None:
    tree = ast.parse(MAIN_PATH.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module != "query_rewrite_experiment"
            for alias in node.names:
                assert alias.name != "query_rewrite_experiment"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert "query_rewrite_experiment" not in alias.name
    paths = main.app.openapi()["paths"]
    assert not any("rewrite" in path.lower() for path in paths)


def test_upstream_evaluation_module_is_untouched() -> None:
    """E6 在上游评测台里仍然是未测；本模块不改动上游的任何策略状态。"""
    strategy = retrieval_evaluation.STRATEGY_BY_ID["e6_query_rewrite"]
    assert strategy.status == retrieval_evaluation.STATUS_UNTESTED
    assert query_rewrite_experiment.EXPERIMENT_STRATEGY_ID == "e6_query_rewrite"


# --- 常量与保证 ---------------------------------------------------------


def test_self_made_constants_match_upstream() -> None:
    assert query_rewrite_experiment.BASELINE_STRATEGY_ID == retrieval_evaluation.STRATEGY_E4
    assert (
        query_rewrite_experiment.EXPERIMENT_STRATEGY_ID == retrieval_evaluation.STRATEGY_E6
    )
    assert query_rewrite_experiment.RECALL_CUTOFF == retrieval_evaluation.RECALL_CUTOFF
    assert query_rewrite_experiment.PRECISION_CUTOFF == retrieval_evaluation.PRECISION_CUTOFF
    assert query_rewrite_experiment.NDCG_CUTOFF == retrieval_evaluation.NDCG_CUTOFF
    assert (
        query_rewrite_experiment.FINAL_MIN_EVIDENCE
        == retrieval_evaluation.FINAL_MIN_EVIDENCE
    )
    assert (
        query_rewrite_experiment.FINAL_MAX_EVIDENCE
        == retrieval_evaluation.FINAL_MAX_EVIDENCE
    )
    assert query_rewrite_experiment.KEYWORD_LIMIT == retrieval.MAX_CANDIDATES
    assert query_rewrite_experiment.TARGET_LANGUAGE == "en"
    assert query_rewrite_experiment.PROVIDER == "llm_query_rewrite"


def test_fallback_codes_are_unique_and_all_documented() -> None:
    codes = [
        value
        for name, value in vars(query_rewrite_experiment).items()
        if name.isupper()
        and isinstance(value, str)
        and value.isupper()
        and value in query_rewrite_experiment.FALLBACK_MESSAGES
    ]
    assert sorted(set(codes)) == sorted(query_rewrite_experiment.FALLBACK_MESSAGES)
    assert len(codes) == len(set(codes))
    for message in query_rewrite_experiment.FALLBACK_MESSAGES.values():
        assert message


def test_guarantees_pin_the_boundaries() -> None:
    guarantees = query_rewrite_experiment.guarantees()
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
        "original_question_is_always_preserved",
        "rewrite_is_append_only",
        "field_names_and_rule_numbers_are_mechanically_verified",
        "negation_polarity_is_mechanically_verified",
        "scope_is_never_widened",
        "product_price_question_is_never_rewritten",
        "unanswerable_question_is_never_rewritten",
        "only_allowlisted_questions_may_leave",
        "no_internal_identifiers_in_outbound_payload",
        "annotations_never_enter_outbound_payload",
        "annotations_never_enter_ranking",
        "timeout_falls_back_to_original_query",
        "invalid_result_falls_back_to_original_query",
        "deviation_falls_back_to_original_query",
        "fallback_reason_is_always_reported",
        "fallback_is_never_counted_as_e6_success",
        "deviation_is_never_counted_as_e6_success",
        "degraded_samples_are_reported_separately",
        "degraded_samples_never_counted_as_e6_hits",
        "only_the_rewrite_variable_changes",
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
    assert query_rewrite_experiment.service_enabled() is False
    assert query_rewrite_experiment.outbound_authorized() is False
    assert query_rewrite_experiment.credential_configured() is False
    assert query_rewrite_experiment.readiness()["ready"] is False
    assert query_rewrite_experiment.readiness()["blockers"] == [
        query_rewrite_experiment.SERVICE_DISABLED,
        query_rewrite_experiment.OUTBOUND_NOT_AUTHORIZED,
        query_rewrite_experiment.CREDENTIAL_NOT_CONFIGURED,
        query_rewrite_experiment.CLIENT_UNAVAILABLE,
    ]


def test_switch_values_are_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    for value in ("1", "true", "TRUE", "yes", "on"):
        monkeypatch.setenv(query_rewrite_experiment.ENABLED_ENV, value)
        assert query_rewrite_experiment.service_enabled() is True
    for value in ("", "0", "false", "no", "off", "enabled", "2"):
        monkeypatch.setenv(query_rewrite_experiment.ENABLED_ENV, value)
        assert query_rewrite_experiment.service_enabled() is False


def test_readiness_never_claims_permission_price_or_availability(authorized: None) -> None:
    double = ServiceDouble()
    report = query_rewrite_experiment.readiness(double)
    assert report["ready"] is True
    assert report["blockers"] == []
    assert report["permission_verified"] == "untested"
    assert report["pricing"] == "unknown"
    assert report["model_availability"] == "untested"
    assert report["ark_credentials_reused"] is False
    assert report["credential_env"] == query_rewrite_experiment.CREDENTIAL_ENV
    assert report["target_language"] == query_rewrite_experiment.TARGET_LANGUAGE
    assert SECRET_VALUE not in repr(report)


def test_credential_is_checked_for_presence_only(authorized: None) -> None:
    assert query_rewrite_experiment.credential_configured() is True
    source = inspect.getsource(query_rewrite_experiment.credential_configured)
    assert "bool(" in source
    assert "return os.environ" not in source
    assert SECRET_VALUE not in source


def test_each_gate_alone_blocks_every_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    """三道环境闸门任一缺失都不发送任何资料。"""
    cases = (
        ("enabled", query_rewrite_experiment.ENABLED_ENV, query_rewrite_experiment.SERVICE_DISABLED),
        (
            "outbound",
            query_rewrite_experiment.OUTBOUND_ENV,
            query_rewrite_experiment.OUTBOUND_NOT_AUTHORIZED,
        ),
        (
            "credential",
            query_rewrite_experiment.CREDENTIAL_ENV,
            query_rewrite_experiment.CREDENTIAL_NOT_CONFIGURED,
        ),
    )
    for _name, env_name, code in cases:
        for name in (
            query_rewrite_experiment.ENABLED_ENV,
            query_rewrite_experiment.OUTBOUND_ENV,
            query_rewrite_experiment.CREDENTIAL_ENV,
        ):
            monkeypatch.setenv(name, "1")
        monkeypatch.delenv(env_name, raising=False)
        double = ServiceDouble()
        report = _run(double, question_ids=[SINGLE_QUESTION, FIELD_QUESTION])
        assert double.calls == []
        assert report["outbound"]["dispatched_question_count"] == 0
        for item in report["results"]:
            assert item["dispatched"] is False
            assert item["outbound"]["payload_digest"] == ""
            assert item["rewrite_applied"] is False
            assert item["fallback_reason"] == code
            assert item["counted_as_e6_success"] is False
            assert item["treatment"]["query"] == item["text"]
            assert item["treatment"]["ranking"] == item["control"]["ranking"]
        monkeypatch.setenv(env_name, "1")


def test_missing_client_blocks_every_dispatch(authorized: None) -> None:
    report = _run(None, question_ids=[SINGLE_QUESTION, FIELD_QUESTION])
    assert report["outbound"]["dispatched_question_count"] == 0
    assert report["provider"]["client_bound"] is False
    for item in report["results"]:
        assert item["fallback_reason"] == query_rewrite_experiment.CLIENT_UNAVAILABLE
        assert item["counted_as_e6_success"] is False


def test_bound_client_is_used_when_no_client_is_passed(authorized: None) -> None:
    double = ServiceDouble()
    query_rewrite_experiment.bind_client(double)
    try:
        report = _run(None)
    finally:
        query_rewrite_experiment.bind_client(None)
    assert len(double.calls) == 1
    assert report["provider"]["client_kind"] == "service_double"


# --- AC1：默认关闭；保留原问题、字段名、规则号与适用范围；不扩大权限 ----


def test_disabled_run_sends_nothing_and_keeps_the_original_query() -> None:
    double = ServiceDouble()
    report = _run(double, question_ids=ANSWERABLE_IDS)
    assert double.calls == []
    assert double.sent_questions == []
    assert report["outbound"]["dispatched_question_count"] == 0
    assert report["summary"]["dispatched_count"] == 0
    assert report["summary"]["e6_success_count"] == 0
    assert report["summary"]["order_changed_count"] == 0
    assert report["summary"]["fallback_reasons"] == {
        query_rewrite_experiment.SERVICE_DISABLED: len(ANSWERABLE_IDS)
    }
    for item in report["results"]:
        assert item["treatment"]["query"] == item["text"]
        assert item["treatment"]["ranking"] == item["control"]["ranking"]
        assert item["treatment"]["visible"] == item["control"]["visible"]
        assert item["control_metrics"] == item["treatment_metrics"]
        # 零分母的指标按「不适用」处理：差值是 None 而不是 0。
        for name, value in item["metric_deltas"].items():
            assert value is None or value == 0.0, (item["question_id"], name)


def test_product_price_question_is_never_rewritten_or_dispatched(authorized: None) -> None:
    """具体商品售价问句一律不改写、不外发，因此不可能被转成知识检索。"""
    double = ServiceDouble()
    report = _run(double, question_ids=[PRICE_QUESTION])
    item = report["results"][0]
    assert item["scope"]["classification"] == query_rewrite_experiment.SCOPE_PRODUCT_PRICE
    assert item["scope"]["product_price_query"] is True
    assert item["scope"]["rewritable"] is False
    assert item["dispatched"] is False
    assert item["rewrite_applied"] is False
    assert item["fallback_reason"] == query_rewrite_experiment.SCOPE_NOT_REWRITABLE
    assert item["counted_as_e6_success"] is False
    assert item["treatment"]["query"] == item["text"]
    assert double.calls == []
    assert report["guarantees"]["product_price_question_is_never_rewritten"] is True


def test_unanswerable_question_is_never_rewritten(authorized: None) -> None:
    """无答案题一律不改写，因此不可能被改写成「有答案」。"""
    double = ServiceDouble()
    plain = [item for item in UNANSWERABLE_IDS if item != PRICE_QUESTION]
    report = _run(double, question_ids=plain)
    assert double.calls == []
    for item in report["results"]:
        assert item["answerable"] is False
        assert item["scope"]["rewritable"] is False
        assert item["dispatched"] is False
        assert item["rewrite_applied"] is False
        assert (
            item["fallback_reason"]
            == query_rewrite_experiment.UNANSWERABLE_REWRITE_REFUSED
        )
        assert item["counted_as_e6_success"] is False
        assert item["counted_as_e6_hit"] is False
        assert item["retrieval_applicable"] is False
        assert item["control_metrics"] is None
        assert item["treatment_metrics"] is None
        assert item["metric_deltas"] is None


def test_scope_classification_covers_the_fixed_question_set() -> None:
    price = [
        item.question_id
        for item in retrieval_evaluation.QUESTIONS
        if query_rewrite_experiment.classify_scope(item.text)
        == query_rewrite_experiment.SCOPE_PRODUCT_PRICE
    ]
    assert price == [PRICE_QUESTION]
    for question_id in (
        SINGLE_QUESTION,
        FIELD_QUESTION,
        NEGATION_QUESTION,
        CROSS_LINGUAL_QUESTION,
        CROSS_LINGUAL_EN_QUESTION,
    ):
        text = retrieval_evaluation.QUESTION_BY_ID[question_id].text
        assert (
            query_rewrite_experiment.classify_scope(text)
            == query_rewrite_experiment.SCOPE_KNOWLEDGE
        ), question_id


def test_scope_widening_expansion_is_refused(authorized: None) -> None:
    double = ServiceDouble(mode="widen")
    report = _run(double, question_ids=[SINGLE_QUESTION])
    item = report["results"][0]
    assert item["dispatched"] is True
    assert item["rewrite_applied"] is False
    assert item["fallback_reason"] == query_rewrite_experiment.SCOPE_WIDENED
    assert item["counted_as_e6_success"] is False
    assert item["treatment"]["query"] == item["text"]


def test_price_escalation_in_expansion_is_refused(authorized: None) -> None:
    double = ServiceDouble(mode="price")
    report = _run(double, question_ids=[CROSS_LINGUAL_QUESTION])
    item = report["results"][0]
    assert item["rewrite_applied"] is False
    assert item["fallback_reason"] == query_rewrite_experiment.SCOPE_WIDENED
    assert item["treatment"]["query"] == item["text"]


def test_original_question_is_always_preserved_in_the_query(authorized: None) -> None:
    double = ServiceDouble()
    report = _run(double, question_ids=[FIELD_QUESTION, CROSS_LINGUAL_EN_QUESTION])
    for item in report["results"]:
        assert item["rewrite_applied"] is True
        assert item["treatment"]["query"].startswith(item["text"])
        assert item["text"] in item["treatment"]["query"]
        for name in item["key_conditions"]["field_names"]:
            assert name.lower() in item["treatment"]["query"].lower()
        for name in item["key_conditions"]["rule_numbers"]:
            assert name in item["treatment"]["query"]
        assert item["rewrite"]["query"] == item["treatment"]["query"]


def test_key_conditions_are_extracted_mechanically() -> None:
    rule = query_rewrite_experiment.key_conditions("PRICE_REQUIRED 规则要求什么？")
    assert rule["rule_numbers"] == ["PRICE_REQUIRED"]
    assert rule["field_names"] == []
    assert rule["has_negation"] is False

    field = query_rewrite_experiment.key_conditions(
        "Price 字段和 Compare at price 字段留空的处理一样吗？"
    )
    assert field["field_names"] == ["Compare at price", "Price"]
    assert field["rule_numbers"] == []

    negation = query_rewrite_experiment.key_conditions("导出文件不含图片列")
    assert negation["has_negation"] is True
    assert query_rewrite_experiment.has_negation("without images") is True
    assert query_rewrite_experiment.has_negation("with images") is False
    assert query_rewrite_experiment.key_conditions(None) == {
        "field_names": [],
        "rule_numbers": [],
        "has_negation": False,
    }


def test_field_name_loss_is_refused(authorized: None) -> None:
    double = ServiceDouble(mode="drop_field")
    report = _run(double, question_ids=[FIELD_QUESTION])
    item = report["results"][0]
    assert item["dispatched"] is True
    assert item["rewrite_applied"] is False
    assert item["fallback_reason"] == query_rewrite_experiment.KEY_CONDITION_LOST
    assert "Compare at price" in item["fallback_detail"]
    assert item["counted_as_e6_success"] is False
    assert item["treatment"]["query"] == item["text"]


def test_rule_number_loss_is_refused(authorized: None) -> None:
    double = ServiceDouble(mode="drop_rule")
    report = _run(double, question_ids=[SINGLE_QUESTION])
    item = report["results"][0]
    assert item["rewrite_applied"] is False
    assert item["fallback_reason"] == query_rewrite_experiment.KEY_CONDITION_LOST
    assert "PRICE_REQUIRED" in item["fallback_detail"]
    assert item["treatment"]["query"] == item["text"]


def test_negation_loss_is_refused(authorized: None) -> None:
    double = ServiceDouble(mode="drop_negation")
    report = _run(double, question_ids=[NEGATION_QUESTION])
    item = report["results"][0]
    assert item["key_conditions"]["has_negation"] is True
    assert item["rewrite_applied"] is False
    assert item["fallback_reason"] == query_rewrite_experiment.KEY_CONDITION_LOST
    assert "negation" in item["fallback_detail"]
    assert item["treatment"]["query"] == item["text"]


def test_negation_polarity_survives_a_cross_lingual_rewrite(authorized: None) -> None:
    """否定条件用英文保留也算保留；极性丢了才算偏离原意。"""
    conditions = query_rewrite_experiment.key_conditions("导出文件不含图片列")
    kept, code, detail = query_rewrite_experiment.validated_rewrite(
        {
            "rewrite_version": "v1",
            "original_terms": ["without"],
            "expanded_terms": ["Image Src"],
        },
        question="导出文件不含图片列",
        conditions=conditions,
    )
    assert code == ""
    assert detail == ""
    assert kept is not None
    assert kept["expanded_terms"] == ["Image Src"]
    lost, code, detail = query_rewrite_experiment.validated_rewrite(
        {
            "rewrite_version": "v1",
            "original_terms": ["export file"],
            "expanded_terms": ["Image Src"],
        },
        question="导出文件不含图片列",
        conditions=conditions,
    )
    assert lost is None
    assert code == query_rewrite_experiment.KEY_CONDITION_LOST
    assert "negation" in detail


def test_cross_lingual_questions_are_replayed(authorized: None) -> None:
    double = ServiceDouble()
    report = _run(
        double, question_ids=[CROSS_LINGUAL_QUESTION, CROSS_LINGUAL_EN_QUESTION]
    )
    assert len(double.calls) == 2
    for item in report["results"]:
        assert item["rewrite_applied"] is True
        assert item["rewrite"]["rewrite_version"] == "rewrite-double-v1"
        assert item["rewrite"]["expanded_terms"] == list(DEFAULT_EXPANDED)
        assert item["control"]["query"] == item["text"]
        assert item["treatment"]["query"] != item["control"]["query"]


# --- AC2：记录改写版本、原词、扩展词、费用与延迟；只改变改写变量 --------


def test_rewrite_version_original_and_expanded_terms_are_recorded(authorized: None) -> None:
    double = ServiceDouble()
    report = _run(double, question_ids=[FIELD_QUESTION])
    item = report["results"][0]
    assert item["rewrite"]["rewrite_version"] == "rewrite-double-v1"
    assert item["rewrite"]["original_terms"] == ["Compare at price", "Price"]
    assert item["rewrite"]["expanded_terms"] == list(DEFAULT_EXPANDED)
    assert item["key_conditions"]["field_names"] == ["Compare at price", "Price"]
    assert report["provider"]["target_language"] == "en"


def test_only_the_rewrite_variable_changes(authorized: None) -> None:
    """文档、检索参数与题集三份指纹固定；两臂之间只有查询文本不同。"""
    double = ServiceDouble()
    report = _run(double, question_ids=ANSWERABLE_IDS)
    fixed = report["fixed_inputs"]
    assert fixed["only_variable"] == "rewritten_query_terms"
    assert fixed["corpus"]["digest"] == query_rewrite_experiment.corpus_digest()
    assert (
        fixed["retrieval_parameters"]["digest"]
        == query_rewrite_experiment.retrieval_parameters_digest()
    )
    assert fixed["question_set"]["digest"] == query_rewrite_experiment.question_set_digest()
    assert fixed["question_set"]["count"] == len(retrieval_evaluation.QUESTIONS)
    assert fixed["corpus"]["visible_chunk_count"] == len(ALL_VISIBLE_IDS)
    for item in report["results"]:
        if not item["rewrite_applied"]:
            continue
        assert item["control"]["query"] == item["text"]
        assert item["treatment"]["query"] == item["rewrite"]["query"]
        assert item["control"]["candidate_count"] <= query_rewrite_experiment.KEYWORD_LIMIT
        assert item["treatment"]["candidate_count"] <= query_rewrite_experiment.KEYWORD_LIMIT


def test_retrieval_parameters_digest_tracks_the_fixed_parameters() -> None:
    digest = query_rewrite_experiment.retrieval_parameters_digest()
    assert digest == query_rewrite_experiment.retrieval_parameters_digest()
    assert len(digest) == 64


def test_question_set_digest_tracks_the_fixed_question_set() -> None:
    digest = query_rewrite_experiment.question_set_digest()
    assert digest == query_rewrite_experiment.question_set_digest()
    assert len(digest) == 64


def test_corpus_digest_tracks_the_visible_corpus() -> None:
    assert query_rewrite_experiment.corpus_digest() == query_rewrite_experiment.corpus_digest()
    assert len(query_rewrite_experiment.corpus_digest()) == 64


def test_cost_and_latency_are_not_fabricated(authorized: None) -> None:
    report = _run(ServiceDouble(), question_ids=[SINGLE_QUESTION])
    item = report["results"][0]
    assert item["cost"]["known"] is False
    assert item["cost"]["amount"] is None
    assert item["cost"]["currency"] is None
    assert item["latency_source"] == "injected_client_wall_clock"
    assert isinstance(item["latency_ms"], float)
    disabled = _run(None, question_ids=[SINGLE_QUESTION])
    assert disabled["results"][0]["latency_ms"] is None
    assert disabled["results"][0]["latency_source"] == ""


# --- 外发闸门 -----------------------------------------------------------


def test_only_allowlisted_questions_may_leave(authorized: None) -> None:
    double = ServiceDouble()
    partial = [SINGLE_QUESTION]
    report = _run(double, question_ids=[SINGLE_QUESTION, FIELD_QUESTION], allowed=partial)
    assert len(double.calls) == 1
    assert double.sent_questions == [
        retrieval_evaluation.QUESTION_BY_ID[SINGLE_QUESTION].text
    ]
    by_id = {item["question_id"]: item for item in report["results"]}
    assert by_id[FIELD_QUESTION]["fallback_reason"] == (
        query_rewrite_experiment.OUTBOUND_SCOPE_VIOLATION
    )
    assert by_id[FIELD_QUESTION]["dispatched"] is False
    assert report["outbound"]["allowed_question_ids"] == sorted(partial)


def test_empty_allowlist_sends_nothing(authorized: None) -> None:
    double = ServiceDouble()
    report = _run(double, allowed=[])
    assert double.calls == []
    assert report["results"][0]["fallback_reason"] == (
        query_rewrite_experiment.OUTBOUND_SCOPE_VIOLATION
    )


def test_outbound_payload_carries_no_identifiers_or_annotations(authorized: None) -> None:
    double = ServiceDouble()
    report = _run(
        double, question_ids=[SINGLE_QUESTION, FIELD_QUESTION, CROSS_LINGUAL_EN_QUESTION]
    )
    assert len(double.calls) == 3
    for request in double.calls:
        assert isinstance(request, query_rewrite_experiment.RewriteRequest)
        assert request.target_language == query_rewrite_experiment.TARGET_LANGUAGE
        assert request.timeout_seconds == query_rewrite_experiment.DEFAULT_TIMEOUT_SECONDS
        payload = request.question + request.source_language + request.target_language
        for question_id in ALL_QUESTION_IDS:
            assert question_id not in payload
        for chunk_id in ALL_VISIBLE_IDS:
            assert chunk_id not in payload
        assert "CHK-" not in payload
        assert "Q-0" not in payload
        for word in ("grade", "relevant", "annotation", "required_claim"):
            assert word not in payload
    for item in report["results"]:
        assert item["outbound"]["question_char_count"] == len(item["text"])
        assert len(item["outbound"]["payload_digest"]) == 64


def test_internal_identifiers_in_the_result_are_refused(authorized: None) -> None:
    double = ServiceDouble(mode="internal")
    report = _run(double, question_ids=[SINGLE_QUESTION])
    item = report["results"][0]
    assert item["rewrite_applied"] is False
    assert item["fallback_reason"] == (
        query_rewrite_experiment.REWRITE_RESULT_OUT_OF_SCOPE
    )
    assert item["treatment"]["query"] == item["text"]


def test_annotations_never_enter_the_outbound_payload_or_the_ranking(
    authorized: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    double = ServiceDouble()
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
        extra = next(chunk_id for chunk_id in ALL_VISIBLE_IDS if chunk_id not in taken)
        poisoned[question_id] = dataclasses.replace(
            annotation,
            relevant_chunks=annotation.relevant_chunks + ((extra, 1),),
        )
    monkeypatch.setattr(retrieval_evaluation, "_ANNOTATIONS", poisoned)

    after_double = ServiceDouble()
    after = _run(after_double, question_ids=ANSWERABLE_IDS)

    assert double.sent_questions == after_double.sent_questions
    for left, right in zip(before["results"], after["results"], strict=True):
        assert left["outbound"]["payload_digest"] == right["outbound"]["payload_digest"]
        assert left["control"]["ranking"] == right["control"]["ranking"]
        assert left["treatment"]["ranking"] == right["treatment"]["ranking"]
        assert left["treatment"]["visible"] == right["treatment"]["visible"]
        assert left["order_changed"] == right["order_changed"]
    # 标注确实被换掉了：指标必须跟着变。
    assert any(
        left["control_metrics"] != right["control_metrics"]
        for left, right in zip(before["results"], after["results"], strict=True)
    )


def test_no_vector_data_is_migrated_or_written() -> None:
    source = _module_source()
    for token in ("pgvector", "embedding", "create_database_engine", "alembic"):
        assert token not in source, token
    assert query_rewrite_experiment.guarantees()["no_vector_data_migration"] is True
    assert query_rewrite_experiment.guarantees()["no_database_engine"] is True


# --- AC3：失败、偏离原意或回放缺失时沿用原查询，不计成功改写 ------------


def test_normal_rewrite_is_applied_and_reports_positions(authorized: None) -> None:
    double = ServiceDouble()
    report = _run(double, question_ids=[FIELD_QUESTION, CROSS_LINGUAL_EN_QUESTION])
    assert len(double.calls) == 2
    for item in report["results"]:
        assert item["dispatched"] is True
        assert item["rewrite_applied"] is True
        assert item["fallback_reason"] == ""
        assert item["fallback_detail"] == ""
        assert item["counted_as_e6_success"] is True
        assert item["order_changed"] is True
        assert item["position_changes"]
    assert report["summary"]["rewrite_applied_count"] == 2
    assert report["summary"]["e6_success_count"] == 2
    assert report["summary"]["fallback_count"] == 0


def test_timeout_falls_back_to_the_original_query(authorized: None) -> None:
    double = ServiceDouble(mode="timeout")
    report = _run(double, question_ids=[SINGLE_QUESTION, FIELD_QUESTION])
    assert len(double.calls) == 2
    for item in report["results"]:
        assert item["dispatched"] is True
        assert item["rewrite_applied"] is False
        assert item["fallback_reason"] == query_rewrite_experiment.REWRITE_TIMEOUT
        assert item["fallback_detail"]
        assert item["counted_as_e6_success"] is False
        assert item["treatment"]["query"] == item["text"]
        assert item["treatment"]["ranking"] == item["control"]["ranking"]
        assert item["order_changed"] is False
    assert report["summary"]["e6_success_count"] == 0
    assert report["summary"]["fallback_reasons"] == {
        query_rewrite_experiment.REWRITE_TIMEOUT: 2
    }


def test_unavailable_service_falls_back_without_leaking_upstream_detail(
    authorized: None,
) -> None:
    double = ServiceDouble(mode="unavailable")
    report = _run(double)
    item = report["results"][0]
    assert item["fallback_reason"] == query_rewrite_experiment.REWRITE_UNAVAILABLE
    assert item["counted_as_e6_success"] is False
    assert item["treatment"]["query"] == item["text"]
    assert "替身：服务不可用" not in item["fallback_detail"]
    assert "RuntimeError" in item["fallback_detail"]


def test_missing_replay_falls_back_and_is_not_counted(authorized: None) -> None:
    double = ServiceDouble(mode="missing")
    report = _run(double)
    item = report["results"][0]
    assert item["dispatched"] is True
    assert item["rewrite_applied"] is False
    assert item["fallback_reason"] == query_rewrite_experiment.REWRITE_REPLAY_MISSING
    assert item["counted_as_e6_success"] is False
    assert item["treatment"]["query"] == item["text"]


@pytest.mark.parametrize(
    ("response", "code"),
    [
        ({"rewrite_version": "v1", "original_terms": ["PRICE_REQUIRED"]}, "INVALID"),
        ({"original_terms": ["PRICE_REQUIRED"], "expanded_terms": ["Price"]}, "INVALID"),
        ({"rewrite_version": "", "original_terms": [], "expanded_terms": ["Price"]}, "INVALID"),
        ({"rewrite_version": 1, "original_terms": [], "expanded_terms": ["Price"]}, "INVALID"),
        (
            {
                "rewrite_version": "v1",
                "original_terms": ["PRICE_REQUIRED"],
                "expanded_terms": "Price",
            },
            "INVALID",
        ),
        (
            {
                "rewrite_version": "v1",
                "original_terms": ["PRICE_REQUIRED"],
                "expanded_terms": [1],
            },
            "INVALID",
        ),
        (
            {
                "rewrite_version": "v1",
                "original_terms": ["PRICE_REQUIRED"],
                "expanded_terms": [""],
            },
            "INVALID",
        ),
        (
            {
                "rewrite_version": "v1",
                "original_terms": ["PRICE_REQUIRED"],
                "expanded_terms": ["x" * 200],
            },
            "INVALID",
        ),
        (
            {
                "rewrite_version": "v1",
                "original_terms": ["PRICE_REQUIRED"],
                "expanded_terms": [f"term{index}" for index in range(20)],
            },
            "INVALID",
        ),
        (
            {
                "rewrite_version": "v1",
                "original_terms": ["PRICE_REQUIRED"],
                "expanded_terms": ["Price"],
                "extra": [],
            },
            "OUT_OF_SCOPE",
        ),
        (
            {
                "rewrite_version": "v1",
                "original_terms": ["Q-001"],
                "expanded_terms": ["Price"],
            },
            "OUT_OF_SCOPE",
        ),
        ("PRICE_REQUIRED", "INVALID"),
        ([], "INVALID"),
    ],
)
def test_illegal_results_are_refused(authorized: None, response: Any, code: str) -> None:
    double = ServiceDouble(mode="fixed", response=response)
    report = _run(double)
    item = report["results"][0]
    expected = {
        "OUT_OF_SCOPE": query_rewrite_experiment.REWRITE_RESULT_OUT_OF_SCOPE,
        "INVALID": query_rewrite_experiment.REWRITE_RESULT_INVALID,
    }[code]
    assert item["rewrite_applied"] is False
    assert item["fallback_reason"] == expected
    assert item["counted_as_e6_success"] is False
    assert item["treatment"]["query"] == item["text"]
    assert item["treatment"]["ranking"] == item["control"]["ranking"]


def test_empty_expansion_is_not_a_successful_rewrite(authorized: None) -> None:
    double = ServiceDouble(mode="empty")
    report = _run(double)
    item = report["results"][0]
    assert item["rewrite_applied"] is False
    assert item["fallback_reason"] == query_rewrite_experiment.REWRITE_NO_EXPANSION
    assert item["counted_as_e6_success"] is False
    assert item["treatment"]["query"] == item["text"]


def test_overlong_query_is_refused(authorized: None) -> None:
    double = ServiceDouble(mode="long")
    report = _run(double)
    item = report["results"][0]
    assert item["rewrite_applied"] is False
    assert item["fallback_reason"] == query_rewrite_experiment.REWRITE_QUERY_TOO_LONG
    assert item["treatment"]["query"] == item["text"]


def test_validated_rewrite_accepts_a_minimal_valid_result() -> None:
    outcome, code, detail = query_rewrite_experiment.validated_rewrite(
        {
            "rewrite_version": "v1",
            "original_terms": ["PRICE_REQUIRED"],
            "expanded_terms": ["Price", "price", "Price"],
        },
        question="PRICE_REQUIRED 规则要求什么？",
        conditions=query_rewrite_experiment.key_conditions("PRICE_REQUIRED 规则要求什么？"),
    )
    assert code == ""
    assert detail == ""
    assert outcome is not None
    # 大小写重复的扩展词去重，只留一条。
    assert outcome["expanded_terms"] == ["Price"]
    assert outcome["query"].startswith("PRICE_REQUIRED 规则要求什么？")


# --- AC4：降级样本独立统计；指标口径与 #42 逐字对齐 --------------------


def test_self_made_metrics_match_the_upstream_bench_on_all_fifty_questions() -> None:
    """本模块自带的指标实现必须与 #42 评测台逐字一致。"""
    for question in retrieval_evaluation.QUESTIONS:
        upstream = retrieval_evaluation.run_question(question.question_id, "e4_hybrid")
        relevant = {
            str(item["chunk_id"]): int(item["grade"]) for item in upstream["relevant"]
        }
        mine = query_rewrite_experiment.retrieval_metrics(
            list(upstream["ranking"]), relevant
        )
        if not upstream["answerable"]:
            continue
        assert mine["hit_ranks"] == upstream["hit_ranks"], question.question_id
        assert mine["missed_chunks"] == upstream["missed_chunks"], question.question_id
        assert mine["low_rank_chunks"] == upstream["low_rank_chunks"], question.question_id
        assert mine["recall_at_5"] == upstream["recall_at_5"], question.question_id
        assert mine["precision_at_k"] == upstream["precision_at_k"], question.question_id
        assert mine["reciprocal_rank"] == upstream["reciprocal_rank"], question.question_id
        assert mine["ndcg"] == upstream["ndcg"], question.question_id


def test_zero_denominator_is_not_applicable_both_ways() -> None:
    empty = query_rewrite_experiment.retrieval_metrics([], {})
    assert empty["recall_at_5"]["denominator"] == 0
    assert empty["recall_at_5"]["rate"] is None
    assert empty["precision_at_k"]["rate"] is None
    assert empty["ndcg"] is None
    filled = query_rewrite_experiment.retrieval_metrics(["CHK-E01"], {"CHK-E01": 3})
    assert filled["recall_at_5"]["denominator"] > 0
    assert filled["recall_at_5"]["rate"] is not None
    assert filled["ndcg"] is not None
    assert query_rewrite_experiment._aggregate([])["recall_at_5"]["rate"] is None
    assert query_rewrite_experiment._aggregate([])["reciprocal_rank"]["mean"] is None


def test_degraded_samples_are_reported_separately_and_never_counted_as_hits(
    authorized: None,
) -> None:
    double = ServiceDouble()
    report = _run(double, question_ids=[DEGRADED_QUESTION, SINGLE_QUESTION, PRICE_QUESTION])
    summary = report["summary"]
    degraded = summary["degraded"]
    assert degraded["excluded_from_measured_denominator"] is True
    assert degraded["counted_as_non_hit_in_e6_hits"] is True
    assert degraded["upstream_degraded_question_ids"] == [DEGRADED_QUESTION]
    assert degraded["upstream_degraded_count"] == 1
    assert degraded["rewrite_degraded_question_ids"] == [PRICE_QUESTION]
    assert degraded["rewrite_degraded_count"] == 1
    assert degraded["rewrite_degraded_reasons"] == {
        query_rewrite_experiment.SCOPE_NOT_REWRITABLE: 1
    }
    # 主分母只含有答案、已人工核实、未降级且改写成功的题。
    assert summary["comparable_question_ids"] == [SINGLE_QUESTION]
    assert summary["measured"]["control"]["question_count"] == 1
    assert summary["measured"]["treatment"]["question_count"] == 1
    # 混合口径：降级题在分母里记为未命中。
    assert summary["e6_hits"]["denominator"] == 2
    assert summary["e6_hits"]["numerator"] == 1
    assert summary["e6_hits"]["rate"] == 0.5
    assert DEGRADED_QUESTION not in summary["comparable_question_ids"]
    assert PRICE_QUESTION not in summary["comparable_question_ids"]


def test_unanswerable_and_degraded_questions_never_count_as_e6_success(
    authorized: None,
) -> None:
    double = ServiceDouble()
    report = _run(double, question_ids=[UNANSWERABLE_QUESTION, DEGRADED_QUESTION])
    by_id = {item["question_id"]: item for item in report["results"]}
    unanswerable = by_id[UNANSWERABLE_QUESTION]
    assert unanswerable["answerable"] is False
    assert unanswerable["retrieval_applicable"] is False
    assert unanswerable["control_metrics"] is None
    assert unanswerable["treatment_metrics"] is None
    assert unanswerable["metric_deltas"] is None
    assert unanswerable["counted_as_e6_success"] is False
    degraded = by_id[DEGRADED_QUESTION]
    assert degraded["degraded"] is True
    assert degraded["counted_as_e6_success"] is False
    assert degraded["counted_as_e6_hit"] is False
    assert report["summary"]["degraded"]["upstream_degraded_question_ids"] == [
        DEGRADED_QUESTION
    ]


# --- 不把替身当真实提升 -------------------------------------------------


def test_same_corpus_and_same_input_give_the_same_ranking(authorized: None) -> None:
    first = _run(ServiceDouble(), question_ids=ANSWERABLE_IDS)
    second = _run(ServiceDouble(), question_ids=ANSWERABLE_IDS)
    assert first["fixed_inputs"] == second["fixed_inputs"]
    assert query_rewrite_experiment.comparable_view(
        first
    ) == query_rewrite_experiment.comparable_view(second)


def test_report_never_claims_a_real_improvement(authorized: None) -> None:
    double = ServiceDouble()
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
    assert (
        report["guarantees"]["stand_in_result_is_never_reported_as_improvement"] is True
    )


def test_untested_items_cover_permission_credential_cost_and_model() -> None:
    report = _run(None)
    items = [entry["item"] for entry in report["untested"]]
    joined = " ".join(items)
    for keyword in ("权限", "凭据", "费用", "候选改写模型", "真实改写质量", "延迟"):
        assert keyword in joined, keyword
    for entry in report["untested"]:
        assert entry["reason"]


# --- 参数校验 -----------------------------------------------------------


def test_question_selection_and_validation(authorized: None) -> None:
    double = ServiceDouble()
    everything = query_rewrite_experiment.run_experiment(
        client=double, outbound_allowed_question_ids=ALL_QUESTION_IDS
    )
    assert everything["summary"]["question_count"] == 50
    rejected = ServiceDouble()
    for bad in (["Q-999"], ["Q-001", "Q-001"], [""], [123], "Q-001", {"a": 1}, [], 42):
        with pytest.raises(query_rewrite_experiment.ExperimentRequestError):
            query_rewrite_experiment.run_experiment(
                question_ids=bad,
                client=rejected,
                outbound_allowed_question_ids=ALL_QUESTION_IDS,
            )
    assert rejected.calls == []


def test_allowlist_validation(authorized: None) -> None:
    double = ServiceDouble()
    for bad in ("Q-001", {"Q-001": True}, ["Q-999"], [""], [123], 42):
        with pytest.raises(query_rewrite_experiment.ExperimentRequestError):
            query_rewrite_experiment.run_experiment(
                question_ids=[SINGLE_QUESTION],
                client=double,
                outbound_allowed_question_ids=bad,
            )
    assert double.calls == []
    # 题号级白名单默认是空的：不给就一个都不发。
    report = query_rewrite_experiment.run_experiment(
        question_ids=[SINGLE_QUESTION], client=double
    )
    assert double.calls == []
    assert report["results"][0]["fallback_reason"] == (
        query_rewrite_experiment.OUTBOUND_SCOPE_VIOLATION
    )


def test_timeout_validation(authorized: None) -> None:
    double = ServiceDouble()
    for bad in (0, -1, 31, float("nan"), float("inf"), "5", True, None):
        with pytest.raises(query_rewrite_experiment.ExperimentRequestError):
            query_rewrite_experiment.run_experiment(
                question_ids=[SINGLE_QUESTION],
                client=double,
                outbound_allowed_question_ids=ALL_QUESTION_IDS,
                timeout_seconds=bad,
            )
    assert double.calls == []
    report = _run(double, timeout_seconds=1.5)
    assert report["experiment"]["timeout_seconds"] == 1.5
    assert double.calls[0].timeout_seconds == 1.5


def test_run_id_is_echoed_when_given() -> None:
    report = query_rewrite_experiment.run_experiment(
        question_ids=[SINGLE_QUESTION], run_id="fixed-1"
    )
    assert report["run_id"] == "fixed-1"
    assert (
        len(
            query_rewrite_experiment.run_experiment(question_ids=[SINGLE_QUESTION])["run_id"]
        )
        == 12
    )


def test_report_is_json_serializable(authorized: None) -> None:
    report = _run(ServiceDouble(), question_ids=ANSWERABLE_IDS)
    payload = json.dumps(report, ensure_ascii=False)
    assert SECRET_VALUE not in payload
    assert math.isfinite(report["results"][0]["latency_ms"])
