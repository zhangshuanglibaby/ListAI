"""助手卡片跨页联动的契约测试（不需要 Docker）。

读取来源全部用只读替身注入：替身不定义任何写入、确认、批准、导出或入队方法，
因此「联动零写入」在结构上可证 —— 一旦模块试图写任何东西，替身会直接抛
``AttributeError``。

按任务 53 的验收条件逐条断言：

- 目标只有四种受控类型，标识必须过结构闸门；模型给出的任意链接与脚本片段一律拒绝；
  解析结果只含受控页面键与受控标识，不含任何地址、路径或标记；
- 四种失效各自可判定：目标不存在、目标不属于当前范围、目标类型不匹配、目标版本已过期；
- 原商品、规格、问题与任务上下文逐字往返；切换页面不改写建议目标；
- 断线恢复同步最新任务快照、按序号去重、不回退；只读联动不触发新操作、不替用户确认。
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

import app.assistant_card_links as module
import app.main as main
from app.security import PBKDF2_ITERATIONS
from app.sessions import SessionRecord

MODULE_PATH = Path(module.__file__).resolve()
SOURCE = MODULE_PATH.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)

ADMIN_USERNAME = "admin"
ADMIN_PASSWORD = "correct-horse-battery-staple"
ADMIN_SALT = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"
ALLOWED_ORIGIN = "http://127.0.0.1:5173"

ADMIN_PASSWORD_HASH = hashlib.pbkdf2_hmac(
    "sha256",
    ADMIN_PASSWORD.encode("utf-8"),
    ADMIN_SALT.encode("utf-8"),
    PBKDF2_ITERATIONS,
).hex()

SESSION_PATH = "/api/v1/session"
LINKS_PATH = "/api/v1/assistant/card-links"

SCOPE = "normal"
OTHER_SCOPE = "demo-甲"
PRODUCT_ID = "prd-1"
OTHER_PRODUCT_ID = "prd-2"
SMALL_SKU_ID = "sku-small"
LARGE_SKU_ID = "sku-large"
THREAD_ID = "thr-1"
TASK_ID = "tsk-1"
WEIGHT_CANDIDATE_ID = "nrm:重量:净重:550:g:小号"

# 本模块的写库面必须为空；这些表一张都不许出现在源码里。
BUSINESS_TABLES = (
    "products",
    "skus",
    "supplier_products",
    "task_events",
    "tasks",
    "review_profiles",
    "evidence_",
    "claim_review_records",
    "draft_csv_exports",
    "export_download_records",
    "listing_revisions",
    "listing_variants",
)

NETWORK_TOKENS = (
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
)

WRITE_ENTRY_POINTS = (
    "apply_decision",
    "record_decision",
    "confirm_proposal",
    "create_task",
    "retry_task",
    "cancel_task",
    "complete_task",
    "fail_task",
    "create_product",
    "create_sku",
    "update_product",
    "update_sku",
    "delete_product",
    "delete_sku",
    "create_export",
    "deliver",
    "delete_scope_data",
    "bind_store",
)

TRUTH_FLAGS = (
    "confirmed",
    "approved",
    "approved_for_export",
    "readback_verified",
    "downloadable",
    "listing_approved",
)

# 模块实际用到的上游属性集合（坑 151：按「实际用到」钉，不按「想用」列）。
UPSTREAM_ATTRIBUTES = {
    "products": {"get_product", "get_product_scope"},
    "skus": {"get_sku", "get_sku_any_scope"},
    "tasks": {
        "get_task",
        "list_events",
        "get_event_history_state",
        "count_by_status",
    },
    "understanding_workflow": {"get_thread_snapshot"},
}


# --- 只读替身 -----------------------------------------------------------


class ReadOnlySources:
    """只读来源替身：只有读取方法，没有任何写入、确认或入队入口。"""

    def __init__(self) -> None:
        self.products: dict[tuple[str, str], dict[str, Any]] = {}
        self.product_scopes: dict[str, str] = {}
        self.skus: dict[tuple[str, str], dict[str, Any]] = {}
        self.sku_any_scope: dict[str, dict[str, Any]] = {}
        self.tasks: dict[tuple[str, str], dict[str, Any]] = {}
        self.threads: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.events: dict[str, list[dict[str, Any]]] = {}
        self.event_state: dict[str, tuple[str, int]] = {}
        self.counts: dict[str, dict[str, int]] = {}
        self.read_calls: list[tuple[str, tuple[Any, ...]]] = []
        self.raise_on: str | None = None

    # --- 读取入口（与模块的默认入口签名一致） ---

    def read_product(self, scope_id: str, product_id: str) -> Any:
        self._note("read_product", scope_id, product_id)
        return self.products.get((scope_id, product_id))

    def read_product_scope(self, product_id: str) -> Any:
        self._note("read_product_scope", product_id)
        return self.product_scopes.get(product_id)

    def read_sku(self, scope_id: str, sku_id: str) -> Any:
        self._note("read_sku", scope_id, sku_id)
        return self.skus.get((scope_id, sku_id))

    def read_sku_any_scope(self, sku_id: str) -> Any:
        self._note("read_sku_any_scope", sku_id)
        return self.sku_any_scope.get(sku_id)

    def read_task(self, scope_id: str, task_id: str) -> Any:
        self._note("read_task", scope_id, task_id)
        return self.tasks.get((scope_id, task_id))

    def read_task_events(self, task_id: str, after_id: int | None) -> Any:
        self._note("read_task_events", task_id, after_id)
        rows = self.events.get(task_id, [])
        if after_id is None:
            return list(rows)
        return [row for row in rows if int(row["id"]) > int(after_id)]

    def read_event_state(self, task_id: str, after_id: int | None) -> Any:
        self._note("read_event_state", task_id, after_id)
        return self.event_state.get(task_id, ("gap", 0))

    def read_task_counts(self, scope_id: str) -> Any:
        self._note("read_task_counts", scope_id)
        return dict(self.counts.get(scope_id, {}))

    def read_thread(self, scope_id: str, product_id: str, thread_id: str) -> Any:
        self._note("read_thread", scope_id, product_id, thread_id)
        return self.threads.get((scope_id, product_id, thread_id))

    # --- 内部 ---

    def _note(self, name: str, *args: Any) -> None:
        self.read_calls.append((name, args))
        if self.raise_on == name:
            raise RuntimeError("storage unavailable")

    def readers(self) -> module.Readers:
        return module.Readers(
            read_product=self.read_product,
            read_product_scope=self.read_product_scope,
            read_sku=self.read_sku,
            read_sku_any_scope=self.read_sku_any_scope,
            read_task=self.read_task,
            read_task_events=self.read_task_events,
            read_event_state=self.read_event_state,
            read_task_counts=self.read_task_counts,
            read_thread=self.read_thread,
        )


def _product(product_id: str, scope_id: str, revision: int) -> dict[str, Any]:
    return {
        "product_id": product_id,
        "scope_id": scope_id,
        "internal_code": f"CODE-{product_id}",
        "name": "双肩背包",
        "archive_status": "ACTIVE",
        "revision": revision,
    }


def _sku(sku_id: str, product_id: str, scope_id: str, size: str, revision: int) -> dict[str, Any]:
    return {
        "sku_id": sku_id,
        "product_id": product_id,
        "scope_id": scope_id,
        "internal_code": f"SKU-{sku_id}",
        "external_code": None,
        "options": [{"name": "Size", "value": size}],
        "status": "ACTIVE",
        "revision": revision,
    }


def _task(task_id: str, product_id: str, scope_id: str, revision: int, status: str) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "trace_id": "trc-1",
        "scope_id": scope_id,
        "product_id": product_id,
        "operation": "profile_check",
        "status": status,
        "attempt": 1,
        "max_attempts": 3,
        "input_revision": 3,
        "execution_generation": 1,
        "retryable": False,
        "failure_category": None,
        "lease_until": None,
        "revision": revision,
        "created_at": "2026-12-31T00:00:00+00:00",
        "updated_at": "2026-12-31T00:00:00+00:00",
    }


def _weight_candidate(sku_ids: list[str], quote: str) -> dict[str, Any]:
    return {
        "candidate_id": WEIGHT_CANDIDATE_ID,
        "kind": "normalized_group",
        "attribute": "weight",
        "label": "重量",
        "caliber": "net",
        "caliber_label": "净重",
        "value": "550",
        "unit": "g",
        "scope": "sku",
        "scope_label": "按规格",
        "applicable_sku_ids": list(sku_ids),
        "evidence_count": 1,
        "evidence": [
            {
                "source_kind": "spec_table",
                "asset_id": "ast-1",
                "image_id": None,
                "locator": {"kind": "cell", "sheet": "报价表", "row": 3, "column": "D"},
                "region": None,
                "quote": quote,
                "verified": True,
            }
        ],
    }


@pytest.fixture()
def sources() -> ReadOnlySources:
    active = ReadOnlySources()
    active.products[(SCOPE, PRODUCT_ID)] = _product(PRODUCT_ID, SCOPE, 3)
    active.products[(OTHER_SCOPE, OTHER_PRODUCT_ID)] = _product(
        OTHER_PRODUCT_ID, OTHER_SCOPE, 1
    )
    active.product_scopes[PRODUCT_ID] = SCOPE
    active.product_scopes[OTHER_PRODUCT_ID] = OTHER_SCOPE
    active.skus[(SCOPE, SMALL_SKU_ID)] = _sku(SMALL_SKU_ID, PRODUCT_ID, SCOPE, "小号", 2)
    active.skus[(SCOPE, LARGE_SKU_ID)] = _sku(LARGE_SKU_ID, PRODUCT_ID, SCOPE, "大号", 2)
    active.sku_any_scope[SMALL_SKU_ID] = active.skus[(SCOPE, SMALL_SKU_ID)]
    active.sku_any_scope[LARGE_SKU_ID] = active.skus[(SCOPE, LARGE_SKU_ID)]
    active.tasks[(SCOPE, TASK_ID)] = _task(TASK_ID, PRODUCT_ID, SCOPE, 5, "RUNNING")
    active.threads[(SCOPE, PRODUCT_ID, THREAD_ID)] = {
        "thread_id": THREAD_ID,
        "product_id": PRODUCT_ID,
        "scope_id": SCOPE,
        "input_revision": 3,
        "candidates": [_weight_candidate([SMALL_SKU_ID], "小号净重 550 g")],
    }
    active.events[TASK_ID] = [
        {"id": 1, "type": "node_finished", "revision": 1, "trace_id": "trc-1", "task_id": TASK_ID},
        {"id": 2, "type": "node_finished", "revision": 2, "trace_id": "trc-1", "task_id": TASK_ID},
        {"id": 3, "type": "completed", "revision": 3, "trace_id": "trc-1", "task_id": TASK_ID},
    ]
    active.event_state[TASK_ID] = ("ok", 3)
    active.counts[SCOPE] = {"PENDING": 1, "RUNNING": 2, "SUCCEEDED": 0}
    return active


def _link(**overrides: Any) -> module.LinkRequest:
    base: dict[str, Any] = {
        "scope_id": SCOPE,
        "target_kind": module.TARGET_KIND_PRODUCT,
        "target_id": PRODUCT_ID,
    }
    base.update(overrides)
    return module.LinkRequest(**base)


def _keys_named(value: Any, name: str) -> list[Any]:
    found: list[Any] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key == name:
                found.append(item)
            found.extend(_keys_named(item, name))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.extend(_keys_named(item, name))
    return found


# --- 源码级闸门 ---------------------------------------------------------


def test_module_has_no_duplicate_top_level_names() -> None:
    names: list[str] = []
    for node in TREE.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.append(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.append(node.target.id)
    assert len(names) == len(set(names)), sorted(
        {name for name in names if names.count(name) > 1}
    )


def test_module_never_reaches_outside() -> None:
    for token in NETWORK_TOKENS:
        assert token not in SOURCE, token


def test_module_never_writes_any_table() -> None:
    constants: list[str] = []
    for node in ast.walk(TREE):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            constants.append(node.value)
    pattern = re.compile(r"\b(INSERT\s+INTO|UPDATE\s+\w|DELETE\s+FROM)\b")
    for value in constants:
        assert not pattern.search(value), value
    for table in BUSINESS_TABLES:
        assert f"INTO {table}" not in SOURCE
        assert f"FROM {table}" not in SOURCE


def test_module_never_calls_a_write_entry_point() -> None:
    called: set[str] = set()
    for node in ast.walk(TREE):
        if isinstance(node, ast.Attribute):
            called.add(node.attr)
        elif isinstance(node, ast.Name):
            called.add(node.id)
    for name in WRITE_ENTRY_POINTS:
        assert name not in called, name


def test_module_never_touches_a_truth_flag() -> None:
    for flag in TRUTH_FLAGS:
        assert flag not in SOURCE, flag


def test_module_uses_no_private_upstream_symbol() -> None:
    pattern = re.compile(
        r"\b(products|skus|tasks|understanding_workflow|evidence_review|"
        r"assistant_proposals|assistant_diagnosis|claim_review|draft_csv|"
        r"verified_download)\._"
    )
    assert not pattern.search(SOURCE)


def test_module_imports_only_relative_app_modules() -> None:
    relative: set[str] = set()
    for node in ast.walk(TREE):
        if isinstance(node, ast.ImportFrom):
            if node.level > 0:
                for alias in node.names:
                    relative.add(alias.name)
            elif node.module and node.module.startswith("app"):
                raise AssertionError(f"absolute app import: {node.module}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("app"), alias.name
    assert relative == set(UPSTREAM_ATTRIBUTES)


def test_module_uses_exactly_the_pinned_upstream_attributes() -> None:
    used: dict[str, set[str]] = {}
    for node in ast.walk(TREE):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in UPSTREAM_ATTRIBUTES
        ):
            used.setdefault(node.value.id, set()).add(node.attr)
    assert used == UPSTREAM_ATTRIBUTES


def test_module_never_emits_an_address_or_markup() -> None:
    assert "://" not in SOURCE
    assert "href" not in SOURCE
    for key in ("url", "href", "link", "redirect", "html", "script", "src"):
        body = module.catalogue()
        assert _keys_named(body, key) == []


def test_module_never_evaluates_anything() -> None:
    for node in ast.walk(TREE):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in {"eval", "exec", "compile", "__import__"}


# --- 受控目标与页面 -----------------------------------------------------


def test_target_kinds_and_pages_are_enumerated() -> None:
    catalogue = module.catalogue()
    assert catalogue["target_kinds"] == ["product", "sku", "task", "evidence"]
    assert set(catalogue["pages"]) == set(module.TARGET_KINDS)
    for kind, page in catalogue["pages"].items():
        assert page["page"] in {
            module.PAGE_PRODUCT_DETAIL,
            module.PAGE_SKU_DETAIL,
            module.PAGE_TASK_DETAIL,
            module.PAGE_EVIDENCE_SOURCE,
        }, kind
        assert page["module_key"] in {"workspace", "products"}
        assert "page" in page and "panel" in page and "label" in page


def test_guarantees_are_all_true() -> None:
    declared = module.guarantees()
    assert declared
    assert all(value is True for value in declared.values())


def test_reason_labels_cover_every_code() -> None:
    for code in (
        module.LINK_OK_CODE,
        module.TARGET_KIND_UNKNOWN_CODE,
        module.TARGET_ID_INVALID_CODE,
        module.QUALIFIER_REQUIRED_CODE,
        module.QUALIFIER_INVALID_CODE,
        module.SCOPE_INVALID_CODE,
        module.REVISION_INVALID_CODE,
        module.ORIGIN_INVALID_CODE,
        module.ORIGIN_TOO_LARGE_CODE,
        module.CURSOR_INVALID_CODE,
        module.TARGET_NOT_FOUND_CODE,
        module.TARGET_OUT_OF_SCOPE_CODE,
        module.TARGET_KIND_MISMATCH_CODE,
        module.TARGET_VERSION_STALE_CODE,
        module.READER_UNAVAILABLE_CODE,
    ):
        assert module.REASON_LABELS[code]


# --- 结构性闸门：拒绝任意链接与脚本 -------------------------------------


@pytest.mark.parametrize(
    "target_id",
    [
        "https://evil.example/steal",
        "http://127.0.0.1:8000/admin",
        "javascript:alert(1)",
        "JavaScript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "vbscript:msgbox(1)",
        "file:///etc/passwd",
        "view-source:https://evil.example",
        "//evil.example/x",
        "/api/v1/products",
        "../../etc/passwd",
        "<script>alert(1)</script>",
        "<img src=x onerror=alert(1)>",
        "prd-1 OR 1=1",
        "prd-1; DROP TABLE products",
        "prd 1",
        "prd%2F1",
        "prd-1?next=https://evil.example",
        "prd-1#frag",
        "",
        "   ",
        "x" * (module.MAX_ID_LENGTH + 1),
    ],
)
def test_arbitrary_links_and_scripts_are_refused(
    sources: ReadOnlySources, target_id: str
) -> None:
    outcome = module.resolve_link(_link(target_id=target_id), sources.readers())
    assert outcome.status_code == 400
    assert outcome.body["status"] == module.STATUS_INVALID
    assert outcome.body["code"] == module.TARGET_ID_INVALID_CODE
    assert outcome.body["page"] is None
    assert outcome.body["target"] is None
    # 拒绝发生在任何读取之前：替身一次都没被调用。
    assert sources.read_calls == []


@pytest.mark.parametrize(
    "target_kind",
    ["", "url", "page", "external", "http", "product_detail", "PRODUCT", "product "],
)
def test_unknown_target_kinds_are_refused(
    sources: ReadOnlySources, target_kind: str
) -> None:
    outcome = module.resolve_link(_link(target_kind=target_kind), sources.readers())
    assert outcome.status_code == 400
    assert outcome.body["code"] == module.TARGET_KIND_UNKNOWN_CODE
    assert sources.read_calls == []


def test_invalid_scope_and_qualifiers_are_refused(sources: ReadOnlySources) -> None:
    for request in (
        _link(scope_id="https://evil.example"),
        _link(product_id="javascript:alert(1)"),
        _link(thread_id="<script>"),
    ):
        outcome = module.resolve_link(request, sources.readers())
        assert outcome.status_code == 400
        assert outcome.body["code"] in {
            module.SCOPE_INVALID_CODE,
            module.QUALIFIER_INVALID_CODE,
        }
    assert sources.read_calls == []


def test_invalid_revision_and_origin_are_refused(sources: ReadOnlySources) -> None:
    assert (
        module.resolve_link(_link(expected_revision=-1), sources.readers()).body["code"]
        == module.REVISION_INVALID_CODE
    )
    assert (
        module.resolve_link(_link(expected_revision=True), sources.readers()).body["code"]
        == module.REVISION_INVALID_CODE
    )
    assert (
        module.resolve_link(_link(origin=["not", "an", "object"]), sources.readers()).body[
            "code"
        ]
        == module.ORIGIN_INVALID_CODE
    )
    oversized = {f"k{index}": "v" * 64 for index in range(module.MAX_ORIGIN_KEYS + 1)}
    assert (
        module.resolve_link(_link(origin=oversized), sources.readers()).body["code"]
        == module.ORIGIN_TOO_LARGE_CODE
    )
    assert (
        module.resolve_link(
            _link(origin={"blob": "x" * (module.MAX_ORIGIN_BYTES + 1)}), sources.readers()
        ).body["code"]
        == module.ORIGIN_TOO_LARGE_CODE
    )


def test_evidence_target_requires_qualifiers(sources: ReadOnlySources) -> None:
    outcome = module.resolve_link(
        _link(target_kind=module.TARGET_KIND_EVIDENCE, target_id=WEIGHT_CANDIDATE_ID),
        sources.readers(),
    )
    assert outcome.status_code == 400
    assert outcome.body["code"] == module.QUALIFIER_REQUIRED_CODE
    assert sources.read_calls == []


# --- 四种失效 -----------------------------------------------------------


def test_missing_target_is_reported_as_not_found(sources: ReadOnlySources) -> None:
    outcome = module.resolve_link(
        _link(target_kind=module.TARGET_KIND_SKU, target_id="sku-ghost"),
        sources.readers(),
    )
    assert outcome.status_code == 200
    assert outcome.body["status"] == module.STATUS_NOT_FOUND
    assert outcome.body["code"] == module.TARGET_NOT_FOUND_CODE
    assert outcome.body["page"] is None


def test_target_in_another_scope_is_reported_as_out_of_scope(
    sources: ReadOnlySources,
) -> None:
    outcome = module.resolve_link(
        _link(target_kind=module.TARGET_KIND_SKU, target_id=SMALL_SKU_ID, scope_id=OTHER_SCOPE),
        sources.readers(),
    )
    assert outcome.body["status"] == module.STATUS_OUT_OF_SCOPE
    assert outcome.body["code"] == module.TARGET_OUT_OF_SCOPE_CODE
    assert outcome.body["page"] is None
    assert outcome.body["target"] is None


def test_wrong_kind_is_reported_as_kind_mismatch(sources: ReadOnlySources) -> None:
    outcome = module.resolve_link(
        _link(target_kind=module.TARGET_KIND_TASK, target_id=PRODUCT_ID),
        sources.readers(),
    )
    assert outcome.body["status"] == module.STATUS_KIND_MISMATCH
    assert outcome.body["code"] == module.TARGET_KIND_MISMATCH_CODE
    assert outcome.body["page"] is None


def test_outdated_version_is_reported_as_stale(sources: ReadOnlySources) -> None:
    outcome = module.resolve_link(_link(expected_revision=2), sources.readers())
    assert outcome.body["status"] == module.STATUS_STALE
    assert outcome.body["code"] == module.TARGET_VERSION_STALE_CODE
    assert outcome.body["page"] is None
    assert outcome.body["current_revision"] == 3


def test_qualifier_pointing_at_another_product_is_out_of_scope(
    sources: ReadOnlySources,
) -> None:
    outcome = module.resolve_link(
        _link(
            target_kind=module.TARGET_KIND_SKU,
            target_id=SMALL_SKU_ID,
            product_id=OTHER_PRODUCT_ID,
        ),
        sources.readers(),
    )
    assert outcome.body["status"] == module.STATUS_OUT_OF_SCOPE
    assert outcome.body["code"] == module.TARGET_OUT_OF_SCOPE_CODE


def _seeded() -> ReadOnlySources:
    """一份完整播种的只读来源；与 sources 夹具同形，但不共享状态。"""
    active = ReadOnlySources()
    active.products[(SCOPE, PRODUCT_ID)] = _product(PRODUCT_ID, SCOPE, 3)
    active.product_scopes[PRODUCT_ID] = SCOPE
    active.skus[(SCOPE, SMALL_SKU_ID)] = _sku(SMALL_SKU_ID, PRODUCT_ID, SCOPE, "小号", 2)
    active.sku_any_scope[SMALL_SKU_ID] = active.skus[(SCOPE, SMALL_SKU_ID)]
    active.tasks[(SCOPE, TASK_ID)] = _task(TASK_ID, PRODUCT_ID, SCOPE, 5, "RUNNING")
    active.threads[(SCOPE, PRODUCT_ID, THREAD_ID)] = {
        "thread_id": THREAD_ID,
        "input_revision": 3,
        "candidates": [_weight_candidate([SMALL_SKU_ID], "小号净重 550 g")],
    }
    active.events[TASK_ID] = [
        {"id": 1, "type": "node_finished", "revision": 1, "trace_id": "trc-1", "task_id": TASK_ID}
    ]
    active.event_state[TASK_ID] = ("ok", 1)
    active.counts[SCOPE] = {"PENDING": 1, "RUNNING": 2, "SUCCEEDED": 0}
    return active


def test_reader_failure_is_never_read_as_success() -> None:
    cases: list[tuple[str, str]] = [
        ("read_product", "product"),
        ("read_sku", "sku"),
        ("read_task", "task"),
        ("read_thread", "evidence"),
        ("read_product_scope", "evidence_other_scope"),
        ("read_sku_any_scope", "sku_other_scope"),
        ("read_task_events", "sync"),
        ("read_event_state", "sync"),
        ("read_task_counts", "sync"),
    ]
    for name, shape in cases:
        fresh = _seeded()
        fresh.raise_on = name
        if shape == "sync":
            outcome = module.sync_task(
                module.TaskSyncRequest(scope_id=SCOPE, task_id=TASK_ID), fresh.readers()
            )
        elif shape == "product":
            outcome = module.resolve_link(_link(), fresh.readers())
        elif shape == "sku":
            outcome = module.resolve_link(
                _link(target_kind=module.TARGET_KIND_SKU, target_id=SMALL_SKU_ID),
                fresh.readers(),
            )
        elif shape == "task":
            outcome = module.resolve_link(
                _link(target_kind=module.TARGET_KIND_TASK, target_id=TASK_ID),
                fresh.readers(),
            )
        elif shape == "evidence":
            outcome = module.resolve_link(
                _link(
                    target_kind=module.TARGET_KIND_EVIDENCE,
                    target_id=WEIGHT_CANDIDATE_ID,
                    product_id=PRODUCT_ID,
                    thread_id=THREAD_ID,
                ),
                fresh.readers(),
            )
        elif shape == "evidence_other_scope":
            # 商品只登记在另一个范围：主查落空后必须走到跨范围探测。
            fresh.products.clear()
            outcome = module.resolve_link(
                _link(
                    target_kind=module.TARGET_KIND_EVIDENCE,
                    target_id=WEIGHT_CANDIDATE_ID,
                    product_id=PRODUCT_ID,
                    thread_id=THREAD_ID,
                ),
                fresh.readers(),
            )
        else:
            # 规格只登记在另一个范围：主查落空后必须走到跨范围探测。
            fresh.skus.clear()
            outcome = module.resolve_link(
                _link(target_kind=module.TARGET_KIND_SKU, target_id=SMALL_SKU_ID),
                fresh.readers(),
            )
        assert outcome.status_code == 503, name
        assert outcome.body["status"] == module.STATUS_UNAVAILABLE, name
        assert outcome.body["code"] == module.READER_UNAVAILABLE_CODE, name
        assert outcome.body["page"] is None, name


def test_malformed_record_shape_is_unavailable(sources: ReadOnlySources) -> None:
    sources.products[(SCOPE, PRODUCT_ID)] = object()
    outcome = module.resolve_link(_link(), sources.readers())
    assert outcome.status_code == 503
    assert outcome.body["code"] == module.READER_UNAVAILABLE_CODE


# --- 受控解析结果 -------------------------------------------------------


def test_product_link_resolves_to_a_controlled_page(sources: ReadOnlySources) -> None:
    outcome = module.resolve_link(_link(), sources.readers())
    body = outcome.body
    assert body["status"] == module.STATUS_OK
    assert body["page"] == {
        "page": module.PAGE_PRODUCT_DETAIL,
        "module_key": "products",
        "panel": "products",
        "label": "商品详情",
        "scope_id": SCOPE,
        "target_kind": module.TARGET_KIND_PRODUCT,
        "target_id": PRODUCT_ID,
        "product_id": PRODUCT_ID,
        "thread_id": None,
    }
    assert body["target"]["product_id"] == PRODUCT_ID
    assert body["current_revision"] == 3
    assert body["read_only"] is True


def test_evidence_link_carries_the_spec_and_the_source_excerpt(
    sources: ReadOnlySources,
) -> None:
    outcome = module.resolve_link(
        _link(
            target_kind=module.TARGET_KIND_EVIDENCE,
            target_id=WEIGHT_CANDIDATE_ID,
            product_id=PRODUCT_ID,
            thread_id=THREAD_ID,
        ),
        sources.readers(),
    )
    body = outcome.body
    assert body["status"] == module.STATUS_OK
    assert body["page"]["page"] == module.PAGE_EVIDENCE_SOURCE
    assert body["page"]["panel"] == "evidence_review"
    assert body["target"]["applicable_sku_ids"] == [SMALL_SKU_ID]
    assert body["target"]["evidence"][0]["quote"] == "小号净重 550 g"
    assert body["target"]["evidence"][0]["locator"]["sheet"] == "报价表"
    assert body["target"]["outdated"] is False


def test_disk_paths_and_credential_keys_never_reach_the_body(
    sources: ReadOnlySources,
) -> None:
    sources.threads[(SCOPE, PRODUCT_ID, THREAD_ID)] = {
        "thread_id": THREAD_ID,
        "input_revision": 3,
        "candidates": [
            {
                "candidate_id": WEIGHT_CANDIDATE_ID,
                "attribute": "weight",
                "applicable_sku_ids": [SMALL_SKU_ID],
                "evidence": [
                    {
                        "source_kind": "spec_table",
                        "asset_id": "ast-1",
                        "locator": {"kind": "cell", "note": "/data/private/报价表.xlsx"},
                        "quote": "小号净重 550 g",
                        "api_key": "sk-should-not-appear",
                        "verified": True,
                    }
                ],
            }
        ],
    }
    outcome = module.resolve_link(
        _link(
            target_kind=module.TARGET_KIND_EVIDENCE,
            target_id=WEIGHT_CANDIDATE_ID,
            product_id=PRODUCT_ID,
            thread_id=THREAD_ID,
        ),
        sources.readers(),
    )
    encoded = json.dumps(outcome.body, ensure_ascii=False)
    assert "/data/private" not in encoded
    assert "sk-should-not-appear" not in encoded
    assert "api_key" not in encoded


def test_resolved_body_never_carries_an_address_or_markup(
    sources: ReadOnlySources,
) -> None:
    outcome = module.resolve_link(
        _link(
            target_kind=module.TARGET_KIND_EVIDENCE,
            target_id=WEIGHT_CANDIDATE_ID,
            product_id=PRODUCT_ID,
            thread_id=THREAD_ID,
        ),
        sources.readers(),
    )
    for key in ("url", "href", "link", "redirect", "html", "script", "src", "path"):
        assert _keys_named(outcome.body, key) == [], key


# --- 上下文往返 ---------------------------------------------------------


def test_origin_is_echoed_verbatim_and_digest_is_stable(
    sources: ReadOnlySources,
) -> None:
    origin = {
        "turn_id": "trn-1",
        "question": "为什么这款商品不能导出",
        "product_id": PRODUCT_ID,
        "sku_id": SMALL_SKU_ID,
        "task_id": TASK_ID,
        "revision": 3,
        "nested": {"labels": ["重量", "净重"], "count": 2},
    }
    outcome = module.resolve_link(_link(origin=origin), sources.readers())
    assert outcome.body["origin"] == origin
    assert json.dumps(outcome.body["origin"], ensure_ascii=False, sort_keys=True) == json.dumps(
        origin, ensure_ascii=False, sort_keys=True
    )
    assert outcome.body["origin_digest"] == module.context_digest(origin)
    assert module.context_digest(origin) == module.context_digest(dict(origin))


def test_proposed_target_is_never_rewritten(sources: ReadOnlySources) -> None:
    request = _link(
        target_kind=module.TARGET_KIND_EVIDENCE,
        target_id=WEIGHT_CANDIDATE_ID,
        product_id=PRODUCT_ID,
        thread_id=THREAD_ID,
        expected_revision=99,
        origin={"turn_id": "trn-1"},
    )
    outcome = module.resolve_link(request, sources.readers())
    # 解析失败（版本过期）也不得改写建议目标。
    assert outcome.body["status"] == module.STATUS_STALE
    assert outcome.body["requested"] == {
        "scope_id": SCOPE,
        "target_kind": module.TARGET_KIND_EVIDENCE,
        "target_id": WEIGHT_CANDIDATE_ID,
        "product_id": PRODUCT_ID,
        "thread_id": THREAD_ID,
        "expected_revision": 99,
    }


def test_switching_page_keeps_the_proposed_target_identical(
    sources: ReadOnlySources,
) -> None:
    request = _link(
        target_kind=module.TARGET_KIND_SKU,
        target_id=SMALL_SKU_ID,
        origin={"turn_id": "trn-1", "product_id": PRODUCT_ID},
    )
    first = module.resolve_link(request, sources.readers())
    # 切换到另一个范围（另一件商品）后再解析同一个建议目标。
    second = module.resolve_link(
        module.LinkRequest(
            scope_id=OTHER_SCOPE,
            target_kind=request.target_kind,
            target_id=request.target_id,
            origin=request.origin,
        ),
        sources.readers(),
    )
    assert first.body["requested"]["target_id"] == second.body["requested"]["target_id"]
    assert first.body["requested"]["target_kind"] == second.body["requested"]["target_kind"]
    assert first.body["origin"] == second.body["origin"]
    assert first.body["origin_digest"] == second.body["origin_digest"]
    assert first.body["status"] == module.STATUS_OK
    assert second.body["status"] == module.STATUS_OUT_OF_SCOPE
    # 回到原范围仍能继续原对话。
    back = module.resolve_link(request, sources.readers())
    assert back.body == first.body


def test_context_digest_is_order_independent_but_value_sensitive() -> None:
    left = {"a": 1, "b": [1, 2]}
    right = {"b": [1, 2], "a": 1}
    assert module.context_digest(left) == module.context_digest(right)
    assert module.context_digest(left) != module.context_digest({"a": 1, "b": [2, 1]})
    assert module.context_digest(None) != module.context_digest({})


# --- 断线恢复 -----------------------------------------------------------


def test_reconnect_returns_the_latest_snapshot(sources: ReadOnlySources) -> None:
    first = module.sync_task(
        module.TaskSyncRequest(scope_id=SCOPE, task_id=TASK_ID), sources.readers()
    )
    assert first.body["snapshot"]["revision"] == 5
    sources.tasks[(SCOPE, TASK_ID)] = _task(TASK_ID, PRODUCT_ID, SCOPE, 9, "SUCCEEDED")
    second = module.sync_task(
        module.TaskSyncRequest(scope_id=SCOPE, task_id=TASK_ID), sources.readers()
    )
    assert second.body["snapshot"]["revision"] == 9
    assert second.body["snapshot"]["status"] == "SUCCEEDED"


def test_reconnect_deduplicates_and_never_replays_consumed_events(
    sources: ReadOnlySources,
) -> None:
    # 读取来源故意重复投递同一条事件。
    sources.events[TASK_ID] = [
        {"id": 1, "type": "node_finished", "revision": 1, "trace_id": "trc-1", "task_id": TASK_ID},
        {"id": 2, "type": "node_finished", "revision": 2, "trace_id": "trc-1", "task_id": TASK_ID},
        {"id": 2, "type": "node_finished", "revision": 2, "trace_id": "trc-1", "task_id": TASK_ID},
        {"id": 3, "type": "completed", "revision": 3, "trace_id": "trc-1", "task_id": TASK_ID},
    ]
    full = module.sync_task(
        module.TaskSyncRequest(scope_id=SCOPE, task_id=TASK_ID), sources.readers()
    )
    identifiers = [item["id"] for item in full.body["events"]]
    assert identifiers == [1, 2, 3]
    assert full.body["dropped_event_count"] == 1
    assert full.body["last_event_id"] == 3

    resumed = module.sync_task(
        module.TaskSyncRequest(scope_id=SCOPE, task_id=TASK_ID, after_event_id=2),
        sources.readers(),
    )
    assert [item["id"] for item in resumed.body["events"]] == [3]
    assert resumed.body["last_event_id"] == 3

    # 同一游标重复重连不会把同一批事件再计入一次。
    again = module.sync_task(
        module.TaskSyncRequest(scope_id=SCOPE, task_id=TASK_ID, after_event_id=3),
        sources.readers(),
    )
    assert again.body["events"] == []
    assert again.body["event_count"] == 0
    assert again.body["last_event_id"] == 3


def test_events_with_malformed_identifiers_are_dropped(
    sources: ReadOnlySources,
) -> None:
    sources.events[TASK_ID] = [
        {"id": 1, "type": "node_finished", "revision": 1, "trace_id": "trc-1", "task_id": TASK_ID},
        {"id": "2", "type": "node_finished", "revision": 2, "trace_id": "trc-1", "task_id": TASK_ID},
        {"type": "node_finished", "revision": 2, "trace_id": "trc-1", "task_id": TASK_ID},
    ]
    outcome = module.sync_task(
        module.TaskSyncRequest(scope_id=SCOPE, task_id=TASK_ID), sources.readers()
    )
    assert [item["id"] for item in outcome.body["events"]] == [1]
    assert outcome.body["dropped_event_count"] == 2


def test_gap_and_expired_cursors_require_a_resync(sources: ReadOnlySources) -> None:
    for state, expected in (("gap", True), ("expired", True), ("ok", False)):
        sources.event_state[TASK_ID] = (state, 3)
        outcome = module.sync_task(
            module.TaskSyncRequest(scope_id=SCOPE, task_id=TASK_ID, after_event_id=1),
            sources.readers(),
        )
        assert outcome.body["cursor_state"] == state
        assert outcome.body["resync_required"] is expected


def test_negative_cursor_is_refused(sources: ReadOnlySources) -> None:
    outcome = module.sync_task(
        module.TaskSyncRequest(scope_id=SCOPE, task_id=TASK_ID, after_event_id=-1),
        sources.readers(),
    )
    assert outcome.status_code == 400
    assert outcome.body["code"] == module.CURSOR_INVALID_CODE
    assert sources.read_calls == []


def test_event_limit_is_clamped(sources: ReadOnlySources) -> None:
    outcome = module.sync_task(
        module.TaskSyncRequest(scope_id=SCOPE, task_id=TASK_ID, limit=1),
        sources.readers(),
    )
    assert len(outcome.body["events"]) == 1
    assert outcome.body["event_count"] == 1


def test_task_sync_reports_scope_counts_without_changing_them(
    sources: ReadOnlySources,
) -> None:
    before = sources.read_task_counts(SCOPE)
    outcome = module.sync_task(
        module.TaskSyncRequest(scope_id=SCOPE, task_id=TASK_ID), sources.readers()
    )
    assert outcome.body["task_counts"] == before
    assert outcome.body["task_total"] == sum(before.values())
    assert sources.read_task_counts(SCOPE) == before


def test_task_sync_for_a_missing_task_reports_not_found(
    sources: ReadOnlySources,
) -> None:
    outcome = module.sync_task(
        module.TaskSyncRequest(scope_id=SCOPE, task_id="tsk-ghost"), sources.readers()
    )
    assert outcome.body["status"] == module.STATUS_NOT_FOUND
    assert "snapshot" not in outcome.body
    assert "events" not in outcome.body
    assert outcome.body["page"] is None


def test_sync_body_has_no_address_or_markup(sources: ReadOnlySources) -> None:
    outcome = module.sync_task(
        module.TaskSyncRequest(scope_id=SCOPE, task_id=TASK_ID), sources.readers()
    )
    for key in ("url", "href", "link", "redirect", "html", "script", "src", "path"):
        assert _keys_named(outcome.body, key) == [], key


# --- 只读：不触发新操作、不替用户确认 -----------------------------------


def test_readers_define_no_write_surface() -> None:
    for name in dir(ReadOnlySources):
        if name.startswith("_"):
            continue
        assert not name.startswith(
            ("write", "create", "update", "delete", "confirm", "approve", "record", "apply")
        ), name


def test_link_resolution_only_issues_reads(sources: ReadOnlySources) -> None:
    module.resolve_link(_link(), sources.readers())
    assert {name for name, _args in sources.read_calls} <= {
        "read_product",
        "read_product_scope",
        "read_sku",
        "read_sku_any_scope",
        "read_task",
        "read_thread",
    }


def test_link_resolution_leaves_every_source_untouched(
    sources: ReadOnlySources,
) -> None:
    snapshot = json.dumps(
        {
            "products": sorted(map(list, sources.products)),
            "skus": sorted(map(list, sources.skus)),
            "tasks": sorted(map(list, sources.tasks)),
            "counts": sources.counts,
            "events": sources.events,
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    module.resolve_link(_link(), sources.readers())
    module.resolve_link(
        _link(
            target_kind=module.TARGET_KIND_EVIDENCE,
            target_id=WEIGHT_CANDIDATE_ID,
            product_id=PRODUCT_ID,
            thread_id=THREAD_ID,
        ),
        sources.readers(),
    )
    module.sync_task(
        module.TaskSyncRequest(scope_id=SCOPE, task_id=TASK_ID), sources.readers()
    )
    after = json.dumps(
        {
            "products": sorted(map(list, sources.products)),
            "skus": sorted(map(list, sources.skus)),
            "tasks": sorted(map(list, sources.tasks)),
            "counts": sources.counts,
            "events": sources.events,
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    assert after == snapshot


# --- 验收演练：重量问题 → 小号证据 → 切换商品 → 返回旧任务卡 ------------


def test_acceptance_walkthrough(sources: ReadOnlySources) -> None:
    origin = {
        "turn_id": "trn-1",
        "question": "为什么这款背包的重量问题挡住了导出",
        "product_id": PRODUCT_ID,
        "sku_id": SMALL_SKU_ID,
        "task_id": TASK_ID,
        "revision": 3,
    }
    counts_before = sources.read_task_counts(SCOPE)
    total_before = sum(counts_before.values())
    events_before = len(sources.events[TASK_ID])

    # 1. 从重量问题跳到小号证据。
    evidence = module.resolve_link(
        _link(
            target_kind=module.TARGET_KIND_EVIDENCE,
            target_id=WEIGHT_CANDIDATE_ID,
            product_id=PRODUCT_ID,
            thread_id=THREAD_ID,
            expected_revision=3,
            origin=origin,
        ),
        sources.readers(),
    )
    assert evidence.body["status"] == module.STATUS_OK
    assert evidence.body["page"]["page"] == module.PAGE_EVIDENCE_SOURCE
    assert evidence.body["target"]["applicable_sku_ids"] == [SMALL_SKU_ID]
    assert evidence.body["origin"] == origin

    # 2. 跳到对应规格。
    spec = module.resolve_link(
        _link(
            target_kind=module.TARGET_KIND_SKU,
            target_id=SMALL_SKU_ID,
            expected_revision=2,
            origin=origin,
        ),
        sources.readers(),
    )
    assert spec.body["status"] == module.STATUS_OK
    assert spec.body["page"]["page"] == module.PAGE_SKU_DETAIL
    assert spec.body["target"]["options"][0]["value"] == "小号"

    # 3. 切换商品：同一个建议目标在新范围里必须被判为不可访问，且不被改写。
    switched = module.resolve_link(
        module.LinkRequest(
            scope_id=OTHER_SCOPE,
            target_kind=module.TARGET_KIND_SKU,
            target_id=SMALL_SKU_ID,
            expected_revision=2,
            origin=origin,
        ),
        sources.readers(),
    )
    assert switched.body["status"] == module.STATUS_OUT_OF_SCOPE
    assert switched.body["code"] == module.TARGET_OUT_OF_SCOPE_CODE
    assert switched.body["page"] is None
    assert switched.body["requested"]["target_id"] == SMALL_SKU_ID
    assert switched.body["origin"] == origin

    # 4. 回到旧任务卡：范围仍是原范围；任务版本变了就提示过期。
    task_fresh = module.resolve_link(
        _link(
            target_kind=module.TARGET_KIND_TASK,
            target_id=TASK_ID,
            expected_revision=5,
            origin=origin,
        ),
        sources.readers(),
    )
    assert task_fresh.body["status"] == module.STATUS_OK
    assert task_fresh.body["page"]["scope_id"] == SCOPE
    assert task_fresh.body["page"]["page"] == module.PAGE_TASK_DETAIL

    sources.tasks[(SCOPE, TASK_ID)] = _task(TASK_ID, PRODUCT_ID, SCOPE, 8, "SUCCEEDED")
    task_stale = module.resolve_link(
        _link(
            target_kind=module.TARGET_KIND_TASK,
            target_id=TASK_ID,
            expected_revision=5,
            origin=origin,
        ),
        sources.readers(),
    )
    assert task_stale.body["status"] == module.STATUS_STALE
    assert task_stale.body["code"] == module.TARGET_VERSION_STALE_CODE
    assert task_stale.body["current_revision"] == 8
    assert task_stale.body["requested"]["expected_revision"] == 5

    # 5. 断线重连：同步最新快照、按序号去重、不重复计入。
    reconnected = module.sync_task(
        module.TaskSyncRequest(scope_id=SCOPE, task_id=TASK_ID), sources.readers()
    )
    assert reconnected.body["snapshot"]["revision"] == 8
    assert [item["id"] for item in reconnected.body["events"]] == [1, 2, 3]
    replay = module.sync_task(
        module.TaskSyncRequest(scope_id=SCOPE, task_id=TASK_ID, after_event_id=3),
        sources.readers(),
    )
    assert replay.body["events"] == []

    # 6. 回到助手：原对话上下文逐字一致。
    restored = module.resolve_link(
        _link(
            target_kind=module.TARGET_KIND_EVIDENCE,
            target_id=WEIGHT_CANDIDATE_ID,
            product_id=PRODUCT_ID,
            thread_id=THREAD_ID,
            expected_revision=3,
            origin=origin,
        ),
        sources.readers(),
    )
    assert restored.body["origin"] == origin
    assert restored.body["origin_digest"] == evidence.body["origin_digest"]
    assert restored.body["requested"] == evidence.body["requested"]

    # 7. 任务数量与事件数量都没有因为联动而变化。
    assert sources.read_task_counts(SCOPE) == counts_before
    assert sum(sources.read_task_counts(SCOPE).values()) == total_before
    assert len(sources.events[TASK_ID]) == events_before
    assert len(sources.tasks) == 1


# --- HTTP 端点 ----------------------------------------------------------


class FakeSessionStore:
    """内存会话存储，语义与 sessions 表一致。"""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    def create_session(
        self, token_digest: str, username: str, ttl_seconds: int
    ) -> SessionRecord:
        record = SessionRecord(
            token_digest=token_digest,
            username=username,
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds),
        )
        self.rows[token_digest] = {"record": record, "revoked": False}
        return record

    def load_session(self, token_digest: str) -> SessionRecord | None:
        row = self.rows.get(token_digest)
        if row is None or row["revoked"]:
            return None
        record = row["record"]
        if record.expires_at <= datetime.now(timezone.utc):
            return None
        return record

    def revoke_session(self, token_digest: str) -> bool:
        row = self.rows.get(token_digest)
        if row is None or row["revoked"]:
            return False
        row["revoked"] = True
        return True


@dataclass
class Admin:
    client: TestClient
    csrf: str

    def post(self, path: str, body: dict[str, Any]):
        return self.client.post(
            path,
            json=body,
            headers={"Origin": ALLOWED_ORIGIN, main.CSRF_HEADER_NAME: self.csrf},
        )


@pytest.fixture()
def admin(
    monkeypatch: pytest.MonkeyPatch, sources: ReadOnlySources
) -> Iterator[Admin]:
    sessions = FakeSessionStore()
    monkeypatch.setattr(main, "create_session", sessions.create_session)
    monkeypatch.setattr(main, "load_session", sessions.load_session)
    monkeypatch.setattr(main, "revoke_session", sessions.revoke_session)
    monkeypatch.setenv("LISTAI_ADMIN_USERNAME", ADMIN_USERNAME)
    monkeypatch.setenv("LISTAI_ADMIN_PASSWORD_SALT", ADMIN_SALT)
    monkeypatch.setenv("LISTAI_ADMIN_PASSWORD_HASH", ADMIN_PASSWORD_HASH)
    monkeypatch.setenv("LISTAI_ALLOWED_ORIGIN", ALLOWED_ORIGIN)
    main.login_throttle.reset_all()
    module.bind_readers(sources.readers())
    client = TestClient(main.app)
    login = client.post(
        SESSION_PATH, json={"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD}
    )
    assert login.status_code == 200
    csrf = client.get(SESSION_PATH).json()["csrf_token"]
    try:
        yield Admin(client=client, csrf=csrf)
    finally:
        module.bind_readers(None)
        main.login_throttle.reset_all()


def test_routes_are_registered() -> None:
    paths = main.app.openapi()["paths"]
    assert LINKS_PATH + "/resolve" in paths
    assert LINKS_PATH + "/task-sync" in paths
    assert LINKS_PATH + "/catalogue" in paths
    assert "post" in paths[LINKS_PATH + "/resolve"]
    assert "post" in paths[LINKS_PATH + "/task-sync"]
    assert "get" in paths[LINKS_PATH + "/catalogue"]


def test_endpoints_require_a_session() -> None:
    client = TestClient(main.app)
    assert client.post(LINKS_PATH + "/resolve", json={}).status_code == 401
    assert client.post(LINKS_PATH + "/task-sync", json={}).status_code == 401
    assert client.get(LINKS_PATH + "/catalogue").status_code == 401


def test_resolve_endpoint_returns_a_controlled_page(admin: Admin) -> None:
    response = admin.post(
        LINKS_PATH + "/resolve",
        {
            "scope_id": SCOPE,
            "target_kind": module.TARGET_KIND_PRODUCT,
            "target_id": PRODUCT_ID,
            "origin": {"turn_id": "trn-1"},
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == module.STATUS_OK
    assert body["page"]["page"] == module.PAGE_PRODUCT_DETAIL
    assert body["origin"] == {"turn_id": "trn-1"}


def test_resolve_endpoint_refuses_an_arbitrary_link(admin: Admin) -> None:
    response = admin.post(
        LINKS_PATH + "/resolve",
        {
            "scope_id": SCOPE,
            "target_kind": module.TARGET_KIND_PRODUCT,
            "target_id": "javascript:alert(1)",
        },
    )
    assert response.status_code == 400
    assert response.json()["code"] == module.TARGET_ID_INVALID_CODE
    assert response.json()["page"] is None


def test_resolve_endpoint_is_not_idempotency_backed(admin: Admin) -> None:
    """纯读端点不接幂等存储：同一个请求体重发必须拿到当前结论，不是被固化的旧结论。"""
    payload = {
        "scope_id": SCOPE,
        "target_kind": module.TARGET_KIND_PRODUCT,
        "target_id": PRODUCT_ID,
        "expected_revision": 3,
    }
    first = admin.post(LINKS_PATH + "/resolve", payload)
    assert first.json()["status"] == module.STATUS_OK
    # 结论随来源变化：撤掉替身后读取会失败，必须反映当前状态而不是回放旧结论。
    module.bind_readers(None)
    second = admin.post(LINKS_PATH + "/resolve", payload)
    assert second.status_code in {200, 503}
    assert second.json()["requested"] == first.json()["requested"]


def test_task_sync_endpoint_returns_the_latest_snapshot(admin: Admin) -> None:
    response = admin.post(
        LINKS_PATH + "/task-sync",
        {"scope_id": SCOPE, "task_id": TASK_ID, "after_event_id": 1},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == module.STATUS_OK
    assert body["snapshot"]["task_id"] == TASK_ID
    assert [item["id"] for item in body["events"]] == [2, 3]
    assert body["read_only"] is True


def test_catalogue_endpoint_lists_the_controlled_surface(admin: Admin) -> None:
    response = admin.client.get(LINKS_PATH + "/catalogue")
    assert response.status_code == 200
    body = response.json()
    assert body["target_kinds"] == list(module.TARGET_KINDS)
    assert body["guarantees"]["never_executes_supplied_links"] is True
    assert body["guarantees"]["never_confirms_tasks"] is True
