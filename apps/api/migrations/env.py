"""Alembic 运行环境：从环境变量读取数据库连接，支持空库升级与重复执行。"""

from __future__ import annotations

import os
import sys
import time

from alembic import context
from sqlalchemy import create_engine, pool, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError

CONFIG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if CONFIG_DIR not in sys.path:
    sys.path.insert(0, CONFIG_DIR)

from app.db import build_database_url  # noqa: E402

target_metadata = None
CONNECT_ATTEMPTS = 15
CONNECT_RETRY_DELAY_SECONDS = 1.0


def run_migrations_offline() -> None:
    url = build_database_url().render_as_string(hide_password=False)
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def wait_for_database(url: URL) -> None:
    """数据库容器刚启动时短暂等待，避免迁移因连接尚未就绪而立即失败。"""
    last_error: Exception | None = None
    for attempt in range(1, CONNECT_ATTEMPTS + 1):
        engine = create_engine(
            url,
            poolclass=pool.NullPool,
            connect_args={"connect_timeout": 3},
        )
        try:
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
            return
        except SQLAlchemyError as exc:
            last_error = exc
            if attempt < CONNECT_ATTEMPTS:
                time.sleep(CONNECT_RETRY_DELAY_SECONDS)
        finally:
            engine.dispose()
    raise RuntimeError("database is not reachable; migrations aborted") from last_error


def run_migrations_online() -> None:
    url = build_database_url()
    wait_for_database(url)
    connectable = create_engine(
        url,
        poolclass=pool.NullPool,
        connect_args={"connect_timeout": 5},
    )
    try:
        with connectable.connect() as connection:
            context.configure(connection=connection, target_metadata=target_metadata)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
