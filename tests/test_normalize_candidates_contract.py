"""#18 统一属性单位、口径与规格范围的接口契约测试（不需要 Docker）。

用内存替身替换会话、工作台、商品、SKU、图片与任务存储；规范化模块走真实代码，
全部观察值只来自内置回放，不联网、不调用付费模型、不读取任何评测答案。
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.main as main
import app.tasks as tasks_module
from app import mapping, normalize_candidates, text_candidates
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

NORMALIZE_PATH = "/api/v1/products/{product_id}/normalize-candidates"
TASKS_PATH = "/api/v1/tasks"

COMPLETE_SAMPLE_ID = "devflow-normalize-complete"
UNKNOWN_SAMPLE_ID = "devflow-normalize-unknown"
INVALID_SAMPLE_ID = "devflow-normalize-invalid"
MISSING_SAMPLE_ID = "devflow-normalize-missing"

TEMPLATE_VERSION = "normalize-candidates-v1"
OUTPUT_CONTRACT_VERSION = "normalize-candidate-v1"

GROUP_FIELDS = (
    "group_id",
    "attribute",
    "label",
    "caliber",
    "caliber_label",
    "normalized_value",
    "normalized_unit",
    "scope",
    "scope_label",
    "declared_scopes",
    "applicable_sku_ids",
    "source_count",
    "evidence_count",
    "sources",
    "confirmed",
)

SOURCE_FIELDS = (
    "source_kind",
    "declared_attribute",
    "attribute",
    "raw_value",
    "raw_unit",
    "value",
    "unit",
    "declared_caliber",
    "caliber",
    "conversion",
    "scope",
    "sku_id",
    "confidence",
    "low_confidence",
    "source",
    "confirmed",
    "evidence",
    "evidence_key",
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
    """补上只读商品列表：规范化不得创建或修改任何正式商品。"""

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
    """内存任务存储：规范化不得创建或修改任何任务。"""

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
def normalize_admin(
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
            "registration_basis": "devflow 验收：规范化夹具",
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
    materials = normalize_candidates.fixture_materials(sample_id)
    assert materials, f"样本 {sample_id} 没有夹具资料"
    return [
        upload_material(admin, material, f"{key}-{index}")
        for index, material in enumerate(materials, start=1)
    ]


def attach_size_chart(admin: Admin, product_id: str, key: str) -> str:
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
    return linked.json()["image_id"]


def normalize_body(
    asset_ids: list[str],
    *,
    sample_id: str = COMPLETE_SAMPLE_ID,
    image_id: str | None = None,
) -> dict[str, Any]:
    return {
        "asset_ids": asset_ids,
        "image_id": image_id,
        "sample_id": sample_id,
        "template_version": TEMPLATE_VERSION,
        "output_contract_version": OUTPUT_CONTRACT_VERSION,
    }


def setup(admin: Admin) -> tuple[str, str, dict[str, str]]:
    """一款只有 黑色/小号 与 黑色/大号 的商品，外加一张规格参数表图片。"""
    product = create_product(
        admin, "devflow-normalize-backpack", "devflow-normalize-product", "idem-product"
    )
    product_id = product["product_id"]
    small = create_sku_with_options(admin, product_id, "黑色", "小号", "idem-sku-small")
    large = create_sku_with_options(admin, product_id, "黑色", "大号", "idem-sku-large")
    image_id = attach_size_chart(admin, product_id, "idem-size-chart")
    return product_id, image_id, {"小号": small["sku_id"], "大号": large["sku_id"]}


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


def find_group(
    groups: list[dict[str, Any]],
    attribute: str,
    *,
    caliber: str | None = None,
    value: str | None = None,
) -> dict[str, Any]:
    hits = [
        group
        for group in groups
        if group["attribute"] == attribute
        and (caliber is None or group["caliber"] == caliber)
        and (value is None or group["normalized_value"] == value)
    ]
    assert hits, f"未找到分组 {attribute} / {caliber} / {value}"
    return hits[0]


def run_complete(admin: Admin, key: str) -> tuple[dict[str, Any], dict[str, str], list[str]]:
    product_id, image_id, by_size = setup(admin)
    asset_ids = upload_sample_materials(admin, COMPLETE_SAMPLE_ID, f"{key}-material")
    response = admin.post(
        NORMALIZE_PATH.format(product_id=product_id),
        normalize_body(asset_ids, image_id=image_id),
        key,
    )
    assert response.status_code == 200, response.text
    return response.json(), by_size, asset_ids


def test_route_is_registered() -> None:
    paths = main.app.openapi()["paths"]
    assert NORMALIZE_PATH.format(product_id="{product_id}") in paths


def test_equivalent_cm_and_inch_align_into_one_group(normalize_admin: Admin) -> None:
    body, _by_size, _asset_ids = run_complete(normalize_admin, "idem-normalize-length")

    assert body["mode"] == "replay"
    assert body["role"] == "normalization"
    assert body["capability"] == "conflict_analysis"
    assert body["model"] is None
    assert body["status"] == "succeeded"
    assert body["scope_expansion"] == "none"
    assert body["template"]["version"] == TEMPLATE_VERSION

    for group in body["groups"]:
        for name in GROUP_FIELDS:
            assert name in group
        for source in group["sources"]:
            for name in SOURCE_FIELDS:
                assert name in source

    lengths = [group for group in body["groups"] if group["attribute"] == "length"]
    assert len(lengths) == 1, "2.54 cm 与 1 inch 必须对齐到同一个规范分组"
    group = lengths[0]
    assert group["normalized_value"] == "2.54"
    assert group["normalized_unit"] == "cm"
    assert group["scope"] == "product"
    assert group["evidence_count"] == 2

    by_unit = {source["unit"]: source for source in group["sources"]}
    assert set(by_unit) == {"cm", "inch"}
    assert by_unit["cm"]["raw_value"] == "2.54 cm"
    assert by_unit["inch"]["raw_value"] == "1 inch"
    assert by_unit["inch"]["conversion"]["from_unit"] == "inch"
    assert by_unit["inch"]["conversion"]["to_unit"] == "cm"
    assert by_unit["inch"]["conversion"]["factor"] == "2.54"
    assert by_unit["inch"]["conversion"]["result"] == "2.54"
    assert by_unit["inch"]["conversion"]["precision"] == "0.000001"
    assert by_unit["inch"]["conversion"]["rounded"] is False
    assert by_unit["cm"]["conversion"]["rounded"] is False

    text = json.dumps(body, ensure_ascii=False)
    assert not any(marker in text for marker in PUBLIC_URL_MARKERS)
    assert not (keys_of(body) & set(FORBIDDEN_KEYS))


def test_conversion_keeps_precision_and_flags_rounding() -> None:
    template = normalize_candidates.TEMPLATE_BY_ATTRIBUTE["weight"]
    exact, exact_conversion = normalize_candidates._convert(template, normalize_candidates.Decimal("1"), "lb")
    assert normalize_candidates._format_decimal(exact) == "453.59237"
    assert exact_conversion["rounded"] is False

    rounded, rounded_conversion = normalize_candidates._convert(template, normalize_candidates.Decimal("1"), "oz")
    assert normalize_candidates._format_decimal(rounded) == "28.349523"
    assert rounded_conversion["rounded"] is True
    assert rounded_conversion["precision"] == "0.000001"


def test_template_validation_lists_unconvertible_values_separately(
    normalize_admin: Admin,
) -> None:
    body, _by_size, _asset_ids = run_complete(normalize_admin, "idem-normalize-template")

    codes = {item["code"] for item in body["unconvertible"]}
    assert codes == {
        "UNIT_NOT_CONVERTIBLE",
        "CALIBER_UNRECOGNIZED",
        "ENUM_MISMATCH",
        "TYPE_MISMATCH",
    }
    assert len(body["unconvertible"]) == 4

    # 无法换算或不合模板的值单列：一条都不出现在任何规范分组里。
    listed = {(item["attribute"], item["raw_value"]) for item in body["unconvertible"]}
    for group in body["groups"]:
        for source in group["sources"]:
            assert (source["attribute"], source["raw_value"]) not in listed

    by_code = {item["code"]: item for item in body["unconvertible"]}
    assert by_code["UNIT_NOT_CONVERTIBLE"]["unit"] == "斤"
    assert by_code["UNIT_NOT_CONVERTIBLE"]["declared_caliber"] == "毛重"
    assert by_code["CALIBER_UNRECOGNIZED"]["declared_caliber"] == "体积重"
    assert by_code["ENUM_MISMATCH"]["value"] == "凯夫拉"
    assert by_code["TYPE_MISMATCH"]["value"] == "约二十"
    for item in body["unconvertible"]:
        assert item["confirmed"] is False
        assert isinstance(item["evidence"], dict)
        assert item["evidence"]["quote"]


def test_fabric_type_and_fiber_composition_stay_separate(normalize_admin: Admin) -> None:
    body, _by_size, _asset_ids = run_complete(normalize_admin, "idem-normalize-meaning")

    fabric = find_group(body["groups"], "fabric_type")
    fiber = find_group(body["groups"], "fiber_composition")
    assert fabric["normalized_value"] == "尼龙"
    assert fiber["normalized_value"] == "100% 聚酯纤维"
    assert fabric["group_id"] != fiber["group_id"]
    assert fabric["label"] == "织物类型"
    assert fiber["label"] == "纤维成分"

    # 两者都来自笼统的「材质」属性名：靠取值判定含义，判定依据如实记录。
    assert fabric["sources"][0]["declared_attribute"] == "material"
    assert fabric["sources"][0]["meaning_basis"] == "enum_match"
    assert fiber["sources"][0]["declared_attribute"] == "material"
    assert fiber["sources"][0]["meaning_basis"] == "value_pattern"


def test_net_and_packaging_weight_never_merge(normalize_admin: Admin) -> None:
    body, by_size, _asset_ids = run_complete(normalize_admin, "idem-normalize-caliber")

    net = find_group(body["groups"], "weight", caliber="net", value="520")
    packaging = find_group(body["groups"], "weight", caliber="packaging", value="550")
    assert net["caliber_label"] == "净重"
    assert packaging["caliber_label"] == "包装重量"
    assert net["group_id"] != packaging["group_id"]
    assert net["applicable_sku_ids"] == [by_size["小号"]]
    assert packaging["applicable_sku_ids"] == [by_size["小号"]]

    # 口径不同不算冲突：冲突只在同一含义、同一口径、范围重叠时才成立。
    for conflict in body["conflicts"]:
        assert not (conflict["attribute"] == "weight" and conflict["caliber"] == "packaging")


def test_equivalent_candidates_merge_but_keep_every_source(normalize_admin: Admin) -> None:
    body, by_size, asset_ids = run_complete(normalize_admin, "idem-normalize-merge")

    group = find_group(body["groups"], "weight", caliber="net", value="520")
    kinds = [source["source_kind"] for source in group["sources"]]
    assert sorted(kinds) == ["description_text", "image", "spec_table"]
    assert group["source_count"] == 3
    assert group["evidence_count"] == 3
    assert group["applicable_sku_ids"] == [by_size["小号"]]

    for source in group["sources"]:
        assert source["confirmed"] is False
        assert source["source"] == "ai"
        evidence = source["evidence"]
        assert evidence["source_kind"] == source["source_kind"]
        assert evidence["quote"]
        if source["source_kind"] == "image":
            assert evidence["image_id"] == body["image_id"]
            assert evidence["region"] is not None
            # 图片区域来自回放夹具，无法在本机逐字核对：如实标注未核验。
            assert evidence["verified"] is False
        else:
            assert evidence["asset_id"] in asset_ids
            assert evidence["verified"] is True

    # 表格证据真的指回本次资料。
    table_source = next(
        source for source in group["sources"] if source["source_kind"] == "spec_table"
    )
    locator = table_source["evidence"]["locator"]
    assert locator["kind"] == "cell"
    assert (
        cell_value_of(
            normalize_admin,
            table_source["evidence"]["asset_id"],
            locator["sheet"],
            locator["cell"],
        )
        == table_source["evidence"]["quote"]
    )


def test_groups_by_style_subset_sku_and_unknown_scope(normalize_admin: Admin) -> None:
    body, by_size, _asset_ids = run_complete(normalize_admin, "idem-normalize-scope")

    scopes = {group["scope"] for group in body["groups"]}
    assert scopes == {"product", "sku"}

    product_groups = [group for group in body["groups"] if group["scope"] == "product"]
    for group in product_groups:
        assert sorted(group["applicable_sku_ids"]) == sorted(by_size.values())
        assert "product" in group["declared_scopes"]

    # 大号 30 L 只覆盖大号规格，不得被分配到整款。
    large_capacity = find_group(body["groups"], "capacity", value="30")
    assert large_capacity["scope"] == "sku"
    assert large_capacity["applicable_sku_ids"] == [by_size["大号"]]
    assert by_size["小号"] not in large_capacity["applicable_sku_ids"]

    small_capacity = find_group(body["groups"], "capacity", value="20")
    assert small_capacity["applicable_sku_ids"] == [by_size["小号"]]
    assert small_capacity["scope"] == "sku"


def test_unknown_scope_650g_is_never_assigned_to_the_whole_style(
    normalize_admin: Admin,
) -> None:
    product_id, _image_id, by_size = setup(normalize_admin)
    asset_ids = upload_sample_materials(normalize_admin, UNKNOWN_SAMPLE_ID, "idem-unknown-material")

    response = normalize_admin.post(
        NORMALIZE_PATH.format(product_id=product_id),
        normalize_body(asset_ids, sample_id=UNKNOWN_SAMPLE_ID),
        "idem-normalize-unknown",
    )
    assert response.status_code == 200, response.text
    body = response.json()

    weights = [group for group in body["groups"] if group["attribute"] == "weight"]
    assert len(weights) == 1
    weight = weights[0]
    assert weight["normalized_value"] == "650"
    assert weight["normalized_unit"] == "g"
    assert weight["caliber"] == "unknown"
    assert weight["scope"] == "unknown"
    # 范围未知：适用集合为空，一个规格都不分配，更不分配到整款。
    assert weight["applicable_sku_ids"] == []
    assert weight["declared_scopes"] == ["unknown"]
    assert weight["confirmed"] is False
    assert body["needs_more_material"] is True
    assert body["scope_expansion"] == "none"

    # 未知范围不参与冲突判定。
    assert body["conflicts"] == []

    # 同一份资料里的大号 30 L 仍然只覆盖大号。
    large = find_group(body["groups"], "capacity", value="30")
    assert large["scope"] == "sku"
    assert large["applicable_sku_ids"] == [by_size["大号"]]
    assert large["applicable_sku_ids"] != sorted(by_size.values())


def test_repeated_processing_does_not_accumulate_evidence(normalize_admin: Admin) -> None:
    product_id, image_id, _by_size = setup(normalize_admin)
    asset_ids = upload_sample_materials(normalize_admin, COMPLETE_SAMPLE_ID, "idem-material")
    path = NORMALIZE_PATH.format(product_id=product_id)
    payload = normalize_body(asset_ids, image_id=image_id)

    first = normalize_admin.post(path, payload, "idem-normalize-first")
    second = normalize_admin.post(path, payload, "idem-normalize-second")
    assert first.status_code == 200 and second.status_code == 200

    left, right = first.json(), second.json()
    assert left["evidence_total"] == right["evidence_total"]
    assert left["observation_count"] == right["observation_count"]
    assert len(left["groups"]) == len(right["groups"])
    for group_left, group_right in zip(left["groups"], right["groups"]):
        assert group_left["evidence_count"] == group_right["evidence_count"]
        assert group_left["applicable_sku_ids"] == group_right["applicable_sku_ids"]
        assert group_left["normalized_value"] == group_right["normalized_value"]

    # 夹具里同一条表格证据被处理了两次：分组里只算一次。
    net = find_group(left["groups"], "weight", caliber="net", value="520")
    keys = [source["evidence_key"] for source in net["sources"]]
    assert len(keys) == len(set(keys)) == 3
    assert left["evidence_total"] == sum(
        group["evidence_count"] for group in left["groups"]
    )


def test_conflicts_require_same_meaning_caliber_and_overlapping_scope(
    normalize_admin: Admin,
) -> None:
    body, by_size, _asset_ids = run_complete(normalize_admin, "idem-normalize-conflict")

    conflicts = body["conflicts"]
    assert len(conflicts) == 1
    conflict = conflicts[0]
    assert conflict["attribute"] == "weight"
    assert conflict["caliber"] == "net"
    assert conflict["code"] == "VALUE_CONFLICT"
    assert sorted(conflict["overlapping_sku_ids"]) == sorted(by_size.values())
    assert {item["normalized_value"] for item in conflict["values"]} == {"520", "650", "680"}

    # 大小号容量范围不重叠：不是冲突。
    assert not [item for item in conflicts if item["attribute"] == "capacity"]


def test_rejected_observations_never_become_groups(normalize_admin: Admin) -> None:
    body, by_size, _asset_ids = run_complete(normalize_admin, "idem-normalize-rejected")

    codes = {item["code"] for item in body["rejected"]}
    assert codes == {
        "SKU_NOT_REGISTERED",
        "EVIDENCE_NOT_IN_SCOPE",
        "EVIDENCE_UNLOCATABLE",
        "CANDIDATE_UNKNOWN_ATTRIBUTE",
    }
    assert len(body["rejected"]) == 4
    # 未登记的颜色与尺码组合不产生任何分组，也不新增规格。
    for group in body["groups"]:
        assert set(group["applicable_sku_ids"]) <= set(by_size.values())


def test_normalization_never_confirms_or_mutates(normalize_admin: Admin) -> None:
    product_id, image_id, _by_size = setup(normalize_admin)
    before = snapshot(normalize_admin, product_id)
    asset_ids = upload_sample_materials(normalize_admin, COMPLETE_SAMPLE_ID, "idem-material")

    body = normalize_admin.post(
        NORMALIZE_PATH.format(product_id=product_id),
        normalize_body(asset_ids, image_id=image_id),
        "idem-normalize-readonly",
    ).json()

    assert body["groups"]
    for group in body["groups"]:
        assert group["confirmed"] is False
        for source in group["sources"]:
            assert source["confirmed"] is False
            assert source["source"] == "ai"
            confidence = source["confidence"]
            assert isinstance(confidence, (int, float)) and not isinstance(confidence, bool)
            assert 0 <= confidence <= 1
            assert source["low_confidence"] is (confidence < 0.6)

    keys = keys_of(body)
    for forbidden in ("price", "approved", "published", "action", "review", "export"):
        assert forbidden not in keys

    after = snapshot(normalize_admin, product_id)
    assert before == after


def test_replay_miss_and_output_invalid_return_no_groups(normalize_admin: Admin) -> None:
    product_id, image_id, _by_size = setup(normalize_admin)
    asset_ids = upload_sample_materials(normalize_admin, COMPLETE_SAMPLE_ID, "idem-material")
    path = NORMALIZE_PATH.format(product_id=product_id)

    miss = normalize_admin.post(
        path,
        normalize_body(asset_ids, sample_id=MISSING_SAMPLE_ID, image_id=image_id),
        "idem-normalize-miss",
    )
    assert miss.status_code == 409
    assert miss.json()["code"] == "REPLAY_MISS"
    assert miss.json()["options"] == ["reselect_sample", "stop"]
    assert "groups" not in miss.json()

    invalid = normalize_admin.post(
        path,
        normalize_body(asset_ids, sample_id=INVALID_SAMPLE_ID, image_id=image_id),
        "idem-normalize-invalid",
    )
    assert invalid.status_code == 502
    assert invalid.json()["code"] == "OUTPUT_INVALID"
    assert "groups" not in invalid.json()

    # 资料与样本不是同一份输入：摘要不匹配，同样不产出任何分组。
    other_ids = upload_sample_materials(normalize_admin, UNKNOWN_SAMPLE_ID, "idem-other-material")
    mismatch = normalize_admin.post(
        path,
        normalize_body(other_ids, image_id=image_id),
        "idem-normalize-mismatch",
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["code"] == "REPLAY_MISS"

    # 少了规格参数表图片：需要图片的样本同样不命中回放。
    without_image = normalize_admin.post(
        path, normalize_body(asset_ids), "idem-normalize-no-image"
    )
    assert without_image.status_code == 409
    assert without_image.json()["code"] == "REPLAY_MISS"


def test_over_budget_fails_loudly_without_dropping_skus(normalize_admin: Admin) -> None:
    product_id, _image_id, by_size = setup(normalize_admin)
    oversized = text_candidates.MaterialInput(
        asset_id="pending",
        mime_type="text/plain",
        title="超预算描述.txt",
        data=("双肩背包描述。" * 800).encode("utf-8"),
    )
    asset_id = upload_material(normalize_admin, oversized, "idem-oversized")

    response = normalize_admin.post(
        NORMALIZE_PATH.format(product_id=product_id),
        normalize_body([asset_id]),
        "idem-normalize-over-budget",
    )
    assert response.status_code == 413, response.text
    body = response.json()
    assert body["code"] == "INPUT_OVER_BUDGET"
    assert body["options"] == ["split_material", "stop"]
    assert body["budget"]["within_budget"] is False
    assert sorted(body["pending_sku_ids"]) == sorted(by_size.values())
    assert "groups" not in body


def test_idempotent_replay_and_conflict(normalize_admin: Admin) -> None:
    product_id, image_id, _by_size = setup(normalize_admin)
    asset_ids = upload_sample_materials(normalize_admin, COMPLETE_SAMPLE_ID, "idem-material")
    path = NORMALIZE_PATH.format(product_id=product_id)
    payload = normalize_body(asset_ids, image_id=image_id)

    first = normalize_admin.post(path, payload, "idem-normalize-replay")
    assert first.status_code == 200, first.text
    replay = normalize_admin.post(path, payload, "idem-normalize-replay")
    assert replay.status_code == 200
    assert replay.json()["normalize_id"] == first.json()["normalize_id"]

    conflict = normalize_admin.post(
        path,
        normalize_body(asset_ids, sample_id=UNKNOWN_SAMPLE_ID, image_id=image_id),
        "idem-normalize-replay",
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"


def test_auth_csrf_and_material_scope(normalize_admin: Admin) -> None:
    product_id, image_id, _by_size = setup(normalize_admin)
    asset_ids = upload_sample_materials(normalize_admin, COMPLETE_SAMPLE_ID, "idem-material")
    path = NORMALIZE_PATH.format(product_id=product_id)
    payload = normalize_body(asset_ids, image_id=image_id)

    anonymous = TestClient(main.app)
    anonymous.cookies.clear()
    unauthenticated = anonymous.post(
        path,
        json=payload,
        headers={
            "Origin": ALLOWED_ORIGIN,
            main.CSRF_HEADER_NAME: normalize_admin.csrf,
            main.IDEMPOTENCY_HEADER_NAME: "idem-normalize-anon",
        },
    )
    assert unauthenticated.status_code == 401

    no_csrf = normalize_admin.client.post(
        path,
        json=payload,
        headers={
            "Origin": ALLOWED_ORIGIN,
            main.IDEMPOTENCY_HEADER_NAME: "idem-normalize-nocsrf",
        },
    )
    assert no_csrf.status_code == 403

    bad_origin = normalize_admin.post(
        path,
        payload,
        "idem-normalize-bad-origin",
        headers={"Origin": "https://evil.example"},
    )
    assert bad_origin.status_code == 403

    missing_key = normalize_admin.client.post(
        path,
        json=payload,
        headers={"Origin": ALLOWED_ORIGIN, main.CSRF_HEADER_NAME: normalize_admin.csrf},
    )
    assert missing_key.status_code == 400

    empty_materials = normalize_admin.post(path, normalize_body([]), "idem-normalize-empty")
    assert empty_materials.status_code == 422

    duplicated = normalize_admin.post(
        path,
        normalize_body([asset_ids[0], asset_ids[0]], image_id=image_id),
        "idem-normalize-duplicate",
    )
    assert duplicated.status_code == 422

    foreign = normalize_admin.upload(
        filename="供应商描述.txt",
        content=normalize_candidates.fixture_materials(COMPLETE_SAMPLE_ID)[0].data,
        content_type="text/plain",
        scope_id="other-scope",
        idem_key="idem-normalize-foreign",
    )
    assert foreign.status_code == 201, foreign.text
    cross_scope = normalize_admin.post(
        path,
        normalize_body([foreign.json()["asset_id"]], image_id=image_id),
        "idem-normalize-cross-scope",
    )
    assert cross_scope.status_code == 404
    assert cross_scope.json()["code"] == "ASSET_NOT_FOUND"


def test_unknown_asset_and_foreign_image_are_not_found(normalize_admin: Admin) -> None:
    product_id, image_id, _by_size = setup(normalize_admin)
    asset_ids = upload_sample_materials(normalize_admin, COMPLETE_SAMPLE_ID, "idem-material")
    path = NORMALIZE_PATH.format(product_id=product_id)

    forged = list(asset_ids)
    forged[0] = "ast-" + "0" * 32
    missing_asset = normalize_admin.post(
        path,
        normalize_body(forged, image_id=image_id),
        "idem-normalize-forged-asset",
    )
    assert missing_asset.status_code == 404
    assert missing_asset.json()["code"] == "ASSET_NOT_FOUND"

    foreign_image = normalize_admin.post(
        path,
        normalize_body(asset_ids, image_id="img-" + "0" * 32),
        "idem-normalize-foreign-image",
    )
    assert foreign_image.status_code == 404
    assert foreign_image.json()["code"] == "IMAGE_NOT_FOUND"
