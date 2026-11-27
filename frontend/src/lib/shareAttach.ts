// What to tell somebody whose attempt to keep a shared link's access on
// their account failed. One mapping for the guest-session sign-in
// (``/api/share-sessions/attach``) and for the bind that follows a login,
// so the two never disagree about what a refusal means.
//
// Returns a key under the ``shareAttach`` catalogue namespace, or
// ``"mfa_required"``, which is not an error: the server is asking for the
// second factor, and the form shows the code field instead of a message.

import { ApiError, errorCode } from "@/lib/api";

export type ShareAttachOutcome =
  | "mfa_required"
  | "errCredentials"
  | "errTotp"
  | "errLocked"
  | "errRateLimited"
  | "errRecipientMismatch"
  | "errEmailNotVerified"
  | "errMfaEnrolment"
  | "errAccountBlocked"
  | "errAlreadyAttached"
  | "errGeneric";

function plainDetail(e: ApiError): string | null {
  const body = e.detail as { detail?: unknown } | null | undefined;
  return body && typeof body.detail === "string" ? body.detail : null;
}

export function shareAttachOutcome(e: unknown): ShareAttachOutcome {
  if (!(e instanceof ApiError)) return "errGeneric";
  const detail = plainDetail(e);
  const code = errorCode(e);
  switch (e.status) {
    case 401:
      if (detail === "mfa_required") return "mfa_required";
      if (detail === "invalid_totp") return "errTotp";
      return "errCredentials";
    case 423:
      return "errLocked";
    case 429:
      return "errRateLimited";
    case 409:
      return "errAlreadyAttached";
    case 403:
      if (code === "share_recipient_mismatch") return "errRecipientMismatch";
      if (code === "email_not_verified") return "errEmailNotVerified";
      if (code === "account_blocked") return "errAccountBlocked";
      if (detail === "mfa_enrolment_required") return "errMfaEnrolment";
      return "errGeneric";
    default:
      return "errGeneric";
  }
}
