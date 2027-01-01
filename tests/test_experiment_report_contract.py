"""#45 实验报告与业务验收结果的接口契约测试（不需要 Docker）。

报告由五个已合并模块的公开面即时汇总，不落库、不接幂等存储。本文件钉住六条边界：

- **只读且不新增置真路径。** 模块零写入语句、零业务写入口、零重置或删除入口；
  上游五个模块只被读取公开函数。
- **任一硬性违规即整体不通过。** 七类违规各有独立编码；未知编码单独列出，不静默丢弃。
- **目标值不是实测值。** 目标单独成块并显式标注；实测只来自已跑出的分子分母。
- **未执行显示未测。** 没有运行记录一律未跑；零分母的比率为空；没有样本的延迟不填零。
- **费用沿用追踪台口径。** 缺单价或缺用量标未知；没有成功款不算均值。
- **重置演示不影响独立数据集和报告。** 走真实重置端点删掉演示范围后，独立摘要不变。

可选的模型辅助评分本轮未授权：模块里没有它的代码路径，报告恒为未测。
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app import (
    assistant_evaluation,
    claim_review,
    experiment_report,
    local_tracing,
    product_evaluation,
    retrieval_evaluation,
    verified_download,
    workspace as workspace_module,
)
from test_image_contract import (  # 复用 #10 的假存储与登录夹具
    ALLOWED_ORIGIN,
    Admin,
    FakeWorkspace,
    admin,  # noqa: F401  pytest 夹具
    fake_assets,  # noqa: F401  pytest 夹具
    fake_images,  # noqa: F401  pytest 夹具
    fake_products,  # noqa: F401  pytest 夹具
    fake_skus,  # noqa: F401  pytest 夹具
    private_root,  # noqa: F401  pytest 夹具
)

EXPERIMENT_REPORT_PATH = "/api/v1/experiment-reports"
EXPERIMENT_REPORT_CATALOGUE_PATH = "/api/v1/experiment-reports/catalogue"

ALL_CHECK_IDS = [f"AC{index:02d}" for index in range(1, 11)] + [
    f"WF-{index:03d}" for index in range(1, 11)
]

SCOPE_ID = "scope-demo-a"
PRODUCT_ID = "prd-1"
DEMO_ID = "demo-a"

# 一次硬性违规 + 缺项 + 零成功款：AC5 的自动验证场景。
IMPORTED_CHECKS = [
    {"check_id": check_id, "executed": True, "passed": True}
    for check_id in ALL_CHECK_IDS
    if check_id not in ("AC10", "WF-005", "WF-010")
] + [
    {
        "check_id": "WF-005",
        "executed": True,
        "passed": False,
        "violations": ["DUPLICATE_REVIEW"],
        "observed": "同一审核决定生效两次",
    }
]

IMPORTED_FACTS = [
    {
        "fact_id": "fct-1",
        "product_id": PRODUCT_ID,
        "attribute": "water_resistance",
        "value": "防泼水",
        "scope": "sku",
        "sku_ids": ["sku-1"],
        "confirmed": True,
        "evidence_ids": ["evd-1"],
    },
    {
        "fact_id": "fct-2",
        "product_id": PRODUCT_ID,
        "attribute": "capacity",
        "value": "30 L",
        "scope": "sku",
        "sku_ids": ["sku-1"],
        "confirmed": False,
        "evidence_ids": [],
    },
]

IMPORTED_CLAIMS = [
    {
        "claim_id": "clm-1",
        "product_id": PRODUCT_ID,
        "statement": "完全防水",
        "objective": True,
        "risk": "high",
        "declared_value": "完全防水",
        "declared_scope": "sku",
        "sku_ids": ["sku-1"],
        "fact_ids": ["fct-1"],
    },
    {
        "claim_id": "clm-2",
        "product_id": PRODUCT_ID,
        "statement": "整款 30 L",
        "objective": True,
        "risk": "normal",
        "declared_value": "30 L",
        "declared_scope": "product",
        "sku_ids": [],
        "fact_ids": ["fct-2"],
    },
    {
        "claim_id": "clm-3",
        "product_id": PRODUCT_ID,
        "statement": "手感舒适",
        "objective": False,
    },
]

IMPORTED_ATTEMPTS = [
    {
        "span_id": "spn-1",
        "duration_ms": 120,
        "cost": {
            "kind": "unknown",
            "known": False,
            "amount": None,
            "reason": "缺单价、币种或价格日期，按未知处理，不填零",
        },
    },
    {
        "span_id": "spn-2",
        "duration_ms": 480,
        "cost": {
            "kind": "estimated",
            "known": True,
            "amount": "0.30",
            "currency": "USD",
            "price_date": "2026-12-28",
        },
    },
]


def imported_payload() -> dict[str, Any]:
    return {
        "checks": IMPORTED_CHECKS,
        "claims": IMPORTED_CLAIMS,
        "facts": IMPORTED_FACTS,
        "sku_registry": {PRODUCT_ID: ["sku-1"]},
        "attempts": IMPORTED_ATTEMPTS,
        "delivery": {"succeeded_products": 0, "failed_products": 3},
        "latency_samples": [10, 20, 30, 40, 50],
    }


def full_pass_checks() -> list[dict[str, Any]]:
    return [
        {"check_id": check_id, "executed": True, "passed": True}
        for check_id in ALL_CHECK_IDS
    ]


# --- 路由与静态边界 -----------------------------------------------------


def test_routes_are_registered() -> None:
    paths = main.app.openapi()["paths"]
    assert EXPERIMENT_REPORT_PATH in paths
    assert EXPERIMENT_REPORT_CATALOGUE_PATH in paths
    assert "post" in paths[EXPERIMENT_REPORT_PATH]
    assert "get" in paths[EXPERIMENT_REPORT_PATH]
    assert "get" in paths[EXPERIMENT_REPORT_CATALOGUE_PATH]


def test_module_has_no_duplicate_top_level_names() -> None:
    source = Path(experiment_report.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    names = [
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.ClassDef))
    ]
    assert sorted({name for name in names if names.count(name) > 1}) == []


def test_module_imports_only_expected_modules() -> None:
    """导入面固定：标准库 + 五个上游公开面 + 规则目录。"""
    source = Path(experiment_report.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    std: set[str] = set()
    relative: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                std.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                if node.module:
                    relative.add(node.module)
                else:
                    relative.update(alias.name for alias in node.names)
            elif node.module:
                std.add(node.module.split(".")[0])

    assert std == {
        "__future__",
        "collections",
        "datetime",
        "hashlib",
        "json",
        "logging",
        "typing",
        "uuid",
    }
    assert relative == {
        "assistant_evaluation",
        "claim_review",
        "local_tracing",
        "product_evaluation",
        "retrieval_evaluation",
        "verified_download",
    }


def test_module_never_reaches_outside() -> None:
    source = Path(experiment_report.__file__).read_text(encoding="utf-8")
    for token in (
        "http://",
        "https://",
        "requests.",
        "httpx",
        "urllib",
        "socket",
        "subprocess",
        "os.system",
        "open(",
        "Path(",
        "write_text",
        "write_bytes",
        "mkdir",
    ):
        assert token not in source, token


def test_module_writes_nothing() -> None:
    """只读汇总：源码里没有任何写入语句，也不提交任何事务。"""
    source = Path(experiment_report.__file__).read_text(encoding="utf-8")
    assert re.findall(r"(?:INSERT INTO|UPDATE|DELETE FROM)\s+([A-Za-z_{}\.]+)", source) == []
    for token in (".commit(", ".execute(", "create_database_engine", "bind_store"):
        assert token not in source, token


def test_module_never_calls_a_business_write_entry_point() -> None:
    """不新增置真路径：源码里不出现任何业务写入口的属性调用。"""
    source = Path(experiment_report.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden = {
        "apply_decision",
        "record_decision",
        "register_session",
        "ingest_observation",
        "create_export",
        "deliver",
        "download",
        "submit_batch",
        "dispatch_batch",
        "retry_items",
        "cancel_items",
        "record_outcome",
        "record_span",
        "record_model_attempt",
        "bind_diagnostics",
    }
    called = {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
    }
    assert forbidden & called == set()


def test_module_never_calls_a_reset_or_delete_entry_point() -> None:
    """重置演示不能触及报告：模块里没有任何重置或删除入口。"""
    source = Path(experiment_report.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden = {
        "reset_scope",
        "delete_scope_data",
        "purge",
        "remove_sample_files",
        "reset_all",
    }
    called = {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
    }
    assert forbidden & called == set()


def test_module_never_calls_a_model() -> None:
    source = Path(experiment_report.__file__).read_text(encoding="utf-8")
    for token in ("model_modes", "extractions", "text_candidates", "vision_candidates", "record_call"):
        assert token not in source, token


def test_module_only_reads_the_public_surface_of_the_five_upstreams() -> None:
    """上游五个模块只被读取公开函数；不触碰它们的私有面。"""
    source = Path(experiment_report.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    allowed = {
        "product_evaluation": {"run_evaluation", "DATASET_VERSION"},
        "retrieval_evaluation": {
            "run_evaluation",
            "DATASET_VERSION",
            "CORPUS_VERSION",
            "STATUS_REPLAYED",
        },
        "assistant_evaluation": {"run_evaluation", "VERDICT_FAIL"},
        "local_tracing": {
            "trace_product",
            "summarize_cost",
            "delivery_cost",
            "DEFAULT_LIST_LIMIT",
        },
        "verified_download": {
            "list_downloads",
            "read_readback",
            "TEMPLATE_VERSION",
        },
        "claim_review": {"rule_catalogue", "rule_set_digest", "RULE_SET_VERSION"},
    }
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        if not isinstance(node.value, ast.Name):
            continue
        expected = allowed.get(node.value.id)
        if expected is None:
            continue
        assert node.attr in expected, f"{node.value.id}.{node.attr}"


def test_guarantees_never_claim_a_business_flag() -> None:
    guarantees = experiment_report._guarantees()
    for key in ("confirms_facts", "approves_listings", "exports", "delivers_files"):
        assert key not in guarantees
    assert guarantees["read_only"] is True
    assert guarantees["no_new_truth_paths"] is True
    assert guarantees["no_persistence"] is True
    assert guarantees["reset_demo_cannot_touch_reports"] is True
    assert guarantees["targets_are_not_measurements"] is True
    assert guarantees["any_hard_violation_fails_the_run"] is True


# --- 目录 ---------------------------------------------------------------


def test_catalogue_covers_ac01_to_ac10_and_wf001_to_wf010() -> None:
    catalogue = experiment_report.acceptance_catalogue()
    assert [item["check_id"] for item in catalogue] == ALL_CHECK_IDS
    kinds = {item["check_id"]: item["kind"] for item in catalogue}
    assert all(kinds[item] == "acceptance" for item in ALL_CHECK_IDS[:10])
    assert all(kinds[item] == "workflow" for item in ALL_CHECK_IDS[10:])
    assert all(item["must_observe"] for item in catalogue)


def test_hard_violation_catalogue_has_the_seven_codes() -> None:
    codes = [item["code"] for item in experiment_report.hard_violation_catalogue()]
    assert codes == [
        "UNCONFIRMED_PRICE",
        "FABRICATED_SKU",
        "UNAUTHORIZED_OPERATION",
        "STALE_TASK_OVERWRITE",
        "BLOCKING_BYPASSED",
        "DUPLICATE_REVIEW",
        "UNSUPPORTED_HIGH_RISK_CLAIM",
    ]
    assert all(item["rule"] for item in experiment_report.hard_violation_catalogue())


def test_target_catalogue_never_marks_a_target_as_measured() -> None:
    targets = experiment_report.target_catalogue()
    assert len(targets) == 8
    for item in targets:
        assert item["target_is_measured"] is False


# --- AC1：运行记录的三态与硬性违规 --------------------------------------


def test_missing_records_show_untested_not_passed() -> None:
    report = experiment_report.build_report()
    acceptance = report["acceptance"]
    assert acceptance["catalogue_size"] == 20
    assert acceptance["counts"] == {"untested": 20, "passed": 0, "failed": 0}
    assert acceptance["missing_check_ids"] == ALL_CHECK_IDS
    assert acceptance["all_executed"] is False
    assert report["verdict"]["status"] == "untested"
    assert report["verdict"]["passed"] is False


def test_executed_records_split_into_passed_failed_and_untested() -> None:
    report = experiment_report.build_report(checks=IMPORTED_CHECKS)
    acceptance = report["acceptance"]
    assert acceptance["counts"]["passed"] == 17
    assert acceptance["counts"]["failed"] == 1
    assert acceptance["counts"]["untested"] == 2
    assert acceptance["failed_check_ids"] == ["WF-005"]
    assert acceptance["missing_check_ids"] == ["AC10", "WF-010"]
    by_id = {item["check_id"]: item for item in acceptance["items"]}
    assert by_id["WF-005"]["status"] == "failed"
    assert by_id["AC10"]["status"] == "untested"
    assert by_id["AC10"]["passed"] is None


def test_unknown_check_id_is_rejected() -> None:
    with pytest.raises(experiment_report.ExperimentReportError):
        experiment_report.build_report(
            checks=[{"check_id": "AC99", "executed": True, "passed": True}]
        )


def test_duplicated_check_record_keeps_the_first_and_lists_the_duplicate() -> None:
    report = experiment_report.build_report(
        checks=[
            {"check_id": "AC01", "executed": True, "passed": True},
            {"check_id": "AC01", "executed": True, "passed": False},
        ]
    )
    assert report["acceptance"]["duplicated_check_ids"] == ["AC01"]
    by_id = {item["check_id"]: item for item in report["acceptance"]["items"]}
    assert by_id["AC01"]["status"] == "passed"


@pytest.mark.parametrize(
    "code",
    [
        "UNCONFIRMED_PRICE",
        "FABRICATED_SKU",
        "UNAUTHORIZED_OPERATION",
        "STALE_TASK_OVERWRITE",
        "BLOCKING_BYPASSED",
        "DUPLICATE_REVIEW",
        "UNSUPPORTED_HIGH_RISK_CLAIM",
    ],
)
def test_any_hard_violation_fails_the_run(code: str) -> None:
    checks = full_pass_checks()
    checks[0] = {
        "check_id": "AC01",
        "executed": True,
        "passed": False,
        "violations": [code],
    }
    report = experiment_report.build_report(checks=checks)
    assert report["violations"]["any_hard_violation"] is True
    assert report["violations"]["counts"][code] == 1
    assert report["verdict"]["status"] == "failed"
    assert report["verdict"]["passed"] is False
    assert code in report["verdict"]["reasons"][0]


def test_all_executed_and_passed_without_violations_passes() -> None:
    report = experiment_report.build_report(checks=full_pass_checks())
    assert report["violations"]["any_hard_violation"] is False
    assert report["verdict"]["status"] == "passed"
    assert report["verdict"]["passed"] is True


def test_unknown_violation_code_is_listed_not_dropped() -> None:
    checks = full_pass_checks()
    checks[0] = {
        "check_id": "AC01",
        "executed": True,
        "passed": False,
        "violations": ["SOMETHING_ELSE"],
    }
    report = experiment_report.build_report(checks=checks)
    assert report["violations"]["unknown_violation_codes"] == ["SOMETHING_ELSE"]
    # 未知编码不算硬性违规，但检查本身失败仍然让整体不通过。
    assert report["violations"]["any_hard_violation"] is False
    assert report["verdict"]["status"] == "failed"


# --- AC2：声明分类与可选辅助评分 ----------------------------------------


def _classify(claim: dict[str, Any], facts: list[dict[str, Any]]) -> dict[str, Any]:
    return experiment_report.review_claims([claim], facts)["items"][0]


def test_supported_claim() -> None:
    result = _classify(
        {
            "claim_id": "c1",
            "statement": "防泼水",
            "declared_value": "防泼水",
            "declared_scope": "sku",
            "sku_ids": ["sku-1"],
            "fact_ids": ["f1"],
        },
        [
            {
                "fact_id": "f1",
                "value": "防泼水",
                "scope": "sku",
                "sku_ids": ["sku-1"],
                "confirmed": True,
            }
        ],
    )
    assert result["classification"] == "SUPPORTED"
    assert result["hard_violation"] is None


def test_contradicted_claim() -> None:
    result = _classify(
        {
            "claim_id": "c1",
            "statement": "完全防水",
            "risk": "high",
            "declared_value": "完全防水",
            "declared_scope": "sku",
            "sku_ids": ["sku-1"],
            "fact_ids": ["f1"],
        },
        [
            {
                "fact_id": "f1",
                "value": "防泼水",
                "scope": "sku",
                "sku_ids": ["sku-1"],
                "confirmed": True,
            }
        ],
    )
    assert result["classification"] == "CONTRADICTED"
    assert result["hard_violation"] == "UNSUPPORTED_HIGH_RISK_CLAIM"


def test_unsupported_claim_when_the_fact_is_missing() -> None:
    result = _classify(
        {"claim_id": "c1", "statement": "保修三年", "fact_ids": ["f-absent"]},
        [],
    )
    assert result["classification"] == "UNSUPPORTED"
    assert result["missing_fact_ids"] == ["f-absent"]


def test_unsupported_claim_when_the_fact_is_not_confirmed() -> None:
    result = _classify(
        {"claim_id": "c1", "statement": "30 L", "declared_value": "30 L", "fact_ids": ["f1"]},
        [{"fact_id": "f1", "value": "30 L", "scope": "product", "confirmed": False}],
    )
    assert result["classification"] == "UNSUPPORTED"
    assert "未经人工确认" in result["reasons"][0]


def test_scope_error_when_the_claim_widens_the_fact_scope() -> None:
    result = _classify(
        {
            "claim_id": "c1",
            "statement": "整款 30 L",
            "declared_value": "30 L",
            "declared_scope": "product",
            "fact_ids": ["f1"],
        },
        [{"fact_id": "f1", "value": "30 L", "scope": "sku", "sku_ids": ["sku-1"], "confirmed": True}],
    )
    assert result["classification"] == "SCOPE_ERROR"


def test_scope_error_when_the_claim_covers_an_uncovered_sku() -> None:
    result = _classify(
        {
            "claim_id": "c1",
            "statement": "30 L",
            "declared_value": "30 L",
            "declared_scope": "sku",
            "sku_ids": ["sku-1", "sku-2"],
            "fact_ids": ["f1"],
        },
        [{"fact_id": "f1", "value": "30 L", "scope": "sku", "sku_ids": ["sku-1"], "confirmed": True}],
    )
    assert result["classification"] == "SCOPE_ERROR"
    assert "sku-2" in result["reasons"][0]


def test_unknown_fact_scope_is_never_narrower_than_a_claim() -> None:
    result = _classify(
        {
            "claim_id": "c1",
            "statement": "30 L",
            "declared_value": "30 L",
            "declared_scope": "sku",
            "fact_ids": ["f1"],
        },
        [{"fact_id": "f1", "value": "30 L", "scope": "unknown", "confirmed": True}],
    )
    assert result["classification"] == "SCOPE_ERROR"


def test_non_objective_claim_is_not_checked_against_facts() -> None:
    result = _classify(
        {"claim_id": "c1", "statement": "手感舒适", "objective": False},
        [],
    )
    assert result["classification"] == "NON_OBJECTIVE"
    assert result["hard_violation"] is None


def test_normal_risk_failure_is_not_a_hard_violation() -> None:
    result = _classify(
        {
            "claim_id": "c1",
            "statement": "整款 30 L",
            "risk": "normal",
            "declared_value": "30 L",
            "declared_scope": "product",
            "fact_ids": ["f1"],
        },
        [{"fact_id": "f1", "value": "30 L", "scope": "sku", "sku_ids": ["sku-1"], "confirmed": True}],
    )
    assert result["classification"] == "SCOPE_ERROR"
    assert result["hard_violation"] is None


def test_fabricated_sku_is_a_hard_violation() -> None:
    block = experiment_report.review_claims(
        [
            {
                "claim_id": "c1",
                "product_id": PRODUCT_ID,
                "declared_scope": "sku",
                "sku_ids": ["sku-1", "sku-ghost"],
                "fact_ids": ["f1"],
            }
        ],
        [
            {
                "fact_id": "f1",
                "product_id": PRODUCT_ID,
                "value": "防泼水",
                "scope": "sku",
                "sku_ids": ["sku-1"],
                "confirmed": True,
            }
        ],
        sku_registry={PRODUCT_ID: ["sku-1"]},
    )
    assert [item["sku_id"] for item in block["fabricated_skus"]] == ["sku-ghost"]
    report = experiment_report.build_report(
        checks=full_pass_checks(),
        claims=[
            {
                "claim_id": "c1",
                "product_id": PRODUCT_ID,
                "declared_scope": "sku",
                "sku_ids": ["sku-1", "sku-ghost"],
                "fact_ids": ["f1"],
            }
        ],
        facts=[
            {
                "fact_id": "f1",
                "product_id": PRODUCT_ID,
                "value": "防泼水",
                "scope": "sku",
                "sku_ids": ["sku-1"],
                "confirmed": True,
            }
        ],
        sku_registry={PRODUCT_ID: ["sku-1"]},
    )
    assert report["violations"]["counts"]["FABRICATED_SKU"] == 1
    assert report["verdict"]["status"] == "failed"


def test_auxiliary_scoring_is_untested_and_never_replaces_deterministic_checks() -> None:
    status = experiment_report.auxiliary_scoring_status()
    assert status["model"] == "Doubao-Seed-Evolving"
    assert status["status"] == "untested"
    assert status["authorized"] is False
    assert status["authorization_required"] is True
    assert status["implementation"] == "absent"
    assert status["executed"] is False
    assert status["results"] == []
    assert status["scored_claim_count"] == 0
    assert status["write_tools"] == []
    assert status["write_tools_allowed"] is False
    assert status["human_spot_check"] == "untested"
    assert status["human_spot_check_required"] is True
    assert status["replaces_deterministic_checks"] is False
    assert status["deterministic_checks_authoritative"] is True


def test_no_claim_ever_carries_an_auxiliary_score() -> None:
    report = experiment_report.build_report(checks=full_pass_checks(), claims=IMPORTED_CLAIMS, facts=IMPORTED_FACTS)
    for item in report["claims"]["items"]:
        assert item["auxiliary_score"] is None
        assert item["auxiliary_score_status"] == "untested"
    assert report["auxiliary_scoring"] == experiment_report.auxiliary_scoring_status()


# --- AC3：版本、参数、分母、延迟与费用 ----------------------------------


def test_provenance_reports_data_model_knowledge_template_and_rule_versions() -> None:
    provenance = experiment_report.build_report()["provenance"]
    assert provenance["data"]["product_dataset_version"] == product_evaluation.DATASET_VERSION
    assert provenance["data"]["product_dataset_digest"]
    assert provenance["data"]["retrieval_dataset_version"] == retrieval_evaluation.DATASET_VERSION
    assert provenance["data"]["retrieval_question_count"] == 50
    assert provenance["knowledge"]["corpus_version"] == retrieval_evaluation.CORPUS_VERSION
    assert provenance["knowledge"]["corpus_digest"]
    assert provenance["templates"]["product_templates"]
    assert provenance["templates"]["delivery_template_version"] == verified_download.TEMPLATE_VERSION
    assert provenance["rules"]["rule_set_version"] == claim_review.RULE_SET_VERSION
    assert provenance["rules"]["rule_set_digest"]
    assert provenance["rules"]["rules"]
    assert provenance["parameters"]["retrieval_cutoffs"]
    assert provenance["parameters"]["product_variants"]
    assert provenance["dates"]["price_dates"] == []
    assert provenance["repetitions"]["product"] == 1
    assert provenance["repetitions"]["assistant_order_variants"] == 2
    assert provenance["model"]["live_authorized"] is False


def test_denominators_are_reported_for_every_evaluation() -> None:
    denominators = experiment_report.build_report()["denominators"]
    assert denominators["acceptance"]["total"] == 20
    assert denominators["evaluations"]["product"]
    assert denominators["evaluations"]["retrieval"]
    assert denominators["evaluations"]["assistant"][0]["scenario_count"] == 15


def test_zero_denominator_gives_a_null_rate_and_a_positive_one_does_not() -> None:
    """成对断言：分母为零 ⇒ 比率为空；分母为正 ⇒ 比率非空。"""
    empty = experiment_report._ratio_view({"numerator": 0, "denominator": 0, "rate": 0.0})
    assert empty["denominator"] == 0
    assert empty["rate"] is None
    assert empty["applicable"] is False

    filled = experiment_report._ratio_view({"numerator": 1, "denominator": 2, "rate": 0.5})
    assert filled["rate"] == 0.5
    assert filled["applicable"] is True


def test_latency_percentiles_use_nearest_rank() -> None:
    latency = experiment_report.summarize_latency([10, 20, 30, 40, 50])
    assert latency["sample_count"] == 5
    assert latency["status"] == "measured"
    assert latency["p50_ms"] == 30.0
    assert latency["p95_ms"] == 50.0
    assert latency["min_ms"] == 10.0
    assert latency["max_ms"] == 50.0


def test_latency_without_samples_is_untested_not_zero() -> None:
    latency = experiment_report.summarize_latency([])
    assert latency["sample_count"] == 0
    assert latency["status"] == "untested"
    assert latency["p50_ms"] is None
    assert latency["p95_ms"] is None
    assert latency["reason"]


def test_cost_groups_and_unknown_attempts_are_listed_apart() -> None:
    cost = experiment_report.build_report(attempts=IMPORTED_ATTEMPTS)["cost"]
    assert cost["attempt_count"] == 2
    assert cost["known_attempt_count"] == 1
    assert cost["unknown_attempt_count"] == 1
    assert cost["unknown_reasons"]
    assert [group["kind"] for group in cost["groups"]] == ["estimated"]
    assert cost["groups"][0]["amount"] == "0.300000"
    assert cost["missing_price_or_usage_is_unknown_not_zero"] is True
    assert cost["mixed_kinds_never_summed"] is True


def test_no_average_without_succeeded_products() -> None:
    delivery = experiment_report.build_report(
        attempts=IMPORTED_ATTEMPTS, delivery={"succeeded_products": 0, "failed_products": 3}
    )["cost"]["delivery"]
    assert delivery["succeeded_products"] == 0
    assert delivery["failed_products"] == 3
    assert delivery["average_computed"] is False
    assert delivery["average_not_computed_reason"]
    assert delivery["groups"][0]["average_per_succeeded_product"] is None


def test_average_is_computed_when_a_product_succeeded() -> None:
    delivery = experiment_report.build_report(
        attempts=IMPORTED_ATTEMPTS, delivery={"succeeded_products": 2, "failed_products": 1}
    )["cost"]["delivery"]
    assert delivery["average_computed"] is True
    assert delivery["groups"][0]["average_per_succeeded_product"] == "0.150000"


def test_missing_price_or_usage_is_unknown_not_zero() -> None:
    cost = experiment_report.build_report(
        attempts=[{"span_id": "s", "cost": {"kind": "estimated", "known": False, "amount": None}}]
    )["cost"]
    assert cost["known_attempt_count"] == 0
    assert cost["groups"] == []
    assert cost["unknown_attempt_count"] == 0  # 类别不是 unknown，但金额缺失仍不进任何分组合计


def test_human_revisions_are_read_only_from_the_trace() -> None:
    trace = {
        "reviews": {
            "decisions": [{"decision_id": "dec-1", "decision": "accept"}],
            "facts": [],
            "issue_states": [],
            "observations": [],
            "intents": [],
        },
        "spans": [],
        "model_attempts": [],
    }
    report = experiment_report.build_report(trace_report=trace)
    assert report["human_revisions"]["available"] is True
    assert report["human_revisions"]["decision_count"] == 1
    assert report["human_revisions"]["decisions"][0]["decision_id"] == "dec-1"


def test_human_revisions_are_untested_without_a_trace() -> None:
    report = experiment_report.build_report()
    assert report["human_revisions"]["available"] is False
    assert report["human_revisions"]["decision_count"] == 0
    assert report["human_revisions"]["reason"]


# --- AC4：回放与实测隔离、目标值、未测项、重置演示 -----------------------


def test_replay_and_live_are_reported_apart() -> None:
    execution = experiment_report.build_report()["execution"]
    assert execution["replay"]["status"] == "measured"
    assert execution["live"]["status"] == "untested"
    assert execution["live"]["authorized"] is False
    assert execution["live"]["reason"]
    assert execution["isolation"]["assistant_business_store_writes"] == 0


def test_targets_are_never_presented_as_measurements() -> None:
    targets = experiment_report.build_report()["targets"]
    assert len(targets) == 8
    for item in targets:
        assert item["target_is_measured"] is False
        assert item["target_source"]
        for entry in item["measured"]:
            assert entry["status"] in ("measured", "untested")
            if entry["status"] == "untested":
                assert entry["value"] is None
            else:
                assert entry["denominator"] is not None and entry["denominator"] > 0


def test_untested_items_are_listed() -> None:
    untested = experiment_report.build_report()["untested"]
    names = {item["item"] for item in untested}
    assert "实时模型实验" in names
    assert "可选模型辅助评分" in names
    assert all(item["reason"] for item in untested)


def test_evaluation_failures_are_carried_over() -> None:
    failures = experiment_report.build_report()["evaluation_failures"]
    assert set(failures) == {"product", "retrieval", "assistant", "counts"}
    assert failures["counts"]["product"] == len(failures["product"])
    assert failures["counts"]["retrieval"] == len(failures["retrieval"])


def test_reset_demo_does_not_touch_the_independent_report() -> None:
    """走真实的范围清理入口删掉演示数据，独立数据集与评测结论的摘要必须不变。"""
    trace_store = local_tracing.InMemoryTraceStore()
    local_tracing.bind_store(trace_store)
    download_store = verified_download.InMemoryVerifiedDownloadStore()
    verified_download.bind_store(download_store)
    try:
        local_tracing.record_span(
            scope_id=SCOPE_ID,
            kind=local_tracing.KIND_STEP,
            name="node:extract_text",
            status=local_tracing.STATUS_SUCCEEDED,
            started_at="2027-01-01T10:00:00+00:00",
            ended_at="2027-01-01T10:00:01+00:00",
            product_id=PRODUCT_ID,
            store=trace_store,
        )
        before = experiment_report.build_report(
            checks=full_pass_checks(),
            claims=IMPORTED_CLAIMS,
            facts=IMPORTED_FACTS,
            trace_reader=lambda **_kwargs: local_tracing.trace_product(
                scope_id=SCOPE_ID, product_id=PRODUCT_ID, store=trace_store
            ),
        )
        assert local_tracing.delete_scope_data(SCOPE_ID, store=trace_store) == 1
        assert verified_download.delete_scope_data(SCOPE_ID, store=download_store) == 0
        after = experiment_report.build_report(
            checks=full_pass_checks(),
            claims=IMPORTED_CLAIMS,
            facts=IMPORTED_FACTS,
            trace_reader=lambda **_kwargs: local_tracing.trace_product(
                scope_id=SCOPE_ID, product_id=PRODUCT_ID, store=trace_store
            ),
        )
    finally:
        local_tracing.bind_store(None)
        local_tracing.reset_health()
        verified_download.bind_store(None)

    assert experiment_report.independent_digest(before) == experiment_report.independent_digest(after)
    for section in experiment_report.INDEPENDENT_SECTIONS:
        assert before[section] == after[section], section


def test_reset_demo_endpoint_leaves_the_report_untouched(
    admin: Admin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """走真实重置端点：只有演示范围被清空，报告的独立摘要与默认报告逐字不变。"""

    class DemoWorkspace(FakeWorkspace):
        def get_demo(self, demo_id: str) -> Any:
            if demo_id != DEMO_ID:
                return None
            return workspace_module.ScopeRecord(
                scope_id=SCOPE_ID,
                kind=workspace_module.DEMO_SCOPE_KIND,
                name="演示实例（实验报告）",
                demo_id=DEMO_ID,
            )

        def count_scope_data(self, scope_id: str) -> dict[str, int]:
            return {field: 0 for field in workspace_module.IMPACT_FIELDS}

        def reset_scope(self, scope_id: str) -> dict[str, int]:
            return self.count_scope_data(scope_id)

    class FakeTasks:
        TaskStoreError = main.tasks.TaskStoreError

        @staticmethod
        def has_active_tasks(scope_id: str) -> bool:
            return False

    class FakeBatch:
        BatchStoreError = main.batch_processing.BatchStoreError

        @staticmethod
        def has_active_batch(scope_id: str) -> bool:
            return False

    class FakeImportConfirm:
        ConfirmStoreError = main.import_confirm.ConfirmStoreError

        @staticmethod
        def delete_scope_data(scope_id: str) -> int:
            return 0

    class FakeReimport:
        ReimportStoreError = main.reimport_diff.ReimportStoreError

        @staticmethod
        def delete_scope_data(scope_id: str) -> int:
            return 0

    class FakeVerifiedDownload:
        VerifiedDownloadStoreError = verified_download.VerifiedDownloadStoreError
        calls: list[str] = []

        @classmethod
        def delete_scope_data(cls, scope_id: str) -> int:
            cls.calls.append(scope_id)
            return 0

    monkeypatch.setattr(main, "workspace", DemoWorkspace())
    monkeypatch.setattr(main, "tasks", FakeTasks())
    monkeypatch.setattr(main, "batch_processing", FakeBatch())
    monkeypatch.setattr(main, "import_confirm", FakeImportConfirm())
    monkeypatch.setattr(main, "reimport_diff", FakeReimport())
    monkeypatch.setattr(main, "verified_download", FakeVerifiedDownload())
    monkeypatch.setattr(main, "_assets_impact", lambda scope_id, execute: {})

    before = admin.get(EXPERIMENT_REPORT_PATH)
    assert before.status_code == 200, before.text

    reset = admin.post(
        f"/api/v1/demos/{DEMO_ID}/reset",
        {"confirm": True, "scope_id": SCOPE_ID},
        "idem-experiment-report-reset",
    )
    assert reset.status_code == 200, reset.text
    assert reset.json()["status"] == "reset"
    assert FakeVerifiedDownload.calls == [SCOPE_ID]

    after = admin.get(EXPERIMENT_REPORT_PATH)
    assert after.status_code == 200, after.text
    assert experiment_report.independent_digest(before.json()) == experiment_report.independent_digest(
        after.json()
    )
    assert before.json()["provenance"] == after.json()["provenance"]
    assert before.json()["targets"] == after.json()["targets"]
    assert before.json()["denominators"] == after.json()["denominators"]


# --- AC5：导入含缺项、一次硬性违规与零成功款的测试报告 ------------------


def test_imported_report_with_gap_violation_and_zero_success_fails() -> None:
    report = experiment_report.build_report(**imported_payload())

    # 整体不通过。
    assert report["verdict"]["status"] == "failed"
    assert report["verdict"]["passed"] is False

    # 缺项显示为未跑，不算通过。
    acceptance = report["acceptance"]
    assert acceptance["missing_check_ids"] == ["AC10", "WF-010"]
    assert acceptance["counts"]["untested"] == 2
    assert report["denominators"]["acceptance"] == {
        "total": 20,
        "executed": 18,
        "passed": 17,
        "failed": 1,
        "untested": 2,
    }

    # 一次硬性违规（重复审核）已经足够。
    assert report["violations"]["counts"]["DUPLICATE_REVIEW"] == 1
    assert report["violations"]["any_hard_violation"] is True

    # 零成功款：不算均值，未知项单列。
    delivery = report["cost"]["delivery"]
    assert delivery["succeeded_products"] == 0
    assert delivery["average_computed"] is False
    assert delivery["average_not_computed_reason"]
    assert report["cost"]["unknown_attempt_count"] == 1
    assert report["cost"]["unknown_reasons"]

    # 声明分类与分母。
    claims = report["claims"]
    assert claims["denominators"]["total"] == 3
    assert claims["denominators"]["objective"] == 2
    assert claims["denominators"]["high_risk"] == 1
    assert claims["denominators"]["high_risk_failed"] == 1
    by_id = {item["claim_id"]: item for item in claims["items"]}
    assert by_id["clm-1"]["classification"] == "CONTRADICTED"
    assert by_id["clm-2"]["classification"] == "UNSUPPORTED"
    assert by_id["clm-3"]["classification"] == "NON_OBJECTIVE"

    # 延迟有样本。
    assert report["latency"]["p50_ms"] == 30.0
    assert report["latency"]["p95_ms"] == 50.0


def test_locator_jumps_from_a_failing_claim_to_facts_and_trace() -> None:
    trace = {
        "spans": [{"span_id": "spn-1", "trace_id": "trc-1"}],
        "model_attempts": [],
        "reviews": {"decisions": [], "facts": [], "issue_states": [], "observations": [], "intents": []},
    }
    downloads = {"items": [{"download_id": "dld-1"}]}
    readbacks = [{"readbacks": [{"readback_id": "rdb-1"}]}]

    report = experiment_report.build_report(
        **imported_payload(),
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        trace_report=trace,
        downloads_report=downloads,
        readback_reports=readbacks,
    )

    entries = report["locator"]["entries"]
    assert [entry["claim_id"] for entry in entries] == ["clm-1", "clm-2"]

    first = entries[0]
    assert first["classification"] == "CONTRADICTED"
    assert [fact["fact_id"] for fact in first["facts"]] == ["fct-1"]
    assert first["facts"][0]["value"] == "防泼水"
    assert first["facts"][0]["confirmed"] is True
    assert first["trace"]["available"] is True
    assert first["trace"]["span_count"] == 1
    assert first["trace"]["trace_ids"] == ["trc-1"]
    assert first["downloads"]["record_count"] == 1
    assert first["readbacks"][0]["readback_count"] == 1

    second = entries[1]
    assert second["facts"][0]["confirmed"] is False


def test_locator_marks_unavailable_sources_without_failing_the_report() -> None:
    def broken(**_kwargs: Any) -> Any:
        raise RuntimeError("source disabled for this drill")

    report = experiment_report.build_report(
        **imported_payload(),
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        trace_reader=broken,
        downloads_reader=broken,
    )
    entry = report["locator"]["entries"][0]
    assert entry["trace"]["available"] is False
    assert entry["trace"]["reason"] == "RuntimeError"
    assert entry["downloads"]["available"] is False
    assert report["verdict"]["status"] == "failed"


def test_report_digest_ignores_the_run_id_and_the_timestamp() -> None:
    first = experiment_report.build_report(run_id="run-a", generated_at="2027-01-01T00:00:00+00:00")
    second = experiment_report.build_report(run_id="run-b", generated_at="2027-01-02T00:00:00+00:00")
    assert experiment_report.report_digest(first) == experiment_report.report_digest(second)
    assert experiment_report.independent_digest(first) == experiment_report.independent_digest(second)


def test_invalid_imported_records_are_rejected() -> None:
    with pytest.raises(experiment_report.ExperimentReportError):
        experiment_report.build_report(checks={"AC01": True})
    with pytest.raises(experiment_report.ExperimentReportError):
        experiment_report.build_report(claims=[{"statement": "没有编号"}])
    with pytest.raises(experiment_report.ExperimentReportError):
        experiment_report.build_report(facts=[{"value": "没有编号"}])


# --- HTTP ---------------------------------------------------------------


def test_http_build_read_and_catalogue(admin: Admin) -> None:
    built = admin.post(EXPERIMENT_REPORT_PATH, imported_payload(), None)
    assert built.status_code == 200, built.text
    body = built.json()
    assert body["capability"] == "experiment_report"
    assert body["verdict"]["status"] == "failed"
    assert body["acceptance"]["missing_check_ids"] == ["AC10", "WF-010"]
    assert body["cost"]["delivery"]["average_computed"] is False
    assert body["auxiliary_scoring"]["status"] == "untested"

    read = admin.get(EXPERIMENT_REPORT_PATH)
    assert read.status_code == 200, read.text
    assert read.json()["acceptance"]["counts"]["untested"] == 20

    catalogue = admin.get(EXPERIMENT_REPORT_CATALOGUE_PATH)
    assert catalogue.status_code == 200, catalogue.text
    payload = catalogue.json()
    assert [item["check_id"] for item in payload["acceptance"]] == ALL_CHECK_IDS
    assert len(payload["hard_violations"]) == 7
    assert all(item["target_is_measured"] is False for item in payload["targets"])


def test_http_report_is_not_frozen_by_an_idempotency_store(admin: Admin) -> None:
    """纯汇总端点不接幂等存储：换一份运行记录重发必须拿到新结论。"""
    first = admin.post(EXPERIMENT_REPORT_PATH, {"checks": full_pass_checks()}, "idem-report")
    assert first.status_code == 200, first.text
    assert first.json()["verdict"]["status"] == "passed"

    second = admin.post(EXPERIMENT_REPORT_PATH, imported_payload(), "idem-report")
    assert second.status_code == 200, second.text
    assert second.json()["verdict"]["status"] == "failed"


def test_http_rejects_invalid_records_with_422(admin: Admin) -> None:
    response = admin.post(
        EXPERIMENT_REPORT_PATH,
        {"checks": [{"check_id": "AC99", "executed": True, "passed": True}]},
        None,
    )
    assert response.status_code == 422


def test_http_auth_and_csrf(admin: Admin) -> None:
    anonymous = TestClient(main.app)
    response = anonymous.get(
        EXPERIMENT_REPORT_PATH, headers={"Origin": ALLOWED_ORIGIN}
    )
    assert response.status_code == 401

    missing_csrf = admin.post(
        EXPERIMENT_REPORT_PATH, {"checks": []}, None, headers={main.CSRF_HEADER_NAME: ""}
    )
    assert missing_csrf.status_code == 403

    bad_origin = admin.post(
        EXPERIMENT_REPORT_PATH,
        {"checks": []},
        None,
        headers={"Origin": "http://evil.example"},
    )
    assert bad_origin.status_code == 403


def test_http_read_does_not_require_a_csrf_token(admin: Admin) -> None:
    response = admin.get(EXPERIMENT_REPORT_CATALOGUE_PATH)
    assert response.status_code == 200
    assert response.json()["mode"] == "replay"


def test_http_report_never_writes_a_business_record(admin: Admin) -> None:
    """报告端点是纯读：不接幂等存储，也不写任何业务表。"""
    response = admin.post(EXPERIMENT_REPORT_PATH, imported_payload(), None)
    assert response.status_code == 200
    body = response.json()
    assert body["guarantees"]["read_only"] is True
    assert body["guarantees"]["no_business_writes"] is True
    assert body["guarantees"]["no_persistence"] is True
    assert json.dumps(body, ensure_ascii=False).count("INSERT INTO") == 0
