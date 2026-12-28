"""商品的 Docker Compose 端到端测试（需要 Docker 与本地基础镜像）。

在隔离的 Compose 项目中启动真实 API 与 PostgreSQL，验证：
同名两款身份不同、按内部编码精确查询、归档后停止新处理但保留历史、
分页边界、范围隔离，以及旧版本写入被拒绝且不写入任何修改。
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

PRODUCT_SCENARIO_SCRIPT = r"""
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


# 同名两款：名称相同、内部编码不同
status, _headers, text = write(
    "POST",
    "/api/v1/products",
    {"name": "双肩背包 20L", "internal_code": "BP-001"},
    "create-a",
)
report["create_a_status"] = status
report["create_a_body"] = text
first = body_of(text)

status, _headers, text = write(
    "POST",
    "/api/v1/products",
    {"name": "双肩背包 20L", "internal_code": "BP-001"},
    "create-a",
)
report["create_a_replay_status"] = status
report["create_a_replay_body"] = text

status, _headers, text = write(
    "POST",
    "/api/v1/products",
    {"name": "另一个名字", "internal_code": "BP-009"},
    "create-a",
)
report["create_a_conflict_status"] = status

status, _headers, text = write(
    "POST",
    "/api/v1/products",
    {"name": "双肩背包 20L", "internal_code": "BP-001"},
    "create-duplicate",
)
report["duplicate_code_status"] = status

status, _headers, text = write(
    "POST",
    "/api/v1/products",
    {"name": "双肩背包 20L", "internal_code": "BP-002"},
    "create-b",
)
report["create_b_status"] = status
report["create_b_body"] = text
second = body_of(text)

first_id = first.get("product_id", "")
second_id = second.get("product_id", "")

status, _headers, text = call("GET", "/api/v1/products", cookie=cookie)
report["list_initial_status"] = status
report["list_initial_body"] = text

# 按内部编码精确查询其中一款
status, _headers, text = call(
    "GET",
    "/api/v1/products?internal_code="
    + urllib.parse.quote("BP-002"),
    cookie=cookie,
)
report["exact_query_status"] = status
report["exact_query_body"] = text

# 分页边界：limit=1 时两页各一款，最后一页没有下一页
status, _headers, text = call("GET", "/api/v1/products?limit=1", cookie=cookie)
report["page1_status"] = status
report["page1_body"] = text
page1 = body_of(text)
cursor = page1.get("next_cursor") or ""

status, _headers, text = call(
    "GET",
    "/api/v1/products?limit=1&cursor=" + urllib.parse.quote(cursor),
    cookie=cookie,
)
report["page2_status"] = status
report["page2_body"] = text

status, _headers, text = call("GET", "/api/v1/products?limit=101", cookie=cookie)
report["limit_status"] = status

# 改名后旧版本写入被拒
status, _headers, text = write(
    "PATCH",
    "/api/v1/products/" + first_id,
    {"name": "双肩背包 20L 甲", "expected_revision": 1},
)
report["rename_status"] = status
report["rename_body"] = text

status, _headers, text = write(
    "PATCH",
    "/api/v1/products/" + first_id,
    {"name": "过期页面改名", "expected_revision": 1},
)
report["stale_status"] = status
report["stale_body"] = text

status, _headers, text = call("GET", "/api/v1/products/" + first_id, cookie=cookie)
report["after_stale_status"] = status
report["after_stale_body"] = text

# 归档并再次读取
status, _headers, text = write(
    "POST",
    "/api/v1/products/" + second_id + "/archive",
    {"expected_revision": 1},
    "archive-b",
)
report["archive_status"] = status
report["archive_body"] = text

status, _headers, text = call("GET", "/api/v1/products/" + second_id, cookie=cookie)
report["read_archived_status"] = status
report["read_archived_body"] = text

status, _headers, text = write(
    "PATCH",
    "/api/v1/products/" + second_id,
    {"name": "归档后改名", "expected_revision": 2},
)
report["edit_archived_status"] = status
report["edit_archived_body"] = text

status, _headers, text = call("GET", "/api/v1/products", cookie=cookie)
report["list_default_body"] = text

status, _headers, text = call(
    "GET", "/api/v1/products?archive_status=all", cookie=cookie
)
report["list_all_body"] = text

# 范围隔离：演示实例范围创建的商品在当前范围读不到
status, _headers, text = write("POST", "/api/v1/demos", {"name": "demo-scope"}, "demo-a")
report["demo_status"] = status
demo = body_of(text)
demo_scope = demo.get("scope_id", "")

status, _headers, text = write(
    "POST",
    "/api/v1/products",
    {"name": "范围商品", "internal_code": "BP-001", "scope_id": demo_scope},
    "create-scope",
)
report["scoped_create_status"] = status
report["scoped_create_body"] = text
scoped = body_of(text)
scoped_id = scoped.get("product_id", "")

status, _headers, text = call("GET", "/api/v1/products/" + scoped_id, cookie=cookie)
report["scoped_read_default_status"] = status

status, _headers, text = call(
    "GET",
    "/api/v1/products/" + scoped_id + "?scope_id=" + urllib.parse.quote(demo_scope),
    cookie=cookie,
)
report["scoped_read_status"] = status
report["scoped_read_body"] = text

status, _headers, text = call(
    "GET",
    "/api/v1/products?scope_id=" + urllib.parse.quote(demo_scope),
    cookie=cookie,
)
report["scoped_list_body"] = text

status, _headers, text = call(
    "GET", "/api/v1/products/" + scoped_id + "/", cookie=cookie
)
report["scoped_trailing_slash_status"] = status

status, text = call_raw("/api/v1/products/" + scoped_id + "/", cookie=cookie)
report["scoped_trailing_slash_raw_status"] = status

sys.stdout.write(json.dumps(report))
""".lstrip()

pytestmark = pytest.mark.skipif(
    shutil.which("docker") is None,
    reason="需要本机 Docker 与 Docker Compose 才能运行商品端到端测试",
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
    project = f"listai-product-it-{uuid.uuid4().hex[:8]}"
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


def test_products_table_exists(stack: str) -> None:
    tables = set(
        psql(
            stack,
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public'",
        ).splitlines()
    )
    assert "products" in tables


def test_product_lifecycle_end_to_end(stack: str) -> None:
    result = compose_exec(
        stack,
        "api",
        "python",
        "-c",
        PRODUCT_SCENARIO_SCRIPT,
        API_BASE_URL,
        ADMIN_USERNAME,
        ADMIN_PASSWORD,
        ALLOWED_ORIGIN,
        timeout=180,
    )
    report = json.loads(result.stdout.strip())

    assert report["login_status"] == 200
    assert report["session_status"] == 200

    # 创建：服务端身份、草稿状态与修订
    assert report["create_a_status"] == 201
    first = json.loads(report["create_a_body"])
    assert first["product_id"]
    assert first["name"] == "双肩背包 20L"
    assert first["internal_code"] == "BP-001"
    assert first["archive_status"] == "DRAFT"
    assert first["archive_status"] != "READY"
    assert first["revision"] == 1
    assert first["scope_id"] == "normal"
    assert first["created_at"] and first["updated_at"]

    # 同键同体重放返回原结果，同键改体返回 409
    assert report["create_a_replay_status"] == 201
    assert report["create_a_replay_body"] == report["create_a_body"]
    assert report["create_a_conflict_status"] == 409

    # 同一范围内内部编码重复返回 409
    assert report["duplicate_code_status"] == 409

    # 同名不同编码仍是两个不同身份
    assert report["create_b_status"] == 201
    second = json.loads(report["create_b_body"])
    assert second["product_id"] != first["product_id"]
    assert second["name"] == first["name"]

    initial = json.loads(report["list_initial_body"])
    assert [item["product_id"] for item in initial["items"]] == [
        first["product_id"],
        second["product_id"],
    ]
    assert initial["next_cursor"] is None

    # 按内部编码精确查询只命中一款
    assert report["exact_query_status"] == 200
    exact = json.loads(report["exact_query_body"])
    assert [item["product_id"] for item in exact["items"]] == [second["product_id"]]

    # 分页边界：不重复、不遗漏，最后一页没有下一页
    assert report["page1_status"] == 200
    page1 = json.loads(report["page1_body"])
    assert [item["product_id"] for item in page1["items"]] == [first["product_id"]]
    assert isinstance(page1["next_cursor"], str) and page1["next_cursor"]
    assert report["page2_status"] == 200
    page2 = json.loads(report["page2_body"])
    assert [item["product_id"] for item in page2["items"]] == [second["product_id"]]
    assert page2["next_cursor"] is None

    assert report["limit_status"] == 422

    # 改名后修订递增，旧版本写入被拒且不写入
    assert report["rename_status"] == 200
    renamed = json.loads(report["rename_body"])
    assert renamed["product_id"] == first["product_id"]
    assert renamed["name"] == "双肩背包 20L 甲"
    assert renamed["revision"] == 2

    assert report["stale_status"] == 409
    stale = json.loads(report["stale_body"])
    assert stale["code"] == "REVISION_CONFLICT"
    assert stale["current_revision"] == 2
    assert report["after_stale_status"] == 200
    after_stale = json.loads(report["after_stale_body"])
    assert after_stale["name"] == "双肩背包 20L 甲"
    assert after_stale["revision"] == 2

    # 归档：停止新处理、保留历史
    assert report["archive_status"] == 200
    archived = json.loads(report["archive_body"])
    assert archived["archive_status"] == "ARCHIVED"
    assert archived["revision"] == 2

    assert report["read_archived_status"] == 200
    read_archived = json.loads(report["read_archived_body"])
    assert read_archived["archive_status"] == "ARCHIVED"
    assert read_archived["name"] == second["name"]

    assert report["edit_archived_status"] == 409
    assert json.loads(report["edit_archived_body"])["code"] == "ARCHIVED_IMMUTABLE"

    default_items = json.loads(report["list_default_body"])["items"]
    assert [item["product_id"] for item in default_items] == [first["product_id"]]
    all_items = json.loads(report["list_all_body"])["items"]
    assert {item["product_id"] for item in all_items} == {
        first["product_id"],
        second["product_id"],
    }

    # 范围隔离：跨范围读取返回 404，列表不混入其他范围
    assert report["demo_status"] == 201
    assert report["scoped_create_status"] == 201
    scoped = json.loads(report["scoped_create_body"])
    assert scoped["scope_id"]
    assert report["scoped_read_default_status"] == 404
    assert report["scoped_read_status"] == 200
    assert json.loads(report["scoped_read_body"])["product_id"] == scoped["product_id"]
    scoped_items = json.loads(report["scoped_list_body"])["items"]
    assert [item["product_id"] for item in scoped_items] == [scoped["product_id"]]
    assert report["scoped_trailing_slash_status"] == 404
    assert report["scoped_trailing_slash_raw_status"] == 404

    logs = run_compose(stack, "logs", "api", check=False, timeout=60)
    log_text = f"{logs.stdout}\n{logs.stderr}"
    assert ADMIN_PASSWORD not in log_text
    assert ADMIN_PASSWORD_HASH not in log_text
