"""#108 修三个产品缺陷的契约测试（不需要 Docker）。

三个缺陷分别是：

1. 证据审核面板从不表达「一条事实适用哪些在册规格」——``api.ts`` 已经支持
   ``applicable_sku_ids``，但没有任何面板传它，五规格商品的必填规格级字段永远补不全；
2. ``demo_samples.build_xlsx`` 不写 ``[Content_Types].xml``，内置演示报价表过不了
   ``POST /api/v1/assets`` 的格式探测；
3. ``api.ts`` 的 ``runUnderstandingWorkflow`` 把 ``scope_id`` 放进查询串，而端点只读
   ``payload.scope_id``，非普通范围下必然 ``PRODUCT_NOT_FOUND``。

本文件同时钉住两条不得被放松的边界：

- **默认值只能是候选当前已有的适用规格**，绝不默认「全部规格」——否则等于给了一条
  一键绕过覆盖闸门的捷径；
- **未覆盖全部在册变体时生成仍然被拦**（反向用例），覆盖判定仍由后端按既有规则算。

全部走内置回放：不联网、不调用付费模型、不新增任何置真路径。
"""

from __future__ import annotations

import io
import re
import zipfile
from pathlib import Path
from typing import Any

import pytest

import app.main as main
from app import assets, conflict_analysis, demo_samples, listing_generation, mapping, text_candidates
from test_image_contract import (  # 复用 #10 的假存储与登录夹具
    Admin,
    admin,  # noqa: F401  pytest 夹具
    fake_assets,  # noqa: F401  pytest 夹具
    fake_images,  # noqa: F401  pytest 夹具
    fake_products,  # noqa: F401  pytest 夹具
    fake_skus,  # noqa: F401  pytest 夹具
    private_root,  # noqa: F401  pytest 夹具
)
from test_listing_generation_contract import (  # 复用 #28 的核实与生成夹具（坑 49）
    CANDIDATE_520,
    DEFAULT_SKUS,
    PRODUCT_ID,
    SCOPE_ID,
    generation_admin,  # noqa: F401  pytest 夹具
    generation_store,  # noqa: F401  pytest 夹具
    issue_by_code,
    listing_source,  # noqa: F401  pytest 夹具
    register,
    review_store,  # noqa: F401  pytest 夹具
    seed_confirmed,
    seed_workflow,
    workflow_store,  # noqa: F401  pytest 夹具
)
from test_listing_generation_contract import decide as decide_review

WORKFLOW_PATH = "/api/v1/products/{product_id}/understanding-workflow"
DECISIONS_PATH = "/api/v1/products/{product_id}/evidence-review/decisions"
ASSETS_PATH = "/api/v1/assets"

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_SRC = REPO_ROOT / "apps" / "web" / "src"
PANEL_SOURCE = (WEB_SRC / "EvidenceReviewPanel.vue").read_text(encoding="utf-8")
API_SOURCE = (WEB_SRC / "api.ts").read_text(encoding="utf-8")

OTHER_SCOPE_ID = "scope-coverage-108"
MISSING_ASSET_ID = "ast-does-not-exist"


# --- 缺陷 2：内置演示报价表必须能过真实上传端点 ------------------------


def test_demo_workbook_declares_the_content_types_part() -> None:
    """``build_xlsx`` 必须写出 ``[Content_Types].xml``：格式探测要求它存在。"""
    data = demo_samples.quote_workbook(demo_samples.QUOTE_A_ROWS)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = set(archive.namelist())
    assert "[Content_Types].xml" in names
    assert "xl/workbook.xml" in names
    assert "xl/worksheets/sheet1.xml" in names


def test_demo_workbook_passes_asset_format_validation() -> None:
    """格式校验通过，并且解析结果与修复前逐格一致（只多一个部件）。"""
    data = demo_samples.quote_workbook(demo_samples.QUOTE_A_ROWS)
    assert assets.validate_upload(demo_samples.XLSX_MIME, data) == demo_samples.XLSX_MIME

    workbook = mapping.parse_workbook(data)
    assert [sheet.name for sheet in workbook.sheets] == ["报价表"]
    sheet = workbook.sheets[0]
    assert list(sheet.headers) == list(demo_samples.QUOTE_HEADERS)
    rows = [
        tuple(cell.raw_value for cell in cells)
        for _row_number, cells in sheet.data_rows
    ]
    assert len(rows) == len(demo_samples.QUOTE_A_ROWS)
    assert rows[0] == demo_samples.QUOTE_A_ROWS[0]


@pytest.mark.parametrize("scenario", [demo_samples.SCENARIO_A, demo_samples.SCENARIO_B])
def test_builtin_demo_quote_uploads_through_the_asset_endpoint(
    admin: Admin, scenario: str
) -> None:
    """内置演示报价表现在能过 ``POST /api/v1/assets``（此前被 415 拒绝）。"""
    quote = next(
        item
        for item in demo_samples.scenario_files(scenario)
        if item.role == "quote"
    )
    response = admin.upload(
        filename=quote.file_name,
        content=quote.data,
        content_type=quote.mime_type,
        idem_key=f"idem-demo-quote-{scenario}",
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["mime_type"] == demo_samples.XLSX_MIME
    assert body["size_bytes"] == len(quote.data)


def test_replay_workbook_still_validates_after_the_shared_builder_changed() -> None:
    """回放夹具的工作簿由同一个 ``build_xlsx`` 派生：仍然必须可解析、可通过格式校验。"""
    raw = text_candidates._workbook(
        [("报价表", [list(demo_samples.QUOTE_HEADERS), *demo_samples.QUOTE_A_ROWS])]
    )
    assert assets.validate_upload(demo_samples.XLSX_MIME, raw) == demo_samples.XLSX_MIME
    sheet = mapping.parse_workbook(raw).sheets[0]
    assert len(sheet.data_rows) == len(demo_samples.QUOTE_A_ROWS)


# --- 缺陷 3：理解工作流的范围只能来自请求体 ----------------------------


def _workflow_body(scope_id: str | None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "asset_ids": [MISSING_ASSET_ID],
        "sample_id": conflict_analysis.COMPLETE_SAMPLE_ID,
        "template_version": conflict_analysis.FIXTURE_TEMPLATE_VERSION,
        "output_contract_version": conflict_analysis.FIXTURE_OUTPUT_CONTRACT_VERSION,
        "task_id": "tsk-0001",
        "input_generation": 1,
        "input_revision": 1,
    }
    if scope_id is not None:
        body["scope_id"] = scope_id
    return body


def test_workflow_resolves_the_product_by_body_scope(
    admin: Admin, fake_products: Any
) -> None:
    """请求体里的 ``scope_id`` 生效：商品查得到，随后才在资料查找处 404。"""
    record = fake_products.create_product(OTHER_SCOPE_ID, "非普通范围商品", "code-108-body")
    response = admin.post(
        WORKFLOW_PATH.format(product_id=record.product_id),
        _workflow_body(OTHER_SCOPE_ID),
        "wf-108-body-scope",
    )
    assert response.status_code == 404, response.text
    assert response.json()["code"] == "ASSET_NOT_FOUND"


def test_workflow_ignores_scope_id_in_the_query_string(
    admin: Admin, fake_products: Any
) -> None:
    """端点只读 ``payload.scope_id``：查询串里的范围被忽略，商品查不到。

    这条钉住「为什么前端必须把范围放进请求体」，而不是要求后端改读查询串。
    """
    record = fake_products.create_product(OTHER_SCOPE_ID, "非普通范围商品", "code-108-query")
    response = admin.post(
        WORKFLOW_PATH.format(product_id=record.product_id),
        _workflow_body(None),
        "wf-108-query-scope",
        params={"scope_id": OTHER_SCOPE_ID},
    )
    assert response.status_code == 404, response.text
    assert response.json()["code"] == "PRODUCT_NOT_FOUND"


def test_workflow_without_scope_still_uses_the_normal_scope(
    admin: Admin, fake_products: Any
) -> None:
    """普通范围行为不变：省略范围时按 ``normal`` 解析商品。"""
    record = fake_products.create_product(
        main.NORMAL_SCOPE_ID, "普通范围商品", "code-108-normal"
    )
    response = admin.post(
        WORKFLOW_PATH.format(product_id=record.product_id),
        _workflow_body(None),
        "wf-108-normal-scope",
    )
    assert response.status_code == 404, response.text
    assert response.json()["code"] == "ASSET_NOT_FOUND"


def test_api_ts_sends_scope_id_in_the_body_not_the_query() -> None:
    """``runUnderstandingWorkflow`` 必须把 ``scope_id`` 放进请求体，且不再拼查询串。"""
    start = API_SOURCE.index("export async function runUnderstandingWorkflow")
    end = API_SOURCE.index("export async function fetchUnderstandingWorkflow")
    body = API_SOURCE[start:end]
    assert "scope_id: params.scopeId ?? null" in body
    assert "buildQuery" not in body
    assert "understanding-workflow`" in body


# --- 缺陷 1：审核面板必须能表达「这条事实适用哪些在册规格」 --------------


def test_panel_submits_applicable_sku_ids() -> None:
    """面板提交决定时必须带上 ``applicableSkuIds``（此前从不传）。"""
    assert "applicableSkuIds:" in PANEL_SOURCE
    call = PANEL_SOURCE.index("submitEvidenceReviewDecision({")
    tail = PANEL_SOURCE[call : call + 1200]
    assert "applicableSkuIds" in tail


def test_panel_defaults_to_the_candidate_value_never_to_every_sku() -> None:
    """默认值只能来自候选原值；没有任何「默认全部规格」的捷径。"""
    assert "focus.value?.applicable_sku_ids" in PANEL_SOURCE
    assert "applicableSkuIds.value ?? focusApplicableSkuIds.value" in PANEL_SOURCE
    # 不得出现「把全部在册规格写进默认值」的写法。
    assert "skuChoices.value.map((sku) => sku.sku_id)" not in PANEL_SOURCE
    assert re.search(r"applicableSkuIds\.value\s*=\s*skuChoices", PANEL_SOURCE) is None


def test_panel_only_offers_the_selector_for_correcting_decisions() -> None:
    """后端只有「修正」决定会改写适用范围：选择器只在修正时出现并提交。"""
    assert "decision.value === 'correct' ? applicableSkuIds.value : null" in PANEL_SOURCE
    assert 'v-if="decision === \'correct\'"' in PANEL_SOURCE
    assert "review-applicable-skus" in PANEL_SOURCE


def test_panel_resets_the_selection_when_the_focus_changes() -> None:
    """换候选、换商品或提交成功后必须回到「未表达」，不能把上一条的选择带过去。"""
    assert PANEL_SOURCE.count("applicableSkuIds.value = null") >= 3


def test_api_ts_maps_applicable_sku_ids_into_the_request_body() -> None:
    """``api.ts`` 的两处映射保持不变：面板传的值确实进请求体。"""
    assert API_SOURCE.count("applicable_sku_ids: params.applicableSkuIds ?? null") == 2


def test_decision_endpoint_accepts_applicable_sku_ids_in_the_body(
    generation_admin: Admin, review_store: Any, workflow_store: Any
) -> None:
    """端到端：请求体里的 ``applicable_sku_ids`` 真的落到已确认事实上。"""
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    carrier = issue_by_code(snapshot, "SCOPE_DIFFERS")["issue_key"]
    response = generation_admin.post(
        DECISIONS_PATH.format(product_id=PRODUCT_ID),
        {
            "thread_id": snapshot["thread_id"],
            "issue_key": carrier,
            "decision": "correct",
            "reason": "两个在册规格的证据一致，人工放宽适用范围。",
            "expected_revision": 0,
            "candidate_id": CANDIDATE_520,
            "corrected_value": "520",
            "corrected_unit": "g",
            "applicable_sku_ids": ["sku-small", "sku-large"],
            "scope_id": SCOPE_ID,
        },
        "dk-108-http-widen",
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert sorted(body["fact"]["applicable_sku_ids"]) == ["sku-large", "sku-small"]


def test_accept_keeps_the_candidate_scope_even_when_sku_ids_are_sent(
    review_store: Any, workflow_store: Any
) -> None:
    """「采纳」沿用候选原值：后端只在「修正」时改写适用范围。

    这条钉住面板为什么只在「修正」时提供选择器——不假装采纳也能放宽范围。
    """
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    carrier = issue_by_code(snapshot, "SCOPE_DIFFERS")["issue_key"]
    outcome = decide_review(
        review_store,
        workflow_store,
        thread_id=snapshot["thread_id"],
        issue_key=carrier,
        decision="accept",
        decision_key="dk-accept-scope",
        expected_revision=0,
        candidate_id=CANDIDATE_520,
        applicable_sku_ids=["sku-small", "sku-large"],
    )
    assert outcome.status_code == 200, outcome.body
    assert outcome.body["fact"]["applicable_sku_ids"] == ["sku-small"]


def test_generation_stays_blocked_while_a_variant_is_uncovered(
    review_store: Any, workflow_store: Any, generation_store: Any, listing_source: Any
) -> None:
    """反向用例：必填规格级字段没有覆盖全部在册变体时，生成仍然被拦。"""
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    revision = seed_confirmed(review_store, workflow_store, snapshot, skip=("w680",))
    assert revision > 0

    outcome = listing_generation.generate_listing_draft(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        store=generation_store,
        review_store=review_store,
        listing_source=listing_source,
    )
    assert outcome.status_code == 422, outcome.body
    assert outcome.body["code"] == listing_generation.REQUIRED_FACTS_MISSING_CODE
    missing = {
        item["field_code"]: item["missing_sku_ids"]
        for item in outcome.body["coverage"]["missing"]
    }
    assert "net_weight" in missing
    assert missing["net_weight"] == ["sku-large"]


def test_widening_applicable_sku_ids_makes_generation_reachable(
    review_store: Any, workflow_store: Any, generation_store: Any, listing_source: Any
) -> None:
    """正向用例：人工用「修正」把这条事实的适用规格补到覆盖全部变体后，生成可达。"""
    snapshot = seed_workflow(workflow_store)
    register(review_store, workflow_store, snapshot["thread_id"])
    revision = seed_confirmed(review_store, workflow_store, snapshot, skip=("w680",))

    carrier = issue_by_code(snapshot, "SCOPE_DIFFERS")["issue_key"]
    widened = decide_review(
        review_store,
        workflow_store,
        thread_id=snapshot["thread_id"],
        issue_key=carrier,
        decision="correct",
        decision_key="dk-widen-scope",
        expected_revision=revision,
        candidate_id=CANDIDATE_520,
        corrected_value="520",
        corrected_unit="g",
        applicable_sku_ids=[sku.sku_id for sku in DEFAULT_SKUS],
        reason="证据表明两个在册规格都是 520 g：人工放宽适用范围。",
    )
    assert widened.status_code == 200, widened.body
    assert sorted(widened.body["fact"]["applicable_sku_ids"]) == ["sku-large", "sku-small"]

    outcome = listing_generation.generate_listing_draft(
        scope_id=SCOPE_ID,
        product_id=PRODUCT_ID,
        store=generation_store,
        review_store=review_store,
        listing_source=listing_source,
    )
    assert outcome.status_code == 200, outcome.body
    # 生成可达不等于获批：三条置真边界一个都没被放松。
    assert outcome.body["approved"] is False
    assert outcome.body["listing_approved"] is False
    assert outcome.body["approved_for_export"] is False
    assert outcome.body["guarantees"]["machine_may_confirm"] is False
    assert outcome.body["guarantees"]["machine_may_approve"] is False


def test_no_new_truth_setting_path_is_introduced() -> None:
    """本轮不新增任何置真路径：面板只提交决定字段，不写任何置真标志。"""
    call = PANEL_SOURCE.index("submitEvidenceReviewDecision({")
    tail = PANEL_SOURCE[call : call + 1200]
    for token in ("approved", "confirmed", "readback_verified", "downloadable"):
        assert token not in tail
    # 面板与 api.ts 都不给任何置真标志赋值。
    assert re.search(r"(approved|confirmed|readback_verified|downloadable)\s*=", PANEL_SOURCE) is None
    assert re.search(r"(approved|confirmed|readback_verified|downloadable)\s*=", API_SOURCE) is None
