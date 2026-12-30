"""reimport material ledgers and attribute observations

Revision ID: 0020_reimport_diff
Revises: 0019_import_confirmation
Create Date: 2026-12-30

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0020_reimport_diff"
down_revision: Union[str, None] = "0019_import_confirmation"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/reimport_diff.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
# - reimport_material_ledgers：按（范围、供应商、资料内容摘要）唯一，用于识别
#   换了操作键重传相同资料的"文件重复"，保存最近一次生效的结果；
# - attribute_observations：属性取值证据的追加式记录；冲突时两份都保留，
#   pending_review 表示等待人工复核，已确认事实不被自动覆盖。
UPGRADE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS reimport_material_ledgers (
        ledger_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        supplier_id TEXT NOT NULL,
        materials_digest TEXT NOT NULL,
        preview_id TEXT NOT NULL,
        product_nos_json TEXT NOT NULL DEFAULT '[]',
        result_json TEXT NOT NULL DEFAULT '{}',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, supplier_id, materials_digest)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS attribute_observations (
        observation_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        supplier_id TEXT NOT NULL,
        supplier_product_no TEXT NOT NULL,
        supplier_sku_id TEXT,
        attribute_code TEXT NOT NULL,
        value TEXT NOT NULL,
        unit TEXT,
        status TEXT NOT NULL,
        conflicts_with TEXT,
        asset_id TEXT,
        locator TEXT,
        preview_id TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_attribute_observations_lookup "
    "ON attribute_observations (scope_id, supplier_id, supplier_product_no, "
    "attribute_code)",
    "CREATE INDEX IF NOT EXISTS ix_reimport_material_ledgers_lookup "
    "ON reimport_material_ledgers (scope_id, supplier_id, materials_digest)",
)

DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_reimport_material_ledgers_lookup",
    "DROP INDEX IF EXISTS ix_attribute_observations_lookup",
    "DROP TABLE IF EXISTS attribute_observations",
    "DROP TABLE IF EXISTS reimport_material_ledgers",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
