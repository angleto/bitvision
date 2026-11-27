"""Logins become objects a person can see and revoke, with a lifetime they choose.

Why
---

The session cookie lasted twelve hours and nothing else, so the
installed app asked for the password once a day. Raising that number is
the obvious move and the wrong one: a longer bearer credential with no
way to see it, name it or kill it is strictly worse than a short one.

What makes a long session defensible is not its length, it is that the
login is a row somebody can look at and delete. This table is that row.
The session then has a lifetime the account holder chooses, and an
administrator can set it for somebody else, because on this platform the
person managing a health record is often not the person who reads it.

Shape
-----

* ``id`` — the ``sid`` claim on every token minted for this login.
  Deliberately not the ``jti``: ``jti`` names one token and rotates as
  the cookie is renewed, and ``revoked_tokens`` (ADR 0016) keys on it,
  while the thing the user points at in a device list must be stable.
* ``policy`` — the policy in force when the login happened, kept so the
  UI can say what this session was granted rather than what the account
  setting says today.
* ``idle_expires_at`` — NULL means the session does not lapse from
  disuse. Pushed forward as the session is used.
* ``hard_expires_at`` — NOT NULL, always. A session with no deadline at
  all should not be representable, so ``persistent`` gets a far one
  rather than none. 400 days is the natural ceiling: it is where
  browsers clamp cookie lifetime (RFC 6265bis §5.5), so a longer number
  would be a promise the browser does not keep.
* ``mfa_satisfied`` — whether this login passed the second factor. An
  admin session that never did must not be long-lived just because the
  account was promoted afterwards; the gate is evaluated per request
  against the freshly read user row, not stamped once at mint.
* ``user_agent`` — the only thing stored to help somebody tell their
  phone from their laptop in the list. No IP address: an IP is a
  location trail with its own retention question, and it is not needed
  to answer "which of these is the device I lost".

``users.session_policy`` carries the account setting. It defaults to
``extended`` rather than ``standard`` because the twelve-hour default is
the defect being fixed, not a baseline to preserve.

Rollout
-------

Additive, and old code neither reads nor writes any of it. Tokens
already in the wild carry no ``sid``; the session gate treats a missing
``sid`` as a pre-migration token and lets it live out its remaining
hours rather than logging everybody out at deploy time. That grace is
bounded by those tokens' own ``exp``, and it is the reason ``sid`` is
NOT added to the pinned require-list in ``auth/tokens.decode_token``:
doing that in the same release would invalidate every outstanding
session. It is a second, later change, and it is written down in the
ADR so it is not forgotten.

Revision ID: 0051_user_sessions
Revises: 0050_version_patient_contacts
Create Date: 2026-09-04
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

revision = "0051_user_sessions"
down_revision = "0050_version_patient_contacts"
branch_labels = None
depends_on = None

SESSION_POLICIES = ("standard", "extended", "persistent")


def upgrade() -> None:
    op.create_table(
        "user_sessions",
        sa.Column("id", PG_UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_subject_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("users.subject_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("policy", sa.String(16), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "last_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("idle_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("hard_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("mfa_satisfied", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("user_agent", sa.String(255), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_reason", sa.String(64), nullable=True),
        sa.CheckConstraint(
            "policy IN (" + ",".join(f"'{p}'" for p in SESSION_POLICIES) + ")",
            name="ck_user_sessions_policy",
        ),
        # A persistent session is the one that never lapses from disuse;
        # every other policy must carry an idle deadline. Writing it as a
        # constraint means a future caller cannot produce a session that
        # is quietly immortal by leaving a column NULL.
        sa.CheckConstraint(
            "(policy = 'persistent') = (idle_expires_at IS NULL)",
            name="ck_user_sessions_idle_matches_policy",
        ),
    )
    # The listing query: a person's live sessions, newest first.
    op.create_index(
        "ix_user_sessions_owner_live",
        "user_sessions",
        ["user_subject_id", "created_at"],
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    # The cleanup sweep.
    op.create_index("ix_user_sessions_hard_expires_at", "user_sessions", ["hard_expires_at"])

    op.add_column(
        "users",
        sa.Column(
            "session_policy",
            sa.String(16),
            nullable=False,
            server_default=sa.text("'extended'"),
        ),
    )
    op.create_check_constraint(
        "ck_users_session_policy",
        "users",
        "session_policy IN (" + ",".join(f"'{p}'" for p in SESSION_POLICIES) + ")",
    )
    # Who chose the policy. NULL means the account holder did. Kept on
    # the user rather than stamped on each session because it is a
    # property of the setting, and because somebody needs to be able to
    # see that a third party lengthened access to their own record.
    op.add_column(
        "users",
        sa.Column(
            "session_policy_set_by_admin_subject_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("subjects.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("users", "session_policy_set_by_admin_subject_id")
    op.drop_constraint("ck_users_session_policy", "users", type_="check")
    op.drop_column("users", "session_policy")
    op.drop_index("ix_user_sessions_hard_expires_at", table_name="user_sessions")
    op.drop_index("ix_user_sessions_owner_live", table_name="user_sessions")
    op.drop_table("user_sessions")
