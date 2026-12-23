"""An account can move to another mailbox.

Nothing let a person change the address of their account, so losing a mailbox
meant losing the account at the next forgotten password: every recovery goes
through that mailbox. One row per request, with the link that proves the new
mailbox and, once it is confirmed, the one that lets the old mailbox undo it.
Only the SHA-256 of either token is stored.

Also admits the mails of this flow, and the notice that an administrator took
a second factor off, to the delivery ledger.

Revision ID: 0062_email_change
Revises: 0061_account_language
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0062_email_change"
down_revision = "0061_account_language"
branch_labels = None
depends_on = None

_OLD_DELIVERY_PURPOSES = (
    "share_invitation",
    "password_reset",
    "email_verification",
    "notification",
    "probe",
    "mfa_enrolment",
    "account_exists",
)
_ADDED = ("email_change", "email_changed", "mfa_removed")


def _purpose_check(purposes: tuple[str, ...]) -> str:
    return "purpose IN (" + ",".join(f"'{p}'" for p in purposes) + ")"


def _replace_purposes(purposes: tuple[str, ...]) -> None:
    op.drop_constraint("ck_email_deliveries_purpose", "email_deliveries", type_="check")
    op.create_check_constraint(
        "ck_email_deliveries_purpose", "email_deliveries", _purpose_check(purposes)
    )


def upgrade() -> None:
    when = sa.DateTime(timezone=True)
    op.create_table(
        "email_changes",
        sa.Column(
            "id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")
        ),
        sa.Column(
            "user_subject_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.subject_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "requested_by_subject_id",
            UUID(as_uuid=True),
            sa.ForeignKey("subjects.id", ondelete="SET NULL"),
        ),
        sa.Column("old_email", sa.String(320), nullable=False),
        sa.Column("new_email", sa.String(320), nullable=False),
        sa.Column("token_hash", sa.Text, nullable=False, unique=True),
        sa.Column("expires_at", when, nullable=False),
        sa.Column("cancelled_at", when),
        sa.Column("confirmed_at", when),
        sa.Column("undo_token_hash", sa.Text, unique=True),
        sa.Column("undo_until", when),
        sa.Column("undone_at", when),
        sa.Column("created_at", when, nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_email_changes_user_subject_id", "email_changes", ["user_subject_id"])
    _replace_purposes(_OLD_DELIVERY_PURPOSES + _ADDED)


def downgrade() -> None:
    op.execute(
        "DELETE FROM email_deliveries"
        " WHERE purpose IN ('email_change', 'email_changed', 'mfa_removed')"
    )
    _replace_purposes(_OLD_DELIVERY_PURPOSES)
    op.drop_table("email_changes")
