"""tasks, task events and diagnostics

Revision ID: 0008_tasks
Revises: 0007_model_call_records
Create Date: 2026-12-29

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0008_tasks"
down_revision: Union[str, None] = "0007_model_call_records"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/tasks.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
UPGRADE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS tasks (
        task_id TEXT PRIMARY KEY,
        trace_id TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        operation TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'PENDING'
            CHECK (status IN (
                'PENDING', 'RUNNING', 'WAITING_HUMAN',
                'SUCCEEDED', 'FAILED', 'CANCELLED'
            )),
        attempt INTEGER NOT NULL DEFAULT 1,
        max_attempts INTEGER NOT NULL DEFAULT 3,
        input_revision INTEGER NOT NULL,
        execution_generation INTEGER NOT NULL DEFAULT 1,
        retryable BOOLEAN NOT NULL DEFAULT FALSE,
        failure_category TEXT,
        lease_owner TEXT,
        lease_until TIMESTAMPTZ,
        heartbeat_at TIMESTAMPTZ,
        note TEXT,
        result TEXT,
        revision INTEGER NOT NULL DEFAULT 1,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_tasks_scope_created "
    "ON tasks (scope_id, created_at, task_id)",
    "CREATE INDEX IF NOT EXISTS ix_tasks_status_lease "
    "ON tasks (status, lease_until)",
    """
    CREATE TABLE IF NOT EXISTS task_events (
        id BIGSERIAL PRIMARY KEY,
        task_id TEXT NOT NULL,
        event_type TEXT NOT NULL
            CHECK (event_type IN (
                'node_finished', 'waiting_human', 'failed', 'completed'
            )),
        revision INTEGER NOT NULL,
        trace_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_task_events_task "
    "ON task_events (task_id, id)",
    """
    CREATE TABLE IF NOT EXISTS task_diagnostics (
        id BIGSERIAL PRIMARY KEY,
        task_id TEXT NOT NULL,
        trace_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        detail TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
)

DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_task_events_task",
    "DROP TABLE IF EXISTS task_diagnostics",
    "DROP TABLE IF EXISTS task_events",
    "DROP INDEX IF EXISTS ix_tasks_status_lease",
    "DROP INDEX IF EXISTS ix_tasks_scope_created",
    "DROP TABLE IF EXISTS tasks",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
