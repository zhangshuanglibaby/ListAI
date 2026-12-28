"""admin 会话契约测试（不需要 Docker）。

用内存替身替换会话存储，逐条断言任务 02 的接口契约：
有效、错误、过期会话访问受保护的会话信息，退出后重放与缺少 CSRF 的写请求被拒，
响应体与日志都不含密码、散列或会话令牌。
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.login_throttle import LOGIN_FAILURE_LIMIT
from app.security import PBKDF2_ITERATIONS, digest_token
from app.sessions import SessionRecord, SessionStoreError

ADMIN_USERNAME = "admin"
ADMIN_PASSWORD = "correct-horse-battery-staple"
ADMIN_SALT = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"
WRONG_PASSWORD = "wrong-password"
UNKNOWN_USERNAME = "someone-else"
ALLOWED_ORIGIN = "http://127.0.0.1:5173"
OTHER_ORIGIN = "https://evil.example"

# 与服务端一致：PBKDF2-HMAC-SHA256，迭代 600000，十六进制小写
ADMIN_PASSWORD_HASH = hashlib.pbkdf2_hmac(
    "sha256",
    ADMIN_PASSWORD.encode("utf-8"),
    ADMIN_SALT.encode("utf-8"),
    PBKDF2_ITERATIONS,
).hex()

SESSION_PATH = "/api/v1/session"
COOKIE_NAME = main.SESSION_COOKIE_NAME


class FakeStore:
    """内存会话存储，语义与 sessions 表一致：只认摘要、过期与撤销即失效。"""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, object]] = {}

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


@pytest.fixture()
def store(monkeypatch: pytest.MonkeyPatch) -> FakeStore:
    fake = FakeStore()
    monkeypatch.setattr(main, "create_session", fake.create_session)
    monkeypatch.setattr(main, "load_session", fake.load_session)
    monkeypatch.setattr(main, "revoke_session", fake.revoke_session)
    monkeypatch.setenv("LISTAI_ADMIN_USERNAME", ADMIN_USERNAME)
    monkeypatch.setenv("LISTAI_ADMIN_PASSWORD_SALT", ADMIN_SALT)
    monkeypatch.setenv("LISTAI_ADMIN_PASSWORD_HASH", ADMIN_PASSWORD_HASH)
    monkeypatch.setenv("LISTAI_ALLOWED_ORIGIN", ALLOWED_ORIGIN)
    monkeypatch.setenv("LISTAI_SESSION_TTL_SECONDS", "3600")
    monkeypatch.setenv("LISTAI_LOGIN_FAILURE_WINDOW_SECONDS", "900")
    main.login_throttle.reset_all()
    try:
        yield fake
    finally:
        main.login_throttle.reset_all()


def login(
    client: TestClient, username: str = ADMIN_USERNAME, password: str = ADMIN_PASSWORD
):
    return client.post(SESSION_PATH, json={"username": username, "password": password})


def token_from(response) -> str:
    raw = response.headers.get("set-cookie", "")
    assert raw, "登录响应缺少 Set-Cookie"
    name, _, value = raw.split(";")[0].partition("=")
    assert name == COOKIE_NAME
    return value


def request_with_token(method: str, token: str, headers: dict | None = None):
    """用全新客户端并显式携带旧 Cookie，避免客户端 Cookie 罐干扰重放断言。"""
    client = TestClient(main.app)
    client.cookies.clear()
    merged = {"Cookie": f"{COOKIE_NAME}={token}"}
    if headers:
        merged.update(headers)
    return client.request(method, SESSION_PATH, headers=merged)


def test_login_sets_protected_cookie_and_hides_secrets(store: FakeStore) -> None:
    response = login(TestClient(main.app))
    assert response.status_code == 200

    raw_cookie = response.headers.get("set-cookie", "")
    assert "HttpOnly" in raw_cookie
    assert "SameSite=Lax" in raw_cookie or "SameSite=Strict" in raw_cookie

    token = token_from(response)
    payload = response.json()
    assert isinstance(payload.get("csrf_token"), str) and payload["csrf_token"]

    body = response.text
    assert ADMIN_PASSWORD not in body
    assert ADMIN_PASSWORD_HASH not in body
    assert token not in body
    assert digest_token(token) not in body

    # 服务端只保存摘要，不保存原始令牌
    assert list(store.rows) == [digest_token(token)]
    assert token not in store.rows


def test_login_failures_are_indistinguishable(store: FakeStore) -> None:
    client = TestClient(main.app)
    wrong_password = login(client, password=WRONG_PASSWORD)
    unknown_user = login(client, username=UNKNOWN_USERNAME, password=WRONG_PASSWORD)

    assert wrong_password.status_code == unknown_user.status_code == 401
    assert wrong_password.json() == unknown_user.json()
    body = wrong_password.json()
    assert isinstance(body["code"], str) and body["code"]
    assert isinstance(body["message"], str) and body["message"]
    assert ADMIN_PASSWORD not in wrong_password.text
    assert ADMIN_PASSWORD_HASH not in wrong_password.text


def test_login_without_injected_credentials_fails_uniformly(
    store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LISTAI_ADMIN_PASSWORD_HASH", raising=False)
    response = login(TestClient(main.app))
    assert response.status_code == 401
    assert response.json()["code"] == "invalid_credentials"


def test_session_info_requires_valid_session(store: FakeStore) -> None:
    anonymous = TestClient(main.app).get(SESSION_PATH)
    assert anonymous.status_code == 401

    garbage = request_with_token("GET", "not-a-real-token")
    assert garbage.status_code == 401

    token = token_from(login(TestClient(main.app)))
    ok = request_with_token("GET", token)
    assert ok.status_code == 200
    payload = ok.json()
    assert isinstance(payload["csrf_token"], str) and payload["csrf_token"]
    assert token not in ok.text
    assert digest_token(token) not in ok.text
    assert ADMIN_PASSWORD_HASH not in ok.text


def test_expired_session_is_rejected(store: FakeStore) -> None:
    token = "expired-token-value"
    digest = digest_token(token)
    store.rows[digest] = {
        "record": SessionRecord(
            token_digest=digest,
            username=ADMIN_USERNAME,
            expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        ),
        "revoked": False,
    }

    response = request_with_token("GET", token)
    assert response.status_code == 401


def test_logout_requires_origin_and_csrf_and_blocks_replay(store: FakeStore) -> None:
    token = token_from(login(TestClient(main.app)))
    csrf = request_with_token("GET", token).json()["csrf_token"]

    missing_csrf = request_with_token("DELETE", token, {"Origin": ALLOWED_ORIGIN})
    assert missing_csrf.status_code == 403

    wrong_csrf = request_with_token(
        "DELETE", token, {"Origin": ALLOWED_ORIGIN, main.CSRF_HEADER_NAME: "0" * 64}
    )
    assert wrong_csrf.status_code == 403

    bad_origin = request_with_token(
        "DELETE", token, {"Origin": OTHER_ORIGIN, main.CSRF_HEADER_NAME: csrf}
    )
    assert bad_origin.status_code == 403

    missing_origin = request_with_token(
        "DELETE", token, {main.CSRF_HEADER_NAME: csrf}
    )
    assert missing_origin.status_code == 403

    # 被拒的写请求不得撤销会话
    assert request_with_token("GET", token).status_code == 200

    revoked = request_with_token(
        "DELETE", token, {"Origin": ALLOWED_ORIGIN, main.CSRF_HEADER_NAME: csrf}
    )
    assert revoked.status_code == 204
    assert revoked.content == b""

    # 退出后旧 Cookie 重放必须被拒
    assert request_with_token("GET", token).status_code == 401


def test_consecutive_failures_are_throttled(store: FakeStore) -> None:
    client = TestClient(main.app)
    for _ in range(LOGIN_FAILURE_LIMIT):
        assert login(client, password=WRONG_PASSWORD).status_code == 401

    blocked = login(client, password=WRONG_PASSWORD)
    assert blocked.status_code == 429

    # 窗口内即使凭据正确也不放行
    blocked_with_valid_password = login(client)
    assert blocked_with_valid_password.status_code == 429


def test_storage_failure_returns_generic_error(
    store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args, **kwargs):
        raise SessionStoreError("session storage unavailable")

    monkeypatch.setattr(main, "create_session", boom)
    response = login(TestClient(main.app))
    assert response.status_code == 503
    assert ADMIN_PASSWORD not in response.text
    assert ADMIN_PASSWORD_HASH not in response.text


def test_malformed_body_does_not_echo_input(store: FakeStore) -> None:
    response = TestClient(main.app).post(
        SESSION_PATH, json={"username": ADMIN_USERNAME, "secret_note": ADMIN_PASSWORD}
    )
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_request"
    assert ADMIN_PASSWORD not in response.text


def test_no_registration_or_role_endpoints(store: FakeStore) -> None:
    client = TestClient(main.app)
    for path in ("/api/v1/register", "/api/v1/users", "/api/v1/roles"):
        assert client.post(path, json={}).status_code == 404, path


def test_health_contract_is_unchanged(
    store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main, "check_database", lambda: True)
    response = TestClient(main.app).get("/api/v1/health")
    assert response.status_code == 200
    assert response.content == b'{"status":"ok","database":"available"}'


def test_logs_do_not_contain_credentials(
    store: FakeStore, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="listai.session")
    client = TestClient(main.app)
    failed = login(client, password=WRONG_PASSWORD)
    assert failed.status_code == 401

    token = token_from(login(client))
    csrf = request_with_token("GET", token).json()["csrf_token"]
    request_with_token(
        "DELETE", token, {"Origin": ALLOWED_ORIGIN, main.CSRF_HEADER_NAME: csrf}
    )

    text = caplog.text
    assert ADMIN_PASSWORD not in text
    assert WRONG_PASSWORD not in text
    assert ADMIN_PASSWORD_HASH not in text
    assert token not in text
    assert digest_token(token) not in text
