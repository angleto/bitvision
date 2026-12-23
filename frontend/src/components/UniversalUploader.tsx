"use client";

// The one way files enter a record, whatever page it is opened from.
//
// Client-side detection is deliberately thin (extension + MIME, then the DICOM
// magic bytes): it only says what is about to be added. The server classifies
// every file again and decides where it goes, so nothing here offers a choice
// of type: an earlier version did, with a "skip" option, and sent the file all
// the same because the upload session has no field to carry the choice.
// Leaving a file out is removing it from the list.

import { useTranslations } from "next-intl";
import Link from "next/link";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { useModal } from "@/components/ModalHost";
import NativeDialog from "@/components/NativeDialog";
import LineIcon, { type LineIconName } from "@/components/icons/LineIcon";
import {
  ApiError,
  type BulkUploadSummary,
  type ContributionTier,
  type DetectedKind,
  type Patient,
  type TreeNode,
  type UploadSession,
  patientTreeApi,
  patientsApi,
  storageQuotaExceeded,
  uploadSessionApi,
} from "@/lib/api";
import { type ExtractedFile, extractFiles } from "@/lib/drag_drop";
import { extractIsoFiles, isLikelyIsoFile } from "@/lib/iso9660";
import { JOB_TERMINAL_STATUSES, jobsApi, jobsStorage } from "@/lib/jobs";
import { type PersistedUploadSession, uploadSessionStorage } from "@/lib/uploadSessionStorage";
import { useJob } from "@/lib/useJob";

/**
 * Expand ISO9660 / ISO+Joliet images dropped onto the uploader. Each
 * ``.iso`` file is opened in-browser, its contents listed, and every
 * regular file rewritten to a ``ExtractedFile`` rooted at the ISO stem.
 *
 * Runs sequentially across multiple ISOs but streams files out of a
 * single ISO via the parser's async generator, so the uploader's
 * Pass-1 classifier can start working on early files before the
 * tail of the ISO is read.
 *
 * Failures are surfaced via ``onError`` and the offending ISO is
 * dropped from the result; other files in the same drop survive.
 */
async function expandIsos(
  files: ExtractedFile[],
  onError?: (filename: string) => void,
): Promise<ExtractedFile[]> {
  const out: ExtractedFile[] = [];
  for (const wf of files) {
    const lowerName = wf.file.name.toLowerCase();
    const looksIso = lowerName.endsWith(".iso");
    if (!looksIso) {
      out.push(wf);
      continue;
    }
    let confirmed = false;
    try {
      confirmed = await isLikelyIsoFile(wf.file);
    } catch {
      confirmed = false;
    }
    if (!confirmed) {
      // ``.iso`` extension but no CD001 magic — could be UDF-only,
      // hybrid, or have a malformed descriptor table the browser
      // can't walk. The backend has a pycdlib-based fallback that
      // handles those, so forward the raw ISO upstream and let the
      // server take a shot. The 5 GiB per-file cap is wide enough
      // for a hospital DVD; if it overflows the upload itself, the
      // server replies with a 413.
      out.push(wf);
      continue;
    }
    const stem = wf.file.name.replace(/\.iso$/i, "");
    let extractedAny = false;
    try {
      for await (const inner of extractIsoFiles(wf.file)) {
        extractedAny = true;
        out.push({
          file: inner.file,
          relativePath: `${stem}/${inner.path}`,
        });
      }
    } catch {
      // Client-side parser threw mid-walk: most likely the inner
      // directory tree relies on Rock Ridge / UDF extensions we
      // don't implement. Send the raw blob to the server and let
      // it try; surface the reason as a non-fatal hint.
      onError?.(wf.file.name);
      if (!extractedAny) out.push(wf);
    }
  }
  return out;
}

// React doesn't declare these lowercase attrs — spread via an untyped bag
// so they land on the DOM (major browsers honor them for folder picking).
const nonStandardDirProps: Record<string, string> = {
  webkitdirectory: "",
  directory: "",
};

function kindFromName(name: string, mime: string): DetectedKind {
  // ``ext`` is the substring after the last "." — when the filename
  // has no dot at all (common for DICOMDIR files like ``44245860``),
  // ``split(".").pop()`` returns the whole name. Guarding against
  // that prevents arbitrary basenames from masquerading as
  // extensions.
  const lower = name.toLowerCase();
  const ext = lower.includes(".") ? (lower.split(".").pop() ?? "") : "";
  if (ext === "dcm" || ext === "dicom" || ext === "ima" || mime === "application/dicom") {
    return "dicom";
  }
  if (ext === "pdf" || mime === "application/pdf") return "pdf";
  if (
    ["jpg", "jpeg", "png", "webp", "gif", "tif", "tiff"].includes(ext) ||
    mime.startsWith("image/")
  ) {
    return "image";
  }
  if (ext === "zip" || mime === "application/zip" || mime === "application/x-zip-compressed") {
    return "archive";
  }
  // Text-ish companion files. Radiology CDs sometimes ship overlay /
  // hanging-protocol XML alongside the DICOMDIR; clinicians may also
  // attach plain notes (.txt / .md), CSV exports, structured-report
  // JSON. The server's U3 classifier maps all of these to ``text`` and
  // PatientDocument storage accepts them — surfacing them as a
  // dedicated client kind keeps the route default at ``document``
  // instead of silently skipping.
  if (
    ["xml", "txt", "md", "csv", "json", "html"].includes(ext) ||
    mime === "application/xml" ||
    mime === "text/xml" ||
    mime.startsWith("text/")
  ) {
    return "text";
  }
  return "unknown";
}

/** DICOM Part-10 magic-byte detection: a 128-byte preamble (typically
 * zeros) followed by ``DICM`` at offset 128. Used as a fallback for
 * files that lack an extension (CD/DICOMDIR archives often store
 * instances with bare numeric basenames like ``44245860``). Reads
 * only the header, not the whole file. */
async function isDicomByMagic(file: File): Promise<boolean> {
  if (file.size < 132) return false;
  try {
    const head = await file.slice(0, 132).arrayBuffer();
    const bytes = new Uint8Array(head);
    return (
      bytes[128] === 0x44 /* D */ &&
      bytes[129] === 0x49 /* I */ &&
      bytes[130] === 0x43 /* C */ &&
      bytes[131] === 0x4d /* M */
    );
  } catch {
    return false;
  }
}

function makeEntry(file: File, relativePath: string): Entry {
  const detected = kindFromName(file.name, file.type);
  return {
    id: `${relativePath}:${file.size}:${file.lastModified}:${Math.random().toString(36).slice(2, 8)}`,
    file,
    relativePath,
    detected,
  };
}

interface Entry {
  id: string;
  file: File;
  relativePath: string;
  detected: DetectedKind;
}

// Upload lifecycle (resumable session API — DESIGN.md §11.6):
//   idle       — nothing in flight; user picks files / patient. If a
//                pre-commit session was persisted before a crash, a resume
//                prompt is shown here (``resumePrompt``); the user re-selects
//                the same files and only the un-acked tail re-uploads.
//   uploading  — chunks are being PATCHed to the upload session; progress is
//                byte-based (sum of server-acked offsets / declared total).
//                There is NO non-resumable window: ``session_id`` is persisted
//                to localStorage before the first chunk, so closing the tab /
//                a network drop / a crash all resume from the last acked byte.
//   polling    — commit returned a 202 + JobOut; the worker runs the actual
//                ingest. The ``useJob`` hook polls /api/jobs/{id} until
//                terminal. Resumable: the job id lives in localStorage
//                (jobsStorage), so reopening the tab still surfaces the job.
//   done       — worker reported succeeded; render the summary from job.result.
//   error      — chunk/commit 4xx/5xx, network exhaustion, worker crash, or
//                user-requested cancel. The persisted session is kept so the
//                user can still resume.
type Phase = "idle" | "uploading" | "polling" | "done" | "error";

const BULK_UPLOAD_JOB_KIND = "bulk_upload";

// Coerce ``job.result`` (Record<string, unknown> from the generic
// JobOut type) into the typed summary the UI renders. Worker stamps
// the keys in services.bulk_ingest.summary_to_dict.
function jobResultToSummary(raw: Record<string, unknown> | null): BulkUploadSummary | null {
  if (!raw) return null;
  return {
    studies_created: (raw.studies_created as BulkUploadSummary["studies_created"]) ?? [],
    documents_created: (raw.documents_created as BulkUploadSummary["documents_created"]) ?? [],
    skipped: (raw.skipped as BulkUploadSummary["skipped"]) ?? [],
    errors: (raw.errors as BulkUploadSummary["errors"]) ?? [],
    files: (raw.files as BulkUploadSummary["files"]) ?? [],
    dicomdir_found: (raw.dicomdir_found as boolean) ?? false,
    zip_archives_found: (raw.zip_archives_found as number) ?? 0,
    total_files: (raw.total_files as number) ?? 0,
  };
}

interface Props {
  onComplete?: (summary: BulkUploadSummary) => void;
  patientId?: string;
  targetFolderId?: string;
  /** Files already chosen by the gesture that opened the uploader (a drop on
   *  the record). Read once, on mount. */
  initialFiles?: ExtractedFile[];
}

export default function UniversalUploader({
  onComplete,
  patientId,
  targetFolderId,
  initialFiles,
}: Props) {
  const t = useTranslations("upload");
  const modal = useModal();
  const fileInputRef = useRef<HTMLInputElement>(null);
  const dirInputRef = useRef<HTMLInputElement>(null);

  const [entries, setEntries] = useState<Entry[]>([]);
  const [phase, setPhase] = useState<Phase>("idle");
  const [progress, setProgress] = useState(0);
  // Set on mount when a pre-commit session was persisted before an interrupt;
  // drives the "re-select files to resume" prompt in the idle phase.
  const [resumePrompt, setResumePrompt] = useState<{
    session: UploadSession;
    persisted: PersistedUploadSession;
  } | null>(null);
  const [dragOver, setDragOver] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [summary, setSummary] = useState<BulkUploadSummary | null>(null);
  // Active bulk_upload Job id when the multipart POST has returned a
  // 202 and the server-side worker is running. Drives the polling
  // hook (``useJob`` below) and gets persisted to ``jobsStorage`` so
  // a tab close + reopen resumes from where we left off.
  const [jobId, setJobId] = useState<string | null>(null);
  const [cancelling, setCancelling] = useState(false);
  // ISO handling toggles. Both default true so the conservative
  // behaviour matches operator expectations (full archive preserved,
  // unpacked content kept tidy in a per-CD sub-folder). Hidden when
  // the current selection contains no .iso files.
  const [keepIsoArchive, setKeepIsoArchive] = useState(true);
  const [extractIsoContents, setExtractIsoContents] = useState(true);
  const [wrapIsoInFolder, setWrapIsoInFolder] = useState(true);
  const job = useJob(jobId).job;
  // F6.1: default to the private tier. T3/T4 auto-create an
  // ai_training / commercial_use Consent row server-side.
  const [tier, setTier] = useState<ContributionTier>("t1");
  // True while we're walking ISO9660 directory tables and slicing the
  // image into per-file Blobs. The drop zone is disabled and a banner
  // tells the user not to navigate away — a 4 GB DVD takes seconds.
  const [extracting, setExtracting] = useState(false);
  // In-page patient + folder picker. Only shown when the parent did
  // not pre-supply a ``patientId`` — opening the uploader from inside
  // a patient fascicolo skips this entirely (the patient is the
  // current page) and falls through to the ZIP / drop UI.
  const [pickedPatient, setPickedPatient] = useState<Patient | null>(null);
  const [pickedFolderId, setPickedFolderId] = useState<string | null>(null);
  // Resolved values that flow into the actual ``bulk_upload`` POST:
  // pre-supplied prop wins (patient fascicolo flow), otherwise the
  // in-page picker's choice is used.
  const effectivePatientId = patientId ?? pickedPatient?.id;
  const effectiveFolderId = targetFolderId ?? pickedFolderId ?? undefined;
  // Number of files still going through the magic-byte pass. Surfaced
  // in the banner so the user knows the DICOM count is still moving
  // up — a 4 GB DVD with 3000+ slices takes a few seconds to scan.
  const [scanningRemaining, setScanningRemaining] = useState(0);
  const addFiles = useCallback(
    async (input: ExtractedFile[]) => {
      if (input.length === 0) return;

      // Pass 0: expand any ``.iso`` blobs into their member files
      // before the regular classifier sees them. Done first so the
      // existing magic-byte / DICOMDIR plumbing applies uniformly.
      const hasIso = input.some((f) => f.file.name.toLowerCase().endsWith(".iso"));
      let files = input;
      if (hasIso) {
        setExtracting(true);
        try {
          files = await expandIsos(input, (name) => setErr(t("isoReadByServer", { name })));
        } finally {
          setExtracting(false);
        }
        if (files.length === 0) return;
      }

      // Pass 1: synchronous classification by name/MIME. Files that
      // come back ``unknown`` go to pass 2 below for a magic-byte
      // re-test.
      const newlyAdded: { id: string; file: File }[] = [];
      setEntries((cur) => {
        const seen = new Set(cur.map((e) => `${e.relativePath}|${e.file.size}`));
        const next = [...cur];
        for (const f of files) {
          const key = `${f.relativePath}|${f.file.size}`;
          if (seen.has(key)) continue;
          seen.add(key);
          const entry = makeEntry(f.file, f.relativePath);
          next.push(entry);
          if (entry.detected === "unknown") {
            newlyAdded.push({ id: entry.id, file: f.file });
          }
        }
        return next;
      });
      // Pass 2: peek the first 132 bytes of each unknown file to look
      // for the DICOM "DICM" preamble. Two issues with the naive
      // ``Promise.all(allFiles)`` shape:
      //   1. With a 4 GB DVD carrying 3000+ slices, dispatching 3000+
      //      concurrent FileReader slices makes the browser choke and
      //      the whole batch resolves in one bucket — the user stares
      //      at "0 DICOM" until everything is done.
      //   2. The result update fires once at the end, so the file list
      //      shows ``unknown`` rows for the entire scan window.
      // Bound concurrency to a small pool and flush upgrades in
      // batches so the count climbs as the scan progresses. The
      // ``scanningRemaining`` counter feeds the banner UI so the user
      // sees the work is actually happening.
      if (newlyAdded.length === 0) return;
      setScanningRemaining((n) => n + newlyAdded.length);
      const POOL_SIZE = 32;
      const FLUSH_BATCH = 64;
      void (async () => {
        const queue = [...newlyAdded];
        let flushBuf: string[] = [];
        const flush = () => {
          if (flushBuf.length === 0) return;
          const upgraded = new Set(flushBuf);
          flushBuf = [];
          setEntries((cur) =>
            cur.map((e) => (upgraded.has(e.id) ? { ...e, detected: "dicom" } : e)),
          );
        };
        const workers = Array.from({ length: POOL_SIZE }, async () => {
          while (queue.length > 0) {
            const item = queue.shift();
            if (!item) break;
            try {
              const isDicom = await isDicomByMagic(item.file);
              if (isDicom) flushBuf.push(item.id);
            } finally {
              setScanningRemaining((n) => Math.max(0, n - 1));
            }
            if (flushBuf.length >= FLUSH_BATCH) flush();
          }
        });
        await Promise.all(workers);
        flush();
      })();
    },
    [t],
  );

  // biome-ignore lint/correctness/useExhaustiveDependencies: the files of the opening gesture, taken once.
  useEffect(() => {
    if (initialFiles && initialFiles.length > 0) void addFiles(initialFiles);
  }, []);

  const handleDrop = useCallback(
    async (e: React.DragEvent<HTMLDivElement>) => {
      e.preventDefault();
      setDragOver(false);
      await addFiles(await extractFiles(e.dataTransfer));
    },
    [addFiles],
  );

  const handleInputFiles = useCallback(
    (fileList: FileList | null) => {
      if (!fileList || fileList.length === 0) return;
      const list = Array.from(fileList).map((f) => ({
        file: f,
        // webkitRelativePath is only set when the input has the
        // webkitdirectory attribute; blank otherwise.
        relativePath: f.webkitRelativePath || f.name,
      }));
      addFiles(list);
    },
    [addFiles],
  );

  const removeEntry = (id: string) => {
    setEntries((cur) => cur.filter((e) => e.id !== id));
  };

  const reset = () => {
    setEntries([]);
    setPhase("idle");
    setProgress(0);
    setErr(null);
    setSummary(null);
    if (jobId) jobsStorage.remove(jobId);
    setJobId(null);
    setCancelling(false);
    uploadSessionStorage.clear();
    setResumePrompt(null);
  };

  // Surface an upload error consistently (storage-quota 413 vs 404 vs generic).
  const setUploadError = (e: unknown) => {
    if (e instanceof ApiError) {
      const quota = storageQuotaExceeded(e);
      if (quota) {
        // A 413 here is a STORAGE-QUOTA cap, not an oversized file — the
        // generic "Payload too large" title misleads. Show used/quota.
        const gib = (b: number) => (b / 1024 ** 3).toFixed(2);
        setErr(
          t("uploadFailedQuota", { used: gib(quota.usedBytes), quota: gib(quota.quotaBytes) }),
        );
      } else {
        setErr(e.status === 404 ? t("uploadFailed404") : e.message || t("uploadFailedUnknown"));
      }
    } else {
      setErr(e instanceof Error ? e.message : t("uploadFailedUnknown"));
    }
  };

  // Drive every file of a session to fully ``staged`` by PATCHing fixed
  // ``chunk_size`` chunks from each file's server-authoritative
  // ``received_offset``. Resumable + idempotent: a 409 offset_mismatch
  // re-syncs to the server's expected offset, a network/5xx blip retries the
  // same offset with exponential backoff, and already-staged files (offset ==
  // declared_size, or zero-byte) are skipped. Progress is byte-based (sum of
  // received_offset / declared_total) so a resumed upload starts at its true
  // fill instead of 0%. Reused by both a fresh upload and a resume.
  const stageFiles = async (session: UploadSession, indexToFile: Map<number, File>) => {
    const CHUNK = session.chunk_size;
    const MAX_RETRIES = 6;
    const total = Math.max(1, session.declared_total_bytes);
    const acked = new Map<number, number>();
    for (const f of session.files) acked.set(f.file_index, f.received_offset);
    let acknowledged = [...acked.values()].reduce((a, b) => a + b, 0);
    const refresh = () =>
      setProgress(Math.min(100, Math.max(0, Math.round((acknowledged / total) * 100))));
    refresh();

    for (const sf of session.files) {
      if (sf.declared_size === 0) continue; // zero-byte file: pre-staged server-side
      const file = indexToFile.get(sf.file_index);
      if (!file) throw new Error(`missing file for slot ${sf.file_index}`);
      let offset = acked.get(sf.file_index) ?? 0;
      while (offset < sf.declared_size) {
        const end = Math.min(offset + CHUNK, sf.declared_size);
        const blob = file.slice(offset, end);
        let attempt = 0;
        for (;;) {
          try {
            const state = await uploadSessionApi.putChunk(session.id, sf.file_index, offset, blob);
            acknowledged += state.received_offset - (acked.get(sf.file_index) ?? 0);
            acked.set(sf.file_index, state.received_offset);
            refresh();
            offset = state.received_offset;
            break;
          } catch (e) {
            if (e instanceof ApiError && e.status === 409) {
              // Gap/duplicate: re-sync to the server's authoritative offset
              // and re-slice from there on the next while-iteration.
              const expected =
                (e.detail as { expected_offset?: number })?.expected_offset ?? offset;
              acknowledged += expected - (acked.get(sf.file_index) ?? 0);
              acked.set(sf.file_index, expected);
              refresh();
              offset = expected;
              break;
            }
            // Fatal 4xx (auth / quota / validation) — give up. Retry only on
            // network errors, 5xx, 408, 429.
            const retriable =
              !(e instanceof ApiError) ||
              e.status >= 500 ||
              e.status === 408 ||
              e.status === 429 ||
              e.status === 0;
            if (!retriable) throw e;
            attempt += 1;
            if (attempt > MAX_RETRIES) throw e;
            const backoff = Math.min(1000 * 2 ** (attempt - 1), 15000) + Math.random() * 250;
            await new Promise((r) => setTimeout(r, backoff));
          }
        }
      }
    }
  };

  // Fresh upload: create a durable session (handle before byte 0), persist it
  // for crash-resume, push every file in chunks, then commit -> the existing
  // worker job + polling. The persisted session is kept on failure so the user
  // can resume; it is cleared only on commit or explicit discard.
  const upload = async () => {
    if (entries.length === 0) return;
    // The two contribution levels that let the images out of the record are
    // one select away from the private one, so they are asked again in words.
    if (tier === "t3" || tier === "t4") {
      const ok = await modal.confirm({
        title: t(tier === "t4" ? "publishConfirmTitle" : "researchConfirmTitle"),
        message: t(tier === "t4" ? "publishConfirmBody" : "researchConfirmBody"),
        confirmLabel: t(tier === "t4" ? "publishConfirmYes" : "researchConfirmYes"),
        destructive: tier === "t4",
      });
      if (!ok) return;
    }
    setPhase("uploading");
    setErr(null);
    setProgress(0);
    setSummary(null);
    try {
      const session = await uploadSessionApi.create({
        files: entries.map((e) => ({
          filename: e.file.name,
          relative_path: e.relativePath,
          size: e.file.size,
        })),
        tier,
        patientId: effectivePatientId ?? null,
        folderId: effectiveFolderId ?? null,
        keepIsoArchive,
        wrapIsoInFolder,
        extractIsoContents,
      });
      // Persist BEFORE the first chunk so a tab close / crash / network drop is
      // recoverable (no "don't close the page" window anymore).
      uploadSessionStorage.set({
        sessionId: session.id,
        chunkSize: session.chunk_size,
        declaredTotalBytes: session.declared_total_bytes,
        patientId: effectivePatientId ?? null,
        folderId: effectiveFolderId ?? null,
        tier,
        files: session.files.map((f) => ({
          fileIndex: f.file_index,
          filename: f.filename,
          relativePath: f.relative_path ?? f.filename,
          declaredSize: f.declared_size,
        })),
        createdAt: new Date().toISOString(),
      });
      // create() preserves the entries order, so file_index maps to entries[i].
      const indexToFile = new Map<number, File>();
      for (const f of session.files) {
        const e = entries[f.file_index];
        if (e) indexToFile.set(f.file_index, e.file);
      }
      await stageFiles(session, indexToFile);
      const job = await uploadSessionApi.commit(session.id);
      jobsStorage.add({ id: job.id, kind: BULK_UPLOAD_JOB_KIND });
      uploadSessionStorage.clear();
      setJobId(job.id);
      setPhase("polling");
    } catch (e) {
      setUploadError(e);
      setPhase("error");
    }
  };

  // Resume an interrupted session after a tab reopen: the File handles were
  // lost, so the user re-selects the same files; we match them to the
  // persisted slots by (filename, relativePath, size), re-read live offsets,
  // and stageFiles uploads only the un-acked tail before committing.
  const resumeUpload = async () => {
    const prompt = resumePrompt;
    if (!prompt) return;
    setErr(null);
    const indexToFile = new Map<number, File>();
    for (const pf of prompt.persisted.files) {
      if (pf.declaredSize === 0) continue;
      const match = entries.find(
        (e) =>
          e.file.name === pf.filename &&
          e.relativePath === pf.relativePath &&
          e.file.size === pf.declaredSize,
      );
      if (match) indexToFile.set(pf.fileIndex, match.file);
    }
    const needed = prompt.persisted.files.filter((f) => f.declaredSize > 0).length;
    if (indexToFile.size < needed) {
      setErr(t("uploadResumeMismatch", { matched: indexToFile.size, total: needed }));
      return;
    }
    setPhase("uploading");
    setSummary(null);
    setResumePrompt(null);
    try {
      const session = await uploadSessionApi.get(prompt.persisted.sessionId);
      await stageFiles(session, indexToFile);
      const job = await uploadSessionApi.commit(session.id);
      jobsStorage.add({ id: job.id, kind: BULK_UPLOAD_JOB_KIND });
      uploadSessionStorage.clear();
      setJobId(job.id);
      setPhase("polling");
    } catch (e) {
      setUploadError(e);
      setPhase("error");
    }
  };

  // Discard an interrupted session (abort multipart + drop staged bytes).
  const discardResume = () => {
    const p = resumePrompt;
    setResumePrompt(null);
    if (p) {
      uploadSessionApi.abort(p.persisted.sessionId).catch(() => {});
      uploadSessionStorage.clear();
    }
  };

  // React to job state transitions from the polling hook. Terminal
  // statuses pivot the phase + populate ``summary``/``err``; the
  // ``useJob`` hook itself handles localStorage cleanup on terminal.
  useEffect(() => {
    if (!job) return;
    if (!JOB_TERMINAL_STATUSES.has(job.status)) return;
    if (job.status === "succeeded") {
      const sum = jobResultToSummary(job.result);
      if (sum) {
        setSummary(sum);
        onComplete?.(sum);
      }
      setPhase("done");
      setJobId(null);
    } else if (job.status === "cancelled") {
      setErr(t("uploadCancelled"));
      setPhase("error");
      setJobId(null);
    } else if (job.status === "failed") {
      setErr(t("uploadFailedUnknown"));
      setPhase("error");
      setJobId(null);
    }
  }, [job, onComplete, t]);

  // On mount, resume in priority order: (1) a committed bulk_upload Job still
  // tracked (worker running) -> poll it; (2) else a pre-commit upload session
  // persisted before a crash -> verify it server-side and offer a resume
  // prompt (the File handles were lost on reload, so the user must re-select).
  // biome-ignore lint/correctness/useExhaustiveDependencies: mount-only resume; state setters are stable and the snapshot is read once.
  useEffect(() => {
    if (jobId !== null) return;
    const tracked = jobsStorage.list().filter((j) => j.kind === BULK_UPLOAD_JOB_KIND);
    if (tracked.length > 0) {
      setJobId(tracked[0].id);
      setPhase("polling");
      return;
    }
    const rec = uploadSessionStorage.get();
    if (!rec) return;
    // An interrupted upload belongs to the record it was started for. Offered
    // inside another record, it would add one person's files to the other's
    // while the page names the second.
    if (patientId && rec.patientId !== patientId) return;
    let cancelled = false;
    uploadSessionApi
      .get(rec.sessionId)
      .then((session) => {
        if (cancelled) return;
        if (["committed", "aborted", "expired"].includes(session.status)) {
          // Already finished or reaped — nothing to resume.
          uploadSessionStorage.clear();
          return;
        }
        setResumePrompt({ session, persisted: rec });
      })
      .catch(() => {
        // Session GET failed (gone / network) — leave no prompt; the user can
        // just start a fresh upload. Keep the record for a later retry.
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const cancelUpload = useCallback(async () => {
    if (!jobId || cancelling) return;
    setCancelling(true);
    try {
      await jobsApi.cancel(jobId);
      // The useJob hook will pick up status=cancelled on the next
      // tick and route into the terminal handler above.
    } catch (e) {
      // Cancellation race (job already terminal): silently fall
      // through; useJob's next poll resolves the state.
      if (!(e instanceof ApiError && e.status === 404)) {
        setErr(e instanceof Error ? e.message : t("uploadFailedUnknown"));
      }
    } finally {
      setCancelling(false);
    }
  }, [jobId, cancelling, t]);

  const totalBytes = useMemo(() => entries.reduce((acc, e) => acc + e.file.size, 0), [entries]);
  // A DICOMDIR at the root is how a radiology disc is recognised; the server
  // reads its order from it, and the review says so.
  const isRadiologyDisc = entries.some(
    (e) => (e.relativePath.split("/").pop() ?? "").toUpperCase() === "DICOMDIR",
  );
  const busy = phase === "uploading" || phase === "polling";
  const byKind = (kinds: DetectedKind[]) => entries.filter((e) => kinds.includes(e.detected));
  const exams = byKind(["dicom"]);
  const documents = byKind(["pdf", "image", "text"]);
  const archives = byKind(["archive"]);
  const unknown = byKind(["unknown"]);
  // Without a record the server would create studies that belong to no one.
  const canUpload = entries.length > 0 && !busy && !extracting && Boolean(effectivePatientId);
  const showFiles = entries.length > 0 && phase !== "done" && !busy;

  return (
    <div className="uploader">
      {resumePrompt && phase === "idle" && (
        <div className="notice">
          <strong>{t("resumeTitle", { n: resumePrompt.persisted.files.length })}</strong>
          <p>{t("resumeBody")}</p>
          <div className="uploader__actions">
            <button type="button" onClick={resumeUpload} disabled={entries.length === 0}>
              {t("resumeButton")}
            </button>
            <button type="button" className="ghost" onClick={discardResume}>
              {t("resumeDiscard")}
            </button>
          </div>
        </div>
      )}
      {!patientId && !busy && phase !== "done" && (
        <PatientFolderPicker
          patient={pickedPatient}
          folderId={pickedFolderId}
          onPickPatient={(p) => {
            setPickedPatient(p);
            setPickedFolderId(null);
          }}
          onPickFolder={setPickedFolderId}
        />
      )}

      {!busy && phase !== "done" && (
        <div
          className={`uploader__drop${dragOver ? " is-over" : ""}${showFiles ? " is-small" : ""}`}
          onDragOver={(e) => {
            e.preventDefault();
            setDragOver(true);
          }}
          onDragLeave={() => setDragOver(false)}
          onDrop={handleDrop}
        >
          <span className="uploader__mark">
            <LineIcon name="upload" size={26} />
          </span>
          <p className="uploader__title">{showFiles ? t("dropMore") : t("dropTitle")}</p>
          {!showFiles && <p className="meta">{t("dropSubtitle")}</p>}
          <div className="uploader__pickers">
            <button
              type="button"
              className={showFiles ? "ghost" : undefined}
              onClick={() => fileInputRef.current?.click()}
            >
              {t("pickFile")}
            </button>
            <button type="button" className="ghost" onClick={() => dirInputRef.current?.click()}>
              {t("pickFolder")}
            </button>
          </div>
          <input
            ref={fileInputRef}
            type="file"
            multiple
            hidden
            aria-label={t("pickFile")}
            onChange={(e) => {
              handleInputFiles(e.target.files);
              e.target.value = "";
            }}
          />
          <input
            ref={dirInputRef}
            type="file"
            multiple
            hidden
            aria-label={t("pickFolder")}
            {...(nonStandardDirProps as unknown as React.InputHTMLAttributes<HTMLInputElement>)}
            onChange={(e) => {
              handleInputFiles(e.target.files);
              e.target.value = "";
            }}
          />
        </div>
      )}
      {extracting && <p className="notice">{t("extractingIso")}</p>}

      {showFiles && (
        <section className="uploader__review" aria-label={t("reviewTitle")}>
          <h3>{t("reviewTitle")}</h3>
          <ul className="uploader__kinds">
            {exams.length > 0 && (
              <KindLine
                icon="grid"
                label={t("reviewExams", { n: exams.length })}
                hint={isRadiologyDisc ? t("cdRecognized") : t("reviewExamsHint")}
              />
            )}
            {documents.length > 0 && (
              <KindLine
                icon="notes"
                label={t("reviewDocuments", { n: documents.length })}
                hint={t("reviewDocumentsHint")}
              />
            )}
            {archives.length > 0 && (
              <KindLine
                icon="files"
                label={t("reviewArchives", { n: archives.length })}
                hint={t("reviewArchivesHint")}
              />
            )}
            {scanningRemaining > 0 ? (
              <KindLine
                icon="search"
                label={t("reviewScanning", { n: scanningRemaining })}
                hint={t("reviewScanningHint")}
              />
            ) : (
              unknown.length > 0 && (
                <KindLine
                  icon="ask"
                  label={t("reviewUnknown", { n: unknown.length })}
                  hint={t("reviewUnknownHint")}
                  action={
                    <button
                      type="button"
                      className="ghost"
                      onClick={() =>
                        setEntries((cur) => cur.filter((e) => e.detected !== "unknown"))
                      }
                    >
                      {t("filterRemoveUnknown")}
                    </button>
                  }
                />
              )
            )}
          </ul>

          <details className="uploader__more">
            <summary>
              {t("filesSummary", {
                n: entries.length,
                mib: Math.round((totalBytes / 1_048_576) * 10) / 10,
              })}
            </summary>
            <ul className="uploader__files">
              {entries.slice(0, 200).map((entry) => (
                <li key={entry.id}>
                  <span className="uploader__fname" title={entry.relativePath}>
                    {entry.relativePath}
                  </span>
                  <button
                    type="button"
                    className="ghost"
                    onClick={() => removeEntry(entry.id)}
                    aria-label={t("removeFile", { name: entry.file.name })}
                  >
                    {t("remove")}
                  </button>
                </li>
              ))}
              {entries.length > 200 && (
                <li className="meta">{t("moreFiles", { n: entries.length - 200 })}</li>
              )}
            </ul>
          </details>

          {entries.some((e) => e.file.name.toLowerCase().endsWith(".iso")) && (
            <details className="uploader__more">
              <summary>{t("isoOptions")}</summary>
              <label className="check">
                <input
                  type="checkbox"
                  checked={keepIsoArchive}
                  onChange={(e) => setKeepIsoArchive(e.target.checked)}
                />
                <span>{t("isoKeepArchive")}</span>
              </label>
              <label className="check">
                <input
                  type="checkbox"
                  checked={wrapIsoInFolder}
                  onChange={(e) => setWrapIsoInFolder(e.target.checked)}
                  disabled={!extractIsoContents}
                />
                <span>{t("isoWrapInFolder")}</span>
              </label>
              <label className="check">
                <input
                  type="checkbox"
                  checked={extractIsoContents}
                  onChange={(e) => setExtractIsoContents(e.target.checked)}
                />
                <span>{t("isoExtractContents")}</span>
              </label>
              {!extractIsoContents && !keepIsoArchive && (
                <p className="error">{t("isoNothingToDo")}</p>
              )}
            </details>
          )}

          <details className="uploader__more">
            <summary>{t("tierSummary", { choice: t(`tier${tierSuffix(tier)}`) })}</summary>
            <label>
              <span>{t("tierLabel")}</span>
              <select value={tier} onChange={(e) => setTier(e.target.value as ContributionTier)}>
                <option value="t1">{t("tierT1")}</option>
                <option value="t2">{t("tierT2")}</option>
                <option value="t3">{t("tierT3")}</option>
                <option value="t4">{t("tierT4")}</option>
              </select>
            </label>
            <p className="meta">{t(`tier${tierSuffix(tier)}Hint`)}</p>
          </details>

          {!effectivePatientId && <p className="notice">{t("uploadDisabledNoPatient")}</p>}
          <div className="uploader__actions">
            <button type="button" onClick={upload} disabled={!canUpload}>
              {t("uploadButton", { n: entries.length })}
            </button>
            <button type="button" className="ghost" onClick={reset}>
              {t("clear")}
            </button>
          </div>
        </section>
      )}

      {busy && (
        <div className="uploader__progress card" aria-live="polite">
          <strong>
            {phase === "uploading"
              ? t("uploadingButton", { progress })
              : !job
                ? t("pollingResumed")
                : job.status === "queued"
                  ? t("pollingStageQueued")
                  : t("pollingStageRunning")}
          </strong>
          <progress
            max={100}
            aria-label={t("uploadingLabel")}
            value={
              phase === "uploading"
                ? progress
                : job?.progress_total
                  ? Math.round((job.progress_done / job.progress_total) * 100)
                  : undefined
            }
          />
          <p className="meta">
            {phase === "uploading" ? t("uploadSafeToClose") : t("pollingHint")}
          </p>
          {phase === "polling" && (
            <button
              type="button"
              className="ghost"
              onClick={cancelUpload}
              disabled={cancelling || !jobId}
            >
              {cancelling ? t("cancellingButton") : t("cancelButton")}
            </button>
          )}
        </div>
      )}

      {err && (
        <p className="error" role="alert">
          {err}
        </p>
      )}

      {summary && phase === "done" && (
        <div className="uploader__done card" aria-live="polite">
          <h3>
            {summary.studies_created.length + summary.documents_created.length > 0
              ? t("uploadComplete")
              : t("uploadNothingNew")}
          </h3>
          <ul className="uploader__kinds">
            {summary.studies_created.length > 0 && (
              <KindLine
                icon="grid"
                label={t("studiesCreated", { n: summary.studies_created.length })}
              />
            )}
            {summary.documents_created.length > 0 && (
              <KindLine
                icon="notes"
                label={t("documentsCreated", { n: summary.documents_created.length })}
              />
            )}
          </ul>
          <LeftOut
            title={t("skippedSummary", { n: summary.skipped.length })}
            rows={summary.skipped}
          />
          <div className="uploader__actions">
            {summary.studies_created.length > 0 && (
              <Link href={`/studies/${summary.studies_created[0].id}`} className="button-link">
                {t("openStudy")}
              </Link>
            )}
            <button type="button" className="ghost" onClick={reset}>
              {t("uploadMore")}
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

function tierSuffix(tier: ContributionTier): "T1" | "T2" | "T3" | "T4" {
  return tier.toUpperCase() as "T1" | "T2" | "T3" | "T4";
}

function KindLine({
  icon,
  label,
  hint,
  action,
}: {
  icon: LineIconName;
  label: string;
  hint?: string;
  action?: React.ReactNode;
}) {
  return (
    <li>
      <LineIcon name={icon} size={20} />
      <span className="uploader__kind-text">
        <strong>{label}</strong>
        {hint && <span className="meta">{hint}</span>}
      </span>
      {action}
    </li>
  );
}

/** The files the server did not add, each with its reason. */
function LeftOut({ title, rows }: { title: string; rows: BulkUploadSummary["skipped"] }) {
  const t = useTranslations("upload");
  if (rows.length === 0) return null;
  return (
    <details className="uploader__more">
      <summary>{title}</summary>
      <ul className="uploader__files">
        {rows.slice(0, 50).map((r) => (
          <li key={`${r.filename}:${r.reason}`}>
            <span className="uploader__fname">{r.filename}</span>
            <span className="meta">
              {t(r.code && t.has(`skip.${r.code}`) ? `skip.${r.code}` : "skip.other")}
            </span>
          </li>
        ))}
        {rows.length > 50 && <li className="meta">{t("andMore", { n: rows.length - 50 })}</li>}
      </ul>
    </details>
  );
}

/**
 * Destination picker shown above the drop zone when the parent did
 * not pre-supply a patient id. Two stages:
 *
 * 1. Patient — debounced search against ``GET /api/patients?q=...``
 *    plus a "Crea nuovo paziente" link to the registration form.
 *    Selecting a row resolves the destination.
 * 2. Folder — once a patient is picked, list the folders at the root
 *    of that patient's tree (deeper sub-folders are reachable from
 *    the fascicolo itself; mixing nested folders into the upload UI
 *    would crowd it). The default is "(no folder)" which lands the
 *    new resources at the patient root.
 */
function PatientFolderPicker({
  patient,
  folderId,
  onPickPatient,
  onPickFolder,
}: {
  patient: Patient | null;
  folderId: string | null;
  onPickPatient: (p: Patient | null) => void;
  onPickFolder: (id: string | null) => void;
}) {
  const t = useTranslations("upload");
  const modal = useModal();
  const [q, setQ] = useState("");
  const [browseOpen, setBrowseOpen] = useState(false);
  const [folderBrowseOpen, setFolderBrowseOpen] = useState(false);
  const [foldersBumpKey, setFoldersBumpKey] = useState(0);
  const [results, setResults] = useState<Patient[]>([]);
  const [searching, setSearching] = useState(false);
  const [folders, setFolders] = useState<TreeNode[] | null>(null);
  const [foldersErr, setFoldersErr] = useState<string | null>(null);

  // Debounced search — fires after the user stops typing. ``scope=all``
  // so a medico can target any patient they have permission to write
  // to, not just their personal slice.
  useEffect(() => {
    if (patient) return; // search hidden once a patient is locked in
    if (q.trim().length < 2) {
      setResults([]);
      return;
    }
    let cancelled = false;
    setSearching(true);
    const handle = setTimeout(async () => {
      try {
        const resp = await patientsApi.list({ q: q.trim(), scope: "all", limit: 8 });
        if (!cancelled) setResults(resp.items);
      } finally {
        if (!cancelled) setSearching(false);
      }
    }, 220);
    return () => {
      cancelled = true;
      clearTimeout(handle);
    };
  }, [q, patient]);

  // Folder list — reload whenever the picked patient changes or a
  // new folder is created inline (``foldersBumpKey``).
  // biome-ignore lint/correctness/useExhaustiveDependencies: ``foldersBumpKey`` is the manual-refresh trigger after inline folder creation.
  useEffect(() => {
    if (!patient) {
      setFolders(null);
      return;
    }
    let cancelled = false;
    patientTreeApi
      .tree(patient.id, "/")
      .then((listing) => {
        if (!cancelled) {
          setFolders(listing.nodes.filter((n) => n.type === "folder"));
          setFoldersErr(null);
        }
      })
      .catch((e) => {
        if (!cancelled) {
          setFolders([]);
          setFoldersErr(e instanceof ApiError ? e.message : "load failed");
        }
      });
    return () => {
      cancelled = true;
    };
  }, [patient, foldersBumpKey]);

  const handleNewFolder = useCallback(async () => {
    if (!patient) return;
    const name = await modal.prompt({
      title: t("newFolderPromptTitle"),
      label: t("newFolderPromptLabel"),
    });
    const trimmed = name?.trim();
    if (!trimmed) return;
    try {
      const created = await patientTreeApi.createFolder(patient.id, null, trimmed);
      setFoldersBumpKey((k) => k + 1);
      // Auto-pick the new folder so the upload destination is set
      // to the user's freshly created bucket.
      onPickFolder(created.id);
    } catch (e) {
      // Surface via the same error channel as the folder list load.
      // ``setFoldersErr`` is the closest visible error slot.
      setFoldersErr(e instanceof ApiError ? e.message : "create failed");
    }
  }, [patient, modal, onPickFolder, t]);

  return (
    <div className="card" style={{ padding: "0.75rem 1rem", marginBottom: "0.75rem" }}>
      <strong style={{ display: "block", marginBottom: "0.4rem" }}>{t("destinationTitle")}</strong>
      {!patient ? (
        <>
          <div style={{ display: "flex", gap: "0.4rem", alignItems: "center" }}>
            <input
              type="search"
              value={q}
              onChange={(e) => setQ(e.target.value)}
              placeholder={t("patientSearchPlaceholder")}
              style={{ flex: 1, minWidth: 0 }}
            />
            <button
              type="button"
              className="ghost"
              onClick={() => setBrowseOpen(true)}
              title={t("browsePatientsTitle")}
            >
              {t("browsePatients")}
            </button>
          </div>
          {q.trim().length >= 2 && (
            <div style={{ marginTop: "0.4rem" }}>
              {searching && (
                <p className="meta" style={{ fontSize: "var(--bv-t-xs)" }}>
                  {t("patientSearching")}
                </p>
              )}
              {!searching && results.length === 0 && (
                <p className="meta" style={{ fontSize: "var(--bv-t-xs)" }}>
                  {t("patientNoMatch")}{" "}
                  <Link href={`/patients/new?return=${encodeURIComponent("/upload")}`}>
                    {t("patientCreateNew")}
                  </Link>
                </p>
              )}
              {results.map((p) => (
                <button
                  key={p.id}
                  type="button"
                  className="ghost"
                  onClick={() => onPickPatient(p)}
                  style={{
                    display: "block",
                    width: "100%",
                    textAlign: "left",
                    padding: "0.35rem 0.55rem",
                    marginTop: "0.2rem",
                    fontSize: "var(--bv-t-xs)",
                  }}
                >
                  <strong>{p.display_name}</strong>
                  {p.birth_date ? (
                    <span className="meta" style={{ marginLeft: "0.5rem" }}>
                      {p.birth_date}
                    </span>
                  ) : null}
                  {p.tax_id ? (
                    <span className="meta" style={{ marginLeft: "0.5rem" }}>
                      CF {p.tax_id}
                    </span>
                  ) : null}
                </button>
              ))}
            </div>
          )}
          {q.trim().length < 2 && (
            <p className="meta" style={{ fontSize: "var(--bv-t-xs)", marginTop: "0.4rem" }}>
              {t("patientShortQuery")}{" "}
              <Link href={`/patients/new?return=${encodeURIComponent("/upload")}`}>
                {t("patientCreateNew")}
              </Link>
            </p>
          )}
        </>
      ) : (
        <>
          <div
            style={{
              display: "flex",
              alignItems: "center",
              gap: "0.5rem",
              flexWrap: "wrap",
            }}
          >
            <span>
              {t("patientPickedLabel")} <strong>{patient.display_name}</strong>
            </span>
            <button
              type="button"
              className="ghost"
              onClick={() => onPickPatient(null)}
              style={{ fontSize: "var(--bv-t-xs)" }}
            >
              {t("patientChange")}
            </button>
          </div>
          <div style={{ marginTop: "0.5rem" }}>
            <label style={{ display: "flex", alignItems: "center", gap: "0.4rem" }}>
              <span className="meta">{t("folderLabel")}</span>
              <select
                value={folderId ?? ""}
                onChange={(e) => onPickFolder(e.target.value || null)}
                style={{ flex: 1 }}
              >
                <option value="">{t("folderRoot")}</option>
                {folders?.map((f) => (
                  <option key={f.id} value={f.id}>
                    {f.name}
                  </option>
                ))}
              </select>
              <button
                type="button"
                className="ghost"
                onClick={() => setFolderBrowseOpen(true)}
                title={t("browseFoldersTitle")}
              >
                {t("browseFolders")}
              </button>
              <button
                type="button"
                className="ghost"
                onClick={handleNewFolder}
                title={t("newFolderPromptTitle")}
              >
                {t("newFolderInline")}
              </button>
            </label>
            {foldersErr && (
              <p className="error" style={{ fontSize: "var(--bv-t-xs)", marginTop: "0.3rem" }}>
                {foldersErr}
              </p>
            )}
          </div>
        </>
      )}
      {browseOpen && (
        <PatientBrowseModal
          onPick={(p) => {
            onPickPatient(p);
            setBrowseOpen(false);
          }}
          onClose={() => setBrowseOpen(false)}
        />
      )}
      {folderBrowseOpen && patient && (
        <FolderBrowseModal
          patientId={patient.id}
          onPick={(id) => {
            onPickFolder(id);
            setFolderBrowseOpen(false);
          }}
          onClose={() => setFolderBrowseOpen(false)}
        />
      )}
    </div>
  );
}

/**
 * Finder-style patient browser. Backdrop + card layout matches
 * ``ModalHost`` so the visual contract is consistent across the app.
 * The list is "all" scope — a clinician shouldn't be limited to
 * "personal" when picking an upload destination.
 */
function PatientBrowseModal({
  onPick,
  onClose,
}: {
  onPick: (p: Patient) => void;
  onClose: () => void;
}) {
  const t = useTranslations("upload");
  const [items, setItems] = useState<Patient[] | null>(null);
  const [q, setQ] = useState("");

  useEffect(() => {
    let cancelled = false;
    const handle = setTimeout(
      async () => {
        try {
          const resp = await patientsApi.list({
            q: q.trim() || undefined,
            scope: "all",
            limit: 50,
          });
          if (!cancelled) setItems(resp.items);
        } catch {
          if (!cancelled) setItems([]);
        }
      },
      q ? 200 : 0,
    );
    return () => {
      cancelled = true;
      clearTimeout(handle);
    };
  }, [q]);

  return (
    <NativeDialog open onClose={onClose} ariaLabel={t("browsePatientsTitle")} className="bv-dialog">
      <div
        style={{
          background: "var(--bv-card-bg, #fff)",
          color: "var(--bv-fg, inherit)",
          border: "1px solid var(--bv-card-border, #d0d5dd)",
          borderRadius: 10,
          boxShadow: "0 18px 42px rgba(0,0,0,0.35)",
          padding: "1rem 1.25rem",
          width: "min(680px, 95%)",
          maxHeight: "80vh",
          display: "flex",
          flexDirection: "column",
        }}
      >
        <h2 style={{ marginTop: 0, fontSize: "var(--bv-t-md)" }}>{t("browsePatientsTitle")}</h2>
        <input
          type="search"
          // biome-ignore lint/a11y/noAutofocus: modal opened by the user to search; the field is the modal's reason to exist.
          autoFocus
          value={q}
          onChange={(e) => setQ(e.target.value)}
          placeholder={t("patientSearchPlaceholder")}
          style={{ width: "100%", marginBottom: "0.5rem" }}
        />
        <div style={{ flex: 1, overflowY: "auto" }}>
          {items === null && <p className="meta">…</p>}
          {items !== null && items.length === 0 && <p className="meta">{t("patientNoMatch")}</p>}
          <div
            style={{
              display: "grid",
              gridTemplateColumns: "repeat(auto-fill, minmax(220px, 1fr))",
              gap: "0.5rem",
              marginTop: "0.4rem",
            }}
          >
            {items?.map((p) => (
              <button
                key={p.id}
                type="button"
                onClick={() => onPick(p)}
                className="card"
                style={{
                  textAlign: "left",
                  cursor: "pointer",
                  padding: "0.6rem 0.75rem",
                  background: "var(--bv-card-bg, #fff)",
                  color: "inherit",
                  border: "1px solid var(--bv-card-border, #e5e7eb)",
                }}
              >
                <strong style={{ display: "block" }}>{p.display_name}</strong>
                <span className="meta" style={{ fontSize: "var(--bv-t-xs)" }}>
                  {p.birth_date ?? "—"}
                  {p.tax_id ? ` · ${p.tax_id}` : ""}
                  {p.external_id ? ` · ${p.external_id}` : ""}
                </span>
              </button>
            ))}
          </div>
        </div>
        <div style={{ display: "flex", justifyContent: "flex-end", marginTop: "0.75rem" }}>
          <button type="button" className="ghost" onClick={onClose}>
            {t("browsePatientsClose")}
          </button>
        </div>
      </div>
    </NativeDialog>
  );
}

/**
 * Tree-walk folder browser scoped to one patient. Click a folder row
 * to descend into it; breadcrumb at the top to walk back; "Use this
 * folder" button to commit the current location as the upload
 * destination (or the patient root when at the breadcrumb root).
 */
function FolderBrowseModal({
  patientId,
  onPick,
  onClose,
}: {
  patientId: string;
  onPick: (folderId: string | null) => void;
  onClose: () => void;
}) {
  const t = useTranslations("upload");
  const [path, setPath] = useState("/");
  const [breadcrumb, setBreadcrumb] = useState<{ label: string; path: string }[]>([]);
  const [folders, setFolders] = useState<TreeNode[]>([]);
  const [currentFolderId, setCurrentFolderId] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    patientTreeApi
      .tree(patientId, path)
      .then((listing) => {
        if (cancelled) return;
        setFolders(listing.nodes.filter((n) => n.type === "folder"));
        setBreadcrumb(listing.breadcrumb.map((b) => ({ label: b.name, path: b.path })));
        setCurrentFolderId(listing.folder_id ?? null);
      })
      .catch(() => {
        if (!cancelled) setFolders([]);
      });
    return () => {
      cancelled = true;
    };
  }, [patientId, path]);

  return (
    <NativeDialog open onClose={onClose} ariaLabel={t("browseFoldersTitle")} className="bv-dialog">
      <div
        style={{
          background: "var(--bv-card-bg, #fff)",
          color: "var(--bv-fg, inherit)",
          border: "1px solid var(--bv-card-border, #d0d5dd)",
          borderRadius: 10,
          boxShadow: "0 18px 42px rgba(0,0,0,0.35)",
          padding: "1rem 1.25rem",
          width: "min(540px, 95%)",
          maxHeight: "80vh",
          display: "flex",
          flexDirection: "column",
        }}
      >
        <h2 style={{ marginTop: 0, fontSize: "var(--bv-t-md)" }}>{t("browseFoldersTitle")}</h2>
        <nav
          aria-label="breadcrumb"
          style={{
            fontSize: "var(--bv-t-xs)",
            marginBottom: "0.5rem",
            display: "flex",
            flexWrap: "wrap",
            gap: "0.25rem",
            alignItems: "center",
          }}
        >
          <button
            type="button"
            className="ghost"
            onClick={() => setPath("/")}
            style={{ padding: "0.1rem 0.4rem" }}
          >
            {t("breadcrumbRoot")}
          </button>
          {breadcrumb.map((b) => (
            <span
              key={b.path}
              style={{ display: "inline-flex", gap: "0.25rem", alignItems: "center" }}
            >
              <span aria-hidden>/</span>
              <button
                type="button"
                className="ghost"
                onClick={() => setPath(b.path)}
                style={{ padding: "0.1rem 0.4rem" }}
              >
                {b.label}
              </button>
            </span>
          ))}
        </nav>
        <div style={{ flex: 1, overflowY: "auto" }}>
          {path !== "/" && (
            <button
              type="button"
              onClick={() => {
                const segs = path.split("/").filter(Boolean);
                const parent = segs.length <= 1 ? "/" : `/${segs.slice(0, -1).join("/")}`;
                setPath(parent);
              }}
              style={{
                display: "block",
                width: "100%",
                textAlign: "left",
                padding: "0.4rem 0.6rem",
                marginBottom: "0.2rem",
                background: "transparent",
                border: "1px dashed var(--bv-card-border, #e5e7eb)",
                borderRadius: 6,
                cursor: "pointer",
                font: "inherit",
                color: "inherit",
                fontStyle: "italic",
              }}
              title={t("parentFolderTitle")}
            >
              {t("parentFolderLabel")}
            </button>
          )}
          {folders.length === 0 && (
            <p className="meta" style={{ fontSize: "var(--bv-t-xs)" }}>
              {t("noSubfolders")}
            </p>
          )}
          {folders.map((f) => (
            <button
              key={f.id}
              type="button"
              onClick={() => setPath(f.path ?? path + (path.endsWith("/") ? "" : "/") + f.name)}
              style={{
                display: "block",
                width: "100%",
                textAlign: "left",
                padding: "0.4rem 0.6rem",
                marginBottom: "0.2rem",
                background: "transparent",
                border: "1px solid var(--bv-card-border, #e5e7eb)",
                borderRadius: 6,
                cursor: "pointer",
                font: "inherit",
                color: "inherit",
              }}
            >
              {f.name}
            </button>
          ))}
        </div>
        <div
          style={{
            display: "flex",
            justifyContent: "space-between",
            marginTop: "0.75rem",
            gap: "0.5rem",
          }}
        >
          <button type="button" className="ghost" onClick={onClose}>
            {t("browsePatientsClose")}
          </button>
          <button type="button" onClick={() => onPick(currentFolderId)}>
            {t("useThisFolder")}
          </button>
        </div>
      </div>
    </NativeDialog>
  );
}
