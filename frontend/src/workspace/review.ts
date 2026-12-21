import { useEffect, useImperativeHandle, useRef, useState } from "react";
import type { Ref } from "react";
import { editorId } from "../intake/draftStorage";
import type { Schema } from "../settings/shared";

export type Item = Schema["ItemResponse"];
export type Review = Schema["DictionaryReview"];
export type Fields = Record<string, unknown>;
export type ReviewSaveHandle = { saveBeforeLeave: () => Promise<void> | undefined };

export function publicationInFlight(item: Item) {
  return item.publishing || item.workflow_status === "ozon_processing"
    || item.listings.some((listing) => listing.ozon_status === "processing" || listing.can_poll);
}

export class WorkspaceError extends Error {
  constructor(public status: number, public detail: unknown) {
    super(typeof detail === "string" ? detail : `Ошибка сервера (${status})`);
  }
}

export async function workspaceRequest<T>(path: string, method = "GET", body?: unknown, signal?: AbortSignal): Promise<T> {
  const response = await fetch(`/api${path}`, {
    method,
    headers: body === undefined ? undefined : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
    signal: signal ?? AbortSignal.timeout(20000),
  });
  const result = await response.json().catch(() => null);
  if (response.status === 401) window.dispatchEvent(new Event("session-expired"));
  if (!response.ok) throw new WorkspaceError(response.status, result?.detail);
  return result as T;
}

export const errorText = (error: unknown) => error instanceof Error && !(error instanceof TypeError)
  ? error.message : "Связь с сервером прервалась";

export function fieldValue(item: Item, name: string): unknown {
  if (name.startsWith("extra_attributes_json.")) return item.extra_attributes_json?.[name.slice(22)];
  return name in item ? (item as unknown as Fields)[name] : (item.book_details as Fields | null)?.[name];
}

export function asNames(value: unknown): string[] {
  return Array.isArray(value) ? value.flatMap((entry) => {
    const name: unknown = typeof entry === "string" ? entry : entry?.value;
    return typeof name === "string" && name.trim() ? [name] : [];
  }) : [];
}

const dictionaryInputs = new Set([
  "category_code", "year", "pages", "pages_breakdown_json", "title", "base_title", "has_defect", "defect_chips_json",
  "defect_notes", "annotation_plot", "annotation_final", "isbn_clean", "isbn_formatted", "authors_json",
  "translators_json", "illustrators_json", "publisher", "binding", "series", "language", "genre", "age_restriction",
]);
const requiresCheck = (key: string) => dictionaryInputs.has(key) || key.startsWith("extra_attributes_json.");

type Pending = { version: number; fields: Fields; unlock: string[] };

function readBuffer(key: string): Pending | null {
  try {
    const saved: Pending | null = JSON.parse(localStorage.getItem(key) ?? "null");
    return saved && Number.isInteger(saved.version) && saved.fields && Array.isArray(saved.unlock) ? saved : null;
  } catch {
    return null;
  }
}

export function useReview(
  id: string,
  accountId: number,
  employeeId: number,
  reviewRef?: Ref<ReviewSaveHandle>,
  canResolve?: (item: Item) => boolean,
  resolveTarget?: (item: Item) => Schema["OzonTarget"] | undefined,
) {
  const path = `/items/${id}`;
  const dictionaries = `/dictionaries/${id}`;
  const account = `account_id=${accountId}`;
  const key = `bookinistic.workspace.${employeeId}.${accountId}.${id}.${editorId}`;
  const [pending, setPending] = useState<Pending | null>(() => readBuffer(key));
  const pendingRef = useRef(pending);
  const [item, setItem] = useState<Item | null>(null);
  const current = useRef<Item | null>(null);
  const queue = useRef(Promise.resolve());
  const activeFlush = useRef<Promise<void> | null>(null);
  const alive = useRef(false);
  const timer = useRef<number | undefined>(undefined);
  const needsCheck = useRef(false);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [checking, setChecking] = useState(false);
  const [saveError, setSaveError] = useState("");
  const [checkError, setCheckError] = useState("");
  const [storageError, setStorageError] = useState(false);
  const [conflict, setConflict] = useState(false);
  const [loadError, setLoadError] = useState("");

  function store(next: Pending | null) {
    pendingRef.current = next;
    if (alive.current) setPending(next);
    try {
      if (next) localStorage.setItem(key, JSON.stringify(next));
      else localStorage.removeItem(key);
      if (alive.current) setStorageError(false);
    } catch {
      if (alive.current) setStorageError(true);
    }
  }

  function accept(next: Item) {
    current.current = next;
    if (alive.current) setItem(next);
    return next;
  }

  function serialize<T>(task: () => Promise<T>) {
    const result = queue.current.then(task);
    queue.current = result.then(() => undefined, () => undefined);
    return result;
  }

  async function fetchItem() {
    const next = await workspaceRequest<Item>(path);
    if (!next.listings.some((listing) => listing.account_id === accountId)) {
      throw new Error("Карточка находится в другом кабинете.");
    }
    return accept(next);
  }

  const canResolveRef = useRef(canResolve);
  canResolveRef.current = canResolve;
  const resolveTargetRef = useRef(resolveTarget);
  resolveTargetRef.current = resolveTarget;

  function reviewNeedsCheck(next: Item) {
    const saved = next.field_meta_json.dictionaries as Review | undefined;
    if (!saved) return true;
    if (saved.account_id != null && saved.account_id !== accountId) return true;
    const expected = resolveTargetRef.current?.(next);
    if (expected && (saved.ozon_category_id !== expected.ozon_category_id || saved.ozon_type_id !== expected.ozon_type_id)) {
      return true;
    }
    return false;
  }

  async function check(recheck?: number) {
    if (current.current && publicationInFlight(current.current)) return;
    if (current.current && canResolveRef.current && !canResolveRef.current(current.current)) {
      needsCheck.current = false;
      if (alive.current) setCheckError("");
      return undefined;
    }
    needsCheck.current = false;
    if (alive.current) { setChecking(true); setCheckError(""); }
    try {
      const suffix = recheck ? `&recheck=${recheck}` : "";
      const result = await workspaceRequest<Schema["ReviewResponse"]>(`${dictionaries}/resolve?${account}${suffix}`, "POST");
      // The GET also picks up the server's regenerated annotation and field metadata.
      const next = await fetchItem();
      return next.field_meta_json.dictionaries as Review | undefined ?? result.dictionaries;
    } catch (error) {
      if (alive.current) setCheckError(errorText(error));
      return undefined;
    } finally {
      if (alive.current) setChecking(false);
    }
  }

  async function sendPending() {
    if (!pendingRef.current) return;
    if (alive.current) { setSaving(true); setSaveError(""); setConflict(false); }
    try {
      while (pendingRef.current) {
        const batch = pendingRef.current;
        const next = await workspaceRequest<Item>(`${path}?expected_account_id=${accountId}`, "PATCH", {
          base_version: batch.version, dirty_fields: batch.fields, unlock_fields: batch.unlock, client_id: editorId,
        });
        accept(next);
        if (Object.keys(batch.fields).some(requiresCheck) || batch.unlock.some(requiresCheck)) needsCheck.current = true;
        const later = pendingRef.current;
        const remaining = Object.fromEntries(Object.entries(later.fields).filter(([field, value]) => (
          !Object.hasOwn(batch.fields, field) || value !== batch.fields[field]
          || later.unlock.includes(field) !== batch.unlock.includes(field)
        )));
        const unlock = later.unlock.filter((field) => !batch.unlock.includes(field) || Object.hasOwn(remaining, field));
        // Edits made during the request still use the version the user saw.
        store(Object.keys(remaining).length || unlock.length ? { version: later.version, fields: remaining, unlock } : null);
      }
    } catch (error) {
      if (alive.current) {
        const detail = error instanceof WorkspaceError ? error.detail as { reason?: string } | null : null;
        setConflict(detail?.reason === "field_conflict");
        setSaveError(errorText(error));
      }
      throw error;
    } finally {
      if (alive.current) setSaving(false);
    }
  }

  function flush() {
    if (current.current && publicationInFlight(current.current)) return Promise.resolve();
    const save = sendPending().finally(() => { activeFlush.current = null; });
    activeFlush.current = save;
    return save;
  }

  function run<T>(task: () => Promise<T>, checkBefore = true) {
    window.clearTimeout(timer.current);
    return serialize(async () => {
      await flush();
      if (checkBefore && needsCheck.current && !pendingRef.current && alive.current) await check();
      return task();
    });
  }

  useImperativeHandle(reviewRef, () => ({
    saveBeforeLeave() {
      if (!pendingRef.current) return undefined;
      window.clearTimeout(timer.current);
      const saving = activeFlush.current;
      return serialize(async () => {
        await saving;
        await flush();
      });
    },
  }));

  function update(fields: Fields, unlock: string[] = []) {
    if (!current.current) return;
    const previous = pendingRef.current;
    store({
      version: previous?.version ?? current.current.version,
      fields: { ...previous?.fields, ...fields },
      unlock: [...new Set([...(previous?.unlock ?? []).filter((name) => !Object.hasOwn(fields, name)), ...unlock])],
    });
    window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => { void run(async () => undefined).catch(() => undefined); }, 260);
  }

  async function resumeEdits(next: Item) {
    if (publicationInFlight(next)) return;
    try { await flush(); } catch { return; }
    const latest = current.current ?? next;
    if (alive.current && (needsCheck.current || reviewNeedsCheck(latest))) await check();
  }

  function load() {
    setLoading(true);
    setLoadError("");
    void serialize(async () => {
      try {
        let next = await fetchItem();
        if (!publicationInFlight(next) && next.listings.some((l) => l.ozon_status === "archived") && !next.field_meta_json.restoration) {
          next = accept(await workspaceRequest<Item>(`/uploads/${id}/review?${account}`, "POST"));
        }
        if (alive.current) setLoading(false);
        await resumeEdits(next);
      } catch (error) {
        if (alive.current) { setLoading(false); setLoadError(errorText(error)); }
      }
    });
  }

  useEffect(() => {
    alive.current = true;
    load();
    function reconnect() {
      if (pendingRef.current) void run(async () => undefined).catch(() => undefined);
    }
    window.addEventListener("online", reconnect);
    return () => {
      alive.current = false;
      window.clearTimeout(timer.current);
      window.removeEventListener("online", reconnect);
    };
    // A card/account change remounts this editor.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  function verify(recheck?: number) {
    return run(() => check(recheck), false);
  }

  async function select(attributeId: number, index: number, candidate: number, action: "replace" | "select", version: number) {
    return run(async () => {
      if (alive.current) setChecking(true);
      try {
        await workspaceRequest(`${dictionaries}/${action}?${account}`, "POST", {
          version, attribute_id: attributeId, index, dictionary_value_id: candidate,
        });
        if (action === "select" || !await check()) await fetchItem();
      } finally {
        if (alive.current) setChecking(false);
      }
    }, false);
  }

  function retry(overwrite = false) {
    void run(async () => undefined).catch(async () => {
      if (!overwrite) return;
      try {
        await serialize(async () => {
          const latest = await fetchItem();
          if (pendingRef.current) store({ ...pendingRef.current, version: latest.version });
        });
        await run(async () => undefined);
      } catch {
        // The buffer stays available for another retry.
      }
    });
  }

  function refreshAfterJob() {
    return run(async () => {
      const next = await fetchItem();
      if (reviewNeedsCheck(next) && alive.current) await check();
      return next;
    });
  }

  function reload() {
    return run(async () => {
      const wasInFlight = current.current && publicationInFlight(current.current);
      const next = await fetchItem();
      if (wasInFlight) await resumeEdits(next);
      return next;
    }, false);
  }

  return {
    item, loading, saving, checking, saveError, checkError, storageError, conflict, loadError, pending, load, retry,
    update, run, verify, select, refreshAfterJob, reload, latest: () => current.current,
    value: (name: string) => pending && Object.hasOwn(pending.fields, name) ? pending.fields[name] : item && fieldValue(item, name),
  };
}
