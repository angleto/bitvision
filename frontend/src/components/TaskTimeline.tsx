"use client";

// TaskTimeline — operational checklist view for a patient. Sibling of
// CareTimeline at the routing level (events vs tasks), shares the
// same TimelineRail rendering primitive so the visual language stays
// uniform across the three views (clinical / tasks / merged).
//
// State managed here:
//   - tasks JSON (from /api/patients/{id}/tasks via tasksApi.list)
//   - filter chip bar (status + category + priority)
//   - due-date range + free-text search
//   - selected task → opens TaskDrawer for in-place edits + FSM moves
//
// Toggle "Vista unificata" navigates to the same patient page with
// ``?merge=1``, which the parent FascicoloViewToggle / page-level
// router resolves to MergedTimelineView.

import { useLocale, useTranslations } from "next-intl";
import { useRouter, useSearchParams } from "next/navigation";
import { useCallback, useMemo, useState } from "react";

import CreateTaskDialog from "@/components/CreateTaskDialog";
import FilterPanel, {
  FilterChip,
  FilterDates,
  FilterGroup,
  SortSelect,
  useClearParams,
} from "@/components/FilterPanel";
import TaskDrawer from "@/components/TaskDrawer";
import TimelineTaskDot from "@/components/TimelineTaskDot";
import TimelineRail from "@/components/timeline/TimelineRail";
import { tasksToRailItems } from "@/components/timeline/taskAdapter";
import { useTimelineData } from "@/hooks/useTimelineData";
import type { PatientTask, TaskCategory, TaskPriority, TaskStatus } from "@/lib/api_records";

interface Props {
  patientId: string;
  canWrite?: boolean;
}

type SortDir = "desc" | "asc";

interface Filters {
  statuses: ReadonlySet<TaskStatus> | null;
  category: TaskCategory | null;
  priority: TaskPriority | null;
  dueFrom: string | null;
  dueTo: string | null;
  q: string;
  sort: SortDir;
}

const URL_KEYS = {
  status: "st",
  category: "cat",
  priority: "pri",
  dueFrom: "from",
  dueTo: "to",
  q: "q",
  sort: "s",
  merge: "merge",
} as const;

const FILTER_KEYS = [
  URL_KEYS.status,
  URL_KEYS.category,
  URL_KEYS.priority,
  URL_KEYS.dueFrom,
  URL_KEYS.dueTo,
] as const;

const STATUS_FILTER_VALUES: readonly TaskStatus[] = [
  "pending",
  "in_progress",
  "snoozed",
  "done",
  "dropped",
] as const;

const CATEGORIES: readonly TaskCategory[] = [
  "admin",
  "pharmacy",
  "appointment_prep",
  "transport",
  "communication",
  "personal",
  "other",
] as const;

const PRIORITIES: readonly TaskPriority[] = ["low", "normal", "high", "urgent"] as const;

function parseStatusParam(raw: string | null): ReadonlySet<TaskStatus> | null {
  if (raw === null) return null;
  if (raw === "") return new Set<TaskStatus>();
  const out = new Set<TaskStatus>();
  for (const tok of raw.split(",")) {
    const v = tok.trim() as TaskStatus;
    if ((STATUS_FILTER_VALUES as readonly string[]).includes(v)) out.add(v);
  }
  return out;
}

export default function TaskTimeline({ patientId, canWrite = false }: Props) {
  const router = useRouter();
  const searchParams = useSearchParams();
  const t = useTranslations("taskTimeline");
  const tStatus = useTranslations("taskStatus");
  const tCategory = useTranslations("taskCategory");
  const tPriority = useTranslations("taskPriority");
  const tTimeline = useTranslations("timeline");
  const locale = useLocale();

  // ----- URL-synced state -------------------------------------------
  const filters = useMemo<Filters>(
    () => ({
      statuses: parseStatusParam(searchParams.get(URL_KEYS.status)),
      category: (searchParams.get(URL_KEYS.category) as TaskCategory | null) ?? null,
      priority: (searchParams.get(URL_KEYS.priority) as TaskPriority | null) ?? null,
      dueFrom: searchParams.get(URL_KEYS.dueFrom),
      dueTo: searchParams.get(URL_KEYS.dueTo),
      q: searchParams.get(URL_KEYS.q) ?? "",
      sort: searchParams.get(URL_KEYS.sort) === "asc" ? "asc" : "desc",
    }),
    [searchParams],
  );

  const setUrlParam = useCallback(
    (key: string, value: string | null) => {
      const next = new URLSearchParams(searchParams.toString());
      if (value === null || value === "") next.delete(key);
      else next.set(key, value);
      router.replace(`?${next.toString()}`, { scroll: false });
    },
    [router, searchParams],
  );
  const clearFilters = useClearParams(FILTER_KEYS);

  // ----- Default visible set -----------------------------------------
  // ``filters.statuses === null`` means "use the default": show
  // pending / in_progress / snoozed (the actionable subset). The
  // user opts into done / dropped explicitly via the chips.
  const visibleStatuses = useMemo<ReadonlySet<TaskStatus>>(() => {
    if (filters.statuses === null) {
      return new Set<TaskStatus>(["pending", "in_progress", "snoozed"]);
    }
    if (filters.statuses.size === 0) return new Set<TaskStatus>(STATUS_FILTER_VALUES);
    return filters.statuses;
  }, [filters.statuses]);

  // ----- Data fetch --------------------------------------------------
  const taskFilters = useMemo(
    () => ({
      statuses: Array.from(visibleStatuses),
      category: filters.category ?? undefined,
      priority: filters.priority ?? undefined,
      due_from: filters.dueFrom ?? undefined,
      due_to: filters.dueTo ?? undefined,
    }),
    [visibleStatuses, filters.category, filters.priority, filters.dueFrom, filters.dueTo],
  );

  const { tasks, loading, error, refresh } = useTimelineData({
    patientId,
    locale,
    includeEvents: false,
    includeTasks: true,
    taskFilters,
  });

  // ----- Derived: client-side free-text filter -----------------------
  const filteredTasks = useMemo<PatientTask[]>(() => {
    if (!tasks) return [];
    const q = filters.q.trim().toLowerCase();
    if (!q) return tasks;
    return tasks.filter((t) =>
      `${t.title} ${t.description ?? ""} ${(t.labels ?? []).join(" ")}`.toLowerCase().includes(q),
    );
  }, [tasks, filters.q]);

  const items = useMemo(
    () =>
      tasksToRailItems(
        filteredTasks,
        "var(--bv-accent, #4f46e5)", // tasks share one accent colour
      ),
    [filteredTasks],
  );

  // ----- Drawer state ------------------------------------------------
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null);
  const [createOpen, setCreateOpen] = useState(false);

  // ----- Banner counts: overdue + due-today -------------------------
  const banner = useMemo(() => {
    if (!filteredTasks.length) return null;
    const now = new Date();
    const todayKey = now.toISOString().slice(0, 10);
    let overdue = 0;
    let today = 0;
    for (const task of filteredTasks) {
      if (task.status !== "pending" && task.status !== "in_progress") continue;
      if (!task.due_at) continue;
      const due = task.due_at.slice(0, 10);
      if (due < todayKey) overdue += 1;
      else if (due === todayKey) today += 1;
    }
    return { overdue, today };
  }, [filteredTasks]);

  // ----- Toggle merge view ------------------------------------------
  const goToMergedView = useCallback(() => {
    const next = new URLSearchParams(searchParams.toString());
    next.set(URL_KEYS.merge, "1");
    router.push(`?${next.toString()}`, { scroll: false });
  }, [router, searchParams]);

  // ----- Render ------------------------------------------------------
  if (loading && !tasks) return <p>{t("loading")}</p>;
  if (error) {
    return (
      <p role="alert" style={{ color: "var(--bv-danger, #c00)" }}>
        {error}
      </p>
    );
  }

  return (
    <div className="task-timeline" data-patient={patientId}>
      {banner && (banner.overdue > 0 || banner.today > 0) && (
        <section
          aria-live="polite"
          className={
            banner.overdue > 0 ? "notice notice--row notice--warning" : "notice notice--row"
          }
        >
          <p>
            {banner.today > 0 && <span>{t("bannerToday", { n: banner.today })}</span>}
            {banner.overdue > 0 && <strong>{t("bannerOverdue", { n: banner.overdue })}</strong>}
          </p>
        </section>
      )}

      <FilterPanel
        search={{ value: filters.q, onChange: (v) => setUrlParam(URL_KEYS.q, v) }}
        activeCount={
          [
            filters.statuses,
            filters.category,
            filters.priority,
            filters.dueFrom,
            filters.dueTo,
          ].filter((v) => v !== null).length
        }
        onClear={clearFilters}
        actions={
          <>
            <SortSelect sort={filters.sort} onChange={(v) => setUrlParam(URL_KEYS.sort, v)} />
            <button type="button" className="ghost" onClick={goToMergedView}>
              {tTimeline("toggleMergedLabel")}
            </button>
            {canWrite && filteredTasks.length > 0 && (
              <button type="button" onClick={() => setCreateOpen(true)}>
                {t("createLabel")}
              </button>
            )}
          </>
        }
      >
        <FilterGroup label={t("filterStatus")}>
          <FilterChip
            active={filters.statuses === null}
            onClick={() => setUrlParam(URL_KEYS.status, null)}
            label={t("allActive")}
          />
          {STATUS_FILTER_VALUES.map((s) => (
            <FilterChip
              key={s}
              active={
                filters.statuses === null
                  ? s === "pending" || s === "in_progress" || s === "snoozed"
                  : filters.statuses.has(s)
              }
              onClick={() => {
                if (filters.statuses === null) {
                  setUrlParam(URL_KEYS.status, s);
                  return;
                }
                const next = new Set<TaskStatus>(filters.statuses);
                if (next.has(s)) next.delete(s);
                else next.add(s);
                setUrlParam(URL_KEYS.status, next.size === 0 ? null : Array.from(next).join(","));
              }}
              label={tStatus(s)}
            />
          ))}
        </FilterGroup>
        <FilterGroup label={t("filterCategory")}>
          {CATEGORIES.map((c) => (
            <FilterChip
              key={c}
              active={filters.category === c}
              onClick={() => setUrlParam(URL_KEYS.category, filters.category === c ? null : c)}
              label={tCategory(c)}
            />
          ))}
        </FilterGroup>
        <FilterGroup label={t("filterPriority")}>
          {PRIORITIES.map((p) => (
            <FilterChip
              key={p}
              active={filters.priority === p}
              onClick={() => setUrlParam(URL_KEYS.priority, filters.priority === p ? null : p)}
              label={tPriority(p)}
            />
          ))}
        </FilterGroup>
        <FilterDates
          label={t("filterDue")}
          from={filters.dueFrom}
          to={filters.dueTo}
          onFrom={(v) => setUrlParam(URL_KEYS.dueFrom, v)}
          onTo={(v) => setUrlParam(URL_KEYS.dueTo, v)}
        />
      </FilterPanel>

      {filteredTasks.length === 0 ? (
        <EmptyState
          canWrite={canWrite}
          hint={t("emptyHint")}
          cta={t("emptyCta")}
          createLabel={t("createLabel")}
          onCreate={() => setCreateOpen(true)}
        />
      ) : (
        <TimelineRail
          items={items}
          locale={locale}
          sort={filters.sort}
          undatedLabel={t("undatedBucket")}
          renderItem={(item) => (
            <TimelineTaskDot
              task={item.payload}
              color={item.color}
              variant="horizontal"
              onActivate={(task) => setSelectedTaskId(task.id)}
            />
          )}
        />
      )}

      {selectedTaskId && (
        <TaskDrawer
          taskId={selectedTaskId}
          canWrite={canWrite}
          onClose={() => setSelectedTaskId(null)}
          onChanged={() => {
            setSelectedTaskId(null);
            refresh();
          }}
        />
      )}

      {createOpen && (
        <CreateTaskDialog
          patientId={patientId}
          onClose={() => setCreateOpen(false)}
          onCreated={() => {
            setCreateOpen(false);
            refresh();
          }}
        />
      )}
    </div>
  );
}

function EmptyState({
  canWrite,
  hint,
  cta,
  createLabel,
  onCreate,
}: {
  canWrite: boolean;
  hint: string;
  cta: string;
  createLabel: string;
  onCreate: () => void;
}) {
  return (
    <section className="empty-state">
      <h2>{hint}</h2>
      {canWrite && (
        <>
          <p>{cta}</p>
          <button type="button" onClick={onCreate}>
            {createLabel}
          </button>
        </>
      )}
    </section>
  );
}
