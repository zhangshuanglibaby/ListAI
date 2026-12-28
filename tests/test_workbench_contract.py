"""工作台、设置与演示实例契约测试（不需要 Docker）。

用内存替身替换会话存储与工作台存储，逐条断言任务 03 的接口契约：
设置只展示模拟美国站、工作台只反映当前范围、演示实例创建与重置的幂等与越权拒绝。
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
SETTINGS_PATH = "/api/v1/settings"
WORKBENCH_PATH = "/api/v1/workbench"
SCOPES_PATH = "/api/v1/scopes"
DEMOS_PATH = "/api/v1/demos"

EXPECTED_MODULE_KEYS = [
    "workspace",
    "products",
    "ai",
    "review",
    "listings",
    "knowledge",
    "lab",
    "settings",
]
ENABLED_MODULE_KEYS = {"workspace", "settings"}
FORBIDDEN_SETTINGS_MARKERS = [
    "token",
    "secret",
    "password",
    "api_key",
    "access_key",
    "credential",
    "shop_domain",
    "private_key",
]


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
    """内存工作台存储，语义与 workspace 模块一致：范围隔离、按范围重置、幂等记录。"""

    WorkspaceStoreError = workspace_module.WorkspaceStoreError

    def __init__(self) -> None:
        self.demos: dict[str, dict[str, str]] = {}
        self.samples: dict[str, list[str]] = {}
        self.records: dict[tuple[str, str], dict[str, Any]] = {}
        self.reset_calls: list[str] = []
        self._counter = 0

    # --- 模块与范围 -------------------------------------------------
    def modules_payload(self) -> list[dict[str, Any]]:
        return workspace_module.modules_payload()

    def _demo_by_scope(self, scope_id: str) -> dict[str, str] | None:
        for demo in self.demos.values():
            if demo["scope_id"] == scope_id:
                return demo
        return None

    def resolve_scope(self, scope_id: str | None) -> workspace_module.ScopeRecord | None:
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

    # --- 演示实例与样例 ---------------------------------------------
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

    # --- 幂等记录 ---------------------------------------------------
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
        return self.load_idempotency(namespace, idem_key)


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
        merged: dict[str, str] = {"Origin": ALLOWED_ORIGIN, main.CSRF_HEADER_NAME: self.csrf}
        if idem_key is not None:
            merged[main.IDEMPOTENCY_HEADER_NAME] = idem_key
        if headers:
            merged.update(headers)
        return self.client.post(path, json=body, headers=merged)


@pytest.fixture()
def fake_workspace(monkeypatch: pytest.MonkeyPatch) -> FakeWorkspace:
    fake = FakeWorkspace()
    monkeypatch.setattr(main, "workspace", fake)
    return fake


@pytest.fixture()
def admin(
    monkeypatch: pytest.MonkeyPatch, fake_workspace: FakeWorkspace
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


# --- 设置 -------------------------------------------------------------


def test_settings_show_simulated_us_store_only(admin: Admin) -> None:
    response = admin.get(SETTINGS_PATH)
    assert response.status_code == 200
    payload = response.json()

    assert payload["store"] == {
        "mode": "simulated",
        "market": "US",
        "language": "en",
        "currency": "USD",
    }
    assert isinstance(payload["model"]["mode"], str) and payload["model"]["mode"]
    assert isinstance(payload["rules_source"], str) and payload["rules_source"]

    lowered = response.text.lower()
    for marker in FORBIDDEN_SETTINGS_MARKERS:
        assert marker not in lowered, marker


def test_settings_requires_admin_session(admin: Admin) -> None:
    anonymous = TestClient(main.app)
    anonymous.cookies.clear()
    assert anonymous.get(SETTINGS_PATH).status_code == 401
    assert anonymous.get(WORKBENCH_PATH).status_code == 401
    assert anonymous.get(SCOPES_PATH).status_code == 401
    assert anonymous.post(DEMOS_PATH, json={"name": "x"}).status_code == 401


# --- 工作台 -----------------------------------------------------------


def test_workbench_lists_eight_modules_and_honest_todos(admin: Admin) -> None:
    response = admin.get(WORKBENCH_PATH)
    assert response.status_code == 200
    payload = response.json()

    assert isinstance(payload["scope_id"], str) and payload["scope_id"]

    modules = payload["modules"]
    assert len(modules) == 8
    assert [item["key"] for item in modules] == EXPECTED_MODULE_KEYS
    for item in modules:
        assert isinstance(item["name"], str) and item["name"]
        assert isinstance(item["enabled"], bool)
        assert item["enabled"] is (item["key"] in ENABLED_MODULE_KEYS)

    todos = payload["todos"]
    assert isinstance(todos["items"], list)
    assert todos["total"] == len(todos["items"])

    # 普通范围不携带样例
    assert payload["samples"] == []

    if todos["total"] == 0:
        actions = payload["empty_state"]["actions"]
        assert "import" in actions
        assert "demo" in actions


def test_unknown_scope_is_rejected(admin: Admin) -> None:
    assert admin.get(WORKBENCH_PATH, {"scope_id": "scope-does-not-exist"}).status_code == 404


# --- 演示实例创建 -----------------------------------------------------


def test_create_demo_returns_independent_scope_and_local_manifest(admin: Admin) -> None:
    payload = create_demo(admin, "演示实例甲", "idem-create-a")

    assert isinstance(payload["demo_id"], str) and payload["demo_id"]
    assert isinstance(payload["scope_id"], str) and payload["scope_id"]
    assert payload["scope_id"] != workspace_module.NORMAL_SCOPE_ID

    manifest = payload["sample_manifest"]
    assert isinstance(manifest["files"], list) and manifest["files"]
    assert manifest["count"] == len(manifest["files"])

    # 样例只是本地清单，不会写入已审批商品
    snapshot = admin.get(WORKBENCH_PATH, {"scope_id": payload["scope_id"]}).json()
    assert snapshot["samples"] == manifest["files"]
    assert snapshot["scope"]["kind"] == "demo"


def test_create_demo_replay_returns_original_summary(
    admin: Admin, fake_workspace: FakeWorkspace
) -> None:
    first = create_demo(admin, "演示实例甲", "idem-create-a")
    replay = admin.post(DEMOS_PATH, {"name": "演示实例甲"}, "idem-create-a")
    assert replay.status_code == 201
    assert replay.json() == first
    assert len(fake_workspace.demos) == 1

    conflict = admin.post(DEMOS_PATH, {"name": "另一个名字"}, "idem-create-a")
    assert conflict.status_code == 409
    assert len(fake_workspace.demos) == 1


def test_create_demo_requires_idempotency_key_and_write_guards(admin: Admin) -> None:
    missing_key = admin.post(DEMOS_PATH, {"name": "演示实例甲"}, idem_key=None)
    assert missing_key.status_code == 400

    missing_csrf = admin.client.post(
        DEMOS_PATH,
        json={"name": "演示实例甲"},
        headers={
            "Origin": ALLOWED_ORIGIN,
            main.IDEMPOTENCY_HEADER_NAME: "idem-guard",
        },
    )
    assert missing_csrf.status_code == 403

    bad_origin = admin.post(
        DEMOS_PATH,
        {"name": "演示实例甲"},
        "idem-guard",
        headers={"Origin": "https://evil.example"},
    )
    assert bad_origin.status_code == 403

    empty_name = admin.post(DEMOS_PATH, {"name": "   "}, "idem-empty")
    assert empty_name.status_code == 400


# --- 重置 -------------------------------------------------------------


def test_reset_preview_does_not_execute(
    admin: Admin, fake_workspace: FakeWorkspace
) -> None:
    demo = create_demo(admin, "演示实例甲", "idem-create-a")
    scope_id = demo["scope_id"]
    before = fake_workspace.list_samples(scope_id)

    response = admin.post(
        f"{DEMOS_PATH}/{demo['demo_id']}/reset", {"confirm": False}, "idem-preview"
    )
    assert response.status_code == 200
    payload = response.json()
    assert set(payload) == {"status", "scope_id", "impact"}
    assert payload["status"] == "preview"
    assert payload["scope_id"] == scope_id
    assert all(isinstance(value, int) for value in payload["impact"].values())
    assert payload["impact"]["sample_files"] == len(before)

    # 预览不得执行任何重置
    assert fake_workspace.list_samples(scope_id) == before
    assert fake_workspace.reset_calls == []


def test_reset_clears_only_its_own_scope_and_keeps_instance(
    admin: Admin, fake_workspace: FakeWorkspace
) -> None:
    first = create_demo(admin, "演示实例甲", "idem-create-a")
    second = create_demo(admin, "演示实例乙", "idem-create-b")

    response = admin.post(
        f"{DEMOS_PATH}/{first['demo_id']}/reset",
        {"confirm": True, "scope_id": first["scope_id"]},
        "idem-reset-a",
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "reset"
    assert payload["scope_id"] == first["scope_id"]
    assert isinstance(payload["impact"], dict)

    # 实例本身保留，范围数据清空
    kept = admin.get(WORKBENCH_PATH, {"scope_id": first["scope_id"]})
    assert kept.status_code == 200
    assert kept.json()["samples"] == []
    assert kept.json()["scope"]["demo_id"] == first["demo_id"]

    # 另一个演示实例与普通范围不受影响
    other = admin.get(WORKBENCH_PATH, {"scope_id": second["scope_id"]}).json()
    assert other["samples"] == fake_workspace.list_samples(second["scope_id"])
    assert other["samples"]
    assert admin.get(WORKBENCH_PATH).json()["samples"] == []
    assert fake_workspace.reset_calls == [first["scope_id"]]


def test_reset_replay_returns_original_summary(
    admin: Admin, fake_workspace: FakeWorkspace
) -> None:
    demo = create_demo(admin, "演示实例甲", "idem-create-a")
    path = f"{DEMOS_PATH}/{demo['demo_id']}/reset"
    body = {"confirm": True, "scope_id": demo["scope_id"]}

    first = admin.post(path, body, "idem-reset-a")
    assert first.status_code == 200
    replay = admin.post(path, body, "idem-reset-a")
    assert replay.status_code == 200
    assert replay.json() == first.json()
    # 重放返回原摘要，不重复执行
    assert fake_workspace.reset_calls == [demo["scope_id"]]

    conflict = admin.post(
        path,
        {"confirm": True, "scope_id": "scope-somewhere-else"},
        "idem-reset-a",
    )
    assert conflict.status_code == 409
    assert fake_workspace.reset_calls == [demo["scope_id"]]


def test_reset_rejects_normal_and_cross_instance_scopes(
    admin: Admin, fake_workspace: FakeWorkspace
) -> None:
    first = create_demo(admin, "演示实例甲", "idem-create-a")
    second = create_demo(admin, "演示实例乙", "idem-create-b")
    path = f"{DEMOS_PATH}/{first['demo_id']}/reset"

    normal_scope = admin.post(
        path,
        {"confirm": True, "scope_id": workspace_module.NORMAL_SCOPE_ID},
        "idem-reset-normal",
    )
    assert normal_scope.status_code == 403

    cross_scope = admin.post(
        path,
        {"confirm": True, "scope_id": second["scope_id"]},
        "idem-reset-cross",
    )
    assert cross_scope.status_code == 403

    cross_preview = admin.post(
        path, {"confirm": False, "scope_id": second["scope_id"]}, "idem-preview-cross"
    )
    assert cross_preview.status_code == 403

    assert fake_workspace.reset_calls == []
    assert fake_workspace.list_samples(first["scope_id"])
    assert fake_workspace.list_samples(second["scope_id"])


def test_reset_on_normal_scope_path_is_forbidden(
    admin: Admin, fake_workspace: FakeWorkspace
) -> None:
    first = create_demo(admin, "演示实例甲", "idem-create-a")

    rejected = admin.post(
        f"{DEMOS_PATH}/{workspace_module.NORMAL_SCOPE_ID}/reset",
        {"confirm": True, "scope_id": workspace_module.NORMAL_SCOPE_ID},
        "idem-reset-normal-path",
    )
    assert rejected.status_code == 403

    preview = admin.post(
        f"{DEMOS_PATH}/{workspace_module.NORMAL_SCOPE_ID}/reset",
        {"confirm": False},
        "idem-preview-normal-path",
    )
    assert preview.status_code == 403

    # 不得执行任何重置；演示实例与普通范围的数据都保留
    assert fake_workspace.reset_calls == []
    assert fake_workspace.list_samples(first["scope_id"])
    assert admin.get(WORKBENCH_PATH).json()["samples"] == []


def test_reset_unknown_demo_is_rejected(admin: Admin) -> None:
    response = admin.post(
        f"{DEMOS_PATH}/demo-missing/reset", {"confirm": False}, "idem-unknown"
    )
    assert response.status_code == 404


# --- 范围切换 ---------------------------------------------------------


def test_switching_scope_shows_only_that_scope(admin: Admin) -> None:
    first = create_demo(admin, "演示实例甲", "idem-create-a")
    second = create_demo(admin, "演示实例乙", "idem-create-b")

    first_view = admin.get(WORKBENCH_PATH, {"scope_id": first["scope_id"]})
    assert first_view.status_code == 200
    assert first_view.json()["scope_id"] == first["scope_id"]
    assert second["scope_id"] not in first_view.text
    assert "演示实例乙" not in first_view.text

    second_view = admin.get(WORKBENCH_PATH, {"scope_id": second["scope_id"]})
    assert second_view.status_code == 200
    assert first["scope_id"] not in second_view.text
    assert "演示实例甲" not in second_view.text

    normal_view = admin.get(WORKBENCH_PATH, {"scope_id": workspace_module.NORMAL_SCOPE_ID})
    assert normal_view.status_code == 200
    assert normal_view.json()["samples"] == []
    assert first["scope_id"] not in normal_view.text
    assert second["scope_id"] not in normal_view.text
    assert "演示实例甲" not in normal_view.text
    assert "演示实例乙" not in normal_view.text


def test_scope_listing_contains_normal_and_demo_scopes(admin: Admin) -> None:
    first = create_demo(admin, "演示实例甲", "idem-create-a")
    response = admin.get(SCOPES_PATH)
    assert response.status_code == 200
    scopes = response.json()["scopes"]
    assert scopes[0]["scope_id"] == workspace_module.NORMAL_SCOPE_ID
    assert scopes[0]["kind"] == "normal"
    assert any(item["scope_id"] == first["scope_id"] for item in scopes)
