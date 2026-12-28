"""suppliers table

Revision ID: 0004_suppliers
Revises: 0003_workspace_scopes
Create Date: 2026-12-28

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0004_suppliers"
down_revision: Union[str, None] = "0003_workspace_scopes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/suppliers.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
UPGRADE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS suppliers (
        supplier_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        name TEXT NOT NULL,
        description TEXT,
        status TEXT NOT NULL DEFAULT 'active'
            CHECK (status IN ('active', 'disabled')),
        revision INTEGER NOT NULL DEFAULT 1,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_suppliers_scope_created "
    "ON suppliers (scope_id, created_at, supplier_id)",
)

DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_suppliers_scope_created",
    "DROP TABLE IF EXISTS suppliers",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
