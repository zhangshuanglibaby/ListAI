"""工作台与演示实例的 Docker Compose 端到端测试（需要 Docker 与本地基础镜像）。

在隔离的 Compose 项目中启动真实 API 与 PostgreSQL，验证：
设置只展示模拟美国站、创建两个演示实例、重置其一并重放请求、
拒绝普通范围与跨实例范围、其余范围保留，以及切换范围后不展示旧范围信息。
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
ADMIN_SALT = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
ALLOWED_ORIGIN = "http://127.0.0.1:5173"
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

WORKBENCH_SCENARIO_SCRIPT = """
import json
import sys
import urllib.error
import urllib.request

base, username, password, origin = sys.argv[1:5]

FORBIDDEN = [
    "token",
    "secret",
    "password",
    "api_key",
    "access_key",
    "credential",
    "shop_domain",
    "private_key",
]
MODULE_KEYS = [
    "workspace",
    "products",
    "ai",
    "review",
    "listings",
    "knowledge",
    "lab",
    "settings",
]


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


def body_of(text):
    try:
        return json.loads(text)
    except ValueError:
        return {}


report = {}

status, headers, text = call(
    "POST", "/api/v1/session", {"username": username, "password": password}
)
report["login_status"] = status
set_cookie = headers.get("Set-Cookie", "")
token = set_cookie.split(";")[0].split("=", 1)[1] if "=" in set_cookie else ""
cookie = "listai_session=" + token

status, _headers, text = call("GET", "/api/v1/session", cookie=cookie)
report["session_status"] = status
csrf = body_of(text).get("csrf_token", "")


def write(path, payload, idem_key):
    return call(
        "POST",
        path,
        payload,
        headers={
            "Origin": origin,
            "X-CSRF-Token": csrf,
            "Idempotency-Key": idem_key,
        },
        cookie=cookie,
    )


status, _headers, text = call("GET", "/api/v1/settings", cookie=cookie)
report["settings_status"] = status
report["settings_body"] = text
report["settings_forbidden"] = [
    marker for marker in FORBIDDEN if marker in text.lower()
]

status, _headers, text = call("GET", "/api/v1/workbench", cookie=cookie)
report["normal_status"] = status
normal = body_of(text)
report["normal_body"] = text
report["normal_scope_id"] = normal.get("scope_id", "")
report["normal_module_keys"] = [item.get("key") for item in normal.get("modules", [])]
report["normal_enabled"] = {
    item.get("key"): item.get("enabled") for item in normal.get("modules", [])
}
report["normal_todos"] = normal.get("todos", {})
report["normal_samples"] = normal.get("samples", [])
report["normal_empty_state"] = normal.get("empty_state", {})

status, _headers, text = write("/api/v1/demos", {"name": "demo-a"}, "create-a")
report["create_a_status"] = status
report["create_a_body"] = text
demo_a = body_of(text)

status, _headers, text = write("/api/v1/demos", {"name": "demo-a"}, "create-a")
report["create_a_replay_status"] = status
report["create_a_replay_body"] = text

status, _headers, text = write("/api/v1/demos", {"name": "demo-b"}, "create-a")
report["create_a_conflict_status"] = status

status, _headers, text = write("/api/v1/demos", {"name": "demo-b"}, "create-b")
report["create_b_status"] = status
demo_b = body_of(text)

scope_a = demo_a.get("scope_id", "")
scope_b = demo_b.get("scope_id", "")
demo_a_id = demo_a.get("demo_id", "")
demo_b_id = demo_b.get("demo_id", "")
reset_path = "/api/v1/demos/" + demo_a_id + "/reset"

status, _headers, text = call(
    "GET", "/api/v1/workbench?scope_id=" + scope_a, cookie=cookie
)
report["scope_a_status"] = status
report["scope_a_body"] = text

status, _headers, text = call(
    "GET", "/api/v1/workbench?scope_id=" + scope_b, cookie=cookie
)
report["scope_b_body"] = text

status, _headers, text = write(reset_path, {"confirm": False}, "reset-a-preview")
report["preview_status"] = status
report["preview_body"] = text

status, _headers, text = call(
    "GET", "/api/v1/workbench?scope_id=" + scope_a, cookie=cookie
)
report["scope_a_after_preview_body"] = text

status, _headers, text = write(
    reset_path, {"confirm": True, "scope_id": scope_a}, "reset-a"
)
report["reset_status"] = status
report["reset_body"] = text

status, _headers, text = write(
    reset_path, {"confirm": True, "scope_id": scope_a}, "reset-a"
)
report["reset_replay_status"] = status
report["reset_replay_body"] = text

status, _headers, text = write(
    reset_path, {"confirm": True, "scope_id": scope_b}, "reset-a"
)
report["reset_conflict_status"] = status

status, _headers, text = write(
    reset_path,
    {"confirm": True, "scope_id": report["normal_scope_id"]},
    "reset-normal",
)
report["reset_normal_status"] = status

status, _headers, text = write(
    reset_path, {"confirm": True, "scope_id": scope_b}, "reset-cross"
)
report["reset_cross_status"] = status

status, _headers, text = call(
    "GET", "/api/v1/workbench?scope_id=" + scope_a, cookie=cookie
)
report["scope_a_after_body"] = text

status, _headers, text = call(
    "GET", "/api/v1/workbench?scope_id=" + scope_b, cookie=cookie
)
report["scope_b_after_body"] = text

status, _headers, text = call("GET", "/api/v1/workbench", cookie=cookie)
report["normal_after_body"] = text

sys.stdout.write(json.dumps(report))
""".lstrip()

pytestmark = pytest.mark.skipif(
    shutil.which("docker") is None,
    reason="需要本机 Docker 与 Docker Compose 才能运行工作台端到端测试",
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


@pytest.fixture(scope="module")
def stack() -> Iterator[str]:
    project = f"listai-workbench-it-{uuid.uuid4().hex[:8]}"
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


def test_workspace_tables_exist(stack: str) -> None:
    tables = set(
        psql(
            stack,
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public'",
        ).splitlines()
    )
    assert {"demo_instances", "demo_samples", "idempotency_records"} <= tables


def test_workbench_and_demo_lifecycle_end_to_end(stack: str) -> None:
    result = compose_exec(
        stack,
        "api",
        "python",
        "-c",
        WORKBENCH_SCENARIO_SCRIPT,
        API_BASE_URL,
        ADMIN_USERNAME,
        ADMIN_PASSWORD,
        ALLOWED_ORIGIN,
        timeout=180,
    )
    report = json.loads(result.stdout.strip())

    assert report["login_status"] == 200
    assert report["session_status"] == 200

    # 设置：模拟美国站，且不含任何凭据字段
    assert report["settings_status"] == 200
    settings = json.loads(report["settings_body"])
    assert settings["store"] == {
        "mode": "simulated",
        "market": "US",
        "language": "en",
        "currency": "USD",
    }
    assert settings["model"]["mode"]
    assert settings["rules_source"]
    assert report["settings_forbidden"] == []

    # 普通范围：八个模块、诚实待办、空样例
    assert report["normal_status"] == 200
    assert report["normal_scope_id"]
    assert report["normal_module_keys"] == [
        "workspace",
        "products",
        "ai",
        "review",
        "listings",
        "knowledge",
        "lab",
        "settings",
    ]
    for key, enabled in report["normal_enabled"].items():
        assert enabled is (key in {"workspace", "settings"}), key
    todos = report["normal_todos"]
    assert todos["total"] == len(todos["items"])
    assert report["normal_samples"] == []
    if todos["total"] == 0:
        actions = report["normal_empty_state"]["actions"]
        assert "import" in actions and "demo" in actions

    # 创建两个演示实例，同键重放返回原摘要，改体返回 409
    assert report["create_a_status"] == 201
    demo_a = json.loads(report["create_a_body"])
    assert demo_a["demo_id"] and demo_a["scope_id"]
    assert demo_a["sample_manifest"]["files"]
    assert demo_a["sample_manifest"]["count"] == len(
        demo_a["sample_manifest"]["files"]
    )
    assert report["create_a_replay_status"] == 201
    assert report["create_a_replay_body"] == report["create_a_body"]
    assert report["create_a_conflict_status"] == 409
    assert report["create_b_status"] == 201

    scope_a = demo_a["scope_id"]
    assert scope_a not in report["normal_body"]

    # 切换范围后只反映该范围
    assert report["scope_a_status"] == 200
    scope_a_view = json.loads(report["scope_a_body"])
    assert scope_a_view["scope_id"] == scope_a
    assert scope_a_view["samples"] == demo_a["sample_manifest"]["files"]
    assert "demo-b" not in report["scope_a_body"]

    # 预览不执行重置
    assert report["preview_status"] == 200
    preview = json.loads(report["preview_body"])
    assert preview["status"] == "preview"
    assert preview["scope_id"] == scope_a
    assert preview["impact"]["sample_files"] == len(
        demo_a["sample_manifest"]["files"]
    )
    after_preview = json.loads(report["scope_a_after_preview_body"])
    assert after_preview["samples"] == demo_a["sample_manifest"]["files"]

    # 确认重置、同键重放与改体冲突
    assert report["reset_status"] == 200
    reset = json.loads(report["reset_body"])
    assert reset["status"] == "reset"
    assert reset["impact"]["sample_files"] == len(
        demo_a["sample_manifest"]["files"]
    )
    assert report["reset_replay_status"] == 200
    assert report["reset_replay_body"] == report["reset_body"]
    assert report["reset_conflict_status"] == 409

    # 普通范围与跨实例范围一律 403
    assert report["reset_normal_status"] == 403
    assert report["reset_cross_status"] == 403

    # 实例保留、范围数据清空；其他范围保留
    after_a = json.loads(report["scope_a_after_body"])
    assert after_a["scope_id"] == scope_a
    assert after_a["samples"] == []
    assert after_a["scope"]["demo_id"] == demo_a["demo_id"]

    after_b = json.loads(report["scope_b_after_body"])
    assert after_b["samples"], "另一个演示实例必须保留"
    assert scope_a not in report["scope_b_after_body"]

    after_normal = json.loads(report["normal_after_body"])
    assert after_normal["samples"] == []
    assert after_normal["scope_id"] == report["normal_scope_id"]
    assert scope_a not in report["normal_after_body"]

    # 样例只登记为本地清单，不写入已审批商品
    assert (
        psql(
            stack,
            "SELECT count(*) FROM demo_samples WHERE scope_id = '" + scope_a + "'",
        )
        == "0"
    )
    assert (
        int(
            psql(
                stack,
                "SELECT count(*) FROM demo_samples WHERE scope_id = '"
                + json.loads(report["scope_b_after_body"])["scope_id"]
                + "'",
            )
        )
        > 0
    )

    logs = run_compose(stack, "logs", "api", check=False, timeout=60)
    log_text = f"{logs.stdout}\n{logs.stderr}"
    assert ADMIN_PASSWORD not in log_text
    assert ADMIN_PASSWORD_HASH not in log_text
