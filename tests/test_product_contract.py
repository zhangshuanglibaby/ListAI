"""商品契约测试（不需要 Docker）。

用内存替身替换会话、工作台与商品存储，逐条断言任务 05 的接口契约：
同名两款身份不同、按内部编码精确查询、归档后停止新处理但保留历史、
稳定分页与边界、范围隔离，以及旧版本写入被拒绝且不写入任何修改。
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
    """内存工作台存储：只提供商品接口用到的范围解析与幂等记录。"""

    WorkspaceStoreError = workspace_module.WorkspaceStoreError

    def __init__(self) -> None:
        self.demo_scopes: dict[str, str] = {
            DEMO_SCOPE_ID: "演示实例甲",
            OTHER_SCOPE_ID: "演示实例乙",
        }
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


class FakeProducts:
    """内存商品存储，语义与 products 模块一致。

    范围隔离、内部编码在范围内唯一、修订递增、冲突与归档不写入任何修改。
    """

    ProductStoreError = products_module.ProductStoreError
    InvalidCursorError = products_module.InvalidCursorError
    DuplicateInternalCodeError = products_module.DuplicateInternalCodeError
    RevisionConflictError = products_module.RevisionConflictError
    ArchivedImmutableError = products_module.ArchivedImmutableError

    DRAFT_STATUS = products_module.DRAFT_STATUS
    ARCHIVED_STATUS = products_module.ARCHIVED_STATUS
    READY_STATUS = products_module.READY_STATUS
    STATUS_ALL = products_module.STATUS_ALL
    VALID_STATUSES = products_module.VALID_STATUSES
    DEFAULT_LIMIT = products_module.DEFAULT_LIMIT
    MAX_LIMIT = products_module.MAX_LIMIT
    MAX_NAME_LENGTH = products_module.MAX_NAME_LENGTH
    MAX_INTERNAL_CODE_LENGTH = products_module.MAX_INTERNAL_CODE_LENGTH

    def __init__(self) -> None:
        self.rows: dict[str, products_module.ProductRecord] = {}
        self.write_calls = 0
        self._counter = 0

    def create_product(
        self, scope_id: str, name: str, internal_code: str
    ) -> products_module.ProductRecord:
        for record in self.rows.values():
            if record.scope_id == scope_id and record.internal_code == internal_code:
                raise self.DuplicateInternalCodeError(internal_code)
        self._counter += 1
        product_id = f"prd-{self._counter:04d}"
        # 保证 created_at 严格递增，排序结果与真实库一致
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
        self.write_calls += 1
        return record

    def get_product(
        self, scope_id: str, product_id: str
    ) -> products_module.ProductRecord | None:
        record = self.rows.get((product_id or "").strip())
        if record is None or record.scope_id != scope_id:
            return None
        return record

    def list_products(
        self,
        scope_id: str,
        archive_status: str | None = None,
        internal_code: str | None = None,
        query: str | None = None,
        cursor: str | None = None,
        limit: int = products_module.DEFAULT_LIMIT,
    ) -> tuple[list[products_module.ProductRecord], str | None]:
        items = [record for record in self.rows.values() if record.scope_id == scope_id]

        status_value = (archive_status or "").strip().upper()
        if not status_value:
            items = [
                record
                for record in items
                if record.archive_status != self.ARCHIVED_STATUS
            ]
        elif status_value != self.STATUS_ALL.upper():
            items = [
                record for record in items if record.archive_status == status_value
            ]

        code_value = (internal_code or "").strip()
        if code_value:
            items = [record for record in items if record.internal_code == code_value]

        keyword = (query or "").strip().lower()
        if keyword:
            items = [record for record in items if keyword in record.name.lower()]

        items.sort(key=lambda record: (record.created_at, record.product_id))
        if cursor:
            cursor_created_at, cursor_product_id = products_module.decode_cursor(cursor)
            items = [
                record
                for record in items
                if (record.created_at, record.product_id)
                > (cursor_created_at, cursor_product_id)
            ]
        page = items[: int(limit)]
        next_cursor = (
            products_module.encode_cursor(page[-1])
            if len(items) > int(limit) and page
            else None
        )
        return page, next_cursor

    def update_product(
        self,
        scope_id: str,
        product_id: str,
        expected_revision: int,
        changes: dict[str, Any],
    ) -> products_module.ProductRecord | None:
        record = self.rows.get((product_id or "").strip())
        if record is None or record.scope_id != scope_id:
            return None
        if record.archive_status == self.ARCHIVED_STATUS:
            raise self.ArchivedImmutableError(record)
        if record.revision != int(expected_revision):
            # 过期修订：不写入任何修改，只回报当前修订
            raise self.RevisionConflictError(record.revision, record)
        if not changes:
            return record
        self.write_calls += 1
        updated = products_module.ProductRecord(
            product_id=record.product_id,
            scope_id=record.scope_id,
            internal_code=record.internal_code,
            name=changes.get("name", record.name),
            archive_status=record.archive_status,
            revision=record.revision + 1,
            created_at=record.created_at,
            updated_at=datetime.now(timezone.utc),
        )
        self.rows[updated.product_id] = updated
        return updated

    def archive_product(
        self, scope_id: str, product_id: str, expected_revision: int
    ) -> products_module.ProductRecord | None:
        record = self.rows.get((product_id or "").strip())
        if record is None or record.scope_id != scope_id:
            return None
        if record.archive_status == self.ARCHIVED_STATUS:
            raise self.ArchivedImmutableError(record)
        if record.revision != int(expected_revision):
            raise self.RevisionConflictError(record.revision, record)
        self.write_calls += 1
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
        self.rows[archived.product_id] = archived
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
def admin(
    monkeypatch: pytest.MonkeyPatch,
    fake_workspace: FakeWorkspace,
    fake_products: FakeProducts,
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


def ids_of(payload: dict[str, Any]) -> list[str]:
    return [item["product_id"] for item in payload["items"]]


# --- 会话与写保护 -----------------------------------------------------


def test_product_endpoints_require_admin_session(admin: Admin) -> None:
    anonymous = TestClient(main.app)
    anonymous.cookies.clear()
    assert anonymous.get(PRODUCTS_PATH).status_code == 401
    assert anonymous.get(f"{PRODUCTS_PATH}/prd-0001").status_code == 401
    assert (
        anonymous.post(
            PRODUCTS_PATH, json={"name": "双肩背包", "internal_code": "BP-001"}
        ).status_code
        == 401
    )
    assert (
        anonymous.patch(
            f"{PRODUCTS_PATH}/prd-0001",
            json={"name": "改名", "expected_revision": 1},
        ).status_code
        == 401
    )
    assert (
        anonymous.post(
            f"{PRODUCTS_PATH}/prd-0001/archive", json={"expected_revision": 1}
        ).status_code
        == 401
    )


def test_create_requires_idempotency_key_and_write_guards(
    admin: Admin, fake_products: FakeProducts
) -> None:
    missing_key = admin.post(
        PRODUCTS_PATH, {"name": "双肩背包", "internal_code": "BP-001"}, idem_key=None
    )
    assert missing_key.status_code == 400

    missing_csrf = admin.client.post(
        PRODUCTS_PATH,
        json={"name": "双肩背包", "internal_code": "BP-001"},
        headers={
            "Origin": ALLOWED_ORIGIN,
            main.IDEMPOTENCY_HEADER_NAME: "idem-guard",
        },
    )
    assert missing_csrf.status_code == 403

    bad_origin = admin.post(
        PRODUCTS_PATH,
        {"name": "双肩背包", "internal_code": "BP-001"},
        "idem-guard",
        headers={"Origin": "https://evil.example"},
    )
    assert bad_origin.status_code == 403

    blank_name = admin.post(
        PRODUCTS_PATH, {"name": "   ", "internal_code": "BP-001"}, "idem-blank"
    )
    assert blank_name.status_code == 422

    blank_code = admin.post(
        PRODUCTS_PATH, {"name": "双肩背包", "internal_code": "  "}, "idem-blank-code"
    )
    assert blank_code.status_code == 422

    # 任何被拒绝的写请求都不得创建商品
    assert fake_products.rows == {}


def test_patch_and_archive_require_csrf_and_expected_revision(
    admin: Admin, fake_products: FakeProducts
) -> None:
    created = create_product(admin, "双肩背包", "BP-001", "idem-a")

    missing_csrf = admin.client.patch(
        f"{PRODUCTS_PATH}/{created['product_id']}",
        json={"name": "改名", "expected_revision": 1},
        headers={"Origin": ALLOWED_ORIGIN},
    )
    assert missing_csrf.status_code == 403

    missing_revision = admin.patch(
        f"{PRODUCTS_PATH}/{created['product_id']}", {"name": "改名"}
    )
    assert missing_revision.status_code == 422

    archive_missing_key = admin.post(
        f"{PRODUCTS_PATH}/{created['product_id']}/archive",
        {"expected_revision": 1},
        idem_key=None,
    )
    assert archive_missing_key.status_code == 400

    archive_missing_revision = admin.post(
        f"{PRODUCTS_PATH}/{created['product_id']}/archive", {}, "idem-archive-bad"
    )
    assert archive_missing_revision.status_code == 422

    # 两次被拒绝的请求都没有写入任何修改
    assert fake_products.write_calls == 1
    current = admin.get(f"{PRODUCTS_PATH}/{created['product_id']}").json()
    assert current["name"] == "双肩背包"
    assert current["revision"] == 1
    assert current["archive_status"] == "DRAFT"


# --- 创建与身份 -------------------------------------------------------


def test_create_returns_draft_status_and_server_identity(admin: Admin) -> None:
    response = admin.post(
        PRODUCTS_PATH, {"name": "双肩背包", "internal_code": "BP-001"}, "idem-a"
    )
    assert response.status_code == 201
    body = response.json()

    assert isinstance(body["product_id"], str) and body["product_id"]
    assert body["name"] == "双肩背包"
    assert body["internal_code"] == "BP-001"
    assert body["scope_id"] == workspace_module.NORMAL_SCOPE_ID
    assert body["revision"] == 1

    # 尚未核实的商品不得显示为就绪
    assert body["archive_status"] == "DRAFT"
    assert body["archive_status"] != "READY"

    for field in ("created_at", "updated_at"):
        parsed = datetime.fromisoformat(body[field])
        assert parsed.tzinfo is not None
        assert parsed.utcoffset() == timedelta(0)


def test_same_name_products_keep_distinct_identities(admin: Admin) -> None:
    first = create_product(admin, "双肩背包 20L", "BP-001", "idem-a")
    second = create_product(admin, "双肩背包 20L", "BP-002", "idem-b")

    assert first["product_id"] != second["product_id"]
    assert first["name"] == second["name"]

    # 名称不作为合并依据：两条记录都独立存在
    listed = admin.get(PRODUCTS_PATH, {"q": "双肩背包"}).json()
    assert ids_of(listed) == [first["product_id"], second["product_id"]]

    # 内部编码精确匹配只命中其中一款
    exact = admin.get(PRODUCTS_PATH, {"internal_code": "BP-002"}).json()
    assert ids_of(exact) == [second["product_id"]]
    assert exact["items"][0]["internal_code"] == "BP-002"

    missing = admin.get(PRODUCTS_PATH, {"internal_code": "BP-999"}).json()
    assert missing["items"] == []


def test_internal_code_is_unique_within_scope_only(admin: Admin) -> None:
    first = create_product(admin, "双肩背包", "BP-001", "idem-a")
    duplicate = admin.post(
        PRODUCTS_PATH, {"name": "另一个名字", "internal_code": "BP-001"}, "idem-b"
    )
    assert duplicate.status_code == 409

    # 同名同编码在另一个范围内可以独立存在
    in_demo = create_product(
        admin, "双肩背包", "BP-001", "idem-c", scope_id=DEMO_SCOPE_ID
    )
    assert in_demo["product_id"] != first["product_id"]
    assert in_demo["scope_id"] == DEMO_SCOPE_ID

    normal_items = admin.get(PRODUCTS_PATH).json()
    assert ids_of(normal_items) == [first["product_id"]]


def test_create_replay_returns_original_and_conflict_on_changed_body(
    admin: Admin, fake_products: FakeProducts
) -> None:
    first = admin.post(
        PRODUCTS_PATH, {"name": "双肩背包", "internal_code": "BP-001"}, "idem-a"
    )
    assert first.status_code == 201

    replay = admin.post(
        PRODUCTS_PATH, {"name": "双肩背包", "internal_code": "BP-001"}, "idem-a"
    )
    assert replay.status_code == 201
    assert replay.json() == first.json()
    assert len(fake_products.rows) == 1

    conflict = admin.post(
        PRODUCTS_PATH, {"name": "另一个名字", "internal_code": "BP-002"}, "idem-a"
    )
    assert conflict.status_code == 409
    assert len(fake_products.rows) == 1


# --- 列表、分页与过滤 -------------------------------------------------


def test_list_is_paged_without_duplicates_or_gaps(admin: Admin) -> None:
    created = [
        create_product(admin, f"双肩背包 {index}", f"BP-{index:03d}", f"idem-{index}")
        for index in range(5)
    ]
    expected = [item["product_id"] for item in created]

    first_page = admin.get(PRODUCTS_PATH, {"limit": 2})
    assert first_page.status_code == 200
    payload = first_page.json()
    assert ids_of(payload) == expected[:2]
    assert isinstance(payload["next_cursor"], str) and payload["next_cursor"]

    second_page = admin.get(
        PRODUCTS_PATH, {"limit": 2, "cursor": payload["next_cursor"]}
    ).json()
    assert ids_of(second_page) == expected[2:4]
    assert isinstance(second_page["next_cursor"], str)

    third_page = admin.get(
        PRODUCTS_PATH, {"limit": 2, "cursor": second_page["next_cursor"]}
    ).json()
    assert ids_of(third_page) == expected[4:]
    # 分页边界：最后一页没有下一页
    assert third_page["next_cursor"] is None

    # 翻页不重复也不遗漏
    collected = ids_of(payload) + ids_of(second_page) + ids_of(third_page)
    assert collected == expected
    assert len(set(collected)) == len(expected)


def test_list_validates_query_parameters(admin: Admin) -> None:
    assert admin.get(PRODUCTS_PATH, {"limit": 101}).status_code == 422
    assert admin.get(PRODUCTS_PATH, {"limit": 0}).status_code == 422
    assert admin.get(PRODUCTS_PATH, {"limit": "abc"}).status_code == 422
    assert admin.get(PRODUCTS_PATH, {"archive_status": "unknown"}).status_code == 422
    assert admin.get(PRODUCTS_PATH, {"cursor": "not-a-cursor"}).status_code == 422
    assert admin.get(PRODUCTS_PATH, {"limit": 100}).status_code == 200


# --- 归档 -------------------------------------------------------------


def test_archive_stops_new_processing_but_keeps_history(
    admin: Admin, fake_products: FakeProducts
) -> None:
    created = create_product(admin, "双肩背包", "BP-001", "idem-a")
    product_id = created["product_id"]

    archived = admin.post(
        f"{PRODUCTS_PATH}/{product_id}/archive",
        {"expected_revision": created["revision"]},
        "archive-a",
    )
    assert archived.status_code == 200
    body = archived.json()
    assert body["archive_status"] == "ARCHIVED"
    assert body["revision"] == created["revision"] + 1
    assert body["product_id"] == product_id

    # 同键同体重放返回原结果，不重复归档
    replay = admin.post(
        f"{PRODUCTS_PATH}/{product_id}/archive",
        {"expected_revision": created["revision"]},
        "archive-a",
    )
    assert replay.status_code == 200
    assert replay.json() == body

    # 历史保留：仍可按身份读取
    read = admin.get(f"{PRODUCTS_PATH}/{product_id}")
    assert read.status_code == 200
    assert read.json()["archive_status"] == "ARCHIVED"
    assert read.json()["name"] == "双肩背包"

    # 停止新处理：编辑被拒且不写入任何修改
    writes_before = fake_products.write_calls
    edit = admin.patch(
        f"{PRODUCTS_PATH}/{product_id}",
        {"name": "归档后改名", "expected_revision": body["revision"]},
    )
    assert edit.status_code == 409
    assert edit.json()["code"] == "ARCHIVED_IMMUTABLE"
    assert fake_products.write_calls == writes_before
    assert admin.get(f"{PRODUCTS_PATH}/{product_id}").json()["name"] == "双肩背包"

    # 再次归档同样被拒
    again = admin.post(
        f"{PRODUCTS_PATH}/{product_id}/archive",
        {"expected_revision": body["revision"]},
        "archive-b",
    )
    assert again.status_code == 409
    assert again.json()["code"] == "ARCHIVED_IMMUTABLE"

    # 默认列表不含已归档商品，archive_status=all 仍可定位
    assert admin.get(PRODUCTS_PATH).json()["items"] == []
    assert ids_of(admin.get(PRODUCTS_PATH, {"archive_status": "all"}).json()) == [
        product_id
    ]
    assert ids_of(admin.get(PRODUCTS_PATH, {"archive_status": "ARCHIVED"}).json()) == [
        product_id
    ]
    assert admin.get(PRODUCTS_PATH, {"archive_status": "DRAFT"}).json()["items"] == []


def test_archive_rejects_stale_revision_without_writing(
    admin: Admin, fake_products: FakeProducts
) -> None:
    created = create_product(admin, "双肩背包", "BP-001", "idem-a")
    product_id = created["product_id"]

    renamed = admin.patch(
        f"{PRODUCTS_PATH}/{product_id}",
        {"name": "双肩背包 20L", "expected_revision": 1},
    )
    assert renamed.status_code == 200
    assert renamed.json()["revision"] == 2

    writes_before = fake_products.write_calls
    stale = admin.post(
        f"{PRODUCTS_PATH}/{product_id}/archive", {"expected_revision": 1}, "archive-stale"
    )
    assert stale.status_code == 409
    assert stale.json()["code"] == "REVISION_CONFLICT"
    assert stale.json()["current_revision"] == 2
    assert fake_products.write_calls == writes_before

    current = admin.get(f"{PRODUCTS_PATH}/{product_id}").json()
    assert current["archive_status"] == "DRAFT"
    assert current["revision"] == 2


# --- 旧版本写入 -------------------------------------------------------


def test_stale_revision_is_rejected_without_writing(
    admin: Admin, fake_products: FakeProducts
) -> None:
    first = create_product(admin, "双肩背包 20L", "BP-001", "idem-a")
    second = create_product(admin, "双肩背包 20L", "BP-002", "idem-b")

    renamed = admin.patch(
        f"{PRODUCTS_PATH}/{first['product_id']}",
        {"name": "双肩背包 20L 甲", "expected_revision": 1},
    )
    assert renamed.status_code == 200
    assert renamed.json()["revision"] == 2

    stale = admin.patch(
        f"{PRODUCTS_PATH}/{first['product_id']}",
        {"name": "过期页面的改名", "expected_revision": 1},
    )
    assert stale.status_code == 409
    body = stale.json()
    assert body["code"] == "REVISION_CONFLICT"
    assert body["current_revision"] == 2
    assert body["current"]["name"] == "双肩背包 20L 甲"

    # 过期写入不得覆盖已有修改，也不得改动另一个同名商品
    current = admin.get(f"{PRODUCTS_PATH}/{first['product_id']}").json()
    assert current["name"] == "双肩背包 20L 甲"
    assert current["revision"] == 2
    other = admin.get(f"{PRODUCTS_PATH}/{second['product_id']}").json()
    assert other["name"] == "双肩背包 20L"
    assert other["revision"] == 1

    # 按当前修订重新提交才能成功
    retried = admin.patch(
        f"{PRODUCTS_PATH}/{first['product_id']}",
        {"name": "双肩背包 20L 乙", "expected_revision": 2},
    )
    assert retried.status_code == 200
    assert retried.json()["revision"] == 3


# --- 范围隔离 ---------------------------------------------------------


def test_products_are_confined_to_the_requested_scope(
    admin: Admin, fake_products: FakeProducts
) -> None:
    in_demo = create_product(
        admin, "范围商品", "BP-001", "idem-a", scope_id=DEMO_SCOPE_ID
    )
    in_normal = create_product(admin, "范围商品", "BP-002", "idem-b")

    assert in_demo["scope_id"] == DEMO_SCOPE_ID
    assert in_normal["scope_id"] == workspace_module.NORMAL_SCOPE_ID

    normal_items = admin.get(PRODUCTS_PATH).json()
    assert ids_of(normal_items) == [in_normal["product_id"]]
    demo_items = admin.get(PRODUCTS_PATH, {"scope_id": DEMO_SCOPE_ID}).json()
    assert ids_of(demo_items) == [in_demo["product_id"]]

    # 列表不得混入其他范围
    other_items = admin.get(PRODUCTS_PATH, {"scope_id": OTHER_SCOPE_ID}).json()
    assert other_items["items"] == []

    # 跨范围读取返回 404
    assert admin.get(f"{PRODUCTS_PATH}/{in_demo['product_id']}").status_code == 404
    assert (
        admin.get(
            f"{PRODUCTS_PATH}/{in_demo['product_id']}", {"scope_id": DEMO_SCOPE_ID}
        ).status_code
        == 200
    )
    assert (
        admin.get(
            f"{PRODUCTS_PATH}/{in_normal['product_id']}", {"scope_id": DEMO_SCOPE_ID}
        ).status_code
        == 404
    )

    # 跨范围写入同样被拒绝且不写入任何修改
    writes_before = fake_products.write_calls
    cross = admin.patch(
        f"{PRODUCTS_PATH}/{in_demo['product_id']}",
        {"name": "越权改名", "expected_revision": 1},
    )
    assert cross.status_code == 404
    assert fake_products.write_calls == writes_before

    cross_archive = admin.post(
        f"{PRODUCTS_PATH}/{in_demo['product_id']}/archive",
        {"expected_revision": 1},
        "idem-cross",
    )
    assert cross_archive.status_code == 404
    assert fake_products.write_calls == writes_before

    kept = admin.get(
        f"{PRODUCTS_PATH}/{in_demo['product_id']}", {"scope_id": DEMO_SCOPE_ID}
    ).json()
    assert kept["name"] == "范围商品"
    assert kept["revision"] == 1
    assert kept["archive_status"] == "DRAFT"


def test_product_paths_never_redirect(admin: Admin) -> None:
    in_demo = create_product(
        admin, "尾斜杠商品", "BP-001", "idem-a", scope_id=DEMO_SCOPE_ID
    )

    # 跨范围读取即使带尾随斜杠也必须直接得到 404，不能是 307 重定向
    cross = admin.client.get(
        f"{PRODUCTS_PATH}/{in_demo['product_id']}/", follow_redirects=False
    )
    assert cross.status_code == 404

    in_scope = admin.client.get(
        f"{PRODUCTS_PATH}/{in_demo['product_id']}/",
        params={"scope_id": DEMO_SCOPE_ID},
        follow_redirects=False,
    )
    assert in_scope.status_code == 200

    collection = admin.client.get(f"{PRODUCTS_PATH}/", follow_redirects=False)
    assert collection.status_code == 200
    assert ids_of(collection.json()) == []


# --- 验收场景 ---------------------------------------------------------


def test_acceptance_two_same_name_products_exact_query_and_archive(admin: Admin) -> None:
    first = create_product(admin, "双肩背包 20L", "BP-001", "idem-a")
    second = create_product(admin, "双肩背包 20L", "BP-002", "idem-b")
    assert first["product_id"] != second["product_id"]
    assert first["archive_status"] == "DRAFT"
    assert second["archive_status"] == "DRAFT"

    # 精确查询其中一款
    exact = admin.get(PRODUCTS_PATH, {"internal_code": "BP-002"}).json()
    assert ids_of(exact) == [second["product_id"]]
    detail = admin.get(f"{PRODUCTS_PATH}/{second['product_id']}").json()
    assert detail["name"] == second["name"]
    assert detail["revision"] == second["revision"]
    assert detail["archive_status"] == second["archive_status"]

    # 归档并再次读取
    archived = admin.post(
        f"{PRODUCTS_PATH}/{second['product_id']}/archive",
        {"expected_revision": second["revision"]},
        "archive-second",
    )
    assert archived.status_code == 200
    assert archived.json()["archive_status"] == "ARCHIVED"

    after = admin.get(f"{PRODUCTS_PATH}/{second['product_id']}")
    assert after.status_code == 200
    assert after.json()["archive_status"] == "ARCHIVED"
    assert after.json()["revision"] == second["revision"] + 1

    # 归档后停止新处理
    rejected = admin.patch(
        f"{PRODUCTS_PATH}/{second['product_id']}",
        {"name": "归档后改名", "expected_revision": after.json()["revision"]},
    )
    assert rejected.status_code == 409
    assert rejected.json()["code"] == "ARCHIVED_IMMUTABLE"

    # 另一款不受影响，仍可按内部编码精确查询
    still = admin.get(PRODUCTS_PATH, {"internal_code": "BP-001"}).json()
    assert ids_of(still) == [first["product_id"]]
    assert still["items"][0]["archive_status"] == "DRAFT"

    # 旧版本写入被拒
    stale = admin.patch(
        f"{PRODUCTS_PATH}/{first['product_id']}",
        {"name": "旧页面改名", "expected_revision": first["revision"]},
    )
    assert stale.status_code == 200
    stale_again = admin.patch(
        f"{PRODUCTS_PATH}/{first['product_id']}",
        {"name": "更旧页面改名", "expected_revision": first["revision"]},
    )
    assert stale_again.status_code == 409
    assert stale_again.json()["code"] == "REVISION_CONFLICT"
    assert stale_again.json()["current_revision"] == first["revision"] + 1
    kept = admin.get(f"{PRODUCTS_PATH}/{first['product_id']}").json()
    assert kept["name"] == "旧页面改名"
