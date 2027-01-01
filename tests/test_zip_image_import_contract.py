"""按货号批量导入 ZIP 图片的契约测试（不需要 Docker）。

真实的本地私有资产模块与商品图片模块都保留，只把它们的持久化后端换成内存替身；
款式、规格与货源关联用最小替身注入（这两个模块没有注入点）。

按任务 46 的验收条件逐条断言：

- 只接受支持的图片；条目数、展开大小、压缩比与处理时间四项上限；越界路径、
  符号链接与嵌套压缩包一律整包拒绝，且此时没有暂存任何内容；
- 同名、歧义、孤立、重复四类问题各自成块逐项展示；未经确认不猜配；
  不依据文件名新增任何规格；
- 确认后复用本地私有访问与既有质量检查；取消与失败只回收本次无引用暂存内容；
- 用正常、同名冲突、越界与超限四类包核对匹配清单与拒绝结果，
  并确认失败未污染其他商品、未写出暂存范围。
"""

from __future__ import annotations

import ast
import dataclasses
import io
import json
import re
import struct
import zipfile
import zlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import pytest

import app.assets as assets_module
import app.image_quality as quality_module
import app.product_images as images_module
import app.zip_image_import as module
from app.assets import AssetRecord
from app.product_images import ImageRecord

MODULE_PATH = Path(module.__file__).resolve()
SOURCE = MODULE_PATH.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)

SCOPE = "normal"
OTHER_SCOPE = "demo-甲"

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
STORAGE_KEY_PATTERN = re.compile(r"^[0-9a-f]{32}$")

# 业务表：本模块的写库面不得触碰其中任何一张。
BUSINESS_TABLES = (
    "products",
    "skus",
    "supplier_products",
    "supplier_skus",
    "offer_revisions",
    "product_images",
    "assets",
    "asset_cleanup_tasks",
    "listing_revisions",
    "listing_variants",
    "listing_variant_prices",
    "claim_review_records",
    "evidence_",
    "draft_csv_exports",
    "export_download_records",
    "task_events",
    "tasks",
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

TRUTH_FLAGS = ("confirmed", "approved", "approved_for_export", "readback_verified")


# --- 夹具数据 ---------------------------------------------------------


def png_bytes(width: int = 900, height: int = 900) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        PNG_MAGIC
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", b"\x00")
        + chunk(b"IEND", b"")
    )


def jpeg_bytes(width: int = 900, height: int = 900) -> bytes:
    sof = (
        b"\xff\xc0"
        + struct.pack(">H", 17)
        + b"\x08"
        + struct.pack(">HH", height, width)
        + b"\x03"
        + b"\x01\x11\x00"
        + b"\x02\x11\x01"
        + b"\x03\x11\x01"
    )
    return b"\xff\xd8\xff" + sof + b"\xff\xd9"


def build_zip(entries: list[tuple[str, bytes]], *, symlinks: tuple[str, ...] = ()) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries:
            if name in symlinks:
                info = zipfile.ZipInfo(name)
                info.external_attr = 0o120777 << 16
                archive.writestr(info, data)
                continue
            archive.writestr(name, data)
    return buffer.getvalue()


# --- 内存替身 ---------------------------------------------------------


class FakeAssetBackend:
    """资料登记的内存替身；本地私有文件读写仍走真实实现。"""

    def __init__(self) -> None:
        self.rows: dict[str, AssetRecord] = {}
        self.by_digest: dict[tuple[str, str, str], AssetRecord] = {}

    def find_by_digest(self, scope_id: str, digest: str, purpose: str):
        return self.by_digest.get((scope_id, digest, purpose))

    def insert(self, record: AssetRecord) -> AssetRecord:
        self.rows[record.asset_id] = record
        self.by_digest[(record.scope_id, record.digest, record.purpose)] = record
        return record

    def get(self, scope_id: str, asset_id: str):
        record = self.rows.get(asset_id)
        if record is None or record.scope_id != scope_id:
            return None
        return record

    def set_referenced(self, scope_id: str, asset_id: str, referenced: bool) -> None:
        record = self.get(scope_id, asset_id)
        if record is None:
            return
        self.rows[asset_id] = dataclasses.replace(record, referenced=bool(referenced))

    def set_persisted(self, scope_id: str, asset_id: str) -> None:
        record = self.get(scope_id, asset_id)
        if record is None:
            return
        self.rows[asset_id] = dataclasses.replace(
            record, status=assets_module.PERSISTED_STATUS, expires_at=None
        )


class FakeImageBackend:
    """图片关联的内存替身；``fail_on_insert_at`` 用来制造确认中途失败。"""

    def __init__(self) -> None:
        self.rows: dict[str, ImageRecord] = {}
        self.insert_calls = 0
        self.fail_on_insert_at: int | None = None
        self.delete_calls: list[str] = []

    def insert(self, record: ImageRecord) -> ImageRecord:
        self.insert_calls += 1
        if self.fail_on_insert_at is not None and self.insert_calls == self.fail_on_insert_at:
            raise images_module.ImageStoreError("image storage unavailable")
        self.rows[record.image_id] = record
        return record

    def get(self, scope_id: str, image_id: str):
        record = self.rows.get(image_id)
        if record is None or record.scope_id != scope_id:
            return None
        return record

    def list(self, *args: Any, **kwargs: Any):  # noqa: D102 - 本轮不读列表
        return [], None

    def delete(self, scope_id: str, image_id: str) -> bool:
        self.delete_calls.append(image_id)
        record = self.get(scope_id, image_id)
        if record is None:
            return False
        del self.rows[image_id]
        return True

    def delete_for_product(self, scope_id: str, product_id: str) -> int:
        victims = [
            key
            for key, record in self.rows.items()
            if record.scope_id == scope_id and record.product_id == product_id
        ]
        for key in victims:
            del self.rows[key]
        return len(victims)

    def digest_exists(self, scope_id: str, product_id: str, digest: str) -> bool:
        return any(
            record.scope_id == scope_id
            and record.product_id == product_id
            and record.digest == digest
            for record in self.rows.values()
        )

    def count_asset_links(self, scope_id: str, asset_id: str) -> int:
        return sum(
            1
            for record in self.rows.values()
            if record.scope_id == scope_id and record.asset_id == asset_id
        )

    def snapshot(self) -> str:
        return json.dumps(
            {
                key: {
                    "product_id": record.product_id,
                    "sku_id": record.sku_id,
                    "asset_id": record.asset_id,
                    "digest": record.digest,
                    "target_type": record.target_type,
                }
                for key, record in sorted(self.rows.items())
            },
            ensure_ascii=False,
            sort_keys=True,
        )


class FakeLinks:
    """货源关联只读替身；刻意不提供任何写入方法。"""

    MAX_LIMIT = 100

    def __init__(self, styles: list[dict[str, str]]) -> None:
        self.styles = list(styles)
        self.calls: list[tuple[str, str | None]] = []

    def list_supplier_products(
        self,
        scope_id: str,
        supplier_id: str | None = None,
        product_id: str | None = None,
        cursor: str | None = None,
        limit: int = 100,
    ):
        self.calls.append((scope_id, supplier_id))
        rows = [
            SimpleNamespace(**row)
            for row in self.styles
            if supplier_id is None or row["supplier_id"] == supplier_id
        ]
        return rows, None


class FakeSkus:
    """规格只读替身；刻意不提供任何写入方法（新增规格会直接 AttributeError）。"""

    MAX_LIMIT = 100

    def __init__(self, specs: dict[str, list[dict[str, Any]]]) -> None:
        self.specs = {key: list(value) for key, value in specs.items()}
        self.get_calls: list[str] = []

    def list_skus(
        self,
        scope_id: str,
        product_id: str,
        status: str | None = None,
        cursor: str | None = None,
        limit: int = 100,
    ):
        rows = [SimpleNamespace(**row) for row in self.specs.get(product_id, [])]
        return rows, None

    def get_sku(self, scope_id: str, sku_id: str):
        self.get_calls.append(sku_id)
        for rows in self.specs.values():
            for row in rows:
                if row["sku_id"] == sku_id:
                    return SimpleNamespace(**row)
        return None


class FakeProducts:
    """款式只读替身；刻意不提供任何写入方法。"""

    def __init__(self, product_ids: list[str]) -> None:
        self.product_ids = list(product_ids)
        self.get_calls: list[str] = []

    def get_product(self, scope_id: str, product_id: str):
        self.get_calls.append(product_id)
        if product_id not in self.product_ids:
            return None
        return SimpleNamespace(product_id=product_id, revision=1)


class FakeRunStore:
    """运行记录内存替身。"""

    def __init__(self) -> None:
        self.rows: dict[str, module.RunRecord] = {}
        self.deleted_scopes: list[str] = []

    def insert(self, record: module.RunRecord) -> module.RunRecord:
        self.rows[record.run_id] = record
        return record

    def get(self, scope_id: str, run_id: str):
        record = self.rows.get(run_id)
        if record is None or record.scope_id != scope_id:
            return None
        return record

    def save(self, record: module.RunRecord, expected_status: str) -> module.RunRecord:
        current = self.rows.get(record.run_id)
        if current is None or current.status != expected_status:
            raise module.RunStateError(module.RUN_STATE_CHANGED, "运行状态已被别处改写")
        self.rows[record.run_id] = record
        return record

    def delete_scope_data(self, scope_id: str) -> int:
        self.deleted_scopes.append(scope_id)
        victims = [key for key, row in self.rows.items() if row.scope_id == scope_id]
        for key in victims:
            del self.rows[key]
        return len(victims)


# --- 夹具 -------------------------------------------------------------


DEFAULT_STYLES = [
    {
        "supplier_product_id": "sp-1",
        "supplier_id": "sup-1",
        "product_id": "prd-1",
        "supplier_product_no": "BG-2026-001",
    }
]
DEFAULT_SPECS = {
    "prd-1": [
        {
            "sku_id": "sku-1",
            "product_id": "prd-1",
            "internal_code": "IC-BLU-L",
            "external_code": "BG-BLU-L",
            "options": [{"name": "Color", "value": "Blue"}],
            "status": "ACTIVE",
        },
        {
            "sku_id": "sku-2",
            "product_id": "prd-1",
            "internal_code": "IC-BLU-M",
            "external_code": "BG-BLU-M",
            "options": [{"name": "Color", "value": "Blue"}],
            "status": "ACTIVE",
        },
    ]
}


class Harness:
    """一次测试的全部替身。"""

    def __init__(self) -> None:
        self.assets = FakeAssetBackend()
        self.images = FakeImageBackend()
        self.store = FakeRunStore()
        self.links = FakeLinks(list(DEFAULT_STYLES))
        self.skus = FakeSkus({key: list(value) for key, value in DEFAULT_SPECS.items()})
        self.products = FakeProducts(["prd-1", "prd-2"])

    def preview(self, archive: bytes, scope_id: str = SCOPE, supplier_id: str | None = None):
        return module.preview_archive(archive, scope_id, supplier_id)

    def blob_files(self, private_root: Path) -> list[str]:
        return sorted(
            str(path.relative_to(private_root))
            for path in private_root.rglob("*")
            if path.is_file()
        )

    def staged_storage_keys(self) -> set[str]:
        return {record.storage_key for record in self.assets.rows.values()}


@pytest.fixture()
def harness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Harness]:
    instance = Harness()
    private_root = tmp_path / "private"
    private_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv(assets_module.PRIVATE_DATA_DIR_ENV, str(private_root))
    assets_module.use_backend(instance.assets)
    images_module.use_backend(instance.images)
    module.use_store(instance.store)
    monkeypatch.setattr(module, "supplier_links", instance.links)
    monkeypatch.setattr(module, "skus", instance.skus)
    monkeypatch.setattr(module, "products", instance.products)
    try:
        yield instance
    finally:
        assets_module.use_backend(None)
        images_module.use_backend(None)
        module.use_store(None)


@pytest.fixture()
def private_root(tmp_path: Path) -> Path:
    return tmp_path / "private"


# --- AC1：格式白名单与四项上限、越界 / 符号链接 / 嵌套包 ----------------


def test_normal_package_matches_style_and_spec(harness: Harness) -> None:
    """正常包：货号级与规格级各自得到一条待确认的匹配项，不建立任何关联。"""
    archive = build_zip(
        [
            ("BG-2026-001.png", png_bytes()),
            ("BG-2026-001/BG-BLU-L.jpg", jpeg_bytes(1000, 1000)),
        ]
    )
    plan = harness.preview(archive)

    assert plan["status"] == module.STATUS_PREVIEWED
    assert plan["counts"]["entries"] == 2
    assert plan["counts"]["matched_spec"] == 1
    assert plan["counts"]["ambiguous"] == 1
    assert plan["counts"]["rejected_entries"] == 0

    by_name = {entry["archive_name"]: entry for entry in plan["entries"]}
    spec_entry = by_name["BG-2026-001/BG-BLU-L.jpg"]
    assert spec_entry["level"] == module.LEVEL_SPEC
    assert spec_entry["product_id"] == "prd-1"
    assert spec_entry["sku_id"] == "sku-1"
    assert spec_entry["mime_type"] == assets_module.JPEG_MIME
    assert spec_entry["width"] == 1000
    assert spec_entry["height"] == 1000
    assert spec_entry["requires_explicit_target"] is True

    # 预检不建立任何关联。
    assert harness.images.rows == {}
    assert harness.images.insert_calls == 0


def test_unsupported_and_mismatched_entries_are_rejected_per_entry(harness: Harness) -> None:
    """非图片与「扩展名声明图片、内容不是图片」的条目逐条拒绝并给原因码。"""
    archive = build_zip(
        [
            ("notes.txt", b"plain notes"),
            ("fake.png", b"not a png at all"),
            ("BG-2026-001.png", png_bytes()),
        ]
    )
    plan = harness.preview(archive)

    reasons = {item["archive_name"]: item["reason"] for item in plan["rejected_entries"]}
    assert reasons["notes.txt"] == module.REASON_UNSUPPORTED_FORMAT
    assert reasons["fake.png"] == module.REASON_FORMAT_MISMATCH
    assert plan["counts"]["entries"] == 1
    assert plan["entries"][0]["archive_name"] == "BG-2026-001.png"


def test_traversal_path_rejects_whole_package_without_staging(
    harness: Harness, private_root: Path
) -> None:
    """越界路径整包拒绝，且此时没有暂存任何内容。"""
    archive = build_zip(
        [("BG-2026-001.png", png_bytes()), ("../escape.png", png_bytes())]
    )
    with pytest.raises(module.ArchiveRejected) as excinfo:
        harness.preview(archive)

    assert excinfo.value.reason == module.REASON_UNSAFE_PATH
    assert excinfo.value.to_payload()["staged_nothing"] is True
    assert harness.assets.rows == {}
    assert harness.blob_files(private_root) == []


@pytest.mark.parametrize(
    "name",
    [
        "/absolute.png",
        "C:/drive.png",
        "C:\\drive.png",
        "nested/../../up.png",
        "back\\slash.png",
    ],
)
def test_unsafe_path_shapes_are_all_rejected(
    harness: Harness, private_root: Path, name: str
) -> None:
    archive = build_zip([(name, png_bytes())])
    with pytest.raises(module.ArchiveRejected) as excinfo:
        harness.preview(archive)
    assert excinfo.value.reason == module.REASON_UNSAFE_PATH
    assert harness.blob_files(private_root) == []


def test_nul_and_control_characters_are_unsafe_paths() -> None:
    """zipfile 自己会截断 NUL 之后的文件名，因此这条判定直接针对判定函数。"""
    assert module._unsafe_path_reason("nul\x00byte.png") is not None
    assert module._unsafe_path_reason("ctrl\x01byte.png") is not None
    assert module._unsafe_path_reason("BG-2026-001.png") is None
    assert module._unsafe_path_reason("BG-2026-001/main.png") is None


def test_symlink_entry_rejects_whole_package(
    harness: Harness, private_root: Path
) -> None:
    archive = build_zip(
        [("BG-2026-001.png", png_bytes()), ("link.png", b"/etc/passwd")],
        symlinks=("link.png",),
    )
    with pytest.raises(module.ArchiveRejected) as excinfo:
        harness.preview(archive)
    assert excinfo.value.reason == module.REASON_SYMLINK_ENTRY
    assert harness.blob_files(private_root) == []


def test_nested_archive_rejected_by_extension_and_by_magic(
    harness: Harness, private_root: Path
) -> None:
    """扩展名命中与真实文件头命中都必须整包拒绝。"""
    inner = build_zip([("BG-2026-001.png", png_bytes())])
    by_extension = build_zip([("inner.zip", inner)])
    with pytest.raises(module.ArchiveRejected) as excinfo:
        harness.preview(by_extension)
    assert excinfo.value.reason == module.REASON_NESTED_ARCHIVE

    # 伪装成图片的嵌套压缩包：按真实文件头判定。
    by_magic = build_zip([("disguised.png", inner)])
    with pytest.raises(module.ArchiveRejected) as magic_info:
        harness.preview(by_magic)
    assert magic_info.value.reason == module.REASON_NESTED_ARCHIVE
    assert harness.blob_files(private_root) == []


def test_entry_count_limit(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "MAX_ENTRIES", 2)
    archive = build_zip(
        [
            ("a-BG-2026-001.png", png_bytes()),
            ("b-BG-2026-001.png", png_bytes()),
            ("c-BG-2026-001.png", png_bytes()),
        ]
    )
    with pytest.raises(module.ArchiveRejected) as excinfo:
        harness.preview(archive)
    assert excinfo.value.reason == module.REASON_TOO_MANY_ENTRIES
    assert harness.assets.rows == {}


def test_uncompressed_size_limit(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "MAX_TOTAL_UNCOMPRESSED_BYTES", 1024)
    archive = build_zip([("BG-2026-001.png", bytes(range(256)) * 20)])
    with pytest.raises(module.ArchiveRejected) as excinfo:
        harness.preview(archive)
    assert excinfo.value.reason == module.REASON_UNCOMPRESSED_TOO_LARGE
    assert harness.assets.rows == {}


def test_compression_ratio_limit(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    """高压缩比条目（zip bomb 形态）整包拒绝，不解压到任何存储。"""
    monkeypatch.setattr(module, "MAX_ENTRY_BYTES", 8 * 1024 * 1024)
    archive = build_zip([("bomb.png", b"\x00" * (4 * 1024 * 1024))])
    with pytest.raises(module.ArchiveRejected) as excinfo:
        harness.preview(archive)
    assert excinfo.value.reason == module.REASON_COMPRESSION_RATIO_EXCEEDED
    assert harness.assets.rows == {}


def test_process_time_limit(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "MAX_PROCESS_SECONDS", -1.0)
    archive = build_zip([("BG-2026-001.png", png_bytes())])
    with pytest.raises(module.ArchiveRejected) as excinfo:
        harness.preview(archive)
    assert excinfo.value.reason == module.REASON_PROCESS_TIMEOUT
    assert harness.assets.rows == {}


def test_invalid_archive_is_rejected(harness: Harness) -> None:
    with pytest.raises(module.ArchiveRejected) as excinfo:
        harness.preview(b"this is not a zip file at all")
    assert excinfo.value.reason == module.REASON_ARCHIVE_INVALID


def test_limits_and_catalogue_expose_all_four_caps() -> None:
    limits = module.limits()
    for key in (
        "max_entries",
        "max_total_uncompressed_bytes",
        "max_compression_ratio",
        "max_process_seconds",
    ):
        assert key in limits
    assert limits["supported_extensions"] == [".jpeg", ".jpg", ".png"]

    catalogue = module.catalogue()
    assert {item["reason"] for item in catalogue["structural_reasons"]} == set(
        module.STRUCTURAL_REASONS
    )
    assert {item["issue"] for item in catalogue["issue_blocks"]} == set(module.ISSUE_BLOCKS)
    assert "本地校验" in catalogue["note"]


# --- AC2：同名、歧义、孤立、重复逐项展示，不猜配、不新增规格 -----------


def test_duplicate_filenames_are_listed_as_their_own_block(harness: Harness) -> None:
    """同名冲突包：同名块逐项列出，且同名条目不会被自动配对。"""
    archive = build_zip(
        [
            ("pack/BG-2026-001.png", png_bytes()),
            ("other/BG-2026-001.png", png_bytes(950, 950)),
        ]
    )
    plan = harness.preview(archive)

    block = plan["issues"]["duplicate_filenames"]
    assert len(block) == 1
    assert block[0]["original_filename"] == "BG-2026-001.png"
    assert sorted(block[0]["entry_ids"]) == ["ent-0001", "ent-0002"]
    for entry in plan["entries"]:
        assert module.ISSUE_DUPLICATE_FILENAME in entry["issues"]
        assert entry["requires_explicit_target"] is True
    # 预检阶段仍然没有任何关联。
    assert harness.images.rows == {}


def test_ambiguous_entries_stay_unresolved(harness: Harness) -> None:
    """四种歧义各自保持未解析：模块不替操作员选「看起来最像的那个」。"""
    harness.links.styles = [
        {
            "supplier_product_id": "sp-1",
            "supplier_id": "sup-1",
            "product_id": "prd-1",
            "supplier_product_no": "BG-2026-001",
        },
        {
            "supplier_product_id": "sp-2",
            "supplier_id": "sup-2",
            "product_id": "prd-2",
            "supplier_product_no": "BG-2026-002",
        },
    ]
    harness.skus.specs["prd-2"] = [
        {
            "sku_id": "sku-9",
            "product_id": "prd-2",
            "internal_code": "IC-9",
            "external_code": "BG-RED-S",
            "options": [],
            "status": "ACTIVE",
        }
    ]
    archive = build_zip(
        [
            # 一张图同时命中两个货号。
            ("BG-2026-001-BG-2026-002.png", png_bytes()),
            # 货号命中但文件名未指明规格，且该款有多个规格。
            ("BG-2026-001.png", png_bytes()),
            # 文件名同时命中两个规格编码。
            ("BG-2026-001-BG-BLU-L-BG-BLU-M.png", png_bytes()),
        ]
    )
    plan = harness.preview(archive)

    reasons = {entry["archive_name"]: entry["reason"] for entry in plan["entries"]}
    assert reasons["BG-2026-001-BG-2026-002.png"] == module.AMBIGUOUS_PRODUCT_NO
    assert reasons["BG-2026-001.png"] == module.AMBIGUOUS_MULTIPLE_SPECS
    assert reasons["BG-2026-001-BG-BLU-L-BG-BLU-M.png"] == module.AMBIGUOUS_SPEC_CODE

    for entry in plan["entries"]:
        assert entry["level"] == module.LEVEL_UNRESOLVED
        assert entry["sku_id"] is None
        assert module.ISSUE_AMBIGUOUS in entry["issues"]

    assert plan["counts"]["ambiguous"] == 3
    assert len(plan["issues"]["ambiguous"]) == 3
    assert harness.images.rows == {}


def test_same_product_no_under_two_suppliers_is_ambiguous(harness: Harness) -> None:
    harness.links.styles = [
        {
            "supplier_product_id": "sp-1",
            "supplier_id": "sup-1",
            "product_id": "prd-1",
            "supplier_product_no": "BG-2026-001",
        },
        {
            "supplier_product_id": "sp-2",
            "supplier_id": "sup-2",
            "product_id": "prd-2",
            "supplier_product_no": "BG-2026-001",
        },
    ]
    plan = harness.preview(build_zip([("BG-2026-001.png", png_bytes())]))
    entry = plan["entries"][0]
    assert entry["reason"] == module.AMBIGUOUS_SUPPLIER_PRODUCT_NO
    assert entry["level"] == module.LEVEL_UNRESOLVED
    assert entry["product_id"] is None
    assert {item["product_id"] for item in entry["product_candidates"]} == {
        "prd-1",
        "prd-2",
    }


def test_orphan_entries_never_create_a_spec(harness: Harness) -> None:
    """孤立图片逐项列出；模块不猜配，也不依据文件名新增任何规格。"""
    archive = build_zip(
        [
            ("BG-2026-999.png", png_bytes()),
            ("no-code-at-all.png", png_bytes()),
        ]
    )
    plan = harness.preview(archive)

    reasons = {entry["archive_name"]: entry["reason"] for entry in plan["entries"]}
    assert reasons["BG-2026-999.png"] == module.ORPHAN_NO_PRODUCT_NO
    assert reasons["no-code-at-all.png"] == module.ORPHAN_NO_PRODUCT_NO
    for entry in plan["entries"]:
        assert entry["level"] == module.LEVEL_UNRESOLVED
        assert entry["product_id"] is None
        assert entry["sku_id"] is None
        assert module.ISSUE_ORPHAN in entry["issues"]
    assert plan["counts"]["orphans"] == 2
    assert len(plan["issues"]["orphans"]) == 2

    # 替身上没有任何写入方法：一旦模块试图新增规格就会 AttributeError。
    assert not hasattr(harness.skus, "create_sku")
    assert not hasattr(harness.products, "create_product")
    assert not hasattr(harness.links, "create_supplier_sku")
    assert harness.images.rows == {}


def test_duplicate_contents_are_listed_as_their_own_block(harness: Harness) -> None:
    payload = png_bytes()
    archive = build_zip(
        [("BG-2026-001-a.png", payload), ("BG-2026-001-b.png", payload)]
    )
    plan = harness.preview(archive)

    block = plan["issues"]["duplicate_contents"]
    assert len(block) == 1
    assert sorted(block[0]["entry_ids"]) == ["ent-0001", "ent-0002"]
    for entry in plan["entries"]:
        assert module.ISSUE_DUPLICATE_CONTENT in entry["issues"]
    # 内容相同的两份在资料登记层去重：只有一份是本次新建的。
    assert sum(1 for item in plan["staged"] if item["created_by_this_run"]) == 1


# --- AC3：确认复用本地私有访问与质量检查；取消 / 失败只回收本次无引用 ---


def test_confirm_links_only_explicit_selections(harness: Harness) -> None:
    archive = build_zip(
        [
            ("BG-2026-001/BG-BLU-L.png", png_bytes(1000, 1000)),
            ("BG-2026-001/BG-BLU-M.png", png_bytes(400, 400)),
        ]
    )
    plan = harness.preview(archive)
    low_resolution = plan["entries"][1]
    assert low_resolution["sku_id"] == "sku-2"
    assert low_resolution["width"] == 400

    result = module.confirm_run(
        SCOPE,
        plan["run_id"],
        [
            {
                "entry_id": low_resolution["entry_id"],
                "product_id": "prd-1",
                "sku_id": "sku-2",
            }
        ],
        plan["revision"],
    )

    assert result["status"] == module.STATUS_APPLIED
    assert result["counts"]["linked"] == 1
    assert len(harness.images.rows) == 1
    record = next(iter(harness.images.rows.values()))
    assert record.product_id == "prd-1"
    assert record.sku_id == "sku-2"
    assert record.target_type == images_module.TARGET_SKU
    assert record.is_thumbnail is False
    # 复用既有质量检查：分辨率不足给出警告而不拒绝关联。
    assert any(
        item["code"] == quality_module.LOW_RESOLUTION_CODE for item in record.warnings
    )
    assert "本地校验" in result["note"]
    # 只关联被显式选中的那一条：另一条没有被建立关联。
    assert result["linked"][0]["entry_id"] == low_resolution["entry_id"]
    assert all(item["entry_id"] != plan["entries"][0]["entry_id"] for item in result["linked"])


def test_confirm_requires_explicit_existing_targets(harness: Harness) -> None:
    plan = harness.preview(build_zip([("BG-2026-001/BG-BLU-L.png", png_bytes())]))
    entry_id = plan["entries"][0]["entry_id"]

    with pytest.raises(module.SelectionError) as empty:
        module.confirm_run(SCOPE, plan["run_id"], [])
    assert empty.value.reason == module.SELECTION_EMPTY

    with pytest.raises(module.SelectionError) as unknown_entry:
        module.confirm_run(
            SCOPE, plan["run_id"], [{"entry_id": "ent-9999", "product_id": "prd-1"}]
        )
    assert unknown_entry.value.reason == module.SELECTION_ENTRY_NOT_FOUND

    with pytest.raises(module.SelectionError) as unknown_product:
        module.confirm_run(
            SCOPE, plan["run_id"], [{"entry_id": entry_id, "product_id": "prd-404"}]
        )
    assert unknown_product.value.reason == module.SELECTION_PRODUCT_NOT_FOUND

    with pytest.raises(module.SelectionError) as unknown_sku:
        module.confirm_run(
            SCOPE,
            plan["run_id"],
            [{"entry_id": entry_id, "product_id": "prd-1", "sku_id": "sku-404"}],
        )
    assert unknown_sku.value.reason == module.SELECTION_SKU_NOT_FOUND

    with pytest.raises(module.SelectionError) as mismatch:
        module.confirm_run(
            SCOPE,
            plan["run_id"],
            [{"entry_id": entry_id, "product_id": "prd-2", "sku_id": "sku-1"}],
        )
    assert mismatch.value.reason == module.SELECTION_SKU_MISMATCH

    # 目标不合法时没有写入任何关联。
    assert harness.images.rows == {}


def test_ambiguous_entry_can_only_be_linked_by_explicit_target(harness: Harness) -> None:
    """歧义项保持歧义，直到操作员显式给出目标。"""
    plan = harness.preview(build_zip([("BG-2026-001.png", png_bytes())]))
    entry = plan["entries"][0]
    assert entry["reason"] == module.AMBIGUOUS_MULTIPLE_SPECS
    assert harness.images.rows == {}

    result = module.confirm_run(
        SCOPE,
        plan["run_id"],
        [{"entry_id": entry["entry_id"], "product_id": "prd-1", "sku_id": "sku-2"}],
    )
    assert result["linked"][0]["sku_id"] == "sku-2"
    assert result["linked"][0]["outside_candidates"] is False


def test_confirm_failure_rolls_back_and_leaves_other_products_untouched(
    harness: Harness, private_root: Path
) -> None:
    """AC4：确认失败不污染其他商品，也不写出暂存范围。"""
    # 另一款商品上先有一条既有图片关联。
    seeded = images_module.create_image_link(
        SCOPE,
        "prd-2",
        images_module.TARGET_PRODUCT,
        None,
        "ast-" + "0" * 32,
        images_module.PURPOSE_MAIN,
        "digest-of-other-product",
        assets_module.PNG_MIME,
        "other.png",
        900,
        900,
        [],
        False,
    )
    before = harness.images.snapshot()
    assert seeded.image_id in harness.images.rows

    archive = build_zip(
        [
            ("BG-2026-001/BG-BLU-L.png", png_bytes()),
            ("BG-2026-001/BG-BLU-M.png", png_bytes(950, 950)),
        ]
    )
    plan = harness.preview(archive)
    assert harness.blob_files(private_root)

    # 第二条关联写入时存储失败：本次新建的第一条必须被补偿删除。
    harness.images.fail_on_insert_at = 2
    with pytest.raises(module.ApplyFailed) as excinfo:
        module.confirm_run(
            SCOPE,
            plan["run_id"],
            [
                {
                    "entry_id": plan["entries"][0]["entry_id"],
                    "product_id": "prd-1",
                    "sku_id": "sku-1",
                },
                {
                    "entry_id": plan["entries"][1]["entry_id"],
                    "product_id": "prd-1",
                    "sku_id": "sku-2",
                },
            ],
        )

    report = excinfo.value.report
    assert report["status"] == module.STATUS_FAILED
    assert report["residual"] == []
    # 其他商品的图片关联数量与内容逐字不变。
    assert harness.images.snapshot() == before
    assert len(harness.images.rows) == 1

    # 失败后本次暂存内容被回收，且没有任何文件写出暂存范围。
    assert harness.blob_files(private_root) == []

    assert harness.store.rows[plan["run_id"]].status == module.STATUS_FAILED


def test_cancel_reclaims_only_this_run_unreferenced_content(
    harness: Harness, private_root: Path
) -> None:
    archive = build_zip([("BG-2026-001/BG-BLU-L.png", png_bytes())])
    plan = harness.preview(archive)
    asset_id = plan["entries"][0]["asset_id"]

    # 另一份不属于本次运行的暂存内容。
    other, other_created = assets_module.stage_asset(
        SCOPE, assets_module.PURPOSE_IMPORT_SOURCE, "other.png", assets_module.PNG_MIME, png_bytes(800, 800)
    )
    assert other_created is True
    other_key = other.storage_key

    # 本次运行的另一份内容已被引用：不得被回收。
    referenced, _ = assets_module.stage_asset(
        SCOPE, assets_module.PURPOSE_IMPORT_SOURCE, "ref.png", assets_module.PNG_MIME, png_bytes(700, 700)
    )
    images_module.create_image_link(
        SCOPE,
        "prd-1",
        images_module.TARGET_PRODUCT,
        None,
        referenced.asset_id,
        images_module.PURPOSE_MAIN,
        referenced.digest,
        assets_module.PNG_MIME,
        "ref.png",
        700,
        700,
        [],
        False,
    )
    referenced_key = referenced.storage_key

    result = module.cancel_run(SCOPE, plan["run_id"])
    assert result["status"] == module.STATUS_CANCELLED
    reclaimed = {item["asset_id"] for item in result["reclaimed"]["reclaimed"]}
    assert reclaimed == {asset_id}
    assert assets_module.read_blob(other_key) is not None
    assert assets_module.read_blob(referenced_key) is not None
    assert assets_module.read_blob(other_key) is not None
    # 回收范围严格落在本次暂存之内。
    assert asset_id in {item["asset_id"] for item in plan["staged"]}


def test_reclaim_skips_content_created_by_another_run(harness: Harness) -> None:
    """内容相同但由更早的运行登记：本次取消不得回收它。"""
    payload = png_bytes()
    earlier, created = assets_module.stage_asset(
        SCOPE, assets_module.PURPOSE_IMPORT_SOURCE, "BG-2026-001.png", assets_module.PNG_MIME, payload
    )
    assert created is True
    earlier_key = earlier.storage_key

    plan = harness.preview(build_zip([("BG-2026-001.png", payload)]))
    assert plan["staged"][0]["created_by_this_run"] is False

    result = module.cancel_run(SCOPE, plan["run_id"])
    assert result["reclaimed"]["reclaimed"] == []
    assert any(
        item["reason"] == "NOT_CREATED_BY_THIS_RUN"
        for item in result["reclaimed"]["skipped"]
    )
    assert assets_module.read_blob(earlier_key) is not None


def test_reclaim_skips_referenced_content(harness: Harness) -> None:
    plan = harness.preview(build_zip([("BG-2026-001/BG-BLU-L.png", png_bytes())]))
    asset_id = plan["entries"][0]["asset_id"]
    record = assets_module.get_asset(SCOPE, asset_id)
    assert record is not None
    images_module.create_image_link(
        SCOPE,
        "prd-1",
        images_module.TARGET_SKU,
        "sku-1",
        asset_id,
        images_module.PURPOSE_MAIN,
        record.digest,
        record.mime_type,
        record.original_filename,
        900,
        900,
        [],
        False,
    )

    result = module.cancel_run(SCOPE, plan["run_id"])
    assert result["reclaimed"]["reclaimed"] == []
    assert any(item["reason"] == "REFERENCED" for item in result["reclaimed"]["skipped"])
    assert assets_module.read_blob(record.storage_key) is not None


def test_cancel_and_confirm_reject_wrong_state(harness: Harness) -> None:
    plan = harness.preview(build_zip([("BG-2026-001/BG-BLU-L.png", png_bytes())]))
    module.cancel_run(SCOPE, plan["run_id"])
    with pytest.raises(module.RunStateError):
        module.cancel_run(SCOPE, plan["run_id"])
    with pytest.raises(module.RunStateError):
        module.confirm_run(
            SCOPE,
            plan["run_id"],
            [{"entry_id": plan["entries"][0]["entry_id"], "product_id": "prd-1"}],
        )
    with pytest.raises(module.RunNotFound):
        module.cancel_run(SCOPE, "zip-does-not-exist")


def test_context_change_invalidates_the_plan(harness: Harness) -> None:
    plan = harness.preview(build_zip([("BG-2026-001/BG-BLU-L.png", png_bytes())]))
    harness.skus.specs["prd-1"] = []
    with pytest.raises(module.RunStateError) as excinfo:
        module.confirm_run(
            SCOPE,
            plan["run_id"],
            [{"entry_id": plan["entries"][0]["entry_id"], "product_id": "prd-1"}],
        )
    assert excinfo.value.reason == module.CONTEXT_CHANGED
    assert harness.images.rows == {}


def test_stale_revision_is_rejected(harness: Harness) -> None:
    plan = harness.preview(build_zip([("BG-2026-001/BG-BLU-L.png", png_bytes())]))
    with pytest.raises(module.RunStateError) as excinfo:
        module.confirm_run(
            SCOPE,
            plan["run_id"],
            [{"entry_id": plan["entries"][0]["entry_id"], "product_id": "prd-1"}],
            expected_revision=plan["revision"] + 5,
        )
    assert excinfo.value.reason == module.STALE_REVISION


def test_preview_reads_only_the_requested_supplier(harness: Harness) -> None:
    module.preview_archive(
        build_zip([("BG-2026-001.png", png_bytes())]), SCOPE, "sup-1"
    )
    assert harness.links.calls == [(SCOPE, "sup-1")]


def test_scope_isolation(harness: Harness) -> None:
    plan = harness.preview(build_zip([("BG-2026-001.png", png_bytes())]))
    assert module.read_run(OTHER_SCOPE, plan["run_id"]) is None
    assert module.read_run(SCOPE, plan["run_id"]) is not None


# --- 结构性保证（源码级） ---------------------------------------------


def test_module_never_reaches_outside() -> None:
    for token in NETWORK_TOKENS:
        assert token not in SOURCE, token


def test_module_never_opens_files_directly() -> None:
    """本地私有文件读写只经资料模块的公开入口；本模块不自己开文件。"""
    for node in ast.walk(TREE):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id != "open"


def test_module_writes_only_its_own_table() -> None:
    """写库面枚举：每一句写 SQL 都只能落在本模块自己的运行记录表上。"""
    write_pattern = re.compile(r"\b(INSERT\s+INTO|UPDATE\s+\w|DELETE\s+FROM)\b", re.I)
    statements = [
        node.value
        for node in ast.walk(TREE)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]
    writes = [value for value in statements if write_pattern.search(value)]
    assert writes, "模块应当有可枚举的写库面"
    for value in writes:
        for table in BUSINESS_TABLES:
            assert table not in value, f"{table} 出现在写库语句里"
        assert "zip_image_import_runs" in value


def test_module_never_touches_a_truth_flag() -> None:
    for flag in TRUTH_FLAGS:
        assert flag not in SOURCE, flag


def test_module_never_creates_products_or_specs() -> None:
    forbidden = {
        "create_sku",
        "create_product",
        "create_supplier_product",
        "create_supplier_sku",
        "create_offer_revision",
        "update_sku",
        "update_product",
    }
    for node in ast.walk(TREE):
        if isinstance(node, ast.Attribute):
            assert node.attr not in forbidden, node.attr


def test_module_uses_only_public_surface_of_reused_modules() -> None:
    for name in ("assets", "product_images", "skus", "products", "supplier_links", "image_quality"):
        assert f"{name}._" not in SOURCE, name


def test_module_has_no_absolute_app_imports() -> None:
    """只允许相对导入；标准库与第三方库不算 app 包。"""
    for node in ast.walk(TREE):
        if isinstance(node, ast.ImportFrom):
            if node.level == 0:
                assert not str(node.module or "").startswith("app"), node.module
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("app."), alias.name


def test_module_has_no_duplicate_top_level_names() -> None:
    names = [
        node.name
        for node in TREE.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    ]
    assert len(names) == len(set(names))


def test_guarantees_are_all_true() -> None:
    guarantees = module.guarantees()
    assert guarantees
    assert all(value is True for value in guarantees.values())


def test_routes_are_registered() -> None:
    import app.main as main

    paths = main.app.openapi()["paths"]
    for path in (
        "/api/v1/zip-image-imports/preview",
        "/api/v1/zip-image-imports/{run_id}/confirm",
        "/api/v1/zip-image-imports/{run_id}/cancel",
        "/api/v1/zip-image-imports/catalogue",
    ):
        assert path in paths, path
