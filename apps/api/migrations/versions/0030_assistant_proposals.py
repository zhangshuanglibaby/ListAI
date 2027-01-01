"""assistant proposals (preview and confirm controlled regeneration tasks)

Revision ID: 0030_assistant_proposals
Revises: 0029_batch_processing
Create Date: 2027-01-01

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0030_assistant_proposals"
down_revision: Union[str, None] = "0029_batch_processing"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/assistant_proposals.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
#
# 这张表只承载「提议与确认」本身，不承载任何业务决定：
# - 预览行绑定原目标、字段、版本、模式、摘要与有效期，写入后范围、字段、版本与摘要
#   都不再改变；工具只写预览行，不入队任何任务；
# - 确认只把状态从 PREVIEWED 推进到 CONFIRMED 并补写结果；已确认的提议再次确认只
#   回放已保存的结果，因此同一确认重放只产生一个有效批次；
# - 重生成结果仍是候选：入队只落 listing_revision_candidates 的持久队列行，不产生
#   内容，也不自动采纳。
#
# 本迁移不触碰 tasks / task_events / review_* / claim_review_records / draft_csv_exports /
# export_download_records / batch_runs：提议不确认事实、不批准刊登、不导出、不下载。
UPGRADE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS assistant_proposals (
        proposal_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        tool TEXT NOT NULL
            CHECK (tool IN ('propose_regeneration', 'propose_batch_task')),
        status TEXT NOT NULL DEFAULT 'PREVIEWED'
            CHECK (status IN ('PREVIEWED', 'CONFIRMED')),
        question TEXT NOT NULL DEFAULT '',
        product_ids TEXT NOT NULL,
        product_count INTEGER NOT NULL CHECK (product_count >= 1),
        field TEXT,
        style TEXT,
        operation TEXT,
        concurrency_budget INTEGER NOT NULL DEFAULT 2
            CHECK (concurrency_budget >= 1),
        mode TEXT NOT NULL,
        scope_digest TEXT NOT NULL,
        target_digest TEXT NOT NULL,
        selection_digest TEXT,
        targets TEXT NOT NULL DEFAULT '[]',
        cost_hint TEXT NOT NULL DEFAULT '{}',
        expires_at TIMESTAMPTZ NOT NULL,
        confirmed_at TIMESTAMPTZ,
        confirm_key TEXT,
        result TEXT NOT NULL DEFAULT '{}',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_assistant_proposals_scope "
    "ON assistant_proposals (scope_id, created_at, proposal_id)",
)


DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_assistant_proposals_scope",
    "DROP TABLE IF EXISTS assistant_proposals",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
