"use client";

// Public landing for a share link — designed to be foolproof for a
// non-technical recipient (often an external clinician). Two screens:
//
//   1. LANDING: one dominant action — "Apri" (passwordless) or a single
//      password field + "Apri". Privacy banner + payload summary above.
//      A secondary "Scarica DICOM" for recipients who only want the ZIP.
//
//   2. POST-OPEN INTERSTITIAL (after /verify sets the bvp_session cookie):
//      "✓ Accesso effettuato" + a big "Vai all'esame/fascicolo", plus a
//      "keep this access" card: ask for an account by mail (the mailed
//      link sets its password, and the guest access goes on until then;
//      ShareClaimForm), or sign in to an existing one from the guest
//      session (ShareAttachForm). Gated behind a successful open, so a
//      password link has already proven the recipient holds the password.
//
// Receipt confirmation is fired AUTOMATICALLY on a successful open (the
// strongest possible "they actually opened it" signal for the grantor),
// so there is no separate, confusing "I received it" button.

import { useLocale, useTranslations } from "next-intl";
import { useParams, useRouter } from "next/navigation";
import { type FormEvent, useEffect, useRef, useState } from "react";

import { ShareAttachForm } from "@/components/ShareAttachForm";
import { ShareClaimForm } from "@/components/ShareClaimForm";
import { API_BASE_URL, ApiError, authApi } from "@/lib/api";

interface ShareInfo {
  study_title: string | null;
  modalities: string[];
  study_date: string | null;
  requires_password: boolean;
  expires_at: string | null;
  permissions: string[];
  max_uses: number | null;
  uses_remaining: number | null;
  resource_kind: string;
  resource_id: string;
  deidentified?: boolean;
  total_files?: number | null;
  total_bytes?: number | null;
  grantor_display?: string | null;
  prepared_status?: string | null;
  prepared_progress_done?: number | null;
  prepared_progress_total?: number | null;
  // Account reconciliation hints (see backend ShareInfoOut).
  mode?: string;
  claimable?: boolean;
  bindable?: boolean;
  recipient_email_known?: boolean;
}

const PREP_TERMINAL = new Set(["succeeded", "failed", "cancelled"]);
const PREP_POLL_MS = 4000;

async function readErr(resp: Response): Promise<unknown> {
  try {
    return await resp.json();
  } catch {
    return await resp.text();
  }
}

async function fetchInfo(token: string): Promise<ShareInfo> {
  const resp = await fetch(`${API_BASE_URL}/api/shared/${token}/info`, {
    credentials: "include",
    cache: "no-store",
  });
  if (!resp.ok) throw new ApiError(resp.status, await readErr(resp));
  return (await resp.json()) as ShareInfo;
}

// Best-effort, fire-and-forget: closing the audit chain must never block
// or fail the open. The grantor sees ``received_at`` either way.
function confirmReceiptSilently(token: string): void {
  void fetch(`${API_BASE_URL}/api/shared/${token}/confirm-receipt`, {
    credentials: "include",
    method: "POST",
    cache: "no-store",
  }).catch(() => {});
}

function extractErrReason(e: unknown, t: ReturnType<typeof useTranslations>): string {
  if (e instanceof ApiError) {
    // The share routes raise ``detail={"reason": ...}``, and the problem
    // details handler lifts that dict to the top of the body, next to
    // ``type`` and ``status``. This used to read ``body.detail.reason``,
    // which is never there (``detail`` is the title string), so every
    // refusal, revoked and expired included, showed the "not found"
    // fallback.
    const body = e.detail as { reason?: unknown } | undefined;
    const reason =
      typeof body?.reason === "string"
        ? body.reason
        : e.status === 429
          ? "rate_limited"
          : undefined;
    if (reason) {
      const key = `errReason.${reason}`;
      if (t.has(key)) return t(key);
    }
    return t("linkNotFoundFallback");
  }
  return t("linkNotFoundFallback");
}

function permissionLabel(p: string): string {
  const tail = p.split(":")[1] ?? p;
  return tail.replace(/_/g, " ");
}

function formatBytes(n: number | null | undefined): string {
  if (n == null || n <= 0) return "—";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / 1024 / 1024).toFixed(1)} MB`;
  return `${(n / 1024 / 1024 / 1024).toFixed(2)} GB`;
}

function resourceHref(info: ShareInfo | null): string {
  if (!info) return "/studies";
  if (info.resource_kind === "patient") return `/patients/${info.resource_id}`;
  if (info.resource_kind === "study") return `/studies/${info.resource_id}`;
  return "/studies";
}

export default function SharedInfoPage() {
  const t = useTranslations("sharedLanding");
  const locale = useLocale();
  const tAttach = useTranslations("shareAttach");
  const params = useParams<{ token: string }>();
  const router = useRouter();
  const [info, setInfo] = useState<ShareInfo | null>(null);
  const [err, setErr] = useState<string | null>(null);

  // Open (verify) state.
  const [openBusy, setOpenBusy] = useState(false);
  const [password, setPassword] = useState("");
  const [verifyErr, setVerifyErr] = useState<string | null>(null);
  const [verified, setVerified] = useState(false);
  const passwordInputRef = useRef<HTMLInputElement | null>(null);

  // "Create an account to keep access" (post-open) state.
  const [regOpen, setRegOpen] = useState(false);
  // "I already have an account" chosen without going through a 409.
  const [attachOpen, setAttachOpen] = useState(false);

  useEffect(() => {
    if (info?.requires_password && !verified && passwordInputRef.current) {
      passwordInputRef.current.focus();
    }
  }, [info?.requires_password, verified]);

  useEffect(() => {
    fetchInfo(params.token)
      .then(setInfo)
      .catch((e) => setErr(extractErrReason(e, t)));
  }, [params.token, t]);

  // Adaptive polling of the pre-export progress while it runs.
  useEffect(() => {
    if (!info || verified) return;
    const status = info.prepared_status;
    if (!status || PREP_TERMINAL.has(status)) return;
    const handle = window.setInterval(() => {
      fetchInfo(params.token)
        .then(setInfo)
        .catch(() => {});
    }, PREP_POLL_MS);
    return () => window.clearInterval(handle);
  }, [info, verified, params.token]);

  async function runVerify(passwordValue: string | null): Promise<void> {
    setOpenBusy(true);
    setVerifyErr(null);
    try {
      const resp = await fetch(`${API_BASE_URL}/api/shared/${params.token}/verify`, {
        credentials: "include",
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ password: passwordValue }),
        cache: "no-store",
      });
      if (!resp.ok) throw new ApiError(resp.status, await readErr(resp));
      // The backend set the bvp_session cookie; the recipient is now in.
      confirmReceiptSilently(params.token);
      setVerified(true);
    } catch (e) {
      setVerifyErr(extractErrReason(e, t));
    } finally {
      setOpenBusy(false);
    }
  }

  async function handleSubmitPassword(e: FormEvent): Promise<void> {
    e.preventDefault();
    if (!password) return;
    await runVerify(password);
  }

  if (err && !info) {
    return (
      <main>
        <BrandedShell brandTag={t("brandTag")}>
          <h1>{t("fallbackTitle")}</h1>
          <p className="error">{err}</p>
          <p className="meta">{t("linkInvalid")}</p>
        </BrandedShell>
      </main>
    );
  }

  if (!info) {
    return (
      <main>
        <BrandedShell brandTag={t("brandTag")}>
          <p className="meta">{t("loading")}</p>
        </BrandedShell>
      </main>
    );
  }

  const expiresAt = info.expires_at ? new Date(info.expires_at) : null;
  const isExpired = expiresAt !== null && expiresAt.getTime() < Date.now();
  const noUsesLeft = info.uses_remaining !== null && info.uses_remaining <= 0;
  // Patient-scoped shares carry no title: the backend withholds the
  // patient name from this pre-auth endpoint on purpose, so fall back
  // to a label that says what the link is without saying whose it is.
  const studyTitle =
    info.study_title ||
    t(info.resource_kind === "patient" ? "fallbackTitleRecord" : "fallbackTitle");
  const grantor = info.grantor_display?.trim() || t("fallbackGrantor");
  const sizeSuffix = info.total_bytes != null ? ` · ${formatBytes(info.total_bytes)}` : "";

  const prepStatus = info.prepared_status ?? null;
  const prepReady = prepStatus === "succeeded";
  const prepFailed = prepStatus === "failed" || prepStatus === "cancelled";
  const prepActive = prepStatus === "queued" || prepStatus === "running";
  const prepTotal = info.prepared_progress_total ?? 0;
  const prepDone = info.prepared_progress_done ?? 0;
  const prepPct = prepTotal > 0 ? Math.min(100, Math.floor((prepDone / prepTotal) * 100)) : null;
  const canDirectDownload = prepReady && !info.requires_password && !isExpired && !noUsesLeft;
  const directDownloadUrl = `${API_BASE_URL}/api/shared/${params.token}/download`;
  const goLabel =
    info.resource_kind === "patient" ? t("goToResourcePatient") : t("goToResourceStudy");

  // ---- POST-OPEN INTERSTITIAL ------------------------------------------
  if (verified) {
    return (
      <main>
        <BrandedShell brandTag={t("brandTag")}>
          <div aria-live="polite" className="shared-page__note shared-page__note--ok">
            <strong>{t("accessGranted")}</strong> {t("receiptAuto")}
          </div>

          <button
            type="button"
            onClick={() => router.push(resourceHref(info))}
            className="shared-page__main-action"
          >
            {goLabel} →
          </button>

          {/* Keep-access card. Hidden once the link is already on an
              account (neither claimable nor bindable). */}
          {(info.claimable || info.bindable) && (
            <div className="card shared-page__keep">
              <h2>{t("keepAccessTitle")}</h2>
              <p className="meta">{t("keepAccessBody")}</p>

              {/* Existing account → sign in here and keep the access. */}
              {(info.bindable || attachOpen) && (
                <ShareAttachForm onAttached={() => router.push(resourceHref(info))} />
              )}

              {/* No account yet → inline create-account form. */}
              {info.claimable &&
                !attachOpen &&
                (!regOpen ? (
                  <>
                    <button type="button" onClick={() => setRegOpen(true)}>
                      {t("createAccountCta")}
                    </button>
                    <button type="button" className="ghost" onClick={() => setAttachOpen(true)}>
                      {tAttach("toggle")}
                    </button>
                  </>
                ) : (
                  // No password here: the mailed link sets it, and the
                  // guest access goes on until then (ShareClaimForm).
                  <ShareClaimForm
                    emailNeeded={!info.recipient_email_known}
                    submit={(body) => authApi.shareSessionClaim(body)}
                  />
                ))}
              <p className="meta">{t("skipForNow")}</p>
            </div>
          )}

          <footer className="shared-page__footer">{t("footerAuditNote")}</footer>
        </BrandedShell>
      </main>
    );
  }

  // ---- LANDING ----------------------------------------------------------
  return (
    <main>
      <BrandedShell brandTag={t("brandTag")}>
        <header style={{ marginBottom: "1rem" }}>
          <h1 style={{ marginBottom: "0.25rem" }}>{studyTitle}</h1>
          <p className="meta">{t("sharedBy", { grantor })}</p>
        </header>

        <p className="shared-page__note">{t(info.deidentified ? "nameHidden" : "nameVisible")}</p>

        <div className="card">
          {info.modalities.length > 0 && (
            <div className="badges" style={{ marginBottom: "0.5rem" }}>
              {info.modalities.map((m) => (
                <span key={m} className="badge">
                  {m}
                </span>
              ))}
            </div>
          )}
          {info.study_date && (
            <div className="meta">
              {t("studyDate")}: {info.study_date}
            </div>
          )}
          {Boolean(info.total_files) && (
            <div className="meta" style={{ marginTop: "0.35rem" }}>
              {t("contentSummary", { files: info.total_files ?? 0, size: sizeSuffix })}
            </div>
          )}
          {expiresAt && (
            <div className="meta" style={{ marginTop: "0.35rem" }}>
              {isExpired ? t("expiredOn") : t("expiresOn")}:{" "}
              {expiresAt.toLocaleDateString(locale, {
                day: "numeric",
                month: "long",
                year: "numeric",
              })}
            </div>
          )}
          {info.max_uses !== null && (
            <div className="meta" style={{ marginTop: "0.35rem" }}>
              {t("usesRemaining", { remaining: info.uses_remaining ?? 0, max: info.max_uses })}
            </div>
          )}
          {prepActive && (
            <div className="meta" style={{ marginTop: "0.5rem" }}>
              <div style={{ marginBottom: "0.25rem" }}>
                {t("prepRunning", { done: prepDone, total: prepTotal || 0 })}
              </div>
              <div
                aria-hidden
                style={{
                  width: "100%",
                  height: 6,
                  borderRadius: 3,
                  background: "var(--bv-card-border)",
                  overflow: "hidden",
                  position: "relative",
                }}
              >
                <div
                  style={{
                    position: "absolute",
                    inset: 0,
                    width: prepPct != null ? `${prepPct}%` : "30%",
                    background: "var(--bv-accent)",
                    transition: "width 0.4s ease",
                  }}
                />
              </div>
            </div>
          )}
          {prepFailed && (
            <div className="meta" style={{ marginTop: "0.5rem", color: "var(--bv-danger)" }}>
              {t("prepFailed")}
            </div>
          )}
        </div>

        {isExpired || noUsesLeft ? (
          <p className="error" style={{ marginTop: "0.75rem" }}>
            {t("linkNoLongerValid")}
          </p>
        ) : info.requires_password ? (
          <form onSubmit={(e) => void handleSubmitPassword(e)} style={{ marginTop: "0.9rem" }}>
            <label className="shared-page__password">
              <span>{t("passwordRequired", { grantor })}</span>
              <input
                ref={passwordInputRef}
                type="password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                disabled={openBusy}
                autoComplete="off"
              />
            </label>
            <button
              type="submit"
              disabled={openBusy || !password}
              className="shared-page__main-action"
            >
              {openBusy ? t("opening") : t("openButton")}
            </button>
          </form>
        ) : (
          <button
            type="button"
            onClick={() => void runVerify(null)}
            disabled={openBusy}
            className="shared-page__main-action"
          >
            {openBusy ? t("opening") : t("openButton")}
          </button>
        )}

        {/* Secondary: direct ZIP download (no-password links only), shown
            only when an archive is being or has been prepared: a whole
            record has none, and the button stayed disabled forever. */}
        {prepStatus !== null && !info.requires_password && !isExpired && !noUsesLeft && (
          <a
            href={canDirectDownload ? directDownloadUrl : undefined}
            aria-disabled={!canDirectDownload}
            onClick={(e) => {
              if (!canDirectDownload) e.preventDefault();
            }}
            className="button-link button-link--soft shared-page__download"
          >
            {prepReady
              ? t("downloadDicomButton")
              : prepActive
                ? t("downloadDicomPreparing")
                : prepFailed
                  ? t("downloadDicomUnavailable")
                  : t("downloadDicomButton")}
          </a>
        )}

        {verifyErr && (
          <p className="error" role="alert">
            {verifyErr}
          </p>
        )}

        <footer className="shared-page__footer">{t("footerAuditNote")}</footer>
      </BrandedShell>
    </main>
  );
}

function BrandedShell({
  brandTag,
  children,
}: {
  brandTag: string;
  children: React.ReactNode;
}) {
  return (
    <div className="form shared-page">
      <p className="shared-page__brand">{brandTag}</p>
      {children}
    </div>
  );
}
