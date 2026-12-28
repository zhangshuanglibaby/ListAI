"""model call records

Revision ID: 0007_model_call_records
Revises: 0006_assets
Create Date: 2026-12-28

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0007_model_call_records"
down_revision: Union[str, None] = "0006_assets"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/extractions.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
UPGRADE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS model_call_records (
        id BIGSERIAL PRIMARY KEY,
        request_id TEXT NOT NULL,
        trace_id TEXT NOT NULL,
        mode TEXT NOT NULL,
        model TEXT NOT NULL,
        capability TEXT NOT NULL,
        sample_id TEXT NOT NULL,
        template_digest TEXT NOT NULL,
        duration_ms INTEGER NOT NULL DEFAULT 0,
        finish_reason TEXT NOT NULL,
        usage TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_model_call_records_created "
    "ON model_call_records (id DESC)",
)

DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_model_call_records_created",
    "DROP TABLE IF EXISTS model_call_records",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
