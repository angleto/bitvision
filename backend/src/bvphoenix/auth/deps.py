"""FastAPI auth dependencies.

- ``optional_user`` — returns the user if a valid token is present, else None.
  Use this for routes that gracefully degrade for anonymous visitors
  (public study browsing, anonymous similarity search). Agent tokens are
  resolved here too: the owning human user is returned and
  ``request.state.agent_token`` is populated with the concrete row so
  downstream scope checks can run.
- ``require_user`` — 401 if not authenticated (user *or* agent).
- ``require_person`` — ``require_user``, refusing assistants and share-link guests.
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
from typing import Annotated, Literal

from fastapi import Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.auth.agent_routes import scopes_for_route
from bvphoenix.auth.assistant_reach import narrow_to_assistant_patients
from bvphoenix.auth.tokens import decode_token, issue_access_token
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
from bvphoenix.services import agent_access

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


# The ways an assistant authenticates, as recorded on a refusal.
AssistantDoor = Literal["secret", "access_token"]

ASSISTANT_ROUTE_NOT_OPEN = "assistant_route_not_open"


def admit_assistant_on_route(request: Request, permissions: list[str]) -> None:
    """Refuse an assistant on a route ``auth.agent_routes`` does not open
    to it, or opens only to a scope it does not hold.

    Runs at the door every assistant comes in through, so a route is
    closed to assistants unless its entry says otherwise: a new route is
    refused until someone decides which permission it needs. A request
    that matched no route has none to check and is refused too.
    """
    from bvphoenix.middleware.problem_details import problem

    route = request.scope.get("route")
    path = getattr(route, "path", None)
    required = scopes_for_route(request.method, path) if path is not None else None
    if required is None:
        logger.warning(
            "assistant refused on a route not open to assistants: %s %s", request.method, path
        )
        raise problem(
            status.HTTP_403_FORBIDDEN,
            ASSISTANT_ROUTE_NOT_OPEN,
            "this operation is reserved to a person and is not open to AI assistants",
            extra={"method": request.method, "route": path},
        )
    if required and required.isdisjoint(permissions):
        raise problem(
            status.HTTP_403_FORBIDDEN,
            "missing_scope",
            "the assistant has not been granted a permission this operation needs",
            extra={"required_scope": sorted(required)},
        )


async def refuse_unconfirmed_assistant(
    row: AgentAssistant, *, via: AssistantDoor, request: Request | None = None
) -> None:
    """Refuse an assistant whose owner never confirmed what it receives.

    An assistant is served the data of the patients granted to it as it
    is, identifying data included; nothing is de-identified on the way.
    Assistants created under the old ``deidentify_on_use`` switch were
    told the opposite, so until their owner confirms in the settings
    they get a 403 that names the reason, rather than the data.

    The one check for every way an assistant gets in (``via``: its
    secret or an OAuth access token). Each refusal is an audit row,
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


async def _enter_as_assistant(
    request: Request,
    db: AsyncSession,
    assistant: AgentAssistant,
    *,
    token: AgentToken | None,
    via: AssistantDoor,
) -> User | None:
    """The one door an AI assistant comes in through, by its secret or by
    an OAuth access token.

    An assistant paused, revoked or never confirmed by its owner is not
    let in. What it may do is read from its row on every request (its
    permissions, its patients), never from the credential, so a change
    in the settings takes effect on the next call.
    """
    if not assistant.is_active or assistant.revoked_at is not None:
        return None
    await refuse_unconfirmed_assistant(assistant, via=via, request=request)
    admit_assistant_on_route(request, assistant.permissions or [])
    owner = (
        await db.execute(select(User).where(User.subject_id == assistant.owner_subject_id))
    ).scalar_one_or_none()
    if owner is None:
        return None
    allowed_patient_rows = (
        await db.execute(
            select(AgentAssistantPatient.patient_id).where(
                AgentAssistantPatient.assistant_id == assistant.id
            )
        )
    ).all()
    request.state.agent_token = token
    request.state.agent_assistant_id = assistant.id
    request.state.agent_patient_ids = {pid for (pid,) in allowed_patient_rows}
    request.state.agent_scope = list(assistant.permissions or [])
    request.state.is_agent = True
    narrow_to_assistant_patients(owner, request.state.agent_patient_ids)
    await set_current_subject(db, str(owner.subject_id))
    return owner


async def _resolve_assistant_secret(
    request: Request,
    db: AsyncSession,
    plaintext_bearer: str,
) -> User | None:
    """Authenticate a request by an assistant's own secret (an assistant
    created by hand in the settings). ``None`` when no assistant has it."""
    candidate = plaintext_bearer.strip()
    if not candidate or len(candidate) < 16:
        return None
    row = (
        await db.execute(
            select(AgentAssistant).where(
                AgentAssistant.client_secret_hash == agent_access.hash_token(candidate)
            )
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    return await _enter_as_assistant(request, db, row, token=None, via="secret")


async def _resolve_access_token(
    request: Request,
    db: AsyncSession,
    raw: str,
) -> User | None:
    """Authenticate a request by an OAuth access token
    (``services.agent_access``). ``None`` when unknown, expired or revoked."""
    token = await agent_access.live_token(db, raw)
    if token is None:
        return None
    assistant = await db.get(AgentAssistant, token.assistant_id)
    if assistant is None:
        return None
    return await _enter_as_assistant(request, db, assistant, token=token, via="access_token")


async def _resolve_credential(
    request: Request,
    creds: HTTPAuthorizationCredentials,
    db: AsyncSession,
) -> User | None:
    """Internal: parse a bearer credential into a User row.

    Four paths share this entry point:

    1. **OAuth access token** (``bvp_at_...``, ADR 0024): issued to an
       MCP host a person approved; resolved to its assistant.
    2. **Standard phoenix JWT** — ``decode_token`` succeeds against
       the local signing secret; the row is loaded from
       ``users.subject_id``.
    3. **Per-assistant secret** — the bearer is the plaintext secret
       minted by ``POST /api/ai-assistants``, looked up by its hash.
    4. **Anonymous** — no path matches; we return ``None`` and let the
       upstream dep decide whether 401 or "ok, public" is the right
       answer.

    Paths 1 and 3 promote the request to an agent context through
    :func:`_enter_as_assistant`.
    """
    if agent_access.is_access_token(creds.credentials):
        return await _resolve_access_token(request, db, creds.credentials)

    payload = decode_token(creds.credentials)

    # Not a phoenix JWT: try the per-assistant secrets before giving up.
    if payload is None:
        return await _resolve_assistant_secret(request, db, creds.credentials)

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


async def require_person(request: Request, user: Annotated[User, Depends(require_user)]) -> User:
    """A person signed in to an account of their own.

    ``require_user`` answers a share link with a synthetic guest, and a
    guest has no account to own an assistant. An assistant never gets
    this far: a route that takes this dependency is not open to
    assistants in ``auth.agent_routes`` (``tests/test_agent_route_map.py``
    keeps it so), and the door refuses it first.
    """
    # Local, as at the other refusals here: ``middleware`` imports ``auth``.
    from bvphoenix.middleware.problem_details import problem

    if getattr(request.state, "share_grant", None) is not None:
        raise problem(
            status.HTTP_403_FORBIDDEN,
            "account_required",
            "a shared link cannot own an assistant; sign in to an account",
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
    behalf, e.g. ``Depends(require_agent_scope("reports:write"))``.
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
        enforce_agent_scope(request, scope)
        return user

    return _dep


def require_scope_if_agent(scope: str):
    """Build a no-arg FastAPI dependency that enforces ``scope`` on
    agent-token requests and is a no-op for human users.

    Use as ``_: None = Depends(require_scope_if_agent("imaging:read"))``
    to gate an endpoint without changing its signature for human
    callers. Internally a one-line wrapper around
    :func:`enforce_agent_scope`.
    """

    def _dep(request: Request) -> None:
        enforce_agent_scope(request, scope)

    return _dep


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
    (e.g. ``enforce_agent_scope(request, "events:write",
    "reports:write")``).

    Every name is an id of the flat catalogue in
    :mod:`bvphoenix.auth.agent_scopes`: holding one never implies
    holding another.

    Counterpart to ``require_agent_scope``: the latter MANDATES an
    agent token, this one is a no-op for humans which is what you
    want for endpoints that serve both audiences.
    """
    if not getattr(request.state, "is_agent", False):
        return
    owned = set(getattr(request.state, "agent_scope", []) or [])
    if any(required in owned for required in required_scopes):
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
    scope="patients:read")``.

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
