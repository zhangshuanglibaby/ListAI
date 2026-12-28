"""模型模式与文本提取契约测试（不需要 Docker）。

用内存替身替换会话、工作台幂等记录与调用记录存储，用 SDK 替身替换官方方舟客户端，
逐条断言任务 14 的接口契约：回放命中与未命中、缺授权、限流重试上限、截断、
无效结构与凭据错误；全程不发起任何真实或付费调用。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

import app.extractions as extractions_module
import app.main as main
import app.model_modes as model_modes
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
EXTRACTIONS_PATH = "/api/v1/extractions"

ARK_BASE_URL = "http://ark-stub.internal/api/v3"
ARK_MODEL = "doubao-seed-2.2-turbo"
LIVE_SCOPE = "devflow-sample-1"

FORBIDDEN_MARKERS = [
    "api_key",
    "secret",
    "password",
    "authorization",
    "cookie",
    "listai_ark_api_key",
]

VALID_CONTENT = json.dumps(
    {"items": [{"name": "材质", "value": "尼龙"}, {"name": "容量", "value": 20}]},
    ensure_ascii=False,
)
INVALID_CONTENT = json.dumps({"attributes": [{"key": "材质"}]}, ensure_ascii=False)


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
    """只保留幂等记录的内存工作台存储。"""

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


class FakeExtractionStore:
    """内存调用记录存储；记录内容与真实表一致。"""

    ExtractionStoreError = extractions_module.ExtractionStoreError
    InvalidCursorError = extractions_module.InvalidCursorError
    DEFAULT_LIMIT = extractions_module.DEFAULT_LIMIT
    MAX_LIMIT = extractions_module.MAX_LIMIT

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def record_call(self, record: dict[str, Any]) -> None:
        self.records.append(dict(record))

    def list_calls(
        self, cursor: str | None = None, limit: int = 20
    ) -> tuple[list[dict[str, Any]], str | None]:
        if cursor is not None and not str(cursor).strip().isdigit():
            raise extractions_module.InvalidCursorError("invalid cursor")
        return list(self.records), None


class StubRateLimitError(Exception):
    status_code = 429
    headers = {"Retry-After": "0"}


class StubTimeoutError(Exception):
    """类名包含 timeout，按超时归类。"""


class StubCredentialError(Exception):
    status_code = 401


class StubMessage:
    def __init__(self, content: str) -> None:
        self.content = content


class StubChoice:
    def __init__(self, finish_reason: str, content: str) -> None:
        self.finish_reason = finish_reason
        self.message = StubMessage(content)


class StubUsage:
    prompt_tokens = 11
    completion_tokens = 7
    total_tokens = 18


class StubResponse:
    def __init__(self, finish_reason: str, content: str) -> None:
        self.choices = [StubChoice(finish_reason, content)]
        self.usage = StubUsage()


class StubCompletions:
    """按脚本依次返回响应或抛出异常；记录每次真实发出的调用。"""

    def __init__(self, script: list[Any]) -> None:
        self.script = script
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        index = min(len(self.calls) - 1, len(self.script) - 1)
        item = self.script[index]
        if isinstance(item, BaseException):
            raise item
        return item


class StubChat:
    def __init__(self, completions: StubCompletions) -> None:
        self.completions = completions


class StubClient:
    def __init__(self, script: list[Any]) -> None:
        self.completions = StubCompletions(script)
        self.chat = StubChat(self.completions)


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


@pytest.fixture()
def fake_stores(monkeypatch: pytest.MonkeyPatch) -> FakeExtractionStore:
    workspace_fake = FakeWorkspace()
    extraction_fake = FakeExtractionStore()
    monkeypatch.setattr(main, "workspace", workspace_fake)
    monkeypatch.setattr(main, "extractions", extraction_fake)
    model_modes.reset_live_state()
    monkeypatch.setattr(model_modes.time, "sleep", lambda _seconds: None)
    return extraction_fake


@pytest.fixture()
def admin(
    monkeypatch: pytest.MonkeyPatch, fake_stores: FakeExtractionStore
) -> Iterator[Admin]:
    sessions = FakeSessionStore()
    monkeypatch.setattr(main, "create_session", sessions.create_session)
    monkeypatch.setattr(main, "load_session", sessions.load_session)
    monkeypatch.setattr(main, "revoke_session", sessions.revoke_session)
    monkeypatch.setenv("LISTAI_ADMIN_USERNAME", ADMIN_USERNAME)
    monkeypatch.setenv("LISTAI_ADMIN_PASSWORD_SALT", ADMIN_SALT)
    monkeypatch.setenv("LISTAI_ADMIN_PASSWORD_HASH", ADMIN_PASSWORD_HASH)
    monkeypatch.setenv("LISTAI_ALLOWED_ORIGIN", ALLOWED_ORIGIN)
    for name in (
        model_modes.ARK_BASE_URL_ENV,
        model_modes.ARK_API_KEY_ENV,
        model_modes.ARK_MODEL_ENV,
        model_modes.LIVE_SCOPE_ENV,
        model_modes.LIVE_BUDGET_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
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
        model_modes.reset_live_state()


def extraction_body(text: str | None = None, **overrides: Any) -> dict[str, Any]:
    value = model_modes.FIXTURE_INPUT if text is None else text
    body: dict[str, Any] = {
        "capability": "text_extraction",
        "mode": "replay",
        "sample_id": model_modes.FIXTURE_SAMPLE_ID,
        "input": value,
        "input_digest": hashlib.sha256(value.encode("utf-8")).hexdigest(),
        "template_version": model_modes.FIXTURE_TEMPLATE_VERSION,
        "output_contract_version": model_modes.FIXTURE_OUTPUT_CONTRACT_VERSION,
    }
    body.update(overrides)
    return body


def authorize_live(
    monkeypatch: pytest.MonkeyPatch, budget_calls: int = 5
) -> None:
    monkeypatch.setenv(model_modes.ARK_BASE_URL_ENV, ARK_BASE_URL)
    monkeypatch.setenv(model_modes.ARK_API_KEY_ENV, "stub-credential")
    monkeypatch.setenv(model_modes.ARK_MODEL_ENV, ARK_MODEL)
    monkeypatch.setenv(model_modes.LIVE_SCOPE_ENV, LIVE_SCOPE)
    monkeypatch.setenv(model_modes.LIVE_BUDGET_ENV, str(budget_calls))


def install_stub_client(
    monkeypatch: pytest.MonkeyPatch, script: list[Any]
) -> StubClient:
    stub = StubClient(script)

    def _factory(_authorization: Any) -> Any:
        return stub

    monkeypatch.setattr(model_modes, "_create_client", _factory)
    return stub


# --- 设置 -------------------------------------------------------------


def test_settings_lists_four_roles_and_six_capabilities(admin: Admin) -> None:
    response = admin.get(SETTINGS_PATH)
    assert response.status_code == 200
    model = response.json()["model"]

    assert model["mode"] == "replay"
    roles = model["roles"]
    assert [item["purpose"] for item in roles] == [
        "text_extraction",
        "assistant_review",
        "embedding",
        "rerank",
    ]
    for item in roles:
        assert isinstance(item["display_name"], str) and item["display_name"]
        assert isinstance(item["candidate_endpoint"], str) and item["candidate_endpoint"]
        assert item["endpoint"] == ""
        assert item["configured"] is False
        assert item["verified"] is False

    capabilities = model["capabilities"]
    assert [item["capability"] for item in capabilities] == [
        "table_header_mapping",
        "text_extraction",
        "image_understanding",
        "conflict_analysis",
        "listing_generation",
        "semantic_review",
    ]
    for item in capabilities:
        assert item["verified"] is False

    lowered = response.text.lower()
    for marker in FORBIDDEN_MARKERS:
        assert marker not in lowered, marker


def test_settings_shows_live_mode_only_with_credentials(
    admin: Admin, monkeypatch: pytest.MonkeyPatch
) -> None:
    authorize_live(monkeypatch)
    model = admin.get(SETTINGS_PATH).json()["model"]
    assert model["mode"] == "live"
    assert model["roles"][0]["configured"] is True
    assert model["roles"][0]["endpoint"].startswith("http://ark-stub.internal")
    # 已配置不等于已实测：没有真实成功调用前一律为 false。
    assert all(item["verified"] is False for item in model["capabilities"])


# --- 回放 -------------------------------------------------------------


def test_replay_hit_returns_fixture_result(admin: Admin) -> None:
    response = admin.post(EXTRACTIONS_PATH, extraction_body(), "idem-hit")
    assert response.status_code == 200, response.text
    payload = response.json()

    assert payload["mode"] == "replay"
    assert isinstance(payload["request_id"], str) and payload["request_id"]
    assert isinstance(payload["trace_id"], str) and payload["trace_id"]
    assert isinstance(payload["model"], str) and payload["model"]
    assert payload["status"] == "succeeded"
    assert payload["finish_reason"] == "stop"
    assert isinstance(payload["duration_ms"], int)
    assert isinstance(payload["usage"], dict)
    assert payload["usage"]["cost_estimate"] is None

    items = payload["result"]["items"]
    assert isinstance(items, list) and items
    for item in items:
        assert set(item.keys()) == {"name", "value"}
        assert isinstance(item["name"], str) and item["name"]


def test_replay_miss_offers_reselect_and_stop_without_result(admin: Admin) -> None:
    body = extraction_body(sample_id="devflow-sample-2")
    response = admin.post(EXTRACTIONS_PATH, body, "idem-miss")
    assert response.status_code == 409
    payload = response.json()

    assert payload["code"] == "REPLAY_MISS"
    assert "reselect_sample" in payload["options"]
    assert "stop" in payload["options"]
    assert "result" not in payload


def test_replay_miss_on_other_template_version(admin: Admin) -> None:
    body = extraction_body(template_version="text-extraction-v2")
    response = admin.post(EXTRACTIONS_PATH, body, "idem-miss-template")
    assert response.status_code == 409
    assert response.json()["code"] == "REPLAY_MISS"


def test_input_digest_mismatch_returns_422(admin: Admin) -> None:
    body = extraction_body()
    body["input_digest"] = "0" * 64
    response = admin.post(EXTRACTIONS_PATH, body, "idem-digest")
    assert response.status_code == 422
    assert response.json()["code"] == "INPUT_DIGEST_MISMATCH"


def test_extraction_requires_idempotency_key(admin: Admin) -> None:
    response = admin.post(EXTRACTIONS_PATH, extraction_body(), None)
    assert response.status_code == 400


def test_extraction_requires_admin_session() -> None:
    anonymous = TestClient(main.app)
    anonymous.cookies.clear()
    assert anonymous.post(EXTRACTIONS_PATH, json=extraction_body()).status_code == 401
    assert anonymous.get(EXTRACTIONS_PATH).status_code == 401


# --- 实时 -------------------------------------------------------------


def test_live_without_authorization_is_refused_without_network(
    admin: Admin, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fail(_authorization: Any) -> Any:
        raise AssertionError("缺授权时不得创建客户端或发起调用")

    monkeypatch.setattr(model_modes, "_create_client", _fail)
    response = admin.post(
        EXTRACTIONS_PATH, extraction_body(mode="live"), "idem-live-denied"
    )
    assert response.status_code == 403
    payload = response.json()
    assert payload["code"] == "LIVE_NOT_AUTHORIZED"
    assert "result" not in payload


def test_live_missing_budget_is_refused(
    admin: Admin, monkeypatch: pytest.MonkeyPatch
) -> None:
    authorize_live(monkeypatch)
    monkeypatch.delenv(model_modes.LIVE_BUDGET_ENV, raising=False)
    response = admin.post(
        EXTRACTIONS_PATH, extraction_body(mode="live"), "idem-live-no-budget"
    )
    assert response.status_code == 403
    assert response.json()["code"] == "LIVE_NOT_AUTHORIZED"


def test_live_rate_limited_stops_after_three_attempts(
    admin: Admin, monkeypatch: pytest.MonkeyPatch
) -> None:
    authorize_live(monkeypatch)
    stub = install_stub_client(monkeypatch, [StubRateLimitError("rate limited")])
    response = admin.post(
        EXTRACTIONS_PATH, extraction_body(mode="live"), "idem-live-limited"
    )

    assert response.status_code == 503
    payload = response.json()
    assert payload["code"] == "MODEL_RATE_LIMITED"
    assert payload["retryable"] is True
    assert "result" not in payload
    assert len(stub.completions.calls) == 3


def test_live_retry_never_exceeds_authorized_budget(
    admin: Admin, monkeypatch: pytest.MonkeyPatch
) -> None:
    authorize_live(monkeypatch, budget_calls=2)
    stub = install_stub_client(monkeypatch, [StubRateLimitError("rate limited")])
    response = admin.post(
        EXTRACTIONS_PATH, extraction_body(mode="live"), "idem-live-budget"
    )

    assert response.status_code == 503
    assert response.json()["code"] == "MODEL_RATE_LIMITED"
    assert len(stub.completions.calls) == 2
    assert model_modes.budget_used() == 2


def test_live_timeout_result_is_marked_unknown(
    admin: Admin, monkeypatch: pytest.MonkeyPatch, fake_stores: FakeExtractionStore
) -> None:
    authorize_live(monkeypatch)
    install_stub_client(monkeypatch, [StubTimeoutError("timeout")])
    response = admin.post(
        EXTRACTIONS_PATH, extraction_body(mode="live"), "idem-live-timeout"
    )

    assert response.status_code == 503
    assert "result" not in response.json()
    assert fake_stores.records[-1]["status"] == "unknown"


def test_live_truncated_output_returns_502_without_result(
    admin: Admin, monkeypatch: pytest.MonkeyPatch
) -> None:
    authorize_live(monkeypatch)
    stub = install_stub_client(
        monkeypatch, [StubResponse("length", VALID_CONTENT)]
    )
    response = admin.post(
        EXTRACTIONS_PATH, extraction_body(mode="live"), "idem-live-truncated"
    )

    assert response.status_code == 502
    payload = response.json()
    assert payload["code"] == "OUTPUT_TRUNCATED"
    assert "result" not in payload
    assert len(stub.completions.calls) == 1


def test_live_invalid_structure_is_corrected_at_most_once(
    admin: Admin, monkeypatch: pytest.MonkeyPatch
) -> None:
    authorize_live(monkeypatch)
    stub = install_stub_client(
        monkeypatch,
        [StubResponse("stop", INVALID_CONTENT), StubResponse("stop", INVALID_CONTENT)],
    )
    response = admin.post(
        EXTRACTIONS_PATH, extraction_body(mode="live"), "idem-live-invalid"
    )

    assert response.status_code == 502
    payload = response.json()
    assert payload["code"] == "OUTPUT_INVALID"
    assert "result" not in payload
    assert len(stub.completions.calls) == 2


def test_live_invalid_structure_can_be_corrected_once(
    admin: Admin, monkeypatch: pytest.MonkeyPatch
) -> None:
    authorize_live(monkeypatch)
    stub = install_stub_client(
        monkeypatch,
        [StubResponse("stop", INVALID_CONTENT), StubResponse("stop", VALID_CONTENT)],
    )
    response = admin.post(
        EXTRACTIONS_PATH, extraction_body(mode="live"), "idem-live-corrected"
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["mode"] == "live"
    assert payload["model"] == ARK_MODEL
    assert payload["status"] == "succeeded"
    assert payload["finish_reason"] == "stop"
    assert payload["result"]["items"]
    assert len(stub.completions.calls) == 2


def test_live_credential_error_stops_immediately(
    admin: Admin, monkeypatch: pytest.MonkeyPatch
) -> None:
    authorize_live(monkeypatch)
    stub = install_stub_client(monkeypatch, [StubCredentialError("invalid")])
    response = admin.post(
        EXTRACTIONS_PATH, extraction_body(mode="live"), "idem-live-credential"
    )

    assert response.status_code == 502
    payload = response.json()
    assert payload["code"] == "MODEL_CREDENTIAL_INVALID"
    assert payload["retryable"] is False
    assert "result" not in payload
    assert len(stub.completions.calls) == 1


def test_live_request_sends_only_minimal_fields(
    admin: Admin, monkeypatch: pytest.MonkeyPatch
) -> None:
    authorize_live(monkeypatch)
    stub = install_stub_client(monkeypatch, [StubResponse("stop", VALID_CONTENT)])
    response = admin.post(
        EXTRACTIONS_PATH, extraction_body(mode="live"), "idem-live-minimal"
    )
    assert response.status_code == 200, response.text

    assert len(stub.completions.calls) == 1
    call = stub.completions.calls[0]
    assert set(call.keys()) == {"model", "messages", "stream"}
    assert call["model"] == ARK_MODEL
    assert call["stream"] is False
    prompt = call["messages"][0]["content"]
    assert model_modes.FIXTURE_INPUT in prompt
    assert "stub-credential" not in prompt
    assert "/data/private" not in prompt


def test_live_success_marks_capability_verified(
    admin: Admin, monkeypatch: pytest.MonkeyPatch
) -> None:
    authorize_live(monkeypatch)
    install_stub_client(monkeypatch, [StubResponse("stop", VALID_CONTENT)])
    response = admin.post(
        EXTRACTIONS_PATH, extraction_body(mode="live"), "idem-live-verified"
    )
    assert response.status_code == 200, response.text

    model = admin.get(SETTINGS_PATH).json()["model"]
    verified = {
        item["capability"]: item["verified"] for item in model["capabilities"]
    }
    assert verified["text_extraction"] is True
    assert verified["image_understanding"] is False


# --- 调用记录 ---------------------------------------------------------


def test_call_records_exclude_input_and_credentials(
    admin: Admin, fake_stores: FakeExtractionStore
) -> None:
    created = admin.post(EXTRACTIONS_PATH, extraction_body(), "idem-record")
    assert created.status_code == 200

    response = admin.get(EXTRACTIONS_PATH)
    assert response.status_code == 200
    payload = response.json()
    assert "next_cursor" in payload
    assert isinstance(payload["items"], list) and payload["items"]

    record = payload["items"][0]
    for field in (
        "request_id",
        "trace_id",
        "mode",
        "model",
        "template_digest",
        "duration_ms",
        "finish_reason",
        "usage",
        "status",
    ):
        assert field in record, field
    assert isinstance(record["template_digest"], str) and record["template_digest"]
    assert isinstance(record["duration_ms"], int)

    lowered = response.text.lower()
    assert model_modes.FIXTURE_INPUT not in response.text
    for marker in FORBIDDEN_MARKERS:
        assert marker not in lowered, marker
    assert len(fake_stores.records) == 1
