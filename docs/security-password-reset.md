# Password Reset Flow — Security Notes

Applies to the local-password auth path. Users authenticated via an
external OIDC issuer reset their credentials through that IdP and
never exercise this flow.

## Endpoints

- `POST /api/auth/forgot-password`  body `{email}`  → always 204
- `POST /api/auth/reset-password`  body `{token, new_password}` → 204 / 400

Both are rate-limited to 10 requests / minute / client IP (sliding window,
per-process — see §Rate limiting).

## Token model

- Table: `password_reset_tokens` (migration `0007_password_reset`).
- Plaintext: `secrets.token_urlsafe(32)` — 32 raw bytes, 43 URL-safe chars.
- Storage: **only** the SHA-256 hex digest is persisted in `token_hash`.
- Lifetime: 30 minutes (config `BVP_PASSWORD_RESET_TTL_MINUTES`).
- Single use: `used_at` is stamped on success; any subsequent redeem fails.
- On a successful reset, **all** other outstanding tokens for the same
  user are also marked used (defence in depth against parallel theft).

## After a lockout

A reset proves the mailbox, so it also lifts the login lockout for that
address **from the origin that did the reset** (`rate_limit.lift_lockout`).
Before 2026-12-23 it cleared nothing, and somebody locked out by their own
forgotten password was refused with the new one for the rest of the fifteen
minutes. The account-wide lockout, which counts attempts from every origin,
stays: lifting it would hand a distributed guesser a clean slate.

## Moving the account to another address

`services/email_change.py`, table `email_changes`.

- `POST /api/me/email-change` asks for the password again, and for a code
  when a second factor is on (`confirm_identity`): an open session alone
  must not be able to hand the account over.
- Nothing moves until the new mailbox opens its link
  (`POST /api/auth/email-change/confirm`). Every session then ends.
- The old mailbox is told, with a link that, **together with the password in
  use when the address changed**, puts the address back and discards that
  password (`POST /api/auth/email-change/undo`). This is the owner's way back
  when the change was made by whoever stole the password. Wrong passwords are
  counted per change, with the login's thresholds.
- Without the password the same link only stops the account, once
  (`POST /api/auth/email-change/freeze`): nobody gets in until an
  administrator has checked who is who.
- `purge_email_changes` deletes the rows nightly once the undo window is over,
  addresses and password hash included.
- A password reset cancels a change still waiting.
- An address that already has an account gets the same answer; only its
  mailbox is told.

- An account registered at the old address and never proved does not block
  the undo: nobody has ever been inside it, and it is deleted. One somebody
  can sign in to does block it, and the operator sorts it out.
- The undo also unlinks the outside (SSO) identity: whoever stole the account
  could have linked theirs from the new mailbox. The owner's links itself
  again at the next sign-in with it.
- Erasing an account deletes its rows here, addresses and undo link included.

Why two things and not the link alone, as it was at first: an owner may move
*because* the old mailbox was stolen, and then the link reaches the thief.
Whoever stole the password does not read the mailbox; whoever stole the
mailbox does not know the password, because a password is only ever set
through the mailbox and the owner set the present one. Nor can a password
thief replace it before the move, for the same reason.

What it does not protect against, for an account with no second factor:
somebody who holds both. And the stop can be used against an owner by whoever
stole the old mailbox: it costs them a wait, once, and shows nothing to the
thief.

## When neither the password nor the mailbox is left

An administrator checks who is asking, writes down how, and starts the same
change from the user list (`POST /api/admin/users/{id}/email-change`). The
new mailbox still has to confirm. The old one is told, with who to write to,
and cannot undo: it may be the one that was stolen, and a person checked who
was asking. For the same reason earlier undo links stop working and an outside
identity is unlinked. The price is that a deceived administrator is corrected
by another administrator and not by a link; the audit trail says who did what.
`BVP_SUPPORT_EMAIL` is the address the public page
`/cannot-sign-in` tells people to write to; empty, the page names nobody.

## Enumeration resistance

- `forgot-password` returns 204 whether or not the address has an
  account, and returns it before the address is looked up: the route
  takes no database session, and the lookup, the token and the mail run
  after the response. Until 2026-11-27 the token was written and committed
  on the request path for a known address only, which showed in the
  timing.
- `reset-password` returns an identical "invalid or expired reset token"
  error for: unknown token, expired token, already-used token, and the
  (practically unreachable) FK-cascade-race case.
- An account that only ever signed in through the issuer
  (`password_hash IS NULL` and `oidc_subject` set) receives no email:
  a local-reset link would be misleading. An account with no password
  yet and no issuer (a registration, or a share-link claim, not yet
  completed) does receive one.

## A reset proves the mailbox

A reset is the same act as the link registration mails, through the same
function (`services/mailbox_proof.py`): the password is set, the address
is marked verified, every credential that acts as the account ends
(sessions, AI assistants and their tokens, the calendar feeds it created;
the owner reconnects their assistants after a reset), every other reset,
verification and MFA-enrolment link is spent, and the invitations and
pending share-link claims waiting on the mailbox are collected. No reset
removes the second factor, on an address proved or not (an admin made by
`cli/admin.py create-user` is unverified with MFA enrolled): the mailbox
alone must not remove one, or a stolen mailbox would. A reset of an
address already proved leaves the consents alone; the first proof of an
address records them again, attributed to itself. Until 2026-11-27 a reset left the address
unverified, so an owner who took back an account somebody had registered
with their address stayed locked out of what was shared with them.

## Email delivery

- `services/email.py` exposes a single `send_email` coroutine. The
  default `stub` provider logs the message at INFO — useful for dev and
  tests without a real MTA. Production ops set `BVP_EMAIL_PROVIDER` to
  route through SMTP / SES / SendGrid (not yet implemented).
- The reset URL is built from `BVP_PUBLIC_FRONTEND_URL`. Any deployment
  with a non-default frontend host must set this or users will receive
  `http://localhost:3000/...` links.
- Email body copy does **not** confirm whether the address has an
  account — see the template in `build_password_reset_email`.

## Rate limiting

- `services/rate_limit.SlidingWindowRateLimiter` is an in-process token
  window. Good enough to blunt reset-token harvesting against a single
  replica. A multi-worker / multi-replica deployment should migrate to
  a Redis-backed limiter; the call site (`_forgot_limiter.check(ip)`)
  does not need to change.
- Client IP is `client_ip()`, the origin decided by
  `middleware/client_origin.py` from `BVP_TRUSTED_PROXIES`; see
  [security-rate-limiting.md](./security-rate-limiting.md#whose-address-is-counted).
  It used to be the first `X-Forwarded-For` hop, which the client writes.

## What a successful reset does

1. Verifies the submitted token's SHA-256 hash exists, is not used, and
   is not expired.
2. Rehashes `new_password` with bcrypt (`auth/passwords.hash_password`)
   and overwrites `users.password_hash`.
3. Stamps `used_at = now()` on the consumed token **and** on every
   other outstanding reset token for that user.

## What it does *not* do (yet)

- JWT revocation. Existing access tokens issued before the reset remain
  valid until their natural expiry (`BVP_JWT_EXPIRES_SECONDS`, default
  24 h). A future `users.session_version` column — bumped on reset and
  compared inside `decode_token` — would close this gap. Until then,
  operators should shorten the JWT TTL in production and/or ship a
  server-side session table.
- Account lockout after repeated failed resets. Rate limiting by IP is
  the only throttle.
- Email signing / DKIM enforcement. Those are transport-layer concerns
  handled by the downstream email provider.

## Audit trail

- `password_reset_tokens.requested_ip` captures the IP that initiated
  the request. Reviewing "I never asked for a reset" reports starts
  there. Consider attaching `AuditLog` events in a follow-up change —
  the current migration keeps the table self-contained.
