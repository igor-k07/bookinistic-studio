import { useEffect, useState } from "react";
import { apiRequest, Notice, useAction } from "../settings/shared";
import type { Schema } from "../settings/shared";

type CatalogItem = Schema["CatalogItem"];
type Job = Schema["BackgroundJobResponse"];
type Filters = { query: string; onlyArchived: boolean };

const statuses: Record<string, string> = {
  draft: "Черновик",
  recognizing: "Распознаётся",
  review: "На проверке",
  error: "Ошибка",
  ozon_processing: "В обработке Ozon",
  ozon_needs_photos: "На Ozon (нужны фото)",
  ready: "Готово",
  archived: "Архив",
};

function savedFilters(key: string): Filters {
  try {
    const saved = JSON.parse(sessionStorage.getItem(key) ?? "null");
    return { query: typeof saved?.query === "string" ? saved.query : "", onlyArchived: saved?.onlyArchived === true };
  } catch {
    return { query: "", onlyArchived: false };
  }
}

function activeJob(job: Job | null) {
  return job?.status === "queued" || job?.status === "running";
}

function jobMessage(job: Job) {
  if (job.status === "queued") return "Обновление в очереди…";
  if (job.status === "running") return "Обновляем каталог с Ozon…";
  if (job.status === "failed") return job.error_message || "Не удалось обновить каталог";
  if (job.status === "cancelled") return "Обновление отменено";
  const result = job.payload_json.result;
  if (result && typeof result === "object" && "added" in result && "refreshed" in result && "skipped" in result
      && typeof result.added === "number" && typeof result.refreshed === "number" && typeof result.skipped === "number") {
    return `Добавлено ${result.added}, обновлено ${result.refreshed}, пропущено ${result.skipped}.`;
  }
  return "Каталог обновлён";
}

export function Catalog({ accountId, employeeId, onOpen }: { accountId: number; employeeId: number; onOpen: (id: string) => void }) {
  const storageKey = `bookinistic.catalog.${employeeId}.${accountId}`;
  const [{ query, onlyArchived }, setFilters] = useState(() => savedFilters(storageKey));
  const [rows, setRows] = useState<CatalogItem[] | null>(null);
  const [revision, setRevision] = useState(0);
  const [searchError, setSearchError] = useState("");
  const [jobError, setJobError] = useState("");
  const [job, setJob] = useState<Job | null>(null);
  const [starting, setStarting] = useState(false);
  const [checking, setChecking] = useState<string | null>(null);
  const photos = useAction();
  const account = `account_id=${accountId}`;
  const jobId = activeJob(job) ? job?.id : undefined;

  useEffect(() => {
    const controller = new AbortController();
    const params = new URLSearchParams({ account_id: String(accountId), q: query.trim(), only_archived: String(onlyArchived) });
    try {
      sessionStorage.setItem(storageKey, JSON.stringify({ query, onlyArchived }));
    } catch {
      // Filtering remains available with browser storage disabled.
    }
    const timer = window.setTimeout(() => {
      void apiRequest<CatalogItem[]>(`/api/catalog?${params}`, { signal: controller.signal }).then((result) => {
        if (!controller.signal.aborted) {
          setSearchError("");
          setRows(result);
        }
      }).catch(() => {
        if (!controller.signal.aborted) setSearchError("Не удалось загрузить каталог");
      });
    }, query ? 250 : 0);
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [accountId, query, onlyArchived, revision, storageKey]);

  useEffect(() => {
    const controller = new AbortController();
    void apiRequest<Schema["BackgroundJobListResponse"]>(
      `/api/jobs?${account}&job_type=ozon_catalog_sync&limit=1`, { signal: controller.signal },
    ).then(({ items }) => {
      if (!controller.signal.aborted) setJob((current) => current ?? items[0] ?? null);
    }).catch(() => {
      if (!controller.signal.aborted) setJobError("Не удалось загрузить состояние обновления");
    });
    return () => controller.abort();
  }, [account]);

  useEffect(() => {
    if (jobId === undefined) return;
    const controller = new AbortController();
    let timer: number;
    async function poll() {
      try {
        const updated = await apiRequest<Job>(`/api/jobs/${jobId}`, { signal: controller.signal });
        if (controller.signal.aborted) return;
        setJob(updated);
        setJobError("");
        if (!activeJob(updated)) {
          setRevision((value) => value + 1);
          return;
        }
      } catch {
        if (controller.signal.aborted) return;
        setJobError("Связь потеряна. Повторяем проверку обновления…");
      }
      timer = window.setTimeout(() => void poll(), 1500);
    }
    timer = window.setTimeout(() => void poll(), 1000);
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [jobId]);

  async function refresh() {
    setStarting(true);
    setJobError("");
    try {
      setJob(await apiRequest<Job>(`/api/catalog/sync?${account}`, { method: "POST" }));
    } catch (error) {
      setJobError(error instanceof Error && !(error instanceof TypeError) ? error.message : "Не удалось запустить обновление");
    } finally {
      setStarting(false);
    }
  }

  async function check(row: CatalogItem) {
    setChecking(row.id);
    await photos.run(async () => {
      const result = await apiRequest<Schema["PhotoCheckResponse"]>(
        `/api/catalog/${row.id}/check-photos?${account}`, { method: "POST" },
      );
      setRevision((value) => value + 1);
      if (result.outcome === "incomplete") return "Ozon вернул неполные данные о фото. Повторите проверку позже.";
      if (result.outcome === "unavailable") return "Состояние карточки изменилось. Каталог обновлён.";
      return "Фото проверены";
    });
    setChecking(null);
  }

  return <section className="settings-panel" aria-label="Поиск и обновление каталога">
    <div className="flex flex-wrap items-end gap-3">
      <label className="settings-field min-w-0 grow">
        <span>Поиск по каталогу</span>
        <input type="search" maxLength={250} placeholder="Название, ISBN или артикул"
          value={query} onChange={(event) => {
            setFilters({ query: event.target.value, onlyArchived }); setRows(null);
          }} />
      </label>
      <label className="settings-check min-h-10">
        <input type="checkbox" checked={onlyArchived} onChange={(event) => {
          setFilters({ query, onlyArchived: event.target.checked }); setRows(null);
        }} />Только архив
      </label>
      <button className="primary" type="button" disabled={starting || activeJob(job)} onClick={() => void refresh()}>
        Обновить каталог с Ozon
      </button>
    </div>
    {job && <Notice notice={{ text: jobMessage(job), error: job.status === "failed" }} />}
    {jobError && <Notice notice={{ text: jobError, error: true }} />}
    <Notice notice={photos.notice} />
    {searchError ? <div>
      <Notice notice={{ text: searchError, error: true }} />
      <button className="secondary" type="button" onClick={() => setRevision((value) => value + 1)}>Повторить поиск</button>
    </div> : rows === null ? <p role="status">Загружаем карточки…</p> : rows.length === 0 ? <p role="status">Карточки не найдены</p> :
      <ul className="divide-y divide-stone-200">
        {rows.map((row) => <li key={row.id} className="flex flex-wrap items-center gap-3 py-3">
          {row.cover_url && <img className="h-14 w-10 rounded object-contain" src={row.cover_url}
            loading="lazy" referrerPolicy="no-referrer" alt="" />}
          <div className="min-w-0 flex-1 break-words">
            <h3><button type="button" className="text-left hover:underline" onClick={() => onOpen(row.id)}>{row.title || "Без названия"}</button></h3>
            <p className="text-sm text-slate-600">{row.offer_id && `${row.offer_id} · `}
              {statuses[row.ozon_status === "archived" ? "archived" : row.workflow_status] || row.workflow_status}</p>
          </div>
          {row.can_check_photos && <button className="secondary" type="button" disabled={photos.busy}
            onClick={() => void check(row)}>{checking === row.id ? "Проверяем…" : "Проверить фото"}</button>}
        </li>)}
      </ul>}
  </section>;
}
