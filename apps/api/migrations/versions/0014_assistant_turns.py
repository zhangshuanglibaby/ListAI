"""assistant turns

Revision ID: 0014_assistant_turns
Revises: 0013_attribute_drafts
Create Date: 2026-12-29

"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0014_assistant_turns"
down_revision: Union[str, None] = "0013_attribute_drafts"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 与 app/assistant.py 的按需补建语句保持一致；使用 IF NOT EXISTS，
# 保证应用先于迁移创建表后，迁移仍可重复执行。
UPGRADE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS assistant_turns (
        turn_id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        trace_id TEXT NOT NULL,
        question TEXT NOT NULL,
        context_json TEXT NOT NULL,
        mode TEXT NOT NULL CHECK (mode IN ('replay', 'live')),
        role TEXT NOT NULL,
        sample_id TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN (
            'queued', 'running', 'completed', 'failed', 'stopped'
        )),
        stop_reason TEXT NOT NULL,
        answer_text TEXT NOT NULL,
        cards_json TEXT NOT NULL,
        tool_calls_json TEXT NOT NULL,
        trace_json TEXT NOT NULL,
        tool_call_count INTEGER NOT NULL DEFAULT 0,
        model_call_count INTEGER NOT NULL DEFAULT 0,
        elapsed_ms INTEGER NOT NULL DEFAULT 0,
        cost_state TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_assistant_turns_scope_created "
    "ON assistant_turns (scope_id, created_at, turn_id)",
    """
    CREATE TABLE IF NOT EXISTS assistant_turn_events (
        id BIGSERIAL PRIMARY KEY,
        turn_id TEXT NOT NULL,
        seq INTEGER NOT NULL,
        event_type TEXT NOT NULL CHECK (event_type IN (
            'answer_delta', 'card_ready', 'completed', 'failed'
        )),
        revision INTEGER NOT NULL,
        trace_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (turn_id, seq)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_assistant_turn_events_turn "
    "ON assistant_turn_events (turn_id, seq)",
    """
    CREATE TABLE IF NOT EXISTS idempotency_records (
        id BIGSERIAL PRIMARY KEY,
        namespace TEXT NOT NULL,
        idem_key TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL,
        status_code INTEGER NOT NULL,
        response_body TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (namespace, idem_key)
    )
    """,
)

DOWNGRADE_STATEMENTS = (
    "DROP TABLE IF EXISTS assistant_turn_events",
    "DROP INDEX IF EXISTS ix_assistant_turns_scope_created",
    "DROP TABLE IF EXISTS assistant_turns",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
