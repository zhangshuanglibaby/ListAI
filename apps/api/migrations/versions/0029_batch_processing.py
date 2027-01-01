"""batch processing runs, items and events

Revision ID: 0029_batch_processing
Revises: 0028_verified_download
Create Date: 2027-01-01

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0029_batch_processing"
down_revision: Union[str, None] = "0028_verified_download"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/batch_processing.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
#
# 三张表都只承载「批次协调」本身，不承载任何业务决定：
# - batch_runs：一次批量执行的来源与并发预算，按（范围、来源键）唯一 ——
#   同一导入批次或同一选择摘要再次提交时复用已有批次，不重复启动；
# - batch_run_items：每款一行，按（批次、商品）唯一 —— 每款独立推进，
#   等待人工即释放执行槽（slot_released 为真），不阻塞其他款；
# - batch_run_events：只追加的批次历史，任何一次派发、等待、失败、重试与取消都留痕。
#
# 本迁移不触碰 tasks / task_events / review_* / claim_review_records / draft_csv_exports /
# export_download_records：批次不确认事实、不批准刊登、不导出、不下载。
UPGRADE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS batch_runs (
        batch_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        source TEXT NOT NULL
            CHECK (source IN ('import_batch', 'explicit_selection')),
        source_key TEXT NOT NULL,
        import_batch_id TEXT,
        selection_digest TEXT NOT NULL,
        product_count INTEGER NOT NULL CHECK (product_count >= 0),
        concurrency_budget INTEGER NOT NULL CHECK (concurrency_budget >= 1),
        submit_key TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, source_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_batch_runs_scope "
    "ON batch_runs (scope_id, created_at, batch_id)",
    """
    CREATE TABLE IF NOT EXISTS batch_run_items (
        item_id TEXT PRIMARY KEY,
        batch_id TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        task_id TEXT,
        status TEXT NOT NULL DEFAULT 'QUEUED'
            CHECK (status IN (
                'QUEUED', 'RUNNING', 'WAITING_HUMAN',
                'SUCCEEDED', 'FAILED', 'CANCELLED'
            )),
        attempt INTEGER NOT NULL DEFAULT 1,
        max_attempts INTEGER NOT NULL DEFAULT 3,
        failure_category TEXT,
        waiting_reason TEXT,
        slot_released BOOLEAN NOT NULL DEFAULT TRUE,
        cancel_result TEXT,
        reused_task BOOLEAN NOT NULL DEFAULT FALSE,
        detail TEXT NOT NULL DEFAULT '{}',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (batch_id, product_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_batch_run_items_batch "
    "ON batch_run_items (batch_id, status, created_at, item_id)",
    "CREATE INDEX IF NOT EXISTS ix_batch_run_items_scope "
    "ON batch_run_items (scope_id, status)",
    """
    CREATE TABLE IF NOT EXISTS batch_run_events (
        event_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        batch_id TEXT NOT NULL,
        product_id TEXT,
        item_id TEXT,
        kind TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '{}',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_batch_run_events_batch "
    "ON batch_run_events (scope_id, batch_id, created_at, event_id)",
)


DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_batch_run_events_batch",
    "DROP TABLE IF EXISTS batch_run_events",
    "DROP INDEX IF EXISTS ix_batch_run_items_scope",
    "DROP INDEX IF EXISTS ix_batch_run_items_batch",
    "DROP TABLE IF EXISTS batch_run_items",
    "DROP INDEX IF EXISTS ix_batch_runs_scope",
    "DROP TABLE IF EXISTS batch_runs",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
