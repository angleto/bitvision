"""End to end: an MCP host connects through OAuth, as Claude does (ADR 0024).

The real backend (on Postgres) and the real mcp-http run in uvicorn on
loopback ports. The host is the MCP SDK's own ``OAuthClientProvider``,
which does everything a host does: it meets the 401, follows
``resource_metadata`` to the authorization server, registers, sends the
person to ``/authorize``, redeems the code and retries with the token.
The person is played by a logged-in user who approves through the
consent API inside the redirect handler. Nothing is stubbed.

Needs a migrated Postgres at ``BVP_DATABASE_URL``. Skipped without one,
except where ``BVP_REQUIRE_DB=1`` (CI), where its absence fails.
"""

from __future__ import annotations

import asyncio
import os
import socket
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import uvicorn

DATABASE_URL = os.environ.get(
    "BVP_DATABASE_URL", "postgresql+asyncpg://bvphoenix:bvphoenix@localhost:5432/bvphoenix"
)
REQUIRE_DB = os.environ.get("BVP_REQUIRE_DB") == "1"


def _db_reachable() -> bool:
    parts = urlsplit(DATABASE_URL.replace("+asyncpg", ""))
    try:
        with socket.create_connection((parts.hostname or "localhost", parts.port or 5432), 0.5):
            return True
    except OSError:
        return False


pytestmark = pytest.mark.skipif(
    not REQUIRE_DB and not _db_reachable(), reason="no Postgres at BVP_DATABASE_URL"
)


def test_the_db_gate_is_armed_in_ci() -> None:
    """In CI this file must run, not skip: a skipped e2e is a green job
    that verified nothing."""
    if os.environ.get("CI"):
        assert REQUIRE_DB, "set BVP_REQUIRE_DB=1 in the job that runs this file"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Server:
    """A uvicorn server on its own thread and event loop."""

    def __init__(self, app, port: int, *, lifespan: Literal["on", "off"]) -> None:
        self.server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan=lifespan)
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> _Server:
        self.thread.start()
        deadline = time.monotonic() + 15
        while not self.server.started:
            if time.monotonic() > deadline or not self.thread.is_alive():
                raise RuntimeError("server did not start")
            time.sleep(0.05)
        return self

    def __exit__(self, *_exc) -> None:
        self.server.should_exit = True
        self.thread.join(10)


@dataclass
class _Stack:
    backend_url: str
    mcp_url: str
    person_bearer: str
    subject_id: uuid.UUID


@pytest.fixture
def stack(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Stack]:
    backend_port, mcp_port = _free_port(), _free_port()
    backend_url = f"http://127.0.0.1:{backend_port}"
    mcp_url = f"http://127.0.0.1:{mcp_port}/mcp"

    # The backend's settings, read once when its app is imported.
    monkeypatch.setenv("BVP_DATABASE_URL", DATABASE_URL)
    monkeypatch.setenv("BVP_OAUTH_ISSUER", backend_url)
    monkeypatch.setenv("BVP_MCP_PUBLIC_URL", mcp_url)
    from bvphoenix.config import get_settings as backend_settings

    backend_settings.cache_clear()
    from bvphoenix.auth.tokens import issue_access_token
    from bvphoenix.db import session as db_session_module
    from bvphoenix.db.engine import make_async_engine
    from bvphoenix.db.models import Subject, User
    from bvphoenix.db.session import SessionFactory
    from bvphoenix.main import app as backend_app
    from sqlalchemy.pool import NullPool

    # No pool: the person is created on one event loop and the backend
    # serves on another, and a pooled connection carries the loop it was
    # opened on. Each checkout opening its own connection is also what
    # production does per loop.
    engine = make_async_engine(backend_settings().database_url, poolclass=NullPool)
    monkeypatch.setattr(db_session_module, "engine", engine)
    SessionFactory.configure(bind=engine)

    # mcp-http's settings: the real backend, over the network.
    from bvmcp import server_http
    from bvmcp.config import get_settings as mcp_settings
    from bvmcp.tools import client

    settings = mcp_settings()
    monkeypatch.setattr(settings, "backend_base_url", backend_url)
    monkeypatch.setattr(settings, "public_url", mcp_url)
    monkeypatch.setattr(settings, "authorization_server", backend_url)
    monkeypatch.setattr(settings, "user_token", "")
    monkeypatch.setattr(settings, "agent_token", None)
    monkeypatch.setattr(server_http, "_limiters", None)
    client.use_transport(None)

    subject_id = uuid.uuid4()
    email = f"e2e-{subject_id}@example.com"

    async def _person() -> None:
        async with SessionFactory() as db:
            db.add(Subject(id=subject_id, kind="user", display_name=email))
            await db.flush()
            db.add(User(subject_id=subject_id, email=email, password_hash=None, is_admin=False))
            await db.commit()

    async def _cleanup() -> None:
        from bvphoenix.db.models import AgentAssistant, OAuthClient
        from sqlalchemy import delete, select

        async with SessionFactory() as db:
            clients = (
                await db.execute(
                    select(AgentAssistant.oauth_client_id).where(
                        AgentAssistant.owner_subject_id == subject_id
                    )
                )
            ).scalars()
            ids = [c for c in clients if c]
            await db.execute(delete(Subject).where(Subject.id == subject_id))
            if ids:
                await db.execute(delete(OAuthClient).where(OAuthClient.client_id.in_(ids)))
            await db.commit()

    asyncio.run(_person())
    try:
        with (
            _Server(backend_app, backend_port, lifespan="off"),
            _Server(server_http.build_app(), mcp_port, lifespan="on"),
        ):
            yield _Stack(
                backend_url=backend_url,
                mcp_url=mcp_url,
                person_bearer=issue_access_token(
                    subject_id=subject_id, email=email, is_admin=False
                ),
                subject_id=subject_id,
            )
    finally:
        asyncio.run(_cleanup())
        backend_settings.cache_clear()


class _Memory:
    """Token storage a host keeps between connections."""

    def __init__(self) -> None:
        self.tokens = None
        self.client_info = None

    async def get_tokens(self):
        return self.tokens

    async def set_tokens(self, tokens) -> None:
        self.tokens = tokens

    async def get_client_info(self):
        return self.client_info

    async def set_client_info(self, client_info) -> None:
        self.client_info = client_info


async def test_a_host_connects_through_consent_and_calls_a_tool(stack: _Stack) -> None:
    from mcp import ClientSession
    from mcp.client.auth import OAuthClientProvider
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared.auth import OAuthClientMetadata
    from mcp.types import TextContent
    from pydantic import AnyUrl

    callback: dict[str, str | None] = {}
    seen_consent: list[str] = []

    async def person_approves(authorization_url: str) -> None:
        """What the person's browser and the consent page do."""
        async with httpx.AsyncClient() as browser:
            sent = await browser.get(authorization_url)
            assert sent.status_code == 302, sent.text
            request_id = parse_qs(urlsplit(sent.headers["location"]).query)["request"][0]
            person = {"Authorization": f"Bearer {stack.person_bearer}"}
            shown = await browser.get(
                f"{stack.backend_url}/api/oauth/requests/{request_id}", headers=person
            )
            assert shown.status_code == 200, shown.text
            seen_consent.append(shown.json()["client_name"])
            approved = await browser.post(
                f"{stack.backend_url}/api/oauth/requests/{request_id}/approve",
                headers=person,
                json={
                    "label": "Claude e2e",
                    "scopes": ["patients:read", "imaging:read"],
                    "patient_ids": [],
                    "acknowledges_identifiable_data": True,
                },
            )
            assert approved.status_code == 200, approved.text
        back = parse_qs(urlsplit(approved.json()["redirect_to"]).query)
        callback["code"] = back["code"][0]
        callback["state"] = back.get("state", [None])[0]

    async def host_receives_callback() -> tuple[str, str | None]:
        return callback["code"] or "", callback["state"]

    provider = OAuthClientProvider(
        server_url=stack.mcp_url,
        client_metadata=OAuthClientMetadata(
            client_name="e2e host",
            redirect_uris=[AnyUrl("http://127.0.0.1:33418/callback")],
            grant_types=["authorization_code"],
            response_types=["code"],
        ),
        storage=_Memory(),
        redirect_handler=person_approves,
        callback_handler=host_receives_callback,
    )

    async with (
        httpx.AsyncClient(auth=provider, follow_redirects=False) as http,
        streamable_http_client(stack.mcp_url, http_client=http) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        listed = await session.list_tools()
        names = {t.name for t in listed.tools}
        result = await session.call_tool("get_my_scopes", {})

    assert seen_consent == ["e2e host"], "the person saw the host's name"
    assert "get_my_scopes" in names
    assert "update_patient" not in names, "patients:write was not granted"
    content = result.content[0]
    assert isinstance(content, TextContent)
    body = content.text
    assert '"assistant_label": "Claude e2e"' in body, body
    assert '"is_agent": true' in body, body
