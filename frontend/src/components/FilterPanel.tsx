"use client";

import { useTranslations } from "next-intl";
import { useRouter, useSearchParams } from "next/navigation";
import { type ReactNode, useCallback, useId, useState } from "react";

interface Props {
  search?: { value: string; onChange: (value: string | null) => void };
  /** How many filters differ from what the list shows by itself. */
  activeCount: number;
  onClear: () => void;
  /** Controls that are not filters (order, views, exports). */
  actions?: ReactNode;
  children: ReactNode;
}

/**
 * The one filter bar of every list over time. The search stays in sight and
 * the rest is folded: the clinical history alone showed 19 controls before
 * the first event, and a person looking for a visit had to read them all.
 * The count on the button keeps a folded filter from hiding rows silently.
 */
export default function FilterPanel({ search, activeCount, onClear, actions, children }: Props) {
  const t = useTranslations("filterPanel");
  const [open, setOpen] = useState(false);
  const panelId = useId();
  return (
    <div className="filters">
      <div className="filters__bar">
        {search && (
          <input
            type="search"
            className="filters__search"
            aria-label={t("search")}
            placeholder={t("search")}
            value={search.value}
            onChange={(e) => search.onChange(e.target.value || null)}
          />
        )}
        <button
          type="button"
          className="ghost"
          aria-expanded={open}
          aria-controls={panelId}
          onClick={() => setOpen((v) => !v)}
        >
          {activeCount > 0 ? t("openCount", { n: activeCount }) : t("open")}
        </button>
        {activeCount > 0 && (
          <button type="button" className="link-btn" onClick={onClear}>
            {t("clear")}
          </button>
        )}
        {actions && <div className="filters__actions">{actions}</div>}
      </div>
      <div id={panelId} className="filters__panel" hidden={!open}>
        {children}
      </div>
    </div>
  );
}

/** Takes the given filters out of the address, and leaves the rest of it alone. */
export function useClearParams(keys: readonly string[]): () => void {
  const router = useRouter();
  const searchParams = useSearchParams();
  return useCallback(() => {
    const next = new URLSearchParams(searchParams.toString());
    for (const key of keys) next.delete(key);
    router.replace(`?${next.toString()}`, { scroll: false });
  }, [keys, router, searchParams]);
}

export function FilterGroup({ label, children }: { label: string; children: ReactNode }) {
  return (
    <fieldset className="filters__group">
      <legend>{label}</legend>
      {children}
    </fieldset>
  );
}

export function FilterChip({
  active,
  label,
  onClick,
}: {
  active: boolean;
  label: string;
  onClick: () => void;
}) {
  return (
    <button type="button" className="filter-chip" aria-pressed={active} onClick={onClick}>
      {label}
    </button>
  );
}

export function FilterDates({
  label,
  from,
  to,
  onFrom,
  onTo,
}: {
  label: string;
  from: string | null;
  to: string | null;
  onFrom: (value: string | null) => void;
  onTo: (value: string | null) => void;
}) {
  const t = useTranslations("filterPanel");
  return (
    <FilterGroup label={label}>
      <label>
        {t("from")}
        <input type="date" value={from ?? ""} onChange={(e) => onFrom(e.target.value || null)} />
      </label>
      <label>
        {t("to")}
        <input type="date" value={to ?? ""} onChange={(e) => onTo(e.target.value || null)} />
      </label>
    </FilterGroup>
  );
}

/** Newest or oldest first, in words: an arrow alone said neither. */
export function SortSelect({
  sort,
  onChange,
}: {
  sort: "asc" | "desc";
  onChange: (value: string | null) => void;
}) {
  const t = useTranslations("filterPanel");
  return (
    <select
      aria-label={t("sort")}
      value={sort}
      onChange={(e) => onChange(e.target.value === "asc" ? "asc" : null)}
    >
      <option value="desc">{t("newest")}</option>
      <option value="asc">{t("oldest")}</option>
    </select>
  );
}
