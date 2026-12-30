"""listing variant prices

Revision ID: 0018_listing_variant_prices
Revises: 0017_knowledge_embeddings
Create Date: 2026-12-30

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0018_listing_variant_prices"
down_revision: Union[str, None] = "0017_knowledge_embeddings"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/listings.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
# 变体售价与创建时的变体快照分表保存：快照本身永不被改写，
# 草稿允许空价（price 为 NULL 即未保存），确认人与确认时间单独成列。
UPGRADE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS listing_variant_prices (
        price_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        listing_id TEXT NOT NULL,
        sku_id TEXT NOT NULL,
        price TEXT,
        currency TEXT NOT NULL DEFAULT 'USD'
            CHECK (currency IN ('USD')),
        confirmed_by TEXT,
        confirmed_at TIMESTAMPTZ,
        confirmed_revision INTEGER,
        revision INTEGER NOT NULL DEFAULT 1,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (listing_id, sku_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_listing_variant_prices_scope_listing "
    "ON listing_variant_prices (scope_id, listing_id, sku_id)",
)

DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_listing_variant_prices_scope_listing",
    "DROP TABLE IF EXISTS listing_variant_prices",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
