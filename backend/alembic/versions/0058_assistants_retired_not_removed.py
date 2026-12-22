"""An AI assistant is retired, not removed, so its history stays attributed.

Deleting an assistant answered 500 in production (2026-12-22): the row
removal set ``provenance_events.agent_assistant_id`` to NULL through its
``ON DELETE SET NULL`` key, and ``ck_provenance_events_agent_identified``
refuses an agent's event that names neither a token nor an assistant.
The key and the check contradicted each other; the check states the
invariant that matters (who acted on a health record stays known).

* ``agent_assistants.deleted_at``: deletion now stamps it, revokes the
  credentials and unshares the patients, and keeps the row.
* ``fk_provenance_events_agent_assistant`` becomes ``ON DELETE RESTRICT``,
  so removing a row an event names fails on the key that says why,
  rather than on a check two hops away.

Compatible with the code before it: that code never reads
``deleted_at``, and its DELETE failed already. The downgrade drops the
column (retired assistants become merely revoked, which they also are)
and restores ``SET NULL``.

Revision ID: 0058_assistants_retired_not_removed
Revises: 0057_oauth_authorization_server
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0058_assistants_retired_not_removed"
down_revision = "0057_oauth_authorization_server"
branch_labels = None
depends_on = None

_FK = "fk_provenance_events_agent_assistant"


def upgrade() -> None:
    op.add_column(
        "agent_assistants",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.drop_constraint(_FK, "provenance_events", type_="foreignkey")
    op.create_foreign_key(
        _FK,
        "provenance_events",
        "agent_assistants",
        ["agent_assistant_id"],
        ["id"],
        ondelete="RESTRICT",
    )


def downgrade() -> None:
    op.drop_constraint(_FK, "provenance_events", type_="foreignkey")
    op.create_foreign_key(
        _FK,
        "provenance_events",
        "agent_assistants",
        ["agent_assistant_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.drop_column("agent_assistants", "deleted_at")
