"use client";

import { useTranslations } from "next-intl";
import Link from "next/link";
import { useEffect } from "react";

/** A page that broke while being drawn. The framework's own message is in
 *  English and offers nothing to press. */
export default function PageError({ error, reset }: { error: Error; reset: () => void }) {
  const t = useTranslations("lostPage");
  useEffect(() => {
    console.error(error);
  }, [error]);
  return (
    <main>
      <div className="form" role="alert">
        <h1>{t("errorTitle")}</h1>
        <p>{t("errorBody")}</p>
        <button type="button" onClick={reset}>
          {t("retry")}
        </button>
        <p className="form__aside">
          <Link href="/patients">{t("home")}</Link>
        </p>
      </div>
    </main>
  );
}
