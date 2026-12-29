"""单款档案检查任务契约测试（不需要 Docker）。

用内存替身替换会话、工作台、商品与任务存储，逐条断言任务 20 的接口契约：
入队只返回已受理、同键幂等与异载荷冲突、过期修订与归档商品拒绝、
终态事件流与重连补发、重试与取消的拒绝规则、范围隔离与无凭据泄露。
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
import app.tasks as tasks_module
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
TASKS_PATH = "/api/v1/tasks"
WORKBENCH_PATH = "/api/v1/workbench"

DEMO_SCOPE_ID = "scope-demo-a"
OTHER_SCOPE_ID = "scope-demo-b"
DEMO_ID = "demo-a"

FORBIDDEN_FIELD_NAMES = (
    "password",
    "secret",
    "token",
    "api_key",
    "access_key",
    "credential",
    "cookie",
    "private_key",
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
    """内存工作台存储：范围解析、幂等记录与演示实例。"""

    WorkspaceStoreError = workspace_module.WorkspaceStoreError
    NORMAL_SCOPE_ID = workspace_module.NORMAL_SCOPE_ID

    def __init__(self) -> None:
        self.demo_scopes: dict[str, str] = {
            DEMO_SCOPE_ID: "演示实例甲",
            OTHER_SCOPE_ID: "演示实例乙",
        }
        self.records: dict[tuple[str, str], dict[str, Any]] = {}
        self.reset_calls = 0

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

    def get_demo(self, demo_id: str) -> workspace_module.ScopeRecord | None:
        if demo_id != DEMO_ID:
            return None
        return workspace_module.ScopeRecord(
            scope_id=DEMO_SCOPE_ID,
            kind=workspace_module.DEMO_SCOPE_KIND,
            name=self.demo_scopes[DEMO_SCOPE_ID],
            demo_id=DEMO_ID,
        )

    def list_scopes(self) -> list[workspace_module.ScopeRecord]:
        return [workspace_module.normal_scope()]

    def modules_payload(self) -> list[dict[str, Any]]:
        return workspace_module.modules_payload()

    def list_samples(self, scope_id: str) -> list[str]:
        return []

    def count_scope_data(self, scope_id: str) -> dict[str, int]:
        return {field: 0 for field in workspace_module.IMPACT_FIELDS}

    def reset_scope(self, scope_id: str) -> dict[str, int]:
        self.reset_calls += 1
        return self.count_scope_data(scope_id)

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
    """内存商品存储：只提供任务接口用到的读取与归档状态。"""

    ProductStoreError = products_module.ProductStoreError
    ARCHIVED_STATUS = products_module.ARCHIVED_STATUS
    DRAFT_STATUS = products_module.DRAFT_STATUS

    def __init__(self) -> None:
        self.rows: dict[str, products_module.ProductRecord] = {}
        self._counter = 0

    def add(self, scope_id: str, name: str, internal_code: str) -> products_module.ProductRecord:
        self._counter += 1
        created_at = datetime.now(timezone.utc) + timedelta(microseconds=self._counter)
        record = products_module.ProductRecord(
            product_id=f"prd-{self._counter:04d}",
            scope_id=scope_id,
            internal_code=internal_code,
            name=name,
            archive_status=products_module.DRAFT_STATUS,
            revision=1,
            created_at=created_at,
            updated_at=created_at,
        )
        self.rows[record.product_id] = record
        return record

    def archive(self, product_id: str) -> None:
        record = self.rows[product_id]
        self.rows[product_id] = products_module.ProductRecord(
            product_id=record.product_id,
            scope_id=record.scope_id,
            internal_code=record.internal_code,
            name=record.name,
            archive_status=products_module.ARCHIVED_STATUS,
            revision=record.revision + 1,
            created_at=record.created_at,
            updated_at=datetime.now(timezone.utc),
        )

    def get_product(
        self, scope_id: str, product_id: str
    ) -> products_module.ProductRecord | None:
        record = self.rows.get((product_id or "").strip())
        if record is None or record.scope_id != scope_id:
            return None
        return record


class FakeTasks:
    """内存任务存储，语义与 tasks 模块一致。

    幂等占位与任务写入同时生效：同键同体返回原任务，同键异体抛出冲突且不建任务。
    """

    TaskStoreError = tasks_module.TaskStoreError
    InvalidCursorError = tasks_module.InvalidCursorError
    IdempotencyConflictError = tasks_module.IdempotencyConflictError
    TaskNotRetryableError = tasks_module.TaskNotRetryableError
    TaskNotCancellableError = tasks_module.TaskNotCancellableError
    TaskRevisionConflictError = tasks_module.TaskRevisionConflictError

    VALID_OPERATIONS = tasks_module.VALID_OPERATIONS
    VALID_STATUSES = tasks_module.VALID_STATUSES
    TERMINAL_STATUSES = tasks_module.TERMINAL_STATUSES
    ACTIVE_STATUSES = tasks_module.ACTIVE_STATUSES
    PENDING_STATUS = tasks_module.PENDING_STATUS
    RUNNING_STATUS = tasks_module.RUNNING_STATUS
    SUCCEEDED_STATUS = tasks_module.SUCCEEDED_STATUS
    FAILED_STATUS = tasks_module.FAILED_STATUS
    CANCELLED_STATUS = tasks_module.CANCELLED_STATUS
    DEFAULT_LIMIT = tasks_module.DEFAULT_LIMIT
    MAX_LIMIT = tasks_module.MAX_LIMIT
    MAX_NOTE_LENGTH = tasks_module.MAX_NOTE_LENGTH
    MAX_ATTEMPTS = tasks_module.MAX_ATTEMPTS

    def __init__(self, workspace: FakeWorkspace) -> None:
        self.workspace = workspace
        self.rows: dict[str, tasks_module.TaskRecord] = {}
        self.events: dict[str, list[dict[str, Any]]] = {}
        self.diagnostics: list[dict[str, Any]] = []
        self._counter = 0
        self._event_seq = 0

    def _next_event_id(self) -> int:
        self._event_seq += 1
        return self._event_seq

    def _append(
        self,
        task_id: str,
        event_type: str,
        revision: int,
        trace_id: str,
        payload: dict[str, Any],
    ) -> None:
        self.events.setdefault(task_id, []).append(
            {
                "id": self._next_event_id(),
                "type": event_type,
                "revision": int(revision),
                "trace_id": trace_id,
                "task_id": task_id,
                "payload": payload,
            }
        )

    def _replace(self, record: tasks_module.TaskRecord, **changes: Any) -> tasks_module.TaskRecord:
        values = {
            "task_id": record.task_id,
            "trace_id": record.trace_id,
            "scope_id": record.scope_id,
            "product_id": record.product_id,
            "operation": record.operation,
            "status": record.status,
            "attempt": record.attempt,
            "max_attempts": record.max_attempts,
            "input_revision": record.input_revision,
            "execution_generation": record.execution_generation,
            "retryable": record.retryable,
            "failure_category": record.failure_category,
            "lease_until": record.lease_until,
            "revision": record.revision,
            "created_at": record.created_at,
            "updated_at": record.updated_at,
        }
        values.update(changes)
        updated = tasks_module.TaskRecord(**values)
        self.rows[updated.task_id] = updated
        return updated

    def create_task(
        self,
        scope_id: str,
        product_id: str,
        operation: str,
        input_revision: int,
        idem_namespace: str,
        idem_key: str,
        fingerprint: str,
        note: str | None = None,
    ) -> tasks_module.TaskCreation:
        key = (idem_namespace, idem_key)
        stored = self.workspace.records.get(key)
        if stored is not None:
            if stored["fingerprint"] != fingerprint:
                raise tasks_module.IdempotencyConflictError("idempotency conflict")
            return tasks_module.TaskCreation(
                body=json.loads(stored["body"]),
                status_code=int(stored["status_code"]),
                replayed=True,
            )

        self._counter += 1
        created_at = datetime.now(timezone.utc) + timedelta(microseconds=self._counter)
        record = tasks_module.TaskRecord(
            task_id=f"tsk-{self._counter:04d}",
            trace_id=f"trc-{self._counter:04d}",
            scope_id=scope_id,
            product_id=product_id,
            operation=operation,
            status=tasks_module.PENDING_STATUS,
            attempt=1,
            max_attempts=tasks_module.MAX_ATTEMPTS,
            input_revision=int(input_revision),
            execution_generation=1,
            retryable=False,
            failure_category=None,
            lease_until=None,
            revision=1,
            created_at=created_at,
            updated_at=created_at,
        )
        self.rows[record.task_id] = record
        self._append(
            record.task_id,
            tasks_module.EVENT_NODE_FINISHED,
            record.revision,
            record.trace_id,
            {"node": "enqueue", "status": record.status},
        )
        body = {
            "task_id": record.task_id,
            "trace_id": record.trace_id,
            "status": tasks_module.PENDING_STATUS,
            "operation": record.operation,
            "product_id": record.product_id,
            "input_revision": int(record.input_revision),
            "task_url": f"{TASKS_PATH}/{record.task_id}",
            "events_url": f"{TASKS_PATH}/{record.task_id}/events",
        }
        self.workspace.records[key] = {
            "fingerprint": fingerprint,
            "status_code": 202,
            "body": json.dumps(body, ensure_ascii=False, sort_keys=True),
        }
        return tasks_module.TaskCreation(body=body, status_code=202, replayed=False)

    def get_task(self, scope_id: str, task_id: str) -> tasks_module.TaskRecord | None:
        record = self.rows.get((task_id or "").strip())
        if record is None or record.scope_id != scope_id:
            return None
        return record

    def list_tasks(
        self,
        scope_id: str,
        status: str | None = None,
        product_id: str | None = None,
        cursor: str | None = None,
        limit: int = tasks_module.DEFAULT_LIMIT,
    ) -> tuple[list[tasks_module.TaskRecord], str | None]:
        items = [record for record in self.rows.values() if record.scope_id == scope_id]
        status_value = (status or "").strip().upper()
        if status_value:
            items = [record for record in items if record.status == status_value]
        product_value = (product_id or "").strip()
        if product_value:
            items = [record for record in items if record.product_id == product_value]
        items.sort(key=lambda record: (record.created_at, record.task_id))
        if cursor:
            cursor_created_at, cursor_task_id = tasks_module.decode_cursor(cursor)
            items = [
                record
                for record in items
                if (record.created_at, record.task_id)
                > (cursor_created_at, cursor_task_id)
            ]
        page = items[: int(limit)]
        next_cursor = (
            tasks_module.encode_cursor(page[-1])
            if len(items) > int(limit) and page
            else None
        )
        return page, next_cursor

    def list_events(
        self, task_id: str, after_id: int | None = None
    ) -> list[dict[str, Any]]:
        events = self.events.get((task_id or "").strip(), [])
        if after_id is None:
            return list(events)
        return [event for event in events if int(event["id"]) > int(after_id)]

    def get_last_event_id(self, task_id: str) -> int:
        events = self.events.get((task_id or "").strip(), [])
        return int(events[-1]["id"]) if events else 0

    def get_event_history_state(
        self, task_id: str, after_id: int | None
    ) -> tuple[str, int]:
        events = self.events.get((task_id or "").strip(), [])
        max_id = int(events[-1]["id"]) if events else 0
        if after_id is None or int(after_id) <= max_id:
            return "ok", max_id
        return "gap", max_id

    def count_by_status(self, scope_id: str) -> dict[str, int]:
        counts = {status: 0 for status in tasks_module.VALID_STATUSES}
        for record in self.rows.values():
            if record.scope_id == scope_id:
                counts[record.status] = counts.get(record.status, 0) + 1
        return counts

    def has_active_tasks(self, scope_id: str) -> bool:
        return any(
            record.scope_id == scope_id
            and record.status in tasks_module.ACTIVE_STATUSES
            for record in self.rows.values()
        )

    def retry_task(
        self, scope_id: str, task_id: str, expected_revision: int
    ) -> tasks_module.TaskRecord | None:
        current = self.get_task(scope_id, task_id)
        if current is None:
            return None
        if (
            current.status != tasks_module.FAILED_STATUS
            or not current.retryable
            or int(current.attempt) >= int(current.max_attempts)
        ):
            raise tasks_module.TaskNotRetryableError(current)
        if int(current.revision) != int(expected_revision):
            raise tasks_module.TaskRevisionConflictError(current)
        updated = self._replace(
            current,
            status=tasks_module.PENDING_STATUS,
            attempt=current.attempt + 1,
            execution_generation=current.execution_generation + 1,
            retryable=False,
            failure_category=None,
            revision=current.revision + 1,
            updated_at=datetime.now(timezone.utc),
        )
        self._append(
            updated.task_id,
            tasks_module.EVENT_NODE_FINISHED,
            updated.revision,
            updated.trace_id,
            {"node": "retry", "status": updated.status},
        )
        return updated

    def cancel_task(
        self, scope_id: str, task_id: str
    ) -> tasks_module.TaskRecord | None:
        current = self.get_task(scope_id, task_id)
        if current is None:
            return None
        if current.status in tasks_module.TERMINAL_STATUSES:
            raise tasks_module.TaskNotCancellableError(current)
        updated = self._replace(
            current,
            status=tasks_module.CANCELLED_STATUS,
            retryable=False,
            lease_until=None,
            revision=current.revision + 1,
            updated_at=datetime.now(timezone.utc),
        )
        self._append(
            updated.task_id,
            tasks_module.EVENT_NODE_FINISHED,
            updated.revision,
            updated.trace_id,
            {"node": "cancel", "status": updated.status},
        )
        return updated

    # --- 测试辅助：模拟 Worker 写回结果 --------------------------------

    def finish(self, task_id: str, status: str, retryable: bool = False) -> None:
        current = self.rows[task_id]
        updated = self._replace(
            current,
            status=status,
            retryable=retryable,
            failure_category=(
                tasks_module.FAILURE_TECHNICAL
                if status == tasks_module.FAILED_STATUS
                else None
            ),
            revision=current.revision + 1,
            updated_at=datetime.now(timezone.utc),
        )
        event_type = (
            tasks_module.EVENT_COMPLETED
            if status == tasks_module.SUCCEEDED_STATUS
            else tasks_module.EVENT_FAILED
        )
        self._append(
            updated.task_id,
            event_type,
            updated.revision,
            updated.trace_id,
            {"node": "profile_check", "status": updated.status},
        )


@dataclass
class Admin:
    client: TestClient
    csrf: str

    def get(self, path: str, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None):
        return self.client.get(path, params=params, headers=headers)

    def post(
        self,
        path: str,
        body: dict[str, Any] | None,
        idem_key: str | None = "idem-default",
        params: dict[str, Any] | None = None,
    ):
        merged: dict[str, str] = {
            "Origin": ALLOWED_ORIGIN,
            main.CSRF_HEADER_NAME: self.csrf,
        }
        if idem_key is not None:
            merged[main.IDEMPOTENCY_HEADER_NAME] = idem_key
        return self.client.post(path, json=body, params=params, headers=merged)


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
def fake_tasks(monkeypatch: pytest.MonkeyPatch, fake_workspace: FakeWorkspace) -> FakeTasks:
    fake = FakeTasks(fake_workspace)
    monkeypatch.setattr(main, "tasks", fake)
    return fake


@pytest.fixture()
def admin(
    monkeypatch: pytest.MonkeyPatch,
    fake_workspace: FakeWorkspace,
    fake_products: FakeProducts,
    fake_tasks: FakeTasks,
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


def enqueue(
    admin: Admin,
    product_id: str,
    expected_revision: int = 1,
    idem_key: str = "idem-task-1",
    scope_id: str | None = None,
    note: str | None = None,
):
    body: dict[str, Any] = {
        "operation": "profile_check",
        "expected_revision": expected_revision,
    }
    if note is not None:
        body["note"] = note
    if scope_id is not None:
        body["scope_id"] = scope_id
    params = {"scope_id": scope_id} if scope_id is not None else None
    return admin.post(
        f"{PRODUCTS_PATH}/{product_id}/tasks", body, idem_key, params=params
    )


def assert_no_credentials(payload: Any) -> None:
    text = json.dumps(payload, ensure_ascii=False)
    lowered = text.lower()
    for name in FORBIDDEN_FIELD_NAMES:
        assert name not in lowered, name


# --- 入队、幂等与拒绝规则 ---------------------------------------------


def test_enqueue_returns_accepted_only(admin: Admin, fake_products: FakeProducts) -> None:
    product = fake_products.add("normal", "双肩背包", "BP-001")
    response = enqueue(admin, product.product_id, product.revision, "idem-a")
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] == "PENDING"
    assert isinstance(body["task_id"], str) and body["task_id"]
    assert isinstance(body["trace_id"], str) and body["trace_id"]
    assert body["operation"] == "profile_check"
    assert body["product_id"] == product.product_id
    assert body["input_revision"] == product.revision
    assert body["task_url"] == f"{TASKS_PATH}/{body['task_id']}"
    assert body["events_url"] == f"{TASKS_PATH}/{body['task_id']}/events"
    assert_no_credentials(body)


def test_enqueue_requires_idempotency_key_and_session(
    admin: Admin, fake_products: FakeProducts
) -> None:
    product = fake_products.add("normal", "双肩背包", "BP-001")
    missing_key = enqueue(admin, product.product_id, product.revision, None)
    assert missing_key.status_code == 400

    anonymous = TestClient(main.app)
    anonymous.cookies.clear()
    unauthenticated = anonymous.post(
        f"{PRODUCTS_PATH}/{product.product_id}/tasks",
        json={"operation": "profile_check", "expected_revision": product.revision},
    )
    assert unauthenticated.status_code == 401


def test_enqueue_requires_csrf_and_origin(
    admin: Admin, fake_products: FakeProducts
) -> None:
    product = fake_products.add("normal", "双肩背包", "BP-001")
    path = f"{PRODUCTS_PATH}/{product.product_id}/tasks"
    body = {"operation": "profile_check", "expected_revision": product.revision}

    no_csrf = admin.client.post(
        path,
        json=body,
        headers={
            "Origin": ALLOWED_ORIGIN,
            main.IDEMPOTENCY_HEADER_NAME: "idem-no-csrf",
        },
    )
    assert no_csrf.status_code == 403

    bad_origin = admin.client.post(
        path,
        json=body,
        headers={
            "Origin": "http://evil.example",
            main.CSRF_HEADER_NAME: admin.csrf,
            main.IDEMPOTENCY_HEADER_NAME: "idem-bad-origin",
        },
    )
    assert bad_origin.status_code == 403


def test_same_key_same_body_replays_without_second_task(
    admin: Admin, fake_products: FakeProducts, fake_tasks: FakeTasks
) -> None:
    product = fake_products.add("normal", "双肩背包", "BP-001")
    first = enqueue(admin, product.product_id, product.revision, "idem-replay")
    second = enqueue(admin, product.product_id, product.revision, "idem-replay")
    assert first.status_code == 202
    assert second.status_code == 202
    assert first.json()["task_id"] == second.json()["task_id"]
    assert len(fake_tasks.rows) == 1


def test_same_key_different_body_conflicts(
    admin: Admin, fake_products: FakeProducts, fake_tasks: FakeTasks
) -> None:
    product = fake_products.add("normal", "双肩背包", "BP-001")
    enqueue(admin, product.product_id, product.revision, "idem-conflict")
    conflict = enqueue(
        admin, product.product_id, product.revision, "idem-conflict", note="换载荷"
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"
    assert len(fake_tasks.rows) == 1


def test_stale_revision_is_rejected_without_enqueue(
    admin: Admin, fake_products: FakeProducts, fake_tasks: FakeTasks
) -> None:
    product = fake_products.add("normal", "双肩背包", "BP-001")
    response = enqueue(admin, product.product_id, product.revision + 1, "idem-stale")
    assert response.status_code == 409
    assert response.json()["code"] == "STALE_REVISION"
    assert fake_tasks.rows == {}


def test_archived_product_cannot_start(admin: Admin, fake_products: FakeProducts) -> None:
    product = fake_products.add("normal", "双肩背包", "BP-001")
    fake_products.archive(product.product_id)
    archived = fake_products.get_product("normal", product.product_id)
    assert archived is not None
    response = enqueue(admin, product.product_id, archived.revision, "idem-archived")
    assert response.status_code == 422
    assert response.json()["code"] == "PRODUCT_ARCHIVED"


def test_unknown_product_and_other_scope_are_not_found(
    admin: Admin, fake_products: FakeProducts
) -> None:
    assert enqueue(admin, "prd-missing", 1, "idem-missing").status_code == 404
    assert (
        enqueue(admin, "prd-missing", 1, "idem-missing-2").json()["code"]
        == "PRODUCT_NOT_FOUND"
    )

    product = fake_products.add(DEMO_SCOPE_ID, "演示商品", "DM-001")
    cross_scope = enqueue(admin, product.product_id, product.revision, "idem-cross")
    assert cross_scope.status_code == 404
    assert cross_scope.json()["code"] == "PRODUCT_NOT_FOUND"


def test_unsupported_operation_is_rejected(
    admin: Admin, fake_products: FakeProducts
) -> None:
    product = fake_products.add("normal", "双肩背包", "BP-001")
    response = admin.post(
        f"{PRODUCTS_PATH}/{product.product_id}/tasks",
        {"operation": "listing_generation", "expected_revision": product.revision},
        "idem-operation",
    )
    assert response.status_code == 422


# --- 列表、详情与范围隔离 ---------------------------------------------


def test_list_and_detail_expose_required_fields(
    admin: Admin, fake_products: FakeProducts
) -> None:
    product = fake_products.add("normal", "双肩背包", "BP-001")
    task_id = enqueue(admin, product.product_id, product.revision, "idem-list").json()[
        "task_id"
    ]

    listing = admin.get(TASKS_PATH)
    assert listing.status_code == 200
    payload = listing.json()
    assert isinstance(payload["items"], list)
    assert payload["next_cursor"] is None
    assert [item["task_id"] for item in payload["items"]] == [task_id]

    detail = admin.get(f"{TASKS_PATH}/{task_id}")
    assert detail.status_code == 200
    body = detail.json()
    for field in (
        "task_id",
        "trace_id",
        "status",
        "attempt",
        "max_attempts",
        "input_revision",
        "execution_generation",
        "retryable",
        "failure_category",
        "lease_until",
        "created_at",
        "updated_at",
    ):
        assert field in body, field
    assert body["attempt"] == 1
    assert body["max_attempts"] == 3
    assert body["execution_generation"] >= 1
    assert isinstance(body["retryable"], bool)
    assert_no_credentials(body)


def test_list_filters_and_limits(admin: Admin, fake_products: FakeProducts) -> None:
    product = fake_products.add("normal", "双肩背包", "BP-001")
    task_id = enqueue(admin, product.product_id, product.revision, "idem-filter").json()[
        "task_id"
    ]

    filtered = admin.get(TASKS_PATH, {"status": "PENDING"})
    assert [item["task_id"] for item in filtered.json()["items"]] == [task_id]

    by_product = admin.get(TASKS_PATH, {"product_id": product.product_id})
    assert [item["task_id"] for item in by_product.json()["items"]] == [task_id]

    assert admin.get(TASKS_PATH, {"status": "NOT_A_STATUS"}).status_code == 422
    assert admin.get(TASKS_PATH, {"limit": "101"}).status_code == 422
    assert admin.get(TASKS_PATH, {"limit": "abc"}).status_code == 422
    assert admin.get(TASKS_PATH, {"cursor": "not-a-cursor"}).status_code == 422


def test_tasks_are_isolated_by_scope(
    admin: Admin, fake_products: FakeProducts
) -> None:
    product = fake_products.add(DEMO_SCOPE_ID, "演示商品", "DM-001")
    task_id = enqueue(
        admin, product.product_id, product.revision, "idem-scope", scope_id=DEMO_SCOPE_ID
    ).json()["task_id"]

    other_list = admin.get(TASKS_PATH, {"scope_id": "normal"})
    assert other_list.json()["items"] == []

    cross_read = admin.get(f"{TASKS_PATH}/{task_id}")
    assert cross_read.status_code == 404
    assert cross_read.json()["code"] == "TASK_NOT_FOUND"

    own_read = admin.get(f"{TASKS_PATH}/{task_id}", {"scope_id": DEMO_SCOPE_ID})
    assert own_read.status_code == 200


# --- 事件流 -----------------------------------------------------------


def test_events_stream_returns_history_and_closes(
    admin: Admin, fake_products: FakeProducts, fake_tasks: FakeTasks
) -> None:
    product = fake_products.add("normal", "双肩背包", "BP-001")
    task_id = enqueue(admin, product.product_id, product.revision, "idem-events").json()[
        "task_id"
    ]
    fake_tasks.finish(task_id, fake_tasks.SUCCEEDED_STATUS)

    response = admin.get(f"{TASKS_PATH}/{task_id}/events")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    text = response.text
    assert "event: node_finished" in text
    assert "event: completed" in text
    assert "data: " in text

    frames = [line for line in text.splitlines() if line.startswith("data: ")]
    events = [json.loads(line[len("data: ") :]) for line in frames]
    assert len(events) == 2
    ids = [event["id"] for event in events]
    assert ids == sorted(ids)
    for event in events:
        assert event["type"] in (
            "node_finished",
            "waiting_human",
            "failed",
            "completed",
        )
        assert isinstance(event["revision"], int)
        assert isinstance(event["trace_id"], str) and event["trace_id"]
    assert_no_credentials(events)


def test_events_reconnect_only_sends_newer_events(
    admin: Admin, fake_products: FakeProducts, fake_tasks: FakeTasks
) -> None:
    product = fake_products.add("normal", "双肩背包", "BP-001")
    task_id = enqueue(admin, product.product_id, product.revision, "idem-reconnect").json()[
        "task_id"
    ]
    fake_tasks.finish(task_id, fake_tasks.SUCCEEDED_STATUS)

    first = admin.get(f"{TASKS_PATH}/{task_id}/events")
    frames = [line for line in first.text.splitlines() if line.startswith("data: ")]
    events = [json.loads(line[len("data: ") :]) for line in frames]
    last_id = events[-1]["id"]

    before = len(fake_tasks.rows)
    resumed = admin.get(
        f"{TASKS_PATH}/{task_id}/events", headers={"Last-Event-ID": str(last_id)}
    )
    assert resumed.status_code == 200
    resumed_frames = [
        line for line in resumed.text.splitlines() if line.startswith("data: ")
    ]
    assert resumed_frames == []
    # 重连不得产生新的执行尝试
    assert len(fake_tasks.rows) == before
    assert fake_tasks.rows[task_id].attempt == 1


def test_events_require_session_and_scope(
    admin: Admin, fake_products: FakeProducts
) -> None:
    product = fake_products.add(DEMO_SCOPE_ID, "演示商品", "DM-001")
    task_id = enqueue(
        admin, product.product_id, product.revision, "idem-events-scope", scope_id=DEMO_SCOPE_ID
    ).json()["task_id"]

    anonymous = TestClient(main.app)
    anonymous.cookies.clear()
    assert anonymous.get(f"{TASKS_PATH}/{task_id}/events").status_code == 401

    cross_scope = admin.get(f"{TASKS_PATH}/{task_id}/events")
    assert cross_scope.status_code == 404
    assert cross_scope.json()["code"] == "TASK_NOT_FOUND"


# --- 重试与取消 -------------------------------------------------------


def test_retry_rejects_non_retryable_tasks(
    admin: Admin, fake_products: FakeProducts, fake_tasks: FakeTasks
) -> None:
    product = fake_products.add("normal", "双肩背包", "BP-001")
    task_id = enqueue(admin, product.product_id, product.revision, "idem-retry-1").json()[
        "task_id"
    ]
    revision = admin.get(f"{TASKS_PATH}/{task_id}").json()["revision"]

    pending = admin.post(
        f"{TASKS_PATH}/{task_id}/retry", {"expected_revision": revision}, "idem-r1"
    )
    assert pending.status_code == 409
    assert pending.json()["code"] == "TASK_NOT_RETRYABLE"

    fake_tasks.finish(task_id, fake_tasks.SUCCEEDED_STATUS)
    succeeded_revision = admin.get(f"{TASKS_PATH}/{task_id}").json()["revision"]
    succeeded = admin.post(
        f"{TASKS_PATH}/{task_id}/retry",
        {"expected_revision": succeeded_revision},
        "idem-r2",
    )
    assert succeeded.status_code == 409
    assert succeeded.json()["code"] == "TASK_NOT_RETRYABLE"

    missing = admin.post(
        f"{TASKS_PATH}/tsk-missing/retry", {"expected_revision": 1}, "idem-r3"
    )
    assert missing.status_code == 404
    assert missing.json()["code"] == "TASK_NOT_FOUND"


def test_retry_increases_attempt_and_generation(
    admin: Admin, fake_products: FakeProducts, fake_tasks: FakeTasks
) -> None:
    product = fake_products.add("normal", "双肩背包", "BP-001")
    other = fake_products.add("normal", "另一款", "BP-002")
    task_id = enqueue(admin, product.product_id, product.revision, "idem-retry-2").json()[
        "task_id"
    ]
    other_id = enqueue(admin, other.product_id, other.revision, "idem-retry-3").json()[
        "task_id"
    ]
    fake_tasks.finish(task_id, fake_tasks.FAILED_STATUS, retryable=True)
    revision = admin.get(f"{TASKS_PATH}/{task_id}").json()["revision"]

    retried = admin.post(
        f"{TASKS_PATH}/{task_id}/retry", {"expected_revision": revision}, "idem-r4"
    )
    assert retried.status_code == 200, retried.text
    body = retried.json()
    assert body["status"] == "PENDING"
    assert body["attempt"] == 2
    assert body["execution_generation"] == 2

    # 其他任务不受影响
    other_detail = admin.get(f"{TASKS_PATH}/{other_id}").json()
    assert other_detail["attempt"] == 1
    assert other_detail["execution_generation"] == 1


def test_retry_requires_idempotency_key(
    admin: Admin, fake_products: FakeProducts, fake_tasks: FakeTasks
) -> None:
    product = fake_products.add("normal", "双肩背包", "BP-001")
    task_id = enqueue(admin, product.product_id, product.revision, "idem-retry-4").json()[
        "task_id"
    ]
    fake_tasks.finish(task_id, fake_tasks.FAILED_STATUS, retryable=True)
    revision = admin.get(f"{TASKS_PATH}/{task_id}").json()["revision"]
    response = admin.post(
        f"{TASKS_PATH}/{task_id}/retry", {"expected_revision": revision}, None
    )
    assert response.status_code == 400


def test_cancel_rules(admin: Admin, fake_products: FakeProducts, fake_tasks: FakeTasks) -> None:
    product = fake_products.add("normal", "双肩背包", "BP-001")
    task_id = enqueue(admin, product.product_id, product.revision, "idem-cancel-1").json()[
        "task_id"
    ]

    cancelled = admin.post(f"{TASKS_PATH}/{task_id}/cancel", None, "idem-c1")
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "CANCELLED"

    again = admin.post(f"{TASKS_PATH}/{task_id}/cancel", None, "idem-c2")
    assert again.status_code == 409
    assert again.json()["code"] == "TASK_NOT_CANCELLABLE"

    missing = admin.post(f"{TASKS_PATH}/tsk-missing/cancel", None, "idem-c3")
    assert missing.status_code == 404
    assert missing.json()["code"] == "TASK_NOT_FOUND"


# --- 工作台失败计数与演示重置 -----------------------------------------


def test_workbench_reports_failed_count_and_filter_url(
    admin: Admin, fake_products: FakeProducts, fake_tasks: FakeTasks
) -> None:
    product = fake_products.add("normal", "双肩背包", "BP-001")
    task_id = enqueue(admin, product.product_id, product.revision, "idem-wb").json()[
        "task_id"
    ]
    fake_tasks.finish(task_id, fake_tasks.FAILED_STATUS, retryable=True)

    response = admin.get(WORKBENCH_PATH)
    assert response.status_code == 200
    summary = response.json()["tasks"]
    assert summary["failed"] == 1
    assert summary["failed_url"].endswith("status=FAILED")
    assert "scope_id=normal" in summary["failed_url"]

    filtered = admin.get(TASKS_PATH, {"status": "FAILED"})
    assert [item["task_id"] for item in filtered.json()["items"]] == [task_id]


def test_demo_reset_is_rejected_while_task_is_active(
    admin: Admin, fake_products: FakeProducts, fake_tasks: FakeTasks
) -> None:
    product = fake_products.add(DEMO_SCOPE_ID, "演示商品", "DM-001")
    task_id = enqueue(
        admin, product.product_id, product.revision, "idem-reset", scope_id=DEMO_SCOPE_ID
    ).json()["task_id"]
    assert fake_tasks.rows[task_id].status == fake_tasks.PENDING_STATUS

    reset = admin.post(
        f"/api/v1/demos/{DEMO_ID}/reset",
        {"confirm": True, "scope_id": DEMO_SCOPE_ID},
        "idem-reset-1",
    )
    assert reset.status_code == 409
    assert reset.json()["code"] == "DEMO_HAS_ACTIVE_TASK"
    assert fake_tasks.rows[task_id].status == fake_tasks.PENDING_STATUS

    fake_tasks.finish(task_id, fake_tasks.SUCCEEDED_STATUS)
    allowed = admin.post(
        f"/api/v1/demos/{DEMO_ID}/reset",
        {"confirm": True, "scope_id": DEMO_SCOPE_ID},
        "idem-reset-2",
    )
    assert allowed.status_code == 200
    assert allowed.json()["status"] == "reset"
