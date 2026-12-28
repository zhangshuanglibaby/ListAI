"""bootstrap schema

Revision ID: 0001_bootstrap
Revises:
Create Date: 2026-12-28

"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0001_bootstrap"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.create_table(
        "app_metadata",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("meta_key", sa.String(length=100), nullable=False),
        sa.Column("meta_value", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.UniqueConstraint("meta_key", name="uq_app_metadata_meta_key"),
    )


def downgrade() -> None:
    op.drop_table("app_metadata")
