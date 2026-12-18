"""JWT issuance and decoding for the local-password auth path.

Two signing modes are supported:

- **HS256** (default): a single shared secret (``BVP_JWT_SECRET``) is
  used to both sign and verify. Simple, fine for single-node deployments.
- **RS256** (opt-in): set ``BVP_JWT_ALGORITHM=RS256`` and point
  ``BVP_JWT_PRIVATE_KEY_PATH`` / ``BVP_JWT_PUBLIC_KEY_PATH`` at PEM
  files. Asymmetric signing lets verifiers hold only the public key,
  which matters once tokens are consumed by downstream services.

Key material is cached in-process so we don't re-read the PEM on every
request; ``get_settings`` is itself LRU-cached.

Library: PyJWT
--------------
Until 2026-05-21 this module used the ``python-jose`` library. PyJWT
replaces it because (a) python-jose has known unmaintained-library
risk (CVE-2022-29217 algorithm confusion, no maintainer activity for
years) and (b) PyJWT enforces audience / issuer validation by default
when you pass ``audience=`` / ``issuer=`` to ``decode``, whereas the
jose API silently accepts mismatches unless an explicit options dict
overrides it.

Claims minted on every token (RFC 7519)
---------------------------------------
* ``iss`` — issuer, from ``BVP_JWT_ISSUER`` (default ``"bvphoenix"``)
* ``aud`` — audience, from ``BVP_JWT_AUDIENCE`` (default
  ``"bvphoenix-api"``); decode rejects tokens whose ``aud`` does not
  match this exact string.
* ``iat`` — issued-at; informational.
* ``nbf`` — not-before; equal to ``iat``. Defends against clock-skew
  attacks where a future-dated token slips past the ``exp`` check.
* ``exp`` — expiry.
* ``jti`` — unique id used for revocation lookups (ADR 0016).
* ``sub`` — subject id.
* ``typ`` — token type; only ``user`` is minted and accepted.

These are the tokens of people (``/auth/login`` and the share-link
guest session). An AI assistant never holds one: it presents an opaque
access token or its own secret (``services.agent_access``,
``auth.deps``). A JWT carrying ``typ=agent``, which an earlier version
minted for assistants, no longer decodes.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path

import jwt as pyjwt

from bvphoenix.config import get_settings


@dataclass(frozen=True, slots=True)
class TokenPayload:
    subject_id: uuid.UUID
    email: str
    is_admin: bool
    exp: int
    # Optional share-link grant id — set when the token was minted from
    # ``/shared/{token}/verify``. Downstream DICOM download uses it to
    # apply grant-scoped transforms (e.g. de-identification).
    grant_id: uuid.UUID | None = None
    # ``share_links.id`` for tokens minted from ``/shared/{token}/verify``.
    # Used by the versioning layer to attribute writes coming through an
    # anonymous share link with ``ActorContext.kind='link'``; the
    # revision-history UI then renders a "modality A" badge on the
    # commits that originated from this link.
    share_link_id: uuid.UUID | None = None
    # Token *type*: always ``user`` (see the module docstring).
    typ: str = "user"
    # JWT ID (RFC 7519 §4.1.7) used for revocation lookup (ADR 0016).
    # ``None`` only when decoding a legacy token that pre-dates the
    # claim — those still verify cryptographically but cannot be
    # revoked individually.
    jti: uuid.UUID | None = None
    # ``user_sessions.id``: the login this token belongs to, stable
    # across every token minted for it, which is what makes a device
    # revocable from the settings UI. Distinct from ``jti`` on purpose —
    # ``jti`` names one token and rotates, ``sid`` names the session and
    # does not. ``None`` for a token minted before sessions existed, for
    # a share recipient, and for an agent token; the session gate treats
    # those separately rather than failing them.
    sid: uuid.UUID | None = None


@lru_cache(maxsize=4)
def _read_pem(path: str) -> str:
    """Read a PEM key from disk. Cached because ``jwt.encode`` / ``decode``
    re-parses it each call but we don't want re-read it each request."""
    return Path(path).read_text(encoding="utf-8")


def _signing_key() -> str:
    """Return the key material used to *sign* new tokens."""
    s = get_settings()
    if s.jwt_algorithm.upper().startswith(("RS", "ES")):
        if not s.jwt_private_key_path:
            raise RuntimeError(
                f"BVP_JWT_ALGORITHM={s.jwt_algorithm} requires BVP_JWT_PRIVATE_KEY_PATH."
            )
        return _read_pem(s.jwt_private_key_path)
    return s.jwt_secret


def _verification_key() -> str:
    """Return the key material used to *verify* incoming tokens.

    For HS* we reuse the shared secret. For RS*/ES* we prefer the
    explicit public key; if unset we fall back to the private key (PEMs
    from OpenSSL include the public portion, so PyJWT can verify with
    it).
    """
    s = get_settings()
    if s.jwt_algorithm.upper().startswith(("RS", "ES")):
        path = s.jwt_public_key_path or s.jwt_private_key_path
        if not path:
            raise RuntimeError(
                f"BVP_JWT_ALGORITHM={s.jwt_algorithm} requires a public or private key path."
            )
        return _read_pem(path)
    return s.jwt_secret


def _base_claims(now: datetime, ttl_seconds: int) -> dict:
    """Return the set of standard claims we attach to every token we
    mint: ``iss``, ``aud``, ``iat``, ``nbf``, ``exp``. Caller adds the
    type-specific ones on top (``sub``, ``typ``, …)."""
    s = get_settings()
    iat = int(now.timestamp())
    return {
        "iss": s.jwt_issuer,
        "aud": s.jwt_audience,
        "iat": iat,
        "nbf": iat,
        "exp": int((now + timedelta(seconds=ttl_seconds)).timestamp()),
    }


def issue_access_token(
    *,
    subject_id: uuid.UUID,
    email: str,
    is_admin: bool,
    grant_id: uuid.UUID | None = None,
    share_link_id: uuid.UUID | None = None,
    ttl_seconds: int | None = None,
    session_id: uuid.UUID | None = None,
) -> str:
    """Mint a browser-session JWT.

    ``ttl_seconds`` defaults to ``jwt_expires_seconds``. It exists
    because the caller, not this function, knows how long the session it
    is minting should live: a share recipient gets an hour, a signed-in
    person gets whatever their session policy says. Before it existed,
    ``POST /api/shared/{token}/verify`` advertised ``expires_in = 3600``
    and set a one-hour cookie while the token in the same response body
    was valid for twelve hours — the recipient was told one thing and
    handed another.

    ``session_id`` becomes the ``sid`` claim, naming the row in
    ``user_sessions`` that can revoke this token and every successor
    minted for the same session. It is deliberately not the ``jti``:
    ``jti`` identifies one token and is what ``revoked_tokens`` keys on
    (ADR 0016), so re-minting within a session must change it, while the
    thing the user sees in their device list must not.

    A token that carries a grant, a share link, or the public subject is
    a bearer credential for somebody else's record rather than a login,
    and is clamped to the default lifetime whatever the caller asks for.
    The guard lives here rather than in the five call sites because
    getting it wrong at any one of them is silent.
    """
    from bvphoenix.db.models.sharing import PUBLIC_SUBJECT_ID

    s = get_settings()
    ttl = s.jwt_expires_seconds if ttl_seconds is None else int(ttl_seconds)
    is_bearer_for_shared_record = (
        grant_id is not None or share_link_id is not None or subject_id == PUBLIC_SUBJECT_ID
    )
    if is_bearer_for_shared_record:
        ttl = min(ttl, s.jwt_expires_seconds)
    if ttl <= 0:
        raise ValueError("ttl_seconds must be positive")

    now = datetime.now(UTC)
    payload: dict = {
        **_base_claims(now, ttl),
        "sub": str(subject_id),
        "email": email,
        "is_admin": is_admin,
        "typ": "user",
        "jti": str(uuid.uuid4()),
    }
    if session_id is not None:
        payload["sid"] = str(session_id)
    if grant_id is not None:
        payload["grant_id"] = str(grant_id)
    if share_link_id is not None:
        payload["share_link_id"] = str(share_link_id)
    return pyjwt.encode(payload, _signing_key(), algorithm=s.jwt_algorithm)


def decode_token(token: str) -> TokenPayload | None:
    s = get_settings()
    try:
        data = pyjwt.decode(
            token,
            _verification_key(),
            algorithms=[s.jwt_algorithm],
            audience=s.jwt_audience,
            issuer=s.jwt_issuer,
            leeway=s.jwt_leeway_seconds,
            options={
                # Pin the require-list so a future PyJWT default change
                # cannot silently relax the validation surface.
                "require": ["exp", "iat", "nbf", "iss", "aud", "sub"],
                "verify_signature": True,
                "verify_exp": True,
                "verify_nbf": True,
                "verify_iat": True,
                "verify_aud": True,
                "verify_iss": True,
            },
        )
    except pyjwt.PyJWTError:
        return None
    try:
        jti_raw = data.get("jti")
        jti = uuid.UUID(jti_raw) if jti_raw else None
        typ = str(data.get("typ", "user"))
        if typ != "user":
            return None
        grant_raw = data.get("grant_id")
        grant_id = uuid.UUID(grant_raw) if grant_raw else None
        share_link_raw = data.get("share_link_id")
        share_link_id = uuid.UUID(share_link_raw) if share_link_raw else None
        sid_raw = data.get("sid")
        sid = uuid.UUID(sid_raw) if sid_raw else None
        return TokenPayload(
            subject_id=uuid.UUID(data["sub"]),
            email=data["email"],
            is_admin=bool(data.get("is_admin", False)),
            exp=int(data["exp"]),
            grant_id=grant_id,
            share_link_id=share_link_id,
            typ="user",
            jti=jti,
            sid=sid,
        )
    except (KeyError, ValueError):
        return None
