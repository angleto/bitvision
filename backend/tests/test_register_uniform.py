"""Registration says the same thing whoever already holds the address.

``POST /auth/register`` used to answer 409 "email already registered", so
anybody could ask it which addresses have an account here, and it took a
password, so anybody could register another person's address with a
password of their own (the pre-account hijack, pinned in
``test_mailbox_sets_password``). Now it takes only an address and a name,
always answers the same 202 and opens no session, and what differs goes
only to the mailbox:

* a new address gets an account without a password, and the link that
  sets one;
* an address with a verified account gets "you already have an account:
  sign in, or reset your password", and the account is not touched;
* an address with an account nobody has verified gets the link again, and
  the account is not touched either.

At most one such mail per address every five minutes, so the mail count
says nothing and register cannot fill a third party's inbox.

Also pinned: the stable code a wrong password answers with, and the SSO
flag the login page reads.

Observed failing against 27cb7da (before the fix), 2026-11-27, Postgres 16;
the run is recorded in the commit that introduced them.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from bvphoenix.auth.passwords import hash_password, verify_password
from bvphoenix.config import get_settings
from bvphoenix.db.models import (
    Consent,
    EmailDelivery,
    EmailVerificationToken,
    Subject,
    User,
    UserSession,
)
from bvphoenix.db.session import get_db
from bvphoenix.main import app
from bvphoenix.services import rate_limit

from .conftest import skip_if_no_db

pytestmark = skip_if_no_db

OLD = "old password 1"
NEW = "new password 2"


@pytest.fixture(autouse=True)
def _quiet_limits(monkeypatch):
    monkeypatch.setattr(rate_limit.limiter, "enabled", False)
    monkeypatch.setattr(
        rate_limit, "_backend", rate_limit.LockoutBackend(redis_url="redis://127.0.0.1:1/0")
    )


@pytest.fixture
def verification_required(monkeypatch):
    monkeypatch.setattr(get_settings(), "require_email_verification", True)


@pytest_asyncio.fixture
async def accounts(db_session):
    created: list[uuid.UUID] = []

    async def make(email: str, *, verified: bool) -> User:
        sid = uuid.uuid4()
        db_session.add(Subject(id=sid, kind="user", display_name="Before"))
        await db_session.flush()
        u = User(
            subject_id=sid,
            email=email,
            password_hash=hash_password(OLD),
            email_verified_at=datetime.now(UTC) if verified else None,
        )
        db_session.add(u)
        await db_session.commit()
        created.append(sid)
        return u

    make.created = created
    yield make
    for sid in created:
        await db_session.execute(Subject.__table__.delete().where(Subject.id == sid))
    await db_session.commit()


@asynccontextmanager
async def _browser(db) -> AsyncIterator[AsyncClient]:
    async def _db():
        yield db

    previous = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = _db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app, client=("198.51.100.40", 5555)),
            base_url="http://test",
        ) as client:
            yield client
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)


def _email() -> str:
    return f"reg-{uuid.uuid4().hex[:10]}@example.com"


async def _register(c: AsyncClient, email: str, name: str = "After"):
    return await c.post("/api/auth/register", json={"email": email, "display_name": name})


async def _mails(db, email: str) -> list[str]:
    rows = (
        (
            await db.execute(
                select(EmailDelivery.purpose).where(EmailDelivery.recipient_email == email)
            )
        )
        .scalars()
        .all()
    )
    return sorted(rows)


async def _user(db, email: str) -> User:
    return (
        await db.execute(
            select(User).where(User.email == email).execution_options(populate_existing=True)
        )
    ).scalar_one()


# --------------------------------------------------------------------
# One answer for every address
# --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_new_and_existing_addresses_get_the_same_answer(
    db_session, accounts, verification_required
):
    taken = _email()
    await accounts(taken, verified=True)
    fresh = _email()
    async with _browser(db_session) as c:
        a = await _register(c, fresh)
        b = await _register(c, taken)
    created = (
        await db_session.execute(select(User.subject_id).where(User.email == fresh))
    ).scalar_one()
    accounts.created.append(created)
    assert a.status_code == b.status_code == 202, (a.text, b.text)
    assert a.json() == b.json() == {"status": "check_your_mail"}
    assert "set-cookie" not in a.headers and "set-cookie" not in b.headers
    assert (await _user(db_session, fresh)).password_hash is None
    # Consent is recorded at the proof of the mailbox, not by whoever
    # filled in the form.
    assert (
        await db_session.execute(select(Consent.id).where(Consent.user_subject_id == created))
    ).first() is None
    assert await _mails(db_session, fresh) == ["email_verification"]


@pytest.mark.asyncio
async def test_a_verified_account_is_told_by_mail_and_left_alone(
    db_session, accounts, verification_required
):
    email = _email()
    before = await accounts(email, verified=True)
    async with _browser(db_session) as c:
        await _register(c, email)
    after = await _user(db_session, email)
    assert after.subject_id == before.subject_id
    assert verify_password(OLD, after.password_hash)
    assert await _mails(db_session, email) == ["account_exists"]


@pytest.mark.asyncio
async def test_an_unverified_account_is_left_alone_and_its_mailbox_gets_the_link(
    db_session, accounts, verification_required
):
    """Registering over an account nobody has verified changes nothing on
    it; the mailbox gets the link that sets the password, which is what
    takes the account over from whoever created it."""
    email = _email()
    pending = await accounts(email, verified=False)
    async with _browser(db_session) as c:
        r = await _register(c, email, name="Somebody")
    assert r.status_code == 202
    after = await _user(db_session, email)
    assert after.subject_id == pending.subject_id
    assert verify_password(OLD, after.password_hash)
    assert after.email_verified_at is None
    assert await _mails(db_session, email) == ["email_verification"]


@pytest.mark.asyncio
async def test_registration_takes_no_password(db_session):
    email = _email()
    async with _browser(db_session) as c:
        r = await c.post(
            "/api/auth/register", json={"email": email, "password": NEW, "display_name": "X"}
        )
    assert r.status_code == 422, r.text
    assert (
        await db_session.execute(select(User.subject_id).where(User.email == email))
    ).first() is None


@pytest.mark.asyncio
async def test_register_cannot_be_used_to_flood_a_mailbox(
    db_session, accounts, verification_required
):
    email = _email()
    await accounts(email, verified=True)
    async with _browser(db_session) as c:
        answers = [(await _register(c, email)).status_code for _ in range(4)]
    assert answers == [202] * 4
    assert await _mails(db_session, email) == ["account_exists"]


def test_the_answer_is_given_before_the_address_is_looked_up():
    """Without bcrypt nothing dominates a registration, and an address
    with an account answered in 0.47 to 0.89 of the time of a new one,
    over five runs, which a caller can average into an answer. A timing
    threshold in a test is the wrong instrument (it failed one run in
    five at 0.5); the property that removes the difference is structural:
    these routes take no database session, so nothing that depends on the
    address can happen before the response."""
    from fastapi.routing import APIRoute

    from bvphoenix.db.session import get_db

    def calls(dependant) -> set:
        found = {dependant.call}
        for sub in dependant.dependencies:
            found |= calls(sub)
        return found

    routes = {r.path: r for r in app.routes if isinstance(r, APIRoute) and "POST" in r.methods}
    for path in (
        "/api/auth/register",
        "/api/auth/forgot-password",
        "/api/auth/resend-verification",
    ):
        assert get_db not in calls(routes[path].dependant), path


# --------------------------------------------------------------------
# Codes and flags the pages read
# --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_wrong_password_answers_a_stable_code(db_session, accounts):
    email = _email()
    await accounts(email, verified=True)
    async with _browser(db_session) as c:
        r = await c.post("/api/auth/login", json={"email": email, "password": "wrong"})
    assert r.status_code == 401
    assert r.json()["type"].endswith("/invalid_credentials")


@pytest.mark.asyncio
async def test_the_login_page_learns_whether_sso_is_on(db_session, monkeypatch):
    async with _browser(db_session) as c:
        off = await c.get("/api/system/features")
        s = get_settings()
        for k, v in {
            "oidc_issuer": "https://idp.example",
            "oidc_client_id": "x",
            "oidc_client_secret": "y",
            "oidc_redirect_uri": "http://test/api/auth/oidc/callback",
        }.items():
            monkeypatch.setattr(s, k, v)
        on = await c.get("/api/system/features")
    assert off.json()["oidc_login"] is False
    assert on.json()["oidc_login"] is True


@pytest.mark.asyncio
async def test_without_verification_a_registration_still_opens_no_session(db_session, monkeypatch):
    """With verification off the account still has no password until the
    link sets one, so there is nothing a session here would rest on, and
    signing in whoever typed an address is the hijack in another form."""
    monkeypatch.setattr(get_settings(), "require_email_verification", False)
    email = _email()
    async with _browser(db_session) as c:
        r = await _register(c, email)
        me = await c.get("/api/auth/me")
    created = (
        await db_session.execute(select(User.subject_id).where(User.email == email))
    ).scalar_one()
    # Teardown: the Subject row cascades to the user.
    await db_session.execute(Subject.__table__.delete().where(Subject.id == created))
    await db_session.commit()
    assert r.status_code == 202
    assert "set-cookie" not in r.headers
    assert me.status_code == 401
