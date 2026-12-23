"use client";

import { useTranslations } from "next-intl";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { type ReactNode, useCallback, useEffect, useState } from "react";

import CareTimeline from "@/components/CareTimeline";
import DocumentsV3Panel from "@/components/DocumentsV3Panel";
import EventCalendar from "@/components/EventCalendar";
import EvidenceWorkspace from "@/components/EvidenceWorkspace";
import HeaderMenu from "@/components/HeaderMenu";
import MergedTimelineView from "@/components/MergedTimelineView";
import PatientAskPanel from "@/components/PatientAskPanel";
import ProvenanceTimeline from "@/components/ProvenanceTimeline";
import TaskTimeline from "@/components/TaskTimeline";
import LineIcon, { type LineIconName } from "@/components/icons/LineIcon";
import type { Patient } from "@/lib/api";
import {
  DEFAULT_VIEW,
  MAIN_VIEWS,
  OTHER_VIEWS,
  type View,
  parseView,
  viewKeys,
} from "@/lib/fascicoloViews";

const ICONS: Record<View, LineIconName> = {
  drive: "files",
  events: "history",
  tasks: "checklist",
  shares: "people",
  ask: "ask",
  calendar: "calendar",
  documents: "list",
  evidence: "notes",
  provenance: "log",
};

interface Props {
  patient: Patient;
  canWrite?: boolean;
  driveSlot: ReactNode;
  /** Who can open the record and what was sent out: needs the caller's
   *  powers and refresh, which the page holds. */
  peopleSlot: ReactNode;
  initial?: View;
}

export default function FascicoloViewToggle({
  patient,
  canWrite = false,
  driveSlot,
  peopleSlot,
  initial = DEFAULT_VIEW,
}: Props) {
  const [view, setView] = useState<View>(initial);
  const t = useTranslations("fascicolo.v3");
  // ``?view=`` survives refresh and browser-back from any sub-page so
  // the user lands back on the same tab they left. ``router.replace``
  // with ``scroll: false`` keeps the page from jumping when we swap
  // tabs (the body's own ``scrollIntoView`` runs on mount).
  const router = useRouter();
  const pathname = usePathname();
  const searchParams = useSearchParams();

  // Sync local state with the URL so browser back/forward restores
  // the right tab. Without this, the user clicks Eventi → Documenti,
  // hits browser back, the URL flips to ``?view=events`` but the
  // React state still shows Documenti as the selected tab and the
  // panel below renders the wrong content.
  useEffect(() => {
    setView(parseView(searchParams.get("view")));
  }, [searchParams]);

  const setViewPersisted = useCallback(
    (next: View) => {
      setView(next);
      const params = new URLSearchParams(searchParams);
      if (next === DEFAULT_VIEW) params.delete("view");
      else params.set("view", next);
      const qs = params.toString();
      // ``router.push`` (not ``replace``) so each tab change adds an
      // entry to the browser history. The user expects browser back
      // to undo the tab change — without this, back jumps past every
      // tab they've sampled to the previous page entirely. ``scroll:
      // false`` keeps the scroll position so switching tabs doesn't
      // throw the user back to the top.
      router.push(qs ? `${pathname}?${qs}` : pathname, { scroll: false });
    },
    [router, pathname, searchParams],
  );

  // Merged-view toggle: when ``?merge=1`` is present alongside
  // ``?view=events`` or ``?view=tasks``, render the MergedTimelineView
  // instead of the dedicated CareTimeline / TaskTimeline. Both
  // entry-points hand the user the same merged surface, so the toggle
  // stays "in place" (no jarring tab switch when activating).
  const mergedActive = searchParams.get("merge") === "1";
  const caption = viewKeys(view).caption;
  // A view from the menu joins the strip while it is open, so the strip
  // always says where the person is.
  const tabs: View[] = (MAIN_VIEWS as readonly View[]).includes(view)
    ? [...MAIN_VIEWS]
    : [...MAIN_VIEWS, view];

  return (
    <div className="fascicolo-view-toggle">
      <div className="tab-strip">
        <div role="tablist" aria-label={t("treeRootLabel")} className="tab-strip__tabs">
          {tabs.map((v) => (
            <button
              key={v}
              type="button"
              role="tab"
              aria-selected={view === v}
              aria-controls={`fascicolo-tabpanel-${v}`}
              id={`fascicolo-tab-${v}`}
              title={t(viewKeys(v).hint)}
              onClick={() => setViewPersisted(v)}
              className="tab-strip__tab"
            >
              <LineIcon name={ICONS[v]} />
              {t(viewKeys(v).tab)}
            </button>
          ))}
        </div>
        <HeaderMenu label={t("tabMore")} about={t("tabMoreAbout")}>
          {OTHER_VIEWS.map((v) => (
            <button
              key={v}
              type="button"
              className="menu-choice"
              aria-pressed={view === v}
              onClick={() => setViewPersisted(v)}
            >
              <LineIcon name={ICONS[v]} />
              <span>
                {t(viewKeys(v).tab)}
                <small>{t(viewKeys(v).hint)}</small>
              </span>
            </button>
          ))}
        </HeaderMenu>
      </div>

      <section
        role="tabpanel"
        id={`fascicolo-tabpanel-${view}`}
        aria-labelledby={`fascicolo-tab-${view}`}
      >
        {caption && <p className="tab-caption">{t(caption)}</p>}
        {view === "drive" && driveSlot}
        {(view === "events" || view === "tasks") && mergedActive && (
          <MergedTimelineView patientId={patient.id} canWrite={canWrite} />
        )}
        {view === "events" && !mergedActive && (
          <CareTimeline patientId={patient.id} canWrite={canWrite} />
        )}
        {view === "tasks" && !mergedActive && (
          <TaskTimeline patientId={patient.id} canWrite={canWrite} />
        )}
        {view === "shares" && peopleSlot}
        {view === "ask" && <PatientAskPanel patientId={patient.id} />}
        {view === "calendar" && <EventCalendar patientId={patient.id} canWrite={canWrite} />}
        {view === "documents" && <DocumentsV3Panel patientId={patient.id} canWrite={canWrite} />}
        {view === "evidence" && <EvidenceWorkspace patient={patient} />}
        {view === "provenance" && <ProvenanceTimeline targetKind="patient" targetId={patient.id} />}
      </section>
    </div>
  );
}
