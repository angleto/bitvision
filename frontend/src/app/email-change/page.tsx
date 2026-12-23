"use client";

// Where the two links about a change of address land: ``?token=`` proves the
// new mailbox, ``?undo=`` is the old one saying it was not them. Both act on a
// click and not on load, because mail scanners open every link.

import { useTranslations } from "next-intl";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Suspense, useState } from "react";

import { authApi, errorCode } from "@/lib/api";
import { useAuth } from "@/lib/auth-context";

export default function EmailChangePage() {
  return (
    <Suspense>
      <EmailChange />
    </Suspense>
  );
}

function EmailChange() {
  const t = useTranslations("emailChange");
  const { refresh } = useAuth();
  const search = useSearchParams();
  const undo = search.get("undo");
  const token = undo ?? search.get("token");
  const kind = undo ? "undo" : "confirm";
  const [busy, setBusy] = useState(false);
  const [doneFor, setDoneFor] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(token ? null : t("linkInvalid"));

  async function go() {
    if (!token) return;
    setBusy(true);
    setErr(null);
    try {
      const out = await (undo ? authApi.undoEmailChange(token) : authApi.confirmEmailChange(token));
      setDoneFor(out.email);
      // Every session ended with it, this browser's included.
      void refresh();
    } catch (e) {
      setErr(t(errorCode(e) === "email_change_link_invalid" ? "linkInvalid" : "failed"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <main>
      <div className="form">
        <h1>{doneFor ? t(`${kind}.doneTitle`) : t(`${kind}.title`)}</h1>
        {err && (
          <p className="error" role="alert">
            {err}
          </p>
        )}
        {doneFor ? (
          <>
            <p>{t(`${kind}.doneBody`, { email: doneFor })}</p>
            <Link href={undo ? "/forgot-password" : "/login"} className="button-link">
              {t(`${kind}.next`)}
            </Link>
          </>
        ) : (
          token && (
            <>
              <p>{t(`${kind}.body`)}</p>
              <button type="button" disabled={busy} onClick={() => void go()}>
                {busy ? t("busy") : t(`${kind}.action`)}
              </button>
            </>
          )
        )}
      </div>
    </main>
  );
}
