// The sign-in screens say what went wrong in the reader's language, from
// the server's stable codes, instead of printing its English sentence.
// Bodies below are the ones the backend sends (problem details), so the
// mapping is pinned to the wire shape; and every key it can return must
// exist in both catalogues, or the screen shows the key itself.

import { describe, expect, it } from "vitest";

import { ApiError } from "@/lib/api";
import { OIDC_ERROR_KEYS, loginOutcome, oidcErrorKey } from "@/lib/authErrors";
import en from "../messages/en.json";
import it_ from "../messages/it.json";

const problem = (status: number, slug: string, detail: string) =>
  new ApiError(status, { type: `https://bitvision.example/errors/${slug}`, status, detail });

describe("loginOutcome", () => {
  it.each([
    [problem(401, "unauthorized", "mfa_required"), { kind: "mfa_required" }],
    [problem(403, "mfa_enrolment_required", "set it up"), { kind: "enrolment_mail_sent" }],
    [problem(403, "email_not_verified", "verify first"), { kind: "verify_required" }],
    [
      problem(401, "invalid_credentials", "invalid email or password"),
      { kind: "error", key: "errorInvalidCredentials" },
    ],
    [problem(401, "unauthorized", "invalid_totp"), { kind: "error", key: "errorInvalidTotp" }],
    [problem(423, "login_locked", "too many"), { kind: "error", key: "errorLocked" }],
    [
      problem(429, "too_many_requests", "rate limit exceeded: 5 per 1 minute"),
      { kind: "error", key: "errorRateLimited" },
    ],
    [problem(403, "account_blocked", "suspended"), { kind: "error", key: "errorAccountBlocked" }],
    [problem(500, "internal", "boom"), { kind: "error", key: "errorGeneric" }],
  ])("maps %o", (err, outcome) => {
    expect(loginOutcome(err)).toEqual(outcome);
  });

  it("falls back for something that is not an API error", () => {
    expect(loginOutcome(new Error("network down"))).toEqual({ kind: "error", key: "errorGeneric" });
  });
});

describe("oidcErrorKey", () => {
  it("says nothing when there is no error", () => {
    expect(oidcErrorKey(null)).toBeNull();
  });

  it("still says something for a code it does not know", () => {
    expect(oidcErrorKey("something_new")).toBe("oidcRetry");
  });
});

describe("catalogues", () => {
  const keys = [
    "errorInvalidCredentials",
    "errorInvalidTotp",
    "errorLocked",
    "errorRateLimited",
    "errorAccountBlocked",
    "errorGeneric",
    "ssoButton",
    ...OIDC_ERROR_KEYS,
  ];
  it.each([
    ["it", it_],
    ["en", en],
  ])("%s has every key the login screen can show", (_name, catalogue) => {
    const login = (catalogue as unknown as { login: Record<string, string> }).login;
    for (const key of keys) {
      expect(login[key], key).toBeTruthy();
    }
  });
});
