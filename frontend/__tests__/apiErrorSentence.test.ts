import { afterEach, describe, expect, it } from "vitest";

import en from "../messages/en.json";
import it_ from "../messages/it.json";
import { ApiError, setApiErrorText } from "../src/lib/api";
import { apiErrorSentence } from "../src/lib/apiErrorSentence";

const problem = (status: number, slug: string, detail: string) => ({
  type: `https://bitvision.example/errors/${slug}`,
  status,
  detail,
});

function speak(catalogue: typeof it_) {
  const { code: codes, status: statuses, withDetail } = catalogue.apiError;
  setApiErrorText((status, code, detail) =>
    apiErrorSentence({ status, code, detail, codes, statuses }, (key, values) => {
      if (key === "withDetail") {
        return withDetail
          .replace("{message}", values?.message ?? "")
          .replace("{detail}", values?.detail ?? "");
      }
      const [group, name] = key.split(".") as ["code" | "status", string];
      return (catalogue.apiError[group] as Record<string, string>)[name];
    }),
  );
}

afterEach(() => setApiErrorText(null));

describe("what a refusal says", () => {
  it("is the catalogue's sentence for a known code, in the page's language", () => {
    const body = problem(403, "access_level_too_low", "your access does not include this");
    speak(it_);
    expect(new ApiError(403, body).message).toBe(it_.apiError.code.access_level_too_low);
    speak(en as typeof it_);
    expect(new ApiError(403, body).message).toBe(en.apiError.code.access_level_too_low);
  });

  it("never shows the server's English for a status that explains itself", () => {
    speak(it_);
    expect(new ApiError(404, problem(404, "not_found", "folder not found")).message).toBe(
      it_.apiError.status["404"],
    );
    expect(new ApiError(502, "Bad Gateway").message).toBe(it_.apiError.status.other);
  });

  it("keeps the server's words where they name what is wrong, and always on detail", () => {
    speak(it_);
    const body = problem(422, "invalid_plane", "plane must be axial");
    const e = new ApiError(422, body);
    expect(e.message).toBe(`${it_.apiError.status["422"]} (plane must be axial)`);
    expect(e.detail).toBe(body);
  });

  it("is the server's own text before a catalogue is given", () => {
    expect(new ApiError(404, problem(404, "not_found", "folder not found")).message).toBe(
      "folder not found",
    );
  });
});
