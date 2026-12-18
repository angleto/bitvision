"""Remote MCP over Streamable HTTP: an OAuth resource server (ADR 0024).

Hosts the tool registry of :mod:`bvmcp.server` (the stdio transport) on
``POST /mcp``. Every request carries a bearer: an access token issued by
the backend's authorization server after a person approved the host on
the consent page, or an assistant's own secret. :mod:`bvmcp.auth`
resolves it through the backend; the backend enforces permissions again
on every tool call, so this process decides nothing about data access.

Endpoints
---------
* ``POST /mcp`` (and ``/mcp/``, the same, not a redirect): the MCP
  transport, stateless, answering JSON. ``GET`` and ``DELETE`` answer
  405: there is no server-initiated stream and no session to end, and a
  host that opens an idle GET stream reconnects in a loop when the
  proxy cuts it (measured on Mycelium: 2578 reconnects in a day).
* ``/.well-known/oauth-protected-resource[/<path>]``: RFC 9728
  metadata naming the authorization server. A 401 points at it in
  ``WWW-Authenticate``, which is how a host discovers where to log in.
* ``/healthz`` (liveness: the process answers) and ``/readyz``
  (readiness: the backend answers too).

Why a process of its own rather than a route of the backend: the MCP
SDK and its transport have their own release cadence and failure
modes (an SDK major crash-looped this pod on import, v4.4.116), and
here they take down only the assistants' surface, not the clinical
application. The cost is a hop per tool call and per uncached bearer,
over a pooled connection inside the cluster.

Run with ``python -m bvmcp.server_http`` (the image's command).
"""

from __future__ import annotations

import contextlib
import json
import logging
import sys
import time
from collections import defaultdict
from collections.abc import AsyncGenerator
from urllib.parse import urlsplit

import httpx
import uvicorn
from mcp.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.types import ImageContent, TextContent, Tool
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from bvmcp import __version__
from bvmcp._tool_registry import TOOL_MODULES
from bvmcp.auth import AuthError, Refusal, resolve_principal
from bvmcp.config import configuration_faults, get_settings
from bvmcp.feature_flags import get_feature_flags, is_tool_available
from bvmcp.principal import Principal, acting_as, current_principal, has_scope
from bvmcp.scopes import TOOL_SCOPE, scope_for_tool
from bvmcp.tools.client import backend, close_backend, format_http_error

_log = logging.getLogger("bvmcp.server_http")

# ---- MCP server (same registry as the stdio variant) -----------------------

ALL_TOOLS: list[Tool] = [tool for mod in TOOL_MODULES for tool in mod.TOOLS]

_HANDLERS: dict[str, object] = {}
for _mod in TOOL_MODULES:
    for _tool in _mod.TOOLS:
        _HANDLERS[_tool.name] = _mod.handle


server: Server = Server("bitvision-phoenix-http")


def _tools_for_principal(available: list[Tool], principal: Principal | None) -> list[Tool]:
    """The tools ``principal`` can invoke, out of ``available``.

    Listing only those keeps list_tools and call_tool in lockstep (no
    tool shown and then refused) and shrinks the schema payload for a
    narrowly scoped assistant. A tool with no scope entry is refused by
    call_tool, so it is omitted here too. ``None`` (no authenticated
    context) returns the input unchanged: call_tool still enforces.
    """
    if principal is None:
        return available
    return [
        t
        for t in available
        if (required := scope_for_tool(t.name)) is not None and has_scope(principal, required)
    ]


@server.list_tools()
async def _list_tools() -> list[Tool]:
    flags = await get_feature_flags()
    available = [t for t in ALL_TOOLS if is_tool_available(t.name, flags)]
    return _tools_for_principal(available, current_principal())


@server.call_tool()
async def _call_tool(name: str, arguments: dict | None) -> list[TextContent | ImageContent]:
    flags = await get_feature_flags()
    if not is_tool_available(name, flags):
        return [
            TextContent(
                type="text",
                text=(
                    f"Error: tool '{name}' is currently disabled — "
                    "the backend reports this feature is not configured. "
                    "BYO mode advice: classify in your own LLM and use "
                    "create_care_phase + assign_event_to_phase directly."
                ),
            )
        ]
    handler = _HANDLERS.get(name)
    if handler is None:
        return [TextContent(type="text", text=f"Error: unknown tool '{name}'")]

    # Fail-closed: a tool with no scope entry cannot be invoked whatever
    # the bearer holds. Every tool registers in ``bvmcp.scopes``.
    required = scope_for_tool(name)
    if required is None:
        return [
            TextContent(
                type="text",
                text=f"Error: tool '{name}' has no scope catalog entry; "
                f"refusing invocation (server-side fail-closed).",
            )
        ]
    principal = current_principal()
    if principal is None:
        return [
            TextContent(
                type="text",
                text="Error: tool invocation outside an authenticated HTTP context",
            )
        ]
    if not has_scope(principal, required):
        return [
            TextContent(
                type="text",
                text=f"Error: missing required scope '{required}' "
                f"for tool '{name}'. Granted: {sorted(principal.scope)}.",
            )
        ]

    try:
        result = await handler(name, arguments or {})  # type: ignore[operator]
    except httpx.HTTPStatusError as exc:
        # The backend's structured detail (Pydantic loc/msg/type, RFC
        # 7807 problem, ``required_scope``) reaches the agent intact.
        return [TextContent(type="text", text=format_http_error(exc))]
    except Exception as exc:  # pragma: no cover - tool-level error fence
        return [TextContent(type="text", text=f"Error: {exc}")]
    if isinstance(result, str):
        return [TextContent(type="text", text=result)]
    return list(result)


# ---- Rate limit ------------------------------------------------------------


class _SlidingWindowLimiter:
    """In-process sliding-window counter, keyed by an opaque string.

    Process-local: with N replicas a client spreading load round-robin
    gets N times the budget.
    """

    def __init__(self, *, max_hits: int, window_seconds: float) -> None:
        self._max = max_hits
        self._window = window_seconds
        self._buckets: dict[str, list[float]] = defaultdict(list)

    def check(self, key: str, now: float | None = None) -> bool:
        now = now or time.monotonic()
        floor = now - self._window
        bucket = self._buckets[key]
        bucket[:] = [ts for ts in bucket if ts > floor]
        if len(bucket) >= self._max:
            return False
        bucket.append(now)
        return True


_limiters: tuple[_SlidingWindowLimiter, _SlidingWindowLimiter] | None = None


def _rate_limiters() -> tuple[_SlidingWindowLimiter, _SlidingWindowLimiter]:
    """``(per_ip, per_token)``, built from the settings on first use."""
    global _limiters
    if _limiters is None:
        s = get_settings()
        _limiters = (
            _SlidingWindowLimiter(
                max_hits=s.rate_limit_per_ip, window_seconds=s.rate_limit_window_seconds
            ),
            _SlidingWindowLimiter(
                max_hits=s.rate_limit_per_token, window_seconds=s.rate_limit_window_seconds
            ),
        )
    return _limiters


def _client_ip(scope: Scope) -> str:
    """The client's address. uvicorn rewrites ``scope["client"]`` from
    X-Forwarded-For only when the peer is in ``trusted_proxies``, reading
    from the right, so a header a client writes cannot choose it."""
    client = scope.get("client")
    return str(client[0]) if client else "unknown"


def _bearer_token(scope: Scope) -> str | None:
    for name, value in scope.get("headers", []):
        if name == b"authorization":
            decoded = value.decode("latin-1", errors="replace")
            if decoded.lower().startswith("bearer "):
                return decoded[7:].strip() or None
    return None


# ---- OAuth resource-server metadata ----------------------------------------


def _resource() -> str:
    return get_settings().public_url.rstrip("/")


def protected_resource_metadata_url() -> str:
    """Where RFC 9728 puts this resource's metadata: the well-known path
    inserted between the origin and the resource's path."""
    parts = urlsplit(_resource())
    return f"{parts.scheme}://{parts.netloc}/.well-known/oauth-protected-resource{parts.path}"


async def _protected_resource_metadata(_request: Request) -> JSONResponse:
    settings = get_settings()
    return JSONResponse(
        {
            "resource": _resource(),
            "authorization_servers": [settings.authorization_server.rstrip("/")],
            "scopes_supported": sorted(set(TOOL_SCOPE.values())),
            "bearer_methods_supported": ["header"],
            "resource_name": "Bitvision",
        }
    )


# ---- responses written before the MCP transport ----------------------------


async def _send_problem(
    send: Send,
    status: int,
    slug: str,
    detail: str,
    *,
    headers: list[tuple[bytes, bytes]] | None = None,
) -> None:
    body = json.dumps(
        {
            "type": f"https://bitvision.example/errors/{slug}",
            "title": {401: "Authentication required", 403: "Forbidden"}.get(status, slug),
            "status": status,
            "detail": detail,
        }
    ).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/problem+json"),
                (b"content-length", str(len(body)).encode()),
                *(headers or []),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


async def _send_auth_error(send: Send, exc: AuthError) -> None:
    if exc.refusal is Refusal.UNAVAILABLE:
        await _send_problem(
            send, 503, "backend_unavailable", exc.detail, headers=[(b"retry-after", b"5")]
        )
        return
    if exc.refusal is Refusal.FORBIDDEN:
        # No ``invalid_token``: the token is valid, and a client told
        # otherwise would run the OAuth flow again and land here again.
        await _send_problem(send, 403, exc.slug or "forbidden", exc.detail)
        return
    # RFC 9728 s5.1: the challenge names the metadata, which names the
    # authorization server. ``invalid_token`` only when one was presented
    # (RFC 6750 s3.1).
    challenge = f'Bearer resource_metadata="{protected_resource_metadata_url()}"'
    if exc.refusal is Refusal.INVALID:
        challenge += ', error="invalid_token"'
    await _send_problem(
        send,
        401,
        "unauthorized",
        exc.detail,
        headers=[(b"www-authenticate", challenge.encode())],
    )


# ---- the MCP endpoint ------------------------------------------------------


class _McpEndpoint:
    """``/mcp``: authenticate, rate-limit, then hand to the transport."""

    def __init__(self, transport: StreamableHTTPSessionManager) -> None:
        self._transport = transport

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._transport.handle_request(scope, receive, send)
            return
        if scope["method"] != "POST":
            await _send_problem(
                send,
                405,
                "method_not_allowed",
                "this server answers POST only: it is stateless and opens no stream",
                headers=[(b"allow", b"POST")],
            )
            return

        per_ip, per_token = _rate_limiters()
        ip = _client_ip(scope)
        if not per_ip.check(ip):
            await _send_problem(
                send,
                429,
                "rate_limited",
                "rate limit exceeded for this client; retry shortly",
                headers=[(b"retry-after", b"1")],
            )
            return
        token = _bearer_token(scope)
        if token is not None and not per_token.check(token):
            await _send_problem(
                send,
                429,
                "rate_limited",
                "rate limit exceeded for this token; retry shortly",
                headers=[(b"retry-after", b"1")],
            )
            return
        try:
            principal = await resolve_principal(token)
        except AuthError as exc:
            await _send_auth_error(send, exc)
            return

        status_holder = {"code": 0}

        async def _send_capturing(message) -> None:
            if message.get("type") == "http.response.start":
                status_holder["code"] = int(message.get("status", 0))
            await send(message)

        # The transport serves ``/mcp`` whichever of the two paths came
        # in; the SDK does not read the path.
        try:
            with acting_as(principal):
                await self._transport.handle_request(scope, receive, _send_capturing)
        finally:
            await _emit_audit(principal=principal, ip=ip, status_code=status_holder["code"])


async def _emit_audit(*, principal: Principal, ip: str, status_code: int) -> None:
    """Record the request in the backend's audit trail. A failure is
    logged, never raised: a missing audit row must not break the call."""
    settings = get_settings()
    try:
        await backend().post(
            f"{settings.backend_base_url}/api/audit/mcp",
            json={
                "subject_id": principal.subject_id,
                "scopes": sorted(principal.scope),
                "ip": ip,
                "status_code": status_code,
            },
            headers={"Authorization": f"Bearer {principal.bearer}"},
            timeout=2.0,
        )
    except httpx.HTTPError as exc:
        _log.warning("mcp_http audit failed: %s", exc)


# ---- health ----------------------------------------------------------------


async def _healthz(_request: Request) -> JSONResponse:
    """Liveness: the process answers. Touches nothing else, so a backend
    outage never restarts this pod."""
    return JSONResponse({"status": "ok", "service": "bvmcp-http", "version": __version__})


async def _readyz(_request: Request) -> JSONResponse:
    """Readiness: the backend answers, so a request routed here can be
    served."""
    try:
        resp = await backend().get(f"{get_settings().backend_base_url}/health", timeout=2.0)
        ready = resp.status_code == 200
    except httpx.HTTPError:
        ready = False
    return JSONResponse(
        {"status": "ready" if ready else "backend_unavailable"}, status_code=200 if ready else 503
    )


# ---- app -------------------------------------------------------------------


class UnsafeConfigurationError(RuntimeError):
    def __init__(self, faults: list[str]) -> None:
        super().__init__("refusing to serve: " + "; ".join(faults))
        self.faults = faults


def build_app() -> Starlette:
    """The ASGI app. A factory so tests can stand up an instance: the
    MCP transport it owns runs once, for the life of the app."""
    # Stateless and JSON: each POST is answered in its own response,
    # with no session to resume and no stream for a proxy to cut.
    transport = StreamableHTTPSessionManager(server, stateless=True, json_response=True)

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncGenerator[None]:
        faults = configuration_faults(get_settings())
        if faults:
            raise UnsafeConfigurationError(faults)
        async with transport.run():
            _log.info("bvmcp-http %s online with %d tools", __version__, len(ALL_TOOLS))
            try:
                yield
            finally:
                await close_backend()
                _log.info("bvmcp-http shutting down")

    resource_path = urlsplit(_resource()).path
    endpoint = _McpEndpoint(transport)
    routes = [
        Route("/healthz", endpoint=_healthz, methods=["GET"]),
        Route("/readyz", endpoint=_readyz, methods=["GET"]),
        Route(
            "/.well-known/oauth-protected-resource",
            endpoint=_protected_resource_metadata,
            methods=["GET"],
        ),
        Route(
            f"/.well-known/oauth-protected-resource{resource_path}",
            endpoint=_protected_resource_metadata,
            methods=["GET"],
        ),
        # Both spellings served, neither redirected: a 307 on POST is
        # followed by some clients and not by others.
        Route("/mcp", endpoint=endpoint),
        Route("/mcp/", endpoint=endpoint),
    ]
    return Starlette(routes=routes, lifespan=lifespan)


app = build_app()


def main() -> None:
    """Entry point for ``python -m bvmcp.server_http``."""
    settings = get_settings()
    faults = configuration_faults(settings)
    if faults:
        for fault in faults:
            print(f"bvmcp-http: {fault}", file=sys.stderr)
        raise SystemExit(2)
    uvicorn.run(
        "bvmcp.server_http:app",
        host=settings.http_host,
        port=settings.http_port,
        log_level=settings.http_log_level,
        # X-Forwarded-For and -Proto are believed from these peers only,
        # read from the right.
        proxy_headers=True,
        forwarded_allow_ips=settings.trusted_proxies,
    )


if __name__ == "__main__":
    main()
