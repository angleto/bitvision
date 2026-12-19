"""The OAuth authorization server MCP hosts connect through (ADR 0024).

Each test drives the HTTP surface a host and a person use, through the
real auth chain (``client_as_bearer``): a person by their session JWT,
an assistant by its access token. The probes that failed on the shim
this replaced are marked with what they observed there.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update

from bvphoenix.auth.agent_scopes import GRANTABLE_SCOPES
from bvphoenix.auth.tokens import issue_access_token
from bvphoenix.config import get_settings
from bvphoenix.db.models import (
    AgentAssistant,
    AgentToken,
    OAuthAuthorization,
    OAuthClient,
    Patient,
    User,
)
from bvphoenix.db.session import SessionFactory
from bvphoenix.services import agent_access, oauth_server, rate_limit
from tests.conftest import client_as_bearer, public_client, skip_if_no_db

REDIRECT = "https://claude.ai/api/mcp/auth_callback"


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _person_bearer(user: User) -> str:
    return issue_access_token(subject_id=user.subject_id, email=user.email, is_admin=False)


@pytest_asyncio.fixture
async def oauth_clients(db_session) -> AsyncIterator[list[str]]:
    """Client ids registered by the test, deleted afterwards (their
    authorizations cascade; an assistant keeps existing, unlinked)."""
    ids: list[str] = []
    yield ids
    if ids:
        await db_session.execute(delete(OAuthClient).where(OAuthClient.client_id.in_(ids)))
        await db_session.commit()


async def _register(db_session, oauth_clients: list[str], **overrides) -> dict:
    body = {"client_name": "Claude", "redirect_uris": [REDIRECT], **overrides}
    async with public_client(db_session) as c:
        r = await c.post("/api/oauth/register", json=body)
    assert r.status_code == 201, r.text
    oauth_clients.append(r.json()["client_id"])
    return r.json()


async def _authorize(db_session, client_id: str, challenge: str, **extra) -> str:
    """Run ``/authorize`` and return the pending request id."""
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "state": "st-1",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": get_settings().mcp_public_url,
        **extra,
    }
    async with public_client(db_session) as c:
        r = await c.get("/api/oauth/authorize", params=params)
    assert r.status_code == 302, r.text
    target = urlsplit(r.headers["location"])
    assert target.path == "/connect/assistant", r.headers["location"]
    return parse_qs(target.query)["request"][0]


async def _approve(db_session, person: User, request_id: str, **overrides) -> dict:
    body = {
        "label": "Claude",
        "scopes": ["patients:read", "imaging:read"],
        "patient_ids": [],
        "acknowledges_identifiable_data": True,
        **overrides,
    }
    async with client_as_bearer(db_session, _person_bearer(person)) as c:
        r = await c.post(f"/api/oauth/requests/{request_id}/approve", json=body)
    assert r.status_code == 200, r.text
    return parse_qs(urlsplit(r.json()["redirect_to"]).query)


async def _redeem(db_session, client_id: str, code: str, verifier: str, /, **overrides):
    async with public_client(db_session) as c:
        return await c.post(
            "/api/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": verifier,
                "client_id": client_id,
                "redirect_uri": REDIRECT,
                "resource": get_settings().mcp_public_url,
                **overrides,
            },
        )


async def _code(db_session, oauth_clients, person: User) -> tuple[str, str, str, str]:
    """An approved, unredeemed code: ``(client_id, request_id, code, verifier)``."""
    client_id = (await _register(db_session, oauth_clients))["client_id"]
    verifier, challenge = _pkce()
    request_id = await _authorize(db_session, client_id, challenge)
    code = (await _approve(db_session, person, request_id))["code"][0]
    return client_id, request_id, code, verifier


async def _expire(db_session, model, row_id: uuid.UUID) -> None:
    await db_session.execute(
        update(model)
        .where(model.id == row_id)
        .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
    )
    await db_session.commit()


async def _connect(db_session, oauth_clients, person: User, **approve) -> tuple[str, str]:
    """The whole flow; returns ``(client_id, access_token)``."""
    client_id = (await _register(db_session, oauth_clients))["client_id"]
    verifier, challenge = _pkce()
    request_id = await _authorize(db_session, client_id, challenge)
    code = (await _approve(db_session, person, request_id, **approve))["code"][0]
    r = await _redeem(db_session, client_id, code, verifier)
    assert r.status_code == 200, r.text
    return client_id, r.json()["access_token"]


# ---------- discovery ----------


@pytest.mark.asyncio
async def test_metadata_lists_the_scopes_and_the_endpoints(db_session):
    """On the shim ``scopes_supported`` was ``[]``, after which claude.ai
    gives up before registering."""
    async with public_client(db_session) as c:
        r = await c.get("/.well-known/oauth-authorization-server")
    assert r.status_code == 200
    meta = r.json()
    issuer = get_settings().oauth_issuer.rstrip("/")
    assert meta["issuer"] == issuer
    assert meta["scopes_supported"] == sorted(GRANTABLE_SCOPES)
    assert meta["code_challenge_methods_supported"] == ["S256"]
    assert meta["token_endpoint_auth_methods_supported"] == ["none"]
    assert meta["authorization_endpoint"] == f"{issuer}/api/oauth/authorize"
    assert meta["token_endpoint"] == f"{issuer}/api/oauth/token"
    assert meta["registration_endpoint"] == f"{issuer}/api/oauth/register"


# ---------- registration ----------


@pytest.mark.parametrize(
    "uri",
    [
        "http://example.com/cb",
        "http://localhost.evil.example/cb",
        "https:///cb",
        "https://example.com/cb#frag",
        "javascript:alert(1)",
        # A browser goes to evil.example, ``urlsplit`` says claude.ai.
        "https://evil.example\\@claude.ai/cb",
        "https://example.com/c\x00b",
        "https://example.com/c b",
        "",
    ],
)
def test_a_redirect_uri_must_be_https_or_loopback(uri):
    assert not oauth_server.acceptable_redirect_uri(uri)


@pytest.mark.parametrize(
    "uri", ["https://claude.ai/cb", "http://localhost:33418/cb", "http://127.0.0.1:9/cb"]
)
def test_https_and_loopback_redirects_are_accepted(uri):
    assert oauth_server.acceptable_redirect_uri(uri)


@pytest.mark.asyncio
@skip_if_no_db
async def test_registration_refuses_a_confidential_client_and_a_bad_uri(db_session):
    async with public_client(db_session) as c:
        secret = await c.post(
            "/api/oauth/register",
            json={"redirect_uris": [REDIRECT], "token_endpoint_auth_method": "client_secret_post"},
        )
        plain_http = await c.post(
            "/api/oauth/register", json={"redirect_uris": ["http://evil.example/cb"]}
        )
        none = await c.post("/api/oauth/register", json={})
        # Observed failing (400 invalid_client_metadata) when the
        # server read an explicit null as a method it does not support.
        unstated = await c.post(
            "/api/oauth/register",
            json={"redirect_uris": [REDIRECT], "token_endpoint_auth_method": None},
        )
    assert secret.status_code == 400
    assert secret.json()["error"] == "invalid_client_metadata"
    assert plain_http.json()["error"] == "invalid_redirect_uri"
    assert none.json()["error"] == "invalid_redirect_uri"
    assert unstated.status_code == 201, "an unstated method is registered as none"
    assert unstated.json()["token_endpoint_auth_method"] == "none"
    await db_session.execute(
        delete(OAuthClient).where(OAuthClient.client_id == unstated.json()["client_id"])
    )
    await db_session.commit()


# ---------- authorize ----------


@pytest.mark.asyncio
@skip_if_no_db
async def test_an_unknown_client_is_answered_here_not_redirected(db_session):
    """On the shim ``client_id=bvp_agt_DOES_NOT_EXIST`` with
    ``redirect_uri=https://evil.example/cb`` was a 302 to evil.example
    carrying a freshly minted code."""
    before = (await db_session.execute(select(OAuthAuthorization.id))).all()
    async with public_client(db_session) as c:
        r = await c.get(
            "/api/oauth/authorize",
            params={
                "response_type": "code",
                "client_id": "bvp_agt_DOES_NOT_EXIST",
                "redirect_uri": "https://evil.example/cb",
                "code_challenge": _pkce()[1],
                "code_challenge_method": "S256",
            },
        )
    assert r.status_code == 400
    assert "location" not in r.headers
    assert r.json()["error"] == "invalid_request"
    after = (await db_session.execute(select(OAuthAuthorization.id))).all()
    assert len(after) == len(before)


@pytest.mark.asyncio
@skip_if_no_db
async def test_an_unregistered_redirect_is_answered_here(db_session, oauth_clients):
    client_id = (await _register(db_session, oauth_clients))["client_id"]
    async with public_client(db_session) as c:
        r = await c.get(
            "/api/oauth/authorize",
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": "https://evil.example/cb",
                "code_challenge": _pkce()[1],
                "code_challenge_method": "S256",
            },
        )
    assert r.status_code == 400
    assert "location" not in r.headers


@pytest.mark.asyncio
@skip_if_no_db
@pytest.mark.parametrize(
    ("override", "error"),
    [
        ({"code_challenge_method": "plain"}, "invalid_request"),
        ({"code_challenge": ""}, "invalid_request"),
        ({"code_challenge": "a"}, "invalid_request"),
        # A 500 before the format was checked: longer than its column.
        ({"code_challenge": "a" * 129}, "invalid_request"),
        ({"response_type": "token"}, "unsupported_response_type"),
        ({"resource": "https://elsewhere.example/mcp"}, "invalid_target"),
    ],
)
async def test_a_bad_request_from_a_known_client_goes_back_to_it(
    db_session, oauth_clients, override, error
):
    client_id = (await _register(db_session, oauth_clients))["client_id"]
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "state": "st-9",
        "code_challenge": _pkce()[1],
        "code_challenge_method": "S256",
        **override,
    }
    async with public_client(db_session) as c:
        r = await c.get("/api/oauth/authorize", params=params)
    assert r.status_code == 302
    target = urlsplit(r.headers["location"])
    assert f"{target.scheme}://{target.netloc}{target.path}" == REDIRECT
    query = parse_qs(target.query)
    assert query["error"] == [error]
    assert query["state"] == ["st-9"]


@pytest.mark.asyncio
@skip_if_no_db
async def test_authorize_grants_nothing_until_a_person_approves(
    db_session, oauth_clients, make_user
):
    person = await make_user()
    client_id = (await _register(db_session, oauth_clients))["client_id"]
    request_id = await _authorize(db_session, client_id, _pkce()[1])
    row = await db_session.get(OAuthAuthorization, uuid.UUID(request_id))
    assert row is not None
    assert row.code_hash is None and row.assistant_id is None
    owned = (
        await db_session.execute(
            select(AgentAssistant).where(AgentAssistant.owner_subject_id == person.subject_id)
        )
    ).all()
    assert owned == []


# ---------- consent ----------


@pytest.mark.asyncio
@skip_if_no_db
async def test_the_consent_page_needs_a_person(db_session, oauth_clients, make_user, agent_token):
    client_id = (await _register(db_session, oauth_clients))["client_id"]
    request_id = await _authorize(db_session, client_id, _pkce()[1])
    raw, *_ = await agent_token()
    async with client_as_bearer(db_session, raw) as agent:
        as_agent = await agent.get(f"/api/oauth/requests/{request_id}")
        approve = await agent.post(
            f"/api/oauth/requests/{request_id}/approve",
            json={
                "label": "x",
                "scopes": ["patients:read"],
                "acknowledges_identifiable_data": True,
            },
        )
    async with public_client(db_session) as anon:
        anonymous = await anon.get(f"/api/oauth/requests/{request_id}")
    assert as_agent.status_code == 403
    assert approve.status_code == 403
    assert anonymous.status_code == 401

    person = await make_user()
    async with client_as_bearer(db_session, _person_bearer(person)) as c:
        shown = await c.get(f"/api/oauth/requests/{request_id}")
    assert shown.status_code == 200, shown.text
    assert shown.json()["client_name"] == "Claude"
    assert shown.json()["redirect_host"] == "claude.ai"
    assert shown.json()["assistant"] is None


@pytest.mark.asyncio
@skip_if_no_db
@pytest.mark.parametrize(
    ("override", "reason"),
    [
        ({"scopes": ["contributions:review"]}, "scope_not_grantable"),
        ({"scopes": ["patient:read"]}, "scope_not_grantable"),
        ({"acknowledges_identifiable_data": False}, "identifiable_data_not_acknowledged"),
        ({"label": "   "}, "label_required"),
    ],
)
async def test_an_approval_that_cannot_apply_is_refused(
    db_session, oauth_clients, make_user, override, reason
):
    person = await make_user()
    client_id = (await _register(db_session, oauth_clients))["client_id"]
    request_id = await _authorize(db_session, client_id, _pkce()[1])
    body = {
        "label": "Claude",
        "scopes": ["patients:read"],
        "acknowledges_identifiable_data": True,
        **override,
    }
    async with client_as_bearer(db_session, _person_bearer(person)) as c:
        r = await c.post(f"/api/oauth/requests/{request_id}/approve", json=body)
    assert r.status_code == 422, r.text
    assert r.json()["type"].endswith(f"/{reason}"), r.json()


@pytest.mark.asyncio
@skip_if_no_db
async def test_a_patient_the_person_cannot_read_cannot_be_shared(
    db_session, oauth_clients, make_user
):
    person, stranger = await make_user(), await make_user()
    theirs = Patient(display_name="Not yours", managed_by_subject_id=stranger.subject_id)
    db_session.add(theirs)
    await db_session.commit()
    client_id = (await _register(db_session, oauth_clients))["client_id"]
    request_id = await _authorize(db_session, client_id, _pkce()[1])
    async with client_as_bearer(db_session, _person_bearer(person)) as c:
        r = await c.post(
            f"/api/oauth/requests/{request_id}/approve",
            json={
                "label": "Claude",
                "scopes": ["patients:read"],
                "patient_ids": [str(theirs.id)],
                "acknowledges_identifiable_data": True,
            },
        )
    assert r.status_code == 422, r.text
    await db_session.delete(theirs)
    await db_session.commit()


@pytest.mark.asyncio
@skip_if_no_db
async def test_deny_sends_access_denied_back(db_session, oauth_clients, make_user):
    person = await make_user()
    client_id = (await _register(db_session, oauth_clients))["client_id"]
    request_id = await _authorize(db_session, client_id, _pkce()[1])
    async with client_as_bearer(db_session, _person_bearer(person)) as c:
        r = await c.post(f"/api/oauth/requests/{request_id}/deny")
        again = await c.post(
            f"/api/oauth/requests/{request_id}/approve",
            json={
                "label": "Claude",
                "scopes": ["patients:read"],
                "acknowledges_identifiable_data": True,
            },
        )
    assert r.status_code == 200
    query = parse_qs(urlsplit(r.json()["redirect_to"]).query)
    assert query["error"] == ["access_denied"]
    assert query["state"] == ["st-1"]
    assert again.status_code == 404, "a decided request cannot be decided again"


# ---------- token ----------


@pytest.mark.asyncio
@skip_if_no_db
async def test_the_token_acts_as_the_assistant_the_person_configured(
    db_session, oauth_clients, make_user
):
    person = await make_user()
    mine = Patient(display_name="Mine", managed_by_subject_id=person.subject_id)
    db_session.add(mine)
    await db_session.commit()
    client_id, token = await _connect(
        db_session, oauth_clients, person, patient_ids=[str(mine.id)], label="Claude desk"
    )
    assert token.startswith("bvp_at_")
    async with client_as_bearer(db_session, token) as agent:
        me = await agent.get("/api/me/scopes")
    assert me.status_code == 200, me.text
    body = me.json()
    assert body["is_agent"] is True
    assert body["subject_id"] == str(person.subject_id)
    assert body["scopes"] == ["imaging:read", "patients:read"]
    assert body["assistant_label"] == "Claude desk"
    assert body["patient_ids"] == [str(mine.id)]
    assert body["credential_expires_at"] is not None
    assistant = await db_session.get(AgentAssistant, uuid.UUID(body["assistant_id"]))
    assert assistant is not None and assistant.oauth_client_id == client_id
    await db_session.delete(mine)
    await db_session.commit()


@pytest.mark.asyncio
@skip_if_no_db
async def test_the_token_response_is_not_cached(db_session, oauth_clients, make_user):
    person = await make_user()
    client_id = (await _register(db_session, oauth_clients))["client_id"]
    verifier, challenge = _pkce()
    request_id = await _authorize(db_session, client_id, challenge)
    code = (await _approve(db_session, person, request_id))["code"][0]
    r = await _redeem(db_session, client_id, code, verifier)
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    assert r.json()["token_type"] == "Bearer"


@pytest.mark.asyncio
@skip_if_no_db
async def test_a_wrong_verifier_spends_the_code(db_session, oauth_clients, make_user):
    person = await make_user()
    client_id = (await _register(db_session, oauth_clients))["client_id"]
    verifier, challenge = _pkce()
    request_id = await _authorize(db_session, client_id, challenge)
    code = (await _approve(db_session, person, request_id))["code"][0]
    wrong = await _redeem(db_session, client_id, code, _pkce()[0])
    right_after = await _redeem(db_session, client_id, code, verifier)
    assert wrong.json()["error"] == "invalid_grant"
    assert right_after.json()["error"] == "invalid_grant"


@pytest.mark.asyncio
@skip_if_no_db
async def test_a_replayed_code_revokes_the_token_it_issued(db_session, oauth_clients, make_user):
    person = await make_user()
    client_id = (await _register(db_session, oauth_clients))["client_id"]
    verifier, challenge = _pkce()
    request_id = await _authorize(db_session, client_id, challenge)
    code = (await _approve(db_session, person, request_id))["code"][0]
    first = await _redeem(db_session, client_id, code, verifier)
    replay = await _redeem(db_session, client_id, code, verifier)
    assert first.status_code == 200
    assert replay.json()["error"] == "invalid_grant"
    async with client_as_bearer(db_session, first.json()["access_token"]) as agent:
        r = await agent.get("/api/me/scopes")
    assert r.status_code == 401, "the token the replayed code issued must be revoked"


@pytest.mark.asyncio
@skip_if_no_db
async def test_two_concurrent_redemptions_issue_one_token(db_session, oauth_clients, make_user):
    """On the shim the code was consumed by a SELECT and then a DELETE,
    so two redemptions racing could both read it unconsumed. Each
    redemption here runs on its own connection. Observed failing with
    the claim rewritten as SELECT then UPDATE: 8 tokens from 8
    redemptions."""
    person = await make_user()
    client_id = (await _register(db_session, oauth_clients))["client_id"]
    verifier, challenge = _pkce()
    request_id = await _authorize(db_session, client_id, challenge)
    code = (await _approve(db_session, person, request_id))["code"][0]
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "code_verifier": verifier,
        "client_id": client_id,
        "redirect_uri": REDIRECT,
    }

    async def redeem() -> str:
        async with SessionFactory() as session:
            try:
                await oauth_server.redeem_code(session, get_settings(), form)
            except oauth_server.OAuthError as exc:
                await session.commit()
                return exc.code.value
            await session.commit()
            return "ok"

    outcomes = await asyncio.gather(*(redeem() for _ in range(8)))
    assert outcomes.count("ok") == 1, outcomes
    assert set(outcomes) == {"ok", "invalid_grant"}


@pytest.mark.asyncio
@skip_if_no_db
async def test_reconnecting_reconfigures_one_assistant_and_revokes_the_old_token(
    db_session, oauth_clients, make_user
):
    person = await make_user()
    client_id, first = await _connect(db_session, oauth_clients, person)
    verifier, challenge = _pkce()
    request_id = await _authorize(db_session, client_id, challenge)
    async with client_as_bearer(db_session, _person_bearer(person)) as c:
        shown = await c.get(f"/api/oauth/requests/{request_id}")
    assert shown.json()["assistant"]["permissions"] == ["imaging:read", "patients:read"]
    code = (await _approve(db_session, person, request_id, scopes=["patients:read"]))["code"][0]
    second = (await _redeem(db_session, client_id, code, verifier)).json()["access_token"]

    async with client_as_bearer(db_session, first) as agent:
        old = await agent.get("/api/me/scopes")
    async with client_as_bearer(db_session, second) as agent:
        new = await agent.get("/api/me/scopes")
    assert old.status_code == 401
    assert new.json()["scopes"] == ["patients:read"]
    assistants = (
        await db_session.execute(
            select(AgentAssistant).where(AgentAssistant.owner_subject_id == person.subject_id)
        )
    ).all()
    assert len(assistants) == 1


@pytest.mark.asyncio
@skip_if_no_db
async def test_revoking_the_assistant_stops_its_token(db_session, oauth_clients, make_user):
    person = await make_user()
    _, token = await _connect(db_session, oauth_clients, person)
    async with client_as_bearer(db_session, token) as agent:
        aid = (await agent.get("/api/me/scopes")).json()["assistant_id"]
    async with client_as_bearer(db_session, _person_bearer(person)) as c:
        paused = await c.patch(f"/api/ai-assistants/{aid}", json={"is_active": False})
    assert paused.status_code == 200, paused.text
    async with client_as_bearer(db_session, token) as agent:
        r = await agent.get("/api/me/scopes")
    assert r.status_code == 401
    tokens = (
        (
            await db_session.execute(
                select(AgentToken).where(AgentToken.assistant_id == uuid.UUID(aid))
            )
        )
        .scalars()
        .all()
    )
    assert len(tokens) == 1


# ---------- malformed input from anybody ----------


@pytest.mark.asyncio
@skip_if_no_db
async def test_malformed_registrations_are_refused(db_session):
    """Observed as 500s on 72a4bef: Postgres refuses NUL and surrogates."""
    bodies = [
        {"redirect_uris": [REDIRECT], "client_name": "a\x00b"},
        {"redirect_uris": [REDIRECT], "client_name": "a\ud800b"},
        {"redirect_uris": [REDIRECT + "\x00"]},
    ]
    async with public_client(db_session) as c:
        answers = [
            await c.post(
                "/api/oauth/register",
                content=json.dumps(body),
                headers={"content-type": "application/json"},
            )
            for body in bodies
        ]
    assert [r.status_code for r in answers] == [400, 400, 400]


@pytest.mark.asyncio
@skip_if_no_db
async def test_a_nul_in_an_authorize_request_is_refused(db_session, oauth_clients):
    """Observed as 500s on 72a4bef."""
    client_id = (await _register(db_session, oauth_clients))["client_id"]
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "code_challenge": _pkce()[1],
        "code_challenge_method": "S256",
    }
    async with public_client(db_session) as c:
        client = await c.get("/api/oauth/authorize", params={**params, "client_id": "a\x00"})
        state = await c.get("/api/oauth/authorize", params={**params, "state": "a\x00"})
    assert client.status_code == 400
    assert state.status_code == 302
    query = parse_qs(urlsplit(state.headers["location"]).query)
    assert query["error"] == ["invalid_request"]
    assert "state" not in query


@pytest.mark.asyncio
@skip_if_no_db
async def test_a_redemption_with_unencodable_values_is_refused(
    db_session, oauth_clients, make_user
):
    person = await make_user()
    client_id, _, code, verifier = await _code(db_session, oauth_clients, person)
    form = {"grant_type": "authorization_code", "code_verifier": verifier}
    async with public_client(db_session) as c:
        answers = [
            await c.post(
                "/api/oauth/token",
                content=json.dumps({**form, **values}),
                headers={"content-type": "application/json"},
            )
            for values in (
                {"code": "\ud800", "client_id": client_id},
                {"code": code, "client_id": "\u00e9"},
            )
        ]
    assert [r.status_code for r in answers] == [400, 400]
    assert {r.json()["error"] for r in answers} == {"invalid_grant"}


# ---------- each binding and each expiry, alone ----------
#
# Every check below was removed on 72a4bef with the suite staying green.


@pytest.mark.asyncio
@skip_if_no_db
@pytest.mark.parametrize(
    ("override", "error"),
    [
        ({"client_id": "bvp_cli_somebody_else"}, "invalid_grant"),
        ({"redirect_uri": "https://claude.ai/other"}, "invalid_grant"),
        ({"resource": "https://elsewhere.example/mcp"}, "invalid_target"),
    ],
)
async def test_a_code_is_bound_to_what_asked_for_it(
    db_session, oauth_clients, make_user, override, error
):
    person = await make_user()
    client_id, _, code, verifier = await _code(db_session, oauth_clients, person)
    r = await _redeem(db_session, client_id, code, verifier, **override)
    assert r.status_code == 400, r.text
    assert r.json()["error"] == error


@pytest.mark.asyncio
@skip_if_no_db
async def test_an_expired_code_is_refused(db_session, oauth_clients, make_user):
    person = await make_user()
    client_id, request_id, code, verifier = await _code(db_session, oauth_clients, person)
    await _expire(db_session, OAuthAuthorization, uuid.UUID(request_id))
    r = await _redeem(db_session, client_id, code, verifier)
    assert r.status_code == 400, r.text
    assert r.json()["error"] == "invalid_grant"


@pytest.mark.asyncio
@skip_if_no_db
async def test_an_expired_request_cannot_be_seen_or_approved(db_session, oauth_clients, make_user):
    person = await make_user()
    client_id = (await _register(db_session, oauth_clients))["client_id"]
    request_id = await _authorize(db_session, client_id, _pkce()[1])
    await _expire(db_session, OAuthAuthorization, uuid.UUID(request_id))
    async with client_as_bearer(db_session, _person_bearer(person)) as c:
        shown = await c.get(f"/api/oauth/requests/{request_id}")
        approved = await c.post(
            f"/api/oauth/requests/{request_id}/approve",
            json={
                "label": "Claude",
                "scopes": ["patients:read"],
                "acknowledges_identifiable_data": True,
            },
        )
    assert [shown.status_code, approved.status_code] == [404, 404]


@pytest.mark.asyncio
@skip_if_no_db
async def test_an_expired_access_token_is_refused(db_session, oauth_clients, make_user):
    person = await make_user()
    _, token = await _connect(db_session, oauth_clients, person)
    row = await agent_access.live_token(db_session, token)
    assert row is not None
    await _expire(db_session, AgentToken, row.id)
    async with client_as_bearer(db_session, token) as agent:
        r = await agent.get("/api/me/scopes")
    assert r.status_code == 401


@pytest.mark.asyncio
@skip_if_no_db
async def test_a_replay_after_the_code_expired_still_revokes(db_session, oauth_clients, make_user):
    """Observed failing on 72a4bef: the next request pruned the expired
    authorization, and with it the link from the code to its token."""
    person = await make_user()
    client_id, request_id, code, verifier = await _code(db_session, oauth_clients, person)
    token = (await _redeem(db_session, client_id, code, verifier)).json()["access_token"]
    await _expire(db_session, OAuthAuthorization, uuid.UUID(request_id))
    await _authorize(db_session, client_id, _pkce()[1])  # prunes
    replay = await _redeem(db_session, client_id, code, verifier)
    assert replay.json()["error"] == "invalid_grant"
    async with client_as_bearer(db_session, token) as agent:
        r = await agent.get("/api/me/scopes")
    assert r.status_code == 401


@pytest.mark.asyncio
@skip_if_no_db
async def test_registration_is_rate_limited(db_session, monkeypatch):
    """The suite runs with the limiter off; here it is on, over an empty
    in-memory store."""
    fresh = rate_limit.build_limiter("memory://")
    for attr in ("_storage", "_limiter", "_storage_dead"):
        monkeypatch.setattr(rate_limit.limiter, attr, getattr(fresh, attr))
    monkeypatch.setattr(rate_limit.limiter, "enabled", True)
    budget = int(rate_limit.OAUTH_REGISTER_LIMIT.split("/")[0])
    async with public_client(db_session) as c:
        # Refused bodies, so nothing is stored: the budget is spent first.
        codes = [
            (await c.post("/api/oauth/register", json={})).status_code for _ in range(budget + 1)
        ]
    assert codes == [400] * budget + [429]
