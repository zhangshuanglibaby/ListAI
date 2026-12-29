"""import previews and mapping templates

Revision ID: 0010_import_mapping
Revises: 0009_skus
Create Date: 2026-12-29

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0010_import_mapping"
down_revision: Union[str, None] = "0009_skus"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/imports.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
UPGRADE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS import_previews (
        preview_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        supplier_id TEXT NOT NULL,
        asset_id TEXT NOT NULL,
        mode TEXT NOT NULL,
        header_fingerprint TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1,
        columns_json TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mapping_templates (
        template_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        supplier_id TEXT NOT NULL,
        header_fingerprint TEXT NOT NULL,
        version INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'confirmed',
        mapping_json TEXT NOT NULL,
        columns_json TEXT NOT NULL,
        resolved_json TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, supplier_id, header_fingerprint, version)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_mapping_templates_lookup "
    "ON mapping_templates (scope_id, supplier_id, header_fingerprint, version)",
)

DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_mapping_templates_lookup",
    "DROP TABLE IF EXISTS mapping_templates",
    "DROP TABLE IF EXISTS import_previews",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
