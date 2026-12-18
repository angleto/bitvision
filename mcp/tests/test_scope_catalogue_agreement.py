"""Every MCP tool names a scope the backend's catalogue can grant.

The permissions are the backend's (``bvphoenix.auth.agent_scopes``);
``bvmcp.scopes`` only says which one each tool needs. A tool mapped to
a scope the catalogue lacks, or to one it never grants, could never be
called by any assistant, so it would be listed to nobody and dead code
for everybody.
"""

from __future__ import annotations

from bvphoenix.auth.agent_scopes import GRANTABLE_SCOPES, SCOPE_BY_ID

from bvmcp._tool_registry import TOOL_MODULES
from bvmcp.scopes import TOOL_SCOPE


def test_every_tool_scope_exists_in_the_backend_catalogue() -> None:
    unknown = {tool: scope for tool, scope in TOOL_SCOPE.items() if scope not in SCOPE_BY_ID}
    assert not unknown, f"tools mapped to scopes the backend does not define: {unknown}"


def test_every_tool_scope_is_grantable() -> None:
    ungrantable = {tool: s for tool, s in TOOL_SCOPE.items() if s not in GRANTABLE_SCOPES}
    assert not ungrantable, f"tools no assistant can ever be granted: {ungrantable}"


def test_every_registered_tool_has_a_scope_and_every_scope_entry_a_tool() -> None:
    registered = {tool.name for module in TOOL_MODULES for tool in module.TOOLS}
    assert registered - set(TOOL_SCOPE) == set(), "registered tools with no scope entry"
    assert set(TOOL_SCOPE) - registered == set(), "scope entries for tools that do not exist"
