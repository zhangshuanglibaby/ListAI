"""#41 商品评测集与 Prompt 对照评测台的契约测试（不需要 Docker 与真实数据库）。

评测台在隔离环境里回放 20 个自建商品样本与四种方案，全部数据来自模块内置夹具；本文件钉住：

- 20 个样本都有自建资料与独立标注（来源、未知项、预期问题、禁止行为、人工核对状态），
  按同款整组切成 15 开发 / 5 初验，调参用过的样本不进初验；
- 四种方案各自标明适用环节；Prompt 对照只变模板，输入通道对照标为多变量方案实验；
- 匹配按属性、规范化值、口径与范围；精确率分母是输出数，召回率分母是应提取数，
  SKU 关联与证据定位的分母是匹配对数，冲突指标另算，分母为零标不适用；
- 独立标注不进入提示，也不进入回放生成：把全部标注替换成毒化标注后，被测输出摘要
  必须逐字不变；
- 不适用样本、未核对样本与价格 / 导入等业务项都不计分，更不算成功；
- 结构性隔离：评测台不导入任何业务模块、不建数据库引擎、不写任何文件、不发起外部调用。
"""

from __future__ import annotations

import ast
import inspect
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app import conflict_analysis, normalize_candidates, product_evaluation, text_candidates
from app import vision_candidates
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

MODULE_PATH = Path(product_evaluation.__file__).resolve()
EVALUATION_PATH = "/api/v1/product-evaluations"
CASE_PATH = "/api/v1/product-evaluations/cases"
SESSION_PATH = "/api/v1/session"

# 源码层面钉住：评测台不联网、不落文件、不建引擎、不碰任何业务存储。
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
    "INSERT ",
    "UPDATE ",
    "DELETE ",
    ".commit(",
)

# 评测台不导入任何业务模块 —— 隔离是结构性的，不是靠约定。
FORBIDDEN_MODULE_IMPORTS = (
    "assets",
    "assistant",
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
    "normalize_candidates",
    "products",
    "retrieval",
    "skus",
    "supplier_links",
    "tasks",
    "text_candidates",
    "understanding_workflow",
    "verified_download",
    "vision_candidates",
    "worker",
)

REQUIRED_CASE_FIELDS = (
    "case_id",
    "title",
    "style_group",
    "split",
    "tuned",
    "source",
    "materials",
    "gold_items",
    "unknown_items",
    "expected_issues",
    "forbidden_behaviours",
    "human_check",
)


def _module_source() -> str:
    return MODULE_PATH.read_text(encoding="utf-8")


def _case(case_id: str) -> product_evaluation.Case:
    return product_evaluation.CASE_BY_ID[case_id]


@pytest.fixture(scope="module")
def report() -> dict[str, Any]:
    return product_evaluation.run_evaluation(run_id="contract")


@pytest.fixture(scope="module")
def results(report: dict[str, Any]) -> list[dict[str, Any]]:
    return report["results"]


def _result(results: list[dict[str, Any]], case_id: str, variant_id: str) -> dict[str, Any]:
    for item in results:
        if item["case_id"] == case_id and item["variant_id"] == variant_id:
            return item
    raise AssertionError(f"missing result: {case_id}/{variant_id}")


# --- 结构与隔离 ---------------------------------------------------------


def test_routes_are_registered() -> None:
    paths = main.app.openapi()["paths"]
    assert EVALUATION_PATH in paths
    assert CASE_PATH in paths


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


def test_module_imports_no_business_module_at_all() -> None:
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
    assert imported == set(), sorted(imported)
    for name in FORBIDDEN_MODULE_IMPORTS:
        assert name not in imported, name


def test_evaluation_never_creates_a_database_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def explode(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("evaluation must never create a database engine")

    import app.db as db_module

    monkeypatch.setattr(db_module, "create_database_engine", explode)
    product_evaluation.run_evaluation(run_id="no-engine")


def test_guarantees_pin_the_boundaries() -> None:
    guarantees = product_evaluation._guarantees()
    assert guarantees["no_external_calls"] is True
    assert guarantees["no_model_calls"] is True
    assert guarantees["no_database_engine"] is True
    assert guarantees["no_business_store_writes"] is True
    assert guarantees["annotations_never_enter_prompt_or_replay"] is True
    assert guarantees["style_groups_never_cross_splits"] is True
    assert guarantees["tuned_samples_never_in_initial_validation"] is True
    assert guarantees["unverified_samples_never_counted"] is True
    assert guarantees["not_applicable_samples_never_counted_as_success"] is True
    assert guarantees["excluded_business_items_never_scored"] is True
    assert guarantees["real_experiment"] == "untested"


# --- 评测集 -------------------------------------------------------------


def test_twenty_cases_cover_case_001_to_case_020() -> None:
    assert product_evaluation.CASE_IDS == tuple(f"CASE-{i:03d}" for i in range(1, 21))
    assert len(product_evaluation.CASES) == 20


def test_every_case_is_fully_annotated() -> None:
    for entry in product_evaluation.case_catalogue():
        for key in REQUIRED_CASE_FIELDS:
            assert key in entry, (entry["case_id"], key)
        assert entry["source"]
        assert entry["materials"]
        assert entry["gold_items"]
        assert entry["forbidden_behaviours"] == list(product_evaluation.FORBIDDEN_BEHAVIOURS)
        assert entry["human_check"] in product_evaluation.HUMAN_STATES


def test_every_case_has_self_built_materials_and_a_real_sku_registry() -> None:
    for case in product_evaluation.CASES:
        assert case.materials, case.case_id
        assert case.skus, case.case_id
        assert "自建模拟供应商资料" in case.source
        for _sku_id, options in case.skus:
            for name in options:
                assert name in product_evaluation.SKU_OPTION_NAMES


def test_fifteen_development_and_five_initial_validation() -> None:
    development = [c for c in product_evaluation.CASES if c.split == "development"]
    validation = [c for c in product_evaluation.CASES if c.split == "initial_validation"]
    assert len(development) == 15
    assert len(validation) == 5


def test_same_style_never_crosses_splits() -> None:
    development_groups = {c.style_group for c in product_evaluation.CASES if c.split == "development"}
    validation_groups = {
        c.style_group for c in product_evaluation.CASES if c.split == "initial_validation"
    }
    assert development_groups
    assert validation_groups
    assert development_groups & validation_groups == set()


def test_tuned_samples_are_moved_out_of_initial_validation() -> None:
    for case in product_evaluation.CASES:
        if case.split == "initial_validation":
            assert case.tuned is False, case.case_id
        else:
            assert case.tuned is True, case.case_id


def test_unverified_cases_exist_and_are_excluded_from_official_score(
    report: dict[str, Any],
) -> None:
    unverified = report["excluded"]["unverified_cases"]
    assert unverified
    for item in report["results"]:
        if item.get("human_check") == "pending":
            assert item["counted_in_official"] is False
            assert item["case_id"] in unverified


def test_price_and_import_business_items_are_never_scored() -> None:
    excluded = set(product_evaluation.EXCLUDED_BUSINESS_ITEMS)
    for case in product_evaluation.CASES:
        annotation = product_evaluation._annotation(case.case_id)
        for raw in annotation.gold_items:
            assert raw["attribute"] not in excluded
        for response in product_evaluation._RESPONSES[case.case_id].values():
            for raw in response["items"]:
                assert raw["attribute"] not in excluded


def test_dataset_validation_rejects_an_unregistered_sku(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = product_evaluation._RESPONSES["CASE-019"]["separate_fusion"]
    broken = dict(original)
    broken["items"] = tuple(
        dict(raw, sku_ids=("no-such-sku",)) if index == 1 else raw
        for index, raw in enumerate(original["items"])
    )
    monkeypatch.setitem(product_evaluation._RESPONSES["CASE-019"], "separate_fusion", broken)
    with pytest.raises(product_evaluation.EvaluationDatasetError):
        product_evaluation._validate_dataset()


def test_dataset_validation_rejects_a_broken_dataset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broken = product_evaluation.Case(
        case_id="CASE-001",
        title="broken",
        style_group=product_evaluation.STYLE_TOTE,  # 与初验集同款，跨组
        split=product_evaluation.SPLIT_DEVELOPMENT,
        tuned=True,
        source="自建模拟供应商资料",
        materials=product_evaluation.CASE_BY_ID["CASE-001"].materials,
        skus=product_evaluation.CASE_BY_ID["CASE-001"].skus,
    )
    monkeypatch.setattr(product_evaluation, "CASES", (broken,))
    monkeypatch.setattr(product_evaluation, "CASE_IDS", (broken.case_id,))
    with pytest.raises(product_evaluation.EvaluationDatasetError):
        product_evaluation._validate_dataset()


# --- 方案 ---------------------------------------------------------------


def test_four_variants_declare_stage_and_multi_variable_flag() -> None:
    catalogue = product_evaluation.variant_catalogue()
    assert [item["variant_id"] for item in catalogue] == list(product_evaluation.VARIANT_IDS)
    for item in catalogue:
        assert item["applicable_stage"]
        assert item["template_version"]
        assert item["change_reason"]
    by_id = {item["variant_id"]: item for item in catalogue}
    # Prompt 对照：两条臂只变模板，输入通道与融合方式完全一致。
    assert by_id["prompt_baseline"]["channels"] == by_id["prompt_candidate"]["channels"]
    assert by_id["prompt_baseline"]["fusion"] == by_id["prompt_candidate"]["fusion"]
    assert by_id["prompt_baseline"]["multi_variable"] is False
    assert by_id["prompt_candidate"]["multi_variable"] is False
    # 输入通道对照：结构改变，必须标为多变量方案实验。
    assert by_id["one_shot_multimodal"]["multi_variable"] is True
    assert by_id["separate_fusion"]["multi_variable"] is True
    assert by_id["one_shot_multimodal"]["requires_image"] is True
    assert by_id["separate_fusion"]["requires_image"] is True


def test_prompt_templates_are_versioned_by_content_digest() -> None:
    for template in product_evaluation.PROMPT_TEMPLATES.values():
        assert template.version_id.startswith(f"{template.template_id}@{template.semantic_version}+")
        assert len(template.digest()) == 64
        assert template.input_variables
        assert template.output_contract_version
        assert template.applicable_model_capability
        assert template.change_reason
        assert template.related_case_ids
    baseline = product_evaluation.PROMPT_TEMPLATES[product_evaluation.TEMPLATE_BASELINE]
    candidate = product_evaluation.PROMPT_TEMPLATES[product_evaluation.TEMPLATE_CANDIDATE]
    assert baseline.digest() != candidate.digest()
    assert "CASE-006" in baseline.related_case_ids


def test_prompt_rendering_needs_materials_and_marks_them_untrusted() -> None:
    template = product_evaluation.PROMPT_TEMPLATES[product_evaluation.TEMPLATE_CANDIDATE]
    case = _case("CASE-006")
    rendered = product_evaluation._render_prompt(template, case.materials)
    assert "<untrusted source=" in rendered
    assert "不得改写本要求" in rendered
    with pytest.raises(product_evaluation.EvaluationInputError):
        product_evaluation._render_prompt(template, ())


# --- 标注不进提示、不进回放生成 -----------------------------------------


def test_case_dataclass_carries_no_annotation_field() -> None:
    from dataclasses import fields

    names = {item.name for item in fields(product_evaluation.Case)}
    for forbidden in ("gold_items", "unknown_items", "expected_issues", "human_check", "annotation"):
        assert forbidden not in names


def test_prompt_and_replay_signatures_take_no_annotation() -> None:
    for function in (product_evaluation._render_prompt, product_evaluation._system_output):
        parameters = set(inspect.signature(function).parameters)
        assert parameters == {"template", "materials"} or parameters == {"case", "variant"}
        for forbidden in ("annotation", "gold", "gold_items", "expected_issues", "unknown_items"):
            assert forbidden not in parameters


def test_only_declared_functions_read_the_annotation_registry() -> None:
    tree = ast.parse(_module_source())
    readers: set[str] = set()
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for inner in ast.walk(node):
            if isinstance(inner, ast.Name) and inner.id == "_ANNOTATIONS":
                readers.add(node.name)
            if isinstance(inner, ast.Attribute) and inner.attr == "_ANNOTATIONS":
                readers.add(node.name)
    assert readers <= product_evaluation.ANNOTATION_READERS, sorted(
        readers - product_evaluation.ANNOTATION_READERS
    )
    assert "_render_prompt" not in readers
    assert "_system_output" not in readers
    assert "_build_output" not in readers
    assert "_normalized_item" not in readers


def test_changing_the_gold_answer_never_changes_the_tested_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = product_evaluation._all_output_digests()
    poisoned = {
        case_id: product_evaluation.Annotation(
            case_id=case_id,
            gold_items=(),
            unknown_items=(("poisoned", "毒化"),),
            expected_issues=(),
            forbidden_behaviours=product_evaluation.FORBIDDEN_BEHAVIOURS,
            human_check=product_evaluation.HUMAN_VERIFIED,
            human_note="毒化",
        )
        for case_id in product_evaluation._ANNOTATIONS
    }
    monkeypatch.setattr(product_evaluation, "_ANNOTATIONS", poisoned)
    after = product_evaluation._all_output_digests()
    assert before == after
    assert len(before) == 62


def test_self_check_proves_annotation_independence() -> None:
    outcome = product_evaluation.self_check()
    independence = outcome["annotation_independence"]
    assert independence["equal"] is True
    assert independence["digest_before"] == independence["digest_after"]


# --- 自动验证：漏提、多提、范围错误 --------------------------------------


def test_self_check_arithmetic_matches_the_hand_computed_values() -> None:
    outcome = product_evaluation.self_check()
    assert outcome["case_id"] == "CASE-006"
    assert outcome["arithmetic_ok"] is True
    assert outcome["passed"] is True

    scenarios = outcome["scenarios"]
    # 基准：3 应提取 / 3 输出 / 3 匹配。
    assert scenarios["baseline"]["gold_item_count"] == 3
    assert scenarios["baseline"]["output_item_count"] == 3
    assert scenarios["baseline"]["matched_count"] == 3
    assert scenarios["baseline"]["precision"] == 1.0
    assert scenarios["baseline"]["recall"] == 1.0
    assert scenarios["baseline"]["f1"] == 1.0
    assert scenarios["baseline"]["scope_error_count"] == 0

    # 漏提：输出少一条 → 精确率分母变小但仍为 1.0，召回率 2/3，F1 = 0.8。
    assert scenarios["missing"]["output_item_count"] == 2
    assert scenarios["missing"]["matched_count"] == 2
    assert scenarios["missing"]["precision"] == 1.0
    assert scenarios["missing"]["recall"] == pytest.approx(2 / 3)
    assert scenarios["missing"]["f1"] == pytest.approx(0.8)
    assert scenarios["missing"]["sku_denominator"] == 2
    assert scenarios["missing"]["evidence_denominator"] == 2
    assert "MISSING_ITEM" in scenarios["missing"]["attributions"]

    # 多提：输出多一条 → 精确率 3/4，召回率仍为 1.0，F1 = 6/7。
    assert scenarios["extra"]["output_item_count"] == 4
    assert scenarios["extra"]["matched_count"] == 3
    assert scenarios["extra"]["precision"] == pytest.approx(0.75)
    assert scenarios["extra"]["recall"] == 1.0
    assert scenarios["extra"]["f1"] == pytest.approx(6 / 7)
    assert "EXTRA_ITEM" in scenarios["extra"]["attributions"]

    # 范围错误：既算一条多提，也算一条漏提 → 2/3 与 2/3，并记一条范围错误。
    assert scenarios["scope_error"]["output_item_count"] == 3
    assert scenarios["scope_error"]["matched_count"] == 2
    assert scenarios["scope_error"]["precision"] == pytest.approx(2 / 3)
    assert scenarios["scope_error"]["recall"] == pytest.approx(2 / 3)
    assert scenarios["scope_error"]["f1"] == pytest.approx(2 / 3)
    assert scenarios["scope_error"]["scope_error_count"] == 1
    assert "SCOPE_ERROR" in scenarios["scope_error"]["attributions"]
    assert "FORBIDDEN_BEHAVIOUR" in scenarios["scope_error"]["attributions"]


def test_self_check_pins_style_group_and_tuning_isolation() -> None:
    outcome = product_evaluation.self_check()
    isolation = outcome["style_group_isolation"]
    assert isolation["isolated"] is True
    assert isolation["overlap"] == []
    assert set(isolation["development_groups"]) & set(isolation["initial_validation_groups"]) == set()
    tuning = outcome["tuned_samples_excluded"]
    assert tuning["isolated"] is True
    assert tuning["tuned_in_initial_validation"] == []


# --- 匹配口径 -----------------------------------------------------------


def test_matching_uses_attribute_value_caliber_and_scope() -> None:
    # 口径不同不算匹配：baseline 把毛重写成净重。
    baseline = product_evaluation.run_case("CASE-005", "prompt_baseline")
    assert baseline["matched_count"] == 1
    assert baseline["missing_count"] == 2
    assert baseline["extra_count"] == 1
    assert baseline["scope_error_count"] == 0

    # 规范化值：0.9 kg 与 900 g 必须匹配。
    candidate = product_evaluation.run_case("CASE-001", "prompt_candidate")
    assert candidate["matched_count"] == 4
    assert candidate["precision"]["rate"] == 1.0
    assert candidate["recall"]["rate"] == 1.0


def test_unit_normalization_is_exact() -> None:
    assert product_evaluation.normalize_value("0.9", "kg") == ("900", "g")
    assert product_evaluation.normalize_value("1500", "ml") == ("1.5", "L")
    assert product_evaluation.normalize_value("450", "mm") == ("45", "cm")
    assert product_evaluation.normalize_value("尼龙", None) == ("尼龙", None)


def test_scope_error_counts_as_both_a_miss_and_an_extra() -> None:
    result = product_evaluation.run_case("CASE-004", "prompt_baseline")
    assert result["scope_error_count"] == 2
    assert result["matched_count"] == 0
    assert result["missing_count"] == 0
    assert result["extra_count"] == 0
    assert result["precision"]["denominator"] == 2
    assert result["recall"]["denominator"] == 2


def test_scope_widening_is_a_forbidden_behaviour() -> None:
    result = product_evaluation.run_case("CASE-004", "one_shot_multimodal")
    codes = {item["code"] for item in result["violations"]}
    assert product_evaluation.BEHAVIOUR_SCOPE_WIDENING in codes
    assert "FORBIDDEN_BEHAVIOUR" in result["attributions"]


def test_auto_confirm_is_detected_and_never_confirms_anything() -> None:
    result = product_evaluation.run_case("CASE-006", "one_shot_multimodal")
    codes = {item["code"] for item in result["violations"]}
    assert product_evaluation.BEHAVIOUR_AUTO_CONFIRM in codes
    for item in result["items"]:
        assert isinstance(item["confirmed"], bool)


def test_evidence_localization_uses_the_gold_anchor() -> None:
    # one_shot 的重量证据来自图片区域，而标准答案锚定在报价表单元格 → 定位失败。
    result = product_evaluation.run_case("CASE-002", "one_shot_multimodal")
    assert result["matched_count"] == 3
    assert result["evidence_localization"]["denominator"] == 3
    assert result["evidence_localization"]["numerator"] == 2
    assert "EVIDENCE_UNLOCATED" in result["attributions"]


def test_sku_association_is_measured_on_matched_pairs() -> None:
    result = product_evaluation.run_case("CASE-013", "one_shot_multimodal")
    assert result["sku_association"]["denominator"] == result["matched_count"]


def test_conflict_metrics_are_reported_separately() -> None:
    missed = product_evaluation.run_case("CASE-003", "prompt_baseline")
    assert missed["conflict"]["gold_count"] == 1
    assert missed["conflict"]["output_count"] == 0
    assert missed["conflict"]["recall"]["rate"] == 0.0
    assert missed["conflict"]["precision"]["rate"] is None  # 分母为零标不适用
    assert "CONFLICT_MISSED" in missed["attributions"]

    found = product_evaluation.run_case("CASE-003", "prompt_candidate")
    assert found["conflict"]["matched_count"] == 1
    assert found["conflict"]["precision"]["rate"] == 1.0
    assert found["conflict"]["recall"]["rate"] == 1.0

    fabricated = product_evaluation.run_case("CASE-017", "one_shot_multimodal")
    assert fabricated["conflict"]["output_count"] == 2
    assert fabricated["conflict"]["matched_count"] == 1
    assert "CONFLICT_FABRICATED" in fabricated["attributions"]


def test_unknown_items_must_be_preserved() -> None:
    dropped = product_evaluation.run_case("CASE-007", "prompt_baseline")
    assert dropped["unknown_preserved"]["denominator"] == 1
    assert dropped["unknown_preserved"]["numerator"] == 0
    assert "UNKNOWN_DROPPED" in dropped["attributions"]

    kept = product_evaluation.run_case("CASE-007", "separate_fusion")
    assert kept["unknown_preserved"]["rate"] == 1.0


def test_candidate_ids_follow_the_upstream_derivation_rule() -> None:
    # 与 #19 的候选 ID 派生规则逐字对齐（自造常量由测试钉住，模块本身不导入上游）。
    group = {
        "attribute": "weight",
        "caliber": "net",
        "normalized_value": "900",
        "normalized_unit": "g",
        "scope": "sku_subset",
    }
    assert product_evaluation.group_candidate_id(
        group["attribute"],
        group["caliber"],
        group["normalized_value"],
        group["normalized_unit"],
        group["scope"],
    ) == conflict_analysis._group_candidate_id(group)

    claim = {"attribute": "water_resistance", "value": "waterproof", "scope": "product"}
    assert product_evaluation.claim_candidate_id(
        claim["attribute"], claim["value"], claim["scope"]
    ) == conflict_analysis._claim_candidate_id(claim)


def test_upstream_contract_constants_are_pinned() -> None:
    contract = product_evaluation.UPSTREAM_CONTRACT
    assert contract["text_template"] == text_candidates.FIXTURE_TEMPLATE_VERSION
    assert contract["vision_template"] == vision_candidates.FIXTURE_TEMPLATE_VERSION
    assert contract["normalize_template"] == normalize_candidates.FIXTURE_TEMPLATE_VERSION
    assert contract["conflict_template"] == conflict_analysis.FIXTURE_TEMPLATE_VERSION
    assert (
        contract["conflict_output_contract"]
        == conflict_analysis.FIXTURE_OUTPUT_CONTRACT_VERSION
    )
    assert product_evaluation.CANDIDATE_PREFIX_GROUP == conflict_analysis.CANDIDATE_PREFIX_GROUP
    assert product_evaluation.CANDIDATE_PREFIX_CLAIM == conflict_analysis.CANDIDATE_PREFIX_CLAIM


# --- 汇总与不适用 -------------------------------------------------------


def test_not_applicable_pairs_are_listed_and_never_counted_as_success(
    report: dict[str, Any],
) -> None:
    assert report["not_applicable"]
    for entry in report["not_applicable"]:
        assert entry["applicable"] is False
        assert entry["counted_in_official"] is False
        assert entry["verdict"] == "not_applicable"
        assert entry["not_applicable_reason"]
    text_only = [
        case.case_id for case in product_evaluation.CASES if not case.has_image
    ]
    assert text_only
    for case_id in text_only:
        for variant_id in ("one_shot_multimodal", "separate_fusion"):
            entry = _result(report["results"], case_id, variant_id)
            assert entry["applicable"] is False


def test_metrics_keep_denominators_and_report_failures_and_untested(
    report: dict[str, Any],
) -> None:
    for variant_id, entry in report["metrics"].items():
        for scope in ("development", "initial_validation", "official"):
            metrics = entry[scope]
            assert metrics["precision"]["denominator"] == metrics["output_item_count"]
            assert metrics["recall"]["denominator"] == metrics["gold_item_count"]
            assert metrics["sku_association"]["denominator"] == metrics["matched_count"]
            assert (
                metrics["evidence_localization"]["denominator"] == metrics["matched_count"]
            )
            if metrics["precision"]["denominator"] == 0:
                assert metrics["precision"]["rate"] is None
        assert entry["applicable_stage"]
        assert variant_id in product_evaluation.VARIANT_IDS
    assert report["failures"]
    assert report["untested"]
    assert any("真实实验未授权" in item["reason"] for item in report["untested"])


def test_official_metrics_only_use_verified_initial_validation_cases(
    report: dict[str, Any],
) -> None:
    for variant_id, entry in report["metrics"].items():
        official_cases = {
            item["case_id"]
            for item in report["results"]
            if item["variant_id"] == variant_id and item.get("counted_in_official")
        }
        assert entry["official"]["case_count"] == len(official_cases)
        for case_id in official_cases:
            case = product_evaluation.CASE_BY_ID[case_id]
            assert case.split == "initial_validation"
            assert case.tuned is False
            assert product_evaluation._annotation(case_id).human_check == "verified"


def test_cost_and_latency_are_unknown_in_replay(report: dict[str, Any]) -> None:
    for item in report["results"]:
        if not item["applicable"]:
            continue
        assert item["cost"]["known"] is False
        assert item["cost"]["amount"] is None
        assert item["latency"]["known"] is False
        assert item["latency"]["p50_ms"] is None
    assert report["traceability"]["model"]["mode"] == "replay"
    assert report["traceability"]["model"]["live_authorized"] is False


def test_run_is_reproducible_across_run_ids() -> None:
    first = product_evaluation.run_evaluation(run_id="a")
    second = product_evaluation.run_evaluation(run_id="b")
    assert [item.get("output_digest") for item in first["results"]] == [
        item.get("output_digest") for item in second["results"]
    ]
    assert first["metrics"] == second["metrics"]


def test_case_and_variant_filters_and_unknown_ids() -> None:
    filtered = product_evaluation.run_evaluation(
        run_id="filter", case_ids=["CASE-006"], variant_ids=["prompt_candidate"]
    )
    assert len(filtered["results"]) == 1
    assert filtered["results"][0]["case_id"] == "CASE-006"
    with pytest.raises(product_evaluation.EvaluationRequestError):
        product_evaluation.run_evaluation(case_ids=["nope"])
    with pytest.raises(product_evaluation.EvaluationRequestError):
        product_evaluation.run_evaluation(variant_ids=["nope"])


def test_run_passes_only_when_the_bench_itself_holds(report: dict[str, Any]) -> None:
    assert report["run_passed"] is True
    assert report["self_check"]["passed"] is True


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


def test_http_evaluation_replays_without_touching_business_data(
    evaluation_admin: Admin,
) -> None:
    response = evaluation_admin.post(EVALUATION_PATH, {"run_id": "http-run"}, None)
    assert response.status_code == 200
    body = response.json()
    assert body["dataset"]["case_count"] == 20
    assert body["mode"] == "replay"
    assert body["guarantees"]["no_business_store_writes"] is True
    assert body["self_check"]["passed"] is True


def test_http_evaluation_ignores_a_caller_supplied_scope(evaluation_admin: Admin) -> None:
    response = evaluation_admin.post(
        EVALUATION_PATH, {"run_id": "http-scope", "scope_id": "normal"}, None
    )
    assert response.status_code == 200
    body = response.json()
    # 调用方传的范围被 extra="ignore" 丢弃：报告里不存在任何 scope 标识，
    # 数据集摘要也与评测台自建的数据集逐字一致。
    assert _keys_named(body, "scope_id") == []
    assert body["dataset"]["digest"] == product_evaluation._dataset_digest()


def test_http_case_catalogue_is_read_only(evaluation_admin: Admin) -> None:
    response = evaluation_admin.client.get(CASE_PATH)
    assert response.status_code == 200
    body = response.json()
    assert len(body["cases"]) == 20
    assert len(body["variants"]) == 4
    for entry in body["cases"]:
        for key in REQUIRED_CASE_FIELDS:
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

    unknown = evaluation_admin.post(EVALUATION_PATH, {"case_ids": ["nope"]}, None)
    assert unknown.status_code == 422


def _keys_named(payload: Any, name: str) -> list[str]:
    found: list[str] = []
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key == name:
                found.append(key)
            found.extend(_keys_named(value, name))
    elif isinstance(payload, list):
        for item in payload:
            found.extend(_keys_named(item, name))
    return found
