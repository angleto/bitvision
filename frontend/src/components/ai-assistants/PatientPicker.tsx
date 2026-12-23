"use client";

// Search for a patient to share with an AI assistant. Lists only the
// patients the person can reach (the patients API applies their grants).

import { useTranslations } from "next-intl";
import { useEffect, useState } from "react";

import { patientsApi } from "@/lib/api";

export function PatientPicker({
  excludeIds,
  onPick,
  onCancel,
}: {
  excludeIds: Set<string>;
  onPick: (patientId: string) => void;
  onCancel: () => void;
}) {
  const t = useTranslations("aiShare");
  const [q, setQ] = useState("");
  const [results, setResults] = useState<{ id: string; display_name: string }[]>([]);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let cancelled = false;
    const id = setTimeout(async () => {
      if (q.trim().length < 2) {
        setResults([]);
        return;
      }
      setBusy(true);
      try {
        const resp = await patientsApi.list({ q: q.trim(), scope: "all" });
        if (!cancelled) {
          setResults(
            resp.items
              .filter((p) => !excludeIds.has(p.id))
              .map((p) => ({ id: p.id, display_name: p.display_name })),
          );
        }
      } finally {
        if (!cancelled) setBusy(false);
      }
    }, 200);
    return () => {
      cancelled = true;
      clearTimeout(id);
    };
  }, [q, excludeIds]);

  return (
    <div style={{ marginTop: "0.5rem" }}>
      <div style={{ display: "flex", gap: "0.4rem" }}>
        <input
          // biome-ignore lint/a11y/noAutofocus: picker mounts when the user clicks "add patient"; focus is the intentional continuation of that click.
          autoFocus
          value={q}
          onChange={(e) => setQ(e.target.value)}
          placeholder={t("addPatientPicker")}
          style={{ flex: 1 }}
        />
        <button type="button" className="ghost" onClick={onCancel}>
          {t("cancel")}
        </button>
      </div>
      {q.trim().length >= 2 && !busy && results.length === 0 && (
        <p className="meta" style={{ fontSize: "var(--bv-t-xs)", marginTop: "0.3rem" }}>
          {t("noPatientMatches")}
        </p>
      )}
      {results.map((r) => (
        <button
          key={r.id}
          type="button"
          className="ghost"
          onClick={() => onPick(r.id)}
          style={{
            display: "block",
            width: "100%",
            textAlign: "left",
            padding: "0.3rem 0.5rem",
            marginTop: "0.2rem",
            fontSize: "var(--bv-t-xs)",
          }}
        >
          {r.display_name}
        </button>
      ))}
    </div>
  );
}
