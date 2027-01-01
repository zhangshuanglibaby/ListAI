"""#32 按冻结清单生成私有无图草稿 CSV 的接口契约测试（不需要 Docker）。

用内存替身替换会话、工作台、商品、SKU、图片与任务存储；#30 的审批存储、#29 的修订存储、
#28 的生成存储、#22 的核实存储与 #21 的检查点存储都使用模块自带的内存替身。
#32 自己的导出记录使用 ``draft_csv.InMemoryDraftCsvStore``（PostgreSQL 实现与之逐条对应，
真实迁移未在本机执行）。**导出文件写进 pytest 临时目录里的隔离私有卷**，测完随临时目录回收。

全部候选与语义判断只来自内置回放，不联网、不调用付费模型。

本文件同时钉住五条边界：

- **不新增置真路径**：``approved`` 仍只能由 #30 的人工 ``approve`` 置真，``confirmed`` 仍只能由
  #22 的人工 ``accept`` / ``correct`` 置真；``approved_for_export`` 只出现在 #32 自己的导出记录上，
  且只能由人工 admin 会话触发；
- **导出不能超出 #31 的冻结清单**：必须消费同一个 ``preview_digest``，旧摘要一律 409；
- **只写本地私有卷**：不写云对象存储、不拼公开图链、不发布到任何平台；响应体不含存储键与磁盘地址；
- **无图草稿**：11 列固定顺序，没有图片列、路径、图链、私有链接、报价与库存；
- **未通过回读前不可下载**：本模块不提供任何下载入口。
"""

from __future__ import annotations

import csv
import io
import re
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.claim_review as claim_review
import app.draft_csv as draft_csv
import app.evidence_review as evidence_review
import app.listing_generation as listing_generation
import app.listing_revisions as listing_revisions
import app.local_preview as local_preview
import app.main as main
import app.understanding_workflow as understanding_workflow
from app import conflict_analysis
from test_image_contract import ALLOWED_ORIGIN, Admin
from test_listing_generation_contract import (  # noqa: F401  pytest 夹具
    CANDIDATE_650,
    CANDIDATE_CLAIM,
    CANDIDATE_FABRIC,
    CANDIDATE_FIBER,
    COMPLETE_SAMPLE_ID,
    IMAGE_ID,
    OUTPUT_CONTRACT_VERSION,
    TEMPLATE_VERSION,
    FakeSku,
    admin,  # noqa: F401
    fake_assets,  # noqa: F401
    fake_images,  # noqa: F401
    fake_products,  # noqa: F401
    fake_skus,  # noqa: F401
    generation_store,  # noqa: F401
    issue_by_code,
    private_root,  # noqa: F401
    review_store,  # noqa: F401
    workflow_store,  # noqa: F401
)
from test_local_preview_contract import (  # noqa: F401  pytest 夹具与播种路径
    FIVE_SKUS,
    LISTING_A,
    LISTING_B,
    PRODUCT_A,
    PRODUCT_B,
    SCOPE_ID,
    TASK_A,
    TASK_B,
    TWO_SKUS,
    MultiListingSource,
    _decide,
    _listing_record,
    _prices,
    approve,
    claim_store,  # noqa: F401
    keys_of,
    listing_source,  # noqa: F401
    preview_admin,  # noqa: F401
    revision_store,  # noqa: F401
    seed_product,
)

EXPORTS_PATH = "/api/v1/exports"
EXPORTS_PREVIEW_PATH = "/api/v1/exports/preview"

PRODUCT_C = "prd-draft-c"
LISTING_C = "lst-draft-c"
TASK_C = "tsk-draft-c"
ONE_SKU = [FakeSku("sku-c-only", [{"name": "Color", "value": "黑色"}])]

TARGETS = [
    {"product_id": PRODUCT_A, "listing_id": LISTING_A},
    {"product_id": PRODUCT_B, "listing_id": LISTING_B},
]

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
    "local_path",
    "absolute_path",
    "download_url",
)

# 本模块源码层面不得出现的写入口、外呼入口与历史改写入口。
FORBIDDEN_SOURCE_TOKENS = (
    "apply_decision",
    "record_decision",
    "write_variant_prices",
    "create_listing",
    "insert_observation",
    "ingest_observation",
    "record_call",
    "ReplayNodeRunner",
    "extractions",
    "httpx",
    "urllib",
    "socket",
    "http://",
    "https://",
    "UPDATE ",
    "DELETE ",
    "DROP ",
    "claim_review_records",
    "listing_revision_versions",
    "requests.",
)


# --- 夹具 ---------------------------------------------------------------


@pytest.fixture()
def export_store() -> Any:
    memory = draft_csv.InMemoryDraftCsvStore()
    draft_csv.bind_store(memory)
    try:
        yield memory
    finally:
        draft_csv.bind_store(None)


@pytest.fixture()
def export_root(private_root: Path) -> Path:  # noqa: F811
    """隔离卷：pytest 临时目录下的私有根，导出文件只写在这里。"""
    return private_root


# --- 播种：走真实的人工路径 ---------------------------------------------


def seed_single_spec_product(
    *,
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    listing_source: MultiListingSource,
) -> dict[str, Any]:
    """单规格商品：一个 SKU、只有颜色一个维度。

    #28 要求每个变体至少有一个可渲染的选项，因此「完全没有选项的单一规格」在本仓库的
    真实链路上产生不了手稿；该分支改由 ``test_row_renderer_never_invents_options`` 直接钉住。
    """
    product_id = PRODUCT_C
    outcome = understanding_workflow.run_workflow(
        scope_id=SCOPE_ID,
        product_id=product_id,
        task_id=TASK_C,
        input_generation=1,
        input_revision=1,
        materials=list(conflict_analysis.fixture_materials(COMPLETE_SAMPLE_ID)),
        image_id=IMAGE_ID,
        active_skus=list(ONE_SKU),
        sample_id=COMPLETE_SAMPLE_ID,
        template_version=TEMPLATE_VERSION,
        output_contract_version=OUTPUT_CONTRACT_VERSION,
        store=workflow_store,
        record_call=lambda row: None,
    )
    assert outcome.status_code == 200, outcome.body
    snapshot = outcome.body
    registered = evidence_review.register_session(
        scope_id=SCOPE_ID,
        product_id=product_id,
        thread_id=snapshot["thread_id"],
        store=review_store,
        workflow_store=workflow_store,
    )
    assert registered.status_code == 200, registered.body

    required = issue_by_code(snapshot, "REQUIRED_MISSING")["issue_key"]
    claim_issue = issue_by_code(snapshot, "CLAIM_SEMANTIC_DIFFERENCE")["issue_key"]

    revision = 0
    for name, candidate_id in (("fabric", CANDIDATE_FABRIC), ("fiber", CANDIDATE_FIBER)):
        revision = _decide(
            review_store,
            workflow_store,
            product_id=product_id,
            thread_id=snapshot["thread_id"],
            issue_key=required,
            decision="accept",
            decision_key=f"{product_id}-{name}",
            expected_revision=revision,
            candidate_id=candidate_id,
        )
    revision = _decide(
        review_store,
        workflow_store,
        product_id=product_id,
        thread_id=snapshot["thread_id"],
        issue_key=required,
        decision="correct",
        decision_key=f"{product_id}-weight",
        expected_revision=revision,
        candidate_id=CANDIDATE_650,
        corrected_value="650",
        corrected_unit="g",
        corrected_scope="sku",
        corrected_caliber="net",
        applicable_sku_ids=[ONE_SKU[0].sku_id],
    )
    revision = _decide(
        review_store,
        workflow_store,
        product_id=product_id,
        thread_id=snapshot["thread_id"],
        issue_key=required,
        decision="recheck",
        decision_key=f"{product_id}-weight-recheck",
        expected_revision=revision,
        recheck_passed=True,
    )
    revision = _decide(
        review_store,
        workflow_store,
        product_id=product_id,
        thread_id=snapshot["thread_id"],
        issue_key=claim_issue,
        decision="accept",
        decision_key=f"{product_id}-claim",
        expected_revision=revision,
        candidate_id=CANDIDATE_CLAIM,
    )
    revision = _decide(
        review_store,
        workflow_store,
        product_id=product_id,
        thread_id=snapshot["thread_id"],
        issue_key=claim_issue,
        decision="recheck",
        decision_key=f"{product_id}-claim-recheck",
        expected_revision=revision,
        recheck_passed=True,
    )

    listing_source.add(
        product_id, _listing_record(product_id, LISTING_C, ONE_SKU), _prices(ONE_SKU)
    )
    draft = listing_generation.generate_listing_draft(
        scope_id=SCOPE_ID,
        product_id=product_id,
        store=generation_store,
        review_store=review_store,
        listing_source=listing_source,
    )
    assert draft.status_code == 200, draft.body
    seeded = listing_revisions.create_seed_revision(
        scope_id=SCOPE_ID,
        product_id=product_id,
        draft_id=draft.body["draft"]["draft_id"],
        store=revision_store,
        generation_store=generation_store,
        review_store=review_store,
        listing_source=listing_source,
    )
    assert seeded.status_code == 201, seeded.body
    return {"revision": seeded.body["revision"], "fact_revision": revision}


def seed_all(
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    *,
    with_single: bool = False,
) -> dict[str, Any]:
    """播种 A（五 SKU）与 B（两 SKU），并走 #30 的唯一人工批准路径各批准一次。"""
    seed_product(
        product_id=PRODUCT_A,
        listing_id=LISTING_A,
        task_id=TASK_A,
        skus=FIVE_SKUS,
        extra_sku_ids=["sku-a-medium", "sku-a-blue-small", "sku-a-blue-large"],
        workflow_store=workflow_store,
        review_store=review_store,
        generation_store=generation_store,
        revision_store=revision_store,
        listing_source=listing_source,
    )
    seed_product(
        product_id=PRODUCT_B,
        listing_id=LISTING_B,
        task_id=TASK_B,
        skus=TWO_SKUS,
        extra_sku_ids=[],
        workflow_store=workflow_store,
        review_store=review_store,
        generation_store=generation_store,
        revision_store=revision_store,
        listing_source=listing_source,
    )
    if with_single:
        seed_single_spec_product(
            workflow_store=workflow_store,
            review_store=review_store,
            generation_store=generation_store,
            revision_store=revision_store,
            listing_source=listing_source,
        )
    for product_id in (PRODUCT_A, PRODUCT_B) + ((PRODUCT_C,) if with_single else ()):
        outcome, _verification = approve(
            product_id=product_id,
            claim_store=claim_store,
            revision_store=revision_store,
            review_store=review_store,
            listing_source=listing_source,
            key=f"approve-{product_id}",
        )
        assert outcome.status_code == 201, outcome.body
    return {
        "claim_store": claim_store,
        "revision_store": revision_store,
        "review_store": review_store,
        "listing_source": listing_source,
    }


def current_revision(scene: dict[str, Any], product_id: str, listing_id: str) -> dict[str, Any]:
    rows = claim_review._revisions_of(
        scene["revision_store"], SCOPE_ID, product_id, listing_id
    )
    current = claim_review._latest_revision(rows)
    assert current is not None
    return current


def hand_edit(
    scene: dict[str, Any],
    product_id: str,
    listing_id: str,
    field: str,
    texts: list[str],
    edit_id: str,
    *,
    replace: bool = False,
) -> None:
    """经 #29 的人工编辑入口改写指定字段；引用与适用范围逐字沿用第一条句子。"""
    revision = current_revision(scene, product_id, listing_id)
    blocks = list(revision["fields"])
    block = listing_revisions._block(blocks, field)
    statements = [dict(item) for item in listing_revisions._statements(block)]
    assert statements, f"夹具的 {field} 字段必须至少有一条句子"
    template = statements[0]
    extra = [
        {
            "text": text,
            "fact_ids": list(template["fact_ids"]),
            "applies_to_kind": template["applies_to_kind"],
            "applies_to_sku_ids": list(template["applies_to_sku_ids"]),
        }
        for text in texts
    ]
    outcome = listing_revisions.apply_manual_edit(
        scope_id=SCOPE_ID,
        product_id=product_id,
        listing_id=listing_id,
        expected_version=int(revision["version"]),
        edits=[{"field": field, "statements": extra if replace else statements + extra}],
        edit_id=edit_id,
        store=scene["revision_store"],
        review_store=scene["review_store"],
        listing_source=scene["listing_source"],
    )
    assert outcome.status_code == 201, outcome.body


def hand_edit_bullets(
    scene: dict[str, Any], product_id: str, listing_id: str, texts: list[str], edit_id: str
) -> None:
    hand_edit(
        scene,
        product_id,
        listing_id,
        listing_revisions.FIELD_BULLETS,
        texts,
        edit_id,
    )


def reapprove(scene: dict[str, Any], product_id: str, key: str) -> None:
    outcome, _verification = approve(
        product_id=product_id,
        claim_store=scene["claim_store"],
        revision_store=scene["revision_store"],
        review_store=scene["review_store"],
        listing_source=scene["listing_source"],
        key=key,
    )
    assert outcome.status_code == 201, outcome.body


def preview_of(scene: dict[str, Any], targets: list[dict[str, Any]] | None = None):
    return local_preview.read_preview(
        scope_id=SCOPE_ID,
        targets=targets or TARGETS,
        store=scene["claim_store"],
        revision_store=scene["revision_store"],
        review_store=scene["review_store"],
        listing_source=scene["listing_source"],
    )


def export_of(
    scene: dict[str, Any],
    preview: dict[str, Any],
    selection: Any,
    *,
    ack: Any = True,
    key: str = "export-key-1",
    targets: list[dict[str, Any]] | None = None,
):
    return draft_csv.create_export(
        scope_id=SCOPE_ID,
        targets=targets or TARGETS,
        preview_id=preview["preview_id"],
        preview_digest=preview["preview_digest"],
        selection=selection,
        ack_no_images=ack,
        idempotency_key=key,
        actor="admin",
        export_store=None,
        claim_store=scene["claim_store"],
        revision_store=scene["revision_store"],
        review_store=scene["review_store"],
        listing_source=scene["listing_source"],
    )


def select_all(preview: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"product_id": item["product_id"], "sku_ids": list(item["variant_sku_ids"])}
        for item in preview["products"]
        if item["eligible"]
    ]


def select_only(preview: dict[str, Any], product_id: str) -> list[dict[str, Any]]:
    return [
        {
            "product_id": product_id,
            "sku_ids": list(preview["full_set"][product_id]),
        }
    ]


def export_files(root: Path) -> list[Path]:
    directory = root / "exports"
    if not directory.exists():
        return []
    return sorted(item for item in directory.iterdir() if item.is_file())


def read_rows(path: Path) -> list[list[str]]:
    return [list(row) for row in csv.reader(io.StringIO(path.read_text("utf-8"), newline=""))]


def values_of(row: list[str]) -> dict[str, str]:
    return dict(zip(draft_csv.EXPORT_COLUMNS, row))


# --- 路由、源码与迁移 ---------------------------------------------------


def test_routes_are_registered_and_no_download_entry_exists() -> None:
    paths = main.app.openapi()["paths"]
    assert EXPORTS_PATH in paths
    assert "post" in paths[EXPORTS_PATH]
    assert "get" in paths[EXPORTS_PATH]
    assert EXPORTS_PATH + "/{export_id}" in paths
    assert "get" in paths[EXPORTS_PATH + "/{export_id}"]
    assert EXPORTS_PREVIEW_PATH in paths

    # 未通过回读前不可下载：#32 自己不提供任何下载入口。
    # 下载入口由 #33 提供（/api/v1/exports/{export_id}/download 与 /api/v1/downloads），
    # 且只服务「回读真的通过并登记成功」的导出；#32 的结构性保证保持不变。
    assert draft_csv._guarantees()["download_entry_provided"] is False
    assert draft_csv._guarantees()["readback_verified"] is False
    assert draft_csv._guarantees()["downloadable"] is False


def test_module_has_no_duplicate_top_level_names() -> None:
    source = Path(draft_csv.__file__).read_text("utf-8")
    names = [
        line.split()[1].split("(")[0]
        for line in source.splitlines()
        if re.match(r"^(def|class) ", line)
    ]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    assert duplicates == []


def test_source_never_touches_other_write_surfaces_or_calls_out() -> None:
    source = Path(draft_csv.__file__).read_text("utf-8")
    for token in FORBIDDEN_SOURCE_TOKENS:
        assert token not in source, token

    # 唯一的写入面是本模块自己的导出记录表。
    inserts = re.findall(r"INSERT INTO (\w+)", source)
    assert set(inserts) == {"draft_csv_exports"}

    # 打开文件的唯一方式是 os.open（不跟随符号链接、不复用已有文件）。
    for match in re.finditer(r"(?<![\w.])open\(", source):
        prefix = source[max(0, match.start() - 3) : match.start()]
        assert prefix == "os.", source[max(0, match.start() - 20) : match.end()]


def test_migration_matches_module_schema() -> None:
    migration = Path(draft_csv.__file__).resolve().parents[1] / "migrations" / "versions"
    target = migration / "0027_draft_csv_exports.py"
    assert target.exists()
    text_value = target.read_text("utf-8")
    module_sql = " ".join(draft_csv.SCHEMA_STATEMENTS[0].split())
    migration_sql = " ".join(
        text_value.split("UPGRADE_STATEMENTS = (", 1)[1].split('"""', 2)[1].split()
    )
    assert module_sql == migration_sql


# --- 五行样本 -----------------------------------------------------------


def test_export_writes_five_rows_one_handle_and_draft_flags(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    export_root: Path,
) -> None:
    scene = seed_all(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    preview = preview_of(scene).body
    assert preview["eligible_product_ids"] == [PRODUCT_A, PRODUCT_B]

    outcome = export_of(scene, preview, select_only(preview, PRODUCT_A), key="five-rows")
    assert outcome.succeeded, outcome.body
    assert outcome.status_code == 202
    assert outcome.body["status"] == "written"
    assert outcome.body["counts"]["rows"] == 5
    assert outcome.body["counts"]["skus"] == 5
    assert outcome.body["template"]["columns"] == list(draft_csv.EXPORT_COLUMNS)
    assert len(draft_csv.EXPORT_COLUMNS) == 11

    files = export_files(export_root)
    assert len(files) == 1
    rows = read_rows(files[0])
    assert rows[0] == list(draft_csv.EXPORT_COLUMNS)
    assert len(rows) == 6  # 表头 + 五行

    handles = {values_of(row)["URL handle"] for row in rows[1:]}
    assert len(handles) == 1
    handle = handles.pop()
    assert handle == f"backpack-{PRODUCT_A}"

    skus = [values_of(row)["SKU"] for row in rows[1:]]
    assert sorted(skus) == sorted(sku.sku_id for sku in FIVE_SKUS)
    assert len(set(skus)) == 5  # 一行一 SKU

    first = values_of(rows[1])
    assert first["Title"]
    assert first["Description"]
    assert "Net weight" in first["Description"]  # 卖点合入正文
    assert first["Status"] == "draft"
    assert first["Published on online store"] == "false"
    assert first["Option1 name"] == "Color"
    assert first["Option2 name"] == "Size"

    for row in rows[2:]:
        values = values_of(row)
        assert values["Title"] == ""
        assert values["Description"] == ""
        assert values["Status"] == ""
        assert values["Published on online store"] == ""
        assert values["URL handle"] == handle
        assert values["SKU"]
        assert re.fullmatch(r"\d+\.\d{2}", values["Price"])
        assert values["Option1 name"] == "Color"
        assert values["Option2 name"] == "Size"

    # Price 只有十进制美元金额：没有货币符号，也没有库存或报价列。
    for row in rows[1:]:
        assert "$" not in values_of(row)["Price"]
        assert "USD" not in values_of(row)["Price"]

    # 无图：没有图片列、路径、图链。
    body = files[0].read_text("utf-8")
    assert "http" not in body.lower()
    assert ".png" not in body.lower() and ".jpg" not in body.lower()
    assert "/data/private" not in body

    # 冻结明细：纳入项与排除项都留在记录里。
    assert outcome.body["included"][0]["product_id"] == PRODUCT_A
    assert outcome.body["included"][0]["row_count"] == 5
    assert outcome.body["excluded"] == []
    assert outcome.body["approved_for_export"] is True
    assert outcome.body["readback_verified"] is False
    assert outcome.body["download_available"] is False
    assert outcome.body["final_status_reached"] is False


# --- 单规格样本 ---------------------------------------------------------


def test_export_of_single_spec_product_uses_first_option_group_only(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    export_root: Path,
) -> None:
    scene = seed_all(
        workflow_store,
        review_store,
        generation_store,
        revision_store,
        claim_store,
        listing_source,
        with_single=True,
    )
    targets = [{"product_id": PRODUCT_C, "listing_id": LISTING_C}]
    preview = preview_of(scene, targets).body
    assert preview["eligible_product_ids"] == [PRODUCT_C]

    outcome = export_of(
        scene, preview, select_only(preview, PRODUCT_C), key="single-spec", targets=targets
    )
    assert outcome.succeeded, outcome.body
    assert outcome.body["counts"]["rows"] == 1

    files = export_files(export_root)
    assert len(files) == 1
    rows = read_rows(files[0])
    assert len(rows) == 2
    values = values_of(rows[1])
    assert values["SKU"] == "sku-c-only"
    assert values["Option1 name"] == "Color"
    assert values["Option1 value"] == "黑色"
    # 单维度只占用第一组选项；第二组必须留空，不捏造尺寸。
    assert values["Option2 name"] == ""
    assert values["Option2 value"] == ""
    assert values["Status"] == "draft"
    assert values["Published on online store"] == "false"
    assert re.fullmatch(r"\d+\.\d{2}", values["Price"])


def test_row_renderer_never_invents_options_for_a_bare_sku() -> None:
    """没有选项的单一规格不捏造颜色或尺寸（渲染层直接钉住）。"""
    rows = [
        draft_csv._row(
            title="Bare SKU",
            description="Body",
            handle="bare-sku",
            status="draft",
            published="false",
            sku_id="sku-bare",
            price="10.00",
            options=[],
        )
    ]
    assert rows[0][7:] == ["", "", "", ""]
    data = draft_csv.render_csv(rows)
    assert draft_csv.parse_csv(data) == [list(draft_csv.EXPORT_COLUMNS)] + rows


# --- 多款转义样本 -------------------------------------------------------


def test_export_of_two_products_escapes_quotes_commas_and_newlines(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    export_root: Path,
) -> None:
    scene = seed_all(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    hand_edit_bullets(
        scene,
        PRODUCT_B,
        LISTING_B,
        ['Packed as "flat, folded" unit.', "Second line\nwith a hard break."],
        "escape-edit",
    )
    reapprove(scene, PRODUCT_B, "approve-b-after-edit")

    preview = preview_of(scene).body
    assert preview["eligible_product_ids"] == [PRODUCT_A, PRODUCT_B]

    outcome = export_of(scene, preview, select_all(preview), key="two-products")
    assert outcome.succeeded, outcome.body
    assert outcome.body["counts"]["products"] == 2
    assert outcome.body["counts"]["rows"] == 7

    files = export_files(export_root)
    assert len(files) == 1
    raw = files[0].read_bytes()
    # UTF-8，无 BOM。
    assert not raw.startswith(b"\xef\xbb\xbf")
    rows = read_rows(files[0])
    assert rows[0] == list(draft_csv.EXPORT_COLUMNS)
    assert len(rows) == 8

    # 每行与一个 SKU 对应；同款同 handle，跨款不冲突。
    handles = [values_of(row)["URL handle"] for row in rows[1:]]
    assert handles.count(f"backpack-{PRODUCT_A}") == 5
    assert handles.count(f"backpack-{PRODUCT_B}") == 2
    assert len({values_of(row)["SKU"] for row in rows[1:]}) == 7

    # 转义样本：引号、逗号与换行回读后逐字一致。
    body_rows = [
        values_of(row)["Description"]
        for row in rows[1:]
        if values_of(row)["Description"]
    ]
    assert len(body_rows) == 2  # 每款只有首行有正文
    joined = "\n".join(body_rows)
    assert 'Packed as "flat, folded" unit.' in joined
    assert "Second line\nwith a hard break." in joined
    # 原始字节里字段确实被引号包住并做了双引号转义。
    text_value = raw.decode("utf-8")
    assert '""flat, folded""' in text_value


# --- 拒绝路径：不产生新文件，也不产生成功回执 ---------------------------


def _assert_no_file_and_no_receipt(root: Path, store: Any, outcome: Any) -> None:
    assert not outcome.succeeded
    assert outcome.body.get("export_id") is None
    assert outcome.body.get("file_created") is False
    assert export_files(root) == []
    assert store.records == {}
    assert store.writes == []


def test_stale_preview_is_rejected_without_creating_a_file(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    export_root: Path,
) -> None:
    scene = seed_all(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    preview = preview_of(scene).body
    selection = select_only(preview, PRODUCT_B)

    # 预检后改价：旧摘要必须失效。
    listing_source.prices[PRODUCT_B] = [
        type(row)(row.sku_id, "99.00") for row in listing_source.prices[PRODUCT_B]
    ]
    outcome = export_of(scene, preview, selection, key="stale-key")
    assert outcome.status_code == 409
    assert outcome.body["code"] == local_preview.STALE_PREVIEW_CODE
    _assert_no_file_and_no_receipt(export_root, export_store, outcome)


def test_missing_variant_is_rejected_without_creating_a_file(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    export_root: Path,
) -> None:
    scene = seed_all(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    preview = preview_of(scene).body
    incomplete = [{"product_id": PRODUCT_B, "sku_ids": [TWO_SKUS[0].sku_id]}]

    outcome = export_of(scene, preview, incomplete, key="missing-variant")
    assert outcome.status_code == 409
    assert outcome.body["code"] == local_preview.VARIANT_SET_INCOMPLETE_CODE
    _assert_no_file_and_no_receipt(export_root, export_store, outcome)


def test_missing_no_image_ack_is_rejected_without_creating_a_file(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    export_root: Path,
) -> None:
    scene = seed_all(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    preview = preview_of(scene).body

    outcome = export_of(scene, preview, select_only(preview, PRODUCT_B), ack=False, key="no-ack")
    assert outcome.status_code == 422
    assert outcome.body["code"] == local_preview.NO_IMAGE_ACK_REQUIRED_CODE
    _assert_no_file_and_no_receipt(export_root, export_store, outcome)


def test_empty_selection_is_rejected_without_creating_a_file(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    export_root: Path,
) -> None:
    scene = seed_all(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    preview = preview_of(scene).body

    outcome = export_of(scene, preview, [], key="empty-selection")
    assert outcome.status_code == 422
    assert outcome.body["code"] == local_preview.EMPTY_SELECTION_CODE
    _assert_no_file_and_no_receipt(export_root, export_store, outcome)


def test_selecting_an_excluded_product_is_rejected(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    export_root: Path,
) -> None:
    scene = seed_all(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    # A 缺一条售价 → 整款排除。
    listing_source.prices[PRODUCT_A] = _prices(FIVE_SKUS, skip={"sku-a-medium"})
    preview = preview_of(scene).body
    assert preview["eligible_product_ids"] == [PRODUCT_B]
    assert preview["excluded"][0]["product_id"] == PRODUCT_A

    outcome = export_of(
        scene, preview, select_only(preview, PRODUCT_A), key="excluded-product"
    )
    assert outcome.status_code == 409
    assert outcome.body["code"] == local_preview.SELECTION_NOT_ELIGIBLE_CODE
    _assert_no_file_and_no_receipt(export_root, export_store, outcome)


def test_selection_outside_the_preview_scope_is_rejected(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    export_root: Path,
) -> None:
    scene = seed_all(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    preview = preview_of(scene).body

    outcome = export_of(
        scene,
        preview,
        [{"product_id": "prd-not-in-preview", "sku_ids": ["sku-x"]}],
        key="illegal-scope",
    )
    assert outcome.status_code == 422
    assert outcome.body["code"] == local_preview.SELECTION_UNKNOWN_PRODUCT_CODE
    _assert_no_file_and_no_receipt(export_root, export_store, outcome)


# --- 幂等 ---------------------------------------------------------------


def test_same_idempotency_key_creates_only_one_export_id(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    export_root: Path,
) -> None:
    scene = seed_all(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    preview = preview_of(scene).body
    selection = select_only(preview, PRODUCT_B)

    first = export_of(scene, preview, selection, key="same-key")
    assert first.succeeded, first.body
    assert first.status_code == 202
    assert first.body["replayed"] is False

    second = export_of(scene, preview, selection, key="same-key")
    assert second.succeeded
    assert second.status_code == 200
    assert second.body["replayed"] is True
    assert second.body["export_id"] == first.body["export_id"]
    assert len(export_store.records) == 1
    assert len(export_files(export_root)) == 1

    # 同键异体：冲突，且不新建任何东西。
    other = export_of(scene, preview, select_only(preview, PRODUCT_A), key="same-key")
    assert other.status_code == 409
    assert other.body["code"] == draft_csv.IDEMPOTENCY_CONFLICT_CODE
    assert len(export_store.records) == 1
    assert len(export_files(export_root)) == 1


# --- 公式风险与 LOCAL_ONLY ----------------------------------------------


def test_formula_risk_is_located_and_rejected_without_rewriting(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    export_root: Path,
) -> None:
    scene = seed_all(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    # 字段整体以 ``=`` 开头才会被电子表格当成公式；改写标题使其首字符为 ``=``。
    hand_edit(
        scene,
        PRODUCT_B,
        LISTING_B,
        listing_revisions.FIELD_TITLE,
        ["=SUM(AB) backpack"],
        "formula-edit",
        replace=True,
    )
    reapprove(scene, PRODUCT_B, "approve-b-formula")
    preview = preview_of(scene).body

    revision_before = current_revision(scene, PRODUCT_B, LISTING_B)
    outcome = export_of(scene, preview, select_only(preview, PRODUCT_B), key="formula-key")
    assert outcome.status_code == 422
    assert outcome.body["code"] == draft_csv.FORMULA_RISK_CODE
    errors = outcome.body["field_errors"]
    assert errors
    assert {item["column"] for item in errors} == {"Title"}
    assert {item["product_id"] for item in errors} == {PRODUCT_B}
    assert errors[0]["leading_character"] == "="
    _assert_no_file_and_no_receipt(export_root, export_store, outcome)

    # 不擅改审批内容：修订逐字不变。
    revision_after = current_revision(scene, PRODUCT_B, LISTING_B)
    assert revision_after["content_digest"] == revision_before["content_digest"]


def test_local_only_rejects_paths_links_and_image_references(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    export_root: Path,
) -> None:
    scene = seed_all(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    hand_edit_bullets(
        scene,
        PRODUCT_B,
        LISTING_B,
        ["Stored under /data/private/secret.", "Gallery at https://example.com/a.png."],
        "local-only-edit",
    )
    reapprove(scene, PRODUCT_B, "approve-b-local-only")
    preview = preview_of(scene).body

    outcome = export_of(scene, preview, select_only(preview, PRODUCT_B), key="local-only-key")
    assert outcome.status_code == 422
    assert outcome.body["code"] == draft_csv.LOCAL_ONLY_VIOLATION_CODE
    kinds = {item["kind"] for item in outcome.body["field_errors"]}
    assert "local_path" in kinds
    assert "image_link" in kinds
    assert "image_reference" in kinds
    _assert_no_file_and_no_receipt(export_root, export_store, outcome)


# --- 边界：置真路径、响应体、原子改名、失败回收 -------------------------


def test_export_never_sets_approved_or_confirmed_flags(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    export_root: Path,
) -> None:
    scene = seed_all(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    preview = preview_of(scene).body
    outcome = export_of(scene, preview, select_only(preview, PRODUCT_B), key="flag-key")
    assert outcome.succeeded, outcome.body

    # #30 的审批记录里 approved_for_export 仍恒为假：本模块不写审批存储。
    records = claim_store.list_records(SCOPE_ID, PRODUCT_B, LISTING_B)
    assert records
    assert all(row["approved_for_export"] is False for row in records)

    guarantees = outcome.body["guarantees"]
    assert guarantees["may_set_approved"] is False
    assert guarantees["may_set_confirmed"] is False
    assert guarantees["machine_may_export"] is False
    assert guarantees["auto_export"] is False
    assert guarantees["may_set_approved_for_export"] is True
    assert guarantees["approved_for_export_scope"] == "draft_csv_exports"
    assert guarantees["claim_review_approved_for_export_untouched"] is True
    assert guarantees["download_entry_provided"] is False
    assert guarantees["readback_verified"] is False
    assert guarantees["temp_and_target_same_volume"] is True
    assert guarantees["atomic_rename"] is True


def test_response_never_leaks_storage_key_or_disk_address(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    export_root: Path,
) -> None:
    scene = seed_all(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    preview = preview_of(scene).body
    outcome = export_of(scene, preview, select_only(preview, PRODUCT_B), key="leak-key")
    assert outcome.succeeded, outcome.body

    assert not (keys_of(outcome.body) & set(FORBIDDEN_KEYS))
    text_value = str(outcome.body)
    assert str(export_root) not in text_value
    assert "/data/private" not in text_value
    assert "http" not in text_value.lower()

    stored = export_store.find_export(SCOPE_ID, outcome.body["export_id"])
    assert stored is not None
    assert re.fullmatch(r"[0-9a-f]{32}", stored["storage_key"])
    assert stored["storage_key"] not in text_value

    # 成功文案明确是本地校验，且不含最终状态。
    assert outcome.body["notices"]["local_check"].startswith("本地校验")
    assert outcome.body["status_label"] != local_preview.FINAL_STATUS_LABEL
    assert outcome.body["final_status_reached"] is False


def test_temp_file_is_replaced_atomically_on_the_same_volume(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    export_root: Path,
) -> None:
    scene = seed_all(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    preview = preview_of(scene).body
    outcome = export_of(scene, preview, select_only(preview, PRODUCT_B), key="atomic-key")
    assert outcome.succeeded, outcome.body

    directory = export_root / "exports"
    names = sorted(item.name for item in directory.iterdir())
    # 临时文件已被原子改名消费：目录里只剩一个目标文件，没有任何 .tmp 残片。
    assert len(names) == 1
    assert not any(name.startswith(".tmp-") for name in names)

    target = directory / names[0]
    import hashlib

    assert hashlib.sha256(target.read_bytes()).hexdigest() == outcome.body["file"]["digest"]
    assert target.stat().st_size == outcome.body["file"]["size_bytes"]


def test_write_failure_leaves_no_receipt_and_no_fragment(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    export_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scene = seed_all(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    preview = preview_of(scene).body

    def boom(storage_key: str, data: bytes) -> None:
        raise draft_csv.ExportFileError("export storage unavailable")

    monkeypatch.setattr(draft_csv, "write_export_file", boom)
    outcome = export_of(scene, preview, select_only(preview, PRODUCT_B), key="boom-key")
    assert outcome.status_code == 503
    assert outcome.body["code"] == draft_csv.EXPORT_WRITE_FAILED_CODE
    _assert_no_file_and_no_receipt(export_root, export_store, outcome)


def test_registration_failure_removes_the_written_file(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    export_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scene = seed_all(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    preview = preview_of(scene).body

    def boom(bundle: dict[str, Any]) -> dict[str, Any]:
        raise draft_csv.DraftCsvStoreError("draft csv storage unavailable")

    monkeypatch.setattr(export_store, "commit", boom)
    outcome = export_of(scene, preview, select_only(preview, PRODUCT_B), key="commit-boom")
    assert outcome.status_code == 503
    assert outcome.body["code"] == draft_csv.EXPORT_WRITE_FAILED_CODE
    assert outcome.body.get("export_id") is None
    assert export_files(export_root) == []


def test_store_error_becomes_503(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    export_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scene = seed_all(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    preview = preview_of(scene).body

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise draft_csv.DraftCsvStoreError("boom")

    monkeypatch.setattr(export_store, "find_by_key", boom)
    outcome = export_of(scene, preview, select_only(preview, PRODUCT_B), key="store-boom")
    assert outcome.status_code == 503
    assert export_files(export_root) == []


# --- HTTP ---------------------------------------------------------------


def test_http_export_requires_session_csrf_and_idempotency_key(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    export_root: Path,
) -> None:
    scene = seed_all(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    preview = preview_of(scene).body
    body = {
        "targets": TARGETS,
        "preview_id": preview["preview_id"],
        "preview_digest": preview["preview_digest"],
        "selection": select_only(preview, PRODUCT_B),
        "ack_no_images": True,
    }

    anonymous = TestClient(main.app)
    unauthenticated = anonymous.post(
        EXPORTS_PATH, json=body, headers={"Origin": ALLOWED_ORIGIN}
    )
    assert unauthenticated.status_code == 401

    no_csrf = preview_admin.client.post(
        EXPORTS_PATH, json=body, headers={"Origin": ALLOWED_ORIGIN}
    )
    assert no_csrf.status_code == 403

    bad_origin = preview_admin.client.post(
        EXPORTS_PATH,
        json=body,
        headers={
            "Origin": "http://evil.example",
            main.CSRF_HEADER_NAME: preview_admin.csrf,
            main.IDEMPOTENCY_HEADER_NAME: "http-key",
        },
    )
    assert bad_origin.status_code == 403

    no_key = preview_admin.post(EXPORTS_PATH, body, None)
    assert no_key.status_code == 400
    assert no_key.json()["code"] == "missing_idempotency_key"
    assert export_files(export_root) == []

    created = preview_admin.post(EXPORTS_PATH, body, "http-key")
    assert created.status_code == 202, created.text
    payload = created.json()
    assert payload["export_id"].startswith("exp-")
    assert payload["notices"]["local_simulation"] == local_preview.LOCAL_SIMULATION_NOTICE
    assert not (keys_of(payload) & set(FORBIDDEN_KEYS))
    assert len(export_files(export_root)) == 1

    # 同键重试只建一个导出 ID。
    again = preview_admin.post(EXPORTS_PATH, body, "http-key")
    assert again.status_code == 202
    assert again.json()["export_id"] == payload["export_id"]
    assert len(export_files(export_root)) == 1

    # 同键异体：409。
    other = preview_admin.post(
        EXPORTS_PATH, {**body, "selection": select_only(preview, PRODUCT_A)}, "http-key"
    )
    assert other.status_code == 409

    listed = preview_admin.get(EXPORTS_PATH)
    assert listed.status_code == 200
    assert len(listed.json()["items"]) == 1

    detail = preview_admin.get(f"{EXPORTS_PATH}/{payload['export_id']}")
    assert detail.status_code == 200
    assert detail.json()["export_id"] == payload["export_id"]
    assert detail.json()["download_available"] is False

    missing = preview_admin.get(f"{EXPORTS_PATH}/exp-{'0' * 32}")
    assert missing.status_code == 404

    # 没有下载入口：任何导出路径下都没有 download。
    assert f"{EXPORTS_PATH}/{payload['export_id']}/download" not in main.app.openapi()["paths"]
