"use client";

import { useTranslations } from "next-intl";
import dynamic from "next/dynamic";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Suspense, useEffect, useMemo, useState } from "react";

import type { ComparisonPane } from "@/components/ComparisonLayout";
import SeriesPicker from "@/components/SeriesPicker";
import { ApiError, studiesApi } from "@/lib/api";

const ComparisonLayout = dynamic(() => import("@/components/ComparisonLayout"), {
  ssr: false,
  loading: () => <LayoutLoading />,
});

function LayoutLoading() {
  const t = useTranslations("seriesCompare");
  return <div style={{ padding: "2rem", color: "#bbb" }}>{t("layoutLoading")}</div>;
}

const MAX_PANES = 4;
type Axis = "axial" | "sagittal" | "coronal";

export default function ComparePage() {
  const t = useTranslations("seriesCompare");
  return (
    <Suspense
      fallback={
        <main>
          <p className="meta">{t("loading")}</p>
        </main>
      }
    >
      <CompareView />
    </Suspense>
  );
}

function CompareView() {
  const t = useTranslations("seriesCompare");
  const search = useSearchParams();
  const [panes, setPanes] = useState<ComparisonPane[]>([]);
  const [pickerOpen, setPickerOpen] = useState(false);
  const [syncScroll, setSyncScroll] = useState(false);
  const [syncWL, setSyncWL] = useState(false);
  const [axis, setAxis] = useState<Axis>("axial");

  // ?left, ?right, and ?s all feed the same list; left/right are just a
  // naming convention for the 2-pane (new vs prior) case.
  const initialIds = useMemo(() => {
    const ids: string[] = [];
    const collect = (key: string) => {
      for (const v of search.getAll(key)) if (v) ids.push(v);
    };
    collect("left");
    collect("right");
    collect("s");
    // Dedupe while preserving order.
    const seen = new Set<string>();
    const out: string[] = [];
    for (const id of ids) {
      if (seen.has(id)) continue;
      seen.add(id);
      out.push(id);
    }
    return out.slice(0, MAX_PANES);
  }, [search]);

  useEffect(() => {
    let cancelled = false;
    if (initialIds.length === 0) {
      setPanes([]);
      return;
    }
    Promise.all(
      initialIds.map((id) =>
        studiesApi
          .series(id)
          .then((s) => ({
            seriesId: s.id,
            label: `${s.modality ?? "?"} · ${s.series_description ?? t("seriesNumber", { number: String(s.series_number ?? "?") })}`,
          }))
          .catch((e) => ({
            seriesId: id,
            label: t("seriesFailed", {
              id: id.slice(0, 8),
              detail: e instanceof ApiError ? e.message : t("errorWord"),
            }),
          })),
      ),
    ).then((resolved) => {
      if (!cancelled) setPanes(resolved);
    });
    return () => {
      cancelled = true;
    };
    // ``t`` only rebuilds the pane labels; volumes stay cached by series id.
  }, [initialIds, t]);

  const addPane = (seriesId: string, label: string) => {
    setPanes((prev) => {
      if (prev.length >= MAX_PANES) return prev;
      if (prev.some((p) => p.seriesId === seriesId)) return prev;
      return [...prev, { seriesId, label }];
    });
  };

  const removePane = (index: number) => {
    setPanes((prev) => prev.filter((_, i) => i !== index));
  };

  return (
    <div className="viewer-layout" style={{ margin: 0, maxWidth: "none" }}>
      <div className="viewer-layout__canvas">
        <ComparisonLayout
          panes={panes}
          axis={axis}
          syncScroll={syncScroll}
          syncWL={syncWL}
          onRemove={removePane}
        />
      </div>
      <aside className="viewer-layout__sidebar">
        <Link href="/studies" style={{ color: "#9cb9e6" }}>
          {t("backToStudies")}
        </Link>
        <h2>{t("title")}</h2>
        <p className="meta" style={{ fontSize: "0.7rem" }}>
          {t("intro", { max: MAX_PANES })}
        </p>

        <h2>{t("panes", { count: panes.length, max: MAX_PANES })}</h2>
        <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
          {panes.map((p, i) => (
            <div
              key={`${p.seriesId}-${i}`}
              style={{
                display: "flex",
                justifyContent: "space-between",
                alignItems: "center",
                border: "1px solid #2a2f3b",
                borderRadius: 4,
                padding: "0.3rem 0.5rem",
                fontSize: "0.75rem",
              }}
            >
              <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                {p.label}
              </span>
              <button
                type="button"
                onClick={() => removePane(i)}
                style={{
                  background: "none",
                  border: "none",
                  color: "#f66",
                  cursor: "pointer",
                  fontSize: "0.9rem",
                }}
                title={t("remove")}
              >
                ×
              </button>
            </div>
          ))}
          <button
            type="button"
            className="viewer-btn"
            disabled={panes.length >= MAX_PANES}
            onClick={() => setPickerOpen(true)}
            style={{ fontSize: "0.75rem", marginTop: 4 }}
          >
            {panes.length >= MAX_PANES ? t("maxReached") : t("addSeries")}
          </button>
        </div>

        <h2>{t("axis")}</h2>
        <div style={{ display: "flex", gap: "0.3rem", flexWrap: "wrap" }}>
          {(["axial", "sagittal", "coronal"] as Axis[]).map((a) => (
            <button
              key={a}
              type="button"
              className={axis === a ? "viewer-btn viewer-btn--active" : "viewer-btn"}
              style={{ fontSize: "0.7rem", padding: "0.2rem 0.45rem" }}
              onClick={() => setAxis(a)}
            >
              {t(`plane.${a}`)}
            </button>
          ))}
        </div>

        <h2>{t("sync")}</h2>
        <label
          className="meta"
          style={{ display: "flex", alignItems: "center", gap: 6, fontSize: "0.75rem" }}
        >
          <input
            type="checkbox"
            checked={syncScroll}
            onChange={(e) => setSyncScroll(e.target.checked)}
          />
          {t("syncScroll")}
        </label>
        <label
          className="meta"
          style={{ display: "flex", alignItems: "center", gap: 6, fontSize: "0.75rem" }}
        >
          <input type="checkbox" checked={syncWL} onChange={(e) => setSyncWL(e.target.checked)} />
          {t("syncWL")}
        </label>
        <p className="meta" style={{ fontSize: "0.65rem", marginTop: "0.3rem" }}>
          {t("mouseHint")}
        </p>
      </aside>

      <SeriesPicker
        open={pickerOpen}
        onClose={() => setPickerOpen(false)}
        onPick={addPane}
        excludeSeriesIds={panes.map((p) => p.seriesId)}
      />
    </div>
  );
}
