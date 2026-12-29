"""任务 25：实时进度与断线恢复契约测试（不需要 Docker）。

用内存替身替换会话、工作台、商品与任务存储，逐条断言事件流、重连、缺口、
过期、持续离线轮询、会话过期与范围隔离，并核对最终快照与查询一致、尝试数不变。

运行步骤（项目根目录）：
    uv sync
    uv run pytest tests/test_task_events_contract.py -v
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))

import app.main as main
import app.tasks as tasks_module
from app.security import PBKDF2_ITERATIONS
from test_task_contract import (
    ADMIN_PASSWORD,
    ADMIN_SALT,
    ADMIN_USERNAME,
    ALLOWED_ORIGIN,
    DEMO_SCOPE_ID,
    TASKS_PATH,
    Admin,
    FakeProducts,
    FakeSessionStore,
    FakeTasks,
    FakeWorkspace,
    assert_no_credentials,
    enqueue,
)

ADMIN_PASSWORD_HASH = hashlib.pbkdf2_hmac(
    "sha256",
    ADMIN_PASSWORD.encode("utf-8"),
    ADMIN_SALT.encode("utf-8"),
    PBKDF2_ITERATIONS,
).hex()

SESSION_PATH = "/api/v1/session"
PRODUCTS_PATH = "/api/v1/products"

FORBIDDEN_EVENT_KEYS = (
    "password",
    "secret",
    "token",
    "cookie",
    "api_key",
    "access_key",
    "credential",
    "raw_file",
    "file_bytes",
    "purchase_price",
    "supplier_purchase_price",
    "reasoning",
    "chain_of_thought",
    "hidden_reasoning",
)


class FakeTaskEvents(FakeTasks):
    """带每任务独立事件序号与历史过期模拟的内存任务存储。"""

    def __init__(self, workspace: FakeWorkspace) -> None:
        super().__init__(workspace)
        self._task_seq: dict[str, int] = {}
        self.expired_tasks: set[str] = set()

    def _append(
        self,
        task_id: str,
        event_type: str,
        revision: int,
        trace_id: str,
        payload: dict[str, Any],
    ) -> None:
        self._task_seq[task_id] = self._task_seq.get(task_id, 0) + 1
        self.events.setdefault(task_id, []).append(
            {
                "id": self._task_seq[task_id],
                "type": event_type,
                "revision": int(revision),
                "trace_id": trace_id,
                "task_id": task_id,
                "payload": payload,
            }
        )

    def emit(
        self,
        task_id: str,
        event_type: str = tasks_module.EVENT_NODE_FINISHED,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """模拟 Worker 追加一条进度事件，不改变业务状态与尝试数。"""
        record = self.rows[task_id]
        self._append(
            task_id,
            event_type,
            record.revision,
            record.trace_id,
            payload if payload is not None else {"node": "progress", "status": record.status},
        )
        return self.events[task_id][-1]

    def get_last_event_id(self, task_id: str) -> int:
        events = self.events.get((task_id or "").strip(), [])
        return int(events[-1]["id"]) if events else 0

    def get_event_history_state(
        self, task_id: str, after_id: int | None
    ) -> tuple[str, int]:
        key = (task_id or "").strip()
        events = self.events.get(key, [])
        max_id = int(events[-1]["id"]) if events else 0
        if after_id is None:
            return "ok", max_id
        cursor = int(after_id)
        if cursor > max_id:
            return "gap", max_id
        if cursor < max_id and key in self.expired_tasks:
            return "expired", max_id
        return "ok", max_id

    def list_events(
        self, task_id: str, after_id: int | None = None
    ) -> list[dict[str, Any]]:
        events = self.events.get((task_id or "").strip(), [])
        if after_id is None:
            return list(events)
        return [event for event in events if int(event["id"]) > int(after_id)]


@pytest.fixture()
def fake_workspace(monkeypatch: pytest.MonkeyPatch) -> FakeWorkspace:
    fake = FakeWorkspace()
    monkeypatch.setattr(main, "workspace", fake)
    return fake


@pytest.fixture()
def fake_products(
    monkeypatch: pytest.MonkeyPatch, fake_workspace: FakeWorkspace
) -> FakeProducts:
    fake = FakeProducts()
    monkeypatch.setattr(main, "products", fake)
    return fake


@pytest.fixture()
def fake_tasks(
    monkeypatch: pytest.MonkeyPatch, fake_workspace: FakeWorkspace
) -> FakeTaskEvents:
    fake = FakeTaskEvents(fake_workspace)
    monkeypatch.setattr(main, "tasks", fake)
    return fake


@pytest.fixture()
def admin(
    monkeypatch: pytest.MonkeyPatch,
    fake_workspace: FakeWorkspace,
    fake_products: FakeProducts,
    fake_tasks: FakeTaskEvents,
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


def parse_sse(text: str) -> list[dict[str, Any]]:
    """解析 SSE 帧：每帧必须包含 id、event 与单行 data。"""
    frames: list[dict[str, Any]] = []
    for block in text.strip().split("\n\n"):
        if not block.strip():
            continue
        lines = block.splitlines()
        record: dict[str, str] = {}
        for line in lines:
            assert ": " in line, line
            key, value = line.split(": ", 1)
            assert key not in record, key
            record[key] = value
        assert set(record) == {"id", "event", "data"}, record
        assert "\n" not in record["data"]
        parsed = json.loads(record["data"])
        assert int(record["id"]) == parsed["id"]
        assert record["event"] == parsed["type"]
        frames.append(parsed)
    return frames


def make_task(admin: Admin, fake_products: FakeProducts, idem_key: str = "idem-events-25"):
    product = fake_products.add("normal", "双肩背包", "BP-025")
    response = enqueue(admin, product.product_id, product.revision, idem_key)
    assert response.status_code == 202, response.text
    return response.json()["task_id"]


# --- 事件帧格式、递增序号与公开摘要 -----------------------------------


def test_sse_frames_headers_and_monotonic_ids(
    admin: Admin, fake_products: FakeProducts, fake_tasks: FakeTaskEvents
) -> None:
    task_id = make_task(admin, fake_products)
    fake_tasks.emit(task_id)
    fake_tasks.emit(task_id, tasks_module.EVENT_COMPLETED, {"node": "profile_check"})
    fake_tasks.finish(task_id, fake_tasks.SUCCEEDED_STATUS)

    response = admin.get(f"{TASKS_PATH}/{task_id}/events")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-accel-buffering"] == "no"

    events = parse_sse(response.text)
    assert len(events) >= 3
    ids = [event["id"] for event in events]
    assert ids == list(range(1, len(events) + 1))
    for event in events:
        assert isinstance(event["id"], int)
        assert isinstance(event["type"], str) and event["type"]
        assert isinstance(event["revision"], int)
        assert isinstance(event["trace_id"], str) and event["trace_id"]
        assert event["task_id"] == task_id
        assert isinstance(event["payload"], dict)
    assert_no_credentials(events)


def test_event_payload_filters_private_fields() -> None:
    raw = {
        "node": "profile_check",
        "status": "SUCCEEDED",
        "Password": "hunter2",
        "api_key": "secret-value",
        "purchase_price": "12.30",
        "chain_of_thought": "hidden",
        "nested": {"Cookie": "listai_session=abc", "safe": "ok"},
    }
    row = ("7", "completed", "4", "trc-1", json.dumps(raw), "tsk-1", "3")
    event = tasks_module._event_payload(row)
    assert event["id"] == 3
    assert event["payload"] == {
        "node": "profile_check",
        "status": "SUCCEEDED",
        "nested": {"safe": "ok"},
    }
    text = json.dumps(event, ensure_ascii=False).lower()
    for name in FORBIDDEN_EVENT_KEYS:
        assert name not in text
    assert "listai_session" not in text


# --- Last-Event-ID 校验、重连与去重 -----------------------------------


@pytest.mark.parametrize("bad_id", ["-1", "1.5", "abc", "1x", "x1", "+1", " 1 "])
def test_invalid_last_event_id_is_rejected(
    admin: Admin,
    fake_products: FakeProducts,
    fake_tasks: FakeTaskEvents,
    bad_id: str,
) -> None:
    task_id = make_task(admin, fake_products, f"idem-bad-{bad_id}")
    fake_tasks.finish(task_id, fake_tasks.SUCCEEDED_STATUS)

    response = admin.get(
        f"{TASKS_PATH}/{task_id}/events", headers={"Last-Event-ID": bad_id}
    )
    assert response.status_code == 400
    assert response.json()["code"] == "INVALID_LAST_EVENT_ID"
    assert "data:" not in response.text


def test_reconnect_resumes_after_last_event_id_without_duplicates(
    admin: Admin, fake_products: FakeProducts, fake_tasks: FakeTaskEvents
) -> None:
    task_id = make_task(admin, fake_products, "idem-resume-25")
    for _ in range(3):
        fake_tasks.emit(task_id)
    fake_tasks.finish(task_id, fake_tasks.SUCCEEDED_STATUS)

    initial = parse_sse(admin.get(f"{TASKS_PATH}/{task_id}/events").text)
    assert len(initial) == 5
    before = fake_tasks.rows[task_id]
    before_list = admin.get(TASKS_PATH).json()["items"]

    for cursor in (1, 2, 4, 5):
        resumed = admin.get(
            f"{TASKS_PATH}/{task_id}/events", headers={"Last-Event-ID": str(cursor)}
        )
        assert resumed.status_code == 200
        events = parse_sse(resumed.text)
        assert [event["id"] for event in events] == list(range(cursor + 1, 6))
        # 同一连接与重连补发都不得出现重复或回退的 id
        assert all(event["id"] > cursor for event in events)

    after = fake_tasks.rows[task_id]
    assert after.attempt == before.attempt == 1
    assert after.execution_generation == before.execution_generation == 1
    assert admin.get(TASKS_PATH).json()["items"] == before_list


# --- 缺口、过期与快照重取 ---------------------------------------------


def test_event_gap_returns_409_with_current_revision(
    admin: Admin, fake_products: FakeProducts, fake_tasks: FakeTaskEvents
) -> None:
    task_id = make_task(admin, fake_products, "idem-gap-25")
    fake_tasks.emit(task_id)
    fake_tasks.finish(task_id, fake_tasks.SUCCEEDED_STATUS)
    snapshot = admin.get(f"{TASKS_PATH}/{task_id}").json()

    response = admin.get(
        f"{TASKS_PATH}/{task_id}/events",
        headers={"Last-Event-ID": str(snapshot["last_event_id"] + 10)},
    )
    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "TASK_EVENTS_GAP"
    assert body["current_revision"] == snapshot["revision"]
    assert "data:" not in response.text

    # 缺口后重取快照，状态与序号不回退
    refreshed = admin.get(f"{TASKS_PATH}/{task_id}").json()
    assert refreshed["status"] == snapshot["status"]
    assert refreshed["last_event_id"] >= snapshot["last_event_id"]
    assert refreshed["attempt"] == snapshot["attempt"]
    assert refreshed["execution_generation"] == snapshot["execution_generation"]


def test_expired_history_returns_409_with_current_revision(
    admin: Admin, fake_products: FakeProducts, fake_tasks: FakeTaskEvents
) -> None:
    task_id = make_task(admin, fake_products, "idem-expired-25")
    fake_tasks.emit(task_id)
    fake_tasks.finish(task_id, fake_tasks.SUCCEEDED_STATUS)
    fake_tasks.expired_tasks.add(task_id)
    snapshot = admin.get(f"{TASKS_PATH}/{task_id}").json()

    response = admin.get(
        f"{TASKS_PATH}/{task_id}/events", headers={"Last-Event-ID": "0"}
    )
    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "TASK_EVENTS_EXPIRED"
    assert body["current_revision"] == snapshot["revision"]

    refreshed = admin.get(f"{TASKS_PATH}/{task_id}").json()
    assert refreshed == snapshot


# --- 持续离线轮询、终态停止与尝试数不变 -------------------------------


def test_persistent_offline_polling_keeps_snapshot_consistent(
    admin: Admin, fake_products: FakeProducts, fake_tasks: FakeTaskEvents
) -> None:
    task_id = make_task(admin, fake_products, "idem-offline-25")
    fake_tasks.emit(task_id)
    before = admin.get(f"{TASKS_PATH}/{task_id}").json()
    assert before["last_event_id"] == 2

    # 模拟持续断线期间反复轮询任务快照
    observed: list[dict[str, Any]] = []
    for _ in range(5):
        response = admin.get(f"{TASKS_PATH}/{task_id}")
        assert response.status_code == 200
        observed.append(response.json())

    fake_tasks.finish(task_id, fake_tasks.SUCCEEDED_STATUS)
    terminal = admin.get(f"{TASKS_PATH}/{task_id}").json()
    assert terminal["status"] == "SUCCEEDED"
    assert terminal["last_event_id"] >= before["last_event_id"]
    for item in observed:
        assert item["last_event_id"] <= terminal["last_event_id"]

    # 终态后继续轮询不得回退状态或序号，也不产生新尝试
    for _ in range(3):
        again = admin.get(f"{TASKS_PATH}/{task_id}").json()
        assert again["status"] == terminal["status"]
        assert again["last_event_id"] == terminal["last_event_id"]
        assert again["attempt"] == before["attempt"] == 1
        assert again["execution_generation"] == before["execution_generation"] == 1

    assert admin.get(TASKS_PATH).json()["items"] == admin.get(TASKS_PATH).json()["items"]
    assert len(admin.get(TASKS_PATH).json()["items"]) == 1


# --- 会话过期与范围隔离 ----------------------------------------------


def test_unknown_and_cross_scope_events_return_404(
    admin: Admin, fake_products: FakeProducts
) -> None:
    unknown = admin.get(f"{TASKS_PATH}/tsk-missing/events")
    assert unknown.status_code == 404
    assert unknown.json()["code"] == "TASK_NOT_FOUND"
    assert "data:" not in unknown.text

    product = fake_products.add(DEMO_SCOPE_ID, "演示商品", "DM-025")
    task_id = enqueue(
        admin, product.product_id, product.revision, "idem-scope-25", scope_id=DEMO_SCOPE_ID
    ).json()["task_id"]

    cross_scope = admin.get(f"{TASKS_PATH}/{task_id}/events")
    assert cross_scope.status_code == 404
    assert cross_scope.json()["code"] == "TASK_NOT_FOUND"
    assert "data:" not in cross_scope.text

    explicit_cross = admin.get(
        f"{TASKS_PATH}/{task_id}/events", {"scope_id": "normal"}
    )
    assert explicit_cross.status_code == 404
    assert explicit_cross.json()["code"] == "TASK_NOT_FOUND"

    own = admin.get(f"{TASKS_PATH}/{task_id}/events", {"scope_id": DEMO_SCOPE_ID})
    assert own.status_code == 200
    assert len(parse_sse(own.text)) >= 1


def test_anonymous_and_expired_session_return_401_without_events(
    admin: Admin, fake_products: FakeProducts, fake_tasks: FakeTaskEvents
) -> None:
    task_id = make_task(admin, fake_products, "idem-session-25")
    fake_tasks.finish(task_id, fake_tasks.SUCCEEDED_STATUS)

    anonymous = TestClient(main.app)
    anonymous.cookies.clear()
    unauthenticated = anonymous.get(f"{TASKS_PATH}/{task_id}/events")
    assert unauthenticated.status_code == 401
    assert "data:" not in unauthenticated.text
    assert "trace_id" not in unauthenticated.text

    # 用新客户端注入已过期的会话 Cookie
    expired_client = TestClient(main.app)
    expired_client.cookies.set(main.SESSION_COOKIE_NAME, "expired-session-token")
    expired = expired_client.get(f"{TASKS_PATH}/{task_id}/events")
    assert expired.status_code == 401
    assert "data:" not in expired.text

    logout = admin.client.request(
        "DELETE",
        SESSION_PATH,
        headers={"Origin": ALLOWED_ORIGIN, main.CSRF_HEADER_NAME: admin.csrf},
    )
    assert logout.status_code == 204
    after_logout = admin.get(f"{TASKS_PATH}/{task_id}/events")
    assert after_logout.status_code == 401
    assert "data:" not in after_logout.text
