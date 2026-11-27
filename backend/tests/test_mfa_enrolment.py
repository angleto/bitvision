"""An admin who has not enrolled MFA can enrol it from the browser.

With ``require_mfa_for_admin`` on, ``/auth/login`` answered such an admin
with ``403 mfa_enrolment_required`` and nothing else, and every admin
session that never showed a code was refused per request. The enrolment
routes need a signed-in caller, so there was no way in: only an
operator turning the requirement off for everybody could break it.

Now the correct password mails a one-time link to the account's address,
and the link opens an ``mfa_enrolment`` session (migration 0052): fifteen
minutes, never slid, admitted only on the routes that read the caller,
enrol the factor and sign out. Activating the factor ends it and opens an
ordinary session with ``mfa_satisfied``, since a code was just shown.

The password alone opens nothing. If it did, whoever had stolen an
unenrolled admin's password could register their own authenticator.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pyotp
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.auth import hash_password
from bvphoenix.auth.tokens import decode_token
from bvphoenix.config import get_settings
from bvphoenix.db.models import UserSession
from bvphoenix.services import rate_limit

from .conftest import skip_if_no_db

pytestmark = [pytest.mark.asyncio, skip_if_no_db]

PASSWORD = "correct-horse-battery"
COOKIE = "bvp_session"


class _Mailbox:
    """The links mailed so far, as if read from the inbox."""

    def __init__(self) -> None:
        self.links: list[str] = []

    def mint(self, _n: int = 32) -> str:
        link = f"enrolment-link-{uuid.uuid4().hex}"
        self.links.append(link)
        return link

    @property
    def first(self) -> str:
        assert self.links, "no enrolment link was mailed"
        return self.links[0]


@pytest.fixture
def mailbox(monkeypatch) -> _Mailbox:
    from bvphoenix.services import mfa_enrolment

    box = _Mailbox()
    monkeypatch.setattr(mfa_enrolment.secrets, "token_urlsafe", box.mint)
    return box


@pytest.fixture
def enforced(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "require_mfa_for_admin", True, raising=False)
    monkeypatch.setattr(settings, "require_email_verification", False, raising=False)
    monkeypatch.setattr(rate_limit.limiter, "enabled", False)
    monkeypatch.setattr(
        rate_limit, "_backend", rate_limit.LockoutBackend(redis_url=settings.redis_url)
    )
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


async def _person(db: AsyncSession, make_user, *, admin: bool):
    user = await make_user(is_admin=admin)
    user.password_hash = hash_password(PASSWORD)
    user.email_verified_at = datetime.now(UTC)
    await db.commit()
    return user


async def _row(db: AsyncSession, token: str) -> UserSession:
    payload = decode_token(token)
    assert payload is not None and payload.sid is not None
    return (
        await db.execute(
            select(UserSession)
            .where(UserSession.id == payload.sid)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def _enrolment_session(client, admin, box) -> str:
    login = await client.post("/api/auth/login", json={"email": admin.email, "password": PASSWORD})
    assert login.status_code == 403, login.text
    assert login.json()["type"].endswith("/mfa_enrolment_required")
    assert login.json()["enrolment_link_sent"] is True
    assert COOKIE not in login.headers.get("set-cookie", ""), "the password alone opens nothing"
    opened = await client.post("/api/auth/mfa-enrolment", json={"token": box.first})
    assert opened.status_code == 200, opened.text
    assert opened.json()["next_step"] == "mfa_enrolment"
    return opened.json()["access_token"]


async def test_an_unenrolled_admin_can_enrol_from_the_browser(
    db_session: AsyncSession, make_user, enforced, mailbox
) -> None:
    admin = await _person(db_session, make_user, admin=True)

    async with _client(db_session) as client:
        restricted_token = await _enrolment_session(client, admin, mailbox)
        restricted = await _row(db_session, restricted_token)
        assert restricted.purpose == "mfa_enrolment"
        assert restricted.mfa_satisfied is False

        # It can say who it is, so the page can render...
        me = await client.get("/api/auth/me")
        assert me.status_code == 200, me.text
        # ...and nothing else: not the record, not the admin surface.
        for path in ("/api/patients", "/api/admin/users", "/api/me/sessions"):
            refused = await client.get(path)
            assert refused.status_code == 403, (path, refused.text)
            assert refused.json()["type"].endswith("/mfa_enrolment_required"), path

        setup = await client.post("/api/mfa/setup")
        assert setup.status_code == 200, setup.text
        code = pyotp.TOTP(setup.json()["secret"]).now()
        activate = await client.post("/api/mfa/activate", json={"totp_code": code})
        assert activate.status_code == 200, activate.text
        assert len(activate.json()["backup_codes"]) > 0

        # Activation hands over an ordinary session that showed a code.
        full_token = client.cookies.get(COOKIE)
        assert full_token and full_token != restricted_token
        full = await _row(db_session, full_token)
        assert full.purpose == "login"
        assert full.mfa_satisfied is True
        assert (await client.get("/api/patients")).status_code == 200

        # And the restricted one is over, wherever a copy of it is held.
        client.cookies.clear()
        replay = await client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {restricted_token}"}
        )
        assert replay.status_code == 401, replay.text
        # Closed by name, not only refused by the check that it is no
        # longer needed: the device list says why it ended.
        assert (await _row(db_session, restricted_token)).revoked_reason == "mfa_enrolled"


async def test_the_enrolment_session_cannot_switch_mfa_off_or_be_lengthened(
    db_session: AsyncSession, make_user, enforced, mailbox
) -> None:
    admin = await _person(db_session, make_user, admin=True)
    async with _client(db_session) as client:
        await _enrolment_session(client, admin, mailbox)
        for method, path, body in (
            ("post", "/api/mfa/disable", {"totp_code": "000000"}),
            (
                "put",
                "/api/me/session-policy",
                {"policy": "persistent", "current_password": PASSWORD},
            ),
        ):
            resp = await getattr(client, method)(path, json=body)
            assert resp.status_code == 403, (path, resp.text)


async def test_a_wrong_password_opens_nothing(
    db_session: AsyncSession, make_user, enforced
) -> None:
    admin = await _person(db_session, make_user, admin=True)
    async with _client(db_session) as client:
        login = await client.post(
            "/api/auth/login", json={"email": admin.email, "password": "nope-nope-nope"}
        )
    assert login.status_code == 401, login.text
    assert COOKIE not in login.headers.get("set-cookie", "")


async def test_a_non_admin_gets_an_ordinary_session(
    db_session: AsyncSession, make_user, enforced
) -> None:
    user = await _person(db_session, make_user, admin=False)
    async with _client(db_session) as client:
        login = await client.post(
            "/api/auth/login", json={"email": user.email, "password": PASSWORD}
        )
        assert login.status_code == 200, login.text
        assert login.json().get("next_step") is None
        row = await _row(db_session, login.json()["access_token"])
    assert row.purpose == "login"


async def test_an_enrolled_admin_is_still_sent_to_the_second_factor(
    db_session: AsyncSession, make_user, enforced
) -> None:
    admin = await _person(db_session, make_user, admin=True)
    admin.mfa_secret = pyotp.random_base32()
    admin.mfa_enabled_at = datetime.now(UTC)
    await db_session.commit()
    async with _client(db_session) as client:
        login = await client.post(
            "/api/auth/login", json={"email": admin.email, "password": PASSWORD}
        )
    assert login.status_code == 401, login.text
    assert "mfa_required" in login.text


async def test_the_link_works_once_and_mails_are_not_repeated(
    db_session: AsyncSession, make_user, enforced, mailbox
) -> None:
    from bvphoenix.db.models import MfaEnrolmentToken

    admin = await _person(db_session, make_user, admin=True)
    async with _client(db_session) as client:
        await _enrolment_session(client, admin, mailbox)
        client.cookies.clear()
        again = await client.post("/api/auth/mfa-enrolment", json={"token": mailbox.first})
        assert again.status_code == 400, again.text
        assert again.json()["type"].endswith("/enrolment_link_invalid")

        # Typing the password again within five minutes sends nothing new:
        # the link already went out (this one was spent, a fresh one is
        # minted only after the interval).
        for _ in range(3):
            await client.post("/api/auth/login", json={"email": admin.email, "password": PASSWORD})
    links = (
        (
            await db_session.execute(
                select(MfaEnrolmentToken).where(
                    MfaEnrolmentToken.user_subject_id == admin.subject_id
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(links) == 2, "one per login after the spent one, then none for five minutes"


async def test_a_link_is_dead_once_the_admin_has_enrolled(
    db_session: AsyncSession, make_user, enforced, mailbox
) -> None:
    admin = await _person(db_session, make_user, admin=True)
    async with _client(db_session) as client:
        login = await client.post(
            "/api/auth/login", json={"email": admin.email, "password": PASSWORD}
        )
        assert login.status_code == 403, login.text
    admin.mfa_secret = pyotp.random_base32()
    admin.mfa_enabled_at = datetime.now(UTC)
    await db_session.commit()
    async with _client(db_session) as client:
        opened = await client.post("/api/auth/mfa-enrolment", json={"token": mailbox.first})
    assert opened.status_code == 400, opened.text
