"""本地初始化诊断：分别定位 PostgreSQL、pgvector 与私有卷故障。

仅通过命令行在本地运行（python -m app.diagnostics），不注册为公开 HTTP 路由。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from sqlalchemy import text

from .db import create_database_engine

DEFAULT_PRIVATE_DATA_DIR = "/data/private"


def check_postgres() -> dict[str, Any]:
    engine = None
    try:
        engine = create_database_engine()
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return {"status": "ok", "detail": "PostgreSQL 可连接"}
    except Exception as exc:
        return {"status": "failed", "detail": f"PostgreSQL 无法连接：{type(exc).__name__}"}
    finally:
        if engine is not None:
            engine.dispose()


def check_pgvector() -> dict[str, Any]:
    engine = None
    try:
        engine = create_database_engine()
        with engine.connect() as connection:
            installed = connection.execute(
                text("SELECT 1 FROM pg_extension WHERE extname = 'vector'")
            ).scalar()
            available = connection.execute(
                text("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")
            ).scalar()
    except Exception as exc:
        return {
            "status": "skipped",
            "detail": f"无法检查 pgvector：PostgreSQL 不可用（{type(exc).__name__}）",
        }
    finally:
        if engine is not None:
            engine.dispose()
    if installed:
        return {"status": "ok", "detail": "pgvector 扩展已安装（extension=vector）"}
    if available:
        return {
            "status": "failed",
            "detail": "pgvector 可用但未安装（请在数据库中执行迁移以创建 vector 扩展）",
        }
    return {
        "status": "failed",
        "detail": "当前 PostgreSQL 未提供 pgvector（pg_available_extensions 缺少 vector）",
    }


def check_private_volume(directory: str | None = None) -> dict[str, Any]:
    raw_target = directory or os.environ.get("LISTAI_PRIVATE_DATA_DIR") or DEFAULT_PRIVATE_DATA_DIR
    target = Path(raw_target)
    location = str(target)
    if not target.exists():
        return {
            "status": "failed",
            "target": location,
            "detail": "私有数据卷目录不存在（命名卷未挂载或挂载路径错误）",
        }
    if not target.is_dir():
        return {"status": "failed", "target": location, "detail": "私有数据卷路径不是目录"}
    try:
        with tempfile.NamedTemporaryFile(
            prefix=".listai-write-check-", dir=target, delete=True
        ) as handle:
            handle.write(b"listai")
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        return {
            "status": "failed",
            "target": location,
            "detail": f"私有数据卷不可写（{type(exc).__name__}）",
        }
    return {"status": "ok", "target": location, "detail": "私有数据卷可读写"}


def run_diagnostics(private_data_dir: str | None = None) -> dict[str, Any]:
    checks = {
        "postgres": check_postgres(),
        "pgvector": check_pgvector(),
        "private_volume": check_private_volume(private_data_dir),
    }
    healthy = all(item["status"] == "ok" for item in checks.values())
    return {"status": "ok" if healthy else "degraded", "checks": checks}


def main() -> int:
    result = run_diagnostics()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
