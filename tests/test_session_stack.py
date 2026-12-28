"""admin 会话的 Docker Compose 端到端测试（需要 Docker 与本地基础镜像）。

在隔离的 Compose 项目中启动真实 API 与 PostgreSQL，验证：
登录 Cookie 保护、来源与 CSRF 校验、退出后重放被拒、过期会话被拒、
连续失败限流、sessions 表只保存摘要，以及容器日志不含凭据。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Iterator

import pytest

ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILES = [
    "-f",
    str(ROOT / "compose.yaml"),
    "-f",
    str(ROOT / "tests" / "compose.test.yaml"),
]
DB_USER = "listai"
DB_NAME = "listai"
API_BASE_URL = "http://127.0.0.1:8000"
ADMIN_USERNAME = "admin"
ADMIN_PASSWORD = "integration-admin-password"
WRONG_PASSWORD = "integration-wrong-password"
ADMIN_SALT = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
ALLOWED_ORIGIN = "http://127.0.0.1:5173"
EXPIRED_TOKEN = "integration-expired-token"
EXPIRED_DIGEST = hashlib.sha256(EXPIRED_TOKEN.encode("utf-8")).hexdigest()
ADMIN_PASSWORD_HASH = hashlib.pbkdf2_hmac(
    "sha256",
    ADMIN_PASSWORD.encode("utf-8"),
    ADMIN_SALT.encode("utf-8"),
    600_000,
).hex()

MIGRATION_COMMAND = (
    'cd "$(dirname "$(find / -maxdepth 5 -name alembic.ini -print -quit 2>/dev/null)")"'
    " && alembic upgrade head"
)

HEALTH_PROBE_SCRIPT = """
import sys
import urllib.error
import urllib.request

url = sys.argv[1]
try:
    with urllib.request.urlopen(url, timeout=10) as response:
        status = response.status
        body = response.read().decode("utf-8", errors="replace")
except urllib.error.HTTPError as exc:
    status = exc.code
    body = exc.read().decode("utf-8", errors="replace")
sys.stdout.write(f"{status}\n{body}")
""".lstrip()

SESSION_SCENARIO_SCRIPT = """
import json
import sys
import urllib.error
import urllib.request

base, username, password, wrong_password, origin, expired_token = sys.argv[1:7]


def call(method, path, payload=None, headers=None, cookie=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(base + path, data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    if cookie:
        request.add_header("Cookie", cookie)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return (
                response.status,
                dict(response.headers.items()),
                response.read().decode("utf-8", errors="replace"),
            )
    except urllib.error.HTTPError as exc:
        return (
            exc.code,
            dict(exc.headers.items()),
            exc.read().decode("utf-8", errors="replace"),
        )


def cookie_value(set_cookie):
    if not set_cookie:
        return ""
    first = set_cookie.split(";")[0]
    return first.split("=", 1)[1] if "=" in first else ""


report = {}

status, headers, body = call(
    "POST", "/api/v1/session", {"username": username, "password": password}
)
report["login_status"] = status
report["login_body"] = body
report["set_cookie"] = headers.get("Set-Cookie", "")
token = cookie_value(report["set_cookie"])
report["token"] = token
cookie = "listai_session=" + token

status, _headers, body = call("GET", "/api/v1/session", cookie=cookie)
report["session_status"] = status
report["session_body"] = body
csrf = json.loads(body).get("csrf_token", "") if status == 200 else ""

status, _headers, _body = call(
    "DELETE", "/api/v1/session", headers={"Origin": origin}, cookie=cookie
)
report["logout_missing_csrf_status"] = status

status, _headers, _body = call(
    "DELETE",
    "/api/v1/session",
    headers={"Origin": "https://evil.example", "X-CSRF-Token": csrf},
    cookie=cookie,
)
report["logout_bad_origin_status"] = status

status, _headers, _body = call(
    "DELETE",
    "/api/v1/session",
    headers={"Origin": origin, "X-CSRF-Token": "0" * 64},
    cookie=cookie,
)
report["logout_wrong_csrf_status"] = status

status, _headers, body = call(
    "DELETE",
    "/api/v1/session",
    headers={"Origin": origin, "X-CSRF-Token": csrf},
    cookie=cookie,
)
report["logout_status"] = status
report["logout_body_length"] = len(body)

status, _headers, _body = call("GET", "/api/v1/session", cookie=cookie)
report["replay_status"] = status

status, _headers, body = call(
    "POST", "/api/v1/session", {"username": username, "password": wrong_password}
)
report["wrong_password_status"] = status
report["wrong_password_body"] = body

status, _headers, body = call(
    "POST", "/api/v1/session", {"username": "no-such-user", "password": wrong_password}
)
report["unknown_user_status"] = status
report["unknown_user_body"] = body

if expired_token:
    status, _headers, _body = call(
        "GET", "/api/v1/session", cookie="listai_session=" + expired_token
    )
    report["expired_status"] = status

sys.stdout.write(json.dumps(report))
""".lstrip()

RATE_LIMIT_SCRIPT = """
import json
import sys
import urllib.error
import urllib.request

base, username, password, wrong_password = sys.argv[1:5]


def call(payload):
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        base + "/api/v1/session", data=data, method="POST"
    )
    request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


reset_status = call({"username": username, "password": password})
failures = [call({"username": username, "password": wrong_password}) for _ in range(5)]
blocked = call({"username": username, "password": wrong_password})
blocked_correct = call({"username": username, "password": password})
sys.stdout.write(
    json.dumps(
        {
            "reset_status": reset_status,
            "failures": failures,
            "blocked": blocked,
            "blocked_correct": blocked_correct,
        }
    )
)
""".lstrip()

pytestmark = pytest.mark.skipif(
    shutil.which("docker") is None,
    reason="需要本机 Docker 与 Docker Compose 才能运行会话端到端测试",
)


def run_compose(
    project: str,
    *args: str,
    check: bool = True,
    timeout: int = 300,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    command = ["docker", "compose", "-p", project, *COMPOSE_FILES, *args]
    result = subprocess.run(
        command,
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=timeout,
        env=env,
    )
    if check and result.returncode != 0:
        raise AssertionError(
            f"command failed ({result.returncode}): {' '.join(command)}\n"
            f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        )
    return result


def compose_exec(
    project: str,
    service: str,
    *command: str,
    check: bool = True,
    timeout: int = 60,
) -> subprocess.CompletedProcess[str]:
    return run_compose(
        project, "exec", "-T", service, *command, check=check, timeout=timeout
    )


def psql(project: str, sql: str) -> str:
    result = compose_exec(
        project,
        "db",
        "psql",
        "-U",
        DB_USER,
        "-d",
        DB_NAME,
        "-At",
        "-c",
        sql,
        timeout=30,
    )
    return result.stdout.strip()


def wait_for_db(project: str, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    last_stderr = ""
    while time.monotonic() < deadline:
        result = compose_exec(
            project,
            "db",
            "pg_isready",
            "-U",
            DB_USER,
            "-d",
            DB_NAME,
            check=False,
            timeout=15,
        )
        if result.returncode == 0:
            return
        last_stderr = result.stderr
        time.sleep(1.0)
    raise AssertionError(f"database did not become ready within {timeout}s: {last_stderr}")


def wait_for_api(project: str, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = compose_exec(
            project,
            "api",
            "python",
            "-c",
            HEALTH_PROBE_SCRIPT,
            f"{API_BASE_URL}/api/v1/health",
            check=False,
            timeout=30,
        )
        if result.returncode == 0 and result.stdout.partition("\n")[0].strip() == "200":
            return
        time.sleep(1.0)
    raise AssertionError(f"API did not become healthy within {timeout}s")


def run_python_in_api(project: str, script: str, *args: str) -> str:
    result = compose_exec(project, "api", "python", "-c", script, *args, timeout=120)
    return result.stdout.strip()


@pytest.fixture(scope="module")
def stack() -> Iterator[str]:
    project = f"listai-session-it-{uuid.uuid4().hex[:8]}"
    env = dict(os.environ)
    env.update(
        {
            "LISTAI_ADMIN_USERNAME": ADMIN_USERNAME,
            "LISTAI_ADMIN_PASSWORD_SALT": ADMIN_SALT,
            "LISTAI_ADMIN_PASSWORD_HASH": ADMIN_PASSWORD_HASH,
            "LISTAI_ALLOWED_ORIGIN": ALLOWED_ORIGIN,
        }
    )
    try:
        run_compose(project, "up", "-d", "--build", env=env, timeout=900)
        wait_for_db(project)
        compose_exec(project, "api", "sh", "-lc", MIGRATION_COMMAND, timeout=120)
        wait_for_api(project)
        yield project
    finally:
        run_compose(
            project, "down", "-v", "--remove-orphans", check=False, timeout=180
        )


def test_session_contract_end_to_end(stack: str) -> None:
    columns = set(
        psql(
            stack,
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'sessions'",
        ).splitlines()
    )
    assert {"token_digest", "expires_at", "revoked_at"} <= columns

    psql(
        stack,
        "INSERT INTO sessions (token_digest, username, expires_at) "
        f"VALUES ('{EXPIRED_DIGEST}', '{ADMIN_USERNAME}', now() - interval '1 hour')",
    )

    report = json.loads(
        run_python_in_api(
            stack,
            SESSION_SCENARIO_SCRIPT,
            API_BASE_URL,
            ADMIN_USERNAME,
            ADMIN_PASSWORD,
            WRONG_PASSWORD,
            ALLOWED_ORIGIN,
            EXPIRED_TOKEN,
        )
    )

    assert report["login_status"] == 200
    set_cookie = report["set_cookie"]
    assert "HttpOnly" in set_cookie
    assert "SameSite=Lax" in set_cookie or "SameSite=Strict" in set_cookie

    token = report["token"]
    assert token
    assert ADMIN_PASSWORD not in report["login_body"]
    assert ADMIN_PASSWORD_HASH not in report["login_body"]
    assert token not in report["login_body"]

    assert report["session_status"] == 200
    session_payload = json.loads(report["session_body"])
    assert isinstance(session_payload["csrf_token"], str) and session_payload["csrf_token"]

    assert report["logout_missing_csrf_status"] == 403
    assert report["logout_bad_origin_status"] == 403
    assert report["logout_wrong_csrf_status"] == 403
    assert report["logout_status"] == 204
    assert report["logout_body_length"] == 0

    # 退出后旧 Cookie 重放、过期会话都必须被拒
    assert report["replay_status"] == 401
    assert report["expired_status"] == 401

    # 登录失败统一提示，不区分用户名是否存在
    assert report["wrong_password_status"] == 401
    assert report["unknown_user_status"] == 401
    assert json.loads(report["wrong_password_body"]) == json.loads(
        report["unknown_user_body"]
    )

    # 服务端只保存摘要，不保存原始令牌
    assert (
        psql(
            stack,
            f"SELECT count(*) FROM sessions WHERE token_digest = '{token}'",
        )
        == "0"
    )
    assert (
        psql(
            stack,
            "SELECT count(*) FROM sessions WHERE token_digest = "
            f"'{hashlib.sha256(token.encode('utf-8')).hexdigest()}'",
        )
        == "1"
    )
    assert (
        psql(
            stack,
            "SELECT count(*) FROM sessions WHERE token_digest = "
            f"'{EXPIRED_DIGEST}' AND expires_at <= now()",
        )
        == "1"
    )

    logs = run_compose(stack, "logs", "api", check=False, timeout=60)
    log_text = f"{logs.stdout}\n{logs.stderr}"
    assert ADMIN_PASSWORD not in log_text
    assert WRONG_PASSWORD not in log_text
    assert ADMIN_PASSWORD_HASH not in log_text
    assert token not in log_text


def test_repeated_login_failures_are_throttled(stack: str) -> None:
    report = json.loads(
        run_python_in_api(
            stack,
            RATE_LIMIT_SCRIPT,
            API_BASE_URL,
            ADMIN_USERNAME,
            ADMIN_PASSWORD,
            WRONG_PASSWORD,
        )
    )

    assert report["reset_status"] == 200
    assert report["failures"] == [401, 401, 401, 401, 401]
    assert report["blocked"] == 429
    assert report["blocked_correct"] == 429
