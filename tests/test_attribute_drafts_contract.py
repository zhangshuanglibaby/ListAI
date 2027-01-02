"""背包属性模板与属性草稿契约测试（不需要 Docker）。

用内存替身替换会话、工作台、商品与属性草稿存储，逐条断言任务 07 的接口契约，
并覆盖第 1 轮返工的两处反例：枚举字段非字符串单位、数值字段缺单位。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

import app.attributes as attributes_module
import app.main as main
import app.products as products_module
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
TEMPLATE_PATH = "/api/v1/categories/backpack/template"
DRAFTS_PATH = "/api/v1/products/{product_id}/attribute-drafts"

NORMAL_SCOPE_ID = "scope-normal"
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


class FakeProducts:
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
        now = datetime.now(timezone.utc) + timedelta(microseconds=self._counter)
        record = products_module.ProductRecord(
            product_id=product_id,
            scope_id=scope_id,
            internal_code=internal_code,
            name=name,
            archive_status=self.DRAFT_STATUS,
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

    def archive_product(
        self, scope_id: str, product_id: str, expected_revision: int
    ) -> products_module.ProductRecord | None:
        record = self.get_product(scope_id, product_id)
        if record is None or record.revision != expected_revision:
            return None
        archived = replace(
            record,
            archive_status=self.ARCHIVED_STATUS,
            revision=record.revision + 1,
            updated_at=datetime.now(timezone.utc),
        )
        self.rows[product_id] = archived
        return archived


class FakeAttributes:
    AttributeDraftStoreError = attributes_module.AttributeDraftStoreError
    ValidationFailedError = attributes_module.ValidationFailedError
    RevisionConflictError = attributes_module.RevisionConflictError
    TemplateVersionConflictError = attributes_module.TemplateVersionConflictError
    get_template = staticmethod(attributes_module.get_template)
    validate_values = staticmethod(attributes_module.validate_values)

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], attributes_module.AttributeDraftRecord] = {}
        self._counter = 0

    def get_draft(
        self, scope_id: str, product_id: str
    ) -> attributes_module.AttributeDraftRecord | None:
        return self.rows.get((scope_id, (product_id or "").strip()))

    def save_draft(
        self,
        scope_id: str,
        product_id: str,
        template_version: str,
        values: list[dict[str, Any]],
        missing_required: list[str],
        status: str,
        expected_revision: int | None,
    ) -> attributes_module.AttributeDraftRecord:
        key = (scope_id, (product_id or "").strip())
        current = self.rows.get(key)
        if current is not None:
            if current.template_version != template_version:
                raise self.TemplateVersionConflictError(current)
            if expected_revision is None or int(expected_revision) != current.revision:
                raise self.RevisionConflictError(current.revision, current)
        self._counter += 1
        now = datetime.now(timezone.utc) + timedelta(microseconds=self._counter)
        if current is None:
            record = attributes_module.AttributeDraftRecord(
                draft_id=f"adf-{self._counter:04d}",
                scope_id=scope_id,
                product_id=key[1],
                template_id=attributes_module.TEMPLATE_ID,
                template_version=template_version,
                status=status,
                values=values,
                field_errors=[],
                missing_required=missing_required,
                revision=1,
                created_at=now,
                updated_at=now,
            )
        else:
            record = replace(
                current,
                status=status,
                values=values,
                missing_required=missing_required,
                revision=current.revision + 1,
                updated_at=now,
            )
        self.rows[key] = record
        return record


@dataclass
class Admin:
    client: TestClient
    csrf: str

    def get(self, path: str, params: dict[str, Any] | None = None):
        return self.client.get(path, params=params)

    def put(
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
        return self.client.put(path, json=body, params=params, headers=merged)

    def post(self, path: str, body: dict[str, Any], idem_key: str = "idem-post"):
        merged = {
            "Origin": ALLOWED_ORIGIN,
            main.CSRF_HEADER_NAME: self.csrf,
            main.IDEMPOTENCY_HEADER_NAME: idem_key,
        }
        return self.client.post(path, json=body, headers=merged)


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
def fake_attributes(monkeypatch: pytest.MonkeyPatch) -> FakeAttributes:
    fake = FakeAttributes()
    monkeypatch.setattr(main, "attributes", fake)
    return fake


@pytest.fixture()
def admin(
    monkeypatch: pytest.MonkeyPatch,
    fake_workspace: FakeWorkspace,
    fake_products: FakeProducts,
    fake_attributes: FakeAttributes,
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
    try:
        yield Admin(client=client, csrf=csrf)
    finally:
        main.login_throttle.reset_all()


def create_product(
    admin: Admin, internal_code: str, scope_id: str | None = None
) -> dict[str, Any]:
    body: dict[str, Any] = {"name": "背包", "internal_code": internal_code}
    if scope_id is not None:
        body["scope_id"] = scope_id
    response = admin.post(PRODUCTS_PATH, body)
    assert response.status_code == 201, response.text
    return response.json()


def complete_values() -> list[dict[str, Any]]:
    return [
        {"attribute_code": "fabric_type", "value": "高密度牛津布"},
        {"attribute_code": "fiber_content", "value": "聚酯纤维"},
        {"attribute_code": "net_weight", "value": 680, "unit": "g"},
        {"attribute_code": "package_weight", "value": 850, "unit": "g"},
        {"attribute_code": "capacity", "value": 20, "unit": "L"},
    ]


def draft_path(product_id: str) -> str:
    return DRAFTS_PATH.format(product_id=product_id)


def test_template_contract_and_version_not_found(admin: Admin) -> None:
    response = admin.get(TEMPLATE_PATH)
    assert response.status_code == 200
    payload = response.json()
    assert payload["template_id"] == "backpack"
    assert isinstance(payload["template_version"], str) and payload["template_version"]
    fields = payload["fields"]
    assert len(fields) == 5
    assert [f["attribute_code"] for f in fields] == [
        "fabric_type",
        "fiber_content",
        "net_weight",
        "package_weight",
        "capacity",
    ]
    expected = {
        "fabric_type": (
            "enum",
            [],
            ["牛津布", "高密度牛津布", "尼龙", "帆布"],
            True,
            "product",
            "FABRIC_TYPE",
        ),
        "fiber_content": (
            "enum",
            [],
            ["聚酯纤维", "尼龙纤维", "棉"],
            True,
            "product",
            "FIBER_CONTENT",
        ),
        "net_weight": ("decimal", ["g", "kg"], [], True, "sku", "NET"),
        "package_weight": ("decimal", ["g", "kg"], [], False, "sku", "PACKAGED"),
        "capacity": ("decimal", ["L"], [], False, "sku", "CAPACITY"),
    }
    for field in fields:
        assert set(field.keys()) >= {
            "attribute_code",
            "value_type",
            "allowed_units",
            "enum_values",
            "required",
            "applicable_level",
            "definition",
        }
        value_type, units, enums, required, level, definition = expected[
            field["attribute_code"]
        ]
        assert field["value_type"] == value_type
        assert field["allowed_units"] == units
        assert field["enum_values"] == enums
        assert field["required"] is required
        assert field["applicable_level"] == level
        assert field["definition"] == definition

    explicit = admin.get(TEMPLATE_PATH, params={"version": "backpack-v2"})
    assert explicit.status_code == 200
    assert explicit.json()["template_version"] == "backpack-v2"
    assert explicit.json()["fields"] == fields

    missing = admin.get(TEMPLATE_PATH, params={"version": "backpack-v999"})
    assert missing.status_code == 404
    assert missing.json()["code"] == "TEMPLATE_VERSION_NOT_FOUND"


def test_complete_draft_and_separate_calibers(admin: Admin, fake_products: FakeProducts) -> None:
    product = create_product(admin, "BP-COMPLETE")
    values = complete_values()
    response = admin.put(
        draft_path(product["product_id"]),
        {"template_version": "backpack-v1", "values": values},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    for key in (
        "draft_id",
        "product_id",
        "template_id",
        "template_version",
        "status",
        "values",
        "field_errors",
        "missing_required",
        "revision",
        "scope_id",
        "created_at",
        "updated_at",
    ):
        assert key in body
    assert body["status"] == "COMPLETE"
    assert body["field_errors"] == []
    assert body["missing_required"] == []
    assert body["values"] == values
    assert body["template_id"] == "backpack"
    assert body["template_version"] == "backpack-v1"
    assert body["revision"] == 1
    assert body["scope_id"] == product["scope_id"]

    read = admin.get(draft_path(product["product_id"]))
    assert read.status_code == 200
    assert read.json() == body
    by_code = {item["attribute_code"]: item for item in body["values"]}
    assert by_code["fabric_type"]["value"] == "高密度牛津布"
    assert by_code["fiber_content"]["value"] == "聚酯纤维"
    assert by_code["net_weight"] == {"attribute_code": "net_weight", "value": 680, "unit": "g"}
    assert by_code["package_weight"] == {
        "attribute_code": "package_weight",
        "value": 850,
        "unit": "g",
    }
    # 草稿不是已确认事实：商品档案状态不变。
    product_now = admin.get(f"{PRODUCTS_PATH}/{product['product_id']}").json()
    assert product_now["archive_status"] == "DRAFT"
    assert product_now["revision"] == product["revision"]


def test_missing_material_incomplete_without_filling(admin: Admin) -> None:
    product = create_product(admin, "BP-MISSING")
    values = [
        {"attribute_code": "fabric_type", "value": "高密度牛津布"},
        {"attribute_code": "net_weight", "value": 680, "unit": "g"},
    ]
    response = admin.put(
        draft_path(product["product_id"]),
        {"template_version": "backpack-v1", "values": values},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "INCOMPLETE"
    assert body["missing_required"] == ["fiber_content"]
    assert body["values"] == values
    assert body["field_errors"] == []
    assert all(item["value"] != 0 for item in body["values"])


@pytest.mark.parametrize("bad_unit", [123, True, [], {}, "g", ""])
def test_enum_field_rejects_any_unit_including_non_string(
    admin: Admin, bad_unit: Any
) -> None:
    """返工反例一：枚举字段 allowed_units=[]，任何单位都必须 422 并定位到字段。"""
    product = create_product(admin, f"BP-BAD-UNIT-{type(bad_unit).__name__}")
    values = [
        {"attribute_code": "fabric_type", "value": "尼龙", "unit": bad_unit},
        {"attribute_code": "fiber_content", "value": "聚酯纤维"},
        {"attribute_code": "net_weight", "value": 680, "unit": "g"},
    ]
    response = admin.put(
        draft_path(product["product_id"]),
        {"template_version": "backpack-v1", "values": values},
    )
    assert response.status_code == 422, response.text
    body = response.json()
    assert body["code"] == "VALIDATION_FAILED"
    assert any(
        error["field"] == "fabric_type" and error["code"] == "INVALID_UNIT"
        for error in body["field_errors"]
    )
    assert admin.get(draft_path(product["product_id"])).status_code == 404


def test_decimal_missing_unit_is_incomplete_not_guessed(admin: Admin) -> None:
    """返工反例二：缺单位不能算已填写，也不得猜测默认单位。"""
    product = create_product(admin, "BP-NO-UNIT")
    values = [{"attribute_code": "net_weight", "value": 500}]
    response = admin.put(
        draft_path(product["product_id"]),
        {"template_version": "backpack-v1", "values": values},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "INCOMPLETE"
    assert "net_weight" in body["missing_required"]
    assert body["values"] == values
    assert "unit" not in body["values"][0]
    assert "fabric_type" in body["missing_required"]
    assert "fiber_content" in body["missing_required"]


@pytest.mark.parametrize(
    ("values", "field", "code"),
    [
        (
            [
                {"attribute_code": "fabric_type", "value": "未知面料"},
                {"attribute_code": "fiber_content", "value": "聚酯纤维"},
                {"attribute_code": "net_weight", "value": 680, "unit": "g"},
            ],
            "fabric_type",
            "INVALID_ENUM",
        ),
        (
            [
                {"attribute_code": "fabric_type", "value": 123},
                {"attribute_code": "fiber_content", "value": "聚酯纤维"},
                {"attribute_code": "net_weight", "value": 680, "unit": "g"},
            ],
            "fabric_type",
            "INVALID_TYPE",
        ),
        (
            [
                {"attribute_code": "fabric_type", "value": "尼龙"},
                {"attribute_code": "fiber_content", "value": "聚酯纤维"},
                {"attribute_code": "net_weight", "value": 680, "unit": "lb"},
            ],
            "net_weight",
            "INVALID_UNIT",
        ),
        (
            [
                {"attribute_code": "fabric_type", "value": "尼龙"},
                {"attribute_code": "fiber_content", "value": "聚酯纤维"},
                {"attribute_code": "net_weight", "value": 680, "unit": 123},
            ],
            "net_weight",
            "INVALID_UNIT",
        ),
        (
            [
                {"attribute_code": "fabric_type", "value": "尼龙"},
                {"attribute_code": "fiber_content", "value": "聚酯纤维"},
                {"attribute_code": "net_weight", "value": -5, "unit": "g"},
            ],
            "net_weight",
            "OUT_OF_RANGE",
        ),
        (
            [
                {"attribute_code": "fabric_type", "value": "尼龙"},
                {"attribute_code": "fiber_content", "value": "聚酯纤维"},
                {"attribute_code": "net_weight", "value": 999999999, "unit": "g"},
            ],
            "net_weight",
            "OUT_OF_RANGE",
        ),
        (
            [
                {"attribute_code": "fabric_type", "value": "尼龙"},
                {"attribute_code": "fiber_content", "value": "聚酯纤维"},
                {"attribute_code": "net_weight", "value": "680", "unit": "g"},
            ],
            "net_weight",
            "INVALID_TYPE",
        ),
        (
            [
                {"attribute_code": "unknown_field", "value": "x"},
                {"attribute_code": "fabric_type", "value": "尼龙"},
                {"attribute_code": "fiber_content", "value": "聚酯纤维"},
                {"attribute_code": "net_weight", "value": 680, "unit": "g"},
            ],
            "unknown_field",
            "UNKNOWN_ATTRIBUTE",
        ),
    ],
)
def test_invalid_values_rejected_without_modifying_draft(
    admin: Admin, values: list[dict[str, Any]], field: str, code: str
) -> None:
    product = create_product(admin, f"BP-INVALID-{code}-{field}")
    first = admin.put(
        draft_path(product["product_id"]),
        {"template_version": "backpack-v1", "values": complete_values()},
        idem_key="idem-initial",
    )
    assert first.status_code == 200
    original = first.json()

    rejected = admin.put(
        draft_path(product["product_id"]),
        {
            "template_version": "backpack-v1",
            "expected_revision": original["revision"],
            "values": values,
        },
        idem_key="idem-rejected",
    )
    assert rejected.status_code == 422, rejected.text
    body = rejected.json()
    assert body["code"] == "VALIDATION_FAILED"
    assert any(
        error["field"] == field and error["code"] == code
        for error in body["field_errors"]
    )
    assert all(
        set(error.keys()) == {"field", "code", "message"}
        for error in body["field_errors"]
    )
    assert admin.get(draft_path(product["product_id"])).json() == original


def test_template_version_switch_never_reinterprets_history(admin: Admin) -> None:
    product = create_product(admin, "BP-VERSION")
    values = complete_values()
    created = admin.put(
        draft_path(product["product_id"]),
        {"template_version": "backpack-v1", "values": values},
    )
    assert created.status_code == 200
    original = created.json()

    switched = admin.put(
        draft_path(product["product_id"]),
        {
            "template_version": "backpack-v2",
            "expected_revision": original["revision"],
            "values": values,
        },
        idem_key="idem-switch",
    )
    assert switched.status_code == 409
    assert switched.json()["code"] == "TEMPLATE_VERSION_CONFLICT"

    reread = admin.get(
        draft_path(product["product_id"]), params={"version": "backpack-v2"}
    )
    assert reread.status_code == 200
    assert reread.json() == original
    assert reread.json()["template_version"] == "backpack-v1"
    assert reread.json()["values"] == values


def test_stale_revision_and_idempotent_replay(admin: Admin) -> None:
    product = create_product(admin, "BP-REVISION")
    path = draft_path(product["product_id"])
    body = {"template_version": "backpack-v1", "values": complete_values()}
    first = admin.put(path, body, idem_key="idem-once")
    assert first.status_code == 200
    original = first.json()

    replay = admin.put(path, body, idem_key="idem-once")
    assert replay.status_code == 200
    assert replay.json() == original

    changed = admin.put(
        path,
        {
            "template_version": "backpack-v1",
            "expected_revision": original["revision"],
            "values": complete_values()[:-1],
        },
        idem_key="idem-update",
    )
    assert changed.status_code == 200
    updated = changed.json()
    assert updated["revision"] == original["revision"] + 1

    stale = admin.put(
        path,
        {
            "template_version": "backpack-v1",
            "expected_revision": original["revision"],
            "values": complete_values(),
        },
        idem_key="idem-stale",
    )
    assert stale.status_code == 409
    assert stale.json()["code"] == "REVISION_CONFLICT"
    assert stale.json()["current_revision"] == updated["revision"]
    assert admin.get(path).json() == updated

    conflict = admin.put(
        path,
        {**body, "template_version": "backpack-v2"},
        idem_key="idem-once",
    )
    assert conflict.status_code == 409


def test_scope_isolation_and_archived_immutable(admin: Admin) -> None:
    product = create_product(admin, "BP-SCOPE", scope_id=NORMAL_SCOPE_ID)
    path = draft_path(product["product_id"])
    assert admin.get(path).status_code == 404
    assert admin.get(path).json()["code"] == "DRAFT_NOT_FOUND"

    body = {"template_version": "backpack-v1", "values": complete_values()}
    wrong_scope_read = admin.get(path, params={"scope_id": OTHER_SCOPE_ID})
    assert wrong_scope_read.status_code == 404
    assert wrong_scope_read.json()["code"] == "DRAFT_NOT_FOUND"

    written = admin.put(path, body, params={"scope_id": OTHER_SCOPE_ID})
    assert written.status_code == 200
    assert written.json()["scope_id"] == OTHER_SCOPE_ID
    assert admin.get(path).status_code == 404
    other = admin.get(path, params={"scope_id": OTHER_SCOPE_ID})
    assert other.status_code == 200
    assert other.json() == written.json()

    with_body = admin.put(
        path,
        {**body, "scope_id": NORMAL_SCOPE_ID},
        idem_key="idem-normal-scope",
    )
    assert with_body.status_code == 200
    assert with_body.json()["scope_id"] == NORMAL_SCOPE_ID
    assert admin.get(path).json() == with_body.json()

    product_now = admin.get(f"{PRODUCTS_PATH}/{product['product_id']}").json()
    archive = admin.post(
        f"{PRODUCTS_PATH}/{product['product_id']}/archive",
        {"expected_revision": product_now["revision"]},
    )
    assert archive.status_code == 200
    archived_write = admin.put(
        path,
        {
            "template_version": "backpack-v1",
            "expected_revision": with_body.json()["revision"],
            "values": complete_values(),
        },
        idem_key="idem-after-archive",
    )
    assert archived_write.status_code == 409
    assert archived_write.json()["code"] == "ARCHIVED_IMMUTABLE"
    assert admin.get(path).json() == with_body.json()


def test_security_checks(admin: Admin) -> None:
    product = create_product(admin, "BP-SECURITY")
    path = draft_path(product["product_id"])
    body = {"template_version": "backpack-v1", "values": complete_values()}

    anonymous = TestClient(main.app)
    assert anonymous.get(TEMPLATE_PATH).status_code == 401
    assert anonymous.get(path).status_code == 401
    assert anonymous.put(
        path,
        json=body,
        headers={"Origin": ALLOWED_ORIGIN, main.IDEMPOTENCY_HEADER_NAME: "idem-anon"},
    ).status_code == 401

    no_idem = admin.put(path, body, idem_key=None)
    assert no_idem.status_code == 400
    no_csrf = admin.put(path, body, headers={main.CSRF_HEADER_NAME: ""})
    assert no_csrf.status_code == 403
    bad_origin = admin.put(path, body, headers={"Origin": "http://evil.example"})
    assert bad_origin.status_code == 403
