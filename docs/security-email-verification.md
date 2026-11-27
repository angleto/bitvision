# Email verification

Registration previously accepted any email address without proof of
ownership, letting an attacker register under an address they do not
control (MEDIUM severity). This document describes the end-to-end flow
now in place and the knobs available to operators.

## Flow

Verifying an address and choosing the password of its account are one act,
done by whoever reads the mail. Until 2026-11-27 registration (and the claim
of a share link) took a password from whoever filled in the form, and the
mail only confirmed the address: somebody could register another person's
address with a password of their own, and the owner validated it by
clicking. That is a pre-account hijack, and it is what this flow closes.

1. `POST /api/auth/register` takes `{email, display_name}` and nothing
   else (an extra field, `password` included, is a 422). It answers
   `202 {"status": "check_your_mail"}` for every address, opens no
   session, and does its work after the response, in a session of its
   own, so neither the body nor the time says whether the address has an
   account:
   * a new address: `subjects` + `users` rows, `password_hash` NULL, and
     the mail below;
   * an address with a verified account: an `account_exists` mail ("you
     already have an account: sign in, or reset the password"); the
     account is not touched;
   * an address with an unverified account: the mail below again; the
     account is not touched.

   At most one of these mails per recipient every five minutes
   (`RECIPIENT_MAIL_INTERVAL` in `services/account_provisioning.py`),
   counted across registration, the share-link claim and the resend.
2. The mail carries `<BVP_FRONTEND_BASE_URL>/verify-email?token=<raw>`.
   * Raw token: `secrets.token_urlsafe(32)`; only `sha256(raw)` is stored
     in `email_verification_tokens.token_hash`.
   * TTL: `BVP_EMAIL_VERIFICATION_TTL_SECONDS` (default 24 hours).
3. The page `POST`s `{token}` to `/api/auth/verify-email`. That spends
   nothing (a mail scanner opening the link changes nothing) and answers
   one of:
   * `already_verified`: the address is proved and the link has done its
     job, or expired since. A success, and no session: a link that keeps
     signing people in would be a password that never expires. Answered
     before any password is asked for, and a verification link never sets
     the password of an address already proved (that is the reset's job).
   * `password_required`, with `email`: the page asks for the password.
   * `400 verification_link_invalid`, indistinguishable from each other: a
     token that never existed, an expired one on an address never
     verified, and a used one on an address that has changed since (the
     0048 trigger clears `email_verified_at` and spends the tokens on every
     address change).
4. The page `POST`s `{token, new_password}`. `services/mailbox_proof.py`
   then, in one transaction: sets the password (whatever the account had
   before is gone), marks the address verified, ends every credential
   that acts as the account (sessions, AI assistants with their secrets
   and agent tokens, the calendar feeds it created), spends every other
   reset, verification and MFA-enrolment link, and collects the
   invitations and pending share-link claims waiting on the mailbox.
   Because this is the first proof of the address, it also records the
   ToS and privacy acceptance, withdrawing any recorded at the form,
   which was given by whoever filled it in. Once the texts are in force
   that acceptance is a ticked box naming their versions
   (`accepted_terms`; see `docs/security-gdpr.md`), and without it the
   answer is `422 terms_acceptance_required` and nothing changes. Registration and the claim
   record no consent themselves. No proof, first or later, touches the
   second factor: the mailbox alone must not remove one. An admin made
   by `cli/admin.py create-user` is unverified with MFA enrolled, so
   removing it on a first proof would hand that admin to whoever holds
   the mailbox. Removing somebody else's factor is a recovery a person
   does after checking their identity. A JWT without `sid` (ADR 0022 grace)
   cannot be revoked by row and lives out its `exp`. The answer is `verified` with a session, unless the account
   signs in with more than a password (a second factor, an admin who must
   enrol one) or is suspended: then `verified` without `access_token`, and
   the page sends the person to sign in.
5. A password reset (`/api/auth/reset-password`) is the same act through
   the same function, so it also proves the address. `forgot-password`
   therefore serves an account with no password yet, except one that only
   ever signed in through the issuer.
6. If the link is lost or expires, `POST /api/auth/resend-verification`
   mails a fresh one, `202` whatever the address, after the response.

## Login gating

`BVP_REQUIRE_EMAIL_VERIFICATION` (default `false`) controls whether
login refuses unverified accounts.

* **Off** (default, dev convenience): verification still happens — the
  email is mailed, the endpoint works — but unverified users can log
  in. This preserves the existing dev bootstrap UX.
* **On** (recommended for production): `POST /api/auth/login` returns
  `403 email not verified` until the user clicks the link. The 403 is
  distinct from the 401 used for bad passwords so the client can
  surface an actionable error.

The JWT path is unchanged: once verified, the user receives exactly the
same token issuance as before (`issue_access_token`). Users who sign
in via an external OIDC issuer bypass this flow entirely because the
external IdP owns their email verification.

## Email sender

`bvphoenix.services.email` provides a tiny `EmailSender` protocol with
two built-ins:

* `DevEmailSender` — the default when `BVP_SMTP_HOST` is empty.
  Appends each message to `logs/dev_emails.eml` and echoes a one-line
  summary to stdout. This is what CI and `docker compose up` see.
* `SmtpEmailSender` — stdlib `smtplib` with STARTTLS. Configured via:
  * `BVP_SMTP_HOST`
  * `BVP_SMTP_PORT` (default 587)
  * `BVP_SMTP_USERNAME` / `BVP_SMTP_PASSWORD`
  * `BVP_SMTP_USE_TLS` (default true)
  * `BVP_SMTP_FROM_ADDRESS` / `BVP_SMTP_FROM_NAME`

Mail dispatch errors are logged and swallowed — the token remains
valid so the user can hit "resend".

## Threat model notes

* **Token enumeration** — 32-byte `token_urlsafe` gives ~256 bits of
  entropy, infeasible to brute force.
* **Stored-hash compromise** — a DB dump does not leak usable tokens;
  the raw value is SHA-256'd before insertion.
* **Account enumeration** — `/register`, `/resend-verification` and
  `/forgot-password` give one answer for every address, and give it
  before the address is looked up: they take no database session on the
  request path (pinned by a test), because the work that differs used to
  show in the timing. `/register` answered 409 on a known address until
  2026-11-27.
* **Pre-account hijack** — closed by step 4: no password chosen before the
  mailbox spoke survives it, and neither does any session.
* **Token reuse** — `used_at` is set in the same commit as the password
  and `email_verified_at`; a replay answers `already_verified`.
* **Link interception** — STARTTLS and a long random token limit the
  attack surface. Operators handling highly sensitive deployments
  should front the mail relay with DKIM/SPF and consider dropping the
  `access_token` out of the verify response (forcing a login step).
