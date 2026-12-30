"""import confirmation batches and preview context

Revision ID: 0019_import_confirmation
Revises: 0018_listing_variant_prices
Create Date: 2026-12-30

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0019_import_confirmation"
down_revision: Union[str, None] = "0018_listing_variant_prices"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/import_confirm.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
# 预检记录扩展两列：本次纳入的全部资料与上下文摘要（文件、映射与上下文），
# 确认前重算摘要，不一致即视为旧预检失效。
UPGRADE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS import_batches (
        batch_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        supplier_id TEXT NOT NULL,
        preview_id TEXT NOT NULL,
        mode TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS import_batch_items (
        item_id TEXT PRIMARY KEY,
        batch_id TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        supplier_product_no TEXT NOT NULL,
        product_id TEXT,
        status TEXT NOT NULL,
        reason TEXT,
        asset_ids_json TEXT NOT NULL DEFAULT '[]',
        task_id TEXT,
        sku_count INTEGER NOT NULL DEFAULT 0,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (batch_id, supplier_product_no)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_import_batch_items_batch "
    "ON import_batch_items (batch_id, supplier_product_no)",
    "ALTER TABLE import_previews ADD COLUMN IF NOT EXISTS asset_ids_json "
    "TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE import_previews ADD COLUMN IF NOT EXISTS context_digest "
    "TEXT NOT NULL DEFAULT ''",
)

DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_import_batch_items_batch",
    "DROP TABLE IF EXISTS import_batch_items",
    "DROP TABLE IF EXISTS import_batches",
    "ALTER TABLE import_previews DROP COLUMN IF EXISTS context_digest",
    "ALTER TABLE import_previews DROP COLUMN IF EXISTS asset_ids_json",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
