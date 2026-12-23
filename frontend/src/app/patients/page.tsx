"use client";

import { useFormatter, useTranslations } from "next-intl";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useCallback, useEffect, useState } from "react";

import HeaderMenu from "@/components/HeaderMenu";
import { useModal } from "@/components/ModalHost";
import SendIcon from "@/components/icons/SendIcon";
import { ApiError, type Paginated, type Patient, type PatientScope, patientsApi } from "@/lib/api";
import { useAuth } from "@/lib/auth-context";
import { initials } from "@/lib/initials";

// Map each scope to the i18n keys for its label + tooltip. Resolved
// once at render time via ``useTranslations("patientsList")`` so the
// scope tab bar follows the active locale.
const SCOPES: ReadonlyArray<
  readonly [PatientScope, "Personal" | "Mine" | "Shared" | "Public" | "All"]
> = [
  ["personal", "Personal"],
  ["mine", "Mine"],
  ["shared", "Shared"],
  ["public", "Public"],
  ["all", "All"],
];

const DEFAULT_SCOPE: PatientScope = "personal";

function isPatientScope(value: string | null): value is PatientScope {
  return (
    value === "personal" ||
    value === "mine" ||
    value === "shared" ||
    value === "public" ||
    value === "all"
  );
}

export default function PatientsPage() {
  const tPatients = useTranslations("patientsList");
  return (
    <Suspense
      fallback={
        <main>
          <p className="meta">{tPatients("loading")}</p>
        </main>
      }
    >
      <PatientsList />
    </Suspense>
  );
}

function PatientsList() {
  const params = useSearchParams();
  const router = useRouter();
  const tPatients = useTranslations("patientsList");
  const q = params.get("q") ?? "";
  const tag = params.get("tag") ?? "";
  const rawScope = params.get("scope");
  const scope: PatientScope = isPatientScope(rawScope) ? rawScope : DEFAULT_SCOPE;
  const { user } = useAuth();
  const modal = useModal();
  const [data, setData] = useState<Paginated<Patient> | null>(null);
  const [err, setErr] = useState<string | null>(null);

  const reload = useCallback(async () => {
    try {
      const resp = await patientsApi.list({
        q: q || undefined,
        scope,
        tag: tag || undefined,
      });
      setData(resp);
    } catch (e) {
      setErr(e instanceof ApiError ? e.message : tPatients("loadFailed"));
    }
  }, [q, scope, tag, tPatients]);

  useEffect(() => {
    let cancelled = false;
    setData(null);
    setErr(null);
    const run = async () => {
      try {
        const resp = await patientsApi.list({
          q: q || undefined,
          scope,
          tag: tag || undefined,
        });
        if (!cancelled) setData(resp);
      } catch (e) {
        if (!cancelled) setErr(e instanceof ApiError ? e.message : tPatients("loadFailed"));
      }
    };
    run();
    return () => {
      cancelled = true;
    };
  }, [q, scope, tag, tPatients]);

  const clearTag = useCallback(() => {
    const params = new URLSearchParams();
    if (q) params.set("q", q);
    if (scope !== DEFAULT_SCOPE) params.set("scope", scope);
    const qs = params.toString();
    router.replace(qs ? `/patients?${qs}` : "/patients");
  }, [router, q, scope]);

  const handleDelete = useCallback(
    async (patient: Patient) => {
      const ok = await modal.confirm({
        title: tPatients("deleteTitle"),
        message: tPatients("deleteMessage", { name: patient.display_name }),
        confirmLabel: tPatients("deleteConfirm"),
        destructive: true,
      });
      if (!ok) return;
      try {
        await patientsApi.remove(patient.id);
        await reload();
      } catch (e) {
        setErr(e instanceof ApiError ? e.message : tPatients("deleteFailed"));
      }
    },
    [modal, reload, tPatients],
  );

  const setScope = useCallback(
    (next: PatientScope) => {
      const params = new URLSearchParams();
      if (q) params.set("q", q);
      // Default scope stays out of the URL so /patients without query
      // string keeps a clean canonical form.
      if (next !== DEFAULT_SCOPE) params.set("scope", next);
      if (tag) params.set("tag", tag);
      const qs = params.toString();
      router.replace(qs ? `/patients?${qs}` : "/patients");
    },
    [router, q, tag],
  );

  return (
    <main>
      <header className="page-head">
        <h1>{q ? tPatients("titleSearch", { q }) : tPatients("title")}</h1>
        <Link href="/patients/new" className="button-link">
          {tPatients("newPatient")}
        </Link>
      </header>

      <ScopeBar scope={scope} showAll={scope === "all" || !!user?.is_admin} onChange={setScope} />

      {tag && (
        <p>
          <button type="button" className="ghost" onClick={clearTag}>
            {tPatients("tagFilter", { tag })}
            <span aria-hidden>×</span>
            <span className="visually-hidden">{tPatients("tagFilterRemove")}</span>
          </button>
        </p>
      )}

      {err && (
        <p className="error" role="alert">
          {err}
        </p>
      )}
      {!data && !err && <p className="meta">{tPatients("loading")}</p>}

      {data?.items.length === 0 && (
        <section className="empty-state">
          {scope === DEFAULT_SCOPE && !q && !tag ? (
            <>
              <h2>{tPatients("emptyTitle")}</h2>
              <p>{tPatients("emptyBody")}</p>
              <div className="empty-state__actions">
                <Link href="/patients/new" className="button-link">
                  {tPatients("newPatient")}
                </Link>
                <button type="button" className="ghost" onClick={() => setScope("public")}>
                  {tPatients("browsePublic")}
                </button>
              </div>
            </>
          ) : (
            <>
              <h2>{tPatients("noMatchTitle")}</h2>
              <Link href="/patients">{tPatients("resetFilters")}</Link>
            </>
          )}
        </section>
      )}

      {data?.items.map((p) => {
        // Erasing a whole record belongs to whoever holds it.
        const canDelete = !!user && (user.is_admin || p.origin === "mine");
        return (
          <PatientCard
            key={p.id}
            patient={p}
            // Show the origin badge only when the current view mixes
            // multiple origins; otherwise the badge is just noise.
            showOrigin={scope === "personal" || scope === "all"}
            onDelete={canDelete ? () => handleDelete(p) : undefined}
          />
        );
      })}

      {data && data.total > data.items.length ? (
        <p className="meta">
          {tPatients("showing", { shown: data.items.length, total: data.total })}
        </p>
      ) : null}
    </main>
  );
}

function ScopeBar({
  scope,
  showAll,
  onChange,
}: {
  scope: PatientScope;
  /** For whoever runs the service: to anyone else it repeats the first tab
   *  with the public examples mixed in. */
  showAll: boolean;
  onChange: (next: PatientScope) => void;
}) {
  const tPatients = useTranslations("patientsList");
  return (
    <fieldset className="segmented">
      <legend className="visually-hidden">{tPatients("scopeGroup")}</legend>
      {SCOPES.filter(([value]) => value !== "all" || showAll).map(([value, suffix]) => (
        <button
          key={value}
          type="button"
          aria-pressed={value === scope}
          title={tPatients(`scope${suffix}Title`)}
          onClick={() => onChange(value)}
        >
          {tPatients(`scope${suffix}Label`)}
        </button>
      ))}
    </fieldset>
  );
}

const ORIGIN = {
  mine: { key: "originMine", className: "badge" },
  shared: { key: "originShared", className: "badge badge--llm" },
  public: { key: "originPublic", className: "badge badge--public" },
} as const;

function PatientCard({
  patient,
  showOrigin,
  onDelete,
}: {
  patient: Patient;
  showOrigin: boolean;
  onDelete?: () => void;
}) {
  const tPatients = useTranslations("patientsList");
  const format = useFormatter();
  const origin = showOrigin && patient.origin ? ORIGIN[patient.origin] : null;
  // A birth date is a calendar day: read and shown in UTC, or a reader west
  // of Greenwich sees the day before.
  const birth = patient.birth_date
    ? tPatients("bornOn", {
        date: format.dateTime(new Date(`${patient.birth_date}T00:00:00Z`), {
          day: "numeric",
          month: "long",
          year: "numeric",
          timeZone: "UTC",
        }),
      })
    : tPatients("birthDateUnknown");
  return (
    <div className="card patient-row">
      <Link href={`/patients/${patient.id}`} className="patient-row__link">
        <span aria-hidden className="avatar">
          {initials(patient.display_name)}
        </span>
        <span>
          <h2>
            {patient.display_name}
            {origin && (
              <span className="badges">
                <span className={origin.className}>{tPatients(origin.key)}</span>
              </span>
            )}
          </h2>
          <span className="meta">
            {birth}
            {patient.tax_id ? ` · ${tPatients("taxId", { id: patient.tax_id })}` : ""}
          </span>
        </span>
      </Link>
      {patient.origin === "mine" && (
        <Link
          href={`/patients/${patient.id}?dialog=share`}
          className="button-link button-link--soft"
        >
          <SendIcon size={15} />
          {tPatients("shareButtonLabel")}
          <span className="visually-hidden"> {patient.display_name}</span>
        </Link>
      )}
      {onDelete && (
        <HeaderMenu
          title={tPatients("moreFor", { name: patient.display_name })}
          label={
            <>
              {tPatients("more")}
              <span className="visually-hidden"> {patient.display_name}</span>
            </>
          }
        >
          <button type="button" className="danger-text" onClick={onDelete}>
            {tPatients("deleteRecord")}
          </button>
        </HeaderMenu>
      )}
    </div>
  );
}
