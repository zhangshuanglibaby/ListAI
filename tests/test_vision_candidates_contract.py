"""#17 详情图片与规格参数表视觉候选的接口契约测试（不需要 Docker）。

用内存替身替换会话、工作台、商品、SKU、图片关联与任务存储；视觉候选模块走真实代码，
全部候选只来自内置回放，不联网、不上传图片。
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.main as main
import app.tasks as tasks_module
from test_image_contract import (  # 复用 #10 的假存储与登录夹具
    ALLOWED_ORIGIN,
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

VISION_PATH = "/api/v1/products/{product_id}/vision-candidates"
TASKS_PATH = "/api/v1/tasks"
ASSETS_PATH = "/api/v1/assets"

CLEAR_SAMPLE_ID = "devflow-vision-clear"
BLURRY_SAMPLE_ID = "devflow-vision-blurry"
NOCOORD_SAMPLE_ID = "devflow-vision-nocoord"
MISSING_SAMPLE_ID = "devflow-vision-missing"
INVALID_SAMPLE_ID = "devflow-vision-invalid"

TEMPLATE_VERSION = "vision-candidates-v1"
OUTPUT_CONTRACT_VERSION = "vision-candidate-v1"

CANDIDATE_FIELDS = (
    "attribute",
    "value",
    "unit",
    "sku_id",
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
)

PUBLIC_URL_MARKERS = ("http://", "https://")


class ListableProducts(FakeProducts):
    """补上只读商品列表：视觉候选不得创建或修改任何正式商品。"""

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
    """内存任务存储：视觉候选不得创建或修改任何任务。"""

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
def vision_admin(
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
            "options": [
                {"name": "Color", "value": color},
                {"name": "Size", "value": size},
            ],
            "registration_basis": "devflow 验收：视觉候选夹具",
        },
        key,
    )
    assert response.status_code == 201, response.text
    return response.json()


def attach_size_chart(admin: Admin, product_id: str, key: str) -> dict[str, Any]:
    uploaded = admin.upload(
        filename="规格参数表.png",
        content=LARGE_PNG,
        content_type="image/png",
        idem_key=f"{key}-asset",
    )
    assert uploaded.status_code == 201, uploaded.text
    linked = admin.post(
        f"{PRODUCTS_PATH}/{product_id}/images",
        {
            "asset_id": uploaded.json()["asset_id"],
            "target_type": "product",
            "sku_id": None,
            "purpose": "size_chart",
        },
        f"{key}-image",
    )
    assert linked.status_code == 201, linked.text
    return linked.json()


def vision_body(image_id: str, sample_id: str = CLEAR_SAMPLE_ID) -> dict[str, Any]:
    return {
        "image_id": image_id,
        "sample_id": sample_id,
        "template_version": TEMPLATE_VERSION,
        "output_contract_version": OUTPUT_CONTRACT_VERSION,
    }


def setup(admin: Admin) -> tuple[str, str, dict[str, str]]:
    """一款只有 Black/Small 与 Black/Large 的商品，外加一张规格参数表图片。"""
    product = create_product(admin, "devflow-vision-backpack", "devflow-vision-product", "idem-product")
    product_id = product["product_id"]
    small = create_sku_with_options(admin, product_id, "Black", "Small", "idem-sku-small")
    large = create_sku_with_options(admin, product_id, "Black", "Large", "idem-sku-large")
    image = attach_size_chart(admin, product_id, "idem-size-chart")
    by_size = {"Small": small["sku_id"], "Large": large["sku_id"]}
    return product_id, image["image_id"], by_size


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


def snapshot(admin: Admin, product_id: str) -> tuple[list[str], int, int]:
    skus = admin.get(f"{PRODUCTS_PATH}/{product_id}/skus").json()["items"]
    products = admin.get(PRODUCTS_PATH, {"limit": "100"}).json()["items"]
    tasks = admin.get(TASKS_PATH).json()["items"]
    return (
        sorted(item["sku_id"] for item in skus),
        len(products),
        len(tasks),
    )


def test_clear_replay_locates_values_on_registered_skus(vision_admin: Admin) -> None:
    product_id, image_id, by_size = setup(vision_admin)

    response = vision_admin.post(
        VISION_PATH.format(product_id=product_id),
        vision_body(image_id),
        "idem-vision-clear",
    )
    assert response.status_code == 200, response.text
    body = response.json()

    assert isinstance(body["candidate_id"], str) and body["candidate_id"]
    assert body["product_id"] == product_id
    assert body["image_id"] == image_id
    assert body["mode"] == "replay"
    assert body["role"] == "vision"
    assert isinstance(body["model"], str) and body["model"]
    assert body["status"] == "succeeded"
    assert isinstance(body["rejected"], list)
    assert isinstance(body["needs_more_material"], bool)
    assert body["needs_more_material"] is False

    summary = body["input_summary"]
    assert summary["image_id"] == image_id
    assert summary["local_snapshot"] is True
    assert summary.get("public_url") is None

    candidates = body["candidates"]
    assert isinstance(candidates, list) and candidates

    for item in candidates:
        for name in CANDIDATE_FIELDS:
            assert name in item
        evidence = item["evidence"]
        assert isinstance(evidence, dict)
        assert "region" in evidence and "text" in evidence
        assert isinstance(evidence["text"], str) and evidence["text"]
        assert evidence["region"] is None or isinstance(evidence["region"], dict)

    def find(attribute: str, sku_id: str) -> dict[str, Any]:
        hits = [
            item
            for item in candidates
            if item["attribute"] == attribute and item["sku_id"] == sku_id
        ]
        assert hits, f"未定位到 {attribute} / {sku_id}"
        return hits[0]

    small_capacity = find("capacity", by_size["Small"])
    assert small_capacity["value"] == "20" and isinstance(small_capacity["value"], str)
    assert small_capacity["unit"] == "L"

    small_weight = find("weight", by_size["Small"])
    assert small_weight["value"] == "520" and isinstance(small_weight["value"], str)
    assert small_weight["unit"] == "g"

    large_capacity = find("capacity", by_size["Large"])
    assert large_capacity["value"] == "30" and isinstance(large_capacity["value"], str)
    assert large_capacity["unit"] == "L"

    large_weight = find("weight", by_size["Large"])
    assert large_weight["value"] == "680" and isinstance(large_weight["value"], str)
    assert large_weight["unit"] == "g"

    # 清晰表带可信坐标：有区域对象。
    assert isinstance(small_capacity["evidence"]["region"], dict)

    text = response.text
    assert not any(marker in text for marker in PUBLIC_URL_MARKERS)
    assert not (keys_of(body) & set(FORBIDDEN_KEYS))


def test_candidates_are_never_auto_confirmed(vision_admin: Admin) -> None:
    product_id, image_id, _by_size = setup(vision_admin)
    body = vision_admin.post(
        VISION_PATH.format(product_id=product_id),
        vision_body(image_id),
        "idem-vision-confirm",
    ).json()

    assert body["candidates"]
    for item in body["candidates"]:
        assert item["confirmed"] is False
        assert item["source"] == "ai"
        confidence = item["confidence"]
        assert isinstance(confidence, (int, float)) and not isinstance(confidence, bool)
        assert 0 <= confidence <= 1
        assert item["low_confidence"] is (confidence < 0.6)


def test_blurry_replay_keeps_unknown_and_asks_for_more_material(vision_admin: Admin) -> None:
    product_id, image_id, _by_size = setup(vision_admin)

    response = vision_admin.post(
        VISION_PATH.format(product_id=product_id),
        vision_body(image_id, BLURRY_SAMPLE_ID),
        "idem-vision-blurry",
    )
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["needs_more_material"] is True
    assert body["candidates"]
    for item in body["candidates"]:
        if item["attribute"] in ("capacity", "weight"):
            assert item["value"] is None
            assert item["unit"] is None
        assert item["confirmed"] is False


def test_nocoord_replay_never_forges_a_box(vision_admin: Admin) -> None:
    product_id, image_id, _by_size = setup(vision_admin)

    response = vision_admin.post(
        VISION_PATH.format(product_id=product_id),
        vision_body(image_id, NOCOORD_SAMPLE_ID),
        "idem-vision-nocoord",
    )
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["image_id"] == image_id
    assert body["candidates"]
    for item in body["candidates"]:
        evidence = item["evidence"]
        assert evidence["region"] is None
        assert isinstance(evidence["text"], str) and evidence["text"]


def test_images_never_add_specs_and_trigger_no_action(vision_admin: Admin) -> None:
    product_id, image_id, by_size = setup(vision_admin)
    before = snapshot(vision_admin, product_id)

    body = vision_admin.post(
        VISION_PATH.format(product_id=product_id),
        vision_body(image_id),
        "idem-vision-side-effects",
    ).json()

    known = set(by_size.values())
    for item in body["candidates"]:
        assert item["sku_id"] is None or item["sku_id"] in known
    # 不得出现未登记的蓝色小号
    assert "Blue" not in response_text_of(body)

    after = snapshot(vision_admin, product_id)
    assert before == after


def response_text_of(payload: Any) -> str:
    import json

    return json.dumps(payload, ensure_ascii=False)


def test_replay_miss_and_output_invalid_return_no_candidates(vision_admin: Admin) -> None:
    product_id, image_id, _by_size = setup(vision_admin)
    path = VISION_PATH.format(product_id=product_id)

    miss = vision_admin.post(
        path, vision_body(image_id, MISSING_SAMPLE_ID), "idem-vision-miss"
    )
    assert miss.status_code == 409
    assert miss.json()["code"] == "REPLAY_MISS"
    assert set(miss.json()["options"]) >= {"reselect_sample", "stop"}
    assert not miss.json().get("candidates")

    version_miss = vision_admin.post(
        path,
        {**vision_body(image_id), "template_version": "vision-candidates-v0"},
        "idem-vision-version-miss",
    )
    assert version_miss.status_code == 409
    assert version_miss.json()["code"] == "REPLAY_MISS"

    invalid = vision_admin.post(
        path, vision_body(image_id, INVALID_SAMPLE_ID), "idem-vision-invalid"
    )
    assert invalid.status_code == 502
    assert invalid.json()["code"] == "OUTPUT_INVALID"
    assert not invalid.json().get("candidates")


def test_idempotent_replay_and_conflict(vision_admin: Admin) -> None:
    product_id, image_id, _by_size = setup(vision_admin)
    path = VISION_PATH.format(product_id=product_id)

    first = vision_admin.post(path, vision_body(image_id), "idem-vision-replay")
    assert first.status_code == 200, first.text
    replay = vision_admin.post(path, vision_body(image_id), "idem-vision-replay")
    assert replay.status_code == 200
    assert replay.json()["candidate_id"] == first.json()["candidate_id"]

    conflict = vision_admin.post(
        path, vision_body(image_id, BLURRY_SAMPLE_ID), "idem-vision-replay"
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"


def test_auth_csrf_and_image_scope(vision_admin: Admin) -> None:
    product_id, image_id, _by_size = setup(vision_admin)
    path = VISION_PATH.format(product_id=product_id)

    anonymous = TestClient(main.app)
    anonymous.cookies.clear()
    unauthenticated = anonymous.post(
        path,
        json=vision_body(image_id),
        headers={
            "Origin": ALLOWED_ORIGIN,
            main.CSRF_HEADER_NAME: vision_admin.csrf,
            main.IDEMPOTENCY_HEADER_NAME: "idem-vision-anon",
        },
    )
    assert unauthenticated.status_code == 401

    no_csrf = vision_admin.client.post(
        path,
        json=vision_body(image_id),
        headers={"Origin": ALLOWED_ORIGIN, main.IDEMPOTENCY_HEADER_NAME: "idem-vision-nocsrf"},
    )
    assert no_csrf.status_code == 403

    bad_origin = vision_admin.post(
        path,
        vision_body(image_id),
        "idem-vision-bad-origin",
        headers={"Origin": "https://evil.example"},
    )
    assert bad_origin.status_code == 403

    unknown_image = vision_admin.post(
        path,
        vision_body("img-does-not-exist"),
        "idem-vision-unknown-image",
    )
    assert unknown_image.status_code == 404
    assert unknown_image.json()["code"] == "IMAGE_NOT_FOUND"

    missing_key = vision_admin.client.post(
        path,
        json=vision_body(image_id),
        headers={"Origin": ALLOWED_ORIGIN, main.CSRF_HEADER_NAME: vision_admin.csrf},
    )
    assert missing_key.status_code == 400


def test_other_product_image_is_not_found(vision_admin: Admin) -> None:
    product_id, _image_id, _by_size = setup(vision_admin)
    other = create_product(vision_admin, "另一款", "devflow-vision-other", "idem-other-product")
    other_image = attach_size_chart(vision_admin, other["product_id"], "idem-other-chart")

    response = vision_admin.post(
        VISION_PATH.format(product_id=product_id),
        vision_body(other_image["image_id"]),
        "idem-vision-cross-product",
    )
    assert response.status_code == 404
    assert response.json()["code"] == "IMAGE_NOT_FOUND"
