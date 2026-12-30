"""模拟美国站刊登、销售变体与变体美元售价契约测试（不需要 Docker）。

用内存替身替换会话、工作台、商品、SKU 与刊登存储（handle 生成、变体映射、快照比较
与售价写入直接复用 ``app/listings.py`` 的真实实现），逐条断言任务 26 与任务 27 的接口契约：
同一商品只创建一份刊登、handle 稳定且站内唯一、变体与在册 SKU 一一映射、
不补笛卡尔积组合、无选项不编造选项、历史快照不变与核对提示；
以及售价按 PRICE_REQUIRED 校验、批量操作先展示目标与旧值新值、保存与确认可区分、
确认人时间版本可追溯、同键重放不重复确认、旧版本写入冲突、供货变更不静默改价。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

import app.listing_prices as listing_prices_module
import app.listings as listings_module
import app.main as main
import app.products as products_module
import app.skus as skus_module
import app.supplier_links as supplier_links_module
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
SKUS_PATH = "/api/v1/skus"
LISTINGS_PATH = "/api/v1/listings"

# 五规格背包：与任务 06 钉死的实际组合一致，缺 Blue/Small 这一组。
ACTUAL_COMBINATIONS: tuple[tuple[tuple[str, str], ...], ...] = (
    (("Color", "Black"), ("Size", "Small")),
    (("Color", "Black"), ("Size", "Large")),
    (("Color", "Grey"), ("Size", "Small")),
    (("Color", "Grey"), ("Size", "Large")),
    (("Color", "Blue"), ("Size", "Large")),
)
MISSING_COMBINATION: tuple[tuple[str, str], ...] = (("Color", "Blue"), ("Size", "Small"))
EXTRA_COMBINATION: tuple[tuple[str, str], ...] = (("Color", "Green"), ("Size", "Small"))

FORBIDDEN_KEYS = frozenset(
    {
        "password",
        "secret",
        "token",
        "cookie",
        "api_key",
        "access_key",
        "credential",
        "authorization",
        "shop_domain",
        "private_key",
        "raw_file",
        "file_path",
        "disk_path",
    }
)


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
    """内存工作台存储：只提供刊登接口用到的幂等记录。"""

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
    """内存商品存储：刊登接口只需要按范围读取商品与档案状态。"""

    ProductStoreError = products_module.ProductStoreError
    DRAFT_STATUS = products_module.DRAFT_STATUS
    ARCHIVED_STATUS = products_module.ARCHIVED_STATUS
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
        return record.scope_id if record is not None else None


class FakeSkus:
    """内存 SKU 存储；规范化与组合键直接复用 app.skus 的真实实现。"""

    SkuStoreError = skus_module.SkuStoreError
    InvalidCursorError = skus_module.InvalidCursorError
    InvalidOptionError = skus_module.InvalidOptionError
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
        self.write_calls = 0
        self._counter = 0

    def normalize_options(self, raw_options: Any):
        return skus_module.normalize_options(raw_options)

    def _active_conflict(
        self, scope_id: str, product_id: str, key: str, exclude_sku_id: str | None = None
    ) -> bool:
        for record in self.rows.values():
            if (
                record.scope_id != scope_id
                or record.product_id != product_id
                or record.status != self.ACTIVE_STATUS
            ):
                continue
            if exclude_sku_id is not None and record.sku_id == exclude_sku_id:
                continue
            if skus_module.options_key(record.options) == key:
                return True
        return False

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
        key = skus_module.options_key(normalized)
        code = (internal_code or "").strip() or skus_module.generate_internal_code()
        for record in self.rows.values():
            if record.scope_id == scope_id and record.internal_code == code:
                raise self.InternalCodeConflictError(code)
        if self._active_conflict(scope_id, product_id, key):
            raise self.OptionConflictError(key)
        self._counter += 1
        sku_id = f"sku-{self._counter:04d}"
        created_at = datetime.now(timezone.utc) + timedelta(microseconds=self._counter)
        record = skus_module.SkuRecord(
            sku_id=sku_id,
            scope_id=scope_id,
            product_id=product_id,
            internal_code=code,
            external_code=external_code or None,
            options=tuple(normalized),
            registration_basis=registration_basis,
            status=self.ACTIVE_STATUS,
            revision=1,
            created_at=created_at,
            updated_at=created_at,
        )
        self.rows[sku_id] = record
        self.write_calls += 1
        return record

    def get_sku(self, scope_id: str, sku_id: str) -> skus_module.SkuRecord | None:
        record = self.rows.get((sku_id or "").strip())
        if record is None or record.scope_id != scope_id:
            return None
        return record

    def list_skus(
        self,
        scope_id: str,
        product_id: str,
        status: str | None = None,
        cursor: str | None = None,
        limit: int = skus_module.DEFAULT_LIMIT,
    ) -> tuple[list[skus_module.SkuRecord], str | None]:
        items = [
            record
            for record in self.rows.values()
            if record.scope_id == scope_id and record.product_id == product_id
        ]
        status_value = (status or self.ACTIVE_STATUS).strip().upper()
        if status_value != self.STATUS_ALL.upper():
            items = [record for record in items if record.status == status_value]
        items.sort(key=lambda record: (record.created_at, record.sku_id))
        if cursor:
            cursor_created_at, cursor_sku_id = skus_module.decode_cursor(cursor)
            items = [
                record
                for record in items
                if (record.created_at, record.sku_id)
                > (cursor_created_at, cursor_sku_id)
            ]
        page = items[: int(limit)]
        next_cursor = (
            skus_module.encode_cursor(page[-1])
            if len(items) > int(limit) and page
            else None
        )
        return page, next_cursor

    def archive_sku(
        self, scope_id: str, sku_id: str, expected_revision: int
    ) -> skus_module.SkuRecord | None:
        record = self.get_sku(scope_id, sku_id)
        if record is None:
            return None
        if record.status == self.ARCHIVED_STATUS:
            raise self.ArchivedImmutableError(record)
        if record.revision != int(expected_revision):
            raise self.RevisionConflictError(record.revision, record)
        archived = skus_module.SkuRecord(
            sku_id=record.sku_id,
            scope_id=record.scope_id,
            product_id=record.product_id,
            internal_code=record.internal_code,
            external_code=record.external_code,
            options=record.options,
            registration_basis=record.registration_basis,
            status=self.ARCHIVED_STATUS,
            revision=record.revision + 1,
            created_at=record.created_at,
            updated_at=datetime.now(timezone.utc),
        )
        self.rows[archived.sku_id] = archived
        self.write_calls += 1
        return archived


class FakeListings:
    """内存刊登存储；handle 生成、变体映射与快照比较复用 app.listings 的真实实现。"""

    ListingStoreError = listings_module.ListingStoreError
    InvalidCursorError = listings_module.InvalidCursorError
    ListingAlreadyExistsError = listings_module.ListingAlreadyExistsError
    ListingRevisionConflictError = listings_module.ListingRevisionConflictError

    DEFAULT_LIMIT = listings_module.DEFAULT_LIMIT
    MAX_LIMIT = listings_module.MAX_LIMIT
    MARKET = listings_module.MARKET
    CHANNEL = listings_module.CHANNEL
    DRAFT_STATUS = listings_module.DRAFT_STATUS

    generate_handle = staticmethod(listings_module.generate_handle)
    variants_from_skus = staticmethod(listings_module.variants_from_skus)
    snapshot_matches = staticmethod(listings_module.snapshot_matches)

    def __init__(self) -> None:
        self.rows: dict[str, listings_module.ListingRecord] = {}
        self.price_rows: dict[tuple[str, str], listings_module.VariantPriceRecord] = {}
        self.write_calls = 0
        self.price_write_calls = 0
        self._counter = 0
        self._price_counter = 0

    def create_listing(
        self,
        scope_id: str,
        product_id: str,
        handle: str,
        variants: list[dict[str, Any]],
    ) -> listings_module.ListingRecord:
        for record in self.rows.values():
            if (
                record.scope_id == scope_id
                and record.product_id == product_id
                and record.market == self.MARKET
            ):
                raise self.ListingAlreadyExistsError(product_id)
            if record.handle == handle:
                raise self.ListingStoreError("listing storage unavailable")
        self._counter += 1
        listing_id = f"lst-{self._counter:04d}"
        now = datetime.now(timezone.utc) + timedelta(microseconds=self._counter)
        record = listings_module.ListingRecord(
            listing_id=listing_id,
            scope_id=scope_id,
            product_id=product_id,
            handle=handle,
            market=self.MARKET,
            channel=self.CHANNEL,
            status=self.DRAFT_STATUS,
            price=None,
            variants=tuple(dict(variant) for variant in variants),
            revision=1,
            created_at=now,
            updated_at=now,
        )
        self.rows[listing_id] = record
        self.write_calls += 1
        return record

    def find_listing_by_product(
        self, scope_id: str, product_id: str
    ) -> listings_module.ListingRecord | None:
        for record in self.rows.values():
            if (
                record.scope_id == scope_id
                and record.product_id == product_id
                and record.market == self.MARKET
            ):
                return record
        return None

    def get_listing(
        self, scope_id: str, listing_id: str
    ) -> listings_module.ListingRecord | None:
        record = self.rows.get((listing_id or "").strip())
        if record is None or record.scope_id != scope_id:
            return None
        return record

    def get_listing_scope(self, listing_id: str) -> str | None:
        record = self.rows.get((listing_id or "").strip())
        return record.scope_id if record is not None else None

    def list_listings(
        self,
        scope_id: str,
        product_id: str,
        cursor: str | None = None,
        limit: int = listings_module.DEFAULT_LIMIT,
    ) -> tuple[list[listings_module.ListingRecord], str | None]:
        items = [
            record
            for record in self.rows.values()
            if record.scope_id == scope_id and record.product_id == product_id
        ]
        items.sort(key=lambda record: (record.created_at, record.listing_id))
        if cursor:
            cursor_created_at, cursor_listing_id = listings_module.decode_cursor(cursor)
            items = [
                record
                for record in items
                if (record.created_at, record.listing_id)
                > (cursor_created_at, cursor_listing_id)
            ]
        page = items[: int(limit)]
        next_cursor = (
            listings_module.encode_cursor(page[-1])
            if len(items) > int(limit) and page
            else None
        )
        return page, next_cursor

    # --- 变体美元售价（任务 27） ---------------------------------------

    def get_variant_prices(
        self, scope_id: str, listing_id: str
    ) -> tuple[listings_module.VariantPriceRecord, ...]:
        return tuple(
            sorted(
                (
                    row
                    for (row_listing_id, _sku), row in self.price_rows.items()
                    if row_listing_id == (listing_id or "").strip()
                    and row.listing_id == (listing_id or "").strip()
                ),
                key=lambda row: row.sku_id,
            )
        )

    def write_variant_prices(
        self,
        scope_id: str,
        listing_id: str,
        *,
        expected_revision: int,
        states: dict[str, Any],
    ) -> listings_module.VariantPriceWriteResult:
        candidate = (listing_id or "").strip()
        record = self.rows.get(candidate)
        if record is None or record.scope_id != scope_id:
            raise self.ListingStoreError("listing storage unavailable")
        if int(record.revision) != int(expected_revision):
            raise self.ListingRevisionConflictError(int(record.revision))
        now = datetime.now(timezone.utc)
        for sku_id in sorted(states):
            state = states[sku_id]
            self._price_counter += 1
            self.price_rows[(candidate, str(sku_id))] = listings_module.VariantPriceRecord(
                listing_id=candidate,
                sku_id=str(sku_id),
                price=getattr(state, "price", None),
                currency=str(getattr(state, "currency", "USD")),
                confirmed_by=getattr(state, "confirmed_by", None),
                confirmed_at=getattr(state, "confirmed_at", None),
                confirmed_revision=getattr(state, "confirmed_revision", None),
                revision=int(getattr(state, "revision", 1) or 1),
                updated_at=now + timedelta(microseconds=self._price_counter),
            )
        # 刊登修订号随每次写入加 1：任何针对旧版本的写入都变成冲突。
        updated = listings_module.ListingRecord(
            listing_id=record.listing_id,
            scope_id=record.scope_id,
            product_id=record.product_id,
            handle=record.handle,
            market=record.market,
            channel=record.channel,
            status=record.status,
            price=record.price,
            variants=record.variants,
            revision=int(record.revision) + 1,
            created_at=record.created_at,
            updated_at=now,
        )
        self.rows[candidate] = updated
        self.price_write_calls += 1
        return listings_module.VariantPriceWriteResult(
            listing=updated, prices=self.get_variant_prices(scope_id, candidate)
        )


class FakeSupplierLinks:
    """内存货源存储：只提供供货修订接口用到的最小表面。"""

    SupplierLinksStoreError = supplier_links_module.SupplierLinksStoreError
    RevisionConflictError = supplier_links_module.RevisionConflictError
    InvalidPriceError = supplier_links_module.InvalidPriceError
    InvalidStockError = supplier_links_module.InvalidStockError

    CURRENCY_CNY = supplier_links_module.CURRENCY_CNY

    normalize_price = staticmethod(supplier_links_module.normalize_price)
    normalize_stock = staticmethod(supplier_links_module.normalize_stock)

    def __init__(self) -> None:
        self.revisions = 0

    def create_offer_revision(
        self,
        scope_id: str,
        supplier_sku_id: str,
        price: str,
        currency: str,
        stock: int | None,
        expected_revision: int,
    ) -> Any:
        self.revisions += 1
        return supplier_links_module.OfferRevisionRecord(
            offer_revision_id=f"ofr-{self.revisions:04d}",
            scope_id=scope_id,
            supplier_sku_id=supplier_sku_id,
            revision=int(expected_revision) + 1,
            price=price,
            currency=currency,
            stock=stock,
            created_at=datetime.now(timezone.utc),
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
        body: dict[str, Any] | None = None,
        idem_key: str | None = "idem-default",
        headers: dict[str, str] | None = None,
    ):
        merged: dict[str, str] = {
            "Origin": ALLOWED_ORIGIN,
            main.CSRF_HEADER_NAME: self.csrf,
        }
        if idem_key is not None:
            merged[main.IDEMPOTENCY_HEADER_NAME] = idem_key
        if headers:
            merged.update(headers)
        return self.client.post(path, json=body if body is not None else {}, headers=merged)

    def patch(
        self,
        path: str,
        body: dict[str, Any] | None = None,
        idem_key: str | None = "idem-default",
        headers: dict[str, str] | None = None,
    ):
        merged: dict[str, str] = {
            "Origin": ALLOWED_ORIGIN,
            main.CSRF_HEADER_NAME: self.csrf,
        }
        if idem_key is not None:
            merged[main.IDEMPOTENCY_HEADER_NAME] = idem_key
        if headers:
            merged.update(headers)
        return self.client.patch(
            path, json=body if body is not None else {}, headers=merged
        )


@pytest.fixture()
def fake_workspace(monkeypatch: pytest.MonkeyPatch) -> FakeWorkspace:
    fake = FakeWorkspace()
    monkeypatch.setattr(main, "workspace", fake)
    return fake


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
def fake_listings(monkeypatch: pytest.MonkeyPatch) -> FakeListings:
    fake = FakeListings()
    monkeypatch.setattr(main, "listings", fake)
    return fake


@pytest.fixture()
def admin(
    monkeypatch: pytest.MonkeyPatch,
    fake_workspace: FakeWorkspace,
    fake_products: FakeProducts,
    fake_skus: FakeSkus,
    fake_listings: FakeListings,
) -> Iterator[Admin]:
    sessions = FakeSessionStore()
    monkeypatch.setattr(main, "create_session", sessions.create_session)
    monkeypatch.setattr(main, "load_session", sessions.load_session)
    monkeypatch.setattr(main, "revoke_session", sessions.revoke_session)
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


def create_product(admin: Admin, name: str, internal_code: str, idem_key: str) -> dict[str, Any]:
    response = admin.post(
        PRODUCTS_PATH, {"name": name, "internal_code": internal_code}, idem_key
    )
    assert response.status_code == 201, response.text
    return response.json()


def create_sku(admin: Admin, product_id: str, body: dict[str, Any], idem_key: str):
    return admin.post(f"{PRODUCTS_PATH}/{product_id}/skus", body, idem_key)


def options_of(combination: tuple[tuple[str, str], ...]) -> list[dict[str, str]]:
    return [{"name": name, "value": value} for name, value in combination]


def register_backpack_skus(admin: Admin, product_id: str) -> list[dict[str, Any]]:
    created: list[dict[str, Any]] = []
    for index, combination in enumerate(ACTUAL_COMBINATIONS, start=1):
        response = create_sku(
            admin,
            product_id,
            {
                "options": options_of(combination),
                "registration_basis": f"供应商报价单第 {index} 行",
            },
            f"idem-sku-{index}",
        )
        assert response.status_code == 201, response.text
        created.append(response.json())
    return created


def create_listing(
    admin: Admin,
    product_id: str,
    idem_key: str,
    headers: dict[str, str] | None = None,
):
    return admin.post(
        f"{PRODUCTS_PATH}/{product_id}/listings", {}, idem_key, headers=headers
    )


def collect_keys(value: Any, found: set[str] | None = None) -> set[str]:
    found = set() if found is None else found
    if isinstance(value, dict):
        for name, item in value.items():
            found.add(str(name).lower())
            collect_keys(item, found)
    elif isinstance(value, list):
        for item in value:
            collect_keys(item, found)
    return found


# --- 会话与写保护 -----------------------------------------------------


def test_listing_endpoints_require_admin_session(admin: Admin) -> None:
    anonymous = TestClient(main.app)
    anonymous.cookies.clear()
    assert anonymous.get(f"{PRODUCTS_PATH}/prd-0001/listings").status_code == 401
    assert anonymous.get(f"{LISTINGS_PATH}/lst-0001").status_code == 401
    assert (
        anonymous.post(f"{PRODUCTS_PATH}/prd-0001/listings", json={}).status_code == 401
    )


def test_create_requires_idempotency_key_and_write_guards(
    admin: Admin, fake_listings: FakeListings
) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")

    missing_key = create_listing(admin, product["product_id"], idem_key=None)
    assert missing_key.status_code == 400

    missing_csrf = admin.client.post(
        f"{PRODUCTS_PATH}/{product['product_id']}/listings",
        json={},
        headers={
            "Origin": ALLOWED_ORIGIN,
            main.IDEMPOTENCY_HEADER_NAME: "idem-guard",
        },
    )
    assert missing_csrf.status_code == 403

    bad_origin = create_listing(
        admin,
        product["product_id"],
        "idem-guard",
        headers={"Origin": "https://evil.example"},
    )
    assert bad_origin.status_code == 403

    # 被拒绝的写请求不得创建任何刊登
    assert fake_listings.rows == {}


# --- 创建、固定市场与唯一刊登 -----------------------------------------


def test_create_listing_draft_fields(admin: Admin) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]
    register_backpack_skus(admin, product_id)

    response = create_listing(admin, product_id, "idem-listing")
    assert response.status_code == 201, response.text
    body = response.json()
    assert isinstance(body["listing_id"], str) and body["listing_id"]
    assert body["product_id"] == product_id
    assert isinstance(body["handle"], str) and body["handle"]
    assert body["market"] == "US"
    assert body["channel"] == "shopify_simulated"
    assert body["status"] == "DRAFT"
    assert isinstance(body["revision"], int) and not isinstance(body["revision"], bool)
    assert isinstance(body["variants"], list)
    # 草稿初始允许缺售价：不得编造任何售价
    assert body.get("price", None) is None


def test_body_may_be_empty_object_or_omitted(admin: Admin) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]
    register_backpack_skus(admin, product_id)

    omitted = admin.client.post(
        f"{PRODUCTS_PATH}/{product_id}/listings",
        headers={
            "Origin": ALLOWED_ORIGIN,
            main.CSRF_HEADER_NAME: admin.csrf,
            main.IDEMPOTENCY_HEADER_NAME: "idem-omitted",
        },
    )
    assert omitted.status_code == 201, omitted.text
    assert omitted.json()["listing_id"]


def test_second_listing_for_same_product_is_rejected(
    admin: Admin, fake_listings: FakeListings
) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]
    register_backpack_skus(admin, product_id)

    first = create_listing(admin, product_id, "idem-listing")
    assert first.status_code == 201
    writes_before = fake_listings.write_calls

    again = create_listing(admin, product_id, "idem-listing-again")
    assert again.status_code == 409
    assert again.json()["code"] == "LISTING_ALREADY_EXISTS"
    assert fake_listings.write_calls == writes_before

    listing = admin.get(f"{PRODUCTS_PATH}/{product_id}/listings")
    assert listing.status_code == 200
    assert len(listing.json()["items"]) == 1


def test_handle_is_stable_and_unique_across_products(admin: Admin) -> None:
    first_product = create_product(admin, "双肩背包", "BP-001", "idem-product-a")
    register_backpack_skus(admin, first_product["product_id"])
    first = create_listing(admin, first_product["product_id"], "idem-listing-a").json()

    read_back = admin.get(f"{LISTINGS_PATH}/{first['listing_id']}")
    assert read_back.status_code == 200
    assert read_back.json()["handle"] == first["handle"]
    assert read_back.json()["listing_id"] == first["listing_id"]

    listed = admin.get(
        f"{PRODUCTS_PATH}/{first_product['product_id']}/listings"
    ).json()
    assert listed["items"][0]["handle"] == first["handle"]

    second_product = create_product(admin, "帆布托特包", "TT-001", "idem-product-b")
    second = create_listing(admin, second_product["product_id"], "idem-listing-b")
    assert second.status_code == 201, second.text
    assert second.json()["handle"] != first["handle"]


# --- 变体一一映射、不补组合、不编造选项 -------------------------------


def test_variants_map_one_to_one_with_active_skus(admin: Admin) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]
    skus = register_backpack_skus(admin, product_id)

    created = create_listing(admin, product_id, "idem-listing").json()
    variants = created["variants"]
    assert len(variants) == len(skus)

    by_sku = {variant["sku_id"]: variant for variant in variants}
    assert sorted(by_sku) == sorted(sku["sku_id"] for sku in skus)
    for sku in skus:
        variant = by_sku[sku["sku_id"]]
        assert isinstance(variant["options"], list)
        assert sorted(
            (option["name"], option["value"]) for option in variant["options"]
        ) == sorted((option["name"], option["value"]) for option in sku["options"])

    # 不得按笛卡尔积补建任何不存在的组合
    missing = sorted(MISSING_COMBINATION)
    for variant in variants:
        assert sorted(
            (option["name"], option["value"]) for option in variant["options"]
        ) != missing


def test_optionless_sku_does_not_invent_options(admin: Admin) -> None:
    product = create_product(admin, "帆布托特包", "TT-001", "idem-product")
    product_id = product["product_id"]
    created_sku = create_sku(
        admin,
        product_id,
        {"options": [], "registration_basis": "供应商报价单第 1 行"},
        "idem-sku-empty",
    )
    assert created_sku.status_code == 201, created_sku.text
    assert created_sku.json()["options"] == []

    listing = create_listing(admin, product_id, "idem-listing")
    assert listing.status_code == 201, listing.text
    variants = listing.json()["variants"]
    assert len(variants) == 1
    assert variants[0]["sku_id"] == created_sku.json()["sku_id"]
    assert variants[0]["options"] == []


# --- 列表区分商品档案与刊登状态 ---------------------------------------


def test_list_distinguishes_product_status_and_listing_status(admin: Admin) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]
    register_backpack_skus(admin, product_id)
    created = create_listing(admin, product_id, "idem-listing").json()

    listing = admin.get(f"{PRODUCTS_PATH}/{product_id}/listings")
    assert listing.status_code == 200
    payload = listing.json()
    assert "items" in payload and "next_cursor" in payload
    assert len(payload["items"]) == 1
    item = payload["items"][0]
    for field in (
        "listing_id",
        "product_id",
        "handle",
        "market",
        "channel",
        "status",
        "revision",
        "product_status",
        "variants_outdated",
    ):
        assert field in item
    assert item["listing_id"] == created["listing_id"]
    assert item["product_id"] == product_id
    # product_status 取自商品档案，status 取自刊登本身
    assert isinstance(item["product_status"], str) and item["product_status"]
    assert item["product_status"] == "DRAFT"
    assert item["status"] == "DRAFT"
    assert item["variants_outdated"] is False

    detail = admin.get(f"{LISTINGS_PATH}/{created['listing_id']}")
    assert detail.status_code == 200
    detail_body = detail.json()
    for field in (
        "listing_id",
        "product_id",
        "handle",
        "market",
        "channel",
        "status",
        "revision",
        "variants",
        "variant_check_required",
    ):
        assert field in detail_body
    assert detail_body["variant_check_required"] is False


# --- 历史快照不变与核对提示 -------------------------------------------


def test_snapshot_is_immutable_and_check_is_required_after_sku_changes(
    admin: Admin,
) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]
    register_backpack_skus(admin, product_id)
    created = create_listing(admin, product_id, "idem-listing").json()
    snapshot = created["variants"]

    extra = create_sku(
        admin,
        product_id,
        {
            "options": options_of(EXTRA_COMBINATION),
            "registration_basis": "新增实际规格",
        },
        "idem-sku-extra",
    )
    assert extra.status_code == 201, extra.text

    after = admin.get(f"{LISTINGS_PATH}/{created['listing_id']}")
    assert after.status_code == 200
    after_body = after.json()
    # 快照内容与条数完全不变
    assert len(after_body["variants"]) == len(snapshot)
    assert sorted(variant["sku_id"] for variant in after_body["variants"]) == sorted(
        variant["sku_id"] for variant in snapshot
    )
    assert after_body["variants"] == snapshot
    # 只提示核对，不自动补建或删除变体
    assert after_body["variant_check_required"] is True

    listed = admin.get(f"{PRODUCTS_PATH}/{product_id}/listings").json()
    assert listed["items"][0]["variants_outdated"] is True


def test_archiving_sku_also_requires_variant_check(admin: Admin) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]
    skus = register_backpack_skus(admin, product_id)
    created = create_listing(admin, product_id, "idem-listing").json()

    archived = admin.post(
        f"{SKUS_PATH}/{skus[0]['sku_id']}/archive",
        {"expected_revision": 1},
        "idem-archive",
    )
    assert archived.status_code == 200, archived.text

    after = admin.get(f"{LISTINGS_PATH}/{created['listing_id']}").json()
    assert after["variant_check_required"] is True
    assert len(after["variants"]) == len(created["variants"])
    listed = admin.get(f"{PRODUCTS_PATH}/{product_id}/listings").json()
    assert listed["items"][0]["variants_outdated"] is True


# --- 未知刊登与响应体字段 ---------------------------------------------


def test_unknown_listing_returns_not_found(admin: Admin) -> None:
    response = admin.get(f"{LISTINGS_PATH}/lst-missing")
    assert response.status_code == 404
    assert response.json()["code"] == "LISTING_NOT_FOUND"


def test_responses_contain_no_forbidden_keys(admin: Admin) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]
    register_backpack_skus(admin, product_id)
    created = create_listing(admin, product_id, "idem-listing").json()

    detail = admin.get(f"{LISTINGS_PATH}/{created['listing_id']}").json()
    listed = admin.get(f"{PRODUCTS_PATH}/{product_id}/listings").json()

    found = collect_keys(created) | collect_keys(detail) | collect_keys(listed)
    assert found & FORBIDDEN_KEYS == set()


def test_repeat_post_never_creates_a_second_listing(
    admin: Admin, fake_listings: FakeListings
) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]
    register_backpack_skus(admin, product_id)

    first = create_listing(admin, product_id, "idem-repeat")
    assert first.status_code == 201, first.text
    writes_before = fake_listings.write_calls

    # 同一商品再次 POST 一律返回 409：即使沿用同一个 Idempotency-Key 也不得再创建一份。
    replay = create_listing(admin, product_id, "idem-repeat")
    assert replay.status_code == 409
    assert replay.json()["code"] == "LISTING_ALREADY_EXISTS"
    assert fake_listings.write_calls == writes_before

    listed = admin.get(f"{PRODUCTS_PATH}/{product_id}/listings").json()
    assert len(listed["items"]) == 1
    assert listed["items"][0]["listing_id"] == first.json()["listing_id"]


# --- 变体美元售价（任务 27） -------------------------------------------

PRICES_PATH = "/variant-prices"
CONFIRM_PATH = "/variant-prices/confirm"
PREVIEW_PATH = "/variant-prices/preview"


def _backpack_listing(admin: Admin, idem_key: str = "idem-listing") -> dict[str, Any]:
    """建一款五规格背包并创建刊登草稿；返回刊登响应体。"""
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]
    register_backpack_skus(admin, product_id)
    created = create_listing(admin, product_id, idem_key)
    assert created.status_code == 201, created.text
    return created.json()


def _sku_ids(listing: dict[str, Any]) -> list[str]:
    return [variant["sku_id"] for variant in listing["variants"]]


def _price_path(listing_id: str, suffix: str = PRICES_PATH) -> str:
    return f"{LISTINGS_PATH}/{listing_id}{suffix}"


def save_prices(
    admin: Admin,
    listing_id: str,
    expected_revision: int,
    prices: list[dict[str, Any]],
    idem_key: str,
    currency: Any = "USD",
):
    return admin.patch(
        _price_path(listing_id),
        {
            "expected_revision": expected_revision,
            "currency": currency,
            "prices": prices,
        },
        idem_key,
    )


def confirm_prices(
    admin: Admin,
    listing_id: str,
    expected_revision: int,
    sku_ids: list[str],
    idem_key: str,
    currency: Any = "USD",
):
    return admin.post(
        _price_path(listing_id, CONFIRM_PATH),
        {
            "expected_revision": expected_revision,
            "currency": currency,
            "sku_ids": sku_ids,
        },
        idem_key,
    )


def preview_prices(
    admin: Admin,
    listing_id: str,
    body: dict[str, Any],
):
    return admin.post(_price_path(listing_id, PREVIEW_PATH), body, None)


def test_price_endpoints_require_admin_session(admin: Admin) -> None:
    listing = _backpack_listing(admin)
    listing_id = listing["listing_id"]
    anonymous = TestClient(main.app)
    anonymous.cookies.clear()
    body = {"expected_revision": 1, "currency": "USD", "prices": []}
    assert anonymous.post(_price_path(listing_id, PREVIEW_PATH), json=body).status_code == 401
    assert anonymous.patch(_price_path(listing_id), json=body).status_code == 401
    assert (
        anonymous.post(
            _price_path(listing_id, CONFIRM_PATH),
            json={"expected_revision": 1, "currency": "USD", "sku_ids": []},
        ).status_code
        == 401
    )


def test_price_writes_require_idempotency_key_and_write_guards(
    admin: Admin, fake_listings: FakeListings
) -> None:
    listing = _backpack_listing(admin)
    listing_id = listing["listing_id"]
    sku_id = _sku_ids(listing)[0]

    missing_key = admin.patch(
        _price_path(listing_id),
        {
            "expected_revision": 1,
            "currency": "USD",
            "prices": [{"sku_id": sku_id, "price": "19.99"}],
        },
        None,
    )
    assert missing_key.status_code == 400

    missing_csrf = admin.client.patch(
        _price_path(listing_id),
        json={
            "expected_revision": 1,
            "currency": "USD",
            "prices": [{"sku_id": sku_id, "price": "19.99"}],
        },
        headers={
            "Origin": ALLOWED_ORIGIN,
            main.IDEMPOTENCY_HEADER_NAME: "idem-guard",
        },
    )
    assert missing_csrf.status_code == 403

    bad_origin = admin.patch(
        _price_path(listing_id),
        {
            "expected_revision": 1,
            "currency": "USD",
            "prices": [{"sku_id": sku_id, "price": "19.99"}],
        },
        "idem-guard",
        headers={"Origin": "https://evil.example"},
    )
    assert bad_origin.status_code == 403

    # 被拒绝的写请求不得留下任何售价记录，也不得推进修订
    assert fake_listings.price_rows == {}
    assert fake_listings.price_write_calls == 0
    assert admin.get(f"{LISTINGS_PATH}/{listing_id}").json()["revision"] == 1


def test_draft_starts_without_any_price(admin: Admin) -> None:
    listing = _backpack_listing(admin)
    listing_id = listing["listing_id"]

    detail = admin.get(f"{LISTINGS_PATH}/{listing_id}").json()
    summary = detail["price_summary"]
    assert summary["rule"] == "PRICE_REQUIRED"
    assert summary["currency"] == "USD"
    assert summary["total_variants"] == len(listing["variants"])
    assert summary["confirmed_count"] == 0
    assert summary["price_complete"] is False
    assert summary["blocking_rule"] == "PRICE_REQUIRED"
    assert sorted(summary["missing_sku_ids"]) == sorted(_sku_ids(listing))
    assert sorted(summary["unpriced_sku_ids"]) == sorted(_sku_ids(listing))
    for entry in summary["variants"]:
        assert entry["price"] is None
        assert entry["price_confirmed"] is False
        assert entry["confirmed_by"] is None
        assert entry["confirmed_at"] is None


@pytest.mark.parametrize(
    ("amount", "reason"),
    [
        (None, "PRICE_REQUIRED"),
        ("", "PRICE_REQUIRED"),
        ("   ", "PRICE_REQUIRED"),
        ("0", "PRICE_NOT_POSITIVE"),
        ("0.00", "PRICE_NOT_POSITIVE"),
        ("-1", "PRICE_NOT_POSITIVE"),
        ("-0.01", "PRICE_NOT_POSITIVE"),
        ("1.234", "PRICE_TOO_MANY_DECIMALS"),
        ("9.999", "PRICE_TOO_MANY_DECIMALS"),
        ("abc", "PRICE_NOT_DECIMAL"),
        ("1e3", "PRICE_NOT_DECIMAL"),
        ("$5", "PRICE_NOT_DECIMAL"),
        ("1,234.50", "PRICE_NOT_DECIMAL"),
        ("NaN", "PRICE_NOT_DECIMAL"),
        ("Infinity", "PRICE_NOT_DECIMAL"),
        (5, "PRICE_NOT_DECIMAL"),
        (True, "PRICE_NOT_DECIMAL"),
    ],
)
def test_invalid_prices_are_rejected_without_writing(
    admin: Admin, fake_listings: FakeListings, amount: Any, reason: str
) -> None:
    listing = _backpack_listing(admin)
    listing_id = listing["listing_id"]
    sku_id = _sku_ids(listing)[0]

    response = save_prices(
        admin, listing_id, 1, [{"sku_id": sku_id, "price": amount}], f"idem-{reason}"
    )
    assert response.status_code == 422, response.text
    body = response.json()
    # 空值按 PRICE_REQUIRED 阻断；其余按非法价格拒绝。
    expected_code = "PRICE_REQUIRED" if reason == "PRICE_REQUIRED" else "INVALID_PRICE"
    assert body["code"] == expected_code
    assert body["field_errors"] == [{"sku_id": sku_id, "reason": reason}]
    # 非法价格不写入任何记录，也不推进修订
    assert fake_listings.price_rows == {}
    assert fake_listings.price_write_calls == 0
    detail = admin.get(f"{LISTINGS_PATH}/{listing_id}").json()
    assert detail["revision"] == 1
    assert detail["price_summary"]["price_complete"] is False


def test_valid_price_is_normalized_to_two_decimals(admin: Admin) -> None:
    listing = _backpack_listing(admin)
    listing_id = listing["listing_id"]
    sku_id = _sku_ids(listing)[0]

    response = save_prices(
        admin, listing_id, 1, [{"sku_id": sku_id, "price": " 19.9 "}], "idem-save"
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["saved_sku_ids"] == [sku_id]
    assert body["revision"] == 2
    entries = {entry["sku_id"]: entry for entry in body["price_summary"]["variants"]}
    assert entries[sku_id]["price"] == "19.90"
    assert entries[sku_id]["currency"] == "USD"
    # 保存金额不等于确认：金额已写入，但确认决定仍为空。
    assert entries[sku_id]["price_confirmed"] is False
    assert entries[sku_id]["confirmed_by"] is None
    assert entries[sku_id]["confirmed_at"] is None
    # 未选变体保持缺价
    assert sorted(body["price_summary"]["unpriced_sku_ids"]) == sorted(
        other for other in _sku_ids(listing) if other != sku_id
    )


def test_currency_must_be_explicitly_usd(admin: Admin) -> None:
    listing = _backpack_listing(admin)
    listing_id = listing["listing_id"]
    sku_id = _sku_ids(listing)[0]

    for index, currency in enumerate(["CNY", "EUR", "", None, "us dollars"], start=1):
        response = save_prices(
            admin,
            listing_id,
            1,
            [{"sku_id": sku_id, "price": "19.99"}],
            f"idem-currency-{index}",
            currency=currency,
        )
        assert response.status_code == 422, response.text
        body = response.json()
        assert body["code"] == "INVALID_CURRENCY"
        assert body["field_errors"] == [
            {"sku_id": None, "reason": "CURRENCY_NOT_USD"}
        ]

    # 小写 usd 归一为 USD
    ok = save_prices(
        admin,
        listing_id,
        1,
        [{"sku_id": sku_id, "price": "19.99"}],
        "idem-currency-usd",
        currency="usd",
    )
    assert ok.status_code == 200, ok.text


def test_unknown_and_duplicate_variants_are_rejected(admin: Admin) -> None:
    listing = _backpack_listing(admin)
    listing_id = listing["listing_id"]
    sku_id = _sku_ids(listing)[0]

    unknown = save_prices(
        admin, listing_id, 1, [{"sku_id": "sku-9999", "price": "1.00"}], "idem-unknown"
    )
    assert unknown.status_code == 422
    assert unknown.json()["code"] == "UNKNOWN_VARIANT"
    assert unknown.json()["field_errors"] == [
        {"sku_id": "sku-9999", "reason": "UNKNOWN_VARIANT"}
    ]

    duplicate = save_prices(
        admin,
        listing_id,
        1,
        [{"sku_id": sku_id, "price": "1.00"}, {"sku_id": sku_id, "price": "2.00"}],
        "idem-duplicate",
    )
    assert duplicate.status_code == 422
    assert duplicate.json()["code"] == "DUPLICATE_VARIANT"
    assert duplicate.json()["field_errors"] == [
        {"sku_id": sku_id, "reason": "DUPLICATE_VARIANT"}
    ]


def test_empty_selection_is_rejected(admin: Admin) -> None:
    listing = _backpack_listing(admin)
    listing_id = listing["listing_id"]

    empty_save = save_prices(admin, listing_id, 1, [], "idem-empty-save")
    assert empty_save.status_code == 422
    assert empty_save.json()["code"] == "EMPTY_SELECTION"

    empty_confirm = confirm_prices(admin, listing_id, 1, [], "idem-empty-confirm")
    assert empty_confirm.status_code == 422
    assert empty_confirm.json()["code"] == "EMPTY_SELECTION"


def test_batch_preview_shows_targets_counts_old_and_new_values(admin: Admin) -> None:
    listing = _backpack_listing(admin)
    listing_id = listing["listing_id"]
    sku_ids = _sku_ids(listing)
    selected = sku_ids[:3]

    # 先给其中一条存一个旧值
    first = save_prices(
        admin,
        listing_id,
        1,
        [{"sku_id": selected[0], "price": "10.00"}],
        "idem-seed",
    )
    assert first.status_code == 200, first.text
    revision = first.json()["revision"]

    preview = preview_prices(
        admin,
        listing_id,
        {
            "mode": "save",
            "expected_revision": revision,
            "currency": "USD",
            "prices": [
                {"sku_id": selected[0], "price": "12.50"},
                {"sku_id": selected[1], "price": "12.50"},
                {"sku_id": selected[2], "price": "9.90"},
            ],
        },
    )
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["mode"] == "save"
    assert body["currency"] == "USD"
    assert body["target_count"] == 3
    assert body["changed_count"] == 3
    assert body["stale"] is False
    targets = {target["sku_id"]: target for target in body["targets"]}
    assert targets[selected[0]]["old_price"] == "10.00"
    assert targets[selected[0]]["new_price"] == "12.50"
    assert targets[selected[0]]["changed"] is True
    assert targets[selected[1]]["old_price"] is None
    assert targets[selected[1]]["new_price"] == "12.50"
    # 未选变体列在 untouched 里，且不被写入
    assert sorted(body["untouched_sku_ids"]) == sorted(sku_ids[3:])
    # 预览是只读的：不推进修订，不写入任何记录
    assert admin.get(f"{LISTINGS_PATH}/{listing_id}").json()["revision"] == revision


def test_batch_save_does_not_touch_unselected_variants(
    admin: Admin, fake_listings: FakeListings
) -> None:
    listing = _backpack_listing(admin)
    listing_id = listing["listing_id"]
    sku_ids = _sku_ids(listing)
    selected = sku_ids[:2]
    untouched = sku_ids[2:]

    response = save_prices(
        admin,
        listing_id,
        1,
        [{"sku_id": sku_id, "price": "15.00"} for sku_id in selected],
        "idem-batch",
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert sorted(body["saved_sku_ids"]) == sorted(selected)

    stored = {row.sku_id for row in fake_listings.price_rows.values()}
    assert stored == set(selected)
    detail = admin.get(f"{LISTINGS_PATH}/{listing_id}").json()
    entries = {entry["sku_id"]: entry for entry in detail["price_summary"]["variants"]}
    for sku_id in selected:
        assert entries[sku_id]["price"] == "15.00"
    for sku_id in untouched:
        assert entries[sku_id]["price"] is None
        assert entries[sku_id]["price_confirmed"] is False


def test_confirm_requires_a_saved_amount(admin: Admin) -> None:
    listing = _backpack_listing(admin)
    listing_id = listing["listing_id"]
    sku_id = _sku_ids(listing)[0]

    response = confirm_prices(admin, listing_id, 1, [sku_id], "idem-confirm-unsaved")
    assert response.status_code == 422, response.text
    body = response.json()
    assert body["code"] == "PRICE_REQUIRED"
    assert body["field_errors"] == [{"sku_id": sku_id, "reason": "PRICE_NOT_SAVED"}]


def test_confirm_records_actor_time_and_version(admin: Admin) -> None:
    listing = _backpack_listing(admin)
    listing_id = listing["listing_id"]
    sku_id = _sku_ids(listing)[0]

    saved = save_prices(
        admin, listing_id, 1, [{"sku_id": sku_id, "price": "19.99"}], "idem-save"
    )
    assert saved.status_code == 200, saved.text

    confirmed = confirm_prices(admin, listing_id, 2, [sku_id], "idem-confirm")
    assert confirmed.status_code == 200, confirmed.text
    body = confirmed.json()
    assert body["confirmed_sku_ids"] == [sku_id]
    assert body["revision"] == 3
    entry = next(
        item
        for item in body["price_summary"]["variants"]
        if item["sku_id"] == sku_id
    )
    assert entry["price"] == "19.99"
    assert entry["price_confirmed"] is True
    assert entry["confirmed_by"] == ADMIN_USERNAME
    assert isinstance(entry["confirmed_at"], str) and entry["confirmed_at"]
    # 确认绑定写入时的刊登版本
    assert entry["confirmed_revision"] == 3


def test_four_of_five_confirmed_leaves_listing_missing_price(admin: Admin) -> None:
    listing = _backpack_listing(admin)
    listing_id = listing["listing_id"]
    sku_ids = _sku_ids(listing)
    four = sku_ids[:4]
    leftover = sku_ids[4]

    saved = save_prices(
        admin,
        listing_id,
        1,
        [{"sku_id": sku_id, "price": "20.00"} for sku_id in four],
        "idem-save-four",
    )
    assert saved.status_code == 200, saved.text
    confirmed = confirm_prices(admin, listing_id, 2, four, "idem-confirm-four")
    assert confirmed.status_code == 200, confirmed.text

    detail = admin.get(f"{LISTINGS_PATH}/{listing_id}").json()
    summary = detail["price_summary"]
    assert summary["total_variants"] == 5
    assert summary["confirmed_count"] == 4
    assert summary["price_complete"] is False
    assert summary["blocking_rule"] == "PRICE_REQUIRED"
    # 列表直接指出整款缺价的具体 SKU
    assert summary["missing_sku_ids"] == [leftover]
    assert summary["unpriced_sku_ids"] == [leftover]

    listed = admin.get(f"{PRODUCTS_PATH}/{detail['product_id']}/listings").json()
    item_summary = listed["items"][0]["price_summary"]
    assert item_summary["price_complete"] is False
    assert item_summary["missing_sku_ids"] == [leftover]

    # 补齐第五条后该问题解除
    filled = save_prices(
        admin,
        listing_id,
        detail["revision"],
        [{"sku_id": leftover, "price": "21.50"}],
        "idem-save-fifth",
    )
    assert filled.status_code == 200, filled.text
    confirmed_fifth = confirm_prices(
        admin, listing_id, filled.json()["revision"], [leftover], "idem-confirm-fifth"
    )
    assert confirmed_fifth.status_code == 200, confirmed_fifth.text

    resolved = admin.get(f"{LISTINGS_PATH}/{listing_id}").json()["price_summary"]
    assert resolved["confirmed_count"] == 5
    assert resolved["price_complete"] is True
    assert resolved["blocking_rule"] is None
    assert resolved["missing_sku_ids"] == []
    assert resolved["unpriced_sku_ids"] == []
    assert resolved["unconfirmed_sku_ids"] == []


def test_changing_a_confirmed_amount_requires_reconfirmation(admin: Admin) -> None:
    listing = _backpack_listing(admin)
    listing_id = listing["listing_id"]
    sku_id = _sku_ids(listing)[0]

    saved = save_prices(
        admin, listing_id, 1, [{"sku_id": sku_id, "price": "19.99"}], "idem-save"
    )
    assert saved.status_code == 200
    confirmed = confirm_prices(admin, listing_id, 2, [sku_id], "idem-confirm")
    assert confirmed.status_code == 200
    revision = confirmed.json()["revision"]

    # 批量预览必须提示该变体需要重新确认
    preview = preview_prices(
        admin,
        listing_id,
        {
            "mode": "save",
            "expected_revision": revision,
            "currency": "USD",
            "prices": [{"sku_id": sku_id, "price": "24.00"}],
        },
    )
    assert preview.status_code == 200, preview.text
    preview_body = preview.json()
    assert preview_body["targets"][0]["old_price"] == "19.99"
    assert preview_body["targets"][0]["new_price"] == "24.00"
    assert preview_body["targets"][0]["requires_reconfirm"] is True
    assert preview_body["requires_reconfirm_sku_ids"] == [sku_id]

    changed = save_prices(
        admin, listing_id, revision, [{"sku_id": sku_id, "price": "24.00"}], "idem-change"
    )
    assert changed.status_code == 200, changed.text
    entry = next(
        item
        for item in changed.json()["price_summary"]["variants"]
        if item["sku_id"] == sku_id
    )
    # 金额变更后原确认立即失效：必须重新确认
    assert entry["price"] == "24.00"
    assert entry["price_confirmed"] is False
    assert entry["confirmed_by"] is None
    assert entry["confirmed_at"] is None
    assert entry["confirmed_revision"] is None
    summary = changed.json()["price_summary"]
    assert summary["unconfirmed_sku_ids"] == [sku_id]
    assert summary["price_complete"] is False


def test_saving_the_same_amount_keeps_the_confirmation(admin: Admin) -> None:
    listing = _backpack_listing(admin)
    listing_id = listing["listing_id"]
    sku_id = _sku_ids(listing)[0]

    save_prices(admin, listing_id, 1, [{"sku_id": sku_id, "price": "19.99"}], "idem-save")
    confirmed = confirm_prices(admin, listing_id, 2, [sku_id], "idem-confirm")
    revision = confirmed.json()["revision"]

    # 同金额再次保存：不构成变更，确认决定保留
    again = save_prices(
        admin, listing_id, revision, [{"sku_id": sku_id, "price": "19.99"}], "idem-again"
    )
    assert again.status_code == 200, again.text
    body = again.json()
    assert body["saved_sku_ids"] == []
    entry = next(
        item for item in body["price_summary"]["variants"] if item["sku_id"] == sku_id
    )
    assert entry["price_confirmed"] is True
    assert entry["confirmed_by"] == ADMIN_USERNAME


def test_stale_revision_write_conflicts(admin: Admin, fake_listings: FakeListings) -> None:
    listing = _backpack_listing(admin)
    listing_id = listing["listing_id"]
    sku_ids = _sku_ids(listing)

    first = save_prices(
        admin,
        listing_id,
        1,
        [{"sku_id": sku_ids[0], "price": "10.00"}],
        "idem-first",
    )
    assert first.status_code == 200, first.text
    writes_before = fake_listings.price_write_calls

    # 用过期版本提交：必须冲突，且不写入任何记录
    stale = save_prices(
        admin,
        listing_id,
        1,
        [{"sku_id": sku_ids[1], "price": "11.00"}],
        "idem-stale",
    )
    assert stale.status_code == 409, stale.text
    body = stale.json()
    assert body["code"] == "REVISION_CONFLICT"
    assert body["expected_revision"] == 1
    assert body["current_revision"] == 2
    assert body["retryable"] is False
    assert fake_listings.price_write_calls == writes_before
    assert {row.sku_id for row in fake_listings.price_rows.values()} == {sku_ids[0]}

    stale_confirm = confirm_prices(admin, listing_id, 1, [sku_ids[0]], "idem-stale-confirm")
    assert stale_confirm.status_code == 409
    assert stale_confirm.json()["code"] == "REVISION_CONFLICT"


def test_same_key_replay_does_not_confirm_twice(
    admin: Admin, fake_listings: FakeListings
) -> None:
    listing = _backpack_listing(admin)
    listing_id = listing["listing_id"]
    sku_id = _sku_ids(listing)[0]

    save_prices(admin, listing_id, 1, [{"sku_id": sku_id, "price": "19.99"}], "idem-save")

    first = confirm_prices(admin, listing_id, 2, [sku_id], "idem-confirm-once")
    assert first.status_code == 200, first.text
    writes_before = fake_listings.price_write_calls
    revision_after = first.json()["revision"]

    # 同键同体重放：返回原结果，不重复确认，也不推进修订
    replay = confirm_prices(admin, listing_id, 2, [sku_id], "idem-confirm-once")
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    assert fake_listings.price_write_calls == writes_before
    assert admin.get(f"{LISTINGS_PATH}/{listing_id}").json()["revision"] == revision_after

    # 同键异体：幂等冲突
    conflict = confirm_prices(
        admin, listing_id, 2, [sku_id, _sku_ids(listing)[1]], "idem-confirm-once"
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"


def test_same_key_replay_does_not_save_twice(
    admin: Admin, fake_listings: FakeListings
) -> None:
    listing = _backpack_listing(admin)
    listing_id = listing["listing_id"]
    sku_id = _sku_ids(listing)[0]

    first = save_prices(
        admin, listing_id, 1, [{"sku_id": sku_id, "price": "19.99"}], "idem-save-once"
    )
    assert first.status_code == 200, first.text
    writes_before = fake_listings.price_write_calls

    replay = save_prices(
        admin, listing_id, 1, [{"sku_id": sku_id, "price": "19.99"}], "idem-save-once"
    )
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    assert fake_listings.price_write_calls == writes_before


def test_supply_change_never_silently_changes_price(
    admin: Admin,
    fake_listings: FakeListings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """供货修订不得静默改价：金额与确认决定原样保留。"""
    listing = _backpack_listing(admin)
    listing_id = listing["listing_id"]
    sku_id = _sku_ids(listing)[0]

    save_prices(admin, listing_id, 1, [{"sku_id": sku_id, "price": "19.99"}], "idem-save")
    confirmed = confirm_prices(admin, listing_id, 2, [sku_id], "idem-confirm")
    assert confirmed.status_code == 200, confirmed.text
    before = admin.get(f"{LISTINGS_PATH}/{listing_id}").json()
    writes_before = fake_listings.price_write_calls

    fake_supplier_links = FakeSupplierLinks()
    monkeypatch.setattr(main, "supplier_links", fake_supplier_links)

    # 追加一条人民币采购价修订（与刊登售价无关的供货变更）
    offer = admin.post(
        "/api/v1/supplier-skus/ssk-0001/offer-revisions",
        {
            "price": "88.00",
            "currency": "CNY",
            "stock": 10,
            "expected_revision": 1,
        },
        "idem-offer",
    )
    assert offer.status_code == 201, offer.text
    assert fake_supplier_links.revisions == 1

    after = admin.get(f"{LISTINGS_PATH}/{listing_id}").json()
    assert after["price_summary"] == before["price_summary"]
    assert after["revision"] == before["revision"]
    entry = next(
        item
        for item in after["price_summary"]["variants"]
        if item["sku_id"] == sku_id
    )
    assert entry["price"] == "19.99"
    assert entry["price_confirmed"] is True
    assert entry["confirmed_by"] == ADMIN_USERNAME
    assert fake_listings.price_write_calls == writes_before


def test_price_responses_contain_no_forbidden_keys(admin: Admin) -> None:
    listing = _backpack_listing(admin)
    listing_id = listing["listing_id"]
    sku_id = _sku_ids(listing)[0]

    saved = save_prices(
        admin, listing_id, 1, [{"sku_id": sku_id, "price": "19.99"}], "idem-save"
    ).json()
    confirmed = confirm_prices(
        admin, listing_id, 2, [sku_id], "idem-confirm"
    ).json()
    detail = admin.get(f"{LISTINGS_PATH}/{listing_id}").json()
    listed = admin.get(f"{PRODUCTS_PATH}/{detail['product_id']}/listings").json()

    found = (
        collect_keys(saved)
        | collect_keys(confirmed)
        | collect_keys(detail)
        | collect_keys(listed)
    )
    assert found & FORBIDDEN_KEYS == set()


def test_unknown_listing_price_write_returns_not_found(admin: Admin) -> None:
    response = save_prices(
        admin, "lst-missing", 1, [{"sku_id": "sku-0001", "price": "1.00"}], "idem-404"
    )
    assert response.status_code == 404
    assert response.json()["code"] == "LISTING_NOT_FOUND"

    confirm = confirm_prices(admin, "lst-missing", 1, ["sku-0001"], "idem-404-confirm")
    assert confirm.status_code == 404
    assert confirm.json()["code"] == "LISTING_NOT_FOUND"
