// Which sentence of the catalogue a refusal gets (``apiError`` namespace).

/** Statuses whose sentence says too little alone: the server's own words
 *  name the field or the conflict, so they follow in brackets. */
const NEEDS_DETAIL = new Set([400, 409, 422]);

export interface Refusal {
  status: number;
  code: string | null;
  detail: string | null;
  /** The codes and statuses the catalogue has a sentence for. */
  codes: object;
  statuses: object;
}

export function apiErrorSentence(
  { status, code, detail, codes, statuses }: Refusal,
  t: (key: string, values?: Record<string, string>) => string,
): string {
  if (code !== null && Object.hasOwn(codes, code)) return t(`code.${code}`);
  const message = t(`status.${Object.hasOwn(statuses, status) ? status : "other"}`);
  return detail && NEEDS_DETAIL.has(status) ? t("withDetail", { message, detail }) : message;
}
