"use client";

// The one place where a study, a folder or a whole record is shared.
//
// It asks three things, who, what they may do, and an optional message. The
// protections (expiry, password, hidden name) have safe defaults, are read
// back in one sentence, and are changed under a disclosure. Nobody is chosen
// in advance: with the first contact preselected, a hurried send delivered a
// medical record to whoever happened to be first in the list.

import { useLocale, useTranslations } from "next-intl";
import Link from "next/link";
import QRCode from "qrcode";
import { useEffect, useMemo, useState } from "react";
import { createPortal } from "react-dom";

import EmailDeliveryNotice from "@/components/EmailDeliveryNotice";
import {
  ApiError,
  type PatientContact,
  type ShareLink,
  type ShareNotifyResult,
  foldersApi,
  patientsApi,
  shareNotifyFailure,
  studiesApi,
} from "@/lib/api";

interface Props {
  /** Target resource kind. ``"study"`` (default) creates a study
   *  share via ``POST /studies/{id}/share``; ``"folder"`` creates a
   *  folder share via ``POST /folders/{id}/share-link``;
   *  ``"patient"`` creates a fascicolo share via
   *  ``POST /patients/{id}/share``. The dialog surface is the same
   *  across kinds; only the API call branches and the
   *  patient-specific affordances (AI sponsorship cap) appear when
   *  ``kind === "patient"``. */
  kind?: "study" | "folder" | "patient";
  /** ID of the target resource. ``studyId`` for studies,
   *  ``folderId`` for folders, ``patientId`` for fascicolo shares
   *  (same field, kind disambiguates). */
  studyId: string;
  /** The patient that owns the resource. Used to pull contacts for
   *  the autocomplete and label the patient on the email. For
   *  ``kind="patient"`` shares, ``studyId`` and ``patientId`` are
   *  the same, pass both for clarity. ``null`` for a study filed under
   *  no patient: there are no contacts to offer, the rest is the same. */
  patientId: string | null;
  /** Friendly label (study description / folder name / patient
   *  display name) used as a hint inside the prefilled mailto:
   *  subject when the user picks "copy link" delivery. */
  studyLabel?: string | null;
  open: boolean;
  onClose: () => void;
}

type ExpiryChoice = "week" | "month1" | "month3" | "month6" | "year";

// Hours-per-choice. Calendar months are approximated as 30 days
// (matches the backend extend semantics, see
// ``share_links/{id}/extend``). The UI label says "circa N mesi"
// so the user expects the heuristic.
const EXPIRY_HOURS: Record<ExpiryChoice, number> = {
  week: 24 * 7,
  month1: 24 * 30,
  month3: 24 * 90,
  month6: 24 * 180,
  year: 24 * 365,
};

type DeliveryMode = "email" | "copy";

const EXPIRY_LABELS = [
  ["week", "expiryWeek"],
  ["month1", "expiryMonth1"],
  ["month3", "expiryMonth3"],
  ["month6", "expiryMonth6"],
  ["year", "expiryYear"],
] as const;

/** Value of the recipient list that opens the name and email fields. */
const OTHER_PERSON = "other";

/**
 * Filter the patient's contacts down to those that could plausibly
 * receive an email. Contacts without ``email`` (phone-only, e.g. an
 * elderly family member's WhatsApp number) wouldn't be useful here.
 */
function contactsWithEmail(contacts: PatientContact[]): PatientContact[] {
  return contacts.filter((c) => !!c.email && c.email.trim().length > 0);
}

export default function SendStudyDialog({
  kind = "study",
  studyId,
  patientId,
  studyLabel,
  open,
  onClose,
}: Props) {
  const t = useTranslations("sendStudy");
  const locale = useLocale();

  const [contacts, setContacts] = useState<PatientContact[]>([]);
  const [recipientFromList, setRecipientFromList] = useState<string>("");
  const [freeName, setFreeName] = useState("");
  const [freeEmail, setFreeEmail] = useState("");
  // Until the contacts have answered, neither the list nor the free fields
  // are shown: fields that turn into a list would drop what was being typed.
  const [contactsLoading, setContactsLoading] = useState(patientId !== null);
  const useFreeForm =
    !contactsLoading && (contacts.length === 0 || recipientFromList === OTHER_PERSON);

  const [deidentify, setDeidentify] = useState(true);
  const [expiry, setExpiry] = useState<ExpiryChoice>("month1");
  const [autogenPassword, setAutogenPassword] = useState(true);
  const [customMessage, setCustomMessage] = useState("");
  // Optional human-readable label so the grantor can tell apart
  // multiple shares of the same study to different colleagues
  // ("Consulto Bianchi 2026-05", "Per radiologia interna", ...).
  // Persisted on ShareLink.label and surfaced in the management
  // table.
  const [label, setLabel] = useState("");
  // Fascicolo (kind="patient") shares can grant editor — a family member
  // or caregiver who needs to upload reports/images, not just view.
  // Study/folder shares stay view-only here. Defaults to viewer; the user
  // opts up to editor explicitly via the access-level section.
  const [accessLevel, setAccessLevel] = useState<"viewer" | "editor">("viewer");
  // AI sponsorship (patient-scoped shares only). When toggled on,
  // claiming the link auto-creates a WalletSponsorship of the share
  // creator's wallet up to ``aiCapEur`` so the recipient can run AI
  // on the shared record at the creator's expense. OFF by default so
  // legacy "recipient pays" remains the safe default.
  const [aiSponsor, setAiSponsor] = useState(false);
  const [aiCapEur, setAiCapEur] = useState<string>("5.00");

  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [generatedPassword, setGeneratedPassword] = useState<string | null>(null);
  const [success, setSuccess] = useState<string | null>(null);
  // Real outcome of the email delivery (email mode only). The green
  // "inviata a X" is now gated on ``status === "sent"``: a retriable
  // failure (HTTP 202) and a permanent one (HTTP 502) render their own
  // panel instead of a success the user cannot trust.
  const [delivery, setDelivery] = useState<ShareNotifyResult | null>(null);
  const [retryingNotify, setRetryingNotify] = useState(false);
  // Holds the ShareLink record after a successful create so the
  // post-submit view can offer "Copia di nuovo" + "Apri client mail"
  // without re-triggering the create flow. Set in handleSubmit.
  const [createdLink, setCreatedLink] = useState<ShareLink | null>(null);
  const [copyFlash, setCopyFlash] = useState<"copied" | "failed" | null>(null);
  const [showQr, setShowQr] = useState(false);
  const [qrDataUrl, setQrDataUrl] = useState<string | null>(null);
  const [qrError, setQrError] = useState(false);

  // Pull contacts on open. Failures are non-fatal (the user can still
  // type a free-form recipient).
  useEffect(() => {
    if (!open || patientId === null) return;
    let cancelled = false;
    void (async () => {
      try {
        const patient = await patientsApi.detail(patientId);
        if (cancelled) return;
        setContacts(contactsWithEmail(patient.contacts || []));
      } catch {
        // Without the contacts the name and email fields are shown.
      } finally {
        if (!cancelled) setContactsLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [open, patientId]);

  // Reset transient state when re-opened.
  useEffect(() => {
    if (open) {
      setRecipientFromList("");
      setError(null);
      setSuccess(null);
      setDelivery(null);
      setRetryingNotify(false);
      setGeneratedPassword(null);
      setCreatedLink(null);
      setCopyFlash(null);
      setShowQr(false);
      setQrDataUrl(null);
      setQrError(false);
    }
  }, [open]);

  // Lazy QR generation: only encode when the user asks for the QR
  // (showQr === true) and we have a freshly created link. Generation
  // is async (qrcode lib returns a Promise<string>) so we keep the
  // result in state and skip re-runs when the link/url hasn't changed.
  useEffect(() => {
    if (!showQr || !createdLink) return;
    let cancelled = false;
    setQrError(false);
    void QRCode.toDataURL(createdLink.url, {
      width: 280,
      margin: 1,
      errorCorrectionLevel: "M",
    })
      .then((dataUrl) => {
        if (!cancelled) setQrDataUrl(dataUrl);
      })
      .catch(() => {
        if (!cancelled) setQrError(true);
      });
    return () => {
      cancelled = true;
    };
  }, [showQr, createdLink]);

  // Global Escape close: a keydown handler scoped to the dialog
  // ``<div role="dialog">`` only fires when focus is inside the
  // dialog tree. Listening on ``document`` wins regardless of where
  // focus landed — including the case where the user clicks outside
  // and back, or never tab-focused into a control. Cleaned up on
  // close so a stale listener can't keep callbacks alive.
  useEffect(() => {
    if (!open) return;
    function onKey(e: KeyboardEvent) {
      if (e.key === "Escape") onClose();
    }
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  const selectedContact = useMemo<PatientContact | null>(() => {
    if (useFreeForm) return null;
    return contacts.find((c) => (c.id || c.email || "") === recipientFromList) || null;
  }, [contacts, recipientFromList, useFreeForm]);

  const recipientName = useFreeForm ? freeName.trim() : selectedContact?.label || "";
  const recipientEmail = useFreeForm ? freeEmail.trim() : (selectedContact?.email || "").trim();

  // Required for the link alone too: it is what the list of shares and the
  // recipient's page show as the person the link was meant for.
  const recipientReady = recipientEmail.length > 0;

  const expiresOn = new Date(Date.now() + EXPIRY_HOURS[expiry] * 3_600_000).toLocaleDateString(
    locale,
    { day: "numeric", month: "long", year: "numeric" },
  );

  /**
   * Build the prefilled mailto: string for the copy-mode delivery.
   * Computed lazily from the created link + custom message so the
   * post-submit view can re-derive it on every "Apri client mail"
   * click (the URL never changes, but the user might tweak the
   * custom message after creation in a future iteration).
   */
  function buildMailtoUrl(link: ShareLink): string {
    const subject = encodeURIComponent(t("mailtoSubject", { kind }));
    const intro = customMessage ? `${customMessage}\n\n` : "";
    // Only an exam is described: the label of a record is the patient's
    // name, and a folder's is free text that may contain it.
    const studyLine =
      kind === "study" && studyLabel ? `${t("mailtoBodyStudyLine", { label: studyLabel })}\n` : "";
    const expiryLine = link.expires_at
      ? `${t("mailtoBodyExpiryLine", {
          date: new Date(link.expires_at).toLocaleDateString(locale, {
            day: "numeric",
            month: "long",
            year: "numeric",
          }),
        })}\n`
      : "";
    const deidentifyLine = link.deidentify ? `${t("mailtoBodyDeidentified")}\n` : "";
    const pwdHint = link.requires_password ? `${t("mailtoBodyPasswordHint")}\n` : "";
    // ``link.url`` comes back absolute from the backend now (mig
    // round bumped settings.public_frontend_url default). The
    // earlier bug where this was a path-only URL leaking into the
    // mailto: body is fixed at the source.
    const body = encodeURIComponent(
      `${intro}${studyLine}${t("mailtoBodyOpen")}\n${link.url}\n\n${expiryLine}${deidentifyLine}${pwdHint}`,
    );
    return `mailto:${encodeURIComponent(recipientEmail)}?subject=${subject}&body=${body}`;
  }

  /**
   * Try the modern Clipboard API first; fall back to the
   * ``execCommand("copy")`` legacy path (works in older Safari and
   * in non-HTTPS contexts where ``navigator.clipboard`` is gated).
   * The copy operation writes the absolute share URL exactly as
   * the recipient should see it.
   */
  async function copyLinkToClipboard(url: string): Promise<boolean> {
    if (navigator.clipboard?.writeText) {
      try {
        await navigator.clipboard.writeText(url);
        return true;
      } catch {
        // Fall through to legacy path.
      }
    }
    try {
      const ta = document.createElement("textarea");
      ta.value = url;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
      return true;
    } catch {
      return false;
    }
  }

  /**
   * Mailto navigation: ``window.open(mailto, "_blank")`` opens
   * about:blank in modern Chrome (and similar browsers) instead of
   * the OS mail client because the popup blocker treats the
   * brand-new tab as the resource and never resolves the
   * mailto:. Setting ``window.location.href`` triggers the
   * registered protocol handler in-tab; the browser opens the
   * mail client and the original tab snaps back to the dialog
   * (we never navigate away from this page).
   */
  function openMailto(link: ShareLink): void {
    if (typeof window === "undefined") return;
    window.location.href = buildMailtoUrl(link);
  }

  /**
   * Fire the notify endpoint and return the REAL delivery outcome.
   *
   * ``request`` throws ApiError on every non-2xx, so the HTTP 502
   * "permanent SMTP failure" branch of the notify contract arrives as
   * a rejection whose body is still the delivery envelope: we recover
   * it and return it as a normal outcome. The HTTP 202 "queued for
   * retry" branch is a 2xx and resolves directly with
   * ``status === "queued"``. Anything that is not a delivery outcome
   * (403, 404, network error) is re-thrown for the caller's generic
   * error path.
   */
  async function sendNotification(linkId: string): Promise<ShareNotifyResult> {
    // Pass the active UI locale so the backend renders the email body +
    // subject in the same language the grantor was reading when they hit
    // Send. Cookie + Accept-Language are fallbacks server-side; the
    // explicit field wins so a user who toggled the LanguageSwitcher in
    // this tab gets coherent copy.
    const apiLocale = locale === "en" ? "en" : "it";
    try {
      return await studiesApi.notifyShare(linkId, customMessage.trim() || null, apiLocale);
    } catch (e) {
      const failure = shareNotifyFailure(e);
      if (failure) return failure;
      throw e;
    }
  }

  /** Re-run the notification for an already created link (failed
   *  delivery path). The share link itself is fine — only the email
   *  did not go out — so we must not create a second link. */
  async function handleRetryNotify() {
    if (!createdLink) return;
    setRetryingNotify(true);
    setError(null);
    try {
      const result = await sendNotification(createdLink.id);
      setDelivery(result);
      setSuccess(
        result.status === "sent" ? t("successSent", { to: result.to || recipientEmail }) : null,
      );
    } catch (e) {
      setError(e instanceof ApiError ? t("errorGeneric", { message: e.message }) : String(e));
    } finally {
      setRetryingNotify(false);
    }
  }

  async function handleCopyAgain(link: ShareLink) {
    const ok = await copyLinkToClipboard(link.url);
    setCopyFlash(ok ? "copied" : "failed");
    // Auto-clear so a later click can re-flash visibly.
    window.setTimeout(() => setCopyFlash(null), 1500);
  }

  async function handleSubmit(mode: DeliveryMode) {
    if (!recipientReady) {
      setError(t("errorNoEmailOnLink"));
      return;
    }
    setBusy(true);
    setError(null);
    setSuccess(null);
    setDelivery(null);
    setGeneratedPassword(null);
    setCreatedLink(null);
    try {
      // 1) Create the share link with the chosen options. The backend
      //    auto-resolves ``deidentify`` to ON for external grants when
      //    we pass null; we always pass an explicit boolean here so
      //    the user's toggle is the source of truth (no surprise).
      // AI sponsorship cap (patient kind only). Convert EUR → cents,
      // bail with a clear error if the user typed garbage rather than
      // silently sending a NaN to the backend (which would 422 with a
      // generic Pydantic message).
      let aiCapCents: number | null = null;
      if (kind === "patient" && aiSponsor) {
        const eur = Number.parseFloat(aiCapEur);
        if (!Number.isFinite(eur) || eur <= 0) {
          throw new Error(t("aiSponsorInvalidAmount"));
        }
        aiCapCents = Math.round(eur * 100);
      }
      const sharePayload = {
        access_level: kind === "patient" ? accessLevel : "viewer",
        download: true,
        target: { kind: "link_public" },
        expires_in_hours: EXPIRY_HOURS[expiry],
        autogen_password: autogenPassword,
        deidentify,
        recipient_name: recipientName || null,
        recipient_email: recipientEmail || null,
        label: label.trim() || null,
        ai_sponsorship_cap_cents: aiCapCents,
      };
      const created =
        kind === "folder"
          ? await foldersApi.shareLink(studyId, sharePayload)
          : kind === "patient"
            ? await patientsApi.createShare(studyId, sharePayload)
            : await studiesApi.share(studyId, sharePayload);

      const link = created as ShareLink;
      if (link.generated_password) {
        setGeneratedPassword(link.generated_password);
      }
      setCreatedLink(link);

      if (mode === "email") {
        // The share link exists at this point regardless of what the
        // mail server does. Only claim "inviata" when the backend says
        // the message actually left: queued / failed render their own
        // panel (EmailDeliveryNotice) instead of the green success.
        const result = await sendNotification(link.id);
        setDelivery(result);
        if (result.status === "sent") {
          setSuccess(t("successSent", { to: result.to || recipientEmail }));
        }
      } else {
        // The dialog stays open on the created link, where copying again
        // and opening the mail program are one click each.
        const ok = await copyLinkToClipboard(link.url);
        setCopyFlash(ok ? "copied" : "failed");
        if (ok) setSuccess(t("successCopied"));
      }
    } catch (e) {
      setError(e instanceof ApiError ? t("errorGeneric", { message: e.message }) : String(e));
    } finally {
      setBusy(false);
    }
  }

  if (!open) return null;
  // SSR guard: createPortal needs ``document``; render nothing on the
  // first server pass and let hydration mount the portal client-side.
  if (typeof document === "undefined") return null;

  // Render the overlay through a portal mounted at ``document.body``
  // so no ancestor stacking context (the patient page wraps the
  // study card in several flex/grid layers, and the
  // ``ClinicalNotesSticky`` section above it uses
  // ``isolation: isolate`` to keep the folder grid behind it) can
  // trap our z-index. Without the portal a ``position: fixed``
  // descendant of an ``isolation: isolate`` ancestor stays inside
  // that ancestor's stacking context and the sticky notes (z-index
  // 100 in their own context) end up painting above us — which is
  // exactly the bug the e2e spec
  // ``e2e/send-study-dialog.spec.ts`` pins.
  return createPortal(
    // biome-ignore lint/a11y/useSemanticElements: native <dialog> has different open/close semantics; we manage focus + escape via the document keydown handler above.
    // biome-ignore lint/a11y/useKeyWithClickEvents: the click target is the backdrop; keyboard close is handled globally by the document listener in the effect above.
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="send-study-title"
      className="share-dialog"
      onClick={(e) => {
        // The password is shown once: a stray click outside must not lose it.
        if (e.target === e.currentTarget && !generatedPassword) onClose();
      }}
    >
      <div className="share-dialog__box">
        <header>
          <h2 id="send-study-title">
            {createdLink
              ? t("successHeading")
              : t(`heading.${kind}`, { name: studyLabel || t(`fallbackName.${kind}`) })}
          </h2>
          {createdLink && <p className="meta">{t("successHint")}</p>}
        </header>

        {!createdLink && (
          <>
            {contactsLoading && <p className="meta">{t("recipientLoading")}</p>}
            {contacts.length > 0 && (
              <label>
                {t("recipientSection")}
                <select
                  value={recipientFromList}
                  onChange={(e) => setRecipientFromList(e.target.value)}
                >
                  <option value="" disabled>
                    {t("recipientChoose")}
                  </option>
                  {contacts.map((c) => (
                    <option key={c.id || c.email} value={c.id || c.email || ""}>
                      {c.relationship ? `${c.label} (${c.relationship})` : c.label}
                      {`, ${c.email}`}
                    </option>
                  ))}
                  <option value={OTHER_PERSON}>{t("recipientFreeForm")}</option>
                </select>
              </label>
            )}
            {useFreeForm && (
              <div className="share-dialog__pair">
                <label>
                  {t("recipientName")}
                  <input
                    type="text"
                    value={freeName}
                    onChange={(e) => setFreeName(e.target.value)}
                  />
                </label>
                <label>
                  {t("recipientEmail")}
                  <input
                    type="email"
                    value={freeEmail}
                    onChange={(e) => setFreeEmail(e.target.value)}
                  />
                </label>
              </div>
            )}

            {kind === "patient" && (
              <fieldset className="choices">
                <legend>{t("accessLevelSection")}</legend>
                {(["viewer", "editor"] as const).map((level) => (
                  <label key={level} className="choice">
                    <input
                      type="radio"
                      name="accessLevel"
                      checked={accessLevel === level}
                      onChange={() => setAccessLevel(level)}
                    />
                    <span>
                      <strong>{t(`accessLevel.${level}`)}</strong>
                      <span className="meta">{t(`accessLevelHint.${level}`)}</span>
                    </span>
                  </label>
                ))}
              </fieldset>
            )}

            <label>
              {t("customMessage")}
              <textarea
                rows={2}
                value={customMessage}
                onChange={(e) => setCustomMessage(e.target.value)}
              />
            </label>

            <div className="share-dialog__protections">
              <p>
                {t("summaryExpiry", { date: expiresOn })}{" "}
                {t(autogenPassword ? "summaryPassword" : "summaryNoPassword")}{" "}
                {t(deidentify ? "summaryHidden" : "summaryVisible")}
              </p>
              <details>
                <summary>{t("changeProtections")}</summary>
                <label>
                  {t("expirySection")}
                  <select
                    value={expiry}
                    onChange={(e) => setExpiry(e.target.value as ExpiryChoice)}
                  >
                    {EXPIRY_LABELS.map(([value, key]) => (
                      <option key={value} value={value}>
                        {t(key)}
                      </option>
                    ))}
                  </select>
                </label>
                <label className="check">
                  <input
                    type="checkbox"
                    checked={autogenPassword}
                    onChange={(e) => setAutogenPassword(e.target.checked)}
                  />
                  {t("passwordAutogen")}
                </label>
                <label className="check">
                  <input
                    type="checkbox"
                    checked={deidentify}
                    onChange={(e) => setDeidentify(e.target.checked)}
                  />
                  {t("deidentifyOn")}
                </label>
                {/* The backend creates the sponsorship on the shared patient
                    when the link is claimed; folders are not wired, so only a
                    whole record offers it. */}
                {kind === "patient" && (
                  <>
                    <label className="check">
                      <input
                        type="checkbox"
                        checked={aiSponsor}
                        onChange={(e) => setAiSponsor(e.target.checked)}
                      />
                      {t("aiSponsorEnable")}
                    </label>
                    {aiSponsor && (
                      <label>
                        {t("aiSponsorCustomLabel")}
                        <input
                          type="number"
                          min="0.01"
                          step="0.01"
                          value={aiCapEur}
                          onChange={(e) => setAiCapEur(e.target.value)}
                        />
                      </label>
                    )}
                  </>
                )}
                <label>
                  {t("labelInputTitle")}
                  <input
                    type="text"
                    value={label}
                    onChange={(e) => setLabel(e.target.value)}
                    maxLength={120}
                  />
                </label>
              </details>
            </div>
          </>
        )}

        {/* Footer */}
        {generatedPassword && (
          <div
            style={{
              border: "1px solid var(--bv-warning, #b45309)",
              borderRadius: 6,
              padding: "0.5rem 0.6rem",
              background: "var(--bv-warning-soft, #fef3c7)",
              color: "var(--bv-fg, inherit)",
              marginBottom: "0.6rem",
            }}
          >
            <div style={{ fontWeight: 600, fontSize: "0.85rem" }}>{t("successPasswordOnce")}</div>
            <code
              style={{
                display: "block",
                fontFamily: "var(--bv-mono, monospace)",
                fontSize: "0.95rem",
                padding: "0.25rem 0",
                userSelect: "all",
                wordBreak: "break-all",
              }}
            >
              {generatedPassword}
            </code>
          </div>
        )}
        {/* Success view. Shown for both delivery modes once the share
            link has been created so the user can: re-copy if the
            clipboard was lost, re-open the mail client, or display a
            QR for in-person handoff. The form sections above are
            collapsed (createdLink gate) so this becomes the single
            visible payload — no scrolling to find the link. */}
        {createdLink && (
          <div
            style={{
              border: "1px solid var(--bv-card-border, #e5e7eb)",
              borderRadius: 8,
              padding: "0.75rem 0.85rem",
              marginBottom: "0.6rem",
              background: "var(--bv-bg-soft, #fafafa)",
            }}
          >
            <div
              style={{
                fontSize: "0.8rem",
                fontWeight: 600,
                marginBottom: "0.35rem",
              }}
            >
              {t("createdLinkLabel")}
            </div>
            <textarea
              readOnly
              value={createdLink.url}
              onFocus={(e) => e.currentTarget.select()}
              style={{
                width: "100%",
                fontFamily: "var(--bv-mono, monospace)",
                fontSize: "0.82rem",
                padding: "0.4rem",
                resize: "none",
                border: "1px solid var(--bv-card-border, #e5e7eb)",
                borderRadius: 4,
                background: "var(--bv-card-bg, #fff)",
              }}
              rows={2}
            />
            <div
              style={{
                display: "flex",
                gap: "0.5rem",
                marginTop: "0.55rem",
                alignItems: "center",
                flexWrap: "wrap",
              }}
            >
              <button
                type="button"
                onClick={() => void handleCopyAgain(createdLink)}
                style={{ fontSize: "0.85rem" }}
              >
                {t("copyAgain")}
              </button>
              <button
                type="button"
                onClick={() => openMailto(createdLink)}
                style={{ fontSize: "0.85rem" }}
              >
                {t("openMailClient")}
              </button>
              <button
                type="button"
                className="ghost"
                onClick={() => setShowQr((v) => !v)}
                aria-expanded={showQr}
                style={{ fontSize: "0.85rem" }}
              >
                {showQr ? t("hideQr") : t("showQr")}
              </button>
              {copyFlash === "copied" && (
                <span style={{ fontSize: "0.78rem", color: "var(--bv-success, #047857)" }}>
                  ✓ {t("copyFlashOk")}
                </span>
              )}
              {copyFlash === "failed" && (
                <span style={{ fontSize: "0.78rem", color: "var(--bv-warning, #b45309)" }}>
                  ⚠ {t("copyFlashFailed")}
                </span>
              )}
            </div>
            {showQr && (
              <div
                style={{
                  marginTop: "0.7rem",
                  padding: "0.6rem",
                  borderRadius: 6,
                  border: "1px solid var(--bv-card-border, #e5e7eb)",
                  background: "var(--bv-card-bg, #fff)",
                  display: "flex",
                  flexDirection: "column",
                  alignItems: "center",
                  gap: "0.4rem",
                }}
              >
                {qrError ? (
                  <p
                    style={{
                      margin: 0,
                      fontSize: "0.8rem",
                      color: "var(--bv-warning, #b45309)",
                    }}
                  >
                    ⚠ {t("qrFailed")}
                  </p>
                ) : qrDataUrl ? (
                  <>
                    <img
                      src={qrDataUrl}
                      alt={t("qrInstruction")}
                      width={220}
                      height={220}
                      style={{ display: "block", imageRendering: "pixelated" }}
                    />
                    <p
                      style={{
                        margin: 0,
                        fontSize: "0.78rem",
                        opacity: 0.75,
                        textAlign: "center",
                      }}
                    >
                      {t("qrInstruction")}
                    </p>
                  </>
                ) : (
                  <p style={{ margin: 0, fontSize: "0.8rem", opacity: 0.7 }}>{t("submitting")}</p>
                )}
              </div>
            )}
          </div>
        )}
        {/* Delivery truth panel: shown whenever the backend reported a
            non-"sent" outcome for the email mode. The share link block
            above stays visible so the user can copy the link and send
            it by hand while the mail server is broken. */}
        {delivery && delivery.status !== "sent" && (
          <EmailDeliveryNotice
            outcome={delivery}
            to={recipientEmail}
            onRetry={() => void handleRetryNotify()}
            retrying={retryingNotify}
          />
        )}
        {error && (
          <p className="error" style={{ fontSize: "0.85rem" }}>
            {error}
          </p>
        )}
        {success && !error && (
          <p style={{ fontSize: "0.85rem", color: "var(--bv-success, #047857)" }}>{success}</p>
        )}
        {/* Discoverability hand-off: every newly created share is
            tracked in the patient page's "Condivisioni" tab (the
            standalone /patients/{id}/shares URL also works but keeps
            the user out of context). Deep-link to the tab via
            ``?view=shares`` so closing the dialog takes them
            straight to the management table without a route change.
            User had reported "non vedo come cancellare/editare/
            monitorare" because the path was hard to find. */}
        {createdLink && (
          <p style={{ fontSize: "0.8rem", marginTop: "0.4rem" }}>
            <Link
              href={patientId ? `/patients/${patientId}?view=shares` : "/settings/shares"}
              onClick={onClose}
              style={{ color: "var(--bv-accent, #2563eb)" }}
            >
              {t("manageSharesLink")}
            </Link>
          </p>
        )}

        <div
          style={{
            display: "flex",
            justifyContent: "flex-end",
            gap: "0.5rem",
            marginTop: "0.75rem",
          }}
        >
          {createdLink && (
            <button
              type="button"
              className="ghost"
              onClick={() => {
                setCreatedLink(null);
                setSuccess(null);
                setDelivery(null);
                setGeneratedPassword(null);
                setShowQr(false);
                setQrDataUrl(null);
                setQrError(false);
              }}
            >
              {t("actionCreateAnother")}
            </button>
          )}
          <button type="button" className="ghost" onClick={onClose}>
            {t(createdLink ? "close" : "cancel")}
          </button>
          {!createdLink && !success && (
            <>
              <button
                type="button"
                className="ghost"
                onClick={() => void handleSubmit("copy")}
                disabled={busy || !recipientReady}
              >
                {t("submitCreateAndCopy")}
              </button>
              <button
                type="button"
                onClick={() => void handleSubmit("email")}
                disabled={busy || !recipientReady}
              >
                {busy ? t("submitting") : t("submitSend")}
              </button>
            </>
          )}
        </div>
      </div>
    </div>,
    document.body,
  );
}
