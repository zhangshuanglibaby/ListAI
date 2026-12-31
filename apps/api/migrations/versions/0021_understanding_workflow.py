"""understanding workflow threads, checkpoints, issues and effects

Revision ID: 0021_understanding_workflow
Revises: 0020_reimport_diff
Create Date: 2027-01-01

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0021_understanding_workflow"
down_revision: Union[str, None] = "0020_reimport_diff"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/understanding_workflow.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
# - understanding_threads：按（任务、输入代次）唯一，线程标识只由这两项派生，
#   恢复同一代次必然落回同一线程；更早的代次整体标记为 SUPERSEDED；
# - understanding_checkpoints：每次尝试一行，只追加不覆盖，保留模式、输入版本、
#   节点、Trace、预算归属、失败分类与已完成产物；
# - understanding_issues：按（线程、issue_key）幂等保存待核实问题，
#   confirmed 恒为 false；
# - understanding_effects：副作用账本，按（线程、effect_key）去重；
#   结果未知的请求单独标记 may_have_been_billed，不承诺只计费一次。
UPGRADE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS understanding_threads (
        thread_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        input_generation INTEGER NOT NULL,
        input_revision INTEGER NOT NULL,
        input_version TEXT NOT NULL,
        mode TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'PENDING'
            CHECK (status IN (
                'PENDING', 'RUNNING', 'WAITING_HUMAN',
                'SUCCEEDED', 'FAILED', 'SUPERSEDED'
            )),
        current_node TEXT,
        next_node TEXT,
        trace_id TEXT NOT NULL,
        waiting_reason TEXT,
        failure_category TEXT,
        failure_code TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (task_id, input_generation)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_understanding_threads_task "
    "ON understanding_threads (scope_id, product_id, task_id, input_generation DESC)",
    """
    CREATE TABLE IF NOT EXISTS understanding_checkpoints (
        checkpoint_id TEXT PRIMARY KEY,
        thread_id TEXT NOT NULL,
        node TEXT NOT NULL,
        attempt INTEGER NOT NULL,
        mode TEXT NOT NULL,
        input_version TEXT NOT NULL,
        trace_id TEXT NOT NULL,
        status TEXT NOT NULL
            CHECK (status IN (
                'RUNNING', 'SUCCEEDED', 'EVIDENCE_GAP', 'TECHNICAL_FAILURE',
                'SCHEMA_FAILURE', 'UNSUPPORTED', 'UNKNOWN_RESULT', 'DISCARDED_STALE'
            )),
        budget_kind TEXT,
        budget_owner TEXT,
        artifact TEXT NOT NULL DEFAULT '{}',
        failure_category TEXT,
        failure_code TEXT,
        detail TEXT,
        request_id TEXT,
        started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        finished_at TIMESTAMPTZ,
        UNIQUE (thread_id, node, attempt)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_understanding_checkpoints_thread "
    "ON understanding_checkpoints (thread_id, node, attempt)",
    """
    CREATE TABLE IF NOT EXISTS understanding_issues (
        thread_id TEXT NOT NULL,
        issue_key TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        issue_id TEXT NOT NULL,
        rule TEXT NOT NULL,
        category TEXT NOT NULL,
        level TEXT NOT NULL,
        blocking BOOLEAN NOT NULL DEFAULT FALSE,
        status TEXT NOT NULL DEFAULT 'OPEN',
        confirmed BOOLEAN NOT NULL DEFAULT FALSE,
        payload TEXT NOT NULL DEFAULT '{}',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (thread_id, issue_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_understanding_issues_thread "
    "ON understanding_issues (thread_id, level)",
    """
    CREATE TABLE IF NOT EXISTS understanding_effects (
        effect_id TEXT PRIMARY KEY,
        thread_id TEXT NOT NULL,
        effect_key TEXT NOT NULL,
        node TEXT NOT NULL,
        kind TEXT NOT NULL,
        status TEXT NOT NULL,
        request_id TEXT,
        may_have_been_billed BOOLEAN NOT NULL DEFAULT FALSE,
        detail TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (thread_id, effect_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_understanding_effects_thread "
    "ON understanding_effects (thread_id, created_at)",
)

DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_understanding_effects_thread",
    "DROP TABLE IF EXISTS understanding_effects",
    "DROP INDEX IF EXISTS ix_understanding_issues_thread",
    "DROP TABLE IF EXISTS understanding_issues",
    "DROP INDEX IF EXISTS ix_understanding_checkpoints_thread",
    "DROP TABLE IF EXISTS understanding_checkpoints",
    "DROP INDEX IF EXISTS ix_understanding_threads_task",
    "DROP TABLE IF EXISTS understanding_threads",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
