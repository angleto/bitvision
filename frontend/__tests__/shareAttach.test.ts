// The guest-session sign-in must say WHY attaching a shared link failed:
// the redirect it replaces swallowed every refusal. Bodies below are the
// ones the backend sends (problem details; the share routes' dict detail
// lifted to the top level), so the mapping is pinned to the wire shape.

import { describe, expect, it } from "vitest";

import { ApiError } from "@/lib/api";
import { shareAttachOutcome } from "@/lib/shareAttach";

const problem = (status: number, slug: string, detail: string) =>
  new ApiError(status, { type: `https://bitvision.example/errors/${slug}`, status, detail });

describe("shareAttachOutcome", () => {
  it("treats a missing second factor as a request for the code, not an error", () => {
    expect(shareAttachOutcome(problem(401, "unauthorized", "mfa_required"))).toBe("mfa_required");
  });

  it.each([
    [problem(401, "unauthorized", "invalid credentials"), "errCredentials"],
    [problem(401, "unauthorized", "invalid_totp"), "errTotp"],
    [problem(423, "login_locked", "too many failed sign-in attempts"), "errLocked"],
    [problem(429, "too_many_requests", "rate limit exceeded: 5 per 1 minute"), "errRateLimited"],
    [problem(403, "share_recipient_mismatch", "addressed elsewhere"), "errRecipientMismatch"],
    [problem(403, "email_not_verified", "verify first"), "errEmailNotVerified"],
    [problem(403, "account_blocked", "suspended"), "errAccountBlocked"],
    [problem(403, "forbidden", "mfa_enrolment_required"), "errMfaEnrolment"],
    [problem(409, "conflict", "this link is already attached to an account"), "errAlreadyAttached"],
    [problem(500, "internal", "boom"), "errGeneric"],
  ])("maps %o to %s", (err, key) => {
    expect(shareAttachOutcome(err)).toBe(key);
  });

  it("falls back for something that is not an API error", () => {
    expect(shareAttachOutcome(new Error("network down"))).toBe("errGeneric");
  });
});
