# Rate limiting and brute-force protection

Scope: two concentric layers.

1. **Credential / share endpoints** — tight limits so an attacker cannot
   brute-force their way into a tenant.
2. **Expensive write / inference endpoints** — looser limits, sized for
   a human using the product at high speed but tight enough that a
   runaway client or stolen token cannot flood ingestion or burn a
   BYOK/platform LLM budget.

| Endpoint                                            | Limit (per IP) | Rationale                                               |
| --------------------------------------------------- | -------------- | ------------------------------------------------------- |
| `POST /api/auth/login`                              | 5 / minute     | Interactive retry budget for humans.                    |
| `POST /api/auth/login-mfa`                          | 5 / minute     | Same budget as login: it checks the same password.      |
| `POST /api/auth/register`                           | 3 / minute     | Throttles signup-flood abuse.                           |
| `POST /api/auth/verify-email`                       | 5 / minute     | Same budget as login: the second call sets a password.  |
| `POST /api/shared/{t}/verify`                       | 10 / minute    | Shared-link password guessing.                          |
| `POST /api/dicom/studies`                           | 10 / minute    | Drag-drop upload. A human retrying a stuck batch still fits. |
| `POST /api/dicom/stow-rs`                           | 30 / minute    | DICOMweb STOW from clinical workstations (machine).     |
| `POST /api/upload/bulk`                             | 3 / minute     | Whole-folder / DICOMDIR ingestion is heavy per call.    |
| `GET /api/search`, `/api/search/hybrid`, `/api/similar-to/{id}` | 60 / minute | Tolerates lively UI exploration; blocks enumeration abuse. |
| `GET /api/search/semantic`                          | 30 / minute    | Each miss runs a CLIP / MiniLM forward pass.            |
| `POST /api/series/{id}/llm/describe`, `/api/llm/stream`, `/api/summaries/generate` | 20 / minute | Every call can reach a paid upstream. Defence in depth on top of BYOK / credit gating. |
| `POST /api/a2a`                                     | 30 / minute    | JSON-RPC to the agent surface, including anonymous card lookups. |

Registration, the share-link claim and the resend of the verification
mail are also bounded per *recipient*: at most one such mail per address
every five minutes (`RECIPIENT_MAIL_INTERVAL` in
`services/account_provisioning.py`). They answer the same for every
address, so the per-origin limits alone would let many origins fill one
third party's inbox.

Exceeding the per-IP limit returns HTTP 429 with a JSON body of the form
`{"detail": "rate limit exceeded: 5 per 1 minute"}`.

The LLM limit is defence in depth on top of the F7 credit gateway: the
ledger already caps spend by balance, but a 429 here contains the blast
radius of a loop-bug client *before* the user runs out of credits, and
gives BYOK callers the same safety without relying on their provider's
quota enforcement.

## Implementation

The limiter lives in [`backend/src/bvphoenix/services/rate_limit.py`](../backend/src/bvphoenix/services/rate_limit.py)
and is built on [`slowapi`](https://github.com/laurentS/slowapi). It is
attached to the FastAPI app at startup (`main.py` wires
`app.state.limiter` and registers the `RateLimitExceeded` handler).

State is persisted in Redis (via `BVP_REDIS_URL`) so counters are shared
across uvicorn workers, replicas and restarts. When Redis stops answering,
the route limits keep being enforced from each process's memory
(`in_memory_fallback_enabled`) and Redis is retried; for that span the
budgets are per replica, so effectively multiplied by the replica count.
Before 2026-11-27 there was no such fallback for requests: a Redis outage
made every limited route, login included, answer 500.

Route handlers opt in with `@limiter.limit("5/minute")` and must accept
a `request: Request` parameter — slowapi reads the client address from
that argument. The `SlowAPIMiddleware` is added to the app so decorated
routes are actually evaluated.

When a route is called from an in-process consumer (an A2A skill
dispatching to `similar_to`, an MCP tool reusing a helper), the
request handler is factored into a plain async function (e.g.
`find_similar_studies`) that the decorated HTTP endpoint wraps. The
internal caller invokes the plain helper, so it does not pay the
IP-based budget twice and does not need to forge a `Request`.

### Whose address is counted

Every per-client decision (these budgets, the login lockout, the
sliding-window limiters on password reset and verification mail, the
address in the audit log) reads `request.client.host` through
`rate_limit.client_ip`, and
[`middleware/client_origin.py`](../backend/src/bvphoenix/middleware/client_origin.py)
is what sets it. It believes `X-Forwarded-For` only when the socket peer is
inside `BVP_TRUSTED_PROXIES`, and reads it from the right: the nearest hop
that is not itself a trusted proxy is the client, and whatever the client
wrote to the left of it is ignored.

In production the peer is always the single Traefik pod, and Traefik
trusts no incoming forwarded header (the Scaleway LB is TCP passthrough
with `externalTrafficPolicy: Local`, so Traefik's peer is the client), so
the header reaching the backend is the one Traefik wrote. `BVP_TRUSTED_PROXIES`
names Traefik's pod network.

Until 2026-11-27 neither half held: the backend believed nobody, so every
request came from the Traefik pod and each budget above was one budget for
the whole site (seven people logging in within a minute: the sixth and
seventh got 429), while `client_ip()` read the *first* hop, which the
client writes, so the reset limits could be skipped by rotating it.

**Limits.** Any process inside a trusted network can claim any client
address. The guarantee therefore rests on the backend accepting
connections only from Traefik and this deployment's own components, which
the NetworkPolicy does not yet enforce (its ingress `from:` is open, see
`deploy/.../network-policies.yaml`). A trust list that misses Traefik fails
safe: limits become site-wide again; nothing becomes spoofable.
Production refuses to start with a trusted entry that reaches public
addresses (`startup_checks._check_trusted_proxies`).

## Login lockout

Per-origin budgets stop one client hammering; the lockout stops guessing
at one account. Both login routes (`/login`, `/login-mfa`) go through
`auth/password_login.authenticate_password`, so they share it.

* **Per (account, origin):** 5 failures (`LOGIN_LOCKOUT_THRESHOLD`) lock
  that origin out of that account for 15 minutes. Failures caused from
  elsewhere do not count against the owner's own network. Until
  2026-11-27 the counter was per account only, so five wrong passwords
  from anywhere locked the owner out too.
* **Per account, all origins:** 50 failures in 15 minutes
  (`LOGIN_IDENTITY_LOCKOUT_THRESHOLD`) lock the account everywhere for
  15 minutes. This bounds guessing spread over many origins; its price is
  that an attacker with fifty origins can still lock an account for that
  long.
* A wrong second factor after a right password counts as a failure, so
  TOTP cannot be guessed without limit by whoever holds the password.
* A completed login clears that origin's counter, not the account-wide
  one, so an attacker cannot reset it by interleaving with the owner.
* While locked, both routes answer 423 with problem type `login_locked`
  and `Retry-After`. The password is not checked on a locked request.
* Keys are `login:fails:{pair|id}:{sha256}` and
  `login:lockout:{pair|id}:{sha256}`; addresses and origins are hashed.
  While Redis is unreachable the counters live in process memory
  (bounded at 100 000 entries; eviction can only shorten a lockout).

## Operational notes

* To adjust thresholds edit the module-level constants in
  `services/rate_limit.py`; they are intentionally kept together so
  tuning is one edit.
* To observe lockouts in production, watch for `status_code=423` on
  `/api/auth/login` and `/api/auth/login-mfa`, or `SCAN` Redis for
  `login:lockout:*`.
* The limiter is configured with no default limit — only decorated
  routes are rate-limited. This keeps the blast radius of a
  misconfiguration bounded to the endpoints in the table above.
