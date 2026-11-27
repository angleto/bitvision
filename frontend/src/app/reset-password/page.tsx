"use client";

import { useTranslations } from "next-intl";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useState } from "react";

import { SetPasswordForm } from "@/components/SetPasswordForm";
import { ApiError, type TermsVersions, authApi, errorCode } from "@/lib/api";

export default function ResetPasswordPage() {
  const t = useTranslations("resetPassword");
  return (
    <Suspense
      fallback={
        <div className="form">
          <p className="meta">{t("loading")}</p>
        </div>
      }
    >
      <ResetPasswordInner />
    </Suspense>
  );
}

function ResetPasswordInner() {
  const t = useTranslations("resetPassword");
  const router = useRouter();
  const search = useSearchParams();
  // Read once at mount, so a rerender after the router refreshes the
  // params does not drop it.
  const [token] = useState(() => search.get("token") ?? "");
  const [err, setErr] = useState<string | null>(null);
  const [done, setDone] = useState(false);
  // Asked for only when this reset is the first proof of the address
  // (an account never confirmed) and the terms are in force: the server
  // answers 422 with the versions, and the form shows the box.
  const [terms, setTerms] = useState<TermsVersions | null>(null);

  async function submit(password: string, accepted: TermsVersions | null): Promise<void> {
    setErr(null);
    try {
      await authApi.resetPassword(token, password, accepted);
      setDone(true);
      setTimeout(() => router.push("/login"), 1500);
    } catch (e) {
      if (errorCode(e) === "terms_acceptance_required") {
        setTerms((e as ApiError & { detail: { terms: TermsVersions } }).detail.terms);
        setErr(t("termsNeeded"));
      } else if (e instanceof ApiError && e.status === 400) setErr(t("errInvalidLink"));
      else if (e instanceof ApiError && e.status === 429) setErr(t("errRateLimited"));
      else setErr(t("errGeneric"));
    }
  }

  if (done) {
    return (
      <div className="form">
        <h1>{t("doneTitle")}</h1>
        <p className="meta">{t("doneBody")}</p>
      </div>
    );
  }

  if (!token) {
    return (
      <div className="form">
        <h1>{t("title")}</h1>
        <div className="error">{t("missingToken")}</div>
        <div className="actions">
          <Link href="/forgot-password" className="meta">
            {t("requestNew")}
          </Link>
        </div>
      </div>
    );
  }

  return (
    <div>
      <div className="form" style={{ paddingBottom: 0 }}>
        <h1>{t("title")}</h1>
        <p className="meta">{t("intro")}</p>
      </div>
      <SetPasswordForm terms={terms} onSubmit={submit} error={err} />
      <div className="form" style={{ paddingTop: 0 }}>
        <div className="actions">
          <Link href="/forgot-password" className="meta">
            {t("requestNew")}
          </Link>
          <Link href="/login" className="meta">
            {t("backToLogin")}
          </Link>
        </div>
      </div>
    </div>
  );
}
