import { useCallback, useState } from "react";

/**
 * Unsent input on an entry-request card, kept per request id for this browser tab.
 * Paging, filtering or reloading the list remounts the card; without this the
 * reviewer's half-written note, URL or part verdicts were lost.
 */
const STORAGE_KEY = "ai-radar-entry-request-drafts";
type Drafts = Record<string, Record<string, unknown>>;
let memory: Drafts = {};

function read(): Drafts {
  try {
    const raw = window.sessionStorage.getItem(STORAGE_KEY);
    return raw ? (JSON.parse(raw) as Drafts) : memory;
  } catch {
    return memory;
  }
}

function write(drafts: Drafts) {
  memory = drafts;
  try {
    window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify(drafts));
  } catch {
    // Storage full or blocked: the in-memory copy still survives paging.
  }
}

export function readDraft<T>(requestId: string, field: string): T | undefined {
  return read()[requestId]?.[field] as T | undefined;
}

export function writeDraft(requestId: string, field: string, value: unknown) {
  const drafts = read();
  drafts[requestId] = { ...drafts[requestId], [field]: value };
  write(drafts);
}

/** Drop a card's unsent input once it has been submitted. */
export function clearDraft(requestId: string, fields?: string[]) {
  const drafts = read();
  if (!drafts[requestId]) return;
  if (fields) {
    for (const field of fields) delete drafts[requestId][field];
    if (Object.keys(drafts[requestId]).length) return write(drafts);
  }
  delete drafts[requestId];
  write(drafts);
}

export function useDraft<T>(requestId: string, field: string, initial: T) {
  const [value, setValue] = useState<T>(() => readDraft<T>(requestId, field) ?? initial);
  const update = useCallback(
    (next: T | ((current: T) => T)) => {
      setValue((current) => {
        const resolved = typeof next === "function" ? (next as (current: T) => T)(current) : next;
        writeDraft(requestId, field, resolved);
        return resolved;
      });
    },
    [requestId, field],
  );
  return [value, update] as const;
}
