"""An assistant's settings are decided by a person with an account.

Every ``/api/ai-assistants`` route resolved its caller with
``require_user``, which answers an assistant's credential with the
assistant's owner, and a share link with a synthetic guest. Observed on
72a4bef, with an assistant holding ``patients:read`` alone: widening its
own permissions answered 200, rotating its secret 200, creating a second
assistant 201.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from fastapi.routing import APIRoute
from sqlalchemy import delete

from bvphoenix.api import ai_assistants, oauth
from bvphoenix.auth import issue_access_token, require_person
from bvphoenix.db.models import AgentAssistant, Grant, Patient
from bvphoenix.db.models.sharing import PUBLIC_SUBJECT_ID
from bvphoenix.services import agent_access
from tests.conftest import client_as_bearer, skip_if_no_db

# Anonymous by design: static descriptions, and the OAuth endpoints a
# host calls before any person is involved.
_NO_PERSON = {
    "/ai-assistants/connector-info",
    "/ai-assistants/scope-catalog",
    "/oauth/register",
    "/oauth/authorize",
    "/oauth/token",
}


def test_every_route_that_decides_about_an_assistant_needs_a_person() -> None:
    unguarded = {
        route.path
        for module in (ai_assistants, oauth)
        for route in module.router.routes
        if isinstance(route, APIRoute)
        and require_person not in {d.call for d in route.dependant.dependencies}
    }
    assert unguarded == _NO_PERSON


@pytest.mark.asyncio
@skip_if_no_db
async def test_an_assistant_cannot_change_any_assistant(db_session, make_user):
    owner = await make_user()
    assistant = AgentAssistant(
        owner_subject_id=owner.subject_id,
        label="narrow",
        permissions=["patients:read"],
        client_id=f"bvp_agt_{uuid.uuid4().hex}",
        is_active=True,
        identifiable_data_acknowledged_at=datetime.now(UTC),
    )
    db_session.add(assistant)
    await db_session.flush()
    raw, _ = await agent_access.mint_access_token(
        db_session, assistant_id=assistant.id, ttl_seconds=600
    )
    await db_session.commit()
    base = f"/api/ai-assistants/{assistant.id}"
    async with client_as_bearer(db_session, raw) as agent:
        answers = [
            await agent.patch(base, json={"permissions": ["patients:read", "patients:write"]}),
            await agent.post(f"{base}/rotate"),
            await agent.post(f"{base}/patients", json={"patient_id": str(uuid.uuid4())}),
            await agent.get("/api/ai-assistants"),
        ]
    assert [r.status_code for r in answers] == [403] * 4
    assert answers[0].json()["type"].endswith("/assistant_route_not_open")
    await db_session.refresh(assistant)
    assert assistant.permissions == ["patients:read"]


@pytest.mark.asyncio
@skip_if_no_db
async def test_a_share_link_guest_cannot_own_an_assistant(db_session, make_user):
    owner = await make_user()
    patient = Patient(display_name="Shared", managed_by_subject_id=owner.subject_id)
    db_session.add(patient)
    await db_session.flush()
    grant = Grant(
        resource_kind="patient",
        resource_id=patient.id,
        grantor_subject_id=owner.subject_id,
        grantee_subject_id=PUBLIC_SUBJECT_ID,
        permissions=["read:metadata"],
    )
    db_session.add(grant)
    await db_session.commit()
    bearer = issue_access_token(
        subject_id=PUBLIC_SUBJECT_ID, email="shared-link", is_admin=False, grant_id=grant.id
    )
    async with client_as_bearer(db_session, bearer) as guest:
        settings = await guest.get("/api/ai-assistants")
        consent = await guest.get(f"/api/oauth/requests/{uuid.uuid4()}")
    assert [settings.status_code, consent.status_code] == [403, 403]
    assert consent.json()["type"].endswith("/account_required")
    await db_session.execute(delete(Grant).where(Grant.id == grant.id))
    await db_session.execute(delete(Patient).where(Patient.id == patient.id))
    await db_session.commit()
