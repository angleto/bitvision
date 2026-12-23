/** One or two capital letters standing for a person's name in an avatar. */
export function initials(name: string | null | undefined): string {
  const words = (name ?? "").trim().split(/\s+/).filter(Boolean);
  if (words.length === 0) return "?";
  const picked = words.length === 1 ? [words[0]] : [words[0], words[words.length - 1]];
  // Spread, not [0]: a name may start with a character outside the BMP.
  return picked.map((w) => [...w][0].toLocaleUpperCase()).join("");
}
