"""A session that slides has to hand out a cookie that slides with it.

ADR 0022 promises that an ``extended`` session lasts 30 days *from the
last use*. ``touch_session`` moved ``idle_expires_at`` forward in the
database, but nothing re-issued the cookie: the token minted at login
carried ``exp`` = login + 30 days, so a person using the app every day
was signed out on day 30 anyway, by a token the session row considered
still good. Measured on the uncommitted session work of 2026-11-27.

The renewal is a property of the browser credential only. A caller that
sent ``Authorization: Bearer`` holds its own copy of the token and gets
no cookie it did not ask for, and a response that already decides the
cookie (logout clearing it) is never overridden.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.auth import hash_password
from bvphoenix.auth.tokens import decode_token
from bvphoenix.config import get_settings
from bvphoenix.db.models import UserSession

from .conftest import skip_if_no_db

pytestmark = [pytest.mark.asyncio, skip_if_no_db]

COOKIE = "bvp_session"
PASSWORD = "correct-horse-battery"


@asynccontextmanager
async def _client(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    """The real auth chain: only the database session is overridden."""
    from bvphoenix.db.session import get_db
    from bvphoenix.main import app

    async def _db() -> AsyncIterator[AsyncSession]:
        yield db

    previous = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = _db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)


@pytest.fixture
def plain_login(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "require_email_verification", False, raising=False)
    monkeypatch.setattr(settings, "require_mfa_for_admin", False, raising=False)
    from bvphoenix.services import rate_limit

    monkeypatch.setattr(rate_limit.limiter, "enabled", False)


async def _login(db: AsyncSession, make_user, client: AsyncClient, email: str) -> str:
    user = await make_user(email=email)
    user.password_hash = hash_password(PASSWORD)
    user.email_verified_at = datetime.now(UTC)
    await db.commit()
    resp = await client.post("/api/auth/login", json={"email": email, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    assert client.cookies.get(COOKIE)
    return resp.json()["access_token"]


async def _age(db: AsyncSession, token: str, *, hours: int) -> None:
    """Pretend the last use was ``hours`` ago, past the slide throttle."""
    payload = decode_token(token)
    assert payload is not None and payload.sid is not None
    await db.execute(
        update(UserSession)
        .where(UserSession.id == payload.sid)
        .values(last_seen_at=datetime.now(UTC) - timedelta(hours=hours))
    )
    await db.commit()


def _renewed(resp) -> str | None:
    for header in resp.headers.get_list("set-cookie"):
        name, _, rest = header.partition("=")
        if name.strip() == COOKIE:
            return rest.split(";", 1)[0]
    return None


async def test_using_the_app_renews_the_cookie_with_the_session(
    db_session: AsyncSession, make_user, plain_login
) -> None:
    async with _client(db_session) as client:
        first = await _login(db_session, make_user, client, "slides@example.com")
        await _age(db_session, first, hours=2)

        resp = await client.get("/api/auth/me")
        assert resp.status_code == 200, resp.text
        renewed = _renewed(resp)
        assert renewed, "a slid session must re-issue its cookie"

        old, new = decode_token(first), decode_token(renewed)
        assert old is not None and new is not None
        assert new.sid == old.sid, "the same login, not a new one"
        assert new.jti != old.jti, "a new token, so revoking one jti does not revoke the other"
        assert new.exp > old.exp, "the renewed cookie must outlive the one it replaces"

        # Within the throttle window nothing slides, so nothing is re-issued.
        again = await client.get("/api/auth/me")
        assert again.status_code == 200
        assert _renewed(again) is None


async def test_a_bearer_caller_is_not_handed_a_cookie(
    db_session: AsyncSession, make_user, plain_login
) -> None:
    async with _client(db_session) as client:
        token = await _login(db_session, make_user, client, "bearer@example.com")
        client.cookies.clear()
        await _age(db_session, token, hours=2)

        resp = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200, resp.text
    assert _renewed(resp) is None


async def test_logout_is_not_undone_by_a_renewal(
    db_session: AsyncSession, make_user, plain_login
) -> None:
    async with _client(db_session) as client:
        token = await _login(db_session, make_user, client, "leaves@example.com")
        await _age(db_session, token, hours=2)

        resp = await client.post("/api/auth/logout")
    assert resp.status_code in (200, 204), resp.text
    assert _renewed(resp) in ("", '""'), "logout's own Set-Cookie must be the only one"
    assert len([h for h in resp.headers.get_list("set-cookie") if h.startswith(COOKIE)]) == 1


async def test_a_refused_request_does_not_extend_the_cookie(
    db_session: AsyncSession, make_user, plain_login
) -> None:
    """A blocked account's session is still a valid row, so it slides; the
    request is then refused by ``require_user``. Renewing the cookie on
    that 403 would keep extending a credential the platform has stopped
    honouring."""
    async with _client(db_session) as client:
        token = await _login(db_session, make_user, client, "blocked-later@example.com")
        await _age(db_session, token, hours=2)
        from sqlalchemy import select

        from bvphoenix.db.models import User

        payload = decode_token(token)
        user = (
            await db_session.execute(select(User).where(User.subject_id == payload.subject_id))
        ).scalar_one()
        user.is_active = False
        await db_session.commit()

        resp = await client.get("/api/auth/me")
    assert resp.status_code == 403, resp.text
    assert _renewed(resp) is None
