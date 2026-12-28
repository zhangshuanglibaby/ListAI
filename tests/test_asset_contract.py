"""本地资料暂存与受控预览契约测试（不需要 Docker）。

用内存替身替换会话、工作台与资料登记后端，资料内容仍然真实写入临时私有目录，
因此格式校验、身份生成、范围过滤、受控内容流与清理行为都按真实代码路径断言。
"""

from __future__ import annotations

import dataclasses
import hashlib
import io
import json
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

import app.assets as assets_module
import app.main as main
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
DEMOS_PATH = "/api/v1/demos"
ASSETS_PATH = "/api/v1/assets"

XLSX_MIME = assets_module.XLSX_MIME
TEXT_MIME = assets_module.TEXT_MIME
PNG_MIME = assets_module.PNG_MIME

CONTENT_TYPES_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" '
    'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/xl/workbook.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
    '<Override PartName="/xl/worksheets/sheet1.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
    "</Types>"
)

WORKBOOK_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets>'
    "</workbook>"
)

SHEET_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    '<sheetData>'
    '<row r="1"><c r="A1" t="inlineStr"><is><t>sku</t></is></c>'
    '<c r="B1" t="inlineStr"><is><t>name</t></is></c></row>'
    '<row r="2"><c r="A2" t="inlineStr"><is><t>BP-001</t></is></c>'
    '<c r="B2" t="inlineStr"><is><t>双肩背包 20L</t></is></c></row>'
    "</sheetData></worksheet>"
)


def build_xlsx() -> bytes:
    """最小 XLSX：一个工作表、一行表头与一行数据。"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", CONTENT_TYPES_XML)
        archive.writestr("_rels/.rels", '<?xml version="1.0"?><Relationships/>')
        archive.writestr("xl/workbook.xml", WORKBOOK_XML)
        archive.writestr("xl/_rels/workbook.xml.rels", '<?xml version="1.0"?><Relationships/>')
        archive.writestr("xl/worksheets/sheet1.xml", SHEET_XML)
    return buffer.getvalue()


XLSX_BYTES = build_xlsx()
TEXT_BYTES = "第一段中文资料\n供应商报价单\n".encode("utf-8")
SECOND_TEXT_BYTES = "第二段中文资料\n".encode("utf-8")
PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\x0d"
    b"IHDR"
    b"\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00"
    b"\x1f\x15\xc4\x89"
    b"\x00\x00\x00\x00IEND\xaeB\x60\x82"
)
EXE_BYTES = b"MZ\x90\x00\x03\x00\x00\x00\x04\x00\x00\x00\xff\xff\x00\x00"
SCRIPT_TEXT_BYTES = "<script>alert(1)</script>".encode("utf-8")
OVERSIZED_BYTES = b"a" * (assets_module.MAX_BYTES + 1)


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
    """内存工作台存储：范围隔离、按范围重置与幂等记录。"""

    WorkspaceStoreError = workspace_module.WorkspaceStoreError

    def __init__(self) -> None:
        self.demos: dict[str, dict[str, str]] = {}
        self.samples: dict[str, list[str]] = {}
        self.records: dict[tuple[str, str], dict[str, Any]] = {}
        self.reset_calls: list[str] = []
        self._counter = 0

    def modules_payload(self) -> list[dict[str, Any]]:
        return workspace_module.modules_payload()

    def _demo_by_scope(self, scope_id: str) -> dict[str, str] | None:
        for demo in self.demos.values():
            if demo["scope_id"] == scope_id:
                return demo
        return None

    def resolve_scope(
        self, scope_id: str | None
    ) -> workspace_module.ScopeRecord | None:
        candidate = (scope_id or "").strip()
        if not candidate or candidate == workspace_module.NORMAL_SCOPE_ID:
            return workspace_module.normal_scope()
        demo = self._demo_by_scope(candidate)
        if demo is None:
            return None
        return workspace_module.ScopeRecord(
            scope_id=demo["scope_id"],
            kind=workspace_module.DEMO_SCOPE_KIND,
            name=demo["name"],
            demo_id=demo["demo_id"],
        )

    def get_demo(self, demo_id: str) -> workspace_module.ScopeRecord | None:
        demo = self.demos.get((demo_id or "").strip())
        if demo is None:
            return None
        return workspace_module.ScopeRecord(
            scope_id=demo["scope_id"],
            kind=workspace_module.DEMO_SCOPE_KIND,
            name=demo["name"],
            demo_id=demo["demo_id"],
        )

    def list_scopes(self) -> list[workspace_module.ScopeRecord]:
        demos = [
            workspace_module.ScopeRecord(
                scope_id=demo["scope_id"],
                kind=workspace_module.DEMO_SCOPE_KIND,
                name=demo["name"],
                demo_id=demo["demo_id"],
            )
            for demo in self.demos.values()
        ]
        return [workspace_module.normal_scope(), *demos]

    def create_demo(self, name: str) -> workspace_module.DemoRecord:
        self._counter += 1
        demo_id = f"demo-{self._counter:04d}"
        scope_id = f"scope-{self._counter:04d}"
        files = tuple(workspace_module.SAMPLE_FILE_NAMES)
        self.demos[demo_id] = {
            "demo_id": demo_id,
            "scope_id": scope_id,
            "name": name,
        }
        self.samples[scope_id] = list(files)
        return workspace_module.DemoRecord(
            demo_id=demo_id, scope_id=scope_id, name=name, files=files
        )

    def list_samples(self, scope_id: str) -> list[str]:
        if (scope_id or "").strip() == workspace_module.NORMAL_SCOPE_ID:
            return []
        return list(self.samples.get(scope_id, []))

    def count_scope_data(self, scope_id: str) -> dict[str, int]:
        impact = {field: 0 for field in workspace_module.IMPACT_FIELDS}
        if (scope_id or "").strip() == workspace_module.NORMAL_SCOPE_ID:
            return impact
        impact["sample_files"] = len(self.samples.get(scope_id, []))
        return impact

    def reset_scope(self, scope_id: str) -> dict[str, int]:
        candidate = (scope_id or "").strip()
        if not candidate or candidate == workspace_module.NORMAL_SCOPE_ID:
            raise ValueError("normal scope cannot be reset")
        impact = self.count_scope_data(candidate)
        self.samples[candidate] = []
        self.reset_calls.append(candidate)
        return impact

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
        loaded = self.load_idempotency(namespace, idem_key)
        assert loaded is not None
        return loaded


class FakeAssetBackend:
    """内存资料登记后端，语义与 assets / asset_cleanup_tasks 表一致。"""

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
        items = [
            record
            for record in self.rows.values()
            if not record.referenced
            and record.status == assets_module.STAGED_STATUS
            and record.purpose != assets_module.PURPOSE_TEST_SET
            and record.expires_at is not None
            and record.expires_at <= now
        ]
        return items[: int(limit)]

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


@dataclass
class Admin:
    client: TestClient
    csrf: str

    def get(self, path: str, params: dict[str, str] | None = None):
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

    def upload(
        self,
        *,
        filename: str,
        content: bytes,
        content_type: str,
        purpose: str = "import_source",
        scope_id: str | None = None,
        idem_key: str | None = "idem-upload",
        headers: dict[str, str] | None = None,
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
        if headers:
            merged.update(headers)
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
def fake_backend() -> Iterator[FakeAssetBackend]:
    backend = FakeAssetBackend()
    assets_module.use_backend(backend)
    try:
        yield backend
    finally:
        assets_module.use_backend(None)


@pytest.fixture()
def fake_workspace(monkeypatch: pytest.MonkeyPatch) -> FakeWorkspace:
    fake = FakeWorkspace()
    monkeypatch.setattr(main, "workspace", fake)
    return fake


@pytest.fixture()
def admin(
    monkeypatch: pytest.MonkeyPatch,
    fake_workspace: FakeWorkspace,
    fake_backend: FakeAssetBackend,
    private_root: Path,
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


def create_demo(admin: Admin, name: str, idem_key: str) -> dict[str, Any]:
    response = admin.post(DEMOS_PATH, {"name": name}, idem_key)
    assert response.status_code == 201, response.text
    return response.json()


# --- 上传 -------------------------------------------------------------


def test_upload_returns_server_generated_identity_and_digest(
    admin: Admin, fake_backend: FakeAssetBackend, private_root: Path
) -> None:
    response = admin.upload(
        filename="供应商报价.xlsx",
        content=XLSX_BYTES,
        content_type=XLSX_MIME,
        idem_key="idem-xlsx",
    )
    assert response.status_code == 201, response.text
    payload = response.json()

    assert isinstance(payload["asset_id"], str) and payload["asset_id"]
    assert assets_module.is_valid_asset_id(payload["asset_id"])
    assert payload["digest"] == hashlib.sha256(XLSX_BYTES).hexdigest()
    assert len(payload["digest"]) == 64
    assert payload["purpose"] == "import_source"
    assert payload["original_filename"] == "供应商报价.xlsx"
    assert payload["size_bytes"] == len(XLSX_BYTES)
    assert payload["mime_type"] == XLSX_MIME
    assert payload["scope_id"] == workspace_module.NORMAL_SCOPE_ID
    assert payload["status"] == "staged"

    # 响应只展示身份、摘要与原文件名，不含磁盘地址或存储键
    record = fake_backend.rows[payload["asset_id"]]
    assert record.storage_key not in response.text
    assert str(private_root) not in response.text


def test_same_name_different_content_gets_distinct_identities(
    admin: Admin,
) -> None:
    first = admin.upload(
        filename="报价.txt",
        content=TEXT_BYTES,
        content_type=TEXT_MIME,
        idem_key="idem-name-a",
    )
    second = admin.upload(
        filename="报价.txt",
        content=SECOND_TEXT_BYTES,
        content_type=TEXT_MIME,
        idem_key="idem-name-b",
    )
    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["asset_id"] != second.json()["asset_id"]
    assert first.json()["digest"] != second.json()["digest"]


def test_identical_content_in_same_scope_is_not_duplicated(
    admin: Admin, fake_backend: FakeAssetBackend
) -> None:
    first = admin.upload(
        filename="报价.txt",
        content=TEXT_BYTES,
        content_type=TEXT_MIME,
        idem_key="idem-dup-a",
    )
    second = admin.upload(
        filename="另一个文件名.txt",
        content=TEXT_BYTES,
        content_type=TEXT_MIME,
        idem_key="idem-dup-b",
    )
    assert first.status_code == 201 and second.status_code == 201
    assert second.json()["asset_id"] == first.json()["asset_id"]
    assert second.json()["digest"] == first.json()["digest"]
    assert len(fake_backend.rows) == 1


def test_replay_returns_original_result_and_conflict_on_other_content(
    admin: Admin, fake_backend: FakeAssetBackend
) -> None:
    first = admin.upload(
        filename="报价.txt",
        content=TEXT_BYTES,
        content_type=TEXT_MIME,
        idem_key="idem-replay",
    )
    assert first.status_code == 201

    replay = admin.upload(
        filename="报价.txt",
        content=TEXT_BYTES,
        content_type=TEXT_MIME,
        idem_key="idem-replay",
    )
    assert replay.status_code == 201
    assert replay.json() == first.json()

    conflict = admin.upload(
        filename="报价.txt",
        content=SECOND_TEXT_BYTES,
        content_type=TEXT_MIME,
        idem_key="idem-replay",
    )
    assert conflict.status_code == 409
    assert len(fake_backend.rows) == 1


def test_oversized_upload_is_rejected_without_staging(
    admin: Admin, fake_backend: FakeAssetBackend
) -> None:
    response = admin.upload(
        filename="超大.txt",
        content=OVERSIZED_BYTES,
        content_type=TEXT_MIME,
        idem_key="idem-oversize",
    )
    assert response.status_code == 413
    assert response.json().get("code") == "ASSET_TOO_LARGE"
    assert fake_backend.rows == {}


def test_unsupported_and_forged_formats_are_rejected(
    admin: Admin, fake_backend: FakeAssetBackend
) -> None:
    # 声明为文本但内容是 PNG：伪造格式
    forged = admin.upload(
        filename="伪造.txt",
        content=PNG_BYTES,
        content_type=TEXT_MIME,
        idem_key="idem-forged",
    )
    assert forged.status_code == 415
    assert forged.json().get("code") == "ASSET_FORMAT_REJECTED"

    # 可执行文件：声明类型不支持
    executable = admin.upload(
        filename="安装包.exe",
        content=EXE_BYTES,
        content_type="application/x-msdownload",
        idem_key="idem-exe",
    )
    assert executable.status_code == 415
    assert executable.json().get("code") == "ASSET_FORMAT_REJECTED"

    # 声明为文本但内容是可执行文件头
    disguised = admin.upload(
        filename="伪装.txt",
        content=EXE_BYTES,
        content_type=TEXT_MIME,
        idem_key="idem-disguised",
    )
    assert disguised.status_code == 415
    assert disguised.json().get("code") == "ASSET_FORMAT_REJECTED"

    # 含主动脚本标记的文本
    scripted = admin.upload(
        filename="脚本.txt",
        content=SCRIPT_TEXT_BYTES,
        content_type=TEXT_MIME,
        idem_key="idem-script",
    )
    assert scripted.status_code == 415
    assert scripted.json().get("code") == "ASSET_FORMAT_REJECTED"

    assert fake_backend.rows == {}


def test_image_upload_is_accepted(admin: Admin) -> None:
    response = admin.upload(
        filename="图片.png",
        content=PNG_BYTES,
        content_type=PNG_MIME,
        idem_key="idem-png",
    )
    assert response.status_code == 201, response.text
    assert response.json()["mime_type"] == PNG_MIME


def test_upload_requires_session_idempotency_key_and_write_guards(
    admin: Admin,
) -> None:
    missing_key = admin.upload(
        filename="报价.txt",
        content=TEXT_BYTES,
        content_type=TEXT_MIME,
        idem_key=None,
    )
    assert missing_key.status_code == 400

    missing_csrf = admin.client.post(
        ASSETS_PATH,
        data={"purpose": "import_source"},
        files={"file": ("报价.txt", TEXT_BYTES, TEXT_MIME)},
        headers={
            "Origin": ALLOWED_ORIGIN,
            main.IDEMPOTENCY_HEADER_NAME: "idem-guard",
        },
    )
    assert missing_csrf.status_code == 403

    bad_origin = admin.upload(
        filename="报价.txt",
        content=TEXT_BYTES,
        content_type=TEXT_MIME,
        idem_key="idem-guard",
        headers={"Origin": "https://evil.example"},
    )
    assert bad_origin.status_code == 403

    anonymous = TestClient(main.app)
    anonymous.cookies.clear()
    unauthenticated = anonymous.post(
        ASSETS_PATH,
        data={"purpose": "import_source"},
        files={"file": ("报价.txt", TEXT_BYTES, TEXT_MIME)},
        headers={
            "Origin": ALLOWED_ORIGIN,
            main.IDEMPOTENCY_HEADER_NAME: "idem-anon",
        },
    )
    assert unauthenticated.status_code == 401


def test_invalid_purpose_and_scope_are_rejected(admin: Admin) -> None:
    bad_purpose = admin.upload(
        filename="报价.txt",
        content=TEXT_BYTES,
        content_type=TEXT_MIME,
        purpose="unknown_purpose",
        idem_key="idem-purpose",
    )
    assert bad_purpose.status_code == 400

    bad_scope = admin.upload(
        filename="报价.txt",
        content=TEXT_BYTES,
        content_type=TEXT_MIME,
        scope_id="../../etc",
        idem_key="idem-scope",
    )
    assert bad_scope.status_code == 400


# --- 读取 -------------------------------------------------------------


def test_metadata_and_content_stream_are_scoped_and_controlled(
    admin: Admin, private_root: Path
) -> None:
    demo = create_demo(admin, "演示实例甲", "idem-demo-a")
    scope_id = demo["scope_id"]

    uploaded = admin.upload(
        filename="报价.xlsx",
        content=XLSX_BYTES,
        content_type=XLSX_MIME,
        scope_id=scope_id,
        idem_key="idem-scoped",
    )
    assert uploaded.status_code == 201, uploaded.text
    asset_id = uploaded.json()["asset_id"]
    digest = uploaded.json()["digest"]

    # 默认范围读不到其他范围的资料
    cross = admin.get(f"{ASSETS_PATH}/{asset_id}")
    assert cross.status_code == 404
    assert cross.json().get("code") == "ASSET_NOT_FOUND"

    cross_content = admin.get(f"{ASSETS_PATH}/{asset_id}/content")
    assert cross_content.status_code == 404
    assert cross_content.json().get("code") == "ASSET_NOT_FOUND"

    # 指定该资料自己的范围后可读
    metadata = admin.get(f"{ASSETS_PATH}/{asset_id}", {"scope_id": scope_id})
    assert metadata.status_code == 200
    assert metadata.json() == uploaded.json()

    content = admin.get(
        f"{ASSETS_PATH}/{asset_id}/content", {"scope_id": scope_id}
    )
    assert content.status_code == 200
    assert content.history == []
    assert content.headers["content-type"] == XLSX_MIME
    assert "attachment" in content.headers["content-disposition"]
    assert content.headers["x-content-digest"] == digest
    assert content.content == XLSX_BYTES

    # 响应头与响应体都不出现磁盘地址
    assert str(private_root) not in str(content.headers)
    assert str(private_root).encode("utf-8") not in content.content


def test_content_requires_admin_session(admin: Admin) -> None:
    uploaded = admin.upload(
        filename="报价.txt",
        content=TEXT_BYTES,
        content_type=TEXT_MIME,
        idem_key="idem-session",
    )
    asset_id = uploaded.json()["asset_id"]

    anonymous = TestClient(main.app)
    anonymous.cookies.clear()
    assert anonymous.get(f"{ASSETS_PATH}/{asset_id}").status_code == 401
    assert anonymous.get(f"{ASSETS_PATH}/{asset_id}/content").status_code == 401


def test_path_traversal_identifiers_are_rejected(admin: Admin) -> None:
    # 编码后的分隔符不会被客户端折叠，会真正到达服务端：必须按资料不存在处理
    for candidate in (
        "..%2F..%2Fetc",
        "ast-0001%2F..%2F..%2Fetc",
        "..%2F..%2F..%2Fetc%2Fpasswd",
    ):
        response = admin.get(f"{ASSETS_PATH}/{candidate}")
        assert response.status_code == 404, candidate
        assert response.json().get("code") == "ASSET_NOT_FOUND", candidate

    # 未编码的点段会被 httpx 在客户端折叠成 /api/v1/etc，请求不会命中任何资料路由，
    # 只能断言被拒绝（404），不断言错误码（框架默认 404 响应体不含 code）。
    folded = admin.get(f"{ASSETS_PATH}/ast-0001/../../etc")
    assert folded.status_code == 404

    folded_content = admin.get(f"{ASSETS_PATH}/ast-0001/../../etc/content")
    assert folded_content.status_code == 404

    # 服务端身份校验本身拒绝任何含分隔符或 .. 的值
    for invalid in (
        "ast-0001",
        "../../etc",
        "ast-0001/../../etc",
        "ast-0001\\..\\etc",
        "",
        None,
    ):
        assert assets_module.is_valid_asset_id(invalid) is False


def test_symlinked_storage_is_never_read(
    admin: Admin, fake_backend: FakeAssetBackend, private_root: Path
) -> None:
    uploaded = admin.upload(
        filename="报价.txt",
        content=TEXT_BYTES,
        content_type=TEXT_MIME,
        idem_key="idem-symlink",
    )
    asset_id = uploaded.json()["asset_id"]
    record = fake_backend.rows[asset_id]

    outside = private_root / "outside.bin"
    outside.write_bytes(b"outside-secret")
    blob = private_root / "assets" / record.storage_key
    blob.unlink()
    blob.symlink_to(outside)

    response = admin.get(f"{ASSETS_PATH}/{asset_id}/content")
    assert response.status_code == 404
    assert response.json().get("code") == "ASSET_NOT_FOUND"


# --- 暂存清理 ---------------------------------------------------------


def test_reset_clears_unreferenced_files_but_keeps_shared_content(
    admin: Admin,
) -> None:
    demo = create_demo(admin, "演示实例甲", "idem-demo-reset")
    scope_id = demo["scope_id"]

    staged = admin.upload(
        filename="报价.xlsx",
        content=XLSX_BYTES,
        content_type=XLSX_MIME,
        scope_id=scope_id,
        idem_key="idem-staged",
    )
    shared = admin.upload(
        filename="共享.txt",
        content=TEXT_BYTES,
        content_type=TEXT_MIME,
        purpose="test_set",
        scope_id=scope_id,
        idem_key="idem-shared",
    )
    other_scope = admin.upload(
        filename="其他范围.txt",
        content=SECOND_TEXT_BYTES,
        content_type=TEXT_MIME,
        idem_key="idem-other-scope",
    )
    assert staged.status_code == 201
    assert shared.status_code == 201
    assert other_scope.status_code == 201

    staged_id = staged.json()["asset_id"]
    shared_id = shared.json()["asset_id"]
    shared_digest = shared.json()["digest"]
    other_id = other_scope.json()["asset_id"]

    preview = admin.post(
        f"{DEMOS_PATH}/{demo['demo_id']}/reset",
        {"confirm": False},
        "idem-reset-preview",
    )
    assert preview.status_code == 200
    assert preview.json()["impact"]["assets"] == 1
    # 预览不执行任何清理
    assert admin.get(f"{ASSETS_PATH}/{staged_id}", {"scope_id": scope_id}).status_code == 200

    reset = admin.post(
        f"{DEMOS_PATH}/{demo['demo_id']}/reset",
        {"confirm": True, "scope_id": scope_id},
        "idem-reset-confirm",
    )
    assert reset.status_code == 200
    assert reset.json()["impact"]["assets"] == 1

    # 范围内未被引用的暂存文件被清理
    assert admin.get(f"{ASSETS_PATH}/{staged_id}", {"scope_id": scope_id}).status_code == 404
    assert (
        admin.get(f"{ASSETS_PATH}/{staged_id}/content", {"scope_id": scope_id}).status_code
        == 404
    )

    # 共享内容仍可读取且摘要不变
    kept = admin.get(f"{ASSETS_PATH}/{shared_id}/content", {"scope_id": scope_id})
    assert kept.status_code == 200
    assert kept.headers["x-content-digest"] == shared_digest
    assert kept.content == TEXT_BYTES

    # 其他范围的资料不受影响
    assert admin.get(f"{ASSETS_PATH}/{other_id}").status_code == 200


def test_cleanup_failure_is_recorded_as_pending(
    admin: Admin,
    fake_backend: FakeAssetBackend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    demo = create_demo(admin, "演示实例乙", "idem-demo-fail")
    scope_id = demo["scope_id"]

    staged = admin.upload(
        filename="报价.txt",
        content=TEXT_BYTES,
        content_type=TEXT_MIME,
        scope_id=scope_id,
        idem_key="idem-fail",
    )
    assert staged.status_code == 201
    staged_id = staged.json()["asset_id"]

    monkeypatch.setattr(assets_module, "remove_blob", lambda storage_key: False)

    reset = admin.post(
        f"{DEMOS_PATH}/{demo['demo_id']}/reset",
        {"confirm": True, "scope_id": scope_id},
        "idem-reset-fail",
    )
    assert reset.status_code == 200
    impact = reset.json()["impact"]
    assert impact["assets"] == 0
    assert impact["assets_cleanup_pending"] == 1

    # 删除失败被登记为待清理，可追踪
    assert any(task["asset_id"] == staged_id for task in fake_backend.tasks)
    assert fake_backend.count_pending_cleanup(scope_id) == 1

    # 登记不再可读，残留文件由待清理任务追踪
    assert admin.get(f"{ASSETS_PATH}/{staged_id}", {"scope_id": scope_id}).status_code == 404


def test_expired_staged_files_are_purged_and_shared_content_survives(
    admin: Admin, fake_backend: FakeAssetBackend
) -> None:
    staged = admin.upload(
        filename="报价.txt",
        content=TEXT_BYTES,
        content_type=TEXT_MIME,
        idem_key="idem-expire",
    )
    shared = admin.upload(
        filename="共享.txt",
        content=SECOND_TEXT_BYTES,
        content_type=TEXT_MIME,
        purpose="test_set",
        idem_key="idem-expire-shared",
    )
    assert staged.status_code == 201 and shared.status_code == 201

    expired_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    for asset_id in (staged.json()["asset_id"], shared.json()["asset_id"]):
        record = fake_backend.rows[asset_id]
        fake_backend.rows[asset_id] = dataclasses.replace(record, expires_at=expired_at)

    result = assets_module.purge_expired()
    assert result["assets"] == 1

    assert admin.get(f"{ASSETS_PATH}/{staged.json()['asset_id']}").status_code == 404
    kept = admin.get(f"{ASSETS_PATH}/{shared.json()['asset_id']}")
    assert kept.status_code == 200
    assert kept.json()["digest"] == shared.json()["digest"]
