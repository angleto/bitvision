# AI assistants

Configuration model for the LLM agents (Claude Desktop, GPT, Ollama,
…) that talk to bitvision phoenix via MCP. Replaces the earlier
per-patient agent-token wizard.

## Why a per-user model

A medico typically uses **one or more** AI assistants and shares **one
or more** patients with each. The same patient can also be shared
with multiple assistants for benchmark / second-opinion workflows.
Modelling tokens as `(user, patient)` pairs (the legacy design) made
that workflow clumsy: rotating a token meant re-typing labels and
permissions, and a patient shared with two assistants needed two
unrelated tokens.

The current model splits identity, credential, and access:

| Table | Purpose | Cardinality |
|---|---|---|
| `agent_assistants` | identity (label, provider, model_id, permissions) | one per assistant per user |
| `agent_tokens` | OAuth access tokens (`bvp_at_…`, stored as SHA-256) | one *active* per assistant; earlier rows revoked, kept for audit |
| `agent_assistant_patients` | which patients each assistant may see | N–N |

`backend/src/bvphoenix/db/models/agent_tokens.py` carries all three
SQLAlchemy classes.

## API

Mounted at `/api/ai-assistants` (see
`backend/src/bvphoenix/api/ai_assistants.py`):

| Method | Path | Effect |
|---|---|---|
| POST   | `/api/ai-assistants` | create an assistant with its secret (returned *exactly once*, stored as SHA-256), for clients that cannot log in |
| GET    | `/api/ai-assistants` | list user's assistants with `active_token` summary + patient count |
| GET    | `/api/ai-assistants/{id}` | detail |
| PATCH  | `/api/ai-assistants/{id}` | edit label / provider / model_id / notes / permissions |
| DELETE | `/api/ai-assistants/{id}` | cascade delete (token + patient links) |
| POST   | `/api/ai-assistants/{id}/rotate` | replace the secret, return the new one once |
| GET    | `/api/ai-assistants/{id}/patients` | list shared patients |
| POST   | `/api/ai-assistants/{id}/patients` | share a patient (`{patient_id}`) |
| DELETE | `/api/ai-assistants/{id}/patients/{patient_id}` | un-share |

Permissions are ids of the flat catalogue in
`backend/src/bvphoenix/auth/agent_scopes.py`; `GET
/api/ai-assistants/scope-catalog` returns its grantable part. No scope
implies another. Unknown or human-only ids are 400'd before any DB write.

## Auth flow at runtime

An assistant reaches the backend with one of two bearers, both resolved
in `auth/deps.py` and both entering through `_enter_as_assistant`:

* an **OAuth access token** (`bvp_at_…`), issued after its owner approved
  the connection on `/connect/assistant`
  ([ADR 0024](agents-api/decisions/0024-oauth-authorization-server-with-consent.md));
* the assistant's **secret**, for clients that cannot open a browser.

For either:

1. SHA-256 of the bearer → the `AgentToken` row (not revoked, not
   expired) or the `AgentAssistant` row by `client_secret_hash`;
2. the assistant must be active, not revoked, and confirmed for
   identifying data, else `403 assistant_confirmation_required`;
3. `request.state.agent_scope` is the assistant's `permissions` and
   `request.state.agent_patient_ids` its patient set, both read from the
   rows on every request, so an edit, a pause or a revocation applies
   on the next call;
4. `enforce_agent_patient_scope(request, patient_id)` checks set
   membership in O(1), with no DB round-trip per chokepoint.

`GET /api/me/scopes` returns what the bearer resolved to; mcp-http uses
it to learn who is calling.

## Frontend

- `/settings/ai-assistants` — list / create / rotate / delete
  assistants; expand a row to manage its patient list.
- "Share with AI" button on the Health Record opens
  `ShareWithAiModal`: a checkbox per assistant. The same patient can
  be shared with multiple assistants from this dialog.
- `McpConfigSnippet` produces the `claude_desktop_config.json`
  snippet (server name derived from the assistant label) on
  create/rotate.

## Migration history

- `0041_ai_assistants` — created the three tables, repointed
  `agent_tokens.assistant_id`, dropped `patient_id`/`label`/
  `permissions` from `agent_tokens`. Existing rows in `agent_tokens`
  were dropped (dev-only restructure).
