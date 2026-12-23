"use client";

// How long a login lasts, and the devices it lasts on.
//
// The two belong on one page because neither is safe alone. A session
// that outlives a day is defensible only when its owner can see it and
// end it; a device list is pointless if every login dies overnight
// anyway. So the choice sits directly above the list of what that
// choice has produced, and "sign out everywhere else" sits next to
// both — that button is what makes a shorter policy take effect on
// devices that are already signed in.
//
// Auth gate is in ``settings/layout.tsx``; ``user`` is guaranteed set.

import { useLocale, useTranslations } from "next-intl";
import { useCallback, useEffect, useState } from "react";

import {
  ApiError,
  type SessionListResult,
  type SessionPolicy,
  type UserSession,
  errorCode,
  sessionsApi,
} from "@/lib/api";

const POLICIES: SessionPolicy[] = ["standard", "extended", "persistent"];

function formatWhen(iso: string, locale: string): string {
  try {
    return new Date(iso).toLocaleString(locale, { dateStyle: "medium", timeStyle: "short" });
  } catch {
    return iso;
  }
}

/** A user-agent string is not a device name. This turns the common ones
 *  into something a person can recognise in a list, and falls back to
 *  the raw string rather than inventing a name it cannot support. */
function describeDevice(ua: string | null): string | null {
  if (!ua) return null;
  const platform = /iPhone/i.test(ua)
    ? "iPhone"
    : /iPad/i.test(ua)
      ? "iPad"
      : /Android/i.test(ua)
        ? "Android"
        : /Macintosh|Mac OS X/i.test(ua)
          ? "Mac"
          : /Windows/i.test(ua)
            ? "Windows"
            : /Linux/i.test(ua)
              ? "Linux"
              : null;
  const browser = /Edg\//i.test(ua)
    ? "Edge"
    : /Chrome\//i.test(ua) && !/Chromium/i.test(ua)
      ? "Chrome"
      : /Firefox\//i.test(ua)
        ? "Firefox"
        : /Safari\//i.test(ua)
          ? "Safari"
          : null;
  if (platform && browser) return `${browser} · ${platform}`;
  return platform ?? browser ?? ua.slice(0, 60);
}

export default function SessionsSettingsPage() {
  const t = useTranslations("sessionsSettings");
  const locale = useLocale();
  const [data, setData] = useState<SessionListResult | null>(null);
  // Set while the backend is waiting for the password to lengthen the
  // policy. Which changes need it is the backend's decision, not
  // duplicated here: the page asks only when it is told to.
  const [pending, setPending] = useState<SessionPolicy | null>(null);
  const [password, setPassword] = useState("");
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const refresh = useCallback(async () => {
    try {
      setData(await sessionsApi.list());
    } catch (e) {
      setErr(e instanceof ApiError ? e.message : t("errorLoad"));
    }
  }, [t]);

  useEffect(() => {
    refresh();
  }, [refresh]);

  async function choose(policy: SessionPolicy, currentPassword?: string) {
    setErr(null);
    setBusy(true);
    try {
      setData(await sessionsApi.setPolicy(policy, currentPassword));
      setPending(null);
      setPassword("");
    } catch (e) {
      const code = errorCode(e);
      if (code === "password_required") {
        setPending(policy);
        // Asked for the first time, the prompt says why; asked again, the
        // password given was wrong.
        if (currentPassword) setErr(t("errorWrongPassword"));
      } else if (code === "login_locked") {
        setErr(t("errorLocked"));
      } else {
        setErr(e instanceof ApiError ? e.message : t("errorSave"));
      }
    } finally {
      setBusy(false);
    }
  }

  async function revoke(session: UserSession) {
    setErr(null);
    setBusy(true);
    try {
      await sessionsApi.revoke(session.id);
      await refresh();
    } catch (e) {
      setErr(e instanceof ApiError ? e.message : t("errorRevoke"));
    } finally {
      setBusy(false);
    }
  }

  async function revokeOthers() {
    setErr(null);
    setBusy(true);
    try {
      await sessionsApi.revokeOthers();
      await refresh();
    } catch (e) {
      setErr(e instanceof ApiError ? e.message : t("errorRevoke"));
    } finally {
      setBusy(false);
    }
  }

  if (!data) {
    return (
      <main style={{ padding: "1rem" }}>
        <h1 style={{ fontSize: "var(--bv-t-lg)" }}>{t("title")}</h1>
        <p className="meta">{err ?? t("loading")}</p>
      </main>
    );
  }

  const others = data.sessions.filter((s) => !s.current);
  const clamped = data.effective_policy !== data.policy;

  return (
    <main
      style={{
        padding: "1rem",
        maxWidth: "46rem",
        display: "flex",
        flexDirection: "column",
        gap: "1.25rem",
      }}
    >
      <header style={{ display: "flex", flexDirection: "column", gap: "0.35rem" }}>
        <h1 style={{ fontSize: "var(--bv-t-lg)", margin: 0 }}>{t("title")}</h1>
        <p className="meta" style={{ margin: 0 }}>
          {t("intro")}
        </p>
      </header>

      {err && (
        <p style={{ color: "var(--bv-danger)", fontSize: "var(--bv-t-xs)", margin: 0 }}>{err}</p>
      )}

      <section style={{ display: "flex", flexDirection: "column", gap: "0.6rem" }}>
        <h2 style={{ fontSize: "var(--bv-t-sm)", margin: 0 }}>{t("policyHeading")}</h2>
        <fieldset
          style={{
            border: "1px solid var(--bv-card-border)",
            borderRadius: "var(--bv-r-sm)",
            padding: "0.75rem 1rem",
            display: "flex",
            flexDirection: "column",
            gap: "0.7rem",
          }}
        >
          <legend className="meta" style={{ padding: "0 0.4rem", fontSize: "var(--bv-t-xs)" }}>
            {t("policyLegend")}
          </legend>
          {POLICIES.map((p) => (
            <label key={p} style={{ display: "flex", alignItems: "flex-start", gap: "0.55rem" }}>
              <input
                type="radio"
                name="session-policy"
                value={p}
                checked={data.policy === p}
                disabled={busy}
                onChange={() => choose(p)}
                style={{ marginTop: "0.25rem" }}
              />
              <span style={{ fontSize: "var(--bv-t-xs)" }}>
                {t(`policy.${p}.label` as never)}
                <span
                  style={{
                    display: "block",
                    fontSize: "var(--bv-t-xs)",
                    color: "var(--bv-fg-soft)",
                  }}
                >
                  {t(`policy.${p}.hint` as never)}
                </span>
              </span>
            </label>
          ))}
        </fieldset>

        {pending && (
          <form
            onSubmit={(e) => {
              e.preventDefault();
              choose(pending, password);
            }}
            style={{ display: "flex", flexDirection: "column", gap: "0.45rem" }}
          >
            <label htmlFor="session-policy-password" style={{ fontSize: "var(--bv-t-xs)" }}>
              {t("passwordPrompt")}
            </label>
            <input
              id="session-policy-password"
              type="password"
              autoComplete="current-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              disabled={busy}
              required
            />
            <div style={{ display: "flex", gap: "0.5rem" }}>
              <button type="submit" disabled={busy || !password}>
                {t("passwordConfirm")}
              </button>
              <button
                type="button"
                className="ghost"
                disabled={busy}
                onClick={() => {
                  setPending(null);
                  setPassword("");
                  setErr(null);
                }}
              >
                {t("passwordCancel")}
              </button>
            </div>
          </form>
        )}

        {clamped && (
          <output
            style={{
              display: "block",
              padding: "0.6rem 0.75rem",
              borderRadius: "var(--bv-r-sm)",
              background: "var(--bv-info-soft)",
              fontSize: "var(--bv-t-xs)",
            }}
          >
            {t("clampedEmailNotVerified")}
          </output>
        )}
        {data.sessions.some((s) => s.policy_set_by_admin) && (
          <output
            style={{
              display: "block",
              padding: "0.6rem 0.75rem",
              borderRadius: "var(--bv-r-sm)",
              background: "var(--bv-info-soft)",
              fontSize: "var(--bv-t-xs)",
            }}
          >
            {t("setByAdmin")}
          </output>
        )}
      </section>

      <section style={{ display: "flex", flexDirection: "column", gap: "0.6rem" }}>
        <h2 style={{ fontSize: "var(--bv-t-sm)", margin: 0 }}>{t("devicesHeading")}</h2>
        <ul style={{ listStyle: "none", margin: 0, padding: 0, display: "grid", gap: "0.5rem" }}>
          {data.sessions.map((s) => (
            <li
              key={s.id}
              style={{
                border: "1px solid var(--bv-card-border)",
                borderRadius: "var(--bv-r-sm)",
                background: "var(--bv-card-bg)",
                padding: "0.6rem 0.8rem",
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                gap: "0.75rem",
                flexWrap: "wrap",
              }}
            >
              <div style={{ display: "flex", flexDirection: "column", gap: "0.15rem" }}>
                <span style={{ fontSize: "var(--bv-t-xs)" }}>
                  {describeDevice(s.user_agent) ?? t("unknownDevice")}
                  {s.current && (
                    <span
                      style={{
                        marginLeft: "0.5rem",
                        fontSize: "var(--bv-t-xs)",
                        padding: "1px 6px",
                        borderRadius: 4,
                        background: "var(--bv-accent)",
                        color: "#fff",
                        textTransform: "uppercase",
                        letterSpacing: "0.02em",
                      }}
                    >
                      {t("currentBadge")}
                    </span>
                  )}
                </span>
                <span className="meta" style={{ fontSize: "var(--bv-t-xs)" }}>
                  {t("lastSeen", { when: formatWhen(s.last_seen_at, locale) })}
                  {" · "}
                  {s.expires_at
                    ? t("lapses", { when: formatWhen(s.expires_at, locale) })
                    : t("doesNotLapse")}
                </span>
              </div>
              <button
                type="button"
                className="ghost"
                disabled={busy}
                onClick={() => revoke(s)}
                style={{ color: "var(--bv-danger)", fontSize: "var(--bv-t-xs)" }}
              >
                {s.current ? t("signOutHere") : t("signOutDevice")}
              </button>
            </li>
          ))}
        </ul>
        {others.length > 0 && (
          <div>
            <button type="button" onClick={revokeOthers} disabled={busy}>
              {t("signOutOthers", { count: others.length })}
            </button>
            <p className="meta" style={{ margin: "0.35rem 0 0", fontSize: "var(--bv-t-xs)" }}>
              {t("signOutOthersHint")}
            </p>
          </div>
        )}
      </section>
    </main>
  );
}
