// What a sign-in screen says when the server says no.
//
// The pages used to print the server's English sentence (``e.message``),
// so an Italian reader got "invalid credentials" or "rate limit exceeded:
// 5 per 1 minute", and a locked-out person could not tell a wrong password
// from a lockout. The server answers with stable codes; this is the one
// place that turns them into catalogue keys, for the login form and for
// the address SSO sends back (``/login?oidc_error=...``).
//
// Keys live under the ``login`` catalogue namespace.

import { ApiError, errorCode } from "@/lib/api";

export type LoginOutcome =
  /** Not an error: the account has a second factor; ask for the code. */
  | { kind: "mfa_required" }
  /** Right password, admin without a second factor: the enrolment link
   *  went to the account's address. */
  | { kind: "enrolment_mail_sent" }
  /** Right password, address not confirmed yet. */
  | { kind: "verify_required" }
  | { kind: "error"; key: LoginErrorKey };

export type LoginErrorKey =
  | "errorInvalidCredentials"
  | "errorInvalidTotp"
  | "errorLocked"
  | "errorRateLimited"
  | "errorAccountBlocked"
  | "errorGeneric";

function plainDetail(e: ApiError): string | null {
  const body = e.detail as { detail?: unknown } | null | undefined;
  return body && typeof body.detail === "string" ? body.detail : null;
}

export function loginOutcome(e: unknown): LoginOutcome {
  if (!(e instanceof ApiError)) return { kind: "error", key: "errorGeneric" };
  const code = errorCode(e);
  const detail = plainDetail(e);
  if (e.status === 401) {
    if (detail === "mfa_required") return { kind: "mfa_required" };
    if (detail === "invalid_totp") return { kind: "error", key: "errorInvalidTotp" };
    return { kind: "error", key: "errorInvalidCredentials" };
  }
  if (e.status === 423) return { kind: "error", key: "errorLocked" };
  if (e.status === 429) return { kind: "error", key: "errorRateLimited" };
  if (code === "mfa_enrolment_required") return { kind: "enrolment_mail_sent" };
  if (code === "email_not_verified") return { kind: "verify_required" };
  if (code === "account_blocked") return { kind: "error", key: "errorAccountBlocked" };
  return { kind: "error", key: "errorGeneric" };
}

/** ``oidc_error`` codes the SSO callback redirects with
 * (``backend/src/bvphoenix/auth/oidc.py``), and the key that says each. */
const OIDC_ERRORS: Record<string, string> = {
  unavailable: "oidcUnavailable",
  state: "oidcRetry",
  exchange: "oidcRetry",
  invalid_token: "oidcRetry",
  denied: "oidcDenied",
  email_missing: "oidcEmailMissing",
  email_unverified: "oidcEmailUnverified",
  identity_conflict: "oidcIdentityConflict",
  account_blocked: "errorAccountBlocked",
  mfa_use_password: "oidcUsePassword",
  mfa_enrolment_link_sent: "oidcEnrolmentMailSent",
};

/** Catalogue key for an ``oidc_error`` code; an unknown code still says
 * something, never nothing. */
export function oidcErrorKey(code: string | null): string | null {
  if (!code) return null;
  return OIDC_ERRORS[code] ?? "oidcRetry";
}

export const OIDC_ERROR_KEYS = [...new Set(Object.values(OIDC_ERRORS))];
