"""An AI assistant receives identifying data, and its owner says so once.

Why
---

``agent_assistants.deidentify_on_use`` was stored, defaulted to true,
shown in the settings as "de-identify PHI when data is served to the
AI (recommended)", and read by nothing. Every assistant received the
data of the patients granted to it as it is, names and dates of birth
included, while its owner was told otherwise.

The switch goes (``0055``) and the truth is recorded instead: an
assistant is let in only once its owner has confirmed that it receives
identifying data. Assistants created under the switch have no such
confirmation, so they stop being let in until their owner gives it.

This migration is additive and runs before the rollout: a nullable
column the previous code does not know about.

Revision ID: 0054_assistant_identifiable_data
Revises: 0053_mailbox_sets_password
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0054_assistant_identifiable_data"
down_revision = "0053_mailbox_sets_password"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agent_assistants",
        sa.Column("identifiable_data_acknowledged_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("agent_assistants", "identifiable_data_acknowledged_at")
