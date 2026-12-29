"""knowledge documents, versions and chunks

Revision ID: 0016_knowledge_documents
Revises: 0015_listings
Create Date: 2026-12-29

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0016_knowledge_documents"
down_revision: Union[str, None] = "0015_listings"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/knowledge.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
UPGRADE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS knowledge_documents (
        document_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        title TEXT NOT NULL,
        source_type TEXT NOT NULL
            CHECK (source_type IN ('platform_snapshot', 'enterprise_spec', 'domain_terms')),
        language TEXT NOT NULL,
        platform TEXT,
        market TEXT,
        category TEXT,
        access_scope TEXT NOT NULL,
        effective_from TEXT,
        source_url TEXT,
        active_version_id TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS knowledge_document_versions (
        version_id TEXT PRIMARY KEY,
        document_id TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        version_number INTEGER NOT NULL DEFAULT 1,
        version_label TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'review_ready'
            CHECK (status IN ('review_ready', 'active', 'failed', 'superseded')),
        content_digest TEXT NOT NULL,
        failure_reason TEXT,
        asset_id TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (document_id, version_number)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS knowledge_document_chunks (
        chunk_id TEXT PRIMARY KEY,
        document_id TEXT NOT NULL,
        version_id TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        chunk_index INTEGER NOT NULL,
        parent_section TEXT NOT NULL,
        content TEXT NOT NULL,
        language TEXT NOT NULL,
        source_type TEXT NOT NULL,
        source_url TEXT,
        rule_number TEXT,
        term TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (version_id, chunk_index)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_knowledge_documents_scope_created "
    "ON knowledge_documents (scope_id, created_at, document_id)",
    "CREATE INDEX IF NOT EXISTS ix_knowledge_document_versions_document "
    "ON knowledge_document_versions (document_id, version_number)",
    "CREATE INDEX IF NOT EXISTS ix_knowledge_document_chunks_version "
    "ON knowledge_document_chunks (version_id, chunk_index)",
)

DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_knowledge_document_chunks_version",
    "DROP INDEX IF EXISTS ix_knowledge_document_versions_document",
    "DROP INDEX IF EXISTS ix_knowledge_documents_scope_created",
    "DROP TABLE IF EXISTS knowledge_document_chunks",
    "DROP TABLE IF EXISTS knowledge_document_versions",
    "DROP TABLE IF EXISTS knowledge_documents",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
