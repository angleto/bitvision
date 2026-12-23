import type { ShareLink } from "@/lib/api";

export type ShareLinkState = "active" | "expired" | "stopped";

type Dated = Pick<ShareLink, "revoked" | "revoked_at" | "expires_at">;

export function shareLinkState(link: Dated, now: Date = new Date()): ShareLinkState {
  if (link.revoked || link.revoked_at) return "stopped";
  if (link.expires_at && new Date(link.expires_at) < now) return "expired";
  return "active";
}

/** The archive behind the link is still being built by a worker. */
export function isPreparing(link: Pick<ShareLink, "prepared_status">): boolean {
  return link.prepared_status === "queued" || link.prepared_status === "running";
}

/**
 * What needs a look first: links that never end, then the live ones by how
 * soon they end, then the ones already over, newest first.
 */
export function byAttention(a: ShareLink, b: ShareLink): number {
  const aOver = shareLinkState(a) !== "active";
  const bOver = shareLinkState(b) !== "active";
  if (aOver !== bOver) return aOver ? 1 : -1;
  if (aOver) return Date.parse(b.created_at) - Date.parse(a.created_at);
  const end = (l: ShareLink) => (l.expires_at ? Date.parse(l.expires_at) : 0);
  return end(a) - end(b) || Date.parse(b.created_at) - Date.parse(a.created_at);
}

/** The links on a record that ``subjectId`` made and that still open it. */
export function liveLinksMadeBy(links: ShareLink[], subjectId: string | null | undefined) {
  if (!subjectId) return [];
  return links.filter((l) => l.grantor_subject_id === subjectId && shareLinkState(l) === "active");
}
