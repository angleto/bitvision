"""The terms and the privacy policy are accepted explicitly, in a version.

Registration recorded ToS and privacy acceptance that nobody was shown:
there were no texts. The texts now ship with the backend, versioned
(``services.legal``), and once they are in force the first proof of an
address (the link that sets the password, or a reset of an address never
proved) needs a ticked box naming the versions the page showed. The
consent rows then say which version, and that it was explicit. While the
texts are drafts nothing is asked, and nothing claims a version.

Pinned here:

* the shipped texts load, in both languages, with one version each, and
  are served publicly;
* with the texts in force, a first proof without the acceptance, or with
  versions older than the current ones, changes nothing: password, link
  and address stay as they were, and the answer names what to accept;
* with it, the consent rows carry the versions and ``explicit``;
* the link's first answer tells the page which versions to show;
* a reset of an address already proved does not ask again;
* while the texts are drafts, the proof goes through without it and the
  rows carry no version.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from bvphoenix.auth.passwords import verify_password
from bvphoenix.config import get_settings
from bvphoenix.db.models import (
    Consent,
    EmailVerificationToken,
    PasswordResetToken,
    Subject,
    User,
    UserSession,
)
from bvphoenix.db.models.gdpr import REQUIRED_CONSENT_KINDS
from bvphoenix.db.session import get_db
from bvphoenix.main import app
from bvphoenix.services import legal, rate_limit
from bvphoenix.services.account_provisioning import issue_verification_token

from .conftest import skip_if_no_db

PASSWORD = "chosen password 1"
IN_FORCE = {"terms_of_service": "2030-01-01", "privacy_policy": "2030-01-02"}


@pytest.fixture(autouse=True)
def _quiet_limits(monkeypatch):
    monkeypatch.setattr(rate_limit.limiter, "enabled", False)


@pytest.fixture
def texts_in_force(tmp_path, monkeypatch):
    for kind, version in IN_FORCE.items():
        for lang in legal.LANGUAGES:
            (tmp_path / f"{kind}.{lang}.md").write_text(
                f"---\nversion: {version}\nstatus: in_force\n---\n# {kind} {lang}\n",
                encoding="utf-8",
            )
    monkeypatch.setattr(legal, "LEGAL_DIR", tmp_path)
    legal.documents.cache_clear()
    yield
    legal.documents.cache_clear()


@pytest_asyncio.fixture
async def unproved(db_session):
    made: list[uuid.UUID] = []

    async def make() -> User:
        sid = uuid.uuid4()
        db_session.add(Subject(id=sid, kind="user", display_name="New"))
        await db_session.flush()
        user = User(subject_id=sid, email=f"terms-{uuid.uuid4().hex[:10]}@example.com")
        db_session.add(user)
        await db_session.commit()
        made.append(sid)
        return user

    yield make
    for sid in made:
        await db_session.execute(Subject.__table__.delete().where(Subject.id == sid))
    await db_session.commit()


@asynccontextmanager
async def _client(db) -> AsyncIterator[AsyncClient]:
    async def _db():
        yield db

    previous = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = _db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app, client=("198.51.100.70", 5555)),
            base_url="http://test",
        ) as client:
            yield client
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)


async def _fresh(db, model, *where):
    return (
        await db.execute(select(model).where(*where).execution_options(populate_existing=True))
    ).scalar_one()


async def _consents(db, user: User) -> list[Consent]:
    return (
        (
            await db.execute(
                select(Consent)
                .where(Consent.user_subject_id == user.subject_id)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )


def test_the_shipped_texts_load_in_both_languages():
    legal.documents.cache_clear()
    docs = legal.documents()
    assert set(docs) == {(k, lang) for k in REQUIRED_CONSENT_KINDS for lang in legal.LANGUAGES}
    assert all(d.body_md.strip() for d in docs.values())


@pytest.mark.asyncio
async def test_the_texts_are_public(db_session):
    async with _client(db_session) as c:
        index = await c.get("/api/legal")
        terms = await c.get("/api/legal/terms_of_service", params={"lang": "en"})
        missing = await c.get("/api/legal/marketing_email")
    assert index.status_code == 200
    assert {d["kind"] for d in index.json()["documents"]} == set(REQUIRED_CONSENT_KINDS)
    assert terms.status_code == 200 and terms.json()["lang"] == "en"
    assert terms.json()["body_md"]
    assert missing.status_code == 404


@pytest.mark.asyncio
@skip_if_no_db
async def test_a_first_proof_without_the_acceptance_changes_nothing(
    db_session, unproved, texts_in_force
):
    user = await unproved()
    raw = await issue_verification_token(db_session, user, get_settings())
    # A login made before the link was opened: a refused proof must not
    # end it, because a refused proof is no proof.
    later = datetime.now(UTC) + timedelta(days=30)
    login = uuid.uuid4()
    db_session.add(
        UserSession(
            id=login,
            user_subject_id=user.subject_id,
            policy="standard",
            created_at=datetime.now(UTC),
            last_seen_at=datetime.now(UTC),
            idle_expires_at=later,
            hard_expires_at=later,
            mfa_satisfied=False,
        )
    )
    await db_session.commit()
    # The refusal rolls the request's session back, which here is the
    # test's too: read nothing off ``user`` after it.
    sid = user.subject_id
    async with _client(db_session) as c:
        opened = await c.post("/api/auth/verify-email", json={"token": raw})
        without = await c.post(
            "/api/auth/verify-email", json={"token": raw, "new_password": PASSWORD}
        )
        stale = await c.post(
            "/api/auth/verify-email",
            json={
                "token": raw,
                "new_password": PASSWORD,
                "accepted_terms": {**IN_FORCE, "privacy_policy": "2029-12-31"},
            },
        )
    assert opened.json()["terms"] == IN_FORCE
    for r in (without, stale):
        assert r.status_code == 422, r.text
        assert r.json()["type"].endswith("/terms_acceptance_required")
        assert r.json()["terms"] == IN_FORCE
    after = await _fresh(db_session, User, User.subject_id == sid)
    assert after.password_hash is None and after.email_verified_at is None
    token = await _fresh(
        db_session,
        EmailVerificationToken,
        EmailVerificationToken.token_hash == hashlib.sha256(raw.encode()).hexdigest(),
    )
    assert token.used_at is None, "the link must still work after a refusal"
    assert (
        await db_session.execute(select(Consent.id).where(Consent.user_subject_id == sid))
    ).first() is None
    session = await _fresh(db_session, UserSession, UserSession.id == login)
    assert session.revoked_at is None, "a refused proof must not end a login"


@pytest.mark.asyncio
@skip_if_no_db
async def test_an_accepted_version_is_what_the_consent_says(db_session, unproved, texts_in_force):
    user = await unproved()
    raw = await issue_verification_token(db_session, user, get_settings())
    await db_session.commit()
    async with _client(db_session) as c:
        r = await c.post(
            "/api/auth/verify-email",
            json={"token": raw, "new_password": PASSWORD, "accepted_terms": IN_FORCE},
        )
    assert r.status_code == 200 and r.json()["status"] == "verified", r.text
    rows = {row.kind: row.metadata_ for row in await _consents(db_session, user)}
    assert rows == {
        kind: {"source": "mailbox_proof", "explicit": True, "version": version}
        for kind, version in IN_FORCE.items()
    }


@pytest.mark.asyncio
@skip_if_no_db
async def test_a_reset_of_a_proved_address_does_not_ask_again(db_session, unproved, texts_in_force):
    user = await unproved()
    user.email_verified_at = datetime.now(UTC)
    raw = "reset-" + uuid.uuid4().hex
    db_session.add(
        PasswordResetToken(
            user_subject_id=user.subject_id,
            token_hash=hashlib.sha256(raw.encode()).hexdigest(),
            expires_at=datetime.now(UTC) + timedelta(minutes=15),
        )
    )
    await db_session.commit()
    async with _client(db_session) as c:
        r = await c.post("/api/auth/reset-password", json={"token": raw, "new_password": PASSWORD})
    assert r.status_code == 204, r.text
    after = await _fresh(db_session, User, User.subject_id == user.subject_id)
    assert verify_password(PASSWORD, after.password_hash)


@pytest.mark.asyncio
@skip_if_no_db
async def test_a_reset_that_is_a_first_proof_asks_for_it(db_session, unproved, texts_in_force):
    """An admin made by ``cli/admin.py create-user`` has never proved
    the address; their first reset is where they accept."""
    user = await unproved()
    raw = "reset-" + uuid.uuid4().hex
    db_session.add(
        PasswordResetToken(
            user_subject_id=user.subject_id,
            token_hash=hashlib.sha256(raw.encode()).hexdigest(),
            expires_at=datetime.now(UTC) + timedelta(minutes=15),
        )
    )
    await db_session.commit()
    async with _client(db_session) as c:
        refused = await c.post(
            "/api/auth/reset-password", json={"token": raw, "new_password": PASSWORD}
        )
        accepted = await c.post(
            "/api/auth/reset-password",
            json={"token": raw, "new_password": PASSWORD, "accepted_terms": IN_FORCE},
        )
    assert refused.status_code == 422 and refused.json()["terms"] == IN_FORCE, refused.text
    assert accepted.status_code == 204, accepted.text


@pytest.mark.asyncio
@skip_if_no_db
async def test_while_the_texts_are_drafts_nothing_is_asked(db_session, unproved):
    # The shipped files, read for real: this is the state production runs
    # in until somebody marks the texts in force.
    legal.documents.cache_clear()
    if legal.acceptance_required():
        pytest.skip("the shipped texts are in force; the draft state is no longer shipped")
    user = await unproved()
    raw = await issue_verification_token(db_session, user, get_settings())
    await db_session.commit()
    async with _client(db_session) as c:
        opened = await c.post("/api/auth/verify-email", json={"token": raw})
        r = await c.post("/api/auth/verify-email", json={"token": raw, "new_password": PASSWORD})
    assert opened.json()["terms"] is None
    assert r.json()["status"] == "verified", r.text
    rows = {row.kind: row.metadata_ for row in await _consents(db_session, user)}
    assert rows == {kind: {"source": "mailbox_proof"} for kind in REQUIRED_CONSENT_KINDS}
