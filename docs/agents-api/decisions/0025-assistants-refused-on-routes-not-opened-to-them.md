# ADR 0025: An AI assistant is refused on every route not opened to it, and reaches only its patients

**Status**: Accepted
**Date**: 2026-12-19
**Deciders**: Angelo Leto

## Context

An assistant's credential (its secret, or an OAuth access token of ADR
0024) resolves to its owner's account. Every route that accepts the
owner therefore accepted the assistant too, with the owner's rights,
unless the route remembered to check. Measured on 2026-12-19 over the
497 routes of the backend: 47 named an agent scope, 450 did not.

An independent verification, with an assistant granted only
`patients:read` on one patient, showed what that means:

* `POST /api/mfa/setup` answered 200 with the TOTP secret and backup
  codes: the assistant could put a second factor on its owner's
  account, and lock the owner out.
* `GET /api/documents/{id}/download` passed authorization for a
  document of a patient never shared with the assistant, because the
  check asked whether the owner could read it.
* It created folders, shared them and minted public share links.
* Before ba421a6 it could also widen its own permissions.

Each of those was a route that forgot a check. Fixing them one by one
leaves the next route open.

## Decision

1. **One map, checked at one door.** `backend/src/bvphoenix/auth/agent_routes.py`
   lists every route an assistant may call and the scopes, any one of
   which admits the call. `auth.deps` checks it where every assistant
   comes in, before the route runs. A route with no entry is refused
   with 403 `assistant_route_not_open`; a route whose scopes the
   assistant lacks, with 403 `missing_scope` and the scopes it needs.
   A new route is closed to assistants until someone writes its entry.
2. **The patient narrowing lives in the permission core.** The door pins
   the assistant's patient set on the owner's row for the request
   (`auth.assistant_reach`), and `services.permissions` narrows to it
   before the admin and ownership shortcuts, for patients, studies and
   folders, in the single checks and in the list filters. A download
   token minted by an assistant carries that set, because it is consumed
   without the assistant's credential. Routes that check ownership by
   hand instead (share links, jobs, the folder list, upload sessions)
   ask the same question through `within_assistant_reach`,
   `grants_within_assistant_reach` and `job_within_assistant_reach`.
   An object of no patient (a personal folder, an account-wide job) is
   out of reach: it belongs to the owner's account, not to a patient
   granted to the assistant.
3. **What spans the whole account is not in the map**: the GDPR export
   of every patient and the account's consent ledger. An assistant is
   always bound to a set of patients.
4. **The map follows the MCP tools.** Its entries were collected by
   replaying every MCP tool against a recording transport and reading
   the sources for the calls the replay does not reach.
   `mcp/tests/test_agent_route_map.py` replays the tools in the suite
   and fails when a tool calls a route the map does not open to the
   tool's scope.

## Consequences

* Routes that only a person should use (second factor, sessions,
  account settings, the assistant settings, billing) are refused to
  assistants without any code in them saying so.
* An assistant that called the REST API directly on a route the MCP does
  not use is now refused there. That is the intended change.
* A tool whose backend call the replay cannot reach, and which was
  missed when reading the sources, answers 403 until its entry is
  added. The refusal is logged with the method and the route template.
* The independent verification of the first version (7b19ca9) found
  the routes that checked ownership by hand: with `sharing:write` the
  assistant listed a share link of a patient not granted to it, with
  its token, and removed its password; with `fascicolo:export` it read
  that patient's export job and could download its result. They are
  covered by item 2, and `backend/tests/test_agent_route_map.py` holds
  the probes. Its second round (ade3cfd) found that filing an item into
  a folder checked only the folder: a study of a patient not granted
  to the assistant went into a folder of one that was, and a share link
  on the folder published it. Filing now requires the item to belong to
  the folder's patient and to be readable by the caller, person or
  assistant.
* The narrowing is application-side: row-level security still sees the
  owner. Moving it into the database is the stronger form and is left
  open.

## Alternatives

* **Add the missing check to each of the routes found.** Rejected: it
  is what produced 450 unchecked routes, and the next route would be
  open again.
* **A scope declared on each route instead of a central map.** Equally
  sound, and it would keep the scope beside the handler. Rejected for
  now because the map can be compared against the MCP tools in one
  test, and the routes already declared their scopes in three
  different ways (dependencies, inline calls, none).
* **Refuse assistants on the REST API entirely and serve them only
  through mcp-http.** Rejected: mcp-http is a resource server over the
  same API (ADR 0024), so the API must still tell an assistant from its
  owner.
