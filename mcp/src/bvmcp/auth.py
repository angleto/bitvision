"""Who is calling: the bearer of an MCP request, resolved by the backend.

This server is an OAuth resource server and nothing more (ADR 0024). It
issues no token and holds no credential of its own: it asks the backend
``GET /api/me/scopes`` with the caller's own bearer, exactly as any
client of the REST API would, and the backend answers with the assistant
behind it, or refuses it. The same bearer then goes with every tool call
and the backend enforces the assistant's permissions on each.

The answer is cached per bearer for ``principal_cache_ttl_seconds``
(never past the credential's expiry), and an unknown bearer for
``principal_cache_negative_ttl_seconds``. The cache is a bound LRU of
``principal_cache_max_entries``. A refusal with a stated reason (the
owner has not confirmed what the assistant receives) is not cached, so
confirming takes effect on the next request.

What it does not protect against: within the TTL, a revoked or
re-permissioned assistant still sees its earlier tool list. Its calls
are refused by the backend regardless, which checks every one.
"""

from __future__ import annotations

import enum
import hashlib
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime

import httpx

from bvmcp.config import get_settings
from bvmcp.principal import Principal
from bvmcp.tools.client import backend


class Refusal(enum.Enum):
    """Why a bearer was not accepted, and so what the transport answers."""

    # No credential, or one the backend does not know: 401, the client
    # runs the OAuth flow.
    MISSING = "missing"
    INVALID = "invalid"
    # A known assistant refused for a reason the backend names: 403,
    # running the OAuth flow again would not change it.
    FORBIDDEN = "forbidden"
    # The backend did not answer: 503, retry.
    UNAVAILABLE = "unavailable"


class AuthError(Exception):
    def __init__(self, refusal: Refusal, detail: str, *, slug: str | None = None) -> None:
        super().__init__(detail)
        self.refusal = refusal
        self.detail = detail
        # The backend's problem slug for a FORBIDDEN refusal.
        self.slug = slug


@dataclass(slots=True)
class _Entry:
    principal: Principal | None  # None: the bearer is unknown
    expires_at: float


class PrincipalCache:
    """A bound LRU of resolved bearers, keyed by their SHA-256."""

    def __init__(self, max_entries: int) -> None:
        self._max = max_entries
        self._entries: OrderedDict[str, _Entry] = OrderedDict()

    def get(self, key: str, now: float) -> _Entry | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        if now >= entry.expires_at:
            del self._entries[key]
            return None
        self._entries.move_to_end(key)
        return entry

    def put(self, key: str, entry: _Entry) -> None:
        self._entries[key] = entry
        self._entries.move_to_end(key)
        while len(self._entries) > self._max:
            self._entries.popitem(last=False)

    def __len__(self) -> int:
        return len(self._entries)


_cache: PrincipalCache | None = None


def _principal_cache() -> PrincipalCache:
    global _cache
    if _cache is None:
        _cache = PrincipalCache(get_settings().principal_cache_max_entries)
    return _cache


def reset_principal_cache() -> None:
    global _cache
    _cache = None


def _slug_of(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return "forbidden"
    slug = str(body.get("type", "")).rsplit("/", 1)[-1] if isinstance(body, dict) else ""
    # Echoed into the problem body the transport writes: keep it to the
    # slug alphabet whatever the backend sent.
    return slug if re.fullmatch(r"[a-z0-9_]{1,64}", slug) else "forbidden"


def _principal_from(body: dict, bearer: str) -> Principal | None:
    if not body.get("is_agent"):
        # A person's session token: this surface serves assistants,
        # which a person connects through the OAuth flow.
        return None
    expires_raw = body.get("credential_expires_at")
    return Principal(
        subject_id=str(body.get("subject_id", "")),
        assistant_id=str(body.get("assistant_id") or ""),
        assistant_label=str(body.get("assistant_label") or ""),
        scope=frozenset(body.get("scopes") or ()),
        patient_ids=frozenset(str(p) for p in body.get("patient_ids") or ()),
        bearer=bearer,
        expires_at=datetime.fromisoformat(expires_raw) if expires_raw else None,
    )


async def _ask_backend(bearer: str) -> Principal | None:
    settings = get_settings()
    try:
        resp = await backend().get(
            f"{settings.backend_base_url}/api/me/scopes",
            headers={"Authorization": f"Bearer {bearer}", "Accept": "application/json"},
            timeout=settings.backend_auth_timeout_seconds,
        )
    except httpx.HTTPError as exc:
        raise AuthError(Refusal.UNAVAILABLE, "the backend did not answer") from exc
    if resp.status_code == 200:
        try:
            body = resp.json()
        except ValueError as exc:
            raise AuthError(Refusal.UNAVAILABLE, "the backend answered unreadably") from exc
        return _principal_from(body, bearer) if isinstance(body, dict) else None
    if resp.status_code == 401:
        return None
    if resp.status_code == 403:
        try:
            detail = str(resp.json().get("detail") or "assistant refused")
        except (ValueError, AttributeError):
            detail = "assistant refused"
        raise AuthError(Refusal.FORBIDDEN, detail, slug=_slug_of(resp))
    raise AuthError(Refusal.UNAVAILABLE, f"the backend answered {resp.status_code}")


async def resolve_principal(bearer: str | None) -> Principal:
    """The assistant ``bearer`` belongs to. Raises :class:`AuthError`."""
    if not bearer:
        raise AuthError(Refusal.MISSING, "a bearer token is required")
    settings = get_settings()
    key = hashlib.sha256(bearer.encode("utf-8")).hexdigest()
    cache = _principal_cache()
    now = time.monotonic()
    entry = cache.get(key, now)
    if entry is not None:
        if entry.principal is None:
            raise AuthError(Refusal.INVALID, "the bearer token is not valid")
        return entry.principal

    principal = await _ask_backend(bearer)
    if principal is None:
        cache.put(key, _Entry(None, now + settings.principal_cache_negative_ttl_seconds))
        raise AuthError(Refusal.INVALID, "the bearer token is not valid")
    ttl = settings.principal_cache_ttl_seconds
    if principal.expires_at is not None:
        remaining = (
            principal.expires_at - datetime.now(principal.expires_at.tzinfo)
        ).total_seconds()
        ttl = max(0.0, min(ttl, remaining))
    cache.put(key, _Entry(principal, now + ttl))
    return principal


__all__ = [
    "AuthError",
    "PrincipalCache",
    "Refusal",
    "reset_principal_cache",
    "resolve_principal",
]
