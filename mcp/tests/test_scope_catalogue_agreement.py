"""Every MCP tool names a scope the backend's catalogue can grant.

The permissions are the backend's (``bvphoenix.auth.agent_scopes``);
``bvmcp.scopes`` only says which one each tool needs. A tool mapped to
a scope the catalogue lacks, or to one it never grants, could never be
called by any assistant, so it would be listed to nobody and dead code
for everybody.
"""

from __future__ import annotations

import re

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


# A scope as the descriptions write one: ``resource:action`` in backticks,
# with an action the catalogue uses. The action tells a scope from a tag
# (``anatomy:liver``) or an identifier (``namespace:value``).
_SCOPE_MENTION = re.compile(r"`([a-z_]+:[a-z_]+)`")


def test_a_description_names_only_scopes_that_exist() -> None:
    """An assistant reads these texts and tells its owner what to grant.
    Observed failing on 72a4bef: three tools asked for ``patient:write``,
    which the catalogue no longer has."""
    actions = {scope.split(":")[1] for scope in SCOPE_BY_ID}
    mentions = {
        (tool.name, scope)
        for module in TOOL_MODULES
        for tool in module.TOOLS
        for scope in _SCOPE_MENTION.findall(tool.description or "")
        if scope.split(":")[1] in actions
    }
    assert mentions, "the pattern matches nothing: it no longer reads the descriptions"
    unknown = sorted((tool, scope) for tool, scope in mentions if scope not in SCOPE_BY_ID)
    assert not unknown, f"descriptions naming scopes that do not exist: {unknown}"
