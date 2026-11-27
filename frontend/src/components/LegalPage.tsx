"use client";

// The terms of service or the privacy policy, as the backend serves them
// (``backend/src/bvphoenix/legal``). The backend holds the texts because
// it records which version somebody accepted; this page only shows it,
// in the reader's language, with its version and, while it has not been
// reviewed, a notice that it is a draft and binds nobody.

import { useLocale, useTranslations } from "next-intl";
import { useEffect, useState } from "react";
import ReactMarkdown from "react-markdown";

import { type LegalDocument, legalApi } from "@/lib/api";

export function LegalPage({ kind }: { kind: LegalDocument["kind"] }) {
  const t = useTranslations("legal");
  const locale = useLocale();
  const [doc, setDoc] = useState<LegalDocument | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    legalApi
      .document(kind, locale)
      .then(setDoc)
      .catch(() => setFailed(true));
  }, [kind, locale]);

  if (failed) {
    return (
      <main className="form">
        <p className="error">{t("loadError")}</p>
      </main>
    );
  }
  if (!doc) {
    return (
      <main className="form">
        <p className="meta">{t("loading")}</p>
      </main>
    );
  }
  return (
    <main style={{ maxWidth: 760, margin: "0 auto", padding: "1.5rem 1rem" }}>
      {doc.status === "draft" && (
        <output
          style={{
            display: "block",
            padding: "0.75rem 0.9rem",
            borderRadius: "var(--bv-r-sm)",
            background: "var(--bv-warn-soft, #fff7e6)",
            marginBottom: "1rem",
          }}
        >
          {t("draftNotice")}
        </output>
      )}
      <p className="meta">{t("version", { version: doc.version })}</p>
      <article>
        <ReactMarkdown>{doc.body_md}</ReactMarkdown>
      </article>
    </main>
  );
}
