"use client";

// The links somebody sent out, one card each, in the words of the person who
// sent them: to whom, what, until when, whether it was opened. Mounted on
// the record (its own links, whoever made them) and in the settings (the
// caller's links, on every record).
//
// A link to an archive is prepared by a worker for some minutes after it is
// created, so the list refetches while any row is still being prepared and
// stops when none is.

import { useFormatter, useTranslations } from "next-intl";
import { useCallback, useEffect, useState } from "react";

import EditShareDialog from "@/components/EditShareDialog";
import HeaderMenu from "@/components/HeaderMenu";
import { useModal } from "@/components/ModalHost";
import ResendShareDialog from "@/components/ResendShareDialog";
import LineIcon from "@/components/icons/LineIcon";
import { ApiError, type ShareLink, patientsApi } from "@/lib/api";
import { byAttention, isPreparing, shareLinkState } from "@/lib/shareLinks";

interface Props {
  /** Only the links on this record; omitted, the caller's on every record. */
  patientId?: string;
  /** Links already shown as people with access, by id. */
  except?: ReadonlySet<string>;
}

const POLL_INTERVAL_MS = 8000;
const EXTENSIONS = [1, 3, 6, 12] as const;

export default function ShareLinkCards({ patientId, except }: Props) {
  const t = useTranslations("shareLinks");
  const { confirm } = useModal();
  const [items, setItems] = useState<ShareLink[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [showEnded, setShowEnded] = useState(false);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [editing, setEditing] = useState<ShareLink | null>(null);
  const [resending, setResending] = useState<ShareLink | null>(null);

  const refresh = useCallback(async () => {
    try {
      const list = await patientsApi.listMyShares({
        patient_id: patientId,
        include_revoked: showEnded,
        include_expired: showEnded,
        limit: 200,
      });
      setItems(list.items);
      setError(null);
    } catch (e) {
      setError(e instanceof ApiError ? e.message : t("failed"));
      setItems((prev) => prev ?? []);
    }
  }, [patientId, showEnded, t]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const preparing = items?.some(isPreparing) ?? false;
  useEffect(() => {
    if (!preparing) return;
    const handle = window.setInterval(() => void refresh(), POLL_INTERVAL_MS);
    return () => window.clearInterval(handle);
  }, [preparing, refresh]);

  const act = async (link: ShareLink, action: () => Promise<unknown>) => {
    setBusyId(link.id);
    try {
      await action();
      await refresh();
    } catch (e) {
      setError(e instanceof ApiError ? e.message : t("failed"));
    } finally {
      setBusyId(null);
    }
  };

  const stop = async (link: ShareLink) => {
    const who = link.recipient_name || link.recipient_email;
    const agreed = await confirm({
      title: t("stopTitle"),
      message: who ? t("stopTextNamed", { name: who }) : t("stopText"),
      confirmLabel: t("stop"),
      destructive: true,
    });
    if (agreed) await act(link, () => patientsApi.revokeShare(link.id));
  };

  const shown = items?.filter((link) => !except?.has(link.id)).sort(byAttention);

  return (
    <section className="share-links">
      <div className="share-links__head">
        <h2>{t("title")}</h2>
        <label className="check">
          <input
            type="checkbox"
            checked={showEnded}
            onChange={(e) => setShowEnded(e.target.checked)}
          />
          {t("showEnded")}
        </label>
      </div>
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      {!shown && <p className="meta">{t("loading")}</p>}
      {shown?.length === 0 && !error && <p className="meta">{t("empty")}</p>}
      {shown && shown.length > 0 && (
        <ul className="share-links__list">
          {shown.map((link) => (
            <ShareLinkCard
              key={link.id}
              link={link}
              busy={busyId === link.id}
              onRecord={patientId !== undefined}
              onStop={() => void stop(link)}
              onExtend={(months) => void act(link, () => patientsApi.extendShare(link.id, months))}
              onResend={() => setResending(link)}
              onEdit={() => setEditing(link)}
            />
          ))}
        </ul>
      )}
      {editing && (
        <EditShareDialog
          link={editing}
          open
          onClose={() => setEditing(null)}
          onSaved={() => void refresh()}
        />
      )}
      {resending && (
        <ResendShareDialog
          link={resending}
          open
          onClose={() => setResending(null)}
          onSent={() => void refresh()}
        />
      )}
    </section>
  );
}

function ShareLinkCard({
  link,
  busy,
  onRecord,
  onStop,
  onExtend,
  onResend,
  onEdit,
}: {
  link: ShareLink;
  busy: boolean;
  /** Listed on one record: say who made it. Elsewhere: say whose record. */
  onRecord: boolean;
  onStop: () => void;
  onExtend: (months: (typeof EXTENSIONS)[number]) => void;
  onResend: () => void;
  onEdit: () => void;
}) {
  const t = useTranslations("shareLinks");
  const format = useFormatter();
  const [copied, setCopied] = useState(false);
  const state = shareLinkState(link);
  const live = state === "active";
  const day = (iso: string) => format.dateTime(new Date(iso), { dateStyle: "long" });
  const kind = t(`kind.${link.resource_kind ?? "study"}`);
  const who = link.recipient_name || link.recipient_email || t("anyone");

  const copy = async () => {
    await navigator.clipboard.writeText(link.url);
    setCopied(true);
    window.setTimeout(() => setCopied(false), 2000);
  };

  return (
    <li className="share-link" data-state={state} aria-busy={busy}>
      <span className="share-link__icon">
        <LineIcon name={live ? "link" : "lock"} />
      </span>
      <div className="share-link__body">
        <strong>{who}</strong>
        {link.recipient_name && link.recipient_email && (
          <span className="meta"> {link.recipient_email}</span>
        )}
        <p>
          {kind}
          {!onRecord && link.patient_name && <> · {link.patient_name}</>}
          {link.label && <> · {link.label}</>}
        </p>
        <p className="meta">
          {state === "stopped" && t("stopped")}
          {state === "expired" && link.expires_at && t("expired", { date: day(link.expires_at) })}
          {live && (link.expires_at ? t("until", { date: day(link.expires_at) }) : t("noExpiry"))}
          {" · "}
          {link.use_count > 0 ? t("opened", { count: link.use_count }) : t("neverOpened")}
          {link.received_at && <> · {t("received")}</>}
          {onRecord && link.grantor_name && <> · {t("madeBy", { name: link.grantor_name })}</>}
        </p>
        <span className="badges">
          <span className={link.deidentify ? "badge badge--public" : "badge badge--llm"}>
            {link.deidentify ? t("nameHidden") : t("nameShown")}
          </span>
          {link.requires_password && <span className="badge">{t("withPassword")}</span>}
          {isPreparing(link) && <span className="badge">{t("preparing")}</span>}
          {link.prepared_status === "failed" && (
            <span className="badge badge--llm">{t("preparationFailed")}</span>
          )}
        </span>
      </div>
      {live && (
        <div className="share-link__actions">
          <button type="button" className="ghost" onClick={() => void copy()}>
            {copied ? t("copied") : t("copy")}
          </button>
          <HeaderMenu
            label={
              <>
                {t("change")}
                <span className="visually-hidden"> {who}</span>
              </>
            }
          >
            <p className="header-menu__section">{t("extend")}</p>
            {EXTENSIONS.map((months) => (
              <button key={months} type="button" disabled={busy} onClick={() => onExtend(months)}>
                {t("extendBy", { months })}
              </button>
            ))}
            <p className="header-menu__section">{t("other")}</p>
            {link.recipient_email && (
              <button type="button" disabled={busy} onClick={onResend}>
                {t("resend")}
              </button>
            )}
            <button type="button" disabled={busy} onClick={onEdit}>
              {t("edit")}
            </button>
          </HeaderMenu>
          <button type="button" className="ghost ghost--danger" disabled={busy} onClick={onStop}>
            {t("stop")}
            <span className="visually-hidden"> {who}</span>
          </button>
        </div>
      )}
    </li>
  );
}
