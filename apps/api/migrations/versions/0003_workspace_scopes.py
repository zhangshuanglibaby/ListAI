"""workspace scopes, demo instances and idempotency records

Revision ID: 0003_workspace_scopes
Revises: 0002_sessions
Create Date: 2026-12-28

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0003_workspace_scopes"
down_revision: Union[str, None] = "0002_sessions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/workspace.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
UPGRADE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS demo_instances (
        demo_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        reset_count INTEGER NOT NULL DEFAULT 0,
        last_reset_at TIMESTAMPTZ
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS demo_samples (
        id BIGSERIAL PRIMARY KEY,
        scope_id TEXT NOT NULL,
        file_name TEXT NOT NULL,
        rel_path TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, file_name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS idempotency_records (
        id BIGSERIAL PRIMARY KEY,
        namespace TEXT NOT NULL,
        idem_key TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL,
        status_code INTEGER NOT NULL,
        response_body TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (namespace, idem_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_demo_samples_scope_id "
    "ON demo_samples (scope_id)",
)

DOWNGRADE_STATEMENTS = (
    "DROP TABLE IF EXISTS idempotency_records",
    "DROP TABLE IF EXISTS demo_samples",
    "DROP TABLE IF EXISTS demo_instances",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
