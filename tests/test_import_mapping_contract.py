"""报价表解析与映射模板契约测试（不需要 Docker）。

用内存替身替换会话、工作台、供应商与导入存储，按任务 11 的接口契约逐条断言。
"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

import app.imports as imports_module
import app.main as main
import app.mapping as mapping_module
import app.suppliers as suppliers_module
import app.workspace as workspace_module
from app.security import PBKDF2_ITERATIONS
from app.sessions import SessionRecord

ADMIN_USERNAME = "admin"
ADMIN_PASSWORD = "correct-horse-battery-staple"
ADMIN_SALT = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"
ALLOWED_ORIGIN = "http://127.0.0.1:5173"
ADMIN_PASSWORD_HASH = hashlib.pbkdf2_hmac(
    "sha256", ADMIN_PASSWORD.encode("utf-8"), ADMIN_SALT.encode("utf-8"), PBKDF2_ITERATIONS
).hex()

SESSION_PATH = "/api/v1/session"
SUPPLIERS_PATH = "/api/v1/suppliers"
PREVIEW_PATH = "/api/v1/imports/preview"
PRODUCTS_PATH = "/api/v1/products"


def build_xlsx(sheets: list[tuple[str, list[list[Any]]]]) -> bytes:
    """构造最小 XLSX；公式单元格写入 <f>，服务端不得执行。"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        relations: list[str] = []
        parts: list[tuple[str, str]] = []
        for index, (name, rows) in enumerate(sheets, start=1):
            relations.append(
                f'<Relationship Id="rId{index}" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
                f'Target="worksheets/sheet{index}.xml"/>'
            )
            row_xml: list[str] = []
            for row_number, row in enumerate(rows, start=1):
                cells: list[str] = []
                for column, value in enumerate(row, start=1):
                    ref = f"{mapping_module.column_letter(column)}{row_number}"
                    if value is None:
                        continue
                    if isinstance(value, str) and value.startswith("="):
                        cells.append(f'<c r="{ref}"><f>{value[1:]}</f><v>999</v></c>')
                    elif isinstance(value, (int, float)):
                        cells.append(f'<c r="{ref}"><v>{value}</v></c>')
                    else:
                        text = str(value).replace("&", "&amp;").replace("<", "&lt;")
                        cells.append(
                            f'<c r="{ref}" t="inlineStr"><is><t>{text}</t></is></c>'
                        )
                row_xml.append(f'<row r="{row_number}">' + "".join(cells) + "</row>")
            parts.append(
                (
                    f"xl/worksheets/sheet{index}.xml",
                    '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                    "<sheetData>" + "".join(row_xml) + "</sheetData></worksheet>",
                )
            )
        sheets_xml = "".join(
            f'<sheet name="{name}" sheetId="{index}" r:id="rId{index}"/>'
            for index, (name, _) in enumerate(sheets, start=1)
        )
        archive.writestr(
            "xl/workbook.xml",
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f"<sheets>{sheets_xml}</sheets></workbook>",
        )
        archive.writestr(
            "xl/_rels/workbook.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(relations)
            + "</Relationships>",
        )
        for path, xml in parts:
            archive.writestr(path, xml)
    return buffer.getvalue()


NON_STANDARD = build_xlsx(
    [
        (
            "报价表",
            [
                ["商家编码", "货品名称", "供货价", "价格", "备注"],
                ["A-1", "双肩包", 58.5, None, "=SUM(1,2)"],
                ["A-2", "托特包", 23, 30, ""],
            ],
        )
    ]
)
RENAMED = build_xlsx(
    [("报价表", [["商家编码", "货品名称", "供货价", "价格", "说明"], ["A-1", "x", 1, 2, 3]])]
)
ADDED = build_xlsx(
    [("报价表", [["商家编码", "货品名称", "供货价", "价格", "备注", "新列"], ["A-1", "x", 1, 2, 3, 4]])]
)
MISSING_KEY = build_xlsx(
    [("报价表", [["商家编码", "货品名称", "价格", "备注"], ["A-1", "x", 2, 3]])]
)
DUPLICATE_HEADERS = build_xlsx(
    [("报价表", [["货号", "货号", "拿货价"], ["A", "B", 10]])]
)


class FakeSessionStore:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    def create_session(self, token_digest: str, username: str, ttl_seconds: int) -> SessionRecord:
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

    def resolve_scope(self, scope_id: str | None) -> workspace_module.ScopeRecord | None:
        candidate = (scope_id or "").strip()
        if not candidate or candidate == workspace_module.NORMAL_SCOPE_ID:
            return workspace_module.normal_scope()
        return None

    def load_idempotency(self, namespace: str, idem_key: str):
        row = self.records.get((namespace, idem_key))
        if row is None:
            return None
        return workspace_module.IdempotencyRecord(
            fingerprint=row["fingerprint"], status_code=row["status_code"], body=json.loads(row["body"])
        )

    def save_idempotency(self, namespace: str, idem_key: str, fingerprint: str, status_code: int, body: dict[str, Any]):
        key = (namespace, idem_key)
        if key not in self.records:
            self.records[key] = {
                "fingerprint": fingerprint,
                "status_code": status_code,
                "body": json.dumps(body, ensure_ascii=False, sort_keys=True),
            }
        loaded = self.load_idempotency(namespace, idem_key)
        assert loaded is not None
        return loaded


class FakeSuppliers:
    SupplierStoreError = suppliers_module.SupplierStoreError

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], Any] = {}
        self._counter = 0

    def create_supplier(self, scope_id: str, name: str, description: str | None = None):
        self._counter += 1
        supplier_id = f"sup-{self._counter:04d}"
        now = datetime.now(timezone.utc)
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
        self.rows[(scope_id, supplier_id)] = record
        return record

    def get_supplier(self, scope_id: str, supplier_id: str):
        return self.rows.get((scope_id, (supplier_id or "").strip()))


class FakeImports:
    ImportStoreError = imports_module.ImportStoreError
    InvalidCursorError = imports_module.InvalidCursorError

    def __init__(self) -> None:
        self.previews: dict[tuple[str, str], Any] = {}
        self.templates: list[Any] = []
        self._counter = 0

    def next_preview_revision(self, scope_id: str, supplier_id: str, asset_id: str) -> int:
        return sum(
            1
            for record in self.previews.values()
            if record.scope_id == scope_id
            and record.supplier_id == supplier_id
            and record.asset_id == asset_id
        ) + 1

    def insert_preview(self, record):
        self.previews[(record.scope_id, record.preview_id)] = record
        return record

    def get_preview(self, scope_id: str, preview_id: str):
        return self.previews.get((scope_id, (preview_id or "").strip()))

    def latest_template(self, scope_id: str, supplier_id: str, header_fingerprint: str):
        matches = [
            record
            for record in self.templates
            if record.scope_id == scope_id
            and record.supplier_id == supplier_id
            and record.header_fingerprint == header_fingerprint
            and record.status == imports_module.CONFIRMED_STATUS
        ]
        return max(matches, key=lambda item: item.version) if matches else None

    def latest_template_for_supplier(self, scope_id: str, supplier_id: str):
        matches = [
            record
            for record in self.templates
            if record.scope_id == scope_id and record.supplier_id == supplier_id
        ]
        return matches[-1] if matches else None

    def templates_for_fingerprint(self, scope_id: str, supplier_id: str, header_fingerprint: str):
        return [
            record
            for record in self.templates
            if record.scope_id == scope_id
            and record.supplier_id == supplier_id
            and record.header_fingerprint == header_fingerprint
        ]

    def next_template_version(self, scope_id: str, supplier_id: str, header_fingerprint: str) -> int:
        return len(self.templates_for_fingerprint(scope_id, supplier_id, header_fingerprint)) + 1

    def insert_template(self, record):
        self.templates.append(record)
        return record

    def list_templates(self, scope_id: str, supplier_id: str, header_fingerprint, cursor, limit):
        items = [
            record
            for record in self.templates
            if record.scope_id == scope_id
            and record.supplier_id == supplier_id
            and (not header_fingerprint or record.header_fingerprint == header_fingerprint)
        ]
        items.sort(key=lambda item: (item.created_at, item.template_id))
        return items[: int(limit)], None


@dataclass
class Admin:
    client: TestClient
    csrf: str

    def post(self, path: str, body: dict[str, Any], idem_key: str | None = "idem-default"):
        headers = {"Origin": ALLOWED_ORIGIN, main.CSRF_HEADER_NAME: self.csrf}
        if idem_key is not None:
            headers[main.IDEMPOTENCY_HEADER_NAME] = idem_key
        return self.client.post(path, json=body, headers=headers)

    def get(self, path: str, params: dict[str, str] | None = None):
        return self.client.get(path, params=params)


@pytest.fixture()
def admin(monkeypatch: pytest.MonkeyPatch) -> Iterator[Admin]:
    sessions = FakeSessionStore()
    workspace = FakeWorkspace()
    fake_suppliers = FakeSuppliers()
    fake_imports = FakeImports()
    monkeypatch.setattr(main, "create_session", sessions.create_session)
    monkeypatch.setattr(main, "load_session", sessions.load_session)
    monkeypatch.setattr(main, "revoke_session", sessions.revoke_session)
    monkeypatch.setattr(main, "workspace", workspace)
    monkeypatch.setattr(main, "suppliers", fake_suppliers)
    # 导入模块按 use_backend 替换持久化后端：接口层仍调用模块级函数，
    # 内存替身只需实现后端方法，模块函数本身不替换。
    imports_module.use_backend(fake_imports)
    monkeypatch.setattr(main, "assets", _FakeAssets())
    monkeypatch.setenv("LISTAI_ADMIN_USERNAME", ADMIN_USERNAME)
    monkeypatch.setenv("LISTAI_ADMIN_PASSWORD_SALT", ADMIN_SALT)
    monkeypatch.setenv("LISTAI_ADMIN_PASSWORD_HASH", ADMIN_PASSWORD_HASH)
    monkeypatch.setenv("LISTAI_ALLOWED_ORIGIN", ALLOWED_ORIGIN)
    main.login_throttle.reset_all()
    client = TestClient(main.app)
    login = client.post(SESSION_PATH, json={"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD})
    assert login.status_code == 200
    csrf = client.get(SESSION_PATH).json()["csrf_token"]
    admin = Admin(client=client, csrf=csrf)
    admin.suppliers = fake_suppliers  # type: ignore[attr-defined]
    admin.imports = fake_imports  # type: ignore[attr-defined]
    try:
        yield admin
    finally:
        imports_module.use_backend(None)
        main.login_throttle.reset_all()


class _FakeAsset:
    def __init__(self, asset_id: str, scope_id: str, data: bytes) -> None:
        self.asset_id = asset_id
        self.scope_id = scope_id
        self.data = data


class _FakeAssets:
    AssetStoreError = RuntimeError

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], _FakeAsset] = {}

    def add(self, scope_id: str, asset_id: str, data: bytes) -> None:
        self.rows[(scope_id, asset_id)] = _FakeAsset(asset_id, scope_id, data)

    def get_asset(self, scope_id: str, asset_id: str):
        return self.rows.get((scope_id, asset_id))

    def read_asset_content(self, record) -> bytes:
        return record.data


def _register_asset(admin: Admin, asset_id: str, data: bytes) -> str:
    main.assets.add("normal", asset_id, data)
    return asset_id


def _create_supplier(admin: Admin, name: str) -> str:
    record = admin.suppliers.create_supplier("normal", name)
    return record.supplier_id


def test_non_standard_headers_save_and_reuse(admin: Admin) -> None:
    supplier_id = _create_supplier(admin, "供应商甲")
    asset_id = _register_asset(admin, "ast-0001", NON_STANDARD)

    first = admin.post(
        PREVIEW_PATH,
        {
            "supplier_id": supplier_id,
            "asset_ids": [asset_id],
            "mapping": {
                "商家编码": "supplier_sku_code",
                "供货价": "supplier_purchase_price",
                "价格": None,
            },
            "mode": "incremental",
        },
        "idem-preview-1",
    )
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["preview_id"] and body["revision"] >= 1
    assert len(body["header_fingerprint"]) == 64
    headers = {item["raw_header"]: item for item in body["sheets"][0]["headers"]}
    assert headers["商家编码"]["decision"] == "manual" and headers["商家编码"]["confirmed"] is True
    assert headers["货品名称"]["decision"] == "rule" and headers["货品名称"]["confirmed"] is False
    assert headers["价格"]["decision"] == "manual"
    assert body["template"]["applied"] is False and body["template"]["template_id"] is None
    samples = body["sheets"][0]["sample_rows"]
    assert samples[0]["cells"][2]["raw_value"] == 58.5
    assert samples[0]["cells"][3]["raw_value"] is None
    assert samples[0]["cells"][4]["raw_value"] == "=SUM(1,2)"

    saved = admin.post(
        f"{SUPPLIERS_PATH}/{supplier_id}/mapping-templates",
        {
            "preview_id": body["preview_id"],
            "mapping": {
                "商家编码": "supplier_sku_code",
                "货品名称": "product_name",
                "供货价": "supplier_purchase_price",
                "价格": None,
                "备注": None,
            },
        },
        "idem-save-1",
    )
    assert saved.status_code == 201, saved.text
    assert saved.json()["version"] == 1 and saved.json()["status"] == "confirmed"

    again = admin.post(
        PREVIEW_PATH,
        {"supplier_id": supplier_id, "asset_ids": [asset_id], "mode": "incremental"},
        "idem-preview-2",
    )
    assert again.status_code == 200, again.text
    reused = again.json()
    assert reused["template"]["applied"] is True
    assert reused["template"]["template_id"] == saved.json()["template_id"]
    decisions = {item["raw_header"]: item for item in reused["sheets"][0]["headers"]}
    assert decisions["商家编码"]["decision"] == "template"
    assert decisions["商家编码"]["confirmed"] is True
    assert decisions["货品名称"]["decision"] == "template"


def test_other_supplier_never_reuses_template(admin: Admin) -> None:
    first_supplier = _create_supplier(admin, "供应商甲")
    second_supplier = _create_supplier(admin, "供应商乙")
    asset_id = _register_asset(admin, "ast-0001", NON_STANDARD)

    preview = admin.post(
        PREVIEW_PATH,
        {"supplier_id": first_supplier, "asset_ids": [asset_id], "mode": "incremental"},
        "idem-preview-1",
    ).json()
    admin.post(
        f"{SUPPLIERS_PATH}/{first_supplier}/mapping-templates",
        {
            "preview_id": preview["preview_id"],
            "mapping": {
                "商家编码": "supplier_sku_code",
                "货品名称": "product_name",
                "供货价": "supplier_purchase_price",
                "价格": None,
                "备注": None,
            },
        },
        "idem-save-1",
    )
    other = admin.post(
        PREVIEW_PATH,
        {"supplier_id": second_supplier, "asset_ids": [asset_id], "mode": "incremental"},
        "idem-preview-2",
    )
    assert other.status_code == 200
    assert other.json()["template"]["applied"] is False
    assert other.json()["template"]["template_id"] is None
    assert all(
        item["decision"] != "template" for item in other.json()["sheets"][0]["headers"]
    )


def test_renamed_added_and_missing_columns_reprompt(admin: Admin) -> None:
    supplier_id = _create_supplier(admin, "供应商甲")
    asset_id = _register_asset(admin, "ast-0001", NON_STANDARD)
    preview = admin.post(
        PREVIEW_PATH,
        {"supplier_id": supplier_id, "asset_ids": [asset_id], "mode": "incremental"},
        "idem-preview-1",
    ).json()
    admin.post(
        f"{SUPPLIERS_PATH}/{supplier_id}/mapping-templates",
        {
            "preview_id": preview["preview_id"],
            "mapping": {
                "商家编码": "supplier_sku_code",
                "货品名称": "product_name",
                "供货价": "supplier_purchase_price",
                "价格": None,
                "备注": None,
            },
        },
        "idem-save-1",
    )

    for asset_key, data, check in (
        ("ast-0002", RENAMED, "renamed"),
        ("ast-0003", ADDED, "added"),
        ("ast-0004", MISSING_KEY, "missing"),
    ):
        other_asset = _register_asset(admin, asset_key, data)
        response = admin.post(
            PREVIEW_PATH,
            {"supplier_id": supplier_id, "asset_ids": [other_asset], "mode": "incremental"},
            f"idem-{asset_key}",
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["template"]["applied"] is False
        assert all(item["decision"] != "template" for item in body["sheets"][0]["headers"])
        if check == "renamed":
            assert body["template"]["renamed_columns"] == [{"from": "备注", "to": "说明"}]
        elif check == "added":
            assert body["template"]["added_columns"] == ["新列"]
        else:
            assert "供货价" in body["template"]["missing_columns"]
            assert any(
                item["code"] == "MISSING_KEY_COLUMN" for item in body["pending_items"]
            )


def test_price_and_duplicate_mapping_are_rejected(admin: Admin) -> None:
    supplier_id = _create_supplier(admin, "供应商甲")
    asset_id = _register_asset(admin, "ast-0005", DUPLICATE_HEADERS)

    duplicate = admin.post(
        PREVIEW_PATH,
        {
            "supplier_id": supplier_id,
            "asset_ids": [asset_id],
            "mapping": {
                "报价表!货号": "supplier_sku_code",
                "拿货价": "supplier_purchase_price",
            },
            "mode": "incremental",
        },
        "idem-dup",
    )
    assert duplicate.status_code == 422, duplicate.text
    assert duplicate.json()["code"] == "DUPLICATE_MAPPING"

    price_asset = _register_asset(admin, "ast-0006", build_xlsx(
        [("报价表", [["货号", "拿货价", "建议零售价"], ["A", 10, 20]])]
    ))
    wrong_price = admin.post(
        PREVIEW_PATH,
        {
            "supplier_id": supplier_id,
            "asset_ids": [price_asset],
            "mapping": {"拿货价": "retail_price_usd"},
            "mode": "incremental",
        },
        "idem-price",
    )
    assert wrong_price.status_code == 422
    assert wrong_price.json()["code"] == "INVALID_PRICE_MAPPING"
    assert wrong_price.json()["field_errors"]

    unknown = admin.post(
        PREVIEW_PATH,
        {
            "supplier_id": supplier_id,
            "asset_ids": [price_asset],
            "mapping": {"不存在的表头": "product_name"},
            "mode": "incremental",
        },
        "idem-unknown",
    )
    assert unknown.status_code == 422 and unknown.json()["code"] == "UNKNOWN_HEADER"


def test_missing_key_column_blocks_template(admin: Admin) -> None:
    supplier_id = _create_supplier(admin, "供应商甲")
    asset_id = _register_asset(admin, "ast-0007", NON_STANDARD)
    preview = admin.post(
        PREVIEW_PATH,
        {"supplier_id": supplier_id, "asset_ids": [asset_id], "mode": "incremental"},
        "idem-preview-1",
    ).json()
    blocked = admin.post(
        f"{SUPPLIERS_PATH}/{supplier_id}/mapping-templates",
        {
            "preview_id": preview["preview_id"],
            "mapping": {
                "商家编码": "supplier_sku_code",
                "货品名称": "product_name",
                "供货价": None,
                "价格": None,
                "备注": None,
            },
        },
        "idem-save-blocked",
    )
    assert blocked.status_code == 422
    assert blocked.json()["code"] == "MISSING_KEY_COLUMN"
    assert admin.imports.templates == []


def test_idempotent_replay_and_scope_isolation(admin: Admin) -> None:
    supplier_id = _create_supplier(admin, "供应商甲")
    asset_id = _register_asset(admin, "ast-0001", NON_STANDARD)
    body = {"supplier_id": supplier_id, "asset_ids": [asset_id], "mode": "incremental"}

    first = admin.post(PREVIEW_PATH, body, "idem-same")
    replay = admin.post(PREVIEW_PATH, body, "idem-same")
    assert first.status_code == 200 and replay.status_code == 200
    assert first.json()["preview_id"] == replay.json()["preview_id"]

    conflict = admin.post(
        PREVIEW_PATH, {**body, "mode": "full"}, "idem-same"
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"

    other_scope = admin.post(
        PREVIEW_PATH, {**body, "scope_id": "scope-other"}, "idem-other-scope"
    )
    assert other_scope.status_code == 404
    assert other_scope.json()["code"] == "SUPPLIER_NOT_FOUND"

    missing_asset = admin.post(
        PREVIEW_PATH,
        {"supplier_id": supplier_id, "asset_ids": ["ast-missing"], "mode": "incremental"},
        "idem-missing-asset",
    )
    assert missing_asset.status_code == 404
    assert missing_asset.json()["code"] == "ASSET_NOT_FOUND"


def test_duplicate_headers_cannot_bypass_mapping_validation(admin: Admin) -> None:
    """同一工作表内的重复表头共用一个映射键：预览与保存都必须按列拒绝重复映射。"""
    supplier_id = _create_supplier(admin, "供应商甲")
    asset_id = _register_asset(admin, "ast-0008", DUPLICATE_HEADERS)

    preview = admin.post(
        PREVIEW_PATH,
        {"supplier_id": supplier_id, "asset_ids": [asset_id], "mode": "incremental"},
        "idem-preview-dup",
    )
    assert preview.status_code == 200, preview.text
    preview_id = preview.json()["preview_id"]

    for key, idem in (("报价表!货号", "idem-save-dup-qualified"), ("货号", "idem-save-dup-bare")):
        blocked = admin.post(
            f"{SUPPLIERS_PATH}/{supplier_id}/mapping-templates",
            {
                "preview_id": preview_id,
                "mapping": {key: "supplier_sku_code", "拿货价": "supplier_purchase_price"},
            },
            idem,
        )
        assert blocked.status_code == 422, blocked.text
        assert blocked.json()["code"] == "DUPLICATE_MAPPING"
        assert admin.imports.templates == []

    again = admin.post(
        PREVIEW_PATH,
        {"supplier_id": supplier_id, "asset_ids": [asset_id], "mode": "incremental"},
        "idem-preview-dup-again",
    )
    assert again.status_code == 200, again.text
    assert again.json()["template"]["applied"] is False
    assert all(
        item["decision"] != "template" for item in again.json()["sheets"][0]["headers"]
    )


def test_mapping_stage_creates_no_products(admin: Admin) -> None:
    supplier_id = _create_supplier(admin, "供应商甲")
    asset_id = _register_asset(admin, "ast-0001", NON_STANDARD)
    before = admin.get(PRODUCTS_PATH).status_code
    admin.post(
        PREVIEW_PATH,
        {"supplier_id": supplier_id, "asset_ids": [asset_id], "mode": "incremental"},
        "idem-preview-1",
    )
    after = admin.get(PRODUCTS_PATH).status_code
    assert before == after
    assert admin.imports.templates == []
