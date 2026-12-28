"""不依赖 Docker 的契约测试：公开探针响应与本地诊断组件判定。"""

from __future__ import annotations

import os
import stat

import pytest
from fastapi.testclient import TestClient

import app.diagnostics as diagnostics
import app.main as main

HEALTHY_BODY = b'{"status":"ok","database":"available"}'
UNAVAILABLE_BODY = b'{"status":"unavailable","database":"unavailable"}'
PUBLIC_ONLY_HEALTH = "/api/v1/health"
NON_PUBLIC_PROBES = [
    "/api/v1/healthz",
    "/api/v1/status",
    "/api/v1/ready",
    "/api/v1/live",
]
FORBIDDEN_MARKERS = [
    b"postgresql://",
    b"postgres://",
    b"password",
    b"secret",
    b"token",
    b"/var/lib/",
    b"/app/",
    b"POSTGRES_",
    b"DATABASE_URL",
    b"traceback",
    b"Traceback",
]


def _client(monkeypatch: pytest.MonkeyPatch, database_ok: bool) -> TestClient:
    monkeypatch.setattr(main, "check_database", lambda: database_ok)
    return TestClient(main.app)


def test_health_returns_minimal_stable_body(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch, True)
    first = client.get(PUBLIC_ONLY_HEALTH)
    second = client.get(PUBLIC_ONLY_HEALTH)
    assert first.status_code == 200
    assert first.content == HEALTHY_BODY
    assert second.content == first.content
    for marker in FORBIDDEN_MARKERS:
        assert marker not in first.content


def test_health_reports_unavailable_when_database_is_down(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch, False)
    response = client.get(PUBLIC_ONLY_HEALTH)
    assert response.status_code == 503
    assert response.content == UNAVAILABLE_BODY
    for marker in FORBIDDEN_MARKERS:
        assert marker not in response.content


def test_only_health_probe_is_public(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch, True)
    for path in NON_PUBLIC_PROBES:
        assert client.get(path).status_code == 404, path


def test_private_volume_check_reports_ok_and_missing(tmp_path) -> None:
    ok = diagnostics.check_private_volume(str(tmp_path))
    assert ok["status"] == "ok"
    missing = diagnostics.check_private_volume(str(tmp_path / "missing"))
    assert missing["status"] == "failed"


def test_private_volume_check_reports_not_writable(tmp_path) -> None:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root 用户会忽略目录权限位")
    readonly = tmp_path / "readonly"
    readonly.mkdir()
    readonly.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        result = diagnostics.check_private_volume(str(readonly))
    finally:
        readonly.chmod(stat.S_IRWXU)
    assert result["status"] == "failed"


def test_run_diagnostics_locates_each_component_independently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake(postgres_ok: bool, pgvector_status: str) -> dict:
        monkeypatch.setattr(
            diagnostics,
            "check_postgres",
            lambda: {"status": "ok" if postgres_ok else "failed"},
        )
        monkeypatch.setattr(diagnostics, "check_pgvector", lambda: {"status": pgvector_status})
        monkeypatch.setattr(
            diagnostics,
            "check_private_volume",
            lambda directory=None: {"status": "ok"},
        )
        return diagnostics.run_diagnostics()

    result = fake(True, "ok")
    assert result["status"] == "ok"

    result = fake(False, "skipped")
    assert result["status"] == "degraded"
    assert result["checks"]["postgres"]["status"] == "failed"
    assert result["checks"]["pgvector"]["status"] == "skipped"
    assert result["checks"]["private_volume"]["status"] == "ok"

    result = fake(True, "failed")
    assert result["status"] == "degraded"
    assert result["checks"]["postgres"]["status"] == "ok"
    assert result["checks"]["pgvector"]["status"] == "failed"
    assert result["checks"]["private_volume"]["status"] == "ok"
