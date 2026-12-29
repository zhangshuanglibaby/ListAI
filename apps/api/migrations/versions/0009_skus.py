"""skus table

Revision ID: 0009_skus
Revises: 0008_tasks
Create Date: 2026-12-29

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0009_skus"
down_revision: Union[str, None] = "0008_tasks"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/skus.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
UPGRADE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS skus (
        sku_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        internal_code TEXT NOT NULL,
        external_code TEXT,
        options_key TEXT NOT NULL,
        options_json TEXT NOT NULL,
        registration_basis TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'ACTIVE'
            CHECK (status IN ('ACTIVE', 'ARCHIVED')),
        revision INTEGER NOT NULL DEFAULT 1,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, internal_code)
    )
    """,
    # 组合唯一性限定在数据范围内：另一范围可以独立登记同一商品下的同一组合。
    # 先删除旧索引：已建库的表上可能残留按商品全局唯一的旧索引。
    "DROP INDEX IF EXISTS ux_skus_active_options",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_skus_active_options_scoped "
    "ON skus (scope_id, product_id, options_key) WHERE status = 'ACTIVE'",
    "CREATE INDEX IF NOT EXISTS ix_skus_product_created "
    "ON skus (product_id, created_at, sku_id)",
    "CREATE INDEX IF NOT EXISTS ix_skus_scope_created "
    "ON skus (scope_id, created_at, sku_id)",
)

DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_skus_scope_created",
    "DROP INDEX IF EXISTS ix_skus_product_created",
    "DROP INDEX IF EXISTS ux_skus_active_options_scoped",
    "DROP INDEX IF EXISTS ux_skus_active_options",
    "DROP TABLE IF EXISTS skus",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
