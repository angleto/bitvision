"""``PUT /me/session-policy`` asks for the password to lengthen a session.

The check exists for one attacker: somebody holding a stolen cookie, who
would like to turn a short foothold into a permanent one. That same
attacker can call the route as often as they like, and it used to verify
the password with no rate limit, no lockout and no record of failures:
an unlimited password oracle for whoever had the cookie, which is
exactly the person the check is there to stop. Measured on the
uncommitted session work of 2026-11-27.

It now goes through ``auth.password_login.confirm_password``, the same
lockout as ``/auth/login``: five wrong passwords from one origin lock
that origin out of the account, and the failures are audited.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.auth import hash_password
from bvphoenix.config import get_settings
from bvphoenix.services import rate_limit

from .conftest import client_as, skip_if_no_db

pytestmark = [pytest.mark.asyncio, skip_if_no_db]

PASSWORD = "correct-horse-battery"


@pytest.fixture
def lockout_only(monkeypatch):
    """A fresh lockout store, and the per-route budget off so what is
    measured is the lockout rather than the 5/min limit."""
    monkeypatch.setattr(
        rate_limit, "_backend", rate_limit.LockoutBackend(redis_url=get_settings().redis_url)
    )
    monkeypatch.setattr(rate_limit.limiter, "enabled", False)
    yield


async def _user(db: AsyncSession, make_user, email: str, policy: str = "standard"):
    # A fresh address per run: the lockout lives in Redis for fifteen
    # minutes, so a fixed one would start this run locked out by the last.
    local, domain = email.split("@")
    user = await make_user(email=f"{local}-{uuid.uuid4().hex[:8]}@{domain}")
    user.password_hash = hash_password(PASSWORD)
    user.email_verified_at = datetime.now(UTC)
    user.session_policy = policy
    await db.commit()
    return user


async def test_shortening_is_free_and_lengthening_costs_the_password(
    db_session: AsyncSession, make_user, lockout_only
) -> None:
    user = await _user(db_session, make_user, "policy-basic@example.com", policy="extended")
    async with client_as(db_session, user) as client:
        shorter = await client.put("/api/me/session-policy", json={"policy": "standard"})
        assert shorter.status_code == 200, shorter.text

        no_password = await client.put("/api/me/session-policy", json={"policy": "persistent"})
        assert no_password.status_code == 403, no_password.text

        right = await client.put(
            "/api/me/session-policy",
            json={"policy": "persistent", "current_password": PASSWORD},
        )
        assert right.status_code == 200, right.text
        assert right.json()["policy"] == "persistent"


async def test_guessing_the_password_here_is_locked_out_like_a_login(
    db_session: AsyncSession, make_user, lockout_only
) -> None:
    user = await _user(db_session, make_user, "policy-guess@example.com")
    async with client_as(db_session, user) as client:
        codes = []
        for attempt in range(8):
            resp = await client.put(
                "/api/me/session-policy",
                json={"policy": "persistent", "current_password": f"guess-{attempt}"},
            )
            codes.append(resp.status_code)
        assert codes[:5] == [403] * 5, codes
        assert set(codes[5:]) == {423}, codes

        # Locked out means locked out: the right password does not get
        # through either, or the lockout would be an oracle of its own.
        right = await client.put(
            "/api/me/session-policy",
            json={"policy": "persistent", "current_password": PASSWORD},
        )
        assert right.status_code == 423, right.text
