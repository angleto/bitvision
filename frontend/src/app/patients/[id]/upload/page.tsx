"use client";

// Adding files to one record, at an address of its own. The same uploader opens
// as a dialog from the record page, where the current folder is the target.

import { useTranslations } from "next-intl";
import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { useEffect } from "react";

import UniversalUploader from "@/components/UniversalUploader";
import { useAuth } from "@/lib/auth-context";

export default function PatientUploadPage() {
  const params = useParams<{ id: string }>();
  const router = useRouter();
  const { user, status } = useAuth();
  const t = useTranslations("patientUpload");

  useEffect(() => {
    if (status === "ready" && !user) {
      router.replace(`/login?next=/patients/${params.id}/upload`);
    }
  }, [status, user, router, params.id]);

  return (
    <main className="uploader-page">
      <p className="meta">
        <Link href={`/patients/${params.id}`}>{t("backToFascicolo")}</Link>
      </p>
      <h1>{t("title")}</h1>
      {status === "ready" && user && <UniversalUploader patientId={params.id} />}
    </main>
  );
}
