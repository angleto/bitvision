"use client";

// "Create an account to keep this access", for somebody holding a share
// link and no account.
//
// Asks for no password. The account gets one from the link mailed to its
// address, chosen by whoever reads the mail: a claim used to take a
// password here and convert the link on the spot, so anybody holding a
// link could register any address with a password of their own. Now the
// answer is "check your mail", the same whoever holds the address, and
// the guest access goes on until the mail's link is used.
//
// One component for the three places that offered the claim (the landing
// page, ``/keep-access``, and the legacy ``/shared/{token}`` page), so
// they cannot drift apart again.

import { useTranslations } from "next-intl";
import { type FormEvent, useState } from "react";

import { ApiError, errorCode } from "@/lib/api";

export type ClaimBody = { display_name?: string; email?: string };

export function ShareClaimForm({
  emailNeeded,
  defaultName,
  submit,
}: {
  /** The link names no addressee, so the person gives their own. */
  emailNeeded: boolean;
  defaultName?: string;
  /** The session route or the token route; both answer 202. */
  submit: (body: ClaimBody) => Promise<unknown>;
}) {
  const t = useTranslations("shareClaim");
  const [email, setEmail] = useState("");
  const [name, setName] = useState(defaultName ?? "");
  const [busy, setBusy] = useState(false);
  const [sent, setSent] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  async function onSubmit(e: FormEvent): Promise<void> {
    e.preventDefault();
    setBusy(true);
    setErr(null);
    try {
      const body: ClaimBody = {};
      if (name.trim()) body.display_name = name.trim();
      if (emailNeeded) body.email = email.trim();
      await submit(body);
      setSent(true);
    } catch (ex) {
      if (ex instanceof ApiError && ex.status === 429) setErr(t("errRateLimited"));
      else if (errorCode(ex) === "claim_pending") setErr(t("errPending"));
      else if (ex instanceof ApiError && ex.status === 409) setErr(t("errClaimed"));
      else if (ex instanceof ApiError && ex.status === 410) setErr(t("errGone"));
      else setErr(t("errGeneric"));
    } finally {
      setBusy(false);
    }
  }

  if (sent) {
    return (
      <output style={{ display: "block", marginTop: "0.5rem" }}>
        <strong>{t("sentTitle")}</strong>
        <p className="meta" style={{ margin: "0.3rem 0 0", fontSize: "0.9rem" }}>
          {emailNeeded ? t("sentBodyTo", { email: email.trim() }) : t("sentBody")}
        </p>
      </output>
    );
  }

  return (
    <form onSubmit={(e) => void onSubmit(e)} style={{ marginTop: "0.5rem" }}>
      {emailNeeded && (
        <label style={{ display: "block", marginBottom: "0.5rem" }}>
          <span className="meta">{t("emailLabel")}</span>
          <input
            type="email"
            required
            autoComplete="email"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            style={{ width: "100%" }}
          />
        </label>
      )}
      <label style={{ display: "block", marginBottom: "0.5rem" }}>
        <span className="meta">{t("nameLabel")}</span>
        <input
          autoComplete="name"
          value={name}
          onChange={(e) => setName(e.target.value)}
          style={{ width: "100%" }}
        />
      </label>
      <p className="meta" style={{ fontSize: "0.85rem", marginTop: 0 }}>
        {t("howItWorks")}
      </p>
      <button type="submit" disabled={busy} style={{ width: "100%" }}>
        {busy ? t("busy") : t("submit")}
      </button>
      {err && (
        <p className="error" role="alert" style={{ marginTop: "0.5rem" }}>
          {err}
        </p>
      )}
    </form>
  );
}
