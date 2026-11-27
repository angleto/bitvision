"""Checking a password, once, for every route that accepts one.

``/auth/login`` and ``/auth/login-mfa`` each used to do this themselves,
and only the first did it fully. ``/auth/login-mfa`` had no rate limit, no
lockout and no record of failures, so it was an unlimited password oracle
for every account, MFA or not: for an account without MFA it answered
``mfa_not_enabled`` exactly when the password was right. Measured on
0adc53d, 30 wrong passwords all got 401, never 429 or 423. Neither route
refused a blocked account: login answered 200 and set the cookie, and
every request after it answered 403.

So the steps, and their order, live here:

1. refuse an origin (or an account) that is locked out, before looking at
   the password, so a locked-out guesser learns nothing;
2. check the password; a failure is counted and audited;
3. refuse a blocked account, which only the holder of the password is
   told about;
4. refuse an unverified address when verification is required.

The caller does what differs between routes (the second factor, opening
the session) and calls :func:`complete_login` only once the whole login
has succeeded. A right password followed by a wrong second factor is
therefore still a failure that counts, which is what keeps the second
factor from being guessed without limit by whoever has the password.
"""

from __future__ import annotations

from fastapi import HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.auth.passwords import verify_password
from bvphoenix.auth.second_factor import verify_mfa_code
from bvphoenix.config import Settings
from bvphoenix.db.models import User
from bvphoenix.middleware.problem_details import problem
from bvphoenix.services.rate_limit import (
    LOGIN_LOCKOUT_SECONDS,
    clear_login_failures,
    client_ip,
    is_locked_out,
    record_login_failure,
)


async def authenticate_password(
    db: AsyncSession,
    *,
    request: Request,
    email: str,
    password: str,
    settings: Settings,
    audit,
) -> User:
    """Return the account whose password this is, or raise.

    Does not open a session and does not clear the failure counter: see
    the module docstring for why both are the caller's.
    """
    email = email.strip().lower()
    origin = client_ip(request)

    if await is_locked_out(email, origin):
        raise problem(
            status.HTTP_423_LOCKED,
            "login_locked",
            "too many failed sign-in attempts; try again later",
            headers={"Retry-After": str(LOGIN_LOCKOUT_SECONDS)},
        )

    user = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if user is None or not user.password_hash or not verify_password(password, user.password_hash):
        await record_failure(user, email=email, origin=origin, audit=audit)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid credentials")

    # The same rule ``require_user`` applies to every request, applied
    # before a session exists rather than after. Admins are exempt there so
    # they cannot lock themselves out, and the exemption is kept here so
    # the two never disagree about who may be signed in.
    if not user.is_active and not user.is_admin:
        await audit.log(
            action="login_refused",
            actor_subject_id=user.subject_id,
            resource_kind="user",
            resource_id=user.subject_id,
            metadata={"reason": "account_blocked"},
        )
        raise problem(
            status.HTTP_403_FORBIDDEN,
            "account_blocked",
            "this account has been suspended",
            extra={"reason": user.blocked_reason},
        )

    if settings.require_email_verification and user.email_verified_at is None:
        # 403 rather than 401 so the client can distinguish "bad
        # password" from "please verify", and a stable slug so the login
        # screen can offer the resend action. The credentials were
        # correct, so naming the state leaks nothing the caller does not
        # already hold.
        raise problem(
            status.HTTP_403_FORBIDDEN,
            "email_not_verified",
            "this address has not been verified yet",
        )
    return user


async def confirm_password(user: User, *, request: Request, password: str | None, audit) -> bool:
    """Re-check the password of somebody already signed in.

    For the actions a stolen cookie must not be able to take on its own,
    such as making the session last longer. Whoever holds the cookie can
    call such a route as often as they like, so a bare
    ``verify_password`` there is an unlimited password oracle for exactly
    the attacker the check exists to stop. This applies the login's
    lockout and failure record instead: the same secret, the same
    counter, so guessing it here and guessing it at ``/auth/login`` add
    up.

    Returns whether the password was right. Raises 423 while the origin
    (or the account) is locked out, whatever the password, so the
    lockout cannot be used to test a guess either.
    """
    email = user.email.strip().lower()
    origin = client_ip(request)
    if await is_locked_out(email, origin):
        raise problem(
            status.HTTP_423_LOCKED,
            "login_locked",
            "too many failed sign-in attempts; try again later",
            headers={"Retry-After": str(LOGIN_LOCKOUT_SECONDS)},
        )
    if not password or not user.password_hash or not verify_password(password, user.password_hash):
        await record_failure(user, email=email, origin=origin, audit=audit)
        return False
    await clear_login_failures(email, origin)
    return True


async def record_failure(user: User | None, *, email: str, origin: str, audit) -> None:
    """Count and audit one failed attempt: a wrong password, or a wrong
    second factor after a right one."""
    await record_login_failure(email, origin)
    attempted = user.subject_id if user is not None else None
    await audit.log(
        action="login_failed",
        actor_subject_id=attempted,
        resource_kind="user",
        resource_id=attempted,
        metadata={"email_attempted": email},
    )


async def complete_login(*, request: Request, email: str) -> None:
    """The whole login succeeded from this origin: forget its failures."""
    await clear_login_failures(email.strip().lower(), client_ip(request))


async def authenticate_with_second_factor(
    db: AsyncSession,
    *,
    request: Request,
    email: str,
    password: str,
    totp_code: str | None,
    settings: Settings,
    audit,
) -> tuple[User, bool]:
    """A whole sign-in in one call: the password, then the second factor
    when the account has one. Returns ``(user, mfa_satisfied)``.

    For a route that signs somebody in and acts in the same request (the
    guest session's ``/share-sessions/attach``), where there is no second
    round trip to ``/auth/login-mfa``. The answers are the ones the two
    login routes give, so a client handles them the same way:

    * second factor enabled, no code: 401 ``mfa_required``;
    * wrong code: counted as a failure like a wrong password, 401
      ``invalid_totp``;
    * an admin without a second factor while ``require_mfa_for_admin``:
      403 ``mfa_enrolment_required``.

    A backup code that matched is removed from the user row here; the
    caller MUST commit, or the code stays usable. The failure counter is
    cleared only once the second factor has passed, so a right password
    alone never wipes the failures of somebody guessing the code.
    """
    user = await authenticate_password(
        db, request=request, email=email, password=password, settings=settings, audit=audit
    )
    mfa_satisfied = False
    if user.mfa_enabled_at is not None:
        if not totp_code or not totp_code.strip():
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="mfa_required")
        if not verify_mfa_code(user, totp_code):
            await record_failure(user, email=user.email, origin=client_ip(request), audit=audit)
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid_totp")
        mfa_satisfied = True
    elif user.is_admin and settings.require_mfa_for_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="mfa_enrolment_required")
    await complete_login(request=request, email=user.email)
    return user, mfa_satisfied
