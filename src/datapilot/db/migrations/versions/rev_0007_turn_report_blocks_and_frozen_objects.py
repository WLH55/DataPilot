"""Add report_blocks and frozen_objects JSONB columns to agent_turns (Spec C)."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add report_blocks and frozen_objects columns plus partial report lookup index."""
    op.add_column(
        "agent_turns",
        sa.Column(
            "report_blocks",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )
    op.add_column(
        "agent_turns",
        sa.Column(
            "frozen_objects",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_agent_turns_reports_session_created",
        "agent_turns",
        ["session_id", "created_at"],
        postgresql_where=sa.text("jsonb_array_length(report_blocks) > 0"),
    )


def downgrade() -> None:
    """Drop partial report lookup index and report_blocks/frozen_objects columns."""
    op.drop_index("ix_agent_turns_reports_session_created", table_name="agent_turns")
    op.drop_column("agent_turns", "frozen_objects")
    op.drop_column("agent_turns", "report_blocks")
