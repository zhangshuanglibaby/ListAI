"""数据库连接配置与最小连通性检查。

公开健康探针与本地故障检查共用此模块。连接串只在服务端拼接，
不会写入任何公开响应。
"""

from __future__ import annotations

import os

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, Engine, make_url
from sqlalchemy.pool import NullPool

DEFAULT_DB_USER = "listai"
DEFAULT_DB_PASSWORD = "listai"  # 仅本地开发占位值，不是真实凭据
DEFAULT_DB_NAME = "listai"
DEFAULT_DB_HOST = "127.0.0.1"
DEFAULT_DB_PORT = 5432
CONNECT_TIMEOUT_SECONDS = 2


def build_database_url() -> URL:
    """根据环境变量构造 psycopg 3 连接 URL。"""
    explicit = os.environ.get("DATABASE_URL", "").strip()
    if explicit:
        url = make_url(explicit)
        if url.drivername in ("postgresql", "postgres"):
            url = url.set(drivername="postgresql+psycopg")
        return url
    return URL.create(
        drivername="postgresql+psycopg",
        username=os.environ.get("POSTGRES_USER", DEFAULT_DB_USER),
        password=os.environ.get("POSTGRES_PASSWORD", DEFAULT_DB_PASSWORD),
        host=os.environ.get("POSTGRES_HOST", DEFAULT_DB_HOST),
        port=int(os.environ.get("POSTGRES_PORT", str(DEFAULT_DB_PORT))),
        database=os.environ.get("POSTGRES_DB", DEFAULT_DB_NAME),
    )


def create_database_engine(*, connect_timeout_seconds: int = CONNECT_TIMEOUT_SECONDS) -> Engine:
    """创建短超时、无连接池复用的引擎，避免数据库故障时请求挂起或复用死连接。"""
    timeout = max(2, int(connect_timeout_seconds))
    return create_engine(
        build_database_url(),
        poolclass=NullPool,
        connect_args={
            "connect_timeout": timeout,
            "options": f"-c statement_timeout={timeout * 1000}",
        },
    )


def check_database() -> bool:
    """执行最小连通性检查；任何异常都视为数据库不可用，不向调用方泄漏细节。"""
    engine: Engine | None = None
    try:
        engine = create_database_engine()
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return True
    except Exception:
        return False
    finally:
        if engine is not None:
            engine.dispose()
