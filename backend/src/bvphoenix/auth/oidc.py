"""OIDC login flow (optional external SSO).

When ``oidc_issuer`` is configured, browsers can authenticate via any
OIDC-compliant issuer (Keycloak, Auth0, Authentik, Google, …). The
local-password routes in ``api.auth`` are the default and remain in
place; OIDC is opt-in, and every route answers 503 while it is not
configured.

Flow (authorization code with PKCE):

1. ``GET /api/auth/oidc/login?next=/path`` redirects to the issuer with a
   fresh ``state``, ``nonce`` and an S256 ``code_challenge``. The three
   secrets and the validated ``next`` travel back with the browser in one
   HttpOnly cookie, signed with the service's JWT secret so it cannot be
   forged or edited.
2. The issuer redirects to ``GET /api/auth/oidc/callback``. The state must
   match the cookie; the code is exchanged with the PKCE verifier; the
   id_token must carry the nonce, our client id and the issuer, signed
   with an asymmetric key from the issuer's JWKS.
3. The account is found or created (rules below), the same refusals as a
   password login apply, a session row is opened through
   ``auth.deps.open_browser_session`` (HttpOnly cookie, revocable from the
   devices page), and the browser goes to ``next``.

Every failure redirects to ``/login?oidc_error=<code>``, so the person
lands on a page that can say what happened instead of a JSON body.

Which account the issuer may sign in as:

* the one already linked to this issuer subject (``users.oidc_subject``);
* otherwise the account with the same address, ONLY if the issuer asserts
  ``email_verified``. An issuer that lets its users type any address would
  otherwise hand out the local account of whoever owns that address;
* otherwise a new account, again only for a verified address, created
  with the required consents like every other way of making an account.

What it deliberately does not do: an external issuer's login is not our
second factor. A session opened here never has ``mfa_satisfied``. An
account that has a second factor is refused here (``mfa_use_password``)
rather than signed in without it, until a challenge step exists. An admin
without one, while ``require_mfa_for_admin`` holds, gets what the
password login gives: the mailed enrolment link, and no session.

Until 2026-11-27 none of the above held: no nonce, no PKCE, the address
was linked unverified, the local JWT was put in the URL fragment for a
frontend page that no longer existed, no session row, no consents, no
audit, and the algorithms accepted were whatever the issuer's discovery
listed (``none`` included, if it said so).
"""

from __future__ import annotations

import base64
import hashlib
import logging
import secrets
import time
from datetime import UTC, datetime
from typing import Annotated, Any
from urllib.parse import urlencode

import httpx
import jwt as pyjwt
from authlib.jose import JsonWebKey, JsonWebToken
from authlib.jose.errors import JoseError
from fastapi import APIRouter, BackgroundTasks, Cookie, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.auth.deps import open_browser_session
from bvphoenix.config import Settings, get_settings
from bvphoenix.db.models import Subject, User
from bvphoenix.db.session import get_db
from bvphoenix.middleware.audit_dependency import AuditDep
from bvphoenix.services.account_provisioning import record_required_consents
from bvphoenix.services.email_delivery import run_in_background as run_email_delivery
from bvphoenix.services.mfa_enrolment import request_enrolment_link
from bvphoenix.services.rate_limit import LOGIN_LIMIT, limiter

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth/oidc", tags=["auth"])

_STATE_COOKIE = "bvp_oidc_state"
_STATE_COOKIE_PATH = "/api/auth/oidc"
_STATE_TTL_SECONDS = 600  # 10 minutes; the authorize round-trip is usually seconds
_STATE_AUDIENCE = "bvphoenix-oidc-state"
_DEFAULT_NEXT = "/studies"

# Asymmetric only. The list the issuer's discovery advertises is not a
# safe input: ``none`` is an algorithm name, and an HMAC algorithm would
# be verified against a key the issuer publishes.
_ACCEPTED_ALGS = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512")

# Split httpx timeouts. A slow connect is almost always DNS or routing
# and unrecoverable, so it is kept short; the read phase gets room for an
# issuer's cold cache.
_OIDC_HTTP_TIMEOUT = httpx.Timeout(connect=5.0, read=15.0, write=5.0, pool=5.0)

# Discovery and JWKS barely ever rotate, and refetching on every login
# adds two round trips. Per process; rebuilt if the issuer URL changes.
_discovery_cache: dict[str, dict[str, Any]] = {}
_jwks_cache: dict[str, Any] = {}


def issuer_transport() -> httpx.AsyncBaseTransport | None:
    """The transport used to reach the issuer: ``None`` means the network.

    A FastAPI dependency, so a test supplies an issuer that implements the
    protocol (``app.dependency_overrides``) without patching this module.
    """
    return None


Transport = Annotated[httpx.AsyncBaseTransport | None, Depends(issuer_transport)]


def _client(transport: httpx.AsyncBaseTransport | None) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=_OIDC_HTTP_TIMEOUT, transport=transport)


async def _fetch_discovery(issuer: str, transport) -> dict[str, Any]:
    if issuer in _discovery_cache:
        return _discovery_cache[issuer]
    url = issuer.rstrip("/") + "/.well-known/openid-configuration"
    async with _client(transport) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        data: dict[str, Any] = resp.json()
    _discovery_cache[issuer] = data
    return data


async def _fetch_jwks(jwks_uri: str, transport) -> Any:
    if jwks_uri in _jwks_cache:
        return _jwks_cache[jwks_uri]
    async with _client(transport) as client:
        resp = await client.get(jwks_uri)
        resp.raise_for_status()
        jwks = JsonWebKey.import_key_set(resp.json())
    _jwks_cache[jwks_uri] = jwks
    return jwks


def oidc_configured(s: Settings) -> bool:
    """Whether sign-in through the issuer is on. The login page reads it
    from ``/api/system/features`` to decide whether to offer the button."""
    return bool(s.oidc_issuer and s.oidc_client_id and s.oidc_client_secret and s.oidc_redirect_uri)


def _require_configured() -> Settings:
    s = get_settings()
    if not oidc_configured(s):
        # 503 not 404 — the endpoint exists by design, it's just disabled.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="oidc not configured",
        )
    return s


def _safe_next(candidate: str | None) -> str:
    """An internal path to land on after sign-in, or the default.

    Same rules as the frontend's ``safeInternalPath``: one leading slash,
    no protocol-relative ``//``, no backslash (browsers normalise it to a
    slash), no control characters.
    """
    if (
        not candidate
        or not candidate.startswith("/")
        or candidate.startswith("//")
        or "\\" in candidate
        or any(ord(ch) < 0x20 for ch in candidate)
    ):
        return _DEFAULT_NEXT
    return candidate


def seal_state(fields: dict[str, str]) -> str:
    """Sign the flow's secrets into the state cookie's value."""
    payload = {**fields, "aud": _STATE_AUDIENCE, "exp": int(time.time()) + _STATE_TTL_SECONDS}
    return pyjwt.encode(payload, get_settings().jwt_secret, algorithm="HS256")


def open_state(raw: str | None) -> dict[str, str] | None:
    """The cookie's fields, or ``None`` if it is missing, expired or not ours."""
    if not raw:
        return None
    try:
        data = pyjwt.decode(
            raw, get_settings().jwt_secret, algorithms=["HS256"], audience=_STATE_AUDIENCE
        )
    except pyjwt.PyJWTError:
        return None
    if not all(isinstance(data.get(k), str) for k in ("state", "nonce", "verifier", "next")):
        return None
    return data


def _cookie_secure() -> bool:
    # Decided by the environment, as for the session cookie (see
    # ``auth.deps.set_session_cookie``), not by the scheme of a hop.
    return get_settings().env != "development"


def _fail(code: str) -> RedirectResponse:
    resp = RedirectResponse(url=f"/login?{urlencode({'oidc_error': code})}", status_code=302)
    resp.delete_cookie(
        _STATE_COOKIE, path=_STATE_COOKIE_PATH, secure=_cookie_secure(), samesite="lax"
    )
    return resp


@router.get("/login")
@limiter.limit(LOGIN_LIMIT)
async def oidc_login(
    request: Request, transport: Transport, next: str | None = None
) -> RedirectResponse:
    """Start the authorization-code flow with PKCE (S256) and a nonce."""
    s = _require_configured()
    try:
        discovery = await _fetch_discovery(s.oidc_issuer, transport)
    except (httpx.HTTPError, ValueError):
        logger.warning("oidc discovery failed for %s", s.oidc_issuer, exc_info=True)
        return _fail("unavailable")

    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    params = {
        "response_type": "code",
        "client_id": s.oidc_client_id,
        "redirect_uri": s.oidc_redirect_uri,
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    resp = RedirectResponse(
        url=f"{discovery['authorization_endpoint']}?{urlencode(params)}",
        status_code=status.HTTP_302_FOUND,
    )
    # SameSite=lax so it survives the issuer's top-level redirect back.
    resp.set_cookie(
        _STATE_COOKIE,
        seal_state(
            {"state": state, "nonce": nonce, "verifier": verifier, "next": _safe_next(next)}
        ),
        max_age=_STATE_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=_cookie_secure(),
        path=_STATE_COOKIE_PATH,
    )
    return resp


async def _verified_claims(
    s: Settings, code: str, flow: dict[str, str], transport
) -> dict[str, Any] | str:
    """Exchange the code and verify the id_token. A ``str`` is a failure code."""
    try:
        discovery = await _fetch_discovery(s.oidc_issuer, transport)
        async with _client(transport) as client:
            token_resp = await client.post(
                discovery["token_endpoint"],
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": s.oidc_redirect_uri,
                    "client_id": s.oidc_client_id,
                    "client_secret": s.oidc_client_secret,
                    "code_verifier": flow["verifier"],
                },
                headers={"Accept": "application/json"},
            )
        if token_resp.status_code != 200:
            logger.info("oidc token exchange refused: %s", token_resp.status_code)
            return "exchange"
        id_token = token_resp.json().get("id_token")
        if not id_token:
            return "exchange"
        jwks = await _fetch_jwks(discovery["jwks_uri"], transport)
    except (httpx.HTTPError, ValueError, KeyError):
        logger.warning("oidc issuer unreachable or malformed", exc_info=True)
        return "unavailable"

    try:
        claims = JsonWebToken(list(_ACCEPTED_ALGS)).decode(
            id_token,
            jwks,
            claims_options={
                "iss": {"essential": True, "value": s.oidc_issuer},
                "aud": {"essential": True, "value": s.oidc_client_id},
                "exp": {"essential": True},
                "nonce": {"essential": True, "value": flow["nonce"]},
            },
        )
        claims.validate()
    except (JoseError, ValueError):
        logger.info("oidc id_token rejected", exc_info=True)
        return "invalid_token"
    if not claims.get("sub"):
        return "invalid_token"
    return dict(claims)


async def _resolve_account(
    db: AsyncSession, claims: dict[str, Any]
) -> tuple[User | None, str | None]:
    """The account these claims sign in as, or a failure code. See the
    module docstring for the rules."""
    sub = str(claims["sub"])
    email = str(claims.get("email") or "").strip().lower()
    # Only the boolean ``true`` counts: some issuers send the string
    # "false", which is truthy.
    address_proved = claims.get("email_verified") is True

    user = (await db.execute(select(User).where(User.oidc_subject == sub))).scalar_one_or_none()
    if user is not None:
        return user, None

    if not email:
        return None, "email_missing"
    if not address_proved:
        return None, "email_unverified"

    user = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if user is not None:
        if user.oidc_subject is not None:
            # Already linked to a different identity at this issuer: never
            # overwrite it, or a second issuer account would take this one.
            return None, "identity_conflict"
        user.oidc_subject = sub
        if user.email_verified_at is None:
            # The issuer has just proved the mailbox.
            user.email_verified_at = datetime.now(UTC)
        return user, None

    display_name = str(claims.get("name") or claims.get("preferred_username") or email)
    subject = Subject(kind="user", display_name=display_name[:255])
    db.add(subject)
    await db.flush()
    user = User(
        subject_id=subject.id,
        email=email,
        oidc_subject=sub,
        password_hash=None,
        email_verified_at=datetime.now(UTC),
    )
    db.add(user)
    await db.flush()
    await record_required_consents(db, user=user, source="oidc")
    return user, None


def _must_enrol_second_factor(user: User, settings: Settings) -> bool:
    """An admin who has not set up a second factor while it is required.

    Answered as ``/auth/login`` answers it: a mailed one-time link to the
    enrolment page (``services.mfa_enrolment``) and no session. The issuer
    has proved its own credentials, not the mailbox, and a session on
    either credential alone would let whoever stole it enrol their own
    authenticator and become admin.
    """
    return user.is_admin and settings.require_mfa_for_admin and user.mfa_enabled_at is None


def _refusal(user: User, settings: Settings) -> str | None:
    """The account rules a password login applies, for this login."""
    if not user.is_active and not user.is_admin:
        return "account_blocked"
    if user.mfa_enabled_at is not None:
        # The issuer's login is not our second factor; signing in here
        # would skip the one this account set up.
        return "mfa_use_password"
    if settings.require_email_verification and user.email_verified_at is None:
        return "email_unverified"
    return None


@router.get("/callback")
@limiter.limit(LOGIN_LIMIT)
async def oidc_callback(
    request: Request,
    background_tasks: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_db)],
    audit: AuditDep,
    transport: Transport,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    oidc_state_cookie: Annotated[str | None, Cookie(alias=_STATE_COOKIE)] = None,
) -> RedirectResponse:
    """Finish the flow: verify, find or create the account, open a session."""
    s = _require_configured()
    flow = open_state(oidc_state_cookie)
    if flow is None or not state or not secrets.compare_digest(flow["state"], state):
        return _fail("state")
    if error:
        # The person cancelled, or the issuer refused them.
        return _fail("denied")
    if not code:
        return _fail("exchange")

    claims = await _verified_claims(s, code, flow, transport)
    if isinstance(claims, str):
        return _fail(claims)

    user, failure = await _resolve_account(db, claims)
    if user is None:
        await db.rollback()
        await audit.log(
            action="login_failed",
            actor_subject_id=None,
            resource_kind="user",
            resource_id=None,
            metadata={"via": "oidc", "reason": failure},
        )
        return _fail(failure or "invalid_token")

    refusal = _refusal(user, s)
    if refusal is not None:
        # Read before the rollback, which expires the row (a link made by
        # ``_resolve_account`` is undone with it).
        subject_id = user.subject_id
        await db.rollback()
        await audit.log(
            action="login_refused",
            actor_subject_id=subject_id,
            resource_kind="user",
            resource_id=subject_id,
            metadata={"via": "oidc", "reason": refusal},
        )
        return _fail(refusal)

    if _must_enrol_second_factor(user, s):
        pending = await request_enrolment_link(db, user=user, settings=s)
        await audit.log(
            action="login_enrolment_link",
            actor_subject_id=user.subject_id,
            resource_kind="user",
            resource_id=user.subject_id,
            metadata={"via": "oidc", "mail_sent": pending is not None},
        )
        await db.commit()
        if pending is not None:
            background_tasks.add_task(run_email_delivery, pending.delivery_id, pending.message)
        # The same answer whether or not a mail went now: one sent less
        # than five minutes ago is still on its way.
        return _fail("mfa_enrolment_link_sent")

    resp = RedirectResponse(url=flow["next"], status_code=status.HTTP_302_FOUND)
    # Never mfa_satisfied: see the module docstring.
    await open_browser_session(db, user=user, request=request, response=resp, mfa_satisfied=False)
    await db.commit()
    await audit.log(
        action="login_success",
        actor_subject_id=user.subject_id,
        resource_kind="user",
        resource_id=user.subject_id,
        metadata={"via": "oidc"},
    )
    resp.delete_cookie(
        _STATE_COOKIE, path=_STATE_COOKIE_PATH, secure=_cookie_secure(), samesite="lax"
    )
    return resp
