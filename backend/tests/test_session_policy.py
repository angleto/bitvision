"""A login lasts as long as its owner chose, and no longer than it should.

The feature is "let me stay signed in"; the risk is that a longer bearer
credential with no way to see or kill it is worse than a short one. Most
of what follows tests the second half, because that is the half that
makes the first half safe to ship.

Real PostgreSQL: the closed set of policies, the "a persistent session
is exactly the one with no idle deadline" invariant, and the cascade
from a deleted user are constraints, not code.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.auth.tokens import decode_token, issue_access_token
from bvphoenix.config import get_settings
from bvphoenix.db.models import UserSession
from bvphoenix.db.models.sharing import PUBLIC_SUBJECT_ID
from bvphoenix.db.models.user_sessions import SESSION_HARD_MAX_SECONDS
from bvphoenix.services import sessions as svc

from .conftest import skip_if_no_db

pytestmark = skip_if_no_db


@pytest_asyncio.fixture
async def settings():
    return get_settings()


async def _verified(db: AsyncSession, user):
    user.email_verified_at = datetime.now(UTC)
    await db.flush()
    return user


# --------------------------------------------------------------------
# The policy itself
# --------------------------------------------------------------------


def test_an_unknown_policy_is_refused_not_defaulted() -> None:
    """Resolving a bad value to the shortest policy would hide a bad
    write; to the longest would be an escalation. So it raises."""
    with pytest.raises(svc.UnknownSessionPolicyError):
        svc.normalise_policy("forever")
    assert svc.normalise_policy(None) == svc.DEFAULT_POLICY


@pytest.mark.asyncio
async def test_default_is_no_longer_a_daily_password(
    db_session: AsyncSession, make_user, settings
) -> None:
    """The point of the feature: a fresh account does not ask for the
    password once a day."""
    user = await _verified(db_session, await make_user())
    assert user.session_policy == "extended"
    session = await svc.start_session(
        db_session, user=user, settings=settings, user_agent="probe", mfa_satisfied=False
    )
    assert session.policy == "extended"
    assert session.idle_expires_at is not None
    assert session.idle_expires_at - datetime.now(UTC) > timedelta(days=25)


@pytest.mark.asyncio
async def test_persistent_does_not_lapse_but_still_has_a_deadline(
    db_session: AsyncSession, make_user, settings
) -> None:
    """ "Never expires" means "never lapses from disuse", not "no
    deadline at all". A session with no deadline should not be
    storable, and the database is what says so."""
    user = await _verified(db_session, await make_user())
    user.session_policy = "persistent"
    await db_session.flush()

    session = await svc.start_session(
        db_session, user=user, settings=settings, user_agent="phone", mfa_satisfied=False
    )
    assert session.idle_expires_at is None
    assert session.hard_expires_at is not None
    horizon = datetime.now(UTC) + timedelta(seconds=SESSION_HARD_MAX_SECONDS)
    assert abs((session.hard_expires_at - horizon).total_seconds()) < 60


@pytest.mark.asyncio
async def test_the_schema_refuses_an_immortal_session(db_session: AsyncSession, make_user) -> None:
    """Belt and braces on the rule above: a non-persistent row with no
    idle deadline is rejected by the constraint, so a future caller
    cannot produce one by leaving a column NULL."""
    user = await make_user()
    await db_session.flush()
    with pytest.raises(Exception) as exc:
        await db_session.execute(
            text(
                "INSERT INTO user_sessions "
                "(id, user_subject_id, policy, hard_expires_at, idle_expires_at) "
                "VALUES (:i, :u, 'extended', now() + interval '1 day', NULL)"
            ),
            {"i": uuid.uuid4(), "u": user.subject_id},
        )
    assert "ck_user_sessions_idle_matches_policy" in str(exc.value)
    await db_session.rollback()


# --------------------------------------------------------------------
# The clamps: what the setting cannot buy
# --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_unverified_address_cannot_hold_a_long_session(
    db_session: AsyncSession, make_user, settings, monkeypatch
) -> None:
    """The share-link claim creates an account with no verified address
    and hands it a session directly, skipping a gate that /auth/login
    enforces. Today that bypass dies in twelve hours. It must not become
    permanent just because somebody picked 'persistent'."""
    monkeypatch.setattr(settings, "require_email_verification", True, raising=False)
    user = await make_user()
    user.session_policy = "persistent"
    assert user.email_verified_at is None
    await db_session.flush()

    resolved = svc.effective_policy(user, settings)
    assert resolved.policy == "standard"
    assert resolved.reason == "email_not_verified"

    session = await svc.start_session(
        db_session, user=user, settings=settings, user_agent="x", mfa_satisfied=False
    )
    assert session.policy == "standard"
    assert session.idle_expires_at is not None

    # ...and it lifts by itself once the mailbox is proved.
    await _verified(db_session, user)
    assert svc.effective_policy(user, settings).policy == "persistent"


@pytest.mark.asyncio
async def test_an_admin_session_that_never_showed_a_code_is_refused(
    db_session: AsyncSession, make_user, settings, monkeypatch
) -> None:
    """``is_admin`` is mutable after a session exists, so this cannot be
    a mint-time check: promoting somebody would otherwise hand them an
    admin session that never passed the second factor and never will."""
    monkeypatch.setattr(settings, "require_mfa_for_admin", True, raising=False)
    user = await _verified(db_session, await make_user())
    session = await svc.start_session(
        db_session, user=user, settings=settings, user_agent="x", mfa_satisfied=False
    )
    await db_session.flush()

    ok = await svc.check_session(db_session, session_id=session.id, user=user, settings=settings)
    assert ok.ok, "a plain user's session is fine"

    user.is_admin = True
    await db_session.flush()
    refused = await svc.check_session(
        db_session, session_id=session.id, user=user, settings=settings
    )
    assert not refused.ok
    assert refused.reason == "mfa_required_for_admin"


@pytest.mark.asyncio
async def test_an_admin_session_that_did_show_a_code_is_allowed_to_be_long(
    db_session: AsyncSession, make_user, settings, monkeypatch
) -> None:
    """The requirement is that an admin exercises the second factor, not
    that admins may never stay signed in. A session minted through the
    MFA path satisfies it."""
    monkeypatch.setattr(settings, "require_mfa_for_admin", True, raising=False)
    user = await _verified(db_session, await make_user(is_admin=True))
    user.session_policy = "persistent"
    await db_session.flush()
    session = await svc.start_session(
        db_session, user=user, settings=settings, user_agent="x", mfa_satisfied=True
    )
    outcome = await svc.check_session(
        db_session, session_id=session.id, user=user, settings=settings
    )
    assert outcome.ok
    assert session.idle_expires_at is None


# --------------------------------------------------------------------
# Revocation: what makes a long session defensible
# --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_revoking_a_session_stops_it_on_the_next_request(
    db_session: AsyncSession, make_user, settings
) -> None:
    user = await _verified(db_session, await make_user())
    session = await svc.start_session(
        db_session, user=user, settings=settings, user_agent="lost phone", mfa_satisfied=False
    )
    await db_session.flush()
    assert (
        await svc.check_session(db_session, session_id=session.id, user=user, settings=settings)
    ).ok

    assert await svc.revoke_session(
        db_session, session_id=session.id, user_subject_id=user.subject_id, reason="user_revoked"
    )
    outcome = await svc.check_session(
        db_session, session_id=session.id, user=user, settings=settings
    )
    assert not outcome.ok
    assert outcome.reason == "revoked"


@pytest.mark.asyncio
async def test_one_person_cannot_revoke_another_persons_device(
    db_session: AsyncSession, make_user, settings
) -> None:
    """Scoped by owner, so a caller cannot close somebody else's session
    by guessing an id — and a missing row and another person's row are
    indistinguishable from outside."""
    owner = await _verified(db_session, await make_user())
    stranger = await _verified(db_session, await make_user())
    session = await svc.start_session(
        db_session, user=owner, settings=settings, user_agent="x", mfa_satisfied=False
    )
    await db_session.flush()

    assert not await svc.revoke_session(
        db_session,
        session_id=session.id,
        user_subject_id=stranger.subject_id,
        reason="should not work",
    )
    assert (
        await svc.check_session(db_session, session_id=session.id, user=owner, settings=settings)
    ).ok


@pytest.mark.asyncio
async def test_a_session_id_from_another_account_fails_closed(
    db_session: AsyncSession, make_user, settings
) -> None:
    owner = await _verified(db_session, await make_user())
    stranger = await _verified(db_session, await make_user())
    session = await svc.start_session(
        db_session, user=owner, settings=settings, user_agent="x", mfa_satisfied=False
    )
    await db_session.flush()

    outcome = await svc.check_session(
        db_session, session_id=session.id, user=stranger, settings=settings
    )
    assert not outcome.ok
    assert outcome.reason == "session_belongs_to_another_subject"


@pytest.mark.asyncio
async def test_an_unknown_session_fails_closed(
    db_session: AsyncSession, make_user, settings
) -> None:
    user = await _verified(db_session, await make_user())
    outcome = await svc.check_session(
        db_session, session_id=uuid.uuid4(), user=user, settings=settings
    )
    assert not outcome.ok
    assert outcome.reason == "unknown_session"


@pytest.mark.asyncio
async def test_revoke_all_spares_the_device_asking(
    db_session: AsyncSession, make_user, settings
) -> None:
    """ "Sign out everywhere else" must not sign you out of the screen
    you are standing in front of, or the reassurance costs a login."""
    user = await _verified(db_session, await make_user())
    here = await svc.start_session(
        db_session, user=user, settings=settings, user_agent="here", mfa_satisfied=False
    )
    for _ in range(3):
        await svc.start_session(
            db_session, user=user, settings=settings, user_agent="elsewhere", mfa_satisfied=False
        )
    await db_session.flush()

    closed = await svc.revoke_all_sessions(
        db_session,
        user_subject_id=user.subject_id,
        reason="user_revoked_all",
        except_session_id=here.id,
    )
    assert closed == 3
    live = await svc.list_sessions(db_session, user_subject_id=user.subject_id)
    assert [s.id for s in live] == [here.id]


@pytest.mark.asyncio
async def test_expiry_is_enforced_on_read_not_only_by_a_sweep(
    db_session: AsyncSession, make_user, settings
) -> None:
    """No cleanup job stands between an expired session and a request."""
    user = await _verified(db_session, await make_user())
    session = await svc.start_session(
        db_session, user=user, settings=settings, user_agent="x", mfa_satisfied=False
    )
    session.idle_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.flush()
    outcome = await svc.check_session(
        db_session, session_id=session.id, user=user, settings=settings
    )
    assert not outcome.ok
    assert outcome.reason == "idle_expired"


# --------------------------------------------------------------------
# The token, which is not the session
# --------------------------------------------------------------------


def test_a_shared_record_bearer_cannot_be_given_a_long_life() -> None:
    """A token carrying a grant, a share link, or the public subject is
    a bearer credential for somebody else's record rather than a login.
    The clamp lives in the issuer, because getting it wrong at any one
    of the five call sites would be silent."""
    s = get_settings()
    for kwargs in (
        {"grant_id": uuid.uuid4()},
        {"share_link_id": uuid.uuid4()},
    ):
        token = issue_access_token(
            subject_id=uuid.uuid4(),
            email="x@example.com",
            is_admin=False,
            ttl_seconds=400 * 24 * 3600,
            **kwargs,
        )
        payload = decode_token(token)
        assert payload is not None
        life = payload.exp - int(datetime.now(UTC).timestamp())
        assert life <= s.jwt_expires_seconds + 5, kwargs

    public = issue_access_token(
        subject_id=PUBLIC_SUBJECT_ID,
        email="",
        is_admin=False,
        ttl_seconds=400 * 24 * 3600,
    )
    life = decode_token(public).exp - int(datetime.now(UTC).timestamp())
    assert life <= s.jwt_expires_seconds + 5


def test_the_session_id_travels_separately_from_the_token_id() -> None:
    """``sid`` names the login and is stable; ``jti`` names one token and
    rotates, because ``revoked_tokens`` keys on it. Sharing one field
    would mean either the device list goes stale or per-token revocation
    stops meaning anything."""
    sid = uuid.uuid4()
    first = decode_token(
        issue_access_token(
            subject_id=uuid.uuid4(),
            email="a@example.com",
            is_admin=False,
            ttl_seconds=600,
            session_id=sid,
        )
    )
    second = decode_token(
        issue_access_token(
            subject_id=uuid.uuid4(),
            email="a@example.com",
            is_admin=False,
            ttl_seconds=600,
            session_id=sid,
        )
    )
    assert first.sid == second.sid == sid
    assert first.jti != second.jti


@pytest.mark.asyncio
async def test_a_token_outlives_neither_its_session_nor_the_ceiling(
    db_session: AsyncSession, make_user, settings
) -> None:
    """Even for a session set never to expire, the credential itself is
    bounded: a stolen cookie dies on its own, while its owner's is
    renewed as they use the app."""
    user = await _verified(db_session, await make_user())
    user.session_policy = "persistent"
    await db_session.flush()
    session = await svc.start_session(
        db_session, user=user, settings=settings, user_agent="x", mfa_satisfied=False
    )
    ttl = svc.token_ttl_seconds(session)
    assert 0 < ttl <= svc.MAX_TOKEN_TTL.total_seconds()

    # And it follows the nearer deadline when there is one. Built
    # detached rather than by mutating the row above: the schema refuses
    # to store a persistent session with an idle deadline, which is the
    # invariant asserted two tests up.
    soon = UserSession(
        id=uuid.uuid4(),
        user_subject_id=user.subject_id,
        policy="extended",
        created_at=datetime.now(UTC),
        last_seen_at=datetime.now(UTC),
        idle_expires_at=datetime.now(UTC) + timedelta(minutes=5),
        hard_expires_at=datetime.now(UTC) + timedelta(days=400),
        mfa_satisfied=False,
    )
    assert svc.token_ttl_seconds(soon) <= 5 * 60 + 1


# --------------------------------------------------------------------
# Lifecycle
# --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deleting_the_user_takes_the_sessions_with_it(
    db_session: AsyncSession, make_user, settings
) -> None:
    user = await _verified(db_session, await make_user())
    session = await svc.start_session(
        db_session, user=user, settings=settings, user_agent="x", mfa_satisfied=False
    )
    await db_session.flush()
    session_id = session.id

    await db_session.delete(user)
    await db_session.flush()
    assert (
        await db_session.execute(select(UserSession).where(UserSession.id == session_id))
    ).scalar_one_or_none() is None


@pytest.mark.asyncio
async def test_logging_in_creates_a_revocable_session_end_to_end(
    db_session: AsyncSession, make_user, monkeypatch
) -> None:
    """The whole chain, through the real endpoint.

    A login must produce a row, the cookie must carry that row's id, and
    revoking the row must stop the token on the next request. Asserted
    together because each half is useless without the other: a session
    nobody can revoke is just a longer cookie, and a revocation nothing
    consults is just a row.
    """
    from bvphoenix.auth import hash_password
    from bvphoenix.config import get_settings

    from .conftest import public_client

    settings = get_settings()
    monkeypatch.setattr(settings, "require_email_verification", False, raising=False)
    monkeypatch.setattr(settings, "require_mfa_for_admin", False, raising=False)

    user = await make_user(email="e2e-session@example.com")
    user.password_hash = hash_password("correct-horse-battery")
    user.email_verified_at = datetime.now(UTC)
    await db_session.commit()

    async with public_client(db_session) as client:
        resp = await client.post(
            "/api/auth/login",
            json={"email": "e2e-session@example.com", "password": "correct-horse-battery"},
        )
        assert resp.status_code == 200, resp.text
        token = resp.json()["access_token"]

    payload = decode_token(token)
    assert payload is not None
    assert payload.sid is not None, "the cookie has to name the login it belongs to"

    row = (
        await db_session.execute(select(UserSession).where(UserSession.id == payload.sid))
    ).scalar_one()
    assert row.user_subject_id == user.subject_id
    assert row.policy == "extended"
    assert row.mfa_satisfied is False

    assert (
        await svc.check_session(db_session, session_id=payload.sid, user=user, settings=settings)
    ).ok

    await svc.revoke_session(
        db_session, session_id=payload.sid, user_subject_id=user.subject_id, reason="test"
    )
    stopped = await svc.check_session(
        db_session, session_id=payload.sid, user=user, settings=settings
    )
    assert not stopped.ok
    assert stopped.reason == "revoked"
