"use client";

// Per-patient calendar tab. Renders <EventCalendar> bound to a single
// patient. The shared site chrome (sidebar / breadcrumbs) lives in
// the parent layout; this page is intentionally thin.

import { useTranslations } from "next-intl";
import Link from "next/link";
import { useParams, useSearchParams } from "next/navigation";

import EventCalendar from "@/components/EventCalendar";
import type { CalendarView } from "@/components/calendar/CalendarToolbar";
import { useRecordPowers } from "@/lib/useRecordPowers";

export default function PatientCalendarPage() {
  const t = useTranslations("calendar");
  const params = useParams<{ id: string }>();
  const search = useSearchParams();
  const canWrite = useRecordPowers(params.id)?.canWrite ?? false;
  const v = search.get("view");
  const initialView: CalendarView =
    v === "day" || v === "week" || v === "month" || v === "agenda" ? v : "week";

  if (!params.id) return null;

  return (
    <main>
      <Link href={`/patients/${params.id}`} className="back-link">
        ← {t("backToRecord")}
      </Link>
      <h1>{t("recordTitle")}</h1>
      <EventCalendar patientId={params.id} initialView={initialView} canWrite={canWrite} />
    </main>
  );
}
