"""assets and asset cleanup tasks

Revision ID: 0006_assets
Revises: 0005_products
Create Date: 2026-12-28

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0006_assets"
down_revision: Union[str, None] = "0005_products"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/assets.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
UPGRADE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS assets (
        asset_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        purpose TEXT NOT NULL CHECK (purpose IN ('import_source', 'test_set')),
        digest TEXT NOT NULL,
        original_filename TEXT NOT NULL,
        size_bytes BIGINT NOT NULL CHECK (size_bytes >= 0),
        mime_type TEXT NOT NULL,
        storage_key TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL DEFAULT 'staged'
            CHECK (status IN ('staged', 'persisted')),
        referenced BOOLEAN NOT NULL DEFAULT FALSE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        expires_at TIMESTAMPTZ,
        UNIQUE (scope_id, digest, purpose)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_assets_scope_created "
    "ON assets (scope_id, created_at, asset_id)",
    """
    CREATE TABLE IF NOT EXISTS asset_cleanup_tasks (
        id BIGSERIAL PRIMARY KEY,
        asset_id TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        storage_key TEXT NOT NULL,
        reason TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending', 'done')),
        last_error TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_asset_cleanup_tasks_scope "
    "ON asset_cleanup_tasks (scope_id, status)",
)

DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_asset_cleanup_tasks_scope",
    "DROP TABLE IF EXISTS asset_cleanup_tasks",
    "DROP INDEX IF EXISTS ix_assets_scope_created",
    "DROP TABLE IF EXISTS assets",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
