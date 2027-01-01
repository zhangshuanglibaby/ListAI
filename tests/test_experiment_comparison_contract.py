"""#51 按样本比较两次实验的接口契约测试（不需要 Docker）。

对比由调用方传入的两份报告对象即时汇总，不落库、不接幂等存储。本文件钉住七条边界：

- **只读且不新增置真路径。** 模块零写入语句、零业务写入口、零重置或删除入口；
  上游两个模块只被读取公开函数。
- **没有运行记录存储。** 仓库里不存在历史运行库，本模块也不新建一个；历史报告只读。
- **配对与顺序无关。** 样本按稳定身份对齐；顺序不同、缺样本、有违规的两组也要配对正确。
- **新增、缺失与失败单独成块。** 三类都不进主分母；降级样本两头都交代。
- **不可比就不给差值。** 口径不同、模式不同、条件未知、结果未测、指标缺失时差值为空，
  绝不显示成零。
- **回放与实测不合并成提升结论。** 结论只会被标为受阻，任何字段都不给提升幅度。
- **多变量变化不可单独归因。** 两个及以上维度同时变化时归因被阻断并列出维度。

自动验证用「顺序不同、缺一个样本且存在违规」的两组结果核对配对。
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
    experiment_comparison,
    experiment_report,
    local_tracing,
    rerank_experiment,
    retrieval_evaluation,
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

EXPERIMENT_COMPARISON_PATH = "/api/v1/experiment-comparisons"
EXPERIMENT_COMPARISON_CATALOGUE_PATH = "/api/v1/experiment-comparisons/catalogue"

SCOPE_ID = "scp-compare-a"
PRODUCT_ID = "prd-1"

ALL_VIOLATION_CODES = [
    "UNCONFIRMED_PRICE",
    "FABRICATED_SKU",
    "UNAUTHORIZED_OPERATION",
    "STALE_TASK_OVERWRITE",
    "BLOCKING_BYPASSED",
    "DUPLICATE_REVIEW",
    "UNSUPPORTED_HIGH_RISK_CLAIM",
]

BASE_CONDITIONS: dict[str, Any] = {
    "data_group": {"dataset_version": "rag-eval-50-v1", "digest": "d1"},
    "model": {"model_id": "replay-fixture", "mode": "replay"},
    "templates": {"product": "tpl-1"},
    "knowledge_snapshot": {"corpus_version": "knowledge-snapshot-v1", "digest": "c1"},
    "mode": "replay",
    "caliber": {"cutoffs": {"recall": 5, "precision": 5, "ndcg": 5}},
}

SAMPLE_IDS = ["Q-001", "Q-002", "Q-003", "Q-004"]

BASE_METRICS: dict[str, dict[str, Any]] = {
    "Q-001": {"recall_at_5": {"rate": 1.0}, "ndcg": 1.0},
    "Q-002": {"recall_at_5": {"rate": 0.5}, "ndcg": 0.4},
    "Q-003": {"recall_at_5": {"rate": 0.0}, "ndcg": 0.0},
    "Q-004": {"recall_at_5": {"rate": 0.8}, "ndcg": 0.7},
}


def sample(
    sample_id: str,
    *,
    status: str = "measured",
    metrics: dict[str, Any] | None = None,
    degraded: bool = False,
    violations: list[str] | None = None,
    evidence_refs: list[str] | None = None,
    metric_calibers: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "sample_id": sample_id,
        "label": f"题 {sample_id}",
        "status": status,
        "degraded": degraded,
        "metrics": dict(BASE_METRICS[sample_id]) if metrics is None else metrics,
        "metric_calibers": metric_calibers or {},
        "violations": violations or [],
        "evidence_refs": evidence_refs if evidence_refs is not None else [f"evd-{sample_id}"],
        "trace_refs": [f"trc-{sample_id}"],
    }


def envelope(
    *,
    order: list[str] | None = None,
    skip: list[str] | None = None,
    conditions: dict[str, Any] | None = None,
    overrides: dict[str, dict[str, Any]] | None = None,
    run_id: str = "run-a",
    identity_key: str = "question_id",
    scope_id: str | None = SCOPE_ID,
    product_id: str | None = PRODUCT_ID,
) -> dict[str, Any]:
    ids = list(order if order is not None else SAMPLE_IDS)
    ids = [item for item in ids if item not in (skip or [])]
    samples = []
    for sample_id in ids:
        entry = sample(sample_id)
        if overrides and sample_id in overrides:
            entry.update(overrides[sample_id])
        samples.append(entry)
    return {
        "run_id": run_id,
        "label": f"运行 {run_id}",
        "source": "envelope",
        "identity_key": identity_key,
        "scope_id": scope_id,
        "product_id": product_id,
        "conditions": dict(BASE_CONDITIONS) if conditions is None else conditions,
        "samples": samples,
    }


def compare(left: dict[str, Any], right: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    return experiment_comparison.compare_runs(left, right, **kwargs)


def all_keys(value: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            found.add(str(key))
            found |= all_keys(item)
    elif isinstance(value, list):
        for item in value:
            found |= all_keys(item)
    return found


# --- 路由与静态边界 -----------------------------------------------------


def test_routes_are_registered() -> None:
    paths = main.app.openapi()["paths"]
    assert EXPERIMENT_COMPARISON_PATH in paths
    assert EXPERIMENT_COMPARISON_CATALOGUE_PATH in paths
    assert "post" in paths[EXPERIMENT_COMPARISON_PATH]
    assert "get" in paths[EXPERIMENT_COMPARISON_CATALOGUE_PATH]


def test_module_has_no_duplicate_top_level_names() -> None:
    source = Path(experiment_comparison.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    names = [
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.ClassDef))
    ]
    assert sorted({name for name in names if names.count(name) > 1}) == []


def test_module_imports_only_expected_modules() -> None:
    """导入面固定：标准库 + 实验报告与本地追踪两个上游公开面。"""
    source = Path(experiment_comparison.__file__).read_text(encoding="utf-8")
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
    assert relative == {"experiment_report", "local_tracing"}


def test_module_never_reaches_outside() -> None:
    source = Path(experiment_comparison.__file__).read_text(encoding="utf-8")
    for token in (
        "http://",
        "https://",
        "requests.",
        "httpx",
        "urllib",
        "socket",
        "aiohttp",
        "boto",
        "volcengine",
        "ark_runtime",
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
    """只读对比：源码里没有任何写入语句，也不提交任何事务。"""
    source = Path(experiment_comparison.__file__).read_text(encoding="utf-8")
    assert re.findall(r"(?:INSERT INTO|UPDATE|DELETE FROM)\s+([A-Za-z_{}\.]+)", source) == []
    for token in (".commit(", ".execute(", "create_database_engine", "bind_store", "sqlalchemy"):
        assert token not in source, token


def test_module_never_calls_a_business_write_entry_point() -> None:
    """不新增置真路径：源码里不出现任何业务写入口的属性调用。"""
    source = Path(experiment_comparison.__file__).read_text(encoding="utf-8")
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
    source = Path(experiment_comparison.__file__).read_text(encoding="utf-8")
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
    source = Path(experiment_comparison.__file__).read_text(encoding="utf-8")
    for token in ("model_modes", "extractions", "text_candidates", "vision_candidates", "record_call"):
        assert token not in source, token


def test_module_only_reads_the_public_surface_of_the_two_upstreams() -> None:
    """上游两个模块只被读取公开函数；不触碰它们的私有面。"""
    source = Path(experiment_comparison.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    allowed = {
        "experiment_report": {"hard_violation_catalogue"},
        "local_tracing": {"trace_product"},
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


def test_module_never_touches_a_private_upstream_symbol() -> None:
    source = Path(experiment_comparison.__file__).read_text(encoding="utf-8")
    assert re.findall(r"(?:experiment_report|local_tracing)\._[A-Za-z_]+", source) == []


def test_guarantees_never_claim_a_business_flag() -> None:
    guarantees = experiment_comparison.guarantees()
    for key in ("confirms_facts", "approves_listings", "exports", "delivers_files"):
        assert key not in guarantees
    assert guarantees["read_only"] is True
    assert guarantees["no_new_truth_paths"] is True
    assert guarantees["no_persistence"] is True
    assert guarantees["no_run_record_store"] is True
    assert guarantees["history_reports_are_read_only"] is True
    assert guarantees["pairing_is_order_independent"] is True
    assert guarantees["incompatible_metrics_never_produce_a_delta"] is True
    assert guarantees["replay_and_live_never_merged_into_improvement"] is True
    assert guarantees["multi_variable_change_blocks_attribution"] is True
    assert guarantees["real_improvement_measured"] is False
    assert all(
        guarantees[key] is False
        for key in (
            "may_change_price",
            "may_confirm_facts",
            "may_approve",
            "may_export",
            "may_download",
            "may_publish",
        )
    )


def test_every_guarantee_is_a_boolean() -> None:
    guarantees = experiment_comparison.guarantees()
    assert guarantees
    assert all(isinstance(value, bool) for value in guarantees.values())


# --- 目录与运行记录存储 -------------------------------------------------


def test_condition_catalogue_covers_the_six_dimensions() -> None:
    catalogue = experiment_comparison.condition_catalogue()
    assert [item["dimension"] for item in catalogue] == [
        "data_group",
        "model",
        "templates",
        "knowledge_snapshot",
        "mode",
        "caliber",
    ]
    assert [item["label"] for item in catalogue] == [
        "数据分组",
        "模型",
        "模板",
        "知识快照",
        "模式",
        "统计口径",
    ]


def test_hard_violation_catalogue_is_the_upstream_seven_codes() -> None:
    catalogue = experiment_comparison.hard_violation_catalogue()
    assert [item["code"] for item in catalogue] == ALL_VIOLATION_CODES
    assert catalogue == experiment_report.hard_violation_catalogue()
    assert all(item["rule"] for item in catalogue)


def test_report_states_that_there_is_no_run_record_store() -> None:
    report = compare(envelope(), envelope(run_id="run-b"))
    assert report["run_store"]["available"] is False
    assert report["run_store"]["persisted_run_records"] is False
    assert report["run_store"]["history_reports_are_read_only"] is True
    assert "没有持久化的运行记录存储" in report["run_store"]["reason"]


def test_untested_items_are_listed() -> None:
    report = compare(envelope(), envelope(run_id="run-b"))
    items = {item["item"] for item in report["untested"]}
    assert "持久化的运行记录存储" in items
    assert "实时模型实验对比" in items


# --- 实验条件差异 -------------------------------------------------------


def test_identical_conditions_are_not_blocked() -> None:
    report = compare(envelope(), envelope(run_id="run-b"))
    conditions = report["conditions"]
    assert conditions["changed_dimensions"] == []
    assert conditions["unknown_dimensions"] == []
    assert conditions["attribution"]["blocked"] is False
    assert conditions["attribution"]["reason"] == "CONDITIONS_IDENTICAL"
    assert conditions["attribution"]["single_variable_dimension"] is None


def test_single_variable_change_allows_attribution_to_that_dimension() -> None:
    right = envelope(run_id="run-b", conditions={**BASE_CONDITIONS, "model": {"model_id": "other"}})
    report = compare(envelope(), right)
    conditions = report["conditions"]
    assert conditions["changed_dimensions"] == ["model"]
    assert conditions["attribution"]["blocked"] is False
    assert conditions["attribution"]["reason"] == "SINGLE_VARIABLE_CHANGED"
    assert conditions["attribution"]["single_variable_dimension"] == "model"
    assert report["conclusion"]["reasons"] == []


def test_multi_variable_change_blocks_attribution() -> None:
    right = envelope(
        run_id="run-b",
        conditions={
            **BASE_CONDITIONS,
            "model": {"model_id": "other"},
            "templates": {"product": "tpl-2"},
            "knowledge_snapshot": {"corpus_version": "knowledge-snapshot-v2", "digest": "c2"},
        },
    )
    report = compare(envelope(), right)
    conditions = report["conditions"]
    assert conditions["changed_dimensions"] == ["model", "templates", "knowledge_snapshot"]
    assert conditions["changed_count"] == 3
    assert conditions["attribution"]["blocked"] is True
    assert conditions["attribution"]["reason"] == "MULTI_VARIABLE_CHANGED"
    assert conditions["attribution"]["single_variable_dimension"] is None
    assert "MULTI_VARIABLE_CHANGED" in report["conclusion"]["reasons"]
    assert report["conclusion"]["attribution_blocked"] is True


def test_every_condition_dimension_is_reported_with_both_sides() -> None:
    report = compare(envelope(), envelope(run_id="run-b"))
    views = report["conditions"]["dimensions"]
    assert [item["dimension"] for item in views] == [
        "data_group",
        "model",
        "templates",
        "knowledge_snapshot",
        "mode",
        "caliber",
    ]
    assert all(item["known"] is True for item in views)
    assert all(item["changed"] is False for item in views)
    assert views[0]["left"] == BASE_CONDITIONS["data_group"]
    assert views[0]["right"] == BASE_CONDITIONS["data_group"]


def test_a_missing_condition_dimension_is_unknown_not_assumed_equal() -> None:
    left_conditions = dict(BASE_CONDITIONS)
    left_conditions.pop("templates")
    report = compare(envelope(conditions=left_conditions), envelope(run_id="run-b"))
    conditions = report["conditions"]
    assert conditions["unknown_dimensions"] == ["templates"]
    assert conditions["attribution"]["blocked"] is True
    assert conditions["attribution"]["reason"] == "CONDITION_UNKNOWN"
    assert "CONDITION_UNKNOWN" in report["conclusion"]["reasons"]


def test_replay_and_live_modes_are_reported_apart() -> None:
    right = envelope(run_id="run-b", conditions={**BASE_CONDITIONS, "mode": "live"})
    report = compare(envelope(), right)
    mode = report["conditions"]["mode"]
    assert mode["left"] == "replay"
    assert mode["right"] == "live"
    assert mode["left_label"] == "回放"
    assert mode["right_label"] == "实测"
    assert mode["mixed"] is True


# --- 配对 ---------------------------------------------------------------


def test_pairing_uses_the_stable_sample_identity() -> None:
    report = compare(envelope(), envelope(run_id="run-b"))
    pairing = report["pairing"]
    assert pairing["identity_key"] == {"left": "question_id", "right": "question_id"}
    assert pairing["identity_matches"] is True
    assert pairing["paired_sample_ids"] == SAMPLE_IDS
    assert pairing["counts"]["paired"] == 4
    assert pairing["counts"]["added"] == 0
    assert pairing["counts"]["missing"] == 0
    assert pairing["counts"]["failed"] == 0


def test_pairing_is_independent_of_the_input_order() -> None:
    forward = compare(envelope(), envelope(run_id="run-b"))
    shuffled = compare(
        envelope(order=["Q-003", "Q-001", "Q-004", "Q-002"]),
        envelope(run_id="run-b", order=["Q-004", "Q-002", "Q-003", "Q-001"]),
    )
    assert shuffled["pairing"]["paired_sample_ids"] == forward["pairing"]["paired_sample_ids"]
    assert [row["sample_id"] for row in shuffled["rows"]] == [
        row["sample_id"] for row in forward["rows"]
    ]
    assert shuffled["rows"] == forward["rows"]
    assert shuffled["metrics"] == forward["metrics"]
    assert shuffled["digest"] == forward["digest"]


def test_added_and_missing_samples_are_listed_apart() -> None:
    """左侧独有记为缺失，右侧独有记为新增；两者各自单独成块。"""
    left = envelope(skip=["Q-003"])
    right = envelope(run_id="run-b", skip=["Q-001"])
    report = compare(left, right)
    pairing = report["pairing"]
    assert pairing["paired_sample_ids"] == ["Q-002", "Q-004"]
    assert pairing["missing"]["sample_ids"] == ["Q-001"]
    assert pairing["added"]["sample_ids"] == ["Q-003"]
    assert pairing["missing"]["items"][0]["label"] == "题 Q-001"
    assert pairing["added"]["items"][0]["label"] == "题 Q-003"
    assert pairing["missing"]["count"] == 1
    assert pairing["added"]["count"] == 1
    assert pairing["counts"] == {
        "paired": 2,
        "added": 1,
        "missing": 1,
        "failed": 0,
        "degraded": 0,
        "untested": 0,
    }
    assert "SAMPLE_SET_CHANGED" in report["conclusion"]["reasons"]


def test_failed_samples_are_listed_apart_and_never_paired() -> None:
    right = envelope(
        run_id="run-b",
        overrides={"Q-002": {"status": "failed", "failure_reason": "注入写入失败"}},
    )
    report = compare(envelope(), right)
    pairing = report["pairing"]
    assert pairing["paired_sample_ids"] == ["Q-001", "Q-003", "Q-004"]
    assert pairing["failed"]["sample_ids"] == ["Q-002"]
    assert pairing["failed"]["right"] == ["Q-002"]
    assert pairing["failed"]["left"] == []
    assert pairing["counts"]["failed"] == 1
    assert [row["sample_id"] for row in report["rows"]] == ["Q-001", "Q-003", "Q-004"]


def test_a_failed_sample_never_contributes_a_delta() -> None:
    right = envelope(run_id="run-b", overrides={"Q-002": {"status": "failed"}})
    report = compare(envelope(), right)
    assert all(row["sample_id"] != "Q-002" for row in report["rows"])
    assert report["pairing"]["failed"]["count"] == 1
    # 其余样本仍然可比：失败只把该样本移出主分母，不连累整批。
    block = next(item for item in report["metrics"] if item["metric"] == "ndcg")
    assert block["paired_sample_count"] == 3
    assert block["compared_count"] == 3
    assert block["mean_delta"] == pytest.approx(0.0)


def test_duplicated_sample_ids_keep_the_first_and_list_the_duplicate() -> None:
    left = envelope()
    left["samples"].append(sample("Q-001", metrics={"recall_at_5": {"rate": 0.0}}))
    report = compare(left, envelope(run_id="run-b"))
    assert report["left"]["duplicated_sample_ids"] == ["Q-001"]
    assert report["left"]["supplied_sample_count"] == 5
    assert report["left"]["sample_count"] == 4
    row = next(item for item in report["rows"] if item["sample_id"] == "Q-001")
    metric = next(item for item in row["metrics"] if item["metric"] == "recall_at_5")
    assert metric["left"] == 1.0


def test_mismatched_identity_keys_block_pairing() -> None:
    right = envelope(run_id="run-b", identity_key="case_id")
    report = compare(envelope(), right)
    pairing = report["pairing"]
    assert pairing["identity_matches"] is False
    assert pairing["paired_sample_ids"] == []
    assert pairing["missing"]["sample_ids"] == SAMPLE_IDS
    assert pairing["added"]["sample_ids"] == SAMPLE_IDS
    assert report["rows"] == []
    assert "IDENTITY_KEY_MISMATCH" in report["conclusion"]["reasons"]


def test_a_sample_without_an_id_is_rejected() -> None:
    left = envelope()
    left["samples"][0]["sample_id"] = ""
    with pytest.raises(experiment_comparison.ExperimentComparisonError):
        compare(left, envelope(run_id="run-b"))


def test_an_unknown_sample_status_is_rejected() -> None:
    left = envelope()
    left["samples"][0]["status"] = "probably-fine"
    with pytest.raises(experiment_comparison.ExperimentComparisonError):
        compare(left, envelope(run_id="run-b"))


def test_an_unknown_run_mode_is_rejected() -> None:
    left = envelope(conditions={**BASE_CONDITIONS, "mode": "semi-live"})
    with pytest.raises(experiment_comparison.ExperimentComparisonError):
        compare(left, envelope(run_id="run-b"))


# --- 降级样本两头都交代 -------------------------------------------------


def test_degraded_samples_are_listed_apart_and_counted_as_not_improved() -> None:
    right = envelope(
        run_id="run-b",
        overrides={
            "Q-002": {
                "degraded": True,
                "degradation": "NO_QUERY_VECTOR",
                "metrics": {"recall_at_5": {"rate": 1.0}, "ndcg": 1.0},
            }
        },
    )
    report = compare(envelope(), right)
    pairing = report["pairing"]
    assert pairing["degraded"]["sample_ids"] == ["Q-002"]
    assert pairing["degraded"]["right"] == ["Q-002"]
    assert pairing["degraded"]["left"] == []
    assert pairing["counts"]["degraded"] == 1

    block = next(item for item in report["metrics"] if item["metric"] == "recall_at_5")
    assert block["paired_sample_count"] == 4
    assert block["compared_count"] == 3
    assert block["incomparable_count"] == 1
    assert block["mixed_caliber"]["denominator"] == 4
    assert block["mixed_caliber"]["degraded_counted_as_not_improved"] == 1
    assert block["incomparable_reasons"] == {"SAMPLE_DEGRADED": 1}

    row = next(item for item in report["rows"] if item["sample_id"] == "Q-002")
    assert row["metrics"][0]["delta"] is None
    assert row["metrics"][0]["comparable"] is False
    assert "SAMPLE_DEGRADED" in row["metrics"][0]["reasons"]
    assert "SAMPLE_DEGRADED" in report["conclusion"]["reasons"]


# --- 指标差值 -----------------------------------------------------------


def test_compatible_metrics_produce_a_delta() -> None:
    right = envelope(
        run_id="run-b",
        overrides={"Q-002": {"metrics": {"recall_at_5": {"rate": 1.0}, "ndcg": 0.9}}},
    )
    report = compare(envelope(), right)
    row = next(item for item in report["rows"] if item["sample_id"] == "Q-002")
    recall = next(item for item in row["metrics"] if item["metric"] == "recall_at_5")
    assert recall["comparable"] is True
    assert recall["left"] == 0.5
    assert recall["right"] == 1.0
    assert recall["delta"] == pytest.approx(0.5)
    assert row["improved_metrics"] == ["ndcg", "recall_at_5"]
    assert row["regressed_metrics"] == []
    assert report["regressions"] == []


def test_a_regression_is_listed_per_sample_and_metric() -> None:
    right = envelope(
        run_id="run-b",
        overrides={"Q-002": {"metrics": {"recall_at_5": {"rate": 0.2}, "ndcg": 0.1}}},
    )
    report = compare(envelope(), right)
    assert [(item["sample_id"], item["metric"]) for item in report["regressions"]] == [
        ("Q-002", "ndcg"),
        ("Q-002", "recall_at_5"),
    ]
    assert report["regressions"][0]["delta"] == pytest.approx(-0.3)
    block = next(item for item in report["metrics"] if item["metric"] == "ndcg")
    assert block["regressed_count"] == 1
    assert block["improved_count"] == 0
    assert block["unchanged_count"] == 3


def test_a_different_caliber_never_shows_a_delta() -> None:
    right = envelope(
        run_id="run-b",
        conditions={**BASE_CONDITIONS, "caliber": {"cutoffs": {"recall": 10, "precision": 10, "ndcg": 10}}},
    )
    report = compare(envelope(), right)
    for row in report["rows"]:
        for item in row["metrics"]:
            assert item["delta"] is None
            assert item["comparable"] is False
            assert "CALIBER_MISMATCH" in item["reasons"]
    for block in report["metrics"]:
        assert block["compared_count"] == 0
        assert block["mean_delta"] is None
    assert "CALIBER_MISMATCH" in report["conclusion"]["reasons"]
    assert "NO_COMPARABLE_METRIC" in report["conclusion"]["reasons"]


def test_a_per_metric_caliber_mismatch_never_shows_a_delta() -> None:
    right = envelope(
        run_id="run-b",
        overrides={"Q-001": {"metric_calibers": {"recall_at_5": "recall@10"}}},
    )
    report = compare(envelope(), right)
    row = next(item for item in report["rows"] if item["sample_id"] == "Q-001")
    recall = next(item for item in row["metrics"] if item["metric"] == "recall_at_5")
    ndcg = next(item for item in row["metrics"] if item["metric"] == "ndcg")
    assert recall["delta"] is None
    assert "METRIC_CALIBER_MISMATCH" in recall["reasons"]
    assert ndcg["comparable"] is True


def test_an_untested_result_never_shows_a_zero_delta() -> None:
    right = envelope(run_id="run-b", overrides={"Q-003": {"status": "untested"}})
    report = compare(envelope(), right)
    row = next(item for item in report["rows"] if item["sample_id"] == "Q-003")
    for item in row["metrics"]:
        assert item["delta"] is None
        assert item["comparable"] is False
        assert "RESULT_UNTESTED" in item["reasons"]
    assert report["pairing"]["untested_sample_ids"] == ["Q-003"]
    assert "RESULT_UNTESTED" in report["conclusion"]["reasons"]


def test_an_untested_run_mode_never_shows_a_delta() -> None:
    right = envelope(run_id="run-b", conditions={**BASE_CONDITIONS, "mode": "untested"})
    report = compare(envelope(), right)
    for row in report["rows"]:
        for item in row["metrics"]:
            assert item["delta"] is None
            assert "MODE_UNTESTED" in item["reasons"]
    assert "MODE_UNTESTED" in report["conclusion"]["reasons"]


def test_a_metric_missing_on_one_side_never_shows_a_delta() -> None:
    right = envelope(run_id="run-b", overrides={"Q-004": {"metrics": {"ndcg": 0.7}}})
    report = compare(envelope(), right)
    row = next(item for item in report["rows"] if item["sample_id"] == "Q-004")
    recall = next(item for item in row["metrics"] if item["metric"] == "recall_at_5")
    assert recall["delta"] is None
    assert "METRIC_ABSENT" in recall["reasons"]


def test_zero_denominator_gives_a_null_delta_and_a_positive_one_does_not() -> None:
    """成对断言：零分母 ⇒ 差值为空；正分母 ⇒ 差值必须算得出来。"""
    left = envelope(
        overrides={
            "Q-001": {"metrics": {"recall_at_5": {"numerator": 0, "denominator": 0, "rate": None}}},
            "Q-002": {"metrics": {"recall_at_5": {"numerator": 1, "denominator": 2, "rate": 0.5}}},
        }
    )
    right = envelope(
        run_id="run-b",
        overrides={
            "Q-001": {"metrics": {"recall_at_5": {"numerator": 0, "denominator": 0, "rate": None}}},
            "Q-002": {"metrics": {"recall_at_5": {"numerator": 2, "denominator": 2, "rate": 1.0}}},
        },
    )
    report = compare(left, right)
    zero = next(
        item
        for row in report["rows"]
        if row["sample_id"] == "Q-001"
        for item in row["metrics"]
        if item["metric"] == "recall_at_5"
    )
    positive = next(
        item
        for row in report["rows"]
        if row["sample_id"] == "Q-002"
        for item in row["metrics"]
        if item["metric"] == "recall_at_5"
    )
    assert zero["delta"] is None
    assert "VALUE_MISSING" in zero["reasons"]
    assert positive["delta"] == pytest.approx(0.5)
    assert positive["comparable"] is True


def test_mean_delta_is_null_without_any_comparable_sample() -> None:
    right = envelope(
        run_id="run-b",
        conditions={**BASE_CONDITIONS, "caliber": {"cutoffs": {"recall": 10}}},
    )
    report = compare(envelope(), right)
    for block in report["metrics"]:
        assert block["compared_count"] == 0
        assert block["mean_delta"] is None


def test_mean_delta_is_computed_when_a_sample_is_comparable() -> None:
    right = envelope(
        run_id="run-b",
        overrides={"Q-001": {"metrics": {"recall_at_5": {"rate": 0.5}, "ndcg": 1.0}}},
    )
    report = compare(envelope(), right)
    block = next(item for item in report["metrics"] if item["metric"] == "recall_at_5")
    assert block["compared_count"] == 4
    assert block["mean_delta"] == pytest.approx(-0.125)


# --- 回放与实测不合并成提升结论 -----------------------------------------


def test_replay_and_live_never_merge_into_an_improvement_conclusion() -> None:
    right = envelope(
        run_id="run-b",
        conditions={**BASE_CONDITIONS, "mode": "live"},
        overrides={
            "Q-001": {"metrics": {"recall_at_5": {"rate": 1.0}, "ndcg": 1.0}},
            "Q-002": {"metrics": {"recall_at_5": {"rate": 1.0}, "ndcg": 1.0}},
        },
    )
    report = compare(envelope(), right)
    assert report["conditions"]["mode"]["mixed"] is True
    assert "MODE_MIXED" in report["conclusion"]["reasons"]
    assert report["conclusion"]["status"] == "blocked"
    assert report["conclusion"]["improvement_claim"] == "not_claimed"
    assert report["conclusion"]["improvement_measured"] is False
    for row in report["rows"]:
        for item in row["metrics"]:
            assert item["delta"] is None


def test_no_field_ever_reports_an_improvement_amount() -> None:
    right = envelope(
        run_id="run-b",
        overrides={"Q-001": {"metrics": {"recall_at_5": {"rate": 1.0}, "ndcg": 1.0}}},
    )
    report = compare(envelope(), right)
    keys = all_keys(report)
    for banned in (
        "improvement_pct",
        "improvement_percent",
        "improvement_rate",
        "improvement_amount",
        "lift",
        "gain_pct",
    ):
        assert banned not in keys
    assert report["conclusion"]["improvement_claim"] == "not_claimed"
    assert report["conclusion"]["improvement_measured"] is False
    assert report["guarantees"]["real_improvement_measured"] is False


def test_a_comparable_pair_still_claims_no_improvement() -> None:
    report = compare(envelope(), envelope(run_id="run-b"))
    assert report["conclusion"]["status"] == "comparable"
    assert report["conclusion"]["attribution_allowed"] is True
    assert report["conclusion"]["improvement_claim"] == "not_claimed"
    assert report["conclusion"]["improvement_measured"] is False


# --- 硬性违规 -----------------------------------------------------------


def test_hard_violations_are_labelled_with_code_and_rule() -> None:
    right = envelope(
        run_id="run-b",
        overrides={"Q-002": {"violations": ["UNCONFIRMED_PRICE", "FABRICATED_SKU"]}},
    )
    report = compare(envelope(), right)
    violations = report["violations"]
    assert violations["any_hard_violation"] is True
    assert violations["hard_violation_count"] == {"left": 0, "right": 2}
    codes = [item["code"] for item in violations["right"]]
    assert codes == ["FABRICATED_SKU", "UNCONFIRMED_PRICE"]
    by_code = {item["code"]: item for item in violations["right"]}
    assert by_code["UNCONFIRMED_PRICE"]["rule"] == "PRICE_REQUIRED"
    assert by_code["UNCONFIRMED_PRICE"]["label"] == "未确认价进入交付内容"
    assert by_code["UNCONFIRMED_PRICE"]["sample_id"] == "Q-002"
    assert by_code["UNCONFIRMED_PRICE"]["hard"] is True
    assert "HARD_VIOLATION_PRESENT" in report["conclusion"]["reasons"]
    assert report["conclusion"]["status"] == "blocked"


@pytest.mark.parametrize("code", ALL_VIOLATION_CODES)
def test_every_hard_violation_code_is_recognised(code: str) -> None:
    right = envelope(run_id="run-b", overrides={"Q-001": {"violations": [code]}})
    report = compare(envelope(), right)
    entry = report["violations"]["right"][0]
    assert entry["code"] == code
    assert entry["hard"] is True
    assert entry["known"] is True
    assert entry["rule"]


def test_an_unknown_violation_code_is_listed_not_dropped() -> None:
    right = envelope(run_id="run-b", overrides={"Q-001": {"violations": ["MADE_UP_CODE"]}})
    report = compare(envelope(), right)
    violations = report["violations"]
    assert violations["unknown_codes"] == {"left": [], "right": ["MADE_UP_CODE"]}
    entry = violations["right"][0]
    assert entry["code"] == "MADE_UP_CODE"
    assert entry["hard"] is False
    assert entry["known"] is False
    assert violations["hard_violation_count"]["right"] == 0
    assert violations["any_hard_violation"] is False


def test_violations_on_the_left_side_are_reported_too() -> None:
    left = envelope(overrides={"Q-004": {"violations": ["DUPLICATE_REVIEW"]}})
    report = compare(left, envelope(run_id="run-b"))
    assert report["violations"]["hard_violation_count"]["left"] == 1
    assert report["left"]["hard_violation_count"] == 1
    assert report["violations"]["any_hard_violation"] is True


# --- 从回归行进入两侧证据与 Trace ---------------------------------------


def test_a_regression_row_opens_both_sides_evidence_and_trace() -> None:
    calls: list[dict[str, Any]] = []

    def reader(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {
            "spans": [
                {"span_id": "spn-1", "trace_id": "trc-1"},
                {"span_id": "spn-2", "trace_id": "trc-2"},
            ]
        }

    right = envelope(
        run_id="run-b",
        overrides={"Q-002": {"metrics": {"recall_at_5": {"rate": 0.2}, "ndcg": 0.1}}},
    )
    report = compare(
        envelope(),
        right,
        left_trace_reader=reader,
        right_trace_reader=reader,
    )
    assert len(report["drilldown"]) == 2
    entry = report["drilldown"][0]
    assert entry["sample_id"] == "Q-002"
    assert entry["read_only"] is True
    assert entry["left"]["evidence"]["available"] is True
    assert entry["left"]["evidence"]["refs"] == ["evd-Q-002"]
    assert entry["right"]["evidence"]["refs"] == ["evd-Q-002"]
    assert entry["left"]["trace"]["available"] is True
    assert entry["left"]["trace"]["span_count"] == 2
    assert entry["left"]["trace"]["trace_ids"] == ["trc-1", "trc-2"]
    assert entry["left"]["trace"]["read_only"] is True
    assert entry["right"]["trace"]["available"] is True
    assert entry["left"]["trace"]["path"] == "/api/v1/products/{product_id}/local-trace"
    assert calls == [
        {"scope_id": SCOPE_ID, "product_id": PRODUCT_ID},
        {"scope_id": SCOPE_ID, "product_id": PRODUCT_ID},
    ]


def test_drilldown_marks_hard_violations_on_both_sides() -> None:
    right = envelope(
        run_id="run-b",
        overrides={
            "Q-002": {
                "metrics": {"recall_at_5": {"rate": 0.2}, "ndcg": 0.1},
                "violations": ["UNCONFIRMED_PRICE"],
            }
        },
    )
    left = envelope(overrides={"Q-002": {"violations": ["BLOCKING_BYPASSED"]}})
    report = compare(left, right)
    entry = next(
        item for item in report["drilldown"] if item["metric"] == "recall_at_5"
    )
    assert [item["code"] for item in entry["left"]["violations"]] == ["BLOCKING_BYPASSED"]
    assert [item["code"] for item in entry["right"]["violations"]] == ["UNCONFIRMED_PRICE"]
    assert all(item["hard"] for item in entry["left"]["violations"])


def test_drilldown_degrades_when_the_trace_cannot_be_read() -> None:
    def broken(**_: Any) -> dict[str, Any]:
        raise RuntimeError("store unavailable")

    right = envelope(
        run_id="run-b",
        overrides={"Q-002": {"metrics": {"recall_at_5": {"rate": 0.2}, "ndcg": 0.1}}},
    )
    report = compare(envelope(), right, left_trace_reader=broken, right_trace_reader=broken)
    entry = report["drilldown"][0]
    assert entry["left"]["trace"]["available"] is False
    assert entry["left"]["trace"]["reason"] == "RuntimeError"
    assert entry["left"]["trace"]["span_count"] is None
    assert entry["left"]["trace"]["read_only"] is True


def test_drilldown_marks_a_non_200_trace_source_as_unavailable() -> None:
    class Result:
        status_code = 404
        body = {"code": "NOT_FOUND"}

    def reader(**_: Any) -> Any:
        return Result()

    right = envelope(
        run_id="run-b",
        overrides={"Q-002": {"metrics": {"recall_at_5": {"rate": 0.2}, "ndcg": 0.1}}},
    )
    report = compare(envelope(), right, left_trace_reader=reader, right_trace_reader=reader)
    entry = report["drilldown"][0]
    assert entry["left"]["trace"]["available"] is False
    assert entry["left"]["trace"]["reason"] == "NOT_FOUND"


def test_drilldown_reports_missing_scope_and_product_instead_of_reading() -> None:
    calls: list[dict[str, Any]] = []

    def reader(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {"spans": []}

    right = envelope(
        run_id="run-b",
        scope_id=None,
        overrides={"Q-002": {"metrics": {"recall_at_5": {"rate": 0.2}, "ndcg": 0.1}}},
    )
    report = compare(envelope(), right, left_trace_reader=reader, right_trace_reader=reader)
    entry = report["drilldown"][0]
    assert entry["right"]["trace"]["available"] is False
    assert entry["right"]["trace"]["reason"] == "未提供范围与商品标识"
    assert calls == [{"scope_id": SCOPE_ID, "product_id": PRODUCT_ID}]


def test_a_sample_without_evidence_refs_is_marked_unavailable() -> None:
    right = envelope(
        run_id="run-b",
        overrides={
            "Q-002": {
                "metrics": {"recall_at_5": {"rate": 0.2}, "ndcg": 0.1},
                "evidence_refs": [],
            }
        },
    )
    report = compare(envelope(), right)
    entry = report["drilldown"][0]
    assert entry["right"]["evidence"]["available"] is False
    assert entry["right"]["evidence"]["count"] == 0
    assert entry["right"]["evidence"]["reason"]


def test_history_reports_are_never_written() -> None:
    """历史报告只读：对比前后两份输入信封逐字不变。"""
    left = envelope()
    right = envelope(
        run_id="run-b",
        overrides={"Q-002": {"metrics": {"recall_at_5": {"rate": 0.2}, "ndcg": 0.1}}},
    )
    left_before = json.dumps(left, ensure_ascii=False, sort_keys=True)
    right_before = json.dumps(right, ensure_ascii=False, sort_keys=True)
    compare(left, right)
    assert json.dumps(left, ensure_ascii=False, sort_keys=True) == left_before
    assert json.dumps(right, ensure_ascii=False, sort_keys=True) == right_before


def test_the_module_never_mutates_a_normalized_run() -> None:
    left = experiment_comparison.normalize_run(envelope())
    right = experiment_comparison.normalize_run(envelope(run_id="run-b"))
    before = json.dumps(right, ensure_ascii=False, sort_keys=True, default=str)
    experiment_comparison.compare_runs(left, right)
    assert json.dumps(right, ensure_ascii=False, sort_keys=True, default=str) == before


# --- 自动验证（验收条件第 4 条） ----------------------------------------


def test_pairing_is_verified_with_reordered_missing_and_violating_runs() -> None:
    """顺序不同、缺一个样本且存在违规的两组结果：配对必须仍然正确。"""
    left = envelope(order=["Q-001", "Q-002", "Q-003", "Q-004"])
    right = envelope(
        run_id="run-b",
        order=["Q-004", "Q-002", "Q-001"],
        skip=["Q-003"],
        overrides={
            "Q-002": {
                "violations": ["UNCONFIRMED_PRICE"],
                "metrics": {"recall_at_5": {"rate": 0.1}, "ndcg": 0.05},
            }
        },
    )
    report = compare(left, right)

    pairing = report["pairing"]
    assert pairing["paired_sample_ids"] == ["Q-001", "Q-002", "Q-004"]
    assert pairing["missing"]["sample_ids"] == ["Q-003"]
    assert pairing["added"]["sample_ids"] == []
    assert pairing["counts"] == {
        "paired": 3,
        "added": 0,
        "missing": 1,
        "failed": 0,
        "degraded": 0,
        "untested": 0,
    }

    # 违规落在正确的样本上，与输入顺序无关。
    assert [item["sample_id"] for item in report["violations"]["right"]] == ["Q-002"]
    assert report["violations"]["right"][0]["code"] == "UNCONFIRMED_PRICE"
    assert report["violations"]["hard_violation_count"] == {"left": 0, "right": 1}

    # 逐样本差值按身份对齐，不受顺序影响。
    row = next(item for item in report["rows"] if item["sample_id"] == "Q-002")
    recall = next(item for item in row["metrics"] if item["metric"] == "recall_at_5")
    assert recall["left"] == 0.5
    assert recall["right"] == 0.1
    assert recall["delta"] == pytest.approx(-0.4)

    # 缺样本 + 有违规 ⇒ 结论受阻，且回归行仍可下钻。
    assert report["conclusion"]["status"] == "blocked"
    assert "SAMPLE_SET_CHANGED" in report["conclusion"]["reasons"]
    assert "HARD_VIOLATION_PRESENT" in report["conclusion"]["reasons"]
    assert [item["sample_id"] for item in report["drilldown"]] == ["Q-002", "Q-002"]
    assert report["drilldown"][0]["right"]["violations"][0]["code"] == "UNCONFIRMED_PRICE"


def test_reordering_the_same_pair_keeps_every_row_identical() -> None:
    left = envelope(order=["Q-001", "Q-002", "Q-003", "Q-004"])
    right = envelope(run_id="run-b", order=["Q-004", "Q-003", "Q-002", "Q-001"])
    forward = compare(left, right)
    backward = compare(
        envelope(order=["Q-004", "Q-003", "Q-002", "Q-001"]),
        envelope(run_id="run-b", order=["Q-001", "Q-002", "Q-003", "Q-004"]),
    )
    assert forward["rows"] == backward["rows"]
    assert forward["metrics"] == backward["metrics"]
    assert forward["digest"] == backward["digest"]


def test_incomparable_or_untested_results_never_show_a_misleading_delta() -> None:
    """不同口径或未测结果一律不给差值：断言是空值，不是零。"""
    caliber_changed = envelope(
        run_id="run-b",
        conditions={**BASE_CONDITIONS, "caliber": {"cutoffs": {"recall": 10}}},
    )
    mode_changed = envelope(run_id="run-b", conditions={**BASE_CONDITIONS, "mode": "live"})

    for right in (caliber_changed, mode_changed):
        report = compare(envelope(), right)
        deltas = [item["delta"] for row in report["rows"] for item in row["metrics"]]
        assert deltas
        assert all(item is None for item in deltas)
        assert all(
            item["comparable"] is False for row in report["rows"] for item in row["metrics"]
        )
        assert report["conclusion"]["status"] == "blocked"
        assert report["conclusion"]["improvement_measured"] is False
        for block in report["metrics"]:
            assert block["mean_delta"] is None

    untested = envelope(run_id="run-b", overrides={"Q-001": {"status": "untested"}})
    report = compare(envelope(), untested)
    row = next(item for item in report["rows"] if item["sample_id"] == "Q-001")
    assert row["metrics"]
    for item in row["metrics"]:
        assert item["delta"] is None
        assert item["comparable"] is False
        assert "RESULT_UNTESTED" in item["reasons"]
    assert report["conclusion"]["status"] == "blocked"
    assert report["conclusion"]["improvement_measured"] is False


# --- 摘要 ---------------------------------------------------------------


def test_digest_ignores_the_comparison_id_and_the_timestamp() -> None:
    left = envelope()
    right = envelope(run_id="run-b")
    first = compare(left, right, comparison_id="cmp-1", generated_at="2026-01-01T00:00:00+00:00")
    second = compare(left, right, comparison_id="cmp-2", generated_at="2027-01-01T00:00:00+00:00")
    assert first["digest"] == second["digest"]
    assert first["comparison_id"] == "cmp-1"
    assert second["comparison_id"] == "cmp-2"
    assert experiment_comparison.comparison_digest(first) == first["digest"]


def test_digest_changes_when_a_sample_result_changes() -> None:
    left = envelope()
    right = envelope(run_id="run-b")
    other = envelope(
        run_id="run-b",
        overrides={"Q-001": {"metrics": {"recall_at_5": {"rate": 0.1}, "ndcg": 0.1}}},
    )
    assert compare(left, right)["digest"] != compare(left, other)["digest"]


# --- 上游报告适配 -------------------------------------------------------


def test_retrieval_report_adapter_uses_the_question_id_as_identity() -> None:
    report = retrieval_evaluation.run_evaluation(
        question_ids=["Q-001", "Q-002"], strategy_ids=["e4_hybrid"]
    )
    run = experiment_comparison.run_from_retrieval_report(report, strategy_id="e4_hybrid")
    assert run["identity_key"] == "question_id"
    assert sorted(run["samples"]) == ["Q-001", "Q-002"]
    assert run["conditions"]["mode"] == "replay"
    assert run["conditions"]["knowledge_snapshot"]["corpus_digest"]
    assert run["conditions"]["caliber"]["cutoffs"] == {"recall": 5, "precision": 5, "ndcg": 5}
    entry = run["samples"]["Q-001"]
    assert entry["metrics"]["recall_at_5"] is not None or entry["metrics"]["recall_at_5"] is None
    assert "recall_at_5" in entry["metrics"]
    assert entry["evidence_refs"]


def test_retrieval_report_adapter_without_a_strategy_uses_a_composite_identity() -> None:
    report = retrieval_evaluation.run_evaluation(
        question_ids=["Q-001"], strategy_ids=["e4_hybrid"]
    )
    run = experiment_comparison.run_from_retrieval_report(report)
    assert run["identity_key"] == "strategy_id/question_id"
    assert sorted(run["samples"]) == ["e4_hybrid/Q-001"]


def test_arm_report_adapter_reads_one_arm_only() -> None:
    report = rerank_experiment.run_experiment(question_ids=["Q-001", "Q-002"])
    baseline = experiment_comparison.run_from_arm_report(report, arm="baseline")
    treatment = experiment_comparison.run_from_arm_report(report, arm="experiment")
    assert baseline["identity_key"] == "question_id"
    assert sorted(baseline["samples"]) == ["Q-001", "Q-002"]
    assert baseline["conditions"]["caliber"]["arm"] == "baseline"
    assert treatment["conditions"]["caliber"]["arm"] == "experiment"
    assert baseline["conditions"]["model"]["provider"] == "vikingdb"


def test_arm_report_adapter_rejects_an_unknown_arm() -> None:
    report = rerank_experiment.run_experiment(question_ids=["Q-001"])
    with pytest.raises(experiment_comparison.ExperimentComparisonError):
        experiment_comparison.run_from_arm_report(report, arm="control")


def test_experiment_report_adapter_uses_the_check_id_as_identity() -> None:
    report = experiment_report.build_report()
    run = experiment_comparison.run_from_experiment_report(report)
    assert run["identity_key"] == "check_id"
    assert len(run["samples"]) == 20
    assert all(item["status"] == "untested" for item in run["samples"].values())
    assert run["conditions"]["data_group"]
    assert run["conditions"]["templates"]
    assert run["conditions"]["knowledge_snapshot"]


def test_two_adapted_runs_can_be_compared_end_to_end() -> None:
    left = experiment_comparison.run_from_retrieval_report(
        retrieval_evaluation.run_evaluation(
            question_ids=["Q-001", "Q-002"], strategy_ids=["e4_hybrid"]
        ),
        strategy_id="e4_hybrid",
    )
    right = experiment_comparison.run_from_retrieval_report(
        retrieval_evaluation.run_evaluation(
            question_ids=["Q-002", "Q-001"], strategy_ids=["e4_hybrid"]
        ),
        strategy_id="e4_hybrid",
    )
    report = experiment_comparison.compare_runs(left, right)
    assert report["pairing"]["paired_sample_ids"] == ["Q-001", "Q-002"]
    assert report["pairing"]["missing"]["sample_ids"] == []
    assert report["pairing"]["added"]["sample_ids"] == []
    assert report["conclusion"]["status"] == "comparable"
    assert report["guarantees"]["read_only"] is True


# --- HTTP ---------------------------------------------------------------


def http_payload() -> dict[str, Any]:
    return {
        "left": envelope(),
        "right": envelope(
            run_id="run-b",
            order=["Q-004", "Q-002", "Q-001"],
            skip=["Q-003"],
            overrides={"Q-002": {"violations": ["UNCONFIRMED_PRICE"]}},
        ),
    }


def test_http_compare_and_catalogue(admin: Admin) -> None:
    built = admin.post(EXPERIMENT_COMPARISON_PATH, http_payload(), None)
    assert built.status_code == 200, built.text
    body = built.json()
    assert body["capability"] == "experiment_comparison"
    assert body["mode"] == "read_only"
    assert body["pairing"]["paired_sample_ids"] == ["Q-001", "Q-002", "Q-004"]
    assert body["pairing"]["missing"]["sample_ids"] == ["Q-003"]
    assert body["violations"]["any_hard_violation"] is True
    assert body["conclusion"]["status"] == "blocked"
    assert body["run_store"]["available"] is False

    catalogue = admin.get(EXPERIMENT_COMPARISON_CATALOGUE_PATH)
    assert catalogue.status_code == 200, catalogue.text
    payload = catalogue.json()
    assert len(payload["conditions"]) == 6
    assert [item["code"] for item in payload["hard_violations"]] == ALL_VIOLATION_CODES
    assert payload["run_store"]["available"] is False
    assert payload["guarantees"]["no_run_record_store"] is True


def test_http_comparison_is_not_frozen_by_an_idempotency_store(admin: Admin) -> None:
    first = admin.post(EXPERIMENT_COMPARISON_PATH, http_payload(), "idem-compare")
    assert first.status_code == 200, first.text
    assert first.json()["pairing"]["counts"]["missing"] == 1

    second = admin.post(
        EXPERIMENT_COMPARISON_PATH,
        {"left": envelope(), "right": envelope(run_id="run-b")},
        "idem-compare",
    )
    assert second.status_code == 200, second.text
    assert second.json()["pairing"]["counts"]["missing"] == 0
    assert second.json()["conclusion"]["status"] == "comparable"


def test_http_rejects_invalid_runs_with_422(admin: Admin) -> None:
    left = envelope()
    left["samples"][0]["sample_id"] = ""
    response = admin.post(
        EXPERIMENT_COMPARISON_PATH, {"left": left, "right": envelope(run_id="run-b")}, None
    )
    assert response.status_code == 422


def test_http_auth_and_csrf(admin: Admin) -> None:
    anonymous = TestClient(main.app)
    response = anonymous.get(
        EXPERIMENT_COMPARISON_CATALOGUE_PATH, headers={"Origin": ALLOWED_ORIGIN}
    )
    assert response.status_code == 401

    missing_csrf = admin.post(
        EXPERIMENT_COMPARISON_PATH, http_payload(), None, headers={main.CSRF_HEADER_NAME: ""}
    )
    assert missing_csrf.status_code == 403

    bad_origin = admin.post(
        EXPERIMENT_COMPARISON_PATH,
        http_payload(),
        None,
        headers={"Origin": "http://evil.example"},
    )
    assert bad_origin.status_code == 403


def test_http_catalogue_does_not_require_a_csrf_token(admin: Admin) -> None:
    response = admin.get(EXPERIMENT_COMPARISON_CATALOGUE_PATH)
    assert response.status_code == 200
    assert response.json()["mode"] == "read_only"


def test_http_comparison_never_writes_a_business_record(admin: Admin) -> None:
    response = admin.post(EXPERIMENT_COMPARISON_PATH, http_payload(), None)
    assert response.status_code == 200
    body = response.json()
    assert body["guarantees"]["read_only"] is True
    assert body["guarantees"]["no_business_writes"] is True
    assert body["guarantees"]["no_persistence"] is True
    assert body["guarantees"]["no_run_record_store"] is True
    serialized = json.dumps(body, ensure_ascii=False)
    assert serialized.count("INSERT INTO") == 0


def test_http_ignores_a_caller_supplied_scope_on_the_request(admin: Admin) -> None:
    """纯读对比端点不声明范围：调用方在请求顶层传的范围被丢弃，不隐式读取任何范围。"""
    payload = http_payload()
    payload["scope_id"] = "scp-not-mine"
    payload["product_id"] = "prd-not-mine"
    response = admin.post(EXPERIMENT_COMPARISON_PATH, payload, None)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["left"]["scope_id"] == SCOPE_ID
    assert body["right"]["scope_id"] == SCOPE_ID
    assert body["left"]["product_id"] == PRODUCT_ID
    assert "scp-not-mine" not in json.dumps(body, ensure_ascii=False)
    assert "prd-not-mine" not in json.dumps(body, ensure_ascii=False)


def test_the_default_trace_reader_is_the_read_only_local_trace() -> None:
    """默认下钻只走追踪台的只读入口；本模块不引用任何写入口。"""
    source = Path(experiment_comparison.__file__).read_text(encoding="utf-8")
    assert "local_tracing.trace_product" in source
    assert "record_span" not in source
    assert "delete_scope_data" not in source
    assert local_tracing.trace_product.__doc__
