"""supplier links

Revision ID: 0012_supplier_links
Revises: 0011_product_images
Create Date: 2026-12-29

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0012_supplier_links"
down_revision: Union[str, None] = "0011_product_images"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/supplier_links.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
UPGRADE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS supplier_products (
        supplier_product_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        supplier_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        supplier_product_no TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (supplier_id, supplier_product_no)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_supplier_products_scope_created "
    "ON supplier_products (scope_id, created_at, supplier_product_id)",
    "CREATE INDEX IF NOT EXISTS ix_supplier_products_filters "
    "ON supplier_products (scope_id, supplier_id, product_id)",
    """
    CREATE TABLE IF NOT EXISTS supplier_skus (
        supplier_sku_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        supplier_product_id TEXT NOT NULL,
        external_code TEXT,
        source_options_json TEXT NOT NULL,
        options_key TEXT NOT NULL,
        manual_verification_required BOOLEAN NOT NULL DEFAULT FALSE,
        revision INTEGER NOT NULL DEFAULT 1,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (supplier_product_id, external_code),
        UNIQUE (supplier_product_id, options_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_supplier_skus_scope_created "
    "ON supplier_skus (scope_id, created_at, supplier_sku_id)",
    """
    CREATE TABLE IF NOT EXISTS offer_revisions (
        offer_revision_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        supplier_sku_id TEXT NOT NULL,
        revision INTEGER NOT NULL,
        price TEXT NOT NULL,
        currency TEXT NOT NULL DEFAULT 'CNY' CHECK (currency = 'CNY'),
        stock INTEGER,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (supplier_sku_id, revision)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_offer_revisions_scope_sku "
    "ON offer_revisions (scope_id, supplier_sku_id, revision)",
)

DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_offer_revisions_scope_sku",
    "DROP TABLE IF EXISTS offer_revisions",
    "DROP INDEX IF EXISTS ix_supplier_skus_scope_created",
    "DROP TABLE IF EXISTS supplier_skus",
    "DROP INDEX IF EXISTS ix_supplier_products_filters",
    "DROP INDEX IF EXISTS ix_supplier_products_scope_created",
    "DROP TABLE IF EXISTS supplier_products",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
