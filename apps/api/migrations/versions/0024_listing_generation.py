"""listing generation drafts, citations, impacts and events

Revision ID: 0024_listing_generation
Revises: 0023_human_resume
Create Date: 2027-01-01

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0024_listing_generation"
down_revision: Union[str, None] = "0023_human_resume"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/listing_generation.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
# - listing_generation_drafts：待核验候选版本，按（范围、刊登、版本）唯一；
#   approved / listing_approved / approved_for_export 恒为假 —— 生成不等于获批；
#   越界引用或残缺结构的结果以 REJECTED 落库且 usable 为假，不作为可用结果。
# - listing_generation_citations：逐条句子的引用，记录事实修订与适用范围，
#   供「引用属于当前修订」的核对。
# - listing_generation_impacts：事实依赖变动时标出受影响刊登与字段，
#   按（范围、草稿、事实、来源种类、来源标识）唯一，重复标记不产生第二条。
# - listing_generation_events：只追加的生成历史，任何一次协调都留痕。
UPGRADE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS listing_generation_drafts (
        draft_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        listing_id TEXT NOT NULL,
        version INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'CANDIDATE'
            CHECK (status IN ('CANDIDATE', 'NEEDS_UPDATE', 'SUPERSEDED', 'REJECTED')),
        usable BOOLEAN NOT NULL DEFAULT FALSE,
        approved BOOLEAN NOT NULL DEFAULT FALSE,
        listing_approved BOOLEAN NOT NULL DEFAULT FALSE,
        approved_for_export BOOLEAN NOT NULL DEFAULT FALSE,
        mode TEXT NOT NULL DEFAULT 'replay',
        market TEXT NOT NULL DEFAULT 'US',
        language TEXT NOT NULL DEFAULT 'en',
        style TEXT NOT NULL DEFAULT 'neutral',
        prompt_template_version TEXT NOT NULL,
        output_contract_version TEXT NOT NULL,
        attribute_template_version TEXT NOT NULL,
        input_version TEXT,
        fact_revision INTEGER NOT NULL,
        listing_revision INTEGER NOT NULL,
        input_digest TEXT NOT NULL,
        generation_input TEXT NOT NULL DEFAULT '{}',
        content TEXT NOT NULL DEFAULT '{}',
        violations TEXT NOT NULL DEFAULT '[]',
        rejected_reason TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, listing_id, version)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_listing_generation_drafts_product "
    "ON listing_generation_drafts (scope_id, product_id, listing_id, version)",
    """
    CREATE TABLE IF NOT EXISTS listing_generation_citations (
        citation_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        listing_id TEXT NOT NULL,
        draft_id TEXT NOT NULL,
        field TEXT NOT NULL,
        position INTEGER NOT NULL,
        statement TEXT NOT NULL,
        applies_to_kind TEXT NOT NULL DEFAULT 'product'
            CHECK (applies_to_kind IN ('product', 'sku')),
        applies_to_sku_ids TEXT NOT NULL DEFAULT '[]',
        fact_id TEXT NOT NULL,
        fact_revision INTEGER NOT NULL,
        attribute TEXT NOT NULL,
        caliber TEXT NOT NULL,
        scope TEXT NOT NULL,
        scope_key TEXT NOT NULL,
        applicable_sku_ids TEXT NOT NULL DEFAULT '[]',
        value TEXT NOT NULL,
        unit TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_listing_generation_citations_draft "
    "ON listing_generation_citations (scope_id, draft_id, fact_id)",
    """
    CREATE TABLE IF NOT EXISTS listing_generation_impacts (
        impact_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        listing_id TEXT NOT NULL,
        draft_id TEXT NOT NULL,
        field TEXT NOT NULL,
        fact_id TEXT NOT NULL,
        fact_revision INTEGER NOT NULL,
        attribute TEXT NOT NULL,
        caliber TEXT NOT NULL,
        scope_key TEXT NOT NULL,
        source_kind TEXT NOT NULL,
        source_id TEXT NOT NULL,
        reason TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'PENDING'
            CHECK (status IN ('PENDING', 'CLEARED')),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, draft_id, fact_id, source_kind, source_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_listing_generation_impacts_product "
    "ON listing_generation_impacts (scope_id, product_id, listing_id, status)",
    """
    CREATE TABLE IF NOT EXISTS listing_generation_events (
        event_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        listing_id TEXT,
        draft_id TEXT,
        kind TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '{}',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_listing_generation_events_product "
    "ON listing_generation_events (scope_id, product_id, created_at, event_id)",
)


DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_listing_generation_events_product",
    "DROP TABLE IF EXISTS listing_generation_events",
    "DROP INDEX IF EXISTS ix_listing_generation_impacts_product",
    "DROP TABLE IF EXISTS listing_generation_impacts",
    "DROP INDEX IF EXISTS ix_listing_generation_citations_draft",
    "DROP TABLE IF EXISTS listing_generation_citations",
    "DROP INDEX IF EXISTS ix_listing_generation_drafts_product",
    "DROP TABLE IF EXISTS listing_generation_drafts",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
