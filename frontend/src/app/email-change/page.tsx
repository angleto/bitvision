"use client";

// Where the two links about a change of address land: ``?token=`` proves the
// new mailbox, ``?undo=`` is the old one saying it was not them. Both act on a
// click and not on load, because mail scanners open every link. The undo asks
// for the password too, and without it can only stop the account (backend
// ``services/email_change.py`` says why).

import { useTranslations } from "next-intl";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { type ReactNode, Suspense, useState } from "react";

import PasswordField from "@/components/PasswordField";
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
  const search = useSearchParams();
  const undo = search.get("undo");
  const token = search.get("token");
  if (undo) return <Undo token={undo} />;
  if (token) return <Confirm token={token} />;
  return <Panel title={t("confirm.title")} error={t("linkInvalid")} />;
}

function Panel({
  title,
  error,
  children,
}: { title: string; error?: string | null; children?: ReactNode }) {
  return (
    <main>
      <div className="form">
        <h1>{title}</h1>
        {error && (
          <p className="error" role="alert">
            {error}
          </p>
        )}
        {children}
      </div>
    </main>
  );
}

/** Runs one act at a time and says in words why it did not work. */
function useAct() {
  const t = useTranslations("emailChange");
  const { refresh } = useAuth();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function act(run: () => Promise<void>) {
    setBusy(true);
    setError(null);
    try {
      await run();
      // Every session ended with it, this browser's included.
      void refresh();
    } catch (e) {
      const code = errorCode(e);
      if (code === "email_change_link_invalid") setError(t("linkInvalid"));
      else if (code === "password_required") setError(t("undo.wrong"));
      else if (code === "login_locked") setError(t("undo.locked"));
      else setError(t("failed"));
    } finally {
      setBusy(false);
    }
  }
  return { busy, error, act };
}

function Confirm({ token }: { token: string }) {
  const t = useTranslations("emailChange");
  const { busy, error, act } = useAct();
  const [email, setEmail] = useState<string | null>(null);

  if (email) {
    return (
      <Panel title={t("confirm.doneTitle")}>
        <p>{t("confirm.doneBody", { email })}</p>
        <Link href="/login" className="button-link">
          {t("confirm.next")}
        </Link>
      </Panel>
    );
  }
  return (
    <Panel title={t("confirm.title")} error={error}>
      <p>{t("confirm.body")}</p>
      <button
        type="button"
        disabled={busy}
        onClick={() =>
          void act(async () => setEmail((await authApi.confirmEmailChange(token)).email))
        }
      >
        {busy ? t("busy") : t("confirm.action")}
      </button>
    </Panel>
  );
}

function Undo({ token }: { token: string }) {
  const t = useTranslations("emailChange");
  const { busy, error, act } = useAct();
  const [password, setPassword] = useState("");
  const [email, setEmail] = useState<string | null>(null);
  const [frozen, setFrozen] = useState(false);

  if (email) {
    return (
      <Panel title={t("undo.doneTitle")}>
        <p>{t("undo.doneBody", { email })}</p>
        <Link href="/forgot-password" className="button-link">
          {t("undo.next")}
        </Link>
      </Panel>
    );
  }
  if (frozen) {
    return (
      <Panel title={t("freeze.doneTitle")}>
        <p>{t("freeze.doneBody")}</p>
        <Link href="/cannot-sign-in" className="button-link">
          {t("freeze.next")}
        </Link>
      </Panel>
    );
  }
  return (
    <Panel title={t("undo.title")} error={error}>
      <p>{t("undo.body")}</p>
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void act(async () => setEmail((await authApi.undoEmailChange(token, password)).email));
        }}
      >
        <PasswordField
          label={t("undo.password")}
          value={password}
          onChange={setPassword}
          autoComplete="current-password"
        />
        <button type="submit" disabled={busy}>
          {busy ? t("busy") : t("undo.action")}
        </button>
      </form>
      <details>
        <summary>{t("freeze.title")}</summary>
        <p>{t("freeze.body")}</p>
        <button
          type="button"
          className="danger"
          disabled={busy}
          onClick={() =>
            void act(async () => {
              await authApi.freezeAccount(token);
              setFrozen(true);
            })
          }
        >
          {t("freeze.action")}
        </button>
      </details>
    </Panel>
  );
}
