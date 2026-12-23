"use client";

// Toolbar above any calendar view: prev / today / next, view switcher
// (day / week / month / agenda), status multi-select chips, and the
// "Pianifica visita" button that opens PlanEventDialog.

import { useLocale, useTranslations } from "next-intl";

import FilterPanel, { FilterChip, FilterGroup } from "@/components/FilterPanel";
import { authedDownload } from "@/lib/api";
import type { EventStatus } from "@/lib/api_records";

export type CalendarView = "day" | "week" | "month" | "agenda";

const VIEWS: readonly CalendarView[] = ["day", "week", "month", "agenda"];

interface Props {
  view: CalendarView;
  onChangeView: (v: CalendarView) => void;
  // Centre of the visible range; the parent computes the actual
  // [from, to] window from this + view.
  anchorDate: Date;
  onPrev: () => void;
  onToday: () => void;
  onNext: () => void;
  // Multi-select status filter. Empty array means "show all".
  statuses: ReadonlySet<EventStatus>;
  onToggleStatus: (s: EventStatus) => void;
  onClearStatuses: () => void;
  /** Absent where the person may only read the record. */
  onPlan?: () => void;
  exportIcsUrl?: string;
}

const ALL_STATUSES: readonly EventStatus[] = [
  "planned",
  "confirmed",
  "completed",
  "cancelled",
  "missed",
  "rescheduled",
];

export default function CalendarToolbar({
  view,
  onChangeView,
  anchorDate,
  onPrev,
  onToday,
  onNext,
  statuses,
  onToggleStatus,
  onClearStatuses,
  onPlan,
  exportIcsUrl,
}: Props) {
  const t = useTranslations("calendar");
  const tStatus = useTranslations("eventStatus");
  const locale = useLocale();

  return (
    <>
      <div className="calendar-bar">
        <div className="calendar-bar__move">
          <button type="button" className="icon-btn" onClick={onPrev} aria-label={t("prev")}>
            ‹
          </button>
          <button type="button" className="ghost" onClick={onToday}>
            {t("today")}
          </button>
          <button type="button" className="icon-btn" onClick={onNext} aria-label={t("next")}>
            ›
          </button>
        </div>
        <h2 aria-live="polite">{formatRange(anchorDate, view, locale)}</h2>
        <fieldset className="segmented">
          <legend className="visually-hidden">{t("viewSwitcher")}</legend>
          {VIEWS.map((v) => (
            <button key={v} type="button" aria-pressed={view === v} onClick={() => onChangeView(v)}>
              {t(`view_${v}`)}
            </button>
          ))}
        </fieldset>
      </div>
      <FilterPanel
        activeCount={statuses.size > 0 ? 1 : 0}
        onClear={onClearStatuses}
        actions={
          <>
            {exportIcsUrl && (
              <button
                type="button"
                onClick={() => void authedDownload(exportIcsUrl, "calendar.ics")}
                className="ghost"
              >
                {t("exportIcs")}
              </button>
            )}
            {onPlan && (
              <button type="button" onClick={onPlan}>
                {t("planEvent")}
              </button>
            )}
          </>
        }
      >
        <FilterGroup label={t("statusFilter")}>
          {ALL_STATUSES.map((s) => (
            <FilterChip
              key={s}
              active={statuses.has(s) || statuses.size === 0}
              onClick={() => onToggleStatus(s)}
              label={tStatus(s)}
            />
          ))}
        </FilterGroup>
      </FilterPanel>
    </>
  );
}

function formatRange(anchor: Date, view: CalendarView, locale: string): string {
  // The language of the interface, not the browser's: with ``undefined`` the
  // server and the browser wrote two different texts and React threw the page
  // away and drew it again.
  if (view === "month") {
    return new Intl.DateTimeFormat(locale, { month: "long", year: "numeric" }).format(anchor);
  }
  if (view === "day") {
    return new Intl.DateTimeFormat(locale, {
      weekday: "long",
      day: "numeric",
      month: "long",
      year: "numeric",
    }).format(anchor);
  }
  const start = startOfWeek(anchor);
  const end = new Date(start);
  end.setDate(end.getDate() + 6);
  return new Intl.DateTimeFormat(locale, {
    day: "numeric",
    month: "short",
    year: "numeric",
  }).formatRange(start, end);
}

function startOfWeek(d: Date): Date {
  // Locale-aware would be ideal, but week-starts-on-Monday is the
  // pragmatic default for IT/EN bilingual app; if the user is on a
  // Sunday-start locale we can revisit.
  const x = new Date(d);
  const dow = (x.getDay() + 6) % 7; // 0=Monday
  x.setDate(x.getDate() - dow);
  x.setHours(0, 0, 0, 0);
  return x;
}
