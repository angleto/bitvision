"""An AI assistant receives identifying data, and its owner has said so.

The settings used to offer "de-identify PHI when data is served to the
AI (recommended)", on by default, and nothing read it: every assistant
got the granted patients' data as it is. The switch is gone. What is
pinned here instead:

* creating an assistant requires ``acknowledges_identifiable_data:
  true``, and records when;
* an assistant with no such confirmation (every one created under the
  switch) is refused with ``403 assistant_confirmation_required``,
  through its secret and through an OAuth access token alike;
* its owner confirms once, and from then on it is let in; an
  administrator cannot confirm on the owner's behalf;
* nothing in the backend still reads or writes the old switch.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from bvphoenix.db.models import AgentAssistant
from bvphoenix.services import agent_access
from tests.conftest import client_as, client_as_bearer, skip_if_no_db


async def _unconfirmed(db, owner) -> tuple[uuid.UUID, str]:
    """An assistant as the switch left it: active, with a secret, never
    confirmed."""
    secret = "assistant-secret-" + uuid.uuid4().hex
    row = AgentAssistant(
        owner_subject_id=owner.subject_id,
        label="Made under the switch",
        permissions=["patients:read"],
        client_id="cid-" + uuid.uuid4().hex[:16],
        client_secret_hash=hashlib.sha256(secret.encode()).hexdigest(),
        client_secret_prefix=secret[:8],
    )
    db.add(row)
    await db.flush()
    aid = row.id
    await db.commit()
    return aid, secret


def _is_confirmation_refusal(r) -> bool:
    return r.status_code == 403 and r.json()["type"].endswith("/assistant_confirmation_required")


@pytest.mark.asyncio
@skip_if_no_db
async def test_creating_an_assistant_requires_the_confirmation(db_session, make_user):
    owner = await make_user()
    await db_session.commit()
    body = {"label": "Claude", "permissions": ["patients:read"]}
    async with client_as(db_session, owner) as c:
        missing = await c.post("/api/ai-assistants", json=body)
        refused = await c.post(
            "/api/ai-assistants", json={**body, "acknowledges_identifiable_data": False}
        )
        made = await c.post(
            "/api/ai-assistants", json={**body, "acknowledges_identifiable_data": True}
        )
    assert missing.status_code == 422, missing.text
    assert refused.status_code == 422, refused.text
    assert made.status_code == 201, made.text
    out = made.json()
    assert out["identifiable_data_acknowledged_at"] is not None
    assert "deidentify_on_use" not in out


@pytest.mark.asyncio
@skip_if_no_db
async def test_an_unconfirmed_assistant_is_refused_until_its_owner_confirms(db_session, make_user):
    owner = await make_user()
    aid, secret = await _unconfirmed(db_session, owner)

    async with client_as_bearer(db_session, secret) as agent:
        before = await agent.get("/api/me/scopes")
    assert _is_confirmation_refusal(before), before.text
    assert before.json()["assistant_id"] == str(aid)

    async with client_as(db_session, owner) as c:
        first = await c.post(
            f"/api/ai-assistants/{aid}/confirm-identifiable-data",
            json={"acknowledges_identifiable_data": True},
        )
        again = await c.post(
            f"/api/ai-assistants/{aid}/confirm-identifiable-data",
            json={"acknowledges_identifiable_data": True},
        )
    assert first.status_code == 200, first.text
    assert (
        again.json()["identifiable_data_acknowledged_at"]
        == (first.json()["identifiable_data_acknowledged_at"])
    ), "confirming again keeps the first date"

    async with client_as_bearer(db_session, secret) as agent:
        after = await agent.get("/api/me/scopes")
    assert after.status_code == 200, after.text
    assert after.json()["is_agent"] is True


@pytest.mark.asyncio
@skip_if_no_db
async def test_an_access_token_meets_the_same_door(db_session, make_user):
    owner = await make_user()
    aid, _ = await _unconfirmed(db_session, owner)
    jwt_raw, _ = await agent_access.mint_access_token(
        db_session, assistant_id=aid, ttl_seconds=3600
    )
    await db_session.commit()

    async with client_as_bearer(db_session, jwt_raw) as agent:
        unconfirmed = await agent.get("/api/me/scopes")
    assert _is_confirmation_refusal(unconfirmed), unconfirmed.text

    row = (
        await db_session.execute(select(AgentAssistant).where(AgentAssistant.id == aid))
    ).scalar_one()
    row.identifiable_data_acknowledged_at = datetime.now(UTC)
    row.is_active = False
    await db_session.commit()
    async with client_as_bearer(db_session, jwt_raw) as agent:
        paused = await agent.get("/api/me/scopes")
    assert paused.status_code == 401, "a paused assistant is not let in by an old token"


@pytest.mark.asyncio
@skip_if_no_db
async def test_an_administrator_cannot_confirm_for_the_owner(db_session, make_user):
    owner = await make_user()
    admin = await make_user(is_admin=True)
    aid, _ = await _unconfirmed(db_session, owner)
    async with client_as(db_session, admin) as c:
        r = await c.post(
            f"/api/ai-assistants/{aid}/confirm-identifiable-data",
            json={"acknowledges_identifiable_data": True},
        )
    assert r.status_code == 403, r.text
    row = (
        await db_session.execute(
            select(AgentAssistant)
            .where(AgentAssistant.id == aid)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert row.identifiable_data_acknowledged_at is None


def test_nothing_reads_the_old_switch():
    """The name may survive in comments that explain why it went; as an
    attribute, a keyword or a field it may not."""
    use = re.compile(r"\.deidentify_on_use\b|\bdeidentify_on_use\s*[=:]")
    src = Path(__file__).resolve().parents[1] / "src" / "bvphoenix"
    hits = [str(p.relative_to(src)) for p in src.rglob("*.py") if use.search(p.read_text("utf-8"))]
    assert hits == []


@pytest.mark.asyncio
@skip_if_no_db
async def test_mcp_is_refused_at_connect_time_and_the_refusal_is_audited(db_session, make_user):
    """mcp-http learns its principal from ``/api/me/scopes`` with the
    caller's own bearer, at connect time and on every MCP request. So an
    unconfirmed assistant is refused when it connects, whichever
    credential it holds; and since its requests write nothing else (the
    transport's own audit call is refused too), each refusal is an audit
    row naming the way in."""
    from bvphoenix.db.models import AuditLog

    owner = await make_user()
    aid, secret = await _unconfirmed(db_session, owner)
    access_token, _ = await agent_access.mint_access_token(
        db_session, assistant_id=aid, ttl_seconds=3600
    )
    await db_session.commit()
    async with client_as_bearer(db_session, secret) as agent:
        by_secret = await agent.get("/api/me/scopes")
    async with client_as_bearer(db_session, access_token) as agent:
        by_token = await agent.get("/api/me/scopes")

    assert _is_confirmation_refusal(by_secret), by_secret.text
    assert _is_confirmation_refusal(by_token), by_token.text
    rows = (
        (
            await db_session.execute(
                select(AuditLog)
                .where(
                    AuditLog.action == "ai_assistant.refused_unconfirmed",
                    AuditLog.resource_id == aid,
                )
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    assert sorted(r.metadata_["via"] for r in rows) == ["access_token", "secret"]
    assert all(r.actor_subject_id == owner.subject_id for r in rows)


@pytest.mark.asyncio
@skip_if_no_db
async def test_a_refusal_loop_writes_a_handful_of_rows(db_session, make_user):
    """mcp-http lets a token through 50 times a second; one audit row per
    refusal would be millions a day for one looping client. Within a
    window: a row at the 1st refusal and at the 10th, 100th..., each
    with its count."""
    from bvphoenix.db.models import AuditLog

    owner = await make_user()
    aid, secret = await _unconfirmed(db_session, owner)
    async with client_as_bearer(db_session, secret) as agent:
        for _ in range(25):
            r = await agent.get("/api/me/scopes")
            assert _is_confirmation_refusal(r), r.text
    rows = (
        (
            await db_session.execute(
                select(AuditLog)
                .where(
                    AuditLog.action == "ai_assistant.refused_unconfirmed",
                    AuditLog.resource_id == aid,
                )
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    assert sorted(r.metadata_["refusals_in_window"] for r in rows) == [1, 10]
