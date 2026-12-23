"""Bring a new local account into a state it can actually log in from.

Why this is a service and not a helper inside ``api/auth``
---------------------------------------------------------

There is more than one way to become a user of this platform:

* ``POST /api/auth/register`` — somebody signs themselves up;
* ``POST /api/share-links/{token}/claim`` and
  ``POST /api/share-sessions/claim`` — the recipient of an addressed
  share link turns their bearer access into a real account;
* ``cli/admin.py`` — an operator provisions one.

Everything a *usable* account needs was implemented on the first of
those and nowhere else, and that turned out to be a defect with teeth.
``require_email_verification`` is on in production, and the claim path
created its user with ``email_verified_at`` NULL and issued no
verification token, so ``POST /api/auth/login`` answered 403 to every
subsequent attempt while ``/api/auth/verify-email`` had no token to
consume. The account was locked out permanently, from the moment it was
created, with a correct password. One real person hit this — the
patient herself, on her own health record — and the only reason it
looked intermittent is that the claim response hands back a session, so
the first twelve hours worked.

So the things a new local account needs are stated once, here:

:func:`start_email_verification` — mint a single-use token, put a
message on the delivery ledger, and hand the caller the background job
to run. The ledger is what turns a relay outage into a delayed
verification rather than a dead account.

:func:`record_required_consents` — persist the ToS / privacy rows.
The rows exist so the consent ledger reads from real records rather
than synthesising them. They are written where the account becomes its
holder's: at creation for the issuer (OIDC) and for an operator, and at
the first proof of the mailbox for a registration or a share-link claim
(``services.mailbox_proof``), since whoever fills in those forms has not
shown that the address, and so the account, is theirs.

Both flush; the caller commits. Both are idempotent enough to call on a
path that may run twice: consents are skipped when already present, and
an extra verification token is harmless (single-use, same account).
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.config import Settings
from bvphoenix.db.models import EmailDelivery, EmailVerificationToken, User
from bvphoenix.db.models.gdpr import REQUIRED_CONSENT_KINDS, Consent
from bvphoenix.services.email import (
    EmailMessage,
    build_account_exists_email,
    build_verification_email,
)
from bvphoenix.services.email_delivery import enqueue

logger = logging.getLogger(__name__)


def hash_verification_token(raw: str) -> str:
    """SHA-256 hex digest — what is persisted.

    The plaintext leaves via email and is never stored, so a database
    snapshot cannot be replayed into a verification.
    """
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_verification_url(raw_token: str, settings: Settings) -> str:
    return (
        f"{settings.frontend_base_url.rstrip('/')}/verify-email?{urlencode({'token': raw_token})}"
    )


async def issue_verification_token(db: AsyncSession, user: User, settings: Settings) -> str:
    """Persist a fresh single-use verification token, return the raw value.

    The raw value is never logged and never stored — only its hash.
    """
    raw = secrets.token_urlsafe(32)
    db.add(
        EmailVerificationToken(
            user_subject_id=user.subject_id,
            token_hash=hash_verification_token(raw),
            expires_at=datetime.now(UTC)
            + timedelta(seconds=settings.email_verification_ttl_seconds),
        )
    )
    await db.flush()
    return raw


@dataclass(frozen=True)
class PendingVerification:
    """A queued verification mail the caller still has to dispatch.

    The dispatch is deliberately not done here: it is slow (an SMTP
    round-trip) and belongs on a background task so it cannot delay the
    HTTP response, while the ledger row must be committed in the same
    transaction as the token it verifies.
    """

    delivery_id: uuid.UUID
    message: EmailMessage


# At most one self-service mail per recipient in this window. The routes
# that send them (registration, a share-link claim, the resend) are
# unauthenticated and answer the same for every address, so without a
# bound on the *recipient* they would be a way to fill a third party's
# inbox from many origins at once. The per-origin limits do not cover
# that; this does. Five minutes is long against a script and short
# against a person waiting for the mail.
RECIPIENT_MAIL_INTERVAL = timedelta(minutes=5)
_SELF_SERVICE_PURPOSES: tuple[str, ...] = ("email_verification", "account_exists")


async def mailed_recently(db: AsyncSession, email: str) -> bool:
    """Whether a self-service mail went to ``email`` within the window."""
    since = datetime.now(UTC) - RECIPIENT_MAIL_INTERVAL
    row = (
        await db.execute(
            select(EmailDelivery.id)
            .where(
                EmailDelivery.recipient_email == email,
                EmailDelivery.purpose.in_(_SELF_SERVICE_PURPOSES),
                EmailDelivery.created_at > since,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    return row is not None


async def start_email_verification(
    db: AsyncSession, *, user: User, settings: Settings, throttled: bool = True
) -> PendingVerification | None:
    """Mint a token and queue its email. Returns the job for the caller.

    The mail is the link that sets the account's password (see
    ``services.mailbox_proof``). ``None`` when the address is already
    verified, since re-verifying is not a thing, or when ``throttled`` and
    the recipient was mailed within ``RECIPIENT_MAIL_INTERVAL``. Only an
    operator acting on one account by id passes ``throttled=False``.
    """
    if user.email_verified_at is not None:
        return None
    if throttled and await mailed_recently(db, user.email):
        return None
    raw_token = await issue_verification_token(db, user, settings)
    message = build_verification_email(
        to=user.email,
        token_url=build_verification_url(raw_token, settings),
        locale=user.locale,
    )
    delivery = await enqueue(
        db,
        purpose="email_verification",
        recipient_email=user.email,
        subject_line=message.subject,
        subject_id=user.subject_id,
    )
    await db.flush()
    return PendingVerification(delivery_id=delivery.id, message=message)


def build_account_exists_message(user: User, settings: Settings) -> EmailMessage:
    base = settings.frontend_base_url.rstrip("/")
    return build_account_exists_email(
        to=user.email,
        login_url=f"{base}/login",
        reset_url=f"{base}/forgot-password",
        locale=user.locale,
    )


async def start_account_exists_mail(
    db: AsyncSession, *, user: User, settings: Settings
) -> PendingVerification | None:
    """Queue "you already have an account" for a verified address that
    somebody tried to register again. Throttled like the verification."""
    if await mailed_recently(db, user.email):
        return None
    message = build_account_exists_message(user, settings)
    delivery = await enqueue(
        db,
        purpose="account_exists",
        recipient_email=user.email,
        subject_line=message.subject,
        subject_id=user.subject_id,
    )
    await db.flush()
    return PendingVerification(delivery_id=delivery.id, message=message)


async def record_required_consents(db: AsyncSession, *, user: User, source: str) -> None:
    """Persist the ToS / privacy consent rows for a brand-new account.

    ``source`` names the flow that created the account
    (``"registration"``, ``"share_link_claim"``, ...) so the consent
    ledger can say where the acceptance came from. Existing rows are
    left alone: a consent already recorded is not re-granted by a code
    path running twice.
    """
    existing = set(
        (
            await db.execute(
                select(Consent.kind).where(
                    Consent.user_subject_id == user.subject_id,
                    Consent.kind.in_(tuple(REQUIRED_CONSENT_KINDS)),
                )
            )
        )
        .scalars()
        .all()
    )
    for kind in REQUIRED_CONSENT_KINDS:
        if kind in existing:
            continue
        db.add(
            Consent(
                user_subject_id=user.subject_id,
                kind=kind,
                metadata_={"source": source},
            )
        )
    await db.flush()


__all__ = [
    "RECIPIENT_MAIL_INTERVAL",
    "PendingVerification",
    "build_account_exists_message",
    "build_verification_url",
    "hash_verification_token",
    "issue_verification_token",
    "mailed_recently",
    "record_required_consents",
    "start_account_exists_mail",
    "start_email_verification",
]
