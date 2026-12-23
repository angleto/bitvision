"use client";

// "Already have an account?" for somebody holding a share link.
//
// Signs in to the existing account FROM the guest session and keeps the
// link's access on it, in one request (``/api/share-sessions/attach``),
// without leaving the page. It replaces a redirect to
// ``/login?then=bind`` that replaced the guest cookie first and then
// dropped the reason when the attach was refused, so the person ended up
// on a record their account could not see and had lost the guest access
// too. Here nothing changes unless sign-in and attach both succeed, and a
// refusal is said in words, with the next step.

import { useTranslations } from "next-intl";
import { type FormEvent, useState } from "react";

import { authApi } from "@/lib/api";
import { type ShareAttachOutcome, shareAttachOutcome } from "@/lib/shareAttach";

export function ShareAttachForm({
  defaultEmail,
  onAttached,
}: {
  defaultEmail?: string;
  onAttached: () => void;
}) {
  const t = useTranslations("shareAttach");
  const [email, setEmail] = useState(defaultEmail ?? "");
  const [password, setPassword] = useState("");
  const [totp, setTotp] = useState("");
  const [needsTotp, setNeedsTotp] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<Exclude<ShareAttachOutcome, "mfa_required"> | null>(null);

  async function onSubmit(e: FormEvent): Promise<void> {
    e.preventDefault();
    setBusy(true);
    setErr(null);
    try {
      await authApi.shareSessionAttach({
        email: email.trim(),
        password,
        ...(needsTotp && totp.trim() ? { totp_code: totp.trim() } : {}),
      });
      onAttached();
    } catch (ex) {
      const outcome = shareAttachOutcome(ex);
      if (outcome === "mfa_required") {
        setNeedsTotp(true);
      } else {
        setErr(outcome);
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <form onSubmit={(e) => void onSubmit(e)} style={{ marginTop: "0.5rem" }}>
      <p className="meta" style={{ fontSize: "var(--bv-t-sm)", marginTop: 0 }}>
        {t("body")}
      </p>
      <label style={{ display: "block", marginBottom: "0.5rem" }}>
        <span className="meta">{t("emailLabel")}</span>
        <input
          type="email"
          required
          autoComplete="username"
          value={email}
          onChange={(e) => setEmail(e.target.value)}
          style={{ width: "100%" }}
        />
      </label>
      <label style={{ display: "block", marginBottom: "0.5rem" }}>
        <span className="meta">{t("passwordLabel")}</span>
        <input
          type="password"
          required
          autoComplete="current-password"
          value={password}
          onChange={(e) => setPassword(e.target.value)}
          style={{ width: "100%" }}
        />
      </label>
      {needsTotp && (
        <label style={{ display: "block", marginBottom: "0.5rem" }}>
          <span className="meta">{t("totpLabel")}</span>
          <input
            inputMode="numeric"
            autoComplete="one-time-code"
            required
            // biome-ignore lint/a11y/noAutofocus: the field appears because the server asked for it
            autoFocus
            value={totp}
            onChange={(e) => setTotp(e.target.value)}
            style={{ width: "100%" }}
          />
          <span className="meta" style={{ fontSize: "var(--bv-t-xs)" }}>
            {t("totpHint")}
          </span>
        </label>
      )}
      <button type="submit" disabled={busy} style={{ width: "100%" }}>
        {busy ? t("busy") : t("submit")}
      </button>
      {err && (
        <p className="error" role="alert" style={{ marginTop: "0.5rem" }}>
          {t(err)}
        </p>
      )}
      <a href="/forgot-password" className="meta" style={{ display: "block", marginTop: "0.5rem" }}>
        {t("forgotPassword")}
      </a>
    </form>
  );
}
