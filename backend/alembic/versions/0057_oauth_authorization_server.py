"""The backend becomes the OAuth authorization server for MCP hosts.

ADR 0024. Until now mcp-http ran an OAuth shim with no person in it:
``/authorize`` minted a code for any ``client_id`` with the right
prefix, and the access token it handed out was the assistant's static
secret. The authorization server now lives here:

* ``oauth_clients``: public clients registered through RFC 7591;
* ``oauth_authorizations``: one connection attempt, from ``/authorize``
  through the person's decision on the consent page to the code's
  redemption, and the token it was redeemed for (replay revokes it);
* ``agent_assistants.oauth_client_id``: the client whose connections
  configure this assistant.

``oauth_codes``, the shim's store, is dropped: a code it minted can no
longer be redeemed because the shim is gone, and codes live ten
minutes. Run this with the release that removes the shim; an older
mcp-http pod still serving would fail ``/authorize`` until it is
replaced, which a connector retries.

The downgrade recreates ``oauth_codes`` empty and drops the rest; the
tokens issued through the new server stay in ``agent_tokens`` and stop
being accepted by the older code, which does not read them.

Revision ID: 0057_oauth_authorization_server
Revises: 0056_agent_scopes_canonical
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0057_oauth_authorization_server"
down_revision = "0056_agent_scopes_canonical"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "oauth_clients",
        sa.Column("client_id", sa.String(64), primary_key=True),
        sa.Column("client_name", sa.String(255), nullable=False),
        sa.Column("redirect_uris", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_oauth_clients_created_at", "oauth_clients", ["created_at"])

    op.add_column(
        "agent_assistants",
        sa.Column(
            "oauth_client_id",
            sa.String(64),
            sa.ForeignKey("oauth_clients.client_id", ondelete="SET NULL"),
            nullable=True,
        ),
    )

    op.create_table(
        "oauth_authorizations",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "client_id",
            sa.String(64),
            sa.ForeignKey("oauth_clients.client_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("redirect_uri", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=True),
        sa.Column("code_challenge", sa.String(128), nullable=False),
        sa.Column("resource", sa.Text(), nullable=False),
        sa.Column("requested_scope", postgresql.JSONB(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "approved_by_subject_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("subjects.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column(
            "assistant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("agent_assistants.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("denied", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("code_hash", sa.String(64), nullable=True, unique=True),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "token_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("agent_tokens.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_oauth_authorizations_expires_at", "oauth_authorizations", ["expires_at"])

    op.drop_index("ix_oauth_codes_expires_at", table_name="oauth_codes")
    op.drop_table("oauth_codes")


def downgrade() -> None:
    op.create_table(
        "oauth_codes",
        sa.Column("code", sa.String(64), primary_key=True),
        sa.Column("client_id", sa.String(64), nullable=False),
        sa.Column("redirect_uri", sa.Text(), nullable=False),
        sa.Column("code_challenge", sa.String(128), nullable=False),
        sa.Column("code_challenge_method", sa.String(16), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_oauth_codes_expires_at", "oauth_codes", ["expires_at"])
    op.drop_index("ix_oauth_authorizations_expires_at", table_name="oauth_authorizations")
    op.drop_table("oauth_authorizations")
    op.drop_column("agent_assistants", "oauth_client_id")
    op.drop_index("ix_oauth_clients_created_at", table_name="oauth_clients")
    op.drop_table("oauth_clients")
