"""An administrator setting somebody else's session length.

``PATCH /api/admin/users/{subject_id}`` had no test in the repository at
all before this file, which was survivable while it only moved storage
quotas around. It now carries ``session_policy``: one operator deciding
how long access to *another person's* health record stays open. That is
not a field to leave uncovered.

The promotion case is here for the same reason. ``is_admin`` is mutable
after a session exists, so promoting somebody would otherwise hand them
an admin session that never showed a second factor — the per-request
gate refuses it anyway, but the refusal arrives as a puzzling 401 on
their next click rather than as a deliberate act with an audit trail.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.config import get_settings
from bvphoenix.db.models import UserSession
from bvphoenix.services import sessions as svc

from .conftest import client_as, skip_if_no_db

pytestmark = skip_if_no_db


@pytest_asyncio.fixture
async def settings():
    return get_settings()


async def _verified(db: AsyncSession, user):
    user.email_verified_at = datetime.now(UTC)
    await db.flush()
    return user


@pytest.mark.asyncio
async def test_an_admin_can_set_another_users_session_length(
    db_session: AsyncSession, make_user
) -> None:
    """The half of the feature the account holder cannot do for
    themselves: on this platform the person managing a record is often
    not the person who reads it."""
    admin = await _verified(db_session, await make_user(is_admin=True))
    target = await _verified(db_session, await make_user())
    assert target.session_policy == "extended"
    await db_session.commit()

    async with client_as(db_session, admin) as client:
        resp = await client.patch(
            f"/api/admin/users/{target.subject_id}",
            json={"session_policy": "persistent"},
        )
        assert resp.status_code == 200, resp.text

    await db_session.refresh(target)
    assert target.session_policy == "persistent"
    # Recorded, so the account holder can see on their own settings page
    # that this was not their choice.
    assert target.session_policy_set_by_admin_subject_id == admin.subject_id


@pytest.mark.asyncio
async def test_an_unknown_policy_is_refused_with_a_stable_code(
    db_session: AsyncSession, make_user
) -> None:
    """Not defaulted. Resolving a bad value to the shortest policy would
    hide a bad write; to the longest would be an escalation."""
    admin = await _verified(db_session, await make_user(is_admin=True))
    target = await _verified(db_session, await make_user())
    await db_session.commit()

    async with client_as(db_session, admin) as client:
        resp = await client.patch(
            f"/api/admin/users/{target.subject_id}",
            json={"session_policy": "forever"},
        )
    assert resp.status_code == 422, resp.text
    assert resp.json()["type"].endswith("/unknown_session_policy")

    await db_session.refresh(target)
    assert target.session_policy == "extended", "the bad write changed nothing"


@pytest.mark.asyncio
async def test_promoting_someone_closes_the_sessions_they_already_had(
    db_session: AsyncSession, make_user, settings
) -> None:
    """Those sessions never passed the admin gate, and under a long
    policy they would otherwise sit there being refused one request at a
    time with no explanation."""
    admin = await _verified(db_session, await make_user(is_admin=True))
    target = await _verified(db_session, await make_user())
    session = await svc.start_session(
        db_session, user=target, settings=settings, user_agent="x", mfa_satisfied=False
    )
    await db_session.commit()

    async with client_as(db_session, admin) as client:
        resp = await client.patch(
            f"/api/admin/users/{target.subject_id}",
            json={"is_admin": True},
        )
        assert resp.status_code == 200, resp.text

    row = (
        await db_session.execute(select(UserSession).where(UserSession.id == session.id))
    ).scalar_one()
    assert row.revoked_at is not None
    assert row.revoked_reason == "promoted_to_admin"
