"""``/api/me/...`` — caller introspection.

Tools and the GUI use these endpoints to gate UI affordances and to
let agents decide whether to attempt a write or downgrade to a read.
The handlers never expose internal state (DB ids that are not safe
to disclose, bucket names, etc.); they return only what the caller
already conceptually owns about themselves.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.auth.deps import require_user
from bvphoenix.db.models import AgentAssistant, AgentToken, User
from bvphoenix.db.session import get_db

router = APIRouter(tags=["me"])


class MyScopesOut(BaseModel):
    """Who the caller is and what it may do.

    For a person, ``scopes`` is empty: a person's reach is decided by
    their role and their grants, not by scopes. For an assistant it is
    the permission list on its row, read on this request (``auth.deps``),
    and the remaining fields say which assistant and which patients.
    The MCP server reads this, with the caller's own bearer, to learn
    the principal it serves.
    """

    subject_id: uuid.UUID
    is_admin: bool
    is_agent: bool = False
    scopes: list[str] = Field(default_factory=list)
    assistant_id: uuid.UUID | None = None
    assistant_label: str | None = None
    # ``None`` means the assistant may reach no patient but those it
    # creates; it is never "all patients".
    patient_ids: list[uuid.UUID] | None = None
    agent_token_id: uuid.UUID | None = None
    # When the presented credential stops working; ``None`` for a
    # person's session and for an assistant's own secret.
    credential_expires_at: datetime | None = None


@router.get("/me/scopes", response_model=MyScopesOut)
async def get_my_scopes(
    user: Annotated[User, Depends(require_user)],
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> MyScopesOut:
    state: Any = request.state
    if not getattr(state, "is_agent", False):
        return MyScopesOut(subject_id=user.subject_id, is_admin=bool(user.is_admin))

    assistant_id: uuid.UUID | None = getattr(state, "agent_assistant_id", None)
    assistant = await db.get(AgentAssistant, assistant_id) if assistant_id else None
    token: AgentToken | None = getattr(state, "agent_token", None)
    return MyScopesOut(
        subject_id=user.subject_id,
        is_admin=bool(user.is_admin),
        is_agent=True,
        scopes=sorted(set(getattr(state, "agent_scope", None) or [])),
        assistant_id=assistant_id,
        assistant_label=assistant.label if assistant is not None else None,
        patient_ids=sorted(getattr(state, "agent_patient_ids", None) or set(), key=str),
        agent_token_id=token.id if token is not None else None,
        credential_expires_at=token.expires_at if token is not None else None,
    )


__all__ = ["router"]
