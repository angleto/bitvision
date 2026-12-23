"use client";

import { useTranslations } from "next-intl";
import Link from "next/link";
import { type FormEvent, useCallback, useEffect, useMemo, useState } from "react";

import { useModal } from "@/components/ModalHost";
import { PatientPicker } from "@/components/ai-assistants/PatientPicker";
import { ScopeSelector, useScopeSelection } from "@/components/ai-assistants/ScopeSelector";
import {
  type AiAssistant,
  type AiAssistantCreateInput,
  type AiAssistantCreated,
  ApiError,
  type AssistantSharedPatient,
  type ConnectorInfo,
  type ScopeCatalogEntry,
  aiAssistantsApi,
} from "@/lib/api";
import { DEFAULT_ON_SCOPES } from "@/lib/assistantScopes";

export default function AiAssistantsPage() {
  const t = useTranslations("aiShare");
  const tC = useTranslations("common");
  const modal = useModal();
  const [assistants, setAssistants] = useState<AiAssistant[] | null>(null);
  const [connectorInfo, setConnectorInfo] = useState<ConnectorInfo | null>(null);
  const [copied, setCopied] = useState(false);
  const [revealedSecret, setRevealedSecret] = useState<AiAssistantCreated | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const [editing, setEditing] = useState<AiAssistant | null>(null);

  const reload = useCallback(async () => {
    try {
      setAssistants(await aiAssistantsApi.list());
    } catch (e) {
      setErr(e instanceof ApiError ? e.message : t("loadFailed"));
    }
  }, [t]);

  useEffect(() => {
    reload();
    aiAssistantsApi
      .connectorInfo()
      .then(setConnectorInfo)
      .catch(() => {
        // Non-fatal: the page works without the URL hint.
      });
  }, [reload]);

  const copyMcpUrl = useCallback(async () => {
    if (!connectorInfo) return;
    try {
      await navigator.clipboard.writeText(connectorInfo.mcp_url);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      // ignore — older browsers
    }
  }, [connectorInfo]);

  const handleDelete = useCallback(
    async (a: AiAssistant) => {
      const ok = await modal.confirm({
        message: t("deleteConfirm", { label: a.label }),
        destructive: true,
        confirmLabel: t("deleteAssistant"),
      });
      if (!ok) return;
      try {
        await aiAssistantsApi.remove(a.id);
        await reload();
      } catch (e) {
        setErr(e instanceof ApiError ? e.message : t("actionFailed"));
      }
    },
    [modal, reload, t],
  );

  const handleSetActive = useCallback(
    async (a: AiAssistant, next: boolean) => {
      // Deactivating is the OAuth-bound equivalent of revoke: any
      // future JWT for this email is rejected at the backend gate
      // until the toggle flips back on.
      if (!next) {
        const ok = await modal.confirm({
          message: t("revokeConfirm", { label: a.label }),
          destructive: true,
          confirmLabel: t("revoke"),
        });
        if (!ok) return;
      }
      try {
        await aiAssistantsApi.setActive(a.id, next);
        await reload();
      } catch (e) {
        setErr(e instanceof ApiError ? e.message : t("actionFailed"));
      }
    },
    [modal, reload, t],
  );

  const handleConfirmIdentifiable = useCallback(
    async (a: AiAssistant) => {
      try {
        await aiAssistantsApi.confirmIdentifiableData(a.id);
        await reload();
      } catch (e) {
        setErr(e instanceof ApiError ? e.message : t("actionFailed"));
      }
    },
    [reload, t],
  );

  const handleEdit = useCallback((a: AiAssistant) => {
    setEditing(a);
    setCreating(false);
  }, []);

  const handleRotate = useCallback(
    async (a: AiAssistant) => {
      const ok = await modal.confirm({
        message: t("rotateConfirm", { label: a.label }),
        destructive: true,
        confirmLabel: t("rotateSecret"),
      });
      if (!ok) return;
      try {
        const created = await aiAssistantsApi.rotate(a.id);
        setRevealedSecret(created);
        await reload();
      } catch (e) {
        setErr(e instanceof ApiError ? e.message : t("actionFailed"));
      }
    },
    [modal, reload, t],
  );

  return (
    <main>
      <h1>{t("pageTitle")}</h1>
      <p className="meta" style={{ maxWidth: 720 }}>
        {t("intro")}
      </p>

      {err && <p className="error">{err}</p>}

      {connectorInfo && (
        <div
          className="card"
          style={{
            marginBottom: "1rem",
            padding: "0.75rem 1rem",
            background: "rgba(37,99,235,0.05)",
            borderColor: "var(--bv-accent, #2563eb)",
          }}
        >
          <h3 style={{ marginTop: 0, marginBottom: "0.4rem", fontSize: "var(--bv-t-md)" }}>
            {t("connectorTitle")}
          </h3>
          <div
            style={{
              display: "flex",
              alignItems: "center",
              gap: "0.4rem",
              flexWrap: "wrap",
              marginBottom: "0.4rem",
            }}
          >
            <code
              style={{
                background: "var(--bv-card-bg, #fff)",
                padding: "0.25rem 0.5rem",
                borderRadius: 4,
                fontSize: "var(--bv-t-sm)",
                wordBreak: "break-all",
              }}
            >
              {connectorInfo.mcp_url}
            </code>
            <button type="button" className="ghost" onClick={copyMcpUrl}>
              {copied ? t("copied") : t("copy")}
            </button>
          </div>
          <ol
            className="meta"
            style={{ margin: 0, paddingLeft: "var(--bv-s-6)", fontSize: "var(--bv-t-xs)" }}
          >
            <li>{t("connectorStepAdd")}</li>
            <li>{t("connectorStepUrl")}</li>
            <li>{t("connectorStepApprove")}</li>
          </ol>
          <p className="meta" style={{ margin: "var(--bv-s-2) 0 0", fontSize: "var(--bv-t-xs)" }}>
            {t("connectorStepNoOAuth")}
          </p>
        </div>
      )}

      <div style={{ margin: "1rem 0" }}>
        {!creating && (
          <button type="button" onClick={() => setCreating(true)}>
            + {t("newAssistant")}
          </button>
        )}
      </div>

      {revealedSecret && connectorInfo && (
        <CredentialsRevealCard
          assistant={revealedSecret}
          mcpUrl={connectorInfo.mcp_url}
          onClose={() => setRevealedSecret(null)}
        />
      )}

      {creating && (
        <CreateAssistantForm
          onCancel={() => setCreating(false)}
          onCreated={async (created) => {
            setCreating(false);
            setRevealedSecret(created);
            await reload();
          }}
        />
      )}

      {editing && (
        <EditAssistantForm
          assistant={editing}
          onCancel={() => setEditing(null)}
          onSaved={async () => {
            setEditing(null);
            await reload();
          }}
        />
      )}

      {assistants === null && !err && <p className="meta">{tC("loading")}</p>}
      {assistants !== null && assistants.length === 0 && !creating && (
        <p className="meta">{t("noAssistants")}</p>
      )}

      {assistants?.map((a) => (
        <AssistantCard
          key={a.id}
          assistant={a}
          onEdit={() => handleEdit(a)}
          onRotate={() => handleRotate(a)}
          onSetActive={(next) => handleSetActive(a, next)}
          onDelete={() => handleDelete(a)}
          onConfirmIdentifiable={() => handleConfirmIdentifiable(a)}
          onPatientsChanged={reload}
        />
      ))}
    </main>
  );
}

function CreateAssistantForm({
  onCancel,
  onCreated,
}: {
  onCancel: () => void;
  onCreated: (a: AiAssistantCreated) => void;
}) {
  const t = useTranslations("aiShare");
  const [label, setLabel] = useState("");
  const [provider, setProvider] = useState("");
  const [modelId, setModelId] = useState("");
  const [notes, setNotes] = useState("");
  const scopes = useScopeSelection(DEFAULT_ON_SCOPES);
  const [acknowledged, setAcknowledged] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setErr(null);
    try {
      const selected = scopes.selected;
      if (selected.length === 0) throw new Error(t("atLeastOnePerm"));
      const payload: AiAssistantCreateInput = {
        label,
        provider: provider.trim() || null,
        model_id: modelId.trim() || null,
        notes: notes.trim() || null,
        permissions: selected,
        acknowledges_identifiable_data: true,
      };
      const created = await aiAssistantsApi.create(payload);
      onCreated(created);
    } catch (e) {
      setErr(
        e instanceof ApiError ? e.message : e instanceof Error ? e.message : t("createFailed"),
      );
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className="card" onSubmit={submit} style={{ marginBottom: "1rem" }}>
      <h2 style={{ marginTop: 0 }}>{t("createTitle")}</h2>
      {err && <p className="error">{err}</p>}
      <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "0.5rem" }}>
        <label style={{ gridColumn: "1 / -1" }}>
          <span className="meta">{t("labelLabel")}</span>
          <input
            value={label}
            onChange={(e) => setLabel(e.target.value)}
            required
            style={{ width: "100%" }}
          />
        </label>
        <label>
          <span className="meta">{t("providerLabel")}</span>
          <input
            value={provider}
            onChange={(e) => setProvider(e.target.value)}
            placeholder={t("providerPlaceholder")}
            style={{ width: "100%" }}
          />
        </label>
        <label>
          <span className="meta">{t("modelIdLabel")}</span>
          <input
            value={modelId}
            onChange={(e) => setModelId(e.target.value)}
            placeholder={t("modelIdPlaceholder")}
            style={{ width: "100%" }}
          />
        </label>
        <label style={{ gridColumn: "1 / -1" }}>
          <span className="meta">{t("notesLabel")}</span>
          <textarea
            value={notes}
            onChange={(e) => setNotes(e.target.value)}
            rows={2}
            style={{ width: "100%" }}
          />
        </label>
      </div>

      <ScopeSelector selection={scopes} />

      <label
        style={{
          display: "flex",
          alignItems: "flex-start",
          gap: "0.4rem",
          marginTop: "0.75rem",
          padding: "0.5rem",
          border: "1px solid var(--bv-card-border, #e5e7eb)",
          borderRadius: 4,
        }}
      >
        <input
          type="checkbox"
          required
          checked={acknowledged}
          onChange={(e) => setAcknowledged(e.target.checked)}
        />
        <div>
          <strong>{t("identifiableAckLabel")}</strong>
          <div className="meta" style={{ fontSize: "var(--bv-t-xs)" }}>
            {t("identifiableAckHint")}
          </div>
        </div>
      </label>

      <div
        style={{ marginTop: "0.75rem", display: "flex", gap: "0.5rem", justifyContent: "flex-end" }}
      >
        <button type="button" className="ghost" onClick={onCancel} disabled={busy}>
          {t("cancel")}
        </button>
        <button type="submit" disabled={busy || !acknowledged}>
          {busy ? t("creating") : t("create")}
        </button>
      </div>
    </form>
  );
}

function EditAssistantForm({
  assistant,
  onCancel,
  onSaved,
}: {
  assistant: AiAssistant;
  onCancel: () => void;
  onSaved: () => void;
}) {
  const t = useTranslations("aiShare");
  const [label, setLabel] = useState(assistant.label);
  const [provider, setProvider] = useState(assistant.provider ?? "");
  const [modelId, setModelId] = useState(assistant.model_id ?? "");
  const [notes, setNotes] = useState(assistant.notes ?? "");
  const granted = useMemo(() => new Set(assistant.permissions), [assistant.permissions]);
  const scopes = useScopeSelection(granted);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setErr(null);
    try {
      const selected = scopes.selected;
      if (selected.length === 0) throw new Error(t("atLeastOnePerm"));
      await aiAssistantsApi.update(assistant.id, {
        label,
        provider: provider.trim() || null,
        model_id: modelId.trim() || null,
        notes: notes.trim() || null,
        permissions: selected,
      });
      onSaved();
    } catch (e) {
      setErr(e instanceof ApiError ? e.message : e instanceof Error ? e.message : t("saveFailed"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className="card" onSubmit={submit} style={{ marginBottom: "1rem" }}>
      <h2 style={{ marginTop: 0 }}>{t("editTitle", { label: assistant.label })}</h2>
      {err && <p className="error">{err}</p>}
      <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "0.5rem" }}>
        <label style={{ gridColumn: "1 / -1" }}>
          <span className="meta">{t("labelLabel")}</span>
          <input
            value={label}
            onChange={(e) => setLabel(e.target.value)}
            required
            minLength={1}
            maxLength={255}
            style={{ width: "100%" }}
          />
        </label>
        <label>
          <span className="meta">{t("providerLabel")}</span>
          <input
            value={provider}
            onChange={(e) => setProvider(e.target.value)}
            placeholder={t("providerPlaceholder")}
            maxLength={64}
            style={{ width: "100%" }}
          />
        </label>
        <label>
          <span className="meta">{t("modelIdLabel")}</span>
          <input
            value={modelId}
            onChange={(e) => setModelId(e.target.value)}
            placeholder={t("modelIdPlaceholder")}
            maxLength={128}
            style={{ width: "100%" }}
          />
        </label>
        <label style={{ gridColumn: "1 / -1" }}>
          <span className="meta">{t("notesLabel")}</span>
          <textarea
            value={notes}
            onChange={(e) => setNotes(e.target.value)}
            rows={2}
            style={{ width: "100%" }}
          />
        </label>
      </div>

      <ScopeSelector selection={scopes} />

      <div
        style={{ marginTop: "0.75rem", display: "flex", gap: "0.5rem", justifyContent: "flex-end" }}
      >
        <button type="button" className="ghost" onClick={onCancel} disabled={busy}>
          {t("cancel")}
        </button>
        <button type="submit" disabled={busy}>
          {busy ? t("saving") : t("saveChanges")}
        </button>
      </div>
    </form>
  );
}

function AssistantCard({
  assistant,
  onEdit,
  onRotate,
  onSetActive,
  onDelete,
  onConfirmIdentifiable,
  onPatientsChanged,
}: {
  assistant: AiAssistant;
  onEdit: () => void;
  onRotate: () => void;
  onSetActive: (next: boolean) => void;
  onDelete: () => void;
  onConfirmIdentifiable: () => void;
  onPatientsChanged: () => Promise<void> | void;
}) {
  const t = useTranslations("aiShare");
  const [open, setOpen] = useState(false);
  const status = assistant.is_active
    ? { label: t("statusActive"), color: "#16a34a" }
    : { label: t("statusRevoked"), color: "#b42318" };

  return (
    <div className="card" style={{ marginBottom: "0.75rem" }}>
      <div
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: "0.5rem",
        }}
      >
        <div style={{ minWidth: 0, flex: 1 }}>
          <div style={{ display: "flex", alignItems: "center", gap: "0.5rem", flexWrap: "wrap" }}>
            <strong>{assistant.label}</strong>
            {assistant.provider && <span className="badge">{assistant.provider}</span>}
            {assistant.model_id && (
              <span className="badge" style={{ fontFamily: "monospace" }}>
                {assistant.model_id}
              </span>
            )}
            <span className="badge" style={{ background: status.color, color: "#fff" }}>
              {status.label}
            </span>
          </div>
          <div className="meta" style={{ fontSize: "var(--bv-t-xs)", marginTop: "0.2rem" }}>
            <code style={{ fontSize: "var(--bv-t-xs)" }}>{assistant.client_id}</code>
            {assistant.client_secret_prefix && (
              <>
                {" · "}
                <span title={t("secretPrefixHint")}>
                  {t("secretLabel")}{" "}
                  <code style={{ fontSize: "var(--bv-t-xs)" }}>
                    {assistant.client_secret_prefix}…
                  </code>
                </span>
              </>
            )}
            {" · "}
            {t("patientsCount", { n: assistant.patient_count })}
          </div>
        </div>
        <div style={{ display: "flex", gap: "0.35rem", flexShrink: 0 }}>
          <button type="button" className="ghost" onClick={() => setOpen((v) => !v)}>
            {open ? "▾" : "▸"} {t("patientsToggle")}
          </button>
          <button type="button" className="ghost" onClick={onEdit}>
            {t("editAssistant")}
          </button>
          <button type="button" className="ghost" onClick={onRotate}>
            {t("rotateSecret")}
          </button>
          <button
            type="button"
            className="ghost"
            onClick={() => onSetActive(!assistant.is_active)}
            style={{
              color: assistant.is_active
                ? "var(--bv-danger, #b42318)"
                : "var(--bv-accent, #2563eb)",
            }}
          >
            {assistant.is_active ? t("revoke") : t("reactivate")}
          </button>
          <button
            type="button"
            className="ghost"
            onClick={onDelete}
            style={{ color: "var(--bv-danger, #b42318)" }}
          >
            {t("deleteAssistant")}
          </button>
        </div>
      </div>

      {assistant.identifiable_data_acknowledged_at === null && (
        <div
          role="alert"
          style={{
            marginTop: "0.6rem",
            padding: "0.6rem",
            border: "1px solid var(--bv-warning-border, #f5c26b)",
            background: "var(--bv-warning-bg, #fff8eb)",
            borderRadius: 4,
          }}
        >
          <strong>{t("unconfirmedTitle")}</strong>
          <div className="meta" style={{ fontSize: "var(--bv-t-xs)", margin: "0.3rem 0 0.5rem" }}>
            {t("unconfirmedBody")}
          </div>
          <button type="button" onClick={onConfirmIdentifiable}>
            {t("confirmIdentifiable")}
          </button>
        </div>
      )}

      {open && (
        <PatientShareList
          assistantId={assistant.id}
          assistantLabel={assistant.label}
          onChanged={onPatientsChanged}
        />
      )}
    </div>
  );
}

function CredentialsRevealCard({
  assistant,
  mcpUrl,
  onClose,
}: {
  assistant: AiAssistantCreated;
  mcpUrl: string;
  onClose: () => void;
}) {
  const t = useTranslations("aiShare");
  const [copied, setCopied] = useState<"" | "url" | "id" | "secret">("");

  const copy = useCallback(async (value: string, key: "url" | "id" | "secret") => {
    try {
      await navigator.clipboard.writeText(value);
      setCopied(key);
      setTimeout(() => setCopied(""), 2000);
    } catch {
      // ignore
    }
  }, []);

  return (
    <div
      className="card"
      style={{
        marginBottom: "1rem",
        padding: "1rem",
        background: "rgba(22,163,74,0.06)",
        borderColor: "var(--color-success, #16a34a)",
      }}
    >
      <h2 style={{ marginTop: 0 }}>{t("revealTitle")}</h2>
      <p style={{ marginTop: 0 }}>
        <strong>{t("revealWarningTitle")}</strong> {t("revealWarningBody")}
      </p>
      <div
        style={{
          display: "grid",
          gridTemplateColumns: "auto 1fr auto",
          gap: "0.4rem 0.6rem",
          alignItems: "center",
        }}
      >
        <span className="meta">{t("revealUrl")}</span>
        <code
          style={{
            background: "var(--bv-card-bg, #fff)",
            padding: "0.25rem 0.5rem",
            borderRadius: 4,
            wordBreak: "break-all",
          }}
        >
          {mcpUrl}
        </code>
        <button type="button" className="ghost" onClick={() => copy(mcpUrl, "url")}>
          {copied === "url" ? t("copied") : t("copy")}
        </button>

        <span className="meta">{t("revealClientId")}</span>
        <code
          style={{
            background: "var(--bv-card-bg, #fff)",
            padding: "0.25rem 0.5rem",
            borderRadius: 4,
            wordBreak: "break-all",
          }}
        >
          {assistant.client_id}
        </code>
        <button type="button" className="ghost" onClick={() => copy(assistant.client_id, "id")}>
          {copied === "id" ? t("copied") : t("copy")}
        </button>

        <span className="meta">{t("revealClientSecret")}</span>
        <code
          style={{
            background: "var(--bv-card-bg, #fff)",
            padding: "0.25rem 0.5rem",
            borderRadius: 4,
            wordBreak: "break-all",
          }}
        >
          {assistant.client_secret}
        </code>
        <button
          type="button"
          className="ghost"
          onClick={() => copy(assistant.client_secret, "secret")}
        >
          {copied === "secret" ? t("copied") : t("copy")}
        </button>
      </div>

      <p className="meta" style={{ marginTop: "0.75rem", fontSize: "var(--bv-t-xs)" }}>
        {t("revealHowTo")}
      </p>

      <div style={{ marginTop: "0.75rem", display: "flex", justifyContent: "flex-end" }}>
        <button type="button" onClick={onClose}>
          {t("revealAcknowledge")}
        </button>
      </div>
    </div>
  );
}

function PatientShareList({
  assistantId,
  assistantLabel,
  onChanged,
}: {
  assistantId: string;
  assistantLabel: string;
  onChanged: () => Promise<void> | void;
}) {
  const t = useTranslations("aiShare");
  const tC = useTranslations("common");
  const modal = useModal();
  const [patients, setPatients] = useState<AssistantSharedPatient[] | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);

  const reload = useCallback(async () => {
    try {
      setPatients(await aiAssistantsApi.listPatients(assistantId));
    } catch (e) {
      setErr(e instanceof ApiError ? e.message : t("loadFailed"));
    }
  }, [assistantId, t]);

  useEffect(() => {
    reload();
  }, [reload]);

  const remove = useCallback(
    async (p: AssistantSharedPatient) => {
      const ok = await modal.confirm({
        message: t("removePatientConfirm", { name: p.display_name }),
        destructive: true,
        confirmLabel: t("removePatient"),
      });
      if (!ok) return;
      try {
        await aiAssistantsApi.unsharePatient(assistantId, p.patient_id);
        await reload();
        await onChanged();
      } catch (e) {
        setErr(e instanceof ApiError ? e.message : t("actionFailed"));
      }
    },
    [assistantId, modal, onChanged, reload, t],
  );

  return (
    <div
      style={{
        marginTop: "0.75rem",
        borderTop: "1px solid var(--bv-card-border, #e5e7eb)",
        paddingTop: "0.75rem",
      }}
    >
      <h3 style={{ marginTop: 0, fontSize: "var(--bv-t-sm)" }}>
        {t("patientsTitle", { label: assistantLabel })}
      </h3>
      {err && <p className="error">{err}</p>}
      {patients === null && <p className="meta">{tC("loading")}</p>}
      {patients !== null && patients.length === 0 && (
        <p className="meta" style={{ fontSize: "var(--bv-t-xs)" }}>
          {t("patientsEmpty")}
        </p>
      )}
      {patients?.map((p) => (
        <div
          key={p.patient_id}
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            padding: "0.3rem 0",
            borderBottom: "1px solid var(--bv-card-border, #f0f1f4)",
          }}
        >
          <Link href={`/patients/${p.patient_id}`}>{p.display_name}</Link>
          <button
            type="button"
            className="ghost"
            aria-label={t("removePatient", { name: p.display_name })}
            onClick={() => remove(p)}
            style={{ color: "var(--bv-danger, #b42318)", fontSize: "var(--bv-t-xs)" }}
          >
            ×
          </button>
        </div>
      ))}
      {!adding && (
        <button
          type="button"
          className="ghost"
          onClick={() => setAdding(true)}
          style={{ marginTop: "0.5rem", fontSize: "var(--bv-t-xs)" }}
        >
          + {t("addPatient")}
        </button>
      )}
      {adding && (
        <PatientPicker
          excludeIds={new Set((patients ?? []).map((p) => p.patient_id))}
          onPick={async (patientId) => {
            try {
              await aiAssistantsApi.sharePatient(assistantId, patientId);
              setAdding(false);
              await reload();
              await onChanged();
            } catch (e) {
              setErr(e instanceof ApiError ? e.message : t("actionFailed"));
            }
          }}
          onCancel={() => setAdding(false)}
        />
      )}
    </div>
  );
}
