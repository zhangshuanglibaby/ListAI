"""listing revision versions, regeneration candidates and events

Revision ID: 0025_listing_revisions
Revises: 0024_listing_generation
Create Date: 2027-01-01

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0025_listing_revisions"
down_revision: Union[str, None] = "0024_listing_generation"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/listing_revisions.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
# - listing_revision_versions：只追加的修订历史，按（范围、刊登、版本）唯一；
#   任何一次编辑或采纳都产生新修订，历史修订没有任何更新或删除路径；
#   approved / listing_approved / approved_for_export 恒为假 —— 编辑不等于批准。
# - listing_revision_candidates：重生成的持久队列行与状态机，记录基准版本、字段、
#   风格、候选差异与越界校验结论；候选不自动生效。
# - listing_revision_events：只追加的编辑与重生成历史，任何一次协调都留痕。
UPGRADE_STATEMENTS = (

    """
    CREATE TABLE IF NOT EXISTS listing_revision_versions (
        revision_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        listing_id TEXT NOT NULL,
        version INTEGER NOT NULL,
        parent_revision_id TEXT,
        parent_version INTEGER,
        source_kind TEXT NOT NULL
            CHECK (source_kind IN ('draft_seed', 'manual_edit', 'adopt_candidate')),
        source_id TEXT NOT NULL,
        fact_revision INTEGER NOT NULL,
        listing_revision INTEGER NOT NULL,
        input_version TEXT,
        fields TEXT NOT NULL DEFAULT '[]',
        field_sources TEXT NOT NULL DEFAULT '{}',
        changed_fields TEXT NOT NULL DEFAULT '[]',
        listing_snapshot TEXT NOT NULL DEFAULT '{}',
        content_digest TEXT NOT NULL,
        approved BOOLEAN NOT NULL DEFAULT FALSE,
        listing_approved BOOLEAN NOT NULL DEFAULT FALSE,
        approved_for_export BOOLEAN NOT NULL DEFAULT FALSE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, listing_id, version)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_listing_revision_versions_product "
    "ON listing_revision_versions (scope_id, product_id, listing_id, version)",
    """
    CREATE TABLE IF NOT EXISTS listing_revision_candidates (
        candidate_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        listing_id TEXT NOT NULL,
        field TEXT NOT NULL
            CHECK (field IN ('title', 'body', 'bullets')),
        style TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'QUEUED'
            CHECK (status IN ('QUEUED', 'CANDIDATE', 'REJECTED', 'FAILED', 'STALE',
                              'ADOPTED', 'DISCARDED')),
        base_revision_id TEXT NOT NULL,
        base_version INTEGER NOT NULL,
        fact_revision INTEGER,
        listing_revision INTEGER,
        input_version TEXT,
        input_digest TEXT,
        candidate_fields TEXT,
        diff TEXT,
        violations TEXT NOT NULL DEFAULT '[]',
        rejected_reason TEXT,
        failure_code TEXT,
        failure_message TEXT,
        adopted_revision_id TEXT,
        requested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        resolved_at TIMESTAMPTZ,
        decided_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_listing_revision_candidates_product "
    "ON listing_revision_candidates (scope_id, product_id, listing_id, status)",
    """
    CREATE TABLE IF NOT EXISTS listing_revision_events (
        event_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        listing_id TEXT,
        revision_id TEXT,
        candidate_id TEXT,
        kind TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '{}',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_listing_revision_events_product "
    "ON listing_revision_events (scope_id, product_id, created_at, event_id)",
)


DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_listing_revision_events_product",
    "DROP TABLE IF EXISTS listing_revision_events",
    "DROP INDEX IF EXISTS ix_listing_revision_candidates_product",
    "DROP TABLE IF EXISTS listing_revision_candidates",
    "DROP INDEX IF EXISTS ix_listing_revision_versions_product",
    "DROP TABLE IF EXISTS listing_revision_versions",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
