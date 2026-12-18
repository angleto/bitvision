"""Shape and agreement tests for the agent scope catalogue.

The catalogue lives in ``bvphoenix.auth.agent_scopes``. The settings
page offers its grantable part (``GET /api/ai-assistants/scope-catalog``),
the PATCH validator accepts exactly that part, and every agent check in
the API must name an id that exists in it. Legacy singular names were
rewritten by migration 0056 and are refused.
"""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

import pytest
from fastapi import HTTPException

from bvphoenix.api.ai_assistants import _SCOPE_CATALOG, _validate_permissions
from bvphoenix.auth.agent_scopes import GRANTABLE_SCOPES, SCOPE_BY_ID, SCOPE_CATALOG

_SRC = Path(__file__).resolve().parents[1] / "src" / "bvphoenix"
_MIGRATION = (
    Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0056_agent_scopes_canonical.py"
)

# The functions through which the API checks an agent's scope.
_AGENT_CHECKS = frozenset(
    {
        "enforce_agent_scope",
        "enforce_agent_patient_scope",
        "require_scope_if_agent",
        "require_agent_scope",
        "require_admin_or_scoped_agent",
    }
)


def _scopes_named_by_api_checks() -> dict[str, list[str]]:
    """Every string literal passed as a scope to an agent check in
    ``backend/src``, with where it is named."""
    named: dict[str, list[str]] = {}
    for path in _SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", None)
            if name not in _AGENT_CHECKS:
                continue
            literals = [a for a in node.args if isinstance(a, ast.Constant)]
            literals += [k.value for k in node.keywords if k.arg == "scope"]
            for lit in literals:
                if isinstance(lit, ast.Constant) and isinstance(lit.value, str):
                    named.setdefault(lit.value, []).append(f"{path.name}:{node.lineno}")
    return named


def test_the_scan_finds_checks_known_to_exist() -> None:
    """The scan below is only evidence if it finds what is there:
    ``tags.py`` checks ``tags:write`` and ``documents.py`` checks
    ``documents:download``."""
    named = _scopes_named_by_api_checks()
    assert "tags:write" in named
    assert "documents:download" in named


def test_every_scope_an_api_check_names_is_in_the_catalogue() -> None:
    unknown = {
        s: where for s, where in _scopes_named_by_api_checks().items() if s not in SCOPE_BY_ID
    }
    assert not unknown, f"agent checks name scopes the catalogue does not have: {unknown}"


@pytest.mark.xfail(
    strict=True,
    reason=(
        "41 grantable scopes are enforced only by mcp-http, not by the API the "
        "same bearer reaches directly; one route-to-scope map in the backend "
        "closes it (Mycelium task 4e3829f8)."
    ),
)
def test_every_grantable_scope_is_checked_by_the_api() -> None:
    unchecked = GRANTABLE_SCOPES - set(_scopes_named_by_api_checks())
    assert not unchecked, f"grantable but never checked by the API: {sorted(unchecked)}"


def test_catalogue_offers_exactly_the_grantable_scopes() -> None:
    assert {entry["key"] for entry in _SCOPE_CATALOG} == GRANTABLE_SCOPES


def test_catalogue_ids_are_unique() -> None:
    ids = [s.id for s in SCOPE_CATALOG]
    assert len(ids) == len(set(ids))


@pytest.mark.parametrize(
    "legacy",
    ["patient:read", "patient:write", "patient:images", "consultation:read", "consultation:write"],
)
def test_a_legacy_name_is_refused_by_the_validator(legacy: str) -> None:
    with pytest.raises(HTTPException) as exc:
        _validate_permissions([legacy])
    assert exc.value.status_code == 400


def test_a_human_only_scope_is_refused_by_the_validator() -> None:
    with pytest.raises(HTTPException):
        _validate_permissions(["synthesis:sign"])


def _migration_module():
    spec = importlib.util.spec_from_file_location("m0056", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_gives_each_assistant_what_the_alias_maps_resolved_to() -> None:
    rewrite = _migration_module().canonical_permissions
    assert rewrite(["patient:read", "consultation:write", "documents:download", "tags:read"]) == [
        "documents:download",
        "documents:read",
        "events:write",
        "patients:read",
        "reports:write",
        "tags:read",
    ]
    assert rewrite(["consultations:finalize", "patient:full"]) == []
    assert rewrite(["patients:read"]) == ["patients:read"]


def test_migration_output_is_in_the_catalogue() -> None:
    rewrite = _migration_module().canonical_permissions
    legacy = [
        "patient:read",
        "patient:write",
        "patient:images",
        "patient:identify",
        "consultation:read",
        "consultation:write",
        "documents:download",
    ]
    assert set(rewrite(legacy)) <= GRANTABLE_SCOPES


def test_every_entry_has_required_fields() -> None:
    required = {"key", "category", "label", "description", "dangerous", "enforced"}
    for entry in _SCOPE_CATALOG:
        missing = required - set(entry.keys())
        assert not missing, f"entry {entry.get('key')!r} missing fields: {missing}"


def test_categories_are_known() -> None:
    allowed = {"read", "write", "danger"}
    for entry in _SCOPE_CATALOG:
        assert entry["category"] in allowed, (
            f"entry {entry['key']!r} has unknown category {entry['category']!r}"
        )


def test_danger_implies_dangerous_flag() -> None:
    """``category=danger`` rows must set ``dangerous=True`` so the UI
    cannot accidentally render a danger scope without the warning."""
    for entry in _SCOPE_CATALOG:
        if entry["category"] == "danger":
            assert entry["dangerous"] is True, (
                f"{entry['key']!r} category=danger but dangerous=False"
            )


def test_lookup_external_is_dangerous() -> None:
    """Cross-patient lookup is the canonical sensitive scope (PHI
    leakage risk). The marker has to flow through the ``sensitive``
    flag on ``ScopeDef`` → ``dangerous=True`` in the UI; if the wiring
    breaks we want the drift detected here, not in production."""
    lookup = next(e for e in _SCOPE_CATALOG if e["key"] == "lookup:external")
    assert lookup["dangerous"] is True
    assert lookup["category"] == "danger"


def test_human_only_scope_is_filtered_out() -> None:
    """``synthesis:sign`` is structurally ungrantable (the backend
    rejects agent tokens regardless of grant). The UI must NOT render
    a checkbox for it — that would mislead the operator into thinking
    the scope means anything when granted."""
    catalog_keys = {entry["key"] for entry in _SCOPE_CATALOG}
    assert "synthesis:sign" not in catalog_keys


def test_folders_scopes_are_present() -> None:
    """Folder navigation + reshape are required by product spec: the
    LLM must be able to read and reorganise the fascicolo tree.
    Regression guard against future refactors."""
    catalog_keys = {entry["key"] for entry in _SCOPE_CATALOG}
    assert "folders:read" in catalog_keys
    assert "folders:write" in catalog_keys
