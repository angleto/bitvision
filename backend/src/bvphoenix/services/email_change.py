"""Moving an account to another mailbox, without handing it to a thief.

The mailbox is what recovers an account, so whoever changes it owns it from
then on. Four things keep that with the account holder:

* the request needs more than an open session: the password, and the second
  factor when the account has one (the route), or an administrator who has
  checked who is asking;
* nothing changes until a link sent to the *new* address is opened, so a typo
  cannot send the account to a stranger;
* the old mailbox is told when it happens, and can put the address back for
  ``UNDO_DAYS`` together with the password of that moment. Neither is enough
  alone: whoever stole the password does not read that mailbox, whoever stole
  the mailbox does not know the password. A password is only ever set through
  the mailbox, so a thief cannot have replaced it before the move. Undoing also ends every session, discards the password,
  which whoever made the change knew, and unlinks the outside identity, which
  they may have linked from the new mailbox;
* the change ends every session and every other pending link of the account.

A change an administrator started has no undo. It is for somebody whose
mailbox is lost, perhaps stolen, and a person checked who they are: that
outranks a mailbox. The same person is the way back for whoever has the link
and not the password. Meanwhile the link alone can stop the account, once: it
opens nothing to anybody, which for medical records is the safe side to be
wrong on. Administrators are exempt from suspension (``auth.deps``), so for
them stopping only ends the sessions; they are required to have a second
factor. The old address is told, and told who to write to.

An address that already has an account is refused only in the mailbox: the
answer to the caller is the same, or the form would say who has an account.

Not covered: somebody who holds both the old mailbox and the password. The
second factor is the answer to that, and this never touches it, not even one a
thief switched on: an administrator takes that off.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.auth.passwords import hash_password
from bvphoenix.config import Settings, get_settings
from bvphoenix.db.models import EmailChange, Subject, User
from bvphoenix.services.account_provisioning import (
    PendingVerification,
    start_account_exists_mail,
)
from bvphoenix.services.email import (
    EmailMessage,
    build_email_change_email,
    build_email_changed_email,
    build_email_moved_by_operator_email,
)
from bvphoenix.services.email_delivery import enqueue, register_builder
from bvphoenix.services.invitations import AttachedInvitation, reconcile_invitations_for_user
from bvphoenix.services.mailbox_proof import end_every_credential

LINK_HOURS = 24
# Long enough for somebody who reads that mailbox once a week.
UNDO_DAYS = 14
# ``users.blocked_reason`` of an account stopped from the notice; the list of
# users says it in words.
DISPUTED = "email_change_disputed"


class LinkNotValid(Exception):
    """Unknown, expired or used: one answer, so a guess learns nothing."""


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _link(settings: Settings, name: str, raw: str) -> str:
    return f"{settings.frontend_base_url.rstrip('/')}/email-change?{name}={raw}"


async def _account_at(db: AsyncSession, email: str) -> User | None:
    return (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()


async def _user(db: AsyncSession, row: EmailChange) -> User:
    return (
        await db.execute(select(User).where(User.subject_id == row.user_subject_id))
    ).scalar_one()


async def request_email_change(
    db: AsyncSession, *, user: User, new_email: str, requested_by: User, settings: Settings
) -> PendingVerification | None:
    """Queue the link that proves ``new_email``. Flushes, never commits."""
    new_email = new_email.strip().lower()
    now = datetime.now(UTC)
    await db.execute(
        update(EmailChange)
        .where(
            EmailChange.user_subject_id == user.subject_id,
            EmailChange.confirmed_at.is_(None),
            EmailChange.cancelled_at.is_(None),
        )
        .values(cancelled_at=now)
    )
    holder = await _account_at(db, new_email)
    if holder is not None:
        return await start_account_exists_mail(db, user=holder, settings=settings)
    raw = secrets.token_urlsafe(32)
    db.add(
        EmailChange(
            user_subject_id=user.subject_id,
            requested_by_subject_id=requested_by.subject_id,
            old_email=user.email,
            new_email=new_email,
            token_hash=_hash(raw),
            expires_at=now + timedelta(hours=LINK_HOURS),
        )
    )
    message = build_email_change_email(
        to=new_email, link=_link(settings, "token", raw), hours=LINK_HOURS, locale=user.locale
    )
    # One attempt: the raw token is not stored, so a retry has nothing to
    # send. The form can be sent again.
    delivery = await enqueue(
        db,
        purpose="email_change",
        recipient_email=new_email,
        subject_line=message.subject,
        locale=user.locale,
        subject_id=user.subject_id,
        max_attempts=1,
    )
    await db.flush()
    return PendingVerification(delivery_id=delivery.id, message=message)


def _settle_dispute(user: User) -> None:
    """Whose account it is has been answered. A suspension an administrator
    decided for another reason stays."""
    if user.blocked_reason == DISPUTED:
        user.is_active, user.blocked_at, user.blocked_reason = True, None, None


def _by_operator(row: EmailChange) -> bool:
    return row.requested_by_subject_id != row.user_subject_id


def _changed_message(user: User, row: EmailChange, settings: Settings) -> EmailMessage:
    """Mints the undo link, when there is one: each send carries a fresh one,
    and the last wins."""
    if _by_operator(row):
        return build_email_moved_by_operator_email(
            to=row.old_email,
            new_email=row.new_email,
            support_email=settings.support_email,
            locale=user.locale,
        )
    raw = secrets.token_urlsafe(32)
    row.undo_token_hash = _hash(raw)
    return build_email_changed_email(
        to=row.old_email,
        new_email=row.new_email,
        undo_link=_link(settings, "undo", raw),
        days=UNDO_DAYS,
        locale=user.locale,
    )


async def _move(db: AsyncSession, user: User, email: str) -> list[AttachedInvitation]:
    user.email = email
    await db.flush()
    # The trigger on ``users.email`` clears the proof, which was about the
    # other mailbox. This one has just been proved by the link.
    user.email_verified_at = datetime.now(UTC)
    await db.flush()
    return await reconcile_invitations_for_user(db, user=user)


async def confirm_email_change(
    db: AsyncSession, *, raw: str, settings: Settings
) -> tuple[User, PendingVerification, list[AttachedInvitation]]:
    """The new mailbox opened its link. Flushes, never commits."""
    now = datetime.now(UTC)
    row = (
        await db.execute(
            select(EmailChange).where(EmailChange.token_hash == _hash(raw)).with_for_update()
        )
    ).scalar_one_or_none()
    if row is None or row.confirmed_at or row.cancelled_at or row.expires_at <= now:
        raise LinkNotValid
    user = await _user(db, row)
    if user.email != row.old_email or await _account_at(db, row.new_email) is not None:
        raise LinkNotValid
    row.confirmed_at = now
    if not _by_operator(row):
        row.undo_until = now + timedelta(days=UNDO_DAYS)
        row.old_password_hash = user.password_hash
    else:
        # What came with the lost mailbox no longer speaks for the account:
        # neither the undo links of earlier changes nor an outside identity.
        await db.execute(
            update(EmailChange)
            .where(EmailChange.user_subject_id == user.subject_id)
            .values(undo_until=None)
        )
        user.oidc_subject = None
        _settle_dispute(user)
    await end_every_credential(db, user=user, reason="email_change")
    attached = await _move(db, user, row.new_email)
    message = _changed_message(user, row, settings)
    delivery = await enqueue(
        db,
        purpose="email_changed",
        recipient_email=row.old_email,
        subject_line=message.subject,
        locale=user.locale,
        subject_id=user.subject_id,
    )
    await db.flush()
    return user, PendingVerification(delivery_id=delivery.id, message=message), attached


async def open_undo(db: AsyncSession, *, raw: str) -> tuple[User, EmailChange]:
    """The account and the change an undo link is about, locked."""
    row = (
        await db.execute(
            select(EmailChange).where(EmailChange.undo_token_hash == _hash(raw)).with_for_update()
        )
    ).scalar_one_or_none()
    if (
        row is None
        or row.undone_at
        or row.undo_until is None
        or row.undo_until <= datetime.now(UTC)
    ):
        raise LinkNotValid
    return await _user(db, row), row


async def freeze_account(db: AsyncSession, *, user: User, row: EmailChange) -> None:
    """The old mailbox says it was not them, without the password: nobody gets
    in until an administrator has checked. Flushes, never commits."""
    if row.frozen_at is not None:
        # Once: after the operator's answer the link must not stop it again.
        raise LinkNotValid
    now = datetime.now(UTC)
    row.frozen_at = now
    if user.is_active:
        user.is_active = False
        user.blocked_at = now
        user.blocked_reason = DISPUTED
    await end_every_credential(db, user=user, reason="email_change_disputed")


async def undo_email_change(db: AsyncSession, *, user: User, row: EmailChange) -> None:
    """The old mailbox says it was not them, and the caller has checked
    ``row.old_password_hash``. Flushes, never commits."""
    now = datetime.now(UTC)
    holder = await _account_at(db, row.old_email)
    if holder is not None and holder.subject_id != user.subject_id:
        if holder.email_verified_at or holder.password_hash or holder.oidc_subject:
            # Somebody can sign in to that account: the operator sorts it out.
            raise LinkNotValid
        # Registered since the change and never proved, so nobody has ever
        # been inside it, while this link comes from the mailbox itself.
        # Whoever stole the account could otherwise block its return by
        # registering the old address. Anything it did hold is a RESTRICT
        # reference, and the route answers that as a link not valid.
        await db.execute(delete(Subject).where(Subject.id == holder.subject_id))
        db.expunge(holder)
    row.undone_at = now
    # Later changes were made by whoever made this one: their undo links go
    # to mailboxes of theirs.
    await db.execute(
        update(EmailChange)
        .where(
            EmailChange.user_subject_id == user.subject_id,
            EmailChange.undone_at.is_(None),
            EmailChange.created_at > row.created_at,
        )
        .values(undone_at=now, cancelled_at=now)
    )
    # A password nobody knows, not none: an account with none and an outside
    # identity is not sent a reset, and this one needs exactly that.
    user.password_hash = hash_password(secrets.token_urlsafe(32))
    # The owner's own comes back by itself at the next sign-in with it, from
    # the verified address.
    user.oidc_subject = None
    _settle_dispute(user)
    await end_every_credential(db, user=user, reason="email_change_undone")
    await _move(db, user, row.old_email)


async def purge_finished(db: AsyncSession) -> int:
    """Delete the changes nothing can be done with any more, with the
    addresses and the password hash they hold. Flushes, never commits."""
    limit = datetime.now(UTC) - timedelta(days=UNDO_DAYS)
    ended = func.coalesce(EmailChange.confirmed_at, EmailChange.expires_at)
    result = await db.execute(delete(EmailChange).where(ended < limit))
    return result.rowcount


async def _rebuild_changed(db: AsyncSession, delivery) -> EmailMessage | None:
    """Ledger builder: the notice is what lets a victim undo, so unlike the
    links it is retried, with a fresh undo token."""
    row = (
        await db.execute(
            select(EmailChange)
            .where(
                EmailChange.user_subject_id == delivery.subject_id,
                EmailChange.old_email == delivery.recipient_email,
                EmailChange.confirmed_at.is_not(None),
                EmailChange.undone_at.is_(None),
            )
            .order_by(EmailChange.confirmed_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    if not _by_operator(row) and (row.undo_until is None or row.undo_until <= datetime.now(UTC)):
        return None
    message = _changed_message(await _user(db, row), row, get_settings())
    await db.flush()
    return message


async def _no_retry(db: AsyncSession, delivery) -> EmailMessage | None:
    return None


register_builder("email_change", _no_retry)
register_builder("email_changed", _rebuild_changed)

__all__ = [
    "DISPUTED",
    "LinkNotValid",
    "confirm_email_change",
    "freeze_account",
    "open_undo",
    "purge_finished",
    "request_email_change",
    "undo_email_change",
]
