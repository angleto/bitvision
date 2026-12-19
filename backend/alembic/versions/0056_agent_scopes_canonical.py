"""Rewrite assistant permissions in the one flat scope catalogue.

Assistants created before the catalogue settled still hold singular
legacy names (``patient:read``, ``consultation:write`` ...), which the
API and the MCP server translated at every check through two alias
maps, and ``documents:download`` was read as also granting
``documents:read``. This migration writes each assistant's permissions
in catalogue names, so the alias maps can go:

* ``patient:read`` -> ``patients:read``; ``patient:write`` ->
  ``patients:write``; ``patient:images`` -> ``imaging:read``;
  ``patient:identify`` -> ``patients:identify``;
* ``consultation:read`` -> ``events:read`` + ``reports:read``;
  ``consultation:write`` -> ``events:write`` + ``reports:write``;
* ``documents:download`` stays, and ``documents:read`` is added beside
  it, because that is what holding it meant until now;
* ``consultations:finalize`` and ``patient:full`` are dropped: no check
  anywhere names them, so they granted nothing.

Each rewrite gives the assistant exactly what the alias maps resolved
its permissions to, no more and no less. Until the code that stops
reading legacy names is rolled out, the older code accepts catalogue
names too, with one exception: its proposal reads ask for
``consultation:read`` by that name, so a rewritten assistant gets 403
there until the rollout ends. It loses a read for minutes and gains
nothing.

The downgrade does nothing. Which names were legacy is not recoverable,
and the older code reads catalogue names, so nothing needs restoring.

Revision ID: 0056_agent_scopes_canonical
Revises: 0055_drop_deidentify_on_use
"""

from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op

revision = "0056_agent_scopes_canonical"
down_revision = "0055_drop_deidentify_on_use"
branch_labels = None
depends_on = None

# Pairs rather than a dict literal, so a repeated key cannot hide.
_REWRITE: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("patient:read", ("patients:read",)),
    ("patient:write", ("patients:write",)),
    ("patient:images", ("imaging:read",)),
    ("patient:identify", ("patients:identify",)),
    ("consultation:read", ("events:read", "reports:read")),
    ("consultation:write", ("events:write", "reports:write")),
    ("documents:download", ("documents:download", "documents:read")),
    ("consultations:finalize", ()),
    ("patient:full", ()),
)


def canonical_permissions(held: list[str]) -> list[str]:
    """The catalogue names ``held`` resolves to, sorted and unique."""
    rewrite = dict(_REWRITE)
    out: set[str] = set()
    for name in held:
        out.update(rewrite.get(name, (name,)))
    return sorted(out)


def upgrade() -> None:
    conn = op.get_bind()
    rows = conn.execute(sa.text("SELECT id, permissions FROM agent_assistants")).all()
    for assistant_id, permissions in rows:
        held = list(permissions or [])
        rewritten = canonical_permissions(held)
        if rewritten != sorted(set(held)):
            conn.execute(
                sa.text(
                    "UPDATE agent_assistants SET permissions = CAST(:p AS jsonb) WHERE id = :id"
                ),
                {"p": json.dumps(rewritten), "id": assistant_id},
            )


def downgrade() -> None:
    pass
