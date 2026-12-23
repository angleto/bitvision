"use client";

// The address of the account: it is what every recovery goes through, so the
// page says so and lets the person move it while they can still sign in.

import { useTranslations } from "next-intl";
import { type FormEvent, useEffect, useState } from "react";

import PasswordField from "@/components/PasswordField";
import { ApiError, authApi, errorCode, mfaApi } from "@/lib/api";
import { useAuth } from "@/lib/auth-context";

const KNOWN: Record<string, string> = {
  password_required: "errPassword",
  mfa_required: "errCode",
  invalid_totp: "errCode",
  login_locked: "errLocked",
};

export default function AccountSettingsPage() {
  const t = useTranslations("accountSettings");
  const { user } = useAuth();
  const [secondStep, setSecondStep] = useState(false);
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [sentTo, setSentTo] = useState<string | null>(null);

  useEffect(() => {
    mfaApi
      .status()
      .then((s) => setSecondStep(s.enabled))
      // The server asks for the code anyway; then the box appears.
      .catch(() => setSecondStep(false));
  }, []);

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setErr(null);
    try {
      await authApi.requestEmailChange(email.trim(), password, code.trim() || null);
      setSentTo(email.trim());
      setPassword("");
      setCode("");
    } catch (e) {
      const known = KNOWN[errorCode(e) ?? ""];
      if (errorCode(e) === "mfa_required") setSecondStep(true);
      setErr(known ? t(known) : e instanceof ApiError ? e.message : t("errGeneric"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <main>
      <form className="form form--wide" onSubmit={(e) => void onSubmit(e)}>
        <h1>{t("title")}</h1>
        <p>{t("current", { email: user?.email ?? "" })}</p>
        <p className="meta">{t("why")}</p>
        {sentTo ? (
          <output className="notice">{t("sent", { email: sentTo })}</output>
        ) : (
          <>
            <h2>{t("change")}</h2>
            {err && (
              <p className="error" role="alert">
                {err}
              </p>
            )}
            <label>
              {t("newEmail")}
              <input
                type="email"
                autoComplete="email"
                required
                value={email}
                onChange={(e) => setEmail(e.target.value)}
              />
            </label>
            <PasswordField
              label={t("password")}
              value={password}
              onChange={setPassword}
              autoComplete="current-password"
            />
            {secondStep && (
              <label>
                {t("code")}
                <input
                  autoComplete="one-time-code"
                  autoCapitalize="characters"
                  required
                  value={code}
                  onChange={(e) => setCode(e.target.value)}
                />
              </label>
            )}
            <button type="submit" disabled={busy}>
              {busy ? t("busy") : t("submit")}
            </button>
          </>
        )}
      </form>
    </main>
  );
}
