"""Authentication & token issuance.

bitvision phoenix uses local username + bcrypt + JWT signed with
``BVP_JWT_SECRET``. AI assistants present an OAuth access token issued
by ``api/oauth.py`` after a person's consent, or their own secret (see
``api/ai_assistants.py``); ``auth/deps.py`` resolves both, for the REST
API and for the MCP server, which forwards the caller's bearer.
"""

from bvphoenix.auth.deps import (
    active_share_grant,
    bearer_scheme,
    enforce_agent_patient_scope,
    enforce_agent_scope,
    optional_user,
    require_admin,
    require_admin_or_scoped_agent,
    require_agent_scope,
    require_person,
    require_scope_if_agent,
    require_user,
)
from bvphoenix.auth.passwords import hash_password, verify_password
from bvphoenix.auth.tokens import decode_token, issue_access_token

__all__ = [
    "active_share_grant",
    "bearer_scheme",
    "decode_token",
    "enforce_agent_patient_scope",
    "enforce_agent_scope",
    "hash_password",
    "issue_access_token",
    "optional_user",
    "require_admin",
    "require_admin_or_scoped_agent",
    "require_agent_scope",
    "require_person",
    "require_scope_if_agent",
    "require_user",
    "verify_password",
]
