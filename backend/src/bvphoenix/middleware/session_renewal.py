"""Put a renewed session cookie on the response that earned it.

A browser session slides (ADR 0022): each use, at most once an hour,
pushes its idle deadline forward. The deadline lives in ``user_sessions``
and the credential lives in the cookie, and for the session to actually
last 30 days from the last use, not from the login, the cookie has to be
re-issued when the deadline moves. Before this existed it never was, so
an ``extended`` session ended on day 30 for somebody who used the app
every day.

The decision is taken in ``auth.deps._resolve_credential``, which is
where the slide happens and the only place that knows the credential
came from the cookie. A dependency cannot set a header on a response it
does not own (a handler may return its own ``Response``, a stream, or
raise), so it leaves the token in ``request.state`` and this middleware
writes it, on whatever response the request produced.

Two rules keep it from doing harm:

* a response that already sets ``bvp_session`` decided the cookie
  itself (logout clears it, a login replaces it) and is left alone;
* nothing is written on a response that refused the caller (401/403),
  so a renewal can never outlive the decision that the request was not
  allowed.

The cookie attributes come from ``auth.deps.set_session_cookie``, the
single place they are defined.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_COOKIE = b"bvp_session="


class SessionRenewalMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_renewal(message: Message) -> None:
            if message["type"] == "http.response.start":
                renewal = scope.get("state", {}).get("renewed_session_cookie")
                if renewal is not None and message["status"] not in (401, 403):
                    headers = list(message.get("headers", []))
                    already = any(
                        name.lower() == b"set-cookie" and value.lstrip().startswith(_COOKIE)
                        for name, value in headers
                    )
                    if not already:
                        headers.extend(_cookie_headers(scope, *renewal))
                        message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_renewal)


def _cookie_headers(scope: Scope, token: str, ttl: int) -> list[tuple[bytes, bytes]]:
    from bvphoenix.auth.deps import set_session_cookie

    carrier = Response()
    set_session_cookie(carrier, Request(scope), token, max_age=ttl)
    return [(n, v) for n, v in carrier.raw_headers if n.lower() == b"set-cookie"]
