"""供应商的 Docker Compose 端到端测试（需要 Docker 与本地基础镜像）。

在隔离的 Compose 项目中启动真实 API 与 PostgreSQL，验证：
同名不同身份、改名不改变身份、停用后退出可选列表但历史可查、
过期修订写入被拒绝且不写入任何修改，以及范围隔离。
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

HEALTH_PROBE_SCRIPT = r"""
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

SUPPLIER_SCENARIO_SCRIPT = r"""
import json
import sys
import urllib.error
import urllib.parse
import urllib.request

base, username, password, origin = sys.argv[1:5]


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


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


raw_opener = urllib.request.build_opener(NoRedirect)


def call_raw(path, cookie=None):
    request = urllib.request.Request(base + path, method="GET")
    if cookie:
        request.add_header("Cookie", cookie)
    try:
        with raw_opener.open(request, timeout=10) as response:
            return response.status, response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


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


def write(method, path, payload, idem_key=None):
    headers = {"Origin": origin, "X-CSRF-Token": csrf}
    if idem_key is not None:
        headers["Idempotency-Key"] = idem_key
    return call(method, path, payload, headers=headers, cookie=cookie)


status, _headers, text = write(
    "POST",
    "/api/v1/suppliers",
    {"name": "义乌工厂", "description": "箱包代工"},
    "create-a",
)
report["create_a_status"] = status
report["create_a_body"] = text
first = body_of(text)

status, _headers, text = write(
    "POST",
    "/api/v1/suppliers",
    {"name": "义乌工厂", "description": "箱包代工"},
    "create-a",
)
report["create_a_replay_status"] = status
report["create_a_replay_body"] = text

status, _headers, text = write(
    "POST", "/api/v1/suppliers", {"name": "另一个名字"}, "create-a"
)
report["create_a_conflict_status"] = status

status, _headers, text = write(
    "POST",
    "/api/v1/suppliers",
    {"name": "义乌工厂", "description": "箱包代工"},
    "create-b",
)
report["create_b_status"] = status
report["create_b_body"] = text
second = body_of(text)

status, _headers, text = call("GET", "/api/v1/suppliers", cookie=cookie)
report["list_initial_status"] = status
report["list_initial_body"] = text

first_id = first.get("supplier_id", "")
second_id = second.get("supplier_id", "")

status, _headers, text = write(
    "PATCH",
    "/api/v1/suppliers/" + first_id,
    {"name": "义乌工厂甲", "expected_revision": 1},
)
report["rename_status"] = status
report["rename_body"] = text

status, _headers, text = write(
    "PATCH",
    "/api/v1/suppliers/" + second_id,
    {"status": "disabled", "expected_revision": 1},
)
report["disable_status"] = status
report["disable_body"] = text

status, _headers, text = call("GET", "/api/v1/suppliers", cookie=cookie)
report["selectable_status"] = status
report["selectable_body"] = text

status, _headers, text = call(
    "GET", "/api/v1/suppliers?status=all", cookie=cookie
)
report["history_status"] = status
report["history_body"] = text

status, _headers, text = call(
    "GET", "/api/v1/suppliers?status=disabled&q=" + urllib.parse.quote("义乌工厂"),
    cookie=cookie,
)
report["disabled_by_name_status"] = status
report["disabled_by_name_body"] = text

status, _headers, text = call(
    "GET", "/api/v1/suppliers/" + second_id, cookie=cookie
)
report["read_disabled_status"] = status
report["read_disabled_body"] = text

status, _headers, text = write(
    "PATCH",
    "/api/v1/suppliers/" + first_id,
    {"name": "过期改名", "expected_revision": 1},
)
report["stale_status"] = status
report["stale_body"] = text

status, _headers, text = call(
    "GET", "/api/v1/suppliers/" + first_id, cookie=cookie
)
report["after_stale_status"] = status
report["after_stale_body"] = text

status, _headers, text = call(
    "GET", "/api/v1/suppliers?limit=101", cookie=cookie
)
report["limit_status"] = status

status, _headers, text = call(
    "GET", "/api/v1/suppliers?scope_id=scope-missing", cookie=cookie
)
report["unknown_scope_status"] = status
report["unknown_scope_body"] = text

status, _headers, text = write(
    "POST",
    "/api/v1/suppliers",
    {"name": "未登记范围供应商", "scope_id": "scope-unregistered"},
    "create-unregistered",
)
report["unregistered_create_status"] = status
report["unregistered_create_body"] = text
unregistered = body_of(text)
unregistered_id = unregistered.get("supplier_id", "")

status, _headers, text = call(
    "GET", "/api/v1/suppliers/" + unregistered_id, cookie=cookie
)
report["unregistered_read_default_status"] = status

# 跨范围读取即使带尾随斜杠也必须直接得到 404，不能是 307 重定向
status, _headers, text = call(
    "GET",
    "/api/v1/suppliers/" + unregistered_id + "/",
    cookie=cookie,
)
report["unregistered_trailing_slash_status"] = status

status, text = call_raw(
    "/api/v1/suppliers/" + unregistered_id + "/", cookie=cookie
)
report["unregistered_trailing_slash_raw_status"] = status

status, _headers, text = write("POST", "/api/v1/demos", {"name": "demo-scope"}, "demo-a")
report["demo_status"] = status
demo = body_of(text)
demo_scope = demo.get("scope_id", "")

status, _headers, text = write(
    "POST",
    "/api/v1/suppliers",
    {"name": "范围供应商", "scope_id": demo_scope},
    "create-scope",
)
report["scoped_create_status"] = status
report["scoped_create_body"] = text
scoped = body_of(text)
scoped_id = scoped.get("supplier_id", "")

status, _headers, text = call(
    "GET", "/api/v1/suppliers/" + scoped_id, cookie=cookie
)
report["scoped_read_default_status"] = status

status, _headers, text = call(
    "GET",
    "/api/v1/suppliers/" + scoped_id + "?scope_id=" + demo_scope,
    cookie=cookie,
)
report["scoped_read_status"] = status
report["scoped_read_body"] = text

sys.stdout.write(json.dumps(report))
""".lstrip()

pytestmark = pytest.mark.skipif(
    shutil.which("docker") is None,
    reason="需要本机 Docker 与 Docker Compose 才能运行供应商端到端测试",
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
    raise AssertionError(
        f"database did not become ready within {timeout}s: {last_stderr}"
    )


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
    raise AssertionError("API did not become healthy within {timeout}s".format(timeout=timeout))


@pytest.fixture(scope="module")
def stack() -> Iterator[str]:
    project = f"listai-supplier-it-{uuid.uuid4().hex[:8]}"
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


def test_suppliers_table_exists(stack: str) -> None:
    tables = set(
        psql(
            stack,
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public'",
        ).splitlines()
    )
    assert "suppliers" in tables


def test_supplier_lifecycle_end_to_end(stack: str) -> None:
    result = compose_exec(
        stack,
        "api",
        "python",
        "-c",
        SUPPLIER_SCENARIO_SCRIPT,
        API_BASE_URL,
        ADMIN_USERNAME,
        ADMIN_PASSWORD,
        ALLOWED_ORIGIN,
        timeout=180,
    )
    report = json.loads(result.stdout.strip())

    assert report["login_status"] == 200
    assert report["session_status"] == 200

    # 创建：服务端身份、初始状态与修订
    assert report["create_a_status"] == 201
    first = json.loads(report["create_a_body"])
    assert first["supplier_id"]
    assert first["name"] == "义乌工厂"
    assert first["description"] == "箱包代工"
    assert first["status"] == "active"
    assert first["revision"] == 1
    assert first["created_at"] and first["updated_at"]

    # 同键同体重放返回原结果，同键改体返回 409
    assert report["create_a_replay_status"] == 201
    assert report["create_a_replay_body"] == report["create_a_body"]
    assert report["create_a_conflict_status"] == 409

    # 同名同描述仍是两个不同身份
    assert report["create_b_status"] == 201
    second = json.loads(report["create_b_body"])
    assert second["supplier_id"] != first["supplier_id"]
    assert second["name"] == first["name"]
    assert second["description"] == first["description"]

    initial = json.loads(report["list_initial_body"])
    assert [item["supplier_id"] for item in initial["items"]] == [
        first["supplier_id"],
        second["supplier_id"],
    ]
    assert initial["next_cursor"] is None

    # 改名不改变身份，修订递增
    assert report["rename_status"] == 200
    renamed = json.loads(report["rename_body"])
    assert renamed["supplier_id"] == first["supplier_id"]
    assert renamed["name"] == "义乌工厂甲"
    assert renamed["revision"] == 2

    # 停用后退出新导入的可选范围
    assert report["disable_status"] == 200
    disabled = json.loads(report["disable_body"])
    assert disabled["status"] == "disabled"
    assert disabled["supplier_id"] == second["supplier_id"]

    assert report["selectable_status"] == 200
    selectable = json.loads(report["selectable_body"])
    assert [item["supplier_id"] for item in selectable["items"]] == [
        first["supplier_id"]
    ]

    # 历史查询仍可定位
    assert report["history_status"] == 200
    history = json.loads(report["history_body"])
    assert {item["supplier_id"] for item in history["items"]} == {
        first["supplier_id"],
        second["supplier_id"],
    }
    assert report["disabled_by_name_status"] == 200
    by_name = json.loads(report["disabled_by_name_body"])
    assert [item["supplier_id"] for item in by_name["items"]] == [
        second["supplier_id"]
    ]
    assert report["read_disabled_status"] == 200
    assert json.loads(report["read_disabled_body"])["status"] == "disabled"

    # 过期修订：拒绝且不写入任何修改
    assert report["stale_status"] == 409
    stale = json.loads(report["stale_body"])
    assert stale["code"] == "REVISION_CONFLICT"
    assert stale["current_revision"] == 2
    assert report["after_stale_status"] == 200
    after_stale = json.loads(report["after_stale_body"])
    assert after_stale["name"] == "义乌工厂甲"
    assert after_stale["revision"] == 2

    # 查询参数与范围
    assert report["limit_status"] == 422
    # 未在导航中登记的范围同样可以查询与创建；隔离靠按范围过滤保证
    assert report["unknown_scope_status"] == 200
    assert json.loads(report["unknown_scope_body"])["items"] == []
    assert report["unregistered_create_status"] == 201
    unregistered = json.loads(report["unregistered_create_body"])
    assert unregistered["scope_id"] == "scope-unregistered"
    assert report["unregistered_read_default_status"] == 404
    assert report["unregistered_trailing_slash_status"] == 404
    assert report["unregistered_trailing_slash_raw_status"] == 404

    assert report["demo_status"] == 201
    assert report["scoped_create_status"] == 201
    scoped = json.loads(report["scoped_create_body"])
    assert scoped["scope_id"]
    assert report["scoped_read_default_status"] == 404
    assert report["scoped_read_status"] == 200
    assert json.loads(report["scoped_read_body"])["supplier_id"] == scoped["supplier_id"]

    logs = run_compose(stack, "logs", "api", check=False, timeout=60)
    log_text = f"{logs.stdout}\n{logs.stderr}"
    assert ADMIN_PASSWORD not in log_text
    assert ADMIN_PASSWORD_HASH not in log_text
