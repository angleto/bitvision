"""Access tokens of AI assistants: minting, lookup, revocation.

An access token is an opaque string ``bvp_at_<random>`` bound to one
``AgentAssistant``. Only its SHA-256 is stored (``agent_tokens``), so a
database dump yields no usable token. It carries nothing itself: what
the assistant may do is read from the assistant row on every request
(``auth.deps``), so changing its permissions, its patients, pausing it
or revoking it takes effect on the next call whatever the token's
expiry.

Tokens are issued by the OAuth token endpoint (``services.oauth_server``)
when a person has approved an MCP host on the consent page. An
assistant created by hand in the settings keeps its own secret instead
(``AgentAssistant.client_secret_hash``), which is a bearer too but is
never handed out by OAuth.

What this does not protect against: a token copied out of the host
that holds it works from anywhere until it expires or the assistant is
revoked. There is no binding to the client's key (no DPoP).
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.db.models import AgentToken

ACCESS_TOKEN_PREFIX = "bvp_at_"


def hash_token(raw: str) -> str:
    """Lowercase hex SHA-256 of a token or code, as stored."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def is_access_token(raw: str) -> bool:
    return raw.startswith(ACCESS_TOKEN_PREFIX)


async def mint_access_token(
    db: AsyncSession, *, assistant_id: uuid.UUID, ttl_seconds: int
) -> tuple[str, AgentToken]:
    """Create a token for ``assistant_id`` and return ``(raw, row)``.

    The raw value leaves the server once, in the caller's response. The
    row is added to ``db`` and flushed; the caller commits.
    """
    raw = ACCESS_TOKEN_PREFIX + secrets.token_urlsafe(32)
    row = AgentToken(
        assistant_id=assistant_id,
        token_hash=hash_token(raw),
        token_tail=raw[-8:],
        expires_at=datetime.now(UTC) + timedelta(seconds=ttl_seconds),
    )
    db.add(row)
    await db.flush()
    return raw, row


async def revoke_tokens(
    db: AsyncSession, *, assistant_id: uuid.UUID, keep: uuid.UUID | None = None
) -> None:
    """Revoke every live token of ``assistant_id`` except ``keep``."""
    stmt = (
        update(AgentToken)
        .where(AgentToken.assistant_id == assistant_id, AgentToken.revoked_at.is_(None))
        .values(revoked_at=datetime.now(UTC))
    )
    if keep is not None:
        stmt = stmt.where(AgentToken.id != keep)
    await db.execute(stmt)


async def revoke_token(db: AsyncSession, token_id: uuid.UUID) -> None:
    await db.execute(
        update(AgentToken)
        .where(AgentToken.id == token_id, AgentToken.revoked_at.is_(None))
        .values(revoked_at=datetime.now(UTC))
    )


async def live_token(db: AsyncSession, raw: str) -> AgentToken | None:
    """The token ``raw`` names if it is neither revoked nor expired."""
    row = (
        await db.execute(select(AgentToken).where(AgentToken.token_hash == hash_token(raw)))
    ).scalar_one_or_none()
    now = datetime.now(UTC)
    if row is None or row.revoked_at is not None or row.expires_at <= now:
        return None
    return row


__all__ = [
    "ACCESS_TOKEN_PREFIX",
    "hash_token",
    "is_access_token",
    "live_token",
    "mint_access_token",
    "revoke_token",
    "revoke_tokens",
]
