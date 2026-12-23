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
mailbox and chooses the password, and no credential issued before it
survives it.

Every proof:

* the password becomes the one chosen now;
* every credential that acts as the account ends: its sessions, its AI
  assistants (the client secret and every agent token), and the calendar
  feeds it created. A session was the only one of these revoked at first;
  an assistant minted by whoever held the account before kept acting as
  the owner afterwards, on every patient shared with it then and later;
* every other outstanding reset, verification and MFA-enrolment link is
  spent, and so is a change of address waiting to be confirmed;
* the invitations and pending claims waiting on this mailbox are
  collected (``services.invitations``), in the same transaction.

The first proof of an address (the account was never verified) also
withdraws the ToS and privacy acceptance recorded before it and records
it again, attributed to this proof: the consent ledger must not credit
the owner with an acceptance given by whoever filled in the form. Once
the texts are in force (``services.legal``) that acceptance is explicit:
the form shows a box with both texts, and the rows name the versions
ticked; a first proof without it changes nothing. A reset
of an address already proved leaves the consents alone, so a withdrawal
is never re-granted by it.

No proof touches the second factor, the first one included. A mailbox
alone must not remove one, or a stolen mailbox would. "Never verified"
does not mean "set up by a squatter": ``cli/admin.py create-user`` makes
admins without ``email_verified_at`` and ``mfa-bootstrap`` enrols them in
that state, and with verification off (the default) every ordinary
account is unverified too. Removing the factor on a first proof was
tried in b75d184 and handed such an admin to whoever held the mailbox:
reset, log in, receive the enrolment link at the same mailbox, enrol an
authenticator of one's own. The case it was for (somebody squatted an
address before 0053, with verification off, and enrolled a factor on
it) is recovered by a person who checks the owner's identity and
removes the factor, not by the mailbox.

Not covered, and bounded: a JWT with no ``sid`` predates sessions and
cannot be revoked by row; it lives out its own ``exp`` (the ADR 0022 grace
period). Records and settings the earlier holder created on patients
(contacts, inbox addresses, feeds minted by an assistant) stay where the
owner can now see and remove them.

What this does not decide is whether the caller may be signed in now:
that is the route's (``may_sign_in_after_proof``), and the second factor
is never considered shown by it.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.auth.passwords import hash_password
from bvphoenix.config import Settings
from bvphoenix.db.models import EmailChange, EmailVerificationToken, PasswordResetToken, User
from bvphoenix.db.models.agent_tokens import AgentAssistant, AgentToken
from bvphoenix.db.models.calendar_subscriptions import CalendarSubscription
from bvphoenix.db.models.gdpr import REQUIRED_CONSENT_KINDS, Consent
from bvphoenix.db.models.mfa_enrolment import MfaEnrolmentToken
from bvphoenix.services import legal
from bvphoenix.services.invitations import AttachedInvitation, reconcile_invitations_for_user
from bvphoenix.services.sessions import revoke_all_sessions


async def end_every_credential(db: AsyncSession, *, user: User, reason: str) -> None:
    """Revoke everything that acts as ``user``: sessions, assistants and
    their tokens, calendar feeds. Flushes, never commits."""
    now = datetime.now(UTC)
    await revoke_all_sessions(db, user_subject_id=user.subject_id, reason=reason)
    assistants = select(AgentAssistant.id).where(AgentAssistant.owner_subject_id == user.subject_id)
    # Both checks the auth chain makes: the bearer-hash path refuses an
    # assistant that is revoked or inactive, the legacy agent-JWT path a
    # token that is revoked. Clearing the secret hash is what
    # ``POST /api/ai-assistants/{id}/revoke`` does, so the old secret can
    # never be promoted again.
    await db.execute(
        update(AgentAssistant)
        .where(
            AgentAssistant.owner_subject_id == user.subject_id,
            AgentAssistant.revoked_at.is_(None),
        )
        .values(
            revoked_at=now,
            is_active=False,
            client_secret_hash=None,
            client_secret_prefix=None,
            updated_at=now,
        )
    )
    await db.execute(
        update(AgentToken)
        .where(AgentToken.assistant_id.in_(assistants), AgentToken.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    await db.execute(
        update(CalendarSubscription)
        .where(
            CalendarSubscription.created_by_subject_id == user.subject_id,
            CalendarSubscription.revoked_at.is_(None),
        )
        .values(revoked_at=now, revoked_by_subject_id=user.subject_id)
    )
    for table in (PasswordResetToken, EmailVerificationToken, MfaEnrolmentToken):
        await db.execute(
            update(table)
            .where(table.user_subject_id == user.subject_id, table.used_at.is_(None))
            .values(used_at=now)
        )
    # Or whoever held the account could still move it after losing it.
    await db.execute(
        update(EmailChange)
        .where(
            EmailChange.user_subject_id == user.subject_id,
            EmailChange.confirmed_at.is_(None),
            EmailChange.cancelled_at.is_(None),
        )
        .values(cancelled_at=now)
    )
    await db.flush()


class TermsAcceptanceRequired(Exception):
    """A first proof, with the terms in force, came without their
    acceptance, or with an acceptance of versions no longer current (the
    page was older than the texts). Nothing has been changed; ``versions``
    is what the form must show and send back."""

    def __init__(self, versions: dict[str, str]) -> None:
        super().__init__("terms acceptance required")
        self.versions = versions


def _explicit_acceptance(accepted_terms: dict[str, str] | None) -> dict[str, str] | None:
    """The versions accepted, when an acceptance is asked for; ``None``
    while the texts are drafts (``services.legal``). Raises
    ``TermsAcceptanceRequired`` when it is asked for and not given."""
    if not legal.acceptance_required():
        return None
    current = legal.current_versions()
    if accepted_terms != current:
        raise TermsAcceptanceRequired(current)
    return current


async def _reattribute_required_consents(
    db: AsyncSession, *, user: User, source: str, accepted: dict[str, str] | None
) -> None:
    """Withdraw the required acceptances recorded before the first proof
    and record them again for it. The ledger is append-only episodes, so
    the earlier ones stay, closed, and the history says who gave which.

    With ``accepted`` each row names the version of the text the person
    ticked the box for (``explicit``). Without it the texts were drafts
    and nothing was shown, and the row says so by carrying no version."""
    now = datetime.now(UTC)
    await db.execute(
        update(Consent)
        .where(
            Consent.user_subject_id == user.subject_id,
            Consent.kind.in_(tuple(REQUIRED_CONSENT_KINDS)),
            Consent.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )
    for kind in REQUIRED_CONSENT_KINDS:
        meta: dict[str, object] = {"source": source}
        if accepted is not None:
            meta |= {"explicit": True, "version": accepted[kind]}
        db.add(Consent(user_subject_id=user.subject_id, kind=kind, metadata_=meta))
    await db.flush()


async def set_password_from_mailbox(
    db: AsyncSession,
    *,
    user: User,
    new_password: str,
    reason: str,
    accepted_terms: dict[str, str] | None = None,
) -> list[AttachedInvitation]:
    """Apply the proof; see the module docstring. Flushes, never commits.

    ``reason`` names the link (``mailbox_proof``, ``password_reset``); it
    is stamped on the revoked sessions and is the consent source on a
    first proof. ``accepted_terms`` is the versions the form showed and
    the person accepted, by consent kind; a first proof needs it once the
    texts are in force, and raises ``TermsAcceptanceRequired`` before
    changing anything otherwise. A later proof (a reset of a proved
    address) ignores it: that person accepted when they first proved it.
    Returns the invitations collected, for the caller to audit.
    """
    first_proof = user.email_verified_at is None
    accepted = _explicit_acceptance(accepted_terms) if first_proof else None
    user.password_hash = hash_password(new_password)
    await end_every_credential(db, user=user, reason=reason)
    if first_proof:
        user.email_verified_at = datetime.now(UTC)
        await _reattribute_required_consents(db, user=user, source=reason, accepted=accepted)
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


__all__ = [
    "TermsAcceptanceRequired",
    "end_every_credential",
    "may_sign_in_after_proof",
    "set_password_from_mailbox",
]
