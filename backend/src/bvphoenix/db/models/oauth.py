"""The OAuth 2.1 authorization server's state: clients and authorizations.

An MCP host (Claude.ai, Claude Code, any client that follows the MCP
authorization spec) registers itself (RFC 7591) as an ``OAuthClient``.
Each time a person connects it, an ``OAuthAuthorization`` records the
request (``/authorize``), the person's decision on the consent page,
the code handed back to the client, and the access token that code was
redeemed for. The assistant the person configured on the consent page
is an ordinary ``AgentAssistant`` carrying ``oauth_client_id``; the
access token is an ordinary ``AgentToken`` of that assistant.

Retention: an authorization row is useless once its code is redeemed or
has expired, except to detect a replay of the code (RFC 6749 s4.1.2),
which only matters while the code would still be accepted. Rows past
their expiry are deleted by every new ``/authorize`` and by
``prune_expired``. A client row stays while an assistant references it;
unused registrations older than a day are pruned. Neither table holds
anything about a person except the approving subject id, which goes
with the row.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from bvphoenix.db.base import Base
from bvphoenix.db.models._common import uuid_pk


class OAuthClient(Base):
    """A public client registered through RFC 7591 dynamic registration.

    Public means it holds no secret: PKCE binds each code to the client
    that asked for it. ``redirect_uris`` are compared exactly at
    ``/authorize``.
    """

    __tablename__ = "oauth_clients"

    client_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    client_name: Mapped[str] = mapped_column(String(255), nullable=False)
    redirect_uris: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (Index("ix_oauth_clients_created_at", "created_at"),)


class OAuthAuthorization(Base):
    """One connection attempt, from ``/authorize`` to ``/token``.

    ``id`` is what the consent page carries in its URL. ``code_hash`` is
    set when the person approves, ``consumed_at`` and ``token_id`` when
    the client redeems the code. A second redemption of the same code
    finds ``consumed_at`` set and revokes ``token_id``.
    """

    __tablename__ = "oauth_authorizations"

    id: Mapped[uuid.UUID] = uuid_pk()
    client_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("oauth_clients.client_id", ondelete="CASCADE"), nullable=False
    )
    redirect_uri: Mapped[str] = mapped_column(Text, nullable=False)
    # The client's opaque ``state``, echoed back on the redirect.
    state: Mapped[str | None] = mapped_column(Text)
    code_challenge: Mapped[str] = mapped_column(String(128), nullable=False)
    # RFC 8707: the resource the token will be used at.
    resource: Mapped[str] = mapped_column(Text, nullable=False)
    # What the client asked for; the consent page preselects it and the
    # person decides.
    requested_scope: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    approved_by_subject_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("subjects.id", ondelete="CASCADE")
    )
    assistant_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("agent_assistants.id", ondelete="CASCADE")
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    denied: Mapped[bool] = mapped_column(nullable=False, server_default="false")
    code_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    token_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("agent_tokens.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (Index("ix_oauth_authorizations_expires_at", "expires_at"),)


__all__ = ["OAuthAuthorization", "OAuthClient"]
