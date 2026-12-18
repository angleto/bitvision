"""Shared fixtures for MCP server tests.

Tests are hermetic: no real backend, no real network. Every backend
call goes through the client's published seam,
:func:`bvmcp.tools.client.use_transport`, set here to an
``httpx.MockTransport`` that answers with the handler a test supplies
through :func:`mock_backend` (and 599 when none is set, so a test that
reaches the backend without saying so fails loudly).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager

import httpx
import pytest

from bvmcp.config import get_settings

# Canonical values used across tests so assertions can compare against them.
TEST_TOKEN = "test-token-123"
TEST_BASE_URL = "http://test-backend"


@pytest.fixture(autouse=True)
def _configure_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force deterministic settings for every test.

    ``get_settings`` is lru-cached, so we mutate the cached instance in place
    rather than clearing and rebuilding (which would also re-read env files).

    Also pin the feature flags to "everything on" by default — tests that
    care about the BYO/embedded distinction can opt into the all-off
    snapshot via the ``llm_classifier_off`` fixture below. Without
    this autouse pin, tests would call the real backend probe (which
    fails in the hermetic env, defaults to all-off, then surprises
    every assertion expecting the LLM-gated tools to be visible).
    """
    settings = get_settings()
    monkeypatch.setattr(settings, "backend_base_url", TEST_BASE_URL)
    monkeypatch.setattr(settings, "user_token", TEST_TOKEN)

    from bvmcp import feature_flags

    monkeypatch.setattr(feature_flags, "_FLAGS", feature_flags.FeatureFlags(llm_classifier=True))


@pytest.fixture
def llm_classifier_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Opt-in fixture: simulate the BYO-mode backend (no LLM provider)
    so the propose / apply care-phase tools are filtered out of the
    MCP toolkit. Use in tests that exercise the dynamic filtering."""
    from bvmcp import feature_flags

    monkeypatch.setattr(feature_flags, "_FLAGS", feature_flags.FeatureFlags(llm_classifier=False))


class RequestRecorder:
    """Captures every request seen by the MockTransport."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    @property
    def last(self) -> httpx.Request:
        assert self.requests, "no requests were captured"
        return self.requests[-1]


_handler: list[Callable[[httpx.Request], httpx.Response]] = []


def _dispatch(request: httpx.Request) -> httpx.Response:
    if not _handler:
        return httpx.Response(599, json={"detail": "no mock_backend handler in this test"})
    return _handler[-1](request)


@pytest.fixture(autouse=True)
def _fake_backend() -> Iterator[None]:
    """Every test starts with a fresh client over the fake transport and
    no cached principal, and leaves none behind."""
    from bvmcp import auth
    from bvmcp.tools import client

    client.use_transport(httpx.MockTransport(_dispatch))
    auth.reset_principal_cache()
    try:
        yield
    finally:
        _handler.clear()
        client.use_transport(None)
        auth.reset_principal_cache()


@contextmanager
def mock_backend(
    handler: Callable[[httpx.Request], httpx.Response],
) -> Iterator[RequestRecorder]:
    """Answer backend calls with ``handler`` for the duration of the block,
    recording each request."""
    recorder = RequestRecorder()

    def recording_handler(request: httpx.Request) -> httpx.Response:
        recorder.requests.append(request)
        return handler(request)

    _handler.append(recording_handler)
    try:
        yield recorder
    finally:
        _handler.remove(recording_handler)
