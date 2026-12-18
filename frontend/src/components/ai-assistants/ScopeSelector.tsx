"use client";

// The permission selector for an AI assistant, used wherever a person
// decides what an assistant may do: creating one, editing one, and
// approving a connection on the consent page. One implementation, so
// the dangerous-scope confirmation and the defaults cannot differ
// between the three.

import { useTranslations } from "next-intl";
import { useCallback, useEffect, useMemo, useState } from "react";

import { useModal } from "@/components/ModalHost";
import { type ScopeCatalogEntry, aiAssistantsApi } from "@/lib/api";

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

const CATEGORY_ORDER: Array<ScopeCatalogEntry["category"]> = ["read", "write", "danger"];

const CATEGORY_ACCENT: Record<ScopeCatalogEntry["category"], string> = {
  read: "var(--bv-success)",
  write: "var(--bv-warning)",
  danger: "var(--bv-danger)",
};

export interface ScopeSelection {
  catalog: ScopeCatalogEntry[] | null;
  perms: Record<string, boolean>;
  selected: string[];
  toggle: (entry: ScopeCatalogEntry, next: boolean) => Promise<void>;
  selectAll: () => Promise<void>;
  clearAll: () => void;
}

/** Load the scope catalogue and hold a selection over it, starting from
 *  ``initiallySelected``. If the catalogue cannot be loaded the
 *  selection falls back to ``initiallySelected`` alone, all on, so the
 *  form stays usable. */
export function useScopeSelection(initiallySelected: ReadonlySet<string>): ScopeSelection {
  const t = useTranslations("aiShare");
  const modal = useModal();
  const [catalog, setCatalog] = useState<ScopeCatalogEntry[] | null>(null);
  const [perms, setPerms] = useState<Record<string, boolean>>({});

  useEffect(() => {
    let cancelled = false;
    aiAssistantsApi
      .scopeCatalog()
      .then((entries) => {
        if (cancelled) return;
        setCatalog(entries);
        setPerms(Object.fromEntries(entries.map((e) => [e.key, initiallySelected.has(e.key)])));
      })
      .catch(() => {
        if (cancelled) return;
        const fallback: ScopeCatalogEntry[] = [...initiallySelected].map((k) => ({
          key: k,
          category: "read",
          label: k,
          description: "",
          dangerous: false,
          enforced: false,
        }));
        setCatalog(fallback);
        setPerms(Object.fromEntries(fallback.map((e) => [e.key, true])));
      });
    return () => {
      cancelled = true;
    };
  }, [initiallySelected]);

  const toggle = useCallback(
    async (entry: ScopeCatalogEntry, next: boolean) => {
      if (next && entry.dangerous) {
        const ok = await modal.confirm({
          message: t("dangerousScopeConfirm", { label: entry.label }),
          destructive: true,
          confirmLabel: t("dangerousScopeConfirmYes"),
        });
        if (!ok) return;
      }
      setPerms((prev) => ({ ...prev, [entry.key]: next }));
    },
    [modal, t],
  );

  const selectAll = useCallback(async () => {
    if (!catalog) return;
    const dangerCount = catalog.filter((e) => e.dangerous).length;
    if (dangerCount > 0) {
      const ok = await modal.confirm({
        message: t("selectAllConfirm", { dangerCount }),
        destructive: true,
        confirmLabel: t("selectAllConfirmYes"),
      });
      if (!ok) return;
    }
    setPerms(Object.fromEntries(catalog.map((e) => [e.key, true])));
  }, [catalog, modal, t]);

  const clearAll = useCallback(() => {
    if (!catalog) return;
    setPerms(Object.fromEntries(catalog.map((e) => [e.key, false])));
  }, [catalog]);

  const selected = useMemo(
    () => (catalog ?? []).filter((e) => perms[e.key]).map((e) => e.key),
    [catalog, perms],
  );

  return { catalog, perms, selected, toggle, selectAll, clearAll };
}

export function ScopeSelector({ selection }: { selection: ScopeSelection }) {
  const t = useTranslations("aiShare");
  const { catalog, perms, selected, toggle, selectAll, clearAll } = selection;

  const grouped = useMemo(() => {
    if (!catalog) return null;
    const out = new Map<ScopeCatalogEntry["category"], ScopeCatalogEntry[]>();
    for (const cat of CATEGORY_ORDER) out.set(cat, []);
    for (const entry of catalog) out.get(entry.category)?.push(entry);
    return out;
  }, [catalog]);

  return (
    <fieldset style={{ marginTop: "var(--bv-s-3)", border: "none", padding: 0 }}>
      <legend className="meta" style={{ width: "100%" }}>
        <div
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: "var(--bv-s-2)",
            flexWrap: "wrap",
          }}
        >
          <span>
            {t("permissions")}
            {catalog && (
              <span className="meta" style={{ marginLeft: "var(--bv-s-2)", fontSize: "0.75rem" }}>
                {t("scopesSelected", { selected: selected.length, total: catalog.length })}
              </span>
            )}
          </span>
          {catalog && (
            <span style={{ display: "flex", gap: "var(--bv-s-2)" }}>
              <button
                type="button"
                className="ghost"
                onClick={selectAll}
                style={{ fontSize: "0.78rem" }}
              >
                {t("selectAllScopes")}
              </button>
              <button
                type="button"
                className="ghost"
                onClick={clearAll}
                style={{ fontSize: "0.78rem" }}
              >
                {t("clearAllScopes")}
              </button>
            </span>
          )}
        </div>
      </legend>
      {!grouped && <p className="meta">{t("loadingScopes")}</p>}
      {grouped &&
        CATEGORY_ORDER.map((cat) => {
          const entries = grouped.get(cat) ?? [];
          if (entries.length === 0) return null;
          return (
            <div
              key={cat}
              style={{
                marginTop: "var(--bv-s-2)",
                padding: "var(--bv-s-2) var(--bv-s-3)",
                borderLeft: `3px solid ${CATEGORY_ACCENT[cat]}`,
                background: cat === "danger" ? "var(--bv-danger-soft)" : "transparent",
              }}
            >
              <div
                className="meta"
                style={{
                  fontSize: "0.75rem",
                  textTransform: "uppercase",
                  marginBottom: "var(--bv-s-1)",
                }}
              >
                {t(`scopeCategory_${cat}`)}
              </div>
              {entries.map((entry) => (
                <label
                  key={entry.key}
                  style={{
                    display: "flex",
                    alignItems: "flex-start",
                    gap: "var(--bv-s-2)",
                    padding: "var(--bv-s-1) 0",
                  }}
                >
                  <input
                    type="checkbox"
                    checked={!!perms[entry.key]}
                    onChange={(e) => toggle(entry, e.target.checked)}
                    style={{ marginTop: "var(--bv-s-1)" }}
                  />
                  <div>
                    <div>
                      <strong>{entry.label}</strong>{" "}
                      <code style={{ fontSize: "0.75rem", color: "var(--bv-muted)" }}>
                        {entry.key}
                      </code>
                    </div>
                    {entry.description && (
                      <div className="meta" style={{ fontSize: "0.78rem" }}>
                        {entry.description}
                      </div>
                    )}
                  </div>
                </label>
              ))}
            </div>
          );
        })}
    </fieldset>
  );
}
