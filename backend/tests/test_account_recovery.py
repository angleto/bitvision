"""Getting back into an account, and only into one's own.

Pinned here:

* the account mails speak the language of the account, also when the ledger
  rebuilds them with no request at hand;
* choosing a new password from the mailbox lets the same person in at once,
  after the lockout their forgotten one had caused;
* an open session alone cannot move the account to another mailbox: it takes
  the password, and the second factor when there is one;
* nothing moves until the new mailbox opens its link, and an address already
  taken answers like any other;
* moving ends every session, and the old mailbox can undo it, which also
  discards the password of whoever moved it;
* a change left pending dies with a password reset;
* the second factor comes off only by an administrator, never on themselves,
  with the check written down, and guessing it on the switch-off route locks.

Observed failing on 7ec0793 (Postgres 16, 2026-12-23), where they can run
at all: the lockout one answered 423, the switch-off one 401 for the sixth
wrong code, and the mails were in English. The rest is behaviour that did not
exist.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime

import pyotp
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from bvphoenix.auth.passwords import hash_password
from bvphoenix.config import get_settings
from bvphoenix.db.models import EmailDelivery, Subject, User, UserSession
from bvphoenix.db.session import get_db
from bvphoenix.main import app
from bvphoenix.services import email_delivery, rate_limit

from .conftest import skip_if_no_db

pytestmark = skip_if_no_db

PASSWORD = "correct horse 1"
NEW_PASSWORD = "battery staple 2"


@pytest.fixture(autouse=True)
def _limits(monkeypatch):
    monkeypatch.setattr(rate_limit.limiter, "enabled", False)
    monkeypatch.setattr(
        rate_limit, "_backend", rate_limit.LockoutBackend(redis_url="redis://127.0.0.1:1/0")
    )
    monkeypatch.setattr(get_settings(), "require_mfa_for_admin", False)


@pytest.fixture
def mails(monkeypatch):
    """What the relay is handed: the network edge, and nothing before it."""
    from bvphoenix.services import email as email_service

    sent: list = []

    class _Relay:
        def send(self, message) -> None:
            sent.append(message)

    monkeypatch.setattr(email_service, "_get_sender", lambda settings=None: _Relay())
    return sent


@pytest_asyncio.fixture
async def account(db_session):
    made: list[uuid.UUID] = []

    async def _make(*, mfa: bool = False, admin: bool = False, locale: str = "it") -> User:
        sid = uuid.uuid4()
        db_session.add(Subject(id=sid, kind="user", display_name="Rosa"))
        await db_session.flush()
        user = User(
            subject_id=sid,
            email=f"rec-{sid.hex[:10]}@example.com",
            password_hash=hash_password(PASSWORD),
            email_verified_at=datetime.now(UTC),
            is_admin=admin,
            locale=locale,
        )
        if mfa:
            user.mfa_secret = pyotp.random_base32()
            user.mfa_enabled_at = datetime.now(UTC)
        db_session.add(user)
        await db_session.commit()
        made.append(sid)
        return user

    yield _make
    for sid in made:
        await db_session.execute(Subject.__table__.delete().where(Subject.id == sid))
    await db_session.commit()


@pytest_asyncio.fixture
async def http(db_session, monkeypatch):
    from contextlib import asynccontextmanager

    import bvphoenix.db.session as session_module

    async def _db():
        yield db_session

    # The work done after the answer opens a session of its own.
    @asynccontextmanager
    async def _same_session():
        yield db_session
        await db_session.commit()

    monkeypatch.setattr(session_module, "get_session", _same_session)
    monkeypatch.setitem(app.dependency_overrides, get_db, _db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def _login(http: AsyncClient, email: str, password: str, code: str | None = None):
    if code is None:
        return await http.post("/api/auth/login", json={"email": email, "password": password})
    return await http.post(
        "/api/auth/login-mfa", json={"email": email, "password": password, "totp_code": code}
    )


def _body(message) -> str:
    return message.get_content() if hasattr(message, "get_content") else message.body_text


def _token(message, name: str = "token") -> str:
    return re.search(rf"[?&]{name}=([\w-]+)", _body(message)).group(1)


@pytest.mark.asyncio
@pytest.mark.parametrize(("locale", "words"), [("it", "Se sei tu"), ("en", "If it was you")])
async def test_the_reset_mail_speaks_the_language_of_the_account(
    http, account, mails, locale, words
) -> None:
    user = await account(locale=locale)
    await http.post("/api/auth/forgot-password", json={"email": user.email})
    assert words in _body(mails[-1])


@pytest.mark.asyncio
async def test_signing_in_remembers_the_language(http, account, db_session) -> None:
    user = await account(locale="it")
    http.cookies.set("BVP_LOCALE", "en")
    assert (await _login(http, user.email, PASSWORD)).status_code == 200
    await db_session.refresh(user)
    assert user.locale == "en"


@pytest.mark.asyncio
async def test_a_new_password_lets_in_whoever_the_old_one_locked_out(http, account, mails) -> None:
    user = await account()
    for _ in range(rate_limit.LOGIN_LOCKOUT_THRESHOLD):
        await _login(http, user.email, "not this one")
    assert (await _login(http, user.email, PASSWORD)).status_code == 423
    await http.post("/api/auth/forgot-password", json={"email": user.email})
    done = await http.post(
        "/api/auth/reset-password",
        json={"token": _token(mails[-1]), "new_password": NEW_PASSWORD},
    )
    assert done.status_code == 204, done.text
    assert (await _login(http, user.email, NEW_PASSWORD)).status_code == 200


@pytest.mark.asyncio
async def test_an_open_session_alone_cannot_move_the_account(http, account, mails) -> None:
    user = await account(mfa=True)
    code = pyotp.TOTP(user.mfa_secret).now()
    assert (await _login(http, user.email, PASSWORD, code)).status_code == 200
    target = f"new-{uuid.uuid4().hex[:8]}@example.com"
    body = {"new_email": target, "current_password": "guess"}
    wrong = await http.post("/api/me/email-change", json=body)
    assert wrong.status_code == 403 and wrong.json()["type"].endswith("/password_required")
    body["current_password"] = PASSWORD
    no_code = await http.post("/api/me/email-change", json=body)
    assert no_code.status_code == 403 and no_code.json()["type"].endswith("/mfa_required")
    assert mails == []


async def _move(http, user, mails, target: str) -> None:
    assert (await _login(http, user.email, PASSWORD)).status_code == 200
    asked = await http.post(
        "/api/me/email-change", json={"new_email": target, "current_password": PASSWORD}
    )
    assert asked.status_code == 202, asked.text


@pytest.mark.asyncio
async def test_the_account_moves_when_the_new_mailbox_says_so(
    http, account, mails, db_session
) -> None:
    user = await account()
    old, target = user.email, f"new-{uuid.uuid4().hex[:8]}@example.com"
    await _move(http, user, mails, target)
    await db_session.refresh(user)
    assert user.email == old, "asking must not move anything"

    token = _token(mails[-1])
    moved = await http.post("/api/auth/email-change/confirm", json={"token": token})
    assert moved.status_code == 200 and moved.json()["email"] == target
    await db_session.refresh(user)
    assert user.email_verified_at is not None
    open_sessions = (
        await db_session.execute(
            select(UserSession.id).where(
                UserSession.user_subject_id == user.subject_id, UserSession.revoked_at.is_(None)
            )
        )
    ).all()
    assert open_sessions == []
    assert (await _login(http, old, PASSWORD)).status_code == 401
    assert (await _login(http, target, PASSWORD)).status_code == 200
    again = await http.post("/api/auth/email-change/confirm", json={"token": token})
    assert again.status_code == 400


@pytest.mark.asyncio
async def test_the_old_mailbox_takes_the_account_back_from_a_thief(
    http, account, mails, db_session
) -> None:
    user = await account()
    old, thief = user.email, f"thief-{uuid.uuid4().hex[:8]}@example.com"
    await _move(http, user, mails, thief)
    await http.post("/api/auth/email-change/confirm", json={"token": _token(mails[-1])})
    notice = mails[-1]
    undone = await http.post(
        "/api/auth/email-change/undo", json={"token": _token(notice, "undo"), "password": PASSWORD}
    )
    assert undone.status_code == 200 and undone.json()["email"] == old
    # The thief knew the password: it is gone, and the owner's mailbox sets
    # a new one.
    assert (await _login(http, old, PASSWORD)).status_code == 401
    await http.post("/api/auth/forgot-password", json={"email": old})
    await http.post(
        "/api/auth/reset-password",
        json={"token": _token(mails[-1]), "new_password": NEW_PASSWORD},
    )
    assert (await _login(http, old, NEW_PASSWORD)).status_code == 200


@pytest.mark.asyncio
async def test_a_thief_cannot_block_the_way_back_by_registering_the_old_address(
    http, account, mails, db_session
) -> None:
    """Seen answering 400 on 2026-12-23, before the undo removed an account
    nobody had proved."""
    user = await account()
    old = user.email
    await _move(http, user, mails, f"thief-{uuid.uuid4().hex[:8]}@example.com")
    await http.post("/api/auth/email-change/confirm", json={"token": _token(mails[-1])})
    undo = _token(mails[-1], "undo")
    squat = await http.post("/api/auth/register", json={"email": old, "display_name": "x"})
    assert squat.status_code == 202, squat.text
    squatter = (
        await db_session.execute(select(User.subject_id).where(User.email == old))
    ).scalar_one()
    undone = await http.post(
        "/api/auth/email-change/undo", json={"token": undo, "password": PASSWORD}
    )
    assert undone.status_code == 200, undone.text
    left = select(Subject.id).where(Subject.id == squatter)
    assert (await db_session.execute(left)).all() == [], "nobody proved it: it goes"


async def _moved_away(http, user, mails) -> str:
    """The account has moved; the undo link its old mailbox got."""
    await _move(http, user, mails, f"new-{uuid.uuid4().hex[:8]}@example.com")
    await http.post("/api/auth/email-change/confirm", json={"token": _token(mails[-1])})
    return _token(mails[-1], "undo")


@pytest.mark.asyncio
async def test_a_stolen_mailbox_alone_never_gets_the_account(
    http, account, mails, db_session
) -> None:
    """Seen failing on c649e81: the link alone answered 200 and moved it."""
    user = await account()
    undo = await _moved_away(http, user, mails)
    target = user.email
    for guess in ("", "a guess", NEW_PASSWORD):
        tried = await http.post(
            "/api/auth/email-change/undo", json={"token": undo, "password": guess}
        )
        assert tried.status_code == 403, tried.text
    await db_session.refresh(user)
    assert user.email == target and user.is_active
    # A password set from the new mailbox since is not the one asked for.
    user.password_hash = hash_password(NEW_PASSWORD)
    await db_session.commit()
    later = await http.post(
        "/api/auth/email-change/undo", json={"token": undo, "password": NEW_PASSWORD}
    )
    assert later.status_code == 403
    for _ in range(rate_limit.LOGIN_LOCKOUT_THRESHOLD):
        last = await http.post("/api/auth/email-change/undo", json={"token": undo, "password": "x"})
    assert last.status_code == 423, "guessing has to stop"


@pytest.mark.asyncio
async def test_the_link_alone_stops_the_account_once_and_the_password_still_settles_it(
    http, account, mails, db_session
) -> None:
    user = await account()
    undo = await _moved_away(http, user, mails)
    target = user.email
    frozen = await http.post("/api/auth/email-change/freeze", json={"token": undo})
    assert frozen.status_code == 204, frozen.text
    refused = await _login(http, target, PASSWORD)
    assert refused.status_code == 403 and "account_blocked" in refused.text
    # The operator found the owner behind the new address and reopened it.
    await db_session.refresh(user)
    user.is_active, user.blocked_reason = True, None
    await db_session.commit()
    again = await http.post("/api/auth/email-change/freeze", json={"token": undo})
    assert again.status_code == 400, "the link must not stop it for ever"


@pytest.mark.asyncio
@pytest.mark.parametrize(("reason", "reopened"), [(None, True), ("unpaid", False)])
async def test_the_undo_reopens_only_what_the_link_closed(
    http, account, mails, db_session, reason, reopened
) -> None:
    user = await account()
    undo = await _moved_away(http, user, mails)
    if reason:
        user.is_active, user.blocked_reason = False, reason
        await db_session.commit()
    await http.post("/api/auth/email-change/freeze", json={"token": undo})
    undone = await http.post(
        "/api/auth/email-change/undo", json={"token": undo, "password": PASSWORD}
    )
    assert undone.status_code == 200, undone.text
    await db_session.refresh(user)
    assert user.is_active is reopened


@pytest.mark.asyncio
async def test_a_finished_change_is_forgotten(http, account, mails, db_session) -> None:
    from datetime import timedelta

    from bvphoenix.db.models import EmailChange
    from bvphoenix.services.email_change import UNDO_DAYS, purge_finished

    ended, live = await account(), await account()
    await _moved_away(http, ended, mails)
    await _moved_away(http, live, mails)
    rows = {r.user_subject_id: r for r in (await db_session.execute(select(EmailChange))).scalars()}
    rows[ended.subject_id].confirmed_at = datetime.now(UTC) - timedelta(days=UNDO_DAYS, hours=1)
    await db_session.commit()
    await purge_finished(db_session)
    await db_session.commit()
    left = set((await db_session.execute(select(EmailChange.user_subject_id))).scalars())
    assert ended.subject_id not in left and live.subject_id in left


@pytest.mark.asyncio
async def test_an_outside_identity_linked_by_a_thief_goes_with_the_undo(
    http, account, mails, db_session
) -> None:
    """Seen failing on ed7dee3: the identity stayed, and was a way back in."""
    user = await account()
    await _move(http, user, mails, f"thief-{uuid.uuid4().hex[:8]}@example.com")
    await http.post("/api/auth/email-change/confirm", json={"token": _token(mails[-1])})
    undo = _token(mails[-1], "undo")
    user.oidc_subject = f"thief-{uuid.uuid4().hex}"
    await db_session.commit()
    undone = await http.post(
        "/api/auth/email-change/undo", json={"token": undo, "password": PASSWORD}
    )
    assert undone.status_code == 200
    await db_session.refresh(user)
    assert user.oidc_subject is None


@pytest.mark.asyncio
async def test_an_erased_account_keeps_no_address_and_cannot_be_undone(
    http, account, mails, db_session
) -> None:
    """Seen failing on ed7dee3: the undo answered 200 and gave the erased
    account its address back."""
    from bvphoenix.db.models import DataErasureRequest, EmailChange
    from bvphoenix.services.erasure import execute_erasure

    user = await account()
    await _move(http, user, mails, f"new-{uuid.uuid4().hex[:8]}@example.com")
    await http.post("/api/auth/email-change/confirm", json={"token": _token(mails[-1])})
    undo = _token(mails[-1], "undo")
    request = DataErasureRequest(user_subject_id=user.subject_id, status="approved", scope="self")
    db_session.add(request)
    await db_session.flush()
    await execute_erasure(db_session, request=request)
    await db_session.commit()
    kept = select(EmailChange.id).where(EmailChange.user_subject_id == user.subject_id)
    assert (await db_session.execute(kept)).all() == []
    late = await http.post(
        "/api/auth/email-change/undo", json={"token": undo, "password": PASSWORD}
    )
    assert late.status_code == 400


@pytest.mark.asyncio
async def test_a_stolen_mailbox_cannot_undo_what_an_administrator_checked(
    http, account, mails, db_session
) -> None:
    """Seen failing on ed7dee3: the notice carried an undo link, so whoever
    held the old mailbox took the account back."""
    user, admin = await account(), await account(admin=True)
    old, target = user.email, f"new-{uuid.uuid4().hex[:8]}@example.com"
    user.oidc_subject = f"old-{uuid.uuid4().hex}"
    await db_session.commit()
    await _login(http, admin.email, PASSWORD)
    asked = await http.post(
        f"/api/admin/users/{user.subject_id}/email-change",
        json={"new_email": target, "identity_check": "Seen in person with an identity card"},
    )
    assert asked.status_code == 202, asked.text
    moved = await http.post("/api/auth/email-change/confirm", json={"token": _token(mails[-1])})
    assert moved.status_code == 200
    notice = mails[-1]
    assert notice["To"] == old if hasattr(notice, "get_content") else notice.to == old
    assert "undo=" not in _body(notice)
    assert "chi gestisce il servizio" in _body(notice)
    await db_session.refresh(user)
    assert user.oidc_subject is None, "it came with the mailbox that was lost"


@pytest.mark.asyncio
async def test_a_lost_notice_is_sent_again_with_a_link_that_works(
    http, account, mails, db_session
) -> None:
    user = await account()
    old = user.email
    await _move(http, user, mails, f"new-{uuid.uuid4().hex[:8]}@example.com")
    await http.post("/api/auth/email-change/confirm", json={"token": _token(mails[-1])})
    row = (
        await db_session.execute(
            select(EmailDelivery).where(
                EmailDelivery.purpose == "email_changed", EmailDelivery.recipient_email == old
            )
        )
    ).scalar_one()
    rebuilt = await email_delivery._BUILDERS["email_changed"](db_session, row)
    await db_session.commit()
    undone = await http.post(
        "/api/auth/email-change/undo", json={"token": _token(rebuilt, "undo"), "password": PASSWORD}
    )
    assert undone.status_code == 200


@pytest.mark.asyncio
async def test_a_taken_address_answers_the_same_and_moves_nothing(http, account, mails) -> None:
    user, other = await account(), await account()
    await _move(http, user, mails, other.email)
    assert "email-change" not in _body(mails[-1])


@pytest.mark.asyncio
async def test_a_reset_stops_a_change_still_waiting(http, account, mails) -> None:
    user = await account()
    await _move(http, user, mails, f"thief-{uuid.uuid4().hex[:8]}@example.com")
    pending = _token(mails[-1])
    await http.post("/api/auth/forgot-password", json={"email": user.email})
    await http.post(
        "/api/auth/reset-password",
        json={"token": _token(mails[-1]), "new_password": NEW_PASSWORD},
    )
    late = await http.post("/api/auth/email-change/confirm", json={"token": pending})
    assert late.status_code == 400


@pytest.mark.asyncio
async def test_only_an_administrator_takes_a_lost_second_factor_off(http, account, mails) -> None:
    user, admin = await account(mfa=True), await account(admin=True)
    path = f"/api/admin/users/{user.subject_id}/mfa-reset"
    check = {"identity_check": "Called back on the number in the record"}
    stranger = await account()
    await _login(http, stranger.email, PASSWORD)
    assert (await http.post(path, json=check)).status_code == 403
    await _login(http, admin.email, PASSWORD)
    assert (await http.post(path, json={"identity_check": ""})).status_code == 422
    own = f"/api/admin/users/{admin.subject_id}/mfa-reset"
    assert (await http.post(own, json=check)).status_code == 400
    assert (await http.post(path, json=check)).status_code == 204
    assert "disattivato il codice" in _body(mails[-1])
    http.cookies.clear()
    assert (await _login(http, user.email, PASSWORD)).status_code == 200


def test_an_answer_to_a_mail_reaches_whoever_helps() -> None:
    """The sender address receives nothing."""
    from bvphoenix.services.email import EmailMessage, _to_stdlib

    message = EmailMessage(to="a@example.com", subject="s", body_text="b")
    helped = get_settings().model_copy(update={"support_email": "help@example.com"})
    assert _to_stdlib(message, helped)["Reply-To"] == "help@example.com"
    silent = get_settings().model_copy(update={"support_email": ""})
    assert _to_stdlib(message, silent)["Reply-To"] is None


@pytest.mark.asyncio
async def test_the_help_page_learns_who_to_write_to(http, monkeypatch) -> None:
    """Seen answering 500 with no address set, which also hid the other flags."""
    for configured, told in (("", None), ("help@example.org", "help@example.org")):
        monkeypatch.setattr(get_settings(), "support_email", configured)
        answer = await http.get("/api/system/features")
        assert answer.status_code == 200 and answer.json()["support_email"] == told


@pytest.mark.asyncio
async def test_guessing_the_code_on_the_switch_off_route_locks(http, account) -> None:
    user = await account(mfa=True)
    await _login(http, user.email, PASSWORD, pyotp.TOTP(user.mfa_secret).now())
    answers = [
        (await http.post("/api/mfa/disable", json={"totp_code": "ZZZZZZ"})).status_code
        for _ in range(rate_limit.LOGIN_LOCKOUT_THRESHOLD + 1)
    ]
    assert answers == [401] * rate_limit.LOGIN_LOCKOUT_THRESHOLD + [423]
