import { describe, expect, it } from "vitest";

import { ageOn } from "@/lib/age";
import { initials } from "@/lib/initials";

// The record header used to subtract the two years, so on 81efef7 a person
// born on 31 December 1958 read as 68 on 22 December 2026.
describe("ageOn", () => {
  it("does not count a birthday that has not come yet", () => {
    expect(ageOn("1958-12-31", new Date(2026, 11, 22))).toBe(67);
    expect(ageOn("1958-12-22", new Date(2026, 11, 22))).toBe(68);
    expect(ageOn("1958-03-04", new Date(2026, 11, 22))).toBe(68);
  });
});

describe("initials", () => {
  it("takes the first and the last word", () => {
    expect(initials("  Maria Anna  Prova ")).toBe("MP");
    expect(initials("Prova")).toBe("P");
    expect(initials(null)).toBe("?");
  });
});
