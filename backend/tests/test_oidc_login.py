"""Signing in through an external OIDC issuer.

The issuer is faked at the network edge, and the fake implements the
contract the real one does: discovery, a JWKS, a token endpoint that
refuses a code whose PKCE verifier does not match the challenge it was
issued for, and an RS256 id_token carrying the nonce it was asked for.
Everything on our side of the wire is the real application.

What these pin:

* the flow is bound to the browser that started it (state, nonce, PKCE),
  and the state cookie cannot be forged;
* an existing account is linked by address only when the issuer vouches
  for the address (``email_verified``); otherwise an issuer that lets
  anybody type any address would hand out other people's accounts;
* a login through the issuer is the same kind of login as a password one:
  a revocable session row and an HttpOnly cookie (no token in the URL),
  the consents a new account must have, an audit row, and the same
  refusals (blocked account, an admin who has not set up a second factor,
  an account whose second factor the issuer would bypass), and an admin
  who has not set up a second factor gets the mailed enrolment link that
  the password login sends, never a session;
* every failure lands the browser on the login page with a code it can
  explain, never on a JSON error page.

Observed against 5b5ce7a (before the fix), 2026-11-27, Postgres 16: the
first 13 tests written ran 1 failed and 12 errors. The errors were setup
failures, because the module had no seam for the issuer's transport, so
that run says little beyond "nothing here existed". What the old module
lacked was read from it directly: no nonce, no PKCE, no verified-email
check, no session row, no consents, no audit, discovery-chosen
algorithms, and errors answered as JSON. Every guard was then removed in
turn from the new module, and each removal failed its test, the nonce
check included once a test was added for it alone.
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlparse

import httpx
import pyotp
import pytest
import pytest_asyncio
from authlib.jose import JsonWebKey, jwt
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from bvphoenix.auth import oidc
from bvphoenix.config import get_settings
from bvphoenix.db.models import AuditLog, Consent, EmailDelivery, Subject, User, UserSession
from bvphoenix.db.session import get_db
from bvphoenix.main import app
from bvphoenix.services import rate_limit

from .conftest import skip_if_no_db

pytestmark = skip_if_no_db

CLIENT_ID = "bitvision-test"
CLIENT_SECRET = "s3cret"
REDIRECT_URI = "http://test/api/auth/oidc/callback"


class FakeIssuer:
    """An OIDC provider that behaves like one, reached through httpx."""

    def __init__(self) -> None:
        self.issuer = f"https://idp-{uuid.uuid4().hex[:8]}.example"
        self.key = JsonWebKey.generate_key("RSA", 2048, is_private=True, options={"kid": "k1"})
        self.codes: dict[str, dict] = {}
        self.claims: dict = {}
        # When set, the id_token carries this nonce instead of the one the
        # authorize request asked for: a token minted for another login.
        self.nonce_override: str | None = None

    def authorize(self, authorize_url: str) -> str:
        """What the browser would do at the issuer: sign in, get a code."""
        q = {k: v[0] for k, v in parse_qs(urlparse(authorize_url).query).items()}
        code = uuid.uuid4().hex
        self.codes[code] = q
        return code

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/.well-known/openid-configuration":
            return httpx.Response(
                200,
                json={
                    "issuer": self.issuer,
                    "authorization_endpoint": f"{self.issuer}/authorize",
                    "token_endpoint": f"{self.issuer}/token",
                    "jwks_uri": f"{self.issuer}/jwks",
                    "id_token_signing_alg_values_supported": ["RS256"],
                    "code_challenge_methods_supported": ["S256"],
                },
            )
        if path == "/jwks":
            return httpx.Response(200, json={"keys": [self.key.as_dict(is_private=False)]})
        if path == "/token":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            issued = self.codes.pop(form.get("code", ""), None)
            if issued is None or form.get("client_secret") != CLIENT_SECRET:
                return httpx.Response(400, json={"error": "invalid_grant"})
            verifier = form.get("code_verifier", "")
            challenge = (
                base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
                .rstrip(b"=")
                .decode()
            )
            if (
                issued.get("code_challenge_method") != "S256"
                or issued.get("code_challenge") != challenge
            ):
                return httpx.Response(400, json={"error": "invalid_grant", "why": "pkce"})
            now = int(time.time())
            payload = {
                "iss": self.issuer,
                "aud": CLIENT_ID,
                "iat": now,
                "exp": now + 300,
                **({"nonce": issued["nonce"]} if "nonce" in issued else {}),
                **({"nonce": self.nonce_override} if self.nonce_override else {}),
                **self.claims,
            }
            id_token = jwt.encode({"alg": "RS256", "kid": "k1"}, payload, self.key).decode()
            return httpx.Response(200, json={"id_token": id_token, "token_type": "Bearer"})
        return httpx.Response(404)


@pytest.fixture
def issuer(monkeypatch):
    idp = FakeIssuer()
    s = get_settings()
    monkeypatch.setattr(s, "oidc_issuer", idp.issuer)
    monkeypatch.setattr(s, "oidc_client_id", CLIENT_ID)
    monkeypatch.setattr(s, "oidc_client_secret", CLIENT_SECRET)
    monkeypatch.setattr(s, "oidc_redirect_uri", REDIRECT_URI)
    transport = httpx.MockTransport(idp.handler)
    previous = dict(app.dependency_overrides)
    app.dependency_overrides[oidc.issuer_transport] = lambda: transport
    monkeypatch.setattr(rate_limit.limiter, "enabled", False)
    monkeypatch.setattr(
        rate_limit, "_backend", rate_limit.LockoutBackend(redis_url="redis://127.0.0.1:1/0")
    )
    yield idp
    app.dependency_overrides.clear()
    app.dependency_overrides.update(previous)


@pytest_asyncio.fixture
async def people(db_session):
    created: list[uuid.UUID] = []

    async def make(
        email: str, *, verified=True, admin=False, active=True, mfa=False, sub=None
    ) -> User:
        sid = uuid.uuid4()
        db_session.add(Subject(id=sid, kind="user", display_name=email))
        await db_session.flush()
        u = User(
            subject_id=sid,
            email=email,
            password_hash=None,
            is_admin=admin,
            is_active=active,
            oidc_subject=sub,
            email_verified_at=datetime.now(UTC) if verified else None,
        )
        if mfa:
            u.mfa_secret = pyotp.random_base32()
            u.mfa_enabled_at = datetime.now(UTC)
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

    app.dependency_overrides[get_db] = _db
    async with AsyncClient(
        transport=ASGITransport(app=app, client=("198.51.100.30", 5555)),
        base_url="http://test",
    ) as client:
        yield client


async def _sign_in(c: AsyncClient, idp: FakeIssuer, next_path: str | None = None):
    """Drive the whole flow; return the callback response."""
    params = {"next": next_path} if next_path else {}
    start = await c.get("/api/auth/oidc/login", params=params)
    assert start.status_code == 302, start.text
    code = idp.authorize(start.headers["location"])
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    return await c.get("/api/auth/oidc/callback", params={"code": code, "state": state})


def _landing(r) -> tuple[str, dict[str, str]]:
    loc = urlparse(r.headers["location"])
    return loc.path, {k: v[0] for k, v in parse_qs(loc.query).items()}


def _email() -> str:
    return f"oidc-{uuid.uuid4().hex[:10]}@example.com"


# --------------------------------------------------------------------
# Binding the flow to the browser
# --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_authorize_request_carries_nonce_and_pkce(db_session, issuer):
    async with _browser(db_session) as c:
        r = await c.get("/api/auth/oidc/login")
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["code_challenge_method"] == ["S256"]
    assert len(q["code_challenge"][0]) >= 43
    assert len(q["nonce"][0]) >= 32
    assert "access_token" not in r.headers["location"]


@pytest.mark.asyncio
async def test_a_forged_state_cookie_is_refused(db_session, issuer, people):
    issuer.claims = {"sub": uuid.uuid4().hex, "email": _email(), "email_verified": True}
    async with _browser(db_session) as c:
        start = await c.get("/api/auth/oidc/login")
        code = issuer.authorize(start.headers["location"])
        c.cookies.set("bvp_oidc_state", "forged", domain="test", path="/api/auth/oidc")
        r = await c.get("/api/auth/oidc/callback", params={"code": code, "state": "forged"})
    assert r.status_code == 302
    assert _landing(r) == ("/login", {"oidc_error": "state"})


@pytest.mark.asyncio
async def test_a_code_from_another_browsers_flow_is_refused(db_session, issuer, people):
    """A code obtained in one browser's flow, replayed into another's: the
    PKCE verifier in the victim's cookie does not match it."""
    issuer.claims = {"sub": uuid.uuid4().hex, "email": _email(), "email_verified": True}
    async with _browser(db_session) as victim, _browser(db_session) as attacker:
        a = await attacker.get("/api/auth/oidc/login")
        attacker_code = issuer.authorize(a.headers["location"])
        v = await victim.get("/api/auth/oidc/login")
        v_state = parse_qs(urlparse(v.headers["location"]).query)["state"][0]
        r = await victim.get(
            "/api/auth/oidc/callback", params={"code": attacker_code, "state": v_state}
        )
    assert _landing(r) == ("/login", {"oidc_error": "exchange"})


@pytest.mark.asyncio
async def test_an_id_token_minted_for_another_login_is_refused(db_session, issuer, people):
    """The code exchange is genuine, but the token inside answers a
    different authorize request (its nonce is not this browser's)."""
    email = _email()
    sub = uuid.uuid4().hex
    await people(email, sub=sub)
    issuer.claims = {"sub": sub, "email": email, "email_verified": True}
    issuer.nonce_override = "nonce-of-some-other-login"
    async with _browser(db_session) as c:
        r = await _sign_in(c, issuer)
    assert _landing(r) == ("/login", {"oidc_error": "invalid_token"})


# --------------------------------------------------------------------
# Who the issuer may sign in as
# --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_unverified_address_does_not_take_over_a_local_account(db_session, issuer, people):
    email = _email()
    local = await people(email)
    issuer.claims = {"sub": uuid.uuid4().hex, "email": email, "email_verified": False}
    async with _browser(db_session) as c:
        r = await _sign_in(c, issuer)
    assert _landing(r) == ("/login", {"oidc_error": "email_unverified"})
    db_session.expire_all()
    row = (await db_session.execute(select(User).where(User.email == email))).scalar_one()
    assert row.oidc_subject is None
    assert row.subject_id == local.subject_id


@pytest.mark.asyncio
async def test_a_verified_address_links_the_local_account_once(db_session, issuer, people):
    email = _email()
    local = await people(email)
    sub = uuid.uuid4().hex
    issuer.claims = {"sub": sub, "email": email, "email_verified": True}
    async with _browser(db_session) as c:
        r = await _sign_in(c, issuer, next_path="/patients")
        me = await c.get("/api/auth/me")
    assert _landing(r) == ("/patients", {})
    assert me.status_code == 200 and me.json()["subject_id"] == str(local.subject_id)


@pytest.mark.asyncio
async def test_a_first_login_creates_an_account_with_its_consents_and_a_session(
    db_session, issuer, people
):
    email = _email()
    issuer.claims = {
        "sub": uuid.uuid4().hex,
        "email": email,
        "email_verified": True,
        "name": "Ada",
    }
    async with _browser(db_session) as c:
        r = await _sign_in(c, issuer)
        assert "bvp_session" in r.headers.get("set-cookie", "")
        assert "access_token" not in r.headers["location"]
        me = await c.get("/api/auth/me")
    assert _landing(r) == ("/studies", {})
    assert me.status_code == 200
    sid = uuid.UUID(me.json()["subject_id"])
    people.created.append(sid)
    db_session.expire_all()
    user = (await db_session.execute(select(User).where(User.subject_id == sid))).scalar_one()
    assert user.email_verified_at is not None
    consents = (
        (await db_session.execute(select(Consent).where(Consent.user_subject_id == sid)))
        .scalars()
        .all()
    )
    assert consents, "a new account must carry the required consents"
    sessions = (
        (await db_session.execute(select(UserSession).where(UserSession.user_subject_id == sid)))
        .scalars()
        .all()
    )
    assert len(sessions) == 1
    audited = (
        (
            await db_session.execute(
                select(AuditLog.action).where(
                    AuditLog.actor_subject_id == sid, AuditLog.action == "login_success"
                )
            )
        )
        .scalars()
        .all()
    )
    assert audited


@pytest.mark.asyncio
async def test_a_first_login_with_an_unverified_address_creates_nothing(db_session, issuer, people):
    email = _email()
    issuer.claims = {"sub": uuid.uuid4().hex, "email": email, "email_verified": False}
    async with _browser(db_session) as c:
        r = await _sign_in(c, issuer)
    assert _landing(r) == ("/login", {"oidc_error": "email_unverified"})
    found = (await db_session.execute(select(User).where(User.email == email))).first()
    assert found is None


# --------------------------------------------------------------------
# The same refusals as a password login
# --------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"active": False}, "account_blocked"),
        ({"mfa": True}, "mfa_use_password"),
    ],
)
async def test_the_issuer_does_not_bypass_an_account_rule(
    db_session, issuer, people, monkeypatch, kwargs, code
):
    monkeypatch.setattr(get_settings(), "require_mfa_for_admin", True)
    sub = uuid.uuid4().hex
    email = _email()
    await people(email, sub=sub, **kwargs)
    issuer.claims = {"sub": sub, "email": email, "email_verified": True}
    async with _browser(db_session) as c:
        r = await _sign_in(c, issuer)
    assert _landing(r) == ("/login", {"oidc_error": code})
    assert "bvp_session" not in r.headers.get("set-cookie", "")


@pytest.mark.asyncio
async def test_an_admin_without_a_second_factor_gets_the_enrolment_link_not_a_session(
    db_session, issuer, people, monkeypatch
):
    """The issuer proves its own credentials, not the mailbox, so it earns
    what the password earns at /auth/login: a mailed one-time link to the
    enrolment page, and no session of any kind."""
    monkeypatch.setattr(get_settings(), "require_mfa_for_admin", True)
    sub = uuid.uuid4().hex
    email = _email()
    admin = await people(email, sub=sub, admin=True)
    issuer.claims = {"sub": sub, "email": email, "email_verified": True}
    async with _browser(db_session) as c:
        first = await _sign_in(c, issuer)
        again = await _sign_in(c, issuer)
    assert _landing(first) == ("/login", {"oidc_error": "mfa_enrolment_link_sent"})
    assert _landing(again) == ("/login", {"oidc_error": "mfa_enrolment_link_sent"})
    assert "bvp_session" not in first.headers.get("set-cookie", "")
    sessions = (
        (
            await db_session.execute(
                select(UserSession).where(UserSession.user_subject_id == admin.subject_id)
            )
        )
        .scalars()
        .all()
    )
    assert sessions == []
    mails = (
        (
            await db_session.execute(
                select(EmailDelivery).where(
                    EmailDelivery.subject_id == admin.subject_id,
                    EmailDelivery.purpose == "mfa_enrolment",
                )
            )
        )
        .scalars()
        .all()
    )
    # One link: the second sign-in within five minutes does not mail again.
    assert len(mails) == 1


@pytest.mark.asyncio
async def test_the_issuer_refusing_lands_on_the_login_page(db_session, issuer):
    async with _browser(db_session) as c:
        start = await c.get("/api/auth/oidc/login")
        state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
        r = await c.get(
            "/api/auth/oidc/callback", params={"error": "access_denied", "state": state}
        )
    assert _landing(r) == ("/login", {"oidc_error": "denied"})


@pytest.mark.asyncio
async def test_next_cannot_leave_the_site(db_session, issuer, people):
    email = _email()
    sub = uuid.uuid4().hex
    await people(email, sub=sub)
    issuer.claims = {"sub": sub, "email": email, "email_verified": True}
    async with _browser(db_session) as c:
        r = await _sign_in(c, issuer, next_path="//evil.example/x")
    assert _landing(r) == ("/studies", {})


@pytest.mark.asyncio
async def test_an_unsigned_id_token_is_refused_whatever_discovery_says(db_session, issuer, people):
    """Discovery is the issuer's input, not ours: if it lists ``none`` and
    hands back an unsigned token, the token is still refused."""
    email = _email()
    sub = uuid.uuid4().hex
    await people(email, sub=sub)
    real_handler = issuer.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.well-known/openid-configuration":
            doc = json.loads(real_handler(request).content)
            doc["id_token_signing_alg_values_supported"] = ["none", "RS256"]
            return httpx.Response(200, json=doc)
        if request.url.path == "/token":
            signed = json.loads(real_handler(request).content)
            if "id_token" not in signed:
                return httpx.Response(400, json=signed)
            _h, payload, _s = signed["id_token"].split(".")
            head = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=").decode()
            return httpx.Response(200, json={"id_token": f"{head}.{payload}."})
        return real_handler(request)

    app.dependency_overrides[oidc.issuer_transport] = lambda: httpx.MockTransport(handler)
    issuer.claims = {"sub": sub, "email": email, "email_verified": True}
    async with _browser(db_session) as c:
        r = await _sign_in(c, issuer)
    assert _landing(r) == ("/login", {"oidc_error": "invalid_token"})


def test_the_state_cookie_is_signed():
    """Tampering with any field of the cookie makes it unreadable."""
    raw = oidc.seal_state({"state": "a", "nonce": "b", "verifier": "c", "next": "/x"})
    head, _body, sig = raw.split(".")
    tampered_body = base64.urlsafe_b64encode(
        json.dumps({"state": "a", "nonce": "b", "verifier": "c", "next": "//evil"}).encode()
    ).rstrip(b"=")
    assert oidc.open_state(raw) is not None
    assert oidc.open_state(f"{head}.{tampered_body.decode()}.{sig}") is None
