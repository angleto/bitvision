"""Everything that has to end a person's sessions, ends them (ADR 0022 §7).

A session can now outlive a day by design, so the events that used to be
covered by a twelve-hour expiry have to close it explicitly. Promotion
to admin is covered in ``test_admin_user_session_policy.py``; these are
the other three:

* a password reset closes every session of the account, because whoever
  resets is telling us they may have lost control of it;
* an erasure closes them, because anonymising the row clears the
  password but does not touch a session already open;
* a logout closes the session it was sent from, not only the cookie.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.auth import hash_password
from bvphoenix.auth.tokens import decode_token
from bvphoenix.config import get_settings
from bvphoenix.db.models import UserSession
from bvphoenix.services import rate_limit
from bvphoenix.services import sessions as svc

from .conftest import skip_if_no_db

pytestmark = [pytest.mark.asyncio, skip_if_no_db]

PASSWORD = "correct-horse-battery"


@pytest.fixture
def plain(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "require_email_verification", False, raising=False)
    monkeypatch.setattr(settings, "require_mfa_for_admin", False, raising=False)
    monkeypatch.setattr(rate_limit.limiter, "enabled", False)
    yield settings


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


async def _two_devices(db: AsyncSession, user, settings) -> list[UserSession]:
    rows = [
        await svc.start_session(
            db, user=user, settings=settings, user_agent=ua, mfa_satisfied=False
        )
        for ua in ("phone", "laptop")
    ]
    await db.commit()
    return rows


async def _revoked_reasons(db: AsyncSession, rows: list[UserSession]) -> list[str | None]:
    out = []
    for row in rows:
        fresh = (
            await db.execute(
                select(UserSession)
                .where(UserSession.id == row.id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        out.append(fresh.revoked_reason if fresh.revoked_at is not None else None)
    return out


async def test_a_password_reset_closes_every_session(
    db_session: AsyncSession, make_user, plain
) -> None:
    from bvphoenix.api.auth import _hash_reset_token
    from bvphoenix.db.models import PasswordResetToken

    user = await make_user(email="reset-closes@example.com")
    user.password_hash = hash_password(PASSWORD)
    user.email_verified_at = datetime.now(UTC)
    rows = await _two_devices(db_session, user, plain)

    raw = "reset-token-for-closing-sessions-0123456789"
    db_session.add(
        PasswordResetToken(
            user_subject_id=user.subject_id,
            token_hash=_hash_reset_token(raw),
            expires_at=datetime.now(UTC) + timedelta(minutes=30),
        )
    )
    await db_session.commit()

    async with _client(db_session) as client:
        resp = await client.post(
            "/api/auth/reset-password",
            json={"token": raw, "new_password": "another-horse-battery"},
        )
    assert resp.status_code in (200, 204), resp.text
    assert await _revoked_reasons(db_session, rows) == ["password_reset", "password_reset"]

    await db_session.execute(
        delete(PasswordResetToken).where(PasswordResetToken.user_subject_id == user.subject_id)
    )
    await db_session.commit()


async def test_an_erasure_closes_every_session(db_session: AsyncSession, make_user, plain) -> None:
    from bvphoenix.db.models import DataErasureRequest
    from bvphoenix.services.erasure import execute_erasure

    user = await make_user(email="erased-closes@example.com")
    user.password_hash = hash_password(PASSWORD)
    rows = await _two_devices(db_session, user, plain)

    req = DataErasureRequest(user_subject_id=user.subject_id, scope="self", status="approved")
    db_session.add(req)
    await db_session.flush()
    await execute_erasure(db_session, request=req)
    await db_session.commit()

    assert await _revoked_reasons(db_session, rows) == ["erasure", "erasure"]

    await db_session.execute(delete(DataErasureRequest).where(DataErasureRequest.id == req.id))
    await db_session.commit()


async def test_logout_ends_the_session_not_only_the_cookie(
    db_session: AsyncSession, make_user, plain
) -> None:
    user = await make_user(email="logout-closes@example.com")
    user.password_hash = hash_password(PASSWORD)
    user.email_verified_at = datetime.now(UTC)
    await db_session.commit()

    async with _client(db_session) as client:
        login = await client.post(
            "/api/auth/login", json={"email": user.email, "password": PASSWORD}
        )
        assert login.status_code == 200, login.text
        token = login.json()["access_token"]
        out = await client.post("/api/auth/logout")
        assert out.status_code in (200, 204), out.text

        # A copy of the token kept elsewhere must stop working too.
        client.cookies.clear()
        replay = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert replay.status_code == 401, replay.text

    payload = decode_token(token)
    assert payload is not None and payload.sid is not None
    row = (
        await db_session.execute(
            select(UserSession)
            .where(UserSession.id == payload.sid)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert row.revoked_reason == "logout"
