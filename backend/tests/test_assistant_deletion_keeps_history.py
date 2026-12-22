"""Deleting an AI assistant retires it and keeps the history it wrote.

Deletion answered 500 in production on 2026-12-22: removing the row set
``provenance_events.agent_assistant_id`` to NULL, and
``ck_provenance_events_agent_identified`` refuses an agent's event that
names no one. Observed failing against the code that removed the row
(the DELETE raised the check violation).
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, select

from bvphoenix.db.models import AgentAssistant, AgentAssistantPatient, Patient
from bvphoenix.db.models.provenance_events import ProvenanceEvent
from bvphoenix.services import agent_access
from tests.conftest import client_as, client_as_bearer, skip_if_no_db


@pytest.mark.asyncio
@skip_if_no_db
async def test_deleting_an_assistant_that_acted_retires_it(db_session, make_user):
    owner = await make_user()
    patient = Patient(display_name="Shared", managed_by_subject_id=owner.subject_id)
    db_session.add(patient)
    secret = "assistant-secret-" + uuid.uuid4().hex
    assistant = AgentAssistant(
        owner_subject_id=owner.subject_id,
        label="Claude",
        permissions=["patients:read"],
        identifiable_data_acknowledged_at=datetime.now(UTC),
        client_id=f"bvp_agt_{uuid.uuid4().hex}",
        client_secret_hash=hashlib.sha256(secret.encode()).hexdigest(),
        client_secret_prefix=secret[:8],
        is_active=True,
    )
    db_session.add(assistant)
    await db_session.flush()
    db_session.add(
        AgentAssistantPatient(
            assistant_id=assistant.id, patient_id=patient.id, granted_by_subject_id=owner.subject_id
        )
    )
    event = ProvenanceEvent(
        target_kind="report_content",
        target_id=uuid.uuid4(),
        activity="extract",
        agent_kind="agent",
        agent_assistant_id=assistant.id,
    )
    db_session.add(event)
    token, _ = await agent_access.mint_access_token(
        db_session, assistant_id=assistant.id, ttl_seconds=3600
    )
    await db_session.commit()

    async with client_as(db_session, owner) as person:
        deleted = await person.delete(f"/api/ai-assistants/{assistant.id}")
        listed = await person.get("/api/ai-assistants")
        again = await person.get(f"/api/ai-assistants/{assistant.id}")
        rotated = await person.post(f"/api/ai-assistants/{assistant.id}/rotate")
    refused = []
    for bearer in (secret, token):
        async with client_as_bearer(db_session, bearer) as agent:
            refused.append((await agent.get("/api/me/scopes")).status_code)

    await db_session.refresh(event)
    await db_session.refresh(assistant)
    shared = (
        await db_session.execute(
            select(AgentAssistantPatient).where(AgentAssistantPatient.assistant_id == assistant.id)
        )
    ).all()
    await db_session.execute(delete(ProvenanceEvent).where(ProvenanceEvent.id == event.id))
    await db_session.commit()

    assert deleted.status_code == 204, deleted.text
    assert assistant.id not in {a["id"] for a in listed.json()}
    assert again.status_code == 404
    assert rotated.status_code == 404
    assert refused == [401, 401]
    assert shared == []
    assert assistant.deleted_at is not None
    assert assistant.client_secret_hash is None
    assert event.agent_assistant_id == assistant.id
