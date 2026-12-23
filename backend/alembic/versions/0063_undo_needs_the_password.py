"""Undoing a change of address takes the password of that moment too.

The link in the old mailbox was enough, so whoever had stolen that mailbox
could take the account back from an owner who had moved it away. The hash is
the one the account already had when it moved, kept for the undo window and
deleted with the row (``services.email_change.purge_finished``).
``frozen_at`` records that the holder of the link stopped the account without
knowing the password, which can be done once per change.

A change confirmed before this migration has no hash: its link can stop the
account and no longer give it back.

Revision ID: 0063_undo_needs_the_password
Revises: 0062_email_change
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0063_undo_needs_the_password"
down_revision = "0062_email_change"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("email_changes", sa.Column("old_password_hash", sa.Text))
    op.add_column("email_changes", sa.Column("frozen_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("email_changes", "frozen_at")
    op.drop_column("email_changes", "old_password_hash")
