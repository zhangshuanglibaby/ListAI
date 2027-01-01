"""任务 49 的契约测试：可选接入 Langfuse 脱敏追踪。

本文件里的「外部追踪客户端」**全部是接收替身**：它只在进程内记录收到的载荷并按预设模式
回包，不建立任何连接、不读取任何密钥、不向任何真实服务发送资料。替身表现只用来验证本模块
的闸门、撤销、出站前脱敏、降级与口径，**不构成任何真实交付的证据**。
"""

from __future__ import annotations

import ast
import inspect
import json
from pathlib import Path
from typing import Any

import pytest

from app import langfuse_tracing, local_tracing
import app.main as main

MODULE_PATH = Path(langfuse_tracing.__file__).resolve()
MAIN_PATH = Path(main.__file__).resolve()

# --- 源码层面钉住：不联网、不落文件、不落库、不复用方舟凭据 --------------

FORBIDDEN_SOURCE_TOKENS = (
    "http://",
    "https://",
    "requests.",
    "httpx",
    "urllib",
    "socket",
    "aiohttp",
    "boto",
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

# 方舟凭据与 SDK 一律不得出现在本模块里：外部追踪用**专用**凭据，不假设复用方舟密钥。
FORBIDDEN_CREDENTIAL_TOKENS = (
    "LISTAI_ARK_BASE_URL",
    "LISTAI_ARK_API_KEY",
    "LISTAI_ARK_MODEL",
    "volcengine",
    "ark_runtime",
)

ALLOWED_IMPORTS = {"local_tracing"}

#: 本模块只允许用到本地追踪模块的**只读公开面**。
UPSTREAM_ATTRIBUTES = {
    "REDACTION_QUOTE",
    "REDACTION_REASONING",
    "REDACTION_SECRET",
    "REDACTION_SESSION",
    "VALID_CATEGORIES",
    "VALID_COST_KINDS",
    "VALID_KINDS",
    "VALID_STATUSES",
    "VALID_WAIT_KINDS",
    "normalize_usage",
    "redact_detail",
}

#: 本地追踪模块上任何**写入 / 状态**入口；本模块一律不得引用。
FORBIDDEN_UPSTREAM_ATTRIBUTES = (
    "record_span",
    "record_model_attempt",
    "bind_store",
    "bind_diagnostics",
    "append",
    "delete_scope_data",
    "retry_scope",
    "resolve_cost",
    "trace_product",
    "read_span",
)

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

SECRET_VALUE = "langfuse-dedicated-secret-value"

SCOPE_ID = "scope-langfuse-01"
TRACE_ID = "trc-0123456789abcdef"
SPAN_ID = "spn-fedcba9876543210"
PRODUCT_ID = "prd-0001"

DEFAULT_EXTERNAL_REF = "ext-0001"

#: 六类禁止外发的内容；这些字面量一个都不许出现在替身收到的载荷里。
DIRTY_DETAIL: dict[str, Any] = {
    "quote": "供应商原始报价 550 g，含税",
    "raw_quotes": ["550 g", "600 g"],
    "image_url": "https://cdn.example.invalid/a.png",
    "image_bytes": "iVBORw0KGgoAAAANSUhEUg==",
    "supplier_name": "ACME 工厂",
    "purchase_price": "12.50",
    "secret": "sk-abcdefghijklmnop",
    "api_key": "key-abcdefghijkl",
    "session_token": "sess-abcdefghijkl",
    "cookie": "sid=abcdefghijkl",
    "hidden_reasoning": "先想一下再答",
    "reasoning_content": "内部推理草稿",
    "reason": "正常诊断",
    "count": 3,
}

#: 允许随诊断摘要离开的明细键只有这两个（其余全部剔除）。
EXPECTED_KEPT_DETAIL = {"reason": "正常诊断", "count": 3}

FORBIDDEN_LITERALS = (
    "供应商原始报价",
    "550 g",
    "cdn.example.invalid",
    "iVBORw0KGgo",
    "ACME",
    "12.50",
    "sk-abcdefghijklmnop",
    "key-abcdefghijkl",
    "sess-abcdefghijkl",
    "sid=abcdefghijkl",
    "先想一下再答",
    "内部推理草稿",
)

INTERNAL_IDENTIFIER_LITERALS = (
    SCOPE_ID,
    TRACE_ID,
    SPAN_ID,
    PRODUCT_ID,
    "spn-parent0001",
    "bat-01",
    "tsk-01",
    "thr-01",
    "req-01",
)


def _module_source() -> str:
    return MODULE_PATH.read_text(encoding="utf-8")


def _raw_span(**overrides: Any) -> dict[str, Any]:
    """一条形状与本地追踪跨度一致、但**未经任何脱敏**的跨度。"""
    span: dict[str, Any] = {
        "scope_id": SCOPE_ID,
        "trace_id": TRACE_ID,
        "span_id": SPAN_ID,
        "parent_span_id": "spn-parent0001",
        "kind": "model",
        "name": "understanding_workflow",
        "status": "SUCCEEDED",
        "product_id": PRODUCT_ID,
        "batch_id": "bat-01",
        "task_id": "tsk-01",
        "thread_id": "thr-01",
        "request_id": "req-01",
        "input_generation": 2,
        "input_version": "v3",
        "attempt": 1,
        "wait_kind": "processing",
        "started_at": "2026-01-01T00:00:00Z",
        "ended_at": "2026-01-01T00:00:02Z",
        "duration_ms": 2000,
        "error_code": None,
        "error_category": None,
        "retryable": False,
        "model": "model-x",
        "model_version": "1",
        "template_digest": "tpl-abc",
        "schema_digest": "sch-abc",
        "usage": {
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "cached_tokens": 0,
            "total_tokens": 15,
        },
        "cost": {"kind": "replay", "known": False, "amount": None},
        "detail": dict(DIRTY_DETAIL),
        "redaction": {},
        "created_at": "2026-01-01T00:00:02Z",
    }
    span.update(overrides)
    return span


def _payload(request: langfuse_tracing.TraceRequest) -> dict[str, Any]:
    return {
        item.name: getattr(request, item.name)
        for item in langfuse_tracing.TraceRequest.__dataclass_fields__.values()
    }


def _blob(request: langfuse_tracing.TraceRequest) -> str:
    return json.dumps(_payload(request), ensure_ascii=False, sort_keys=True)


# --- 接收替身 -----------------------------------------------------------


class ReceiverDouble:
    """进程内的外部追踪接收替身；只记录收到的载荷并按预设模式回包。"""

    client_kind = "receiver_double"

    def __init__(self, mode: str = "accept", response: Any = None) -> None:
        self.mode = mode
        self.response = response
        self.calls: list[langfuse_tracing.TraceRequest] = []

    def publish(self, request: langfuse_tracing.TraceRequest) -> Any:
        self.calls.append(request)
        if self.mode == "timeout":
            raise langfuse_tracing.PublishTimeout("替身：约定时间内没有返回")
        if self.mode == "disconnect":
            raise ConnectionError("替身：连接中断")
        if self.mode == "unavailable":
            raise RuntimeError("替身：服务不可用")
        if self.mode == "missing":
            return None
        if self.mode == "fixed":
            return self.response
        return {
            "accepted": True,
            "external_ref": DEFAULT_EXTERNAL_REF,
            "receipt_version": "receipt-v1",
        }

    @property
    def blobs(self) -> list[str]:
        return [_blob(call) for call in self.calls]


# --- 夹具 ---------------------------------------------------------------


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """每个用例都从「关闭 + 未授权 + 无凭据 + 无白名单 + 无客户端 + 未登记范围」开始。"""
    for name in (
        langfuse_tracing.ENABLED_ENV,
        langfuse_tracing.OUTBOUND_ENV,
        langfuse_tracing.CREDENTIAL_ENV,
        langfuse_tracing.SCOPE_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    langfuse_tracing.bind_client(None)
    langfuse_tracing.grant_authorization(())


@pytest.fixture
def authorized(monkeypatch: pytest.MonkeyPatch) -> None:
    """打开全部闸门并登记范围；调用级白名单仍由用例显式给出。"""
    monkeypatch.setenv(langfuse_tracing.ENABLED_ENV, "1")
    monkeypatch.setenv(langfuse_tracing.OUTBOUND_ENV, "true")
    monkeypatch.setenv(langfuse_tracing.CREDENTIAL_ENV, SECRET_VALUE)
    monkeypatch.setenv(langfuse_tracing.SCOPE_ENV, SCOPE_ID)
    langfuse_tracing.grant_authorization([SCOPE_ID])


_NO_SPAN = object()


def _run(
    double: ReceiverDouble | None = None,
    *,
    span: Any = _NO_SPAN,
    allowed: Any = None,
    **kwargs: Any,
) -> dict[str, Any]:
    return langfuse_tracing.publish_span(
        _raw_span() if span is _NO_SPAN else span,
        client=double,
        outbound_allowed_scopes=allowed if allowed is not None else [SCOPE_ID],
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
    # 每一处 ark 命中都必须是「不复用方舟凭据」的显式声明，不是子串误命中。
    hits = [line.strip() for line in source.splitlines() if "ark" in line]
    assert hits == [
        '"ark_credentials_reused": False,',
        '"ark_credentials_not_reused": True,',
    ]


def test_module_imports_only_the_local_tracing_module() -> None:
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


def test_module_only_calls_the_public_read_surface_of_local_tracing() -> None:
    tree = ast.parse(_module_source())
    used: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id == "local_tracing":
                used.add(node.attr)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in FORBIDDEN_CALL_NAMES, node.func.id
    assert used == UPSTREAM_ATTRIBUTES, sorted(used ^ UPSTREAM_ATTRIBUTES)
    # 只用到公开面：没有任何下划线开头的属性。
    assert all(not name.startswith("_") for name in used)
    # 更没有触碰本地追踪的写入 / 状态入口。
    for name in FORBIDDEN_UPSTREAM_ATTRIBUTES:
        assert name not in used, name


def test_module_ships_no_client_implementation() -> None:
    tree = ast.parse(_module_source())
    declaring: list[str] = []
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        for inner in node.body:
            if not isinstance(inner, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if inner.name != "publish":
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
    assert declaring == ["TraceClient"]
    assert langfuse_tracing._BOUND_CLIENT is None
    assert langfuse_tracing.guarantees()["ships_no_client_implementation"] is True
    assert set(langfuse_tracing.TraceRequest.__dataclass_fields__) == {
        "payload_version",
        "capability",
        "scope_ref",
        "trace_ref",
        "span_ref",
        "product_ref",
        "diagnostic",
        "timeout_seconds",
    }


def test_core_application_does_not_import_the_module() -> None:
    tree = ast.parse(MAIN_PATH.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module != "langfuse_tracing"
            for alias in node.names:
                assert alias.name != "langfuse_tracing"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert "langfuse_tracing" not in alias.name
    paths = main.app.openapi()["paths"]
    assert not any("langfuse" in path.lower() for path in paths)


def test_credential_is_checked_for_presence_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(langfuse_tracing.CREDENTIAL_ENV, SECRET_VALUE)
    assert langfuse_tracing.credential_configured() is True
    monkeypatch.setenv(langfuse_tracing.CREDENTIAL_ENV, "   ")
    assert langfuse_tracing.credential_configured() is False
    monkeypatch.delenv(langfuse_tracing.CREDENTIAL_ENV, raising=False)
    assert langfuse_tracing.credential_configured() is False

    # 取值只出现在「判断存在性」这一个函数里，任何别的函数都拿不到它。
    tree = ast.parse(_module_source())
    readers: set[str] = set()
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        for inner in ast.walk(node):
            if isinstance(inner, ast.Name) and inner.id == "CREDENTIAL_ENV":
                readers.add(node.name)
            if isinstance(inner, ast.Attribute) and inner.attr == "CREDENTIAL_ENV":
                readers.add(node.name)
    assert readers == {"credential_configured", "readiness"}
    assert "return os.environ" not in inspect.getsource(langfuse_tracing.credential_configured)
    # 只判存在性：不读取、不回显取值。
    assert langfuse_tracing.readiness()["credential_env"] == langfuse_tracing.CREDENTIAL_ENV
    assert SECRET_VALUE not in json.dumps(langfuse_tracing.readiness(), ensure_ascii=False)


def test_secret_value_never_appears_in_any_output(authorized: None) -> None:
    double = ReceiverDouble()
    result = _run(double)
    assert result["delivered"] is True
    assert SECRET_VALUE not in json.dumps(result, ensure_ascii=False)
    assert SECRET_VALUE not in json.dumps(double.blobs, ensure_ascii=False)
    assert SECRET_VALUE not in json.dumps(
        langfuse_tracing.outbound_catalogue(), ensure_ascii=False
    )


# --- 常量与保证 ---------------------------------------------------------


def test_degradation_codes_are_unique_and_all_documented() -> None:
    codes = [
        value
        for name, value in vars(langfuse_tracing).items()
        if name.isupper()
        and isinstance(value, str)
        and value.isupper()
        and value in langfuse_tracing.DEGRADATION_MESSAGES
    ]
    assert sorted(set(codes)) == sorted(langfuse_tracing.DEGRADATION_MESSAGES)
    assert len(codes) == len(set(codes))
    for message in langfuse_tracing.DEGRADATION_MESSAGES.values():
        assert message


def test_guarantees_pin_the_boundaries() -> None:
    guarantees = langfuse_tracing.guarantees()
    true_keys = {
        "disabled_by_default",
        "outbound_not_authorized_by_default",
        "scope_allowlists_empty_by_default",
        "authorization_is_revocable_at_runtime",
        "revocation_stops_every_send",
        "revocation_clears_granted_scopes",
        "revocation_overrides_environment_and_caller",
        "ships_no_client_implementation",
        "module_performs_no_external_call",
        "no_business_module_imported",
        "no_database_engine",
        "no_business_store_writes",
        "no_file_writes",
        "ark_credentials_not_reused",
        "credential_value_never_read",
        "only_allowlisted_scopes_may_leave",
        "forbidden_categories_are_structurally_excluded",
        "redaction_happens_before_dispatch",
        "outbound_payload_is_verified_before_dispatch",
        "identifiers_are_digested",
        "no_raw_text_in_outbound_payload",
        "no_images_in_outbound_payload",
        "no_purchase_materials_in_outbound_payload",
        "no_secrets_in_outbound_payload",
        "no_sessions_in_outbound_payload",
        "no_hidden_reasoning_in_outbound_payload",
        "no_internal_identifiers_in_outbound_payload",
        "annotations_never_enter_outbound_payload",
        "degradation_never_raises",
        "degradation_reason_is_always_reported",
        "failure_never_changes_business_records",
        "failure_never_changes_retry_budget",
        "failure_never_changes_workflow_decisions",
        "local_tracing_is_never_affected",
        "local_tracing_is_read_only_here",
        "stand_in_result_is_never_reported_as_real_delivery",
        "upstream_tracing_module_unmodified",
    }
    false_keys = {
        "real_service_called",
        "external_trace_link_measured",
        "may_change_price",
        "may_confirm_facts",
        "may_approve",
        "may_export",
        "may_download",
        "may_publish",
    }
    assert set(guarantees) == true_keys | false_keys
    for name in true_keys:
        assert guarantees[name] is True, name
    for name in false_keys:
        assert guarantees[name] is False, name


def test_self_made_constants_match_upstream() -> None:
    assert langfuse_tracing.UPSTREAM_CATEGORY_BY_NAME == {
        langfuse_tracing.CATEGORY_SECRETS: local_tracing.REDACTION_SECRET,
        langfuse_tracing.CATEGORY_SESSIONS: local_tracing.REDACTION_SESSION,
        langfuse_tracing.CATEGORY_RAW_TEXT: local_tracing.REDACTION_QUOTE,
        langfuse_tracing.CATEGORY_REASONING: local_tracing.REDACTION_REASONING,
    }
    for name in langfuse_tracing.UPSTREAM_CATEGORY_BY_NAME.values():
        assert name in local_tracing.REDACTION_CATEGORIES
    assert langfuse_tracing.CATEGORY_LABELS.keys() >= set(langfuse_tracing.ALL_DROP_REASONS)
    assert langfuse_tracing.FORBIDDEN_CATEGORIES == (
        "raw_text",
        "images",
        "purchase_materials",
        "secrets",
        "sessions",
        "hidden_reasoning",
    )
    assert len(langfuse_tracing.FORBIDDEN_CATEGORIES) == 6
    assert langfuse_tracing.PROVIDER == "langfuse"
    assert langfuse_tracing.CAPABILITY == "langfuse_tracing"


def test_allowed_detail_keys_never_collide_with_forbidden_keys() -> None:
    for key in langfuse_tracing.ALLOWED_DETAIL_KEYS:
        assert langfuse_tracing.forbidden_category_of_key(key) is None, key
    assert langfuse_tracing.ALLOWED_DETAIL_KEYS.isdisjoint(
        set().union(*langfuse_tracing.FORBIDDEN_KEYS_BY_CATEGORY.values())
    )


def test_outbound_catalogue_is_exportable_and_complete() -> None:
    catalogue = langfuse_tracing.outbound_catalogue()
    assert catalogue["capability"] == langfuse_tracing.CAPABILITY
    assert catalogue["payload_version"] == langfuse_tracing.PAYLOAD_VERSION
    assert catalogue["identifiers_are_digested"] is True
    assert catalogue["redaction_happens_before_dispatch"] is True
    assert catalogue["forbidden_categories"] == langfuse_tracing.FORBIDDEN_CATEGORIES
    assert set(catalogue["forbidden_category_labels"]) == set(
        langfuse_tracing.FORBIDDEN_CATEGORIES + langfuse_tracing.EXTRA_GATES
    )
    # 清单必须能直接导出给维护者看：可 JSON 序列化，且列明允许与禁止两侧。
    dumped = json.dumps(catalogue, ensure_ascii=False, sort_keys=True)
    assert "raw_text" in dumped and "images" in dumped
    assert catalogue["allowed_detail_keys"] == tuple(
        sorted(langfuse_tracing.ALLOWED_DETAIL_KEYS)
    )
    assert catalogue["diagnostic_fields"] == langfuse_tracing.DIAGNOSTIC_FIELDS
    assert catalogue["digested_identifiers"] == langfuse_tracing.DIGESTED_IDENTIFIERS
    assert catalogue["request_fields"] == tuple(
        langfuse_tracing.TraceRequest.__dataclass_fields__
    )
    assert catalogue["authorization"] == langfuse_tracing.authorization_state()


# --- 闸门 ---------------------------------------------------------------


def test_everything_is_off_by_default() -> None:
    assert langfuse_tracing.service_enabled() is False
    assert langfuse_tracing.outbound_authorized() is False
    assert langfuse_tracing.credential_configured() is False
    assert langfuse_tracing.authorization_revoked() is False
    state = langfuse_tracing.authorization_state()
    assert state["granted_scopes"] == []
    assert state["env_allowed_scopes"] == []
    assert langfuse_tracing.readiness()["blockers"] == [
        langfuse_tracing.SERVICE_DISABLED,
        langfuse_tracing.OUTBOUND_NOT_AUTHORIZED,
        langfuse_tracing.CREDENTIAL_NOT_CONFIGURED,
        langfuse_tracing.CLIENT_UNAVAILABLE,
    ]
    assert langfuse_tracing.readiness()["ready"] is False


def test_switch_values_are_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    for value in ("1", "true", "TRUE", "yes", "on"):
        monkeypatch.setenv(langfuse_tracing.ENABLED_ENV, value)
        assert langfuse_tracing.service_enabled() is True, value
    for value in ("0", "false", "no", "off", "", "  ", "enabled", "2"):
        monkeypatch.setenv(langfuse_tracing.ENABLED_ENV, value)
        assert langfuse_tracing.service_enabled() is False, value


def test_readiness_never_claims_permission_price_or_availability(authorized: None) -> None:
    readiness = langfuse_tracing.readiness(ReceiverDouble())
    assert readiness["ready"] is True
    assert readiness["blockers"] == []
    assert readiness["permission_verified"] == "untested"
    assert readiness["pricing"] == "unknown"
    assert readiness["service_availability"] == "untested"
    assert readiness["ark_credentials_reused"] is False
    assert readiness["credential_configured"] is True


def test_each_gate_alone_blocks_every_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    """三道环境闸门与两层白名单：缺任何一道都不发起调用（替身零调用可证）。"""
    gates = (
        (langfuse_tracing.ENABLED_ENV, langfuse_tracing.SERVICE_DISABLED),
        (langfuse_tracing.OUTBOUND_ENV, langfuse_tracing.OUTBOUND_NOT_AUTHORIZED),
        (langfuse_tracing.CREDENTIAL_ENV, langfuse_tracing.CREDENTIAL_NOT_CONFIGURED),
        (langfuse_tracing.SCOPE_ENV, langfuse_tracing.SCOPE_NOT_ALLOWLISTED),
    )
    for name, expected in gates:
        monkeypatch.setenv(langfuse_tracing.ENABLED_ENV, "1")
        monkeypatch.setenv(langfuse_tracing.OUTBOUND_ENV, "true")
        monkeypatch.setenv(langfuse_tracing.CREDENTIAL_ENV, SECRET_VALUE)
        monkeypatch.setenv(langfuse_tracing.SCOPE_ENV, SCOPE_ID)
        langfuse_tracing.grant_authorization([SCOPE_ID])
        monkeypatch.delenv(name, raising=False)
        double = ReceiverDouble()
        result = _run(double)
        assert result["reason"] == expected, name
        assert result["dispatched"] is False
        assert result["delivered"] is False
        assert result["degraded"] is True
        assert double.calls == [], name


def test_missing_client_blocks_every_dispatch(authorized: None) -> None:
    result = langfuse_tracing.publish_span(
        _raw_span(), client=None, outbound_allowed_scopes=[SCOPE_ID]
    )
    assert result["reason"] == langfuse_tracing.CLIENT_UNAVAILABLE
    assert result["dispatched"] is False


def test_bound_client_is_used_when_no_client_is_passed(authorized: None) -> None:
    double = ReceiverDouble()
    langfuse_tracing.bind_client(double)
    result = langfuse_tracing.publish_span(
        _raw_span(), outbound_allowed_scopes=[SCOPE_ID]
    )
    assert result["delivered"] is True
    assert len(double.calls) == 1


def test_empty_allowlists_send_nothing(authorized: None) -> None:
    double = ReceiverDouble()
    result = _run(double, allowed=[])
    assert result["reason"] == langfuse_tracing.SCOPE_NOT_ALLOWLISTED
    assert double.calls == []


def test_scope_must_be_in_all_three_allowlists(
    monkeypatch: pytest.MonkeyPatch, authorized: None
) -> None:
    # 环境级有、调用级有、但运行期未登记。
    langfuse_tracing.grant_authorization(())
    double = ReceiverDouble()
    result = _run(double)
    assert result["reason"] == langfuse_tracing.SCOPE_NOT_ALLOWLISTED
    assert double.calls == []

    # 运行期登记了、环境级没有。
    monkeypatch.delenv(langfuse_tracing.SCOPE_ENV, raising=False)
    langfuse_tracing.grant_authorization([SCOPE_ID])
    double = ReceiverDouble()
    result = _run(double)
    assert result["reason"] == langfuse_tracing.SCOPE_NOT_ALLOWLISTED
    assert double.calls == []

    # 环境级与运行期都有、调用级没有。
    monkeypatch.setenv(langfuse_tracing.SCOPE_ENV, SCOPE_ID)
    double = ReceiverDouble()
    result = _run(double, allowed=["scope-other"])
    assert result["reason"] == langfuse_tracing.SCOPE_NOT_ALLOWLISTED
    assert double.calls == []

    # 三层齐了才发送。
    double = ReceiverDouble()
    result = _run(double)
    assert result["delivered"] is True
    assert len(double.calls) == 1


def test_env_scope_allowlist_is_parsed_leniently(
    monkeypatch: pytest.MonkeyPatch, authorized: None
) -> None:
    monkeypatch.setenv(
        langfuse_tracing.SCOPE_ENV, f"  , {SCOPE_ID} , {SCOPE_ID} , "
    )
    assert langfuse_tracing.authorization_state()["env_allowed_scopes"] == [SCOPE_ID]
    double = ReceiverDouble()
    assert _run(double)["delivered"] is True


def test_disabled_run_sends_nothing_and_keeps_the_local_span_untouched() -> None:
    span = _raw_span()
    before = json.dumps(span, ensure_ascii=False, sort_keys=True)
    double = ReceiverDouble()
    result = _run(double, span=span)
    assert result["reason"] == langfuse_tracing.SERVICE_DISABLED
    assert result["message"]
    assert double.calls == []
    assert json.dumps(span, ensure_ascii=False, sort_keys=True) == before
    assert result["local_tracing_untouched"] is True


# --- 撤销 ---------------------------------------------------------------


def test_revocation_stops_every_send(authorized: None) -> None:
    state = langfuse_tracing.revoke_authorization()
    assert state["revoked"] is True
    assert state["granted_scopes"] == []
    assert state["outbound_authorized"] is False
    double = ReceiverDouble()
    result = _run(double)
    assert result["reason"] == langfuse_tracing.AUTHORIZATION_REVOKED
    assert result["dispatched"] is False
    assert double.calls == []


def test_revocation_overrides_environment_and_caller(authorized: None) -> None:
    langfuse_tracing.revoke_authorization()
    # 环境变量仍然开着、调用方仍然显式声明授权 —— 撤销一律优先。
    assert langfuse_tracing.outbound_authorized(True) is False
    assert langfuse_tracing.outbound_authorized() is False
    assert langfuse_tracing.authorization_revoked() is True
    double = ReceiverDouble()
    result = _run(double, allowed=[SCOPE_ID])
    assert result["reason"] == langfuse_tracing.AUTHORIZATION_REVOKED
    assert double.calls == []
    assert langfuse_tracing.readiness(ReceiverDouble())["blockers"] == [
        langfuse_tracing.AUTHORIZATION_REVOKED
    ]


def test_revocation_clears_granted_scopes(authorized: None) -> None:
    assert langfuse_tracing.authorization_state()["granted_scopes"] == [SCOPE_ID]
    langfuse_tracing.revoke_authorization()
    state = langfuse_tracing.authorization_state()
    assert state["granted_scopes"] == []
    # 环境级白名单是配置、不是授权；撤销不动它，但也不再放行。
    assert state["env_allowed_scopes"] == [SCOPE_ID]
    # 撤销后即使重新登记同一个范围也必须先解除撤销，否则仍然零发送。
    langfuse_tracing.grant_authorization([SCOPE_ID])
    assert langfuse_tracing.authorization_revoked() is False
    double = ReceiverDouble()
    assert _run(double)["delivered"] is True


def test_grant_after_revocation_only_restores_named_scopes(authorized: None) -> None:
    langfuse_tracing.revoke_authorization()
    langfuse_tracing.grant_authorization(["scope-other"])
    double = ReceiverDouble()
    result = _run(double, allowed=[SCOPE_ID, "scope-other"])
    assert result["reason"] == langfuse_tracing.SCOPE_NOT_ALLOWLISTED
    assert double.calls == []


def test_revocation_is_reported_before_any_client_lookup(authorized: None) -> None:
    langfuse_tracing.revoke_authorization()
    result = langfuse_tracing.publish_span(
        _raw_span(), client=None, outbound_allowed_scopes=[SCOPE_ID]
    )
    assert result["reason"] == langfuse_tracing.AUTHORIZATION_REVOKED
    assert result["evidence"]["client_injected"] is False


# --- 脱敏与外发载荷 -----------------------------------------------------


def test_six_forbidden_categories_never_reach_the_outbound_payload(authorized: None) -> None:
    double = ReceiverDouble()
    result = _run(double)
    assert result["delivered"] is True
    assert len(double.calls) == 1
    blob = double.blobs[0]
    for literal in FORBIDDEN_LITERALS:
        assert literal not in blob, literal
    kept = double.calls[0].diagnostic["detail"]
    assert kept == EXPECTED_KEPT_DETAIL


def test_local_tracing_redaction_is_reused_before_dispatch(authorized: None) -> None:
    """上游五类脱敏先跑一遍；被它剔除的键在结果里按上游类别计数。"""
    double = ReceiverDouble()
    result = _run(double)
    assert result["redaction"][local_tracing.REDACTION_QUOTE] >= 1
    assert result["redaction"][local_tracing.REDACTION_SECRET] >= 1
    assert result["redaction"][local_tracing.REDACTION_SESSION] >= 1
    assert result["redaction"][local_tracing.REDACTION_REASONING] >= 1
    assert set(result["redaction"]) == set(local_tracing.REDACTION_CATEGORIES)


def test_module_gate_adds_image_and_purchase_exclusion(authorized: None) -> None:
    """上游不认得图片与采购资料；本模块自己的闸门把它们挡在出站之前。"""
    double = ReceiverDouble()
    result = _run(double)
    assert result["dropped"][langfuse_tracing.CATEGORY_IMAGES] >= 1
    assert result["dropped"][langfuse_tracing.CATEGORY_PURCHASE] >= 1
    assert set(result["dropped"]) == set(langfuse_tracing.ALL_DROP_REASONS)


def test_detail_key_allowlist_drops_everything_else(authorized: None) -> None:
    double = ReceiverDouble()
    result = _run(double, span=_raw_span(detail={"reason": "ok", "whatever": 1, "note": "n"}))
    assert result["delivered"] is True
    assert double.calls[0].diagnostic["detail"] == {"reason": "ok", "note": "n"}
    assert result["dropped"][langfuse_tracing.DROPPED_NOT_ALLOWLISTED] == 1


def test_business_identifiers_leave_only_as_digest_tokens(authorized: None) -> None:
    double = ReceiverDouble()
    result = _run(double)
    request = double.calls[0]
    for name in ("scope_ref", "trace_ref", "span_ref", "product_ref"):
        value = getattr(request, name)
        assert value.startswith(langfuse_tracing.DIGEST_PREFIX)
        assert len(value) == len(langfuse_tracing.DIGEST_PREFIX) + langfuse_tracing.DIGEST_CHARS
    blob = double.blobs[0]
    for literal in INTERNAL_IDENTIFIER_LITERALS:
        assert literal not in blob, literal
    assert result["correlation"]["scope_ref"] == request.scope_ref


def test_digest_token_is_stable_and_hides_the_original() -> None:
    first = langfuse_tracing.digest_token(SCOPE_ID)
    assert first == langfuse_tracing.digest_token(SCOPE_ID)
    assert first != langfuse_tracing.digest_token(TRACE_ID)
    assert SCOPE_ID not in first
    assert langfuse_tracing.digest_token(None).startswith(langfuse_tracing.DIGEST_PREFIX)


def test_outbound_payload_carries_no_annotations_or_business_records(authorized: None) -> None:
    double = ReceiverDouble()
    _run(double)
    request = double.calls[0]
    payload = _payload(request)
    assert set(payload) == set(langfuse_tracing.TraceRequest.__dataclass_fields__)
    assert set(request.diagnostic) == set(langfuse_tracing.DIAGNOSTIC_FIELDS)
    # 本地跨度里不外发的字段一个都没进来。
    for name in langfuse_tracing.DROPPED_SOURCE_FIELDS:
        assert name not in payload
        assert name not in request.diagnostic
    assert "retryable" not in _blob(request)
    assert "v3" not in _blob(request)  # input_version 不外发


def test_cost_amounts_never_leave(authorized: None) -> None:
    double = ReceiverDouble()
    _run(double, span=_raw_span(cost={"kind": "actual", "known": True, "amount": "12.500000"}))
    assert "12.500000" not in double.blobs[0]
    assert double.calls[0].diagnostic["cost_known"] is True
    assert double.calls[0].diagnostic["cost_kind"] == "actual"


def test_forbidden_value_in_diagnostic_is_refused_before_dispatch(authorized: None) -> None:
    """越界必须在发起任何调用之前被拒绝；替身零调用可证。"""
    span = _raw_span(name="见 https://cdn.example.invalid/x.png")
    double = ReceiverDouble()
    result = _run(double, span=span)
    assert result["reason"] == langfuse_tracing.PAYLOAD_REJECTED
    assert result["dispatched"] is False
    assert double.calls == []


def test_internal_identifier_in_diagnostic_is_refused_before_dispatch(authorized: None) -> None:
    span = _raw_span(error_code="REPLAY_MISS spn-deadbeef0001")
    double = ReceiverDouble()
    result = _run(double, span=span)
    assert result["reason"] == langfuse_tracing.PAYLOAD_REJECTED
    assert double.calls == []


def test_payload_verification_covers_the_whole_request(authorized: None) -> None:
    """最后一轮校验覆盖整个载荷，不只是明细。"""
    for field, value in (
        ("model", "sk-abcdefghijklmnop"),
        ("model_version", "bearer abcdefghijklmnop"),
        ("template_digest", "data:image/png;base64,AAAA"),
    ):
        double = ReceiverDouble()
        result = _run(double, span=_raw_span(**{field: value}))
        assert result["reason"] == langfuse_tracing.PAYLOAD_REJECTED, field
        assert double.calls == [], field


def test_build_outbound_request_is_read_only_and_never_dispatches(authorized: None) -> None:
    span = _raw_span()
    before = json.dumps(span, ensure_ascii=False, sort_keys=True)
    request, dropped, redaction = langfuse_tracing.build_outbound_request(span)
    assert isinstance(request, langfuse_tracing.TraceRequest)
    assert set(dropped) == set(langfuse_tracing.ALL_DROP_REASONS)
    assert set(redaction) == set(local_tracing.REDACTION_CATEGORIES)
    assert json.dumps(span, ensure_ascii=False, sort_keys=True) == before


def test_build_outbound_request_raises_before_any_dispatch() -> None:
    with pytest.raises(langfuse_tracing.PayloadRejected):
        langfuse_tracing.build_outbound_request(_raw_span(name="https://x.invalid/a.png"))


@pytest.mark.parametrize(
    "span",
    [
        None,
        "not-a-span",
        42,
        [],
        {"trace_id": TRACE_ID, "span_id": SPAN_ID},
        {"scope_id": "", "trace_id": TRACE_ID, "span_id": SPAN_ID},
        {"scope_id": SCOPE_ID, "trace_id": "", "span_id": SPAN_ID},
        {"scope_id": SCOPE_ID, "trace_id": TRACE_ID, "span_id": 7},
    ],
)
def test_ineligible_spans_never_dispatch(authorized: None, span: Any) -> None:
    double = ReceiverDouble()
    result = _run(double, span=span)
    assert result["reason"] == langfuse_tracing.SPAN_NOT_ELIGIBLE
    assert result["dispatched"] is False
    assert double.calls == []


def test_forbidden_key_and_value_classification() -> None:
    assert langfuse_tracing.forbidden_category_of_key("Quote") == (
        langfuse_tracing.CATEGORY_RAW_TEXT
    )
    assert langfuse_tracing.forbidden_category_of_key("Image URL") == (
        langfuse_tracing.CATEGORY_IMAGES
    )
    assert langfuse_tracing.forbidden_category_of_key("supplier_name") == (
        langfuse_tracing.CATEGORY_PURCHASE
    )
    assert langfuse_tracing.forbidden_category_of_key("api_key") == (
        langfuse_tracing.CATEGORY_SECRETS
    )
    assert langfuse_tracing.forbidden_category_of_key("session_token") == (
        langfuse_tracing.CATEGORY_SESSIONS
    )
    assert langfuse_tracing.forbidden_category_of_key("chain_of_thought") == (
        langfuse_tracing.CATEGORY_REASONING
    )
    # 整键匹配，不做子串匹配：这些键必须放行。
    for key in ("total_tokens", "prompt_tokens", "reason", "count", "usage", "detail"):
        assert langfuse_tracing.forbidden_category_of_key(key) is None, key
    assert langfuse_tracing.forbidden_category_of_key(7) is None
    assert langfuse_tracing.forbidden_category_of_value("data:image/png;base64,AA") == (
        langfuse_tracing.CATEGORY_IMAGES
    )
    assert langfuse_tracing.forbidden_category_of_value("spn-deadbeef0001") == (
        langfuse_tracing.CATEGORY_INTERNAL_IDENTIFIER
    )
    assert langfuse_tracing.forbidden_category_of_value("正常诊断") is None
    assert langfuse_tracing.forbidden_category_of_value(7) is None


def test_oversize_and_unknown_detail_shapes_are_handled(authorized: None) -> None:
    double = ReceiverDouble()
    result = _run(double, span=_raw_span(detail={"reason": "x" * 500, "count": 1}))
    assert result["delivered"] is True
    assert result["redaction"][local_tracing.REDACTION_OVERSIZE] == 1
    assert double.calls[0].diagnostic["detail"]["reason"] == local_tracing.REDACTED_MARK

    double = ReceiverDouble()
    result = _run(double, span=_raw_span(detail="不是映射"))
    assert result["delivered"] is True
    assert double.calls[0].diagnostic["detail"] == {}


def test_enums_outside_the_upstream_sets_are_dropped(authorized: None) -> None:
    double = ReceiverDouble()
    result = _run(
        double,
        span=_raw_span(kind="not-a-kind", status="NOT_A_STATUS", error_category="nope"),
    )
    assert result["delivered"] is True
    diagnostic = double.calls[0].diagnostic
    assert diagnostic["kind"] is None
    assert diagnostic["status"] is None
    assert diagnostic["error_category"] is None


# --- 降级 ---------------------------------------------------------------


def test_timeout_degrades_with_a_reason(authorized: None) -> None:
    double = ReceiverDouble(mode="timeout")
    result = _run(double)
    assert result["reason"] == langfuse_tracing.PUBLISH_TIMEOUT
    assert result["dispatched"] is True
    assert result["delivered"] is False
    assert result["degraded"] is True
    assert result["message"] == langfuse_tracing.DEGRADATION_MESSAGES[
        langfuse_tracing.PUBLISH_TIMEOUT
    ]
    assert len(double.calls) == 1


def test_disconnect_degrades_with_a_reason(authorized: None) -> None:
    double = ReceiverDouble(mode="disconnect")
    result = _run(double)
    assert result["reason"] == langfuse_tracing.PUBLISH_DISCONNECTED
    assert result["degraded"] is True
    assert len(double.calls) == 1


def test_unavailable_service_degrades_without_leaking_upstream_detail(authorized: None) -> None:
    double = ReceiverDouble(mode="unavailable")
    result = _run(double)
    assert result["reason"] == langfuse_tracing.PUBLISH_UNAVAILABLE
    dumped = json.dumps(result, ensure_ascii=False)
    # 替身抛出的异常文本不得泄进结果里；只有本模块自己的降级说明可以出现。
    assert "替身：服务不可用" not in dumped
    assert "RuntimeError" not in dumped


def test_missing_result_degrades(authorized: None) -> None:
    double = ReceiverDouble(mode="missing")
    result = _run(double)
    assert result["reason"] == langfuse_tracing.RESULT_MISSING
    assert result["degraded"] is True


@pytest.mark.parametrize(
    ("response", "code"),
    [
        ({"accepted": True, "external_ref": DEFAULT_EXTERNAL_REF, "junk": 1},
         langfuse_tracing.RESULT_OUT_OF_SCOPE),
        ({"accepted": "yes", "external_ref": DEFAULT_EXTERNAL_REF},
         langfuse_tracing.RESULT_INVALID),
        ({"accepted": True}, langfuse_tracing.RESULT_INVALID),
        ({"accepted": True, "external_ref": "   "}, langfuse_tracing.RESULT_INVALID),
        ({"accepted": True, "external_ref": 7}, langfuse_tracing.RESULT_INVALID),
        ({"accepted": True, "external_ref": "x" * 500},
         langfuse_tracing.RESULT_OUT_OF_SCOPE),
        ({"accepted": True, "external_ref": "spn-deadbeef0001"},
         langfuse_tracing.RESULT_OUT_OF_SCOPE),
        ({"accepted": True, "external_ref": "https://x.invalid/a"},
         langfuse_tracing.RESULT_OUT_OF_SCOPE),
        ({"accepted": True, "external_ref": DEFAULT_EXTERNAL_REF, "receipt_version": 7},
         langfuse_tracing.RESULT_INVALID),
        ({"accepted": False, "external_ref": DEFAULT_EXTERNAL_REF},
         langfuse_tracing.EXTERNAL_REJECTED),
        ([], langfuse_tracing.RESULT_INVALID),
        ("ok", langfuse_tracing.RESULT_INVALID),
    ],
)
def test_illegal_results_are_refused(
    authorized: None, response: Any, code: str
) -> None:
    double = ReceiverDouble(mode="fixed", response=response)
    result = _run(double)
    assert result["reason"] == code
    assert result["delivered"] is False
    assert result["degraded"] is True
    assert "external_ref" not in result["correlation"]


def test_validated_result_accepts_a_minimal_valid_receipt(authorized: None) -> None:
    double = ReceiverDouble(mode="fixed", response={"accepted": True, "external_ref": "ext-9"})
    result = _run(double)
    assert result["reason"] is None
    assert result["delivered"] is True
    assert result["correlation"]["external_ref"] == "ext-9"
    assert result["correlation"]["receipt_version"] is None


def test_publish_span_never_raises_for_ordinary_failures(authorized: None) -> None:
    """普通故障一律降级成结构化结果，绝不抛回业务路径。"""
    for double in (
        ReceiverDouble(mode="timeout"),
        ReceiverDouble(mode="disconnect"),
        ReceiverDouble(mode="unavailable"),
        ReceiverDouble(mode="missing"),
    ):
        assert _run(double)["degraded"] is True

    class Exploding:
        client_kind = "exploding"

        def publish(self, request: Any) -> Any:
            raise BaseException("替身：连异常类型都不在预期内")

    # 只有 BaseException（进程级中断）故意不吞：它不属于「外部服务故障」。
    with pytest.raises(BaseException):
        _run(Exploding())


def test_default_allowlists_send_nothing(authorized: None) -> None:
    """不传调用级白名单 = 一个都不发。"""
    double = ReceiverDouble()
    result = langfuse_tracing.publish_span(_raw_span(), client=double)
    assert result["reason"] == langfuse_tracing.SCOPE_NOT_ALLOWLISTED
    assert result["dispatched"] is False
    assert double.calls == []


def test_no_forbidden_key_survives_anywhere_in_the_payload(authorized: None) -> None:
    double = ReceiverDouble()
    _run(double)
    payload = _payload(double.calls[0])

    def keys_of(node: Any) -> list[str]:
        found: list[str] = []
        if isinstance(node, dict):
            for key, value in node.items():
                found.append(str(key))
                found.extend(keys_of(value))
        elif isinstance(node, list):
            for item in node:
                found.extend(keys_of(item))
        return found

    for key in keys_of(payload):
        assert langfuse_tracing.forbidden_category_of_key(key) is None, key


def test_request_validation_never_sends(authorized: None) -> None:
    for allowed in ("scope-a", {"scope-a": 1}, [1], [""], ["x" * 500]):
        double = ReceiverDouble()
        result = _run(double, allowed=allowed)
        assert result["reason"] == langfuse_tracing.REQUEST_INVALID, allowed
        assert double.calls == []

    for seconds in (0, -1, 31, float("nan"), float("inf"), "5", True, None):
        double = ReceiverDouble()
        result = _run(double, timeout_seconds=seconds)
        assert result["reason"] == langfuse_tracing.REQUEST_INVALID, seconds
        assert double.calls == []


def test_timeout_bounds_are_accepted(authorized: None) -> None:
    for seconds in (0.001, 5.0, 30.0):
        double = ReceiverDouble()
        assert _run(double, timeout_seconds=seconds)["delivered"] is True
        assert double.calls[0].timeout_seconds == seconds


# --- 故障不改变业务记录、重试预算与工作流决定 ---------------------------


def test_failure_never_changes_the_local_trace_store(authorized: None) -> None:
    store = local_tracing.InMemoryTraceStore()
    recorded = local_tracing.record_span(
        scope_id=SCOPE_ID,
        kind="model",
        name="understanding_workflow",
        status="SUCCEEDED",
        started_at="2026-01-01T00:00:00Z",
        ended_at="2026-01-01T00:00:02Z",
        trace_id=TRACE_ID,
        span_id=SPAN_ID,
        product_id=PRODUCT_ID,
        store=store,
    )
    assert recorded["recorded"] is True
    before_rows = json.dumps(store.list_spans(SCOPE_ID), ensure_ascii=False, sort_keys=True)
    before_writes = list(store.writes)

    for mode in ("timeout", "disconnect", "unavailable", "missing"):
        double = ReceiverDouble(mode=mode)
        result = _run(double, span=store.list_spans(SCOPE_ID)[0])
        assert result["degraded"] is True
        assert result["business_records_unchanged"] is True
        assert result["retry_budget_unchanged"] is True
        assert result["workflow_decision_unchanged"] is True
        assert result["local_tracing_untouched"] is True

    assert json.dumps(store.list_spans(SCOPE_ID), ensure_ascii=False, sort_keys=True) == (
        before_rows
    )
    assert store.writes == before_writes


def test_local_tracing_still_records_during_an_external_failure(authorized: None) -> None:
    """外部服务不可用时，本地追踪照旧完整可用。"""
    store = local_tracing.InMemoryTraceStore()
    double = ReceiverDouble(mode="unavailable")
    result = _run(double)
    assert result["degraded"] is True
    recorded = local_tracing.record_span(
        scope_id=SCOPE_ID,
        kind="review",
        name="evidence_review",
        status="WAITING_HUMAN",
        started_at="2026-01-01T00:00:03Z",
        store=store,
    )
    assert recorded["recorded"] is True
    assert len(store.list_spans(SCOPE_ID)) == 1


def test_human_review_still_completes_during_an_external_failure(authorized: None) -> None:
    """故障期间人工审核照常完成：外部失败既不抛异常也不改审核记录。"""
    store = local_tracing.InMemoryTraceStore()
    reviews: list[str] = []

    def human_review() -> str:
        reviews.append("reviewed")
        local_tracing.record_span(
            scope_id=SCOPE_ID,
            kind="review",
            name="evidence_review",
            status="SUCCEEDED",
            started_at="2026-01-01T00:00:05Z",
            store=store,
        )
        return "reviewed"

    assert human_review() == "reviewed"
    for mode in ("timeout", "disconnect", "unavailable"):
        result = _run(ReceiverDouble(mode=mode))
        assert result["degraded"] is True
        assert human_review() == "reviewed"
    assert reviews == ["reviewed"] * 4
    assert len(store.list_spans(SCOPE_ID)) == 4
    assert store.writes == ["append"] * 4


def test_module_never_references_the_retry_budget() -> None:
    source = _module_source()
    for token in ("retry_scope", "MAX_EXTRA_RETRIES", "RETRYABLE_CATEGORIES", "remaining"):
        assert token not in source, token
    assert langfuse_tracing.guarantees()["failure_never_changes_retry_budget"] is True


def test_module_writes_nothing_at_all() -> None:
    source = _module_source()
    for token in (
        "bind_store",
        "record_span",
        "record_model_attempt",
        "delete_scope_data",
        "INSERT",
        "UPDATE ",
        "DELETE ",
        ".commit(",
    ):
        assert token not in source, token
    assert langfuse_tracing.guarantees()["no_business_store_writes"] is True


# --- 诚实口径 -----------------------------------------------------------


def test_cost_and_latency_are_not_fabricated(authorized: None) -> None:
    double = ReceiverDouble()
    result = _run(double)
    assert result["outbound_cost"]["known"] is False
    assert result["outbound_cost"]["amount"] is None
    assert result["outbound_cost"]["currency"] is None
    assert result["latency_source"] == langfuse_tracing.LATENCY_SOURCE
    assert isinstance(result["latency_ms"], int)
    # 未派发时没有可测的延迟，不填零。
    assert _run(ReceiverDouble(), allowed=[])["latency_ms"] is None


def test_report_never_claims_a_real_delivery(authorized: None) -> None:
    double = ReceiverDouble()
    result = _run(double)
    evidence = result["evidence"]
    assert evidence["client_kind"] == "receiver_double"
    assert evidence["client_injected"] is True
    assert evidence["module_ships_no_client"] is True
    assert evidence["real_service_called"] is False
    assert evidence["counts_as_real_delivery"] is False
    assert evidence["delivery_claim"] == "not_measured"
    assert langfuse_tracing.guarantees()["real_service_called"] is False
    assert langfuse_tracing.guarantees()["external_trace_link_measured"] is False


def test_untested_items_cover_permission_credential_cost_and_service() -> None:
    items = {entry["item"] for entry in langfuse_tracing.untested_items()}
    assert "真实外部追踪服务" in items
    assert "授权与凭据在服务端的保管" in items
    assert "真实延迟分布" in items
    assert "真实回包形状" in items
    for entry in langfuse_tracing.untested_items():
        assert entry["reason"]


def test_result_is_json_serializable(authorized: None) -> None:
    for double in (ReceiverDouble(), ReceiverDouble(mode="timeout"), ReceiverDouble(mode="fixed", response={"accepted": False})):
        result = _run(double)
        dumped = json.dumps(result, ensure_ascii=False, sort_keys=True)
        assert langfuse_tracing.CAPABILITY in dumped
        assert set(result) >= {
            "capability",
            "dispatched",
            "delivered",
            "degraded",
            "reason",
            "message",
            "correlation",
            "redaction",
            "dropped",
            "outbound_cost",
            "latency_ms",
            "latency_source",
            "evidence",
        }


def test_degraded_result_always_carries_a_documented_reason(authorized: None) -> None:
    cases = [
        (ReceiverDouble(mode="timeout"), langfuse_tracing.PUBLISH_TIMEOUT),
        (ReceiverDouble(mode="disconnect"), langfuse_tracing.PUBLISH_DISCONNECTED),
        (ReceiverDouble(mode="unavailable"), langfuse_tracing.PUBLISH_UNAVAILABLE),
        (ReceiverDouble(mode="missing"), langfuse_tracing.RESULT_MISSING),
    ]
    for double, expected in cases:
        result = _run(double)
        assert result["degraded"] is True
        assert result["reason"] == expected
        assert result["message"] == langfuse_tracing.DEGRADATION_MESSAGES[expected]
