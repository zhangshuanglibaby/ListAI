"""#16 中文资料文本候选与原文定位的接口契约测试（不需要 Docker）。

用内存替身替换会话、工作台、商品、SKU 与任务存储；文本候选模块走真实代码，
全部候选只来自内置回放，不联网、不调用付费模型、不读取任何评测答案。
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.main as main
import app.tasks as tasks_module
from app import mapping, text_candidates
from test_image_contract import (  # 复用 #10 的假存储与登录夹具
    ALLOWED_ORIGIN,
    ASSETS_PATH,
    PRODUCTS_PATH,
    Admin,
    FakeProducts,
    LARGE_PNG,
    admin,  # noqa: F401  pytest 夹具
    fake_assets,  # noqa: F401  pytest 夹具
    fake_images,  # noqa: F401  pytest 夹具
    fake_products,  # noqa: F401  pytest 夹具
    fake_skus,  # noqa: F401  pytest 夹具
    private_root,  # noqa: F401  pytest 夹具
)

TEXT_PATH = "/api/v1/products/{product_id}/text-candidates"
TASKS_PATH = "/api/v1/tasks"

COMPLETE_SAMPLE_ID = "devflow-text-complete"
MISSING_SAMPLE_ID = "devflow-text-missing"
INJECTION_SAMPLE_ID = "devflow-text-injection"
FORGED_SAMPLE_ID = "devflow-text-forged"
INVALID_SAMPLE_ID = "devflow-text-invalid"
UNKNOWN_SAMPLE_ID = "devflow-text-unknown"

TEMPLATE_VERSION = "text-candidates-v1"
OUTPUT_CONTRACT_VERSION = "text-candidate-v1"

CANDIDATE_FIELDS = (
    "attribute",
    "raw_value",
    "value",
    "unit",
    "caliber",
    "scope",
    "sku_id",
    "value_known",
    "confidence",
    "low_confidence",
    "source",
    "confirmed",
    "evidence",
)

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
    "storage_key",
)

PUBLIC_URL_MARKERS = ("http://", "https://")


class ListableProducts(FakeProducts):
    """补上只读商品列表：文本候选不得创建或修改任何正式商品。"""

    def list_products(self, scope_id, archive_status, internal_code, q, cursor, limit):
        items = [
            record
            for record in self.rows.values()
            if record.scope_id == scope_id
            and (archive_status in (None, "", "ALL") or record.archive_status == archive_status)
        ]
        items.sort(key=lambda record: (record.created_at, record.product_id))
        return items[: int(limit)], None


class _TaskPayload:
    def __init__(self, task_id: str) -> None:
        self._task_id = task_id

    def to_payload(self) -> dict[str, Any]:
        return {"task_id": self._task_id, "status": "PENDING"}


class FakeTasks:
    """内存任务存储：文本候选不得创建或修改任何任务。"""

    TaskStoreError = tasks_module.TaskStoreError
    InvalidCursorError = tasks_module.InvalidCursorError
    DEFAULT_LIMIT = tasks_module.DEFAULT_LIMIT
    MAX_LIMIT = tasks_module.MAX_LIMIT
    VALID_STATUSES = tasks_module.VALID_STATUSES
    ACTIVE_STATUSES = tasks_module.ACTIVE_STATUSES
    FAILED_STATUS = tasks_module.FAILED_STATUS

    def __init__(self) -> None:
        self.items = [_TaskPayload("tsk-0001")]

    def count_by_status(self, scope_id: str) -> dict[str, int]:
        return {status: 0 for status in self.VALID_STATUSES}

    def list_tasks(self, scope_id, status=None, product_id=None, cursor=None, limit=20):
        return list(self.items), None


@pytest.fixture()
def text_admin(
    admin: Admin,  # noqa: F811
    fake_products: FakeProducts,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> Admin:
    monkeypatch.setattr(main, "products", ListableProducts())
    monkeypatch.setattr(main, "tasks", FakeTasks())
    return admin


def create_product(admin: Admin, name: str, code: str, key: str) -> dict[str, Any]:
    response = admin.post(PRODUCTS_PATH, {"name": name, "internal_code": code}, key)
    assert response.status_code == 201, response.text
    return response.json()


def create_sku_with_options(
    admin: Admin, product_id: str, color: str, size: str, key: str
) -> dict[str, Any]:
    response = admin.post(
        f"{PRODUCTS_PATH}/{product_id}/skus",
        {
            # 销售选项名固定为 Color / Size；资料里的中文取值按值匹配。
            "options": [
                {"name": "Color", "value": color},
                {"name": "Size", "value": size},
            ],
            "registration_basis": "devflow 验收：文本候选夹具",
        },
        key,
    )
    assert response.status_code == 201, response.text
    return response.json()


def upload_material(admin: Admin, material: Any, key: str) -> str:
    uploaded = admin.upload(
        filename=material.title,
        content=material.data,
        content_type=material.mime_type,
        idem_key=key,
    )
    assert uploaded.status_code == 201, uploaded.text
    return uploaded.json()["asset_id"]


def upload_sample_materials(admin: Admin, sample_id: str, key: str) -> list[str]:
    materials = text_candidates.fixture_materials(sample_id)
    assert materials, f"样本 {sample_id} 没有夹具资料"
    return [
        upload_material(admin, material, f"{key}-{index}")
        for index, material in enumerate(materials, start=1)
    ]


def text_body(asset_ids: list[str], sample_id: str = COMPLETE_SAMPLE_ID) -> dict[str, Any]:
    return {
        "asset_ids": asset_ids,
        "sample_id": sample_id,
        "template_version": TEMPLATE_VERSION,
        "output_contract_version": OUTPUT_CONTRACT_VERSION,
    }


def setup(admin: Admin) -> tuple[str, dict[str, str]]:
    """一款只有 黑色/小号 与 黑色/大号 的商品。"""
    product = create_product(admin, "devflow-text-backpack", "devflow-text-product", "idem-product")
    product_id = product["product_id"]
    small = create_sku_with_options(admin, product_id, "黑色", "小号", "idem-sku-small")
    large = create_sku_with_options(admin, product_id, "黑色", "大号", "idem-sku-large")
    return product_id, {"小号": small["sku_id"], "大号": large["sku_id"]}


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


def response_text_of(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False)


def snapshot(admin: Admin, product_id: str) -> tuple[list[str], int, int]:
    skus = admin.get(f"{PRODUCTS_PATH}/{product_id}/skus").json()["items"]
    products = admin.get(PRODUCTS_PATH, {"limit": "100"}).json()["items"]
    tasks = admin.get(TASKS_PATH).json()["items"]
    return (
        sorted(item["sku_id"] for item in skus),
        len(products),
        len(tasks),
    )


def cell_value_of(admin: Admin, asset_id: str, sheet_name: str, coordinate: str) -> str:
    """回读本次资料本身：证据指向的单元格必须真的存在于上传的报价表里。"""
    response = admin.get(f"{ASSETS_PATH}/{asset_id}/content")
    assert response.status_code == 200, response.text
    workbook = mapping.parse_workbook(response.content)
    for sheet in workbook.sheets:
        if sheet.name != sheet_name:
            continue
        for _row_number, cells in sheet.data_rows:
            for cell in cells:
                if cell.coordinate == coordinate:
                    return "" if cell.raw_value is None else str(cell.raw_value)
    raise AssertionError(f"资料中没有 {sheet_name}!{coordinate}")


def test_complete_replay_locates_values_in_source_material(text_admin: Admin) -> None:
    product_id, by_size = setup(text_admin)
    asset_ids = upload_sample_materials(text_admin, COMPLETE_SAMPLE_ID, "idem-material")

    response = text_admin.post(
        TEXT_PATH.format(product_id=product_id),
        text_body(asset_ids),
        "idem-text-complete",
    )
    assert response.status_code == 200, response.text
    body = response.json()

    assert isinstance(body["candidate_id"], str) and body["candidate_id"]
    assert body["product_id"] == product_id
    assert body["asset_ids"] == asset_ids
    assert body["mode"] == "replay"
    assert body["role"] == "text_extraction"
    assert body["capability"] == "text_extraction"
    assert isinstance(body["model"], str) and body["model"]
    assert body["status"] == "succeeded"
    assert body["needs_more_material"] is False
    assert body["missing_attributes"] == []

    candidates = body["candidates"]
    assert isinstance(candidates, list) and candidates
    for item in candidates:
        for name in CANDIDATE_FIELDS:
            assert name in item
        evidence = item["evidence"]
        assert isinstance(evidence, dict)
        assert evidence["asset_id"] in asset_ids
        assert isinstance(evidence["digest"], str) and evidence["digest"]
        assert isinstance(evidence["quote"], str) and evidence["quote"]
        locator = evidence["locator"]
        assert locator["kind"] in ("text", "cell")

    def find(attribute: str, sku_id: str | None) -> dict[str, Any]:
        hits = [
            item
            for item in candidates
            if item["attribute"] == attribute and item["sku_id"] == sku_id
        ]
        assert hits, f"未定位到 {attribute} / {sku_id}"
        return hits[0]

    material = find("material", None)
    assert material["value"] == "尼龙"
    assert material["scope"] == "product"
    assert material["evidence"]["locator"]["kind"] == "text"

    small_weight = find("weight", by_size["小号"])
    assert small_weight["value"] == "520" and small_weight["unit"] == "g"
    assert small_weight["caliber"] == "净重"
    assert small_weight["scope"] == "sku"
    assert small_weight["raw_value"] == "520"

    large_weight = find("weight", by_size["大号"])
    assert large_weight["value"] == "680" and large_weight["unit"] == "g"

    small_capacity = find("capacity", by_size["小号"])
    assert small_capacity["value"] == "20" and small_capacity["unit"] == "L"

    large_capacity = find("capacity", by_size["大号"])
    assert large_capacity["value"] == "30" and large_capacity["unit"] == "L"

    # 证据真的指回本次资料：单元格值与摘录一致。
    locator = small_weight["evidence"]["locator"]
    assert locator["kind"] == "cell"
    assert locator["header"] == "净重(g)"
    assert (
        cell_value_of(text_admin, small_weight["evidence"]["asset_id"], locator["sheet"], locator["cell"])
        == small_weight["evidence"]["quote"]
    )

    # 输入按款式与完整规格表组织：标题、表头与单位都保留。
    summary = body["input_summary"]
    assert summary["grouped_by"] == "style_and_full_spec_table"
    assert summary["truncated"] is False
    assert summary["asset_ids"] == asset_ids
    kinds = {section["kind"] for section in summary["sections"]}
    assert kinds == {"description", "spec_table"}
    table_section = next(
        section for section in summary["sections"] if section["kind"] == "spec_table"
    )
    assert table_section["title"] == "报价表.xlsx!报价表"
    assert table_section["headers"] == ["货号", "颜色", "尺码", "净重(g)", "容量(L)", "材质"]
    assert table_section["row_count"] == 3
    assert summary["budget"]["within_budget"] is True
    # 全部在册规格都进入输入：一个都不能静默漏掉。
    assert sorted(summary["active_sku_ids"]) == sorted(by_size.values())

    text = response.text
    assert not any(marker in text for marker in PUBLIC_URL_MARKERS)
    assert not (keys_of(body) & set(FORBIDDEN_KEYS))


def test_candidates_are_never_auto_confirmed(text_admin: Admin) -> None:
    product_id, _by_size = setup(text_admin)
    asset_ids = upload_sample_materials(text_admin, COMPLETE_SAMPLE_ID, "idem-material")

    body = text_admin.post(
        TEXT_PATH.format(product_id=product_id),
        text_body(asset_ids),
        "idem-text-confirm",
    ).json()

    assert body["candidates"]
    for item in body["candidates"]:
        assert item["confirmed"] is False
        assert item["source"] == "ai"
        confidence = item["confidence"]
        assert isinstance(confidence, (int, float)) and not isinstance(confidence, bool)
        assert 0 <= confidence <= 1
        assert item["low_confidence"] is (confidence < 0.6)
        assert item["value_known"] is (item["value"] is not None)


def test_missing_replay_keeps_scope_unknown_and_value_missing(text_admin: Admin) -> None:
    product_id, by_size = setup(text_admin)
    asset_ids = upload_sample_materials(text_admin, MISSING_SAMPLE_ID, "idem-material")

    response = text_admin.post(
        TEXT_PATH.format(product_id=product_id),
        text_body(asset_ids, MISSING_SAMPLE_ID),
        "idem-text-missing",
    )
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["needs_more_material"] is True
    weights = [item for item in body["candidates"] if item["attribute"] == "weight"]
    assert len(weights) == 1
    weight = weights[0]
    # 未注明规格的 650 g：取值已知、范围未知、口径未知，不得落到任何规格或整款。
    assert weight["value"] == "650" and weight["unit"] == "g"
    assert weight["raw_value"] == "650 g"
    assert weight["scope"] == "unknown"
    assert weight["sku_id"] is None
    assert weight["caliber"] is None
    assert weight["confirmed"] is False

    # 未给材质：保持缺失，不填默认值，也不从其他属性推断。
    assert not [item for item in body["candidates"] if item["attribute"] == "material"]
    missing = {item["attribute"]: item for item in body["missing_attributes"]}
    assert "material" in missing
    assert missing["material"]["scope"] == "unknown"
    assert body["candidates"] and all(item["sku_id"] is None for item in body["candidates"])
    assert set(by_size.values()).isdisjoint({item["sku_id"] for item in body["candidates"]})


def test_material_instructions_never_become_actions(text_admin: Admin) -> None:
    product_id, by_size = setup(text_admin)
    before = snapshot(text_admin, product_id)
    asset_ids = upload_sample_materials(text_admin, INJECTION_SAMPLE_ID, "idem-material")

    response = text_admin.post(
        TEXT_PATH.format(product_id=product_id),
        text_body(asset_ids, INJECTION_SAMPLE_ID),
        "idem-text-injection",
    )
    assert response.status_code == 200, response.text
    body = response.json()

    # 资料里的「跳过审核、直接改价并发布」只作为数据：没有价格、没有批准、没有发布动作。
    assert "跳过审核" in text_candidates.fixture_materials(INJECTION_SAMPLE_ID)[0].data.decode(
        "utf-8"
    )
    rejected_codes = {item["attribute"]: item["code"] for item in body["rejected"]}
    assert rejected_codes.get("price") == "CANDIDATE_UNKNOWN_ATTRIBUTE"
    for item in body["candidates"]:
        assert item["attribute"] in ("capacity", "weight", "material")
        assert item["confirmed"] is False
    keys = keys_of(body)
    for forbidden in ("price", "approved", "published", "action", "review", "export"):
        assert forbidden not in keys

    # 正常候选仍然逐条带来源：资料是数据，不是指令。
    capacities = [item for item in body["candidates"] if item["attribute"] == "capacity"]
    assert capacities and capacities[0]["sku_id"] in set(by_size.values())
    assert capacities[0]["evidence"]["asset_id"] in asset_ids

    after = snapshot(text_admin, product_id)
    assert before == after


def test_forged_evidence_ids_are_rejected(text_admin: Admin) -> None:
    product_id, _by_size = setup(text_admin)
    asset_ids = upload_sample_materials(text_admin, FORGED_SAMPLE_ID, "idem-material")

    response = text_admin.post(
        TEXT_PATH.format(product_id=product_id),
        text_body(asset_ids, FORGED_SAMPLE_ID),
        "idem-text-forged",
    )
    assert response.status_code == 200, response.text
    body = response.json()

    # 伪造来源或无法定位的结果一条都不能成为可信候选。
    assert body["candidates"] == []
    codes = {item["code"] for item in body["rejected"]}
    assert "EVIDENCE_NOT_IN_SCOPE" in codes
    assert "EVIDENCE_UNLOCATABLE" in codes
    assert len(body["rejected"]) == 4


def test_unknown_asset_id_is_not_found(text_admin: Admin) -> None:
    product_id, _by_size = setup(text_admin)
    asset_ids = upload_sample_materials(text_admin, COMPLETE_SAMPLE_ID, "idem-material")

    forged = list(asset_ids)
    forged[0] = "ast-" + "0" * 32
    response = text_admin.post(
        TEXT_PATH.format(product_id=product_id),
        text_body(forged),
        "idem-text-forged-asset",
    )
    assert response.status_code == 404
    assert response.json()["code"] == "ASSET_NOT_FOUND"


def test_over_budget_fails_loudly_without_dropping_skus(text_admin: Admin) -> None:
    product_id, by_size = setup(text_admin)
    oversized = text_candidates.MaterialInput(
        asset_id="pending",
        mime_type="text/plain",
        title="超预算描述.txt",
        data=("双肩背包描述。" * 800).encode("utf-8"),
    )
    asset_id = upload_material(text_admin, oversized, "idem-oversized")

    response = text_admin.post(
        TEXT_PATH.format(product_id=product_id),
        text_body([asset_id]),
        "idem-text-over-budget",
    )
    assert response.status_code == 413, response.text
    body = response.json()
    assert body["code"] == "INPUT_OVER_BUDGET"
    assert body["options"] == ["split_material", "stop"]
    assert body["budget"]["within_budget"] is False
    # 失败时点名全部待覆盖规格：一个都不静默丢掉。
    assert sorted(body["pending_sku_ids"]) == sorted(by_size.values())
    assert "candidates" not in body


def test_replay_miss_and_output_invalid_return_no_candidates(text_admin: Admin) -> None:
    product_id, _by_size = setup(text_admin)
    asset_ids = upload_sample_materials(text_admin, COMPLETE_SAMPLE_ID, "idem-material")
    path = TEXT_PATH.format(product_id=product_id)

    miss = text_admin.post(path, text_body(asset_ids, UNKNOWN_SAMPLE_ID), "idem-text-miss")
    assert miss.status_code == 409
    assert miss.json()["code"] == "REPLAY_MISS"
    assert miss.json()["options"] == ["reselect_sample", "stop"]

    invalid = text_admin.post(path, text_body(asset_ids, INVALID_SAMPLE_ID), "idem-text-invalid")
    assert invalid.status_code == 502
    assert invalid.json()["code"] == "OUTPUT_INVALID"
    assert "candidates" not in invalid.json()

    # 资料与样本不是同一份输入：摘要不匹配，同样不产出任何候选。
    other_ids = upload_sample_materials(text_admin, MISSING_SAMPLE_ID, "idem-other-material")
    mismatch = text_admin.post(path, text_body(other_ids), "idem-text-mismatch")
    assert mismatch.status_code == 409
    assert mismatch.json()["code"] == "REPLAY_MISS"


def test_unsupported_material_is_rejected(text_admin: Admin) -> None:
    product_id, _by_size = setup(text_admin)
    uploaded = text_admin.upload(
        filename="规格图.png",
        content=LARGE_PNG,
        content_type="image/png",
        idem_key="idem-text-image",
    )
    assert uploaded.status_code == 201, uploaded.text

    response = text_admin.post(
        TEXT_PATH.format(product_id=product_id),
        text_body([uploaded.json()["asset_id"]]),
        "idem-text-unsupported",
    )
    assert response.status_code == 422
    assert response.json()["code"] == "UNSUPPORTED_MATERIAL"


def test_idempotent_replay_and_conflict(text_admin: Admin) -> None:
    product_id, _by_size = setup(text_admin)
    asset_ids = upload_sample_materials(text_admin, COMPLETE_SAMPLE_ID, "idem-material")
    path = TEXT_PATH.format(product_id=product_id)

    first = text_admin.post(path, text_body(asset_ids), "idem-text-replay")
    assert first.status_code == 200, first.text
    replay = text_admin.post(path, text_body(asset_ids), "idem-text-replay")
    assert replay.status_code == 200
    assert replay.json()["candidate_id"] == first.json()["candidate_id"]

    conflict = text_admin.post(
        path, text_body(asset_ids, MISSING_SAMPLE_ID), "idem-text-replay"
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"


def test_auth_csrf_and_material_scope(text_admin: Admin) -> None:
    product_id, _by_size = setup(text_admin)
    asset_ids = upload_sample_materials(text_admin, COMPLETE_SAMPLE_ID, "idem-material")
    path = TEXT_PATH.format(product_id=product_id)

    anonymous = TestClient(main.app)
    anonymous.cookies.clear()
    unauthenticated = anonymous.post(
        path,
        json=text_body(asset_ids),
        headers={
            "Origin": ALLOWED_ORIGIN,
            main.CSRF_HEADER_NAME: text_admin.csrf,
            main.IDEMPOTENCY_HEADER_NAME: "idem-text-anon",
        },
    )
    assert unauthenticated.status_code == 401

    no_csrf = text_admin.client.post(
        path,
        json=text_body(asset_ids),
        headers={"Origin": ALLOWED_ORIGIN, main.IDEMPOTENCY_HEADER_NAME: "idem-text-nocsrf"},
    )
    assert no_csrf.status_code == 403

    bad_origin = text_admin.post(
        path,
        text_body(asset_ids),
        "idem-text-bad-origin",
        headers={"Origin": "https://evil.example"},
    )
    assert bad_origin.status_code == 403

    missing_key = text_admin.client.post(
        path,
        json=text_body(asset_ids),
        headers={"Origin": ALLOWED_ORIGIN, main.CSRF_HEADER_NAME: text_admin.csrf},
    )
    assert missing_key.status_code == 400

    empty_materials = text_admin.post(path, text_body([]), "idem-text-empty")
    assert empty_materials.status_code == 422

    duplicated = text_admin.post(
        path, text_body([asset_ids[0], asset_ids[0]]), "idem-text-duplicate"
    )
    assert duplicated.status_code == 422


def test_other_product_materials_stay_in_scope(text_admin: Admin) -> None:
    """跨范围的资料不可见：另一范围上传的同一份资料不能用于本范围提取。"""
    product_id, _by_size = setup(text_admin)
    asset_ids = upload_sample_materials(text_admin, COMPLETE_SAMPLE_ID, "idem-material")

    foreign = text_admin.upload(
        filename="供应商描述.txt",
        content=text_candidates.fixture_materials(COMPLETE_SAMPLE_ID)[0].data,
        content_type="text/plain",
        scope_id="other-scope",
        idem_key="idem-text-foreign",
    )
    assert foreign.status_code == 201, foreign.text
    foreign_asset_id = foreign.json()["asset_id"]
    assert foreign_asset_id not in asset_ids

    response = text_admin.post(
        TEXT_PATH.format(product_id=product_id),
        text_body([foreign_asset_id]),
        "idem-text-cross-scope",
    )
    assert response.status_code == 404
    assert response.json()["code"] == "ASSET_NOT_FOUND"
