"""Whoever proves a mailbox chooses the password of its account.

Registration, and the claim of a share link, took a password from
whoever filled in the form, for any address, and then mailed the address
"confirm your address". Clicking it verified the account with the
password it already had: a pre-account hijack. The person who registered
another's address kept signing in, now on a verified account, and every
invitation and delegation addressed to that mailbox went to them.

Pinned here:

* opening the link spends nothing and asks for a password; only the
  second call, with the password, proves the address;
* the password chosen then replaces whatever the account had, and every
  session opened before it ends, so the earlier holder is out;
* the account's invitations are collected in the same act;
* no credential issued before the proof survives it: sessions, AI
  assistants and their tokens, calendar feeds;
* a first proof records the ToS and privacy acceptance again,
  attributed to itself; a reset of a proved address leaves it alone;
* no proof removes a second factor, and a second factor is not skipped
  by the link;
* a link for an address changed since is still refused;
* a claim of a share link takes no password, keeps the guest access
  until the mailbox is proved, and is completed by the proof, from the
  link or from a reset, re-reading the link at that moment;
* the first pending claim wins while it is alive.

Observed failing against 27cb7da (before the fix), 2026-11-27, Postgres
16; the run is recorded in the commit that introduced them.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pyotp
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from bvphoenix.auth.passwords import hash_password, verify_password
from bvphoenix.auth.tokens import issue_agent_token
from bvphoenix.config import get_settings
from bvphoenix.db.models import (
    Consent,
    EmailVerificationToken,
    Grant,
    PasswordResetToken,
    Patient,
    ShareLink,
    Subject,
    User,
    UserSession,
)
from bvphoenix.db.models.agent_tokens import AgentAssistant, AgentToken
from bvphoenix.db.models.calendar_subscriptions import CalendarSubscription
from bvphoenix.db.models.gdpr import REQUIRED_CONSENT_KINDS
from bvphoenix.db.models.sharing import PUBLIC_SUBJECT_ID
from bvphoenix.db.session import get_db
from bvphoenix.main import app
from bvphoenix.services import rate_limit
from bvphoenix.services.account_provisioning import issue_verification_token

from .conftest import skip_if_no_db

pytestmark = skip_if_no_db

SQUATTER = "squatter password 1"
OWNER = "owner password 2"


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
async def world(db_session):
    subjects: list[uuid.UUID] = []
    patients: list[uuid.UUID] = []

    async def account(
        email: str | None = None,
        *,
        password: str | None = SQUATTER,
        verified: bool = False,
        mfa: bool = False,
    ) -> User:
        sid = uuid.uuid4()
        db_session.add(Subject(id=sid, kind="user", display_name="Somebody"))
        await db_session.flush()
        u = User(
            subject_id=sid,
            email=email or f"mbx-{uuid.uuid4().hex[:10]}@example.com",
            password_hash=hash_password(password) if password else None,
            email_verified_at=datetime.now(UTC) if verified else None,
        )
        if mfa:
            u.mfa_secret = pyotp.random_base32()
            u.mfa_enabled_at = datetime.now(UTC)
        db_session.add(u)
        await db_session.commit()
        subjects.append(sid)
        return u

    owner = await account(password=OWNER, verified=True)
    patient = Patient(display_name="Record subject", managed_by_subject_id=owner.subject_id)
    db_session.add(patient)
    await db_session.commit()
    patients.append(patient.id)

    async def link(*, to: str | None = None, mode: str = "anonymous") -> ShareLink:
        grant = Grant(
            resource_kind="patient",
            resource_id=patient.id,
            grantor_subject_id=owner.subject_id,
            grantee_subject_id=PUBLIC_SUBJECT_ID,
            permissions=["read:metadata"],
        )
        db_session.add(grant)
        await db_session.flush()
        row = ShareLink(
            grant_id=grant.id,
            token=f"tok-{uuid.uuid4().hex}",
            mode=mode,
            recipient_email=to,
            recipient_name="Recipient",
        )
        db_session.add(row)
        await db_session.commit()
        return row

    class World:
        pass

    w = World()
    w.account = account
    w.link = link
    w.subjects = subjects
    yield w
    for pid in patients:
        await db_session.execute(Grant.__table__.delete().where(Grant.resource_id == pid))
        await db_session.execute(Patient.__table__.delete().where(Patient.id == pid))
    created = (
        (await db_session.execute(select(User.subject_id).where(User.email.like("mbx-%"))))
        .scalars()
        .all()
    )
    for sid in {*subjects, *created}:
        await db_session.execute(Subject.__table__.delete().where(Subject.id == sid))
    await db_session.commit()


@asynccontextmanager
async def _browser(db, peer: str = "198.51.100.60") -> AsyncIterator[AsyncClient]:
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


async def _fresh(db, model, *where):
    return (
        await db.execute(select(model).where(*where).execution_options(populate_existing=True))
    ).scalar_one()


async def _squatter_session(db, user: User) -> uuid.UUID:
    later = datetime.now(UTC) + timedelta(days=30)
    sid = uuid.uuid4()
    db.add(
        UserSession(
            id=sid,
            user_subject_id=user.subject_id,
            policy="standard",
            created_at=datetime.now(UTC),
            last_seen_at=datetime.now(UTC),
            idle_expires_at=later,
            hard_expires_at=later,
            mfa_satisfied=False,
        )
    )
    await db.commit()
    return sid


async def _link_for(db, user: User) -> str:
    raw = await issue_verification_token(db, user, get_settings())
    await db.commit()
    return raw


async def _login(c: AsyncClient, email: str, password: str):
    return await c.post("/api/auth/login", json={"email": email, "password": password})


def _code(r) -> str:
    body = r.json()
    return body.get("reason") or body.get("type", "").rsplit("/", 1)[-1]


# --------------------------------------------------------------------
# The verification link
# --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_confirming_an_address_does_not_validate_somebody_elses_password(
    db_session, world, verification_required
):
    """The pre-account hijack, end to end. Somebody created the account
    with a password of their own and holds a session; an invitation is
    waiting for the address. The owner of the mailbox opens the link."""
    squat = await world.account(password=SQUATTER)
    squat_session = await _squatter_session(db_session, squat)
    invitation = await world.link(to=squat.email)
    raw = await _link_for(db_session, squat)

    async with _browser(db_session) as owner:
        opened = await owner.post("/api/auth/verify-email", json={"token": raw})
        assert opened.status_code == 200, opened.text
        assert opened.json()["status"] == "password_required"
        assert opened.json()["email"] == squat.email
        assert "set-cookie" not in opened.headers
        unproved = await _fresh(db_session, User, User.subject_id == squat.subject_id)
        assert unproved.email_verified_at is None, "opening the link must prove nothing yet"

        chosen = await owner.post(
            "/api/auth/verify-email", json={"token": raw, "new_password": OWNER}
        )
        assert chosen.status_code == 200, chosen.text
        assert chosen.json()["status"] == "verified"
        assert chosen.json()["access_token"]
        assert (await owner.get("/api/auth/me")).status_code == 200

    async with _browser(db_session, peer="203.0.113.9") as squatter:
        locked_out = await _login(squatter, squat.email, SQUATTER)
    assert locked_out.status_code == 401, locked_out.text

    after = await _fresh(db_session, User, User.subject_id == squat.subject_id)
    assert after.email_verified_at is not None
    assert verify_password(OWNER, after.password_hash)
    old = await _fresh(db_session, UserSession, UserSession.id == squat_session)
    assert old.revoked_at is not None, "the squatter's session must end"
    grant = await _fresh(db_session, Grant, Grant.id == invitation.grant_id)
    assert grant.grantee_subject_id == squat.subject_id


@pytest.mark.asyncio
async def test_opening_the_link_spends_nothing(db_session, world, verification_required):
    """A mail scanner opens every link first; that must not use it up."""
    user = await world.account(password=None)
    raw = await _link_for(db_session, user)
    async with _browser(db_session) as c:
        first = await c.post("/api/auth/verify-email", json={"token": raw})
        second = await c.post("/api/auth/verify-email", json={"token": raw})
    assert first.json()["status"] == second.json()["status"] == "password_required"
    row = await _fresh(
        db_session,
        EmailVerificationToken,
        EmailVerificationToken.token_hash == hashlib.sha256(raw.encode()).hexdigest(),
    )
    assert row.used_at is None


@pytest.mark.asyncio
async def test_no_credential_of_the_earlier_holder_survives_the_proof(
    db_session, world, verification_required
):
    """Sessions were the only credential the proof ended. An AI assistant
    the squatter connected before it kept acting as the owner, on every
    patient shared with it then and later; a calendar feed kept reading.
    Each is checked by using it, before and after."""
    squat = await world.account(password=SQUATTER)
    # Both ways an assistant authenticates: its client secret (bearer-hash
    # path) and a legacy agent JWT bound to it (``agent_tokens``).
    secret = "assistant-secret-" + uuid.uuid4().hex
    assistant = AgentAssistant(
        id=uuid.uuid4(),
        owner_subject_id=squat.subject_id,
        label="Claude",
        permissions=["patients:read"],
        identifiable_data_acknowledged_at=datetime.now(UTC),
        client_id="cid-" + uuid.uuid4().hex[:12],
        client_secret_hash=hashlib.sha256(secret.encode()).hexdigest(),
        client_secret_prefix=secret[:8],
    )
    db_session.add(assistant)
    await db_session.flush()
    token_id = uuid.uuid4()
    jwt_raw, token_hash = issue_agent_token(
        agent_token_id=token_id,
        owner_subject_id=squat.subject_id,
        scope=["patients:read"],
        ttl_seconds=3600,
    )
    db_session.add(
        AgentToken(
            id=token_id,
            assistant_id=assistant.id,
            token_hash=token_hash,
            token_tail=jwt_raw[-8:],
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
    )
    patient = Patient(display_name="Squatter's record", managed_by_subject_id=squat.subject_id)
    db_session.add(patient)
    await db_session.flush()
    feed = CalendarSubscription(
        patient_id=patient.id, label="feed", created_by_subject_id=squat.subject_id
    )
    db_session.add(feed)
    await db_session.commit()
    raw = await _link_for(db_session, squat)

    async with _browser(db_session) as c:
        bearers = {"secret": secret, "jwt": jwt_raw}
        before = {
            k: (await c.get("/api/me/scopes", headers={"Authorization": f"Bearer {v}"})).status_code
            for k, v in bearers.items()
        }
        proved = await c.post("/api/auth/verify-email", json={"token": raw, "new_password": OWNER})
        c.cookies.clear()
        after = {
            k: (await c.get("/api/me/scopes", headers={"Authorization": f"Bearer {v}"})).status_code
            for k, v in bearers.items()
        }
    assert before == {"secret": 200, "jwt": 200}, before
    assert proved.json()["status"] == "verified", proved.text
    assert after == {"secret": 401, "jwt": 401}, "the squatter's assistant must stop acting"
    gone = await _fresh(db_session, AgentAssistant, AgentAssistant.id == assistant.id)
    assert gone.revoked_at is not None and gone.client_secret_hash is None
    stale_feed = await _fresh(db_session, CalendarSubscription, CalendarSubscription.id == feed.id)
    assert stale_feed.revoked_at is not None
    await db_session.execute(Patient.__table__.delete().where(Patient.id == patient.id))
    await db_session.commit()


@pytest.mark.asyncio
async def test_the_first_proof_records_the_consent_as_its_own(
    db_session, world, verification_required
):
    """The ToS and privacy acceptance recorded at the form was given by
    whoever filled it in. The first proof closes those episodes and
    records new ones, attributed to itself."""
    squat = await world.account(password=SQUATTER)
    db_session.add_all(
        Consent(user_subject_id=squat.subject_id, kind=k, metadata_={"source": "registration"})
        for k in REQUIRED_CONSENT_KINDS
    )
    await db_session.commit()
    raw = await _link_for(db_session, squat)
    async with _browser(db_session) as c:
        r = await c.post("/api/auth/verify-email", json={"token": raw, "new_password": OWNER})
    assert r.json()["status"] == "verified", r.text
    rows = (
        (
            await db_session.execute(
                select(Consent)
                .where(Consent.user_subject_id == squat.subject_id)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    live = {(row.kind, row.metadata_.get("source")) for row in rows if row.revoked_at is None}
    assert live == {(k, "mailbox_proof") for k in REQUIRED_CONSENT_KINDS}
    assert all(
        row.revoked_at is not None for row in rows if row.metadata_["source"] == "registration"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("verified", [False, True], ids=["never_verified", "verified"])
async def test_the_mailbox_alone_never_removes_a_second_factor(
    db_session, world, verification_required, verified
):
    """An admin created by ``cli/admin.py create-user`` has no
    ``email_verified_at``, and ``mfa-bootstrap`` enrols it like that. If
    the first proof removed the factor, a reset from the mailbox, then a
    login, would mail the enrolment link to that same mailbox: the whole
    admin account for whoever holds the mailbox alone. So neither a
    first proof nor a later one touches it, and the login still asks for
    the code."""
    user = await world.account(password=SQUATTER, verified=verified, mfa=True)
    user.is_admin = True
    raw = "reset-" + uuid.uuid4().hex
    db_session.add(
        PasswordResetToken(
            user_subject_id=user.subject_id,
            token_hash=hashlib.sha256(raw.encode()).hexdigest(),
            expires_at=datetime.now(UTC) + timedelta(minutes=15),
        )
    )
    await db_session.commit()
    async with _browser(db_session) as c:
        r = await c.post("/api/auth/reset-password", json={"token": raw, "new_password": OWNER})
        login = await _login(c, user.email, OWNER)
    assert r.status_code == 204, r.text
    assert login.status_code == 401 and login.json()["detail"] == "mfa_required", login.text
    after = await _fresh(db_session, User, User.subject_id == user.subject_id)
    assert after.mfa_enabled_at is not None and after.mfa_secret is not None


@pytest.mark.asyncio
async def test_a_second_factor_is_not_skipped_by_the_verification_link(
    db_session, world, verification_required
):
    user = await world.account(password=None, mfa=True)
    raw = await _link_for(db_session, user)
    async with _browser(db_session) as c:
        r = await c.post("/api/auth/verify-email", json={"token": raw, "new_password": OWNER})
        me = await c.get("/api/auth/me")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "verified" and r.json()["access_token"] is None
    assert "set-cookie" not in r.headers
    assert me.status_code == 401
    after = await _fresh(db_session, User, User.subject_id == user.subject_id)
    assert after.mfa_enabled_at is not None


@pytest.mark.asyncio
async def test_a_reset_of_a_proved_address_leaves_the_consents_alone(
    db_session, world, verification_required
):
    user = await world.account(password=SQUATTER, verified=True)
    raw = "reset-" + uuid.uuid4().hex
    db_session.add(
        PasswordResetToken(
            user_subject_id=user.subject_id,
            token_hash=hashlib.sha256(raw.encode()).hexdigest(),
            expires_at=datetime.now(UTC) + timedelta(minutes=15),
        )
    )
    await db_session.commit()
    async with _browser(db_session) as c:
        r = await c.post("/api/auth/reset-password", json={"token": raw, "new_password": OWNER})
    assert r.status_code == 204, r.text
    assert (
        await db_session.execute(
            select(Consent.id).where(Consent.user_subject_id == user.subject_id)
        )
    ).first() is None


@pytest.mark.asyncio
async def test_a_link_for_an_address_changed_since_is_refused(
    db_session, world, verification_required
):
    user = await world.account(password=None)
    raw = await _link_for(db_session, user)
    user.email = f"mbx-{uuid.uuid4().hex[:10]}@example.com"
    await db_session.commit()
    async with _browser(db_session) as c:
        r = await c.post("/api/auth/verify-email", json={"token": raw, "new_password": OWNER})
    assert r.status_code == 400, r.text
    assert _code(r) == "verification_link_invalid"


@pytest.mark.asyncio
async def test_a_reset_is_the_same_act(db_session, world, verification_required):
    """Every other link of the account is spent by it, the verification
    ones included, and the address counts as proved."""
    squat = await world.account(password=SQUATTER)
    pending_verification = await _link_for(db_session, squat)
    raw, sibling = ("reset-" + uuid.uuid4().hex for _ in range(2))
    for value in (raw, sibling):
        db_session.add(
            PasswordResetToken(
                user_subject_id=squat.subject_id,
                token_hash=hashlib.sha256(value.encode()).hexdigest(),
                expires_at=datetime.now(UTC) + timedelta(minutes=15),
            )
        )
    await db_session.commit()
    async with _browser(db_session) as c:
        reset = await c.post("/api/auth/reset-password", json={"token": raw, "new_password": OWNER})
        stale = await c.post(
            "/api/auth/verify-email",
            json={"token": pending_verification, "new_password": SQUATTER},
        )
        # A squatter who asked for a reset of their own before the owner
        # did must not be able to use it afterwards.
        stale_reset = await c.post(
            "/api/auth/reset-password", json={"token": sibling, "new_password": SQUATTER}
        )
    assert reset.status_code == 204, reset.text
    assert stale.json()["status"] == "already_verified", stale.text
    assert stale_reset.status_code == 400, stale_reset.text
    after = await _fresh(db_session, User, User.subject_id == squat.subject_id)
    assert after.email_verified_at is not None
    assert verify_password(OWNER, after.password_hash)


# --------------------------------------------------------------------
# Claiming a share link
# --------------------------------------------------------------------


async def _open_as_guest(c: AsyncClient, link: ShareLink):
    r = await c.post(f"/api/shared/{link.token}/verify", json={"password": None})
    assert r.status_code == 200, r.text


async def _claimant(db, email: str) -> User:
    return await _fresh(db, User, User.email == email)


async def _verification_token_for(db, user: User) -> str:
    """The claim mailed a link; tests cannot read the mail, so they mint
    a sibling the same way and use that."""
    return await _link_for(db, user)


@pytest.mark.asyncio
async def test_a_claim_takes_no_password(db_session, world):
    link = await world.link()
    async with _browser(db_session) as c:
        r = await c.post(
            f"/api/share-links/{link.token}/claim",
            json={"email": "mbx-x@example.com", "password": SQUATTER},
        )
    assert r.status_code == 422, r.text


@pytest.mark.asyncio
async def test_a_claim_keeps_the_guest_access_until_the_mailbox_speaks(
    db_session, world, verification_required
):
    link = await world.link()
    email = f"mbx-{uuid.uuid4().hex[:10]}@example.com"
    async with _browser(db_session) as guest, _browser(db_session) as forwarded:
        await _open_as_guest(guest, link)
        await _open_as_guest(forwarded, link)
        claimed = await guest.post("/api/share-sessions/claim", json={"email": email})
        assert claimed.status_code == 202, claimed.text
        assert claimed.json() == {"status": "check_your_mail"}
        assert "set-cookie" not in claimed.headers
        assert (await guest.get("/api/auth/me")).json()["is_anonymous_share"] is True

        account = await _claimant(db_session, email)
        assert account.password_hash is None
        held = await _fresh(db_session, Grant, Grant.id == link.grant_id)
        assert held.grantee_subject_id == PUBLIC_SUBJECT_ID, "nothing moves before the proof"

        raw = await _verification_token_for(db_session, account)
        proved = await guest.post(
            "/api/auth/verify-email", json={"token": raw, "new_password": OWNER}
        )
        assert proved.status_code == 200, proved.text
        assert (await guest.get("/api/auth/me")).json()["is_anonymous_share"] is False

        stale_guest = await forwarded.get("/api/auth/me")
        reopened = await forwarded.post(f"/api/shared/{link.token}/verify", json={})
    assert stale_guest.status_code == 401, "the link stops being a guest credential at the proof"
    assert reopened.status_code == 409 and _code(reopened) == "claimed"
    moved = await _fresh(db_session, Grant, Grant.id == link.grant_id)
    assert moved.grantee_subject_id == account.subject_id


@pytest.mark.asyncio
async def test_a_link_revoked_before_the_proof_does_not_move(
    db_session, world, verification_required
):
    link = await world.link()
    email = f"mbx-{uuid.uuid4().hex[:10]}@example.com"
    async with _browser(db_session) as c:
        r = await c.post(f"/api/share-links/{link.token}/claim", json={"email": email})
        assert r.status_code == 202, r.text
        grant = await _fresh(db_session, Grant, Grant.id == link.grant_id)
        grant.revoked_at = datetime.now(UTC)
        await db_session.commit()
        account = await _claimant(db_session, email)
        raw = await _verification_token_for(db_session, account)
        proved = await c.post("/api/auth/verify-email", json={"token": raw, "new_password": OWNER})
    assert proved.status_code == 200, proved.text
    after = await _fresh(db_session, Grant, Grant.id == link.grant_id)
    assert after.grantee_subject_id == PUBLIC_SUBJECT_ID


@pytest.mark.asyncio
async def test_the_first_pending_claim_wins_while_it_lives(db_session, world):
    link = await world.link()
    first = f"mbx-{uuid.uuid4().hex[:10]}@example.com"
    second = f"mbx-{uuid.uuid4().hex[:10]}@example.com"
    async with _browser(db_session) as c:
        a = await c.post(f"/api/share-links/{link.token}/claim", json={"email": first})
        again = await c.post(f"/api/share-links/{link.token}/claim", json={"email": first})
        b = await c.post(f"/api/share-links/{link.token}/claim", json={"email": second})
        row = await _fresh(db_session, ShareLink, ShareLink.id == link.id)
        row.claim_pending_at = datetime.now(UTC) - timedelta(
            seconds=get_settings().email_verification_ttl_seconds + 1
        )
        await db_session.commit()
        c2 = await c.post(f"/api/share-links/{link.token}/claim", json={"email": second})
    assert (a.status_code, again.status_code) == (202, 202), (a.text, again.text)
    assert b.status_code == 409 and _code(b) == "claim_pending", b.text
    assert second not in b.text
    assert c2.status_code == 202, c2.text
    row = await _fresh(db_session, ShareLink, ShareLink.id == link.id)
    assert row.claim_pending_subject_id == (await _claimant(db_session, second)).subject_id


@pytest.mark.asyncio
async def test_a_reset_completes_a_pending_claim_too(db_session, world, verification_required):
    link = await world.link()
    email = f"mbx-{uuid.uuid4().hex[:10]}@example.com"
    async with _browser(db_session) as c:
        assert (
            await c.post(f"/api/share-links/{link.token}/claim", json={"email": email})
        ).status_code == 202
        forgot = await c.post("/api/auth/forgot-password", json={"email": email})
        assert forgot.status_code == 204
        account = await _claimant(db_session, email)
        raw = "reset-" + uuid.uuid4().hex
        db_session.add(
            PasswordResetToken(
                user_subject_id=account.subject_id,
                token_hash=hashlib.sha256(raw.encode()).hexdigest(),
                expires_at=datetime.now(UTC) + timedelta(minutes=15),
            )
        )
        await db_session.commit()
        reset = await c.post("/api/auth/reset-password", json={"token": raw, "new_password": OWNER})
    assert reset.status_code == 204, reset.text
    issued = (
        (
            await db_session.execute(
                select(PasswordResetToken).where(
                    PasswordResetToken.user_subject_id == account.subject_id
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(issued) == 2, "forgot-password must serve an account with no password yet"
    moved = await _fresh(db_session, Grant, Grant.id == link.grant_id)
    assert moved.grantee_subject_id == account.subject_id


@pytest.mark.asyncio
async def test_an_addressed_link_stays_claimable_until_its_account_is_proved(db_session, world):
    """The claim creates the account without a password; the landing
    page must keep offering the claim (which mails the link again), not
    a sign-in nobody can complete."""
    email = f"mbx-{uuid.uuid4().hex[:10]}@example.com"
    link = await world.link(to=email)
    async with _browser(db_session) as c:
        assert (await c.post(f"/api/share-links/{link.token}/claim", json={})).status_code == 202
        info = await c.get(f"/api/shared/{link.token}/info")
    assert info.status_code == 200, info.text
    assert info.json()["claimable"] is True and info.json()["bindable"] is False
