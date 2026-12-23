// Files dropped from the desktop, walked recursively so that dropping a folder
// or a CD brings its whole content.

/** True iff the drag originates from the OS (has file entries). */
export function hasFiles(dataTransfer: DataTransfer): boolean {
  return Array.from(dataTransfer.types).includes("Files");
}

/**
 * A plucked file, tagged with its relative path so uploaders can preserve
 * directory structure (e.g. `case-42/CT/001.dcm`).
 */
export interface ExtractedFile {
  file: File;
  relativePath: string;
}

export interface ExtractFilesCallbacks {
  onFile?: (file: ExtractedFile) => void;
  /** Invoked once per encountered directory, with its relative path. */
  onFolder?: (relativePath: string) => void;
}

/**
 * Walk `DataTransferItemList` recursively and emit every file inside it,
 * preserving directory paths. Falls back to the flat `dataTransfer.files` list
 * when `webkitGetAsEntry` is unavailable (older Safari / non-browser envs).
 *
 * Returns a flat array when traversal finishes, for callers that want it.
 */
export async function extractFiles(
  dataTransfer: DataTransfer,
  callbacks: ExtractFilesCallbacks = {},
): Promise<ExtractedFile[]> {
  const out: ExtractedFile[] = [];
  const emit = (f: ExtractedFile) => {
    out.push(f);
    callbacks.onFile?.(f);
  };

  // Snapshot entries synchronously — `items` gets neutered after the event loop turn.
  const entries: FileSystemEntry[] = [];
  const looseFiles: File[] = [];
  const items = dataTransfer.items;
  if (items && items.length > 0) {
    for (let i = 0; i < items.length; i += 1) {
      const item = items[i];
      if (item.kind !== "file") continue;
      const entry =
        // webkit prefix is still the only thing Safari exposes; newer APIs use getAsEntry().
        (
          item as unknown as { webkitGetAsEntry?: () => FileSystemEntry | null }
        ).webkitGetAsEntry?.() ?? null;
      if (entry) entries.push(entry);
      else {
        const f = item.getAsFile();
        if (f) looseFiles.push(f);
      }
    }
  } else if (dataTransfer.files) {
    for (let i = 0; i < dataTransfer.files.length; i += 1) looseFiles.push(dataTransfer.files[i]);
  }

  for (const f of looseFiles) emit({ file: f, relativePath: f.name });
  for (const entry of entries) {
    await walkEntry(entry, "", emit, callbacks.onFolder);
  }
  return out;
}

async function walkEntry(
  entry: FileSystemEntry,
  parentPath: string,
  onFile: (f: ExtractedFile) => void,
  onFolder?: (relativePath: string) => void,
): Promise<void> {
  const here = parentPath ? `${parentPath}/${entry.name}` : entry.name;
  if (entry.isFile) {
    const file = await fileFromEntry(entry as FileSystemFileEntry);
    if (file) onFile({ file, relativePath: here });
    return;
  }
  if (entry.isDirectory) {
    onFolder?.(here);
    const reader = (entry as FileSystemDirectoryEntry).createReader();
    // readEntries is paginated; keep calling until it returns empty.
    for (;;) {
      const batch = await readBatch(reader);
      if (batch.length === 0) break;
      for (const child of batch) await walkEntry(child, here, onFile, onFolder);
    }
  }
}

function fileFromEntry(entry: FileSystemFileEntry): Promise<File | null> {
  return new Promise((resolve) => {
    entry.file(
      (f) => resolve(f),
      () => resolve(null),
    );
  });
}

function readBatch(reader: FileSystemDirectoryReader): Promise<FileSystemEntry[]> {
  return new Promise((resolve) => {
    reader.readEntries(
      (batch) => resolve(Array.from(batch)),
      () => resolve([]),
    );
  });
}
