"""evidence review profiles, decisions, facts, issue states, intents and observations

Revision ID: 0022_evidence_review
Revises: 0021_understanding_workflow
Create Date: 2027-01-01

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0022_evidence_review"
down_revision: Union[str, None] = "0021_understanding_workflow"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/evidence_review.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
# - review_profiles：档案修订号与档案状态，修订号用于乐观并发；
# - review_decisions：审核记录，按（范围、decision_key）唯一，保证同一决定只生效一次；
# - review_facts：事实修订，只有人工采纳与修正会写入 confirmed=true；
# - review_issue_states：问题状态，按（范围、商品、issue_key、occurrence）唯一，
#   相同问题复发时新开一次出现，历史出现全部保留；
# - review_resume_intents：待恢复意图，按（范围、决定、任务）唯一；
# - review_observations：再次导入的新证据，只追加，不覆盖已确认取值。
UPGRADE_STATEMENTS = (

    """
    CREATE TABLE IF NOT EXISTS review_profiles (
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 0,
        profile_status TEXT NOT NULL DEFAULT 'DRAFT'
            CHECK (profile_status IN ('DRAFT', 'INCOMPLETE', 'NEEDS_REVIEW', 'READY')),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (scope_id, product_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS review_decisions (
        decision_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        thread_id TEXT NOT NULL,
        issue_key TEXT NOT NULL,
        decision_key TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL,
        decision TEXT NOT NULL,
        candidate_id TEXT,
        corrected_value TEXT,
        corrected_unit TEXT,
        corrected_caliber TEXT,
        corrected_scope TEXT,
        applicable_sku_ids TEXT NOT NULL DEFAULT '[]',
        reason TEXT NOT NULL,
        evidence TEXT NOT NULL DEFAULT '[]',
        expected_revision INTEGER NOT NULL,
        result_revision INTEGER NOT NULL,
        issue_status TEXT NOT NULL,
        occurrence INTEGER NOT NULL,
        fact_id TEXT,
        actor TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, decision_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_review_decisions_product "
    "ON review_decisions (scope_id, product_id, created_at)",
    """
    CREATE TABLE IF NOT EXISTS review_facts (
        fact_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        revision INTEGER NOT NULL,
        field_code TEXT,
        attribute TEXT NOT NULL,
        caliber TEXT NOT NULL,
        scope TEXT NOT NULL,
        scope_key TEXT NOT NULL,
        applicable_sku_ids TEXT NOT NULL DEFAULT '[]',
        value TEXT NOT NULL,
        unit TEXT,
        status TEXT NOT NULL DEFAULT 'CONFIRMED'
            CHECK (status IN ('CONFIRMED', 'PENDING_REVIEW')),
        confirmed BOOLEAN NOT NULL DEFAULT FALSE,
        needs_recheck BOOLEAN NOT NULL DEFAULT FALSE,
        decision_id TEXT,
        evidence TEXT NOT NULL DEFAULT '[]',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, product_id, revision, attribute, caliber, scope_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_review_facts_product "
    "ON review_facts (scope_id, product_id, attribute, caliber, scope_key)",
    """
    CREATE TABLE IF NOT EXISTS review_issue_states (
        state_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        issue_key TEXT NOT NULL,
        occurrence INTEGER NOT NULL,
        thread_id TEXT NOT NULL,
        rule TEXT NOT NULL,
        category TEXT NOT NULL,
        level TEXT NOT NULL,
        blocking BOOLEAN NOT NULL DEFAULT FALSE,
        code TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'OPEN'
            CHECK (status IN ('OPEN', 'WAITING', 'RECHECK_REQUIRED', 'RESOLVED', 'DISMISSED')),
        reason TEXT,
        decision_id TEXT,
        payload TEXT NOT NULL DEFAULT '{}',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, product_id, issue_key, occurrence)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_review_issue_states_scope "
    "ON review_issue_states (scope_id, status, level, product_id, issue_key)",
    """
    CREATE TABLE IF NOT EXISTS review_resume_intents (
        intent_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        thread_id TEXT NOT NULL,
        decision_id TEXT NOT NULL,
        status TEXT NOT NULL
            CHECK (status IN ('PENDING', 'BLOCKED')),
        reason TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, decision_id, task_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_review_resume_intents_product "
    "ON review_resume_intents (scope_id, product_id, status)",
    """
    CREATE TABLE IF NOT EXISTS review_observations (
        observation_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        thread_id TEXT,
        attribute_code TEXT NOT NULL,
        field_code TEXT,
        caliber TEXT NOT NULL,
        scope TEXT NOT NULL,
        scope_key TEXT NOT NULL,
        applicable_sku_ids TEXT NOT NULL DEFAULT '[]',
        value TEXT NOT NULL,
        unit TEXT,
        status TEXT NOT NULL DEFAULT 'pending_review',
        conflicts_with TEXT,
        asset_id TEXT,
        locator TEXT,
        source TEXT NOT NULL DEFAULT 'reimport',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_review_observations_product "
    "ON review_observations (scope_id, product_id, status, created_at)",
)


DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_review_observations_product",
    "DROP TABLE IF EXISTS review_observations",
    "DROP INDEX IF EXISTS ix_review_resume_intents_product",
    "DROP TABLE IF EXISTS review_resume_intents",
    "DROP INDEX IF EXISTS ix_review_issue_states_scope",
    "DROP TABLE IF EXISTS review_issue_states",
    "DROP INDEX IF EXISTS ix_review_facts_product",
    "DROP TABLE IF EXISTS review_facts",
    "DROP INDEX IF EXISTS ix_review_decisions_product",
    "DROP TABLE IF EXISTS review_decisions",
    "DROP TABLE IF EXISTS review_profiles",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
