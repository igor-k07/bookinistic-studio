import { useEffect, useMemo, useState } from "react";
import type { Account, Category, Schema } from "../settings/shared";
import { message, useDraft } from "./draft";
import { Photos } from "./Photos";
import { coverField, paperField, printChoice, snapshotFields } from "./draftStorage";
import type { PrintChoice } from "./draftStorage";
import { usePrintDictionary } from "./printDictionary";
import { confirmedPrintChoice, isPrintedEdition, measurements, missingIntakeFields, requiredIntakeFields } from "./requirements";

const input = "mt-1 min-h-11 w-full min-w-0 rounded-lg border border-slate-300 bg-white px-2.5 text-base font-normal text-slate-950 aria-[invalid=true]:border-red-600 aria-[invalid=true]:bg-red-50";
const panel = "space-y-3 rounded-2xl border border-slate-200 bg-white p-3.5 sm:p-5";
const chip = "min-h-11 rounded-full border border-slate-300 bg-white px-3 text-sm font-medium hover:border-blue-500 aria-pressed:border-blue-600 aria-pressed:bg-blue-50 aria-pressed:text-blue-900";
const largestInteger = 2147483647;
const labels: Record<string, string> = { BK: "Книга", MG: "Журнал", VN: "Винил", CS: "Кассета", CD: "Диск" };
const angles: Record<string, string> = {
  BK: "Обложка, титульный лист, штрихкод и заметные дефекты.",
  MG: "Обложка, выходные данные с номером выпуска и заметные дефекты.",
  VN: "Конверт с обеих сторон, этикетки пластинки и заметные дефекты.",
  CS: "Вкладыш, обе стороны кассеты и заметные дефекты.",
  CD: "Обложка, оборот коробки, маркировка диска и заметные дефекты.",
};
type NumericField = typeof measurements[number][0] | "price" | "pages" | "bundle_count";
type NumberEdit = { text: string; error?: string };
type NumberEdits = Partial<Record<NumericField, NumberEdit>>;

function NumberField({ label, value, minimum = 1, required, missing, readOnly, editing, onEdit, onBlur }: {
  label: string;
  value?: number | null;
  minimum?: number;
  required?: boolean;
  missing?: boolean;
  readOnly?: boolean;
  editing?: NumberEdit;
  onEdit: (edit: NumberEdit, value: number | null) => void;
  onBlur: () => void;
}) {
  const activeEdit = readOnly ? undefined : editing;
  return <label className="block min-w-0 text-sm font-medium text-slate-700">
    {label}{required && <span aria-hidden="true"> *</span>}
    <input className={input} inputMode="numeric" value={activeEdit?.text ?? value ?? ""} placeholder="—"
      aria-invalid={Boolean(activeEdit?.error || missing)} aria-required={required} readOnly={readOnly}
      onBlur={onBlur} onChange={(event) => {
        const text = event.currentTarget.value;
        if (!/^\d{0,10}$/.test(text)) return;
        const number = text ? Number(text) : null;
        let error: string | undefined;
        if (number != null && number < minimum) error = `Минимум — ${minimum}`;
        if (number != null && number > largestInteger) error = `Максимум — ${largestInteger}`;
        onEdit({ text, error }, number);
      }} />
    {activeEdit?.error && <span role="alert" className="mt-1 block text-xs font-normal text-red-800">
      {activeEdit.error}
    </span>}
  </label>;
}

function PrintField({ label, choice, previous, required, dictionary, onChange }: {
  label: string;
  choice?: PrintChoice;
  previous?: string | null;
  required: boolean;
  dictionary: ReturnType<typeof usePrintDictionary>;
  onChange: (choice: PrintChoice) => void;
}) {
  const { options, loading, error, open } = dictionary;
  return <div className="min-w-0 text-sm font-medium text-slate-700">
    {options?.length ? <label className="block">
      {label}{required && <span aria-hidden="true"> *</span>}
      <select className={input} value={choice?.dictionary_value_id ?? ""} aria-required={required}
        aria-invalid={required && !choice} onChange={(event) => {
          const entry = options.find(({ dictionary_value_id }) => dictionary_value_id === Number(event.currentTarget.value));
          if (entry) onChange(entry);
        }}>
        <option value="" disabled>Выберите значение</option>
        {options.map((entry) => <option key={entry.dictionary_value_id} value={entry.dictionary_value_id}>{entry.value}</option>)}
      </select>
    </label> : <>
      <p>{label}{required && <span aria-hidden="true"> *</span>}{choice && ` · ${choice.value}`}</p>
      <button type="button" className={chip} disabled={loading} onClick={open}>
        {loading ? "Загружаем…" : `Выбрать · ${label}`}
      </button>
    </>}
    {!choice && previous && <p className="mt-1">
      Ранее указано: {previous}.{required && !!options?.length && " Выберите значение заново для текущей категории."}
    </p>}
    {error && <p className="text-red-800" role="alert">{error}</p>}
    {options?.length === 0 && <p className="text-red-800" role="alert">В справочнике нет значений.</p>}
  </div>;
}

export function NewItem({ account, categories, employeeId, visible, onSettings, onBusy }: {
  account: Account;
  categories: Category[];
  employeeId: number;
  visible: boolean;
  onSettings: () => void;
  onBusy: (busy: boolean) => void;
}) {
  const activeCategories = categories.filter((row) => row.is_active !== false);
  const defaultCategoryCode = activeCategories.find(({ category_code }) => category_code === "BK")?.category_code
    ?? activeCategories[0]?.category_code ?? "";
  const editor = useDraft(employeeId, account.id, visible, defaultCategoryCode);
  const [mediaPending, setMediaPending] = useState(false);
  const [finishing, setFinishing] = useState(false);
  const [actionError, setActionError] = useState("");
  const [notice, setNotice] = useState("");
  const [numericDraft, setNumericDraft] = useState({ resetSeq: editor.resetSeq, edits: {} as NumberEdits });
  const numberEdits = numericDraft.resetSeq === editor.resetSeq ? numericDraft.edits : {};
  useEffect(() => onBusy(mediaPending || finishing), [onBusy, mediaPending, finishing]);
  useEffect(() => () => onBusy(false), [onBusy]);
  const values = {
    ...editor.draft.snapshot,
    ...(editor.item && snapshotFields(editor.item)),
    ...editor.draft.pending,
  };
  const currentCode = values.category_code ?? defaultCategoryCode;
  const category = categories.find(({ category_code }) => category_code === currentCode) ?? activeCategories[0];
  const selectableCategories = category && category.is_active === false
    ? [category, ...activeCategories]
    : activeCategories;
  const hasPages = isPrintedEdition(category?.category_code ?? "");
  const photos = editor.item?.photos ?? [];
  const unavailable = editor.loadMissing || editor.saveMissing || editor.saveTransferred;
  const locked = editor.loading || !!editor.loadError || editor.conflict || unavailable || finishing;
  const isBundle = values.is_bundle ?? false;
  const count = values.bundle_count ?? 1;
  const pageText = editor.draft.pagesText ?? (values.pages_breakdown_json ?? []).join(" + ");
  const pages = pageText.match(/\d+/g)?.map(Number) ?? [];
  const total = pages.reduce((sum, entry) => sum + entry, 0);
  const validPages = /^\s*(?:\d+(?:\s*\+\s*\d+)*\s*\+?\s*)?$/.test(pageText) && total <= largestInteger;
  const pagesReadOnly = isBundle && validPages && pages.length > 0;
  const chips = values.defect_chips_json ?? [];
  const sizes = category?.size_presets_json ?? [];
  const prices = category?.price_presets_json ?? [];
  const price = values.price;
  const overrides = account.profile_overrides_json?.[category?.category_code ?? ""];
  const printFormKey = `${editor.resetSeq}/${category?.category_code}`;
  const item = editor.item;
  const dictionaryItemId = visible && hasPages && !editor.loading && !editor.loadError
    && !editor.draft.pending.category_code && item?.category_code === category?.category_code ? item?.id : undefined;
  // The server resolves the actual Ozon pair. Discard its previous options if the inputs to that resolution change.
  const pairInputs = JSON.stringify([
    category?.ozon_category_id, category?.ozon_type_id, category?.epoch_rules_json, category?.subtype_profiles_json,
    overrides?.ozon_category_id, overrides?.ozon_type_id, overrides?.epoch_rules_json, overrides?.subtype_profiles_json,
    item?.book_details?.year, item?.field_meta_json.year !== undefined,
    item?.extra_attributes_json?.subtype, item?.extra_attributes_json?.edition_epoch,
  ]);
  const dictionaryTarget = useMemo(() => dictionaryItemId ? { itemId: dictionaryItemId, accountId: account.id } : null,
    [dictionaryItemId, account.id, printFormKey, pairInputs]);
  const prepareDictionaryDraft = item ? undefined : editor.preparePrintOptions;
  const savedCover = printChoice(values[coverField]);
  const savedPaper = printChoice(values[paperField]);
  const coverDictionary = usePrintDictionary(dictionaryTarget, printFormKey, 9356, !!savedCover, prepareDictionaryDraft);
  const paperDictionary = usePrintDictionary(dictionaryTarget, printFormKey, 10755, !!savedPaper, prepareDictionaryDraft);
  const printOptions = { [coverField]: coverDictionary.options, [paperField]: paperDictionary.options };
  const priceSetting = <K extends "price_min" | "price_max" | "price_must_end_with">(key: K): Category[K] =>
    overrides && Object.hasOwn(overrides, key) ? overrides[key] as Category[K] : category?.[key];
  const min = priceSetting("price_min");
  const max = priceSetting("price_max");
  const ending = priceSetting("price_must_end_with");
  const missingFields = category ? missingIntakeFields(category, account, values, printOptions) : [];
  const requiredFields = category ? requiredIntakeFields(category, account) : [];
  const required = (key: string) => requiredFields.some(([field]) => field === key);
  const missing = (key: string) => missingFields.some(([field]) => field === key);
  const priceHints: string[] = [];
  if (price != null) {
    if (min != null && price < min) priceHints.push(`Рекомендуемая цена от ${min} ₽.`);
    if (max != null && price > max) priceHints.push(`Рекомендуемая цена до ${max} ₽.`);
    if (ending && !String(price).endsWith(ending)) priceHints.push(`Рекомендуем окончание на ${ending}.`);
  }

  function clearNumberEdits(...fields: NumericField[]) {
    setNumericDraft((current) => {
      if (current.resetSeq !== editor.resetSeq || !fields.some((field) => current.edits[field])) return current;
      const edits = { ...current.edits };
      fields.forEach((field) => delete edits[field]);
      return { ...current, edits };
    });
  }

  function numberInput(field: NumericField) {
    return {
      editing: numberEdits[field],
      onBlur() {
        if (!numberEdits[field]?.error) clearNumberEdits(field);
      },
      onEdit(edit: NumberEdit, value: number | null) {
        setNumericDraft((current) => ({
          resetSeq: editor.resetSeq,
          edits: { ...(current.resetSeq === editor.resetSeq ? current.edits : {}), [field]: edit },
        }));
        if (!edit.error && (field !== "bundle_count" || value != null)) editor.edit({ [field]: value });
      },
    };
  }

  function editPages(text: string) {
    const entries = text.match(/\d+/g)?.map(Number) ?? [];
    const sum = entries.reduce((result, value) => result + value, 0);
    if (!/^\s*(?:\d+(?:\s*\+\s*\d+)*\s*\+?\s*)?$/.test(text) || sum > largestInteger) {
      editor.edit({}, text);
      return;
    }
    if (entries.length) clearNumberEdits("pages");
    editor.edit({ pages_breakdown_json: entries.length ? entries : null, pages: entries.length ? sum : null }, text);
  }

  async function finish(recognize: boolean) {
    if (!canFinish || (recognize && !editor.item?.photos_hash)) return;
    setFinishing(true);
    setActionError("");
    setNotice("");
    try {
      await editor.next(recognize);
      setNotice(recognize ? "Карточка поставлена в очередь распознавания." : "Черновик сохранён.");
      window.scrollTo(0, 0);
    } catch (error) {
      setActionError(message(error));
    } finally {
      setFinishing(false);
    }
  }

  function applySize(preset: Schema["SizePreset"]) {
    const { length_mm, width_mm, height_mm, weight_g } = preset;
    const fields: NumericField[] = ["length_mm", "width_mm", "height_mm"];
    if (weight_g != null) fields.push("weight_g");
    clearNumberEdits(...fields);
    editor.edit({ length_mm, width_mm, height_mm, ...(weight_g == null ? {} : { weight_g }) });
  }

  const hasNumericError = numberEdits.price?.error || measurements.some(([field]) => numberEdits[field]?.error)
    || (hasPages && !pagesReadOnly && numberEdits.pages?.error) || (isBundle && numberEdits.bundle_count?.error);
  const canFinish = !locked && !mediaPending && !missingFields.length && !hasNumericError && (!isBundle || !hasPages || validPages)
    && Boolean(editor.draft.id || editor.draft.createId || Object.keys(editor.draft.pending).length);
  const hasStoredPages = Boolean(pageText || values.pages_breakdown_json?.length);

  function toggleBundle(bundled: boolean) {
    if (bundled) {
      editor.edit({ is_bundle: true, bundle_count: Math.max(count, 2) });
      return;
    }
    clearNumberEdits("bundle_count");
    editor.edit(
      {
        is_bundle: false,
        bundle_count: 1,
        ...(hasStoredPages ? { pages_breakdown_json: null, pages: values.pages ?? null } : {}),
      },
      hasStoredPages ? "" : editor.draft.pagesText,
    );
  }

  return <main data-intake className="mx-auto max-w-[42rem] px-3 pb-4 pt-4 sm:px-6 sm:pt-6">
    <div className="mb-3 flex items-center justify-between gap-1.5">
      <h1 className="text-[1.65rem] font-bold leading-tight tracking-tight">Новый товар</h1>
      <button type="button" className={chip} onClick={onSettings}>Настройки</button>
    </div>
    {(notice || editor.staleNotice) && <p role="status" className="mb-3 rounded-lg bg-emerald-50 p-3 text-sm text-emerald-900">
      {notice || editor.staleNotice}
    </p>}
    {editor.loading && <p role="status" className="mb-3 text-sm">Загружаем черновик…</p>}
    {editor.loadError && <div className="mb-3 flex flex-wrap items-center gap-2">
      <p role="alert" className="text-sm text-red-800">{editor.loadError}</p>
      {!editor.loadMissing && <button className={chip} type="button" onClick={editor.load}>Повторить загрузку черновика</button>}
      {editor.loadMissing && <button className={chip} type="button" onClick={editor.detachAndSave}>
        Сохранить как новую карточку
      </button>}
      <button className={chip} type="button" onClick={() => editor.reset()}>Начать новый черновик</button>
    </div>}
    {!editor.hasDraft && editor.recoveries.length > 0 && <details className="mb-3 rounded-xl border border-slate-200 bg-white p-3 text-sm">
      <summary className="cursor-pointer font-medium">Черновики из других вкладок</summary>
      <ul className="mt-2 space-y-2">
        {editor.recoveries.map(({ key, draft }) => {
          const code = draft.pending.category_code ?? draft.snapshot?.category_code ?? defaultCategoryCode;
          const label = labels[code] ?? categories.find((row) => row.category_code === code)?.display_name ?? "Черновик";
          return <li key={key}>
            <button type="button" className={chip} onClick={() => editor.recover(key)}>
              Открыть · {label}
              {draft.editedAt ? ` · ${new Date(draft.editedAt).toLocaleString("ru-RU")}` : ""}
            </button>
          </li>;
        })}
      </ul>
    </details>}
    {!category ? <p>Добавьте профиль категории в настройках.</p> : <>
      <fieldset disabled={locked} className="grid min-w-0 gap-3">
        <div className="flex items-center gap-3 rounded-xl border border-slate-200 bg-white px-3 py-2">
          <label htmlFor="intake-category" className="text-sm font-semibold">Категория</label>
          <select id="intake-category" className="min-h-11 min-w-0 grow rounded-lg border border-slate-300 bg-white px-2 text-base"
            value={category.category_code} onChange={(event) => {
              const category_code = event.target.value;
              if (!isPrintedEdition(category_code)) clearNumberEdits("pages");
              editor.edit({ category_code });
            }}>
            {selectableCategories.map((row) => <option value={row.category_code} key={row.category_code}>
              {(labels[row.category_code] ?? row.display_name) + (row.is_active === false ? " (отключена)" : "")}
            </option>)}
          </select>
        </div>
        <Photos key={editor.resetSeq} photos={photos} itemId={editor.item?.id} hint={angles[category.category_code] ?? "Снимите товар со всех сторон и отдельно покажите дефекты."}
          limit={isBundle ? category.max_photos_bundle : category.max_photos_single} locked={locked}
          upload={editor.upload} changePhoto={editor.changePhoto} movePhoto={editor.movePhoto}
          photoTargets={editor.photoTargets} openMovedDraft={editor.openMovedDraft} onPending={setMediaPending} />
        <section className={panel} aria-labelledby="intake-dimensions">
          <h2 id="intake-dimensions" className="text-lg font-semibold">Габариты и вес</h2>
          <p className="text-sm text-slate-600">{isBundle ? "Измерьте весь комплект без упаковки." : "Введите замеры без упаковки."}</p>
          {sizes.length > 0 && <div className="flex flex-wrap gap-2" aria-label="Пресеты размеров">
            {sizes.map((preset, index) => <button type="button" className={chip}
              key={index} onClick={() => applySize(preset)}>{preset.name}</button>)}
          </div>}
          <div className="grid grid-cols-2 gap-x-2 gap-y-3 sm:grid-cols-4">
            {measurements.map(([key, label]) => <NumberField key={key} label={label} value={values[key]}
              required={required(key)} missing={missing(key)} {...numberInput(key)} />)}
          </div>
        </section>
        <section className={panel} aria-labelledby="intake-price">
          <h2 id="intake-price" className="text-lg font-semibold">Цена</h2>
          <NumberField label="Цена, ₽" value={price} required={required("price")} missing={missing("price")}
            {...numberInput("price")} />
          {prices.length > 0 && <div className="flex flex-wrap gap-2" aria-label="Пресеты цены">
            {prices.map((preset, index) => <button type="button" className={chip} key={index}
              aria-pressed={preset === price} onClick={() => {
                clearNumberEdits("price");
                editor.edit({ price: preset });
              }}>{preset} ₽</button>)}
          </div>}
          {priceHints.length > 0 && <p role="status" className="rounded-lg bg-amber-50 p-2 text-sm text-amber-900">{priceHints.join(" ")}</p>}
        </section>
        {hasPages && <section className={panel} aria-labelledby="intake-print">
          <h2 id="intake-print" className="text-lg font-semibold">Печатное издание</h2>
          <div className="grid gap-3 sm:grid-cols-2">
            <PrintField label="Тип обложки" choice={confirmedPrintChoice(coverField, values, coverDictionary.options)}
              previous={values.binding} required={required(coverField)}
              dictionary={coverDictionary}
              onChange={(choice) => editor.edit({ binding: choice.value, [coverField]: printChoice(choice) })} />
            <PrintField label="Тип бумаги в книге" choice={confirmedPrintChoice(paperField, values, paperDictionary.options)}
              previous={savedPaper?.value} required={required(paperField)} dictionary={paperDictionary}
              onChange={(choice) => editor.edit({ [paperField]: printChoice(choice) })} />
            <NumberField label="Количество страниц" value={values.pages}
              required={required("pages")} missing={missing("pages")}
              readOnly={pagesReadOnly} {...numberInput("pages")} />
          </div>
        </section>}
        <section className={panel} aria-labelledby="intake-defects">
          <h2 id="intake-defects" className="text-lg font-semibold">
            Дефекты{required("defect_chips_json") && <span aria-hidden="true"> *</span>}
          </h2>
          <div role="group" aria-labelledby="intake-defects" aria-invalid={missing("defect_chips_json")}
            className="flex flex-wrap gap-2">
            {[...new Set([...(category.defect_chips_json ?? []), ...chips])].map((defect) => <button type="button" key={defect} className={chip}
              aria-pressed={chips.includes(defect)} onClick={() => editor.edit({
                defect_chips_json: chips.includes(defect) ? chips.filter((value) => value !== defect) : [...chips, defect],
              })}>{defect}</button>)}
          </div>
          <label className="block text-sm font-medium text-slate-700">
            Примечание о дефектах{required("defect_notes") && <span aria-hidden="true"> *</span>}
            <textarea className={`${input} py-2`} rows={2} placeholder="Например, надрыв на задней обложке"
              aria-required={required("defect_notes")} aria-invalid={missing("defect_notes")}
              value={values.defect_notes ?? ""} onChange={(event) => editor.edit({ defect_notes: event.target.value || null })} />
          </label>
        </section>
        <section className={panel} aria-label="Комплект">
          <label className="flex min-h-11 items-center justify-between gap-3 text-lg font-semibold">
            <span>Комплект{isBundle ? ` (${count} шт.)` : ""}</span>
            <input type="checkbox" role="switch" className="h-6 w-6 accent-blue-700" checked={isBundle}
              onChange={(event) => toggleBundle(event.target.checked)} />
          </label>
          {isBundle && <>
            <NumberField label="Количество, шт." value={count} minimum={2}
              {...numberInput("bundle_count")} />
            {hasPages && <>
              <label className="block text-sm font-medium text-slate-700">Страницы по томам
                <input className={input} placeholder="128 + 96 + 112" value={pageText}
                  aria-invalid={!validPages} aria-describedby="intake-pages-total" onChange={(event) => editPages(event.target.value)} />
              </label>
              <p id="intake-pages-total" role="status" className={validPages ? "text-sm text-slate-700" : "text-sm text-red-800"}>
                {validPages ? `Всего страниц — ${total}` : "Укажите число страниц каждого тома через знак +."}
              </p>
            </>}
          </>}
        </section>
      </fieldset>
      <footer className="sticky bottom-0 z-[2] mt-3 space-y-2 border-t border-slate-200 bg-slate-50/95 pt-2.5 pb-[max(.5rem,env(safe-area-inset-bottom))] backdrop-blur">
        {editor.storageError && <p role="alert" className="text-sm text-amber-900">Браузер не смог сохранить локальную копию правок.</p>}
        {editor.saveError && <div className="flex flex-wrap items-center gap-2">
          <p role="alert" className="text-sm text-red-800">{editor.saveError}</p>
          {editor.saveMissing || editor.saveTransferred ? <>
            <button type="button" className={chip} onClick={editor.detachAndSave}>Сохранить как новую карточку</button>
            <button type="button" className={chip} onClick={() => editor.reset()}>Начать новый черновик</button>
          </> : <button type="button" className={chip} onClick={() => void editor.saveChanges(editor.conflict)}>
            {editor.conflict ? "Сохранить мои правки" : "Повторить сохранение"}
          </button>}
        </div>}
        {actionError && <p role="alert" className="text-sm text-red-800">{actionError}</p>}
        {missingFields.length > 0 && <p role="status" className="rounded-lg bg-amber-50 p-2 text-sm text-amber-950">
          Заполните обязательные поля · {missingFields.map(([, label]) => label).join(" · ")}
        </p>}
        <div className="flex min-h-6 items-center justify-between gap-2 text-xs text-slate-600">
          <span role="status">{editor.saving ? "Сохраняем…" : editor.saveError ? "Правки ожидают отправки"
            : editor.item ? "Черновик сохранён" : "Черновик появится после первых правок"}</span>
          {mediaPending && <span>Фото в очереди</span>}
        </div>
        <button type="button" className="min-h-12 w-full rounded-xl bg-blue-800 px-3 font-semibold text-white hover:bg-blue-900 disabled:bg-slate-300 disabled:text-slate-700"
          disabled={!canFinish || !editor.item?.photos_hash} onClick={() => void finish(true)}>
          {finishing ? "Сохраняем карточку…" : "Распознать и следующая"}
        </button>
        <button type="button" className="min-h-10 w-full rounded-lg px-3 text-sm font-medium text-slate-700 hover:bg-slate-200 disabled:opacity-50"
          disabled={!canFinish} onClick={() => void finish(false)}>Сохранить и следующая</button>
      </footer>
    </>}
  </main>;
}
