"use client";

import { useTranslations } from "next-intl";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useEffect } from "react";

import UniversalUploader from "@/components/UniversalUploader";
import { useAuth } from "@/lib/auth-context";

export default function UploadPage() {
  return (
    <Suspense fallback={null}>
      <UploadPageInner />
    </Suspense>
  );
}

function UploadPageInner() {
  const { user, status } = useAuth();
  const router = useRouter();
  const params = useSearchParams();
  const t = useTranslations("upload");

  // Uploads always need an owner subject — an anonymous caller has no
  // home for the resulting Study / Document rows, so we gate the whole
  // page behind the login wall.
  useEffect(() => {
    if (status === "ready" && !user) {
      router.replace("/login?next=/upload");
    }
  }, [status, user, router]);

  // Both params are optional: when provided, the uploader forwards them
  // to the upload session so the server can attach everything to a given
  // patient/folder instead of creating orphan studies.
  const patientId = params.get("patient_id") ?? undefined;
  const targetFolderId = params.get("folder_id") ?? undefined;

  return (
    <main className="uploader-page">
      <h1>{t("pageTitle")}</h1>
      <p className="meta">{t("pageIntro")}</p>
      {status === "ready" && user && (
        <UniversalUploader patientId={patientId} targetFolderId={targetFolderId} />
      )}
    </main>
  );
}
