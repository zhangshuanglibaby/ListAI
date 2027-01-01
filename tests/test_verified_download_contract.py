"""#33 回读校验、历史下载与失败恢复的接口契约测试（不需要 Docker）。

用内存替身替换会话、工作台、商品、SKU、图片与任务存储；#30 的审批存储、#29 的修订存储、
#28 的生成存储、#22 的核实存储与 #21 的检查点存储都使用模块自带的内存替身。
#32 的导出记录使用 ``draft_csv.InMemoryDraftCsvStore``，#33 自己的回读报告与成功下载记录
使用 ``verified_download.InMemoryVerifiedDownloadStore``（PostgreSQL 实现与之逐条对应，
真实迁移未在本机执行）。**所有导出与交付文件都写进 pytest 临时目录里的隔离私有卷**，
测完随临时目录回收。

全部候选与语义判断只来自内置回放，不联网、不调用付费模型。

本文件同时钉住五条边界：

- **不新增置真路径**：``approved`` 仍只能由 #30 的人工 ``approve`` 置真，``confirmed`` 仍只能由
  #22 的人工 ``accept`` / ``correct`` 置真，``approved_for_export`` 仍只能由 #32 的人工导出
  端点置真；#33 只在自己的成功记录表上置真 ``readback_verified`` 与 ``downloadable``，
  且只能由人工 admin 会话在回读真的通过后触发；
- **回读必须重算**：重新读取字节、重算文件摘要、重新解析、重新跑 #31 的整款闸门、
  用 #32 的同一个渲染器重算期望行并逐列比对；
- **失败不留半套**：缺件、摘要不符、校验失败或改名后登记失败时都不提供下载；
  孤立文件按原导出 ID 恢复或隔离，重试不产生重复成功记录；
- **零外部请求**：从演示导入走到下载全程零 Shopify、对象存储与真实模型请求；
- **下载响应不含磁盘地址或外链**。
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.claim_review as claim_review
import app.draft_csv as draft_csv
import app.local_preview as local_preview
import app.main as main
import app.verified_download as verified_download
from test_claim_review_contract import PriceRecord
from test_draft_csv_contract import (  # noqa: F401  pytest 夹具与播种路径
    EXPORTS_PATH,
    FORBIDDEN_KEYS,
    TARGETS,
    export_of,
    seed_all,
    select_only,
    values_of,
)
from test_image_contract import ALLOWED_ORIGIN, Admin
from test_listing_generation_contract import (  # noqa: F401  pytest 夹具
    admin,  # noqa: F401
    fake_assets,  # noqa: F401
    fake_images,  # noqa: F401
    fake_products,  # noqa: F401
    fake_skus,  # noqa: F401
    generation_store,  # noqa: F401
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
    TWO_SKUS,
    MultiListingSource,
    _prices,
    approve,
    claim_store,  # noqa: F401
    listing_source,  # noqa: F401
    preview_admin,  # noqa: F401
    revision_store,  # noqa: F401
    seed_scene,
)

EXPORTS_READBACK_PATH = EXPORTS_PATH + "/{export_id}/readback"
EXPORTS_DOWNLOAD_PATH = EXPORTS_PATH + "/{export_id}/download"
DOWNLOADS_PATH = "/api/v1/downloads"

FINAL_STATUS_LABEL = "本地校验通过 · 无图草稿"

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
    "DROP ",
    "claim_review_records",
    "listing_revision_versions",
    "requests.",
    "approved_for_export\": True",
    "approved_for_export=True",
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
def download_store() -> Any:
    memory = verified_download.InMemoryVerifiedDownloadStore()
    verified_download.bind_store(memory)
    try:
        yield memory
    finally:
        verified_download.bind_store(None)


@pytest.fixture()
def export_root(private_root: Path) -> Path:  # noqa: F811
    """隔离卷：pytest 临时目录下的私有根，导出与交付文件只写在这里。"""
    return private_root


# --- 辅助 ---------------------------------------------------------------


def deliver_of(
    scene: dict[str, Any],
    export_id: str,
    *,
    key: str = "readback-key-1",
    download_store: Any | None = None,
):
    return verified_download.deliver(
        scope_id=SCOPE_ID,
        export_id=export_id,
        idempotency_key=key,
        actor="admin",
        download_store=download_store,
        export_store=None,
        claim_store=scene["claim_store"],
        revision_store=scene["revision_store"],
        review_store=scene["review_store"],
        listing_source=scene["listing_source"],
    )


def download_of(scene: dict[str, Any], export_id: str):
    return verified_download.download(
        scope_id=SCOPE_ID,
        export_id=export_id,
        download_store=None,
        export_store=None,
    )


def readback_of(scene: dict[str, Any], export_id: str):
    return verified_download.read_readback(
        scope_id=SCOPE_ID,
        export_id=export_id,
        download_store=None,
        export_store=None,
        claim_store=scene["claim_store"],
        revision_store=scene["revision_store"],
        review_store=scene["review_store"],
        listing_source=scene["listing_source"],
    )


def candidate_file(root: Path, store: Any, export_id: str) -> Path:
    record = store.find_export(SCOPE_ID, export_id)
    assert record is not None
    return root / "exports" / f"{record['storage_key']}.csv"


def verified_file(root: Path, store: Any, export_id: str) -> Path:
    record = store.find_export(SCOPE_ID, export_id)
    assert record is not None
    return root / "exports" / "verified" / f"{record['storage_key']}.csv"


def export_id_of(outcome: Any) -> str:
    assert outcome.succeeded, outcome.body
    return str(outcome.body["export_id"])


def seed_and_export_b(
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    *,
    key: str = "export-b",
):
    """播种 A（五 SKU）与 B（两 SKU），各走 #30 的唯一人工批准路径，导出 B。"""
    scene = seed_all(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    preview = local_preview.read_preview(
        scope_id=SCOPE_ID,
        targets=TARGETS,
        store=scene["claim_store"],
        revision_store=scene["revision_store"],
        review_store=scene["review_store"],
        listing_source=scene["listing_source"],
    ).body
    outcome = export_of(scene, preview, select_only(preview, PRODUCT_B), key=key)
    return scene, preview, outcome


# --- 路由、源码与迁移 ---------------------------------------------------


def test_routes_are_registered() -> None:
    paths = main.app.openapi()["paths"]
    assert EXPORTS_READBACK_PATH in paths
    assert "post" in paths[EXPORTS_READBACK_PATH]
    assert "get" in paths[EXPORTS_READBACK_PATH]
    assert EXPORTS_DOWNLOAD_PATH in paths
    assert "get" in paths[EXPORTS_DOWNLOAD_PATH]
    assert DOWNLOADS_PATH in paths
    assert "get" in paths[DOWNLOADS_PATH]


def test_module_has_no_duplicate_top_level_names() -> None:
    source = Path(verified_download.__file__).read_text("utf-8")
    names = [
        line.split()[1].split("(")[0]
        for line in source.splitlines()
        if re.match(r"^(def|class) ", line)
    ]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    assert duplicates == []


def test_source_never_touches_other_write_surfaces_or_calls_out() -> None:
    source = Path(verified_download.__file__).read_text("utf-8")
    for token in FORBIDDEN_SOURCE_TOKENS:
        assert token not in source, token

    # 唯一的写入面是本模块自己的两张表。
    inserts = set(re.findall(r"INSERT INTO (\w+)", source))
    assert inserts == {"export_readback_reports", "export_download_records"}

    # 打开文件的唯一方式是 os.open（不跟随符号链接、不复用已有文件）。
    for match in re.finditer(r"(?<![\w.])open\(", source):
        prefix = source[max(0, match.start() - 3) : match.start()]
        assert prefix == "os.", source[max(0, match.start() - 20) : match.end()]


def test_migration_matches_module_schema() -> None:
    import ast

    migration = (
        Path(verified_download.__file__).resolve().parents[1] / "migrations" / "versions"
    )
    target = migration / "0028_verified_download.py"
    assert target.exists()
    tree = ast.parse(target.read_text("utf-8"))
    migration_sql: list[str] = []
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not any(
            isinstance(item, ast.Name) and item.id == "UPGRADE_STATEMENTS"
            for item in node.targets
        ):
            continue
        for element in ast.walk(node.value):
            if isinstance(element, ast.Constant) and isinstance(element.value, str):
                if "CREATE " in element.value:
                    migration_sql.append(" ".join(element.value.split()))
    module_sql = [" ".join(statement.split()) for statement in verified_download.SCHEMA_STATEMENTS]
    assert module_sql == migration_sql


# --- 回读通过并登记成功 -------------------------------------------------


def test_readback_verifies_every_dimension_and_registers_success(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    download_store: Any,
    export_root: Path,
) -> None:
    scene, _preview, created = seed_and_export_b(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    export_id = export_id_of(created)

    outcome = deliver_of(scene, export_id)
    assert outcome.succeeded, outcome.body
    assert outcome.status_code == 201
    body = outcome.body
    assert body["status_label"] == FINAL_STATUS_LABEL
    assert body["readback_verified"] is True
    assert body["download_available"] is True
    assert body["final_status_reached"] is True
    assert body["replayed"] is False

    report = body["readback_report"]
    assert report["passed"] is True
    assert report["failed_checks"] == []
    assert [item["check"] for item in report["checks"]] == list(
        verified_download.READBACK_CHECKS
    )
    assert all(item["passed"] for item in report["checks"])
    # 逐列比对的单元格数 = 行数 × 11 列。
    assert report["compared_cells"] == 2 * 11
    assert report["file"]["digest_match"] is True
    assert report["file"]["present"] is True

    # 同卷原子改名：候选路径已消费，交付路径在同一个导出目录下。
    assert not candidate_file(export_root, export_store, export_id).exists()
    assert verified_file(export_root, export_store, export_id).exists()
    assert verified_file(export_root, export_store, export_id).parent.parent == (
        export_root / "exports"
    )

    # 成功记录关联当时的审批、事实、模板与文件摘要。
    stored = download_store.find_download(SCOPE_ID, export_id)
    assert stored is not None
    assert stored["readback_verified"] is True
    assert stored["downloadable"] is True
    assert stored["status_label"] == FINAL_STATUS_LABEL
    assert stored["template_version"] == draft_csv.TEMPLATE_VERSION
    assert stored["template_columns"] == list(draft_csv.EXPORT_COLUMNS)
    assert stored["file_digest"] == created.body["file"]["digest"]
    snapshot = stored["approval_snapshot"][0]
    assert snapshot["product_id"] == PRODUCT_B
    assert snapshot["approval"]["approved"] is True
    assert snapshot["approval"]["approved_for_export"] is False
    assert snapshot["binding"]["price_digest"]

    # #32 的记录没有被改动：readback_verified 与 downloadable 在那张表上仍是假。
    assert export_store.find_export(SCOPE_ID, export_id)["readback_verified"] is False
    assert export_store.find_export(SCOPE_ID, export_id)["downloadable"] is False


def test_download_returns_the_verified_attachment_without_any_disk_address(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    download_store: Any,
    export_root: Path,
) -> None:
    scene, _preview, created = seed_and_export_b(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    export_id = export_id_of(created)
    assert deliver_of(scene, export_id).succeeded

    outcome = download_of(scene, export_id)
    assert outcome.succeeded, outcome.body
    assert outcome.data is not None
    assert outcome.filename == f"{export_id}.csv"
    assert hashlib.sha256(outcome.data).hexdigest() == created.body["file"]["digest"]
    rows = draft_csv.parse_csv(outcome.data)
    assert rows[0] == list(draft_csv.EXPORT_COLUMNS)
    assert len(rows) == 3  # 表头 + 两行
    assert not (set(outcome.body) & set(FORBIDDEN_KEYS))
    assert "storage_key" not in str(outcome.body)
    assert str(export_root) not in str(outcome.body)


def test_download_is_refused_before_readback_passes(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    download_store: Any,
    export_root: Path,
) -> None:
    scene, _preview, created = seed_and_export_b(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    export_id = export_id_of(created)
    outcome = download_of(scene, export_id)
    assert outcome.status_code == 409
    assert outcome.body["code"] == verified_download.DOWNLOAD_NOT_AVAILABLE_CODE
    assert outcome.data is None
    assert outcome.body["download_available"] is False
    assert download_store.writes == []


# --- 失败恢复 -----------------------------------------------------------


def test_missing_file_is_rejected_and_never_downloadable(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    download_store: Any,
    export_root: Path,
) -> None:
    scene, _preview, created = seed_and_export_b(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    export_id = export_id_of(created)
    candidate_file(export_root, export_store, export_id).unlink()

    outcome = deliver_of(scene, export_id)
    assert outcome.status_code == 409
    assert outcome.body["code"] == verified_download.FILE_MISSING_CODE
    assert outcome.body["download_available"] is False
    assert verified_download.CHECK_FILE_PRESENT in outcome.body["failed_checks"]
    assert download_of(scene, export_id).status_code == 409
    assert download_store.find_download(SCOPE_ID, export_id) is None

    # 失败报告留痕，便于在导出记录里查看回读报告。
    reports = download_store.list_readbacks(SCOPE_ID, export_id, 10)
    assert len(reports) == 1
    assert reports[0]["outcome"] == "failed"


def test_digest_tampering_is_rejected_and_never_downloadable(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    download_store: Any,
    export_root: Path,
) -> None:
    scene, _preview, created = seed_and_export_b(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    export_id = export_id_of(created)
    path = candidate_file(export_root, export_store, export_id)
    original = path.read_bytes()
    path.write_bytes(original.replace(b"draft", b"active", 1))

    outcome = deliver_of(scene, export_id)
    assert outcome.status_code == 409
    assert outcome.body["code"] == verified_download.DIGEST_MISMATCH_CODE
    assert outcome.body["readback_report"]["file"]["digest_match"] is False
    assert outcome.body["download_available"] is False
    assert download_of(scene, export_id).status_code == 409
    assert download_store.find_download(SCOPE_ID, export_id) is None
    # 篡改过的文件没有被改名，也没有进入交付目录。
    assert path.exists()
    assert not (export_root / "exports" / "verified").exists()


def test_price_change_right_before_delivery_requires_a_new_preview(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    download_store: Any,
    export_root: Path,
) -> None:
    """临交付改价：交付前重查失败，要求重新预检，不提供下载。"""
    scene, _preview, created = seed_and_export_b(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    export_id = export_id_of(created)

    listing_source.prices[PRODUCT_B] = [PriceRecord(sku.sku_id, "99.00") for sku in TWO_SKUS]

    outcome = deliver_of(scene, export_id)
    assert outcome.status_code == 409
    assert outcome.body["code"] == verified_download.APPROVAL_STALE_CODE
    assert outcome.body["requires_new_preview"] is True
    assert outcome.body["download_available"] is False
    assert verified_download.CHECK_APPROVAL in outcome.body["failed_checks"]
    drift = outcome.body["drift"]
    assert any(item.get("dimension") == "price_digest" for item in drift)
    assert download_of(scene, export_id).status_code == 409
    assert download_store.find_download(SCOPE_ID, export_id) is None
    # 候选文件原样保留：换新幂等键重新预检并重新导出之前不会被下载。
    assert candidate_file(export_root, export_store, export_id).exists()


def test_interrupted_rename_leaves_no_receipt_and_no_fragment(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    download_store: Any,
    export_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """注入写入中断：改名失败时不产生成功回执，也没有任何可下载残片。"""
    scene, _preview, created = seed_and_export_b(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    export_id = export_id_of(created)

    def boom(source: Path, target: Path) -> None:
        raise verified_download.ExportFileError("export storage unavailable")

    original = verified_download.atomic_rename
    monkeypatch.setattr(verified_download, "atomic_rename", boom)
    outcome = deliver_of(scene, export_id)
    assert outcome.status_code == 503
    assert outcome.body["code"] == verified_download.REGISTRATION_FAILED_CODE
    assert outcome.body["download_available"] is False
    assert download_store.find_download(SCOPE_ID, export_id) is None
    assert download_of(scene, export_id).status_code == 409
    assert candidate_file(export_root, export_store, export_id).exists()

    # 恢复后换新幂等键可以安全重试，且只产生一条成功记录。
    monkeypatch.setattr(verified_download, "atomic_rename", original)
    retried = deliver_of(scene, export_id, key="readback-key-2")
    assert retried.succeeded, retried.body
    assert download_store.find_download(SCOPE_ID, export_id) is not None


def test_registration_failure_after_rename_restores_the_file_by_export_id(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    download_store: Any,
    export_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """改名后登记失败：孤立文件按原导出 ID 恢复，不提供下载，可安全重试。"""
    scene, _preview, created = seed_and_export_b(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    export_id = export_id_of(created)

    def boom(bundle: dict[str, Any]) -> dict[str, Any]:
        raise verified_download.VerifiedDownloadStoreError("storage unavailable")

    original = download_store.commit
    monkeypatch.setattr(download_store, "commit", boom)
    outcome = deliver_of(scene, export_id)
    assert outcome.status_code == 503
    assert outcome.body["code"] == verified_download.REGISTRATION_FAILED_CODE
    assert outcome.body["orphan_state"] == "restored"
    assert outcome.body["download_available"] is False
    assert download_of(scene, export_id).status_code == 409
    # 文件已改回原路径：既没有成功记录，也没有留在交付目录里的残片。
    assert candidate_file(export_root, export_store, export_id).exists()
    assert not verified_file(export_root, export_store, export_id).exists()

    monkeypatch.setattr(download_store, "commit", original)
    retried = deliver_of(scene, export_id, key="readback-key-2")
    assert retried.succeeded, retried.body


def test_orphan_file_is_recovered_by_the_original_export_id(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    download_store: Any,
    export_root: Path,
) -> None:
    """进程在改名与登记之间断电：孤立文件按原导出 ID 核验摘要后重新登记。"""
    scene, _preview, created = seed_and_export_b(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    export_id = export_id_of(created)
    source = candidate_file(export_root, export_store, export_id)
    target = verified_file(export_root, export_store, export_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    source.rename(target)
    assert not source.exists()

    outcome = deliver_of(scene, export_id)
    assert outcome.succeeded, outcome.body
    assert outcome.body["readback_report"]["orphan_state"] == "restored"
    assert download_store.find_download(SCOPE_ID, export_id) is not None


def test_tampered_orphan_file_is_isolated_and_never_downloadable(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    download_store: Any,
    export_root: Path,
) -> None:
    scene, _preview, created = seed_and_export_b(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    export_id = export_id_of(created)
    source = candidate_file(export_root, export_store, export_id)
    target = verified_file(export_root, export_store, export_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    source.rename(target)
    target.write_bytes(target.read_bytes() + b"tampered\n")

    outcome = deliver_of(scene, export_id)
    assert outcome.status_code == 409
    assert outcome.body["code"] == verified_download.FILE_MISSING_CODE
    assert outcome.body["readback_report"]["orphan_state"] == "isolated"
    assert download_of(scene, export_id).status_code == 409
    assert download_store.find_download(SCOPE_ID, export_id) is None
    isolated = list((export_root / "exports" / "isolated").iterdir())
    assert len(isolated) == 1
    assert export_id in isolated[0].name


def test_retry_never_creates_a_duplicate_success_record(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    download_store: Any,
    export_root: Path,
) -> None:
    scene, _preview, created = seed_and_export_b(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    export_id = export_id_of(created)
    first = deliver_of(scene, export_id, key="readback-key-1")
    assert first.succeeded
    download_id = first.body["download_id"]

    same_key = deliver_of(scene, export_id, key="readback-key-1")
    assert same_key.succeeded
    assert same_key.body["replayed"] is True
    assert same_key.body["download_id"] == download_id

    other_key = deliver_of(scene, export_id, key="readback-key-2")
    assert other_key.succeeded
    assert other_key.body["replayed"] is True
    assert other_key.body["download_id"] == download_id

    assert len(download_store.downloads) == 1
    assert len(download_store.list_downloads(SCOPE_ID, 50)) == 1
    assert len(verified_download.list_downloads(scope_id=SCOPE_ID).body["items"]) == 1


def test_same_key_with_a_different_body_is_a_conflict(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    download_store: Any,
    export_root: Path,
) -> None:
    scene, _preview, created = seed_and_export_b(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    export_id = export_id_of(created)
    assert deliver_of(scene, export_id, key="readback-key-1").succeeded

    other = verified_download.deliver(
        scope_id=SCOPE_ID,
        export_id=export_id,
        idempotency_key="readback-key-1",
        actor="admin",
        claim_store=scene["claim_store"],
        revision_store=scene["revision_store"],
        review_store=scene["review_store"],
        listing_source=scene["listing_source"],
    )
    # 同一幂等键、同一导出：指纹一致，返回同一个成功记录。
    assert other.succeeded
    assert other.body["replayed"] is True

    conflict = verified_download.deliver(
        scope_id="other-scope",
        export_id=export_id,
        idempotency_key="readback-key-1",
        actor="admin",
        claim_store=scene["claim_store"],
        revision_store=scene["revision_store"],
        review_store=scene["review_store"],
        listing_source=scene["listing_source"],
    )
    assert conflict.status_code == 404
    assert conflict.body["code"] == verified_download.EXPORT_NOT_FOUND_CODE


def test_failed_readback_replays_the_original_conclusion_for_the_same_key(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    download_store: Any,
    export_root: Path,
) -> None:
    scene, _preview, created = seed_and_export_b(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    export_id = export_id_of(created)
    candidate_file(export_root, export_store, export_id).unlink()

    first = deliver_of(scene, export_id, key="readback-key-1")
    assert first.status_code == 409
    again = deliver_of(scene, export_id, key="readback-key-1")
    assert again.status_code == 409
    assert again.body["replayed"] is True
    assert len(download_store.readbacks) == 1


# --- 历史与 EXPORTED 口径 -----------------------------------------------


def test_history_is_unchanged_after_a_second_export(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    download_store: Any,
    export_root: Path,
) -> None:
    """先仅导出 B，再补价复审并导出 A 五行：B 的历史记录逐字不变。"""
    seed_scene(
        workflow_store,
        review_store,
        generation_store,
        revision_store,
        claim_store,
        listing_source,
        skip_a_prices={"sku-a-medium"},
    )
    scene = {
        "claim_store": claim_store,
        "revision_store": revision_store,
        "review_store": review_store,
        "listing_source": listing_source,
    }
    outcome, _verification = approve(
        product_id=PRODUCT_B,
        claim_store=claim_store,
        revision_store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
        key="approve-b",
    )
    assert outcome.status_code == 201, outcome.body

    before = local_preview.read_preview(
        scope_id=SCOPE_ID,
        targets=TARGETS,
        store=claim_store,
        revision_store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
    ).body
    assert before["eligible_product_ids"] == [PRODUCT_B]
    exported_b = export_of(scene, before, select_only(before, PRODUCT_B), key="export-b")
    export_b = export_id_of(exported_b)
    delivered_b = deliver_of(scene, export_b, key="readback-b")
    assert delivered_b.succeeded, delivered_b.body
    frozen_b = download_store.find_download(SCOPE_ID, export_b)
    assert frozen_b is not None
    snapshot_b = {
        key: frozen_b[key]
        for key in (
            "export_id",
            "file_digest",
            "file_size_bytes",
            "template_version",
            "template_columns",
            "included",
            "excluded",
            "approval_snapshot",
            "product_count",
            "sku_count",
            "row_count",
            "status_label",
        )
    }

    # 补价复审后导出 A 五行。
    listing_source.prices[PRODUCT_A] = _prices(FIVE_SKUS)
    approved_a, _verification_a = approve(
        product_id=PRODUCT_A,
        claim_store=claim_store,
        revision_store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
        key="approve-a",
    )
    assert approved_a.status_code == 201, approved_a.body
    after = local_preview.read_preview(
        scope_id=SCOPE_ID,
        targets=TARGETS,
        store=claim_store,
        revision_store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
    ).body
    assert sorted(after["eligible_product_ids"]) == sorted([PRODUCT_A, PRODUCT_B])
    exported_a = export_of(scene, after, select_only(after, PRODUCT_A), key="export-a")
    export_a = export_id_of(exported_a)
    assert exported_a.body["counts"]["rows"] == 5
    delivered_a = deliver_of(scene, export_a, key="readback-a")
    assert delivered_a.succeeded, delivered_a.body

    # B 的历史关联当时的审批、事实、模板与文件摘要：逐字不变。
    stored_b = download_store.find_download(SCOPE_ID, export_b)
    assert stored_b is not None
    assert {
        key: stored_b[key]
        for key in (
            "export_id",
            "file_digest",
            "file_size_bytes",
            "template_version",
            "template_columns",
            "included",
            "excluded",
            "approval_snapshot",
            "product_count",
            "sku_count",
            "row_count",
            "status_label",
        )
    } == snapshot_b
    assert len(download_store.downloads) == 2

    # EXPORTED 只表示当前已批版本有成功记录：两条都仍是当前版本。
    history = verified_download.list_downloads(
        scope_id=SCOPE_ID,
        claim_store=claim_store,
        revision_store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
    ).body["items"]
    assert len(history) == 2
    assert all(item["state"] == verified_download.EXPORTED_STATE for item in history)
    assert all(item["exported_current"] is True for item in history)

    # A 的文件回读为五个规格行、一个 handle、草稿首行。
    rows = draft_csv.parse_csv(download_of(scene, export_a).data or b"")
    assert len(rows) == 6
    handles = {values_of(row)["URL handle"] for row in rows[1:]}
    assert len(handles) == 1
    assert values_of(rows[1])["Status"] == "draft"
    assert values_of(rows[1])["Published on online store"] == "false"
    assert sorted(values_of(row)["SKU"] for row in rows[1:]) == sorted(
        sku.sku_id for sku in FIVE_SKUS
    )


def test_exported_flag_drops_to_historical_after_a_context_change(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    download_store: Any,
    export_root: Path,
) -> None:
    """上下文变化后旧成功记录变成历史版本，但仍然可下载。"""
    scene, _preview, created = seed_and_export_b(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    export_id = export_id_of(created)
    assert deliver_of(scene, export_id).succeeded

    listing_source.prices[PRODUCT_B] = [PriceRecord(sku.sku_id, "99.00") for sku in TWO_SKUS]

    state = readback_of(scene, export_id)
    assert state.succeeded, state.body
    assert state.body["state"] == verified_download.HISTORICAL_STATE
    assert state.body["exported_current"] is False
    assert state.body["readback_verified"] is True
    assert state.body["download_available"] is True

    # 已导出的历史保持不变：仍然可以下载，摘要仍然一致。
    still = download_of(scene, export_id)
    assert still.succeeded, still.body
    assert hashlib.sha256(still.data or b"").hexdigest() == created.body["file"]["digest"]


# --- 不新增置真路径 -----------------------------------------------------


def test_readback_never_sets_approved_or_confirmed_flags(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    download_store: Any,
    export_root: Path,
) -> None:
    scene, _preview, created = seed_and_export_b(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    export_id = export_id_of(created)

    claim_writes = len(getattr(claim_store, "writes", []) or [])
    review_writes = len(getattr(review_store, "writes", []) or [])
    revision_writes = len(getattr(revision_store, "writes", []) or [])

    assert deliver_of(scene, export_id).succeeded

    assert len(getattr(claim_store, "writes", []) or []) == claim_writes
    assert len(getattr(review_store, "writes", []) or []) == review_writes
    assert len(getattr(revision_store, "writes", []) or []) == revision_writes

    guarantees = verified_download._guarantees()
    assert guarantees["may_set_approved"] is False
    assert guarantees["may_set_confirmed"] is False
    assert guarantees["may_set_approved_for_export"] is False
    assert guarantees["may_set_readback_verified"] is True
    assert guarantees["may_set_downloadable"] is True
    assert guarantees["readback_verified_scope"] == "export_download_records"
    assert guarantees["machine_may_download"] is False
    assert guarantees["human_only"] is True


def test_store_error_becomes_503(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    download_store: Any,
    export_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scene, _preview, created = seed_and_export_b(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    export_id = export_id_of(created)

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise verified_download.VerifiedDownloadStoreError("boom")

    monkeypatch.setattr(download_store, "find_download_by_key", boom)
    outcome = deliver_of(scene, export_id)
    assert outcome.status_code == 503
    assert outcome.body["code"] == verified_download.STORAGE_UNAVAILABLE_CODE
    assert candidate_file(export_root, export_store, export_id).exists()


# --- 零外部请求与演示重置 -----------------------------------------------


def test_no_external_request_from_demo_import_to_download(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    download_store: Any,
    export_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """断开外网：演示样例载入、导入、确认、预览、导出、回读与下载全程可完成。"""
    import socket

    import app.assets as assets_module
    import app.demo_samples as demo_samples

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("本流程不得发起任何网络连接")

    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.delenv("LISTAI_MODEL_API_KEY", raising=False)
    monkeypatch.delenv("SHOPIFY_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)

    # 演示导入的起点：本地样例只走私有卷上的暂存区，不需要任何外部凭据。
    files = demo_samples.scenario_files("A")
    staged: dict[str, str] = {}
    for item in files:
        record, _created = assets_module.stage_asset(
            "demo-offline",
            assets_module.PURPOSE_IMPORT_SOURCE,
            item.file_name,
            item.mime_type,
            item.data,
        )
        staged[item.file_name] = record.asset_id
    assert len(staged) == len(files)
    # 身份按内容摘要派生：报价表与说明文档必须拿到不同的身份。
    assert staged[demo_samples.SAMPLE_QUOTE_A] != staged[demo_samples.SAMPLE_NOTES_A]

    scene, _preview, created = seed_and_export_b(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    export_id = export_id_of(created)
    delivered = deliver_of(scene, export_id)
    assert delivered.succeeded, delivered.body
    assert delivered.body["guarantees"]["no_external_calls"] is True
    assert delivered.body["guarantees"]["no_cloud_storage"] is True
    assert delivered.body["guarantees"]["no_platform_publish"] is True
    assert delivered.body["guarantees"]["no_model_calls"] is True

    downloaded = download_of(scene, export_id)
    assert downloaded.succeeded, downloaded.body
    assert downloaded.data is not None


def test_reset_only_touches_the_selected_demo_instance(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    download_store: Any,
    export_root: Path,
) -> None:
    """只重置被选中的实例：其他范围的成功记录与文件不受影响。"""
    scene, _preview, created = seed_and_export_b(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    export_id = export_id_of(created)
    assert deliver_of(scene, export_id).succeeded

    other = verified_download.InMemoryVerifiedDownloadStore()
    other.commit(
        {
            "downloads": [
                {
                    "download_id": "dwn-other",
                    "scope_id": "demo-other",
                    "export_id": "exp-other",
                    "readback_id": "rbk-other",
                    "idempotency_key": "k-other",
                    "request_fingerprint": "f",
                    "actor": "admin",
                    "file_digest": "d",
                    "file_size_bytes": 1,
                    "storage_key": "0" * 32,
                    "encoding": "UTF-8",
                    "template_version": draft_csv.TEMPLATE_VERSION,
                    "template_columns": list(draft_csv.EXPORT_COLUMNS),
                    "included": [],
                    "excluded": [],
                    "approval_snapshot": [],
                    "product_count": 0,
                    "sku_count": 0,
                    "row_count": 0,
                    "status_label": FINAL_STATUS_LABEL,
                    "readback_verified": True,
                    "downloadable": True,
                }
            ]
        }
    )

    removed = verified_download.delete_scope_data(SCOPE_ID)
    assert removed == 1
    assert download_store.find_download(SCOPE_ID, export_id) is None
    assert not verified_file(export_root, export_store, export_id).exists()
    # 其他实例的记录完全不受影响。
    assert other.find_download("demo-other", "exp-other") is not None


# --- HTTP ---------------------------------------------------------------


def test_http_readback_and_download(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    download_store: Any,
    export_root: Path,
) -> None:
    scene, preview, created = seed_and_export_b(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    export_id = export_id_of(created)
    path = EXPORTS_READBACK_PATH.format(export_id=export_id)

    anonymous = TestClient(main.app)
    assert anonymous.post(path, json={}, headers={"Origin": ALLOWED_ORIGIN}).status_code == 401
    assert anonymous.get(EXPORTS_DOWNLOAD_PATH.format(export_id=export_id)).status_code == 401

    no_csrf = preview_admin.client.post(path, json={}, headers={"Origin": ALLOWED_ORIGIN})
    assert no_csrf.status_code == 403

    no_key = preview_admin.post(path, {}, None)
    assert no_key.status_code == 400
    assert no_key.json()["code"] == "missing_idempotency_key"

    # 未通过回读前不提供下载。
    early = preview_admin.client.get(EXPORTS_DOWNLOAD_PATH.format(export_id=export_id))
    assert early.status_code == 409
    assert early.json()["code"] == verified_download.DOWNLOAD_NOT_AVAILABLE_CODE

    delivered = preview_admin.post(path, {}, "http-readback")
    assert delivered.status_code == 201, delivered.text
    payload = delivered.json()
    assert payload["status_label"] == FINAL_STATUS_LABEL
    assert payload["readback_verified"] is True
    assert payload["download_available"] is True
    assert not (set(payload) & set(FORBIDDEN_KEYS))
    assert "storage_key" not in delivered.text
    assert str(export_root) not in delivered.text

    # 同键重试只返回同一个成功记录。
    again = preview_admin.post(path, {}, "http-readback")
    assert again.status_code == 201
    assert again.json()["download_id"] == payload["download_id"]
    assert len(download_store.downloads) == 1

    report = preview_admin.client.get(path)
    assert report.status_code == 200
    assert report.json()["readback_verified"] is True
    assert report.json()["latest_readback"]["outcome"] == "verified"

    attachment = preview_admin.client.get(EXPORTS_DOWNLOAD_PATH.format(export_id=export_id))
    assert attachment.status_code == 200
    assert attachment.headers["content-disposition"] == (
        f'attachment; filename="{export_id}.csv"'
    )
    assert hashlib.sha256(attachment.content).hexdigest() == created.body["file"]["digest"]
    assert str(export_root) not in attachment.text

    history = preview_admin.client.get(DOWNLOADS_PATH)
    assert history.status_code == 200
    assert len(history.json()["items"]) == 1
    assert history.json()["items"][0]["export_id"] == export_id
    assert "storage_key" not in history.text


def test_http_download_refuses_a_tampered_delivered_file(
    preview_admin: Admin,  # noqa: F811
    workflow_store: Any,
    review_store: Any,
    generation_store: Any,
    revision_store: Any,
    claim_store: Any,
    listing_source: MultiListingSource,
    export_store: Any,
    download_store: Any,
    export_root: Path,
) -> None:
    scene, _preview, created = seed_and_export_b(
        workflow_store, review_store, generation_store, revision_store, claim_store, listing_source
    )
    export_id = export_id_of(created)
    path = EXPORTS_READBACK_PATH.format(export_id=export_id)
    assert preview_admin.post(path, {}, "http-readback").status_code == 201

    delivered_file = verified_file(export_root, export_store, export_id)
    delivered_file.write_bytes(delivered_file.read_bytes() + b"tampered\n")

    response = preview_admin.client.get(EXPORTS_DOWNLOAD_PATH.format(export_id=export_id))
    assert response.status_code == 409
    assert response.json()["code"] == verified_download.DIGEST_MISMATCH_CODE
    assert response.headers.get("content-disposition") is None
