"""Opening a verification link a second time.

A verification mail is opened more than once as a matter of course: the
mail scanner of a company or a university follows every link before the
person does, people click twice, the same mail is read on the phone and
then on the laptop. ``/auth/verify-email`` used to answer every opening
after the first with 400 "invalid or expired token", to somebody whose
address was verified a minute earlier. Measured on 0adc53d.

What it must do instead, and what it must still refuse:

* a spent link on a verified address is a success that opens NO session
  (a link that keeps signing people in is a password sent by mail);
* a spent link on an address that is no longer verified (it was changed
  since) is still refused, because it proved control of another mailbox;
* an expired link on an address never verified is still refused, so the
  screen offers a new one.

Since 0053 the link also sets the password (``test_mailbox_sets_password``),
so the opening that proves the address is the one that sends it; the
"already verified" answer still comes first, before any password is asked
for.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.config import get_settings
from bvphoenix.db.models import EmailVerificationToken, User
from bvphoenix.services.account_provisioning import (
    hash_verification_token,
    issue_verification_token,
)

from .conftest import public_client, skip_if_no_db

pytestmark = [pytest.mark.asyncio, skip_if_no_db]


async def _link(db: AsyncSession, user: User) -> str:
    raw = await issue_verification_token(db, user, get_settings())
    await db.commit()
    return raw


async def test_a_link_opened_twice_succeeds_twice_and_signs_in_once(
    db_session: AsyncSession, make_user
) -> None:
    user = await make_user(email="twice@example.com")
    raw = await _link(db_session, user)

    async with public_client(db_session) as client:
        first = await client.post(
            "/api/auth/verify-email", json={"token": raw, "new_password": "chosen password 1"}
        )
        assert first.status_code == 200, first.text
        assert first.json()["status"] == "verified"
        assert first.json()["access_token"]
        assert "set-cookie" in first.headers

        client.cookies.clear()
        second = await client.post("/api/auth/verify-email", json={"token": raw})

    assert second.status_code == 200, second.text
    assert second.json()["status"] == "already_verified"
    assert second.json()["access_token"] is None
    assert "set-cookie" not in second.headers, "a spent link must not sign anyone in"


async def test_an_expired_link_on_a_verified_address_is_a_success(
    db_session: AsyncSession, make_user
) -> None:
    user = await make_user(email="expired-but-done@example.com")
    raw = await _link(db_session, user)
    user.email_verified_at = datetime.now(UTC)
    row = (
        await db_session.execute(
            select(EmailVerificationToken).where(
                EmailVerificationToken.token_hash == hash_verification_token(raw)
            )
        )
    ).scalar_one()
    row.expires_at = datetime.now(UTC) - timedelta(hours=1)
    await db_session.commit()

    async with public_client(db_session) as client:
        resp = await client.post("/api/auth/verify-email", json={"token": raw})

    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "status": "already_verified",
        "access_token": None,
        "token_type": "bearer",
        "email": None,
        "terms": None,
    }
    assert "set-cookie" not in resp.headers


async def test_a_spent_link_does_not_vouch_for_a_changed_address(
    db_session: AsyncSession, make_user
) -> None:
    user = await make_user(email="old-mailbox@example.com")
    raw = await _link(db_session, user)
    async with public_client(db_session) as client:
        first = await client.post(
            "/api/auth/verify-email", json={"token": raw, "new_password": "chosen password 1"}
        )
        assert first.json()["status"] == "verified", first.text

    # The trigger from 0048 clears the verification when the address changes.
    user.email = "new-mailbox@example.com"
    await db_session.commit()
    await db_session.refresh(user)
    assert user.email_verified_at is None

    async with public_client(db_session) as client:
        again = await client.post(
            "/api/auth/verify-email", json={"token": raw, "new_password": "chosen password 2"}
        )
    assert again.status_code == 400, again.text


async def test_an_expired_link_on_an_unverified_address_is_refused(
    db_session: AsyncSession, make_user
) -> None:
    user = await make_user(email="never-verified@example.com")
    raw = await _link(db_session, user)
    row = (
        await db_session.execute(
            select(EmailVerificationToken).where(
                EmailVerificationToken.token_hash == hash_verification_token(raw)
            )
        )
    ).scalar_one()
    row.expires_at = datetime.now(UTC) - timedelta(hours=1)
    await db_session.commit()

    async with public_client(db_session) as client:
        resp = await client.post(
            "/api/auth/verify-email", json={"token": raw, "new_password": "chosen password 1"}
        )
    assert resp.status_code == 400, resp.text
    await db_session.refresh(user)
    assert user.email_verified_at is None
