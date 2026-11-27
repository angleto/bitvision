# Security hardening — OIDC, PHI redaction, concurrency, DoS caps

This document collects the security-relevant subsystems added in Unit
S10 of the audit-follow-up work:

1. **OIDC login flow** — external-identity path that ends in the same
   kind of session as a password login (session row, HttpOnly cookie).
2. **PHI-redacting logger** — root-level filter that scrubs emails,
   Italian codici fiscali, JWTs, and bcrypt hashes from every
   `LogRecord` before a formatter ever sees it.
3. **Atomic share-link usage counter** — race-free `max_uses`
   enforcement via a single `UPDATE ... RETURNING` statement.
4. **DoS caps on search / list endpoints** — tight `q` length limit,
   per-transaction `statement_timeout`, capped pagination.

None of the four are user-visible on their own, but together they
close the medium/low findings from the most recent audit pass.

---

## 1. OIDC integration

### Module

`backend/src/bvphoenix/auth/oidc.py`. It is opt-in: if any of the four
settings below is empty, both endpoints answer `503`. Both are
rate-limited per client like password login (`LOGIN_LIMIT`).

- `GET /api/auth/oidc/login?next=/path` starts the authorization-code flow
  with PKCE (S256) and a `nonce`. `state`, `nonce`, the PKCE verifier and
  the validated `next` travel in the `bvp_oidc_state` cookie: HttpOnly,
  SameSite=lax, 10 minutes, `Secure` outside development, and signed with
  the service's JWT secret (HS256, audience `bvphoenix-oidc-state`), so it
  can be neither forged nor edited.
- `GET /api/auth/oidc/callback` checks `state` against the cookie and
  exchanges the code with the verifier. The `id_token` must carry our
  client id, the configured issuer and the cookie's nonce, and must be
  signed by a key in the issuer's JWKS with an asymmetric algorithm
  (RS*, PS*, ES*). The list in the issuer's discovery is not used: it is
  the issuer's input, and it can name `none`.

On success the callback opens a session through
`auth.deps.open_browser_session`: a `user_sessions` row, revocable from
the devices page, and the `bvp_session` HttpOnly cookie. It then
redirects to `next`. No token appears in a URL. On any failure it
redirects to `/login?oidc_error=<code>`:

| code | meaning |
|---|---|
| `state` | missing, expired, forged or mismatched state cookie |
| `denied` | the person cancelled at the issuer, or the issuer refused them |
| `exchange` | the issuer refused the code (wrong PKCE verifier, reused code) |
| `invalid_token` | id_token signature, issuer, audience, expiry or nonce wrong |
| `unavailable` | the issuer could not be reached or answered garbage |
| `email_missing` / `email_unverified` | see the linking rules |
| `identity_conflict` | the address is linked to a different identity at the issuer |
| `account_blocked` | the account is suspended |
| `mfa_use_password` | the account has a second factor: sign in with password and code |
| `mfa_enrolment_link_sent` | an admin without a second factor while `BVP_REQUIRE_MFA_FOR_ADMIN`: the enrolment link was mailed (or one went out less than 5 minutes ago); no session is opened |

### Configuration

Set in `backend/src/bvphoenix/config.py`:

| Setting (env)              | Purpose                                                |
|----------------------------|--------------------------------------------------------|
| `BVP_OIDC_ISSUER`          | Base URL of any OIDC issuer (Keycloak, Auth0, …)       |
| `BVP_OIDC_CLIENT_ID`       | Client identifier registered with the provider         |
| `BVP_OIDC_CLIENT_SECRET`   | Confidential client secret                             |
| `BVP_OIDC_REDIRECT_URI`    | Callback URL registered at the provider                |

### JWKS / discovery caching

The discovery document and the JWKS are cached per process. They refresh
when the issuer URL changes, but not on a timer, so an operator rotating
the issuer's signing keys should restart the workers.

### User linking rules

1. The account already linked to `claims.sub` (`users.oidc_subject`).
2. Otherwise the account with `claims.email`, **only if
   `claims.email_verified` is the boolean `true`**. The account is then
   linked, and its address marked verified. An issuer that lets its users
   type any address would otherwise hand out the local account of whoever
   owns that address. An account already linked to a different issuer
   subject is never relinked.
3. Otherwise a new account, again only for a verified address, with
   `password_hash = NULL` and the required consents
   (`record_required_consents`, source `oidc`), as for every other way of
   creating an account.

### The same refusals as a password login

A blocked account is refused. An external issuer's login is **not** our
second factor: a session opened here never has `mfa_satisfied`. An
account that has set up a second factor is refused with
`mfa_use_password` rather than signed in without it; a challenge step
that accepts the code after the issuer is a follow-up. An admin without a
second factor, while `BVP_REQUIRE_MFA_FOR_ADMIN` holds, gets what the
password login gives (see `docs/security-mfa.md`): the mailed one-time
enrolment link, and no session. The issuer proves its own credentials,
not the mailbox, and a session on either alone would let whoever stole
them enrol their own authenticator. Every outcome writes an audit row
(`login_success`, `login_failed`, `login_refused`,
`login_enrolment_link`, with `via: oidc`).

Until 2026-11-27 none of this held. There was no nonce and no PKCE, and
the address was linked unverified. The local JWT was handed to a frontend
page, `/auth/callback`, that no longer existed. There was no session row,
no consents and no audit, the algorithms came from discovery, and errors
were JSON. `backend/tests/test_oidc_login.py` drives the flow against an
issuer faked at the network edge that implements PKCE and signs RS256
tokens.

### What this does *not* cover

- No refresh-token handling. The session's own lifetime is authoritative,
  and a person signs in again through the issuer when it lapses.
- No logout propagation (RP-initiated logout). Logout ends the local
  session; ending the session at the issuer is left to the issuer.
- No group or role claims mapping: `is_admin` still comes from the local
  `users.is_admin` column.
- The login page has no "Sign in with SSO" button yet, and does not yet
  explain the `oidc_error` codes. That lands with the work on the login
  page's messages.

---

## 2. PHI redaction filter

### Module

`backend/src/bvphoenix/logging.py` installs a
`PHIRedactionFilter(logging.Filter)` on the root logger and every
attached handler. Installation happens once, in `main.py`, before
any other app code runs.

### Patterns scrubbed

| Pattern         | Regex                                                  | Rationale                                   |
|-----------------|--------------------------------------------------------|---------------------------------------------|
| Email           | `[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}`     | RFC-lite; fast; no false positives in prod  |
| Codice fiscale  | `\b[A-Z]{6}\d{2}[A-Z]\d{2}[A-Z]\d{3}[A-Z]\b` (case-i)  | Fixed Italian format, 16 chars              |
| JWT             | `\beyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\b` | `eyJ` prefix = base64 of `{"`            |
| bcrypt hash     | `\$2[aby]\$\d{2}\$[A-Za-z0-9./]{53}`                   | Standard bcrypt format                      |

Every match is replaced with `<REDACTED>`.

### Coverage

The filter scrubs both `LogRecord.msg` and `LogRecord.args` (tuple
*and* mapping variants), and recurses into dicts / lists / tuples in
the args. This catches both of these patterns:

```python
log.info("login for %s", email)                  # args path
log.info(f"login for {email}")                   # msg path
log.info("ctx %s", {"email": email, "ip": "..."}) # nested dict path
```

### Limitations / known gaps

- Structured-logging extras passed through `extra=` are **not**
  scrubbed. Keep the structured side opt-in and deliberate.
- Base64-encoded payloads that happen to start with `eyJ` but
  aren't JWTs *will* be redacted. This is a conservative choice:
  false positives are harmless, false negatives leak secrets.
- The filter does not cover records emitted *before* `main.py`
  runs (import-time logging in sibling modules). None of the
  current import paths log at import time; if a new one does,
  move the install call into `bvphoenix/__init__.py`.

---

## 3. Atomic share-link usage counter

### Problem

The previous `verify_share_link` implementation did:

```python
if link.max_uses and link.use_count >= link.max_uses:
    raise HTTPException(status_code=404)
...
link.use_count += 1
await db.commit()
```

Two concurrent requests both read `use_count = 9` when `max_uses =
10`, both pass the check, both commit `use_count = 10`, and both
mint tokens. The counter is now one ahead of reality *and* the cap
has been breached.

### Fix

A single SQL statement replaces the read-modify-write:

```sql
UPDATE share_links
   SET use_count = use_count + 1
 WHERE id = :id
   AND (max_uses IS NULL OR use_count < max_uses)
 RETURNING use_count
```

Postgres takes a row lock on the `WHERE` predicate, and concurrent
updaters serialize. If the row matches, the caller gets the new
`use_count`. If the row exists but the predicate fails
(`use_count >= max_uses`), zero rows return and we map that to
**HTTP 429** (quota exhausted) — a closer semantic match than 404.

### Other status-code changes

- **410 Gone** for expired grants — the link existed once, it no
  longer does.
- Password validation still runs *before* the atomic bump so a
  brute-force attacker can't burn legitimate uses with failed
  guesses.

---

## 4. DoS caps on search / list endpoints

### `q` length

`GET /api/search` previously accepted `q` up to 512 chars. That's
more than enough rope to build a `plainto_tsquery` expression that
burns CPU time even with a GIN index. New cap: **128**. Covers every
real radiology query we've seen; rejects obvious abuse at the
FastAPI validator layer (422 before a DB connection is acquired).

### `statement_timeout`

Both `GET /api/studies` and `GET /api/search` issue a
`SET LOCAL statement_timeout = '3s'` on the current transaction.
Key properties:

- Scoped to the transaction — no global leakage, no knob touching
  `postgresql.conf`.
- 3 seconds is far above the 95th-percentile latency for either
  endpoint but well below any pathological full-text / ILIKE scan.
- A hit yields a Postgres `QueryCanceled` error, surfaced as a
  generic 500. We don't differentiate: the user gets the signal
  that the query failed, an attacker gets nothing actionable.

### `limit` caps

`limit` is already bounded at 200 (`Query(50, ge=1, le=200)`) in
both endpoints. Left as-is — no further tightening needed for now.

### `body_part` ILIKE

The `ilike(f"%{body_part}%")` pattern is a known non-sargable scan.
`body_part` is itself capped at 64 chars, which combined with the
3s `statement_timeout` is an acceptable trade-off for keeping the
simple UX. A trigram index on `series.body_part_examined` is the
real fix when volume grows; tracked separately.

---

## Files created / modified

**Created**

- `backend/src/bvphoenix/auth/oidc.py`
- `backend/src/bvphoenix/logging.py`
- `docs/security-oidc-and-hardening.md`

**Modified**

- `backend/src/bvphoenix/api/__init__.py` — wire OIDC router
- `backend/src/bvphoenix/api/sharing.py` — atomic counter +
  refined status codes
- `backend/src/bvphoenix/api/studies.py` — `statement_timeout`
- `backend/src/bvphoenix/api/search.py` — `q` cap +
  `statement_timeout`
- `backend/src/bvphoenix/config.py` — `oidc_redirect_uri`
- `backend/src/bvphoenix/main.py` — install redaction filter on
  boot
