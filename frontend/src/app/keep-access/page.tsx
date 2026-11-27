"use client";

// "Keep this access": ask for an account that keeps an anonymous
// share-link guest session's access (by mail, ShareClaimForm), or connect
// an existing one (ShareAttachForm).
// Reached from the persistent ShareGuestBanner. Token-less: it reads the
// reconcilable state from the session (the HttpOnly JWT carries the
// share_link_id), so the share token never touches JS.

import { useTranslations } from "next-intl";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";

import { ShareAttachForm } from "@/components/ShareAttachForm";
import { ShareClaimForm } from "@/components/ShareClaimForm";
import { type ShareSession, authApi } from "@/lib/api";

function resourceHref(s: ShareSession | null): string {
  if (!s) return "/studies";
  if (s.resource_kind === "patient") return `/patients/${s.resource_id}`;
  if (s.resource_kind === "study") return `/studies/${s.resource_id}`;
  return "/studies";
}

export default function KeepAccessPage() {
  const t = useTranslations("shareGuest");
  const router = useRouter();
  // ``undefined`` = loading, ``null`` = not a guest session.
  const [session, setSession] = useState<ShareSession | null | undefined>(undefined);
  const [attachOpen, setAttachOpen] = useState(false);
  const tAttach = useTranslations("shareAttach");

  useEffect(() => {
    authApi
      .shareSessionCurrent()
      .then((s) => setSession(s))
      .catch(() => setSession(null));
  }, []);

  if (session === undefined) {
    return (
      <main>
        <div className="form">
          <p className="meta">{t("loading")}</p>
        </div>
      </main>
    );
  }

  if (session === null) {
    return (
      <main>
        <div className="form">
          <h1>{t("title")}</h1>
          <p className="meta">{t("notGuest")}</p>
          <a href="/studies">{t("goStudies")}</a>
        </div>
      </main>
    );
  }

  const showBind = session.bindable || attachOpen;

  return (
    <main>
      <div className="form" style={{ maxWidth: 520 }}>
        <h1>{t("title")}</h1>
        <p className="meta">{t("intro")}</p>

        {showBind ? (
          // Signs in from this guest session and keeps the access in one
          // step; see ShareAttachForm for why it is not a login redirect.
          <ShareAttachForm onAttached={() => router.push(resourceHref(session))} />
        ) : (
          <>
            {/* No password here: the mailed link sets it, and the guest
                access goes on until then (ShareClaimForm). */}
            <ShareClaimForm
              emailNeeded={!session.recipient_email_known}
              submit={(body) => authApi.shareSessionClaim(body)}
            />
            <button
              type="button"
              onClick={() => setAttachOpen(true)}
              style={{ width: "100%", marginTop: "0.5rem" }}
            >
              {tAttach("toggle")}
            </button>
          </>
        )}

        <a
          href={resourceHref(session)}
          className="meta"
          style={{ display: "block", marginTop: "1rem" }}
        >
          {t("goResource")}
        </a>
      </div>
    </main>
  );
}
