"use client";

// Side-panel that shows the full detail of one ClinicalEvent + action
// buttons enabled per the FSM transition rules (Confirm only when
// planned, Reschedule when planned/confirmed/missed, ...). Opening
// any action mounts the EventActionDialog with the corresponding
// preset.

import { useLocale, useTranslations } from "next-intl";
import { useEffect, useRef, useState } from "react";

import AttachmentsManager from "@/components/AttachmentsManager";
import EditEventDialog from "@/components/EditEventDialog";
import EventActionDialog, { type ActionKind } from "@/components/EventActionDialog";
import EvidenceContent from "@/components/EvidenceContent";
import { ApiError, request } from "@/lib/api";
import {
  type CarePhaseDetail,
  type ClinicalEvent,
  type EventStatus,
  carePhasesApi,
} from "@/lib/api_records";
import {
  authoritativeEnd,
  authoritativeInstant,
  formatInZone,
  secondaryPlannedInstant,
  whenCaptionKey,
} from "@/lib/event_dates";
import { eventStatusStyle } from "@/lib/event_status_style";

interface Props {
  eventId: string;
  canWrite: boolean;
  onClose: () => void;
  onChanged: () => void;
}

const ALLOWED_FROM: Record<EventStatus, ActionKind[]> = {
  planned: ["confirm", "reschedule", "complete", "cancel", "markMissed"],
  confirmed: ["reschedule", "complete", "cancel", "markMissed"],
  completed: [],
  cancelled: [],
  missed: ["reschedule", "complete"],
  rescheduled: [],
};

export default function EventDrawer({ eventId, canWrite, onClose, onChanged }: Props) {
  const t = useTranslations("eventActions");
  const tStatus = useTranslations("eventStatus");
  const tKind = useTranslations("fascicolo.v3.events.kindSingular");
  const tA = useTranslations("actions");
  const locale = useLocale();
  const [event, setEvent] = useState<ClinicalEvent | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [actionOpen, setActionOpen] = useState<ActionKind | null>(null);
  const [editOpen, setEditOpen] = useState(false);
  // Care-phase assignment lives here so the user can (re)assign an event
  // to a phase from the UI on any device — the only other path is the
  // CareTimeline edit-mode drag-and-drop, which is invisible/unusable on
  // touch. The individual-event endpoint omits phase_id, so we derive the
  // current phase from the timeline's phase membership.
  const [phases, setPhases] = useState<CarePhaseDetail[] | null>(null);
  const [currentPhaseId, setCurrentPhaseId] = useState<string | null>(null);
  const [phaseBusy, setPhaseBusy] = useState(false);
  const [phaseError, setPhaseError] = useState<string | null>(null);
  // Drag-out protection on the slide-over backdrop (selecting text
  // and releasing outside the drawer would otherwise dismiss it).
  const mouseDownOnBackdrop = useRef(false);

  useEffect(() => {
    let cancelled = false;
    request<ClinicalEvent>(`/api/clinical-events/${eventId}`)
      .then((ev) => {
        if (!cancelled) setEvent(ev);
      })
      .catch((e: unknown) => {
        if (cancelled) return;
        setError(e instanceof ApiError ? `${e.status}: ${String(e.detail)}` : String(e));
      });
    return () => {
      cancelled = true;
    };
  }, [eventId]);

  // Load care phases + this event's current phase once the event (hence
  // patient_id) is known.
  useEffect(() => {
    const patientId = event?.patient_id;
    if (!patientId) return;
    let cancelled = false;
    carePhasesApi
      .timeline(patientId, { lang: locale })
      .then((tl) => {
        if (cancelled) return;
        setPhases(tl.phases);
        const cur = tl.phases.find((p) => p.events.some((e) => e.id === eventId));
        setCurrentPhaseId(cur?.id ?? null);
      })
      .catch(() => {
        if (!cancelled) setPhases([]);
      });
    return () => {
      cancelled = true;
    };
  }, [event?.patient_id, eventId, locale]);

  async function changePhase(nextPhaseId: string): Promise<void> {
    const patientId = event?.patient_id;
    if (!patientId || phaseBusy || nextPhaseId === (currentPhaseId ?? "")) return;
    setPhaseBusy(true);
    setPhaseError(null);
    try {
      if (nextPhaseId === "") {
        if (currentPhaseId) await carePhasesApi.unassignEvent(patientId, currentPhaseId, eventId);
        setCurrentPhaseId(null);
      } else {
        // PUT upserts the assignment, so reassigning from another phase
        // needs no explicit unassign first.
        await carePhasesApi.assignEvent(patientId, nextPhaseId, eventId);
        setCurrentPhaseId(nextPhaseId);
      }
      onChanged();
    } catch (e) {
      setPhaseError(
        e instanceof ApiError ? `${e.status}: ${String(e.detail)}` : t("phaseAssignError"),
      );
    } finally {
      setPhaseBusy(false);
    }
  }

  useEffect(() => {
    function onKey(e: KeyboardEvent): void {
      if (e.key === "Escape") onClose();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const currentStatus: EventStatus = event?.event_status ?? "completed";
  const allowed: ActionKind[] = event ? ALLOWED_FROM[currentStatus] : [];
  const sStyle = event ? eventStatusStyle(currentStatus) : null;

  return (
    // biome-ignore lint/a11y/useSemanticElements: native <dialog> doesn't give us the right-edge slide-over with backdrop dismissal; the modal pattern with role="dialog" + aria-modal is the established a11y workaround.
    // biome-ignore lint/a11y/useKeyWithClickEvents: backdrop click handler is a UX nicety, not the primary close affordance; Esc key is wired in the useEffect above and the explicit ✕ button is keyboard-focusable.
    <div
      role="dialog"
      aria-modal="true"
      aria-label={t("drawerLabel")}
      style={{
        position: "fixed",
        inset: 0,
        background: "rgba(0,0,0,0.35)",
        display: "flex",
        justifyContent: "flex-end",
        zIndex: 1000,
      }}
      onMouseDown={(e) => {
        mouseDownOnBackdrop.current = e.target === e.currentTarget;
      }}
      onClick={(e) => {
        const wasBackdropDown = mouseDownOnBackdrop.current;
        mouseDownOnBackdrop.current = false;
        if (wasBackdropDown && e.target === e.currentTarget) onClose();
      }}
    >
      <aside
        style={{
          width: "min(520px, 100%)",
          height: "100%",
          background: "var(--bv-card-bg, #fff)",
          padding: "1rem",
          overflow: "auto",
          boxShadow: "-2px 0 12px rgba(0,0,0,0.18)",
        }}
      >
        <header
          style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            marginBottom: "0.6rem",
          }}
        >
          <h2 style={{ margin: 0, fontSize: "var(--bv-t-lg)" }}>{event?.title ?? "…"}</h2>
          <button
            type="button"
            className="ghost"
            onClick={onClose}
            aria-label={tA("close")}
            style={{ fontSize: "var(--bv-t-md)" }}
          >
            ✕
          </button>
        </header>
        {error && <p style={{ color: "var(--bv-danger, #c00)" }}>{error}</p>}
        {event && sStyle && (
          <>
            <div
              style={{
                display: "inline-block",
                padding: "0.2rem 0.5rem",
                borderRadius: 999,
                fontSize: "var(--bv-t-xs)",
                fontWeight: 600,
                background: sStyle.badgeBg,
                color: sStyle.badgeFg,
                marginBottom: "0.6rem",
              }}
            >
              {sStyle.glyph} {tStatus(currentStatus)}
            </div>
            <dl style={dlStyle}>
              <Row label={t("rowKind")}>{tKind(event.kind)}</Row>
              {/* One authoritative "when", rendered in the event's own
               * timezone, with a caption naming what it is derived from.
               * Listing Date / Planned / Actual side by side left the user
               * to guess which one the record actually goes by. */}
              <Row label={t("whenLabel")}>
                {formatInZone(
                  authoritativeInstant(event) ?? event.event_date,
                  locale,
                  event.timezone,
                ) || "—"}
                {authoritativeEnd(event) && (
                  <>
                    {" → "}
                    {formatInZone(authoritativeEnd(event), locale, event.timezone)}
                  </>
                )}
                <span style={captionStyle}>
                  {t(whenCaptionKey(event))}
                  {event.timezone ? ` · ${event.timezone}` : ""}
                </span>
              </Row>
              {/* The non-authoritative half of the pair, whenever the row
               * carries one. Two distinct cases, both previously lost:
               * a completed visit still carries what it was booked for, and
               * a MISSED one carries only that — mark-missed never writes
               * actual_start_at, so the booked time is the only time the row
               * has, and the drawer used to drop it and caption the bare
               * date "no time recorded". */}
              {secondaryPlannedInstant(event) && (
                <Row label={t("originallyPlannedLabel")}>
                  {formatInZone(secondaryPlannedInstant(event), locale, event.timezone)}
                </Row>
              )}
              {event.location_struct && (
                <Row label={t("rowLocation")}>
                  {[
                    event.location_struct.facility,
                    event.location_struct.room,
                    event.location_struct.city,
                  ]
                    .filter(Boolean)
                    .join(", ")}
                </Row>
              )}
              {event.status_change_reason && (
                <Row label={t("rowReason")}>{event.status_change_reason}</Row>
              )}
              {event.parent_event_id && <Row label={t("rowLinked")}>{event.parent_event_id}</Row>}
            </dl>
            <section style={{ marginTop: "0.6rem" }}>
              <h4 style={sectionHeading}>{t("phaseLabel")}</h4>
              {phases === null ? (
                <p style={{ margin: 0, fontSize: "var(--bv-t-xs)", color: "var(--bv-fg-soft)" }}>
                  …
                </p>
              ) : canWrite ? (
                <>
                  <select
                    value={currentPhaseId ?? ""}
                    onChange={(e) => void changePhase(e.target.value)}
                    disabled={phaseBusy}
                    aria-label={t("phaseLabel")}
                    style={phaseSelectStyle}
                  >
                    <option value="">{t("phaseUnassigned")}</option>
                    {phases.map((p) => (
                      <option key={p.id} value={p.id}>
                        {p.name}
                      </option>
                    ))}
                  </select>
                  {phaseBusy && (
                    <span
                      style={{
                        marginLeft: 8,
                        fontSize: "var(--bv-t-xs)",
                        color: "var(--bv-fg-soft)",
                      }}
                    >
                      {t("phaseSaving")}
                    </span>
                  )}
                  {phaseError && (
                    <p
                      style={{
                        color: "var(--bv-danger)",
                        fontSize: "var(--bv-t-xs)",
                        margin: "0.3rem 0 0",
                      }}
                    >
                      {phaseError}
                    </p>
                  )}
                </>
              ) : (
                <p style={{ margin: 0, fontSize: "var(--bv-t-xs)" }}>
                  {phases.find((p) => p.id === currentPhaseId)?.name ?? t("phaseUnassigned")}
                </p>
              )}
            </section>
            {event.narrative && (
              <section style={{ marginTop: "0.6rem" }}>
                <h4 style={sectionHeading}>{t("noteLabel")}</h4>
                <EvidenceContent
                  patientId={event.patient_id}
                  body={event.narrative}
                  ctx={`event:${event.id}`}
                />
              </section>
            )}
            {event.meeting_url && (
              <a
                href={event.meeting_url}
                target="_blank"
                rel="noreferrer noopener"
                style={{
                  display: "inline-block",
                  marginTop: "0.5rem",
                  padding: "0.4rem 0.8rem",
                  background: "var(--bv-accent, #4f46e5)",
                  color: "#fff",
                  borderRadius: 6,
                  fontSize: "var(--bv-t-xs)",
                  fontWeight: 600,
                  textDecoration: "none",
                }}
              >
                📹 {t("joinMeeting")}
              </a>
            )}
            {(event.links?.length ?? 0) > 0 && (
              <section style={{ marginTop: "0.8rem" }}>
                <h4 style={sectionHeading}>{t("linksLabel")}</h4>
                <ul style={listReset}>
                  {(event.links ?? []).map((l, i) => (
                    <li key={`${l.url}-${i}`}>
                      <a href={l.url} target="_blank" rel="noreferrer noopener" style={linkRow}>
                        🔗 {l.label || l.url}
                      </a>
                    </li>
                  ))}
                </ul>
              </section>
            )}
            <section style={{ marginTop: "0.8rem" }}>
              <h4 style={sectionHeading}>{t("attachmentsLabel")}</h4>
              <AttachmentsManager eventId={event.id} patientId={event.patient_id} />
            </section>
            {canWrite && (
              <div
                style={{
                  display: "flex",
                  flexWrap: "wrap",
                  gap: 6,
                  marginTop: "1rem",
                  paddingTop: "0.8rem",
                  borderTop: "1px solid var(--bv-card-border, #e5e7eb)",
                }}
              >
                {/* Edit is available for EVERY status, terminal ones
                 * included: correcting the date of an event that already
                 * happened is exactly the case that had no path before. It
                 * is listed first so it is not lost among the transitions. */}
                <button
                  type="button"
                  onClick={() => setEditOpen(true)}
                  style={{ fontSize: "var(--bv-t-xs)", padding: "0.3rem 0.7rem" }}
                >
                  {t("edit")}
                </button>
                {allowed.map((a) => (
                  <button
                    key={a}
                    type="button"
                    onClick={() => setActionOpen(a)}
                    style={{ fontSize: "var(--bv-t-xs)", padding: "0.3rem 0.7rem" }}
                  >
                    {t(a)}
                  </button>
                ))}
              </div>
            )}
            {actionOpen && (
              <EventActionDialog
                event={event}
                action={actionOpen}
                onClose={() => setActionOpen(null)}
                onSuccess={() => {
                  setActionOpen(null);
                  onChanged();
                }}
              />
            )}
            {editOpen && (
              <EditEventDialog
                event={event}
                onClose={() => setEditOpen(false)}
                onSaved={(updated) => {
                  setEditOpen(false);
                  setEvent(updated);
                  onChanged();
                }}
                onPartialSave={(updated) => {
                  // The time amendment landed but the metadata PATCH did
                  // not: refresh behind the still-open dialog so the drawer
                  // is not showing a date the server no longer holds.
                  setEvent(updated);
                  onChanged();
                }}
              />
            )}
          </>
        )}
      </aside>
    </div>
  );
}

function Row({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <>
      <dt
        style={{
          fontSize: "var(--bv-t-xs)",
          textTransform: "uppercase",
          letterSpacing: "0.04em",
          color: "var(--bv-fg-soft)",
        }}
      >
        {label}
      </dt>
      <dd style={{ margin: "0 0 0.5rem 0", fontSize: "var(--bv-t-xs)" }}>{children}</dd>
    </>
  );
}

const captionStyle = {
  display: "block",
  fontSize: "var(--bv-t-xs)",
  color: "var(--bv-fg-soft)",
  marginTop: 2,
} as const;

const dlStyle = {
  display: "grid",
  gridTemplateColumns: "max-content 1fr",
  columnGap: "1rem",
  rowGap: 0,
  marginBottom: 0,
} as const;

const sectionHeading = {
  fontSize: "var(--bv-t-xs)",
  textTransform: "uppercase",
  letterSpacing: "0.04em",
  color: "var(--bv-fg-soft)",
  margin: "0 0 0.3rem 0",
} as const;

const phaseSelectStyle = {
  fontSize: "var(--bv-t-xs)",
  padding: "0.35rem 0.5rem",
  border: "1px solid var(--bv-card-border, #d0d5dd)",
  borderRadius: 6,
  background: "var(--bv-card-bg, transparent)",
  color: "var(--bv-fg)",
  maxWidth: "100%",
} as const;

const listReset = {
  listStyle: "none",
  padding: 0,
  margin: 0,
  display: "flex",
  flexDirection: "column",
  gap: 4,
} as const;

const linkRow = {
  fontSize: "var(--bv-t-xs)",
  textDecoration: "none",
  color: "var(--bv-fg)",
  display: "inline-block",
  padding: "2px 6px",
  borderRadius: 4,
  background: "var(--bv-card-bg-soft, #f9fafb)",
  border: "1px solid var(--bv-card-border, #e5e7eb)",
} as const;
