"""Whether a login is still usable, and for how much longer.

The rules live here rather than on the model because they are not
properties of the row. Whether a session may still be used depends on
the *current* user: whether the address has been verified since, whether
the account was promoted to admin since, whether it was deactivated
since. A rule stamped at login time would freeze all three, which is
precisely the ambient authority a long-lived session is accused of.

Three policies, and the differences that matter:

``standard``    12 hours, the behaviour before this existed. The fallback
                for anything the platform will not extend.
``extended``    30 days, pushed forward as the session is used. The
                default, because asking for a password once a day is the
                defect this replaces.
``persistent``  Does not lapse from disuse. Still carries a hard
                deadline (400 days, where browsers clamp cookies anyway),
                because a session with no deadline at all should not be
                representable.

Two clamps are applied on every request, against the freshly-read user:

* **An unverified address gets ``standard``, whatever the setting says.**
  ``_perform_claim`` creates an account with ``email_verified_at`` NULL
  and hands it a session directly, which already skips a gate
  ``/auth/login`` enforces. Today that bypass dies in twelve hours;
  without this clamp a policy change would make it permanent. The clamp
  lifts by itself once the mailbox is proved.

* **An admin session that never passed the second factor is refused**
  while ``require_mfa_for_admin`` is on. ``is_admin`` is mutable after
  the session exists, so this cannot be a mint-time check: promoting
  somebody would otherwise hand them an admin session that never showed
  a TOTP code and never will. An admin session that *did* pass MFA is
  free to be as long as the account holder chose — the second factor was
  exercised for that device, which is what the requirement is about.

What this module deliberately does not do is decide whether a token is
cryptographically valid, or whether its ``jti`` was revoked. Those live
in ``auth.tokens`` and ``auth.deps`` and stay there.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.config import Settings
from bvphoenix.db.models import User, UserSession
from bvphoenix.db.models.user_sessions import (
    ENROLMENT_SESSION_SECONDS,
    POLICY_IDLE_SECONDS,
    SESSION_HARD_MAX_SECONDS,
    SESSION_POLICIES,
)

logger = logging.getLogger(__name__)

DEFAULT_POLICY = "extended"
FALLBACK_POLICY = "standard"

# How stale ``last_seen_at`` may get before a request writes it. Without
# a threshold every authenticated request becomes a write; with one, the
# sliding window costs one UPDATE per hour per device. The window is far
# shorter than the shortest idle period, so a session cannot lapse
# because its clock was not bumped.
SLIDE_THROTTLE = timedelta(hours=1)

# How long a token is minted for. A session may outlive any single
# token: the cookie is re-issued while the session is alive, and the
# ceiling bounds a *stolen cookie* independently of how long its owner
# asked to stay signed in.
MAX_TOKEN_TTL = timedelta(days=30)


class UnknownSessionPolicyError(ValueError):
    """A policy value that is not in the closed set.

    Raised rather than defaulted: silently resolving an unrecognised
    value to the shortest policy would hide a bad write, and to the
    longest would be an escalation.
    """


def normalise_policy(value: str | None) -> str:
    if value is None:
        return DEFAULT_POLICY
    if value not in SESSION_POLICIES:
        raise UnknownSessionPolicyError(f"unknown session policy {value!r}")
    return value


@dataclass(frozen=True)
class EffectivePolicy:
    """The policy actually applied, and why it differs from the setting."""

    policy: str
    clamped_from: str | None = None
    reason: str | None = None

    @property
    def was_clamped(self) -> bool:
        return self.clamped_from is not None


def effective_policy(user: User, settings: Settings) -> EffectivePolicy:
    """Resolve the policy for this user as things stand right now."""
    requested = normalise_policy(getattr(user, "session_policy", None))

    if settings.require_email_verification and user.email_verified_at is None:
        if requested != FALLBACK_POLICY:
            return EffectivePolicy(FALLBACK_POLICY, requested, "email_not_verified")
        return EffectivePolicy(FALLBACK_POLICY)

    return EffectivePolicy(requested)


def _deadlines(policy: str, *, now: datetime) -> tuple[datetime | None, datetime]:
    idle_seconds = POLICY_IDLE_SECONDS[policy]
    idle = None if idle_seconds is None else now + timedelta(seconds=idle_seconds)
    hard = now + timedelta(seconds=SESSION_HARD_MAX_SECONDS)
    return idle, hard


def token_ttl_seconds(session: UserSession, *, now: datetime | None = None) -> int:
    """How long the next token for this session may live.

    Bounded by :data:`MAX_TOKEN_TTL` and by the session's own deadlines,
    so the credential is always the shorter-lived of the two. A stolen
    cookie therefore dies on its own even for a ``persistent`` session,
    while its owner's cookie is renewed as they use the app.
    """
    now = now or datetime.now(UTC)
    horizon = now + MAX_TOKEN_TTL
    for deadline in (session.idle_expires_at, session.hard_expires_at):
        if deadline is not None and deadline < horizon:
            horizon = deadline
    return max(int((horizon - now).total_seconds()), 60)


def renewed_token_ttl_seconds(session: UserSession, *, now: datetime | None = None) -> int:
    """How long the token re-issued by a slide may live.

    :func:`touch_session` writes the new idle deadline in a session of
    its own, so the row the request holds still carries the old one.
    The new deadline is therefore recomputed here from the policy,
    exactly as the slide computed it, rather than read back.
    """
    now = now or datetime.now(UTC)
    horizon = now + MAX_TOKEN_TTL
    idle_seconds = POLICY_IDLE_SECONDS[session.policy]
    deadlines = [session.hard_expires_at]
    if idle_seconds is not None:
        deadlines.append(now + timedelta(seconds=idle_seconds))
    for deadline in deadlines:
        if deadline < horizon:
            horizon = deadline
    return max(int((horizon - now).total_seconds()), 60)


async def start_session(
    db: AsyncSession,
    *,
    user: User,
    settings: Settings,
    user_agent: str | None,
    mfa_satisfied: bool,
) -> UserSession:
    """Open a login. Flushes; the caller commits.

    The caller then mints a token carrying ``session_id=row.id`` and
    sets the cookie for :func:`token_ttl_seconds`.
    """
    now = datetime.now(UTC)
    resolved = effective_policy(user, settings)
    idle, hard = _deadlines(resolved.policy, now=now)
    row = UserSession(
        id=uuid.uuid4(),
        user_subject_id=user.subject_id,
        policy=resolved.policy,
        created_at=now,
        last_seen_at=now,
        idle_expires_at=idle,
        hard_expires_at=hard,
        mfa_satisfied=mfa_satisfied,
        # Truncated rather than rejected: a browser sending an absurd
        # header should not be able to fail somebody's login.
        user_agent=(user_agent or "")[:255] or None,
    )
    db.add(row)
    await db.flush()
    if resolved.was_clamped:
        logger.info("session %s clamped to %s (%s)", row.id, resolved.policy, resolved.reason)
    return row


async def start_enrolment_session(
    db: AsyncSession, *, user: User, user_agent: str | None
) -> UserSession:
    """Open the session an unenrolled admin may use to enrol MFA, and only that.

    Fifteen minutes, never slid, never a second factor already shown
    (``ck_user_sessions_enrolment_not_mfa_satisfied``). The auth chain
    marks a request carrying it as restricted, and only the routes that
    depend on ``auth.deps.require_user_or_enrolment`` accept it.
    Flushes; the caller commits.
    """
    now = datetime.now(UTC)
    deadline = now + timedelta(seconds=ENROLMENT_SESSION_SECONDS)
    row = UserSession(
        id=uuid.uuid4(),
        user_subject_id=user.subject_id,
        # ``standard`` with both deadlines at fifteen minutes: the policy
        # CHECK needs a value, and nothing about this session is
        # the account holder's choice.
        policy=FALLBACK_POLICY,
        created_at=now,
        last_seen_at=now,
        idle_expires_at=deadline,
        hard_expires_at=deadline,
        mfa_satisfied=False,
        purpose="mfa_enrolment",
        user_agent=(user_agent or "")[:255] or None,
    )
    db.add(row)
    await db.flush()
    return row


@dataclass(frozen=True)
class SessionCheck:
    """Outcome of validating a session on a request.

    ``restricted`` is set for an ``mfa_enrolment`` session: usable, but
    only where a route says it accepts one.
    """

    session: UserSession | None
    ok: bool
    reason: str | None = None
    restricted: bool = False


async def check_session(
    db: AsyncSession,
    *,
    session_id: uuid.UUID,
    user: User,
    settings: Settings,
) -> SessionCheck:
    """Is this login still usable by this user, right now?

    Fails closed on anything unexpected — an unknown id, another user's
    session, a revoked or expired one. The one thing it does not decide
    is a token that carries no ``sid`` at all; that is the caller's
    business, because it means a token minted before sessions existed.
    """
    row = (
        await db.execute(select(UserSession).where(UserSession.id == session_id))
    ).scalar_one_or_none()
    if row is None:
        return SessionCheck(None, False, "unknown_session")
    if row.user_subject_id != user.subject_id:
        return SessionCheck(None, False, "session_belongs_to_another_subject")
    if row.revoked_at is not None:
        return SessionCheck(row, False, "revoked")

    now = datetime.now(UTC)
    if row.hard_expires_at <= now:
        return SessionCheck(row, False, "hard_expired")
    if row.idle_expires_at is not None and row.idle_expires_at <= now:
        return SessionCheck(row, False, "idle_expired")

    if row.purpose == "mfa_enrolment":
        # Only while there is something to enrol: an admin who has
        # enrolled since (on this session or another) must sign in with
        # the code, and a non-admin never needed this session at all.
        if not user.is_admin or user.mfa_enabled_at is not None:
            return SessionCheck(row, False, "enrolment_no_longer_needed")
        return SessionCheck(row, True, restricted=True)

    # The second factor is checked against the user as they are now, not
    # as they were at login: promotion to admin must not bless a session
    # that never showed a code.
    if user.is_admin and settings.require_mfa_for_admin and not row.mfa_satisfied:
        return SessionCheck(row, False, "mfa_required_for_admin")

    return SessionCheck(row, True)


async def touch_session(session: UserSession) -> bool:
    """Push the session's clock forward if it has gone stale.

    Runs in a **session of its own**, and that is not an optimisation.
    The request's transaction carries the RLS binding, set with
    ``set_config(..., is_local := true)`` in ``db.session``, so it is
    scoped to that transaction: committing the slide on the request's
    session would clear ``app.current_subject_id`` and leave the rest of
    the request running without the principal its row policies depend
    on. A slide is a heartbeat, not part of what the request is doing,
    and it commits on its own.

    Throttled by :data:`SLIDE_THROTTLE`, so a busy client costs one
    UPDATE per hour per device rather than one per request. The
    throttle is also in the WHERE clause, not only in the early return,
    so two concurrent requests cannot both decide to slide: the second
    matches zero rows.

    Returns whether the session slid. When it did, ``auth.deps`` re-issues
    the browser cookie: the deadline moved, and a cookie that kept its
    old ``exp`` would end the session on the day it was minted for,
    whatever the row says.

    Never raises. A missed heartbeat costs at most one throttle window
    of idle time; failing somebody's request over it would be worse.
    """
    now = datetime.now(UTC)
    if session.purpose == "mfa_enrolment":
        return False  # fixed fifteen minutes; see start_enrolment_session
    if session.last_seen_at is not None and now - session.last_seen_at < SLIDE_THROTTLE:
        return False

    idle_seconds = POLICY_IDLE_SECONDS[session.policy]
    values: dict = {"last_seen_at": now}
    if idle_seconds is not None:
        values["idle_expires_at"] = now + timedelta(seconds=idle_seconds)

    from bvphoenix.db.session import SessionFactory

    try:
        async with SessionFactory() as own:
            result = await own.execute(
                update(UserSession)
                .where(
                    UserSession.id == session.id,
                    UserSession.revoked_at.is_(None),
                    UserSession.last_seen_at < now - SLIDE_THROTTLE,
                )
                .values(**values)
            )
            await own.commit()
            return bool(result.rowcount)
    except Exception:
        logger.warning("session %s heartbeat failed", session.id, exc_info=True)
        return False


async def revoke_session(
    db: AsyncSession, *, session_id: uuid.UUID, user_subject_id: uuid.UUID, reason: str
) -> bool:
    """Revoke one login. Idempotent; returns whether it changed anything.

    Scoped to the owner so a caller cannot revoke somebody else's device
    by guessing an id, and so a missing row and another person's row are
    indistinguishable from outside.
    """
    result = await db.execute(
        update(UserSession)
        .where(
            UserSession.id == session_id,
            UserSession.user_subject_id == user_subject_id,
            UserSession.revoked_at.is_(None),
        )
        .values(revoked_at=datetime.now(UTC), revoked_reason=reason[:64])
    )
    return bool(result.rowcount)


async def revoke_all_sessions(
    db: AsyncSession,
    *,
    user_subject_id: uuid.UUID,
    reason: str,
    except_session_id: uuid.UUID | None = None,
) -> int:
    """Revoke every live login of a subject. Returns how many were closed.

    The hook for everything that should end a person's sessions
    everywhere: a password reset, an erasure, an account being
    deactivated, an admin tightening somebody's policy.
    """
    stmt = update(UserSession).where(
        UserSession.user_subject_id == user_subject_id,
        UserSession.revoked_at.is_(None),
    )
    if except_session_id is not None:
        stmt = stmt.where(UserSession.id != except_session_id)
    result = await db.execute(stmt.values(revoked_at=datetime.now(UTC), revoked_reason=reason[:64]))
    return int(result.rowcount or 0)


async def list_sessions(db: AsyncSession, *, user_subject_id: uuid.UUID) -> list[UserSession]:
    """Live logins for the device list, newest first."""
    rows = (
        await db.execute(
            select(UserSession)
            .where(
                UserSession.user_subject_id == user_subject_id,
                UserSession.revoked_at.is_(None),
                UserSession.hard_expires_at > datetime.now(UTC),
            )
            .order_by(UserSession.created_at.desc())
        )
    ).scalars()
    return list(rows)


__all__ = [
    "DEFAULT_POLICY",
    "FALLBACK_POLICY",
    "MAX_TOKEN_TTL",
    "SESSION_POLICIES",
    "EffectivePolicy",
    "SessionCheck",
    "UnknownSessionPolicyError",
    "check_session",
    "effective_policy",
    "list_sessions",
    "normalise_policy",
    "renewed_token_ttl_seconds",
    "revoke_all_sessions",
    "revoke_session",
    "start_enrolment_session",
    "start_session",
    "token_ttl_seconds",
    "touch_session",
]
