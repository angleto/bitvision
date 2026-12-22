"""OAuth 2.1 authorization server for MCP hosts (ADR 0024).

The flow, and where each step lives:

1. The host registers (RFC 7591, :func:`register_client`): a public
   client, no secret, its redirect URIs.
2. The host sends the person's browser to ``/authorize``
   (:func:`open_authorization`). Nothing is granted here: the request is
   validated, stored, and the browser is sent to the consent page.
3. On the consent page the logged-in person sees which host is asking,
   picks the permissions, the patients and the label, confirms that the
   assistant receives identifying data, and approves (:func:`approve`)
   or refuses (:func:`deny`). Approving configures an ``AgentAssistant``
   for this person and this client (a reconnection reconfigures the same
   one) and hands the host a one-time code bound to its PKCE challenge.
4. The host redeems the code at ``/token`` (:func:`redeem_code`) for an
   opaque access token (``services.agent_access``). Redemption is atomic;
   a second redemption of the same code revokes the token the first one
   issued (RFC 6749 s4.1.2), and a new token revokes the assistant's
   previous ones.

What it does not cover: refresh tokens (none: a host whose token
expires asks the person to connect again), client authentication
(every client is public, PKCE S256 is mandatory), and any resource but
the MCP server (RFC 8707: ``resource`` must be ``mcp_public_url``).
The access token is not bound to the client's key: whoever copies it
can use it until it expires or the assistant is revoked.
"""

from __future__ import annotations

import base64
import enum
import hashlib
import ipaddress
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode, urlsplit

from sqlalchemy import delete, exists, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.auth.agent_scopes import is_grantable
from bvphoenix.config import Settings
from bvphoenix.db.models import (
    AgentAssistant,
    AgentAssistantPatient,
    AgentToken,
    OAuthAuthorization,
    OAuthClient,
    Patient,
    User,
)
from bvphoenix.services import agent_access
from bvphoenix.services.permissions import READ_METADATA, can_patient

# Bounds on what one registration may declare. A real host registers one
# or two callbacks; these exist so an anonymous caller cannot store an
# arbitrary amount of data per request.
_MAX_REDIRECT_URIS = 10
_MAX_URI_LENGTH = 2000
_MAX_CLIENT_NAME = 255
# Registrations nobody connected within this window are deleted.
_UNUSED_CLIENT_RETENTION = timedelta(days=1)

# The characters RFC 3986 allows in a URI, minus ``#`` (no fragment).
# A backslash matters most: ``https://evil.example\\@claude.ai/`` has host
# claude.ai for ``urlsplit`` and evil.example for a browser, so the
# consent page would name the wrong site.
_URI = re.compile(r"[A-Za-z0-9\-._~:/?\[\]@!$&'()*+,;=%]+")
# RFC 7636 s4.2: an S256 challenge is the base64url of 32 bytes.
_S256_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")


class OAuthErrorCode(enum.StrEnum):
    """The error codes this server answers with (RFC 6749 s4.1.2.1 and
    s5.2, RFC 7591 s3.2.2, RFC 8707 s2)."""

    INVALID_REQUEST = "invalid_request"
    INVALID_CLIENT = "invalid_client"
    INVALID_GRANT = "invalid_grant"
    UNAUTHORIZED_CLIENT = "unauthorized_client"
    UNSUPPORTED_GRANT_TYPE = "unsupported_grant_type"
    UNSUPPORTED_RESPONSE_TYPE = "unsupported_response_type"
    ACCESS_DENIED = "access_denied"
    INVALID_TARGET = "invalid_target"
    INVALID_REDIRECT_URI = "invalid_redirect_uri"
    INVALID_CLIENT_METADATA = "invalid_client_metadata"


class OAuthError(Exception):
    """A refusal in the shape RFC 6749 gives it.

    ``redirect_uri`` is set only once the client and its redirect URI
    have been validated: before that, an error is answered to the
    browser directly, never sent to an unverified address (RFC 6749
    s4.1.2.1).
    """

    def __init__(
        self,
        code: OAuthErrorCode,
        description: str,
        *,
        redirect_uri: str | None = None,
        state: str | None = None,
    ) -> None:
        super().__init__(description)
        self.code = code
        self.description = description
        self.redirect_uri = redirect_uri
        self.state = state

    def redirect_target(self) -> str | None:
        if self.redirect_uri is None:
            return None
        return _with_query(
            self.redirect_uri,
            {"error": self.code.value, "error_description": self.description, "state": self.state},
        )


class ConsentRefusal(enum.StrEnum):
    IDENTIFIABLE_DATA_NOT_ACKNOWLEDGED = "identifiable_data_not_acknowledged"
    SCOPE_NOT_GRANTABLE = "scope_not_grantable"
    LABEL_REQUIRED = "label_required"
    PATIENT_NOT_SHAREABLE = "patient_not_shareable"


class ConsentRefused(Exception):
    """The person's decision cannot be applied as submitted. Answered to
    the consent page, never to the client."""

    def __init__(self, reason: ConsentRefusal) -> None:
        super().__init__(reason.value)
        self.reason = reason


# ---------- helpers ----------


def _with_query(uri: str, params: dict[str, str | None]) -> str:
    query = urlencode({k: v for k, v in params.items() if v is not None})
    return f"{uri}{'&' if '?' in uri else '?'}{query}"


def acceptable_redirect_uri(uri: str) -> bool:
    """HTTPS anywhere, or HTTP on a loopback address with any port
    (RFC 8252 s7.3). Parsed, never prefix-matched: ``http://localhost.evil``
    and ``https://`` with no host are refused, and so are a fragment
    (RFC 6749 s3.1.2) and any character a URI cannot hold."""
    if len(uri) > _MAX_URI_LENGTH or not _URI.fullmatch(uri):
        return False
    try:
        parts = urlsplit(uri)
    except ValueError:
        return False
    if parts.fragment or not parts.hostname:
        return False
    if parts.scheme == "https":
        return True
    if parts.scheme != "http":
        return False
    if parts.hostname == "localhost":
        return True
    try:
        return ipaddress.ip_address(parts.hostname).is_loopback
    except ValueError:
        return False


def _pkce_matches(verifier: str, challenge: str) -> bool:
    digest = hashlib.sha256(verifier.encode("ascii", errors="strict")).digest()
    expected = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return secrets.compare_digest(expected, challenge)


def _new_assistant_client_id() -> str:
    return f"bvp_agt_{uuid.uuid4().hex}"


# ---------- discovery ----------


def authorization_server_metadata(settings: Settings, scopes_supported: list[str]) -> dict:
    """RFC 8414 metadata. ``scopes_supported`` must not be empty: a host
    that reads an empty list gives up before registering (measured on
    claude.ai by Kiwiprocess)."""
    issuer = settings.oauth_issuer.rstrip("/")
    return {
        "issuer": issuer,
        "authorization_endpoint": f"{issuer}/api/oauth/authorize",
        "token_endpoint": f"{issuer}/api/oauth/token",
        "registration_endpoint": f"{issuer}/api/oauth/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": scopes_supported,
        "service_documentation": settings.frontend_base_url.rstrip("/"),
    }


# ---------- 1. registration ----------


@dataclass(frozen=True, slots=True)
class RegisteredClient:
    client_id: str
    client_name: str
    redirect_uris: list[str]
    client_id_issued_at: int


async def register_client(db: AsyncSession, metadata: dict) -> RegisteredClient:
    """Register a public client from its RFC 7591 metadata."""
    uris = metadata.get("redirect_uris")
    if not isinstance(uris, list) or not uris or len(uris) > _MAX_REDIRECT_URIS:
        raise OAuthError(
            OAuthErrorCode.INVALID_REDIRECT_URI,
            f"redirect_uris must list 1 to {_MAX_REDIRECT_URIS} URIs",
        )
    for uri in uris:
        if not isinstance(uri, str) or not acceptable_redirect_uri(uri):
            raise OAuthError(
                OAuthErrorCode.INVALID_REDIRECT_URI,
                "each redirect URI must be https, or http on a loopback address",
            )
    # Absent or null is registered as ``none`` and answered so (RFC 7591
    # s3.2.1 lets the server choose the values it registers); a client
    # asking explicitly for a secret is refused, since it would expect one.
    auth_method = metadata.get("token_endpoint_auth_method") or "none"
    if auth_method != "none":
        raise OAuthError(
            OAuthErrorCode.INVALID_CLIENT_METADATA,
            "only public clients are registered (token_endpoint_auth_method=none, with PKCE)",
        )
    response_types = metadata.get("response_types", ["code"])
    if not isinstance(response_types, list) or "code" not in response_types:
        raise OAuthError(OAuthErrorCode.INVALID_CLIENT_METADATA, "response_types must include code")
    name = metadata.get("client_name")
    if isinstance(name, str) and not name.isprintable():
        # Shown to the person who decides: no control, bidirectional or
        # surrogate character (Postgres refuses NUL and surrogates too).
        raise OAuthError(OAuthErrorCode.INVALID_CLIENT_METADATA, "client_name must be printable")
    client_name = (name if isinstance(name, str) and name.strip() else "MCP client")[
        :_MAX_CLIENT_NAME
    ]

    await _prune(db)
    client = OAuthClient(
        client_id=f"bvp_cli_{secrets.token_hex(16)}",
        client_name=client_name.strip(),
        redirect_uris=list(uris),
    )
    db.add(client)
    await db.flush()
    return RegisteredClient(
        client_id=client.client_id,
        client_name=client.client_name,
        redirect_uris=list(client.redirect_uris),
        client_id_issued_at=int(datetime.now(UTC).timestamp()),
    )


async def _prune(db: AsyncSession) -> None:
    """Delete expired authorizations, and registrations older than a day
    that no assistant and no authorization refers to.

    An authorization whose token is still live is kept past its expiry:
    it is what links a replayed code to the token to revoke."""
    now = datetime.now(UTC)
    live_token = exists().where(
        AgentToken.id == OAuthAuthorization.token_id,
        AgentToken.revoked_at.is_(None),
        AgentToken.expires_at > now,
    )
    await db.execute(
        delete(OAuthAuthorization).where(OAuthAuthorization.expires_at < now, ~live_token)
    )
    referenced = exists().where(AgentAssistant.oauth_client_id == OAuthClient.client_id)
    pending = exists().where(OAuthAuthorization.client_id == OAuthClient.client_id)
    await db.execute(
        delete(OAuthClient).where(
            OAuthClient.created_at < now - _UNUSED_CLIENT_RETENTION, ~referenced, ~pending
        )
    )


# ---------- 2. authorization request ----------


async def open_authorization(
    db: AsyncSession, settings: Settings, params: dict[str, str]
) -> OAuthAuthorization:
    """Validate an ``/authorize`` request and store it for the consent
    page. Raises :class:`OAuthError`; its ``redirect_uri`` is set only
    when the client and the URI have been verified."""
    client_id = params.get("client_id", "")
    # A NUL cannot be in a stored id, and Postgres raises on one.
    known = client_id and "\x00" not in client_id
    client = await db.get(OAuthClient, client_id) if known else None
    if client is None:
        raise OAuthError(OAuthErrorCode.INVALID_REQUEST, "unknown client_id")

    redirect_uri = params.get("redirect_uri")
    if redirect_uri is None and len(client.redirect_uris) == 1:
        redirect_uri = client.redirect_uris[0]
    if redirect_uri not in client.redirect_uris:
        raise OAuthError(
            OAuthErrorCode.INVALID_REQUEST, "redirect_uri is not registered for this client"
        )

    state = params.get("state")
    if state is not None and "\x00" in state:
        # Refused without echoing it: it cannot be stored.
        raise OAuthError(
            OAuthErrorCode.INVALID_REQUEST, "state holds a NUL", redirect_uri=redirect_uri
        )

    def refuse(code: OAuthErrorCode, description: str) -> OAuthError:
        return OAuthError(code, description, redirect_uri=redirect_uri, state=state)

    if params.get("response_type") != "code":
        raise refuse(OAuthErrorCode.UNSUPPORTED_RESPONSE_TYPE, "response_type must be code")
    challenge = params.get("code_challenge", "")
    if params.get("code_challenge_method") != "S256" or not _S256_CHALLENGE.fullmatch(challenge):
        raise refuse(
            OAuthErrorCode.INVALID_REQUEST,
            "PKCE is required: code_challenge with method S256, 43 base64url characters",
        )
    resource = params.get("resource") or settings.mcp_public_url
    if resource.rstrip("/") != settings.mcp_public_url.rstrip("/"):
        raise refuse(OAuthErrorCode.INVALID_TARGET, "this server issues tokens for its MCP only")
    requested = [s for s in params.get("scope", "").split() if is_grantable(s)]

    await _prune(db)
    row = OAuthAuthorization(
        client_id=client.client_id,
        redirect_uri=redirect_uri,
        state=state,
        code_challenge=challenge,
        resource=settings.mcp_public_url.rstrip("/"),
        requested_scope=sorted(set(requested)),
        expires_at=datetime.now(UTC) + timedelta(seconds=settings.oauth_authorization_ttl_seconds),
    )
    db.add(row)
    await db.flush()
    return row


def consent_url(settings: Settings, authorization_id: uuid.UUID) -> str:
    return _with_query(
        f"{settings.frontend_base_url.rstrip('/')}/connect/assistant",
        {"request": str(authorization_id)},
    )


# ---------- 3. the person's decision ----------


@dataclass(frozen=True, slots=True)
class PendingConsent:
    authorization: OAuthAuthorization
    client: OAuthClient
    # The assistant this person already configured for this client, if
    # any: the consent page preselects its settings.
    assistant: AgentAssistant | None
    assistant_patient_ids: list[uuid.UUID]


async def _pending(
    db: AsyncSession, authorization_id: uuid.UUID, *, for_update: bool = False
) -> OAuthAuthorization | None:
    stmt = select(OAuthAuthorization).where(OAuthAuthorization.id == authorization_id)
    if for_update:
        stmt = stmt.with_for_update()
    row = (await db.execute(stmt)).scalar_one_or_none()
    if row is None or row.decided_at is not None or row.expires_at <= datetime.now(UTC):
        return None
    return row


async def _existing_assistant(
    db: AsyncSession, *, owner: User, client_id: str
) -> AgentAssistant | None:
    return (
        await db.execute(
            select(AgentAssistant)
            .where(
                AgentAssistant.owner_subject_id == owner.subject_id,
                AgentAssistant.oauth_client_id == client_id,
                AgentAssistant.revoked_at.is_(None),
                AgentAssistant.deleted_at.is_(None),
            )
            .order_by(AgentAssistant.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def pending_consent(
    db: AsyncSession, authorization_id: uuid.UUID, user: User
) -> PendingConsent | None:
    """What the consent page shows, or ``None`` when there is nothing to
    decide (unknown, expired, already decided)."""
    row = await _pending(db, authorization_id)
    if row is None:
        return None
    client = await db.get(OAuthClient, row.client_id)
    if client is None:
        return None
    assistant = await _existing_assistant(db, owner=user, client_id=client.client_id)
    patient_ids: list[uuid.UUID] = []
    if assistant is not None:
        patient_ids = list(
            (
                await db.execute(
                    select(AgentAssistantPatient.patient_id).where(
                        AgentAssistantPatient.assistant_id == assistant.id
                    )
                )
            ).scalars()
        )
    return PendingConsent(row, client, assistant, patient_ids)


@dataclass(frozen=True, slots=True)
class Approval:
    redirect_to: str
    assistant: AgentAssistant
    created: bool


async def approve(
    db: AsyncSession,
    settings: Settings,
    *,
    authorization_id: uuid.UUID,
    user: User,
    label: str,
    scopes: list[str],
    patient_ids: list[uuid.UUID],
    acknowledges_identifiable_data: bool,
) -> Approval | None:
    """Apply the person's approval. ``None`` when there is nothing to
    decide; :class:`ConsentRefused` when the decision is not applicable
    as submitted."""
    row = await _pending(db, authorization_id, for_update=True)
    if row is None:
        return None
    if not acknowledges_identifiable_data:
        raise ConsentRefused(ConsentRefusal.IDENTIFIABLE_DATA_NOT_ACKNOWLEDGED)
    granted = sorted(set(scopes))
    if not granted or not all(is_grantable(s) for s in granted):
        raise ConsentRefused(ConsentRefusal.SCOPE_NOT_GRANTABLE)
    label = label.strip()[:255]
    if not label:
        raise ConsentRefused(ConsentRefusal.LABEL_REQUIRED)

    patients: list[Patient] = []
    for pid in dict.fromkeys(patient_ids):
        patient = await db.get(Patient, pid)
        if patient is None or not await can_patient(
            db, user=user, action=READ_METADATA, patient=patient
        ):
            raise ConsentRefused(ConsentRefusal.PATIENT_NOT_SHAREABLE)
        patients.append(patient)

    now = datetime.now(UTC)
    assistant = await _existing_assistant(db, owner=user, client_id=row.client_id)
    created = assistant is None
    if assistant is None:
        assistant = AgentAssistant(
            owner_subject_id=user.subject_id,
            label=label,
            permissions=granted,
            identifiable_data_acknowledged_at=now,
            client_id=_new_assistant_client_id(),
            oauth_client_id=row.client_id,
            is_active=True,
        )
        db.add(assistant)
        await db.flush()
    else:
        assistant.label = label
        assistant.permissions = granted
        assistant.identifiable_data_acknowledged_at = now
        assistant.is_active = True
        assistant.updated_at = now
        await db.execute(
            delete(AgentAssistantPatient).where(AgentAssistantPatient.assistant_id == assistant.id)
        )
    for patient in patients:
        db.add(
            AgentAssistantPatient(
                assistant_id=assistant.id,
                patient_id=patient.id,
                granted_by_subject_id=user.subject_id,
            )
        )

    code = secrets.token_urlsafe(32)
    row.approved_by_subject_id = user.subject_id
    row.assistant_id = assistant.id
    row.decided_at = now
    row.code_hash = agent_access.hash_token(code)
    row.expires_at = now + timedelta(seconds=settings.oauth_authorization_ttl_seconds)
    await db.flush()
    return Approval(
        redirect_to=_with_query(row.redirect_uri, {"code": code, "state": row.state}),
        assistant=assistant,
        created=created,
    )


async def deny(db: AsyncSession, *, authorization_id: uuid.UUID) -> str | None:
    """Record the refusal and return where to send the browser."""
    row = await _pending(db, authorization_id, for_update=True)
    if row is None:
        return None
    row.decided_at = datetime.now(UTC)
    row.denied = True
    await db.flush()
    return OAuthError(
        OAuthErrorCode.ACCESS_DENIED,
        "the person refused the connection",
        redirect_uri=row.redirect_uri,
        state=row.state,
    ).redirect_target()


# ---------- 4. token ----------


@dataclass(frozen=True, slots=True)
class IssuedToken:
    access_token: str
    expires_in: int
    scope: list[str]
    assistant_id: uuid.UUID


async def redeem_code(db: AsyncSession, settings: Settings, form: dict[str, str]) -> IssuedToken:
    """Exchange an authorization code for an access token."""
    if form.get("grant_type") != "authorization_code":
        raise OAuthError(
            OAuthErrorCode.UNSUPPORTED_GRANT_TYPE, "only authorization_code is supported"
        )
    code = form.get("code", "")
    verifier = form.get("code_verifier", "")
    client_id = form.get("client_id", "")
    if not code or not verifier or not client_id:
        raise OAuthError(
            OAuthErrorCode.INVALID_REQUEST, "code, code_verifier and client_id are required"
        )
    if not code.isascii():
        raise OAuthError(OAuthErrorCode.INVALID_GRANT, "code unknown, expired or already used")

    now = datetime.now(UTC)
    code_hash = agent_access.hash_token(code)
    # Claimed in one statement: two concurrent redemptions cannot both
    # see the code unconsumed.
    row = (
        await db.execute(
            update(OAuthAuthorization)
            .where(
                OAuthAuthorization.code_hash == code_hash,
                OAuthAuthorization.consumed_at.is_(None),
                OAuthAuthorization.denied.is_(False),
                OAuthAuthorization.expires_at > now,
            )
            .values(consumed_at=now)
            .returning(OAuthAuthorization)
        )
    ).scalar_one_or_none()
    if row is None:
        spent = (
            await db.execute(
                select(OAuthAuthorization).where(OAuthAuthorization.code_hash == code_hash)
            )
        ).scalar_one_or_none()
        if spent is not None and spent.consumed_at is not None and spent.token_id is not None:
            # RFC 6749 s4.1.2: a code used twice revokes what it issued.
            await agent_access.revoke_token(db, spent.token_id)
        raise OAuthError(OAuthErrorCode.INVALID_GRANT, "code unknown, expired or already used")

    # Neither value is secret, and ``compare_digest`` raises on non-ASCII.
    if row.client_id != client_id:
        raise OAuthError(OAuthErrorCode.INVALID_GRANT, "code was issued to another client")
    redirect_uri = form.get("redirect_uri")
    if redirect_uri is not None and row.redirect_uri != redirect_uri:
        raise OAuthError(OAuthErrorCode.INVALID_GRANT, "redirect_uri does not match")
    try:
        verified = _pkce_matches(verifier, row.code_challenge)
    except UnicodeEncodeError:
        verified = False
    if not verified:
        raise OAuthError(OAuthErrorCode.INVALID_GRANT, "PKCE verification failed")
    resource = form.get("resource")
    if resource is not None and resource.rstrip("/") != row.resource:
        raise OAuthError(OAuthErrorCode.INVALID_TARGET, "resource does not match the request")

    assistant = await db.get(AgentAssistant, row.assistant_id) if row.assistant_id else None
    if assistant is None or not assistant.is_active or assistant.revoked_at is not None:
        raise OAuthError(OAuthErrorCode.INVALID_GRANT, "the assistant is no longer active")

    raw, token = await agent_access.mint_access_token(
        db, assistant_id=assistant.id, ttl_seconds=settings.oauth_access_token_ttl_seconds
    )
    await agent_access.revoke_tokens(db, assistant_id=assistant.id, keep=token.id)
    row.token_id = token.id
    await db.flush()
    return IssuedToken(
        access_token=raw,
        expires_in=settings.oauth_access_token_ttl_seconds,
        scope=list(assistant.permissions or []),
        assistant_id=assistant.id,
    )


__all__ = [
    "Approval",
    "ConsentRefusal",
    "ConsentRefused",
    "IssuedToken",
    "OAuthError",
    "OAuthErrorCode",
    "PendingConsent",
    "RegisteredClient",
    "acceptable_redirect_uri",
    "approve",
    "authorization_server_metadata",
    "consent_url",
    "deny",
    "open_authorization",
    "pending_consent",
    "redeem_code",
    "register_client",
]
