"""draft csv exports

Revision ID: 0027_draft_csv_exports
Revises: 0026_claim_review
Create Date: 2027-01-01

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0027_draft_csv_exports"
down_revision: Union[str, None] = "0026_claim_review"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/draft_csv.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
# - draft_csv_exports：只追加的导出记录，一次人工触发的导出写一行；
#   按（范围, 幂等键）唯一，同键重试只建一个导出 ID；
# - CHECK 约束在库层面钉住三条边界：
#   ack_no_images 必须为真（无图确认不可省）；
#   approved_for_export 必须为真，且只有人工 admin 会话能写这张表；
#   readback_verified 与 downloadable 恒为假——回读校验通过前不可下载。
UPGRADE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS draft_csv_exports (
        export_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL,
        actor TEXT NOT NULL,
        preview_id TEXT NOT NULL,
        preview_digest TEXT NOT NULL,
        selection_digest TEXT NOT NULL,
        template_version TEXT NOT NULL,
        template_columns TEXT NOT NULL DEFAULT '[]',
        included TEXT NOT NULL DEFAULT '[]',
        excluded TEXT NOT NULL DEFAULT '[]',
        product_count INTEGER NOT NULL DEFAULT 0,
        sku_count INTEGER NOT NULL DEFAULT 0,
        row_count INTEGER NOT NULL DEFAULT 0,
        file_digest TEXT NOT NULL,
        file_size_bytes BIGINT NOT NULL CHECK (file_size_bytes >= 0),
        storage_key TEXT NOT NULL UNIQUE,
        encoding TEXT NOT NULL DEFAULT 'UTF-8',
        status TEXT NOT NULL DEFAULT 'written' CHECK (status IN ('written')),
        ack_no_images BOOLEAN NOT NULL CHECK (ack_no_images = TRUE),
        approved_for_export BOOLEAN NOT NULL CHECK (approved_for_export = TRUE),
        readback_verified BOOLEAN NOT NULL DEFAULT FALSE
            CHECK (readback_verified = FALSE),
        downloadable BOOLEAN NOT NULL DEFAULT FALSE CHECK (downloadable = FALSE),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, idempotency_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_draft_csv_exports_scope "
    "ON draft_csv_exports (scope_id, created_at, export_id)",
)


DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_draft_csv_exports_scope",
    "DROP TABLE IF EXISTS draft_csv_exports",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
