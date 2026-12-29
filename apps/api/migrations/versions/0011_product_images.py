"""product images

Revision ID: 0011_product_images
Revises: 0010_import_mapping
Create Date: 2026-12-29

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0011_product_images"
down_revision: Union[str, None] = "0010_import_mapping"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/product_images.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
UPGRADE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS product_images (
        image_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        target_type TEXT NOT NULL CHECK (target_type IN ('product', 'sku')),
        sku_id TEXT,
        asset_id TEXT NOT NULL,
        purpose TEXT NOT NULL CHECK (purpose IN ('main', 'detail', 'size_chart')),
        digest TEXT NOT NULL,
        mime_type TEXT NOT NULL,
        original_filename TEXT NOT NULL,
        width INTEGER NOT NULL DEFAULT 0 CHECK (width >= 0),
        height INTEGER NOT NULL DEFAULT 0 CHECK (height >= 0),
        is_thumbnail BOOLEAN NOT NULL DEFAULT FALSE,
        warnings_json TEXT NOT NULL DEFAULT '[]',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CHECK (
            (target_type = 'sku' AND sku_id IS NOT NULL)
            OR (target_type = 'product' AND sku_id IS NULL)
        )
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_product_images_product_created "
    "ON product_images (product_id, created_at, image_id)",
    "CREATE INDEX IF NOT EXISTS ix_product_images_scope_created "
    "ON product_images (scope_id, created_at, image_id)",
    "CREATE INDEX IF NOT EXISTS ix_product_images_asset "
    "ON product_images (scope_id, asset_id)",
)

DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_product_images_asset",
    "DROP INDEX IF EXISTS ix_product_images_scope_created",
    "DROP INDEX IF EXISTS ix_product_images_product_created",
    "DROP TABLE IF EXISTS product_images",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
