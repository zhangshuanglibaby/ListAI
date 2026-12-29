"""商品图片关联与质量检查契约测试（不需要 Docker）。

用内存替身替换会话、工作台、商品、SKU 与图片关联存储；资料模块仍走真实代码，
图片内容真实写入临时私有目录，因此尺寸探测、范围过滤、受控内容流与原图可访问性
都按真实代码路径断言。
"""

from __future__ import annotations

import hashlib
import json
import struct
import zlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

import app.assets as assets_module
import app.main as main
import app.product_images as product_images_module
import app.products as products_module
import app.skus as skus_module
import app.workspace as workspace_module
from app.security import PBKDF2_ITERATIONS
from app.sessions import SessionRecord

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
PRODUCTS_PATH = "/api/v1/products"
IMAGES_PATH = "/api/v1/images"
ASSETS_PATH = "/api/v1/assets"

PNG_MIME = assets_module.PNG_MIME
JPEG_MIME = assets_module.JPEG_MIME
TEXT_MIME = assets_module.TEXT_MIME

DEMO_SCOPE_ID = "scope-demo-a"
OTHER_SCOPE_ID = "scope-demo-b"


def build_png(width: int, height: int) -> bytes:
    """构造指定尺寸的最小 PNG。"""

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(b"\x00" * 8))
        + chunk(b"IEND", b"")
    )


def build_jpeg(width: int, height: int) -> bytes:
    """构造带 SOF0 段的最小 JPEG。"""
    sof = (
        b"\xff\xc0"
        + struct.pack(">HBHH", 17, 8, height, width)
        + b"\x01\x01\x11\x00"
        + b"\x00" * 9
    )
    return b"\xff\xd8\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00" + b"\x00" * 10 + sof + b"\xff\xd9"


LARGE_PNG = build_png(1000, 1200)
SMALL_PNG = build_png(300, 400)
OTHER_PNG = build_png(900, 900)
SMALL_JPEG = build_jpeg(64, 48)
TEXT_BYTES = "供应商报价单\n".encode("utf-8")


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
        assert isinstance(record, SessionRecord)
        if record.expires_at <= datetime.now(timezone.utc):
            return None
        return record

    def revoke_session(self, token_digest: str) -> bool:
        row = self.rows.get(token_digest)
        if row is None or row["revoked"]:
            return False
        row["revoked"] = True
        return True


class FakeWorkspace:
    """内存工作台存储：图片接口只需要幂等记录。"""

    WorkspaceStoreError = workspace_module.WorkspaceStoreError

    def __init__(self) -> None:
        self.records: dict[tuple[str, str], dict[str, Any]] = {}

    def load_idempotency(
        self, namespace: str, idem_key: str
    ) -> workspace_module.IdempotencyRecord | None:
        row = self.records.get((namespace, idem_key))
        if row is None:
            return None
        return workspace_module.IdempotencyRecord(
            fingerprint=row["fingerprint"],
            status_code=row["status_code"],
            body=json.loads(row["body"]),
        )

    def save_idempotency(
        self,
        namespace: str,
        idem_key: str,
        fingerprint: str,
        status_code: int,
        body: dict[str, Any],
    ) -> workspace_module.IdempotencyRecord:
        key = (namespace, idem_key)
        if key not in self.records:
            self.records[key] = {
                "fingerprint": fingerprint,
                "status_code": status_code,
                "body": json.dumps(body, ensure_ascii=False, sort_keys=True),
            }
        stored = self.load_idempotency(namespace, idem_key)
        assert stored is not None
        return stored


class FakeProducts:
    """内存商品存储：按范围读取商品。"""

    ProductStoreError = products_module.ProductStoreError
    DuplicateInternalCodeError = products_module.DuplicateInternalCodeError
    RevisionConflictError = products_module.RevisionConflictError
    ArchivedImmutableError = products_module.ArchivedImmutableError
    InvalidCursorError = products_module.InvalidCursorError
    DRAFT_STATUS = products_module.DRAFT_STATUS
    ARCHIVED_STATUS = products_module.ARCHIVED_STATUS
    DEFAULT_LIMIT = products_module.DEFAULT_LIMIT
    MAX_LIMIT = products_module.MAX_LIMIT
    MAX_NAME_LENGTH = products_module.MAX_NAME_LENGTH
    MAX_INTERNAL_CODE_LENGTH = products_module.MAX_INTERNAL_CODE_LENGTH

    def __init__(self) -> None:
        self.rows: dict[str, products_module.ProductRecord] = {}
        self._counter = 0

    def create_product(
        self, scope_id: str, name: str, internal_code: str
    ) -> products_module.ProductRecord:
        self._counter += 1
        product_id = f"prd-{self._counter:04d}"
        created_at = datetime.now(timezone.utc) + timedelta(microseconds=self._counter)
        record = products_module.ProductRecord(
            product_id=product_id,
            scope_id=scope_id,
            internal_code=internal_code,
            name=name,
            archive_status=self.DRAFT_STATUS,
            revision=1,
            created_at=created_at,
            updated_at=created_at,
        )
        self.rows[product_id] = record
        return record

    def get_product(
        self, scope_id: str, product_id: str
    ) -> products_module.ProductRecord | None:
        record = self.rows.get((product_id or "").strip())
        if record is None or record.scope_id != scope_id:
            return None
        return record

    def get_product_scope(self, product_id: str) -> str | None:
        record = self.rows.get((product_id or "").strip())
        return None if record is None else record.scope_id


class FakeSkus:
    """内存 SKU 存储：只提供图片关联用到的读取与登记。"""

    SkuStoreError = skus_module.SkuStoreError
    InvalidOptionError = skus_module.InvalidOptionError
    InvalidCursorError = skus_module.InvalidCursorError
    InternalCodeConflictError = skus_module.InternalCodeConflictError
    OptionConflictError = skus_module.OptionConflictError
    RevisionConflictError = skus_module.RevisionConflictError
    ArchivedImmutableError = skus_module.ArchivedImmutableError
    ACTIVE_STATUS = skus_module.ACTIVE_STATUS
    ARCHIVED_STATUS = skus_module.ARCHIVED_STATUS
    STATUS_ALL = skus_module.STATUS_ALL
    VALID_STATUSES = skus_module.VALID_STATUSES
    DEFAULT_LIMIT = skus_module.DEFAULT_LIMIT
    MAX_LIMIT = skus_module.MAX_LIMIT
    MAX_BASIS_LENGTH = skus_module.MAX_BASIS_LENGTH
    MAX_INTERNAL_CODE_LENGTH = skus_module.MAX_INTERNAL_CODE_LENGTH

    def __init__(self) -> None:
        self.rows: dict[str, skus_module.SkuRecord] = {}
        self._counter = 0

    def normalize_options(self, raw_options: Any):
        return skus_module.normalize_options(raw_options)

    def create_sku(
        self,
        scope_id: str,
        product_id: str,
        options: Any,
        internal_code: str | None,
        external_code: Any,
        registration_basis: str,
    ) -> skus_module.SkuRecord:
        normalized = skus_module.normalize_options(options)
        self._counter += 1
        sku_id = f"sku-{self._counter:04d}"
        created_at = datetime.now(timezone.utc) + timedelta(microseconds=self._counter)
        record = skus_module.SkuRecord(
            sku_id=sku_id,
            scope_id=scope_id,
            product_id=product_id,
            internal_code=(internal_code or "").strip() or f"SKU-{self._counter:04d}",
            external_code=external_code or None,
            options=tuple(normalized),
            registration_basis=registration_basis,
            status=self.ACTIVE_STATUS,
            revision=1,
            created_at=created_at,
            updated_at=created_at,
        )
        self.rows[sku_id] = record
        return record

    def get_sku(self, scope_id: str, sku_id: str) -> skus_module.SkuRecord | None:
        record = self.rows.get((sku_id or "").strip())
        if record is None or record.scope_id != scope_id:
            return None
        return record

    def get_sku_any_scope(self, sku_id: str) -> skus_module.SkuRecord | None:
        return self.rows.get((sku_id or "").strip())

    def list_skus(
        self,
        scope_id: str,
        product_id: str,
        status: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> tuple[list[skus_module.SkuRecord], str | None]:
        items = [
            record
            for record in self.rows.values()
            if record.scope_id == scope_id and record.product_id == product_id
        ]
        status_value = (status or self.ACTIVE_STATUS).strip().upper()
        if status_value != "ALL":
            items = [record for record in items if record.status == status_value]
        items.sort(key=lambda record: (record.created_at, record.sku_id))
        return items[: int(limit)], None


class FakeAssetBackend:
    """内存资料登记后端，语义与 assets 表一致。"""

    def __init__(self) -> None:
        self.rows: dict[str, assets_module.AssetRecord] = {}
        self.tasks: list[dict[str, Any]] = []

    def find_by_digest(
        self, scope_id: str, digest: str, purpose: str
    ) -> assets_module.AssetRecord | None:
        for record in self.rows.values():
            if (
                record.scope_id == scope_id
                and record.digest == digest
                and record.purpose == purpose
            ):
                return record
        return None

    def insert(self, record: assets_module.AssetRecord) -> assets_module.AssetRecord:
        existing = self.find_by_digest(record.scope_id, record.digest, record.purpose)
        if existing is not None:
            return existing
        self.rows[record.asset_id] = record
        return record

    def get(self, scope_id: str, asset_id: str) -> assets_module.AssetRecord | None:
        record = self.rows.get(asset_id)
        if record is None or record.scope_id != scope_id:
            return None
        return record

    def set_referenced(self, scope_id: str, asset_id: str, referenced: bool) -> None:
        record = self.get(scope_id, asset_id)
        if record is None:
            return
        self.rows[asset_id] = assets_module.AssetRecord(
            asset_id=record.asset_id,
            scope_id=record.scope_id,
            purpose=record.purpose,
            digest=record.digest,
            original_filename=record.original_filename,
            size_bytes=record.size_bytes,
            mime_type=record.mime_type,
            storage_key=record.storage_key,
            status=record.status,
            referenced=bool(referenced),
            created_at=record.created_at,
            expires_at=record.expires_at,
        )

    def list_cleanup_candidates(self, scope_id: str) -> list[assets_module.AssetRecord]:
        return [
            record
            for record in self.rows.values()
            if record.scope_id == scope_id
            and not record.referenced
            and record.status == assets_module.STAGED_STATUS
            and record.purpose != assets_module.PURPOSE_TEST_SET
        ]

    def list_expired(self, now: datetime, limit: int) -> list[assets_module.AssetRecord]:
        return [
            record
            for record in self.rows.values()
            if not record.referenced
            and record.status == assets_module.STAGED_STATUS
            and record.purpose != assets_module.PURPOSE_TEST_SET
            and record.expires_at is not None
            and record.expires_at <= now
        ][: int(limit)]

    def delete(self, asset_id: str) -> None:
        self.rows.pop(asset_id, None)

    def add_cleanup_task(
        self,
        asset_id: str,
        scope_id: str,
        storage_key: str,
        reason: str,
        last_error: str,
    ) -> None:
        self.tasks.append(
            {
                "asset_id": asset_id,
                "scope_id": scope_id,
                "storage_key": storage_key,
                "reason": reason,
                "status": "pending",
                "last_error": last_error,
            }
        )

    def count_pending_cleanup(self, scope_id: str) -> int:
        return sum(
            1
            for task in self.tasks
            if task["scope_id"] == scope_id and task["status"] == "pending"
        )


class FakeImageBackend:
    """内存图片关联后端，语义与 product_images 表一致。"""

    def __init__(self) -> None:
        self.rows: dict[str, product_images_module.ImageRecord] = {}

    def insert(
        self, record: product_images_module.ImageRecord
    ) -> product_images_module.ImageRecord:
        self.rows[record.image_id] = record
        return record

    def get(self, scope_id: str, image_id: str) -> product_images_module.ImageRecord | None:
        record = self.rows.get(image_id)
        if record is None or record.scope_id != scope_id:
            return None
        return record

    def list(
        self,
        scope_id: str,
        product_id: str,
        target_type: str | None = None,
        sku_id: str | None = None,
        purpose: str | None = None,
        cursor: str | None = None,
        limit: int = product_images_module.DEFAULT_LIMIT,
    ) -> tuple[list[product_images_module.ImageRecord], str | None]:
        items = [
            record
            for record in self.rows.values()
            if record.scope_id == scope_id and record.product_id == product_id
        ]
        if target_type:
            items = [record for record in items if record.target_type == target_type]
        if sku_id:
            items = [record for record in items if record.sku_id == sku_id]
        if purpose:
            items = [record for record in items if record.purpose == purpose]
        items.sort(key=lambda record: (record.created_at, record.image_id))
        if cursor:
            cursor_created_at, cursor_image_id = product_images_module.decode_cursor(cursor)
            items = [
                record
                for record in items
                if (record.created_at, record.image_id)
                > (cursor_created_at, cursor_image_id)
            ]
        has_more = len(items) > int(limit)
        page = items[: int(limit)]
        next_cursor = (
            product_images_module.encode_cursor(page[-1]) if has_more and page else None
        )
        return page, next_cursor

    def delete(self, scope_id: str, image_id: str) -> bool:
        record = self.get(scope_id, image_id)
        if record is None:
            return False
        self.rows.pop(image_id, None)
        return True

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


@dataclass
class Admin:
    client: TestClient
    csrf: str

    def get(self, path: str, params: dict[str, Any] | None = None):
        return self.client.get(path, params=params)

    def post(
        self,
        path: str,
        body: dict[str, Any],
        idem_key: str | None = "idem-default",
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
    ):
        merged: dict[str, str] = {
            "Origin": ALLOWED_ORIGIN,
            main.CSRF_HEADER_NAME: self.csrf,
        }
        if idem_key is not None:
            merged[main.IDEMPOTENCY_HEADER_NAME] = idem_key
        if headers:
            merged.update(headers)
        return self.client.post(path, json=body, headers=merged, params=params)

    def delete(
        self,
        path: str,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
    ):
        merged: dict[str, str] = {
            "Origin": ALLOWED_ORIGIN,
            main.CSRF_HEADER_NAME: self.csrf,
        }
        if headers:
            merged.update(headers)
        return self.client.delete(path, headers=merged, params=params)

    def upload(
        self,
        *,
        filename: str,
        content: bytes,
        content_type: str,
        purpose: str = "import_source",
        scope_id: str | None = None,
        idem_key: str | None = "idem-upload",
    ):
        data: dict[str, str] = {"purpose": purpose}
        if scope_id is not None:
            data["scope_id"] = scope_id
        merged: dict[str, str] = {
            "Origin": ALLOWED_ORIGIN,
            main.CSRF_HEADER_NAME: self.csrf,
        }
        if idem_key is not None:
            merged[main.IDEMPOTENCY_HEADER_NAME] = idem_key
        return self.client.post(
            ASSETS_PATH,
            data=data,
            files={"file": (filename, content, content_type)},
            headers=merged,
        )


@pytest.fixture()
def private_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "private"
    root.mkdir()
    monkeypatch.setenv("LISTAI_PRIVATE_DATA_DIR", str(root))
    return root


@pytest.fixture()
def fake_assets() -> Iterator[FakeAssetBackend]:
    backend = FakeAssetBackend()
    assets_module.use_backend(backend)
    try:
        yield backend
    finally:
        assets_module.use_backend(None)


@pytest.fixture()
def fake_images() -> Iterator[FakeImageBackend]:
    backend = FakeImageBackend()
    product_images_module.use_backend(backend)
    try:
        yield backend
    finally:
        product_images_module.use_backend(None)


@pytest.fixture()
def fake_products(monkeypatch: pytest.MonkeyPatch) -> FakeProducts:
    fake = FakeProducts()
    monkeypatch.setattr(main, "products", fake)
    return fake


@pytest.fixture()
def fake_skus(monkeypatch: pytest.MonkeyPatch) -> FakeSkus:
    fake = FakeSkus()
    monkeypatch.setattr(main, "skus", fake)
    return fake


@pytest.fixture()
def admin(
    monkeypatch: pytest.MonkeyPatch,
    private_root: Path,
    fake_assets: FakeAssetBackend,
    fake_images: FakeImageBackend,
    fake_products: FakeProducts,
    fake_skus: FakeSkus,
) -> Iterator[Admin]:
    sessions = FakeSessionStore()
    monkeypatch.setattr(main, "create_session", sessions.create_session)
    monkeypatch.setattr(main, "load_session", sessions.load_session)
    monkeypatch.setattr(main, "revoke_session", sessions.revoke_session)
    workspace = FakeWorkspace()
    monkeypatch.setattr(main, "workspace", workspace)
    monkeypatch.setenv("LISTAI_ADMIN_USERNAME", ADMIN_USERNAME)
    monkeypatch.setenv("LISTAI_ADMIN_PASSWORD_SALT", ADMIN_SALT)
    monkeypatch.setenv("LISTAI_ADMIN_PASSWORD_HASH", ADMIN_PASSWORD_HASH)
    monkeypatch.setenv("LISTAI_ALLOWED_ORIGIN", ALLOWED_ORIGIN)
    main.login_throttle.reset_all()

    client = TestClient(main.app)
    login = client.post(
        SESSION_PATH, json={"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD}
    )
    assert login.status_code == 200
    csrf = client.get(SESSION_PATH).json()["csrf_token"]
    assert isinstance(csrf, str) and csrf
    try:
        yield Admin(client=client, csrf=csrf)
    finally:
        main.login_throttle.reset_all()


def create_product(admin: Admin, name: str, code: str, idem_key: str) -> dict[str, Any]:
    response = admin.post(
        PRODUCTS_PATH, {"name": name, "internal_code": code}, idem_key
    )
    assert response.status_code == 201, response.text
    return response.json()


def create_sku(
    admin: Admin, product_id: str, color: str, idem_key: str
) -> dict[str, Any]:
    response = admin.post(
        f"{PRODUCTS_PATH}/{product_id}/skus",
        {
            "options": [{"name": "Color", "value": color}],
            "registration_basis": "供应商报价单",
        },
        idem_key,
    )
    assert response.status_code == 201, response.text
    return response.json()


def upload_image(
    admin: Admin,
    content: bytes,
    idem_key: str,
    filename: str = "主图.png",
    scope_id: str | None = None,
) -> dict[str, Any]:
    response = admin.upload(
        filename=filename,
        content=content,
        content_type=PNG_MIME if content.startswith(b"\x89PNG") else JPEG_MIME,
        scope_id=scope_id,
        idem_key=idem_key,
    )
    assert response.status_code == 201, response.text
    return response.json()


def link_image(
    admin: Admin,
    product_id: str,
    asset_id: str,
    idem_key: str,
    *,
    target_type: str = "product",
    sku_id: str | None = None,
    purpose: str = "main",
    scope_id: str | None = None,
    params: dict[str, Any] | None = None,
):
    body: dict[str, Any] = {
        "asset_id": asset_id,
        "target_type": target_type,
        "sku_id": sku_id,
        "purpose": purpose,
    }
    if scope_id is not None:
        body["scope_id"] = scope_id
    return admin.post(
        f"{PRODUCTS_PATH}/{product_id}/images", body, idem_key, params=params
    )


def warning_codes(payload: dict[str, Any]) -> list[str]:
    return [item["code"] for item in payload.get("warnings", [])]


# --- 关联成功与字段契约 ----------------------------------------------


def test_link_returns_full_record_and_original_stays_readable(admin: Admin) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]
    asset = upload_image(admin, LARGE_PNG, "idem-asset")

    response = link_image(admin, product_id, asset["asset_id"], "idem-link")
    assert response.status_code == 201, response.text
    body = response.json()

    assert isinstance(body["image_id"], str) and body["image_id"]
    assert body["product_id"] == product_id
    assert body["target_type"] == "product"
    assert body["sku_id"] is None
    assert body["asset_id"] == asset["asset_id"]
    assert body["purpose"] == "main"
    assert body["digest"] == hashlib.sha256(LARGE_PNG).hexdigest()
    assert len(body["digest"]) == 64
    assert body["digest"] == body["digest"].lower()
    assert body["mime_type"] == PNG_MIME
    assert body["original_filename"] == "主图.png"
    assert body["width"] == 1000
    assert body["height"] == 1200
    assert body["is_thumbnail"] is False
    assert body["scope_id"] == "normal"
    assert isinstance(body["created_at"], str) and body["created_at"]
    assert body["warnings"] == []

    # 缩略图与原始素材分别标识：记录同时给出 asset_id 与 is_thumbnail，
    # 原图字节与上传完全一致。
    content = admin.get(f"{ASSETS_PATH}/{asset['asset_id']}/content")
    assert content.status_code == 200
    assert content.content == LARGE_PNG


def test_link_requires_session_idempotency_key_and_write_guards(admin: Admin) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]
    asset = upload_image(admin, LARGE_PNG, "idem-asset")

    missing_key = admin.post(
        f"{PRODUCTS_PATH}/{product_id}/images",
        {
            "asset_id": asset["asset_id"],
            "target_type": "product",
            "sku_id": None,
            "purpose": "main",
        },
        None,
    )
    assert missing_key.status_code == 400

    missing_csrf = admin.client.post(
        f"{PRODUCTS_PATH}/{product_id}/images",
        json={
            "asset_id": asset["asset_id"],
            "target_type": "product",
            "sku_id": None,
            "purpose": "main",
        },
        headers={
            "Origin": ALLOWED_ORIGIN,
            main.IDEMPOTENCY_HEADER_NAME: "idem-no-csrf",
        },
    )
    assert missing_csrf.status_code == 403

    bad_origin = admin.post(
        f"{PRODUCTS_PATH}/{product_id}/images",
        {
            "asset_id": asset["asset_id"],
            "target_type": "product",
            "sku_id": None,
            "purpose": "main",
        },
        "idem-bad-origin",
        headers={"Origin": "https://evil.example"},
    )
    assert bad_origin.status_code == 403

    anonymous = TestClient(main.app)
    anonymous.cookies.clear()
    unauthenticated = anonymous.post(
        f"{PRODUCTS_PATH}/{product_id}/images",
        json={
            "asset_id": asset["asset_id"],
            "target_type": "product",
            "sku_id": None,
            "purpose": "main",
        },
        headers={
            "Origin": ALLOWED_ORIGIN,
            main.IDEMPOTENCY_HEADER_NAME: "idem-anon",
            main.CSRF_HEADER_NAME: "nope",
        },
    )
    assert unauthenticated.status_code == 401

    # 守卫失败时不得写入任何关联
    listing = admin.get(f"{PRODUCTS_PATH}/{product_id}/images").json()
    assert listing["items"] == []


# --- 质量警告：重复与分辨率 -------------------------------------------


def test_same_image_linked_twice_warns_duplicate(admin: Admin) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]

    first_asset = upload_image(admin, LARGE_PNG, "idem-asset-1", filename="主图.png")
    # 同图再次上传：资料按（范围, 摘要, 用途）去重，仍返回 201
    second_asset = upload_image(admin, LARGE_PNG, "idem-asset-2", filename="副本.png")
    assert second_asset["asset_id"] == first_asset["asset_id"]

    first = link_image(admin, product_id, first_asset["asset_id"], "idem-link-1")
    assert first.status_code == 201
    assert warning_codes(first.json()) == []

    second = link_image(
        admin,
        product_id,
        second_asset["asset_id"],
        "idem-link-2",
        purpose="detail",
    )
    assert second.status_code == 201, second.text
    assert "DUPLICATE_IMAGE" in warning_codes(second.json())
    assert second.json()["image_id"] != first.json()["image_id"]

    # 原图仍可访问且字节不变
    content = admin.get(f"{ASSETS_PATH}/{first_asset['asset_id']}/content")
    assert content.status_code == 200
    assert content.content == LARGE_PNG


def test_low_resolution_image_is_linked_with_warning(admin: Admin) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]

    small = upload_image(admin, SMALL_PNG, "idem-small", filename="尺寸图.png")
    response = link_image(
        admin, product_id, small["asset_id"], "idem-link", purpose="size_chart"
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["width"] == 300
    assert body["height"] == 400
    assert "LOW_RESOLUTION" in warning_codes(body)
    for item in body["warnings"]:
        assert isinstance(item["code"], str) and item["code"]
        assert isinstance(item["message"], str) and item["message"]

    # JPEG 同样按 SOF 段读取尺寸
    jpeg = admin.upload(
        filename="细节.jpg",
        content=SMALL_JPEG,
        content_type=JPEG_MIME,
        idem_key="idem-jpeg",
    )
    assert jpeg.status_code == 201
    jpeg_link = link_image(
        admin, product_id, jpeg.json()["asset_id"], "idem-link-jpeg", purpose="detail"
    )
    assert jpeg_link.status_code == 201
    assert jpeg_link.json()["width"] == 64
    assert jpeg_link.json()["height"] == 48
    assert "LOW_RESOLUTION" in warning_codes(jpeg_link.json())


# --- 目标校验：错配、未知与非图片 -------------------------------------


def test_cross_product_sku_is_rejected_as_mismatch(admin: Admin) -> None:
    first = create_product(admin, "双肩背包", "BP-001", "idem-product-1")
    second = create_product(admin, "帆布托特包", "TT-001", "idem-product-2")
    sku = create_sku(admin, second["product_id"], "Black", "idem-sku")
    asset = upload_image(admin, LARGE_PNG, "idem-asset")

    response = link_image(
        admin,
        first["product_id"],
        asset["asset_id"],
        "idem-link",
        target_type="sku",
        sku_id=sku["sku_id"],
    )
    assert response.status_code == 422
    assert response.json()["code"] == "IMAGE_TARGET_MISMATCH"

    # 错配不得写入
    listing = admin.get(f"{PRODUCTS_PATH}/{first['product_id']}/images").json()
    assert listing["items"] == []


def test_unknown_sku_product_and_asset_are_not_found(admin: Admin) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]
    asset = upload_image(admin, LARGE_PNG, "idem-asset")

    unknown_sku = link_image(
        admin,
        product_id,
        asset["asset_id"],
        "idem-unknown-sku",
        target_type="sku",
        sku_id="sku-unknown",
    )
    assert unknown_sku.status_code == 404
    assert unknown_sku.json()["code"] == "SKU_NOT_FOUND"

    unknown_product = link_image(
        admin, "prd-unknown", asset["asset_id"], "idem-unknown-product"
    )
    assert unknown_product.status_code == 404
    assert unknown_product.json()["code"] == "PRODUCT_NOT_FOUND"

    unknown_asset = link_image(admin, product_id, "ast-unknown", "idem-unknown-asset")
    assert unknown_asset.status_code == 404
    assert unknown_asset.json()["code"] == "ASSET_NOT_FOUND"

    listing = admin.get(f"{PRODUCTS_PATH}/{product_id}/images").json()
    assert listing["items"] == []


def test_non_image_asset_is_rejected(admin: Admin) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]
    text_asset = admin.upload(
        filename="报价.txt",
        content=TEXT_BYTES,
        content_type=TEXT_MIME,
        idem_key="idem-text",
    )
    assert text_asset.status_code == 201

    response = link_image(
        admin, product_id, text_asset.json()["asset_id"], "idem-link-text"
    )
    assert response.status_code == 422
    assert response.json()["code"] == "ASSET_NOT_IMAGE"

    listing = admin.get(f"{PRODUCTS_PATH}/{product_id}/images").json()
    assert listing["items"] == []


def test_structural_errors_are_rejected(admin: Admin) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]
    asset = upload_image(admin, LARGE_PNG, "idem-asset")

    sku_with_product_target = link_image(
        admin,
        product_id,
        asset["asset_id"],
        "idem-struct-1",
        target_type="product",
        sku_id="sku-0001",
    )
    assert sku_with_product_target.status_code == 422
    assert sku_with_product_target.json()["code"] == "IMAGE_TARGET_MISMATCH"

    missing_sku_id = link_image(
        admin, product_id, asset["asset_id"], "idem-struct-2", target_type="sku"
    )
    assert missing_sku_id.status_code == 422

    bad_purpose = link_image(
        admin, product_id, asset["asset_id"], "idem-struct-3", purpose="banner"
    )
    assert bad_purpose.status_code == 422

    bad_target = link_image(
        admin, product_id, asset["asset_id"], "idem-struct-4", target_type="variant"
    )
    assert bad_target.status_code == 422


# --- 关联不新增规格、尺寸图可覆盖多个规格 -----------------------------


def test_linking_never_adds_skus_and_size_chart_covers_many_skus(admin: Admin) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]
    black = create_sku(admin, product_id, "Black", "idem-sku-1")
    grey = create_sku(admin, product_id, "Grey", "idem-sku-2")

    before = admin.get(f"{PRODUCTS_PATH}/{product_id}/skus").json()
    before_ids = [item["sku_id"] for item in before["items"]]
    assert len(before_ids) == 2

    asset = upload_image(admin, LARGE_PNG, "idem-asset", filename="尺寸图.png")
    first = link_image(
        admin,
        product_id,
        asset["asset_id"],
        "idem-link-1",
        target_type="sku",
        sku_id=black["sku_id"],
        purpose="size_chart",
    )
    second = link_image(
        admin,
        product_id,
        asset["asset_id"],
        "idem-link-2",
        target_type="sku",
        sku_id=grey["sku_id"],
        purpose="size_chart",
    )
    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["image_id"] != second.json()["image_id"]
    assert first.json()["asset_id"] == second.json()["asset_id"]
    assert first.json()["sku_id"] == black["sku_id"]
    assert second.json()["sku_id"] == grey["sku_id"]
    assert "DUPLICATE_IMAGE" in warning_codes(second.json())

    after = admin.get(f"{PRODUCTS_PATH}/{product_id}/skus").json()
    assert [item["sku_id"] for item in after["items"]] == before_ids
    assert len(after["items"]) == 2


# --- 幂等重放 ---------------------------------------------------------


def test_idempotent_replay_and_conflict(admin: Admin) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]
    asset = upload_image(admin, LARGE_PNG, "idem-asset")
    other = upload_image(admin, OTHER_PNG, "idem-asset-other", filename="其他.png")

    first = link_image(admin, product_id, asset["asset_id"], "idem-link")
    assert first.status_code == 201

    replay = link_image(admin, product_id, asset["asset_id"], "idem-link")
    assert replay.status_code == 201
    assert replay.json() == first.json()

    conflict = link_image(admin, product_id, other["asset_id"], "idem-link")
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"

    listing = admin.get(f"{PRODUCTS_PATH}/{product_id}/images").json()
    assert len(listing["items"]) == 1


# --- 查询与分页 -------------------------------------------------------


def test_listing_filters_pagination_and_empty_state(admin: Admin) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]
    sku = create_sku(admin, product_id, "Black", "idem-sku")

    empty = admin.get(f"{PRODUCTS_PATH}/{product_id}/images").json()
    assert empty["items"] == []
    assert empty["next_cursor"] is None

    main_asset = upload_image(admin, LARGE_PNG, "idem-asset", filename="主图.png")
    detail_asset = upload_image(admin, OTHER_PNG, "idem-detail", filename="细节.png")

    product_link = link_image(admin, product_id, main_asset["asset_id"], "idem-1")
    sku_link = link_image(
        admin,
        product_id,
        detail_asset["asset_id"],
        "idem-2",
        target_type="sku",
        sku_id=sku["sku_id"],
        purpose="detail",
    )
    assert product_link.status_code == 201 and sku_link.status_code == 201

    by_target = admin.get(
        f"{PRODUCTS_PATH}/{product_id}/images", {"target_type": "sku"}
    ).json()
    assert [item["image_id"] for item in by_target["items"]] == [
        sku_link.json()["image_id"]
    ]

    by_sku = admin.get(
        f"{PRODUCTS_PATH}/{product_id}/images", {"sku_id": sku["sku_id"]}
    ).json()
    assert [item["image_id"] for item in by_sku["items"]] == [
        sku_link.json()["image_id"]
    ]

    by_purpose = admin.get(
        f"{PRODUCTS_PATH}/{product_id}/images", {"purpose": "main"}
    ).json()
    assert [item["image_id"] for item in by_purpose["items"]] == [
        product_link.json()["image_id"]
    ]

    first_page = admin.get(f"{PRODUCTS_PATH}/{product_id}/images", {"limit": 1}).json()
    assert len(first_page["items"]) == 1
    assert first_page["next_cursor"]
    second_page = admin.get(
        f"{PRODUCTS_PATH}/{product_id}/images",
        {"limit": 1, "cursor": first_page["next_cursor"]},
    ).json()
    assert len(second_page["items"]) == 1
    assert second_page["next_cursor"] is None
    seen = [item["image_id"] for item in first_page["items"]] + [
        item["image_id"] for item in second_page["items"]
    ]
    assert len(set(seen)) == 2

    assert (
        admin.get(f"{PRODUCTS_PATH}/{product_id}/images", {"limit": 101}).status_code
        == 422
    )
    assert (
        admin.get(f"{PRODUCTS_PATH}/{product_id}/images", {"limit": "abc"}).status_code
        == 422
    )
    assert (
        admin.get(f"{PRODUCTS_PATH}/{product_id}/images", {"cursor": "!!!"}).status_code
        == 422
    )
    assert (
        admin.get(
            f"{PRODUCTS_PATH}/{product_id}/images", {"purpose": "banner"}
        ).status_code
        == 422
    )


# --- 移除关联 ---------------------------------------------------------


def test_removing_one_link_keeps_other_links_and_original(admin: Admin) -> None:
    first = create_product(admin, "双肩背包", "BP-001", "idem-product-1")
    second = create_product(admin, "帆布托特包", "TT-001", "idem-product-2")
    sku = create_sku(admin, second["product_id"], "Black", "idem-sku")
    asset = upload_image(admin, LARGE_PNG, "idem-asset")

    first_link = link_image(admin, first["product_id"], asset["asset_id"], "idem-1")
    second_link = link_image(
        admin,
        second["product_id"],
        asset["asset_id"],
        "idem-2",
        target_type="sku",
        sku_id=sku["sku_id"],
        purpose="size_chart",
    )
    assert first_link.status_code == 201 and second_link.status_code == 201

    removed = admin.delete(f"{IMAGES_PATH}/{first_link.json()['image_id']}")
    assert removed.status_code == 200
    assert removed.json() == {"image_id": first_link.json()["image_id"], "removed": True}

    # 另一条关联仍在，且仍可查询
    remaining = admin.get(f"{PRODUCTS_PATH}/{second['product_id']}/images").json()
    assert [item["image_id"] for item in remaining["items"]] == [
        second_link.json()["image_id"]
    ]

    # 素材本身仍可读取且字节不变
    content = admin.get(f"{ASSETS_PATH}/{asset['asset_id']}/content")
    assert content.status_code == 200
    assert content.content == LARGE_PNG

    # 已移除的关联不再出现，重复删除返回 404
    gone = admin.get(f"{PRODUCTS_PATH}/{first['product_id']}/images").json()
    assert gone["items"] == []
    again = admin.delete(f"{IMAGES_PATH}/{first_link.json()['image_id']}")
    assert again.status_code == 404
    assert again.json()["code"] == "IMAGE_NOT_FOUND"

    unknown = admin.delete(f"{IMAGES_PATH}/img-unknown")
    assert unknown.status_code == 404
    assert unknown.json()["code"] == "IMAGE_NOT_FOUND"


def test_removal_requires_session_and_write_guards(admin: Admin) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    asset = upload_image(admin, LARGE_PNG, "idem-asset")
    link = link_image(admin, product["product_id"], asset["asset_id"], "idem-link")
    image_id = link.json()["image_id"]

    missing_csrf = admin.client.delete(
        f"{IMAGES_PATH}/{image_id}",
        headers={"Origin": ALLOWED_ORIGIN},
    )
    assert missing_csrf.status_code == 403

    bad_origin = admin.delete(
        f"{IMAGES_PATH}/{image_id}", headers={"Origin": "https://evil.example"}
    )
    assert bad_origin.status_code == 403

    anonymous = TestClient(main.app)
    anonymous.cookies.clear()
    unauthenticated = anonymous.delete(
        f"{IMAGES_PATH}/{image_id}",
        headers={"Origin": ALLOWED_ORIGIN, main.CSRF_HEADER_NAME: "nope"},
    )
    assert unauthenticated.status_code == 401

    # 守卫失败时关联仍然存在
    still_there = admin.get(f"{PRODUCTS_PATH}/{product['product_id']}/images").json()
    assert [item["image_id"] for item in still_there["items"]] == [image_id]


# --- 范围隔离 ---------------------------------------------------------


def test_scope_isolation(admin: Admin) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]
    asset = upload_image(admin, LARGE_PNG, "idem-asset")

    linked = link_image(
        admin, product_id, asset["asset_id"], "idem-link", scope_id=DEMO_SCOPE_ID
    )
    assert linked.status_code == 404
    assert linked.json()["code"] == "PRODUCT_NOT_FOUND"

    cross_asset = upload_image(
        admin, LARGE_PNG, "idem-asset-demo", scope_id=DEMO_SCOPE_ID
    )
    cross = link_image(
        admin, product_id, cross_asset["asset_id"], "idem-link-cross", scope_id=DEMO_SCOPE_ID
    )
    assert cross.status_code == 404
    assert cross.json()["code"] == "PRODUCT_NOT_FOUND"

    own = link_image(admin, product_id, asset["asset_id"], "idem-link-own")
    assert own.status_code == 201

    # 其他范围读不到这条关联
    other_scope_listing = admin.get(
        f"{PRODUCTS_PATH}/{product_id}/images", {"scope_id": OTHER_SCOPE_ID}
    )
    assert other_scope_listing.status_code == 404
    assert other_scope_listing.json()["code"] == "PRODUCT_NOT_FOUND"

    cross_delete = admin.delete(
        f"{IMAGES_PATH}/{own.json()['image_id']}", params={"scope_id": DEMO_SCOPE_ID}
    )
    assert cross_delete.status_code == 404
    assert cross_delete.json()["code"] == "IMAGE_NOT_FOUND"

    # 原图在别的范围仍读不到
    cross_content = admin.get(
        f"{ASSETS_PATH}/{asset['asset_id']}/content", {"scope_id": DEMO_SCOPE_ID}
    )
    assert cross_content.status_code == 404
    assert cross_content.json()["code"] == "ASSET_NOT_FOUND"

    own_listing = admin.get(f"{PRODUCTS_PATH}/{product_id}/images").json()
    assert [item["image_id"] for item in own_listing["items"]] == [
        own.json()["image_id"]
    ]
