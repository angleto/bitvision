"""The network origin of a request, decided once, before anything reads it.

Every per-origin decision in the service (the slowapi budgets, the login
lockout, the sliding-window limiters on password reset and verification
mail, the address in the audit trail) reads ``request.client.host``, and
this middleware is what makes that value the client's rather than the
proxy's.

Why it exists. In production every request reaches the backend from the
single Traefik pod, and uvicorn only believes forwarded headers from
``127.0.0.1``. So ``request.client.host`` was Traefik's pod address for
everybody, and the login budget of five a minute was one budget for the
whole site: measured on 0adc53d, seven different people logging in with
correct passwords got ``200 x5, 429 x2``. The code that tried to work
around it read the *first* ``X-Forwarded-For`` hop, which the client
writes, so the limits on password reset could be skipped by rotating the
header (25 of 25 requests accepted). Two readers, two wrong answers.

How it decides. Only when the socket peer is inside ``trusted_proxies``
are the forwarded headers believed, and then ``X-Forwarded-For`` is read
from the right: the nearest hop that is not itself a trusted proxy is the
client. Anything to the left of it was written by somebody we do not
trust and is ignored. This is the same rule uvicorn's own middleware
applies; it is implemented here, rather than borrowed, because the trust
list belongs to this service's configuration and uvicorn's is a command
line flag the Dockerfile does not pass.

What it does not protect against. It is only as good as the trust list.
Any process inside a trusted network can claim any client address, so in
production the guarantee depends on the backend accepting connections only
from Traefik and from components of this deployment (the NetworkPolicy),
and on Traefik overwriting, not forwarding, the header it receives from
the internet. Neither is enforced by this module.
"""

from __future__ import annotations

import ipaddress

from starlette.types import ASGIApp, Receive, Scope, Send

from bvphoenix.config import get_settings, trusted_proxy_networks

_SCHEMES = {"http", "https", "ws", "wss"}


def _is_trusted(host: str | None, networks) -> bool:
    if not host:
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(address in network for network in networks)


def resolve_client(peer: str | None, forwarded_for: str | None, networks) -> str | None:
    """The client address for a request arriving from ``peer``.

    ``peer`` is returned unchanged unless it is a trusted proxy. When it
    is, the rightmost ``X-Forwarded-For`` entry that is not itself a
    trusted proxy is the client; if every entry is trusted, the leftmost
    one is (the request originated inside the trusted network).
    """
    if not _is_trusted(peer, networks) or not forwarded_for:
        return peer
    hops = [hop.strip() for hop in forwarded_for.split(",") if hop.strip()]
    for hop in reversed(hops):
        if not _is_trusted(hop, networks):
            return hop
    return hops[0] if hops else peer


class ClientOriginMiddleware:
    """Rewrite ``scope["client"]`` and ``scope["scheme"]`` from the
    forwarded headers of a trusted proxy. Must be the outermost
    middleware, so nothing reads the origin before it is decided."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            networks = trusted_proxy_networks(get_settings().trusted_proxies)
            peer = scope.get("client")
            peer_host = peer[0] if peer else None
            if _is_trusted(peer_host, networks):
                headers = dict(scope["headers"])
                forwarded_for = headers.get(b"x-forwarded-for")
                if forwarded_for is not None:
                    client = resolve_client(peer_host, forwarded_for.decode("latin1"), networks)
                    if client and client != peer_host:
                        # The client's port is not carried by the header.
                        scope["client"] = (client, 0)
                proto = headers.get(b"x-forwarded-proto")
                if proto is not None:
                    value = proto.decode("latin1").strip().lower()
                    if value in _SCHEMES:
                        if scope["type"] == "websocket":
                            value = value.replace("http", "ws")
                        scope["scheme"] = value
        await self.app(scope, receive, send)


def client_ip(request) -> str:
    """The client's address as :class:`ClientOriginMiddleware` decided it.

    The only reader of a request's network origin. Never reads a
    forwarded header itself: doing so is how the client got to choose.
    """
    client = getattr(request, "client", None)
    if client is not None and client.host:
        return client.host
    return "unknown"
