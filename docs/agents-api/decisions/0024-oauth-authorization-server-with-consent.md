# ADR 0024: The backend is the OAuth authorization server for MCP hosts, with a person's consent

**Status**: Accepted
**Date**: 2026-12-18
**Supersedes**: [ADR 0019](./0019-remote-mcp-per-assistant-bearer.md)
**Deciders**: Angelo Leto

## Context

ADR 0019 replaced Authentik with per-assistant bearer secrets, and put a
thin OAuth "shim" in mcp-http so that hosts following the MCP
authorization spec (Claude.ai first) could complete a handshake. The
shim had no person in it. It was measured on 2026-12-17, before this
change:

* `GET /mcp/authorize?client_id=bvp_agt_DOES_NOT_EXIST&redirect_uri=https://evil.example/cb`
  answered 302 to `evil.example` with a freshly minted code. Any
  `bvp_agt_*` client id and any https redirect were accepted.
* The access token out of `/mcp/token` was the assistant's static
  secret, so whoever completed the handshake held the long-lived
  credential itself.
* `POST /register` answered 404 (no dynamic client registration), and
  `scopes_supported` was `[]`, after which claude.ai stops before
  registering.
* The 401 carried `Bearer realm="mcp", error="invalid_token"`, with no
  `resource_metadata`, so a host could not discover where to log in.
* The code was consumed by a SELECT then a DELETE: two concurrent
  redemptions could both succeed.
* mcp-http resolved bearers through an in-cluster RPC
  (`/api/internal/agent-bearer/resolve`) gated by a shared key, a
  second authentication path with its own secret to rotate.

Mycelium and Kiwiprocess, the two sibling services this one is compared
with, both run the authorization server inside the application, with a
consent page where the logged-in person chooses what the host may do.

## Decision

1. **The backend is the authorization server.** It serves RFC 8414
   metadata at `/.well-known/oauth-authorization-server` (issuer
   `BVP_OAUTH_ISSUER`, this host's root), RFC 7591 registration of
   public clients at `/api/oauth/register`, and `/api/oauth/authorize`
   and `/api/oauth/token` (OAuth 2.1, authorization code, PKCE S256
   mandatory, `token_endpoint_auth_method=none`). `scopes_supported` is
   the grantable scope catalogue (`backend/src/bvphoenix/auth/agent_scopes.py`).
2. **Nothing is granted without a person.** `/authorize` validates the
   client, the exact registered redirect URI, PKCE and the RFC 8707
   `resource`, stores the request, and sends the browser to the
   frontend's consent page `/connect/assistant`. There the logged-in
   person sees the host's name and where the browser will return,
   chooses the label, the permissions and the patients, confirms that
   the assistant receives identifying data, and approves or refuses.
   A first connection starts from the default permissions, narrowed by
   what the host asked for: hosts ask for every scope the server
   advertises, so a request never switches anything on by itself.
   An assistant's credential and a share-link guest are refused on the
   consent routes and on every route that configures an assistant.
3. **Approving configures an assistant.** The approval creates, or on a
   reconnection from the same host reconfigures, one `AgentAssistant`
   for that person, linked to the registered client
   (`agent_assistants.oauth_client_id`), and returns a one-time code
   bound to the PKCE challenge.
4. **The access token is opaque and carries nothing.** `bvp_at_<random>`,
   stored as its SHA-256 in `agent_tokens`, valid
   `BVP_OAUTH_ACCESS_TOKEN_TTL_SECONDS` (90 days). Permissions and
   patients are read from the assistant row on every request, so a
   change in the settings, a pause or a revocation applies on the next
   call. A new token revokes the assistant's earlier ones; a code
   redeemed twice revokes the token the first redemption issued (RFC
   6749 s4.1.2), for as long as that token lives. Redemption is one
   `UPDATE ... RETURNING`.
5. **mcp-http is a resource server and nothing more.** It serves RFC
   9728 metadata naming the authorization server, answers 401 with
   `WWW-Authenticate: Bearer resource_metadata="..."`, and learns who is
   calling from `GET /api/me/scopes` with the caller's own bearer. The
   internal resolve RPC and its shared key (`BVP_INTERNAL_API_KEY`) are
   removed. The transport is stateless JSON over POST; GET answers 405.
6. **The assistant's own secret stays**, for clients that cannot open a
   browser (Claude Code, scripts): created by hand in the settings,
   presented as a bearer, resolved by the same door in `auth/deps.py`.

## Consequences

* Connecting Claude.ai takes the MCP URL only. No secret is copied
  anywhere; the person decides scope and patients at connection time.
* The agent JWT minted by `issue_agent_token` (`typ=agent`) is removed:
  it carried its scopes in the token, the opposite of point 4.
* One authentication path for assistants in the backend
  (`_enter_as_assistant`), for the REST API and for MCP alike.
* No refresh token: a host whose token expires asks the person to
  connect again. Ninety days is the trade-off between re-consent and
  exposure.
* A token copied out of the host works from anywhere until it expires
  or the assistant is revoked: it is not bound to the client's key
  (no DPoP). mcp-http caches a resolved bearer for
  `BVP_MCP_PRINCIPAL_CACHE_TTL_SECONDS` (30 s), so its tool list can
  lag a revocation by that much; the backend refuses the calls at once.
* Registration is anonymous, bounded by a per-origin rate limit; a
  registration no person connected within a day is deleted.
* Deploy: the ingress routes `/.well-known/oauth-authorization-server`
  to the backend; `BVP_OAUTH_ISSUER` and `BVP_MCP_AUTHORIZATION_SERVER`
  must name the same issuer, and both `BVP_MCP_PUBLIC_URL` values the
  same resource.

## Alternatives rejected

* **Keep per-assistant secrets and fix the shim.** It would close the
  open redirect, but the host would still receive the static secret,
  and permissions would still be chosen away from the moment of
  connection. Two places to decide what an assistant may do.
* **Authorization server in mcp-http.** It would need the person's
  session, the scope catalogue, the patient grants and the assistant
  table, all of which live in the backend: either a second copy or an
  internal API as wide as the one being removed.
* **An external identity provider (Authentik, ADR 0018).** Rejected
  again for the reason ADR 0019 gives: heavy infrastructure for one
  use, and it knows nothing of patients or assistants.
* **Signed JWT access tokens.** Verifiable without a lookup, but
  revocation would need a deny list, and the scopes in the token would
  go stale on every settings change. The lookup is one indexed read.
