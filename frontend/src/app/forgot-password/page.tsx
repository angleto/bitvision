"use client";

import { useTranslations } from "next-intl";
import Link from "next/link";
import { type FormEvent, useState } from "react";

import { ApiError, authApi } from "@/lib/api";

export default function ForgotPasswordPage() {
  const t = useTranslations("forgotPassword");
  const [email, setEmail] = useState("");
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // The backend answers 204 whether or not the address has an account,
  // so the "check your inbox" copy is the same either way.
  const [sent, setSent] = useState(false);

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setErr(null);
    setBusy(true);
    try {
      await authApi.forgotPassword(email.trim());
      setSent(true);
    } catch (e) {
      setErr(e instanceof ApiError && e.status === 429 ? t("errRateLimited") : t("errGeneric"));
    } finally {
      setBusy(false);
    }
  }

  if (sent) {
    return (
      <div className="form">
        <h1>{t("sentTitle")}</h1>
        <p className="meta">{t("sentBody", { email: email.trim() })}</p>
        <div className="actions">
          <Link href="/login" className="meta">
            {t("backToLogin")}
          </Link>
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
        {t("emailLabel")}
        <input
          type="email"
          autoComplete="email"
          required
          value={email}
          onChange={(e) => setEmail(e.target.value)}
        />
      </label>
      <div className="actions">
        <Link href="/login" className="meta">
          {t("backToLogin")}
        </Link>
        <button type="submit" disabled={busy}>
          {busy ? t("busy") : t("submit")}
        </button>
      </div>
    </form>
  );
}
