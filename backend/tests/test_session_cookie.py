"""Unit tests for the canonical ``bvp_session`` cookie writer.

Password login, OIDC, and the share-link ``verify`` / ``claim`` recipient
flows must all emit a byte-identical session cookie so
``_creds_from_request`` reads any of them back. Regression guard for the
2026-06 fix: the share-link ``verify`` previously returned the JWT only
in the JSON body, which the cookie-auth SPA (post 2026-05-21 hardening)
discards via the no-op ``setStoredToken`` — so an external recipient hit
401 "authentication required" on the destination page.
"""

from __future__ import annotations

from fastapi import Response

from bvphoenix.auth.deps import clear_session_cookie, set_session_cookie


class _Req:
    """Minimal stand-in for a request.

    It still carries a scheme, and the point of two of the tests below
    is that the writer no longer looks at it.
    """

    def __init__(self, scheme: str) -> None:
        self.url = type("U", (), {"scheme": scheme})()


def _cookie(resp: Response) -> str:
    return resp.headers["set-cookie"].lower()


def test_cookie_is_httponly_lax_root_with_the_given_lifetime() -> None:
    resp = Response()
    set_session_cookie(resp, _Req("https"), "tok123", max_age=3600)  # type: ignore[arg-type]
    h = _cookie(resp)
    assert "bvp_session=tok123" in h
    assert "httponly" in h
    assert "samesite=lax" in h
    assert "path=/" in h
    assert "max-age=3600" in h


def test_secure_comes_from_the_environment_not_the_request_scheme(monkeypatch) -> None:
    """The regression this replaces.

    ``Secure`` used to be ``request.url.scheme == "https"``. Behind the
    production proxy that is not a fact about the connection to the
    user: uvicorn rewrites the scheme from ``X-Forwarded-Proto`` only
    when the socket peer is inside ``forwarded_allow_ips`` (default
    ``127.0.0.1``), Traefik reaches the pod from a pod address, and the
    backend is started with no ``--forwarded-allow-ips``. So the app saw
    ``http`` and a TLS-only deployment shipped its session cookie
    without ``Secure`` — while this very test passed, because it
    synthesised an https scope the real request never had.

    The rule is now stated instead of inferred, and the test asserts the
    rule rather than the plumbing: outside development the cookie is
    Secure whatever scheme the request claims to have arrived on.
    """
    from bvphoenix.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "env", "production", raising=False)

    for claimed_scheme in ("http", "https"):
        resp = Response()
        set_session_cookie(resp, _Req(claimed_scheme), "tok123", max_age=60)  # type: ignore[arg-type]
        assert "secure" in _cookie(resp), claimed_scheme


def test_development_keeps_plain_http_usable(monkeypatch) -> None:
    """``http://localhost`` has to keep working: a Secure cookie is
    dropped by the browser over plain http and dev login breaks."""
    from bvphoenix.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "env", "development", raising=False)

    resp = Response()
    set_session_cookie(resp, _Req("http"), "tok123", max_age=60)  # type: ignore[arg-type]
    h = _cookie(resp)
    assert "bvp_session=tok123" in h
    assert "httponly" in h
    assert "secure" not in h


def test_clear_matches_the_attributes_it_was_set_with(monkeypatch) -> None:
    """A browser keeps the original cookie unless the deletion carries
    the same attributes, so logout must decide ``Secure`` the same way
    the writer does."""
    from bvphoenix.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "env", "production", raising=False)

    resp = Response()
    clear_session_cookie(resp, _Req("http"))  # type: ignore[arg-type]
    h = _cookie(resp)
    assert "bvp_session=" in h
    assert "secure" in h
    assert "max-age=0" in h or "expires=" in h
