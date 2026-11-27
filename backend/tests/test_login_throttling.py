"""Who a login attempt is counted against, and what still lets the owner in.

Every test here exercises the real application through ASGI, with the
rate limiter switched on: the defects these guard against only exist
when the limiter, the lockout and the network origin are composed, and
each of them passed its own unit test while the composition kept people
out.

Observed failing against 0adc53d (before the fix), 2026-11-27, with
Postgres 16 and Redis 7, by a probe driving the same requests (this file
names helpers the fix introduced, so it cannot import on 0adc53d):

* ``test_people_behind_the_proxy_do_not_share_one_login_budget``: the
  sixth and seventh of seven distinct people got 429, because the key
  was the proxy's address.
* ``test_a_spoofed_forwarded_for_from_an_untrusted_peer_is_ignored``:
  25 forgot-password requests rotating X-Forwarded-For all got 204.
* ``test_login_mfa_is_throttled_like_login``: 30 wrong passwords on
  ``/auth/login-mfa`` all got 401, never 429 or 423.
* ``test_failures_from_elsewhere_do_not_lock_the_owner_out``: the owner,
  typing the right password, got 423 after five failures from another
  origin.
* ``test_a_blocked_account_cannot_open_a_session``: login answered 200
  and set the cookie.
* ``test_login_survives_an_unreachable_redis``: login raised
  ``redis.exceptions.ConnectionError`` out of slowapi.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pyotp
import pytest
from httpx import ASGITransport, AsyncClient

from bvphoenix.auth.passwords import hash_password
from bvphoenix.config import get_settings
from bvphoenix.db.models import Subject, User
from bvphoenix.db.session import get_db
from bvphoenix.main import app
from bvphoenix.services import rate_limit

from .conftest import skip_if_no_db

pytestmark = skip_if_no_db

PASSWORD = "correct horse battery"
PROXY = "10.42.0.7"


async def _user(db, *, is_active: bool = True, mfa: bool = False) -> User:
    sid = uuid.uuid4()
    email = f"throttle-{sid}@example.com"
    db.add(Subject(id=sid, kind="user", display_name=email))
    await db.flush()
    user = User(
        subject_id=sid,
        email=email,
        password_hash=hash_password(PASSWORD),
        is_active=is_active,
        email_verified_at=datetime.now(UTC),
    )
    if mfa:
        user.mfa_secret = pyotp.random_base32()
        user.mfa_enabled_at = datetime.now(UTC)
    db.add(user)
    await db.commit()
    return user


@asynccontextmanager
async def _client(db, peer: str = PROXY) -> AsyncIterator[AsyncClient]:
    async def _db():
        yield db

    previous = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = _db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app, client=(peer, 5555)), base_url="http://test"
        ) as client:
            yield client
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)


def _limiter_storage(monkeypatch, storage_uri: str) -> None:
    """Point the application's limiter at ``storage_uri``.

    The route decorators hold the module's limiter object, so it is its
    storage that is swapped, not the object. Memory by default, so these
    tests neither need a Redis nor share counters with one.
    """
    replacement = rate_limit.build_limiter(storage_uri)
    live = rate_limit.limiter
    for attr in ("_storage", "_limiter", "_storage_dead"):
        monkeypatch.setattr(live, attr, getattr(replacement, attr))
    monkeypatch.setattr(live, "enabled", True)


@pytest.fixture
def throttling(monkeypatch):
    """The limiter on and empty, a fresh lockout store, the test proxy trusted.

    Only ``10.42.0.0/16`` is trusted, so a test that connects from
    another address is an untrusted peer whose forwarded headers must
    be ignored. The lockout store uses the configured Redis when one
    answers and process memory when none does; every test uses
    addresses of its own, so the two behave the same here.
    """
    monkeypatch.setattr(get_settings(), "trusted_proxies", "10.42.0.0/16")
    _limiter_storage(monkeypatch, "memory://")
    monkeypatch.setattr(
        rate_limit, "_backend", rate_limit.LockoutBackend(redis_url=get_settings().redis_url)
    )
    yield


@pytest.mark.asyncio
async def test_people_behind_the_proxy_do_not_share_one_login_budget(db_session, throttling):
    users = [await _user(db_session) for _ in range(7)]
    async with _client(db_session) as c:
        codes = [
            (
                await c.post(
                    "/api/auth/login",
                    json={"email": u.email, "password": PASSWORD},
                    headers={"x-forwarded-for": f"203.0.113.{i + 1}"},
                )
            ).status_code
            for i, u in enumerate(users)
        ]
    assert codes == [200] * 7


@pytest.mark.asyncio
async def test_one_origin_is_still_limited(db_session, throttling):
    user = await _user(db_session)
    async with _client(db_session) as c:
        codes = [
            (
                await c.post(
                    "/api/auth/login",
                    json={"email": user.email, "password": "wrong"},
                    headers={"x-forwarded-for": "203.0.113.50"},
                )
            ).status_code
            for _ in range(rate_limit.LOGIN_LIMIT_PER_MINUTE + 1)
        ]
    assert codes[-1] == 429


@pytest.mark.asyncio
async def test_a_spoofed_forwarded_for_from_an_untrusted_peer_is_ignored(db_session, throttling):
    async with _client(db_session, peer="198.18.0.9") as c:
        codes = [
            (
                await c.post(
                    "/api/auth/forgot-password",
                    json={"email": "nobody@example.com"},
                    headers={"x-forwarded-for": f"198.51.100.{i + 1}"},
                )
            ).status_code
            for i in range(25)
        ]
    assert 429 in codes


@pytest.mark.asyncio
async def test_login_mfa_is_throttled_like_login(db_session, throttling):
    user = await _user(db_session, mfa=True)
    async with _client(db_session) as c:
        codes = [
            (
                await c.post(
                    "/api/auth/login-mfa",
                    json={"email": user.email, "password": "wrong", "totp_code": "000000"},
                    headers={"x-forwarded-for": "203.0.113.60"},
                )
            ).status_code
            for _ in range(30)
        ]
    assert set(codes) & {423, 429}, codes


@pytest.mark.asyncio
async def test_a_wrong_totp_counts_as_a_failure(db_session, throttling, monkeypatch):
    """Otherwise the second factor could be guessed without limit by
    anyone holding the password."""
    user = await _user(db_session, mfa=True)
    monkeypatch.setattr(rate_limit.limiter, "enabled", False)  # lockout only, no per-IP budget
    async with _client(db_session) as c:
        codes = [
            (
                await c.post(
                    "/api/auth/login-mfa",
                    json={"email": user.email, "password": PASSWORD, "totp_code": "000000"},
                    headers={"x-forwarded-for": "203.0.113.61"},
                )
            ).status_code
            for _ in range(rate_limit.LOGIN_LOCKOUT_THRESHOLD + 1)
        ]
    assert codes[-1] == 423, codes


@pytest.mark.asyncio
async def test_failures_from_elsewhere_do_not_lock_the_owner_out(
    db_session, throttling, monkeypatch
):
    user = await _user(db_session)
    monkeypatch.setattr(rate_limit.limiter, "enabled", False)  # lockout only, no per-IP budget
    async with _client(db_session) as c:
        for _ in range(rate_limit.LOGIN_LOCKOUT_THRESHOLD):
            await c.post(
                "/api/auth/login",
                json={"email": user.email, "password": "wrong"},
                headers={"x-forwarded-for": "203.0.113.66"},
            )
        attacker = await c.post(
            "/api/auth/login",
            json={"email": user.email, "password": PASSWORD},
            headers={"x-forwarded-for": "203.0.113.66"},
        )
        owner = await c.post(
            "/api/auth/login",
            json={"email": user.email, "password": PASSWORD},
            headers={"x-forwarded-for": "192.0.2.10"},
        )
    assert attacker.status_code == 423
    assert owner.status_code == 200, owner.json()


@pytest.mark.asyncio
async def test_a_blocked_account_cannot_open_a_session(db_session, throttling):
    user = await _user(db_session, is_active=False)
    async with _client(db_session) as c:
        r = await c.post("/api/auth/login", json={"email": user.email, "password": PASSWORD})
    assert r.status_code == 403
    assert "set-cookie" not in r.headers
    assert r.json().get("type", "").endswith("/account_blocked")


@pytest.mark.asyncio
async def test_a_blocked_account_with_a_wrong_password_is_not_told_it_is_blocked(
    db_session, throttling
):
    user = await _user(db_session, is_active=False)
    async with _client(db_session) as c:
        r = await c.post("/api/auth/login", json={"email": user.email, "password": "wrong"})
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_login_survives_an_unreachable_redis(db_session, monkeypatch):
    """Redis is an optional dependency of login: when it is down the
    limits fall back to process memory instead of failing the request.

    Both the limiter and the lockout point at a port nothing listens on.
    """
    monkeypatch.setattr(get_settings(), "trusted_proxies", "10.42.0.0/16")
    _limiter_storage(monkeypatch, "redis://127.0.0.1:1/0")
    monkeypatch.setattr(
        rate_limit, "_backend", rate_limit.LockoutBackend(redis_url="redis://127.0.0.1:1/0")
    )
    user = await _user(db_session)
    async with _client(db_session) as c:
        wrong = await c.post("/api/auth/login", json={"email": user.email, "password": "x"})
        right = await c.post("/api/auth/login", json={"email": user.email, "password": PASSWORD})
    assert wrong.status_code == 401, wrong.text
    assert right.status_code == 200, right.text
