"""human resume waits, requests and events

Revision ID: 0023_human_resume
Revises: 0022_evidence_review
Create Date: 2027-01-01

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0023_human_resume"
down_revision: Union[str, None] = "0022_evidence_review"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/human_resume.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
# - human_resume_waits：等待节点的持久化记录，按（范围、任务、线程、输入代次）唯一；
#   进入等待即释放租约与执行槽（lease_owner / lease_until 置空、slot_released 为真），
#   重跑同一代次时命中唯一键即纯中断，不产生任何写入；
# - human_resume_requests：恢复请求，按（范围、resume_key）唯一，并按
#   （范围、任务、线程、决定）唯一 —— 后者是「一次有效继续」的硬锚点，
#   重复请求、决定早到与恢复失败都收敛到同一行；
# - human_resume_events：只追加的恢复历史，任何一次协调都留痕，历史不被覆盖。
UPGRADE_STATEMENTS = (

    """
    CREATE TABLE IF NOT EXISTS human_resume_waits (
        wait_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        thread_id TEXT NOT NULL,
        input_generation INTEGER NOT NULL,
        input_version TEXT NOT NULL,
        checkpoint_id TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'WAITING'
            CHECK (status IN ('WAITING', 'RESUMED', 'STOPPED', 'SUPERSEDED')),
        waiting_reason TEXT,
        lease_owner TEXT,
        lease_until TIMESTAMPTZ,
        slot_released BOOLEAN NOT NULL DEFAULT TRUE,
        released_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, task_id, thread_id, input_generation)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_human_resume_waits_product "
    "ON human_resume_waits (scope_id, product_id, status)",
    """
    CREATE TABLE IF NOT EXISTS human_resume_requests (
        request_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        thread_id TEXT NOT NULL,
        input_generation INTEGER NOT NULL,
        decision_id TEXT NOT NULL,
        resume_key TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'PENDING'
            CHECK (status IN ('PENDING', 'ENQUEUED', 'REJECTED', 'FAILED')),
        outcome_code TEXT,
        detail TEXT NOT NULL DEFAULT '{}',
        enqueued_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, resume_key),
        UNIQUE (scope_id, task_id, thread_id, decision_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_human_resume_requests_task "
    "ON human_resume_requests (scope_id, task_id, status)",
    """
    CREATE TABLE IF NOT EXISTS human_resume_events (
        event_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        thread_id TEXT NOT NULL,
        wait_id TEXT,
        request_id TEXT,
        kind TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '{}',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_human_resume_events_task "
    "ON human_resume_events (scope_id, task_id, created_at, event_id)",
)


DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_human_resume_events_task",
    "DROP TABLE IF EXISTS human_resume_events",
    "DROP INDEX IF EXISTS ix_human_resume_requests_task",
    "DROP TABLE IF EXISTS human_resume_requests",
    "DROP INDEX IF EXISTS ix_human_resume_waits_product",
    "DROP TABLE IF EXISTS human_resume_waits",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
