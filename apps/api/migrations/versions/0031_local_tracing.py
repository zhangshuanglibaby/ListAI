"""local tracing (trace single-product execution and model usage)

Revision ID: 0031_local_tracing
Revises: 0030_assistant_proposals
Create Date: 2027-01-01

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0031_local_tracing"
down_revision: Union[str, None] = "0030_assistant_proposals"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/local_tracing.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
#
# 这张表只承载观测，不承载任何业务决定：
# - 追踪台对批次、运行、步骤、模型、审核与恢复只有读调用，不写 tasks / task_events /
#   understanding_* / human_resume_* / review_* / claim_review_records /
#   draft_csv_exports / export_download_records / batch_runs；
# - 同一 span_id 重复写入是幂等的（ON CONFLICT DO NOTHING），重放同一次记录不产生第二条跨度；
# - 记录里不留密钥、原始报价、文件内容、会话与模型隐藏推理；被剔除的键按类别计数后
#   写进 redaction 列；
# - 墙钟耗时不累加并行时长：起止时间各自保存，聚合在应用侧按区间并集计算；
# - 费用按尝试汇总，缺单价或缺用量时 cost.known 为假且金额为空，不填零。
UPGRADE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS local_trace_spans (
        span_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        trace_id TEXT NOT NULL,
        parent_span_id TEXT,
        kind TEXT NOT NULL
            CHECK (kind IN ('batch', 'run', 'step', 'model', 'review', 'resume', 'tool')),
        name TEXT NOT NULL,
        status TEXT NOT NULL
            CHECK (status IN ('RUNNING', 'SUCCEEDED', 'FAILED', 'UNKNOWN',
                              'WAITING_HUMAN', 'CANCELLED')),
        product_id TEXT,
        batch_id TEXT,
        task_id TEXT,
        thread_id TEXT,
        input_generation INTEGER,
        input_version TEXT,
        attempt INTEGER NOT NULL DEFAULT 1 CHECK (attempt >= 1),
        wait_kind TEXT NOT NULL DEFAULT 'processing'
            CHECK (wait_kind IN ('processing', 'queue', 'human_wait')),
        started_at TIMESTAMPTZ NOT NULL,
        ended_at TIMESTAMPTZ,
        duration_ms INTEGER,
        error_code TEXT,
        error_category TEXT,
        retryable BOOLEAN NOT NULL DEFAULT FALSE,
        request_id TEXT,
        model TEXT,
        model_version TEXT,
        template_digest TEXT,
        schema_digest TEXT,
        usage TEXT NOT NULL DEFAULT '{}',
        cost TEXT NOT NULL DEFAULT '{}',
        detail TEXT NOT NULL DEFAULT '{}',
        redaction TEXT NOT NULL DEFAULT '{}',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_local_trace_spans_product "
    "ON local_trace_spans (scope_id, product_id, started_at, span_id)",
    "CREATE INDEX IF NOT EXISTS ix_local_trace_spans_trace "
    "ON local_trace_spans (scope_id, trace_id, started_at, span_id)",
)


DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_local_trace_spans_trace",
    "DROP INDEX IF EXISTS ix_local_trace_spans_product",
    "DROP TABLE IF EXISTS local_trace_spans",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
