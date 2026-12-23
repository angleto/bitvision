import { existsSync, readFileSync, readdirSync } from "node:fs";
import { dirname, join, relative, resolve } from "node:path";

import { describe, expect, it } from "vitest";

/**
 * Text sizes come from the type scale of ``globals.css`` everywhere but in the
 * image viewer and the administration, which are dense by nature and have not
 * been moved to it. Which files those are is read from the imports: a component
 * that a record's pages reach is held to the scale without being listed here.
 */

const SRC = resolve(__dirname, "../src");
const APART = ["app/viewer", "app/admin"];

const files = readdirSync(SRC, { recursive: true, encoding: "utf8" })
  .filter((f) => /\.tsx?$/.test(f))
  .map((f) => join(SRC, f));

function imported(file: string): string[] {
  const found: string[] = [];
  for (const [, name] of readFileSync(file, "utf8").matchAll(
    /(?:from|import)\s*\(?\s*["']([^"']+)["']/g,
  )) {
    const base = name.startsWith("@/")
      ? join(SRC, name.slice(2))
      : name.startsWith(".")
        ? resolve(dirname(file), name)
        : null;
    const hit = base && [".tsx", ".ts", "/index.ts"].map((e) => base + e).find(existsSync);
    if (hit) found.push(hit);
  }
  return found;
}

function reached(): Set<string> {
  const seen = new Set<string>();
  const queue = files.filter((f) => {
    const path = relative(SRC, f);
    return path.startsWith("app/") && !APART.some((a) => path.startsWith(a));
  });
  for (let f = queue.pop(); f; f = queue.pop()) {
    if (seen.has(f)) continue;
    seen.add(f);
    queue.push(...imported(f));
  }
  return seen;
}

// A number, or a quoted length: ``fontSize: 12``, ``fontSize="0.7rem"``.
const LITERAL = /fontSize(?::|=)[^,;}\n]*?["'{\s][\d.]+(?:rem|em|px)?["'}\s,]/;

describe("text sizes", () => {
  it("are taken from the type scale wherever a record's pages reach", () => {
    const pages = reached();
    expect([...pages].map((f) => relative(SRC, f))).toContain("components/PatientMemo.tsx");
    const own = [...pages].flatMap((f) =>
      readFileSync(f, "utf8")
        .split("\n")
        .filter((l) => LITERAL.test(l))
        .map((l) => `${relative(SRC, f)}: ${l.trim()}`),
    );
    expect(own).toEqual([]);
  });

  it("never go below 14px at the browser's own size", () => {
    const css = readFileSync(join(SRC, "app/globals.css"), "utf8");
    const steps = [...css.matchAll(/--bv-t-\w+:\s*([\d.]+)rem/g)].map((m) => Number(m[1]) * 16);
    expect(steps.length).toBeGreaterThan(0);
    expect(Math.min(...steps)).toBeGreaterThanOrEqual(14);
    // A size on the root in px would shut out the one chosen in the browser.
    expect(css).not.toMatch(/html[^{}]*\{[^}]*font-size:\s*[\d.]+px/);
  });
});
