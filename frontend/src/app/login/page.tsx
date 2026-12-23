"use client";

import { useTranslations } from "next-intl";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { type FormEvent, Suspense, useEffect, useState } from "react";

import PasswordField from "@/components/PasswordField";
import { authApi, systemApi } from "@/lib/api";
import { useAuth } from "@/lib/auth-context";
import { loginOutcome, oidcErrorKey } from "@/lib/authErrors";
import { safeInternalPath } from "@/lib/safe-redirect";

export default function LoginPage() {
  return (
    <Suspense
      fallback={
        <div className="form">
          <FallbackMeta />
        </div>
      }
    >
      <LoginForm />
    </Suspense>
  );
}

function FallbackMeta() {
  // Hooks must be called inside a component, so the loading fallback
  // is its own tiny component.
  const t = useTranslations("common");
  return <p className="meta">{t("loading")}</p>;
}

function LoginForm() {
  const router = useRouter();
  const search = useSearchParams();
  const { login, loginMfa } = useAuth();
  const t = useTranslations("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  // When the backend signals ``mfa_required`` we pivot to a second step
  // that asks for the TOTP code in addition to the credentials already
  // captured. Keeping the email/password in state means the user does
  // not have to retype them.
  const [mfaRequired, setMfaRequired] = useState(false);
  const [totpCode, setTotpCode] = useState("");
  const [err, setErr] = useState<string | null>(null);
  // A 403 ``email_not_verified`` is not an error the user can retype
  // their way out of: the credentials were right and the account is
  // simply unusable until the address is confirmed. It used to render
  // as the raw English detail with no way forward, which is how an
  // account created by the share-link claim flow looked exactly like a
  // forgotten password. This is the actionable state instead.
  const [needsVerification, setNeedsVerification] = useState(false);
  const [enrolmentMailSent, setEnrolmentMailSent] = useState(false);
  const tEnrol = useTranslations("mfaEnrol");
  const [resendState, setResendState] = useState<"idle" | "sending" | "sent">("idle");
  const [busy, setBusy] = useState(false);
  // Offered only when the backend has an issuer configured; the button
  // used to be absent altogether, so SSO was reachable by URL only.
  const [ssoOn, setSsoOn] = useState(false);
  // Where SSO sends the browser back when it could not sign it in
  // (``/login?oidc_error=...``); it used to land here with nothing said.
  const oidcKey = oidcErrorKey(search.get("oidc_error"));

  useEffect(() => {
    systemApi
      .features()
      .then((f) => setSsoOn(Boolean(f.oidc_login)))
      .catch(() => setSsoOn(false));
  }, []);

  async function resendVerification() {
    setResendState("sending");
    try {
      await authApi.resendVerification(email.trim().toLowerCase());
    } catch {
      // The endpoint answers 202 whether or not the address is
      // registered — deliberately, so it cannot be used to discover
      // accounts. There is correspondingly nothing useful to report on
      // failure beyond "we tried".
    }
    setResendState("sent");
  }

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setErr(null);
    setBusy(true);
    try {
      if (mfaRequired) {
        await loginMfa(email, password, totpCode.trim());
      } else {
        await login(email, password);
      }
      // Validate ``?next=`` before redirecting to defend against the
      // open-redirect / phishing vector: a crafted
      // ``/login?next=https://evil.example`` would otherwise punt the
      // freshly-authenticated user off-origin.
      const dest = safeInternalPath(search.get("next"), "/patients");
      // ``/api/*`` targets are served by the backend (e.g. the
      // auth-gated Swagger docs at /api/docs), not by the SPA router.
      // ``router.push`` would try to resolve them as app routes and
      // fail; hard-navigate instead so the browser issues a real
      // request (carrying the freshly-set session cookie) to the
      // ingress, which routes /api/* to the backend.
      if (dest.startsWith("/api/")) {
        window.location.assign(dest);
      } else {
        router.push(dest);
      }
    } catch (e) {
      // Stable codes, said in the reader's language (``lib/authErrors``);
      // the server's English sentence used to be printed as it came.
      const outcome = loginOutcome(e);
      if (outcome.kind === "mfa_required") {
        setMfaRequired(true);
        setErr(null);
      } else if (outcome.kind === "enrolment_mail_sent") {
        // Right password, admin without a second factor: a one-time link
        // to set it up went to the account's address. The password alone
        // opens nothing, so there is nothing more to do on this form.
        setEnrolmentMailSent(true);
        setErr(null);
      } else if (outcome.kind === "verify_required") {
        setNeedsVerification(true);
        setResendState("idle");
        setErr(null);
      } else {
        setErr(t(outcome.key));
      }
    } finally {
      setBusy(false);
    }
  }

  // The address is right, the password is right, and the account still
  // cannot be used. Nothing on the login form can fix that, so the form
  // steps aside for the one action that can.
  // An admin without a second factor: the password was right, and the
  // link that sets the factor up went to the account's address.
  if (enrolmentMailSent) {
    return (
      <div className="form">
        <h1>{t("title")}</h1>
        <output
          style={{
            display: "block",
            padding: "0.75rem 0.9rem",
            borderRadius: "var(--bv-r-sm)",
            background: "var(--bv-info-soft)",
            color: "var(--bv-fg)",
            fontSize: "var(--bv-t-sm)",
          }}
        >
          <p style={{ margin: 0 }}>{tEnrol("mailSentTitle")}</p>
          <p style={{ margin: "0.4rem 0 0", color: "var(--bv-fg-soft)" }}>
            {tEnrol("mailSentBody", { email: email.trim().toLowerCase() })}
          </p>
        </output>
        <button type="button" className="ghost" onClick={() => setEnrolmentMailSent(false)}>
          {t("verifyBack")}
        </button>
      </div>
    );
  }

  if (needsVerification) {
    return (
      <div className="form">
        <h1>{t("title")}</h1>
        {/* <output> carries role="status" implicitly, so a screen
            reader announces the state change without an explicit role. */}
        <output
          style={{
            display: "block",
            padding: "0.75rem 0.9rem",
            borderRadius: "var(--bv-r-sm)",
            background: "var(--bv-info-soft)",
            color: "var(--bv-fg)",
            fontSize: "var(--bv-t-sm)",
          }}
        >
          <p style={{ margin: 0 }}>{t("verifyRequiredTitle")}</p>
          <p style={{ margin: "0.4rem 0 0", color: "var(--bv-fg-soft)" }}>
            {t("verifyRequiredBody", { email: email.trim().toLowerCase() })}
          </p>
        </output>
        {resendState === "sent" ? (
          <output className="meta">
            {t("verifyResendDone", { email: email.trim().toLowerCase() })}
          </output>
        ) : (
          <button type="button" onClick={resendVerification} disabled={resendState === "sending"}>
            {resendState === "sending" ? t("verifyResendSending") : t("verifyResendAction")}
          </button>
        )}
        <button
          type="button"
          className="ghost"
          onClick={() => {
            setNeedsVerification(false);
            setResendState("idle");
          }}
        >
          {t("verifyBack")}
        </button>
      </div>
    );
  }

  return (
    <form className="form" onSubmit={onSubmit}>
      <h1>{t("title")}</h1>
      {oidcKey && !err && (
        <div className="error" role="alert">
          {t(oidcKey)}
        </div>
      )}
      {err && (
        <div className="error" role="alert">
          {err}
        </div>
      )}
      {!mfaRequired && (
        <>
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
          <PasswordField
            label={t("passwordLabel")}
            value={password}
            onChange={setPassword}
            autoComplete="current-password"
          />
        </>
      )}
      {mfaRequired && (
        <>
          <p className="meta">{t("mfaTitle")}</p>
          <label>
            {t("mfaCodeLabel")}
            <input
              type="text"
              // Not a numeric keypad: the backup codes have letters.
              autoCapitalize="characters"
              autoComplete="one-time-code"
              required
              value={totpCode}
              onChange={(e) => setTotpCode(e.target.value)}
            />
          </label>
        </>
      )}
      {mfaRequired && <p className="meta">{t("mfaNoPhone")}</p>}
      <button type="submit" className="form__submit" disabled={busy}>
        {busy ? t("submitBusy") : mfaRequired ? t("mfaVerify") : t("submit")}
      </button>
      <div className="form__help">
        {mfaRequired ? (
          <button
            type="button"
            className="link-btn"
            onClick={() => {
              setMfaRequired(false);
              setTotpCode("");
              setErr(null);
            }}
          >
            {t("mfaUseDifferentAccount")}
          </button>
        ) : (
          <Link href="/forgot-password">{t("forgotPassword")}</Link>
        )}
        <Link href="/cannot-sign-in">{t("cannotSignIn")}</Link>
      </div>
      {!mfaRequired && (
        <p className="form__aside">
          <Link href="/register">{t("noAccount")}</Link>
        </p>
      )}
      {ssoOn && !mfaRequired && (
        <a
          className="meta"
          style={{ display: "block", marginTop: "0.75rem", textAlign: "center" }}
          href={`/api/auth/oidc/login?${new URLSearchParams({
            next: safeInternalPath(search.get("next"), "/patients"),
          }).toString()}`}
        >
          {t("ssoButton")}
        </a>
      )}
    </form>
  );
}
