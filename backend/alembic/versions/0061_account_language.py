"""An account remembers the language its owner reads.

The mail that confirms an address, the one that says an account already
exists and the password reset were in English for everybody, Italian readers
of an Italian page included. The reader's language is in the request that
starts them, but a mail is also retried from the delivery ledger and resent by
an administrator, where the only request is somebody else's or none at all.
So it belongs to the account.

Existing accounts get ``it``, the fallback the mails already used for an
unknown language, until their owner signs in again.

Revision ID: 0061_account_language
Revises: 0060_folders_without_a_parent
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0061_account_language"
down_revision = "0060_folders_without_a_parent"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("locale", sa.String(8), nullable=False, server_default="it"))
    op.create_check_constraint("ck_users_locale", "users", "locale IN ('it', 'en')")


def downgrade() -> None:
    op.drop_constraint("ck_users_locale", "users", type_="check")
    op.drop_column("users", "locale")
