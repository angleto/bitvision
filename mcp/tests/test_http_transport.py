"""The remote MCP transport as an OAuth resource server (ADR 0024).

Hermetic: the backend is a fake behind the client's transport seam
(``conftest.mock_backend``), answering ``/api/me/scopes`` as the real
one does, so the auth gate, the cache and the error mapping run for
real. The probes that failed on the previous transport say what they
observed there.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient

from bvmcp import server_http
from bvmcp.auth import PrincipalCache, _Entry
from bvmcp.config import Settings, configuration_faults, get_settings
from bvmcp.principal import Principal, has_scope
from bvmcp.scopes import scope_for_tool
from tests.conftest import mock_backend

TOKEN = "bvp_at_" + "x" * 40
SUBJECT = "00000000-0000-0000-0000-000000000001"
ASSISTANT = "00000000-0000-0000-0000-0000000000aa"


def _me(scopes: list[str], **extra: Any) -> dict[str, Any]:
    return {
        "subject_id": SUBJECT,
        "is_admin": False,
        "is_agent": True,
        "scopes": scopes,
        "assistant_id": ASSISTANT,
        "assistant_label": "Claude",
        "patient_ids": [],
        "agent_token_id": None,
        "credential_expires_at": (datetime.now(UTC) + timedelta(days=90)).isoformat(),
        **extra,
    }


def _backend(
    me: Callable[[httpx.Request], httpx.Response],
) -> Callable[[httpx.Request], httpx.Response]:
    """A backend that answers ``/api/me/scopes`` with ``me``, the audit
    hop and the health check with success."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/me/scopes":
            return me(request)
        if request.url.path == "/api/audit/mcp":
            return httpx.Response(201, json={"status": "ok"})
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(404, json={"detail": "not faked"})

    return handler


def _known(scopes: list[str]) -> Callable[[httpx.Request], httpx.Response]:
    def me(request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization") == f"Bearer {TOKEN}":
            return httpx.Response(200, json=_me(scopes))
        return httpx.Response(401, json={"detail": "not authenticated"})

    return me


@pytest.fixture
def http_settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Settings a production HTTP deploy would carry: no stdio token,
    a public https URL, fresh rate limiters."""
    settings = get_settings()
    monkeypatch.setattr(settings, "user_token", "")
    monkeypatch.setattr(settings, "agent_token", None)
    monkeypatch.setattr(settings, "public_url", "https://bitvision.example/mcp")
    monkeypatch.setattr(settings, "authorization_server", "https://bitvision.example")
    monkeypatch.setattr(server_http, "_limiters", None)
    return settings


@pytest.fixture
def client(http_settings: Settings) -> Iterator[TestClient]:
    with TestClient(server_http.build_app()) as c:
        yield c


_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}
_MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


# ---------- discovery ----------


@pytest.mark.parametrize(
    "path", ["/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"]
)
def test_protected_resource_metadata_names_the_authorization_server(
    client: TestClient, path: str
) -> None:
    resp = client.get(path)
    assert resp.status_code == 200
    meta = resp.json()
    assert meta["resource"] == "https://bitvision.example/mcp"
    assert meta["authorization_servers"] == ["https://bitvision.example"]
    assert meta["scopes_supported"], "an empty list makes claude.ai give up"


def test_no_authorization_server_is_served_here(client: TestClient) -> None:
    """The authorization server is the backend's; this process issues
    nothing."""
    for path in ("/.well-known/oauth-authorization-server", "/mcp/authorize", "/mcp/token"):
        assert client.get(path).status_code in {404, 405}


# ---------- the 401 a host discovers OAuth from ----------


def test_no_bearer_points_at_the_metadata(client: TestClient) -> None:
    """On the previous transport the header was ``Bearer realm="mcp",
    error="invalid_token"``, with no ``resource_metadata``."""
    resp = client.post("/mcp", json=_INITIALIZE, headers=_MCP_HEADERS)
    assert resp.status_code == 401
    challenge = resp.headers["www-authenticate"]
    assert challenge == (
        'Bearer resource_metadata="'
        'https://bitvision.example/.well-known/oauth-protected-resource/mcp"'
    )


def test_an_unknown_bearer_is_invalid_token(client: TestClient) -> None:
    with mock_backend(_backend(_known(["patients:read"]))):
        resp = client.post(
            "/mcp", json=_INITIALIZE, headers={**_MCP_HEADERS, "Authorization": "Bearer nope"}
        )
    assert resp.status_code == 401
    assert 'error="invalid_token"' in resp.headers["www-authenticate"]
    assert "resource_metadata=" in resp.headers["www-authenticate"]


def test_a_persons_session_token_is_not_an_assistant(client: TestClient) -> None:
    def me(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={**_me([]), "is_agent": False, "scopes": []})

    with mock_backend(_backend(me)):
        resp = client.post(
            "/mcp", json=_INITIALIZE, headers={**_MCP_HEADERS, "Authorization": f"Bearer {TOKEN}"}
        )
    assert resp.status_code == 401
    assert 'error="invalid_token"' in resp.headers["www-authenticate"]


def test_a_backend_outage_is_503_not_401(client: TestClient) -> None:
    """A 401 here would send the host through OAuth again for an outage."""

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with mock_backend(_backend(down)):
        resp = client.post(
            "/mcp", json=_INITIALIZE, headers={**_MCP_HEADERS, "Authorization": f"Bearer {TOKEN}"}
        )
    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "5"
    assert "www-authenticate" not in resp.headers


_CONFIRMATION_PROBLEM = {
    "type": "https://bitvision.example/errors/assistant_confirmation_required",
    "title": "Forbidden",
    "status": 403,
    "detail": "the owner of this assistant must confirm, in the AI assistant settings, "
    "that it receives identifying patient data",
}


def test_a_refused_assistant_is_told_why(client: TestClient) -> None:
    with mock_backend(_backend(lambda _r: httpx.Response(403, json=_CONFIRMATION_PROBLEM))):
        resp = client.post(
            "/mcp", json=_INITIALIZE, headers={**_MCP_HEADERS, "Authorization": f"Bearer {TOKEN}"}
        )
    assert resp.status_code == 403
    assert resp.json()["type"].endswith("/assistant_confirmation_required")
    assert "www-authenticate" not in resp.headers, "re-running OAuth would not change it"


def test_an_upstream_slug_is_not_echoed_raw(client: TestClient) -> None:
    hostile = {**_CONFIRMATION_PROBLEM, "type": 'x/"},"injected":"yes'}
    with mock_backend(_backend(lambda _r: httpx.Response(403, json=hostile))):
        resp = client.post(
            "/mcp", json=_INITIALIZE, headers={**_MCP_HEADERS, "Authorization": f"Bearer {TOKEN}"}
        )
    assert resp.status_code == 403
    assert resp.json()["type"].endswith("/forbidden")
    assert "injected" not in resp.json()


# ---------- the transport ----------


@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_only_post_is_served(client: TestClient, method: str) -> None:
    """A GET opened an idle stream a proxy cuts, and the host reconnects
    in a loop."""
    resp = client.request(method, "/mcp", headers={"Authorization": f"Bearer {TOKEN}"})
    assert resp.status_code == 405
    assert resp.headers["allow"] == "POST"


@pytest.mark.parametrize("path", ["/mcp", "/mcp/"])
def test_initialize_and_list_answer_json_on_either_path(client: TestClient, path: str) -> None:
    """Both paths serve, neither redirects; the answer is JSON, not SSE."""
    with mock_backend(_backend(_known(["documents:read"]))) as seen:
        headers = {**_MCP_HEADERS, "Authorization": f"Bearer {TOKEN}"}
        init = client.post(path, json=_INITIALIZE, headers=headers, follow_redirects=False)
        listed = client.post(
            path,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            headers={**headers, "mcp-protocol-version": "2025-06-18"},
            follow_redirects=False,
        )
    assert init.status_code == 200, init.text
    assert init.headers["content-type"].startswith("application/json")
    assert init.json()["result"]["serverInfo"]["name"] == "bitvision-phoenix-http"
    assert listed.status_code == 200, listed.text
    names = {t["name"] for t in listed.json()["result"]["tools"]}
    assert "list_patient_documents" in names
    assert "update_patient" not in names
    lookups = [r for r in seen.requests if r.url.path == "/api/me/scopes"]
    assert len(lookups) == 1, "the second request is served from the principal cache"


def test_readiness_follows_the_backend_and_liveness_does_not(client: TestClient) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with mock_backend(down):
        assert client.get("/healthz").status_code == 200
        assert client.get("/readyz").status_code == 503
    with mock_backend(_backend(_known([]))):
        assert client.get("/readyz").status_code == 200


def test_rate_limit_per_token(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        server_http,
        "_limiters",
        (
            server_http._SlidingWindowLimiter(max_hits=100, window_seconds=10),
            server_http._SlidingWindowLimiter(max_hits=1, window_seconds=10),
        ),
    )
    headers = {**_MCP_HEADERS, "Authorization": f"Bearer {TOKEN}"}
    with mock_backend(_backend(_known(["documents:read"]))):
        first = client.post("/mcp", json=_INITIALIZE, headers=headers)
        second = client.post("/mcp", json=_INITIALIZE, headers=headers)
    assert first.status_code == 200
    assert second.status_code == 429


def test_rate_limit_per_ip(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        server_http,
        "_limiters",
        (
            server_http._SlidingWindowLimiter(max_hits=1, window_seconds=10),
            server_http._SlidingWindowLimiter(max_hits=100, window_seconds=10),
        ),
    )
    headers = {**_MCP_HEADERS, "Authorization": f"Bearer {TOKEN}"}
    with mock_backend(_backend(_known(["documents:read"]))):
        client.post("/mcp", json=_INITIALIZE, headers=headers)
        second = client.post("/mcp", json=_INITIALIZE, headers=headers)
    assert second.status_code == 429


# ---------- principal cache ----------


def test_the_principal_cache_is_bounded() -> None:
    cache = PrincipalCache(max_entries=2)
    for key in ("a", "b", "c"):
        cache.put(key, _Entry(None, expires_at=1e12))
    assert len(cache) == 2
    assert cache.get("a", now=0) is None, "the least recently used is evicted"
    assert cache.get("c", now=0) is not None


def test_a_cached_principal_does_not_outlive_its_credential(client: TestClient) -> None:
    def me(_request: httpx.Request) -> httpx.Response:
        soon = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        return httpx.Response(200, json=_me(["documents:read"], credential_expires_at=soon))

    headers = {**_MCP_HEADERS, "Authorization": f"Bearer {TOKEN}"}
    with mock_backend(_backend(me)) as seen:
        client.post("/mcp", json=_INITIALIZE, headers=headers)
        client.post("/mcp", json=_INITIALIZE, headers=headers)
    assert len([r for r in seen.requests if r.url.path == "/api/me/scopes"]) == 2


# ---------- tool visibility ----------


def _principal(scopes: set[str]) -> Principal:
    return Principal(
        subject_id=SUBJECT,
        assistant_id=ASSISTANT,
        assistant_label="Claude",
        scope=frozenset(scopes),
        patient_ids=frozenset(),
        bearer=TOKEN,
    )


def test_list_tools_filtered_by_scope() -> None:
    principal = _principal({"documents:read"})
    names = {t.name for t in server_http._tools_for_principal(server_http.ALL_TOOLS, principal)}
    assert 0 < len(names) < len(server_http.ALL_TOOLS)
    assert "list_patient_documents" in names
    assert "update_patient" not in names
    for n in names:
        required = scope_for_tool(n)
        assert required is not None and has_scope(principal, required)


def test_list_tools_no_principal_falls_back_to_all() -> None:
    tools = server_http._tools_for_principal(server_http.ALL_TOOLS, None)
    assert len(tools) == len(server_http.ALL_TOOLS)


# ---------- configuration ----------


def test_an_unsafe_configuration_reports_every_fault() -> None:
    settings = Settings(
        public_url="http://bitvision.example/mcp",
        authorization_server="https://bitvision.example",
        trusted_proxies="*",
        user_token="leftover",
    )
    faults = configuration_faults(settings)
    assert len(faults) == 3, faults
    assert any("BVP_MCP_PUBLIC_URL" in f for f in faults)
    assert any("TRUSTED_PROXIES" in f for f in faults)
    assert any("USER_TOKEN" in f for f in faults)


def test_main_refuses_to_start_on_an_unsafe_configuration(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "trusted_proxies", "*")
    started: list[dict[str, Any]] = []
    monkeypatch.setattr(server_http.uvicorn, "run", lambda *a, **k: started.append(k))
    with pytest.raises(SystemExit) as exit_info:
        server_http.main()
    assert exit_info.value.code == 2
    assert started == []
    assert "TRUSTED_PROXIES" in capsys.readouterr().err


def test_main_trusts_forwarded_headers_from_the_configured_proxies_only(
    http_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The previous transport passed ``forwarded_allow_ips="*"``: any
    client chose its own address."""
    monkeypatch.setattr(http_settings, "trusted_proxies", "100.64.0.0/15")
    started: list[dict[str, Any]] = []
    monkeypatch.setattr(server_http.uvicorn, "run", lambda *a, **k: started.append(k))
    server_http.main()
    assert started[0]["forwarded_allow_ips"] == "100.64.0.0/15"
    assert started[0]["proxy_headers"] is True


def test_problem_bodies_are_json(client: TestClient) -> None:
    resp = client.post("/mcp", json=_INITIALIZE, headers=_MCP_HEADERS)
    assert json.loads(resp.content)["status"] == 401
