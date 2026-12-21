"""Every backend call an MCP tool makes is open, in the backend's route
map, to the scope the tool needs.

The backend refuses an assistant on any route ``bvphoenix.auth.agent_routes``
does not open to it, so a tool calling such a route would answer 403
to every assistant. Each tool is replayed here against a recording
transport, with its required arguments, all its arguments, every value
of each enumeration and each boolean set, and every call it makes is
checked against the map.

What the replay cannot reach: a call made only after a response the
recording transport does not give (it answers every call with the same
object). The map's entries for those calls were found by reading the
sources; ``_NOT_REPLAYED`` names the tools that make no call here.
"""

from __future__ import annotations

import contextlib
import re
import uuid
from typing import Any

import httpx
import pytest
from bvphoenix.auth.agent_routes import AGENT_ROUTES

from bvmcp._tool_registry import TOOL_MODULES
from bvmcp.scopes import TOOL_SCOPE

from .conftest import mock_backend

# Tools the replay does not drive to the backend: ``help`` makes no call,
# the others need an upload body the generated arguments do not build.
_NOT_REPLAYED = {
    "help",
    "predict_segmentation_interactive",
    "upload_segmentation",
    "upload_clinical_event_attachment",
    "upload_session_chunk",
}

# Calls to paths the backend does not serve (404 for every caller,
# assistant or person), found by this test on 2026-12-19 and tracked in
# Mycelium as a defect of those tools. Removing an entry once its tool
# is fixed is the point of listing them.
_CALLS_TO_NO_ROUTE = {
    "describe_series",
    "list_reports",
    "ask_about_patient",
    "search_text_chunks",
    "list_contribution_queue",
    "get_contribution",
    "get_contribution_gt_boxes",
    "save_contribution_gt_boxes",
    "score_contribution_gt",
    "get_deid_recall_runs",
    "list_public_datasets",
    "get_public_dataset",
    "get_dataset_citation",
}

# Tools over the owner's whole account, which the backend refuses to
# every assistant because an assistant is bound to a set of patients
# (ADR 0025). Listed so a new account-wide call is noticed; whether
# to keep offering these tools is tracked in Mycelium.
_ACCOUNT_WIDE = {"export_health_record_bundle", "get_consent_ledger"}

_ID = str(uuid.UUID(int=1))


def _value(name: str, schema: dict[str, Any]) -> Any:
    kind = schema.get("type")
    if "enum" in schema:
        return schema["enum"][0]
    if isinstance(kind, list):
        kind = next(k for k in kind if k != "null")
    if kind == "string":
        fmt = schema.get("format")
        if fmt == "uuid" or name.endswith("_id") or name == "id":
            return _ID
        if fmt == "date":
            return "2026-01-01"
        if fmt == "date-time":
            return "2026-01-01T00:00:00Z"
        return "1.2.3" if "uid" in name else "x"
    if kind == "integer":
        return schema.get("minimum", 1)
    if kind == "number":
        return 1.0
    if kind == "boolean":
        return False
    if kind == "array":
        return [_value(name.removesuffix("s"), schema.get("items", {}))]
    if kind == "object":
        required = schema.get("required", [])
        return {k: _value(k, v) for k, v in schema.get("properties", {}).items() if k in required}
    return _ID


def _variants(schema: dict[str, Any]) -> list[dict[str, Any]]:
    props: dict[str, Any] = schema.get("properties", {})
    required = schema.get("required", [])
    every = {k: _value(k, v) for k, v in props.items()}
    out = [{k: v for k, v in every.items() if k in required}, every]
    for key, sub in props.items():
        for choice in sub.get("enum", []) or sub.get("items", {}).get("enum", []):
            out.append({**every, key: choice if "enum" in sub else [choice]})
        if sub.get("type") == "boolean":
            out.append({**every, key: True})
        if key not in required:
            out.append({k: v for k, v in every.items() if k != key})
    return out


def _template(path: str) -> re.Pattern[str]:
    pattern = re.sub(r"\{[^}:]+:path\}", ".+", path)
    pattern = re.sub(r"\{[^}]+\}", "[^/]+", pattern)
    return re.compile(f"^{pattern}$")


_MAP = [(method, _template(path), path, scopes) for (method, path), scopes in AGENT_ROUTES.items()]


def _admits(method: str, path: str, scope: str) -> bool:
    """Whether a route the call matches admits ``scope``. A literal
    segment and a parameter can both match one path (``_decode_cf``
    and ``{patient_id}``), so any match that admits it counts."""
    matches = [s for m, rx, _, s in _MAP if m == method and rx.match(path)]
    return any(not s or scope in s for s in matches)


def _matches_any(method: str, path: str) -> bool:
    return any(m == method and rx.match(path) for m, rx, _, _ in _MAP)


def _answer(_request: httpx.Request) -> httpx.Response:
    body = {"id": _ID, "items": [], "results": [], "patient_id": _ID, "study_id": _ID, "total": 0}
    return httpx.Response(200, json=body)


@pytest.mark.asyncio
async def test_every_call_a_tool_makes_is_open_to_its_scope() -> None:
    closed: dict[str, set[tuple[str, str]]] = {}
    silent: set[str] = set()
    for module in TOOL_MODULES:
        for tool in module.TOOLS:
            calls: set[tuple[str, str]] = set()
            for arguments in _variants(tool.inputSchema):
                # A crash after the calls it made still tells us those calls.
                with mock_backend(_answer) as recorder, contextlib.suppress(Exception):
                    await module.handle(tool.name, arguments)
                calls |= {(r.method, r.url.path) for r in recorder.requests}
            if not calls:
                silent.add(tool.name)
            refused = {c for c in calls if not _admits(c[0], c[1], TOOL_SCOPE[tool.name])}
            if tool.name in _ACCOUNT_WIDE:
                refused = {c for c in refused if not c[1].startswith("/api/gdpr/")}
            if tool.name in _CALLS_TO_NO_ROUTE:
                # Only a call to a path the map has no route for is excused.
                refused = {c for c in refused if _matches_any(*c)}
            if refused:
                closed[tool.name] = refused
    assert closed == {}
    assert silent == _NOT_REPLAYED
