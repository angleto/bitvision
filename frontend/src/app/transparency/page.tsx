"use client";

// /transparency — platform aggregate stats (F11.2).
//
// Two slices, gated by role:
//   - Public (anonymous OK): Studies + Governance, from GET
//     /api/transparency. No per-user or per-study data.
//   - Admin only: Community, Sharing, and LLM activity, from GET
//     /api/transparency/admin (require_admin on the backend). These
//     reveal community size and platform activity we don't publish.
//
// The gate is enforced server-side: a non-admin browser never receives
// the admin counts (the public endpoint doesn't even compute them).
// The client just picks which endpoint to call from the session's
// is_admin flag, so the admin cards only render for admins.

import { useLocale, useTranslations } from "next-intl";
import { useEffect, useState } from "react";

import {
  ApiError,
  type TransparencyOut,
  type TransparencyPublicOut,
  transparencyApi,
} from "@/lib/api";
import { useAuth } from "@/lib/auth-context";
import { formatInZone } from "@/lib/event_dates";

// Small inline marker so an admin can tell at a glance which cards are
// not part of the public page.
function AdminOnlyBadge() {
  const t = useTranslations("transparencyPage");
  return (
    <span
      className="meta"
      style={{ marginLeft: "0.5rem", fontSize: "var(--bv-t-xs)", fontWeight: 400 }}
      title={t("adminOnlyTitle")}
    >
      {t("adminOnly")}
    </span>
  );
}

export default function TransparencyPage() {
  const t = useTranslations("transparencyPage");
  const tC = useTranslations("common");
  const locale = useLocale();
  const { user, status } = useAuth();
  const [data, setData] = useState<TransparencyPublicOut | TransparencyOut | null>(null);
  const [err, setErr] = useState<string | null>(null);

  const isAdmin = status === "ready" && !!user?.is_admin;

  useEffect(() => {
    // Wait until the auth state has resolved before fetching: that
    // decides which endpoint to hit, so we avoid fetching the public
    // slice and then re-fetching the admin superset on the same load.
    if (status === "loading") return;

    let cancelled = false;
    // Drop any previously-loaded payload on an auth/role transition so a
    // logout never briefly shows the prior (admin) numbers while the
    // refetch is in flight.
    setData(null);
    setErr(null);
    (async () => {
      try {
        let body: TransparencyPublicOut | TransparencyOut;
        if (isAdmin) {
          try {
            body = await transparencyApi.getAdmin();
          } catch {
            // An admin whose elevated call fails (privilege revoked,
            // agent-token session, or a transient error) must still get
            // the public slice rather than a blank page. The public
            // endpoint stays the floor for everyone.
            if (cancelled) return;
            body = await transparencyApi.get();
          }
        } else {
          body = await transparencyApi.get();
        }
        if (!cancelled) {
          setData(body);
          setErr(null);
        }
      } catch (e) {
        if (!cancelled) setErr(e instanceof ApiError ? e.message : t("loadFailed"));
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [status, isAdmin, t]);

  // Narrow to the admin superset only when we actually loaded it. The
  // `"users" in data` guard keeps the admin cards from rendering off a
  // public payload that lacks those fields.
  const adminData = isAdmin && data && "users" in data ? (data as TransparencyOut) : null;

  return (
    <main>
      <h1>{t("title")}</h1>
      <p className="meta" style={{ marginBottom: "1.5rem" }}>
        {t("intro")}
        {isAdmin && ` ${t("introAdmin")}`}
      </p>

      {err && <p className="error">{err}</p>}
      {!data && !err && <p className="meta">{tC("loading")}</p>}

      {data && (
        <div
          style={{
            display: "grid",
            gridTemplateColumns: "repeat(auto-fit, minmax(280px, 1fr))",
            gap: "1rem",
          }}
        >
          <section className="card">
            <h3>{t("studies")}</h3>
            <p>
              {t.rich("studyTotals", {
                total: data.studies.total,
                public: data.studies.public,
                b: (chunks) => <strong>{chunks}</strong>,
              })}
            </p>
            <h4 style={{ marginTop: "1rem" }}>{t("byTier")}</h4>
            <table style={{ width: "100%", fontSize: "var(--bv-t-sm)" }}>
              <tbody>
                {(
                  Object.keys(data.studies.by_tier) as Array<keyof typeof data.studies.by_tier>
                ).map((tier) => (
                  <tr key={tier}>
                    <td>{t(`tier.${tier}`)}</td>
                    <td style={{ textAlign: "right" }}>{data.studies.by_tier[tier]}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            <h4 style={{ marginTop: "1rem" }}>{t("byModality")}</h4>
            {Object.keys(data.studies.by_modality).length === 0 ? (
              <p className="meta">{t("noModality")}</p>
            ) : (
              <table style={{ width: "100%", fontSize: "var(--bv-t-sm)" }}>
                <tbody>
                  {Object.entries(data.studies.by_modality).map(([modality, n]) => (
                    <tr key={modality}>
                      <td>{modality}</td>
                      <td style={{ textAlign: "right" }}>{n}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </section>

          {adminData && (
            <section className="card">
              <h3>
                {t("community")}
                <AdminOnlyBadge />
              </h3>
              <p>
                {t.rich("registeredUsers", {
                  n: adminData.users.total,
                  b: (chunks) => <strong>{chunks}</strong>,
                })}
              </p>
            </section>
          )}

          {adminData && (
            <section className="card">
              <h3>
                {t("sharing")}
                <AdminOnlyBadge />
              </h3>
              <table style={{ width: "100%", fontSize: "var(--bv-t-sm)" }}>
                <tbody>
                  <tr>
                    <td>{t("activeGrants")}</td>
                    <td style={{ textAlign: "right" }}>{adminData.sharing.grants_active}</td>
                  </tr>
                  <tr>
                    <td>{t("deidentified")}</td>
                    <td style={{ textAlign: "right" }}>{adminData.sharing.grants_deidentified}</td>
                  </tr>
                  <tr>
                    <td>{t("commercial")}</td>
                    <td style={{ textAlign: "right" }}>{adminData.sharing.grants_commercial}</td>
                  </tr>
                </tbody>
              </table>
            </section>
          )}

          {adminData && (
            <section className="card">
              <h3>
                {t("aiActivity")}
                <AdminOnlyBadge />
              </h3>
              <table style={{ width: "100%", fontSize: "var(--bv-t-sm)" }}>
                <tbody>
                  <tr>
                    <td>{t("consultations")}</td>
                    <td style={{ textAlign: "right" }}>{adminData.llm.consultations_total}</td>
                  </tr>
                  <tr>
                    <td>{t("summaries")}</td>
                    <td style={{ textAlign: "right" }}>{adminData.llm.summaries_total}</td>
                  </tr>
                </tbody>
              </table>
            </section>
          )}

          <section className="card" style={{ gridColumn: "1 / -1" }}>
            <h3>{t("governance")}</h3>
            <ul style={{ margin: 0 }}>
              <li>
                {t.rich("license", {
                  license: data.governance.license,
                  b: (chunks) => <strong>{chunks}</strong>,
                })}
              </li>
            </ul>
          </section>
        </div>
      )}

      {data && (
        <p className="meta" style={{ marginTop: "1.5rem" }}>
          {t("generatedAt", {
            date: formatInZone(data.generated_at, locale),
            version: data.version,
          })}
        </p>
      )}
    </main>
  );
}
