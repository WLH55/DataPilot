"""Add pending_ask to agent_sessions and judge_review to agent_turns (Spec D)."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add nullable JSONB columns for HITL pause state and Self-Judge review."""
    op.add_column(
        "agent_sessions",
        sa.Column(
            "pending_ask",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )
    op.add_column(
        "agent_turns",
        sa.Column(
            "judge_review",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )


def downgrade() -> None:
    """Drop judge_review from agent_turns and pending_ask from agent_sessions."""
    op.drop_column("agent_turns", "judge_review")
    op.drop_column("agent_sessions", "pending_ask")
