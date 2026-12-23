import type { ShareLink } from "@/lib/api";
import { byAttention, liveLinksMadeBy, shareLinkState } from "@/lib/shareLinks";
import { describe, expect, it } from "vitest";

const NOW = new Date("2026-12-23T12:00:00Z");

function link(over: Partial<ShareLink>): ShareLink {
  return {
    id: "l",
    grantor_subject_id: "ann",
    created_at: "2026-12-01T00:00:00Z",
    expires_at: "2099-01-01T00:00:00Z",
    revoked: false,
    revoked_at: null,
    ...over,
  } as ShareLink;
}

describe("shareLinkState", () => {
  it("says stopped before expired: the person who stopped it looks for that word", () => {
    const past = "2026-01-01T00:00:00Z";
    expect(shareLinkState(link({ revoked: true, expires_at: past }), NOW)).toBe("stopped");
    expect(shareLinkState(link({ expires_at: past }), NOW)).toBe("expired");
    expect(shareLinkState(link({ expires_at: null }), NOW)).toBe("active");
  });
});

describe("byAttention", () => {
  it("puts the links that never end first and the ones already over last", () => {
    const over = link({ id: "over", revoked: true });
    const soon = link({ id: "soon", expires_at: "2098-01-01T00:00:00Z" });
    const later = link({ id: "later" });
    const never = link({ id: "never", expires_at: null });
    expect([over, later, soon, never].sort(byAttention).map((l) => l.id)).toEqual([
      "never",
      "soon",
      "later",
      "over",
    ]);
  });
});

describe("liveLinksMadeBy", () => {
  // Taking somebody off a record offers to stop the links they had made: a
  // link that is already over, or somebody else's, must not be offered.
  it("keeps only that person's links that still open the record", () => {
    const links = [
      link({ id: "hers" }),
      link({ id: "hers-stopped", revoked: true }),
      link({ id: "his", grantor_subject_id: "bob" }),
    ];
    expect(liveLinksMadeBy(links, "ann").map((l) => l.id)).toEqual(["hers"]);
    expect(liveLinksMadeBy(links, null)).toEqual([]);
  });
});
