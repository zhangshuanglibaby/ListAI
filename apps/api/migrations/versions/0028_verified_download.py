"""verified download

Revision ID: 0028_verified_download
Revises: 0027_draft_csv_exports
Create Date: 2027-01-01

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0028_verified_download"
down_revision: Union[str, None] = "0027_draft_csv_exports"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/verified_download.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
#
# 为什么不改 0027 的 draft_csv_exports：
# - #32 的导出记录表是**只追加**的，存储表面没有任何更新方法；在那张表上把
#   readback_verified / downloadable 置真就必须新增 UPDATE 路径，会破坏 #32
#   「历史导出永远保留、只插入不更新」的边界，也会连带打破它的契约测试。
# - #33 因此把「回读通过」与「可下载」承载在**自己的成功记录表**上：
#   export_download_records 的 readback_verified 与 downloadable 用
#   ``CHECK (= TRUE)`` 钉死 —— 只有回读真的通过、且由人工 admin 会话触发时才会写入。
#   #32 的表保持 ``CHECK (= FALSE)`` 不变，本模块对那张表只有读权限。
# - 两张表都只追加：export_readback_reports 记录每一次回读（含失败），
#   export_download_records 对 export_id 唯一，保证重试不产生重复成功记录。
UPGRADE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS export_readback_reports (
        readback_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        export_id TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL,
        actor TEXT NOT NULL,
        outcome TEXT NOT NULL CHECK (outcome IN ('verified', 'failed')),
        expected_digest TEXT NOT NULL,
        actual_digest TEXT,
        file_present BOOLEAN NOT NULL DEFAULT FALSE,
        size_bytes BIGINT,
        row_count INTEGER,
        report TEXT NOT NULL DEFAULT '{}',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, idempotency_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_export_readback_reports_export "
    "ON export_readback_reports (scope_id, export_id, created_at, readback_id)",
    """
    CREATE TABLE IF NOT EXISTS export_download_records (
        download_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        export_id TEXT NOT NULL,
        readback_id TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL,
        actor TEXT NOT NULL,
        file_digest TEXT NOT NULL,
        file_size_bytes BIGINT NOT NULL CHECK (file_size_bytes >= 0),
        storage_key TEXT NOT NULL,
        encoding TEXT NOT NULL DEFAULT 'UTF-8',
        template_version TEXT NOT NULL,
        template_columns TEXT NOT NULL DEFAULT '[]',
        included TEXT NOT NULL DEFAULT '[]',
        excluded TEXT NOT NULL DEFAULT '[]',
        approval_snapshot TEXT NOT NULL DEFAULT '[]',
        product_count INTEGER NOT NULL DEFAULT 0,
        sku_count INTEGER NOT NULL DEFAULT 0,
        row_count INTEGER NOT NULL DEFAULT 0,
        status_label TEXT NOT NULL,
        readback_verified BOOLEAN NOT NULL CHECK (readback_verified = TRUE),
        downloadable BOOLEAN NOT NULL CHECK (downloadable = TRUE),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, idempotency_key),
        UNIQUE (export_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_export_download_records_scope "
    "ON export_download_records (scope_id, created_at, download_id)",
)


DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_export_download_records_scope",
    "DROP TABLE IF EXISTS export_download_records",
    "DROP INDEX IF EXISTS ix_export_readback_reports_export",
    "DROP TABLE IF EXISTS export_readback_reports",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
