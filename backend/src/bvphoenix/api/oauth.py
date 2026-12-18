"""HTTP adapter of the OAuth 2.1 authorization server (ADR 0024).

The rules live in :mod:`bvphoenix.services.oauth_server`; this module
parses requests, commits, and answers in the shape each RFC asks for.

Unauthenticated routes, and what protects each one instead:

* ``POST /oauth/register``: rate limit per network origin
  (``OAUTH_REGISTER_LIMIT``); it creates a client that can do nothing
  until a logged-in person approves it.
* ``GET /oauth/authorize``: rate limit per origin; it stores a request
  that expires in ``oauth_authorization_ttl_seconds`` and grants nothing.
* ``POST /oauth/token``: rate limit per origin; a code is useless
  without the PKCE verifier only the client that asked for it holds.

The consent routes (``/oauth/requests/...``) need a person's session:
an assistant's bearer is refused there, whatever it holds, because an
assistant must not approve assistants. The session cookie is
``SameSite=Lax``, so a page on another site cannot submit an approval
with it.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException

from bvphoenix.auth import require_user
from bvphoenix.config import get_settings
from bvphoenix.db.models import User
from bvphoenix.db.session import get_db
from bvphoenix.middleware.problem_details import problem
from bvphoenix.services import oauth_server
from bvphoenix.services.audit import log_action
from bvphoenix.services.rate_limit import (
    OAUTH_AUTHORIZE_LIMIT,
    OAUTH_REGISTER_LIMIT,
    OAUTH_TOKEN_LIMIT,
    limiter,
)

router = APIRouter(prefix="/oauth", tags=["oauth"])

_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def _oauth_error(exc: oauth_server.OAuthError, status_code: int = 400) -> JSONResponse:
    return JSONResponse(
        {"error": exc.code.value, "error_description": exc.description},
        status_code=status_code,
        headers=_NO_STORE,
    )


async def _form_or_json(request: Request) -> dict[str, str]:
    """RFC 6749 bodies are form-encoded; a few hosts send JSON."""
    content_type = request.headers.get("content-type", "")
    if content_type.startswith("application/json"):
        try:
            body = await request.json()
        except ValueError:
            return {}
        if not isinstance(body, dict):
            return {}
        return {str(k): str(v) for k, v in body.items() if isinstance(v, str)}
    form = await request.form()
    return {k: v for k, v in form.items() if isinstance(v, str)}


async def require_person(request: Request, user: Annotated[User, Depends(require_user)]) -> User:
    if getattr(request.state, "is_agent", False):
        raise problem(
            status.HTTP_403_FORBIDDEN,
            "person_required",
            "connecting an assistant is decided by a person, not by an assistant",
        )
    return user


# ---------- registration ----------


@router.post("/register", status_code=status.HTTP_201_CREATED)
@limiter.limit(OAUTH_REGISTER_LIMIT)
async def register(request: Request, db: Annotated[AsyncSession, Depends(get_db)]) -> Any:
    try:
        metadata = await request.json()
    except ValueError:
        metadata = None
    if not isinstance(metadata, dict):
        return _oauth_error(
            oauth_server.OAuthError(
                oauth_server.OAuthErrorCode.INVALID_CLIENT_METADATA, "a JSON object is required"
            )
        )
    try:
        client = await oauth_server.register_client(db, metadata)
    except oauth_server.OAuthError as exc:
        await db.rollback()
        return _oauth_error(exc)
    await db.commit()
    return JSONResponse(
        {
            "client_id": client.client_id,
            "client_id_issued_at": client.client_id_issued_at,
            "client_name": client.client_name,
            "redirect_uris": client.redirect_uris,
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        },
        status_code=status.HTTP_201_CREATED,
        headers=_NO_STORE,
    )


# ---------- authorization ----------


@router.get("/authorize")
@limiter.limit(OAUTH_AUTHORIZE_LIMIT)
async def authorize(request: Request, db: Annotated[AsyncSession, Depends(get_db)]) -> Any:
    settings = get_settings()
    params = dict(request.query_params.items())
    try:
        row = await oauth_server.open_authorization(db, settings, params)
    except oauth_server.OAuthError as exc:
        await db.rollback()
        target = exc.redirect_target()
        if target is not None:
            return RedirectResponse(target, status_code=status.HTTP_302_FOUND)
        return _oauth_error(exc)
    await db.commit()
    return RedirectResponse(
        oauth_server.consent_url(settings, row.id), status_code=status.HTTP_302_FOUND
    )


@router.post("/token")
@limiter.limit(OAUTH_TOKEN_LIMIT)
async def token(request: Request, db: Annotated[AsyncSession, Depends(get_db)]) -> Any:
    form = await _form_or_json(request)
    try:
        issued = await oauth_server.redeem_code(db, get_settings(), form)
    except oauth_server.OAuthError as exc:
        # Committed on purpose: a code that failed verification stays
        # spent, and a replay's revocation must hold.
        await db.commit()
        return _oauth_error(exc)
    await db.commit()
    return JSONResponse(
        {
            "access_token": issued.access_token,
            "token_type": "Bearer",
            "expires_in": issued.expires_in,
            "scope": " ".join(issued.scope),
        },
        headers=_NO_STORE,
    )


# ---------- consent ----------


class ConsentAssistantOut(BaseModel):
    id: str
    label: str
    permissions: list[str]
    patient_ids: list[str]


class ConsentRequestOut(BaseModel):
    client_name: str
    # Where the browser goes after the decision: the one fact a person
    # can check against the host they think they are connecting.
    redirect_host: str
    requested_scopes: list[str]
    expires_at: str
    assistant: ConsentAssistantOut | None


class ConsentApproveIn(BaseModel):
    label: str = Field(min_length=1, max_length=255)
    scopes: list[str] = Field(min_length=1)
    patient_ids: list[uuid.UUID] = Field(default_factory=list)
    acknowledges_identifiable_data: bool


class ConsentDecisionOut(BaseModel):
    redirect_to: str


def _nothing_to_decide() -> HTTPException:
    return problem(
        status.HTTP_404_NOT_FOUND,
        "oauth_request_not_found",
        "this connection request does not exist, has expired, or was already decided",
    )


@router.get("/requests/{authorization_id}", response_model=ConsentRequestOut)
async def get_request(
    authorization_id: uuid.UUID,
    user: Annotated[User, Depends(require_person)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ConsentRequestOut:
    pending = await oauth_server.pending_consent(db, authorization_id, user)
    if pending is None:
        raise _nothing_to_decide()
    assistant = None
    if pending.assistant is not None:
        assistant = ConsentAssistantOut(
            id=str(pending.assistant.id),
            label=pending.assistant.label,
            permissions=list(pending.assistant.permissions or []),
            patient_ids=[str(p) for p in pending.assistant_patient_ids],
        )
    return ConsentRequestOut(
        client_name=pending.client.client_name,
        redirect_host=urlsplit(pending.authorization.redirect_uri).hostname or "",
        requested_scopes=list(pending.authorization.requested_scope or []),
        expires_at=pending.authorization.expires_at.isoformat(),
        assistant=assistant,
    )


@router.post("/requests/{authorization_id}/approve", response_model=ConsentDecisionOut)
async def approve_request(
    authorization_id: uuid.UUID,
    body: ConsentApproveIn,
    request: Request,
    user: Annotated[User, Depends(require_person)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ConsentDecisionOut:
    try:
        approval = await oauth_server.approve(
            db,
            get_settings(),
            authorization_id=authorization_id,
            user=user,
            label=body.label,
            scopes=body.scopes,
            patient_ids=body.patient_ids,
            acknowledges_identifiable_data=body.acknowledges_identifiable_data,
        )
    except oauth_server.ConsentRefused as exc:
        await db.rollback()
        raise problem(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            exc.reason.value,
            "the connection cannot be approved as submitted",
        ) from None
    if approval is None:
        await db.rollback()
        raise _nothing_to_decide()
    await db.commit()
    await log_action(
        actor_subject_id=user.subject_id,
        action="ai_assistant.oauth_connected",
        resource_kind="ai_assistant",
        resource_id=approval.assistant.id,
        request=request,
        metadata={
            "created": approval.created,
            "permissions": list(approval.assistant.permissions or []),
            "patients": len(body.patient_ids),
        },
    )
    await log_action(
        actor_subject_id=user.subject_id,
        action="ai_assistant.identifiable_data_acknowledged",
        resource_kind="ai_assistant",
        resource_id=approval.assistant.id,
        request=request,
        metadata={"at": "oauth_consent"},
    )
    return ConsentDecisionOut(redirect_to=approval.redirect_to)


@router.post("/requests/{authorization_id}/deny", response_model=ConsentDecisionOut)
async def deny_request(
    authorization_id: uuid.UUID,
    request: Request,
    user: Annotated[User, Depends(require_person)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ConsentDecisionOut:
    target = await oauth_server.deny(db, authorization_id=authorization_id)
    if target is None:
        await db.rollback()
        raise _nothing_to_decide()
    await db.commit()
    await log_action(
        actor_subject_id=user.subject_id,
        action="ai_assistant.oauth_denied",
        resource_kind="oauth_authorization",
        resource_id=authorization_id,
        request=request,
    )
    return ConsentDecisionOut(redirect_to=target)


__all__ = ["require_person", "router"]
