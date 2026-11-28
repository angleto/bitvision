"""Drop ``agent_assistants.deidentify_on_use``, which nothing read.

See ``0054_assistant_identifiable_data`` for why. This one runs AFTER
the rollout: the code before it maps the column and selects it on
every assistant lookup, so dropping it while an old pod still serves
would fail every request that authenticates an assistant.

Rolling the code back past 0054 after this has run needs this
migration downgraded first, for the same reason: the older code selects
the column on every assistant lookup.

The downgrade restores the column with its old default. It does not
restore the values, which never decided anything.

Revision ID: 0055_drop_deidentify_on_use
Revises: 0054_assistant_identifiable_data
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0055_drop_deidentify_on_use"
down_revision = "0054_assistant_identifiable_data"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_column("agent_assistants", "deidentify_on_use")


def downgrade() -> None:
    op.add_column(
        "agent_assistants",
        sa.Column(
            "deidentify_on_use",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
