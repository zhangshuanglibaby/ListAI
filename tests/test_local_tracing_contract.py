"""#44 追踪单款执行与模型用量的接口契约测试（不需要 Docker）。

追踪表使用模块自带的内存替身（PostgreSQL 实现与之逐条对应，真实迁移未在本机执行）；
#21 的检查点存储、#22 的核实存储与 #23 的恢复存储同样使用各自的内存替身。

本文件钉住五条边界：

- **追踪台只观测。** 对业务存储只有读调用，只写自己的 ``local_trace_spans``；不确认事实、
  不批准刊登、不导出、不下载，源码层面也不出现任何业务写入口。
- **追踪故障不改变业务决定。** 记录失败只计数并降级；关闭诊断输出后人工审核照常完成。
- **墙钟耗时不累加并行时长。** 墙钟按时间区间并集计算；各跨度时长之和单独列出。
- **费用按尝试汇总，缺项不填零。** 估算、实付、结果未知与回放分列；没有成功款不算均值。
- **脱敏五条各自钉住。** 密钥、原始报价、文件内容、会话与模型隐藏推理各有独立用例。
"""

from __future__ import annotations

import ast
import importlib.util
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app import (
    batch_processing,
    evidence_review,
    human_resume,
    local_tracing,
    understanding_workflow,
)
from test_human_resume_contract import (  # 复用 #23 的播种与演练夹具
    CANDIDATE_520,
    CANDIDATE_650,
    CANDIDATE_680,
    PRODUCT_ID,
    SCOPE_ID,
    TASK_ID,
    Admin,
    clear_blocking,
    decide,
    hold,
    issue_by_code,
    last_checkpoint_id,
    register,
    resume,
    resume_store,  # noqa: F401  pytest 夹具
    review_store,  # noqa: F401  pytest 夹具
    seed_workflow,
    workflow_store,  # noqa: F401  pytest 夹具
)
from test_image_contract import (  # 复用 #10 的假存储与登录夹具
    ALLOWED_ORIGIN,
    admin,  # noqa: F401  pytest 夹具
    fake_assets,  # noqa: F401  pytest 夹具
    fake_images,  # noqa: F401  pytest 夹具
    fake_products,  # noqa: F401  pytest 夹具
    fake_skus,  # noqa: F401  pytest 夹具
    private_root,  # noqa: F401  pytest 夹具
)

LOCAL_TRACE_PATH = "/api/v1/products/{product_id}/local-trace"
LOCAL_TRACE_SPANS_PATH = "/api/v1/local-traces/spans"
LOCAL_TRACE_HEALTH_PATH = "/api/v1/local-traces/health"

BASE = datetime(2027, 1, 1, 10, 0, 0, tzinfo=timezone.utc)


def at(seconds: int) -> str:
    return (BASE + timedelta(seconds=seconds)).isoformat()


# --- 夹具 ---------------------------------------------------------------


@pytest.fixture()
def trace_store() -> Any:
    memory = local_tracing.InMemoryTraceStore()
    local_tracing.bind_store(memory)
    local_tracing.reset_health()
    try:
        yield memory
    finally:
        local_tracing.bind_store(None)
        local_tracing.bind_diagnostics(None)
        local_tracing.reset_health()


@pytest.fixture()
def empty_readers() -> dict[str, Any]:
    """把四个业务来源都换成空来源：报告里只剩显式记录的跨度，便于精确断言。"""

    def _unavailable(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("source disabled for this drill")

    return {
        "read_batch": _unavailable,
        "list_batches": _unavailable,
        "read_resume": lambda *_a, **_k: {"waits": [], "requests": [], "history": []},
        "read_thread": lambda *_a, **_k: None,
        "read_review": lambda *_a, **_k: {
            "decisions": [],
            "facts": [],
            "issue_states": [],
            "observations": [],
            "intents": [],
        },
    }


def record_model(
    trace_store: Any,
    *,
    attempt: int,
    started: str,
    ended: str,
    status: str = local_tracing.STATUS_SUCCEEDED,
    error_category: str | None = None,
    usage: Any = None,
    unit_price: Any = None,
    billed: Any = None,
    mode: str = "live",
    model_version: str | None = None,
    span_id: str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return local_tracing.record_model_attempt(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        capability="text_extraction",
        attempt=attempt,
        started_at=started,
        ended_at=ended,
        status=status,
        mode=mode,
        finish_reason="stop" if status == local_tracing.STATUS_SUCCEEDED else "timeout",
        request_id=f"req-{attempt}",
        model="doubao-seed-2-2-turbo",
        model_version=model_version,
        template_version="text-extraction-v1",
        output_contract_version="extraction-v1",
        usage=usage,
        unit_price=unit_price,
        billed=billed,
        error_code=None if error_category is None else "MODEL_CALL_FAILED",
        error_category=error_category,
        span_id=span_id or f"spn-model-{attempt}",
        trace_id="trc-drill",
        parent_span_id="run:drill",
        task_id=TASK_ID,
        thread_id="uwf-drill",
        input_generation=1,
        detail=detail,
        store=trace_store,
    )


KNOWN_USAGE = {
    "prompt_tokens": 1000,
    "completion_tokens": 500,
    "cached_tokens": 0,
    "total_tokens": 1500,
}
KNOWN_PRICE = {
    "currency": "USD",
    "price_date": "2026-12-28",
    "input_per_1k": "0.001",
    "output_per_1k": "0.002",
    "cached_per_1k": "0.0005",
}


# --- 路由、迁移与静态边界 -----------------------------------------------


def test_routes_are_registered() -> None:
    paths = main.app.openapi()["paths"]
    assert LOCAL_TRACE_PATH.format(product_id="{product_id}") in paths
    assert LOCAL_TRACE_SPANS_PATH in paths
    assert LOCAL_TRACE_HEALTH_PATH in paths
    assert "get" in paths[LOCAL_TRACE_PATH.format(product_id="{product_id}")]
    assert "post" in paths[LOCAL_TRACE_SPANS_PATH]
    assert "get" in paths[LOCAL_TRACE_HEALTH_PATH]


def test_migration_matches_module_schema() -> None:
    path = (
        Path(__file__).resolve().parents[1]
        / "apps"
        / "api"
        / "migrations"
        / "versions"
        / "0031_local_tracing.py"
    )
    spec = importlib.util.spec_from_file_location("m0031", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module.down_revision == "0030_assistant_proposals"
    assert module.revision == "0031_local_tracing"
    assert any(
        "CREATE TABLE IF NOT EXISTS local_trace_spans" in statement
        for statement in module.UPGRADE_STATEMENTS
    )
    assert any(
        "CREATE TABLE IF NOT EXISTS local_trace_spans" in statement
        for statement in local_tracing.SCHEMA_STATEMENTS
    )
    assert any(
        "DROP TABLE IF EXISTS local_trace_spans" in statement
        for statement in module.DOWNGRADE_STATEMENTS
    )


def test_module_has_no_duplicate_top_level_names() -> None:
    source = Path(local_tracing.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    names = [
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.ClassDef))
    ]
    assert sorted({name for name in names if names.count(name) > 1}) == []


def test_postgres_row_mappers_match_the_select_columns() -> None:
    """PostgreSQL 路径本机跑不了：至少钉住行映射与 SELECT 列顺序一致。"""
    now = datetime.now(timezone.utc)
    columns = local_tracing._SPAN_COLUMNS.split(", ")
    assert len(columns) == 31

    row = tuple(
        {
            "span_id": "spn-1",
            "scope_id": "normal",
            "trace_id": "trc-1",
            "parent_span_id": "run:1",
            "kind": "model",
            "name": "model:text_extraction",
            "status": "SUCCEEDED",
            "product_id": "prd-1",
            "batch_id": None,
            "task_id": "tsk-1",
            "thread_id": "uwf-1",
            "input_generation": 2,
            "input_version": "iv-1",
            "attempt": 3,
            "wait_kind": "processing",
            "started_at": now,
            "ended_at": now,
            "duration_ms": 120,
            "error_code": None,
            "error_category": None,
            "retryable": False,
            "request_id": "req-1",
            "model": "m",
            "model_version": None,
            "template_digest": "td",
            "schema_digest": "sd",
            "usage": '{"prompt_tokens": 1}',
            "cost": '{"kind": "replay"}',
            "detail": "{}",
            "redaction": "{}",
            "created_at": now,
        }[name]
        for name in columns
    )
    mapped = local_tracing._span_row(row)
    assert mapped["attempt"] == 3
    assert mapped["input_generation"] == 2
    assert mapped["duration_ms"] == 120
    assert mapped["retryable"] is False
    assert mapped["model_version"] is None
    assert mapped["usage"] == {"prompt_tokens": 1}
    assert mapped["cost"] == {"kind": "replay"}
    assert mapped["started_at"] == now.isoformat()


def test_module_imports_only_expected_modules() -> None:
    """导入面固定：标准库 + sqlalchemy + 四个只读业务来源 + 引擎工厂。"""
    source = Path(local_tracing.__file__).read_text(encoding="utf-8")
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
        "contextlib",
        "dataclasses",
        "datetime",
        "decimal",
        "hashlib",
        "json",
        "logging",
        "os",
        "re",
        "sqlalchemy",
        "threading",
        "typing",
        "uuid",
    }
    assert relative == {
        "batch_processing",
        "db",
        "evidence_review",
        "human_resume",
        "understanding_workflow",
    }


def test_module_never_reaches_outside() -> None:
    source = Path(local_tracing.__file__).read_text(encoding="utf-8")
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


def test_module_never_calls_a_model_or_a_recorder() -> None:
    source = Path(local_tracing.__file__).read_text(encoding="utf-8")
    for token in ("record_call", "extractions", "model_modes", "text_candidates"):
        assert token not in source, token


def test_module_writes_only_its_own_table() -> None:
    source = Path(local_tracing.__file__).read_text(encoding="utf-8")
    targets = re.findall(
        r"(?:INSERT INTO|UPDATE|DELETE FROM)\s+([A-Za-z_{}\.]+)", source
    )
    assert targets, "追踪台必须有自己的写入语句"
    for target in targets:
        assert target in ("{TRACE_TABLE}", "local_trace_spans"), target


def test_module_never_calls_a_business_write_entry_point() -> None:
    """不新增置真路径：源码里不出现任何业务写入口的属性调用。"""
    source = Path(local_tracing.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden = {
        "apply_decision",
        "record_decision",
        "register_session",
        "ingest_observation",
        "create_export",
        "deliver",
        "submit_batch",
        "dispatch_batch",
        "retry_items",
        "cancel_items",
        "record_outcome",
        "hold_for_human",
        "coordinate_resume",
        "run_workflow",
        "create_task",
        "complete_task",
        "fail_task",
        "retry_task",
        "cancel_task",
        "ensure_thread",
        "update_thread",
        "begin_checkpoint",
        "finish_checkpoint",
        "save_issue",
        "save_effect",
        "ensure_profile",
        "commit",
        "record_call",
    }
    called = {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load)
    }
    assert called & forbidden == set()


def test_guarantees_never_claim_a_business_flag() -> None:
    guarantees = local_tracing._guarantees()
    for name in (
        "changes_business_decisions",
        "confirms_facts",
        "approves_listings",
        "exports",
        "delivers_files",
    ):
        assert guarantees[name] is False, name
    for name in (
        "read_only_on_business_stores",
        "writes_only_own_table",
        "tracing_failure_is_fail_open",
        "diagnostics_can_be_disabled",
        "review_completes_with_diagnostics_off",
        "wall_clock_never_sums_parallel_spans",
        "missing_price_or_usage_is_unknown_not_zero",
        "no_average_without_succeeded_products",
        "replay_costs_are_not_live_costs",
        "records_never_hold_secrets",
        "records_never_hold_raw_quotes",
        "records_never_hold_file_content",
        "records_never_hold_sessions",
        "records_never_hold_hidden_reasoning",
    ):
        assert guarantees[name] is True, name


# --- 脱敏：五条各自钉住 -------------------------------------------------


def test_records_never_hold_secrets(trace_store: Any) -> None:
    outcome = local_tracing.record_span(
        scope_id=SCOPE_ID,
        kind=local_tracing.KIND_TOOL,
        name="tool:read_price_state",
        status=local_tracing.STATUS_SUCCEEDED,
        started_at=at(0),
        ended_at=at(1),
        product_id=PRODUCT_ID,
        detail={
            "api_key": "sk-abcdefghijklmnop",
            "password": "hunter2",
            "authorization": "Bearer abcdefghijkl",
            "note": "sk-zzzzzzzzzzzzzzz",
            "safe": "保留",
        },
        store=trace_store,
    )
    assert outcome["recorded"] is True
    assert outcome["redaction"]["secrets"] == 4
    stored = trace_store.find_span(SCOPE_ID, outcome["span_id"])
    blob = json.dumps(stored, ensure_ascii=False)
    assert "sk-abcdefghijklmnop" not in blob
    assert "hunter2" not in blob
    assert "Bearer abcdefghijkl" not in blob
    assert "sk-zzzzzzzzzzzzzzz" not in blob
    assert stored["detail"]["safe"] == "保留"
    assert stored["detail"]["note"] == local_tracing.REDACTED_MARK


def test_records_never_hold_raw_quotes(trace_store: Any) -> None:
    outcome = local_tracing.record_span(
        scope_id=SCOPE_ID,
        kind=local_tracing.KIND_TOOL,
        name="tool:read_evidence",
        status=local_tracing.STATUS_SUCCEEDED,
        started_at=at(0),
        ended_at=at(1),
        product_id=PRODUCT_ID,
        detail={
            "quote": "面料：牛津布（整款通用）",
            "raw_quote": "净重 520 g",
            "purchase_price": "128.00",
            "amount": "128.00",
            "candidate_id": CANDIDATE_520,
        },
        store=trace_store,
    )
    assert outcome["recorded"] is True
    assert outcome["redaction"]["raw_quotes"] == 4
    stored = trace_store.find_span(SCOPE_ID, outcome["span_id"])
    blob = json.dumps(stored, ensure_ascii=False)
    assert "牛津布" not in blob
    assert "净重 520 g" not in blob
    assert "128.00" not in blob
    assert stored["detail"] == {"candidate_id": CANDIDATE_520}


def test_records_never_hold_file_content(trace_store: Any) -> None:
    outcome = local_tracing.record_span(
        scope_id=SCOPE_ID,
        kind=local_tracing.KIND_TOOL,
        name="tool:read_asset",
        status=local_tracing.STATUS_SUCCEEDED,
        started_at=at(0),
        ended_at=at(1),
        product_id=PRODUCT_ID,
        detail={
            "content": "Title,Variant,Price",
            "file_bytes": "504b0304",
            "storage_key": "private/scope/asset-1.xlsx",
            "file_path": "/data/private/asset-1.xlsx",
            "asset_id": "ast-1",
        },
        store=trace_store,
    )
    assert outcome["recorded"] is True
    assert outcome["redaction"]["file_content"] == 4
    stored = trace_store.find_span(SCOPE_ID, outcome["span_id"])
    blob = json.dumps(stored, ensure_ascii=False)
    assert "Title,Variant,Price" not in blob
    assert "504b0304" not in blob
    assert "private/scope/asset-1.xlsx" not in blob
    assert "/data/private/asset-1.xlsx" not in blob
    assert stored["detail"] == {"asset_id": "ast-1"}


def test_records_never_hold_sessions(trace_store: Any) -> None:
    outcome = local_tracing.record_span(
        scope_id=SCOPE_ID,
        kind=local_tracing.KIND_TOOL,
        name="tool:session_probe",
        status=local_tracing.STATUS_SUCCEEDED,
        started_at=at(0),
        ended_at=at(1),
        product_id=PRODUCT_ID,
        detail={
            "session_token": "sess-abcdef",
            "session_digest": "d1g3st",
            "cookie": "listai_session=abcdef",
            "csrf_token": "csrf-abcdef",
            "token": "tok-abcdef",
            "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJhZG1pbiJ9",
            "request_id": "req-1",
        },
        store=trace_store,
    )
    assert outcome["recorded"] is True
    assert outcome["redaction"]["sessions"] == 6
    stored = trace_store.find_span(SCOPE_ID, outcome["span_id"])
    blob = json.dumps(stored, ensure_ascii=False)
    for leaked in ("sess-abcdef", "d1g3st", "listai_session=abcdef", "csrf-abcdef", "tok-abcdef"):
        assert leaked not in blob
    assert "eyJhbGciOiJIUzI1NiJ9" not in blob
    assert stored["detail"]["request_id"] == "req-1"
    assert stored["detail"]["jwt"] == local_tracing.REDACTED_MARK


def test_records_never_hold_hidden_reasoning(trace_store: Any) -> None:
    outcome = local_tracing.record_span(
        scope_id=SCOPE_ID,
        kind=local_tracing.KIND_MODEL,
        name="model:text_extraction",
        status=local_tracing.STATUS_SUCCEEDED,
        started_at=at(0),
        ended_at=at(1),
        product_id=PRODUCT_ID,
        detail={
            "reasoning_content": "先看图再判断口径……",
            "chain_of_thought": "第一步……第二步……",
            "thinking": "内部推理",
            "finish_reason": "stop",
        },
        store=trace_store,
    )
    assert outcome["recorded"] is True
    assert outcome["redaction"]["hidden_reasoning"] == 3
    stored = trace_store.find_span(SCOPE_ID, outcome["span_id"])
    blob = json.dumps(stored, ensure_ascii=False)
    assert "先看图再判断口径" not in blob
    assert "第一步" not in blob
    assert "内部推理" not in blob
    assert stored["detail"] == {"finish_reason": "stop"}


def test_redaction_counts_every_category_at_once(trace_store: Any) -> None:
    outcome = local_tracing.record_span(
        scope_id=SCOPE_ID,
        kind=local_tracing.KIND_TOOL,
        name="tool:everything",
        status=local_tracing.STATUS_SUCCEEDED,
        started_at=at(0),
        ended_at=at(1),
        product_id=PRODUCT_ID,
        detail={
            "api_key": "sk-aaaaaaaaaaaa",
            "quote": "原文",
            "content": "文件正文",
            "session_token": "sess-1",
            "reasoning": "隐藏推理",
        },
        store=trace_store,
    )
    redaction = outcome["redaction"]
    assert redaction["secrets"] == 1
    assert redaction["raw_quotes"] == 1
    assert redaction["file_content"] == 1
    assert redaction["sessions"] == 1
    assert redaction["hidden_reasoning"] == 1
    assert set(redaction) == set(local_tracing.REDACTION_CATEGORIES)


def test_usage_token_fields_survive_redaction(trace_store: Any) -> None:
    """键名按整键匹配：``total_tokens`` 不是会话令牌，必须保留。"""
    outcome = local_tracing.record_span(
        scope_id=SCOPE_ID,
        kind=local_tracing.KIND_MODEL,
        name="model:text_extraction",
        status=local_tracing.STATUS_SUCCEEDED,
        started_at=at(0),
        ended_at=at(1),
        product_id=PRODUCT_ID,
        detail={
            "prompt_tokens": 10,
            "completion_tokens": 20,
            "cached_tokens": 0,
            "total_tokens": 30,
        },
        store=trace_store,
    )
    assert outcome["redaction"]["sessions"] == 0
    stored = trace_store.find_span(SCOPE_ID, outcome["span_id"])
    assert stored["detail"]["total_tokens"] == 30


def test_oversize_values_are_dropped(trace_store: Any) -> None:
    outcome = local_tracing.record_span(
        scope_id=SCOPE_ID,
        kind=local_tracing.KIND_TOOL,
        name="tool:long",
        status=local_tracing.STATUS_SUCCEEDED,
        started_at=at(0),
        ended_at=at(1),
        product_id=PRODUCT_ID,
        detail={"note": "长" * (local_tracing.MAX_VALUE_LENGTH + 1)},
        store=trace_store,
    )
    assert outcome["redaction"]["oversize"] == 1
    stored = trace_store.find_span(SCOPE_ID, outcome["span_id"])
    assert stored["detail"]["note"] == local_tracing.REDACTED_MARK


# --- 费用口径 -----------------------------------------------------------


def test_replay_cost_is_not_a_live_cost() -> None:
    cost = local_tracing.resolve_cost(mode="replay", usage=KNOWN_USAGE, unit_price=KNOWN_PRICE)
    assert cost["kind"] == local_tracing.COST_REPLAY
    assert cost["known"] is False
    assert cost["amount"] is None
    assert cost["may_have_been_billed"] is False


def test_estimated_cost_needs_currency_and_price_date() -> None:
    cost = local_tracing.resolve_cost(
        mode="live",
        usage=KNOWN_USAGE,
        unit_price={
            "currency": None,
            "price_date": "2026-12-28",
            "input_per_1k": "0.001",
            "output_per_1k": "0.002",
            "cached_per_1k": "0.0005",
        },
    )
    assert cost["kind"] == local_tracing.COST_UNKNOWN
    assert cost["known"] is False
    assert cost["amount"] is None

    ok = local_tracing.resolve_cost(mode="live", usage=KNOWN_USAGE, unit_price=KNOWN_PRICE)
    assert ok["kind"] == local_tracing.COST_ESTIMATED
    assert ok["known"] is True
    assert ok["currency"] == "USD"
    assert ok["price_date"] == "2026-12-28"
    assert ok["amount"] == "0.002000"


def test_missing_unit_price_is_unknown_not_zero() -> None:
    cost = local_tracing.resolve_cost(mode="live", usage=KNOWN_USAGE, unit_price=None)
    assert cost["kind"] == local_tracing.COST_UNKNOWN
    assert cost["known"] is False
    assert cost["amount"] is None
    assert "不填零" in cost["reason"]


def test_missing_usage_is_unknown_not_zero() -> None:
    cost = local_tracing.resolve_cost(
        mode="live", usage={"prompt_tokens": 1000}, unit_price=KNOWN_PRICE
    )
    assert cost["kind"] == local_tracing.COST_UNKNOWN
    assert cost["amount"] is None
    assert cost["usage"]["known"] is False
    assert cost["usage"]["completion_tokens"] is None


def test_explicit_zero_usage_is_preserved() -> None:
    """显式的零是已知值；只有缺失才标未知。"""
    usage = local_tracing.normalize_usage(
        {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cached_tokens": 0,
            "total_tokens": 0,
        }
    )
    assert usage["known"] is True
    assert usage["total_tokens"] == 0
    cost = local_tracing.resolve_cost(mode="live", usage=usage, unit_price=KNOWN_PRICE)
    assert cost["kind"] == local_tracing.COST_ESTIMATED
    assert cost["amount"] == "0.000000"


def test_timeout_attempt_cost_is_unknown_and_may_have_been_billed() -> None:
    cost = local_tracing.resolve_cost(
        mode="live",
        usage=KNOWN_USAGE,
        unit_price=KNOWN_PRICE,
        status=local_tracing.STATUS_UNKNOWN,
        error_category=local_tracing.CATEGORY_TIMEOUT,
    )
    assert cost["kind"] == local_tracing.COST_UNKNOWN
    assert cost["amount"] is None
    assert cost["may_have_been_billed"] is True


def test_actual_cost_is_separate_from_estimate() -> None:
    cost = local_tracing.resolve_cost(
        mode="live",
        usage=KNOWN_USAGE,
        unit_price=KNOWN_PRICE,
        billed={"amount": "0.009900", "currency": "USD", "price_date": "2027-01-01"},
    )
    assert cost["kind"] == local_tracing.COST_ACTUAL
    assert cost["known"] is True
    assert cost["amount"] == "0.009900"


def test_estimated_and_actual_never_summed() -> None:
    estimated = {"cost": local_tracing.resolve_cost(mode="live", usage=KNOWN_USAGE, unit_price=KNOWN_PRICE)}
    actual = {
        "cost": local_tracing.resolve_cost(
            mode="live",
            billed={"amount": "0.009900", "currency": "USD", "price_date": "2027-01-01"},
        )
    }
    summary = local_tracing.summarize_cost([estimated, actual])
    kinds = {group["kind"] for group in summary["groups"]}
    assert kinds == {local_tracing.COST_ESTIMATED, local_tracing.COST_ACTUAL}
    assert len(summary["groups"]) == 2
    assert summary["estimated_attempt_count"] == 1
    assert summary["actual_attempt_count"] == 1


def test_cost_groups_split_by_currency_and_price_date() -> None:
    first = {
        "cost": local_tracing.resolve_cost(mode="live", usage=KNOWN_USAGE, unit_price=KNOWN_PRICE)
    }
    second = {
        "cost": local_tracing.resolve_cost(
            mode="live",
            usage=KNOWN_USAGE,
            unit_price={**KNOWN_PRICE, "price_date": "2026-12-29"},
        )
    }
    third = {
        "cost": local_tracing.resolve_cost(
            mode="live", usage=KNOWN_USAGE, unit_price={**KNOWN_PRICE, "currency": "CNY"}
        )
    }
    summary = local_tracing.summarize_cost([first, second, third])
    assert len(summary["groups"]) == 3
    assert summary["known_attempt_count"] == 3


def test_no_average_without_succeeded_products() -> None:
    summary = local_tracing.summarize_cost(
        [{"cost": local_tracing.resolve_cost(mode="live", usage=KNOWN_USAGE, unit_price=KNOWN_PRICE)}]
    )
    delivery = local_tracing.delivery_cost(
        cost_summary=summary, succeeded_products=0, failed_products=2, mode="live"
    )
    assert delivery["average_computed"] is False
    assert delivery["average_not_computed_reason"]
    assert delivery["groups"][0]["average_per_succeeded_product"] is None


def test_average_computed_when_a_product_succeeded() -> None:
    summary = local_tracing.summarize_cost(
        [{"cost": local_tracing.resolve_cost(mode="live", usage=KNOWN_USAGE, unit_price=KNOWN_PRICE)}]
    )
    delivery = local_tracing.delivery_cost(
        cost_summary=summary, succeeded_products=2, failed_products=1, mode="live"
    )
    assert delivery["average_computed"] is True
    assert delivery["groups"][0]["average_per_succeeded_product"] == "0.001000"


# --- 可重试范围 ---------------------------------------------------------


def test_technical_failure_retry_budget() -> None:
    first = local_tracing.retry_scope(1, local_tracing.CATEGORY_TECHNICAL)
    assert first["retryable"] is True
    assert first["remaining"] == 2
    exhausted = local_tracing.retry_scope(3, local_tracing.CATEGORY_TECHNICAL)
    assert exhausted["retryable"] is False
    assert exhausted["remaining"] == 0
    assert exhausted["reason"]


def test_schema_failure_allows_one_correction() -> None:
    first = local_tracing.retry_scope(1, local_tracing.CATEGORY_SCHEMA)
    assert first["retryable"] is True
    assert first["remaining"] == 1
    second = local_tracing.retry_scope(2, local_tracing.CATEGORY_SCHEMA)
    assert second["retryable"] is False


def test_evidence_gap_and_credentials_are_not_retryable() -> None:
    for category in (
        local_tracing.CATEGORY_EVIDENCE_GAP,
        local_tracing.CATEGORY_CREDENTIAL,
        local_tracing.CATEGORY_UNSUPPORTED,
        local_tracing.CATEGORY_INPUT_CHANGED,
    ):
        scope = local_tracing.retry_scope(1, category)
        assert scope["retryable"] is False, category
        assert scope["remaining"] == 0


# --- 时间归属 -----------------------------------------------------------


def test_wall_clock_never_sums_parallel_spans() -> None:
    spans = [
        {"started_at": at(0), "ended_at": at(30), "duration_ms": 30000, "wait_kind": "processing"},
        {"started_at": at(120), "ended_at": at(140), "duration_ms": 20000, "wait_kind": "processing"},
        {"started_at": at(125), "ended_at": at(145), "duration_ms": 20000, "wait_kind": "processing"},
    ]
    assert local_tracing.interval_union_ms(spans) == 55000
    assert local_tracing.span_duration_sum_ms(spans) == 70000


def test_wall_clock_is_none_without_any_complete_span() -> None:
    spans = [{"started_at": at(0), "ended_at": None, "duration_ms": None, "wait_kind": "processing"}]
    assert local_tracing.interval_union_ms(spans) is None
    assert local_tracing.span_duration_sum_ms(spans) is None


def test_human_wait_time_is_not_processing_time() -> None:
    spans = [
        {"started_at": at(0), "ended_at": at(30), "duration_ms": 30000, "wait_kind": "processing"},
        {"started_at": at(70), "ended_at": at(1870), "duration_ms": 1800000, "wait_kind": "human_wait"},
    ]
    summary = local_tracing.summarize_time(spans)
    assert summary["processing_ms"] == 30000
    assert summary["human_wait_ms"] == 1800000
    assert summary["wall_clock_ms"] == 1830000


def test_summarize_time_reports_parallel_overlap() -> None:
    spans = [
        {"started_at": at(0), "ended_at": at(30), "duration_ms": 30000, "wait_kind": "processing"},
        {"started_at": at(10), "ended_at": at(40), "duration_ms": 30000, "wait_kind": "processing"},
    ]
    summary = local_tracing.summarize_time(spans)
    assert summary["wall_clock_ms"] == 40000
    assert summary["span_duration_sum_ms"] == 60000
    assert summary["parallel_overlap_ms"] == 20000
    assert summary["parallel_detected"] is True


# --- 追踪故障不改变业务决定 ---------------------------------------------


def test_recording_failure_never_raises_and_is_counted(trace_store: Any) -> None:
    class BrokenStore(local_tracing.TraceStore):
        def append(self, row: dict[str, Any]) -> bool:
            raise local_tracing.TraceStoreError("broken")

        def find_span(self, scope_id: str, span_id: str) -> Any:
            raise local_tracing.TraceStoreError("broken")

        def list_spans(self, scope_id: str, product_id=None, trace_id=None, limit=200):
            raise local_tracing.TraceStoreError("broken")

        def delete_scope_data(self, scope_id: str) -> int:
            raise local_tracing.TraceStoreError("broken")

    outcome = local_tracing.record_span(
        scope_id=SCOPE_ID,
        kind=local_tracing.KIND_STEP,
        name="node:extract_text",
        status=local_tracing.STATUS_SUCCEEDED,
        started_at=at(0),
        ended_at=at(1),
        product_id=PRODUCT_ID,
        store=BrokenStore(),
    )
    assert outcome["recorded"] is False
    assert outcome["reason"] == "store_unavailable"
    health = local_tracing.tracing_health()
    assert health["failure_count"] == 1
    assert health["last_error_code"].startswith("store_unavailable")
    assert health["changes_business_decisions"] is False
    assert local_tracing.read_span(scope_id=SCOPE_ID, span_id="spn-x", store=BrokenStore()) is None
    assert local_tracing.delete_scope_data(SCOPE_ID, store=BrokenStore()) == 0


def test_invalid_payload_never_raises(trace_store: Any) -> None:
    outcome = local_tracing.record_span(
        scope_id=SCOPE_ID,
        kind=local_tracing.KIND_STEP,
        name="node:extract_text",
        status=local_tracing.STATUS_SUCCEEDED,
        started_at="not-a-time",
        product_id=PRODUCT_ID,
        store=trace_store,
    )
    assert outcome["recorded"] is False
    assert outcome["reason"] == "invalid_started_at"

    bad_kind = local_tracing.record_span(
        scope_id=SCOPE_ID,
        kind="not-a-kind",
        name="x",
        status=local_tracing.STATUS_SUCCEEDED,
        started_at=at(0),
        store=trace_store,
    )
    assert bad_kind["recorded"] is False
    assert bad_kind["reason"] == "invalid_kind_or_status"
    assert trace_store.writes == []


def test_diagnostics_off_makes_recording_a_noop(trace_store: Any) -> None:
    local_tracing.bind_diagnostics(False)
    outcome = local_tracing.record_span(
        scope_id=SCOPE_ID,
        kind=local_tracing.KIND_STEP,
        name="node:extract_text",
        status=local_tracing.STATUS_SUCCEEDED,
        started_at=at(0),
        ended_at=at(1),
        product_id=PRODUCT_ID,
        store=trace_store,
    )
    assert outcome["recorded"] is False
    assert outcome["reason"] == "diagnostics_disabled"
    assert trace_store.writes == []
    assert local_tracing.tracing_health()["diagnostics_enabled"] is False


def test_diagnostics_env_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    local_tracing.bind_diagnostics(None)
    monkeypatch.delenv(local_tracing.DIAGNOSTICS_ENV, raising=False)
    assert local_tracing.diagnostics_enabled() is True
    for value in ("off", "0", "false", "NO", "disabled"):
        monkeypatch.setenv(local_tracing.DIAGNOSTICS_ENV, value)
        assert local_tracing.diagnostics_enabled() is False, value
    monkeypatch.setenv(local_tracing.DIAGNOSTICS_ENV, "on")
    assert local_tracing.diagnostics_enabled() is True


def test_duplicate_span_id_is_idempotent(trace_store: Any) -> None:
    first = local_tracing.record_span(
        scope_id=SCOPE_ID,
        kind=local_tracing.KIND_STEP,
        name="node:extract_text",
        status=local_tracing.STATUS_SUCCEEDED,
        started_at=at(0),
        ended_at=at(1),
        span_id="spn-dup",
        product_id=PRODUCT_ID,
        store=trace_store,
    )
    second = local_tracing.record_span(
        scope_id=SCOPE_ID,
        kind=local_tracing.KIND_STEP,
        name="node:extract_text",
        status=local_tracing.STATUS_FAILED,
        started_at=at(0),
        ended_at=at(1),
        span_id="spn-dup",
        product_id=PRODUCT_ID,
        store=trace_store,
    )
    assert first["recorded"] is True
    assert second["recorded"] is True
    assert second["reason"] == "duplicate_span_id"
    assert len(trace_store.list_spans(SCOPE_ID)) == 1
    assert trace_store.find_span(SCOPE_ID, "spn-dup")["status"] == local_tracing.STATUS_SUCCEEDED


def test_report_survives_unavailable_sources(trace_store: Any) -> None:
    local_tracing.record_span(
        scope_id=SCOPE_ID,
        kind=local_tracing.KIND_STEP,
        name="node:extract_text",
        status=local_tracing.STATUS_SUCCEEDED,
        started_at=at(0),
        ended_at=at(1),
        product_id=PRODUCT_ID,
        store=trace_store,
    )

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("source down")

    report = local_tracing.trace_product(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        store=trace_store,
        read_batch=broken,
        list_batches=broken,
        read_resume=broken,
        read_thread=broken,
        read_review=broken,
    )
    assert report["spans"]
    unavailable = [item for item in report["sources"] if not item["available"]]
    assert unavailable
    for item in unavailable:
        assert item["reason"]
    assert report["pause"]["available"] is False
    assert report["reviews"]["decisions"] == []


# --- AC4 自动验证：一次超时、一次重试与一次人工暂停 ---------------------


def test_timeout_retry_and_human_pause_attribute_time_and_usage(
    trace_store: Any, empty_readers: dict[str, Any]
) -> None:
    """一次超时、一次重试与一次人工暂停：时间与用量按尝试归属。"""
    timeout = record_model(
        trace_store,
        attempt=1,
        started=at(0),
        ended=at(30),
        status=local_tracing.STATUS_UNKNOWN,
        error_category=local_tracing.CATEGORY_TIMEOUT,
    )
    assert timeout["recorded"] is True

    retried = record_model(
        trace_store,
        attempt=2,
        started=at(35),
        ended=at(65),
        usage=KNOWN_USAGE,
        unit_price=KNOWN_PRICE,
        model_version="doubao-seed-2-2-turbo-261215",
    )
    assert retried["recorded"] is True

    pause = local_tracing.record_span(
        scope_id=SCOPE_ID,
        kind=local_tracing.KIND_RESUME,
        name="human_wait",
        status=local_tracing.STATUS_WAITING_HUMAN,
        started_at=at(70),
        ended_at=at(1870),
        wait_kind=local_tracing.WAIT_HUMAN,
        product_id=PRODUCT_ID,
        trace_id="trc-drill",
        store=trace_store,
    )
    assert pause["recorded"] is True

    for span_id, started, ended in (
        ("spn-tool-a", at(120), at(140)),
        ("spn-tool-b", at(125), at(145)),
    ):
        local_tracing.record_span(
            scope_id=SCOPE_ID,
            kind=local_tracing.KIND_TOOL,
            name="tool:read_price_state",
            status=local_tracing.STATUS_SUCCEEDED,
            started_at=started,
            ended_at=ended,
            span_id=span_id,
            product_id=PRODUCT_ID,
            trace_id="trc-drill",
            store=trace_store,
        )

    report = local_tracing.trace_product(
        scope_id=SCOPE_ID, product_id=PRODUCT_ID, store=trace_store, **empty_readers
    )

    attempts = {item["attempt"]: item for item in report["model_attempts"]}
    assert set(attempts) == {1, 2}

    first = attempts[1]
    assert first["status"] == local_tracing.STATUS_UNKNOWN
    assert first["error_category"] == local_tracing.CATEGORY_TIMEOUT
    assert first["cost"]["kind"] == local_tracing.COST_UNKNOWN
    assert first["cost"]["known"] is False
    assert first["cost"]["amount"] is None
    assert first["cost"]["may_have_been_billed"] is True
    assert first["usage"]["known"] is False
    assert first["usage"]["total_tokens"] is None
    assert first["duration_ms"] == 30000
    assert first["retry_scope"]["retryable"] is True
    assert first["retry_scope"]["remaining"] == 2
    assert first["model_version_known"] is False

    second = attempts[2]
    assert second["status"] == local_tracing.STATUS_SUCCEEDED
    assert second["cost"]["kind"] == local_tracing.COST_ESTIMATED
    assert second["cost"]["known"] is True
    assert second["cost"]["amount"] == "0.002000"
    assert second["cost"]["currency"] == "USD"
    assert second["cost"]["price_date"] == "2026-12-28"
    assert second["usage"]["known"] is True
    assert second["duration_ms"] == 30000
    assert second["retry_scope"]["category"] == local_tracing.CATEGORY_NONE
    assert second["retry_scope"]["retryable"] is False
    assert second["model_version"] == "doubao-seed-2-2-turbo-261215"
    assert second["template_digest"]
    assert second["schema_digest"]
    assert second["request_id"] == "req-2"
    assert second["finish_reason"] == "stop"

    cost = report["cost"]
    assert cost["unknown_attempt_count"] == 1
    assert cost["known_attempt_count"] == 1
    assert cost["estimated_attempt_count"] == 1
    assert len(cost["groups"]) == 1
    assert cost["groups"][0]["amount"] == "0.002000"

    time = report["time"]
    assert time["human_wait_ms"] == 1800000
    assert time["processing_ms"] == 85000
    assert time["wall_clock_ms"] == 1860000
    assert time["span_duration_sum_ms"] == 1900000
    assert time["parallel_overlap_ms"] == 40000
    assert time["parallel_detected"] is True

    assert report["delivery"]["average_computed"] is False
    assert report["delivery"]["average_not_computed_reason"]


def test_review_completes_with_diagnostics_off(
    trace_store: Any, workflow_store: Any, review_store: Any
) -> None:
    """关闭诊断输出后审核仍可完成。"""
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    issue = issue_by_code(snapshot, "SCOPE_UNKNOWN")

    local_tracing.bind_diagnostics(False)
    outcome = decide(
        review_store,
        workflow_store,
        thread_id=snapshot["thread_id"],
        issue_key=issue["issue_key"],
        decision="accept",
        decision_key="dk-diagnostics-off",
        expected_revision=0,
        candidate_id=CANDIDATE_650,
        reason="供应商确认 650 g 为整款参考值，按证据采纳。",
    )
    assert outcome.status_code == 200, outcome.body
    assert outcome.body["applied"] is True
    assert outcome.body["fact"]["confirmed"] is True
    assert outcome.body["fact"]["revision"] == 1
    assert trace_store.writes == []
    assert local_tracing.tracing_health()["diagnostics_enabled"] is False


def test_broken_trace_store_does_not_change_the_review_decision(
    trace_store: Any, workflow_store: Any, review_store: Any
) -> None:
    """追踪存储不可用时，人工决定的结论与写入完全一致。"""
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    issue = issue_by_code(snapshot, "SCOPE_UNKNOWN")

    class BrokenStore(local_tracing.TraceStore):
        def append(self, row: dict[str, Any]) -> bool:
            raise local_tracing.TraceStoreError("broken")

        def find_span(self, scope_id: str, span_id: str) -> Any:
            raise local_tracing.TraceStoreError("broken")

        def list_spans(self, scope_id: str, product_id=None, trace_id=None, limit=200):
            raise local_tracing.TraceStoreError("broken")

        def delete_scope_data(self, scope_id: str) -> int:
            raise local_tracing.TraceStoreError("broken")

    local_tracing.bind_store(BrokenStore())
    outcome = decide(
        review_store,
        workflow_store,
        thread_id=snapshot["thread_id"],
        issue_key=issue["issue_key"],
        decision="accept",
        decision_key="dk-broken-trace",
        expected_revision=0,
        candidate_id=CANDIDATE_650,
        reason="供应商确认 650 g 为整款参考值，按证据采纳。",
    )
    assert outcome.status_code == 200, outcome.body
    assert outcome.body["fact"]["confirmed"] is True
    assert local_tracing.tracing_health()["failure_count"] >= 0


# --- AC1：CASE-006 串联批次、运行、步骤、模型、审核与恢复 ----------------


def test_case_006_locates_three_weight_evidences_pause_decision_and_fact_revision(
    trace_store: Any, workflow_store: Any, review_store: Any, resume_store: Any
) -> None:
    snapshot = seed_workflow(workflow_store)
    thread_id = snapshot["thread_id"]
    register(review_store, workflow_store, thread_id)

    held = hold(resume_store, workflow_store, thread_id=thread_id)
    assert held.status_code == 200, held.body

    issue = issue_by_code(snapshot, "SCOPE_UNKNOWN")
    accepted = decide(
        review_store,
        workflow_store,
        thread_id=thread_id,
        issue_key=issue["issue_key"],
        decision="accept",
        decision_key="dk-case-006",
        expected_revision=0,
        candidate_id=CANDIDATE_650,
        reason="供应商确认 650 g 为整款参考值，按证据采纳。",
    )
    assert accepted.status_code == 200, accepted.body
    decision_id = str(accepted.body["decision_id"])

    report = local_tracing.trace_product(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        thread_id=thread_id,
        store=trace_store,
    )

    # 三条重量证据
    weight = {
        item["candidate_id"]
        for item in report["evidence"]
        if item["attribute"] == "weight"
    }
    assert {CANDIDATE_520, CANDIDATE_680, CANDIDATE_650} <= weight
    assert all(item["quote_recorded"] is False for item in report["evidence"])

    # 暂停原因
    assert report["pause"]["available"] is True
    assert report["pause"]["latest_waiting_reason"] == "三条重量证据待审，等待人工核实。"
    assert report["pause"]["latest_status"] == human_resume.WAIT_WAITING

    # 决定与事实修订
    decisions = {item["decision_id"]: item for item in report["reviews"]["decisions"]}
    assert decision_id in decisions
    assert decisions[decision_id]["decision"] == "accept"
    assert decisions[decision_id]["candidate_id"] == CANDIDATE_650
    assert decisions[decision_id]["result_revision"] == 1
    assert decisions[decision_id]["reason_present"] is True
    assert decisions[decision_id]["reason_digest"]

    facts = report["reviews"]["facts"]
    assert facts
    assert any(item["confirmed"] is True and item["revision"] == 1 for item in facts)

    # 业务标识与父 Trace 串联
    identity = report["identity"]
    assert thread_id in identity["thread_ids"]
    assert snapshot["trace_id"] in identity["trace_ids"]
    assert TASK_ID in identity["task_ids"]
    kinds = {span["kind"] for span in report["spans"]}
    assert {local_tracing.KIND_RUN, local_tracing.KIND_STEP} <= kinds
    assert local_tracing.KIND_MODEL in kinds
    assert local_tracing.KIND_RESUME in kinds

    run_spans = [span for span in report["spans"] if span["kind"] == local_tracing.KIND_RUN]
    assert run_spans
    step_spans = [span for span in report["spans"] if span["kind"] == local_tracing.KIND_STEP]
    assert all(span["parent_span_id"] == f"run:{thread_id}" for span in step_spans)

    # 脱敏：报告里不出现任何证据原文引用
    quotes = []
    for fact in review_store.list_facts(SCOPE_ID, PRODUCT_ID):
        for evidence in fact.get("evidence") or []:
            if isinstance(evidence, dict) and evidence.get("quote"):
                quotes.append(str(evidence["quote"]))
    assert quotes, "夹具必须带原文引用，否则这条断言是空的"
    blob = json.dumps(report, ensure_ascii=False)
    for quote in quotes:
        assert quote not in blob


def test_resume_after_pause_keeps_the_original_thread_in_the_trace(
    trace_store: Any, workflow_store: Any, review_store: Any, resume_store: Any
) -> None:
    snapshot = seed_workflow(workflow_store)
    thread_id = snapshot["thread_id"]
    register(review_store, workflow_store, thread_id)
    hold(resume_store, workflow_store, thread_id=thread_id)
    revision, decision_id = clear_blocking(review_store, workflow_store, snapshot, revision=0)
    resumed = resume(
        resume_store,
        workflow_store,
        review_store,
        thread_id=thread_id,
        decision_id=decision_id,
        resume_key="rk-trace-1",
    )
    assert resumed.status_code == 200, resumed.body

    report = local_tracing.trace_product(
        scope_id=SCOPE_ID, product_id=PRODUCT_ID, thread_id=thread_id, store=trace_store
    )
    resume_spans = [
        span for span in report["spans"] if span["kind"] == local_tracing.KIND_RESUME
    ]
    assert any(span["name"] == "human_wait" for span in resume_spans)
    assert any(span["name"] == "resume_request" for span in resume_spans)
    assert all(span["thread_id"] == thread_id for span in resume_spans)
    assert report["resumes"]["requests"]
    assert report["resumes"]["history"]


def test_batch_items_contribute_queue_and_processing_spans(trace_store: Any) -> None:
    batch_payload = {
        "batch": {
            "batch_id": "bat-1",
            "scope_id": SCOPE_ID,
            "source": batch_processing.SOURCE_EXPLICIT_SELECTION,
            "selection_digest": "sel-1",
            "product_count": 2,
            "concurrency_budget": 2,
            "created_at": at(0),
            "updated_at": at(60),
        },
        "items": [
            {
                "item_id": "itm-1",
                "batch_id": "bat-1",
                "scope_id": SCOPE_ID,
                "product_id": PRODUCT_ID,
                "task_id": TASK_ID,
                "status": batch_processing.ITEM_SUCCEEDED,
                "attempt": 2,
                "max_attempts": 3,
                "attempts_remaining": 1,
                "retry_eligible": True,
                "created_at": at(0),
                "updated_at": at(60),
            },
            {
                "item_id": "itm-2",
                "batch_id": "bat-1",
                "scope_id": SCOPE_ID,
                "product_id": "prd-other",
                "task_id": "tsk-2",
                "status": batch_processing.ITEM_FAILED,
                "attempt": 1,
                "max_attempts": 3,
                "attempts_remaining": 2,
                "retry_eligible": True,
                "failure_category": batch_processing.FAILURE_TECHNICAL,
                "created_at": at(0),
                "updated_at": at(60),
            },
        ],
    }
    report = local_tracing.trace_product(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        store=trace_store,
        read_batch=lambda _scope, _batch: batch_payload,
        list_batches=lambda _scope, _limit: {"batches": []},
        read_resume=lambda *_a, **_k: {"waits": [], "requests": [], "history": []},
        read_thread=lambda *_a, **_k: None,
        read_review=lambda *_a, **_k: {
            "decisions": [],
            "facts": [],
            "issue_states": [],
            "observations": [],
            "intents": [],
        },
        batch_id="bat-1",
    )
    batch_spans = [span for span in report["spans"] if span["kind"] == local_tracing.KIND_BATCH]
    assert len(batch_spans) == 2
    item_span = next(span for span in batch_spans if span["name"].startswith("batch_item"))
    assert item_span["product_id"] == PRODUCT_ID
    assert item_span["parent_span_id"] == "batch:bat-1"
    assert item_span["attempt"] == 2
    assert report["identity"]["batch_ids"] == ["bat-1"]
    assert report["delivery"]["succeeded_products"] == 1
    assert report["delivery"]["failed_products"] == 1
    assert report["delivery"]["average_computed"] is True


def test_queued_item_is_attributed_to_queue_time(trace_store: Any) -> None:
    batch_payload = {
        "batch": {
            "batch_id": "bat-2",
            "scope_id": SCOPE_ID,
            "source": batch_processing.SOURCE_EXPLICIT_SELECTION,
            "selection_digest": "sel-2",
            "product_count": 1,
            "concurrency_budget": 1,
            "created_at": at(0),
            "updated_at": at(60),
        },
        "items": [
            {
                "item_id": "itm-3",
                "batch_id": "bat-2",
                "scope_id": SCOPE_ID,
                "product_id": PRODUCT_ID,
                "task_id": TASK_ID,
                "status": batch_processing.ITEM_QUEUED,
                "attempt": 1,
                "max_attempts": 3,
                "attempts_remaining": 2,
                "retry_eligible": False,
                "created_at": at(0),
                "updated_at": at(60),
            }
        ],
    }
    report = local_tracing.trace_product(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        store=trace_store,
        read_batch=lambda _scope, _batch: batch_payload,
        list_batches=lambda _scope, _limit: {"batches": []},
        read_resume=lambda *_a, **_k: {"waits": [], "requests": [], "history": []},
        read_thread=lambda *_a, **_k: None,
        read_review=lambda *_a, **_k: {
            "decisions": [],
            "facts": [],
            "issue_states": [],
            "observations": [],
            "intents": [],
        },
        batch_id="bat-2",
    )
    assert report["time"]["queue_ms"] == 60000
    assert report["time"]["human_wait_ms"] is None
    item = next(span for span in report["spans"] if span["name"].startswith("batch_item"))
    assert item["wait_kind"] == local_tracing.WAIT_QUEUE


def test_attempts_expose_finish_reason_request_id_digests_and_retry_scope(
    trace_store: Any, empty_readers: dict[str, Any]
) -> None:
    record_model(
        trace_store,
        attempt=1,
        started=at(0),
        ended=at(10),
        status=local_tracing.STATUS_FAILED,
        error_category=local_tracing.CATEGORY_SCHEMA,
        model_version=None,
    )
    report = local_tracing.trace_product(
        scope_id=SCOPE_ID, product_id=PRODUCT_ID, store=trace_store, **empty_readers
    )
    attempt = report["model_attempts"][0]
    assert attempt["finish_reason"] == "timeout"
    assert attempt["request_id"] == "req-1"
    assert attempt["template_digest"] == local_tracing.template_digest(
        "text-extraction-v1", "extraction-v1"
    )
    assert attempt["schema_digest"] == local_tracing.schema_digest("extraction-v1")
    assert attempt["model_version"] is None
    assert attempt["model_version_known"] is False
    assert attempt["retry_scope"]["category"] == local_tracing.CATEGORY_SCHEMA
    assert attempt["retry_scope"]["retryable"] is True
    assert attempt["retry_scope"]["remaining"] == 1


def test_template_digest_matches_the_model_module_contract() -> None:
    """自造摘要不能与模型接入模块漂移；用测试级对齐，不把上游拉进导入面。"""
    from app import model_modes

    assert local_tracing.template_digest("v1", "c1") == model_modes.template_digest("v1", "c1")


def test_delete_scope_data_only_removes_its_own_scope(trace_store: Any) -> None:
    local_tracing.record_span(
        scope_id=SCOPE_ID,
        kind=local_tracing.KIND_STEP,
        name="node:extract_text",
        status=local_tracing.STATUS_SUCCEEDED,
        started_at=at(0),
        ended_at=at(1),
        span_id="spn-a",
        product_id=PRODUCT_ID,
        store=trace_store,
    )
    local_tracing.record_span(
        scope_id="other-scope",
        kind=local_tracing.KIND_STEP,
        name="node:extract_text",
        status=local_tracing.STATUS_SUCCEEDED,
        started_at=at(0),
        ended_at=at(1),
        span_id="spn-b",
        product_id=PRODUCT_ID,
        store=trace_store,
    )
    assert local_tracing.delete_scope_data(SCOPE_ID, store=trace_store) == 1
    assert trace_store.find_span("other-scope", "spn-b") is not None


# --- HTTP ---------------------------------------------------------------


def test_http_record_read_and_health(trace_store: Any, admin: Admin) -> None:
    recorded = admin.post(
        LOCAL_TRACE_SPANS_PATH,
        {
            "kind": "model",
            "name": "model:text_extraction",
            "status": "SUCCEEDED",
            "started_at": at(0),
            "ended_at": at(30),
            "product_id": PRODUCT_ID,
            "capability": "text_extraction",
            "attempt": 1,
            "trace_id": "trc-http",
            "request_id": "req-http",
            "model": "doubao-seed-2-2-turbo",
            "model_version": "doubao-seed-2-2-turbo-261215",
            "template_version": "text-extraction-v1",
            "output_contract_version": "extraction-v1",
            "usage": KNOWN_USAGE,
            "unit_price": KNOWN_PRICE,
            "mode": "live",
            "finish_reason": "stop",
            "detail": {"quote": "原文引用不应入库", "note": "保留"},
        },
        None,
    )
    assert recorded.status_code == 200, recorded.text
    body = recorded.json()
    assert body["recorded"] is True
    assert body["redaction"]["raw_quotes"] == 1
    assert body["diagnostics"]["changes_business_decisions"] is False

    read = admin.get(LOCAL_TRACE_PATH.format(product_id=PRODUCT_ID))
    assert read.status_code == 200, read.text
    report = read.json()
    assert report["product_id"] == PRODUCT_ID
    assert report["model_attempts"]
    assert report["model_attempts"][0]["cost"]["kind"] == local_tracing.COST_ESTIMATED
    assert "原文引用不应入库" not in json.dumps(report, ensure_ascii=False)

    health = admin.get(LOCAL_TRACE_HEALTH_PATH)
    assert health.status_code == 200, health.text
    payload = health.json()
    assert payload["guarantees"]["changes_business_decisions"] is False
    assert payload["untested"]


def test_http_read_is_not_frozen_by_an_idempotency_store(
    trace_store: Any, admin: Admin
) -> None:
    """纯读端点不接幂等存储：补录跨度后重读必须拿到最新报告。"""
    first = admin.get(LOCAL_TRACE_PATH.format(product_id=PRODUCT_ID))
    assert first.status_code == 200
    assert first.json()["spans"] == []

    local_tracing.record_span(
        scope_id=SCOPE_ID,
        kind=local_tracing.KIND_STEP,
        name="node:extract_text",
        status=local_tracing.STATUS_SUCCEEDED,
        started_at=at(0),
        ended_at=at(1),
        product_id=PRODUCT_ID,
        store=trace_store,
    )
    second = admin.get(LOCAL_TRACE_PATH.format(product_id=PRODUCT_ID))
    assert second.status_code == 200
    assert len(second.json()["spans"]) == 1


def test_http_record_stays_200_when_diagnostics_are_off(
    trace_store: Any, admin: Admin
) -> None:
    local_tracing.bind_diagnostics(False)
    response = admin.post(
        LOCAL_TRACE_SPANS_PATH,
        {
            "kind": "step",
            "name": "node:extract_text",
            "status": "SUCCEEDED",
            "started_at": at(0),
            "ended_at": at(1),
            "product_id": PRODUCT_ID,
        },
        None,
    )
    assert response.status_code == 200, response.text
    assert response.json()["recorded"] is False
    assert response.json()["reason"] == "diagnostics_disabled"
    assert trace_store.writes == []


def test_http_auth_and_csrf(trace_store: Any, admin: Admin) -> None:
    anonymous = TestClient(main.app)
    response = anonymous.get(
        LOCAL_TRACE_PATH.format(product_id=PRODUCT_ID),
        headers={"Origin": ALLOWED_ORIGIN},
    )
    assert response.status_code == 401

    missing_csrf = admin.post(
        LOCAL_TRACE_SPANS_PATH,
        {
            "kind": "step",
            "name": "node:extract_text",
            "status": "SUCCEEDED",
            "started_at": at(0),
        },
        None,
        headers={main.CSRF_HEADER_NAME: ""},
    )
    assert missing_csrf.status_code == 403

    bad_origin = admin.post(
        LOCAL_TRACE_SPANS_PATH,
        {
            "kind": "step",
            "name": "node:extract_text",
            "status": "SUCCEEDED",
            "started_at": at(0),
        },
        None,
        headers={"Origin": "https://evil.example"},
    )
    assert bad_origin.status_code == 403


def test_http_record_honours_an_explicit_scope_and_defaults_to_normal(
    trace_store: Any, admin: Admin
) -> None:
    """范围是显式参数：写了就落在该范围，省略才退回当前范围；两者互不串写。"""
    explicit = admin.post(
        LOCAL_TRACE_SPANS_PATH,
        {
            "kind": "step",
            "name": "node:extract_text",
            "status": "SUCCEEDED",
            "started_at": at(0),
            "ended_at": at(1),
            "product_id": PRODUCT_ID,
            "scope_id": "other-scope",
        },
        None,
    )
    assert explicit.status_code == 200, explicit.text
    explicit_id = explicit.json()["span_id"]
    assert trace_store.find_span("other-scope", explicit_id) is not None
    assert trace_store.find_span(SCOPE_ID, explicit_id) is None

    implicit = admin.post(
        LOCAL_TRACE_SPANS_PATH,
        {
            "kind": "step",
            "name": "node:normalize_candidates",
            "status": "SUCCEEDED",
            "started_at": at(2),
            "ended_at": at(3),
            "product_id": PRODUCT_ID,
        },
        None,
    )
    assert implicit.status_code == 200, implicit.text
    implicit_id = implicit.json()["span_id"]
    assert trace_store.find_span(SCOPE_ID, implicit_id) is not None
    assert trace_store.find_span("other-scope", implicit_id) is None
