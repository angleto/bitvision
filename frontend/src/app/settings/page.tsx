"use client";

// /settings — user settings hub. The auth guard lives in the shared
// ``settings/layout.tsx``; by the time this component renders the
// user is guaranteed to be signed in.

import { useTranslations } from "next-intl";
import Link from "next/link";
import { useEffect, useState } from "react";

import LineIcon, { type LineIconName } from "@/components/icons/LineIcon";
import { type BuildInfo, versionApi } from "@/lib/api";
import { useAuth } from "@/lib/auth-context";

const REPO_URL = "https://github.com/angleto/bitvision";

interface SettingsLink {
  href: string;
  /** Catalogue stem: ``<key>Label`` and ``<key>Description``. */
  key: string;
  icon: LineIconName;
}

// What protects the records comes first: it is what most people open this
// page for. The specialist AI pages are reached from /settings/ai.
const GROUPS: { titleKey: string; adminOnly?: boolean; links: SettingsLink[] }[] = [
  {
    titleKey: "groupSharing",
    links: [
      { href: "/settings/shares", key: "shares", icon: "link" },
      { href: "/settings/privacy", key: "privacy", icon: "lock" },
    ],
  },
  {
    titleKey: "groupAccess",
    links: [
      { href: "/settings/account", key: "account", icon: "notes" },
      { href: "/settings/mfa", key: "mfa", icon: "shield" },
      { href: "/settings/sessions", key: "sessions", icon: "device" },
    ],
  },
  {
    titleKey: "groupTools",
    links: [
      { href: "/settings/calendar", key: "calendar", icon: "calendar" },
      { href: "/settings/ai", key: "aiHub", icon: "ask" },
      { href: "/settings/wallet", key: "wallet", icon: "wallet" },
      { href: "/settings/wallet/sponsorships", key: "sponsorships", icon: "people" },
    ],
  },
  {
    titleKey: "groupAdmin",
    adminOnly: true,
    links: [{ href: "/contributions/review", key: "contributions", icon: "checklist" }],
  },
];

function BuildInfoCard(): React.JSX.Element {
  const t = useTranslations("buildInfo");
  const [info, setInfo] = useState<BuildInfo | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    versionApi
      .get()
      .then((b) => {
        if (!cancelled) setInfo(b);
      })
      .catch((e: unknown) => {
        if (!cancelled) setError(String(e));
      });
    return () => {
      cancelled = true;
    };
  }, []);

  function copy(value: string, what: string): void {
    if (typeof window === "undefined" || !value) return;
    navigator.clipboard?.writeText(value).then(() => {
      setCopied(what);
      window.setTimeout(() => setCopied(null), 1800);
    });
  }

  const fmtDate = (iso: string) => (iso ? new Date(iso).toLocaleString() : "—");

  return (
    <details className="build-info">
      <summary>{t("title")}</summary>
      {error && (
        <p role="alert" className="error">
          {t("loadError", { detail: error })}
        </p>
      )}
      {!info && !error && (
        <p className="meta" aria-live="polite">
          …
        </p>
      )}
      {info && (
        <dl>
          <dt className="meta">{t("version")}</dt>
          <dd>
            <code>{info.version || "dev"}</code>
            <button
              type="button"
              onClick={() => copy(info.version, "version")}
              aria-label={t("copyVersion")}
              className="link-btn"
            >
              {copied === "version" ? t("copied") : t("copy")}
            </button>
          </dd>

          <dt className="meta">{t("commit")}</dt>
          <dd>
            {info.git_sha ? (
              <a
                href={`${REPO_URL}/commit/${info.git_sha}`}
                target="_blank"
                rel="noopener noreferrer"
              >
                {info.git_sha_short}
              </a>
            ) : (
              <span className="meta">—</span>
            )}
            {info.git_sha && (
              <button
                type="button"
                onClick={() => copy(info.git_sha, "sha")}
                aria-label={t("copySha")}
                className="link-btn"
              >
                {copied === "sha" ? t("copied") : t("copy")}
              </button>
            )}
          </dd>

          <dt className="meta">{t("built")}</dt>
          <dd>{fmtDate(info.build_date)}</dd>

          <dt className="meta">{t("runtime")}</dt>
          <dd>Python {info.python_version}</dd>
        </dl>
      )}
    </details>
  );
}

export default function SettingsIndex(): React.JSX.Element {
  const t = useTranslations("settingsHub");
  const { user } = useAuth();
  return (
    <main>
      <h1>{t("title")}</h1>
      {GROUPS.filter((g) => !g.adminOnly || user?.is_admin).map((group) => (
        <section key={group.titleKey} className="settings-group">
          <h2>{t(group.titleKey)}</h2>
          <ul>
            {group.links.map((l) => (
              <li key={l.href}>
                <Link href={l.href} className="settings-link">
                  <span aria-hidden className="settings-link__icon">
                    <LineIcon name={l.icon} size={20} />
                  </span>
                  <span>
                    <strong>{t(`${l.key}Label`)}</strong>
                    <span className="meta">{t(`${l.key}Description`)}</span>
                  </span>
                </Link>
              </li>
            ))}
          </ul>
        </section>
      ))}
      <BuildInfoCard />
    </main>
  );
}
