"use client";

// /settings/wallet — credit wallet balance (F7.4).
// Read-only. Top-up is admin-only until the payment integration lands (F9).
// Auth gate is in ``settings/layout.tsx``; ``user`` is guaranteed set here.

import { useFormatter, useTranslations } from "next-intl";
import Link from "next/link";
import { useEffect, useState } from "react";

import { ApiError, type WalletBalanceOut, creditsApi } from "@/lib/api";

export default function WalletSettingsPage() {
  const t = useTranslations("walletSettings");
  const tC = useTranslations("common");
  const format = useFormatter();
  const [balance, setBalance] = useState<WalletBalanceOut | null>(null);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const out = await creditsApi.balance();
        if (!cancelled) setBalance(out);
      } catch (e) {
        if (!cancelled) setErr(e instanceof ApiError ? e.message : t("loadFailed"));
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [t]);

  return (
    <main>
      <h1>{t("title")}</h1>
      <p className="meta" style={{ marginBottom: "1rem" }}>
        {t("intro")}
      </p>

      {err && <p className="error">{err}</p>}
      {balance === null && !err && <p className="meta">{tC("loading")}</p>}

      {balance && (
        <section className="card">
          <h3>{t("balanceHeading")}</h3>
          <p style={{ fontSize: "var(--bv-t-2xl)", margin: "0.25rem 0" }}>
            {format.number(balance.balance_usd, { style: "currency", currency: "USD" })}
          </p>
          <p className="meta" style={{ margin: 0 }}>
            {t("cents", { cents: balance.balance_cents })}
          </p>
        </section>
      )}

      <section className="card" style={{ marginTop: "1rem" }}>
        <h3>{t("topUpHeading")}</h3>
        <p className="meta" style={{ margin: 0 }}>
          {t("topUpBody")}
        </p>
      </section>

      <section className="card" style={{ marginTop: "1rem" }}>
        <h3>{t("sponsorshipsHeading")}</h3>
        <p className="meta" style={{ margin: "0 0 0.5rem" }}>
          {t("sponsorshipsBody")}
        </p>
        <Link className="button" href="/settings/wallet/sponsorships">
          {t("sponsorshipsLink")}
        </Link>
      </section>

      <p className="meta" style={{ marginTop: "1.5rem" }}>
        {t.rich("seeAlso", {
          models: (chunks) => <Link href="/settings/ai-models">{chunks}</Link>,
          keys: (chunks) => <Link href="/settings/api-keys">{chunks}</Link>,
        })}
      </p>
    </main>
  );
}
