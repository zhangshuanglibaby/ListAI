"""products table

Revision ID: 0005_products
Revises: 0004_suppliers
Create Date: 2026-12-28

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0005_products"
down_revision: Union[str, None] = "0004_suppliers"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/products.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
UPGRADE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS products (
        product_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        internal_code TEXT NOT NULL,
        name TEXT NOT NULL,
        archive_status TEXT NOT NULL DEFAULT 'DRAFT'
            CHECK (archive_status IN (
                'DRAFT', 'INCOMPLETE', 'NEEDS_REVIEW', 'READY', 'ARCHIVED'
            )),
        revision INTEGER NOT NULL DEFAULT 1,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, internal_code)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_products_scope_created "
    "ON products (scope_id, created_at, product_id)",
)

DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_products_scope_created",
    "DROP TABLE IF EXISTS products",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
