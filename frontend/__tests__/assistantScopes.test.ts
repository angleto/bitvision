import { readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

import { DEFAULT_ON_SCOPES, initialConsentScopes } from "@/lib/assistantScopes";

describe("what the consent page preselects", () => {
  // Observed failing with the request preselected as it was on 72a4bef.
  it("never switches on more than the defaults on a first connection", () => {
    const everything = ["admin:embeddings", "patients:write", "tags:write", ...DEFAULT_ON_SCOPES];
    expect(initialConsentScopes(null, everything)).toEqual(new Set(DEFAULT_ON_SCOPES));
  });

  it("narrows the defaults to what the host asked for", () => {
    expect(initialConsentScopes(null, ["patients:read"])).toEqual(new Set(["patients:read"]));
    expect(initialConsentScopes(null, ["patients:write"])).toEqual(new Set());
  });

  it("uses the defaults when the host asked for nothing", () => {
    expect(initialConsentScopes(null, [])).toEqual(new Set(DEFAULT_ON_SCOPES));
  });

  it("starts a reconnection from what the person granted before", () => {
    expect(initialConsentScopes(["patients:write"], ["patients:read"])).toEqual(
      new Set(["patients:write"]),
    );
  });

  it("has no dangerous permission among the defaults", () => {
    const catalogue = readFileSync(
      path.resolve(__dirname, "../../backend/src/bvphoenix/auth/agent_scopes.py"),
      "utf8",
    );
    for (const scope of DEFAULT_ON_SCOPES) {
      const entry = catalogue.split("ScopeDef(").find((e) => e.trim().startsWith(`"${scope}"`));
      expect(entry, `${scope} is in the catalogue`).toBeDefined();
      expect(entry, scope).not.toMatch(/(sensitive|human_only)=True/);
    }
  });
});
