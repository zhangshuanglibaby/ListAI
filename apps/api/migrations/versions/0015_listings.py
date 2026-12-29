"""listings table

Revision ID: 0015_listings
Revises: 0014_assistant_turns
Create Date: 2026-12-29

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0015_listings"
down_revision: Union[str, None] = "0014_assistant_turns"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/listings.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
UPGRADE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS listings (
        listing_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        handle TEXT NOT NULL,
        market TEXT NOT NULL DEFAULT 'US'
            CHECK (market IN ('US')),
        channel TEXT NOT NULL DEFAULT 'shopify_simulated'
            CHECK (channel IN ('shopify_simulated')),
        status TEXT NOT NULL DEFAULT 'DRAFT'
            CHECK (status IN ('DRAFT')),
        price TEXT,
        variants_json TEXT NOT NULL DEFAULT '[]',
        revision INTEGER NOT NULL DEFAULT 1,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, product_id, market),
        UNIQUE (handle)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_listings_scope_product "
    "ON listings (scope_id, product_id, created_at, listing_id)",
)

DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_listings_scope_product",
    "DROP TABLE IF EXISTS listings",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
