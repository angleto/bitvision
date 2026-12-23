"use client";

import { useMessages, useTranslations } from "next-intl";

import { setApiErrorText } from "@/lib/api";
import { apiErrorSentence } from "@/lib/apiErrorSentence";

/**
 * Hands the catalogue to the API client, so a refusal reads in the language
 * of the page wherever it is shown. Set while rendering, not in an effect:
 * the first requests leave from the effects of components further down.
 */
export default function ApiErrorLanguage() {
  const t = useTranslations("apiError");
  const messages = useMessages() as { apiError?: { code?: object; status?: object } };
  const codes = messages.apiError?.code ?? {};
  const statuses = messages.apiError?.status ?? {};
  if (typeof window !== "undefined") {
    setApiErrorText((status, code, detail) =>
      apiErrorSentence({ status, code, detail, codes, statuses }, (key, values) =>
        t(key as never, values as never),
      ),
    );
  }
  return null;
}
