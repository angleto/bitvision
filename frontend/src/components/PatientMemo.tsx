"use client";

// The memo of a record (``patient.notes``): what every doctor should know at
// once. Distinct from the Evidence notes attached to studies and documents,
// which live in a tab of the Health Record.
//
// The card is compact and scrolls away with the page; the tabs below it are
// what stays pinned. It used to be the other way round: on a 1440x740 window
// the pinned card covered the tabs and, with the site header, took 237px, and
// its three lines showed two facts of a six-fact memo. The text now runs on
// across the card, and ``MemoRecall`` brings it back from the tab strip once
// the card has left the screen. That button carries no excerpt: a cut sentence
// about an allergy reads as if it were the whole of it.

import { useTranslations } from "next-intl";
import { useCallback, useEffect, useRef, useState } from "react";

import EvidenceContent from "@/components/EvidenceContent";
import EvidenceEditor from "@/components/EvidenceEditor";
import HeaderMenu from "@/components/HeaderMenu";
import LineIcon from "@/components/icons/LineIcon";
import { ApiError, type Patient, patientsApi } from "@/lib/api";

interface Props {
  patient: Patient;
  canWrite: boolean;
  /** Called after a successful save so the parent can refresh its
   *  ``patient`` snapshot (etag, updated_at). */
  onUpdated: () => void | Promise<void>;
  /** Told when the card leaves the screen upwards, and when it returns. */
  onScrolledAway: (away: boolean) => void;
}

// localStorage key for the per-patient expanded preference. Scoping
// by patient_id keeps an "expanded for the chronic case I'm working
// up" state from leaking into a quick consult on a different
// patient. Storage is best-effort: a quota error or SSR pass falls
// back to ``false`` (collapsed).
const EXPANDED_STORAGE_KEY = "bvp.clinicalNotes.expanded.v1";

function readPersistedExpanded(patientId: string): boolean {
  if (typeof window === "undefined") return false;
  try {
    const raw = window.localStorage.getItem(EXPANDED_STORAGE_KEY);
    if (!raw) return false;
    const parsed = JSON.parse(raw) as Record<string, boolean>;
    return !!parsed[patientId];
  } catch {
    return false;
  }
}

/**
 * Italian-friendly relative-time renderer for the "edited by" cue.
 * Hand-rolled (no Intl.RelativeTimeFormat) so the strings stay in
 * the central ``messages/*.json`` catalogue rather than the runtime
 * locale data — keeps the IT/EN switch consistent with everything
 * else on the page. Falls back to absolute date on ranges past 30
 * days.
 */
function formatRelativeTime(
  date: Date,
  t: (key: string, params?: Record<string, string | number>) => string,
): string {
  const ms = Date.now() - date.getTime();
  const minutes = Math.round(ms / 60_000);
  if (minutes < 1) return t("relJustNow");
  if (minutes < 60) return t("relMinutes", { n: minutes });
  const hours = Math.round(minutes / 60);
  if (hours < 24) return t("relHours", { n: hours });
  const days = Math.round(hours / 24);
  if (days < 30) return t("relDays", { n: days });
  return date.toLocaleDateString();
}

function writePersistedExpanded(patientId: string, value: boolean): void {
  if (typeof window === "undefined") return;
  try {
    const raw = window.localStorage.getItem(EXPANDED_STORAGE_KEY);
    const parsed = raw ? (JSON.parse(raw) as Record<string, boolean>) : {};
    if (value) parsed[patientId] = true;
    else delete parsed[patientId];
    window.localStorage.setItem(EXPANDED_STORAGE_KEY, JSON.stringify(parsed));
  } catch {
    // Quota exceeded / private mode: no-op. The component still
    // works for the current session, the preference just doesn't
    // survive a reload.
  }
}

export function hasMemo(patient: Patient): boolean {
  return !!patient.notes?.trim();
}

/** Who last changed the memo and when; nothing for rows older than the stamp. */
function MemoProvenance({ patient }: { patient: Patient }) {
  const t = useTranslations("patientMemo");
  if (!patient.notes_updated_at) return null;
  const at = new Date(patient.notes_updated_at);
  return (
    <span className="memo__meta" title={at.toLocaleString()}>
      {t("editedBy", {
        name: patient.notes_updated_by_display_name?.trim() || t("editedByUnknown"),
        when: formatRelativeTime(at, t),
      })}
    </span>
  );
}

/** The memo in full, one press away, while its card is off the screen. */
export function MemoRecall({ patient }: { patient: Patient }) {
  const t = useTranslations("patientMemo");
  return (
    <div className="memo-recall">
      <HeaderMenu
        title={t("recallTitle")}
        label={
          <>
            <LineIcon name="pin" />
            <span className="memo-recall__label">{t("label")}</span>
          </>
        }
      >
        <section className="memo-recall__body" aria-label={t("ariaRegion")}>
          <EvidenceContent
            patientId={patient.id}
            body={patient.notes ?? ""}
            ctx={`evidence:patient:${patient.id}`}
          />
          <MemoProvenance patient={patient} />
        </section>
      </HeaderMenu>
    </div>
  );
}

export default function PatientMemo({ patient, canWrite, onUpdated, onScrolledAway }: Props) {
  const t = useTranslations("patientMemo");
  const sectionRef = useRef<HTMLElement | null>(null);
  // Initialiser runs once on mount; thereafter the persistence
  // round-trip is driven by setExpanded wrapper below so a re-mount
  // (tab switch) restores the user's last choice on this patient.
  const [expanded, setExpandedState] = useState<boolean>(() => readPersistedExpanded(patient.id));
  const [editing, setEditing] = useState(false);
  const bodyRef = useRef<HTMLDivElement | null>(null);
  const [overflows, setOverflows] = useState(false);
  const [draft, setDraft] = useState(patient.notes ?? "");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const setExpanded = useCallback(
    (next: boolean | ((prev: boolean) => boolean)) => {
      setExpandedState((prev) => {
        const resolved = typeof next === "function" ? next(prev) : next;
        writePersistedExpanded(patient.id, resolved);
        return resolved;
      });
    },
    [patient.id],
  );

  // How many lines the text takes is known only once laid out, and changes
  // with the width of the page. Pictures and code blocks are shrunk in the
  // compact view, so they always leave something to expand.
  // biome-ignore lint/correctness/useExhaustiveDependencies: a new text of the same height resizes nothing, so it has to be measured again by name.
  useEffect(() => {
    const body = bodyRef.current;
    if (!body || editing || expanded) return;
    let live = true;
    const measure = () => {
      if (!live) return;
      setOverflows(body.scrollHeight > body.clientHeight + 1 || !!body.querySelector("img, pre"));
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(body);
    void document.fonts?.ready.then(measure);
    return () => {
      live = false;
      observer.disconnect();
    };
  }, [editing, expanded, patient.notes]);

  // Away means above the line where the pinned tabs end, not below the fold.
  useEffect(() => {
    const card = sectionRef.current;
    if (!card) return;
    const root = getComputedStyle(document.documentElement);
    const pinned = ["--header-h", "--tab-strip-h"].reduce(
      (sum, name) => sum + Number.parseFloat(root.getPropertyValue(name)),
      0,
    );
    const observer = new IntersectionObserver(
      ([entry]) =>
        onScrolledAway(
          !entry.isIntersecting && entry.boundingClientRect.top < window.innerHeight / 2,
        ),
      { rootMargin: `-${pinned}px 0px 0px 0px` },
    );
    observer.observe(card);
    return () => observer.disconnect();
  }, [onScrolledAway]);

  const hasContent = hasMemo(patient);

  function startEdit() {
    setDraft(patient.notes ?? "");
    setErr(null);
    setEditing(true);
    setExpanded(true);
  }

  function cancelEdit() {
    setEditing(false);
    setErr(null);
    setDraft(patient.notes ?? "");
  }

  async function save() {
    setBusy(true);
    setErr(null);
    try {
      // Empty draft → null on the wire so the column persists ``NULL``
      // rather than an empty string (matches every other nullable
      // patient field; saves a downstream ``? "" : null`` everywhere
      // we render).
      const body = draft.trim();
      await patientsApi.update(patient.id, { notes: body || null }, patient.etag);
      setEditing(false);
      await onUpdated();
    } catch (e) {
      setErr(e instanceof ApiError ? e.message : t("saveError"));
    } finally {
      setBusy(false);
    }
  }

  // Keyboard shortcuts:
  //   - Esc while editing → cancel (drops the draft, like other
  //     in-place editors in the app).
  //   - Esc while expanded (not editing) → collapse, so the operator
  //     can dismiss without aiming the chevron toggle.
  //   - Cmd/Ctrl+Enter while editing → save without leaving the
  //     keyboard. TipTap's StarterKit ignores this combo for new
  //     paragraphs (it uses Shift+Enter for soft breaks), so we don't
  //     fight the editor's own bindings.
  // The handler defers to ``editing`` first so an in-flight typist
  // never accidentally collapses the panel mid-sentence.
  // biome-ignore lint/correctness/useExhaustiveDependencies: save and cancelEdit change on every keystroke; see the end of the effect.
  useEffect(() => {
    if (!expanded && !editing) return;
    function onKey(e: KeyboardEvent) {
      if (e.key === "Escape") {
        if (editing) {
          e.preventDefault();
          cancelEdit();
        } else if (expanded) {
          e.preventDefault();
          setExpanded(false);
        }
        return;
      }
      if (editing && (e.metaKey || e.ctrlKey) && e.key === "Enter") {
        e.preventDefault();
        if (!busy) void save();
      }
    }
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
    // ``save`` and ``cancelEdit`` are stable closures over ``draft``
    // and ``patient``; we intentionally don't include them in deps to
    // avoid re-attaching the listener on every keystroke. The handler
    // reads the latest ``draft`` because save() captures it.
  }, [expanded, editing, busy, setExpanded]);

  // Click-outside collapses the panel when the user clicks a
  // non-interactive area of the page (read mode only — we never
  // collapse mid-edit because that would lose the draft).
  //
  // Why we skip interactive targets: the user clicking a button
  // (e.g. "Invia studio", "Modifica") is already starting another
  // task; collapsing the notes underneath them surprises the user
  // and, worse, may cause a layout shift just before the modal
  // opens. The pattern matches Apple's expanded-card UX (clicks on
  // controls do their thing, clicks on background dismiss).
  //
  // Pointerdown is preferred over click so a drag that started
  // outside doesn't close the panel just because the mouseup
  // landed on the toggle button. Open modal dialogs always get a
  // free pass.
  useEffect(() => {
    if (!expanded || editing) return;
    function isInteractiveTarget(el: HTMLElement): boolean {
      // Closest covers the case where the click landed on an icon /
      // span inside a real interactive ancestor (a button with an
      // emoji label, a link with a thumbnail child).
      return !!el.closest(
        'button, a, input, textarea, select, [role="button"], [role="link"], [role="menuitem"], [role="tab"], [contenteditable="true"]',
      );
    }
    function onPointerDown(e: PointerEvent) {
      const target = e.target as HTMLElement | null;
      if (!target) return;
      if (sectionRef.current?.contains(target)) return;
      if (target.closest('[role="dialog"]')) return;
      if (isInteractiveTarget(target)) return;
      setExpanded(false);
    }
    document.addEventListener("pointerdown", onPointerDown);
    return () => document.removeEventListener("pointerdown", onPointerDown);
  }, [expanded, editing, setExpanded]);

  // Anchor-link support: ``/patients/<id>#notes`` lands the operator
  // (or anyone receiving a deep-link in a chat thread) directly on
  // the notes panel — auto-expanded and scrolled into view. The hash
  // is read once on mount; thereafter the user's own toggle wins.
  // biome-ignore lint/correctness/useExhaustiveDependencies: the address is read once, on arrival.
  useEffect(() => {
    if (typeof window === "undefined") return;
    if (window.location.hash !== "#notes") return;
    setExpanded(true);
    // The browser's default hash scroll lands at the section top
    // edge; ``smooth`` makes the jump feel intentional rather than
    // a layout glitch. Defer one frame so the expand state has
    // applied before we measure the new scroll target.
    const id = window.requestAnimationFrame(() => {
      sectionRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
    });
    return () => window.cancelAnimationFrame(id);
  }, []);

  // Dirty-state warning: if the user is editing AND the draft
  // differs from the persisted body, the browser must not let them
  // lose work to an accidental tab close / refresh / typed URL
  // navigation. The native ``beforeunload`` prompt is the only API
  // that survives across all those vectors; client-side route
  // changes inside the SPA stay covered by the explicit
  // Esc-cancels-edit affordance below.
  useEffect(() => {
    if (!editing) return;
    const isDirty = draft !== (patient.notes ?? "");
    if (!isDirty) return;
    function onBeforeUnload(e: BeforeUnloadEvent) {
      e.preventDefault();
      // Modern browsers ignore the custom string and show a generic
      // "leave site?" prompt; keeping it for legacy compliance.
      e.returnValue = "";
    }
    window.addEventListener("beforeunload", onBeforeUnload);
    return () => window.removeEventListener("beforeunload", onBeforeUnload);
  }, [editing, draft, patient.notes]);

  // Render-side helpers.
  const isDirty = editing && draft !== (patient.notes ?? "");

  return (
    <section
      ref={sectionRef}
      id="notes"
      className={editing ? "memo memo--editing" : "memo"}
      aria-label={t("ariaRegion")}
    >
      <div className="memo__head">
        <strong className="memo__title">
          <LineIcon name="pin" size={16} />
          {t("label")}
        </strong>
        <MemoProvenance patient={patient} />
        {isDirty && (
          // biome-ignore lint/a11y/useSemanticElements: <output> is for form-derived computations; this is an informational status badge, role="status" + aria-live keeps assistive tech in sync without semantic mismatch.
          <span role="status" aria-live="polite" className="memo__dirty">
            {t("dirty")}
          </span>
        )}
      </div>

      {editing ? (
        <div className="memo__body">
          {err && <p className="error">{err}</p>}
          <EvidenceEditor
            value={draft}
            onChange={setDraft}
            onSave={save}
            onCancel={cancelEdit}
            patientId={patient.id}
            busy={busy}
            saveLabel={t("save")}
            saveBusyLabel={t("saveBusy")}
            cancelLabel={t("cancel")}
            saveTitle={t("saveTitle")}
            cancelTitle={t("cancelTitle")}
          />
        </div>
      ) : hasContent ? (
        <div className="memo__body">
          <div
            ref={bodyRef}
            id="patient-memo-text"
            className={expanded ? "memo__text" : "memo__text memo__text--compact"}
          >
            <EvidenceContent
              patientId={patient.id}
              body={patient.notes ?? ""}
              ctx={`evidence:patient:${patient.id}`}
            />
          </div>
          {(overflows || expanded) && (
            <button
              type="button"
              className="memo__toggle"
              onClick={() => setExpanded((v) => !v)}
              aria-expanded={expanded}
              aria-controls="patient-memo-text"
              title={expanded ? t("collapseTitle") : t("expandTitle")}
            >
              <span aria-hidden className="header-menu__caret" />
              {expanded ? t("collapse") : t("expand")}
            </button>
          )}
        </div>
      ) : (
        <p className="memo__body memo__empty">{canWrite ? t("empty") : t("emptyReadOnly")}</p>
      )}

      {canWrite && !editing && (
        <button
          type="button"
          className="ghost memo__edit"
          onClick={startEdit}
          title={t("editTitle")}
        >
          {t("edit")}
        </button>
      )}
    </section>
  );
}
