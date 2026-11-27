"use client";

// Choosing a password from a link sent to the mailbox.
//
// The verification link and the password reset are the same act on the
// server (``services/mailbox_proof.py``): whoever reads the mail chooses
// the password, the address counts as proved, and every earlier session
// ends. One form for both, so the two pages ask the same thing the same
// way.

import { useTranslations } from "next-intl";
import { type FormEvent, useState } from "react";

import type { TermsVersions } from "@/lib/api";

const MIN_LENGTH = 8;

export function SetPasswordForm({
  email,
  terms,
  onSubmit,
  error,
}: {
  /** The address being proved, when known: shown, and given to the
   * browser's password manager as the username. */
  email?: string | null;
  /** The versions of the terms and the privacy policy to accept, when
   * the server asks for it (a first proof, texts in force). The box links
   * both texts, must be ticked, and what is sent back is exactly these
   * versions, so the record names the texts this page showed. */
  terms?: TermsVersions | null;
  onSubmit: (password: string, accepted: TermsVersions | null) => Promise<void>;
  error?: string | null;
}) {
  const t = useTranslations("setPassword");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [localErr, setLocalErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [accepted, setAccepted] = useState(false);

  async function submit(e: FormEvent): Promise<void> {
    e.preventDefault();
    setLocalErr(null);
    if (password.length < MIN_LENGTH) {
      setLocalErr(t("tooShort", { min: MIN_LENGTH }));
      return;
    }
    if (password !== confirm) {
      setLocalErr(t("mismatch"));
      return;
    }
    if (terms && !accepted) {
      setLocalErr(t("termsRequired"));
      return;
    }
    setBusy(true);
    try {
      await onSubmit(password, terms ? terms : null);
    } finally {
      setBusy(false);
    }
  }

  const shown = localErr ?? error ?? null;
  return (
    <form className="form" onSubmit={(e) => void submit(e)}>
      {email && (
        <>
          <p className="meta">{t("forAddress", { email })}</p>
          {/* Lets the password manager file the new password under the
              right account. */}
          <input type="email" autoComplete="username" value={email} readOnly hidden />
        </>
      )}
      {shown && (
        <div className="error" role="alert">
          {shown}
        </div>
      )}
      <label>
        {t("newLabel", { min: MIN_LENGTH })}
        <input
          type="password"
          autoComplete="new-password"
          required
          minLength={MIN_LENGTH}
          value={password}
          onChange={(e) => setPassword(e.target.value)}
        />
      </label>
      <label>
        {t("confirmLabel")}
        <input
          type="password"
          autoComplete="new-password"
          required
          minLength={MIN_LENGTH}
          value={confirm}
          onChange={(e) => setConfirm(e.target.value)}
        />
      </label>
      {terms && (
        <label style={{ display: "flex", gap: "0.5rem", alignItems: "flex-start" }}>
          <input
            type="checkbox"
            required
            checked={accepted}
            onChange={(e) => setAccepted(e.target.checked)}
            style={{ width: "auto", marginTop: "0.2rem" }}
          />
          <span>
            {t.rich("termsAccept", {
              terms: (chunks) => (
                <a href="/terms" target="_blank" rel="noreferrer noopener">
                  {chunks}
                </a>
              ),
              privacy: (chunks) => (
                <a href="/privacy" target="_blank" rel="noreferrer noopener">
                  {chunks}
                </a>
              ),
            })}
          </span>
        </label>
      )}
      <div className="actions">
        <button type="submit" disabled={busy}>
          {busy ? t("busy") : t("submit")}
        </button>
      </div>
    </form>
  );
}
