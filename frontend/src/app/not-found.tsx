import { useTranslations } from "next-intl";
import Link from "next/link";

/** An old or mistyped address: say what happened, and give the way back. */
export default function NotFound() {
  const t = useTranslations("lostPage");
  return (
    <main>
      <div className="form">
        <h1>{t("notFoundTitle")}</h1>
        <p>{t("notFoundBody")}</p>
        <Link href="/patients" className="button-link">
          {t("home")}
        </Link>
      </div>
    </main>
  );
}
