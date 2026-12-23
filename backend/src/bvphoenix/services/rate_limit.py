"""Central rate limiter + login lockout.

Public surface:

* ``limiter``: a ``slowapi.Limiter`` used as a decorator on route
  handlers, keyed on the client's network origin. When Redis does not
  answer, the route limits are enforced from process memory and Redis is
  retried; see :func:`build_limiter`.
* ``LOGIN_LIMIT`` / ``REGISTER_LIMIT`` / ``SHARE_VERIFY_LIMIT`` and the
  rest: per-origin budgets used by the routes.
* ``record_login_failure`` / ``clear_login_failures`` / ``is_locked_out``:
  the login lockout, counted per (identity, origin) and per identity.
  Addresses and origins are hashed (sha256) before they become keys.
* ``SlidingWindowRateLimiter``: per-process budgets for the mail-sending
  unauthenticated routes (forgot-password, resend-verification).

Every one of them reads the origin through :func:`client_ip`, which
returns what ``middleware.client_origin`` decided. Nothing here reads a
forwarded header: see that module for why, and for what it does not
protect against.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, status
from slowapi import Limiter

try:
    from redis import asyncio as aioredis  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover — arq pulls redis transitively
    aioredis = None  # type: ignore[assignment]

from bvphoenix.config import get_settings
from bvphoenix.middleware.client_origin import client_ip

logger = logging.getLogger(__name__)

# Default per-IP limits. Tuned for interactive UX (a human signing in)
# while tight enough that credential stuffing becomes expensive.
LOGIN_LIMIT_PER_MINUTE = 5
LOGIN_LIMIT = f"{LOGIN_LIMIT_PER_MINUTE}/minute"
REGISTER_LIMIT = "3/minute"
SHARE_VERIFY_LIMIT = "10/minute"
# The OAuth endpoints an MCP host calls without credentials (ADR 0024).
# A host registers once per connector and runs authorize + token once
# per connection; a person retrying a failed connection does it a few
# times. Registration writes a row per call, so it is the tightest.
OAUTH_REGISTER_LIMIT = "10/minute"
OAUTH_AUTHORIZE_LIMIT = "30/minute"
OAUTH_TOKEN_LIMIT = "30/minute"
# Turning a share link into account access: creating an account from it
# (claim), attaching it to the signed-in account (bind), or signing in
# from the guest session to attach it (attach). Each creates an account
# or moves a grant, and claim answers differently for an address that
# already has an account, so unbounded it is both an account factory and
# an existence oracle for whoever holds a link. A person does this once
# or twice; five a minute leaves room for a mistyped password.
SHARE_CLAIM_LIMIT_PER_MINUTE = 5
SHARE_CLAIM_LIMIT = f"{SHARE_CLAIM_LIMIT_PER_MINUTE}/minute"
# Per-IP cap on share-link payload streams. A leaked link should not
# be able to exhaust outbound S3 bandwidth or burn the per-grantor
# job-result presigned cache; 5/minute is enough for a human who
# clicks "Scarica" twice while debugging a download but tight
# against a script. Applied to both the study-cache download and
# the patient-document download under /api/shared/{token}/.
SHARE_DOWNLOAD_LIMIT = "5/minute"
# Per-IP cap on share-link metadata reads (``/info``). The landing
# page polls ``/info`` every 4s while prep is queued/running, so the
# limit must be loose enough for a single recipient (15/min) and
# tight enough that a scraper can't enumerate study summaries from
# a leaked token. 30/min covers two parallel tabs comfortably.
SHARE_METADATA_LIMIT = "30/minute"
# Per-IP cap on the email send-out endpoint. Stops a compromised
# grantor credential from blasting emails to a recipient (or a
# different recipient_email after a sneaky PATCH). Email delivery
# itself runs through Scaleway TEM with its own throughput controls.
SHARE_NOTIFY_LIMIT = "5/minute"

# Upload / expensive-write limits. Generous enough for a human uploading
# a stack of studies in quick succession, tight enough that a script
# can't flood the ingestion pipeline.
UPLOAD_LIMIT = "10/minute"  # POST /api/dicom/studies (drag-drop)
STOW_LIMIT = "30/minute"  # POST /api/dicom/stow-rs (DICOMweb, machine-driven)
BULK_UPLOAD_LIMIT = "3/minute"  # POST /api/upload/bulk (whole folders)

# Search limits. Semantic is tighter because each query runs a CLIP /
# MiniLM forward pass if it misses the Redis cache.
SEARCH_LIMIT = "60/minute"  # /api/search, /api/search/hybrid, /api/similar-to
SEARCH_SEMANTIC_LIMIT = "30/minute"  # /api/search/semantic

# LLM limits. These bound how often an authenticated caller can trigger
# a paid upstream call. BYOK / credit-gating (F7) will still apply on
# top; this is a safety net against a runaway client or stolen token.
LLM_LIMIT = (
    "20/minute"  # POST /api/series/{id}/llm/describe, /api/llm/stream, /api/summaries/generate
)
A2A_LIMIT = "30/minute"  # POST /api/a2a (JSON-RPC; anon card lookup included)

# Login lockout. Two counters, because they answer different attacks:
#
# * per (identity, origin): five failures from one network origin lock
#   that origin out of that account for fifteen minutes. This is what
#   stops a single client guessing, and it no longer locks the owner:
#   failures somebody else causes from somewhere else do not count
#   against the owner's own network. Measured on 0adc53d, the owner typing
#   the right password got 423 after five failures from another origin,
#   which made "know an address" enough to keep anybody out.
#
# * per identity, every origin: fifty failures in fifteen minutes lock the
#   account everywhere. This bounds guessing spread across many origins.
#
# What this does not cover: an attacker with fifty origins can still lock
# an account for fifteen minutes, and an attacker with fewer can make
# 49 guesses per window per account. The per-origin budgets on the routes
# (``LOGIN_LIMIT``) bound how fast each origin spends them. Counters live
# in Redis; while Redis is unreachable they live in each process, so with
# N replicas the thresholds are effectively N times higher for that span.
LOGIN_LOCKOUT_THRESHOLD = 5
LOGIN_IDENTITY_LOCKOUT_THRESHOLD = 50
LOGIN_LOCKOUT_SECONDS = 15 * 60
_LOCKOUT_FAIL_WINDOW_SECONDS = 15 * 60  # counter TTL while still under threshold

_LOCKOUT_KEY_PREFIX = "login:lockout:"
_FAILCOUNT_KEY_PREFIX = "login:fails:"


def build_limiter(storage_uri: str) -> Limiter:
    """The route limiter over ``storage_uri``.

    ``in_memory_fallback_enabled``: when the storage stops answering, the
    route limits keep being enforced from process memory and the storage
    is retried, instead of every limited route raising. Without it a Redis
    outage failed every login with a 500 (measured on 0adc53d: slowapi
    raised ``redis.exceptions.ConnectionError`` out of ``/api/auth/login``).
    Login does not need Redis to be correct, only to be shared.

    The key is :func:`client_ip`, the origin decided once by
    ``middleware.client_origin``; slowapi's default reads the socket peer,
    which in production is the proxy.
    """
    return Limiter(
        key_func=client_ip,
        storage_uri=storage_uri,
        default_limits=[],
        in_memory_fallback_enabled=True,
    )


limiter = build_limiter(get_settings().redis_url)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _identity_key(email: str) -> str:
    return _hash(email.strip().lower())


def _pair_key(email: str, origin: str) -> str:
    return _hash(f"{email.strip().lower()}|{origin}")


class LockoutBackend:
    """Expiring counters and flags in Redis, with process memory standing
    in whenever Redis does not answer.

    Every Redis operation is guarded, not only the first connection: a
    Redis that goes away after start must not turn a login into a 500.
    After a failure Redis is not tried again for ``_RETRY_SECONDS``.
    """

    _RETRY_SECONDS = 30.0
    # Bound on the memory stand-in. Expired entries are purged when it is
    # reached; if it is still full the oldest entries are dropped, which
    # can only shorten a lockout, never extend one.
    _MEMORY_MAX_ENTRIES = 100_000

    def __init__(self, *, redis_url: str) -> None:
        self._redis_url = redis_url
        self._client: Any | None = None
        self._down_until = 0.0 if aioredis is not None else float("inf")
        self._mem: dict[str, tuple[int, float]] = {}  # key -> (value, expires_at)
        self._mem_lock = threading.Lock()

    async def _redis(self) -> Any | None:
        if time.monotonic() < self._down_until:
            return None
        if self._client is None:
            self._client = aioredis.from_url(
                self._redis_url,
                encoding="utf-8",
                decode_responses=True,
                socket_connect_timeout=0.5,
                socket_timeout=0.5,
            )
        return self._client

    def _mark_down(self, exc: BaseException) -> None:
        logger.warning("login lockout: Redis unavailable, using process memory: %s", exc)
        self._down_until = time.monotonic() + self._RETRY_SECONDS

    # -- memory stand-in -------------------------------------------------
    def _mem_get(self, key: str) -> int:
        with self._mem_lock:
            item = self._mem.get(key)
            if item is None:
                return 0
            if item[1] <= time.time():
                self._mem.pop(key, None)
                return 0
            return item[0]

    def _mem_put(self, key: str, value: int, ttl: float) -> None:
        with self._mem_lock:
            if len(self._mem) >= self._MEMORY_MAX_ENTRIES:
                now = time.time()
                for k in [k for k, (_, exp) in self._mem.items() if exp <= now]:
                    del self._mem[k]
                while len(self._mem) >= self._MEMORY_MAX_ENTRIES:
                    self._mem.pop(next(iter(self._mem)))
            self._mem[key] = (value, time.time() + ttl)

    def _mem_incr(self, key: str, ttl: float) -> int:
        with self._mem_lock:
            item = self._mem.get(key)
            now = time.time()
            if item is None or item[1] <= now:
                value, expires = 1, now + ttl
            else:
                value, expires = item[0] + 1, item[1]
            self._mem[key] = (value, expires)
            return value

    # -- operations ------------------------------------------------------
    async def flagged(self, key: str) -> bool:
        client = await self._redis()
        if client is not None:
            try:
                return bool(await client.exists(key))
            except Exception as exc:
                self._mark_down(exc)
        return self._mem_get(key) > 0

    async def flag(self, key: str, ttl: int) -> None:
        client = await self._redis()
        if client is not None:
            try:
                await client.set(key, "1", ex=ttl)
                return
            except Exception as exc:
                self._mark_down(exc)
        self._mem_put(key, 1, ttl)

    async def incr(self, key: str, ttl: int) -> int:
        client = await self._redis()
        if client is not None:
            try:
                count = int(await client.incr(key))
                if count == 1:
                    await client.expire(key, ttl)
                return count
            except Exception as exc:
                self._mark_down(exc)
        return self._mem_incr(key, ttl)

    async def delete(self, *keys: str) -> None:
        client = await self._redis()
        if client is not None:
            try:
                await client.delete(*keys)
            except Exception as exc:
                self._mark_down(exc)
        with self._mem_lock:
            for key in keys:
                self._mem.pop(key, None)


_backend = LockoutBackend(redis_url=get_settings().redis_url)


async def count_in_window(key: str, window_seconds: int) -> int:
    """How many times ``key`` has been counted in the current window,
    this time included. The window starts at the first count and lasts
    ``window_seconds``; shared across pods through Redis, per process
    when Redis does not answer."""
    return await _backend.incr(f"window:{key}", window_seconds)


async def is_locked_out(email: str, origin: str) -> bool:
    """True if attempts at ``email`` from ``origin`` are currently refused,
    either because this origin failed too often or because the account
    failed too often from everywhere."""
    return await _backend.flagged(
        f"{_LOCKOUT_KEY_PREFIX}pair:{_pair_key(email, origin)}"
    ) or await _backend.flagged(f"{_LOCKOUT_KEY_PREFIX}id:{_identity_key(email)}")


async def record_login_failure(email: str, origin: str) -> None:
    """Count one failed attempt at ``email`` from ``origin``: a wrong
    password, or a wrong second factor after a right password."""
    pair = _pair_key(email, origin)
    identity = _identity_key(email)
    pair_count = await _backend.incr(
        f"{_FAILCOUNT_KEY_PREFIX}pair:{pair}", _LOCKOUT_FAIL_WINDOW_SECONDS
    )
    identity_count = await _backend.incr(
        f"{_FAILCOUNT_KEY_PREFIX}id:{identity}", _LOCKOUT_FAIL_WINDOW_SECONDS
    )
    if pair_count >= LOGIN_LOCKOUT_THRESHOLD:
        await _backend.flag(f"{_LOCKOUT_KEY_PREFIX}pair:{pair}", LOGIN_LOCKOUT_SECONDS)
        await _backend.delete(f"{_FAILCOUNT_KEY_PREFIX}pair:{pair}")
    if identity_count >= LOGIN_IDENTITY_LOCKOUT_THRESHOLD:
        await _backend.flag(f"{_LOCKOUT_KEY_PREFIX}id:{identity}", LOGIN_LOCKOUT_SECONDS)
        await _backend.delete(f"{_FAILCOUNT_KEY_PREFIX}id:{identity}")


async def clear_login_failures(email: str, origin: str) -> None:
    """Forget this origin's failures once it has completed a login.

    The account-wide counter is left to expire on its own: a success from
    one place says nothing about guessing from the others, and clearing it
    would let an attacker reset it by interleaving with the owner.
    """
    pair = _pair_key(email, origin)
    await _backend.delete(f"{_FAILCOUNT_KEY_PREFIX}pair:{pair}")


async def lift_lockout(email: str, origin: str) -> None:
    """Let this origin try again at once: it has just proved the mailbox.

    A person locked out by their own forgotten password chose a new one from
    the mailed link and was then refused with it for the rest of the fifteen
    minutes. The account-wide lockout stays, for the reason above."""
    pair = _pair_key(email, origin)
    await _backend.delete(
        f"{_LOCKOUT_KEY_PREFIX}pair:{pair}", f"{_FAILCOUNT_KEY_PREFIX}pair:{pair}"
    )


@dataclass
class _Bucket:
    # Monotonic-seconds timestamps of recent hits, sorted oldest-first.
    hits: list[float]


class SlidingWindowRateLimiter:
    """Counts hits per key within a sliding ``window_seconds`` window.

    Not thread-safe across processes — see module docstring. Within a
    single process we guard the dict with a mutex; the critical section
    is O(n) in the number of hits still inside the window, which is
    bounded by ``max_hits``.
    """

    def __init__(self, *, max_hits: int, window_seconds: float) -> None:
        self._max = max_hits
        self._window = window_seconds
        self._buckets: dict[str, _Bucket] = {}
        self._lock = threading.Lock()

    def check(self, key: str) -> None:
        now = time.monotonic()
        cutoff = now - self._window
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = _Bucket(hits=[])
                self._buckets[key] = bucket
            # Evict old hits. We keep the list sorted by construction.
            while bucket.hits and bucket.hits[0] < cutoff:
                bucket.hits.pop(0)
            if len(bucket.hits) >= self._max:
                # Compute a coarse Retry-After hint from the oldest hit.
                retry_after = max(1, int(self._window - (now - bucket.hits[0])))
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="rate limit exceeded",
                    headers={"Retry-After": str(retry_after)},
                )
            bucket.hits.append(now)


__all__ = [
    "A2A_LIMIT",
    "BULK_UPLOAD_LIMIT",
    "LLM_LIMIT",
    "LOGIN_IDENTITY_LOCKOUT_THRESHOLD",
    "LOGIN_LIMIT",
    "LOGIN_LIMIT_PER_MINUTE",
    "LOGIN_LOCKOUT_SECONDS",
    "LOGIN_LOCKOUT_THRESHOLD",
    "OAUTH_AUTHORIZE_LIMIT",
    "OAUTH_REGISTER_LIMIT",
    "OAUTH_TOKEN_LIMIT",
    "REGISTER_LIMIT",
    "SEARCH_LIMIT",
    "SEARCH_SEMANTIC_LIMIT",
    "SHARE_CLAIM_LIMIT",
    "SHARE_CLAIM_LIMIT_PER_MINUTE",
    "SHARE_DOWNLOAD_LIMIT",
    "SHARE_METADATA_LIMIT",
    "SHARE_NOTIFY_LIMIT",
    "SHARE_VERIFY_LIMIT",
    "STOW_LIMIT",
    "UPLOAD_LIMIT",
    "LockoutBackend",
    "SlidingWindowRateLimiter",
    "build_limiter",
    "clear_login_failures",
    "client_ip",
    "count_in_window",
    "is_locked_out",
    "lift_lockout",
    "limiter",
    "record_login_failure",
]
