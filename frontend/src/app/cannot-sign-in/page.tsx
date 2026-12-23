"use client";

// One page for everybody who is stuck outside. The way back depends on what
// was lost, and people do not know the names of the things they lost, so it
// asks in their words. It says what cannot be done too: a mailbox alone never
// removes the second step (backend ``services/mailbox_proof.py``).

import { useTranslations } from "next-intl";
import Link from "next/link";
import { useEffect, useState } from "react";

import LineIcon, { type LineIconName } from "@/components/icons/LineIcon";
import { systemApi } from "@/lib/api";

const CASES: { key: string; icon: LineIconName; href?: string; operator?: boolean }[] = [
  { key: "password", icon: "lock", href: "/forgot-password" },
  { key: "locked", icon: "history", href: "/forgot-password" },
  { key: "email", icon: "notes" },
  { key: "phone", icon: "device", href: "/login", operator: true },
  { key: "mailbox", icon: "link", href: "/login", operator: true },
];

export default function CannotSignInPage() {
  const t = useTranslations("cannotSignIn");
  const [support, setSupport] = useState<string | null>(null);

  useEffect(() => {
    systemApi
      .features()
      .then((f) => setSupport(f.support_email))
      // Without the address the page still says who can help.
      .catch(() => setSupport(null));
  }, []);

  return (
    <main className="narrow">
      <h1>{t("title")}</h1>
      <p>{t("intro")}</p>
      <div className="help-cases">
        {CASES.map((c) => (
          <details key={c.key} name="case">
            <summary>
              <span aria-hidden className="settings-link__icon">
                <LineIcon name={c.icon} size={20} />
              </span>
              {t(`${c.key}.title`)}
            </summary>
            <div>
              <p>{t(`${c.key}.body`)}</p>
              {c.href && (
                <Link href={c.href} className="button-link">
                  {t(`${c.key}.action`)}
                </Link>
              )}
              {c.operator && (
                <div className="notice">
                  <p>{t(`${c.key}.last`)}</p>
                  <p>
                    {support
                      ? t.rich("writeTo", {
                          email: () => <a href={`mailto:${support}`}>{support}</a>,
                        })
                      : t("writeOperator")}
                  </p>
                </div>
              )}
            </div>
          </details>
        ))}
      </div>
      <p className="notice notice--warning">{t("neverAsk")}</p>
      <p>{t("meanwhile")}</p>
      <Link href="/login">{t("back")}</Link>
    </main>
  );
}
