"""Authentication routes — local password + JWT path.

The phoenix login flow is local: bcrypt + JWT signed with
``BVP_JWT_SECRET``. Optional external OIDC SSO is wired separately
(see ``auth/oidc.py``) but disabled by default. AI assistants do
not use these endpoints; they connect via the MCP transport with
per-assistant client_id/client_secret pairs.

Email verification: on registration we mint a one-shot token, mail the
raw value to the user, and persist only its SHA-256 hash. ``POST
/auth/verify-email`` consumes it; ``POST /auth/resend-verification``
mints a replacement. Login refuses unverified accounts when
``BVP_REQUIRE_EMAIL_VERIFICATION`` is true.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.auth import require_user
from bvphoenix.auth.assistant_reach import assistant_patients
from bvphoenix.auth.deps import (
    clear_session_cookie,
    open_browser_session,
    open_enrolment_session,
    require_user_or_enrolment,
    set_session_cookie,
)
from bvphoenix.auth.password_login import sign_in
from bvphoenix.auth.tokens import decode_token
from bvphoenix.config import Settings, get_settings
from bvphoenix.db.models import (
    EmailVerificationToken,
    PasswordResetToken,
    RevokedToken,
    Subject,
    User,
)
from bvphoenix.db.session import get_db
from bvphoenix.middleware.audit_dependency import AuditDep
from bvphoenix.middleware.problem_details import problem
from bvphoenix.services import legal
from bvphoenix.services.account_provisioning import (
    PendingVerification,
    build_account_exists_message,
    build_verification_url,
    hash_verification_token,
    issue_verification_token,
    start_account_exists_mail,
    start_email_verification,
)
from bvphoenix.services.email import (
    EmailMessage,
    build_password_reset_email,
    build_verification_email,
    request_locale,
)
from bvphoenix.services.email_delivery import (
    enqueue as enqueue_delivery,
)
from bvphoenix.services.email_delivery import (
    register_builder as register_delivery_builder,
)
from bvphoenix.services.email_delivery import (
    run_in_background as run_email_delivery,
)
from bvphoenix.services.mailbox_proof import (
    TermsAcceptanceRequired,
    may_sign_in_after_proof,
    set_password_from_mailbox,
)
from bvphoenix.services.quota import (
    STORAGE_FREE_TIER_BYTES,
    get_user_storage_usage,
)
from bvphoenix.services.rate_limit import (
    LOGIN_LIMIT,
    REGISTER_LIMIT,
    SlidingWindowRateLimiter,
    client_ip,
    lift_lockout,
    limiter,
)

router = APIRouter(prefix="/auth", tags=["auth"])

# 10 requests / minute / IP on both endpoints. See
# ``services/rate_limit.py`` for why this is per-process rather than
# Redis-backed today.
_forgot_limiter = SlidingWindowRateLimiter(max_hits=10, window_seconds=60.0)
_reset_limiter = SlidingWindowRateLimiter(max_hits=10, window_seconds=60.0)
# ``resend-verification`` is unauthenticated and causes the server to
# send mail to an address the caller chose. Unbounded, that is a mail
# amplifier pointed at any inbox: same shape as forgot-password, same
# bound. Per network origin, because the endpoint deliberately refuses
# to say whether the address exists, so a per-identity bound would be
# an existence oracle.
_resend_verification_limiter = SlidingWindowRateLimiter(max_hits=10, window_seconds=60.0)


# ---------------------------------------------------------------------
# Session cookie
# ---------------------------------------------------------------------
#
# Browser SPAs receive their access token as an HttpOnly cookie rather
# than reading it from the JSON body. The legacy ``access_token`` field
# on the response is retained for non-browser callers (curl smoke
# tests, the bvphoenix-import CLI, MCP integration tests) but the
# frontend bundle no longer reads it. See docs/security-auth-cookies.md.
SESSION_COOKIE_NAME = "bvp_session"

logger = logging.getLogger(__name__)


async def _attach_pending_invitations(db: AsyncSession, *, user: User, audit: AuditDep) -> None:
    """Hand this account every invitation addressed to its mailbox.

    Thin wrapper over :mod:`bvphoenix.services.invitations` so login and
    verify-email share one call shape and one audit action. The service
    refuses to do anything for an unverified address, so this is safe to
    call from anywhere authentication has already succeeded.

    Flushes, never commits: the attachment belongs to the caller's
    transaction.
    """
    from bvphoenix.services.invitations import reconcile_invitations_for_user

    attached = await reconcile_invitations_for_user(db, user=user)
    for item in attached:
        await audit.log(
            action="invitation_attached",
            actor_subject_id=user.subject_id,
            resource_kind=item.resource_kind,
            resource_id=item.resource_id,
            metadata=item.as_audit_metadata(),
        )


def _set_session_cookie(
    response: Response,
    request: Request,
    token: str,
    *,
    max_age: int,
) -> None:
    """Thin wrapper over the canonical writer in ``auth.deps`` so login,
    OIDC, and the share-link recipient flows emit byte-identical cookie
    attributes (the reader ``_creds_from_request`` lives next to it)."""
    set_session_cookie(response, request, token, max_age=max_age)


def _clear_session_cookie(response: Response, request: Request) -> None:
    """Mirror of ``_set_session_cookie`` for logout."""
    clear_session_cookie(response, request)


class RegisterIn(BaseModel):
    """No password: the mailed link sets it (``services.mailbox_proof``).

    Unknown fields are refused rather than ignored, so a client still
    sending ``password`` fails loudly instead of leaving its user
    believing they chose one.
    """

    model_config = ConfigDict(extra="forbid")

    email: EmailStr
    display_name: str = Field(min_length=1, max_length=255)


class LoginIn(BaseModel):
    email: EmailStr
    password: str


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    # ``mfa_enrolment``: the password was right, but this admin has to
    # enrol the second factor before anything else, and the session just
    # opened is good for ``/settings/mfa`` only (migration 0052).
    next_step: Literal["mfa_enrolment"] | None = None


class VerifyEmailOut(BaseModel):
    """Answer of ``/auth/verify-email``.

    ``verified``: this link proved the address just now, and the response
    opens a session (``access_token`` set, cookie issued).

    ``already_verified``: the address is verified and this link has
    already done its job, or expired since. A success, not an error:
    the person did what the mail asked. No session is opened, because
    a link that keeps logging people in is a password sent by mail that
    never expires; the screen sends them to sign in instead.

    ``password_required``: the link is good and nothing has been spent.
    The page asks for the password to set and sends it back with the
    token. ``email`` is the address being proved, shown on that form
    and given to the browser's password manager; whoever holds the link
    holds the mailbox, so it tells them nothing new.

    ``verified`` without ``access_token``: the address is proved and the
    password set, but this account signs in with more than a password
    (a second factor, or an admin's enrolment), so the page sends the
    person to sign in.
    """

    status: Literal["verified", "already_verified", "password_required"]
    access_token: str | None = None
    token_type: str = "bearer"
    email: EmailStr | None = None
    # With ``password_required``, once the terms are in force: the version
    # of each document by consent kind, which the form shows with its box
    # and sends back as ``accepted_terms``. ``None`` while they are drafts.
    terms: dict[str, str] | None = None


class RegisterOut(BaseModel):
    """Registration response: the same for every address, always.

    It used to carry the new account's id and a token, and to answer 409
    for an address already registered, so anybody could ask which
    addresses have an account here. What differs between a new address
    and a known one now goes to the mailbox only.
    """

    status: Literal["check_your_mail"] = "check_your_mail"


class VerifyEmailIn(BaseModel):
    token: str = Field(min_length=16, max_length=256)
    # Absent on the first call, which only asks what the link is for and
    # spends nothing (a mail scanner opening it changes nothing).
    new_password: str | None = Field(default=None, min_length=8, max_length=256)
    # The document versions the person accepted, by consent kind; see
    # ``VerifyEmailOut.terms``.
    accepted_terms: dict[str, str] | None = None


class ResendVerificationIn(BaseModel):
    email: EmailStr


class UserOut(BaseModel):
    subject_id: str
    # None for a share-link guest, who has no address: the guest principal
    # carries the placeholder "shared-link", which is not an email, and
    # validating it as one made ``/auth/me`` answer 500 for every guest
    # since 4.0, so the SPA took guests for signed-out visitors and never
    # showed them the banner below.
    email: EmailStr | None
    display_name: str
    is_admin: bool
    email_verified: bool
    # True when the caller authenticated via a share-link JWT (anonymous
    # PUBLIC principal scoped to one grant), not a real account. The SPA
    # uses it to show the "create an account to keep this access" banner
    # and to avoid treating the guest as a fully signed-in user.
    is_anonymous_share: bool = False


class ForgotPasswordIn(BaseModel):
    email: EmailStr


class ResetPasswordIn(BaseModel):
    token: str = Field(min_length=16, max_length=512)
    new_password: str = Field(min_length=8, max_length=256)
    # Needed only when this reset is the first proof of the address and
    # the terms are in force; the answer is then 422
    # ``terms_acceptance_required`` with the versions to accept.
    accepted_terms: dict[str, str] | None = None


def _user_to_out(user: User, subject: Subject) -> UserOut:
    return UserOut(
        subject_id=str(user.subject_id),
        email=user.email,
        display_name=subject.display_name,
        is_admin=user.is_admin,
        email_verified=user.email_verified_at is not None,
    )


def _hash_reset_token(plaintext: str) -> str:
    """SHA-256 hex of the token. See ``docs/security-password-reset.md``."""
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


# Verification-token mechanics live in ``services.account_provisioning``
# so that every path which creates an account — this module, the
# share-link claim in ``api/sharing``, the admin CLI — mints the same
# token against the same ledger. They are re-exported under the private
# names this module already used so the call sites read unchanged.
_hash_token = hash_verification_token
_build_verification_url = build_verification_url


# Dispatching a queued delivery is shared with ``api/sharing`` (the
# share-link claim mails its own verification), so the implementation
# lives in the service and this is the name the module already used.
_run_delivery = run_email_delivery


async def _rebuild_verification_email(db: AsyncSession, row) -> EmailMessage | None:
    """Ledger builder for ``purpose='email_verification'``.

    Mints a *fresh* token rather than replaying the original: the raw
    value is never stored (only its hash), and a new one is harmless
    since the token is single-use and scoped to the same account.

    Returns ``None`` once the address is verified, so a retry that has
    been overtaken by a successful verification parks instead of mailing
    a link nobody needs.
    """
    if row.subject_id is None:
        return None
    settings = get_settings()
    user = (
        await db.execute(select(User).where(User.subject_id == row.subject_id))
    ).scalar_one_or_none()
    if user is None or user.email_verified_at is not None:
        return None
    raw_token = await _issue_verification_token(db, user, settings)
    return build_verification_email(
        to=user.email,
        token_url=_build_verification_url(raw_token, settings),
        locale=user.locale,
    )


async def _rebuild_password_reset_email(db: AsyncSession, row) -> EmailMessage | None:
    """Ledger builder for ``purpose='password_reset'`` — deliberately none.

    A reset token lives for ``password_reset_ttl_minutes`` (15 by
    default). The ledger's backoff spans hours, so any message this
    could rebuild would carry an already-expired link. Reset rows are
    therefore enqueued with ``max_attempts=1``: the row exists so an
    operator can *see* that resets are failing, not so they get retried.
    The user simply requests another reset once the relay is back.
    """
    return None


async def _rebuild_account_exists_email(db: AsyncSession, row) -> EmailMessage | None:
    """Ledger builder for ``purpose='account_exists'``: the same message,
    while the account is still there."""
    if row.subject_id is None:
        return None
    user = (
        await db.execute(select(User).where(User.subject_id == row.subject_id))
    ).scalar_one_or_none()
    if user is None:
        return None
    return build_account_exists_message(user, get_settings())


register_delivery_builder("email_verification", _rebuild_verification_email)
register_delivery_builder("account_exists", _rebuild_account_exists_email)
register_delivery_builder("password_reset", _rebuild_password_reset_email)


async def _issue_verification_token(db: AsyncSession, user: User, settings: Settings) -> str:
    """Delegates to ``services.account_provisioning.issue_verification_token``."""
    return await issue_verification_token(db, user, settings)


# ---------------------------------------------------------------------
# Answering before looking at the address
# ---------------------------------------------------------------------
#
# Registration, forgot-password and resend-verification are
# unauthenticated, answer the same whether or not the address has an
# account, and do different work depending on which. Done before the
# answer, that work shows in its timing: measured on registration, an
# address with an account answered in 0.47 to 0.89 of the time of a new
# one, over five runs. So these routes take no database session at all
# and answer at once; the work runs after the response, in a session of
# its own, and its outcome reaches only the mailbox and the audit log.
# A failure there is logged and the person asks again, as they would
# for a mail that never came.


async def _after_the_answer(work, request: Request, settings: Settings, **kwargs) -> None:
    """Run ``work(db, settings=..., **kwargs)`` in its own transaction,
    then dispatch the mail and write the audit rows it returns."""
    from bvphoenix.db.session import get_session
    from bvphoenix.services import audit as audit_service

    try:
        async with get_session() as db:
            pending, audits = await work(db, settings=settings, **kwargs)
    except Exception:
        # A concurrent request for the same address is the usual cause
        # (the unique address): that one does the work.
        logger.exception("%s for an address failed after the answer", work.__name__)
        return
    if pending is not None:
        await _run_delivery(pending.delivery_id, pending.message)
    for row in audits:
        await audit_service.log_action(request=request, **row)


async def _registration_work(
    db: AsyncSession, *, settings: Settings, email: str, display_name: str, locale: str
):
    existing = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if existing is None:
        subject = Subject(kind="user", display_name=display_name)
        db.add(subject)
        await db.flush()
        user = User(subject_id=subject.id, email=email, password_hash=None, locale=locale)
        db.add(user)
        await db.flush()
        # No consent rows here: whoever fills in the form has not proved
        # the address, and the account becomes the person's who does. The
        # ToS and privacy acceptance is recorded at that proof
        # (``services.mailbox_proof``), attributed to it.
        # Queued in the same transaction as its token: the ledger turns a
        # relay outage into a delayed mail instead of an account nobody
        # can ever set a password on.
        pending = await start_email_verification(db, user=user, settings=settings)
        return pending, [
            {
                "action": "register",
                "actor_subject_id": user.subject_id,
                "resource_kind": "user",
                "resource_id": user.subject_id,
            }
        ]
    if existing.email_verified_at is not None:
        pending = await start_account_exists_mail(db, user=existing, settings=settings)
    else:
        pending = await start_email_verification(db, user=existing, settings=settings)
    return pending, [
        {
            "action": "register_existing_address",
            "actor_subject_id": None,
            "resource_kind": "user",
            "resource_id": existing.subject_id,
            "metadata": {
                "mail_sent": pending is not None,
                "verified": existing.email_verified_at is not None,
            },
        }
    ]


@router.post("/register", response_model=RegisterOut, status_code=status.HTTP_202_ACCEPTED)
@limiter.limit(REGISTER_LIMIT)
async def register(
    request: Request,
    body: RegisterIn,
    background_tasks: BackgroundTasks,
    settings: Annotated[Settings, Depends(get_settings)],
) -> RegisterOut:
    """Ask for an account; the mailbox does the rest.

    Takes no password and opens no session, whatever the address and
    whether or not verification is required: the account gets its
    password from the mailed link, from whoever reads it
    (``services.mailbox_proof``). Taking one here let anybody register
    another person's address with a password of their own and have the
    owner validate it by clicking "confirm your address".

    One answer for every address, given before the address is looked up
    (see ``_after_the_answer``); what differs goes to the mailbox:

    * a new address: the account, without a password, and the link;
    * an address with a verified account: "you already have an account",
      and the account is not touched;
    * an address with an account nobody has verified: the link again,
      and the account is not touched either. Its password, if it has one
      from before 0053, ends when the link sets a new one.

    At most one such mail per recipient every five minutes
    (``account_provisioning.RECIPIENT_MAIL_INTERVAL``).
    """
    background_tasks.add_task(
        _after_the_answer,
        _registration_work,
        request,
        settings,
        email=body.email.lower(),
        display_name=body.display_name,
        locale=request_locale(request),
    )
    return RegisterOut()


@router.post("/login", response_model=TokenOut)
@limiter.limit(LOGIN_LIMIT)
async def login(
    request: Request,
    response: Response,
    body: LoginIn,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    audit: AuditDep,
    background_tasks: BackgroundTasks,
) -> TokenOut:
    # Lockout, password, blocked account and unverified address are
    # decided in one place for every route that takes a password; see
    # ``auth.password_login``.
    # Password, second factor and the admin-enrolment rule are decided in
    # one place for every route that signs somebody in; see
    # ``auth.password_login.sign_in``. No code is sent here, so an account
    # with MFA gets 401 ``mfa_required`` and the client moves to
    # ``/auth/login-mfa``.
    result = await sign_in(
        db,
        request=request,
        email=body.email,
        password=body.password,
        totp_code=None,
        settings=settings,
        audit=audit,
    )
    user = result.user
    if result.enrolment_only:
        # This admin has no second factor and must enrol one. It used to
        # be ``403 mfa_enrolment_required`` and nothing more, with no way
        # to reach the enrolment page. The password now earns a mailed
        # one-time link that opens it (``services.mfa_enrolment``); a
        # session on the password alone would let whoever stole it enrol
        # their own authenticator.
        from bvphoenix.services.mfa_enrolment import request_enrolment_link

        pending = await request_enrolment_link(db, user=user, settings=settings)
        await audit.log(
            action="login_enrolment_link",
            actor_subject_id=user.subject_id,
            resource_kind="user",
            resource_id=user.subject_id,
            metadata={"mail_sent": pending is not None},
        )
        await db.commit()
        if pending is not None:
            background_tasks.add_task(_run_delivery, pending.delivery_id, pending.message)
        raise problem(
            status.HTTP_403_FORBIDDEN,
            "mfa_enrolment_required",
            "set up two-factor authentication from the link sent to your address",
            # The link goes to the account's own address, which the caller
            # just proved they know the password of, so saying a mail went
            # out tells them nothing they do not hold.
            extra={"enrolment_link_sent": True},
        )
    await audit.log(
        action="login_success",
        actor_subject_id=user.subject_id,
        resource_kind="user",
        resource_id=user.subject_id,
    )
    # Collect anything addressed to this mailbox that is still waiting on
    # PUBLIC. Cheap (one indexed lookup, almost always zero rows) and it
    # is what makes a fascicolo shared with somebody who signed up
    # separately show up in their account instead of only behind the
    # link. Runs after the verification gate on purpose: an unverified
    # address is not proof of anything.
    #
    # Committed here and not left to the session: ``get_db`` does not
    # commit, so a flush alone would be discarded when the request ends.
    #
    # Best-effort on purpose. This is a data repair that happens to have
    # a convenient trigger point, not part of authenticating anybody: a
    # defect in it must not lock every user out. The canonical attachment
    # point is ``/auth/verify-email``, where it shares a transaction with
    # the proof it depends on; here a failure is logged and retried on
    # the next sign-in.
    try:
        await _attach_pending_invitations(db, user=user, audit=audit)
        await db.commit()
    except Exception:
        await db.rollback()
        logger.exception(
            "invitation reconciliation failed for subject %s; login proceeds",
            user.subject_id,
        )
    # A login is now a row somebody can see and revoke, and its length
    # is the account holder's choice. ``open_browser_session`` is the
    # only place that knows how one begins.
    token, _ttl = await open_browser_session(
        db, user=user, request=request, response=response, mfa_satisfied=False
    )
    await db.commit()
    return TokenOut(access_token=token)


class MfaEnrolmentIn(BaseModel):
    token: str = Field(min_length=16, max_length=512)


@router.post("/mfa-enrolment", response_model=TokenOut)
@limiter.limit(LOGIN_LIMIT)
async def open_mfa_enrolment(
    request: Request,
    response: Response,
    body: MfaEnrolmentIn,
    db: Annotated[AsyncSession, Depends(get_db)],
    audit: AuditDep,
) -> TokenOut:
    """Spend the mailed enrolment link and open the session that can
    only enrol the second factor (fifteen minutes; see
    ``services.mfa_enrolment``). The page calls this on a click, not on
    load, so a mail scanner that opens the link does not spend it."""
    from bvphoenix.services.mfa_enrolment import consume_enrolment_link

    user = await consume_enrolment_link(db, raw=body.token)
    if user is None:
        raise problem(
            status.HTTP_400_BAD_REQUEST,
            "enrolment_link_invalid",
            "this link has expired or was already used; sign in again for a new one",
        )
    await audit.log(
        action="mfa_enrolment_opened",
        actor_subject_id=user.subject_id,
        resource_kind="user",
        resource_id=user.subject_id,
    )
    token = await open_enrolment_session(db, user=user, request=request, response=response)
    await db.commit()
    return TokenOut(access_token=token, next_step="mfa_enrolment")


def _terms_problem(exc: TermsAcceptanceRequired):
    """422 for a first proof without the acceptance of the terms in
    force; nothing was changed, the link is still good, and ``terms`` is
    what to show and send back."""
    return problem(
        status.HTTP_422_UNPROCESSABLE_ENTITY,
        "terms_acceptance_required",
        "accept the terms of service and the privacy policy to continue",
        extra={"terms": exc.versions},
    )


@router.post("/verify-email", response_model=VerifyEmailOut)
@limiter.limit(LOGIN_LIMIT)
async def verify_email(
    request: Request,
    response: Response,
    body: VerifyEmailIn,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    audit: AuditDep,
) -> VerifyEmailOut:
    """Prove the mailbox and choose the password, in one act.

    Called twice by the page: first with the token alone, which spends
    nothing and answers what the link is for, then with the password.
    Proving the address used to be all this did, keeping whatever
    password the account had, and that password was chosen by whoever
    registered the address; see ``services.mailbox_proof``.
    """
    token_hash = _hash_token(body.token)
    row = (
        await db.execute(
            select(EmailVerificationToken).where(EmailVerificationToken.token_hash == token_hash)
        )
    ).scalar_one_or_none()
    now = datetime.now(UTC)
    user = None
    if row is not None:
        user = (
            await db.execute(select(User).where(User.subject_id == row.user_subject_id))
        ).scalar_one_or_none()
    if user is not None and user.email_verified_at is not None:
        # Answered before any password is asked for. The second opening of
        # a link that worked (a mail scanner that followed it first, the
        # person clicking twice, the same mail on a second device) is a
        # success, and it opens no session: see ``VerifyEmailOut``. A
        # verification link never sets the password of an address already
        # proved; that is what a reset is for.
        return VerifyEmailOut(status="already_verified")
    if row is None or user is None or row.used_at is not None or row.expires_at < now:
        # Do not tell apart a token that never existed, one that expired
        # and one that was used on an address no longer verified (it was
        # changed since): all of them need a fresh link.
        raise problem(
            status.HTTP_400_BAD_REQUEST,
            "verification_link_invalid",
            "invalid or expired token",
        )
    if body.new_password is None:
        return VerifyEmailOut(
            status="password_required",
            email=user.email,
            terms=legal.current_versions() if legal.acceptance_required() else None,
        )

    row.used_at = now
    # There is no "the account already has a password, keep it" branch,
    # and there must not be: that password was set by whoever filled in
    # the registration, and keeping it is the hijack this closes.
    try:
        attached = await set_password_from_mailbox(
            db,
            user=user,
            new_password=body.new_password,
            reason="mailbox_proof",
            accepted_terms=body.accepted_terms,
        )
    except TermsAcceptanceRequired as exc:
        await db.rollback()
        raise _terms_problem(exc) from None
    for item in attached:
        await audit.log(
            action="invitation_attached",
            actor_subject_id=user.subject_id,
            resource_kind=item.resource_kind,
            resource_id=item.resource_id,
            metadata=item.as_audit_metadata(),
        )
    await audit.log(
        action="email_verified",
        actor_subject_id=user.subject_id,
        resource_kind="user",
        resource_id=user.subject_id,
    )
    await db.commit()

    if not may_sign_in_after_proof(user, settings):
        return VerifyEmailOut(status="verified")
    token, _ttl = await open_browser_session(
        db, user=user, request=request, response=response, mfa_satisfied=False
    )
    await db.commit()
    return VerifyEmailOut(status="verified", access_token=token)


async def _resend_work(db: AsyncSession, *, settings: Settings, email: str):
    user = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if user is None:
        return None, []
    return await start_email_verification(db, user=user, settings=settings), []


@router.post("/resend-verification", status_code=status.HTTP_202_ACCEPTED)
async def resend_verification(
    body: ResendVerificationIn,
    request: Request,
    background_tasks: BackgroundTasks,
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict[str, str]:
    """Mail the link that sets the password again, if there is an account
    for the address that has not proved it.

    Always 202, given before the address is looked up (see
    ``_after_the_answer``): the outcome is visible only in that mailbox.
    """
    _resend_verification_limiter.check(client_ip(request))
    background_tasks.add_task(
        _after_the_answer, _resend_work, request, settings, email=body.email.lower()
    )
    return {"status": "accepted"}


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
    # Signing out must work from the enrolment session too.
    user: Annotated[User, Depends(require_user_or_enrolment)],
    audit: AuditDep,
) -> None:
    """End the login, then drop the cookie.

    Dropping the cookie used to be all logout did, which meant the token
    stayed cryptographically valid until it expired and anyone holding a
    copy could keep using it. That was survivable while every token died
    within twelve hours. It is not survivable for a session the account
    holder chose to keep, so logout now revokes the session row: every
    token minted for this login stops working on the next request,
    wherever it is held.

    A caller whose token predates sessions carries no ``sid``; there is
    nothing to revoke and the cookie clear is still the whole of what
    logout can do for them. That grace ends with those tokens.
    """
    sid = getattr(request.state, "session_id", None)
    if sid is not None:
        from bvphoenix.services.sessions import revoke_session

        await revoke_session(db, session_id=sid, user_subject_id=user.subject_id, reason="logout")
        await db.commit()
    _clear_session_cookie(response, request)
    await audit.log(
        action="logout",
        actor_subject_id=user.subject_id,
        resource_kind="user",
        resource_id=user.subject_id,
        metadata={"session_revoked": sid is not None},
    )


@router.get("/me", response_model=UserOut)
async def me(
    request: Request,
    # The enrolment session may ask who it is: the settings page renders
    # from this before it can show the QR code.
    user: Annotated[User, Depends(require_user_or_enrolment)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> UserOut:
    subject = (await db.execute(select(Subject).where(Subject.id == user.subject_id))).scalar_one()
    # ``share_grant`` is pinned onto request.state by the share-link auth
    # branch (auth.deps); its presence means this is an anonymous guest
    # session, which the SPA surfaces as a "create an account" prompt.
    if getattr(request.state, "share_grant", None) is not None:
        return UserOut(
            subject_id=str(user.subject_id),
            email=None,
            display_name=subject.display_name,
            is_admin=False,
            email_verified=False,
            is_anonymous_share=True,
        )
    return _user_to_out(user, subject)


class StorageUsageOut(BaseModel):
    used_bytes: int
    quota_bytes: int
    remaining_bytes: int
    tiers_counted: list[str] = Field(
        default_factory=lambda: ["t1", "t2"],
        description="Tiers that consume the quota (T3/T4 are absorbed by the platform).",
    )


@router.get("/me/storage", response_model=StorageUsageOut)
async def my_storage(
    user: Annotated[User, Depends(require_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> StorageUsageOut:
    """Report the caller's current T1+T2 storage footprint vs. the cap.

    Useful for a settings page or a pre-upload confirmation dialog. A
    401 tells an unauthenticated caller to log in; we do not expose an
    aggregate quota for anonymous callers.
    """
    usage = await get_user_storage_usage(db, user.subject_id)
    return StorageUsageOut(
        used_bytes=usage.used_bytes,
        quota_bytes=STORAGE_FREE_TIER_BYTES,
        remaining_bytes=usage.remaining_bytes,
    )


async def _forgot_work(db: AsyncSession, *, settings: Settings, email: str, ip: str | None):
    user = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    # Sent to every local account, including one with no password yet: a
    # registration creates the account without one, and a reset is the
    # same act as the link that registration mailed
    # (``services.mailbox_proof``). Not to an account that only ever
    # signed in through the issuer: a local-reset link would be misleading
    # there.
    if user is None or (user.password_hash is None and user.oidc_subject is not None):
        return None, []
    plaintext = secrets.token_urlsafe(32)
    db.add(
        PasswordResetToken(
            user_subject_id=user.subject_id,
            token_hash=_hash_reset_token(plaintext),
            expires_at=datetime.now(UTC) + timedelta(minutes=settings.password_reset_ttl_minutes),
            requested_ip=ip,
        )
    )
    reset_url = f"{settings.public_frontend_url.rstrip('/')}/reset-password?token={plaintext}"
    message = build_password_reset_email(
        to=user.email,
        reset_url=reset_url,
        ttl_minutes=settings.password_reset_ttl_minutes,
        locale=user.locale,
    )
    # max_attempts=1: the token expires in minutes, so a retry hours
    # later would deliver a dead link. The row exists so a failing
    # relay is *visible*, not so it is retried.
    delivery = await enqueue_delivery(
        db,
        purpose="password_reset",
        recipient_email=user.email,
        subject_line=message.subject,
        subject_id=user.subject_id,
        max_attempts=1,
    )
    await db.flush()
    return PendingVerification(delivery_id=delivery.id, message=message), []


@router.post("/forgot-password", status_code=status.HTTP_204_NO_CONTENT)
async def forgot_password(
    body: ForgotPasswordIn,
    request: Request,
    background_tasks: BackgroundTasks,
    settings: Annotated[Settings, Depends(get_settings)],
) -> Response:
    """Issue a reset token for ``body.email`` and email it.

    Always 204, given before the address is looked up (see
    ``_after_the_answer``): leaking existence makes account discovery
    trivial, by the body or by the time it takes. The token is persisted
    only as a SHA-256 hash; the plaintext leaves via email and is never
    stored, so a DB snapshot can't be replayed.
    """
    ip = client_ip(request)
    _forgot_limiter.check(ip)
    background_tasks.add_task(
        _after_the_answer, _forgot_work, request, settings, email=body.email.lower(), ip=ip
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/reset-password", status_code=status.HTTP_204_NO_CONTENT)
async def reset_password(
    body: ResetPasswordIn,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    audit: AuditDep,
) -> Response:
    """Consume a reset token and set a new password hash.

    Invalid / expired / already-used tokens all surface as the same 400
    error so an attacker can't distinguish "never existed" from
    "already consumed".
    """
    _reset_limiter.check(client_ip(request))

    token_hash = _hash_reset_token(body.token)
    now = datetime.now(UTC)

    row = (
        await db.execute(
            select(PasswordResetToken).where(PasswordResetToken.token_hash == token_hash)
        )
    ).scalar_one_or_none()
    if row is None or row.used_at is not None or row.expires_at <= now:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="invalid or expired reset token",
        )

    user = (
        await db.execute(select(User).where(User.subject_id == row.user_subject_id))
    ).scalar_one_or_none()
    if user is None:
        # Token FK is ON DELETE CASCADE so this would normally be
        # unreachable; treat it as the generic failure mode anyway.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="invalid or expired reset token",
        )

    row.used_at = now
    # The same act as the verification link: the mailbox chooses the
    # password, every session and every other link of the account ends,
    # and the address counts as proved, which it is (the reset reached
    # it). A reset used not to mark it, so an account squatted before
    # 0053 stayed unverified, and its invitations uncollected, after its
    # owner had taken it back.
    try:
        attached = await set_password_from_mailbox(
            db,
            user=user,
            new_password=body.new_password,
            reason="password_reset",
            accepted_terms=body.accepted_terms,
        )
    except TermsAcceptanceRequired as exc:
        await db.rollback()
        raise _terms_problem(exc) from None
    for item in attached:
        await audit.log(
            action="invitation_attached",
            actor_subject_id=user.subject_id,
            resource_kind=item.resource_kind,
            resource_id=item.resource_id,
            metadata=item.as_audit_metadata(),
        )
    await db.commit()
    await lift_lockout(user.email, client_ip(request))

    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ----- Token revocation (ADR 0016) -----------------------------------------


class RevokeTokenIn(BaseModel):
    """Body for ``POST /auth/revoke-token``.

    Either ``jti`` (revoke a specific token) or ``token`` (decode and
    revoke whatever JTI it carries). The latter is convenient when the
    caller wants to revoke a token they hold without parsing it
    themselves.
    """

    jti: str | None = None
    token: str | None = None
    reason: str | None = Field(default=None, max_length=512)


class RevokeTokenOut(BaseModel):
    jti: str
    expires_at: datetime
    revoked_at: datetime


@router.post(
    "/revoke-token",
    response_model=RevokeTokenOut,
    status_code=status.HTTP_201_CREATED,
)
async def revoke_token(
    body: RevokeTokenIn,
    user: Annotated[User, Depends(require_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    audit: AuditDep,
) -> RevokeTokenOut:
    """Revoke a JWT by its ``jti`` claim.

    Authorization rules:

    * Admins can revoke any token by ``jti``.
    * Non-admins can only revoke a token they hold (must supply
      ``token`` so the server can verify the signature and the ``sub``
      matches the caller).

    The row is inserted unconditionally; ``ON CONFLICT DO NOTHING``
    keeps re-revocation idempotent.
    """
    import uuid

    from sqlalchemy.dialects.postgresql import insert as pg_insert

    target_jti: uuid.UUID | None = None
    target_subject_id: uuid.UUID | None = None
    target_typ: str | None = None
    expires_at: datetime | None = None

    if body.token:
        payload = decode_token(body.token)
        if payload is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="invalid token",
            )
        if payload.jti is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="token has no jti claim and cannot be revoked individually",
            )
        target_jti = payload.jti
        target_subject_id = payload.subject_id
        target_typ = payload.typ
        expires_at = datetime.fromtimestamp(payload.exp, tz=UTC)
    elif body.jti:
        try:
            target_jti = uuid.UUID(body.jti)
        except ValueError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="jti must be a UUID",
            ) from e
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="provide either token or jti",
        )

    if not user.is_admin and target_subject_id != user.subject_id:
        # Non-admin self-revoke requires us to verify ownership; that
        # only works via the ``token`` path because ``jti`` alone has
        # no associated identity.
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "non-admins can only self-revoke; supply your own token "
                "in the body so the server can verify ownership"
            ),
        )

    if expires_at is None:
        # Defensive default: keep the row for 30 days. The cleanup
        # worker will sweep it once expired anyway.
        expires_at = datetime.now(UTC) + timedelta(days=30)

    revoked_at = datetime.now(UTC)
    stmt = (
        pg_insert(RevokedToken)
        .values(
            jti=target_jti,
            revoked_at=revoked_at,
            expires_at=expires_at,
            revoked_by_subject_id=user.subject_id,
            reason=body.reason,
            subject_id=target_subject_id,
            typ=target_typ,
        )
        .on_conflict_do_nothing(index_elements=[RevokedToken.jti])
    )
    await db.execute(stmt)
    await db.commit()

    await audit.log(
        action="token_revoked",
        actor_subject_id=user.subject_id,
        resource_kind="jwt",
        resource_id=target_jti,
        metadata={
            "reason": body.reason,
            "target_subject_id": str(target_subject_id) if target_subject_id else None,
            "typ": target_typ,
        },
    )

    return RevokeTokenOut(
        jti=str(target_jti),
        expires_at=expires_at,
        revoked_at=revoked_at,
    )


# ---------------------------------------------------------------------------
# Single-use download tokens (browser-native single-file downloads)
# ---------------------------------------------------------------------------


class DownloadTokenIn(BaseModel):
    """Body for ``POST /auth/download-token``.

    The frontend mints these so anchor-click downloads of single
    files (PDF / image / multi-GiB DVD ISO) can stream directly
    through the backend without putting the persistent JWT in URLs
    that end up in proxy logs and browser history. The token is
    bound to one specific resource and consumed atomically on the
    first GET of that resource's ``/download`` endpoint.
    """

    resource_kind: str = Field(..., pattern="^(document|document_file|job_result)$")
    resource_id: uuid.UUID
    # Required only for ``document_file`` (a child of a multi-file
    # document). Unused for top-level documents.
    child_id: uuid.UUID | None = None


class DownloadTokenOut(BaseModel):
    token: str
    expires_in: int


@router.post("/download-token", response_model=DownloadTokenOut)
async def issue_download_token_endpoint(
    body: DownloadTokenIn,
    user: Annotated[User, Depends(require_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> DownloadTokenOut:
    """Issue a 5-minute single-use token for one specific download.

    Permission validation runs at consume time on the actual
    ``/download`` endpoint (same path the Bearer flow uses), so we
    don't duplicate the rules here — minting an unscoped token for a
    resource the user can't read still 404s on consume. Keeping the
    issuer thin avoids drift between two parallel permission gates.
    A token an assistant mints carries the patients it reaches, so the
    consume-time check narrows to them as the assistant's own call would.
    """
    from arq import create_pool

    from bvphoenix.services.arq_redis import redis_settings
    from bvphoenix.services.download_tokens import issue_download_token

    settings = get_settings()
    redis = await create_pool(redis_settings(settings.redis_url))
    try:
        token, ttl = await issue_download_token(
            redis,
            subject_id=user.subject_id,
            resource_kind=body.resource_kind,
            resource_id=body.resource_id,
            child_id=body.child_id,
            assistant_patients=assistant_patients(user),
        )
    finally:
        await redis.close()
    return DownloadTokenOut(token=token, expires_in=ttl)
