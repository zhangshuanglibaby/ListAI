"""knowledge embedding indexes and chunk vectors

Revision ID: 0017_knowledge_embeddings
Revises: 0016_knowledge_documents
Create Date: 2026-12-29

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0017_knowledge_embeddings"
down_revision: Union[str, None] = "0016_knowledge_documents"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/knowledge.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
UPGRADE_STATEMENTS = (
    "CREATE EXTENSION IF NOT EXISTS vector",
    """
    CREATE TABLE IF NOT EXISTS knowledge_embedding_indexes (
        index_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        document_id TEXT NOT NULL,
        version_id TEXT NOT NULL,
        model_id TEXT NOT NULL,
        preprocessing_version TEXT NOT NULL,
        content_digest TEXT NOT NULL,
        dimension INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'building'
            CHECK (status IN ('building', 'verified', 'active', 'superseded', 'failed')),
        failure_reason TEXT,
        chunk_count INTEGER NOT NULL DEFAULT 0,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS knowledge_chunk_embeddings (
        index_id TEXT NOT NULL,
        chunk_id TEXT NOT NULL,
        document_id TEXT NOT NULL,
        version_id TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        chunk_index INTEGER NOT NULL,
        embedding vector(1024) NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (index_id, chunk_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_knowledge_embedding_indexes_version "
    "ON knowledge_embedding_indexes (scope_id, version_id, status)",
    "CREATE INDEX IF NOT EXISTS ix_knowledge_chunk_embeddings_index "
    "ON knowledge_chunk_embeddings (index_id, chunk_index)",
)

DOWNGRADE_STATEMENTS = (
    "DROP INDEX IF EXISTS ix_knowledge_chunk_embeddings_index",
    "DROP INDEX IF EXISTS ix_knowledge_embedding_indexes_version",
    "DROP TABLE IF EXISTS knowledge_chunk_embeddings",
    "DROP TABLE IF EXISTS knowledge_embedding_indexes",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
