"use client";

// The consent page of the OAuth authorization server (ADR 0024). An MCP
// host (Claude, ...) sent the person's browser here through
// /api/oauth/authorize; nothing is granted until the person, logged in,
// decides here what the assistant may do and which patients it sees,
// and approves. The decision answers with the address to send the
// browser back to the host, with a one-time code or with a refusal.
//
// The approval is a fetch followed by a navigation, not a form post:
// the CSP's ``form-action 'self'`` would refuse the redirect to the
// host, and the redirect target is the server's answer, never a value
// this page composes.

import { useTranslations } from "next-intl";
import { useRouter, useSearchParams } from "next/navigation";
import { type FormEvent, Suspense, useEffect, useMemo, useState } from "react";

import { PatientPicker } from "@/components/ai-assistants/PatientPicker";
import {
  DEFAULT_ON_SCOPES,
  ScopeSelector,
  useScopeSelection,
} from "@/components/ai-assistants/ScopeSelector";
import {
  ApiError,
  type OAuthConsentRequest,
  errorCode,
  oauthConsentApi,
  patientsApi,
} from "@/lib/api";

export default function ConnectAssistantPage() {
  return (
    <Suspense fallback={<Loading />}>
      <Consent />
    </Suspense>
  );
}

function Loading() {
  const t = useTranslations("common");
  return <p className="meta">{t("loading")}</p>;
}

type Load =
  | { state: "loading" }
  | { state: "gone" }
  | { state: "failed" }
  | { state: "ready"; request: OAuthConsentRequest };

function Consent() {
  const t = useTranslations("connectAssistant");
  const router = useRouter();
  const search = useSearchParams();
  const requestId = search.get("request") ?? "";
  const [load, setLoad] = useState<Load>({ state: "loading" });

  useEffect(() => {
    if (!requestId) {
      setLoad({ state: "gone" });
      return;
    }
    let cancelled = false;
    oauthConsentApi
      .get(requestId)
      .then((request) => !cancelled && setLoad({ state: "ready", request }))
      .catch((e) => {
        if (cancelled) return;
        if (e instanceof ApiError && e.status === 401) {
          const back = `/connect/assistant?request=${encodeURIComponent(requestId)}`;
          router.replace(`/login?next=${encodeURIComponent(back)}`);
          return;
        }
        setLoad({
          state: e instanceof ApiError && e.status === 404 ? "gone" : "failed",
        });
      });
    return () => {
      cancelled = true;
    };
  }, [requestId, router]);

  if (load.state === "loading") return <Loading />;
  if (load.state !== "ready") {
    return (
      <main className="form">
        <h1>{t("title")}</h1>
        <p className="error">{load.state === "gone" ? t("gone") : t("loadFailed")}</p>
      </main>
    );
  }
  return <ConsentForm requestId={requestId} request={load.request} />;
}

function ConsentForm({
  requestId,
  request,
}: {
  requestId: string;
  request: OAuthConsentRequest;
}) {
  const t = useTranslations("connectAssistant");
  const tShare = useTranslations("aiShare");
  const [label, setLabel] = useState(request.assistant?.label ?? request.client_name);
  const [patients, setPatients] = useState<{ id: string; display_name: string }[]>([]);
  const [picking, setPicking] = useState(false);
  const [acknowledged, setAcknowledged] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  // A reconnection starts from what this person already granted; a
  // first connection from what the host asked for, or the defaults.
  const initial = useMemo(() => {
    if (request.assistant) return new Set(request.assistant.permissions);
    if (request.requested_scopes.length > 0) return new Set(request.requested_scopes);
    return DEFAULT_ON_SCOPES;
  }, [request]);
  const scopes = useScopeSelection(initial);

  useEffect(() => {
    const ids = request.assistant?.patient_ids ?? [];
    let cancelled = false;
    Promise.all(
      ids.map((id) =>
        patientsApi
          .detail(id)
          .then((p) => ({ id, display_name: p.display_name }))
          .catch(() => null),
      ),
    ).then((rows) => {
      if (!cancelled) setPatients(rows.filter((r) => r !== null));
    });
    return () => {
      cancelled = true;
    };
  }, [request]);

  const excludeIds = useMemo(() => new Set(patients.map((p) => p.id)), [patients]);

  // The refusals the approve endpoint names (``ConsentRefusal`` in
  // backend/src/bvphoenix/services/oauth_server.py), each with its text.
  function refusalMessage(e: unknown): string {
    switch (errorCode(e)) {
      case "identifiable_data_not_acknowledged":
        return t("refusedAck");
      case "scope_not_grantable":
        return t("refusedScope");
      case "label_required":
        return t("refusedLabel");
      case "patient_not_shareable":
        return t("refusedPatient");
    }
    return e instanceof ApiError && e.status === 404 ? t("gone") : t("decideFailed");
  }

  async function decide(approve: boolean) {
    setBusy(true);
    setErr(null);
    try {
      const { redirect_to } = approve
        ? await oauthConsentApi.approve(requestId, {
            label: label.trim(),
            scopes: scopes.selected,
            patient_ids: patients.map((p) => p.id),
            acknowledges_identifiable_data: acknowledged,
          })
        : await oauthConsentApi.deny(requestId);
      window.location.assign(redirect_to);
    } catch (e) {
      setErr(refusalMessage(e));
      setBusy(false);
    }
  }

  function submit(e: FormEvent) {
    e.preventDefault();
    if (scopes.selected.length === 0) {
      setErr(tShare("atLeastOnePerm"));
      return;
    }
    void decide(true);
  }

  return (
    <main className="form" style={{ maxWidth: "var(--bv-form-max)" }}>
      <h1>{t("title")}</h1>
      <p>{t("intro", { client: request.client_name })}</p>
      <p className="meta">{t("returnsTo", { host: request.redirect_host })}</p>
      {request.assistant && <p className="meta">{t("reconnecting")}</p>}
      {err && (
        <p className="error" role="alert">
          {err}
        </p>
      )}

      <form onSubmit={submit}>
        <label>
          <span className="meta">{t("labelLabel")}</span>
          <input
            value={label}
            onChange={(e) => setLabel(e.target.value)}
            required
            maxLength={255}
            style={{ width: "100%" }}
          />
        </label>

        <ScopeSelector selection={scopes} />

        <fieldset style={{ marginTop: "var(--bv-s-3)", border: "none", padding: 0 }}>
          <legend className="meta">{t("patientsLegend")}</legend>
          <p className="meta" style={{ fontSize: "0.8rem", marginTop: 0 }}>
            {t("patientsHint")}
          </p>
          {patients.length === 0 && (
            <p className="meta" style={{ fontSize: "0.85rem" }}>
              {t("noPatients")}
            </p>
          )}
          <ul style={{ listStyle: "none", padding: 0, margin: 0 }}>
            {patients.map((p) => (
              <li
                key={p.id}
                style={{ display: "flex", alignItems: "center", gap: "var(--bv-s-2)" }}
              >
                <span style={{ flex: 1 }}>{p.display_name}</span>
                <button
                  type="button"
                  className="ghost"
                  onClick={() => setPatients((prev) => prev.filter((x) => x.id !== p.id))}
                  aria-label={t("removePatient", { name: p.display_name })}
                >
                  {t("remove")}
                </button>
              </li>
            ))}
          </ul>
          {picking ? (
            <PatientPicker
              excludeIds={excludeIds}
              onPick={async (id) => {
                setPicking(false);
                try {
                  const p = await patientsApi.detail(id);
                  setPatients((prev) => [...prev, { id, display_name: p.display_name }]);
                } catch {
                  setErr(t("patientLoadFailed"));
                }
              }}
              onCancel={() => setPicking(false)}
            />
          ) : (
            <button type="button" className="ghost" onClick={() => setPicking(true)}>
              + {t("addPatient")}
            </button>
          )}
        </fieldset>

        <label
          style={{
            display: "flex",
            alignItems: "flex-start",
            gap: "var(--bv-s-2)",
            marginTop: "var(--bv-s-3)",
            padding: "var(--bv-s-2)",
            border: "1px solid var(--bv-card-border)",
            borderRadius: "var(--bv-r-sm)",
          }}
        >
          <input
            type="checkbox"
            required
            checked={acknowledged}
            onChange={(e) => setAcknowledged(e.target.checked)}
          />
          <div>
            <strong>{tShare("identifiableAckLabel")}</strong>
            <div className="meta" style={{ fontSize: "0.8rem" }}>
              {tShare("identifiableAckHint")}
            </div>
          </div>
        </label>

        <div
          style={{
            marginTop: "var(--bv-s-3)",
            display: "flex",
            gap: "var(--bv-s-2)",
            justifyContent: "flex-end",
          }}
        >
          <button type="button" className="ghost" onClick={() => decide(false)} disabled={busy}>
            {t("deny")}
          </button>
          <button type="submit" disabled={busy || !acknowledged}>
            {busy ? t("working") : t("approve")}
          </button>
        </div>
      </form>
    </main>
  );
}
