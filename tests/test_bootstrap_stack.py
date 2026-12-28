"""基于 Docker Compose 的端到端测试：隔离空库、迁移、断开/恢复与页面状态一致性。"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
import uuid
from contextlib import contextmanager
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
API_HEALTHY_BODY = '{"status":"ok","database":"available"}'
API_UNAVAILABLE_BODY = '{"status":"unavailable","database":"unavailable"}'
FORBIDDEN_MARKERS = [
    "postgresql://",
    "postgres://",
    "password",
    "secret",
    "token",
    "/var/lib/",
    "/app/",
    "POSTGRES_",
    "DATABASE_URL",
    "traceback",
    "Traceback",
]
MIGRATION_COMMAND = (
    'cd "$(dirname "$(find / -maxdepth 5 -name alembic.ini -print -quit 2>/dev/null)")"'
    " && alembic upgrade head"
)
PY_PROBE_SCRIPT = """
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
sys.stdout.write(f"{status}\\n{body}")
""".lstrip()

pytestmark = pytest.mark.skipif(
    shutil.which("docker") is None,
    reason="需要本机 Docker 与 Docker Compose 才能运行端到端启动测试",
)


def run_compose(
    project: str,
    *args: str,
    check: bool = True,
    timeout: int = 300,
) -> subprocess.CompletedProcess[str]:
    command = ["docker", "compose", "-p", project, *COMPOSE_FILES, *args]
    result = subprocess.run(
        command,
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=timeout,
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
        project,
        "exec",
        "-T",
        service,
        *command,
        check=check,
        timeout=timeout,
    )


def probe_url_via_api(project: str, url: str) -> tuple[int, str, float]:
    started = time.monotonic()
    result = compose_exec(
        project,
        "api",
        "python",
        "-c",
        PY_PROBE_SCRIPT,
        url,
        timeout=30,
    )
    elapsed = time.monotonic() - started
    first_line, _, body = result.stdout.partition("\n")
    return int(first_line.strip()), body, elapsed


def probe_api(project: str, path: str = "/api/v1/health") -> tuple[int, str, float]:
    return probe_url_via_api(project, f"http://127.0.0.1:8000{path}")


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


def run_migrations(project: str) -> None:
    compose_exec(project, "api", "sh", "-lc", MIGRATION_COMMAND, timeout=120)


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


def wait_for_api(
    project: str,
    expect_status: int = 200,
    timeout: float = 60.0,
) -> tuple[int, str]:
    deadline = time.monotonic() + timeout
    last: tuple[int, str] | None = None
    while time.monotonic() < deadline:
        try:
            status, body, _elapsed = probe_api(project)
        except AssertionError:
            time.sleep(1.0)
            continue
        last = (status, body)
        if status == expect_status:
            return status, body
        time.sleep(1.0)
    raise AssertionError(f"API did not reach status {expect_status} within {timeout}s; last={last}")


@contextmanager
def database_stopped(project: str) -> Iterator[None]:
    run_compose(project, "stop", "db", timeout=60)
    try:
        yield
    finally:
        run_compose(project, "start", "db", timeout=60)
        wait_for_db(project)
        wait_for_api(project, expect_status=200)


@pytest.fixture(scope="module")
def stack() -> Iterator[str]:
    project = f"listai-it-{uuid.uuid4().hex[:8]}"
    try:
        run_compose(project, "up", "-d", "--build", timeout=900)
        wait_for_db(project)
        run_migrations(project)
        wait_for_api(project, expect_status=200)
        yield project
    finally:
        run_compose(
            project,
            "down",
            "-v",
            "--remove-orphans",
            check=False,
            timeout=180,
        )


def test_public_health_probe_is_minimal_and_stable(stack: str) -> None:
    status, body, _elapsed = probe_api(stack)
    assert status == 200
    assert body == API_HEALTHY_BODY
    for marker in FORBIDDEN_MARKERS:
        assert marker not in body
    status_again, body_again, _elapsed = probe_api(stack)
    assert (status_again, body_again) == (status, body)


def test_only_health_endpoint_is_public(stack: str) -> None:
    for path in ("/api/v1/healthz", "/api/v1/status", "/api/v1/ready", "/api/v1/live"):
        status, _body, _elapsed = probe_api(stack, path)
        assert status == 404, path


def test_migrations_are_idempotent_on_empty_database(stack: str) -> None:
    table_count_before = int(
        psql(stack, "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'")
    )
    version_rows_before = int(psql(stack, "SELECT count(*) FROM public.alembic_version"))
    assert table_count_before >= 2
    assert version_rows_before == 1
    assert psql(stack, "SELECT count(*) FROM pg_extension WHERE extname = 'vector'") == "1"

    psql(
        stack,
        "INSERT INTO public.app_metadata (meta_key, meta_value) "
        "VALUES ('it_marker', 'kept') "
        "ON CONFLICT (meta_key) DO UPDATE SET meta_value = EXCLUDED.meta_value",
    )
    run_migrations(stack)

    assert (
        int(psql(stack, "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'"))
        == table_count_before
    )
    assert int(psql(stack, "SELECT count(*) FROM public.alembic_version")) == version_rows_before
    assert (
        psql(stack, "SELECT meta_value FROM public.app_metadata WHERE meta_key = 'it_marker'")
        == "kept"
    )


def test_restarting_api_and_rerunning_migrations_preserves_data(stack: str) -> None:
    table_count_before = int(
        psql(stack, "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'")
    )
    version_rows_before = int(psql(stack, "SELECT count(*) FROM public.alembic_version"))
    psql(
        stack,
        "INSERT INTO public.app_metadata (meta_key, meta_value) "
        "VALUES ('restart_marker', 'kept') "
        "ON CONFLICT (meta_key) DO UPDATE SET meta_value = EXCLUDED.meta_value",
    )
    baseline_status, baseline_body, _elapsed = probe_api(stack)
    assert baseline_status == 200
    assert baseline_body == API_HEALTHY_BODY

    run_compose(stack, "restart", "api", timeout=120)
    wait_for_api(stack, expect_status=200)
    run_migrations(stack)

    assert (
        int(psql(stack, "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'"))
        == table_count_before
    )
    assert int(psql(stack, "SELECT count(*) FROM public.alembic_version")) == version_rows_before
    assert (
        psql(
            stack,
            "SELECT meta_value FROM public.app_metadata WHERE meta_key = 'restart_marker'",
        )
        == "kept"
    )
    status, body, _elapsed = probe_api(stack)
    assert status == 200
    assert body == baseline_body == API_HEALTHY_BODY


def test_database_outage_reports_unavailable_and_recovers(stack: str) -> None:
    baseline_status, baseline_body, _elapsed = probe_api(stack)
    assert baseline_status == 200
    assert baseline_body == API_HEALTHY_BODY

    with database_stopped(stack):
        running_api = run_compose(stack, "ps", "-q", "api", timeout=30).stdout.strip()
        assert running_api != "", "数据库停止后 API 容器应继续运行"
        status, body, elapsed = probe_api(stack)
        assert status == 503
        assert body == API_UNAVAILABLE_BODY
        assert elapsed < 8.0, f"数据库不可用时探针耗时过长：{elapsed:.2f}s"
        status_again, body_again, _elapsed = probe_api(stack)
        assert (status_again, body_again) == (503, API_UNAVAILABLE_BODY)

    status, body, _elapsed = probe_api(stack)
    assert status == 200
    assert body == baseline_body == API_HEALTHY_BODY


def test_database_named_volume_survives_stop_start(stack: str) -> None:
    psql(
        stack,
        "INSERT INTO public.app_metadata (meta_key, meta_value) "
        "VALUES ('volume_marker', 'kept') "
        "ON CONFLICT (meta_key) DO UPDATE SET meta_value = EXCLUDED.meta_value",
    )
    version_rows_before = int(psql(stack, "SELECT count(*) FROM public.alembic_version"))

    with database_stopped(stack):
        pass

    assert (
        psql(
            stack,
            "SELECT meta_value FROM public.app_metadata WHERE meta_key = 'volume_marker'",
        )
        == "kept"
    )
    assert int(psql(stack, "SELECT count(*) FROM public.alembic_version")) == version_rows_before


def test_private_volume_persists_across_database_restart(stack: str) -> None:
    marker = f"private-{uuid.uuid4().hex}"
    compose_exec(
        stack,
        "api",
        "python",
        "-c",
        "import sys; from pathlib import Path; "
        "Path('/data/private/it-marker.txt').write_text(sys.argv[1], encoding='utf-8')",
        marker,
    )

    with database_stopped(stack):
        result = compose_exec(
            stack,
            "api",
            "python",
            "-c",
            "import sys; from pathlib import Path; "
            "sys.stdout.write(Path('/data/private/it-marker.txt').read_text(encoding='utf-8'))",
        )
        assert result.stdout == marker

    result = compose_exec(
        stack,
        "api",
        "python",
        "-c",
        "import sys; from pathlib import Path; "
        "sys.stdout.write(Path('/data/private/it-marker.txt').read_text(encoding='utf-8'))",
    )
    assert result.stdout == marker


def diagnostics(project: str, extra_env: dict[str, str] | None = None) -> dict:
    args = ["exec", "-T"]
    if extra_env:
        for key, value in extra_env.items():
            args += ["-e", f"{key}={value}"]
    args += ["api", "python", "-m", "app.diagnostics"]
    result = run_compose(project, *args, check=False, timeout=60)
    output = result.stdout.strip()
    assert output, f"diagnostics output missing; stderr={result.stderr}"
    return json.loads(output)


def test_diagnostics_locates_postgres_pgvector_and_private_volume_faults(stack: str) -> None:
    payload = diagnostics(stack)
    assert payload["status"] == "ok"
    assert {name: item["status"] for name, item in payload["checks"].items()} == {
        "postgres": "ok",
        "pgvector": "ok",
        "private_volume": "ok",
    }

    with database_stopped(stack):
        payload = diagnostics(stack)
    assert payload["status"] == "degraded"
    assert payload["checks"]["postgres"]["status"] == "failed"
    assert payload["checks"]["pgvector"]["status"] == "skipped"
    assert payload["checks"]["private_volume"]["status"] == "ok"

    psql(stack, "DROP EXTENSION IF EXISTS vector")
    try:
        payload = diagnostics(stack)
        assert payload["checks"]["postgres"]["status"] == "ok"
        assert payload["checks"]["pgvector"]["status"] == "failed"
        assert payload["checks"]["private_volume"]["status"] == "ok"
    finally:
        psql(stack, "CREATE EXTENSION IF NOT EXISTS vector")

    payload = diagnostics(stack, {"LISTAI_PRIVATE_DATA_DIR": "/data/missing-private-volume"})
    assert payload["checks"]["postgres"]["status"] == "ok"
    assert payload["checks"]["pgvector"]["status"] == "ok"
    assert payload["checks"]["private_volume"]["status"] == "failed"


def test_web_page_and_proxy_match_service_state(stack: str) -> None:
    page_status, html, _elapsed = probe_url_via_api(stack, "http://web:5173/")
    assert page_status == 200
    assert '<div id="app"></div>' in html

    proxy_status, proxy_body, _elapsed = probe_url_via_api(
        stack, "http://web:5173/api/v1/health"
    )
    direct_status, direct_body, _elapsed = probe_url_via_api(
        stack, "http://api:8000/api/v1/health"
    )
    assert proxy_status == direct_status == 200
    assert proxy_body == direct_body == API_HEALTHY_BODY

    with database_stopped(stack):
        proxy_status, proxy_body, _elapsed = probe_url_via_api(
            stack, "http://web:5173/api/v1/health"
        )
        direct_status, direct_body, _elapsed = probe_url_via_api(
            stack, "http://api:8000/api/v1/health"
        )
        assert proxy_status == direct_status == 503
        assert proxy_body == direct_body == API_UNAVAILABLE_BODY
        page_status, _html, _elapsed = probe_url_via_api(stack, "http://web:5173/")
        assert page_status == 200

    proxy_status, proxy_body, _elapsed = probe_url_via_api(
        stack, "http://web:5173/api/v1/health"
    )
    assert proxy_status == 200
    assert proxy_body == API_HEALTHY_BODY
