"""Setting a password from a link sent to the account's mailbox.

Two links do this: the one a registration or a share-link claim mails
(``/auth/verify-email``) and the password reset (``/auth/reset-password``).
They used to be different acts. Verification marked the address proved and
kept whatever password the account had, and the account had the password of
whoever filled in the registration form, who need not be the owner of the
address: a pre-account hijack. Somebody registered another person's address
with a password of their own, the person clicked "confirm your address",
and from then on every invitation and delegation addressed to that mailbox
went to an account the attacker could sign in to. The reset, for its part,
set a password from the mailbox without counting as proof of it.

Both are now the same act, done here: whoever holds the link proves the
mailbox and chooses the password, and nothing chosen before survives it.

* the password becomes the one chosen now;
* the address is marked verified, if it was not;
* every session of the account ends, because any of them may have been
  opened by whoever held the account before the mailbox spoke;
* every other outstanding reset and verification link is spent;
* the invitations and pending claims waiting on this mailbox are
  collected (``services.invitations``), in the same transaction.

What it deliberately does not do is open a session: whether the caller may
be signed in now is the route's decision (``may_sign_in_after_proof``),
and the second factor is never considered shown by it.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.auth.passwords import hash_password
from bvphoenix.config import Settings
from bvphoenix.db.models import EmailVerificationToken, PasswordResetToken, User
from bvphoenix.services.invitations import AttachedInvitation, reconcile_invitations_for_user
from bvphoenix.services.sessions import revoke_all_sessions


async def set_password_from_mailbox(
    db: AsyncSession, *, user: User, new_password: str, reason: str
) -> list[AttachedInvitation]:
    """Apply the proof; see the module docstring. Flushes, never commits.

    Returns the invitations collected, for the caller to audit.
    """
    now = datetime.now(UTC)
    user.password_hash = hash_password(new_password)
    if user.email_verified_at is None:
        user.email_verified_at = now
    await revoke_all_sessions(db, user_subject_id=user.subject_id, reason=reason)
    for table in (PasswordResetToken, EmailVerificationToken):
        await db.execute(
            update(table)
            .where(table.user_subject_id == user.subject_id, table.used_at.is_(None))
            .values(used_at=now)
        )
    await db.flush()
    return await reconcile_invitations_for_user(db, user=user)


def may_sign_in_after_proof(user: User, settings: Settings) -> bool:
    """Whether the link that set the password may also sign the browser in.

    Only when a password would be all ``/auth/login`` asks of this account.
    An account with a second factor signs in with it, an admin who must
    enrol one goes through the login that mails the enrolment link, and a
    suspended account is not signed in at all. In those cases the address
    is proved and the password set all the same, and the page sends the
    person to sign in.
    """
    if not user.is_active and not user.is_admin:
        return False
    if user.mfa_enabled_at is not None:
        return False
    return not (user.is_admin and settings.require_mfa_for_admin)


__all__ = ["may_sign_in_after_proof", "set_password_from_mailbox"]
