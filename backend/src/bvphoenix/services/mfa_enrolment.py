"""The mailed link that lets an admin enrol the second factor.

``/auth/login`` used to answer an admin without MFA, while
``require_mfa_for_admin`` is on, with ``403 mfa_enrolment_required`` and
nothing else: the enrolment routes need a session, and no session was
handed to an admin who had not shown a code. Opening one on the password
alone would fix the dead end and open a worse hole, because whoever had
stolen that password could then register their own authenticator and
become the admin, where today the password alone opens nothing.

So the password earns a link, not a session. The link goes to the
account's address, works once, for fifteen minutes, and opening it gives
the ``mfa_enrolment`` session (``services.sessions``): password and
mailbox, the same two things the account was verified with. At most one
link per account every five minutes, however often the password is
typed, because each one is a mail.

Only the SHA-256 of a link is stored.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.config import Settings, get_settings
from bvphoenix.db.models import MfaEnrolmentToken, User
from bvphoenix.db.models.mfa_enrolment import (
    MFA_ENROLMENT_LINK_MIN_INTERVAL_SECONDS,
    MFA_ENROLMENT_LINK_SECONDS,
)
from bvphoenix.services.email import EmailMessage, build_mfa_removed_email
from bvphoenix.services.email_delivery import enqueue, register_builder

MFA_ENROLMENT_SUBJECT = "bitvision phoenix: set up two-factor authentication"

MFA_ENROLMENT_BODY = (
    "Somebody signed in to your bitvision phoenix administrator account with "
    "the right password. Administrators sign in with a code from an "
    "authenticator app, and this account does not have one yet.\n\n"
    "If it was you, open this link within 15 minutes to set it up. It works "
    "once.\n\n"
    "{link}\n\n"
    "If it was not you, do not open the link: somebody knows your password. "
    'Change it from the sign-in page ("Forgot password?") and tell another '
    "administrator."
)


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def enrolment_link_url(raw: str, settings: Settings) -> str:
    return f"{settings.frontend_base_url.rstrip('/')}/mfa-enrol?{urlencode({'token': raw})}"


@dataclass(frozen=True)
class PendingEnrolmentMail:
    """A queued link the caller dispatches after committing."""

    delivery_id: uuid.UUID
    message: EmailMessage


async def request_enrolment_link(
    db: AsyncSession, *, user: User, settings: Settings
) -> PendingEnrolmentMail | None:
    """Mint a link and queue its mail. ``None`` when one went out less
    than five minutes ago and is still unused: the person already has
    it. Flushes; the caller commits, then dispatches."""
    now = datetime.now(UTC)
    recent = (
        await db.execute(
            select(MfaEnrolmentToken.id).where(
                MfaEnrolmentToken.user_subject_id == user.subject_id,
                MfaEnrolmentToken.used_at.is_(None),
                MfaEnrolmentToken.created_at
                > now - timedelta(seconds=MFA_ENROLMENT_LINK_MIN_INTERVAL_SECONDS),
            )
        )
    ).first()
    if recent is not None:
        return None

    raw = secrets.token_urlsafe(32)
    db.add(
        MfaEnrolmentToken(
            user_subject_id=user.subject_id,
            token_hash=_hash(raw),
            expires_at=now + timedelta(seconds=MFA_ENROLMENT_LINK_SECONDS),
            created_at=now,
        )
    )
    message = EmailMessage(
        to=user.email,
        subject=MFA_ENROLMENT_SUBJECT,
        body_text=MFA_ENROLMENT_BODY.format(link=enrolment_link_url(raw, settings)),
    )
    # One attempt: the link dies in fifteen minutes and the ledger's
    # backoff spans hours, so a retry could only deliver a dead link.
    # The row exists so a failing relay is visible; signing in again,
    # after five minutes, sends a new one.
    delivery = await enqueue(
        db,
        purpose="mfa_enrolment",
        recipient_email=user.email,
        subject_line=message.subject,
        subject_id=user.subject_id,
        max_attempts=1,
    )
    await db.flush()
    return PendingEnrolmentMail(delivery_id=delivery.id, message=message)


async def consume_enrolment_link(db: AsyncSession, *, raw: str) -> User | None:
    """The admin this link enrols, spending the link. ``None`` for a link
    that does not exist, was used, expired, or no longer has anything to
    enrol (the account enrolled since, or is not an admin any more): the
    four are not told apart. Flushes; the caller commits."""
    now = datetime.now(UTC)
    row = (
        await db.execute(
            select(MfaEnrolmentToken).where(MfaEnrolmentToken.token_hash == _hash(raw))
        )
    ).scalar_one_or_none()
    if row is None or row.used_at is not None or row.expires_at <= now:
        return None
    user = (
        await db.execute(select(User).where(User.subject_id == row.user_subject_id))
    ).scalar_one_or_none()
    if user is None or not user.is_admin or user.mfa_enabled_at is not None:
        return None
    if not user.is_active:
        return None
    row.used_at = now
    await db.flush()
    return user


async def _rebuild_mfa_enrolment_mail(db: AsyncSession, row) -> EmailMessage | None:
    """Ledger builder: deliberately none. The raw link is never stored,
    and the rows are queued with one attempt (see
    :func:`request_enrolment_link`)."""
    return None


register_builder("mfa_enrolment", _rebuild_mfa_enrolment_mail)


def mfa_removed_message(user: User, settings: Settings) -> EmailMessage:
    return build_mfa_removed_email(
        to=user.email,
        login_url=f"{settings.frontend_base_url.rstrip('/')}/login",
        locale=user.locale,
    )


async def _rebuild_mfa_removed(db: AsyncSession, row) -> EmailMessage | None:
    """Ledger builder: the notice, unless the factor is back on by now."""
    user = (
        await db.execute(select(User).where(User.subject_id == row.subject_id))
    ).scalar_one_or_none()
    if user is None or user.mfa_enabled_at is not None:
        return None
    return mfa_removed_message(user, get_settings())


register_builder("mfa_removed", _rebuild_mfa_removed)


__all__ = [
    "MFA_ENROLMENT_BODY",
    "MFA_ENROLMENT_SUBJECT",
    "PendingEnrolmentMail",
    "consume_enrolment_link",
    "enrolment_link_url",
    "request_enrolment_link",
]
