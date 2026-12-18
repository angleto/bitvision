"""``revoked_at`` enforcement on every way an assistant authenticates.

A leaked credential must be retirable independently of the
``is_active`` pause flag: ``POST /api/ai-assistants/{id}/revoke`` makes
the assistant's secret and its access tokens inert at once, even if a
later PATCH flips ``is_active`` back on.

The invariant is checked by behaviour, through the real auth chain. It
was checked before by searching the resolver's source for the filter
text, which broke on a refactor that kept the rule and would have
passed one that kept the text and lost the rule. Observed failing with
the ``revoked_at`` check removed from ``auth.deps._enter_as_assistant``.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import inspect as sa_inspect

from bvphoenix.db.models import AgentAssistant
from bvphoenix.services import agent_access
from tests.conftest import client_as_bearer, skip_if_no_db


@pytest.mark.asyncio
@skip_if_no_db
async def test_a_revoked_assistant_is_refused_through_every_door(db_session, make_user):
    owner = await make_user()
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
    token, _ = await agent_access.mint_access_token(
        db_session, assistant_id=assistant.id, ttl_seconds=3600
    )
    await db_session.commit()

    for bearer in (secret, token):
        async with client_as_bearer(db_session, bearer) as agent:
            assert (await agent.get("/api/me/scopes")).status_code == 200

    assistant.revoked_at = datetime.now(UTC)
    await db_session.commit()
    assert assistant.is_active is True, "the pause flag alone would let it in"

    for bearer in (secret, token):
        async with client_as_bearer(db_session, bearer) as agent:
            assert (await agent.get("/api/me/scopes")).status_code == 401


def test_model_has_revoked_at_column() -> None:
    """Pin that the SQLAlchemy mapping declares ``revoked_at`` so the
    auth gate's filter compiles to a real column."""
    mapper = sa_inspect(AgentAssistant)
    column_names = {col.name for col in mapper.columns}
    assert "revoked_at" in column_names
    # Also pin the type: should be nullable timestamp.
    revoked_col = AgentAssistant.__table__.c.revoked_at
    assert revoked_col.nullable is True
    assert (
        "datetime" in str(revoked_col.type).lower() or "timestamp" in str(revoked_col.type).lower()
    )
