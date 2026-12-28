"""供应商契约测试（不需要 Docker）。

用内存替身替换会话、工作台与供应商存储，逐条断言任务 04 的接口契约：
同名但身份不同、改名不改变身份、停用后退出新导入可选范围但历史查询仍可定位、
范围隔离，以及过期修订写入被拒绝且不写入任何修改。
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

DEMO_SCOPE_ID = "scope-demo-a"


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
    """内存工作台存储：只提供供应商接口用到的范围解析与幂等记录。"""

    WorkspaceStoreError = workspace_module.WorkspaceStoreError

    def __init__(self) -> None:
        self.demo_scopes: dict[str, str] = {DEMO_SCOPE_ID: "演示实例甲"}
        self.records: dict[tuple[str, str], dict[str, Any]] = {}

    def resolve_scope(self, scope_id: str | None) -> workspace_module.ScopeRecord | None:
        candidate = (scope_id or "").strip()
        if not candidate or candidate == workspace_module.NORMAL_SCOPE_ID:
            return workspace_module.normal_scope()
        name = self.demo_scopes.get(candidate)
        if name is None:
            return None
        return workspace_module.ScopeRecord(
            scope_id=candidate,
            kind=workspace_module.DEMO_SCOPE_KIND,
            name=name,
            demo_id=f"demo-{candidate}",
        )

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
    """内存供应商存储，语义与 suppliers 模块一致：范围隔离、修订递增、冲突不写入。"""

    SupplierStoreError = suppliers_module.SupplierStoreError
    InvalidCursorError = suppliers_module.InvalidCursorError
    RevisionConflictError = suppliers_module.RevisionConflictError

    ACTIVE_STATUS = suppliers_module.ACTIVE_STATUS
    DISABLED_STATUS = suppliers_module.DISABLED_STATUS
    STATUS_ALL = suppliers_module.STATUS_ALL
    VALID_STATUSES = suppliers_module.VALID_STATUSES
    DEFAULT_LIMIT = suppliers_module.DEFAULT_LIMIT
    MAX_LIMIT = suppliers_module.MAX_LIMIT
    MAX_NAME_LENGTH = suppliers_module.MAX_NAME_LENGTH
    MAX_DESCRIPTION_LENGTH = suppliers_module.MAX_DESCRIPTION_LENGTH

    def __init__(self) -> None:
        self.rows: dict[str, suppliers_module.SupplierRecord] = {}
        self.write_calls = 0
        self._counter = 0

    def create_supplier(
        self, scope_id: str, name: str, description: str | None = None
    ) -> suppliers_module.SupplierRecord:
        self._counter += 1
        supplier_id = f"sup-{self._counter:04d}"
        # 保证 created_at 严格递增，排序结果与真实库一致
        created_at = datetime.now(timezone.utc) + timedelta(microseconds=self._counter)
        record = suppliers_module.SupplierRecord(
            supplier_id=supplier_id,
            scope_id=scope_id,
            name=name,
            description=description,
            status=self.ACTIVE_STATUS,
            revision=1,
            created_at=created_at,
            updated_at=created_at,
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

    def list_suppliers(
        self,
        scope_id: str,
        status: str = suppliers_module.ACTIVE_STATUS,
        query: str | None = None,
        cursor: str | None = None,
        limit: int = suppliers_module.DEFAULT_LIMIT,
    ) -> tuple[list[suppliers_module.SupplierRecord], str | None]:
        items = [record for record in self.rows.values() if record.scope_id == scope_id]
        if status != self.STATUS_ALL:
            items = [record for record in items if record.status == status]
        keyword = (query or "").strip().lower()
        if keyword:
            items = [record for record in items if keyword in record.name.lower()]
        items.sort(key=lambda record: (record.created_at, record.supplier_id))
        if cursor:
            cursor_created_at, cursor_supplier_id = suppliers_module.decode_cursor(cursor)
            items = [
                record
                for record in items
                if (record.created_at, record.supplier_id)
                > (cursor_created_at, cursor_supplier_id)
            ]
        page = items[: int(limit)]
        next_cursor = (
            suppliers_module.encode_cursor(page[-1])
            if len(items) > int(limit) and page
            else None
        )
        return page, next_cursor

    def update_supplier(
        self,
        scope_id: str,
        supplier_id: str,
        expected_revision: int,
        changes: dict[str, Any],
    ) -> suppliers_module.SupplierRecord | None:
        record = self.rows.get((supplier_id or "").strip())
        if record is None or record.scope_id != scope_id:
            return None
        if record.revision != int(expected_revision):
            # 过期修订：不写入任何修改，只回报当前修订
            raise self.RevisionConflictError(record.revision, record)
        if not changes:
            return record
        self.write_calls += 1
        updated = suppliers_module.SupplierRecord(
            supplier_id=record.supplier_id,
            scope_id=record.scope_id,
            name=changes.get("name", record.name),
            description=(
                changes["description"] if "description" in changes else record.description
            ),
            status=changes.get("status", record.status),
            revision=record.revision + 1,
            created_at=record.created_at,
            updated_at=datetime.now(timezone.utc),
        )
        self.rows[updated.supplier_id] = updated
        return updated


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
def fake_suppliers(monkeypatch: pytest.MonkeyPatch) -> FakeSuppliers:
    fake = FakeSuppliers()
    monkeypatch.setattr(main, "suppliers", fake)
    return fake


@pytest.fixture()
def admin(
    monkeypatch: pytest.MonkeyPatch,
    fake_workspace: FakeWorkspace,
    fake_suppliers: FakeSuppliers,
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


def create_supplier(
    admin: Admin,
    name: str,
    idem_key: str,
    description: str | None = None,
    scope_id: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"name": name}
    if description is not None:
        body["description"] = description
    if scope_id is not None:
        body["scope_id"] = scope_id
    response = admin.post(SUPPLIERS_PATH, body, idem_key)
    assert response.status_code == 201, response.text
    return response.json()


def ids_of(payload: dict[str, Any]) -> list[str]:
    return [item["supplier_id"] for item in payload["items"]]


# --- 会话与写保护 -----------------------------------------------------


def test_supplier_endpoints_require_admin_session(admin: Admin) -> None:
    anonymous = TestClient(main.app)
    anonymous.cookies.clear()
    assert anonymous.get(SUPPLIERS_PATH).status_code == 401
    assert anonymous.get(f"{SUPPLIERS_PATH}/sup-0001").status_code == 401
    assert anonymous.post(SUPPLIERS_PATH, json={"name": "x"}).status_code == 401
    assert (
        anonymous.patch(
            f"{SUPPLIERS_PATH}/sup-0001",
            json={"name": "x", "expected_revision": 1},
        ).status_code
        == 401
    )


def test_create_requires_idempotency_key_and_write_guards(
    admin: Admin, fake_suppliers: FakeSuppliers
) -> None:
    missing_key = admin.post(SUPPLIERS_PATH, {"name": "华东工厂"}, idem_key=None)
    assert missing_key.status_code == 400

    missing_csrf = admin.client.post(
        SUPPLIERS_PATH,
        json={"name": "华东工厂"},
        headers={
            "Origin": ALLOWED_ORIGIN,
            main.IDEMPOTENCY_HEADER_NAME: "idem-guard",
        },
    )
    assert missing_csrf.status_code == 403

    bad_origin = admin.post(
        SUPPLIERS_PATH,
        {"name": "华东工厂"},
        "idem-guard",
        headers={"Origin": "https://evil.example"},
    )
    assert bad_origin.status_code == 403

    blank_name = admin.post(SUPPLIERS_PATH, {"name": "   "}, "idem-blank")
    assert blank_name.status_code == 422

    # 任何被拒绝的写请求都不得创建供应商
    assert fake_suppliers.rows == {}


def test_patch_requires_csrf_and_expected_revision(
    admin: Admin, fake_suppliers: FakeSuppliers
) -> None:
    created = create_supplier(admin, "华东工厂", "idem-a")

    missing_csrf = admin.client.patch(
        f"{SUPPLIERS_PATH}/{created['supplier_id']}",
        json={"name": "改名", "expected_revision": 1},
        headers={"Origin": ALLOWED_ORIGIN},
    )
    assert missing_csrf.status_code == 403

    missing_revision = admin.patch(
        f"{SUPPLIERS_PATH}/{created['supplier_id']}", {"name": "改名"}
    )
    assert missing_revision.status_code == 422

    # 两次被拒绝的请求都没有写入任何修改
    assert fake_suppliers.write_calls == 0
    current = admin.get(f"{SUPPLIERS_PATH}/{created['supplier_id']}").json()
    assert current["name"] == "华东工厂"
    assert current["revision"] == 1


# --- 创建与身份 -------------------------------------------------------


def test_create_returns_server_identity_and_active_status(admin: Admin) -> None:
    response = admin.post(
        SUPPLIERS_PATH, {"name": "华东工厂", "description": "主营双肩包"}, "idem-a"
    )
    assert response.status_code == 201
    body = response.json()

    assert isinstance(body["supplier_id"], str) and body["supplier_id"]
    assert body["name"] == "华东工厂"
    assert body["description"] == "主营双肩包"
    assert body["status"] == "active"
    assert body["revision"] == 1
    assert body["scope_id"] == workspace_module.NORMAL_SCOPE_ID

    for field in ("created_at", "updated_at"):
        parsed = datetime.fromisoformat(body[field])
        assert parsed.tzinfo is not None
        assert parsed.utcoffset() == timedelta(0)

    without_description = create_supplier(admin, "无描述工厂", "idem-b")
    assert without_description["description"] is None


def test_same_name_and_description_keep_distinct_identities(admin: Admin) -> None:
    first = create_supplier(admin, "华东工厂", "idem-a", description="同一段描述")
    second = create_supplier(admin, "华东工厂", "idem-b", description="同一段描述")

    assert first["supplier_id"] != second["supplier_id"]

    # 相同描述不能作为合并依据：两条记录都独立存在
    listed = admin.get(SUPPLIERS_PATH, {"q": "华东工厂"}).json()
    assert ids_of(listed) == [first["supplier_id"], second["supplier_id"]]


def test_create_replay_returns_original_and_conflict_on_changed_body(
    admin: Admin, fake_suppliers: FakeSuppliers
) -> None:
    first = admin.post(SUPPLIERS_PATH, {"name": "华东工厂"}, "idem-a")
    assert first.status_code == 201

    replay = admin.post(SUPPLIERS_PATH, {"name": "华东工厂"}, "idem-a")
    assert replay.status_code == 201
    assert replay.json() == first.json()
    assert len(fake_suppliers.rows) == 1

    conflict = admin.post(SUPPLIERS_PATH, {"name": "另一个名字"}, "idem-a")
    assert conflict.status_code == 409
    assert len(fake_suppliers.rows) == 1


# --- 改名、停用与查询 -------------------------------------------------


def test_rename_keeps_identity_and_name_search(admin: Admin) -> None:
    first = create_supplier(admin, "华东工厂", "idem-a")
    second = create_supplier(admin, "华东工厂", "idem-b")

    renamed = admin.patch(
        f"{SUPPLIERS_PATH}/{first['supplier_id']}",
        {"name": "华南工厂", "expected_revision": 1},
    )
    assert renamed.status_code == 200
    body = renamed.json()
    assert body["supplier_id"] == first["supplier_id"]
    assert body["name"] == "华南工厂"
    assert body["revision"] == 2

    # 刷新后按新名称查到同一身份，旧名称只命中另一个供应商
    after = admin.get(SUPPLIERS_PATH, {"q": "华南"}).json()
    assert ids_of(after) == [first["supplier_id"]]
    old = admin.get(SUPPLIERS_PATH, {"q": "华东"}).json()
    assert ids_of(old) == [second["supplier_id"]]


def test_disabled_supplier_leaves_selectable_list_but_stays_queryable(
    admin: Admin,
) -> None:
    first = create_supplier(admin, "同名供应商", "idem-a")
    second = create_supplier(admin, "同名供应商", "idem-b")

    disabled = admin.patch(
        f"{SUPPLIERS_PATH}/{second['supplier_id']}",
        {"status": "disabled", "expected_revision": 1},
    )
    assert disabled.status_code == 200
    assert disabled.json()["status"] == "disabled"
    assert disabled.json()["supplier_id"] == second["supplier_id"]

    # 新导入的可选范围：省略 status 等于 active
    selectable = admin.get(SUPPLIERS_PATH).json()
    assert ids_of(selectable) == [first["supplier_id"]]

    # 历史查询仍可定位
    history = admin.get(SUPPLIERS_PATH, {"status": "all"}).json()
    assert set(ids_of(history)) == {first["supplier_id"], second["supplier_id"]}
    only_disabled = admin.get(SUPPLIERS_PATH, {"status": "disabled"}).json()
    assert ids_of(only_disabled) == [second["supplier_id"]]
    by_name = admin.get(SUPPLIERS_PATH, {"status": "all", "q": "同名"}).json()
    assert len(by_name["items"]) == 2

    # 已停用的供应商仍可按身份读取
    read = admin.get(f"{SUPPLIERS_PATH}/{second['supplier_id']}")
    assert read.status_code == 200
    assert read.json()["status"] == "disabled"


def test_list_is_paged_and_validates_query(admin: Admin) -> None:
    created = [
        create_supplier(admin, f"供应商{index}", f"idem-{index}") for index in range(3)
    ]

    first_page = admin.get(SUPPLIERS_PATH, {"limit": 2})
    assert first_page.status_code == 200
    payload = first_page.json()
    assert ids_of(payload) == [item["supplier_id"] for item in created[:2]]
    assert isinstance(payload["next_cursor"], str) and payload["next_cursor"]

    second_page = admin.get(
        SUPPLIERS_PATH, {"limit": 2, "cursor": payload["next_cursor"]}
    ).json()
    assert ids_of(second_page) == [created[2]["supplier_id"]]
    assert second_page["next_cursor"] is None

    assert admin.get(SUPPLIERS_PATH, {"limit": 101}).status_code == 422
    assert admin.get(SUPPLIERS_PATH, {"limit": "abc"}).status_code == 422
    assert admin.get(SUPPLIERS_PATH, {"status": "unknown"}).status_code == 422
    assert admin.get(SUPPLIERS_PATH, {"cursor": "not-a-cursor"}).status_code == 422


# --- 过期写入 ---------------------------------------------------------


def test_stale_revision_is_rejected_without_writing(
    admin: Admin, fake_suppliers: FakeSuppliers
) -> None:
    first = create_supplier(admin, "华东工厂", "idem-a", description="同一段描述")
    second = create_supplier(admin, "华东工厂", "idem-b", description="同一段描述")

    renamed = admin.patch(
        f"{SUPPLIERS_PATH}/{first['supplier_id']}",
        {"name": "华东工厂甲", "expected_revision": 1},
    )
    assert renamed.status_code == 200
    assert renamed.json()["revision"] == 2

    stale = admin.patch(
        f"{SUPPLIERS_PATH}/{first['supplier_id']}",
        {"name": "过期页面的改名", "expected_revision": 1},
    )
    assert stale.status_code == 409
    body = stale.json()
    assert body["code"] == "REVISION_CONFLICT"
    assert body["current_revision"] == 2
    assert body["current"]["name"] == "华东工厂甲"

    # 过期写入不得覆盖已有修改，也不得改动另一个同名供应商
    assert fake_suppliers.write_calls == 1
    current = admin.get(f"{SUPPLIERS_PATH}/{first['supplier_id']}").json()
    assert current["name"] == "华东工厂甲"
    assert current["revision"] == 2
    other = admin.get(f"{SUPPLIERS_PATH}/{second['supplier_id']}").json()
    assert other["name"] == "华东工厂"
    assert other["revision"] == 1

    # 按当前修订重新提交才能成功
    retried = admin.patch(
        f"{SUPPLIERS_PATH}/{first['supplier_id']}",
        {"name": "华东工厂乙", "expected_revision": 2},
    )
    assert retried.status_code == 200
    assert retried.json()["revision"] == 3


# --- 范围隔离 ---------------------------------------------------------


def test_suppliers_are_confined_to_the_requested_scope(
    admin: Admin, fake_suppliers: FakeSuppliers
) -> None:
    in_demo = create_supplier(admin, "范围供应商", "idem-a", scope_id=DEMO_SCOPE_ID)
    in_normal = create_supplier(admin, "范围供应商", "idem-b")

    assert in_demo["scope_id"] == DEMO_SCOPE_ID
    assert in_normal["scope_id"] == workspace_module.NORMAL_SCOPE_ID

    normal_items = admin.get(SUPPLIERS_PATH).json()
    assert ids_of(normal_items) == [in_normal["supplier_id"]]
    demo_items = admin.get(SUPPLIERS_PATH, {"scope_id": DEMO_SCOPE_ID}).json()
    assert ids_of(demo_items) == [in_demo["supplier_id"]]

    # 跨范围读取返回 404
    assert admin.get(f"{SUPPLIERS_PATH}/{in_demo['supplier_id']}").status_code == 404
    assert (
        admin.get(
            f"{SUPPLIERS_PATH}/{in_demo['supplier_id']}", {"scope_id": DEMO_SCOPE_ID}
        ).status_code
        == 200
    )
    assert (
        admin.get(
            f"{SUPPLIERS_PATH}/{in_normal['supplier_id']}", {"scope_id": DEMO_SCOPE_ID}
        ).status_code
        == 404
    )

    # 跨范围写入同样被拒绝且不写入任何修改
    cross = admin.patch(
        f"{SUPPLIERS_PATH}/{in_demo['supplier_id']}",
        {"name": "越权改名", "expected_revision": 1},
    )
    assert cross.status_code == 404
    assert fake_suppliers.write_calls == 0
    kept = admin.get(
        f"{SUPPLIERS_PATH}/{in_demo['supplier_id']}", {"scope_id": DEMO_SCOPE_ID}
    ).json()
    assert kept["name"] == "范围供应商"

    # 未在导航中登记的范围同样可以创建与查询；隔离靠按范围过滤保证
    unregistered = create_supplier(
        admin, "未登记范围供应商", "idem-unknown", scope_id="scope-missing"
    )
    assert unregistered["scope_id"] == "scope-missing"
    assert ids_of(admin.get(SUPPLIERS_PATH, {"scope_id": "scope-missing"}).json()) == [
        unregistered["supplier_id"]
    ]
    assert (
        admin.get(f"{SUPPLIERS_PATH}/{unregistered['supplier_id']}").status_code == 404
    )
    assert len(fake_suppliers.rows) == 3


# --- 验收场景 ---------------------------------------------------------


def test_two_same_name_suppliers_rename_disable_and_stale_write(admin: Admin) -> None:
    first = create_supplier(admin, "义乌工厂", "idem-a", description="箱包代工")
    second = create_supplier(admin, "义乌工厂", "idem-b", description="箱包代工")
    assert first["supplier_id"] != second["supplier_id"]

    # 分别改名与停用
    renamed = admin.patch(
        f"{SUPPLIERS_PATH}/{first['supplier_id']}",
        {"name": "义乌工厂甲", "expected_revision": first["revision"]},
    )
    assert renamed.status_code == 200
    disabled = admin.patch(
        f"{SUPPLIERS_PATH}/{second['supplier_id']}",
        {"status": "disabled", "expected_revision": second["revision"]},
    )
    assert disabled.status_code == 200

    # 可选列表：只含启用且未改名的那个身份
    selectable = admin.get(SUPPLIERS_PATH).json()
    assert ids_of(selectable) == [first["supplier_id"]]
    assert selectable["items"][0]["name"] == "义乌工厂甲"

    # 历史查询：两个身份都在，旧名称仍能定位到已停用的那个
    history = admin.get(SUPPLIERS_PATH, {"status": "all"}).json()
    assert set(ids_of(history)) == {first["supplier_id"], second["supplier_id"]}
    by_old_name = admin.get(SUPPLIERS_PATH, {"status": "all", "q": "义乌工厂"}).json()
    assert set(ids_of(by_old_name)) == {first["supplier_id"], second["supplier_id"]}

    # 过期页面：按旧修订写入被拒绝且不覆盖
    stale = admin.patch(
        f"{SUPPLIERS_PATH}/{first['supplier_id']}",
        {"name": "义乌工厂丙", "expected_revision": first["revision"]},
    )
    assert stale.status_code == 409
    assert stale.json()["code"] == "REVISION_CONFLICT"
    assert stale.json()["current_revision"] == renamed.json()["revision"]
    after = admin.get(f"{SUPPLIERS_PATH}/{first['supplier_id']}").json()
    assert after["name"] == "义乌工厂甲"


# --- 未登记范围与重定向 -----------------------------------------------


def test_unregistered_scope_is_usable_and_still_isolated(admin: Admin) -> None:
    created = create_supplier(admin, "未登记范围供应商", "idem-a", scope_id="scope-b")
    assert created["scope_id"] == "scope-b"

    # 当前范围看不到它
    assert admin.get(SUPPLIERS_PATH).json()["items"] == []
    assert admin.get(f"{SUPPLIERS_PATH}/{created['supplier_id']}").status_code == 404

    # 它自己的范围内可以列出与读取
    scoped_list = admin.get(SUPPLIERS_PATH, {"scope_id": "scope-b"})
    assert scoped_list.status_code == 200
    assert ids_of(scoped_list.json()) == [created["supplier_id"]]
    scoped_read = admin.get(
        f"{SUPPLIERS_PATH}/{created['supplier_id']}", {"scope_id": "scope-b"}
    )
    assert scoped_read.status_code == 200

    # 跨范围写入找不到目标，不写入任何修改
    cross = admin.patch(
        f"{SUPPLIERS_PATH}/{created['supplier_id']}",
        {"name": "越权改名", "expected_revision": 1},
    )
    assert cross.status_code == 404
    kept = admin.get(
        f"{SUPPLIERS_PATH}/{created['supplier_id']}", {"scope_id": "scope-b"}
    ).json()
    assert kept["name"] == "未登记范围供应商"
    assert kept["revision"] == 1


def test_supplier_paths_never_redirect(admin: Admin) -> None:
    in_demo = create_supplier(admin, "尾斜杠供应商", "idem-a", scope_id=DEMO_SCOPE_ID)

    # 跨范围读取即使带尾随斜杠也必须直接得到 404，不能是 307 重定向
    cross = admin.client.get(
        f"{SUPPLIERS_PATH}/{in_demo['supplier_id']}/", follow_redirects=False
    )
    assert cross.status_code == 404

    in_scope = admin.client.get(
        f"{SUPPLIERS_PATH}/{in_demo['supplier_id']}/",
        params={"scope_id": DEMO_SCOPE_ID},
        follow_redirects=False,
    )
    assert in_scope.status_code == 200

    collection = admin.client.get(f"{SUPPLIERS_PATH}/", follow_redirects=False)
    assert collection.status_code == 200
    assert ids_of(collection.json()) == []
