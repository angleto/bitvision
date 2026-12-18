# Connecting an MCP host to Bitvision

How a person connects Claude.ai, or any host that speaks the MCP
authorization spec, to Bitvision; how a client that cannot open a
browser connects instead; and what to check when a connection fails.
The decision behind it is
[ADR 0024](decisions/0024-oauth-authorization-server-with-consent.md).

## The model in three lines

The host gets the MCP URL and nothing else. When it first calls, the
MCP server answers 401 and points it at Bitvision's authorization
server; the host opens Bitvision in the person's browser, where the
person, logged in, decides what the assistant may do and which patients
it sees. The host then holds an access token for that assistant, valid
90 days, which the person can pause or revoke at any time in
**Settings → AI assistants**.

## Connecting Claude.ai

1. In Bitvision, open **Settings → AI assistants** and copy the MCP URL
   shown at the top (`https://<host>/mcp`).
2. In Claude.ai, open **Settings → Connectors → Add custom connector**,
   paste the URL as the server URL, and leave the OAuth client fields
   empty: Claude registers itself.
3. Claude opens Bitvision. Log in if asked. The consent page shows
   which service is asking and where your browser will return; if that
   is not the service you are connecting, refuse.
4. Choose a name for the assistant, the permissions (dangerous ones ask
   for confirmation), and the patients it sees. Confirm that the
   assistant receives identifying data, and approve.
5. You return to Claude, and the tools your permissions allow are
   listed. Connecting the same service again later reconfigures the
   same assistant and retires its earlier token.

Quick check, in a Claude conversation:

```
Use get_my_scopes and tell me what you may do.
```

## Clients that cannot log in

Claude Code, scripts and other clients that cannot open a browser use
an assistant created by hand: **Settings → AI assistants → New
assistant**, then copy the secret shown once, and configure it as the
bearer token:

```
Authorization: Bearer <secret>
```

The secret is stored only as its SHA-256. **Rotate** issues a new one
and retires the old at once.

## Managing assistants

In **Settings → AI assistants** each assistant can be edited (name,
permissions), shared with more patients or fewer, paused and resumed,
or revoked. Every change applies to the assistant's next request
whatever credential it holds; the MCP server's tool list can lag by up
to `BVP_MCP_PRINCIPAL_CACHE_TTL_SECONDS` (30 s by default).

## Limits

- **Rate limit**: 50 requests/s per token and 200 per client address on
  mcp-http (`BVP_MCP_RATE_LIMIT_PER_TOKEN`, `BVP_MCP_RATE_LIMIT_PER_IP`),
  answered with 429 and `Retry-After`.
- **Missing permission**: a tool needing a permission the assistant
  lacks is not listed, and if called anyway answers with the missing
  scope.
- **Identifying data**: an assistant receives the data of its patients
  as they are, identifying data included. The conversation on the
  host's side is subject to the host's policy.

## Troubleshooting

| Symptom | Likely cause | What to do |
| --- | --- | --- |
| Claude says it cannot connect, before any browser page | Discovery fails: `/.well-known/oauth-authorization-server` or `/.well-known/oauth-protected-resource` not routed | Check the ingress routes them (backend and mcp-http respectively); `curl https://<host>/.well-known/oauth-protected-resource/mcp`. |
| The consent page says the request expired or was decided | It is valid 10 minutes and decides once | Start the connection again from the host. |
| `invalid_target` from the token endpoint | `BVP_MCP_PUBLIC_URL` differs between backend and mcp-http | Set both to the same URL. |
| 401 with `error="invalid_token"` on MCP | Token expired, assistant revoked, or a wrong secret | Reconnect from the host, or check the assistant in the settings. |
| 403 `assistant_confirmation_required` | The owner has not confirmed that the assistant receives identifying data | Confirm it in **Settings → AI assistants**. |
| 503 with `Retry-After` on MCP | mcp-http cannot reach the backend | `kubectl -n bvphoenix-production get pods`; mcp-http's `/readyz` reports the same. |

## Architecture

```
[MCP host]  ──1 POST /mcp──────────────────────────►  [mcp-http]
            ◄─401 WWW-Authenticate: resource_metadata─
            ──2 GET /.well-known/oauth-protected-resource/mcp ─► [mcp-http]
            ──3 GET /.well-known/oauth-authorization-server ───► [backend]
            ──4 POST /api/oauth/register ──────────────────────► [backend]
            ──5 browser: /api/oauth/authorize ─► /connect/assistant (consent, logged in)
            ──6 POST /api/oauth/token (code + PKCE verifier) ──► [backend]
            ──7 POST /mcp, Authorization: Bearer bvp_at_… ─────► [mcp-http]
                                         GET /api/me/scopes (same bearer) ─► [backend]
                                         every tool call (same bearer) ────► [backend]
```
