"""#15 表头映射建议的接口契约测试。

只验证 HTTP 契约：建议命中、三类拒绝、置信不足、回放缺失、输出无效、
未确认建议不覆盖人工结果，以及只有人工确认的映射得到复用。
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.main as main
import app.mapping as mapping_module
from test_import_mapping_contract import (  # 复用 #11 的假存储与登录夹具
    ALLOWED_ORIGIN,
    PREVIEW_PATH,
    PRODUCTS_PATH,
    Admin,
    _create_supplier,
    _register_asset,
    admin,  # noqa: F401  pytest 夹具
    build_xlsx,
)

SUGGESTIONS_PATH = "/api/v1/imports/mapping-suggestions"
TEMPLATES_PATH = "/api/v1/suppliers/{supplier_id}/mapping-templates"

SAMPLE_ID = "devflow-suggest-sample"
MISSING_SAMPLE_ID = "devflow-suggest-missing"
INVALID_SAMPLE_ID = "devflow-suggest-invalid"
TEMPLATE_VERSION = "table-header-mapping-v1"
OUTPUT_CONTRACT_VERSION = "mapping-suggestion-v1"

HEADERS = ["货品名称", "货号", "拿货价", "货品色号", "尺码", "库存数"]
PRICE_VALUES = ("68.5", "55.0", "72.0")

FORBIDDEN_KEYS = (
    "password",
    "secret",
    "token",
    "cookie",
    "api_key",
    "access_key",
    "credential",
    "authorization",
    "raw_file",
    "file_bytes",
    "file_path",
    "disk_path",
)

WORKBOOK = build_xlsx(
    [
        (
            "报价表",
            [
                HEADERS,
                ["双肩背包 A", "A-001", 68.5, "黑色", "大号", 30],
                ["双肩背包 B", "B-002", 55.0, "灰色", "小号", 12],
                ["双肩背包 C", "C-003", 72.0, "蓝色", "大号", 5],
            ],
        )
    ]
)


class FakeProducts:
    """只读商品列表的内存替身：建议阶段不得创建或修改任何正式商品。"""

    ProductStoreError = RuntimeError
    InvalidCursorError = ValueError
    DEFAULT_LIMIT = 20
    MAX_LIMIT = 100
    STATUS_ALL = "ALL"
    VALID_STATUSES = ("DRAFT", "ACTIVE", "ARCHIVED")

    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def list_products(self, scope_id, archive_status, internal_code, q, cursor, limit):
        return [_Payload(item) for item in self.items], None


class _Payload:
    def __init__(self, item: dict[str, Any]) -> None:
        self._item = item

    def to_payload(self) -> dict[str, Any]:
        return dict(self._item)


@pytest.fixture()
def suggest_admin(admin: Admin, monkeypatch: pytest.MonkeyPatch) -> Admin:  # noqa: F811
    monkeypatch.setattr(main, "products", FakeProducts())
    return admin


def suggest_body(preview_id: str, sample_id: str = SAMPLE_ID) -> dict[str, Any]:
    return {
        "preview_id": preview_id,
        "sample_id": sample_id,
        "template_version": TEMPLATE_VERSION,
        "output_contract_version": OUTPUT_CONTRACT_VERSION,
    }


def make_preview(admin: Admin, supplier_id: str, asset_id: str, mapping: dict[str, Any], key: str):
    response = admin.post(
        PREVIEW_PATH,
        {
            "supplier_id": supplier_id,
            "asset_ids": [asset_id],
            "mapping": mapping,
            "mode": "incremental",
        },
        key,
    )
    assert response.status_code == 200, response.text
    return response.json()


def headers_of(preview: dict[str, Any]) -> list[dict[str, Any]]:
    return preview["sheets"][0]["headers"]


def keys_of(payload: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(payload, dict):
        for key, value in payload.items():
            found.add(str(key).lower())
            found |= keys_of(value)
    elif isinstance(payload, list):
        for item in payload:
            found |= keys_of(item)
    return found


def setup(admin: Admin) -> tuple[str, str, dict[str, Any]]:
    supplier_id = _create_supplier(admin, "devflow-suggest-a")
    asset_id = _register_asset(admin, "ast-suggest-0001", WORKBOOK)
    preview = make_preview(admin, supplier_id, asset_id, {}, "idem-preview-1")
    return supplier_id, asset_id, preview


def test_fixture_suggestions_match_contract(suggest_admin: Admin) -> None:
    _supplier_id, _asset_id, preview = setup(suggest_admin)
    preview_id = preview["preview_id"]
    unrecognized = {
        item["raw_header"]
        for item in headers_of(preview)
        if item["decision"] == mapping_module.DECISION_UNRECOGNIZED
    }
    assert unrecognized == {"货品色号", "库存数"}

    response = suggest_admin.post(
        SUGGESTIONS_PATH, suggest_body(preview_id), "idem-suggest-1"
    )
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["suggestion_id"]
    assert body["preview_id"] == preview_id
    assert body["mode"] == "replay"
    assert body["model"]
    assert body["status"] == "succeeded"

    items = body["suggestions"]
    assert len(items) == 2
    by_header = {item["raw_header"]: item for item in items}
    assert by_header["货品色号"]["target_field"] == "option_color"
    assert by_header["货品色号"]["confidence"] == pytest.approx(0.82)
    assert by_header["库存数"]["target_field"] == "stock_quantity"
    assert by_header["库存数"]["confidence"] == pytest.approx(0.45)

    for item in items:
        assert item["column"] == HEADERS.index(item["raw_header"]) + 1
        assert item["raw_header"] in unrecognized
        assert item["source"] == "ai"
        assert item["confirmed"] is False
        assert item["low_confidence"] is (item["confidence"] < 0.6)
        assert 0 <= item["confidence"] <= 1


def test_three_rejections_never_reach_suggestions(suggest_admin: Admin) -> None:
    _supplier_id, _asset_id, preview = setup(suggest_admin)
    response = suggest_admin.post(
        SUGGESTIONS_PATH, suggest_body(preview["preview_id"]), "idem-suggest-2"
    )
    assert response.status_code == 200, response.text
    body = response.json()

    codes: dict[str, set[str]] = {}
    for item in body["rejected"]:
        assert item["raw_header"] and item["code"] and item["message"]
        codes.setdefault(item["raw_header"], set()).add(item["code"])

    assert len(body["rejected"]) == 3
    assert "INVALID_PRICE_MAPPING" in codes["拿货价"]
    assert "SUGGESTION_UNKNOWN_COLUMN" in codes["虚构列名"]
    assert "SUGGESTION_UNKNOWN_FIELD" in codes["库存数"]

    accepted = {item["raw_header"] for item in body["suggestions"]}
    assert "虚构列名" not in accepted
    for item in body["suggestions"]:
        assert item["target_field"] in mapping_module.STANDARD_FIELDS


def test_input_summary_is_minimal_and_redacted(suggest_admin: Admin) -> None:
    _supplier_id, _asset_id, preview = setup(suggest_admin)
    response = suggest_admin.post(
        SUGGESTIONS_PATH, suggest_body(preview["preview_id"]), "idem-suggest-3"
    )
    assert response.status_code == 200, response.text
    body = response.json()

    summary = body["input_summary"]
    columns = summary["columns"]
    samples = summary["sample_columns"]
    assert columns and all(name in HEADERS for name in columns)
    assert all(name in columns for name in samples)

    text = response.text
    for value in PRICE_VALUES:
        assert value not in text
    assert not (keys_of(body) & set(FORBIDDEN_KEYS))


def test_replay_miss_and_output_invalid_return_no_suggestions(suggest_admin: Admin) -> None:
    _supplier_id, _asset_id, preview = setup(suggest_admin)
    preview_id = preview["preview_id"]

    miss = suggest_admin.post(
        SUGGESTIONS_PATH, suggest_body(preview_id, MISSING_SAMPLE_ID), "idem-miss"
    )
    assert miss.status_code == 409
    assert miss.json()["code"] == "REPLAY_MISS"
    assert set(miss.json()["options"]) >= {"reselect_sample", "stop"}
    assert not miss.json().get("suggestions")

    invalid = suggest_admin.post(
        SUGGESTIONS_PATH, suggest_body(preview_id, INVALID_SAMPLE_ID), "idem-invalid"
    )
    assert invalid.status_code == 502
    assert invalid.json()["code"] == "OUTPUT_INVALID"
    assert not invalid.json().get("suggestions")

    version_miss = suggest_admin.post(
        SUGGESTIONS_PATH,
        {**suggest_body(preview_id), "template_version": "unknown-v0"},
        "idem-version-miss",
    )
    assert version_miss.status_code == 409
    assert version_miss.json()["code"] == "REPLAY_MISS"


def test_manual_mapping_still_works_after_miss_and_invalid(suggest_admin: Admin) -> None:
    supplier_id, asset_id, preview = setup(suggest_admin)
    preview_id = preview["preview_id"]
    suggest_admin.post(
        SUGGESTIONS_PATH, suggest_body(preview_id, MISSING_SAMPLE_ID), "idem-miss-2"
    )
    suggest_admin.post(
        SUGGESTIONS_PATH, suggest_body(preview_id, INVALID_SAMPLE_ID), "idem-invalid-2"
    )

    manual = make_preview(
        suggest_admin, supplier_id, asset_id, {"货品色号": "option_color"}, "idem-manual-1"
    )
    entry = next(item for item in headers_of(manual) if item["raw_header"] == "货品色号")
    assert entry["decision"] == "manual"
    assert entry["confirmed"] is True
    assert entry["target_field"] == "option_color"


def test_unconfirmed_suggestions_change_nothing(suggest_admin: Admin) -> None:
    supplier_id, asset_id, preview = setup(suggest_admin)
    before_headers = headers_of(preview)

    products_before = suggest_admin.get(PRODUCTS_PATH, {"limit": "100"}).json()["items"]
    templates_before = suggest_admin.get(
        TEMPLATES_PATH.format(supplier_id=supplier_id)
    ).json()["items"]

    response = suggest_admin.post(
        SUGGESTIONS_PATH, suggest_body(preview["preview_id"]), "idem-suggest-4"
    )
    assert response.status_code == 200, response.text

    products_after = suggest_admin.get(PRODUCTS_PATH, {"limit": "100"}).json()["items"]
    templates_after = suggest_admin.get(
        TEMPLATES_PATH.format(supplier_id=supplier_id)
    ).json()["items"]
    assert products_before == products_after
    assert templates_before == templates_after

    again = make_preview(suggest_admin, supplier_id, asset_id, {}, "idem-preview-2")
    after_headers = headers_of(again)
    assert len(after_headers) == len(before_headers)
    for before_item, after_item in zip(before_headers, after_headers):
        assert before_item == after_item


def test_idempotency_replay_and_conflict(suggest_admin: Admin) -> None:
    _supplier_id, _asset_id, preview = setup(suggest_admin)
    preview_id = preview["preview_id"]

    first = suggest_admin.post(SUGGESTIONS_PATH, suggest_body(preview_id), "idem-suggest-5")
    assert first.status_code == 200, first.text
    replay = suggest_admin.post(SUGGESTIONS_PATH, suggest_body(preview_id), "idem-suggest-5")
    assert replay.status_code == 200
    assert replay.json()["suggestion_id"] == first.json()["suggestion_id"]

    conflict = suggest_admin.post(
        SUGGESTIONS_PATH, suggest_body(preview_id, MISSING_SAMPLE_ID), "idem-suggest-5"
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"


def test_auth_csrf_and_preview_scope(suggest_admin: Admin) -> None:
    _supplier_id, _asset_id, preview = setup(suggest_admin)
    preview_id = preview["preview_id"]
    client = suggest_admin.client
    anon_client = TestClient(main.app)

    anon = anon_client.post(
        SUGGESTIONS_PATH,
        json=suggest_body(preview_id),
        headers={
            "Origin": ALLOWED_ORIGIN,
            main.CSRF_HEADER_NAME: suggest_admin.csrf,
            main.IDEMPOTENCY_HEADER_NAME: "idem-anon",
        },
    )
    assert anon.status_code == 401

    no_csrf = client.post(
        SUGGESTIONS_PATH,
        json=suggest_body(preview_id),
        headers={"Origin": ALLOWED_ORIGIN, main.IDEMPOTENCY_HEADER_NAME: "idem-nocsrf"},
    )
    assert no_csrf.status_code == 403

    unknown = suggest_admin.post(
        SUGGESTIONS_PATH, suggest_body("prv-does-not-exist"), "idem-unknown"
    )
    assert unknown.status_code == 404
    assert unknown.json()["code"] == "PREVIEW_NOT_FOUND"

    cross = suggest_admin.post(
        SUGGESTIONS_PATH,
        {**suggest_body(preview_id), "scope_id": "devflow-scope-suggest"},
        "idem-cross",
    )
    assert cross.status_code == 404
    assert cross.json()["code"] == "PREVIEW_NOT_FOUND"


def test_only_confirmed_mapping_is_reused(suggest_admin: Admin) -> None:
    supplier_id, asset_id, preview = setup(suggest_admin)
    suggest_admin.post(
        SUGGESTIONS_PATH, suggest_body(preview["preview_id"]), "idem-suggest-6"
    )

    final = make_preview(
        suggest_admin, supplier_id, asset_id, {"货品色号": "option_color"}, "idem-final"
    )
    full_mapping = {
        item["raw_header"]: item["target_field"] for item in headers_of(final)
    }
    saved = suggest_admin.post(
        TEMPLATES_PATH.format(supplier_id=supplier_id),
        {"preview_id": final["preview_id"], "mapping": full_mapping},
        "idem-save",
    )
    assert saved.status_code == 201, saved.text
    assert saved.json()["version"] == 1

    reuse = make_preview(suggest_admin, supplier_id, asset_id, {}, "idem-reuse")
    assert reuse["template"]["applied"] is True
    entries = {item["raw_header"]: item for item in headers_of(reuse)}
    assert entries["货品色号"]["decision"] == "template"
    assert entries["货品色号"]["confirmed"] is True
    assert entries["货品色号"]["target_field"] == "option_color"
    # 未经人工确认的 AI 建议不得被复用。
    assert entries["库存数"]["target_field"] != "stock_quantity"


def test_missing_idempotency_key_is_rejected(suggest_admin: Admin) -> None:
    _supplier_id, _asset_id, preview = setup(suggest_admin)
    response = suggest_admin.client.post(
        SUGGESTIONS_PATH,
        json=suggest_body(preview["preview_id"]),
        headers={"Origin": ALLOWED_ORIGIN, main.CSRF_HEADER_NAME: suggest_admin.csrf},
    )
    assert response.status_code == 400
    assert json.loads(response.text)["code"] == "missing_idempotency_key"

def test_manual_columns_never_get_suggestions(suggest_admin: Admin) -> None:
    """人工决定的列不得再出现在建议里；只有仍未识别的列才给建议。"""
    supplier_id, asset_id, _preview = setup(suggest_admin)
    manual_preview = make_preview(
        suggest_admin,
        supplier_id,
        asset_id,
        {"货品色号": "option_color"},
        "idem-preview-manual",
    )
    entry = next(
        item for item in headers_of(manual_preview) if item["raw_header"] == "货品色号"
    )
    assert entry["decision"] == "manual" and entry["confirmed"] is True

    response = suggest_admin.post(
        SUGGESTIONS_PATH,
        suggest_body(manual_preview["preview_id"]),
        "idem-suggest-manual",
    )
    assert response.status_code == 200, response.text
    body = response.json()
    suggested = {item["raw_header"] for item in body["suggestions"]}
    assert "货品色号" not in suggested
    assert suggested == {"库存数"}
    assert body["input_summary"]["columns"] == ["库存数"]


def test_template_and_rule_columns_never_get_suggestions(suggest_admin: Admin) -> None:
    """已确认模板与规则命中的列不得出现在建议里；全部已定时不给任何建议。"""
    supplier_id, asset_id, preview = setup(suggest_admin)
    full_mapping = {
        item["raw_header"]: item["target_field"] for item in headers_of(preview)
    }
    saved = suggest_admin.post(
        TEMPLATES_PATH.format(supplier_id=supplier_id),
        {"preview_id": preview["preview_id"], "mapping": full_mapping},
        "idem-save-full",
    )
    assert saved.status_code == 201, saved.text

    applied = make_preview(suggest_admin, supplier_id, asset_id, {}, "idem-preview-applied")
    assert applied["template"]["applied"] is True
    assert all(
        item["decision"] in ("template", "rule") for item in headers_of(applied)
    )

    response = suggest_admin.post(
        SUGGESTIONS_PATH, suggest_body(applied["preview_id"]), "idem-suggest-template"
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["suggestions"] == []
    assert body["input_summary"]["columns"] == []
    # 三类拒绝与本次预览的判定无关，仍然齐全。
    codes = {item["raw_header"]: item["code"] for item in body["rejected"]}
    assert codes["拿货价"] == "INVALID_PRICE_MAPPING"
    assert codes["虚构列名"] == "SUGGESTION_UNKNOWN_COLUMN"
    assert codes["库存数"] == "SUGGESTION_UNKNOWN_FIELD"
