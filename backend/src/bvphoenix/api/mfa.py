"""MFA / TOTP enrolment + enforcement (docs/security-mfa.md).

Flow
----
1. ``POST /api/mfa/setup`` — authenticated user mints a TOTP secret (or
   re-uses a pending one) and receives a provisioning URI + QR PNG.
   ``mfa_enabled_at`` stays NULL; ``mfa_secret`` becomes non-NULL.
2. ``POST /api/mfa/activate {totp_code}`` — verifies the code, stamps
   ``mfa_enabled_at = now()`` and returns 10 one-shot backup codes. The
   codes are stored as bcrypt hashes in ``backup_codes_hash``.
3. ``POST /api/mfa/disable {totp_code}`` — requires a currently-valid
   TOTP (or backup code) and clears every MFA column.
4. ``POST /api/auth/login-mfa`` — combined login when MFA is active.
   ``POST /api/auth/login`` returns 401 with ``detail = "mfa_required"``
   if a user with active MFA omits the TOTP, so the frontend can switch
   to the MFA form mid-flow.

Admin enforcement: when ``BVP_REQUIRE_MFA_FOR_ADMIN`` is true (default),
the plain ``/login`` refuses admins that have not activated MFA — they
must complete setup out-of-band first. This is intentionally strict:
admins who can't yet enrol are issued a first login through CLI
bootstrap which should force enrolment immediately.
"""

from __future__ import annotations

import base64
import io
import secrets
import string
from datetime import UTC, datetime
from typing import Annotated

import pyotp
import qrcode
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.auth import (
    hash_password,
    require_user,
)
from bvphoenix.auth.deps import require_user_or_enrolment
from bvphoenix.auth.password_login import record_failure, sign_in
from bvphoenix.auth.second_factor import verify_mfa_code, verify_totp
from bvphoenix.config import Settings, get_settings
from bvphoenix.db.models import User
from bvphoenix.db.session import get_db
from bvphoenix.middleware.audit_dependency import AuditDep
from bvphoenix.middleware.problem_details import problem
from bvphoenix.services.rate_limit import (
    LOGIN_LIMIT,
    LOGIN_LOCKOUT_SECONDS,
    client_ip,
    is_locked_out,
    limiter,
)

router = APIRouter(tags=["mfa"])

# Backup-code shape — 8 alphanumeric chars. Users see each code exactly
# once at activation; consumed entries are removed from the array.
BACKUP_CODE_ALPHABET = string.ascii_uppercase + string.digits
BACKUP_CODE_LENGTH = 8
BACKUP_CODE_COUNT = 10


def _generate_backup_code() -> str:
    return "".join(secrets.choice(BACKUP_CODE_ALPHABET) for _ in range(BACKUP_CODE_LENGTH))


def _qr_png_base64(data: str) -> str:
    """Return a base64-encoded PNG of ``data`` as a QR code."""
    img = qrcode.make(data)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


# ---------------------------------------------------------------------------
# request / response models
# ---------------------------------------------------------------------------


class MfaSetupOut(BaseModel):
    provisioning_uri: str
    qr_png_base64: str
    secret: str = Field(description="Base32 TOTP secret — only shown during setup.")


class MfaActivateIn(BaseModel):
    totp_code: str = Field(min_length=6, max_length=10)


class MfaActivateOut(BaseModel):
    backup_codes: list[str] = Field(description="Shown once; store securely.")
    enabled_at: datetime


class MfaDisableIn(BaseModel):
    totp_code: str = Field(min_length=6, max_length=10)


class MfaStatusOut(BaseModel):
    enabled: bool
    pending: bool
    enabled_at: datetime | None
    backup_codes_remaining: int
    # This caller is on the ``mfa_enrolment`` session: enrolling is the
    # only thing it can do, and activating replaces it with a real one.
    enrolment_required: bool = False


class LoginMfaIn(BaseModel):
    email: EmailStr
    password: str
    totp_code: str = Field(min_length=6, max_length=10)


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"


# ---------------------------------------------------------------------------
# endpoints
# ---------------------------------------------------------------------------


@router.get("/mfa/status", response_model=MfaStatusOut)
async def mfa_status(
    request: Request,
    user: Annotated[User, Depends(require_user_or_enrolment)],
) -> MfaStatusOut:
    return MfaStatusOut(
        enabled=user.mfa_enabled_at is not None,
        pending=user.mfa_secret is not None and user.mfa_enabled_at is None,
        enabled_at=user.mfa_enabled_at,
        backup_codes_remaining=len(user.backup_codes_hash or []),
        enrolment_required=_on_enrolment_session(request),
    )


def _on_enrolment_session(request: Request) -> bool:
    return getattr(request.state, "session_restricted", None) == "mfa_enrolment"


@router.post("/mfa/setup", response_model=MfaSetupOut)
async def mfa_setup(
    user: Annotated[User, Depends(require_user_or_enrolment)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> MfaSetupOut:
    """Start (or restart) TOTP enrolment.

    If MFA is already active we refuse — the user must disable first.
    Otherwise we (re)generate a secret and return the provisioning URI.
    """
    if user.mfa_enabled_at is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="mfa_already_enabled",
        )

    secret = pyotp.random_base32()
    user.mfa_secret = secret
    user.backup_codes_hash = None
    await db.commit()

    settings = get_settings()
    uri = pyotp.TOTP(secret).provisioning_uri(
        name=user.email,
        issuer_name=settings.mfa_issuer,
    )
    return MfaSetupOut(
        provisioning_uri=uri,
        qr_png_base64=_qr_png_base64(uri),
        secret=secret,
    )


@router.post("/mfa/activate", response_model=MfaActivateOut)
async def mfa_activate(
    request: Request,
    response: Response,
    body: MfaActivateIn,
    user: Annotated[User, Depends(require_user_or_enrolment)],
    db: Annotated[AsyncSession, Depends(get_db)],
    audit: AuditDep,
) -> MfaActivateOut:
    if user.mfa_enabled_at is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="mfa_already_enabled",
        )
    if user.mfa_secret is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="mfa_setup_required",
        )
    if not verify_totp(user.mfa_secret, body.totp_code):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid_totp",
        )

    plain_codes = [_generate_backup_code() for _ in range(BACKUP_CODE_COUNT)]
    user.backup_codes_hash = [hash_password(c) for c in plain_codes]
    user.mfa_enabled_at = datetime.now(UTC)
    enabled_at = user.mfa_enabled_at

    if _on_enrolment_session(request):
        # The enrolment session has done its one job. It ends here, and
        # the admin gets an ordinary session that has shown a code (the
        # one just verified), so the app opens without a second login.
        from bvphoenix.auth.deps import open_browser_session
        from bvphoenix.services.sessions import revoke_session

        await revoke_session(
            db,
            session_id=request.state.session_id,
            user_subject_id=user.subject_id,
            reason="mfa_enrolled",
        )
        await open_browser_session(
            db, user=user, request=request, response=response, mfa_satisfied=True
        )
    await db.commit()
    await audit.log(
        action="mfa_enrolled",
        actor_subject_id=user.subject_id,
        resource_kind="user",
        resource_id=user.subject_id,
        metadata={"from_enrolment_session": _on_enrolment_session(request)},
    )
    return MfaActivateOut(backup_codes=plain_codes, enabled_at=enabled_at)


@router.post("/mfa/disable", status_code=status.HTTP_204_NO_CONTENT)
async def mfa_disable(
    request: Request,
    body: MfaDisableIn,
    user: Annotated[User, Depends(require_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    audit: AuditDep,
) -> None:
    """Disable MFA. Requires a currently-valid TOTP or backup code to
    defend against a hijacked session lowering security. A wrong one counts
    toward the login's lockout: without it a stolen cookie could try all the
    codes here."""
    if user.mfa_enabled_at is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="mfa_not_enabled",
        )
    settings = get_settings()
    if user.is_admin and settings.require_mfa_for_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="mfa_required_for_admin",
        )
    origin = client_ip(request)
    if await is_locked_out(user.email, origin):
        raise problem(
            status.HTTP_423_LOCKED,
            "login_locked",
            "too many failed attempts; try again later",
            headers={"Retry-After": str(LOGIN_LOCKOUT_SECONDS)},
        )
    if not verify_mfa_code(user, body.totp_code):
        await record_failure(user, email=user.email, origin=origin, audit=audit)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid_totp",
        )
    user.mfa_secret = None
    user.mfa_enabled_at = None
    user.backup_codes_hash = None
    await db.commit()


@router.post("/auth/login-mfa", response_model=TokenOut)
@limiter.limit(LOGIN_LIMIT)
async def login_mfa(
    request: Request,
    response: Response,
    body: LoginMfaIn,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    audit: AuditDep,
) -> TokenOut:
    """Combined password + TOTP login. Use this once the user has
    confirmed MFA is active on their account — ``/auth/login`` will
    otherwise respond with ``detail = "mfa_required"``.

    Same budget, lockout and account checks as ``/auth/login``, from the
    same function: this route used to have none of them.
    """
    result = await sign_in(
        db,
        request=request,
        email=body.email,
        password=body.password,
        totp_code=body.totp_code,
        settings=settings,
        audit=audit,
    )
    user = result.user
    if not result.mfa_satisfied:
        # No second factor on this account: this route is for the ones
        # that have it. An unenrolled admin is sent to ``/auth/login``,
        # which opens the enrolment session; nobody gets a session here
        # without a code.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="mfa_not_enabled",
        )
    await audit.log(
        action="login_success",
        actor_subject_id=user.subject_id,
        resource_kind="user",
        resource_id=user.subject_id,
        metadata={"second_factor": True},
    )
    # ``mfa_satisfied=True`` is stamped only here, and it is the whole
    # reason this path is distinct from ``/auth/login``. An admin
    # session may be as long as the account holder chose *because* the
    # second factor was exercised for that device; a session that never
    # showed a code is refused per request while
    # ``require_mfa_for_admin`` is on, including one that belonged to a
    # plain user who was promoted afterwards.
    from bvphoenix.auth.deps import open_browser_session

    token, _ttl = await open_browser_session(
        db, user=user, request=request, response=response, mfa_satisfied=True
    )
    await db.commit()  # session row + backup-code consumption, if any
    return TokenOut(access_token=token)
