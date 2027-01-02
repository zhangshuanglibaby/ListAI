"""SKU 契约测试（不需要 Docker）。

用内存替身替换会话、工作台、商品与 SKU 存储，逐条断言任务 06 的接口契约：
只登记实际存在的组合（缺组合不补建）、选项规范化与固定回显顺序、
重复组合与内部编码冲突不写入任何记录、归档保留记录且可重新登记、
范围隔离、过期写入被拒绝，以及幂等重放。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

import app.main as main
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
SKUS_PATH = "/api/v1/skus"

DEMO_SCOPE_ID = "scope-demo-a"
OTHER_SCOPE_ID = "scope-demo-b"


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
    """内存工作台存储：只提供 SKU 接口用到的幂等记录。"""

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
    """内存商品存储：SKU 接口只需要按范围读取商品与归档状态。"""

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
        """按身份查商品所属范围；商品身份全局唯一。"""
        record = self.rows.get((product_id or "").strip())
        if record is None:
            return None
        return record.scope_id

    def archive_product(
        self, scope_id: str, product_id: str, expected_revision: int
    ) -> products_module.ProductRecord | None:
        record = self.get_product(scope_id, product_id)
        if record is None:
            return None
        archived = products_module.ProductRecord(
            product_id=record.product_id,
            scope_id=record.scope_id,
            internal_code=record.internal_code,
            name=record.name,
            archive_status=self.ARCHIVED_STATUS,
            revision=record.revision + 1,
            created_at=record.created_at,
            updated_at=datetime.now(timezone.utc),
        )
        self.rows[product_id] = archived
        return archived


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
        self,
        scope_id: str,
        product_id: str,
        key: str,
        exclude_sku_id: str | None = None,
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

    def update_sku(
        self,
        scope_id: str,
        sku_id: str,
        expected_revision: int,
        changes: dict[str, Any],
    ) -> skus_module.SkuRecord | None:
        record = self.get_sku(scope_id, sku_id)
        if record is None:
            return None
        if record.status == self.ARCHIVED_STATUS:
            raise self.ArchivedImmutableError(record)
        if record.revision != int(expected_revision):
            raise self.RevisionConflictError(record.revision, record)
        if not changes:
            return record

        options = record.options
        if "options" in changes:
            normalized = skus_module.normalize_options(changes["options"])
            key = skus_module.options_key(normalized)
            if self._active_conflict(
                record.scope_id, record.product_id, key, exclude_sku_id=record.sku_id
            ):
                raise self.OptionConflictError(key)
            options = tuple(normalized)

        external_code = changes.get("external_code", record.external_code)
        basis = changes.get("registration_basis", record.registration_basis)
        updated = skus_module.SkuRecord(
            sku_id=record.sku_id,
            scope_id=record.scope_id,
            product_id=record.product_id,
            internal_code=record.internal_code,
            external_code=external_code or None,
            options=options,
            registration_basis=basis,
            status=record.status,
            revision=record.revision + 1,
            created_at=record.created_at,
            updated_at=datetime.now(timezone.utc),
        )
        self.rows[updated.sku_id] = updated
        self.write_calls += 1
        return updated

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
    ):
        merged: dict[str, str] = {
            "Origin": ALLOWED_ORIGIN,
            main.CSRF_HEADER_NAME: self.csrf,
        }
        if idem_key is not None:
            merged[main.IDEMPOTENCY_HEADER_NAME] = idem_key
        if headers:
            merged.update(headers)
        return self.client.post(path, json=body, headers=merged)

    def patch(
        self,
        path: str,
        body: dict[str, Any],
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ):
        merged: dict[str, str] = {
            "Origin": ALLOWED_ORIGIN,
            main.CSRF_HEADER_NAME: self.csrf,
        }
        if headers:
            merged.update(headers)
        return self.client.patch(path, json=body, params=params, headers=merged)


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
def admin(
    monkeypatch: pytest.MonkeyPatch,
    fake_workspace: FakeWorkspace,
    fake_products: FakeProducts,
    fake_skus: FakeSkus,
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


def create_product(
    admin: Admin,
    name: str,
    internal_code: str,
    idem_key: str,
    scope_id: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"name": name, "internal_code": internal_code}
    if scope_id is not None:
        body["scope_id"] = scope_id
    response = admin.post(PRODUCTS_PATH, body, idem_key)
    assert response.status_code == 201, response.text
    return response.json()


def create_sku(
    admin: Admin,
    product_id: str,
    body: dict[str, Any],
    idem_key: str,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
):
    path = f"{PRODUCTS_PATH}/{product_id}/skus"
    if params:
        query = "&".join(f"{key}={value}" for key, value in params.items())
        path = f"{path}?{query}"
    return admin.post(path, body, idem_key, headers=headers)


def option(name: str, value: str) -> dict[str, str]:
    return {"name": name, "value": value}


# --- 会话与写保护 -----------------------------------------------------


def test_sku_endpoints_require_admin_session(admin: Admin) -> None:
    anonymous = TestClient(main.app)
    anonymous.cookies.clear()
    assert anonymous.get(f"{PRODUCTS_PATH}/prd-0001/skus").status_code == 401
    assert anonymous.get(f"{SKUS_PATH}/sku-0001").status_code == 401
    assert (
        anonymous.post(
            f"{PRODUCTS_PATH}/prd-0001/skus",
            json={"options": [], "registration_basis": "供应商报价单"},
        ).status_code
        == 401
    )
    assert (
        anonymous.patch(
            f"{SKUS_PATH}/sku-0001", json={"expected_revision": 1}
        ).status_code
        == 401
    )
    assert (
        anonymous.post(
            f"{SKUS_PATH}/sku-0001/archive", json={"expected_revision": 1}
        ).status_code
        == 401
    )


def test_create_requires_idempotency_key_and_write_guards(
    admin: Admin, fake_skus: FakeSkus
) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")

    missing_key = create_sku(
        admin,
        product["product_id"],
        {"options": [], "registration_basis": "供应商报价单"},
        idem_key=None,
    )
    assert missing_key.status_code == 400

    missing_csrf = admin.client.post(
        f"{PRODUCTS_PATH}/{product['product_id']}/skus",
        json={"options": [], "registration_basis": "供应商报价单"},
        headers={
            "Origin": ALLOWED_ORIGIN,
            main.IDEMPOTENCY_HEADER_NAME: "idem-guard",
        },
    )
    assert missing_csrf.status_code == 403

    bad_origin = create_sku(
        admin,
        product["product_id"],
        {"options": [], "registration_basis": "供应商报价单"},
        "idem-guard",
        headers={"Origin": "https://evil.example"},
    )
    assert bad_origin.status_code == 403

    # 被拒绝的写请求不得登记任何 SKU
    assert fake_skus.rows == {}


# --- 单一无选项、单维与双维规格 ---------------------------------------


def test_single_optionless_sku_and_fixed_option_order(admin: Admin) -> None:
    product = create_product(admin, "帆布托特包", "TT-001", "idem-product")
    product_id = product["product_id"]

    plain = create_sku(
        admin,
        product_id,
        {"options": [], "registration_basis": "供应商报价单第 3 行"},
        "idem-plain",
    )
    assert plain.status_code == 201, plain.text
    body = plain.json()
    assert isinstance(body["sku_id"], str) and body["sku_id"]
    assert body["product_id"] == product_id
    assert body["options"] == []
    assert body["status"] == "ACTIVE"
    assert body["revision"] == 1
    assert body["external_code"] is None
    assert body["registration_basis"] == "供应商报价单第 3 行"
    assert body["scope_id"] == workspace_module.NORMAL_SCOPE_ID
    for field in ("internal_code", "created_at", "updated_at"):
        assert body[field]

    single = create_sku(
        admin,
        product_id,
        {
            "options": [option("Size", "  Large  ")],
            "registration_basis": "供应商报价单第 4 行",
        },
        "idem-single",
    )
    assert single.status_code == 201, single.text
    assert single.json()["options"] == [{"name": "Size", "value": "Large"}]

    double = create_sku(
        admin,
        product_id,
        {
            # 请求顺序是 Size 在前；响应必须按 Color 在前、Size 在后回显
            "options": [option("Size", "M"), option("Color", "Black")],
            "registration_basis": "供应商报价单第 5 行",
        },
        "idem-double",
    )
    assert double.status_code == 201, double.text
    assert double.json()["options"] == [
        {"name": "Color", "value": "Black"},
        {"name": "Size", "value": "M"},
    ]


def test_invalid_options_are_rejected_without_writing(
    admin: Admin, fake_skus: FakeSkus
) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]

    three_dimensions = create_sku(
        admin,
        product_id,
        {
            "options": [
                option("Color", "Black"),
                option("Size", "L"),
                option("Material", "Canvas"),
            ],
            "registration_basis": "报价单",
        },
        "idem-three",
    )
    assert three_dimensions.status_code == 422
    assert three_dimensions.json()["code"] == "INVALID_OPTION"

    unknown_name = create_sku(
        admin,
        product_id,
        {"options": [option("Material", "Canvas")], "registration_basis": "报价单"},
        "idem-name",
    )
    assert unknown_name.status_code == 422
    assert unknown_name.json()["code"] == "INVALID_OPTION"

    blank_value = create_sku(
        admin,
        product_id,
        {"options": [option("Color", "   ")], "registration_basis": "报价单"},
        "idem-blank",
    )
    assert blank_value.status_code == 422
    assert blank_value.json()["code"] == "INVALID_OPTION"

    missing_basis = create_sku(
        admin, product_id, {"options": [option("Color", "Black")]}, "idem-basis"
    )
    assert missing_basis.status_code == 422

    assert fake_skus.rows == {}


# --- 五条实际组合、缺组合不补建 ---------------------------------------


def test_only_actual_combinations_are_registered(admin: Admin) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]

    actual = [
        (option("Color", "Black"), option("Size", "S")),
        (option("Color", "Black"), option("Size", "L")),
        (option("Color", "Grey"), option("Size", "S")),
        (option("Color", "Grey"), option("Size", "L")),
        (option("Color", "Blue"), option("Size", "L")),
    ]
    for index, options in enumerate(actual, start=1):
        response = create_sku(
            admin,
            product_id,
            {
                "options": list(options),
                "registration_basis": f"供应商报价单第 {index} 行",
            },
            f"idem-combo-{index}",
        )
        assert response.status_code == 201, response.text

    listing = admin.get(f"{PRODUCTS_PATH}/{product_id}/skus")
    assert listing.status_code == 200
    payload = listing.json()
    assert len(payload["items"]) == 5
    assert payload["next_cursor"] is None

    combos = {
        tuple((item["name"], item["value"]) for item in sku["options"])
        for sku in payload["items"]
    }
    assert combos == {
        (("Color", "Black"), ("Size", "S")),
        (("Color", "Black"), ("Size", "L")),
        (("Color", "Grey"), ("Size", "S")),
        (("Color", "Grey"), ("Size", "L")),
        (("Color", "Blue"), ("Size", "L")),
    }
    # 未提供的蓝色小号没有被补建，也不会以零库存的形式出现
    assert (("Color", "Blue"), ("Size", "S")) not in combos
    for sku in payload["items"]:
        assert "stock" not in sku
        assert sku["status"] == "ACTIVE"


# --- 重复组合与编码冲突 -----------------------------------------------


def test_duplicate_normalized_combination_is_rejected(
    admin: Admin, fake_skus: FakeSkus
) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]

    first = create_sku(
        admin,
        product_id,
        {
            "options": [option("Color", "Black"), option("Size", "L")],
            "registration_basis": "供应商报价单第 1 行",
        },
        "idem-first",
    )
    assert first.status_code == 201
    writes_before = fake_skus.write_calls

    duplicate = create_sku(
        admin,
        product_id,
        {
            # 大小写、空白与顺序都不同，但规范化后是同一组合
            "options": [option("Size", " l "), option("Color", "black")],
            "registration_basis": "供应商报价单第 2 行",
        },
        "idem-duplicate",
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["code"] == "SKU_OPTION_CONFLICT"
    assert fake_skus.write_calls == writes_before
    assert len(fake_skus.rows) == 1


def test_internal_code_is_generated_or_conflicts_in_scope(
    admin: Admin, fake_skus: FakeSkus
) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]

    generated = create_sku(
        admin,
        product_id,
        {"options": [option("Color", "Black")], "registration_basis": "报价单"},
        "idem-generated",
    )
    assert generated.status_code == 201
    assert isinstance(generated.json()["internal_code"], str)
    assert generated.json()["internal_code"]

    explicit = create_sku(
        admin,
        product_id,
        {
            "options": [option("Color", "Grey")],
            "internal_code": "BP-001-BLK",
            "registration_basis": "报价单",
        },
        "idem-explicit",
    )
    assert explicit.status_code == 201
    assert explicit.json()["internal_code"] == "BP-001-BLK"

    writes_before = fake_skus.write_calls
    conflict = create_sku(
        admin,
        product_id,
        {
            "options": [option("Color", "Blue")],
            "internal_code": "BP-001-BLK",
            "registration_basis": "报价单",
        },
        "idem-code-conflict",
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "INTERNAL_CODE_CONFLICT"
    assert fake_skus.write_calls == writes_before
    assert len(fake_skus.rows) == 2

    # 编码唯一性按范围判定：另一个范围可以使用相同编码
    other = create_product(admin, "双肩背包", "BP-002", "idem-other", OTHER_SCOPE_ID)
    other_sku = create_sku(
        admin,
        other["product_id"],
        {
            "options": [option("Color", "Black")],
            "internal_code": "BP-001-BLK",
            "registration_basis": "报价单",
        },
        "idem-other-sku",
        params={"scope_id": OTHER_SCOPE_ID},
    )
    assert other_sku.status_code == 201
    assert other_sku.json()["scope_id"] == OTHER_SCOPE_ID


def test_external_code_missing_is_preserved(admin: Admin) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]

    created = create_sku(
        admin,
        product_id,
        {
            "options": [option("Color", "Black"), option("Size", "L")],
            "external_code": None,
            "registration_basis": "规格明确，外部编码暂缺",
        },
        "idem-missing",
    )
    assert created.status_code == 201
    assert created.json()["external_code"] is None
    assert created.json()["internal_code"]

    read = admin.get(f"{SKUS_PATH}/{created.json()['sku_id']}")
    assert read.status_code == 200
    assert read.json()["external_code"] is None


# --- 幂等重放 ---------------------------------------------------------


def test_idempotent_replay_returns_original_sku(admin: Admin) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]
    body = {
        "options": [option("Color", "Black")],
        "registration_basis": "供应商报价单第 1 行",
    }

    first = create_sku(admin, product_id, body, "idem-replay")
    assert first.status_code == 201
    replay = create_sku(admin, product_id, body, "idem-replay")
    assert replay.status_code == 201
    assert replay.json()["sku_id"] == first.json()["sku_id"]

    different_body = create_sku(
        admin,
        product_id,
        {"options": [option("Color", "Grey")], "registration_basis": "供应商报价单第 2 行"},
        "idem-replay",
    )
    assert different_body.status_code == 409


# --- 更新与过期写入 ---------------------------------------------------


def test_update_increments_revision_and_keeps_identity(admin: Admin) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]
    created = create_sku(
        admin,
        product_id,
        {
            "options": [option("Color", "Black"), option("Size", "L")],
            "internal_code": "BP-001-BLK-L",
            "registration_basis": "供应商报价单第 1 行",
        },
        "idem-create",
    ).json()

    updated = admin.patch(
        f"{SKUS_PATH}/{created['sku_id']}",
        {
            "options": [option("Size", "XL"), option("Color", "Black")],
            "external_code": "SUP-9981",
            "registration_basis": "供应商确认邮件",
            "expected_revision": 1,
        },
    )
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert body["sku_id"] == created["sku_id"]
    assert body["revision"] == 2
    assert body["product_id"] == product_id
    assert body["internal_code"] == "BP-001-BLK-L"
    assert body["external_code"] == "SUP-9981"
    assert body["options"] == [
        {"name": "Color", "value": "Black"},
        {"name": "Size", "value": "XL"},
    ]


def test_stale_revision_is_rejected_without_writing(
    admin: Admin, fake_skus: FakeSkus
) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    created = create_sku(
        admin,
        product["product_id"],
        {"options": [option("Color", "Black")], "registration_basis": "报价单"},
        "idem-create",
    ).json()

    first = admin.patch(
        f"{SKUS_PATH}/{created['sku_id']}",
        {"registration_basis": "第二次核对", "expected_revision": 1},
    )
    assert first.status_code == 200
    writes_before = fake_skus.write_calls

    stale = admin.patch(
        f"{SKUS_PATH}/{created['sku_id']}",
        {"registration_basis": "过期写入", "expected_revision": 1},
    )
    assert stale.status_code == 409
    assert stale.json()["code"] == "REVISION_CONFLICT"
    assert stale.json()["current_revision"] == 2
    assert fake_skus.write_calls == writes_before
    assert (
        admin.get(f"{SKUS_PATH}/{created['sku_id']}").json()["registration_basis"]
        == "第二次核对"
    )


def test_update_into_duplicate_combination_is_rejected(admin: Admin) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]
    first = create_sku(
        admin,
        product_id,
        {
            "options": [option("Color", "Black"), option("Size", "L")],
            "registration_basis": "报价单第 1 行",
        },
        "idem-first",
    ).json()
    second = create_sku(
        admin,
        product_id,
        {
            "options": [option("Color", "Grey"), option("Size", "L")],
            "registration_basis": "报价单第 2 行",
        },
        "idem-second",
    ).json()

    conflict = admin.patch(
        f"{SKUS_PATH}/{second['sku_id']}",
        {
            "options": [option("Color", "black"), option("Size", "l")],
            "expected_revision": 1,
        },
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "SKU_OPTION_CONFLICT"
    current = admin.get(f"{SKUS_PATH}/{second['sku_id']}").json()
    assert current["options"] == [
        {"name": "Color", "value": "Grey"},
        {"name": "Size", "value": "L"},
    ]
    assert current["revision"] == 1
    assert first["sku_id"] != second["sku_id"]


# --- 归档 -------------------------------------------------------------


def test_archive_keeps_record_and_allows_reregistration(
    admin: Admin, fake_skus: FakeSkus
) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]
    created = create_sku(
        admin,
        product_id,
        {
            "options": [option("Color", "Black"), option("Size", "L")],
            "registration_basis": "报价单第 1 行",
        },
        "idem-create",
    ).json()

    archived = admin.post(
        f"{SKUS_PATH}/{created['sku_id']}/archive", {"expected_revision": 1}, "idem-archive"
    )
    assert archived.status_code == 200, archived.text
    assert archived.json()["status"] == "ARCHIVED"
    assert archived.json()["revision"] == 2

    # 默认列表不再包含，但按身份仍可读取
    listing = admin.get(f"{PRODUCTS_PATH}/{product_id}/skus").json()
    assert listing["items"] == []
    archived_listing = admin.get(
        f"{PRODUCTS_PATH}/{product_id}/skus", params={"status": "ARCHIVED"}
    ).json()
    assert [item["sku_id"] for item in archived_listing["items"]] == [created["sku_id"]]
    still_readable = admin.get(f"{SKUS_PATH}/{created['sku_id']}")
    assert still_readable.status_code == 200
    assert still_readable.json()["status"] == "ARCHIVED"

    # 归档后同一组合可以重新登记为新的 sku_id，旧记录保留
    reregistered = create_sku(
        admin,
        product_id,
        {
            "options": [option("Color", "Black"), option("Size", "L")],
            "registration_basis": "重新登记",
        },
        "idem-reregister",
    )
    assert reregistered.status_code == 201
    assert reregistered.json()["sku_id"] != created["sku_id"]
    assert admin.get(f"{SKUS_PATH}/{created['sku_id']}").status_code == 200

    # 已归档的记录停止新处理
    patch_archived = admin.patch(
        f"{SKUS_PATH}/{created['sku_id']}",
        {"registration_basis": "改动归档记录", "expected_revision": 2},
    )
    assert patch_archived.status_code == 409
    assert patch_archived.json()["code"] == "ARCHIVED_IMMUTABLE"

    stale_archive = admin.post(
        f"{SKUS_PATH}/{reregistered.json()['sku_id']}/archive",
        {"expected_revision": 99},
        "idem-archive-stale",
    )
    assert stale_archive.status_code == 409
    assert stale_archive.json()["code"] == "REVISION_CONFLICT"
    assert stale_archive.json()["current_revision"] == 1


# --- 范围隔离与归档商品 -----------------------------------------------


def test_scope_isolation(admin: Admin) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product", DEMO_SCOPE_ID)
    product_id = product["product_id"]
    created = create_sku(
        admin,
        product_id,
        {"options": [option("Color", "Black")], "registration_basis": "报价单"},
        "idem-create",
        params={"scope_id": DEMO_SCOPE_ID},
    ).json()
    assert created["scope_id"] == DEMO_SCOPE_ID

    # 跨范围读取一律 404
    cross_read = admin.get(
        f"{SKUS_PATH}/{created['sku_id']}", params={"scope_id": OTHER_SCOPE_ID}
    )
    assert cross_read.status_code == 404
    assert cross_read.json()["code"] == "SKU_NOT_FOUND"

    default_read = admin.get(f"{SKUS_PATH}/{created['sku_id']}")
    assert default_read.status_code == 404
    assert default_read.json()["code"] == "SKU_NOT_FOUND"

    # 列表不得混入其他范围
    own = admin.get(
        f"{PRODUCTS_PATH}/{product_id}/skus", params={"scope_id": DEMO_SCOPE_ID}
    )
    assert own.status_code == 200
    assert [item["sku_id"] for item in own.json()["items"]] == [created["sku_id"]]
    # 商品按身份解析；列表只按请求范围过滤，不混入其他范围
    other = admin.get(
        f"{PRODUCTS_PATH}/{product_id}/skus", params={"scope_id": OTHER_SCOPE_ID}
    )
    assert other.status_code == 200
    assert other.json()["items"] == []

    cross_patch = admin.patch(
        f"{SKUS_PATH}/{created['sku_id']}",
        {"registration_basis": "跨范围写入", "expected_revision": 1},
        params={"scope_id": OTHER_SCOPE_ID},
    )
    assert cross_patch.status_code == 404
    assert cross_patch.json()["code"] == "SKU_NOT_FOUND"


def test_other_scope_can_register_same_code_and_combination(admin: Admin) -> None:
    """另一范围可以用同一内部编码与同一组合独立登记；SKU 自身仍按范围隔离。"""
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]
    body = {
        "options": [option("Color", "Black"), option("Size", "L")],
        "internal_code": "BP-001-BLK-L",
        "registration_basis": "供应商报价单第 1 行",
    }

    first = create_sku(admin, product_id, body, "idem-first")
    assert first.status_code == 201, first.text

    other = create_sku(
        admin, product_id, body, "idem-other", params={"scope_id": OTHER_SCOPE_ID}
    )
    assert other.status_code == 201, other.text
    assert other.json()["scope_id"] == OTHER_SCOPE_ID
    assert other.json()["sku_id"] != first.json()["sku_id"]

    # 同一范围内重复组合仍然被拒且不写入任何记录
    duplicate = create_sku(admin, product_id, body, "idem-duplicate")
    assert duplicate.status_code == 409
    assert duplicate.json()["code"] == "SKU_OPTION_CONFLICT"

    # 跨范围读取一律 404，列表不混入其他范围
    assert admin.get(f"{SKUS_PATH}/{other.json()['sku_id']}").status_code == 404
    own = admin.get(f"{PRODUCTS_PATH}/{product_id}/skus").json()
    assert [item["sku_id"] for item in own["items"]] == [first.json()["sku_id"]]
    other_list = admin.get(
        f"{PRODUCTS_PATH}/{product_id}/skus", params={"scope_id": OTHER_SCOPE_ID}
    ).json()
    assert [item["sku_id"] for item in other_list["items"]] == [other.json()["sku_id"]]

    # 未知商品仍然 404
    unknown = create_sku(
        admin,
        "prd-unknown",
        {"options": [option("Color", "Black")], "registration_basis": "报价单"},
        "idem-unknown",
        params={"scope_id": OTHER_SCOPE_ID},
    )
    assert unknown.status_code == 404


def test_registration_without_scope_uses_product_scope(admin: Admin) -> None:
    """未显式指定范围时，SKU 落在商品所属范围内。"""
    product = create_product(admin, "双肩背包", "BP-002", "idem-product", OTHER_SCOPE_ID)
    created = create_sku(
        admin,
        product["product_id"],
        {"options": [option("Color", "Grey")], "registration_basis": "报价单"},
        "idem-create",
    )
    assert created.status_code == 201, created.text
    assert created.json()["scope_id"] == OTHER_SCOPE_ID

    assert admin.get(f"{SKUS_PATH}/{created.json()['sku_id']}").status_code == 404
    assert (
        admin.get(
            f"{SKUS_PATH}/{created.json()['sku_id']}",
            params={"scope_id": OTHER_SCOPE_ID},
        ).status_code
        == 200
    )


def test_product_scope_query_parameter(admin: Admin) -> None:
    """商品建档同时接受查询参数与请求体里的范围，查询参数优先。"""
    response = admin.post(
        f"{PRODUCTS_PATH}?scope_id={OTHER_SCOPE_ID}",
        {"name": "双肩背包", "internal_code": "BP-900"},
        "idem-query-scope",
    )
    assert response.status_code == 201, response.text
    assert response.json()["scope_id"] == OTHER_SCOPE_ID


def test_archived_product_blocks_sku_changes(admin: Admin) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]
    created = create_sku(
        admin,
        product_id,
        {"options": [option("Color", "Black")], "registration_basis": "报价单"},
        "idem-create",
    ).json()

    archived_product = admin.post(
        f"{PRODUCTS_PATH}/{product_id}/archive", {"expected_revision": 1}, "idem-archive-product"
    )
    assert archived_product.status_code == 200

    blocked_create = create_sku(
        admin,
        product_id,
        {"options": [option("Color", "Grey")], "registration_basis": "报价单"},
        "idem-blocked",
    )
    assert blocked_create.status_code == 409
    assert blocked_create.json()["code"] == "ARCHIVED_IMMUTABLE"

    blocked_patch = admin.patch(
        f"{SKUS_PATH}/{created['sku_id']}",
        {"registration_basis": "归档后改动", "expected_revision": 1},
    )
    assert blocked_patch.status_code == 409
    assert blocked_patch.json()["code"] == "ARCHIVED_IMMUTABLE"

    # 历史仍可读取
    assert admin.get(f"{SKUS_PATH}/{created['sku_id']}").status_code == 200


# --- 分页与查询参数 ---------------------------------------------------


def test_listing_pagination_and_query_validation(admin: Admin) -> None:
    product = create_product(admin, "双肩背包", "BP-001", "idem-product")
    product_id = product["product_id"]
    for index in range(3):
        response = create_sku(
            admin,
            product_id,
            {
                "options": [option("Color", f"Color-{index}")],
                "registration_basis": f"报价单第 {index + 1} 行",
            },
            f"idem-page-{index}",
        )
        assert response.status_code == 201

    first_page = admin.get(
        f"{PRODUCTS_PATH}/{product_id}/skus", params={"limit": 2}
    ).json()
    assert len(first_page["items"]) == 2
    assert first_page["next_cursor"]

    second_page = admin.get(
        f"{PRODUCTS_PATH}/{product_id}/skus",
        params={"limit": 2, "cursor": first_page["next_cursor"]},
    ).json()
    assert len(second_page["items"]) == 1
    assert second_page["next_cursor"] is None

    seen = [item["sku_id"] for item in first_page["items"]] + [
        item["sku_id"] for item in second_page["items"]
    ]
    assert len(set(seen)) == 3

    assert admin.get(f"{PRODUCTS_PATH}/{product_id}/skus", params={"limit": 101}).status_code == 422
    assert admin.get(f"{PRODUCTS_PATH}/{product_id}/skus", params={"status": "UNKNOWN"}).status_code == 422
    assert admin.get(f"{PRODUCTS_PATH}/{product_id}/skus", params={"cursor": "!!!"}).status_code == 422

    all_status = admin.get(
        f"{PRODUCTS_PATH}/{product_id}/skus", params={"status": "all"}
    ).json()
    assert len(all_status["items"]) == 3
