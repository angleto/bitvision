"use client";

import { useTranslations } from "next-intl";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useEffect, useState } from "react";

import { authApi, setStoredToken } from "@/lib/api";

// ``already``: the address is verified and this link had already been
// used (a mail scanner, a second click, another device). The backend
// answers it as a success but opens no session, so the page sends the
// person to sign in rather than telling them the link is broken.
type Status = "pending" | "verifying" | "verified" | "already" | "failed" | "missing";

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

  useEffect(() => {
    // A React strict-mode double-effect would also re-spend the token.
    // We guard with the state transition: only the first "pending" run
    // proceeds to call the API.
    if (!token) {
      setStatus("missing");
      return;
    }
    if (status !== "pending") return;
    setStatus("verifying");
    authApi
      .verifyEmail(token)
      .then((out) => {
        if (out.status === "already_verified" || !out.access_token) {
          setStatus("already");
          return;
        }
        setStoredToken(out.access_token);
        setStatus("verified");
        // Small delay so the user sees the confirmation before redirect.
        setTimeout(() => router.push("/studies"), 1200);
      })
      .catch(() => setStatus("failed"));
  }, [token, status, router]);

  if (status === "verified") {
    return (
      <div className="form">
        <h1>{t("verifiedTitle")}</h1>
        <p>{t("verifiedBody")}</p>
      </div>
    );
  }
  if (status === "already") {
    return (
      <div className="form">
        <h1>{t("alreadyTitle")}</h1>
        <p>{t("alreadyBody")}</p>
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
        <div className="actions">
          <Link href="/login" className="meta">
            {t("signIn")}
          </Link>
          <Link href="/register" className="meta">
            {t("backToSignUp")}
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
