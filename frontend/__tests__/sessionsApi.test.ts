// sessionsApi.setPolicy wire contract. Lengthening the session policy
// costs the password (backend api/me_sessions.py answers 403
// ``password_required`` without it). The client used to send only the
// policy, so the settings page could never lengthen a session: every
// attempt was a 403 shown as raw English. Wire-level check (stub global
// fetch), no DOM, so it stays in the node harness.

import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import { errorCode, sessionsApi } from "@/lib/api";

let bodies: unknown[];
let nextResponse: { status: number; body: unknown };

beforeEach(() => {
  bodies = [];
  nextResponse = { status: 200, body: { sessions: [], policy: "standard" } };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (_url: string, init: RequestInit = {}) => {
      bodies.push(init.body ? JSON.parse(String(init.body)) : null);
      return new Response(JSON.stringify(nextResponse.body), {
        status: nextResponse.status,
        headers: { "content-type": "application/problem+json" },
      });
    }),
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("sessionsApi.setPolicy", () => {
  test("shortening sends the policy alone", async () => {
    await sessionsApi.setPolicy("standard");
    expect(bodies).toEqual([{ policy: "standard" }]);
  });

  test("lengthening sends the password the page asked for", async () => {
    await sessionsApi.setPolicy("persistent", "correct-horse");
    expect(bodies).toEqual([{ policy: "persistent", current_password: "correct-horse" }]);
  });

  test("the 403 that asks for the password is recognisable by its slug", async () => {
    nextResponse = {
      status: 403,
      body: {
        type: "https://bvphoenix.dev/problems/password_required",
        title: "Forbidden",
        status: 403,
        detail: "confirm your password to make logins last longer",
      },
    };
    const err = await sessionsApi.setPolicy("persistent").catch((e: unknown) => e);
    expect(errorCode(err)).toBe("password_required");
  });
});
