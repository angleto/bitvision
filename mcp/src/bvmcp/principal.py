"""Who the in-flight MCP request acts for.

The HTTP transport resolves the caller's bearer to a :class:`Principal`
and binds it for the duration of the request; tool handlers and the
backend client read it from here. It lives in its own module so that
both the transport and the tools depend on it, and neither on the other.
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class Principal:
    """An AI assistant, as the backend described it for this bearer."""

    subject_id: str
    assistant_id: str
    assistant_label: str
    scope: frozenset[str]
    patient_ids: frozenset[str]
    # The caller's credential, forwarded to the backend on every call.
    bearer: str
    # When the credential stops working; ``None`` when it does not
    # expire (an assistant's own secret).
    expires_at: datetime | None = None


_current: ContextVar[Principal | None] = ContextVar("bvmcp_principal", default=None)


def current_principal() -> Principal | None:
    """The principal of the in-flight HTTP request, ``None`` outside one
    (the stdio transport)."""
    return _current.get()


@contextmanager
def acting_as(principal: Principal) -> Generator[None]:
    token = _current.set(principal)
    try:
        yield
    finally:
        _current.reset(token)


def has_scope(principal: Principal, scope: str) -> bool:
    """True when the assistant was granted ``scope``. The catalogue is
    flat: no scope implies another."""
    return scope in principal.scope


__all__ = ["Principal", "acting_as", "current_principal", "has_scope"]
