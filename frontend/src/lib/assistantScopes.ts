// Which permissions start switched on when a person configures an
// assistant. Pure, so it is tested without rendering.

// Default-on set for a new assistant: reading the patient, the imaging,
// the events and the reports, and drafting events and reports. Granular
// write scopes (tags, study/series metadata) are off by default and the
// person opts in. ``danger`` scopes are never on by default and need a
// confirmation when switched on.
export const DEFAULT_ON_SCOPES: ReadonlySet<string> = new Set([
  "patients:read",
  "imaging:read",
  "events:read",
  "reports:read",
  "events:write",
  "reports:write",
]);

/** The permissions the consent page starts from.
 *
 *  A reconnection starts from what this person already granted. A first
 *  connection starts from the defaults, narrowed by what the host asked
 *  for: a request can take a default away and never switch on anything
 *  else. The MCP SDK asks for every scope the server advertises, so
 *  preselecting the request granted 14 dangerous permissions with no
 *  confirmation (measured in the browser on 72a4bef). */
export function initialConsentScopes(
  granted: readonly string[] | null,
  requested: readonly string[],
): ReadonlySet<string> {
  if (granted) return new Set(granted);
  if (requested.length === 0) return DEFAULT_ON_SCOPES;
  return new Set(requested.filter((s) => DEFAULT_ON_SCOPES.has(s)));
}
