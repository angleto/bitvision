"use client";

// Landing page of the mailed MFA-enrolment link.
//
// An admin who signs in without a second factor while the platform
// requires one is mailed a one-time link (backend
// ``services/mfa_enrolment.py``). The password alone opens nothing; the
// link opens a fifteen-minute session that can only set the factor up.
//
// The link is spent on a click, not on load: company mail scanners open
// every link before the person does, and spending it on load would hand
// the scanner the session and leave the admin with a dead link (the same
// reason ``/verify-email`` was made idempotent).

import { useTranslations } from "next-intl";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useState } from "react";

import { authApi } from "@/lib/api";
import { useAuth } from "@/lib/auth-context";

export default function MfaEnrolPage() {
  const t = useTranslations("mfaEnrol");
  return (
    <Suspense
      fallback={
        <div className="form">
          <p className="meta">{t("loading")}</p>
        </div>
      }
    >
      <MfaEnrolInner />
    </Suspense>
  );
}

function MfaEnrolInner() {
  const t = useTranslations("mfaEnrol");
  const router = useRouter();
  const token = useSearchParams().get("token");
  const { refresh } = useAuth();
  const [state, setState] = useState<"idle" | "busy" | "failed">("idle");

  async function onContinue() {
    if (!token) return;
    setState("busy");
    try {
      await authApi.openMfaEnrolment(token);
      await refresh();
      router.push("/settings/mfa");
    } catch {
      // ``enrolment_link_invalid`` covers expired, used, and "nothing
      // left to enrol"; anything else is shown the same way, because the
      // remedy is the same: sign in again for a new link.
      setState("failed");
    }
  }

  if (!token || state === "failed") {
    return (
      <div className="form">
        <h1>{t("title")}</h1>
        <div className="error">{token ? t("linkInvalid") : t("linkMissing")}</div>
        <div className="actions">
          <Link href="/login" className="meta">
            {t("signInAgain")}
          </Link>
        </div>
      </div>
    );
  }

  return (
    <div className="form">
      <h1>{t("title")}</h1>
      <p>{t("intro")}</p>
      <div className="actions">
        <button type="button" onClick={onContinue} disabled={state === "busy"}>
          {state === "busy" ? "…" : t("continue")}
        </button>
      </div>
      <p className="meta">{t("notYou")}</p>
    </div>
  );
}
