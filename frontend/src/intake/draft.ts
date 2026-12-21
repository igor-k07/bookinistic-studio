import { useEffect, useRef, useState } from "react";
import type { Schema } from "../settings/shared";
import {
  editorId, emptyDraft, hasLocalDraft, newDraftId, readDraft, recoverableDrafts, snapshotFields,
} from "./draftStorage";
import type { Draft, Fields } from "./draftStorage";

type Item = Schema["ItemResponse"];
type Patch = Omit<Schema["ItemPatch"], "dirty_fields"> & { dirty_fields: Fields };
const networkMessage = "Связь прервалась. Проверьте Wi‑Fi и повторите.";

export class ApiError extends Error {
  constructor(public status: number, public detail: unknown) {
    super(typeof detail === "string" ? detail : `Ошибка сервера (${status})`);
  }
}

function handleStatus(status: number, detail: unknown) {
  if (status === 401) window.dispatchEvent(new Event("session-expired"));
  if (status < 200 || status >= 300) throw new ApiError(status, detail);
}

export function message(error: unknown) {
  if (accountChanged(error)) return "Черновик перенесён в другой кабинет.";
  return error instanceof Error && !(error instanceof TypeError) ? error.message : networkMessage;
}

function accountChanged(error: unknown) {
  return error instanceof ApiError && error.status === 409
    && (error.detail as { reason?: string } | null)?.reason === "account_changed";
}

async function api<T>(path: string, method = "GET", body?: unknown): Promise<T> {
  const response = await fetch(`/api${path}`, {
    method,
    headers: body === undefined ? undefined : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
    signal: AbortSignal.timeout(20000),
  });
  const result = await response.json().catch(() => null);
  handleStatus(response.status, result?.detail);
  return result as T;
}

export function readPrintOptions(itemId: string, accountId: number, attributeId: number) {
  return api<Schema["Candidate"][]>(`/dictionaries/${itemId}/search?account_id=${accountId}&attribute_id=${attributeId}`);
}

function sendPhoto(path: string, file: File, progress: (value: number) => void) {
  return new Promise<void>((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.open("POST", `/api${path}`);
    request.responseType = "json";
    request.timeout = 120000;
    request.upload.onprogress = (event) => {
      if (event.lengthComputable) progress(Math.round(100 * event.loaded / event.total));
    };
    request.onerror = request.ontimeout = () => reject(new TypeError(networkMessage));
    request.onload = () => {
      try {
        handleStatus(request.status, request.response?.detail);
        resolve();
      } catch (error) {
        reject(error);
      }
    };
    const body = new FormData();
    body.append("file", file);
    request.send(body);
  });
}

export function useDraft(employeeId: number, accountId: number, active = true, defaultCategoryCode = "BK") {
  const legacyKey = `bookinistic.intake.${employeeId}.${accountId}`;
  const key = `${legacyKey}.draft.${editorId}`;
  const accountQuery = `expected_account_id=${accountId}`;
  const [draft, setDraft] = useState(() => readDraft(key) ?? emptyDraft);
  const current = useRef(draft);
  const [item, setItem] = useState<Item | null>(null);
  const [loading, setLoading] = useState(Boolean(active && draft.id));
  const [loadError, setLoadError] = useState("");
  const [loadMissing, setLoadMissing] = useState(false);
  const [staleNotice, setStaleNotice] = useState("");
  const [saveError, setSaveError] = useState("");
  const [saveMissing, setSaveMissing] = useState(false);
  const [saveTransferred, setSaveTransferred] = useState(false);
  const [conflict, setConflict] = useState(false);
  const [storageError, setStorageError] = useState(false);
  const [saving, setSaving] = useState(false);
  const [resetSeq, setResetSeq] = useState(0);
  const [recoveries, setRecoveries] = useState(() => recoverableDrafts(legacyKey, key));
  const queue = useRef(Promise.resolve());
  const save = useRef<Promise<void> | null>(null);

  function store(next: Draft) {
    current.current = next;
    setDraft(next);
    try {
      if (hasLocalDraft(next)) localStorage.setItem(key, JSON.stringify(next));
      else localStorage.removeItem(key);
      setStorageError(false);
      return true;
    } catch {
      setStorageError(true);
      return false;
    }
  }

  function run<T>(operation: () => Promise<T>): Promise<T> {
    const result = queue.current.then(operation);
    queue.current = result.then(() => undefined, () => undefined);
    return result;
  }

  function belongsToAccount(candidate: Item) {
    return candidate.listings.some((listing) => listing.account_id === accountId);
  }

  async function refresh(id: string) {
    const updated = await api<Item>(`/items/${id}`);
    if (!belongsToAccount(updated)) {
      throw new ApiError(409, { reason: "account_changed" });
    }
    setItem(updated);
    const baseVersion = Object.keys(current.current.pending).length ? current.current.version : updated.version;
    store({ ...current.current, version: baseVersion, snapshot: snapshotFields(updated) });
    return updated;
  }

  function reset(notice = "") {
    store(emptyDraft);
    setItem(null);
    setLoading(false);
    setLoadError("");
    setLoadMissing(false);
    setSaveError("");
    setSaveMissing(false);
    setSaveTransferred(false);
    setConflict(false);
    setStaleNotice(notice);
    setResetSeq((value) => value + 1);
  }

  function load() {
    const id = current.current.id;
    if (!id) {
      if (current.current.createId || Object.keys(current.current.pending).length) void saveChanges();
      return;
    }
    setLoading(true);
    setLoadError("");
    setLoadMissing(false);
    setStaleNotice("");
    void run(() => refresh(id)).then(
      () => {
        setLoading(false);
        if (Object.keys(current.current.pending).length) void saveChanges();
      },
      (error: unknown) => {
        const gone = error instanceof ApiError && (error.status === 404 || accountChanged(error));
        if (gone && !current.current.pagesText && Object.keys(current.current.pending).length === 0) {
          const reason = error.status === 404
            ? "Предыдущий черновик не найден (возможно, удалён) — открыта новая карточка."
            : "Предыдущий черновик перенесён в другой кабинет — открыта новая карточка.";
          reset(reason);
          return;
        }
        setLoadMissing(gone);
        setLoadError(message(error));
        setLoading(false);
      },
    );
  }

  async function ensureItem() {
    if (current.current.id) return current.current.id;
    const requestedCategory = current.current.creationCategory ?? current.current.pending.category_code ?? defaultCategoryCode;
    const createId = current.current.createId ?? newDraftId();
    store({ ...current.current, createId, creationCategory: requestedCategory, editedAt: Date.now() });
    const body: Schema["ItemCreate"] = {
      account_id: accountId,
      category_code: requestedCategory,
      draft_id: createId,
    };
    const created = await api<Item>("/items", "POST", body);
    const remaining = { ...current.current.pending };
    if (remaining.category_code === created.category_code) {
      delete remaining.category_code;
    }
    store({
      ...current.current, id: created.id, createId: undefined, creationCategory: undefined,
      version: created.version, pending: remaining, snapshot: snapshotFields(created),
    });
    setItem(created);
    return created.id;
  }

  async function flush() {
    while (current.current.createId || Object.keys(current.current.pending).length) {
      const id = await ensureItem();
      if (!Object.keys(current.current.pending).length) break;
      const { version, pending } = current.current;
      const body: Patch = { base_version: version, dirty_fields: pending, client_id: editorId };
      const updated = await api<Item>(`/items/${id}?${accountQuery}`, "PATCH", body);
      const remaining = { ...current.current.pending };
      for (const field of Object.keys(pending) as (keyof Fields)[]) {
        if (Object.is(remaining[field], pending[field])) delete remaining[field];
      }
      // Edits made while PATCH was in flight were based on the previous form state.
      const baseVersion = Object.keys(remaining).length ? version : updated.version;
      store({ ...current.current, version: baseVersion, pending: remaining, snapshot: snapshotFields(updated) });
      setItem(updated);
    }
    setSaveError("");
    setSaveMissing(false);
    setSaveTransferred(false);
    setConflict(false);
  }

  function saveChanges(overwrite = false) {
    if (save.current) return save.current;
    setSaving(true);
    setSaveError("");
    setSaveMissing(false);
    setSaveTransferred(false);
    save.current = run(async () => {
      if (overwrite && current.current.id) {
        const updated = await refresh(current.current.id);
        store({ ...current.current, version: updated.version });
      }
      await flush();
    }).catch((error: unknown) => {
      const collision = error instanceof ApiError && error.status === 409
        && (error.detail as { reason?: string } | null)?.reason === "field_conflict";
      const missing = error instanceof ApiError && error.status === 404;
      const transferred = accountChanged(error);
      setConflict(collision);
      setSaveMissing(missing);
      setSaveTransferred(transferred);
      setSaveError(
        collision ? "Эти поля уже изменены в другой вкладке."
          : missing ? "Черновик был удалён на сервере."
          : message(error),
      );
    }).finally(() => {
      setSaving(false);
      save.current = null;
    });
    return save.current;
  }

  function detachAndSave() {
    const { snapshot, pending, pagesText, creationCategory } = current.current;
    store({
      ...emptyDraft,
      pending: { ...(creationCategory && { category_code: creationCategory }), ...snapshot, ...pending },
      pagesText,
      editedAt: Date.now(),
    });
    setItem(null);
    setLoadError("");
    setLoadMissing(false);
    setSaveError("");
    setSaveMissing(false);
    setSaveTransferred(false);
    setConflict(false);
    setStaleNotice(snapshot
      ? "Скопированы доступные поля черновика. Фото нужно добавить заново."
      : "В новый черновик перенесены локальные правки.");
    if (Object.keys(current.current.pending).length) void saveChanges();
  }

  function edit(changes: Fields, pagesText = current.current.pagesText) {
    if (staleNotice) setStaleNotice("");
    store({ ...current.current, pending: { ...current.current.pending, ...changes }, pagesText, editedAt: Date.now() });
    if (Object.keys(changes).length && !conflict && !saveMissing && !saveTransferred) void saveChanges();
  }

  function recover(source: string) {
    const saved = readDraft(source);
    if (!saved || hasLocalDraft(current.current)) return;
    store(saved);
    load();
  }

  const started = useRef(false);
  useEffect(() => {
    if (!active || started.current) return;
    started.current = true;
    if (!hasLocalDraft(current.current)) {
      const legacy = readDraft(legacyKey);
      if (legacy && hasLocalDraft(legacy) && store(legacy)) {
        try {
          localStorage.removeItem(legacyKey);
        } catch {
          // Keep the migration source if it cannot be removed.
        }
      }
    }
    load();
    // Restore once when the intake screen is opened for this account.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active]);

  useEffect(() => {
    if (!active || hasLocalDraft(draft)) return;
    function updateRecoveries() {
      setRecoveries(recoverableDrafts(legacyKey, key));
    }
    updateRecoveries();
    window.addEventListener("storage", updateRecoveries);
    return () => window.removeEventListener("storage", updateRecoveries);
  }, [active, draft, key, legacyKey]);

  useEffect(() => {
    function reconnect() {
      if (!active) return;
      if (loadError && !loadMissing) load();
      else if (!conflict && !saveMissing && !saveTransferred &&
        (current.current.createId || Object.keys(current.current.pending).length)) void saveChanges();
    }
    window.addEventListener("online", reconnect);
    return () => window.removeEventListener("online", reconnect);
  });

  function runForDraft<T>(operation: () => Promise<T>) {
    return run(operation).catch((error: unknown) => {
      if (accountChanged(error)) {
        setSaveTransferred(true);
        setSaveError(message(error));
      }
      throw error;
    });
  }

  function upload(file: File, progress: (value: number) => void) {
    return runForDraft(async () => {
      await flush();
      const id = await ensureItem();
      await sendPhoto(`/items/${id}/photos?${accountQuery}`, file, progress);
      await refresh(id);
    });
  }

  function changePhoto(photoId: string, action: "cover" | "delete") {
    return runForDraft(async () => {
      await flush();
      const id = await ensureItem();
      const path = `/photos/${photoId}${action === "cover" ? "/cover" : ""}?${accountQuery}&expected_item_id=${id}`;
      try {
        await api(path, action === "cover" ? "PUT" : "DELETE");
      } catch (error) {
        if (!(action === "delete" && error instanceof ApiError && error.status === 404)) throw error;
      }
      await refresh(id);
    });
  }

  async function photoTargets(offset: number) {
    return api<Item[]>(`/items?account_id=${accountId}&draft_only=true&limit=20&offset=${offset}`);
  }

  function movePhoto(photoId: string, targetId: string, createTarget: boolean) {
    return runForDraft(async () => {
      await flush();
      const id = await ensureItem();
      const query = `${accountQuery}&expected_item_id=${id}`;
      const body: Schema["PhotoMoveRequest"] = { target_item_id: targetId, create_target: createTarget };
      await api(`/photos/${photoId}/move?${query}`, "POST", body);
      rememberDraft(targetId);
      await refresh(id);
    });
  }

  function rememberDraft(id: string) {
    try {
      localStorage.setItem(`${legacyKey}.draft.item-${id}`, JSON.stringify({
        ...emptyDraft, id, editedAt: Date.now(),
      }));
    } catch {
      // The card is already on the server and opening it from the move result still works.
    }
  }

  function openMovedDraft(id: string) {
    return runForDraft(async () => {
      await flush();
      const sourceId = current.current.id;
      const target = await api<Item>(`/items/${id}`);
      // Flush again in case a field changed while the target was loading.
      await flush();
      if (!belongsToAccount(target)) throw new ApiError(409, "Карточка назначения перенесена в другой кабинет.");
      if (sourceId) rememberDraft(sourceId);
      store({ ...emptyDraft, id, version: target.version, snapshot: snapshotFields(target), editedAt: Date.now() });
      setItem(target);
      setResetSeq((value) => value + 1);
    });
  }

  function next(recognize: boolean) {
    return runForDraft(async () => {
      await flush();
      const id = await ensureItem();
      if (recognize) await api<Schema["BackgroundJobResponse"]>(`/items/${id}/recognize?${accountQuery}`, "POST");
      reset();
    });
  }

  function preparePrintOptions() {
    return runForDraft(async () => {
      await flush();
      await ensureItem();
    });
  }

  return { draft, item, edit, upload, changePhoto, photoTargets, movePhoto, openMovedDraft, next, preparePrintOptions, reset, resetSeq, detachAndSave,
    recoveries, recover, hasDraft: hasLocalDraft(draft),
    loading, loadError, loadMissing, staleNotice, load, saving,
    saveError, saveMissing, saveTransferred, saveChanges, conflict, storageError };
}
