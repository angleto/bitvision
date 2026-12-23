"use client";

// Asking for an account. No password here: the link mailed to the address
// sets it, so only whoever reads that mail can choose it. A registration
// that took a password let anybody register another person's address with
// a password of their own, which the owner then validated by confirming.
//
// The answer is the same whether or not the address already has an
// account (what differs goes to the mailbox), so the page always says
// "check your mail", and the copy covers both cases.

import { useTranslations } from "next-intl";
import Link from "next/link";
import { type FormEvent, useState } from "react";

import { ApiError, authApi } from "@/lib/api";

export default function RegisterPage() {
  const t = useTranslations("register");
  const [email, setEmail] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [sent, setSent] = useState(false);
  const [resent, setResent] = useState(false);

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setErr(null);
    setBusy(true);
    try {
      await authApi.register(email.trim(), displayName.trim());
      setSent(true);
    } catch (e) {
      setErr(e instanceof ApiError && e.status === 429 ? t("errRateLimited") : t("errGeneric"));
    } finally {
      setBusy(false);
    }
  }

  async function onResend() {
    try {
      await authApi.resendVerification(email.trim().toLowerCase());
    } catch {
      // 202 whatever the address; nothing more to report than "we tried".
    }
    setResent(true);
  }

  if (sent) {
    return (
      <div className="form">
        <h1>{t("sentTitle")}</h1>
        <p>{t("sentBody", { email: email.trim() })}</p>
        <p className="meta">{t("sentExisting")}</p>
        {resent && <output className="meta">{t("resendDone")}</output>}
        <div className="actions">
          <Link href="/login" className="meta">
            {t("backToLogin")}
          </Link>
          {!resent && (
            <button type="button" onClick={() => void onResend()}>
              {t("resendAction")}
            </button>
          )}
        </div>
      </div>
    );
  }

  return (
    <form className="form" onSubmit={(e) => void onSubmit(e)}>
      <h1>{t("title")}</h1>
      <p className="meta">{t("intro")}</p>
      {err && (
        <div className="error" role="alert">
          {err}
        </div>
      )}
      <label>
        {t("nameLabel")}
        <input
          required
          autoComplete="name"
          value={displayName}
          onChange={(e) => setDisplayName(e.target.value)}
        />
      </label>
      <label>
        {t("emailLabel")}
        <input
          type="email"
          autoComplete="email"
          required
          value={email}
          onChange={(e) => setEmail(e.target.value)}
        />
      </label>
      <p className="meta" style={{ fontSize: "var(--bv-t-xs)" }}>
        {t.rich("legalLinks", {
          terms: (chunks) => <Link href="/terms">{chunks}</Link>,
          privacy: (chunks) => <Link href="/privacy">{chunks}</Link>,
        })}
      </p>
      <div className="actions">
        <Link href="/login" className="meta">
          {t("haveAccount")}
        </Link>
        <button type="submit" disabled={busy}>
          {busy ? t("busy") : t("submit")}
        </button>
      </div>
    </form>
  );
}
