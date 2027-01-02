"""货源关联与供货修订契约测试（不需要 Docker）。

用内存替身替换会话、工作台幂等、供应商、商品与货源存储，逐条断言任务 08 的接口契约：
两供应商同货号互不合并、同供应商货号唯一、外码重复与组合冲突阻断、
人民币采购价与库存变化的历史、过期修订、三种库存含义、幂等重放与范围隔离。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

import app.main as main
import app.products as products_module
import app.supplier_links as links_module
import app.suppliers as suppliers_module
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
SUPPLIERS_PATH = "/api/v1/suppliers"
SUPPLIER_PRODUCTS_PATH = "/api/v1/supplier-products"
SUPPLIER_SKUS_PATH = "/api/v1/supplier-skus"
OTHER_SCOPE_ID = "scope-other"


class FakeSessionStore:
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


class FakeSuppliers:
    SupplierStoreError = suppliers_module.SupplierStoreError
    MAX_NAME_LENGTH = suppliers_module.MAX_NAME_LENGTH
    MAX_DESCRIPTION_LENGTH = suppliers_module.MAX_DESCRIPTION_LENGTH

    def __init__(self) -> None:
        self.rows: dict[str, suppliers_module.SupplierRecord] = {}
        self._counter = 0

    def create_supplier(
        self, scope_id: str, name: str, description: str | None = None
    ) -> suppliers_module.SupplierRecord:
        self._counter += 1
        supplier_id = f"sup-{self._counter:04d}"
        now = datetime.now(timezone.utc) + timedelta(microseconds=self._counter)
        record = suppliers_module.SupplierRecord(
            supplier_id=supplier_id,
            scope_id=scope_id,
            name=name,
            description=description,
            status=suppliers_module.ACTIVE_STATUS,
            revision=1,
            created_at=now,
            updated_at=now,
        )
        self.rows[supplier_id] = record
        return record

    def get_supplier(
        self, scope_id: str, supplier_id: str
    ) -> suppliers_module.SupplierRecord | None:
        record = self.rows.get((supplier_id or "").strip())
        if record is None or record.scope_id != scope_id:
            return None
        return record


class FakeProducts:
    ProductStoreError = products_module.ProductStoreError
    MAX_NAME_LENGTH = products_module.MAX_NAME_LENGTH
    MAX_INTERNAL_CODE_LENGTH = products_module.MAX_INTERNAL_CODE_LENGTH
    DEFAULT_LIMIT = products_module.DEFAULT_LIMIT
    MAX_LIMIT = products_module.MAX_LIMIT

    def __init__(self) -> None:
        self.rows: dict[str, products_module.ProductRecord] = {}
        self._counter = 0

    def create_product(
        self, scope_id: str, name: str, internal_code: str
    ) -> products_module.ProductRecord:
        self._counter += 1
        product_id = f"prd-{self._counter:04d}"
        now = datetime.now(timezone.utc) + timedelta(microseconds=self._counter)
        record = products_module.ProductRecord(
            product_id=product_id,
            scope_id=scope_id,
            internal_code=internal_code,
            name=name,
            archive_status=products_module.DRAFT_STATUS,
            revision=1,
            created_at=now,
            updated_at=now,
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


class FakeSupplierLinks:
    """内存货源存储；纯函数规范化直接复用 app.supplier_links 的真实实现。"""

    SupplierLinksStoreError = links_module.SupplierLinksStoreError
    InvalidCursorError = links_module.InvalidCursorError
    InvalidSourceOptionsError = links_module.InvalidSourceOptionsError
    InvalidPriceError = links_module.InvalidPriceError
    InvalidStockError = links_module.InvalidStockError
    DuplicateSupplierProductNoError = links_module.DuplicateSupplierProductNoError
    DuplicateSupplierSkuCodeError = links_module.DuplicateSupplierSkuCodeError
    SkuIdentityConflictError = links_module.SkuIdentityConflictError
    RevisionConflictError = links_module.RevisionConflictError

    DEFAULT_LIMIT = links_module.DEFAULT_LIMIT
    MAX_LIMIT = links_module.MAX_LIMIT
    MAX_SUPPLIER_PRODUCT_NO_LENGTH = links_module.MAX_SUPPLIER_PRODUCT_NO_LENGTH
    CURRENCY_CNY = links_module.CURRENCY_CNY
    normalize_price = staticmethod(links_module.normalize_price)
    normalize_stock = staticmethod(links_module.normalize_stock)

    def __init__(self) -> None:
        self.products: dict[str, links_module.SupplierProductRecord] = {}
        self.skus: dict[str, links_module.SupplierSkuRecord] = {}
        self.revisions: dict[str, list[links_module.OfferRevisionRecord]] = {}
        self._counter = 0

    def _next_time(self) -> datetime:
        self._counter += 1
        return datetime.now(timezone.utc) + timedelta(microseconds=self._counter)

    def create_supplier_product(
        self,
        scope_id: str,
        supplier_id: str,
        product_id: str,
        supplier_product_no: str,
    ) -> links_module.SupplierProductRecord:
        for existing in self.products.values():
            if existing.supplier_id == supplier_id and (
                existing.supplier_product_no == supplier_product_no
            ):
                raise self.DuplicateSupplierProductNoError("duplicate supplier product no")
        now = self._next_time()
        record = links_module.SupplierProductRecord(
            supplier_product_id=f"sp-{self._counter:04d}",
            scope_id=scope_id,
            supplier_id=supplier_id,
            product_id=product_id,
            supplier_product_no=supplier_product_no,
            revision=1,
            created_at=now,
            updated_at=now,
        )
        self.products[record.supplier_product_id] = record
        return record

    def get_supplier_product(
        self, scope_id: str, supplier_product_id: str
    ) -> links_module.SupplierProductRecord | None:
        record = self.products.get((supplier_product_id or "").strip())
        if record is None or record.scope_id != scope_id:
            return None
        return record

    def list_supplier_products(
        self,
        scope_id: str,
        supplier_id: str | None = None,
        product_id: str | None = None,
        cursor: str | None = None,
        limit: int = links_module.DEFAULT_LIMIT,
    ) -> tuple[list[links_module.SupplierProductRecord], str | None]:
        items = [item for item in self.products.values() if item.scope_id == scope_id]
        if supplier_id:
            items = [item for item in items if item.supplier_id == supplier_id]
        if product_id:
            items = [item for item in items if item.product_id == product_id]
        items.sort(key=lambda item: (item.created_at, item.supplier_product_id))
        if cursor:
            data = links_module._decode_cursor(cursor)
            point = (
                datetime.fromisoformat(str(data["created_at"])),
                str(data["supplier_product_id"]),
            )
            items = [
                item
                for item in items
                if (item.created_at, item.supplier_product_id) > point
            ]
        page = items[:limit]
        next_cursor = (
            links_module.encode_product_cursor(page[-1]) if len(items) > limit and page else None
        )
        return page, next_cursor

    def create_supplier_sku(
        self,
        scope_id: str,
        supplier_product_id: str,
        external_code: Any,
        source_options: Any,
    ) -> links_module.SupplierSkuRecord:
        normalized = links_module.normalize_source_options(source_options)
        key = links_module.source_options_key(normalized)
        if external_code == "":
            external_code = None
        for existing in self.skus.values():
            if existing.supplier_product_id != supplier_product_id:
                continue
            if external_code and existing.external_code == external_code:
                raise self.DuplicateSupplierSkuCodeError("duplicate external code")
            if links_module.source_options_key(existing.source_options) == key:
                raise self.SkuIdentityConflictError("duplicate option combination")
        now = self._next_time()
        record = links_module.SupplierSkuRecord(
            supplier_sku_id=f"ssku-{self._counter:04d}",
            scope_id=scope_id,
            supplier_product_id=supplier_product_id,
            external_code=external_code,
            source_options=tuple(dict(option) for option in source_options),
            manual_verification_required=external_code is None,
            revision=1,
            created_at=now,
            updated_at=now,
        )
        self.skus[record.supplier_sku_id] = record
        self.revisions[record.supplier_sku_id] = []
        return record

    def get_supplier_sku(
        self, scope_id: str, supplier_sku_id: str
    ) -> links_module.SupplierSkuRecord | None:
        record = self.skus.get((supplier_sku_id or "").strip())
        if record is None or record.scope_id != scope_id:
            return None
        return record

    def list_supplier_skus(
        self,
        scope_id: str,
        supplier_product_id: str,
        cursor: str | None = None,
        limit: int = links_module.DEFAULT_LIMIT,
    ) -> tuple[list[links_module.SupplierSkuRecord], str | None]:
        items = [
            item
            for item in self.skus.values()
            if item.scope_id == scope_id
            and item.supplier_product_id == supplier_product_id
        ]
        items.sort(key=lambda item: (item.created_at, item.supplier_sku_id))
        if cursor:
            data = links_module._decode_cursor(cursor)
            point = (
                datetime.fromisoformat(str(data["created_at"])),
                str(data["supplier_sku_id"]),
            )
            items = [item for item in items if (item.created_at, item.supplier_sku_id) > point]
        page = items[:limit]
        next_cursor = (
            links_module.encode_sku_cursor(page[-1]) if len(items) > limit and page else None
        )
        return page, next_cursor

    def create_offer_revision(
        self,
        scope_id: str,
        supplier_sku_id: str,
        price: str,
        currency: str,
        stock: int | None,
        expected_revision: int,
    ) -> links_module.OfferRevisionRecord | None:
        sku = self.get_supplier_sku(scope_id, supplier_sku_id)
        if sku is None:
            return None
        if sku.revision != int(expected_revision):
            raise self.RevisionConflictError(sku.revision)
        now = self._next_time()
        self.skus[sku.supplier_sku_id] = replace(
            sku, revision=sku.revision + 1, updated_at=now
        )
        record = links_module.OfferRevisionRecord(
            offer_revision_id=f"ofr-{self._counter:04d}",
            scope_id=scope_id,
            supplier_sku_id=sku.supplier_sku_id,
            revision=sku.revision + 1,
            price=price,
            currency=currency,
            stock=stock,
            created_at=now,
        )
        self.revisions[sku.supplier_sku_id].append(record)
        return record

    def list_offer_revisions(
        self,
        scope_id: str,
        supplier_sku_id: str,
        cursor: str | None = None,
        limit: int = links_module.DEFAULT_LIMIT,
    ) -> tuple[list[links_module.OfferRevisionRecord], str | None]:
        sku = self.get_supplier_sku(scope_id, supplier_sku_id)
        if sku is None:
            return [], None
        items = sorted(self.revisions.get(sku.supplier_sku_id, []), key=lambda r: r.revision)
        if cursor:
            data = links_module._decode_cursor(cursor)
            items = [r for r in items if r.revision > int(data["revision"])]
        page = items[:limit]
        next_cursor = (
            links_module.encode_revision_cursor(page[-1])
            if len(items) > limit and page
            else None
        )
        return page, next_cursor


class Admin:
    def __init__(self, client: TestClient, csrf_token: str) -> None:
        self.client = client
        self.csrf_token = csrf_token
        self._seq = 0

    def _headers(self, idem_key: str | None = None, **extra: str) -> dict[str, str]:
        headers = {
            "origin": ALLOWED_ORIGIN,
            "X-CSRF-Token": self.csrf_token,
        }
        if idem_key is not None:
            headers["Idempotency-Key"] = idem_key
        headers.update(extra)
        return headers

    def next_key(self) -> str:
        self._seq += 1
        return f"idem-supplier-links-{self._seq}"

    def post(self, path: str, body: dict[str, Any], *, idem_key: str | None = None):
        return self.client.post(
            path, json=body, headers=self._headers(idem_key or self.next_key())
        )

    def get(self, path: str, *, params: dict[str, Any] | None = None):
        return self.client.get(path, params=params, headers={"origin": ALLOWED_ORIGIN})


@pytest.fixture()
def fake_workspace(monkeypatch: pytest.MonkeyPatch) -> FakeWorkspace:
    fake = FakeWorkspace()
    monkeypatch.setattr(main, "workspace", fake)
    return fake


@pytest.fixture()
def fake_suppliers(monkeypatch: pytest.MonkeyPatch) -> FakeSuppliers:
    fake = FakeSuppliers()
    monkeypatch.setattr(main, "suppliers", fake)
    return fake


@pytest.fixture()
def fake_products(monkeypatch: pytest.MonkeyPatch) -> FakeProducts:
    fake = FakeProducts()
    monkeypatch.setattr(main, "products", fake)
    return fake


@pytest.fixture()
def fake_links(monkeypatch: pytest.MonkeyPatch) -> FakeSupplierLinks:
    fake = FakeSupplierLinks()
    monkeypatch.setattr(main, "supplier_links", fake)
    return fake


@pytest.fixture()
def admin(
    monkeypatch: pytest.MonkeyPatch,
    fake_workspace: FakeWorkspace,
    fake_suppliers: FakeSuppliers,
    fake_products: FakeProducts,
    fake_links: FakeSupplierLinks,
) -> Admin:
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
    csrf_token = login.json()["csrf_token"]
    return Admin(client, csrf_token)


def _seed(admin: Admin):
    supplier_a = fake_suppliers_module_create(admin, "供应商 A")
    supplier_b = fake_suppliers_module_create(admin, "供应商 B")
    product_a = admin.post(
        "/api/v1/products", {"name": "背包 A", "internal_code": "BP-A"}
    ).json()
    product_b = admin.post(
        "/api/v1/products", {"name": "背包 B", "internal_code": "BP-B"}
    ).json()
    return supplier_a, supplier_b, product_a, product_b


def fake_suppliers_module_create(admin: Admin, name: str) -> dict[str, Any]:
    response = admin.post(SUPPLIERS_PATH, {"name": name})
    assert response.status_code == 201
    return response.json()


def test_two_suppliers_same_product_no_and_offer_history(
    admin: Admin,
    fake_products: FakeProducts,
    fake_links: FakeSupplierLinks,
) -> None:
    """两供应商同货号隔离；38→42 元、100→80 件变化保留历史且不改内部商品。"""
    supplier_a, supplier_b, product_a, product_b = _seed(admin)
    body = {"supplier_product_no": "BG-2026-001"}

    first = admin.post(
        f"{SUPPLIERS_PATH}/{supplier_a['supplier_id']}/supplier-products",
        {**body, "product_id": product_a["product_id"]},
    )
    second = admin.post(
        f"{SUPPLIERS_PATH}/{supplier_b['supplier_id']}/supplier-products",
        {**body, "product_id": product_b["product_id"]},
    )
    assert first.status_code == 201
    assert second.status_code == 201
    sp_a, sp_b = first.json(), second.json()
    assert sp_a["supplier_product_id"] != sp_b["supplier_product_id"]
    assert sp_a["supplier_product_id"]
    assert sp_a["supplier_product_no"] == sp_b["supplier_product_no"] == "BG-2026-001"
    assert sp_a["revision"] == sp_b["revision"] == 1
    assert sp_a["created_at"] and sp_b["created_at"]

    sku_a = admin.post(
        f"{SUPPLIER_PRODUCTS_PATH}/{sp_a['supplier_product_id']}/skus",
        {
            "external_code": "BG-BLK-L",
            "source_options": [{"name": "Color", "value": "Black"}, {"name": "Size", "value": "L"}],
        },
    )
    sku_b = admin.post(
        f"{SUPPLIER_PRODUCTS_PATH}/{sp_b['supplier_product_id']}/skus",
        {
            "external_code": "BG-BLK-L",
            "source_options": [{"name": "Color", "value": "Black"}, {"name": "Size", "value": "L"}],
        },
    )
    assert sku_a.status_code == 201
    assert sku_b.status_code == 201
    s_a, s_b = sku_a.json(), sku_b.json()
    assert s_a["supplier_sku_id"] != s_b["supplier_sku_id"]
    assert s_a["manual_verification_required"] is False

    products_before = admin.get("/api/v1/products").json()["items"]
    internal_skus_before = admin.get(
        f"/api/v1/products/{product_a['product_id']}/skus"
    ).json()["items"]

    r1 = admin.post(
        f"{SUPPLIER_SKUS_PATH}/{s_a['supplier_sku_id']}/offer-revisions",
        {"price": "38.00", "currency": "CNY", "stock": 100, "expected_revision": 1},
    )
    assert r1.status_code == 201
    assert r1.json()["revision"] == 2
    assert r1.json()["price"] == "38.00"
    assert isinstance(r1.json()["price"], str)
    assert r1.json()["currency"] == "CNY"
    assert r1.json()["stock"] == 100

    r2 = admin.post(
        f"{SUPPLIER_SKUS_PATH}/{s_a['supplier_sku_id']}/offer-revisions",
        {"price": "42.00", "currency": "CNY", "stock": 80, "expected_revision": 2},
    )
    assert r2.status_code == 201
    assert r2.json()["revision"] == 3
    assert r2.json()["stock"] == 80

    history = admin.get(
        f"{SUPPLIER_SKUS_PATH}/{s_a['supplier_sku_id']}/offer-revisions"
    ).json()
    assert [item["revision"] for item in history["items"]] == [2, 3]
    assert [item["price"] for item in history["items"]] == ["38.00", "42.00"]
    assert [item["stock"] for item in history["items"]] == [100, 80]

    # 另一供应商同货号、同外码的规格没有任何修订，不能被写入或伪造
    other_history = admin.get(
        f"{SUPPLIER_SKUS_PATH}/{s_b['supplier_sku_id']}/offer-revisions"
    ).json()
    assert other_history == {"items": [], "next_cursor": None}

    assert admin.get(f"{SUPPLIER_PRODUCTS_PATH}?supplier_id={supplier_a['supplier_id']}").json()["items"] == [sp_a]
    assert admin.get(f"{SUPPLIER_PRODUCTS_PATH}?product_id={product_b['product_id']}").json()["items"] == [sp_b]
    assert admin.get("/api/v1/products").json()["items"] == products_before
    assert admin.get(f"/api/v1/products/{product_a['product_id']}/skus").json()["items"] == internal_skus_before


def test_duplicate_product_no_and_conflicts(admin: Admin) -> None:
    supplier_a, supplier_b, product_a, product_b = _seed(admin)
    create = f"{SUPPLIERS_PATH}/{supplier_a['supplier_id']}/supplier-products"
    first = admin.post(create, {"supplier_product_no": "BG-001", "product_id": product_a["product_id"]})
    assert first.status_code == 201
    duplicate = admin.post(create, {"supplier_product_no": "BG-001", "product_id": product_b["product_id"]})
    assert duplicate.status_code == 409
    assert duplicate.json()["code"] == "DUPLICATE_SUPPLIER_PRODUCT_NO"
    assert len(admin.get(SUPPLIER_PRODUCTS_PATH).json()["items"]) == 1

    sp_id = first.json()["supplier_product_id"]
    sku_path = f"{SUPPLIER_PRODUCTS_PATH}/{sp_id}/skus"
    options = [{"name": "Color", "value": "Black"}]
    created = admin.post(sku_path, {"external_code": "CODE-1", "source_options": options})
    assert created.status_code == 201
    dup_code = admin.post(
        sku_path, {"external_code": "CODE-1", "source_options": [{"name": "Color", "value": "White"}]}
    )
    assert dup_code.status_code == 409
    assert dup_code.json()["code"] == "DUPLICATE_SUPPLIER_SKU_CODE"

    identity_conflict = admin.post(
        sku_path,
        {
            "external_code": "CODE-2",
            "source_options": [{"name": " color ", "value": " black "}],
        },
    )
    assert identity_conflict.status_code == 422
    assert identity_conflict.json()["code"] == "SKU_IDENTITY_CONFLICT"
    assert len(fake_links_module_skus(admin)) == 1
    assert admin.get(f"{SUPPLIER_SKUS_PATH}/{created.json()['supplier_sku_id']}").json() == created.json()
    assert supplier_b["supplier_id"] != supplier_a["supplier_id"]


def fake_links_module_skus(admin: Admin) -> list[dict[str, Any]]:
    response = admin.get(SUPPLIER_PRODUCTS_PATH)
    items = response.json()["items"]
    assert items
    return admin.get(f"{SUPPLIER_PRODUCTS_PATH}/{items[0]['supplier_product_id']}/skus").json()["items"]


def test_stock_semantics_stale_revision_and_manual_verification(admin: Admin) -> None:
    supplier, _other, product, _other_product = _seed(admin)
    sp = admin.post(
        f"{SUPPLIERS_PATH}/{supplier['supplier_id']}/supplier-products",
        {"supplier_product_no": "BG-002", "product_id": product["product_id"]},
    ).json()
    sku_path = f"{SUPPLIER_PRODUCTS_PATH}/{sp['supplier_product_id']}/skus"
    missing_code = admin.post(sku_path, {"external_code": None, "source_options": []})
    assert missing_code.status_code == 201
    sku = missing_code.json()
    assert sku["external_code"] is None
    assert sku["manual_verification_required"] is True
    assert admin.get(f"{SUPPLIER_SKUS_PATH}/{sku['supplier_sku_id']}").json() == sku

    # 没有任何修订：未提供，不得伪造零价格或零库存
    assert admin.get(f"{SUPPLIER_SKUS_PATH}/{sku['supplier_sku_id']}/offer-revisions").json()["items"] == []

    rev_path = f"{SUPPLIER_SKUS_PATH}/{sku['supplier_sku_id']}/offer-revisions"
    unknown = admin.post(
        rev_path, {"price": "38.00", "currency": "CNY", "stock": None, "expected_revision": 1}
    )
    assert unknown.status_code == 201
    assert unknown.json()["stock"] is None
    zero = admin.post(
        rev_path, {"price": "38.00", "currency": "CNY", "stock": 0, "expected_revision": 2}
    )
    assert zero.status_code == 201
    assert zero.json()["stock"] == 0

    stale = admin.post(
        rev_path, {"price": "99.00", "currency": "CNY", "stock": 5, "expected_revision": 1}
    )
    assert stale.status_code == 409
    assert stale.json()["code"] == "REVISION_CONFLICT"
    assert stale.json()["current_revision"] == 3
    history = admin.get(rev_path).json()["items"]
    assert [item["stock"] for item in history] == [None, 0]
    assert [item["price"] for item in history] == ["38.00", "38.00"]


def test_idempotency_scope_isolation_and_auth(admin: Admin) -> None:
    supplier, _other, product, _other_product = _seed(admin)
    path = f"{SUPPLIERS_PATH}/{supplier['supplier_id']}/supplier-products"
    body = {"supplier_product_no": "BG-003", "product_id": product["product_id"]}
    key = admin.next_key()
    first = admin.post(path, body, idem_key=key)
    replay = admin.post(path, body, idem_key=key)
    assert first.status_code == 201
    assert replay.status_code == 201
    assert replay.json() == first.json()
    assert len(admin.get(SUPPLIER_PRODUCTS_PATH).json()["items"]) == 1

    conflict = admin.post(path, {**body, "supplier_product_no": "BG-004"}, idem_key=key)
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"

    # 幂等重放用于供货修订
    sp_id = first.json()["supplier_product_id"]
    sku = admin.post(
        f"{SUPPLIER_PRODUCTS_PATH}/{sp_id}/skus",
        {"external_code": "BG-003-BLK", "source_options": [{"name": "Color", "value": "Black"}]},
    ).json()
    rev_path = f"{SUPPLIER_SKUS_PATH}/{sku['supplier_sku_id']}/offer-revisions"
    rev_body = {"price": "38.00", "currency": "CNY", "stock": 12, "expected_revision": 1}
    rev_key = admin.next_key()
    rev_first = admin.post(rev_path, rev_body, idem_key=rev_key)
    rev_replay = admin.post(rev_path, rev_body, idem_key=rev_key)
    assert rev_first.status_code == 201
    assert rev_replay.json() == rev_first.json()
    assert len(admin.get(rev_path).json()["items"]) == 1
    rev_conflict = admin.post(rev_path, {**rev_body, "price": "42.00"}, idem_key=rev_key)
    assert rev_conflict.status_code == 409
    assert rev_conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"

    # 范围隔离：另一范围读取不到本范围货源商品、规格与修订
    assert admin.get(SUPPLIER_PRODUCTS_PATH, params={"scope_id": OTHER_SCOPE_ID}).json()["items"] == []
    assert admin.get(
        f"{SUPPLIER_SKUS_PATH}/{sku['supplier_sku_id']}", params={"scope_id": OTHER_SCOPE_ID}
    ).json()["code"] == "SUPPLIER_SKU_NOT_FOUND"
    assert admin.get(
        rev_path, params={"scope_id": OTHER_SCOPE_ID}
    ).status_code == 404

    # 未知供应商与商品
    assert admin.post(
        f"{SUPPLIERS_PATH}/sup-missing/supplier-products", body
    ).json()["code"] == "SUPPLIER_NOT_FOUND"
    assert admin.post(
        path, {**body, "product_id": "prd-missing"}
    ).json()["code"] == "PRODUCT_NOT_FOUND"
    assert admin.post(
        f"{SUPPLIER_PRODUCTS_PATH}/sp-missing/skus", {"external_code": "X", "source_options": []}
    ).json()["code"] == "SUPPLIER_PRODUCT_NOT_FOUND"

    # 分页上限与安全校验
    assert admin.get(SUPPLIER_PRODUCTS_PATH, params={"limit": 101}).status_code == 422
    assert admin.get(rev_path, params={"limit": 101}).status_code == 422
    assert admin.client.post(path, json=body, headers={"origin": ALLOWED_ORIGIN}).status_code == 400
    assert admin.client.post(
        path,
        json=body,
        headers={"origin": ALLOWED_ORIGIN, "Idempotency-Key": admin.next_key()},
    ).status_code == 403
    assert admin.client.post(
        path,
        json=body,
        headers={"origin": "http://evil.example", "X-CSRF-Token": admin.csrf_token,
                 "Idempotency-Key": admin.next_key()},
    ).status_code == 403
