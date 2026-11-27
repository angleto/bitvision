"""A session can exist only to enrol the second factor, opened from a mailed link.

Why
---

With ``require_mfa_for_admin`` on, an admin who had not enrolled MFA got
``403 mfa_enrolment_required`` from ``/auth/login`` and nothing else. The
enrolment routes (``/api/mfa/setup``, ``/api/mfa/activate``) need a signed-in
caller, and ``services.sessions.check_session`` refuses every admin
session that never showed a code. So the only way to enrol was a session
the platform would not hand out: a dead end that only an operator could
break, by switching the requirement off for everybody.

``purpose`` names what a session is for. ``login`` is every session so
far. ``mfa_enrolment`` is short (15 minutes, never slid), and the auth
chain admits it only on the routes that enrol the factor, read the
caller, or sign out. Activating MFA ends it and opens a ``login``
session with ``mfa_satisfied``, because a code was just shown.

The password alone does not open it. If it did, whoever had stolen an
unenrolled admin's password could register their own authenticator and
become that admin, where today the password alone opens nothing. A
correct password mails a one-time link (``mfa_enrolment_tokens``, only
the hash stored, 15 minutes) to the account's address, and the link
opens the session: password and mailbox, the same proof the account was
verified with. ``email_deliveries`` gains the ``mfa_enrolment`` purpose
for that mail.

Expand-only and invisible to code that precedes it: the column has a
default, so an old pod keeps inserting ``login`` rows. No two-stage
rollout.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

revision = "0052_session_purpose"
down_revision = "0051_user_sessions"
branch_labels = None
depends_on = None


_OLD_DELIVERY_PURPOSES = (
    "share_invitation",
    "password_reset",
    "email_verification",
    "notification",
    "probe",
)
_NEW_DELIVERY_PURPOSES = (*_OLD_DELIVERY_PURPOSES, "mfa_enrolment")


def _delivery_purpose_check(purposes: tuple[str, ...]) -> str:
    return "purpose IN (" + ",".join(f"'{p}'" for p in purposes) + ")"


def upgrade() -> None:
    op.create_table(
        "mfa_enrolment_tokens",
        sa.Column(
            "id",
            PG_UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "user_subject_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("users.subject_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("token_hash", sa.Text(), nullable=False, unique=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_mfa_enrolment_tokens_user_subject_id", "mfa_enrolment_tokens", ["user_subject_id"]
    )
    op.drop_constraint("ck_email_deliveries_purpose", "email_deliveries", type_="check")
    op.create_check_constraint(
        "ck_email_deliveries_purpose",
        "email_deliveries",
        _delivery_purpose_check(_NEW_DELIVERY_PURPOSES),
    )
    op.add_column(
        "user_sessions",
        sa.Column(
            "purpose",
            sa.String(16),
            nullable=False,
            server_default="login",
        ),
    )
    op.create_check_constraint(
        "ck_user_sessions_purpose",
        "user_sessions",
        "purpose IN ('login','mfa_enrolment')",
    )
    # An enrolment session is never a second factor already shown: the
    # whole point is that it has not been. Stated in the schema so no
    # code path can mint the contradiction.
    op.create_check_constraint(
        "ck_user_sessions_enrolment_not_mfa_satisfied",
        "user_sessions",
        "purpose <> 'mfa_enrolment' OR mfa_satisfied = false",
    )


def downgrade() -> None:
    op.execute("DELETE FROM email_deliveries WHERE purpose = 'mfa_enrolment'")
    op.drop_constraint("ck_email_deliveries_purpose", "email_deliveries", type_="check")
    op.create_check_constraint(
        "ck_email_deliveries_purpose",
        "email_deliveries",
        _delivery_purpose_check(_OLD_DELIVERY_PURPOSES),
    )
    op.drop_index("ix_mfa_enrolment_tokens_user_subject_id", table_name="mfa_enrolment_tokens")
    op.drop_table("mfa_enrolment_tokens")
    op.drop_constraint(
        "ck_user_sessions_enrolment_not_mfa_satisfied", "user_sessions", type_="check"
    )
    op.drop_constraint("ck_user_sessions_purpose", "user_sessions", type_="check")
    op.drop_column("user_sessions", "purpose")
