import { useEffect, useRef, useState } from "react";
import type { Ref } from "react";
import { newDraftId } from "../intake/draftStorage";
import type { Account, Category, Schema } from "../settings/shared";
import { eligible } from "./eligibility";
import { ReviewCard } from "./ReviewCard";
import { coverPhoto, photoUrl, statuses } from "./presentation";
import { asNames, errorText, workspaceRequest } from "./review";
import type { Item, ReviewSaveHandle } from "./review";

const filters = [
  ["today", "Сегодня"], ["attention", "Требуют внимания"], ["photos", "Ждут фото"], ["trash", "Корзина"],
] as const;
type Filter = typeof filters[number][0];
const pageSize = 30;
const groups = [
  ["Атрибуты Ozon", ["extra_attributes_json"], true],
  ["Авторы", ["authors_json"], true],
  ["Габариты и вес", ["length_mm", "width_mm", "height_mm", "weight_g", "dimensions_include_packaging"], true],
  ["Название", ["base_title", "title"], false],
  ["Цена", ["price"], false],
  ["Дефекты", ["defect_chips_json", "defect_notes", "has_defect"], false],
  ["Издание", ["publisher", "year", "series", "language", "genre", "age_restriction"], false],
  ["Переводчики и иллюстраторы", ["translators_json", "illustrators_json"], false],
  ["Обложка, страницы и тираж", ["binding", "pages", "pages_breakdown_json", "print_run"], false],
  ["Комплект", ["is_bundle", "bundle_count"], false],
  ["Аннотация", ["annotation_plot", "annotation_final"], false],
] as const;

function selectedGroups(key: string) {
  try {
    const saved: unknown = JSON.parse(localStorage.getItem(key) ?? "null");
    if (Array.isArray(saved)) return saved.filter((value): value is string => typeof value === "string");
  } catch {
    // Default selections still work with browser storage disabled.
  }
  return groups.flatMap(([label, , initial]) => initial ? [label] : []);
}

function CloneButton({ item, accountId, employeeId, onCreated, beforeCreate }: {
  item: Item;
  accountId: number;
  employeeId: number;
  onCreated: (id: string) => void;
  beforeCreate?: <T>(task: () => Promise<T>) => Promise<T>;
}) {
  const key = `bookinistic.workspace.clone.${employeeId}.${accountId}`;
  const [selected, setSelected] = useState(() => selectedGroups(key));
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const draftId = useRef<string | null>(null);

  function toggle(label: string) {
    const next = selected.includes(label) ? selected.filter((field) => field !== label) : [...selected, label];
    setSelected(next);
    draftId.current = null;
    try { localStorage.setItem(key, JSON.stringify(next)); } catch { /* selection applies to this session */ }
  }

  async function clone() {
    setBusy(true);
    setError("");
    draftId.current ??= newDraftId();
    const payload: Schema["CloneRequest"] = {
      account_id: accountId, copy_fields: groups.flatMap(([label, fields]) => selected.includes(label) ? [...fields] : []),
      draft_id: draftId.current,
    };
    try {
      const create = () => workspaceRequest<Item>(`/items/${item.id}/clone`, "POST", payload);
      const next = await (beforeCreate ? beforeCreate(create) : create());
      draftId.current = null;
      onCreated(next.id);
    } catch (failure) {
      setError(errorText(failure));
    } finally { setBusy(false); }
  }

  return <div className="relative">
    <div className="inline-flex" role="group" aria-label="Создать похожую карточку">
      <button type="button" className="secondary rounded-r-none!" disabled={busy} onClick={() => void clone()}>
        {busy ? "Создаём…" : "Создать похожую"}
      </button>
      <button type="button" className="secondary -ml-px rounded-l-none!" aria-label="Выбрать копируемые поля"
        aria-expanded={open} disabled={busy} onClick={() => setOpen(!open)}>▾</button>
    </div>
    {error && <p className="mt-1 text-sm text-red-800" role="alert">{error}</p>}
    {open && <div className="absolute right-0 z-10 mt-2 w-72 max-w-[85vw] space-y-3 rounded-xl border border-slate-200 bg-white p-4 shadow-xl">
      <h3 className="font-semibold">Копируемые поля</h3>
      <fieldset disabled={busy} className="space-y-2">
        {groups.map(([label]) => <label key={label} className="settings-check">
          <input type="checkbox" checked={selected.includes(label)} onChange={() => toggle(label)} />{label}
        </label>)}
      </fieldset>
      <button className="secondary" type="button" disabled={busy} onClick={() => setOpen(false)}>Готово</button>
    </div>}
  </div>;
}

export function Workspace({ account, accounts, categories, employeeId, itemId, reviewRef, onOpen, onMoved, onClose }: {
  account: Account;
  accounts: Account[];
  categories: Category[];
  employeeId: number;
  itemId?: string;
  reviewRef: Ref<ReviewSaveHandle>;
  onOpen: (id: string) => void;
  onMoved: (accountId: number, id: string) => void;
  onClose: () => void;
}) {
  const storage = `bookinistic.shift.filter.${employeeId}.${account.id}`;
  const [filter, setFilter] = useState<Filter>(() => {
    try { return filters.find(([value]) => value === sessionStorage.getItem(storage))?.[0] ?? "today"; }
    catch { return "today"; }
  });
  const [rows, setRows] = useState<Item[] | null>(null);
  const [offset, setOffset] = useState(0);
  const [limitReached, setLimitReached] = useState(false);
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);
  const activeCategories = categories.filter((row) => row.is_active !== false);
  const defaultCategory = activeCategories.find(({ category_code }) => category_code === "BK")?.category_code
    ?? activeCategories[0]?.category_code ?? "";
  const [category, setCategory] = useState(defaultCategory);
  const selectedCategory = activeCategories.some(({ category_code }) => category_code === category)
    ? category : defaultCategory;
  const [busy, setBusy] = useState(false);
  const [selected, setSelected] = useState<string[]>([]);
  const ready = [...new Set((rows ?? []).filter(eligible).map((item) => item.id))];
  const checked = ready.filter((id) => selected.includes(id));
  const [notice, setNotice] = useState("");
  const createId = useRef<string | null>(null);

  useEffect(() => {
    if (itemId) return;
    const controller = new AbortController();
    const pages = Array.from({ length: 1 + offset / pageSize }, (_, page) => {
      const params = new URLSearchParams({
        account_id: String(account.id), shift_filter: filter, limit: String(pageSize), offset: String(page * pageSize),
      });
      return workspaceRequest<Item[]>(`/items?${params}`, "GET", undefined, controller.signal);
    });
    void Promise.all(pages).then((results) => {
      if (!controller.signal.aborted) {
        setRows(results.flat());
        setLimitReached(results.at(-1)!.length < pageSize);
        setError("");
      }
    }).catch((failure) => {
      if (!controller.signal.aborted) setError(errorText(failure));
    });
    return () => controller.abort();
  }, [account.id, filter, offset, refresh, itemId]);

  useEffect(() => {
    if (itemId || !rows?.some((row) => row.publishing)) return;
    const timer = window.setTimeout(() => setRefresh((value) => value + 1), 1400);
    return () => window.clearTimeout(timer);
  }, [rows, itemId]);

  async function sendBatch() {
    setBusy(true);
    setError("");
    try {
      const body: Schema["UploadRequest"] = { account_id: account.id, item_ids: checked, action: "batch" };
      await workspaceRequest("/uploads", "POST", body);
      setNotice(`В очередь добавлено карточек · ${checked.length}. Отправляем по одной.`);
      setSelected([]);
      setRefresh((value) => value + 1);
    } catch (failure) { setError(errorText(failure)); }
    finally { setBusy(false); }
  }

  function pickFilter(value: Filter) {
    if (value !== filter) {
      setRows(null);
      setOffset(0);
      setSelected([]);
      setNotice("");
      setFilter(value);
      setError("");
    }
    try { sessionStorage.setItem(storage, value); } catch { /* filtering remains usable */ }
  }

  function open(id: string) {
    setOffset(0);
    setRows(null);
    setSelected([]);
    setNotice("");
    onOpen(id);
  }

  async function create() {
    setError("");
    setBusy(true);
    createId.current ??= newDraftId();
    try {
      const next = await workspaceRequest<Item>("/items", "POST", {
        account_id: account.id, category_code: selectedCategory, draft_id: createId.current,
      });
      createId.current = null;
      open(next.id);
    } catch (failure) {
      setError(errorText(failure));
    } finally { setBusy(false); }
  }

  async function recover(id: string) {
    setError("");
    setBusy(true);
    try {
      const next = await workspaceRequest<Item>(`/items/${id}/restore-deleted?account_id=${account.id}`, "POST");
      pickFilter("attention");
      open(next.id);
    } catch (failure) {
      setError(errorText(failure));
    } finally { setBusy(false); }
  }

  if (itemId) return <ReviewCard key={itemId} id={itemId} account={account} accounts={accounts} categories={categories}
    employeeId={employeeId} reviewRef={reviewRef} onBack={onClose} onOpen={open} onMoved={onMoved}
    onClone={(item, editor) => <CloneButton item={item} accountId={account.id} employeeId={employeeId} onCreated={open} beforeCreate={editor.run} />}
    onTrash={() => { pickFilter("trash"); onClose(); }} />;

  return <div className="space-y-4">
    <div className="flex flex-wrap items-end justify-between gap-3 rounded-xl border border-slate-200 bg-white p-4">
      <div className="flex flex-wrap gap-2" role="group" aria-label="Фильтры списка смены">
        {filters.map(([value, name]) => <button key={value} type="button" aria-pressed={filter === value}
          className={filter === value ? "primary" : "secondary"} onClick={() => pickFilter(value)}>{name}</button>)}
      </div>
      <div className="flex min-w-0 flex-wrap items-end gap-2">
        <label className="settings-field"><span>Категория новой карточки</span>
          <select value={selectedCategory} disabled={busy || !activeCategories.length} onChange={(event) => { setCategory(event.target.value); createId.current = null; }}>
            {activeCategories.map((row) => <option key={row.category_code} value={row.category_code}>{row.display_name}</option>)}
          </select>
        </label>
        <button type="button" className="primary" disabled={busy || !selectedCategory} onClick={() => void create()}>+ Карточка вручную</button>
      </div>
    </div>
    {error && <div className="notice error" role="alert">{error}
      <button type="button" className="plain-button ml-2" onClick={() => { setRows(null); setOffset(0); setRefresh((value) => value + 1); }}>Обновить список</button>
    </div>}
    <section className="rounded-xl border border-slate-200 bg-white" aria-label="Карточки смены">
      {filter !== "trash" && !!rows?.length && <div className="flex flex-wrap items-center gap-3 border-b border-slate-200 p-3 sm:p-4">
        <button className="secondary" type="button" disabled={busy || !ready.length}
          onClick={() => setSelected(checked.length === ready.length ? [] : ready)}>
          {ready.length && checked.length === ready.length ? "Снять выбор" : "Выбрать все готовые"}
        </button>
        <span className="text-sm text-slate-600">Готовы среди загруженных · {ready.length}</span>
        <button type="button" disabled={busy || !checked.length} className="primary sm:ml-auto"
          onClick={() => void sendBatch()}>Выгрузить выбранные · {checked.length}</button>
      </div>}
      {notice && <p className="bg-slate-50 px-4 py-2 text-sm" role="status">{notice}</p>}
      {!rows ? <p className="p-5 text-sm text-slate-600" role="status">Загружаем карточки…</p> :
        rows.length === 0 ? <p className="p-5 text-sm text-slate-600">В этом списке пока нет карточек</p> :
          <ul className="divide-y divide-slate-200">
            {[...new Map(rows.map((item) => [item.id, item])).values()].map((item) => {
              const listing = item.listings.find(({ account_id }) => account_id === account.id);
              const cover = coverPhoto(item);
              const thumbnail = cover ? photoUrl(cover) : null;
              const title = item.title || item.base_title || "Без названия";
              const categoryProfile = categories.find(({ category_code }) => category_code === item.category_code);
              const name = categoryProfile?.display_name;
              const categoryDisabled = categoryProfile?.is_active === false;
              return <li className="flex flex-wrap items-center gap-3 p-3 sm:p-4" key={item.id}>
                {!item.deleted_at && <input type="checkbox" className="h-4 w-4" aria-label={`Выбрать · ${title}`}
                  disabled={busy || !ready.includes(item.id)} checked={checked.includes(item.id)}
                  onChange={(event) => setSelected(event.target.checked ? [...checked, item.id] : checked.filter((id) => id !== item.id))} />}
                {thumbnail && !item.deleted_at ?
                  <img className="h-16 w-12 rounded-md border border-slate-200 bg-slate-50 object-contain" src={thumbnail}
                    alt="" loading="lazy" referrerPolicy="no-referrer" /> :
                  <div className="h-16 w-12 rounded-md border border-slate-200 bg-slate-100" aria-hidden="true" />}
                <div className="min-w-0 flex-1">
                  {item.deleted_at ? <strong>{title}</strong> :
                    <button className="block text-left font-semibold text-slate-900 hover:underline" type="button" onClick={() => open(item.id)}>{title}</button>}
                  <p className="break-words text-sm text-slate-600">
                    {[name, ...asNames(item.book_details?.authors_json), listing?.offer_id].filter(Boolean).join(" · ")}
                  </p>
                  {listing?.publication_error && <p className="text-sm text-red-800">{listing.publication_error}</p>}
                  {listing?.price_quarantine && <p className="text-sm text-amber-900">Карантин цен</p>}
                </div>
                {item.price != null && <span className="text-sm font-semibold tabular-nums">{item.price.toLocaleString("ru-RU")} ₽</span>}
                <span className={`rounded-full px-2.5 py-1 text-xs font-medium ${item.workflow_status === "error" ? "bg-red-100 text-red-900"
                  : item.workflow_status === "review" || item.workflow_status === "ozon_needs_photos" ? "bg-amber-100 text-amber-950"
                    : item.workflow_status === "ready" ? "bg-emerald-100 text-emerald-900" : "bg-slate-100 text-slate-700"}`}>
                  {item.publishing ? "В очереди Ozon" : statuses[item.workflow_status] || item.workflow_status}
                </span>
                {item.deleted_at ? !item.field_meta_json.restore_target_id &&
                  <button type="button" className="secondary" disabled={busy} onClick={() => void recover(item.id)}>Вернуть из корзины</button> :
                  !categoryDisabled && <CloneButton item={item} accountId={account.id} employeeId={employeeId} onCreated={open} />}
              </li>;
            })}
          </ul>}
    </section>
    {rows && !limitReached && <button className="secondary" type="button" onClick={() => setOffset((value) => value + pageSize)}>Показать ещё</button>}
  </div>;
}
