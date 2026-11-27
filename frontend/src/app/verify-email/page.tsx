"use client";

import { useTranslations } from "next-intl";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { type FormEvent, Suspense, useEffect, useState } from "react";

import { SetPasswordForm } from "@/components/SetPasswordForm";
import { ApiError, type TermsVersions, authApi, errorCode } from "@/lib/api";

// The link a registration (or a share-link claim) mails proves the
// address AND sets the password, in two calls: on load the page sends the
// token alone, which spends nothing (a mail scanner that opened the link
// first changed nothing), and the server says what the link is for; the
// password goes with the second call. A link that only confirmed the
// address let whoever registered it keep the password they had chosen.
//
// ``already``: the address is confirmed and this link had been used (a
// mail scanner, a second click, another device). A success that opens no
// session, so the page sends the person to sign in.
// ``signIn``: confirmed and password set, but the account signs in with
// more than a password (a second factor), so no session was opened here.
type Status =
  | "pending"
  | "checking"
  | "choose"
  | "verified"
  | "signIn"
  | "already"
  | "failed"
  | "missing";

export default function VerifyEmailPage() {
  const t = useTranslations("verifyEmail");
  return (
    <Suspense
      fallback={
        <div className="form">
          <p className="meta">{t("loading")}</p>
        </div>
      }
    >
      <VerifyEmailInner />
    </Suspense>
  );
}

function VerifyEmailInner() {
  const t = useTranslations("verifyEmail");
  const router = useRouter();
  const search = useSearchParams();
  const token = search.get("token");
  const [status, setStatus] = useState<Status>("pending");
  const [email, setEmail] = useState<string | null>(null);
  const [terms, setTerms] = useState<TermsVersions | null>(null);
  const [submitErr, setSubmitErr] = useState<string | null>(null);

  useEffect(() => {
    if (!token) {
      setStatus("missing");
      return;
    }
    if (status !== "pending") return;
    setStatus("checking");
    authApi
      .verifyEmail(token)
      .then((out) => {
        if (out.status === "password_required") {
          setEmail(out.email);
          setTerms(out.terms);
          setStatus("choose");
        } else {
          setStatus("already");
        }
      })
      .catch(() => setStatus("failed"));
  }, [token, status]);

  async function choose(password: string, accepted: TermsVersions | null): Promise<void> {
    if (!token) return;
    setSubmitErr(null);
    try {
      const out = await authApi.verifyEmail(token, password, accepted);
      if (out.status === "already_verified") {
        setStatus("already");
      } else if (out.access_token) {
        setStatus("verified");
        // The session cookie is set; a moment to read the confirmation.
        setTimeout(() => router.push("/studies"), 1200);
      } else {
        setStatus("signIn");
      }
    } catch (e) {
      if (errorCode(e) === "terms_acceptance_required") {
        // The texts changed while the page was open: show the current
        // versions and ask again.
        setTerms((e as ApiError & { detail: { terms: TermsVersions } }).detail.terms);
        setSubmitErr(t("termsChanged"));
      } else if (e instanceof ApiError && e.status === 429) setSubmitErr(t("errRateLimited"));
      else if (e instanceof ApiError && e.status === 400) setStatus("failed");
      else setSubmitErr(t("errGeneric"));
    }
  }

  if (status === "choose") {
    return (
      <div>
        <div className="form" style={{ paddingBottom: 0 }}>
          <h1>{t("chooseTitle")}</h1>
          <p className="meta">{t("chooseBody")}</p>
        </div>
        <SetPasswordForm email={email} terms={terms} onSubmit={choose} error={submitErr} />
      </div>
    );
  }
  if (status === "verified") {
    return (
      <div className="form">
        <h1>{t("verifiedTitle")}</h1>
        <p>{t("verifiedBody")}</p>
      </div>
    );
  }
  if (status === "signIn" || status === "already") {
    return (
      <div className="form">
        <h1>{status === "signIn" ? t("verifiedTitle") : t("alreadyTitle")}</h1>
        <p>{status === "signIn" ? t("signInBody") : t("alreadyBody")}</p>
        <div className="actions">
          <Link href="/login" className="meta">
            {t("signIn")}
          </Link>
        </div>
      </div>
    );
  }
  if (status === "failed" || status === "missing") {
    return (
      <div className="form">
        <h1>{t("failedTitle")}</h1>
        <div className="error">{status === "missing" ? t("missingToken") : t("failedBody")}</div>
        <ResendLink />
        <div className="actions">
          <Link href="/login" className="meta">
            {t("signIn")}
          </Link>
        </div>
      </div>
    );
  }
  return (
    <div className="form">
      <h1>{t("verifyingTitle")}</h1>
      <p className="meta">{t("verifyingBody")}</p>
    </div>
  );
}

/** A dead link is not a dead end: ask for a new one here. The answer is
 * the same whether or not the address has an account. */
function ResendLink() {
  const t = useTranslations("verifyEmail");
  const [email, setEmail] = useState("");
  const [state, setState] = useState<"idle" | "sending" | "sent">("idle");

  async function onSubmit(e: FormEvent): Promise<void> {
    e.preventDefault();
    setState("sending");
    try {
      await authApi.resendVerification(email.trim().toLowerCase());
    } catch {
      // 202 whatever the address; nothing more to report than "we tried".
    }
    setState("sent");
  }

  if (state === "sent") {
    return <output className="meta">{t("resendDone", { email: email.trim() })}</output>;
  }
  return (
    <form onSubmit={(e) => void onSubmit(e)}>
      <label>
        {t("resendLabel")}
        <input
          type="email"
          autoComplete="email"
          required
          value={email}
          onChange={(e) => setEmail(e.target.value)}
        />
      </label>
      <button type="submit" disabled={state === "sending"}>
        {state === "sending" ? t("resendSending") : t("resendAction")}
      </button>
    </form>
  );
}
