"use client";

import { useFormatter, useTranslations } from "next-intl";
import Link from "next/link";
import { useParams, usePathname, useRouter, useSearchParams } from "next/navigation";
import { type FormEvent, useCallback, useEffect, useRef, useState } from "react";

import ClinicalNotesSticky from "@/components/ClinicalNotesSticky";
import EvidenceEditor from "@/components/EvidenceEditor";
import ExternalIdentifiersPanel from "@/components/ExternalIdentifiersPanel";
import FascicoloDriveLayout from "@/components/FascicoloDriveLayout";
import FascicoloViewToggle from "@/components/FascicoloViewToggle";
import HeaderMenu from "@/components/HeaderMenu";
import PatientContactsPanel from "@/components/PatientContactsPanel";
import PendingConsultsBadge from "@/components/PendingConsultsBadge";
import RevisionHistoryDrawer from "@/components/RevisionHistoryDrawer";
import SendStudyDialog from "@/components/SendStudyDialog";
import ShareWithAiModal from "@/components/ShareWithAiModal";
import SendIcon from "@/components/icons/SendIcon";
import { ageOn } from "@/lib/age";
import { ApiError, type Patient, type PatientContact, patientsApi } from "@/lib/api";
import { isDeepLinkView, parseView } from "@/lib/fascicoloViews";
import { initials } from "@/lib/initials";
import {
  type EditableContact,
  buildContactPayload,
  findDuplicateEmail,
} from "@/lib/patientContacts";
import { type RecordPowers, recordPowers } from "@/lib/recordPowers";

// Closed set of dialog names this page knows about. Anything else in
// ``?dialog=`` is ignored (treated as "no dialog open"). Keeping this
// type here, not in a shared module, because the dialog-set is per-page
// and contained: a different page may have a different one.
type DialogName = "edit" | "share" | "history" | "ai-share";
const DIALOG_NAMES: ReadonlyArray<DialogName> = ["edit", "share", "history", "ai-share"];

function isDialogName(s: string | null): s is DialogName {
  return s !== null && (DIALOG_NAMES as readonly string[]).includes(s);
}

/**
 * Patient fascicolo (Health Record) — Drive-style layout.
 *
 * Vertical structure (top → bottom):
 *   1. Header (name, demographics line, actions)
 *      - Anagrafica completa (collapsible)
 *      - Allergie (warning chip if present)
 *      - Contacts panel
 *   2. ClinicalNotesSticky — sticky compact preview of ``patient.notes``
 *      with fade-out + expand/collapse + inline edit. Stays under the
 *      eye while the user navigates the Health Record below.
 *   3. Health Record (FascicoloViewToggle): always-on first-class
 *      container with tabs ``Drive | Eventi | Documenti | Sintesi &
 *      Evidenze | Provenance``. Default ``drive``; persisted via
 *      ``?view=`` so refresh / browser-back / deep-link survive.
 *
 * On mount, if ``?path=`` or ``?view=`` are present, smooth-scrolls to
 * the Health Record so the user lands directly in the work surface
 * instead of above the sticky notes.
 */
export default function PatientFascicoloPage() {
  const params = useParams<{ id: string }>();
  const router = useRouter();
  const pathname = usePathname();
  const searchParams = useSearchParams();
  const initialView = parseView(searchParams.get("view"));
  // Single source of truth for which auxiliary dialog/drawer is on
  // screen: ``?dialog=edit|share|history|ai-share`` in the URL. Putting
  // this in the URL means: (1) the browser back button closes the
  // dialog instead of leaving the page, (2) the URL is shareable so a
  // colleague can deep-link into "open this patient with the share
  // panel revealed", (3) refresh restores the same dialog the user had
  // open. Unknown values collapse to ``null``.
  const dialogParam = searchParams.get("dialog");
  const dialog: DialogName | null = isDialogName(dialogParam) ? dialogParam : null;
  const openDialog = useCallback(
    (name: DialogName) => {
      const next = new URLSearchParams(searchParams);
      next.set("dialog", name);
      const url = `${pathname}?${next.toString()}`;
      // Switching from one dialog to another should not stack a new
      // history entry — otherwise pressing back would reopen the
      // previous dialog instead of returning to the page. Only the
      // *first* open from "no dialog" pushes; subsequent switches
      // replace.
      if (dialog) router.replace(url, { scroll: false });
      else router.push(url, { scroll: false });
    },
    [router, pathname, searchParams, dialog],
  );
  const closeDialog = useCallback(() => {
    // ``router.back()`` is the right move when the dialog open pushed a
    // history entry (the common case), because it lets the browser
    // back button feel symmetric with the close button. Fall back to
    // ``replace`` when there's no history to pop (deep-link entry,
    // ``window.history.length === 1``) so close doesn't bounce out of
    // the SPA.
    if (typeof window !== "undefined" && window.history.length > 1) {
      router.back();
      return;
    }
    const next = new URLSearchParams(searchParams);
    next.delete("dialog");
    const qs = next.toString();
    router.replace(qs ? `${pathname}?${qs}` : pathname, { scroll: false });
  }, [router, pathname, searchParams]);
  const t = useTranslations("patient");
  const [patient, setPatient] = useState<Patient | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const healthRecordRef = useRef<HTMLDivElement | null>(null);

  const refreshPatient = useCallback(async () => {
    try {
      const data = await patientsApi.detail(params.id);
      setPatient(data);
    } catch (e) {
      setErr(e instanceof ApiError ? e.message : t("loadFailed"));
    }
  }, [params.id, t]);

  useEffect(() => {
    refreshPatient();
  }, [refreshPatient]);

  // After patient loads, if the URL carries a deep-link into a folder
  // (``?path=``) or a non-default tab (``?view=``), snap the viewport
  // to the Health Record so the user is dropped directly into the work
  // surface. Without this, every refresh / browser-back lands above
  // the sticky notes and the user has to scroll.
  // Only fires once after first patient load to avoid yanking the
  // viewport on subsequent refetches (edit, contacts changed, etc).
  const didInitialScrollRef = useRef(false);
  useEffect(() => {
    if (!patient || didInitialScrollRef.current) return;
    didInitialScrollRef.current = true;
    const hasDeepLink = searchParams.has("path") || isDeepLinkView(searchParams.get("view"));
    if (!hasDeepLink) return;
    // Defer one frame so the FascicoloViewToggle has had a chance to
    // mount its tab content, otherwise scrollIntoView lands at a
    // shorter document and re-flows when the tab renders.
    const id = window.requestAnimationFrame(() => {
      healthRecordRef.current?.scrollIntoView({ behavior: "auto", block: "start" });
    });
    return () => window.cancelAnimationFrame(id);
  }, [patient, searchParams]);

  if (err)
    return (
      <main>
        <p className="error">{err}</p>
      </main>
    );
  if (!patient)
    return (
      <main>
        <p className="meta">{t("loading")}</p>
      </main>
    );

  const powers = recordPowers(patient);

  return (
    <main>
      <p className="meta">
        <Link href="/patients">{t("backToPatients")}</Link>
      </p>
      <PatientHeader
        patient={patient}
        powers={powers}
        onEdit={() => openDialog("edit")}
        onShare={() => (dialog === "share" ? closeDialog() : openDialog("share"))}
        onOpenHistory={() => openDialog("history")}
        onOpenAiShare={() => openDialog("ai-share")}
        onContactsChanged={refreshPatient}
      />
      {dialog === "edit" && powers.canWrite && (
        <EditProfileForm
          patient={patient}
          canManagePeople={powers.canManagePeople}
          onCancel={closeDialog}
          onSaved={() => {
            closeDialog();
            refreshPatient();
          }}
        />
      )}
      <SendStudyDialog
        kind="patient"
        studyId={patient.id}
        patientId={patient.id}
        studyLabel={patient.display_name}
        open={dialog === "share" && powers.canShare}
        onClose={closeDialog}
      />
      <ClinicalNotesSticky
        patient={patient}
        canWrite={powers.canWrite}
        onUpdated={refreshPatient}
      />
      <div ref={healthRecordRef}>
        <FascicoloViewToggle
          patient={patient}
          canWrite={powers.canWrite}
          initial={initialView}
          driveSlot={<FascicoloDriveLayout patientId={patient.id} powers={powers} />}
        />
      </div>
      <RevisionHistoryDrawer
        patientId={patient.id}
        open={dialog === "history"}
        onClose={closeDialog}
      />
      <ShareWithAiModal
        patientId={patient.id}
        open={dialog === "ai-share" && powers.canShare}
        onClose={closeDialog}
      />
    </main>
  );
}

// ---- Header (name + demographics + share/export/edit) ----

function PatientHeader({
  patient,
  powers,
  onEdit,
  onShare,
  onOpenHistory,
  onOpenAiShare,
  onContactsChanged,
}: {
  patient: Patient;
  powers: RecordPowers;
  onEdit: () => void;
  onShare: () => void;
  onOpenHistory: () => void;
  onOpenAiShare: () => void;
  /** Called by ``PatientContactsPanel`` after a successful promote /
   *  revoke so the page can refresh the patient row. */
  onContactsChanged: () => void;
}) {
  const t = useTranslations("patient");
  const [anagraphicsOpen, setAnagraphicsOpen] = useState(false);
  const format = useFormatter();
  const age = patient.birth_date ? ageOn(patient.birth_date, new Date()) : null;
  const facts = [
    patient.birth_date
      ? format.dateTime(new Date(`${patient.birth_date}T00:00:00Z`), {
          day: "numeric",
          month: "long",
          year: "numeric",
          timeZone: "UTC",
        })
      : t("noBirthDate"),
    age !== null ? t("age", { years: age }) : null,
    patient.sex,
    patient.tax_id ? `${t("taxIdShort")} ${patient.tax_id}` : null,
    patient.blood_type,
  ].filter(Boolean);
  return (
    <header className="card record-head">
      <div className="record-head__top">
        <span aria-hidden className="avatar avatar--lg">
          {initials(patient.display_name)}
        </span>
        <div className="record-head__who">
          <h1>{patient.display_name}</h1>
          <p className="meta">{facts.join(" · ")}</p>
        </div>
        <div className="record-head__actions">
          <PendingConsultsBadge patientId={patient.id} canWrite={powers.canWrite} />
          {powers.canShare && (
            <button type="button" onClick={onShare}>
              <SendIcon size={16} />
              {t("btnShareOpen")}
            </button>
          )}
          <HeaderMenu label={t("btnMore")}>
            {powers.canWrite && (
              <button type="button" onClick={onEdit}>
                {t("btnEditProfile")}
              </button>
            )}
            {powers.canShare && (
              <>
                <Link href={`/patients/${patient.id}/shares`}>{t("btnSharingManage")}</Link>
                <button type="button" onClick={onOpenAiShare}>
                  {t("btnSharingAi")}
                </button>
              </>
            )}
            <button type="button" onClick={() => setAnagraphicsOpen((v) => !v)}>
              {anagraphicsOpen ? t("anagraphicsHide") : t("anagraphicsShow")}
            </button>
            <button type="button" onClick={onOpenHistory}>
              {t("btnHistory")}
            </button>
          </HeaderMenu>
        </div>
      </div>

      {anagraphicsOpen && (
        <div
          id="patient-anagraphics-panel"
          style={{
            marginTop: "0.85rem",
            padding: "0.75rem 1rem",
            background: "var(--bv-card-bg)",
            border: "1px solid var(--bv-card-border)",
            borderRadius: "var(--bv-r-sm)",
            fontSize: "0.88rem",
          }}
        >
          <dl
            style={{
              display: "grid",
              gridTemplateColumns: "repeat(auto-fit, minmax(220px, 1fr))",
              gap: "0.5rem 1.25rem",
              margin: 0,
            }}
          >
            {[
              ["anagDisplayName", patient.display_name],
              ["anagExternalId", patient.external_id],
              ["anagBirthDate", patient.birth_date],
              ["anagSex", patient.sex],
              ["anagTaxId", patient.tax_id],
              ["anagPhone", patient.phone],
              ["anagEmail", patient.email],
              ["anagAddress", patient.address],
              ["anagBloodType", patient.blood_type],
              ["anagBirthPlaceCity", patient.birth_place_city],
              ["anagBirthPlaceProvince", patient.birth_place_province],
              ["anagAslCode", patient.asl_code],
              ["anagAslName", patient.asl_name],
            ].map(([k, v]) => (
              <div
                key={String(k)}
                style={{ display: "flex", flexDirection: "column", gap: "0.1rem" }}
              >
                <dt
                  style={{
                    color: "var(--bv-fg-soft)",
                    fontSize: "0.75rem",
                    textTransform: "uppercase",
                    letterSpacing: "0.03em",
                    margin: 0,
                  }}
                >
                  {t(String(k))}
                </dt>
                <dd
                  style={{
                    margin: 0,
                    fontWeight: 500,
                    wordBreak: "break-word",
                  }}
                >
                  {v ? String(v) : <span style={{ color: "var(--bv-fg-muted)" }}>—</span>}
                </dd>
              </div>
            ))}
          </dl>
        </div>
      )}

      {patient.allergies && (
        <p className="record-head__allergies">
          <strong>{t("allergiesLabel")}</strong> {patient.allergies}
        </p>
      )}

      <PatientContactsPanel patient={patient} powers={powers} onChanged={onContactsChanged} />
    </header>
  );
}

// ---- Edit profile form (moved out of the old <ProfileSection>) ----

function EditProfileForm({
  patient,
  canManagePeople,
  onCancel,
  onSaved,
}: {
  patient: Patient;
  canManagePeople: boolean;
  onCancel: () => void;
  onSaved: () => void;
}) {
  const t = useTranslations("patient");
  const [form, setForm] = useState({
    display_name: patient.display_name,
    birth_date: patient.birth_date ?? "",
    sex: patient.sex ?? "",
    tax_id: patient.tax_id ?? "",
    phone: patient.phone ?? "",
    email: patient.email ?? "",
    address: patient.address ?? "",
    blood_type: patient.blood_type ?? "",
    allergies: patient.allergies ?? "",
    notes: patient.notes ?? "",
  });
  // Stable per-row UI key so React reconciliation survives reorder /
  // remove without confusing input focus or controlled-state. Backend
  // ``id`` is the natural choice when present (persisted contact);
  // newly-added rows get a fresh UUID. ``_uiKey`` is local state and is
  // stripped by ``buildContactPayload``; the backend ``id`` is NOT — see
  // lib/patientContacts for what dropping it used to cost.
  const [contacts, setContacts] = useState<EditableContact[]>(() =>
    (patient.contacts ?? []).map((c) => ({
      ...c,
      _uiKey: c.id ?? crypto.randomUUID(),
    })),
  );
  const [busy, setBusy] = useState(false);
  const [saveErr, setSaveErr] = useState<string | null>(null);

  async function handleSave(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setSaveErr(null);
    try {
      const updates: Record<string, unknown> = {};
      for (const [k, v] of Object.entries(form)) {
        updates[k] = v || null;
      }
      // display_name cannot be null.
      updates.display_name = form.display_name;
      // One contact per mailbox is a database constraint. Catching it
      // here names the offending address while both rows are still on
      // screen, instead of letting the server answer 409 about an
      // address the user then has to go and find.
      const duplicate = findDuplicateEmail(contacts);
      if (duplicate) {
        setSaveErr(t("contactDuplicateEmail", { email: duplicate }));
        setBusy(false);
        return;
      }
      if (canManagePeople) updates.contacts = buildContactPayload(contacts);
      await patientsApi.update(patient.id, updates, patient.etag);
      onSaved();
    } catch (e) {
      setSaveErr(e instanceof ApiError ? e.message : t("saveFailed"));
    } finally {
      setBusy(false);
    }
  }

  function updateContact(i: number, patch: Partial<PatientContact>) {
    setContacts((prev) => {
      const next = [...prev];
      next[i] = { ...next[i], ...patch };
      return next;
    });
  }
  function removeContact(i: number) {
    setContacts((prev) => prev.filter((_, j) => j !== i));
  }
  function addContact() {
    setContacts((prev) => [
      ...prev,
      {
        label: "",
        relationship: "",
        email: "",
        phone: "",
        _uiKey: crypto.randomUUID(),
      },
    ]);
  }

  return (
    <form className="card" onSubmit={handleSave} style={{ marginBottom: "1rem" }}>
      <h2>{t("editTitle")}</h2>
      {saveErr && <p className="error">{saveErr}</p>}
      <div className="bv-edit-grid">
        <label>
          <span className="meta">{t("fieldName")}</span>
          <input
            value={form.display_name}
            onChange={(e) => setForm({ ...form, display_name: e.target.value })}
            required
            style={{ width: "100%" }}
          />
        </label>
        <label>
          <span className="meta">{t("fieldBirthDate")}</span>
          <input
            type="date"
            value={form.birth_date}
            onChange={(e) => setForm({ ...form, birth_date: e.target.value })}
            style={{ width: "100%" }}
          />
        </label>
        <label>
          <span className="meta">{t("fieldSex")}</span>
          <select
            value={form.sex}
            onChange={(e) => setForm({ ...form, sex: e.target.value })}
            style={{ width: "100%", padding: "0.4rem" }}
          >
            <option value="">-</option>
            <option value="M">M</option>
            <option value="F">F</option>
            <option value="O">{t("fieldSexOther")}</option>
          </select>
        </label>
        <label>
          <span className="meta">{t("fieldTaxId")}</span>
          <input
            value={form.tax_id}
            onChange={(e) => setForm({ ...form, tax_id: e.target.value })}
            style={{ width: "100%" }}
          />
        </label>
        <label>
          <span className="meta">{t("fieldPhone")}</span>
          <input
            value={form.phone}
            onChange={(e) => setForm({ ...form, phone: e.target.value })}
            style={{ width: "100%" }}
          />
        </label>
        <label>
          <span className="meta">{t("fieldEmail")}</span>
          <input
            type="email"
            value={form.email}
            onChange={(e) => setForm({ ...form, email: e.target.value })}
            style={{ width: "100%" }}
          />
        </label>
        <label>
          <span className="meta">{t("fieldBloodType")}</span>
          <input
            value={form.blood_type}
            onChange={(e) => setForm({ ...form, blood_type: e.target.value })}
            style={{ width: "100%" }}
          />
        </label>
        <label>
          <span className="meta">{t("fieldAddress")}</span>
          <input
            value={form.address}
            onChange={(e) => setForm({ ...form, address: e.target.value })}
            style={{ width: "100%" }}
          />
        </label>
      </div>
      <label style={{ display: "block", marginTop: "0.5rem" }}>
        <span className="meta">{t("fieldAllergies")}</span>
        <textarea
          value={form.allergies}
          onChange={(e) => setForm({ ...form, allergies: e.target.value })}
          rows={2}
          style={{ width: "100%" }}
        />
      </label>
      <div style={{ display: "block", marginTop: "0.5rem" }}>
        <span className="meta">{t("fieldClinicalNotes")}</span>
        <EvidenceEditor
          value={form.notes}
          onChange={(md) => setForm({ ...form, notes: md })}
          embedded
          patientId={patient.id}
        />
      </div>

      {canManagePeople && (
        <fieldset
          style={{
            marginTop: "1rem",
            padding: "0.75rem 1rem",
            border: "1px solid var(--bv-card-border)",
            borderRadius: "var(--bv-r-sm)",
          }}
        >
          <legend className="meta" style={{ padding: "0 0.4rem", fontSize: "0.82rem" }}>
            {t("contactsLegend")}
          </legend>
          {contacts.length === 0 && (
            <p className="meta" style={{ marginBottom: "0.5rem", fontSize: "0.85rem" }}>
              {t("contactsEmpty")}
            </p>
          )}
          {contacts.map((c, i) => (
            <div key={c._uiKey} className="bv-contact-row">
              <input
                value={c.label}
                onChange={(e) => updateContact(i, { label: e.target.value })}
                placeholder={t("contactPlaceholderName")}
                required
              />
              <input
                value={c.relationship ?? ""}
                onChange={(e) => updateContact(i, { relationship: e.target.value })}
                placeholder={t("contactPlaceholderRelationship")}
              />
              <input
                type="email"
                value={c.email ?? ""}
                onChange={(e) => updateContact(i, { email: e.target.value })}
                placeholder={t("contactPlaceholderEmail")}
              />
              <input
                type="tel"
                value={c.phone ?? ""}
                onChange={(e) => updateContact(i, { phone: e.target.value })}
                placeholder={t("contactPlaceholderPhone")}
              />
              <button
                type="button"
                className="ghost"
                onClick={() => removeContact(i)}
                title={t("contactRemoveTitle")}
                style={{ color: "var(--bv-danger)", fontSize: "0.78rem" }}
              >
                ×
              </button>
            </div>
          ))}
          <button
            type="button"
            className="ghost"
            onClick={addContact}
            style={{ fontSize: "0.82rem", marginTop: "0.4rem" }}
          >
            {t("contactAdd")}
          </button>
        </fieldset>
      )}

      <fieldset style={{ marginTop: "1rem" }}>
        <legend>Identificatori esterni</legend>
        <ExternalIdentifiersPanel patientId={patient.id} editable />
      </fieldset>

      <div
        style={{
          marginTop: "0.75rem",
          display: "flex",
          gap: "0.5rem",
          justifyContent: "flex-end",
        }}
      >
        <button type="button" className="ghost" onClick={onCancel}>
          {t("btnCancel")}
        </button>
        <button type="submit" disabled={busy}>
          {busy ? t("btnSaveBusy") : t("btnSave")}
        </button>
      </div>
    </form>
  );
}
