"use client";

// GDPR privacy settings — consent toggles, data export, erasure request.
// Matches the taxonomy in docs/security-gdpr.md §3.
// Auth gate is in ``settings/layout.tsx``; ``user`` is guaranteed set here.

import { useLocale, useTranslations } from "next-intl";
import { useEffect, useState } from "react";

import ConsentLedgerPanel from "@/components/ConsentLedgerPanel";
import {
  ApiError,
  type Consent,
  type MyDataset,
  downloadJobResult,
  gdprApi,
  myDataApi,
} from "@/lib/api";
import { formatInZone } from "@/lib/event_dates";
import { jobsStorage } from "@/lib/jobs";
import { useJob } from "@/lib/useJob";

// Titles live in ``consentLedger`` (shared with the history panel below),
// descriptions in ``privacySettings``. Unknown kinds render the raw kind.
const CONSENT_LABELS: Record<string, { titleKey: string; descKey: string; required?: boolean }> = {
  terms_of_service: { titleKey: "kindTermsOfService", descKey: "requiredDesc", required: true },
  privacy_policy: { titleKey: "kindPrivacyPolicy", descKey: "requiredDesc", required: true },
  marketing_email: { titleKey: "kindMarketingEmail", descKey: "marketingDesc" },
  research_use: { titleKey: "kindResearchUse", descKey: "researchDesc" },
  commercial_use: { titleKey: "kindCommercialUse", descKey: "commercialDesc" },
  ai_training: { titleKey: "kindAiTraining", descKey: "aiTrainingDesc" },
  third_party_sharing: { titleKey: "kindThirdPartySharing", descKey: "sharingDesc" },
};

const ERASURE_STATUSES: ReadonlySet<string> = new Set([
  "pending",
  "approved",
  "rejected",
  "completed",
  "cancelled",
]);

export default function PrivacySettingsPage() {
  const t = useTranslations("privacySettings");
  const tKind = useTranslations("consentLedger");
  const tA = useTranslations("actions");
  const locale = useLocale();
  const [consents, setConsents] = useState<Consent[] | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [exporting, setExporting] = useState(false);
  const [exportJobId, setExportJobId] = useState<string | null>(null);
  const [exportDownloaded, setExportDownloaded] = useState(false);
  const { job: exportJob } = useJob(exportJobId);
  const [erasing, setErasing] = useState(false);
  const [erasureConfirm, setErasureConfirm] = useState(false);
  const [erasureReason, setErasureReason] = useState("");
  const [notice, setNotice] = useState<string | null>(null);
  const [datasets, setDatasets] = useState<MyDataset[] | null>(null);
  const [datasetsFailed, setDatasetsFailed] = useState(false);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const rows = await gdprApi.listConsents();
        if (!cancelled) setConsents(rows);
      } catch (e) {
        if (!cancelled) setErr(e instanceof ApiError ? e.message : t("loadFailed"));
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [t]);

  // A datasets failure must not block the consents, export and erasure above,
  // and must not read as "none of your studies is in a dataset" either.
  useEffect(() => {
    let cancelled = false;
    myDataApi
      .datasets()
      .then((ds) => {
        if (!cancelled) setDatasets(ds);
      })
      .catch(() => {
        if (!cancelled) setDatasetsFailed(true);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  async function toggleConsent(kind: string, nextGranted: boolean) {
    setBusy(kind);
    setErr(null);
    try {
      const updated = await gdprApi.setConsent(kind, nextGranted);
      setConsents((prev) => (prev ?? []).map((c) => (c.kind === kind ? updated : c)));
    } catch (e) {
      setErr(e instanceof ApiError ? e.message : t("updateFailed"));
    } finally {
      setBusy(null);
    }
  }

  async function onExport() {
    setExporting(true);
    setErr(null);
    setNotice(null);
    setExportDownloaded(false);
    try {
      const created = await gdprApi.requestExport();
      jobsStorage.add({ id: created.id, kind: created.kind });
      setExportJobId(created.id);
      setNotice(t("exportQueuedNotice"));
    } catch (e) {
      if (e instanceof ApiError && e.status === 429) {
        setErr(t("tooManyJobs"));
      } else {
        setErr(e instanceof ApiError ? e.message : t("exportFailed"));
      }
    } finally {
      setExporting(false);
    }
  }

  // Once the GDPR export job succeeds, hand the freshly-signed URL to
  // an anchor and remember we downloaded it so polling re-renders do
  // not start the download again. Goes through the signed-token
  // anchor path so big GDPR ZIPs stream straight to disk and the
  // bare-href approach (which 401'd in prod under the global auth
  // gate) stays gone.
  useEffect(() => {
    if (!exportJob || exportDownloaded) return;
    if (exportJob.status === "succeeded" && exportJob.result_download_url) {
      let cancelled = false;
      void downloadJobResult(exportJob.id).then(() => {
        if (cancelled) return;
        setExportDownloaded(true);
        setNotice(t("exportDownloaded"));
      });
      return () => {
        cancelled = true;
      };
    }
    if (exportJob.status === "failed") {
      setErr(exportJob.error?.message ?? t("exportFailed"));
    } else if (exportJob.status === "cancelled") {
      setNotice(t("exportCancelled"));
    }
  }, [exportJob, exportDownloaded, t]);

  async function onRequestErasure() {
    if (!erasureConfirm) return;
    setErasing(true);
    setErr(null);
    try {
      const req = await gdprApi.requestErasure("self", erasureReason || null);
      const statusLabel = ERASURE_STATUSES.has(req.status)
        ? t(`erasureStatus.${req.status}`)
        : req.status;
      setNotice(
        req.status === "completed"
          ? t("erased")
          : t("erasureSubmitted", { id: req.id, status: statusLabel }),
      );
      setErasureConfirm(false);
      setErasureReason("");
    } catch (e) {
      setErr(e instanceof ApiError ? e.message : t("erasureFailed"));
    } finally {
      setErasing(false);
    }
  }

  if (consents === null && err === null) {
    return (
      <main>
        <p className="meta">{t("loadingConsents")}</p>
      </main>
    );
  }

  return (
    <main>
      <h1>{t("title")}</h1>
      <p className="meta">{t("intro")}</p>

      {err && <p className="error">{err}</p>}
      {notice && <p className="meta">{notice}</p>}

      <section style={{ marginTop: "2rem" }}>
        <h2>{t("consentsHeading")}</h2>
        {!consents && !err && <p className="meta">{t("loadingConsents")}</p>}
        {consents?.map((c) => {
          const meta = CONSENT_LABELS[c.kind];
          return (
            <div
              key={c.kind}
              style={{
                border: "1px solid var(--border)",
                padding: "0.75rem 1rem",
                borderRadius: 6,
                marginBottom: "0.5rem",
                display: "flex",
                alignItems: "flex-start",
                gap: "1rem",
              }}
            >
              <div style={{ flex: 1 }}>
                <strong>{meta ? tKind(meta.titleKey) : c.kind}</strong>
                {meta?.required ? (
                  <span className="meta" style={{ marginLeft: "0.5rem" }}>
                    {t("required")}
                  </span>
                ) : null}
                <div className="meta">{meta ? t(meta.descKey) : ""}</div>
                {c.granted_at && (
                  <div className="meta" style={{ fontSize: "var(--bv-t-xs)" }}>
                    {t("grantedAt", { date: formatInZone(c.granted_at, locale) })}
                  </div>
                )}
                {c.revoked_at && (
                  <div className="meta" style={{ fontSize: "var(--bv-t-xs)" }}>
                    {t("revokedAt", { date: formatInZone(c.revoked_at, locale) })}
                  </div>
                )}
              </div>
              <label style={{ display: "flex", alignItems: "center", gap: "0.5rem" }}>
                <input
                  type="checkbox"
                  checked={c.granted}
                  disabled={busy === c.kind || meta?.required === true}
                  onChange={(e) => toggleConsent(c.kind, e.target.checked)}
                />
                {c.granted ? t("granted") : t("notGranted")}
              </label>
            </div>
          );
        })}

        {/* Append-only grant/revoke history — the proof behind the toggles above. */}
        <ConsentLedgerPanel />
      </section>

      <section style={{ marginTop: "2rem" }}>
        <h2>{t("datasetsHeading")}</h2>
        <p className="meta">
          {t.rich("datasetsIntro", { b: (chunks) => <strong>{chunks}</strong> })}
        </p>
        {datasetsFailed && (
          <p className="error" role="alert">
            {t("datasetsFailed")}
          </p>
        )}
        {datasets === null && !datasetsFailed && <p className="meta">{t("loadingDatasets")}</p>}
        {datasets !== null && datasets.length === 0 && <p className="meta">{t("noDatasets")}</p>}
        {datasets !== null && datasets.length > 0 && (
          <table style={{ width: "100%", fontSize: "var(--bv-t-sm)" }}>
            <thead>
              <tr>
                <th style={{ textAlign: "left" }}>{t("colDataset")}</th>
                <th style={{ textAlign: "left" }}>{t("colStatus")}</th>
                <th style={{ textAlign: "left" }}>{t("colTiers")}</th>
                <th style={{ textAlign: "right" }}>{t("colMyStudies")}</th>
                <th style={{ textAlign: "right" }}>{t("colTotalStudies")}</th>
                <th style={{ textAlign: "right" }}>{t("colContributors")}</th>
              </tr>
            </thead>
            <tbody>
              {datasets.map((d) => (
                <tr key={d.dataset_id}>
                  <td title={d.dataset_id}>{d.dataset_id.slice(0, 8)}</td>
                  <td>{t(`datasetStatus.${d.status}`)}</td>
                  <td>{d.tiers.join(", ")}</td>
                  <td style={{ textAlign: "right" }}>{d.my_study_count}</td>
                  <td style={{ textAlign: "right" }}>{d.study_count}</td>
                  <td style={{ textAlign: "right" }}>{d.contributor_count}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>

      <section style={{ marginTop: "2rem" }}>
        <h2>{t("exportHeading")}</h2>
        <p className="meta">{t.rich("exportBody", { code: (chunks) => <code>{chunks}</code> })}</p>
        <button
          type="button"
          onClick={onExport}
          disabled={exporting || exportJob?.status === "queued" || exportJob?.status === "running"}
        >
          {exporting
            ? t("exportStarting")
            : exportJob?.status === "queued"
              ? t("exportQueuedButton")
              : exportJob?.status === "running"
                ? exportJob.stage
                  ? t("exportBuildingStage", { stage: exportJob.stage })
                  : t("exportBuilding")
                : t("exportButton")}
        </button>
        {exportJob?.status === "succeeded" && exportJob.result_download_url && (
          <p className="meta" style={{ marginTop: "0.5rem" }}>
            <button
              type="button"
              onClick={() => {
                if (exportJob?.id) void downloadJobResult(exportJob.id);
              }}
              style={{
                background: "none",
                border: "none",
                padding: 0,
                color: "var(--bv-link, #1a73e8)",
                textDecoration: "underline",
                cursor: "pointer",
                font: "inherit",
              }}
            >
              {t("downloadAgain")}
            </button>
          </p>
        )}
      </section>

      <section style={{ marginTop: "2rem" }}>
        <h2>{t("erasureHeading")}</h2>
        <p className="meta">{t("erasureBody")}</p>

        {!erasureConfirm ? (
          <button
            type="button"
            onClick={() => setErasureConfirm(true)}
            style={{ background: "#a33" }}
          >
            {t("erasureButton")}
          </button>
        ) : (
          <div
            style={{
              border: "1px solid #a33",
              padding: "1rem",
              borderRadius: 6,
              marginTop: "0.5rem",
            }}
          >
            <p>{t.rich("erasureWarning", { b: (chunks) => <strong>{chunks}</strong> })}</p>
            <label>
              {t("erasureReason")}
              <textarea
                rows={3}
                value={erasureReason}
                onChange={(e) => setErasureReason(e.target.value)}
                style={{ width: "100%", marginTop: "0.25rem" }}
              />
            </label>
            <div style={{ display: "flex", gap: "0.5rem", marginTop: "0.75rem" }}>
              <button
                type="button"
                onClick={onRequestErasure}
                disabled={erasing}
                style={{ background: "#a33" }}
              >
                {erasing ? t("processing") : t("erasureConfirm")}
              </button>
              <button
                type="button"
                onClick={() => {
                  setErasureConfirm(false);
                  setErasureReason("");
                }}
                disabled={erasing}
              >
                {tA("cancel")}
              </button>
            </div>
          </div>
        )}
      </section>
    </main>
  );
}
