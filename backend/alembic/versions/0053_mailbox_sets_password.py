"""The person who proves a mailbox is the person who chooses its password.

Why
---

Registration, and the claim of a share link, used to take a password
from whoever filled in the form, for any address, and then mail that
address a "confirm your address" link. Clicking it verified the account
with the password it already had, chosen by somebody else: a
pre-account hijack. From then on every invitation and delegation
addressed to that mailbox went to an account its owner did not control.

Now neither form takes a password. The account is created without one,
and the mailed link sets it: verifying the address and choosing the
password are one act, done by whoever reads the mail.

Two schema changes follow:

* ``email_deliveries`` gains ``account_exists``, the mail a registration
  sends when the address already has a verified account. Registration
  answers the same way for every address, so what differs has to travel
  to the mailbox instead of to the caller.
* ``share_links`` gains ``claim_pending_subject_id`` and
  ``claim_pending_at``. Claiming a link no longer converts it on the
  spot: it creates the account and mails the link, and the guest access
  stays until the mailbox is proved. The pending claim is what the proof
  then completes (``services.invitations``), from the verification click
  or from a password reset alike. One pending claim per link: the first
  wins while it is younger than a verification link; after that the link
  is free again.

Expand-only. An old pod never reads the new columns, and does not insert
the new purpose.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

revision = "0053_mailbox_sets_password"
down_revision = "0052_session_purpose"
branch_labels = None
depends_on = None


_OLD_DELIVERY_PURPOSES = (
    "share_invitation",
    "password_reset",
    "email_verification",
    "notification",
    "probe",
    "mfa_enrolment",
)
_NEW_DELIVERY_PURPOSES = (*_OLD_DELIVERY_PURPOSES, "account_exists")


def _delivery_purpose_check(purposes: tuple[str, ...]) -> str:
    return "purpose IN (" + ",".join(f"'{p}'" for p in purposes) + ")"


def upgrade() -> None:
    op.drop_constraint("ck_email_deliveries_purpose", "email_deliveries", type_="check")
    op.create_check_constraint(
        "ck_email_deliveries_purpose",
        "email_deliveries",
        _delivery_purpose_check(_NEW_DELIVERY_PURPOSES),
    )
    op.add_column(
        "share_links",
        sa.Column(
            "claim_pending_subject_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("subjects.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "share_links",
        sa.Column("claim_pending_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_check_constraint(
        "ck_share_links_claim_pending_pair",
        "share_links",
        "(claim_pending_subject_id IS NULL) = (claim_pending_at IS NULL)",
    )
    op.create_index(
        "ix_share_links_claim_pending_subject_id",
        "share_links",
        ["claim_pending_subject_id"],
        postgresql_where=sa.text("claim_pending_subject_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_share_links_claim_pending_subject_id", table_name="share_links")
    op.drop_constraint("ck_share_links_claim_pending_pair", "share_links", type_="check")
    op.drop_column("share_links", "claim_pending_at")
    op.drop_column("share_links", "claim_pending_subject_id")
    op.execute("DELETE FROM email_deliveries WHERE purpose = 'account_exists'")
    op.drop_constraint("ck_email_deliveries_purpose", "email_deliveries", type_="check")
    op.create_check_constraint(
        "ck_email_deliveries_purpose",
        "email_deliveries",
        _delivery_purpose_check(_OLD_DELIVERY_PURPOSES),
    )
