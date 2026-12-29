"""attribute_drafts table

Revision ID: 0013_attribute_drafts
Revises: 0012_supplier_links
Create Date: 2026-12-29

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0013_attribute_drafts"
down_revision: Union[str, None] = "0012_supplier_links"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/attributes.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
UPGRADE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS attribute_drafts (
        draft_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        template_id TEXT NOT NULL,
        template_version TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'INCOMPLETE'
            CHECK (status IN ('COMPLETE', 'INCOMPLETE')),
        values_json TEXT NOT NULL,
        field_errors_json TEXT NOT NULL DEFAULT '[]',
        missing_required_json TEXT NOT NULL DEFAULT '[]',
        revision INTEGER NOT NULL DEFAULT 1,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, product_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_attribute_drafts_scope_product "
    "ON attribute_drafts (scope_id, product_id)",
)

DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_attribute_drafts_scope_product",
    "DROP TABLE IF EXISTS attribute_drafts",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
