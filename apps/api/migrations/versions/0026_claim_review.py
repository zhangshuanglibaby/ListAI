"""claim review records

Revision ID: 0026_claim_review
Revises: 0025_listing_revisions
Create Date: 2027-01-01

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0026_claim_review"
down_revision: Union[str, None] = "0025_listing_revisions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/claim_review.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
# - claim_review_records：只追加的审批记录，一次提交、退回或批准写一行；
#   按（范围、幂等键）唯一，同一批准重放只生效一次；
#   CHECK 约束在库层面钉住「只有 approve 决定能置真 approved / listing_approved」，
#   approved_for_export 在本表恒为假（无图确认与导出属于后续任务）。
UPGRADE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS claim_review_records (
        review_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        listing_id TEXT NOT NULL,
        revision_id TEXT NOT NULL,
        revision_version INTEGER NOT NULL,
        decision TEXT NOT NULL
            CHECK (decision IN ('submit', 'return', 'approve')),
        approved BOOLEAN NOT NULL DEFAULT FALSE,
        listing_approved BOOLEAN NOT NULL DEFAULT FALSE,
        approved_for_export BOOLEAN NOT NULL DEFAULT FALSE,
        reason TEXT,
        actor TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL,
        fact_revision INTEGER NOT NULL,
        listing_revision INTEGER NOT NULL,
        rule_set_version TEXT NOT NULL,
        rule_set_digest TEXT NOT NULL,
        variant_set_digest TEXT NOT NULL,
        price_digest TEXT NOT NULL,
        content_digest TEXT NOT NULL,
        context_digest TEXT NOT NULL,
        checks TEXT NOT NULL DEFAULT '[]',
        findings TEXT NOT NULL DEFAULT '[]',
        warning_reasons TEXT NOT NULL DEFAULT '{}',
        blocking_count INTEGER NOT NULL DEFAULT 0,
        warning_count INTEGER NOT NULL DEFAULT 0,
        advisory_count INTEGER NOT NULL DEFAULT 0,
        score INTEGER NOT NULL DEFAULT 0,
        submitted_score INTEGER,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, idempotency_key),
        CHECK ((decision = 'approve') = approved),
        CHECK ((decision = 'approve') = listing_approved),
        CHECK (approved_for_export = FALSE)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_claim_review_records_product "
    "ON claim_review_records (scope_id, product_id, listing_id, created_at, review_id)",
)


DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_claim_review_records_product",
    "DROP TABLE IF EXISTS claim_review_records",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
