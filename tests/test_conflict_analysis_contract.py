"""#19 识别语义冲突并列出待核实问题的接口契约测试（不需要 Docker）。

用内存替身替换会话、工作台、商品、SKU、图片与任务存储；冲突分析模块走真实代码，
规范化层直接复用 #18，全部候选与语义判断只来自内置回放，不联网、不调用付费模型。
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.main as main
import app.tasks as tasks_module
from app import conflict_analysis, mapping, normalize_candidates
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

CONFLICT_PATH = "/api/v1/products/{product_id}/conflict-analysis"
TASKS_PATH = "/api/v1/tasks"

COMPLETE_SAMPLE_ID = "devflow-conflict-complete"
SAMESCOPE_SAMPLE_ID = "devflow-conflict-samescope"
MISSING_SAMPLE_ID = "devflow-conflict-missing"
BLURRY_SAMPLE_ID = "devflow-conflict-blurry"
INVALID_SAMPLE_ID = "devflow-conflict-invalid"
ILLEGAL_SAMPLE_ID = "devflow-conflict-illegal"
ABSENT_SAMPLE_ID = "devflow-conflict-absent"

TEMPLATE_VERSION = "conflict-analysis-v1"
OUTPUT_CONTRACT_VERSION = "conflict-issue-v1"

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

ISSUE_FIELDS = (
    "issue_id",
    "issue_key",
    "position",
    "rule",
    "rule_version",
    "rule_source",
    "rule_source_kind",
    "rule_declared_level",
    "level",
    "level_label",
    "blocking",
    "category",
    "category_label",
    "code",
    "attribute",
    "attribute_label",
    "caliber",
    "related_sku_ids",
    "candidate_ids",
    "evidence",
    "knowledge_refs",
    "reason",
    "remediation",
    "recheck",
    "status",
    "confirmed",
    "locate",
)


class ListableProducts(FakeProducts):
    """补上只读商品列表：冲突分析不得创建或修改任何正式商品。"""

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
    """内存任务存储：冲突分析不得创建或修改任何任务。"""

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
def conflict_admin(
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
            "registration_basis": "devflow 验收：冲突分析夹具",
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
    materials = conflict_analysis.fixture_materials(sample_id)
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


def analysis_body(
    asset_ids: list[str],
    *,
    sample_id: str = COMPLETE_SAMPLE_ID,
    image_id: str | None = None,
    template_version: str = TEMPLATE_VERSION,
    output_contract_version: str = OUTPUT_CONTRACT_VERSION,
) -> dict[str, Any]:
    return {
        "asset_ids": asset_ids,
        "image_id": image_id,
        "sample_id": sample_id,
        "template_version": template_version,
        "output_contract_version": output_contract_version,
    }


def setup(admin: Admin, key: str = "idem") -> tuple[str, str, dict[str, str]]:
    """一款只有 黑色/小号 与 黑色/大号 的商品，外加一张规格参数表图片。"""
    product = create_product(admin, "devflow-conflict-backpack", "devflow-conflict-product", f"{key}-product")
    product_id = product["product_id"]
    small = create_sku_with_options(admin, product_id, "黑色", "小号", f"{key}-sku-small")
    large = create_sku_with_options(admin, product_id, "黑色", "大号", f"{key}-sku-large")
    image_id = attach_size_chart(admin, product_id, f"{key}-size-chart")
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
    """回读本次资料本身：问题定位指向的单元格必须真的存在于上传的报价表里。"""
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


def text_at(admin: Admin, asset_id: str, offset: int, length: int) -> str:
    response = admin.get(f"{ASSETS_PATH}/{asset_id}/content")
    assert response.status_code == 200, response.text
    return response.content.decode("utf-8")[offset : offset + length]


def run_sample(
    admin: Admin,
    sample_id: str,
    key: str,
    *,
    with_image: bool | None = None,
) -> tuple[dict[str, Any], dict[str, str], list[str]]:
    product_id, image_id, by_size = setup(admin, f"{key}-setup")
    asset_ids = upload_sample_materials(admin, sample_id, f"{key}-material")
    needs_image = conflict_analysis.fixture_requires_image(sample_id)
    use_image = needs_image if with_image is None else with_image
    response = admin.post(
        CONFLICT_PATH.format(product_id=product_id),
        analysis_body(
            asset_ids, sample_id=sample_id, image_id=image_id if use_image else None
        ),
        key,
    )
    assert response.status_code == 200, response.text
    return response.json(), by_size, asset_ids


def find_issue(
    issues: list[dict[str, Any]], *, category: str | None = None, code: str | None = None
) -> dict[str, Any]:
    hits = [
        issue
        for issue in issues
        if (category is None or issue["category"] == category)
        and (code is None or issue["code"] == code)
    ]
    assert hits, f"未找到问题 {category} / {code}"
    return hits[0]


def find_comparison(comparisons: list[dict[str, Any]], relation: str) -> dict[str, Any]:
    hits = [item for item in comparisons if item["relation"] == relation]
    assert hits, f"未找到对照 {relation}"
    return hits[0]


def candidate_by_id(candidates: list[dict[str, Any]], candidate_id: str) -> dict[str, Any]:
    hits = [item for item in candidates if item["candidate_id"] == candidate_id]
    assert hits, f"未找到候选 {candidate_id}"
    return hits[0]


# --- 路由 ---------------------------------------------------------------


def test_route_is_registered() -> None:
    paths = main.app.openapi()["paths"]
    assert CONFLICT_PATH.format(product_id="{product_id}") in paths


# --- 验收一：同属性、口径与重叠范围上比较 -------------------------------


def test_fabric_type_and_fiber_composition_are_not_mutually_exclusive(
    conflict_admin: Admin,
) -> None:
    body, _by_size, _asset_ids = run_sample(conflict_admin, COMPLETE_SAMPLE_ID, "idem-fabric")

    assert body["mode"] == "replay"
    assert body["role"] == "conflict_analysis"
    assert body["capability"] == "conflict_analysis"
    assert body["model"] is None
    assert body["status"] == "succeeded"

    comparison = find_comparison(body["comparisons"], "compatible")
    assert set(comparison["candidate_ids"]) == {
        "nrm:fabric_type:not_applicable:牛津布:-:product",
        "nrm:fiber_composition:not_applicable:100% 聚酯纤维:-:product",
    }
    # 牛津布与聚酯纤维描述不同维度：不互斥，因此不开任何问题。
    assert comparison["confirmed"] is False
    assert "不构成互斥" in comparison["rationale"]
    assert comparison["knowledge_refs"]
    for issue in body["issues"]:
        assert set(issue["candidate_ids"]).isdisjoint(set(comparison["candidate_ids"]))

    fabric = candidate_by_id(body["candidates"], "nrm:fabric_type:not_applicable:牛津布:-:product")
    fiber = candidate_by_id(
        body["candidates"], "nrm:fiber_composition:not_applicable:100% 聚酯纤维:-:product"
    )
    assert fabric["attribute"] == "fabric_type"
    assert fiber["attribute"] == "fiber_composition"
    assert fabric["confirmed"] is False and fiber["confirmed"] is False


def test_small_520g_and_large_680g_are_not_mutually_exclusive(
    conflict_admin: Admin,
) -> None:
    body, by_size, _asset_ids = run_sample(conflict_admin, COMPLETE_SAMPLE_ID, "idem-scope")

    comparison = find_comparison(body["comparisons"], "scope_differs")
    assert set(comparison["candidate_ids"]) == {
        "nrm:weight:net:520:g:sku",
        "nrm:weight:net:680:g:sku",
    }

    issue = find_issue(body["issues"], category="scope_difference")
    assert issue["level"] == "advisory"
    assert issue["blocking"] is False
    assert issue["rule"] == "FACT_SCOPE"
    assert sorted(issue["related_sku_ids"]) == sorted(by_size.values())

    small = candidate_by_id(body["candidates"], "nrm:weight:net:520:g:sku")
    large = candidate_by_id(body["candidates"], "nrm:weight:net:680:g:sku")
    assert small["applicable_sku_ids"] == [by_size["小号"]]
    assert large["applicable_sku_ids"] == [by_size["大号"]]

    # 不同范围不构成冲突：本次没有任何重量冲突。
    assert not [
        item
        for item in body["issues"]
        if item["category"] == "critical_conflict" and item["attribute"] == "weight"
    ]


def test_unknown_scope_650g_is_listed_separately_for_verification(
    conflict_admin: Admin,
) -> None:
    body, by_size, _asset_ids = run_sample(conflict_admin, COMPLETE_SAMPLE_ID, "idem-unknown")

    comparison = find_comparison(body["comparisons"], "scope_unknown")
    assert comparison["candidate_ids"] == ["nrm:weight:unknown:650:g:unknown"]

    candidate = candidate_by_id(body["candidates"], "nrm:weight:unknown:650:g:unknown")
    assert candidate["scope"] == "unknown"
    assert candidate["applicable_sku_ids"] == []

    issue = find_issue(body["issues"], code="SCOPE_UNKNOWN")
    assert issue["rule"] == "FACT_SCOPE"
    assert issue["category"] == "non_critical_unknown"
    assert issue["candidate_ids"] == ["nrm:weight:unknown:650:g:unknown"]
    # 范围未知：一个问题都不关联规格，也不参与冲突判定。
    assert issue["related_sku_ids"] == []
    assert issue["confirmed"] is False
    assert issue["status"] == "OPEN"
    assert "适用范围未知" in issue["reason"] or "适用范围" in issue["reason"]
    assert by_size  # 在册规格仍然只有两个


# --- 验收二：语义差异给证据与理由，只引用合法候选 ID --------------------


def test_waterproof_versus_water_repellent_reports_evidence_and_reason(
    conflict_admin: Admin,
) -> None:
    body, _by_size, _asset_ids = run_sample(conflict_admin, COMPLETE_SAMPLE_ID, "idem-water")

    comparison = find_comparison(body["comparisons"], "semantic_difference")
    assert set(comparison["candidate_ids"]) == {
        "clm:water_resistance:防泼水:product",
        "clm:water_resistance:防水:product",
    }
    # 理由必须非空，证据必须来自本次资料。
    assert comparison["rationale"].strip()
    assert comparison["evidence"]
    for evidence in comparison["evidence"]:
        assert evidence["asset_id"]
        assert evidence["quote"]
        assert evidence["verified"] is True
    # 商品证据与知识引用分开：知识引用不能当商品证据用。
    assert comparison["knowledge_refs"]
    for ref in comparison["knowledge_refs"]:
        assert ref["source"] == "商品领域知识"
        assert ref["version"]
        assert ref["statement"]

    issue = find_issue(body["issues"], category="semantic_difference")
    assert issue["rule"] == "CLAIM_SUPPORT"
    assert issue["level"] == "blocking"
    assert issue["blocking"] is True
    assert issue["confirmed"] is False
    assert issue["status"] == "OPEN"
    assert issue["knowledge_refs"]


def test_model_may_only_cite_existing_candidate_ids(conflict_admin: Admin) -> None:
    body, _by_size, _asset_ids = run_sample(conflict_admin, ILLEGAL_SAMPLE_ID, "idem-illegal")

    codes = [item["code"] for item in body["rejected"]]
    assert codes.count("CANDIDATE_ID_ILLEGAL") == 2
    illegal = [item for item in body["rejected"] if item["code"] == "CANDIDATE_ID_ILLEGAL"]
    assert {item["judgment_id"] for item in illegal} == {"jdg-9001", "jdg-9002"}

    # 引用非法 ID 的判断整条作废：不产生对照，也不产生问题。
    judgment_ids = {item["judgment_id"] for item in body["comparisons"]}
    assert "jdg-9001" not in judgment_ids
    assert "jdg-9002" not in judgment_ids
    for issue in body["issues"]:
        for candidate_id in issue["candidate_ids"]:
            assert candidate_id in {item["candidate_id"] for item in body["candidates"]}
    for comparison in body["comparisons"]:
        for candidate_id in comparison["candidate_ids"]:
            assert candidate_id in {item["candidate_id"] for item in body["candidates"]}

    # 其余合法判断照常处理，没有被连带丢弃。
    assert body["comparisons"]


def test_majority_vote_and_auto_confirm_are_structurally_rejected(
    conflict_admin: Admin,
) -> None:
    product_id, image_id, _by_size = setup(conflict_admin, "idem-vote-setup")
    asset_ids = upload_sample_materials(conflict_admin, COMPLETE_SAMPLE_ID, "idem-vote-material")

    response = conflict_admin.post(
        CONFLICT_PATH.format(product_id=product_id),
        analysis_body(asset_ids, sample_id=INVALID_SAMPLE_ID, image_id=image_id),
        "idem-vote",
    )
    assert response.status_code == 502
    assert response.json()["code"] == "OUTPUT_INVALID"
    assert "issues" not in response.json()

    # 正常样本的结构性保证：永不自动确认、永不多数表决、永不静默丢证据。
    body, _by_size2, _asset_ids2 = run_sample(conflict_admin, COMPLETE_SAMPLE_ID, "idem-guarantee")
    assert body["guarantees"] == {
        "auto_confirm": False,
        "majority_vote": False,
        "silent_evidence_drop": False,
        "scope_expansion": "none",
    }
    assert body["scope_expansion"] == "none"


# --- 验收三：FACT_SCOPE 分级、规则记录与可定位 -------------------------


def test_issues_record_rule_version_source_level_skus_and_remediation(
    conflict_admin: Admin,
) -> None:
    body, _by_size, _asset_ids = run_sample(conflict_admin, COMPLETE_SAMPLE_ID, "idem-record")

    assert body["issues"]
    rules = {item["rule"] for item in body["template"]["rules"]}
    assert rules == {"FACT_SCOPE", "CLAIM_SUPPORT", "MEDIA_QUALITY"}

    for issue in body["issues"]:
        for field in ISSUE_FIELDS:
            assert field in issue, f"问题缺少字段 {field}"
        assert issue["rule"] in rules
        assert issue["rule_version"]
        assert issue["rule_source"] == "企业规范"
        assert issue["rule_source_kind"] == "enterprise"
        assert issue["level"] in {"blocking", "warning", "advisory"}
        assert issue["level_label"]
        assert issue["blocking"] is (issue["level"] == "blocking")
        assert issue["category"] in {
            "critical_conflict",
            "missing_required",
            "non_critical_unknown",
            "semantic_difference",
            "scope_difference",
            "material_gap",
        }
        assert issue["reason"].strip()
        assert issue["remediation"].strip()
        assert issue["recheck"].strip()
        assert issue["status"] == "OPEN"
        assert issue["confirmed"] is False
        assert isinstance(issue["related_sku_ids"], list)

    # FACT_SCOPE 必须真的把三类问题分开。
    categories = {issue["category"] for issue in body["issues"]}
    assert "semantic_difference" in categories
    assert "scope_difference" in categories
    assert "non_critical_unknown" in categories

    # 阻断与非阻断在计数上可区分。
    assert body["blocking_count"] == sum(
        1 for issue in body["issues"] if issue["level"] == "blocking"
    )
    assert body["warning_count"] + body["advisory_count"] + body["blocking_count"] == len(
        body["issues"]
    )
    # 问题按级别排序：阻断在前。
    levels = [issue["level"] for issue in body["issues"]]
    order = {"blocking": 0, "warning": 1, "advisory": 2}
    assert levels == sorted(levels, key=lambda level: order[level])
    assert [issue["position"] for issue in body["issues"]] == list(
        range(1, len(body["issues"]) + 1)
    )


def test_issues_can_be_located_from_the_list(conflict_admin: Admin) -> None:
    body, by_size, asset_ids = run_sample(conflict_admin, COMPLETE_SAMPLE_ID, "idem-locate")

    candidate_ids = {item["candidate_id"] for item in body["candidates"]}
    for issue in body["issues"]:
        locate = issue["locate"]
        assert locate["candidate_ids"] == issue["candidate_ids"]
        for candidate_id in locate["candidate_ids"]:
            assert candidate_id in candidate_ids
        assert set(locate["asset_ids"]) <= set(asset_ids)
        assert set(locate["sku_ids"]) <= set(by_size.values())
        # 定位坐标必须能在本次资料上回读。
        for cell in locate["cells"]:
            value = cell_value_of(conflict_admin, cell["asset_id"], cell["sheet"], cell["cell"])
            assert value.strip() != ""
        for offset in locate["text_offsets"]:
            assert text_at(conflict_admin, offset["asset_id"], offset["offset"], offset["length"])
        for region in locate["regions"]:
            assert region["image_id"]
            assert region["width"] > 0 and region["height"] > 0

    # 至少有一条问题带表格坐标、一条带原文偏移、一条带图片区域。
    all_cells = [cell for issue in body["issues"] for cell in issue["locate"]["cells"]]
    all_offsets = [
        offset for issue in body["issues"] for offset in issue["locate"]["text_offsets"]
    ]
    all_regions = [region for issue in body["issues"] for region in issue["locate"]["regions"]]
    assert all_cells and all_offsets and all_regions


# --- 验收四：回放四类场景，检查阻断与非阻断的区别 ----------------------


def test_missing_key_material_blocks_the_affected_sku(conflict_admin: Admin) -> None:
    body, by_size, _asset_ids = run_sample(
        conflict_admin, MISSING_SAMPLE_ID, "idem-missing", with_image=False
    )

    issue = find_issue(body["issues"], category="missing_required")
    assert issue["rule"] == "FACT_SCOPE"
    assert issue["level"] == "blocking"
    assert issue["blocking"] is True
    assert issue["attribute"] == "weight"
    assert issue["related_sku_ids"] == [by_size["大号"]]
    assert "必填" in issue["reason"]

    # 非必填属性缺覆盖只是警告，不阻断。
    optional = find_issue(body["issues"], code="OPTIONAL_MISSING")
    assert optional["level"] == "warning"
    assert optional["blocking"] is False
    assert optional["category"] == "non_critical_unknown"

    assert body["needs_more_material"] is True
    assert body["blocking_count"] >= 1


def test_blurry_image_blocks_key_parameter_but_only_warns_on_optional(
    conflict_admin: Admin,
) -> None:
    body, by_size, _asset_ids = run_sample(conflict_admin, BLURRY_SAMPLE_ID, "idem-blurry")

    # 关键参数不可识别：按 FACT_SCOPE 阻断。
    gap = find_issue(body["issues"], category="material_gap")
    assert gap["rule"] == "FACT_SCOPE"
    assert gap["level"] == "blocking"
    assert gap["blocking"] is True
    assert gap["attribute"] == "weight"
    assert gap["related_sku_ids"] == [by_size["小号"]]
    assert gap["evidence"]
    assert gap["evidence"][0]["source_kind"] == "image"
    assert gap["evidence"][0]["verified"] is False

    # 模糊图不得猜数：小号净重在候选里根本不存在。
    weight_candidates = [
        item
        for item in body["candidates"]
        if item["attribute"] == "weight" and by_size["小号"] in item["applicable_sku_ids"]
    ]
    assert weight_candidates == []

    # 非关键参数模糊只警告。
    warnings = [
        issue
        for issue in body["issues"]
        if issue["rule"] == "MEDIA_QUALITY" and issue["level"] == "warning"
    ]
    assert warnings
    assert warnings[0]["blocking"] is False
    assert warnings[0]["attribute"] == "capacity"


def test_same_scope_contradiction_blocks_but_different_scope_does_not(
    conflict_admin: Admin,
) -> None:
    body, by_size, _asset_ids = run_sample(
        conflict_admin, SAMESCOPE_SAMPLE_ID, "idem-samescope", with_image=False
    )

    conflict = find_issue(body["issues"], category="critical_conflict")
    assert conflict["rule"] == "FACT_SCOPE"
    assert conflict["level"] == "blocking"
    assert conflict["blocking"] is True
    assert conflict["code"] == "VALUE_CONFLICT"
    assert conflict["attribute"] == "weight"
    assert conflict["caliber"] == "net"
    assert set(conflict["candidate_ids"]) == {
        "nrm:weight:net:520:g:sku",
        "nrm:weight:net:560:g:sku",
    }
    # 只在重叠的规格上算冲突。
    assert conflict["related_sku_ids"] == [by_size["小号"]]
    assert conflict["confirmed"] is False

    # 同一份资料里的小号 520 g 与大号 680 g 范围不重叠：不是冲突。
    scope_issue = find_issue(body["issues"], category="scope_difference")
    assert scope_issue["level"] == "advisory"
    assert scope_issue["blocking"] is False
    assert set(scope_issue["candidate_ids"]) == {
        "nrm:weight:net:520:g:sku",
        "nrm:weight:net:680:g:sku",
    }

    blocking = [issue for issue in body["issues"] if issue["blocking"]]
    non_blocking = [issue for issue in body["issues"] if not issue["blocking"]]
    assert blocking and non_blocking
    assert all(issue["level"] == "blocking" for issue in blocking)
    assert {issue["level"] for issue in non_blocking} <= {"warning", "advisory"}


def test_repeated_analysis_does_not_open_duplicate_issues(conflict_admin: Admin) -> None:
    product_id, image_id, _by_size = setup(conflict_admin, "idem-repeat-setup")
    asset_ids = upload_sample_materials(conflict_admin, COMPLETE_SAMPLE_ID, "idem-repeat-material")
    path = CONFLICT_PATH.format(product_id=product_id)
    payload = analysis_body(asset_ids, sample_id=COMPLETE_SAMPLE_ID, image_id=image_id)

    first = conflict_admin.post(path, payload, "idem-repeat-first")
    second = conflict_admin.post(path, payload, "idem-repeat-second")
    assert first.status_code == 200 and second.status_code == 200

    left, right = first.json(), second.json()
    assert left["issue_count"] == right["issue_count"] > 0
    assert [issue["issue_key"] for issue in left["issues"]] == [
        issue["issue_key"] for issue in right["issues"]
    ]
    assert [issue["issue_id"] for issue in left["issues"]] == [
        issue["issue_id"] for issue in right["issues"]
    ]
    assert len({issue["issue_key"] for issue in left["issues"]}) == left["issue_count"]
    assert left["blocking_count"] == right["blocking_count"]
    assert left["candidates"] == right["candidates"]
    assert left["comparisons"] == right["comparisons"]
    assert left["rejected"] == right["rejected"]

    # 问题身份稳定：可按 issue_id 从列表定位到同一条。
    for issue in left["issues"]:
        assert issue["issue_id"] == f"iss-{issue['issue_key'][:16]}"


def test_analysis_never_confirms_or_mutates(conflict_admin: Admin) -> None:
    product_id, image_id, _by_size = setup(conflict_admin, "idem-readonly-setup")
    before = snapshot(conflict_admin, product_id)
    asset_ids = upload_sample_materials(conflict_admin, COMPLETE_SAMPLE_ID, "idem-readonly-material")

    body = conflict_admin.post(
        CONFLICT_PATH.format(product_id=product_id),
        analysis_body(asset_ids, sample_id=COMPLETE_SAMPLE_ID, image_id=image_id),
        "idem-readonly",
    ).json()

    for candidate in body["candidates"]:
        assert candidate["confirmed"] is False
        assert candidate["source"] == "ai"
    for issue in body["issues"]:
        assert issue["confirmed"] is False
        assert issue["status"] == "OPEN"
    for comparison in body["comparisons"]:
        assert comparison["confirmed"] is False

    keys = keys_of(body)
    for forbidden in FORBIDDEN_KEYS:
        assert forbidden not in keys
    for forbidden in ("price", "approved", "published", "export", "review"):
        assert forbidden not in keys

    serialized = str(body)
    for marker in PUBLIC_URL_MARKERS:
        assert marker not in serialized

    after = snapshot(conflict_admin, product_id)
    assert before == after


# --- 回放边界、幂等与权限 ---------------------------------------------


def test_replay_miss_and_output_invalid_return_no_issues(conflict_admin: Admin) -> None:
    product_id, image_id, _by_size = setup(conflict_admin, "idem-miss-setup")
    asset_ids = upload_sample_materials(conflict_admin, COMPLETE_SAMPLE_ID, "idem-miss-material")
    path = CONFLICT_PATH.format(product_id=product_id)

    absent = conflict_admin.post(
        path,
        analysis_body(asset_ids, sample_id=ABSENT_SAMPLE_ID, image_id=image_id),
        "idem-miss-sample",
    )
    assert absent.status_code == 409
    assert absent.json()["code"] == "REPLAY_MISS"
    assert absent.json()["options"] == ["reselect_sample", "stop"]
    assert "issues" not in absent.json()

    wrong_template = conflict_admin.post(
        path,
        analysis_body(
            asset_ids,
            image_id=image_id,
            template_version="conflict-analysis-v0",
        ),
        "idem-miss-template",
    )
    assert wrong_template.status_code == 409
    assert wrong_template.json()["code"] == "REPLAY_MISS"

    # 资料与样本不是同一份输入：#18 的摘要不匹配，同样不产出任何问题。
    other_ids = upload_sample_materials(conflict_admin, MISSING_SAMPLE_ID, "idem-miss-other")
    mismatch = conflict_admin.post(
        path,
        analysis_body(other_ids, sample_id=COMPLETE_SAMPLE_ID, image_id=image_id),
        "idem-miss-mismatch",
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["code"] == "REPLAY_MISS"

    # 需要规格参数表图片的样本少了图片：同样不命中回放。
    without_image = conflict_admin.post(
        path, analysis_body(asset_ids), "idem-miss-no-image"
    )
    assert without_image.status_code == 409
    assert without_image.json()["code"] == "REPLAY_MISS"


def test_idempotent_replay_and_conflict(conflict_admin: Admin) -> None:
    product_id, image_id, _by_size = setup(conflict_admin, "idem-idem-setup")
    asset_ids = upload_sample_materials(conflict_admin, COMPLETE_SAMPLE_ID, "idem-idem-material")
    path = CONFLICT_PATH.format(product_id=product_id)
    payload = analysis_body(asset_ids, sample_id=COMPLETE_SAMPLE_ID, image_id=image_id)

    first = conflict_admin.post(path, payload, "idem-analysis-replay")
    assert first.status_code == 200, first.text
    replay = conflict_admin.post(path, payload, "idem-analysis-replay")
    assert replay.status_code == 200
    assert replay.json()["analysis_id"] == first.json()["analysis_id"]

    conflict = conflict_admin.post(
        path,
        analysis_body(asset_ids, sample_id=MISSING_SAMPLE_ID, image_id=image_id),
        "idem-analysis-replay",
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"


def test_auth_csrf_and_material_scope(conflict_admin: Admin) -> None:
    product_id, image_id, _by_size = setup(conflict_admin, "idem-auth-setup")
    asset_ids = upload_sample_materials(conflict_admin, COMPLETE_SAMPLE_ID, "idem-auth-material")
    path = CONFLICT_PATH.format(product_id=product_id)
    payload = analysis_body(asset_ids, sample_id=COMPLETE_SAMPLE_ID, image_id=image_id)

    anonymous = TestClient(main.app)
    anonymous.cookies.clear()
    unauthenticated = anonymous.post(
        path,
        json=payload,
        headers={
            "Origin": ALLOWED_ORIGIN,
            main.CSRF_HEADER_NAME: conflict_admin.csrf,
            main.IDEMPOTENCY_HEADER_NAME: "idem-analysis-anon",
        },
    )
    assert unauthenticated.status_code == 401

    no_csrf = conflict_admin.client.post(
        path,
        json=payload,
        headers={
            "Origin": ALLOWED_ORIGIN,
            main.IDEMPOTENCY_HEADER_NAME: "idem-analysis-nocsrf",
        },
    )
    assert no_csrf.status_code == 403

    bad_origin = conflict_admin.post(
        path,
        payload,
        "idem-analysis-bad-origin",
        headers={"Origin": "https://evil.example"},
    )
    assert bad_origin.status_code == 403

    missing_key = conflict_admin.client.post(
        path,
        json=payload,
        headers={"Origin": ALLOWED_ORIGIN, main.CSRF_HEADER_NAME: conflict_admin.csrf},
    )
    assert missing_key.status_code == 400

    empty_materials = conflict_admin.post(path, analysis_body([]), "idem-analysis-empty")
    assert empty_materials.status_code == 422

    duplicated = conflict_admin.post(
        path,
        analysis_body([asset_ids[0], asset_ids[0]], image_id=image_id),
        "idem-analysis-duplicate",
    )
    assert duplicated.status_code == 422

    foreign = conflict_admin.upload(
        filename="供应商描述.txt",
        content=conflict_analysis.fixture_materials(COMPLETE_SAMPLE_ID)[0].data,
        content_type="text/plain",
        scope_id="other-scope",
        idem_key="idem-analysis-foreign",
    )
    assert foreign.status_code == 201, foreign.text
    cross_scope = conflict_admin.post(
        path,
        analysis_body([foreign.json()["asset_id"]], image_id=image_id),
        "idem-analysis-cross-scope",
    )
    assert cross_scope.status_code == 404
    assert cross_scope.json()["code"] == "ASSET_NOT_FOUND"

    forged = list(asset_ids)
    forged[0] = "ast-" + "0" * 32
    missing_asset = conflict_admin.post(
        path,
        analysis_body(forged, image_id=image_id),
        "idem-analysis-forged-asset",
    )
    assert missing_asset.status_code == 404
    assert missing_asset.json()["code"] == "ASSET_NOT_FOUND"

    foreign_image = conflict_admin.post(
        path,
        analysis_body(asset_ids, image_id="img-" + "0" * 32),
        "idem-analysis-foreign-image",
    )
    assert foreign_image.status_code == 404
    assert foreign_image.json()["code"] == "IMAGE_NOT_FOUND"


def test_analysis_reuses_normalization_output_without_rewriting_it(
    conflict_admin: Admin,
) -> None:
    """#19 只消费 #18 的输出：分组、证据数与被拒项与直接调用 #18 完全一致。"""
    product_id, image_id, by_size = setup(conflict_admin, "idem-reuse-setup")
    asset_ids = upload_sample_materials(conflict_admin, COMPLETE_SAMPLE_ID, "idem-reuse-material")

    body = conflict_admin.post(
        CONFLICT_PATH.format(product_id=product_id),
        analysis_body(asset_ids, sample_id=COMPLETE_SAMPLE_ID, image_id=image_id),
        "idem-reuse",
    ).json()

    materials = [
        main.assets.get_asset(main._task_scope(None), asset_id) for asset_id in asset_ids
    ]
    assert all(record is not None for record in materials)
    loaded = [
        main.text_candidates.MaterialInput(
            asset_id=record.asset_id,
            mime_type=record.mime_type,
            title=record.original_filename,
            data=main.assets.read_asset_content(record),
        )
        for record in materials
    ]
    direct = normalize_candidates.run_replay(
        sample_id=COMPLETE_SAMPLE_ID,
        template_version=normalize_candidates.FIXTURE_TEMPLATE_VERSION,
        output_contract_version=normalize_candidates.FIXTURE_OUTPUT_CONTRACT_VERSION,
        product_id=product_id,
        materials=loaded,
        image_id=image_id,
        active_skus=[
            record
            for record in main.skus.list_skus(main._task_scope(None), product_id)[0]
        ],
    )
    assert direct.succeeded
    assert body["normalize"]["group_count"] == len(direct.body["groups"])
    assert body["normalize"]["evidence_total"] == direct.body["evidence_total"]
    assert body["normalize"]["conflicts"] == direct.body["conflicts"]
    assert body["normalize"]["rejected"] == direct.body["rejected"]

    group_candidates = [
        item for item in body["candidates"] if item["kind"] == "normalized_group"
    ]
    assert len(group_candidates) == len(direct.body["groups"])
    for candidate, group in zip(group_candidates, direct.body["groups"]):
        assert candidate["group_id"] == group["group_id"]
        assert candidate["value"] == group["normalized_value"]
        assert candidate["applicable_sku_ids"] == group["applicable_sku_ids"]
        assert candidate["evidence_count"] == group["evidence_count"]
    assert by_size
