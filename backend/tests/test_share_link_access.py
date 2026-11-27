"""Who may turn a share link into account access, and what the link is worth after.

A share link is a capability: whoever holds the token (and, when the
grantor set one, the link's password) may open what it shares. Turning
it into access on an *account* is a second act with its own rules, and
these tests pin them:

* creating an account from a link proves the same things opening it does
  (the token, and the link password when there is one);
* once a link has been converted, it no longer opens anything as a guest,
  and the guest sessions it minted stop working;
* attaching a link to an existing account, or delegating to one, follows
  the mailbox only when the mailbox has been proved: an unverified
  account that merely carries an address is not that address's owner;
* attaching an unaddressed link needs possession of the link, so it works
  with the token, or from the guest session the token opened, and never
  from a link id alone;
* somebody who already has an account can attach the link from the guest
  session by signing in, in one step, instead of a login redirect that
  dropped the reason when it failed.

Observed failing against f1f88a8 (before the fix), 2026-11-27, with
Postgres 16: every test below except the two that only pin existing
behaviour (``..._still_refused_for_a_stranger`` and the addressed
session bind). The run is recorded in the commit that introduced them.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pyotp
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from bvphoenix.auth.passwords import hash_password
from bvphoenix.config import get_settings
from bvphoenix.db.models import Grant, Patient, ShareLink, Subject, User
from bvphoenix.db.models.sharing import PUBLIC_SUBJECT_ID
from bvphoenix.db.session import get_db
from bvphoenix.main import app
from bvphoenix.services import rate_limit

from .conftest import skip_if_no_db

pytestmark = skip_if_no_db

PASSWORD = "account password 1"
LINK_PASSWORD = "link password 1"


# --------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolated_limits(monkeypatch):
    """Memory-backed limiter, switched OFF by default, and a fresh lockout.

    Most tests are about who may do what, not about budgets; the one test
    about budgets switches the limiter on itself.
    """
    replacement = rate_limit.build_limiter("memory://")
    live = rate_limit.limiter
    for attr in ("_storage", "_limiter", "_storage_dead"):
        monkeypatch.setattr(live, attr, getattr(replacement, attr))
    monkeypatch.setattr(live, "enabled", False)
    monkeypatch.setattr(
        rate_limit, "_backend", rate_limit.LockoutBackend(redis_url="redis://127.0.0.1:1/0")
    )


@pytest_asyncio.fixture
async def world(db_session):
    """An owner, a patient record, and a factory for links on it."""
    created_subjects: list[uuid.UUID] = []
    created_patients: list[uuid.UUID] = []

    async def user(email: str | None = None, *, verified: bool = True, mfa: bool = False) -> User:
        sid = uuid.uuid4()
        email = email or f"share-{sid}@example.com"
        db_session.add(Subject(id=sid, kind="user", display_name=email))
        await db_session.flush()
        u = User(
            subject_id=sid,
            email=email,
            password_hash=hash_password(PASSWORD),
            email_verified_at=datetime.now(UTC) if verified else None,
        )
        if mfa:
            u.mfa_secret = pyotp.random_base32()
            u.mfa_enabled_at = datetime.now(UTC)
        db_session.add(u)
        await db_session.commit()
        created_subjects.append(sid)
        return u

    owner = await user()
    patient = Patient(display_name="Record subject", managed_by_subject_id=owner.subject_id)
    db_session.add(patient)
    await db_session.commit()
    created_patients.append(patient.id)

    async def link(
        *,
        mode: str = "anonymous",
        to: str | None = None,
        password: str | None = None,
        grantee: uuid.UUID = PUBLIC_SUBJECT_ID,
    ) -> ShareLink:
        grant = Grant(
            resource_kind="patient",
            resource_id=patient.id,
            grantor_subject_id=owner.subject_id,
            grantee_subject_id=grantee,
            permissions=["read:metadata"],
        )
        db_session.add(grant)
        await db_session.flush()
        row = ShareLink(
            grant_id=grant.id,
            token=f"tok-{uuid.uuid4().hex}",
            mode=mode,
            recipient_email=to,
            recipient_name="Recipient" if mode == "anonymous" else None,
            password_hash=hash_password(password) if password else None,
        )
        db_session.add(row)
        await db_session.commit()
        return row

    class World:
        pass

    w = World()
    w.user = user
    w.link = link
    w.owner = owner
    w.patient = patient
    w.created_subjects = created_subjects
    yield w

    for pid in created_patients:
        await db_session.execute(Grant.__table__.delete().where(Grant.resource_id == pid))
        await db_session.execute(Patient.__table__.delete().where(Patient.id == pid))
    for sid in created_subjects:
        await db_session.execute(Subject.__table__.delete().where(Subject.id == sid))
    await db_session.commit()


@asynccontextmanager
async def _client(db, peer: str = "198.51.100.20") -> AsyncIterator[AsyncClient]:
    """A browser: real auth dependencies, cookies kept between calls."""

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


async def _open(c: AsyncClient, link: ShareLink, password: str | None = None):
    return await c.post(f"/api/shared/{link.token}/verify", json={"password": password})


async def _login(c: AsyncClient, user: User):
    r = await c.post("/api/auth/login", json={"email": user.email, "password": PASSWORD})
    assert r.status_code == 200, r.text


async def _grantee(db, link: ShareLink) -> uuid.UUID:
    # The request committed on this same session; re-read the row rather
    # than trust the identity map. ``expire_all`` would also expire the
    # objects the assertions compare against, and reloading those lazily
    # is IO outside an awaited call.
    grant = (
        await db.execute(
            select(Grant).where(Grant.id == link.grant_id).execution_options(populate_existing=True)
        )
    ).scalar_one()
    return grant.grantee_subject_id


def _code(r) -> str:
    """The stable code of an error: the share routes' ``reason`` member
    when present, otherwise the problem type's slug."""
    body = r.json()
    if body.get("reason"):
        return body["reason"]
    return body.get("type", "").rsplit("/", 1)[-1]


# --------------------------------------------------------------------
# Creating an account from a link
# --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_claim_by_token_needs_the_link_password(db_session, world):
    link = await world.link(password=LINK_PASSWORD)
    email = f"new-{uuid.uuid4().hex}@example.com"
    async with _client(db_session) as c:
        without = await c.post(
            f"/api/share-links/{link.token}/claim", json={"password": PASSWORD, "email": email}
        )
        wrong = await c.post(
            f"/api/share-links/{link.token}/claim",
            json={"password": PASSWORD, "email": email, "link_password": "nope"},
        )
        right = await c.post(
            f"/api/share-links/{link.token}/claim",
            json={"password": PASSWORD, "email": email, "link_password": LINK_PASSWORD},
        )
    assert without.status_code == 401, without.text
    assert wrong.status_code == 401, wrong.text
    assert right.status_code == 200, right.text
    world.created_subjects.append(uuid.UUID(right.json()["subject_id"]))


@pytest.mark.asyncio
async def test_a_converted_link_no_longer_opens_as_a_guest(db_session, world):
    link = await world.link()
    email = f"new-{uuid.uuid4().hex}@example.com"
    async with _client(db_session) as owner_of_link, _client(db_session) as forwarded_to:
        # Two people opened the same link before it was converted.
        assert (await _open(owner_of_link, link)).status_code == 200
        assert (await _open(forwarded_to, link)).status_code == 200
        assert (await forwarded_to.get("/api/auth/me")).status_code == 200

        claimed = await owner_of_link.post(
            "/api/share-sessions/claim", json={"password": PASSWORD, "email": email}
        )
        assert claimed.status_code == 200, claimed.text
        world.created_subjects.append(uuid.UUID(claimed.json()["subject_id"]))

        stale_guest = await forwarded_to.get("/api/auth/me")
        reopened = await _open(forwarded_to, link)
    assert stale_guest.status_code == 401, stale_guest.text
    assert reopened.status_code == 409, reopened.text
    assert _code(reopened) == "claimed"


# --------------------------------------------------------------------
# Following the mailbox
# --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_addressed_link_binds_only_to_a_verified_address(db_session, world):
    email = f"addressed-{uuid.uuid4().hex}@example.com"
    squatter = await world.user(email, verified=False)
    link = await world.link(mode="claim", to=email)
    async with _client(db_session) as c:
        await _login(c, squatter)
        r = await c.post(f"/api/share-links/{link.token}/bind")
    assert r.status_code == 403, r.text
    assert _code(r) == "email_not_verified"
    assert await _grantee(db_session, link) == PUBLIC_SUBJECT_ID


@pytest.mark.asyncio
async def test_an_addressed_link_still_binds_by_session_to_its_verified_addressee(
    db_session, world
):
    email = f"addressed-{uuid.uuid4().hex}@example.com"
    addressee = await world.user(email)
    link = await world.link(mode="claim", to=email)
    async with _client(db_session) as c:
        await _login(c, addressee)
        r = await c.post("/api/share-sessions/bind", json={"share_link_id": str(link.id)})
    assert r.status_code == 200, r.text
    assert await _grantee(db_session, link) == addressee.subject_id


@pytest.mark.asyncio
async def test_a_delegation_does_not_land_on_an_unverified_account(db_session, world):
    from bvphoenix.services.patient_delegation import _resolve_or_create_grantee

    email = f"delegate-{uuid.uuid4().hex}@example.com"
    squatter = await world.user(email, verified=False)
    grantee, attached = await _resolve_or_create_grantee(db_session, email=email)
    assert (grantee, attached) == (PUBLIC_SUBJECT_ID, False)

    squatter.email_verified_at = datetime.now(UTC)
    await db_session.commit()
    grantee, attached = await _resolve_or_create_grantee(db_session, email=email)
    assert (grantee, attached) == (squatter.subject_id, True)


# --------------------------------------------------------------------
# Attaching an unaddressed link
# --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_unaddressed_link_binds_to_the_signed_in_holder_of_its_token(db_session, world):
    member = await world.user()
    link = await world.link()
    async with _client(db_session) as c:
        await _login(c, member)
        r = await c.post(f"/api/share-links/{link.token}/bind")
    assert r.status_code == 200, r.text
    assert await _grantee(db_session, link) == member.subject_id


@pytest.mark.asyncio
async def test_an_unaddressed_link_with_a_password_needs_it_to_bind(db_session, world):
    member = await world.user()
    link = await world.link(password=LINK_PASSWORD)
    async with _client(db_session) as c:
        await _login(c, member)
        without = await c.post(f"/api/share-links/{link.token}/bind")
        right = await c.post(
            f"/api/share-links/{link.token}/bind", json={"link_password": LINK_PASSWORD}
        )
    assert without.status_code == 401, without.text
    assert right.status_code == 200, right.text


@pytest.mark.asyncio
async def test_an_unaddressed_link_is_still_refused_for_a_stranger_by_id(db_session, world):
    """A link id is not possession: it appears in places the token never
    does, so it cannot be what attaches an unaddressed link."""
    stranger = await world.user()
    link = await world.link()
    async with _client(db_session) as c:
        await _login(c, stranger)
        r = await c.post("/api/share-sessions/bind", json={"share_link_id": str(link.id)})
    assert r.status_code == 403, r.text
    assert await _grantee(db_session, link) == PUBLIC_SUBJECT_ID


@pytest.mark.asyncio
async def test_an_existing_account_attaches_from_the_guest_session_in_one_step(db_session, world):
    member = await world.user()
    link = await world.link(password=LINK_PASSWORD)
    async with _client(db_session) as c:
        assert (await _open(c, link, LINK_PASSWORD)).status_code == 200
        wrong = await c.post(
            "/api/share-sessions/attach", json={"email": member.email, "password": "nope"}
        )
        right = await c.post(
            "/api/share-sessions/attach", json={"email": member.email, "password": PASSWORD}
        )
        me = await c.get("/api/auth/me")
    assert wrong.status_code == 401, wrong.text
    assert right.status_code == 200, right.text
    assert me.status_code == 200 and me.json()["subject_id"] == str(member.subject_id)
    assert me.json()["is_anonymous_share"] is False
    assert await _grantee(db_session, link) == member.subject_id


@pytest.mark.asyncio
async def test_attaching_from_the_guest_session_asks_for_the_second_factor(db_session, world):
    member = await world.user(mfa=True)
    link = await world.link()
    async with _client(db_session) as c:
        assert (await _open(c, link)).status_code == 200
        first = await c.post(
            "/api/share-sessions/attach", json={"email": member.email, "password": PASSWORD}
        )
        code = pyotp.TOTP(member.mfa_secret).now()
        second = await c.post(
            "/api/share-sessions/attach",
            json={"email": member.email, "password": PASSWORD, "totp_code": code},
        )
    # Same shape as ``/auth/login``, which the login page already reads.
    assert first.status_code == 401 and first.json()["detail"] == "mfa_required", first.text
    assert second.status_code == 200, second.text
    assert await _grantee(db_session, link) == member.subject_id


@pytest.mark.asyncio
async def test_attach_is_only_for_a_guest_session(db_session, world):
    member = await world.user()
    async with _client(db_session) as c:
        r = await c.post(
            "/api/share-sessions/attach", json={"email": member.email, "password": PASSWORD}
        )
    assert r.status_code in (401, 403), r.text


# --------------------------------------------------------------------
# Budgets
# --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_claim_is_rate_limited_per_origin(db_session, world, monkeypatch):
    monkeypatch.setattr(get_settings(), "trusted_proxies", "127.0.0.1")
    monkeypatch.setattr(rate_limit.limiter, "enabled", True)
    link = await world.link()
    codes = []
    async with _client(db_session) as c:
        for _ in range(rate_limit.SHARE_CLAIM_LIMIT_PER_MINUTE + 1):
            r = await c.post(
                f"/api/share-links/{link.token}/claim",
                # An address that already has an account: every attempt is
                # refused, so the budget is what is being counted.
                json={"password": PASSWORD, "email": world.owner.email},
            )
            codes.append(r.status_code)
    assert codes[-1] == 429, codes
