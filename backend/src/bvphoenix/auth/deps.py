"""FastAPI auth dependencies.

- ``optional_user`` — returns the user if a valid token is present, else None.
  Use this for routes that gracefully degrade for anonymous visitors
  (public study browsing, anonymous similarity search). Agent tokens are
  resolved here too: the owning human user is returned and
  ``request.state.agent_token`` is populated with the concrete row so
  downstream scope checks can run.
- ``require_user`` — 401 if not authenticated (user *or* agent).
- ``require_admin`` — 403 if not an admin. Agent tokens never satisfy
  this; admin actions are strictly human-gated.
- ``require_agent_scope(scope)`` — 403 unless the caller is an agent
  token whose ``scope`` claim contains ``scope``.
- ``enforce_agent_patient_scope(request, patient_id)`` — 403 if the
  request is agent-authenticated and the token's ``patient_id`` does
  not match. No-op for human callers and for agent tokens that were
  minted without a patient restriction (operator / service tokens).

Anonymous-first traffic is a platform pillar (DESIGN.md §2), so default
to ``optional_user`` and only require auth where it's strictly needed.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.auth.tokens import decode_token, hash_agent_token, issue_access_token
from bvphoenix.config import get_settings
from bvphoenix.db.models import (
    AgentAssistant,
    AgentAssistantPatient,
    AgentToken,
    Grant,
    RevokedToken,
    ShareLink,
    User,
)
from bvphoenix.db.session import get_db, set_current_subject

bearer_scheme = HTTPBearer(auto_error=False)

logger = logging.getLogger(__name__)

# Mirror of ``bvphoenix.api.auth.SESSION_COOKIE_NAME``. Duplicated as a
# string literal to avoid a circular import (auth.py imports
# ``require_user`` from this module).
_SESSION_COOKIE_NAME = "bvp_session"


def _creds_from_request(
    request: Request,
    creds: HTTPAuthorizationCredentials | None,
) -> HTTPAuthorizationCredentials | None:
    """Resolve the bearer token from the most-specific source available.

    Priority:
      1. ``Authorization: Bearer`` header — preserved for explicit API
         clients (curl, the import CLI, MCP transports);
      2. ``bvp_session`` HttpOnly cookie — set by the SPA login flow
         (see ``bvphoenix.api.auth._set_session_cookie``).

    Returning a synthesised ``HTTPAuthorizationCredentials`` instead of
    a raw string keeps the downstream chain unchanged: every existing
    resolver still consumes ``creds.credentials``.
    """
    if creds is not None:
        return creds
    cookie_token = request.cookies.get(_SESSION_COOKIE_NAME)
    if cookie_token:
        # Remembered so a slid session renews the cookie, and only the
        # cookie: a caller that sent its own bearer keeps its own copy
        # and is never handed a credential it did not ask for.
        request.state.credential_from_cookie = True
        return HTTPAuthorizationCredentials(scheme="Bearer", credentials=cookie_token)
    return None


def set_session_cookie(
    response: Response,
    request: Request,
    token: str,
    *,
    max_age: int,
) -> None:
    """Write the ``bvp_session`` HttpOnly cookie that
    :func:`_creds_from_request` reads back.

    Single source of truth for every flow that mints a *browser*
    session: password login, OIDC, and the share-link ``verify`` /
    ``claim`` recipient flows. Co-located with the reader so the two
    never drift. ``SameSite=Lax`` keeps OIDC's top-level redirect
    working while blocking cross-site POST attacks (the API rejects
    form-data on state-changing endpoints, closing the residual
    top-level-POST window at the content-type layer).

    ``Secure`` is decided by the environment, not by the scheme of the
    request. It used to be ``request.url.scheme == "https"``, and behind
    the production proxy that is not a fact about the connection to the
    user: uvicorn only rewrites the scheme from ``X-Forwarded-Proto``
    when the socket peer is inside ``forwarded_allow_ips``, which
    defaults to ``127.0.0.1``. Traefik reaches the pod from a pod
    address, the backend is started with no ``--forwarded-allow-ips``
    and no ``FORWARDED_ALLOW_IPS``, so the app sees ``http`` and the
    session cookie of a TLS-only deployment shipped without ``Secure``.
    Nothing in the code was wrong locally, which is exactly why it
    survived: the flag was derived from a header the proxy was never
    told to send.

    So it is stated instead of inferred: secure everywhere except a
    development environment, where ``http://localhost`` has to keep
    working. A security attribute should not depend on whether a hop
    happened to be trusted.
    """
    settings = get_settings()
    response.set_cookie(
        key=_SESSION_COOKIE_NAME,
        value=token,
        max_age=max_age,
        httponly=True,
        secure=settings.env != "development",
        samesite="lax",
        path="/",
    )


async def open_browser_session(
    db,
    *,
    user,
    request: Request,
    response: Response,
    mfa_satisfied: bool,
) -> tuple[str, int]:
    """Open a login and hand back its cookie. Returns ``(token, ttl)``.

    The one place that knows how a browser session begins, so the five
    flows that begin one — password login, MFA login, email
    verification, and the two share-link claims — cannot drift on how
    long it lasts or on whether the second factor was shown. Before
    this existed each of them passed ``jwt_expires_seconds`` by hand and
    ``issue_access_token`` ignored what they passed anyway.

    The token's life is the shorter of the session's remaining time and
    a fixed ceiling, so the credential is always briefer than the login
    it belongs to: a stolen cookie dies on its own even when the session
    is set never to expire, while its owner's is renewed as they use the
    app.

    Flushes; the caller commits.
    """
    from bvphoenix.services import sessions as sessions_svc

    session = await sessions_svc.start_session(
        db,
        user=user,
        settings=get_settings(),
        user_agent=request.headers.get("user-agent"),
        mfa_satisfied=mfa_satisfied,
    )
    ttl = sessions_svc.token_ttl_seconds(session)
    token = issue_access_token(
        subject_id=user.subject_id,
        email=user.email,
        is_admin=user.is_admin,
        ttl_seconds=ttl,
        session_id=session.id,
    )
    set_session_cookie(response, request, token, max_age=ttl)
    return token, ttl


def clear_session_cookie(response: Response, request: Request) -> None:
    """Mirror of :func:`set_session_cookie` for logout.

    The attributes have to match the ones the cookie was set with or the
    browser keeps the original, so ``secure`` is decided the same way
    here — see :func:`set_session_cookie` for why it is stated rather
    than read off the request.
    """
    response.delete_cookie(
        key=_SESSION_COOKIE_NAME,
        path="/",
        secure=get_settings().env != "development",
        samesite="lax",
    )


async def _resolve_user_from_creds(
    request: Request,
    creds: HTTPAuthorizationCredentials | None,
    db: AsyncSession,
) -> User | None:
    """Shared resolution: turn (creds | None) into (User | None).

    Returns None when no creds, malformed token, expired/revoked agent
    token, or user not found. The caller decides how to react: strict
    (raise 401) or permissive (return None for anonymous browsing).
    """
    effective = _creds_from_request(request, creds)
    if effective is None:
        return None
    return await _resolve_credential(request, effective, db)


def _enrolment_required() -> HTTPException:
    from bvphoenix.middleware.problem_details import problem

    return problem(
        status.HTTP_403_FORBIDDEN,
        "mfa_enrolment_required",
        "set up two-factor authentication to continue",
    )


async def require_user_or_enrolment(
    request: Request,
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> User:
    """``require_user``, plus the restricted ``mfa_enrolment`` session.

    Only for the routes an admin who has not enrolled the second factor
    needs in order to do it: read who they are, set up and activate the
    factor, sign out. Everything else uses ``require_user`` and refuses
    that session. A route reading ``request.state.session_restricted``
    knows which of the two it got.
    """
    user = await _resolve_user_from_creds(request, creds, db)
    if user is None:
        parked = getattr(request.state, "enrolment_user", None)
        if parked is not None:
            request.state.session_restricted = "mfa_enrolment"
            return parked
    # One resolution, then the same 401 / blocked-account rules as
    # ``require_user`` (which takes the user it is given).
    return await require_user(user)


async def open_enrolment_session(
    db,
    *,
    user,
    request: Request,
    response: Response,
) -> str:
    """Open the session an unenrolled admin uses to enrol MFA, and set its
    cookie. Returns the token. Flushes; the caller commits.

    The token lives exactly as long as the session (fifteen minutes) and
    is never renewed: ``touch_session`` does not slide it.
    """
    from bvphoenix.db.models.user_sessions import ENROLMENT_SESSION_SECONDS
    from bvphoenix.services import sessions as sessions_svc

    session = await sessions_svc.start_enrolment_session(
        db, user=user, user_agent=request.headers.get("user-agent")
    )
    token = issue_access_token(
        subject_id=user.subject_id,
        email=user.email,
        is_admin=user.is_admin,
        ttl_seconds=ENROLMENT_SESSION_SECONDS,
        session_id=session.id,
    )
    set_session_cookie(response, request, token, max_age=ENROLMENT_SESSION_SECONDS)
    return token


async def optional_user(
    request: Request,
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> User | None:
    """Dep used by endpoints that *should* require login when
    ``require_auth_globally`` is on (F12.2d default).

    Anonymous callers receive 401. Authenticated callers see the
    User. Endpoints that genuinely need anonymous access (a2a
    JSON-RPC, transparency stats, shared-link) use :func:`public_user`
    instead.
    """
    user = await _resolve_user_from_creds(request, creds, db)
    if user is None and getattr(request.state, "enrolment_user", None) is not None:
        raise _enrolment_required()
    if user is None:
        from bvphoenix.config import get_settings as _get_settings

        if _get_settings().require_auth_globally:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="authentication required",
                headers={"WWW-Authenticate": "Bearer"},
            )
    return user


async def public_user(
    request: Request,
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> User | None:
    """Dep used by endpoints that intentionally accept anonymous callers.

    Anonymous OK; authenticated returns the User. Use sparingly for
    public-by-design surfaces (a2a, transparency, shared-link, healthz).
    """
    return await _resolve_user_from_creds(request, creds, db)


ASSISTANT_CONFIRMATION_REQUIRED = "assistant_confirmation_required"
ASSISTANT_CONFIRMATION_DETAIL = (
    "the owner of this assistant must confirm, in the AI assistant "
    "settings, that it receives identifying patient data"
)


_REFUSAL_AUDIT_WINDOW_SECONDS = 300


def _is_power_of_ten(n: int) -> bool:
    while n >= 10 and n % 10 == 0:
        n //= 10
    return n == 1


async def refuse_unconfirmed_assistant(
    row: AgentAssistant, *, via: str, request: Request | None = None
) -> None:
    """Refuse an assistant whose owner never confirmed what it receives.

    An assistant is served the data of the patients granted to it as it
    is, identifying data included; nothing is de-identified on the way.
    Assistants created under the old ``deidentify_on_use`` switch were
    told the opposite, so until their owner confirms in the settings
    they get a 403 that names the reason, rather than the data.

    The one check for every way an assistant gets in: its secret and the
    legacy agent JWT here (``via`` ``secret`` / ``agent_jwt``), and the
    in-cluster resolve mcp-http uses at connect time and on every MCP
    request (``via`` ``mcp_resolve``). Each refusal is an audit row,
    written here because the refused request writes nothing else: the
    MCP transport's own audit call carries the same bearer and is
    refused too.
    """
    if row.identifiable_data_acknowledged_at is not None:
        return
    from bvphoenix.middleware.problem_details import problem
    from bvphoenix.services.audit import log_action
    from bvphoenix.services.rate_limit import count_in_window

    # A client retrying in a loop is refused up to 50 times a second per
    # token (mcp-http's limit), which as one row each is millions a day.
    # One row opens each window per (assistant, way in), and one more at
    # the 10th, 100th, 1000th... refusal in it, carrying that count: the
    # signal and its order of magnitude, in a handful of rows.
    n = await count_in_window(
        f"assistant_refused_unconfirmed:{row.id}:{via}", _REFUSAL_AUDIT_WINDOW_SECONDS
    )
    if n == 1 or _is_power_of_ten(n):
        await log_action(
            actor_subject_id=row.owner_subject_id,
            action="ai_assistant.refused_unconfirmed",
            resource_kind="ai_assistant",
            resource_id=row.id,
            request=request,
            metadata={
                "via": via,
                "refusals_in_window": n,
                "window_seconds": _REFUSAL_AUDIT_WINDOW_SECONDS,
            },
        )
    raise problem(
        status.HTTP_403_FORBIDDEN,
        ASSISTANT_CONFIRMATION_REQUIRED,
        ASSISTANT_CONFIRMATION_DETAIL,
        extra={"assistant_id": str(row.id)},
    )


async def _resolve_assistant_secret(
    request: Request,
    db: AsyncSession,
    plaintext_bearer: str,
) -> User | None:
    """Try to authenticate a request as an AI assistant using the
    plaintext per-assistant secret.

    Computes ``sha256(bearer)`` and looks up an active
    ``AgentAssistant`` whose ``client_secret_hash`` matches. On a
    hit, sets the agent context (``request.state.is_agent`` etc.)
    and returns the assistant's owner User; otherwise returns
    ``None`` so the caller can fall through to the next auth path.
    """
    import hashlib as _hashlib

    candidate = plaintext_bearer.strip()
    if not candidate or len(candidate) < 16:
        return None
    secret_hash = _hashlib.sha256(candidate.encode("utf-8")).hexdigest()

    row = (
        await db.execute(
            select(AgentAssistant).where(
                AgentAssistant.client_secret_hash == secret_hash,
                AgentAssistant.is_active.is_(True),
                # Explicit revoked_at gate — operator-fired security
                # event. A row carrying ``revoked_at IS NOT NULL`` is
                # never honoured even if ``is_active`` was flipped
                # back to True by mistake.
                AgentAssistant.revoked_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    await refuse_unconfirmed_assistant(row, via="secret", request=request)

    owner = (
        await db.execute(select(User).where(User.subject_id == row.owner_subject_id))
    ).scalar_one_or_none()
    if owner is None:
        return None

    allowed_patient_rows = (
        await db.execute(
            select(AgentAssistantPatient.patient_id).where(
                AgentAssistantPatient.assistant_id == row.id
            )
        )
    ).all()
    request.state.agent_token = None
    request.state.agent_assistant_id = row.id
    request.state.agent_patient_ids = {pid for (pid,) in allowed_patient_rows}
    request.state.agent_scope = list(row.permissions or [])
    request.state.is_agent = True
    await set_current_subject(db, str(owner.subject_id))
    return owner


async def _resolve_credential(
    request: Request,
    creds: HTTPAuthorizationCredentials,
    db: AsyncSession,
) -> User | None:
    """Internal: parse a bearer credential into a User row.

    Three paths share this entry point:

    1. **Standard phoenix JWT** — ``decode_token`` succeeds against
       the local signing secret; the row is loaded from
       ``users.subject_id``.
    2. **Per-assistant client_secret** — the bearer is the plaintext
       secret minted by ``POST /api/ai-assistants``. We sha256 it
       and look the assistant up by ``client_secret_hash``; on a
       hit (with ``is_active = true``) the request is promoted to
       an agent context with the assistant's owner / scope / patient
       set.
    3. **Anonymous** — neither path matches; we return ``None`` and
       let the upstream dep decide whether 401 or "ok, public" is
       the right answer.
    """
    payload = decode_token(creds.credentials)

    # If the bearer is not a phoenix JWT, try matching it against the
    # per-assistant secrets table before giving up. This is the
    # machine-to-machine path used by Claude.ai and any other MCP
    # client.
    if payload is None:
        promoted = await _resolve_assistant_secret(request, db, creds.credentials)
        return promoted

    # ADR 0016: every JWT minted by the backend carries ``jti``. If the
    # caller presents a token whose ``jti`` is in ``revoked_tokens``,
    # treat it as anonymous (the higher-level dep will 401). Tokens
    # without ``jti`` (legacy / pre-migration) bypass this gate.
    if payload.jti is not None:
        revoked = (
            await db.execute(select(RevokedToken.jti).where(RevokedToken.jti == payload.jti))
        ).first()
        if revoked is not None:
            return None

    if payload.typ == "agent":
        # Legacy local-token agents (pre v2.1.11). Kept around so
        # already-issued JWTs do not break overnight; new assistants
        # always go through the bearer-hash path above.
        if payload.owner_subject_id is None:
            return None
        owner = (
            await db.execute(select(User).where(User.subject_id == payload.owner_subject_id))
        ).scalar_one_or_none()
        if owner is None:
            return None

        token_hash = hash_agent_token(creds.credentials)
        local_row = (
            await db.execute(select(AgentToken).where(AgentToken.token_hash == token_hash))
        ).scalar_one_or_none()
        if local_row is None:
            return None
        if local_row.revoked_at is not None or local_row.expires_at <= datetime.now(UTC):
            return None
        assistant_id = local_row.assistant_id
        # The same door as the secret path: an assistant paused, revoked
        # or never confirmed by its owner is not let in through an old
        # token either.
        assistant = (
            await db.execute(select(AgentAssistant).where(AgentAssistant.id == assistant_id))
        ).scalar_one_or_none()
        if assistant is None or not assistant.is_active or assistant.revoked_at is not None:
            return None
        await refuse_unconfirmed_assistant(assistant, via="agent_jwt", request=request)
        request.state.agent_token = local_row

        allowed_patient_rows = (
            await db.execute(
                select(AgentAssistantPatient.patient_id).where(
                    AgentAssistantPatient.assistant_id == assistant_id
                )
            )
        ).all()
        request.state.agent_patient_ids = {pid for (pid,) in allowed_patient_rows}
        request.state.agent_scope = list(payload.scope)
        request.state.is_agent = True
        await set_current_subject(db, str(owner.subject_id))
        return owner

    # Standard user branch.
    user = (
        await db.execute(select(User).where(User.subject_id == payload.subject_id))
    ).scalar_one_or_none()
    if user is not None:
        # The login this token belongs to has to still be usable. The
        # check runs against the user row just read, not against
        # anything stamped at login: an address verified since, an
        # account promoted since, a device revoked from the settings
        # page five seconds ago. That is what lets a session outlive a
        # day without becoming ambient authority.
        #
        # A token with no ``sid`` predates sessions. It is allowed to
        # live out its own ``exp`` rather than logging everyone out at
        # deploy time; the grace ends when those tokens do. Making
        # ``sid`` mandatory is a later, separate change (ADR 0022).
        if payload.sid is not None:
            from bvphoenix.config import get_settings as _settings_for_session
            from bvphoenix.services import sessions as sessions_svc

            outcome = await sessions_svc.check_session(
                db, session_id=payload.sid, user=user, settings=_settings_for_session()
            )
            if not outcome.ok:
                logger.info(
                    "session %s refused for subject %s: %s",
                    payload.sid,
                    user.subject_id,
                    outcome.reason,
                )
                return None
            if outcome.restricted:
                # An ``mfa_enrolment`` session (migration 0052). It does
                # not resolve to a user here, so every route that has not
                # opted in sees an anonymous caller: forgetting to guard a
                # route cannot open it to a password-only admin. The user
                # is parked for ``require_user_or_enrolment``, the one
                # dependency that accepts it, and ``optional_user`` turns
                # it into a 403 the client can act on.
                request.state.session_id = outcome.session.id
                request.state.enrolment_user = user
                await set_current_subject(db, str(user.subject_id))
                return None
            if outcome.session is not None:
                # Published so a handler can act on *this* login —
                # logout revokes it, and the settings page marks it as
                # the current device so somebody cannot lock themselves
                # out by revoking the session they are looking at.
                request.state.session_id = outcome.session.id
                slid = await sessions_svc.touch_session(outcome.session)
                if slid and getattr(request.state, "credential_from_cookie", False):
                    # The deadline moved, so the cookie has to move with
                    # it (ADR 0022 §4): same ``sid``, new ``jti``, a life
                    # bounded by the slid deadline and the token ceiling.
                    # Written onto the response by
                    # ``middleware.session_renewal``, because a
                    # dependency has no response of its own to set it on.
                    ttl = sessions_svc.renewed_token_ttl_seconds(outcome.session)
                    request.state.renewed_session_cookie = (
                        issue_access_token(
                            subject_id=user.subject_id,
                            email=user.email,
                            is_admin=user.is_admin,
                            ttl_seconds=ttl,
                            session_id=outcome.session.id,
                        ),
                        ttl,
                    )

        # Bind the RLS principal so migration 0009's policies see the caller.
        await set_current_subject(db, str(user.subject_id))
        return user

    # Shared-link branch: tokens minted by ``/api/shared/{token}/verify``
    # carry ``sub = PUBLIC_SUBJECT_ID`` and a ``grant_id`` claim. Public
    # has a row in ``subjects`` but never in ``users`` (it's a synthetic
    # principal), so the SELECT above returns None. We synthesize a
    # transient User the rest of the auth chain can read — the
    # permission layer will resolve real access via the grant matching
    # ``grantee_subject_id = public`` later on.
    if payload.grant_id is not None:
        grant = (
            await db.execute(select(Grant).where(Grant.id == payload.grant_id))
        ).scalar_one_or_none()
        now = datetime.now(UTC)
        if grant is None or grant.revoked_at is not None:
            return None
        if grant.valid_from > now:
            return None
        if grant.valid_until is not None and grant.valid_until < now:
            return None
        # A link that has been turned into account access (claimed, or
        # bound to an account) is no longer a guest credential, and
        # neither is any guest session it minted before that: the grant
        # now belongs to a person, and whoever else still holds a copy of
        # the link or of its 1-hour cookie must not keep reading the
        # record as that person's guest. Checked per request, against the
        # link row, so a conversion takes effect on the very next call.
        if payload.share_link_id is not None:
            link_claimed_at = (
                await db.execute(
                    select(ShareLink.claimed_at).where(ShareLink.id == payload.share_link_id)
                )
            ).first()
            if link_claimed_at is None or link_claimed_at[0] is not None:
                return None
        synthetic = User(
            subject_id=payload.subject_id,
            email=payload.email or "shared-link",
            is_admin=False,
            # SQLAlchemy server_default='true' on the column only kicks
            # in when a row is INSERTed and reloaded; an unpersisted
            # instance keeps ``is_active=None``, which ``require_user``
            # reads as ``not None == True`` and rejects the session
            # with ``403 account_blocked``. Pin it so share-link
            # sessions reach endpoints that go through ``require_user``
            # (care-timeline, provenance, …), not just the
            # ``optional_user`` ones.
            is_active=True,
        )
        # Pin the resolved grant onto the User instance so the
        # downstream visibility filters / permission helpers can scope
        # to the SINGLE grant that minted this JWT, instead of treating
        # every active grant against PUBLIC_SUBJECT_ID as in scope.
        # Without this every share-link session would see every other
        # patient currently shared via link — a cross-patient leak.
        # ``_share_grant`` is a transient attribute on the unmapped
        # synthetic instance; mapped User columns are unaffected.
        synthetic._share_grant = grant  # type: ignore[attr-defined]
        request.state.share_grant = grant
        # Anonymous-link writes are attributed in the versioning DAG
        # via ``ActorContext.kind='link'`` and ``share_link_id``. The
        # JWT carries the originating ``share_links.id``; we pin it to
        # the request state so ``versioning_hooks.resolve_actor`` can
        # find it without a DB round-trip.
        if payload.share_link_id is not None:
            request.state.share_link_id = payload.share_link_id
        await set_current_subject(db, str(payload.subject_id))
        return synthetic

    return None


async def require_user(
    user: Annotated[User | None, Depends(optional_user)],
) -> User:
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    # Soft account lock — an admin can flip ``is_active=false`` from
    # the admin dashboard. Existing JWTs are still cryptographically
    # valid but the request is refused so the user effectively
    # disappears from the platform until unblocked. Admins are still
    # allowed through so they can't lock themselves out.
    if not getattr(user, "is_active", True) and not user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error": "account_blocked",
                "reason": getattr(user, "blocked_reason", None),
            },
        )
    return user


async def require_admin(
    request: Request,
    user: Annotated[User, Depends(require_user)],
) -> User:
    # Agent tokens can never satisfy admin gates, even if the owner is
    # an admin. This prevents a leaked agent credential from being
    # used to perform destructive account-wide operations.
    if getattr(request.state, "is_agent", False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="admin actions require a user session"
        )
    if not user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="admin required")
    return user


def require_admin_or_scoped_agent(scope: str):
    """Admin gate with an explicit, opt-in agent carve-out.

    ``require_admin`` hard-refuses agent tokens so a leaked credential
    cannot reach destructive account-wide operations. Some admin surfaces
    are deliberately agent-operable though (MCP-GUI parity for
    non-destructive maintenance like embedding backfills): for those, the
    operator grants the assistant a dedicated *sensitive* scope and the
    backend still requires the token's OWNER to be a platform admin. The
    blast radius of the scope stays bounded to what the gated endpoints
    can do -- never use this for destructive or account-management
    endpoints; those keep ``require_admin``.
    """

    async def _dep(
        request: Request,
        user: Annotated[User, Depends(require_user)],
    ) -> User:
        if not user.is_admin:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="admin required")
        if getattr(request.state, "is_agent", False):
            enforce_agent_scope(request, scope)
        return user

    return _dep


def require_agent_scope(scope: str):
    """Build a dependency that enforces ``scope`` on the calling agent
    token.

    The returned dep resolves only when the caller presents a valid
    agent token *and* its ``scope`` claim contains ``scope``. Use on
    endpoints designed to be invoked by an AI agent on a patient's
    behalf, e.g. ``Depends(require_agent_scope("consultation:write"))``.
    """

    async def _dep(
        request: Request,
        user: Annotated[User, Depends(require_user)],
    ) -> User:
        if not getattr(request.state, "is_agent", False):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="agent token required",
            )
        # Delegated check goes through ``enforce_agent_scope`` so the
        # legacy/canonical alias map applies here too.
        enforce_agent_scope(request, scope)
        return user

    return _dep


def require_scope_if_agent(scope: str):
    """Build a no-arg FastAPI dependency that enforces ``scope`` on
    agent-token requests and is a no-op for human users.

    Use as ``_: None = Depends(require_scope_if_agent("patient:images"))``
    to gate an endpoint without changing its signature for human
    callers. Internally a one-line wrapper around
    :func:`enforce_agent_scope`.
    """

    def _dep(request: Request) -> None:
        enforce_agent_scope(request, scope)

    return _dep


# Bridge between the legacy singular scope catalog (carried by
# already-issued ``agent_assistants.permissions`` rows and still
# referenced by older backend call sites) and the canonical plural
# catalog defined in ``mcp/src/bvmcp/scopes.py``. A scope check
# succeeds when EITHER name is held — both directions.
#
# This mirrors ``mcp/src/bvmcp/auth.py::_SCOPE_ALIASES`` and must stay
# in sync with it; the comment in ``api/ai_assistants.py`` calls out
# the dual-catalog drift the operator-facing UI inherited until
# 2026-05-03. Without normalisation here, a token granted only the
# canonical names ("patients:read") gets 403 on every backend gate
# that still asks for the singular legacy name ("patient:read"), and
# vice versa — exactly the symptom that surfaced on the prod MCP
# session 2026-05-03.
_LEGACY_SCOPE_ALIASES: dict[str, frozenset[str]] = {
    "patient:read": frozenset({"patients:read"}),
    "patient:write": frozenset({"patients:write"}),
    "patient:images": frozenset({"imaging:read"}),
    "patient:identify": frozenset({"patients:identify"}),
    "consultation:read": frozenset({"events:read", "reports:read"}),
    "consultation:write": frozenset({"events:write", "reports:write"}),
    "documents:download": frozenset({"documents:read"}),
}

# Reverse map for required-side normalisation: when a legacy required
# scope has a single canonical replacement we can substitute it; the
# multi-target legacy aliases (``consultation:*``) are kept as-is and
# resolved owner-side via expansion.
_LEGACY_TO_CANONICAL: dict[str, str] = {
    legacy: next(iter(canonical))
    for legacy, canonical in _LEGACY_SCOPE_ALIASES.items()
    if len(canonical) == 1
}


def _expand_owned_scopes(scopes: set[str]) -> set[str]:
    """Add the canonical implications of every legacy scope held by
    the agent. ``patient:read`` adds ``patients:read``,
    ``consultation:write`` adds ``events:write`` and ``reports:write``,
    etc. The original names are preserved so logging stays truthful."""
    expanded = set(scopes)
    for s in scopes:
        if s in _LEGACY_SCOPE_ALIASES:
            expanded.update(_LEGACY_SCOPE_ALIASES[s])
    return expanded


def enforce_agent_scope(request: Request, *required_scopes: str) -> None:
    """Refuse the request when an agent token does not carry at least
    one of ``required_scopes``.

    No-op when the caller is a human user. Raises ``HTTPException(403)``
    otherwise.

    Use as a function-call gate at the top of an endpoint when you want
    fine-grained capability control on top of
    ``enforce_agent_patient_scope`` (which only handles the patient
    invariant). Multiple ``required_scopes`` are OR-ed: pass them when
    an endpoint accepts more than one capability flavour
    (e.g. ``enforce_agent_scope(request, "studies:write_metadata",
    "patient:full")``).

    Both legacy singular names ("patient:read") and the canonical
    plural names ("patients:read") are accepted on either side via
    :data:`_LEGACY_SCOPE_ALIASES`. New call sites should pass the
    canonical names.

    Counterpart to ``require_agent_scope``: the latter MANDATES an
    agent token, this one is a no-op for humans which is what you
    want for endpoints that serve both audiences.
    """
    if not getattr(request.state, "is_agent", False):
        return
    owned = _expand_owned_scopes(set(getattr(request.state, "agent_scope", []) or []))
    for required in required_scopes:
        if required in owned:
            return
        canonical = _LEGACY_TO_CANONICAL.get(required)
        if canonical is not None and canonical in owned:
            return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=("agent token missing required scope: " + " or ".join(sorted(required_scopes))),
    )


def enforce_agent_patient_scope(
    request: Request,
    patient_id: uuid.UUID | None,
    *,
    scope: str | None = None,
) -> None:
    """Refuse the request when an agent token's assistant has not been
    explicitly granted access to ``patient_id``.

    No-op when:

    * the caller is a human user (``request.state.is_agent`` is False
      or unset);
    * the request does not resolve to a specific patient
      (``patient_id is None``).

    Raises ``HTTPException(403)`` otherwise. Call this at the top of
    any patient-scoped endpoint right after the target patient has
    been loaded from the DB, so a leaked token cannot traverse across
    fascicoli even if the owner's broader human permissions would
    allow it.

    Optional ``scope``: if provided, also enforce that the agent
    token's ``scope`` claim contains it (via :func:`enforce_agent_scope`).
    Use this to combine the per-patient invariant with a capability
    check in one call: ``enforce_agent_patient_scope(req, pid,
    scope="patient:read")``.

    The allowed patient set is loaded once per request in
    ``_resolve_user`` (the agent branch) and cached on
    ``request.state.agent_patient_ids``. Membership check is O(1).
    """
    if not getattr(request.state, "is_agent", False):
        return
    if patient_id is not None:
        allowed: set[uuid.UUID] | None = getattr(request.state, "agent_patient_ids", None)
        if allowed is None or patient_id not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="agent token is not authorised for this patient",
            )
    if scope is not None:
        enforce_agent_scope(request, scope)


async def active_share_grant(
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> Grant | None:
    """Return the share-link ``Grant`` encoded in the caller's token, if any.

    Returns ``None`` when the request isn't share-link-authenticated (the
    token has no ``grant_id`` claim, or there's no token at all). Routes
    use this to decide whether grant-scoped transforms like DICOM
    de-identification apply.
    """
    if creds is None:
        return None
    payload = decode_token(creds.credentials)
    if payload is None or payload.grant_id is None:
        return None
    return (
        await db.execute(select(Grant).where(Grant.id == payload.grant_id))
    ).scalar_one_or_none()
