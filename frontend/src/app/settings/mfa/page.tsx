"use client";

// Two-factor authentication: set up, activate, disable.
//
// Three states:
//   1. loading                — GET /api/mfa/status is in flight.
//   2. not enabled / pending  — "Start setup" gets a secret + QR code,
//                               then a TOTP code activates it. On success
//                               the backup codes are shown once, with a
//                               .txt download.
//   3. enabled                — disable it (with a code), unless admin.
//
// Enrolment. An admin who signs in without MFA while the platform
// requires it lands here with a session that can do nothing else
// (``status.enrolment_required``; backend ``mfa_enrolment`` session,
// migration 0052). Activating hands over an ordinary session, so after
// the backup codes the page offers to continue into the app.
//
// Auth gate is in ``settings/layout.tsx``; ``user`` is guaranteed set here.

import { useTranslations } from "next-intl";
import Link from "next/link";
import { type FormEvent, useCallback, useEffect, useState } from "react";

import { ApiError, type MfaSetup, type MfaStatus, errorCode, mfaApi } from "@/lib/api";
import { useAuth } from "@/lib/auth-context";

export default function MfaSettingsPage() {
  const t = useTranslations("mfaSettings");
  const { user, refresh: refreshAuth } = useAuth();
  const [status, setStatus] = useState<MfaStatus | null>(null);
  const [setup, setSetup] = useState<MfaSetup | null>(null);
  const [totp, setTotp] = useState("");
  const [backupCodes, setBackupCodes] = useState<string[] | null>(null);
  // Whether this visit began as an enrolment: the status flips to
  // "enabled" on activation, and the page still has to offer the way in.
  const [enrolling, setEnrolling] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const describe = useCallback(
    (e: unknown, fallback: string) => {
      const code = errorCode(e);
      if (code === "invalid_totp" || (e instanceof ApiError && e.message === "invalid_totp")) {
        return t("errorInvalidCode");
      }
      return e instanceof ApiError ? e.message : fallback;
    },
    [t],
  );

  const refresh = useCallback(async () => {
    try {
      const s = await mfaApi.status();
      setStatus(s);
      if (s.enrolment_required) setEnrolling(true);
    } catch (e) {
      setErr(describe(e, t("errorLoad")));
    }
  }, [describe, t]);

  useEffect(() => {
    refresh();
  }, [refresh]);

  async function onStartSetup() {
    setErr(null);
    setBusy(true);
    try {
      setSetup(await mfaApi.setup());
      await refresh();
    } catch (e) {
      setErr(describe(e, t("errorSetup")));
    } finally {
      setBusy(false);
    }
  }

  async function onActivate(e: FormEvent) {
    e.preventDefault();
    setErr(null);
    setBusy(true);
    try {
      const res = await mfaApi.activate(totp.trim());
      setBackupCodes(res.backup_codes);
      setSetup(null);
      setTotp("");
      await refresh();
      // The enrolment session was just replaced by an ordinary one.
      if (enrolling) await refreshAuth();
    } catch (e) {
      setErr(describe(e, t("errorActivate")));
    } finally {
      setBusy(false);
    }
  }

  async function onDisable(e: FormEvent) {
    e.preventDefault();
    setErr(null);
    setBusy(true);
    try {
      await mfaApi.disable(totp.trim());
      setTotp("");
      setBackupCodes(null);
      await refresh();
    } catch (e) {
      setErr(describe(e, t("errorDisable")));
    } finally {
      setBusy(false);
    }
  }

  function downloadBackupCodes() {
    if (!backupCodes) return;
    const body = `${t("backupFileHeader")}\n\n${backupCodes.join("\n")}\n`;
    const blob = new Blob([body], { type: "text/plain" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "bvphoenix-backup-codes.txt";
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
  }

  if (status === null) {
    return (
      <div className="form">
        <p className="meta">{err ?? t("loading")}</p>
      </div>
    );
  }

  return (
    <div className="form" style={{ maxWidth: 560 }}>
      <h1>{t("title")}</h1>
      {!enrolling && (
        <p className="meta">
          <Link href="/studies">{t("back")}</Link>
        </p>
      )}
      {enrolling && !status.enabled && (
        <div className="card" style={{ padding: "0.75rem 1rem", marginBottom: "1rem" }}>
          <strong>{t("enrolTitle")}</strong>
          <p className="meta" style={{ margin: "0.35rem 0 0" }}>
            {t("enrolBody")}
          </p>
        </div>
      )}
      {err && <div className="error">{err}</div>}

      {backupCodes && (
        <div className="card" style={{ padding: "1rem", marginBottom: "1rem" }}>
          <h2>{t("backupTitle")}</h2>
          <p className="meta">{t("backupBody")}</p>
          <ul style={{ fontFamily: "monospace", columns: 2 }}>
            {backupCodes.map((c) => (
              <li key={c}>{c}</li>
            ))}
          </ul>
          <div className="actions">
            <button type="button" onClick={downloadBackupCodes}>
              {t("backupDownload")}
            </button>
            {enrolling && (
              <Link href="/studies" className="meta">
                {t("enrolContinue")}
              </Link>
            )}
          </div>
        </div>
      )}

      {status.enabled ? (
        <form onSubmit={onDisable}>
          <p>
            {status.enabled_at
              ? t("activeSince", {
                  date: new Date(status.enabled_at).toLocaleDateString(),
                  count: status.backup_codes_remaining,
                })
              : t("active", { count: status.backup_codes_remaining })}
          </p>
          {user?.is_admin ? (
            <p className="meta">{t("adminCannotDisable")}</p>
          ) : (
            <>
              <label>
                {t("disableLabel")}
                <input
                  type="text"
                  autoCapitalize="characters"
                  autoComplete="one-time-code"
                  required
                  value={totp}
                  onChange={(e) => setTotp(e.target.value)}
                />
              </label>
              <div className="actions">
                <button type="submit" disabled={busy}>
                  {busy ? "…" : t("disableSubmit")}
                </button>
              </div>
            </>
          )}
        </form>
      ) : setup ? (
        <form onSubmit={onActivate}>
          <p>{t("scanHint")}</p>
          <div style={{ textAlign: "center", margin: "1rem 0" }}>
            <img
              src={`data:image/png;base64,${setup.qr_png_base64}`}
              alt={t("qrAlt")}
              style={{ maxWidth: 220, width: "100%" }}
            />
          </div>
          <p className="meta" style={{ fontFamily: "monospace", wordBreak: "break-all" }}>
            {t("secret", { secret: setup.secret })}
          </p>
          <label>
            {t("activateLabel")}
            <input
              type="text"
              inputMode="numeric"
              autoComplete="one-time-code"
              required
              value={totp}
              onChange={(e) => setTotp(e.target.value)}
            />
          </label>
          <div className="actions">
            <button type="submit" disabled={busy}>
              {busy ? "…" : t("activateSubmit")}
            </button>
          </div>
        </form>
      ) : (
        <>
          <p>{status.pending ? t("pending") : t("disabled")}</p>
          <div className="actions">
            <button type="button" disabled={busy} onClick={onStartSetup}>
              {busy ? "…" : status.pending ? t("restartSetup") : t("startSetup")}
            </button>
          </div>
        </>
      )}
    </div>
  );
}
