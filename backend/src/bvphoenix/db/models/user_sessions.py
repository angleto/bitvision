"""One row per login, so a login is something a person can see and revoke.

The session cookie used to be the whole of a login: a bearer credential
with a twelve-hour fuse and no name. That made the fuse the only safety
property, which is why it could not be lengthened without making things
worse.

This table separates the two things that were conflated. The *token* is
still a bearer credential and still rotates; the *session* is a durable
record of "this device is signed in", and it is the session that the
account holder sees in their settings and deletes when they lose a
phone. Every token minted for a login carries its ``sid``, so revoking
the row kills the login rather than one token.

The lifetime is the account holder's choice
(:data:`SESSION_POLICIES`), and an administrator may set it for
somebody else, because on a health-record platform the person who
manages a record is frequently not the person who reads it.

See ``services.sessions`` for the rules that decide whether a session is
still usable; nothing here enforces them, because they depend on the
user row as it is *now* (verification state, admin flag) rather than as
it was at login.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from bvphoenix.db.base import Base

# How long a login lasts, as a closed set. Free-form seconds were
# rejected: the question a person is answering is "should this device
# stay signed in", not "how many seconds", and a closed set is the only
# shape a security-relevant setting can have without an unbounded range
# of values nobody has reasoned about.
SESSION_POLICIES: tuple[str, ...] = ("standard", "extended", "persistent")

# The idle windows. ``persistent`` has none by definition: it is the
# policy that does not lapse from disuse.
POLICY_IDLE_SECONDS: dict[str, int | None] = {
    "standard": 12 * 3600,
    "extended": 30 * 24 * 3600,
    "persistent": None,
}

# Every session carries a hard deadline, including ``persistent``. 400
# days is where browsers clamp cookie lifetime (RFC 6265bis section
# 5.5), so a longer one would be a promise the browser does not keep,
# and "no deadline at all" is a state that should not be storable.
SESSION_HARD_MAX_SECONDS: int = 400 * 24 * 3600

# What a session is for. ``login`` is an ordinary sign-in. ``mfa_enrolment``
# is what an admin who has not enrolled the second factor gets after a
# correct password while ``require_mfa_for_admin`` is on: the auth chain
# admits it only on the routes that enrol the factor, read the caller and
# sign out (``auth.deps.require_user_or_enrolment``), and activating the
# factor replaces it with a ``login`` session. Without it that admin had
# no way in at all (migration 0052).
SESSION_PURPOSES: tuple[str, ...] = ("login", "mfa_enrolment")

# Long enough to scan a QR code and type one code, short enough that a
# password alone buys nothing durable. Never slid.
ENROLMENT_SESSION_SECONDS: int = 15 * 60


class UserSession(Base):
    """A login. See the module docstring."""

    __tablename__ = "user_sessions"

    # The ``sid`` claim of every token minted for this login. Not the
    # ``jti``: that names one token, rotates on renewal, and is what
    # ``revoked_tokens`` keys on.
    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    user_subject_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.subject_id", ondelete="CASCADE"),
        nullable=False,
    )

    # The policy in force when this login happened, so the UI can report
    # what this session was granted rather than what the account setting
    # says today.
    policy: Mapped[str] = mapped_column(String(16), nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # NULL only for ``persistent``: the session does not lapse from
    # disuse. Pushed forward as the session is used.
    idle_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    hard_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    # Whether this login passed the second factor. Read per request
    # against the current user row, so promoting somebody to admin does
    # not retroactively bless a session that never showed a TOTP code.
    mfa_satisfied: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )

    # Enough to tell a phone from a laptop in a list, and nothing more.
    # No IP address: that is a location trail with its own retention
    # question, and it is not needed to answer "which of these is the
    # device I lost".
    user_agent: Mapped[str | None] = mapped_column(String(255))

    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_reason: Mapped[str | None] = mapped_column(String(64))

    purpose: Mapped[str] = mapped_column(String(16), nullable=False, server_default="login")

    __table_args__ = (
        CheckConstraint(
            "policy IN (" + ",".join(f"'{p}'" for p in SESSION_POLICIES) + ")",
            name="ck_user_sessions_policy",
        ),
        CheckConstraint(
            "(policy = 'persistent') = (idle_expires_at IS NULL)",
            name="ck_user_sessions_idle_matches_policy",
        ),
        CheckConstraint(
            "purpose IN (" + ",".join(f"'{p}'" for p in SESSION_PURPOSES) + ")",
            name="ck_user_sessions_purpose",
        ),
        CheckConstraint(
            "purpose <> 'mfa_enrolment' OR mfa_satisfied = false",
            name="ck_user_sessions_enrolment_not_mfa_satisfied",
        ),
        Index(
            "ix_user_sessions_owner_live",
            "user_subject_id",
            "created_at",
            postgresql_where=text("revoked_at IS NULL"),
        ),
        Index("ix_user_sessions_hard_expires_at", "hard_expires_at"),
    )


__all__ = [
    "ENROLMENT_SESSION_SECONDS",
    "POLICY_IDLE_SECONDS",
    "SESSION_HARD_MAX_SECONDS",
    "SESSION_POLICIES",
    "SESSION_PURPOSES",
    "UserSession",
]
