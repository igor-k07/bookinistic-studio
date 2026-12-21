import { useEffect, useState } from "react";
import type { ReactNode, Ref } from "react";
import { Field, request } from "../settings/shared";
import type { Account, Category, Schema } from "../settings/shared";
import { Publication } from "./Publication";
import { DictionaryField } from "./DictionaryField";
import { asNames, errorText, publicationInFlight, useReview, WorkspaceError, workspaceRequest } from "./review";
import type { Item, Review, ReviewSaveHandle } from "./review";
import { coverPhoto, photoUrl, statuses } from "./presentation";
import { collectUploadBlockers } from "./eligibility";
import { applyDefectMarker, defectMarkerLabel, hasDefectMarker } from "./titleDefect";

type Editor = ReturnType<typeof useReview>;
type Attribute = Schema["AttributeResponse"];
type Job = Schema["BackgroundJobResponse"];
type Mode = "keep_manual" | "reset_texts" | "annotation";
type Dictionary = Schema["DictionaryField"];
type FieldMeta = {
  status?: "green" | "yellow" | "red";
  restore_review?: boolean;
  soft_warnings?: { message?: string }[];
  warnings?: string[];
  worker_suggested?: unknown;
  catalog_conflicts?: { source: string; value: unknown }[];
  matches?: { item_id: string; banner: string }[];
};
type Overrides = Partial<Pick<Category,
  "ozon_category_id" | "ozon_type_id" | "epoch_rules_json" | "subtype_profiles_json" | "field_rules_json" |
  "defect_chips_json" | "title_rules_json" | "price_presets_json">>;

const activeJob = (job: Job | null) => job?.status === "queued" || job?.status === "running";
const nameFields = new Set(["authors_json", "translators_json", "illustrators_json"]);

const bookInputs = [
  ["authors_json", "Авторы", [105]],
  ["translators_json", "Переводчики", [112]],
  ["illustrators_json", "Иллюстраторы", [118]],
  ["publisher", "Издательство", [85, 7]],
  ["series", "Серия", [1]],
  ["binding", "Тип обложки", [9356]],
  ["language", "Язык", [4189]],
  ["genre", "Направление", [23273]],
  ["age_restriction", "Возрастное ограничение", [8862]],
] as const;
const subtypeNames: Record<string, string> = {
  CD_film: "Фильм", CS_blank_audio: "Чистая аудиокассета",
  CS_blank_video: "Чистая видеокассета", CS_vhs: "Видеокассета",
};
const statusLabel = { red: "Требует заполнения", yellow: "Нужна проверка", green: "Проверено" };
const statusColor = { red: "text-red-800", yellow: "text-amber-900", green: "text-emerald-800" };

function string(value: unknown) {
  return typeof value === "string" || typeof value === "number" ? String(value) : "";
}

function numeric(value: string) {
  return value === "" ? null : Number(value);
}

function display(value: unknown): string {
  if (Array.isArray(value)) return value.map(display).filter(Boolean).join("; ");
  if (value && typeof value === "object" && "value" in value) return display(value.value);
  return value === true ? "Да" : value === false ? "Нет" : string(value);
}

function Warn({ children }: { children: ReactNode }) {
  return <p className="rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-sm text-amber-950">{children}</p>;
}

function meta(item: Item, name: string) {
  return item.field_meta_json[name] as FieldMeta | undefined;
}

function FieldFeedback({ item, name, editor }: { item: Item; name: string; editor: Editor }) {
  const details = meta(item, name);
  const issue = item.listings.find((row) => row.error_field === name)?.publication_error;
  if (issue) return <p className="text-sm font-semibold text-red-800">{issue}</p>;
  if (!details) return null;
  return <div className="space-y-1 text-sm">
    {details.status && <p className={statusColor[details.status]}>{statusLabel[details.status]}</p>}
    {details.restore_review && <p className="text-amber-900">Сверьте с экземпляром перед восстановлением</p>}
    {details.soft_warnings?.map(({ message }, index) => <p key={index}>{message}</p>)}
    {details.warnings?.map((message, index) => <p key={index}>{message}</p>)}
    {details.catalog_conflicts?.map(({ source, value }, index) => <Warn key={index}>
      В каталоге {source} указано «{display(value)}»
    </Warn>)}
    {Object.hasOwn(details, "worker_suggested") && <button className="plain-button" type="button"
      onClick={() => editor.update({ [name]: details.worker_suggested }, [name])}>Вернуть вариант ИИ</button>}
  </div>;
}

function epochName(range: Schema["EpochRange"]) {
  const { min_year: min, max_year: max } = range;
  if (min != null && max != null) return `${min}–${max}`;
  if (min != null) return `С ${min} года`;
  if (max != null) return `До ${max} года включительно`;
  return "Все годы";
}

function pair(target: Schema["OzonTarget"]) {
  return `${target.ozon_category_id}:${target.ozon_type_id}`;
}

export function resolveOzonTarget({
  profile,
  overrides,
  year,
  edition,
  subtype,
}: {
  profile?: Category;
  overrides?: Overrides;
  year: unknown;
  edition: string;
  subtype: string;
}): Schema["OzonTarget"] | undefined {
  const epochs = overrides?.epoch_rules_json ?? profile?.epoch_rules_json;
  const subtypes = overrides?.subtype_profiles_json ?? profile?.subtype_profiles_json ?? {};
  const fallbackCategoryId = overrides?.ozon_category_id ?? profile?.ozon_category_id;
  const fallbackTypeId = overrides?.ozon_type_id ?? profile?.ozon_type_id;
  const fallbackTarget = fallbackCategoryId != null && fallbackTypeId != null
    && fallbackCategoryId > 0 && fallbackTypeId > 0
    ? { ozon_category_id: fallbackCategoryId, ozon_type_id: fallbackTypeId }
    : undefined;
  return epochs?.ranges?.find((range) => edition && pair(range) === edition)
    ?? (subtype ? subtypes[subtype] : undefined)
    ?? epochs?.ranges?.find((range) => typeof year === "number" && (range.min_year == null || year >= range.min_year)
      && (range.max_year == null || year <= range.max_year))
    ?? epochs?.default
    ?? fallbackTarget;
}

function savedText(raw: unknown, attr?: Attribute) {
  if (!attr) return raw;
  if (attr.is_collection) return String(raw).split(/\r?\n/).map((text) => text.trim()).filter(Boolean);
  if (/^(integer|decimal|number|float)$/i.test(attr.attr_type) && !attr.dictionary_id && raw !== "") return Number(raw);
  return raw;
}

function hasIsbn(value: string) {
  const clean = value.replace(/[^\dXx]/g, "");
  return /^(97[89]\d{10}|\d{9}[\dXx])$/.test(clean);
}

export function ReviewCard({ id, account, categories, accounts, employeeId, reviewRef, onBack, onOpen, onMoved, onClone, onTrash }: {
  id: string;
  account: Account;
  categories: Category[];
  accounts: Account[];
  employeeId: number;
  reviewRef: Ref<ReviewSaveHandle>;
  onBack: () => void;
  onOpen: (id: string) => void;
  onMoved: (accountId: number, itemId: string) => void;
  onClone: (item: Item, editor: Editor) => ReactNode;
  onTrash: () => void;
}) {
  function targetForItem(currentItem: Item) {
    const itemProfile = categories.find((row) => row.category_code === currentItem.category_code);
    const itemOverrides = (account.profile_overrides_json?.[currentItem.category_code] ?? {}) as Overrides;
    return resolveOzonTarget({
      profile: itemProfile,
      overrides: itemOverrides,
      year: currentItem.book_details?.year,
      edition: string(currentItem.extra_attributes_json?.edition_epoch),
      subtype: string(currentItem.extra_attributes_json?.subtype),
    });
  }
  const editor = useReview(
    id,
    account.id,
    employeeId,
    reviewRef,
    (currentItem) => Boolean(targetForItem(currentItem)),
    targetForItem,
  );
  const { item } = editor;
  const [attributes, setAttributes] = useState<{ pair: string; rows: Attribute[] }>({ pair: "", rows: [] });
  const [attributeError, setAttributeError] = useState("");
  const [actionError, setActionError] = useState("");
  const [action, setAction] = useState("");
  const [destination, setDestination] = useState("");
  const [confirm, setConfirm] = useState<{ mode: Mode; repeat: boolean } | null>(null);
  const [job, setJob] = useState<Job | null>(null);
  const [confirmRestore, setConfirmRestore] = useState<string | null>(null);
  const [confirmTrash, setConfirmTrash] = useState(false);
  const [pagesText, setPagesText] = useState<string>();
  const [namesText, setNamesText] = useState<{ field: string; value: string }>();
  const [savedJobCheck, setSavedJobCheck] = useState(false);

  const categoryCode = string(editor.value("category_code"));
  const profile = categories.find((category) => category.category_code === categoryCode);
  const overrides = (account.profile_overrides_json?.[categoryCode] ?? {}) as Overrides;
  const epochs = overrides.epoch_rules_json ?? profile?.epoch_rules_json;
  const subtypes = overrides.subtype_profiles_json ?? profile?.subtype_profiles_json ?? {};
  const year = editor.value("year");
  const edition = string(editor.value("extra_attributes_json.edition_epoch"));
  const subtype = string(editor.value("extra_attributes_json.subtype"));
  const dictionaryReview = item?.field_meta_json.dictionaries as Review | undefined;
  const pairPending = ["category_code", "year", "extra_attributes_json.edition_epoch", "extra_attributes_json.subtype"]
    .some((name) => Object.hasOwn(editor.pending?.fields ?? {}, name));
  const target = resolveOzonTarget({ profile, overrides, year, edition, subtype });
  const hasOzonTarget = Boolean(target);
  const review = !pairPending
    && dictionaryReview?.account_id === account.id
    && target
    && pair(dictionaryReview) === pair(target)
    ? dictionaryReview
    : undefined;
  const scope = target && pair(target);
  const activeCategories = categories.filter((row) => row.is_active !== false);
  const selectableCategories = profile && profile.is_active === false
    ? [profile, ...activeCategories]
    : activeCategories;
  const attrs = attributes.pair === scope ? attributes.rows : [];
  const ruleLayers = [
    overrides.epoch_rules_json?.field_rules_by_pair?.[scope ?? ""], overrides.field_rules_json,
    profile?.epoch_rules_json?.field_rules_by_pair?.[scope ?? ""], profile?.field_rules_json,
  ];

  useEffect(() => {
    if (!scope) return;
    const controller = new AbortController();
    setAttributeError("");
    void request<Attribute[]>(`/attributes/${scope.replace(":", "/")}`, { signal: controller.signal }).then(
      (rows) => { if (!controller.signal.aborted) setAttributes({ pair: scope, rows }); },
      (failure) => { if (!controller.signal.aborted) setAttributeError(errorText(failure)); },
    );
    return () => controller.abort();
  }, [scope]);

  useEffect(() => {
    const controller = new AbortController();
    void workspaceRequest<Schema["BackgroundJobListResponse"]>(
      `/jobs?item_id=${id}&account_id=${account.id}&job_type=recognize_item&limit=1`,
      "GET", undefined, controller.signal,
    ).then(({ items }) => { if (!controller.signal.aborted) setJob((current) => current ?? items[0] ?? null); })
      .catch(() => undefined).finally(() => { if (!controller.signal.aborted) setSavedJobCheck(true); });
    return () => controller.abort();
  }, [account.id, id]);

  const jobId = activeJob(job) ? job!.id : undefined;
  useEffect(() => {
    if (jobId === undefined) return;
    const controller = new AbortController();
    let timer: number;
    async function poll() {
      try {
        const next = await workspaceRequest<Job>(`/jobs/${jobId}`, "GET", undefined, controller.signal);
        if (controller.signal.aborted) return;
        setJob(next);
        if (!activeJob(next)) {
          await editor.refreshAfterJob();
          return;
        }
      } catch (failure) {
        if (controller.signal.aborted) return;
        setActionError(errorText(failure));
      }
      timer = window.setTimeout(() => void poll(), 1200);
    }
    timer = window.setTimeout(() => void poll(), 700);
    return () => { controller.abort(); window.clearTimeout(timer); };
    // Only the active job ID defines this polling session. The editor uses live refs.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [jobId]);

  function perform(name: string, operation: () => Promise<unknown>) {
    setAction(name);
    setActionError("");
    void operation().catch((failure) => setActionError(errorText(failure))).finally(() => setAction(""));
  }

  function recognize(mode: Mode, repeat = false) {
    setConfirm(null);
    perform("recognize", async () => {
      try {
        await editor.run(async () => {
          const suffix = repeat ? "&repeat=true" : "";
          const next = await workspaceRequest<Job>(
            `/items/${id}/recognize?expected_account_id=${account.id}&mode=${mode}${suffix}`, "POST",
          );
          setJob(next);
        });
      } catch (failure) {
        if (failure instanceof WorkspaceError && failure.status === 409
          && (failure.detail as { reason?: string } | null)?.reason === "already_recognized") {
          setConfirm({ mode, repeat: true });
        } else throw failure;
      }
    });
  }

  function transfer() {
    perform("transfer", () => editor.run(async () => {
      const moved = await workspaceRequest<Item>(`/items/${id}/transfer`, "POST", { target_account_id: Number(destination) });
      onMoved(Number(destination), moved.id);
    }));
  }

  function prepareRestore(targetId: string) {
    perform("restore", async () => {
      const restored = await editor.run(() => workspaceRequest<Item>(`/items/${id}/prepare-restore`, "POST", {
        account_id: account.id, target_item_id: targetId, base_version: editor.latest()!.version,
      }));
      onOpen(restored.id);
    });
  }

  const saveError = editor.saveError && <div className="notice error" role="alert">
    {editor.conflict ? "Эти поля изменили в другом редакторе." : editor.saveError} Сохранение на сервере не подтверждено.
    {!editor.storageError && " Правки сохранены в локальном буфере."}
    <button className="plain-button ml-2" type="button" onClick={() => editor.retry()}>Повторить сохранение</button>
    {editor.conflict && <button className="plain-button ml-2" type="button" onClick={() => editor.retry(true)}>Сохранить мои правки поверх текущих</button>}
  </div>;
  const storageError = editor.storageError && <p className="notice error" role="alert">Локальный буфер недоступен. Дождитесь сохранения перед закрытием карточки.</p>;

  if (editor.loading) return <p role="status">Загружаем карточку…</p>;
  if (!item) return <section className="settings-panel">
    <p role="alert">{editor.loadError}</p>{saveError}{storageError}<div className="flex gap-2">
      <button className="secondary" type="button" onClick={editor.load}>Повторить</button>
      <button className="secondary" type="button" onClick={onBack}>Закрыть карточку</button>
    </div>
  </section>;

  const listing = item.listings.find(({ account_id }) => account_id === account.id);
  const draft = listing?.ozon_status === "draft" && listing.ozon_product_id == null;
  const flight = publicationInFlight(item);
  const disabled = Boolean(action) || flight;
  const checking = editor.checking || editor.saving || Boolean(editor.pending) || disabled;
  const paper = categoryCode === "BK" || categoryCode === "MG";
  const recognition = meta(item, "recognition");
  const photos = item.photos.filter((photo) => photo.photo_role !== "ozon_remote");
  const cover = coverPhoto(item);
  const isbn = string(editor.value("isbn_formatted") || editor.value("isbn_clean"));
  const canRecognize = ["draft", "review", "error", "recognizing"].includes(item.workflow_status);
  const recognitionUnavailable = disabled || !savedJobCheck || activeJob(job) || !canRecognize;
  const prices = overrides.price_presets_json ?? profile?.price_presets_json ?? [];
  const chips = overrides.defect_chips_json ?? profile?.defect_chips_json ?? [];
  const activeChips = asNames(editor.value("defect_chips_json"));
  const visibleChips = [...new Set([...chips, ...activeChips])];
  const titleField = item.manual_locks_json.includes("title") ? "title" : "base_title";
  const title = string(editor.value(titleField) ?? (titleField === "base_title" && !Object.hasOwn(editor.pending?.fields ?? {}, "base_title") ? item.title : ""));
  const titleRules = overrides.title_rules_json ?? profile?.title_rules_json;
  const defectLabel = defectMarkerLabel(titleRules);
  const pendingFields = editor.pending?.fields ?? {};
  const defects = Object.hasOwn(pendingFields, "has_defect")
    ? Boolean(pendingFields.has_defect)
    : (Object.hasOwn(pendingFields, "defect_chips_json") || Object.hasOwn(pendingFields, "defect_notes"))
      ? Boolean(activeChips.length || string(editor.value("defect_notes")).trim())
      : Boolean(editor.value("has_defect"));
  const titleWithDefect = titleField === "base_title"
    ? applyDefectMarker(title, defects, titleRules) : title.trim();
  const breakdown = editor.value("pages_breakdown_json") as number[] | null;
  const pagesInput = pagesText ?? breakdown?.join(" + ") ?? "";
  const parts = pagesInput.trim() ? pagesInput.trim().split(/\s*[+,;]\s*/) : [];
  const validPages = parts.every((part) => /^\d+$/.test(part))
    && parts.reduce((total, part) => total + Number(part), 0) <= 2147483647;
  const hidden: ReactNode[] = [];
  const renderedAttr = new Set<number>([4180, 4182, 4184, 4191]);

  function input(name: string, label: string, kind: "text" | "number" | "names" | "multiline" = "text", min = 0, max = 2147483647) {
    const value = editor.value(name);
    return <div key={name} className="space-y-1.5">
      <Field label={label}>
        {kind === "names" || kind === "multiline" ? <textarea rows={kind === "names" ? 2 : 4}
          value={kind === "names" ? (namesText?.field === name ? namesText.value : asNames(value).join("\n")) : string(value)}
          onBlur={() => { if (kind === "names") setNamesText(undefined); }}
          onChange={(event) => {
            const text = event.target.value;
            if (kind === "names") setNamesText({ field: name, value: text });
            editor.update({ [name]: kind === "names" ? text.split(/\r?\n/).map((part) => part.trim()).filter(Boolean) : text || null });
          }} />
          : <input type={kind} min={kind === "number" ? min : undefined} max={kind === "number" ? max : undefined}
            value={string(value)} onChange={(event) => {
              const next = event.target.value;
              if (kind === "number" && next !== "" && (!Number.isInteger(Number(next)) || Number(next) < min || Number(next) > max)) return;
              editor.update({ [name]: kind === "number" ? numeric(next) : next || null });
            }} />}
      </Field>
      <FieldFeedback item={item!} name={name} editor={editor} />
    </div>;
  }

  function dictionaryInput(attributeId: number, name: string, label: string, control: ReactNode, field?: Dictionary) {
    const attr = attrs.find(({ attribute_id }) => attribute_id === attributeId);
    const fromDictionary = Boolean(attr?.dictionary_id);
    const list = nameFields.has(name) || Boolean(attr?.is_collection);
    const maxValues = attr?.max_value_count ?? 0;
    const canAdd = !maxValues || (field?.values.length ?? 0) < maxValues;
    const fixed = field?.values.some(({ reason }) => reason === "constant" || reason === "invalid_constant");
    const invalid = field?.values.some(({ reason }) => reason === "invalid_constant");
    const hiddenConstant = fixed && !invalid && ruleLayers
      .map((rules) => rules?.[String(attributeId)]?.hide_constant ?? rules?.[name]?.hide_constant)
      .find((hide) => hide !== undefined);
    const compose = <div className="space-y-2" key={attributeId}>
      {listing?.error_field === name && <p className="text-sm text-red-800">{listing.publication_error}</p>}
      {fixed || fromDictionary || !control
        ? <p className="text-sm font-semibold">{label}{field?.required && " · обязательно"}</p> : control}
      <DictionaryField field={field} name={label} attributeId={attributeId} dictionaryId={attr?.dictionary_id ?? 0}
        scope={scope ?? ""} searchPath={`/dictionaries/${id}/search?account_id=${account.id}`}
        locked={checking || !review} onVerify={() => perform("verify", () => editor.verify(attributeId))}
        addValue={fromDictionary && list && canAdd}
        onRemove={fromDictionary && (list || !field?.required) ? (index) => {
          const value = editor.value(name);
          const next = list ? asNames(value).filter((_, position) => position !== index) : null;
          editor.update(attributeId === 9356 ? { binding: null, "extra_attributes_json.9356": null } : { [name]: next });
        } : undefined}
        onPick={(index, candidate, action) => editor.select(attributeId, index, candidate.dictionary_value_id, action, item!.version)} />
    </div>;
    if (hiddenConstant) { hidden.push(compose); return null; }
    return compose;
  }

  const bookControls = paper && bookInputs.map(([name, label, ids]) => {
    ids.forEach((attribute) => renderedAttr.add(attribute));
    const relevant = [...ids].filter((attribute) => review?.fields[attribute] || attrs.some(({ attribute_id }) => attribute_id === attribute));
    const primary = relevant.find((attribute) => !review?.fields[attribute]?.values.some(({ reason }) => (
      reason === "constant" || reason === "invalid_constant"
    )));
    const required = relevant.some((attribute) => review?.fields[attribute]?.required);
    const control = input(name, `${label}${required ? " · обязательно" : ""}`, nameFields.has(name) ? "names" : "text");
    if (!relevant.length) return control;
    return <div key={name} className="space-y-2">{relevant.map((attribute) => {
      const field = review?.fields[attribute];
      return dictionaryInput(attribute, name, field?.name ?? label, attribute === primary && control, field);
    })}</div>;
  });
  const dynamicIds = new Set([
    ...attrs.map((attr) => attr.attribute_id),
    ...Object.keys(review?.fields ?? {}).map(Number),
  ]);
  const orderedDynamicIds = [...dynamicIds]
    .filter((attribute) => !renderedAttr.has(attribute))
    .sort((a, b) => {
      const attrA = attrs.find(({ attribute_id }) => attribute_id === a);
      const attrB = attrs.find(({ attribute_id }) => attribute_id === b);
      const reqA = Number(Boolean(review?.fields[a]?.required ?? attrA?.is_required));
      const reqB = Number(Boolean(review?.fields[b]?.required ?? attrB?.is_required));
      return reqB - reqA || (attrA?.name ?? String(a)).localeCompare(attrB?.name ?? String(b));
    });
  const dynamic = orderedDynamicIds.flatMap((attribute) => {
    const attr = attrs.find(({ attribute_id }) => attribute_id === attribute);
    const field = review?.fields[attribute];
    if (categoryCode === "BK" && !field && !attr?.dictionary_id) return [];
    const key = `extra_attributes_json.${attribute}`;
    const name = field?.name ?? attr?.name ?? String(attribute);
    const value = editor.value(key);
    const numericAttr = attr && !attr.is_collection && !attr.dictionary_id && /^(integer|decimal|number|float)$/i.test(attr.attr_type);
    const required = field?.required ?? attr?.is_required;
    const label = `${name}${required ? " · обязательно" : ""}`;
    const control = <div className="space-y-1.5">
      <Field label={label}>
        {attr?.is_collection ? <textarea rows={2} value={Array.isArray(value) ? value.map(display).join("\n") : string(value)}
          onChange={(event) => editor.update({ [key]: event.target.value.split("\n") })} />
          : /^bool/i.test(attr?.attr_type ?? "") && !attr?.dictionary_id ?
            <select value={typeof value === "boolean" ? String(value) : string(value)}
              onChange={(event) => editor.update({ [key]: event.target.value || null })}>
              <option value="">Не выбрано</option><option value="true">Да</option><option value="false">Нет</option>
            </select>
            : <input type={numericAttr ? "number" : "text"} step={numericAttr && /decimal|float/i.test(attr.attr_type) ? "any" : undefined}
              value={display(value)} onChange={(event) => editor.update({ [key]: numericAttr
                ? savedText(event.target.value, attr) : event.target.value || null })} />}
      </Field>
      <FieldFeedback item={item} name={key} editor={editor} />
    </div>;
    return [dictionaryInput(attribute, key, name, control, field)];
  });
  const titleReview = review?.fields["4180"];
  const isbnReview = review?.fields["4184"];
  const annotationReview = review?.fields["4191"];
  const annotationRequired = Boolean(annotationReview?.required ?? attrs.find(({ attribute_id }) => attribute_id === 4191)?.is_required);
  const numOrNull = (val: unknown) => typeof val === "number" && Number.isFinite(val) ? val : null;
  const uploadBlockers = collectUploadBlockers({
    hasOzonTarget,
    schemaLoaded: !hasOzonTarget || attributes.pair !== scope || attrs.length > 0,
    title: titleWithDefect,
    price: numOrNull(editor.value("price")),
    lengthMm: numOrNull(editor.value("length_mm")),
    widthMm: numOrNull(editor.value("width_mm")),
    heightMm: numOrNull(editor.value("height_mm")),
    weightG: numOrNull(editor.value("weight_g")),
    review,
  });

  return <article className="space-y-4">
    <header className="flex flex-wrap items-start justify-between gap-3">
      <div className="space-y-2">
        <button className="plain-button" type="button" onClick={onBack}>← К списку смены</button>
        <div className="flex flex-wrap items-center gap-2 text-sm text-slate-700">
          <span className="rounded-full bg-slate-200 px-2.5 py-1 font-semibold">Локально · {statuses[item.workflow_status] || item.workflow_status}</span>
          {listing?.offer_id && <span className="tabular-nums">{listing.offer_id}</span>}
          {!!item.field_meta_json.restoration && <span className="rounded-full bg-amber-100 px-2.5 py-1 font-semibold">Восстановление</span>}
          {listing?.ozon_product_id != null && Boolean(item.field_meta_json.has_unpublished_changes) &&
            <span className="rounded-full bg-indigo-100 px-2.5 py-1 font-semibold text-indigo-900">Есть невыгруженные изменения</span>}
        </div>
      </div>
      {!flight && profile?.is_active !== false && onClone(item, editor)}
    </header>
    {listing && <Publication item={item} editor={editor} account={account} onOpen={onOpen}
      unboundCategory={!hasOzonTarget}
      uploadBlockers={uploadBlockers}
      disabled={Boolean(action) || activeJob(job) || item.workflow_status === "recognizing" || !validPages}
      onBusy={(busy) => setAction(busy ? "publication" : "")} />}
    {saveError}
    {storageError}
    {actionError && <p className="notice error" role="alert">{actionError}</p>}
    <div className="flex flex-wrap items-center gap-2 text-sm text-slate-700" aria-live="polite">
      {editor.saving ? "Сохраняем изменения…" : editor.pending ? "Есть несохранённые правки" : "Изменения сохранены"}
      {editor.checking && " · Проверяем справочники Ozon…"}
    </div>
    {!!recognition?.matches?.length && <section className="settings-panel" aria-label="Совпадения в каталоге">
      {recognition.matches.map(({ item_id, banner }) => <div key={item_id} className="flex flex-wrap items-center gap-3">
        <strong>{banner}</strong>
        <button type="button" className="plain-button" onClick={() => onOpen(item_id)}>Открыть найденную карточку</button>
        {draft && banner === "Найдено в архиве" && <button className="secondary" type="button"
          disabled={disabled} onClick={() => setConfirmRestore(item_id)}>Перевести в восстановление этой архивной карточки</button>}
        {confirmRestore === item_id && <div className="w-full space-y-2">
          <Warn>Цена, дефекты и локальные фото попадут в архивную карточку. Черновик будет перемещён в корзину.</Warn>
          <div className="flex gap-2"><button type="button" className="primary" disabled={disabled}
            onClick={() => prepareRestore(item_id)}>Подтвердить перенос</button>
            <button type="button" className="secondary" onClick={() => setConfirmRestore(null)}>Отмена</button></div>
        </div>}
      </div>)}
    </section>}
    <fieldset disabled={disabled} className="min-w-0 space-y-4">
      <div className="grid items-start gap-4 xl:grid-cols-[minmax(0,1.9fr)_minmax(0,1fr)]">
        <section className="settings-panel space-y-4">
          <h3>Карточка товара</h3>
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="Категория"><select value={categoryCode} disabled={!draft} onChange={(event) => {
              editor.update({ category_code: event.target.value, "extra_attributes_json.edition_epoch": null, "extra_attributes_json.subtype": null });
            }}>{selectableCategories.map((category) => <option key={category.category_code} value={category.category_code}>
              {category.display_name}{category.is_active === false ? " (отключена)" : ""}
            </option>)}</select></Field>
            {!!epochs?.ranges?.length && <Field label="Эпоха">
              <select value={edition} onChange={(event) => editor.update({ "extra_attributes_json.edition_epoch": event.target.value || null })}>
                <option value="">Автоматически по году</option>
                {[...new Map(epochs.ranges.map((range) => [pair(range), range]))].map(([value, range]) =>
                  <option value={value} key={value}>{epochName(range)}</option>)}
              </select>
            </Field>}
            {Object.keys(subtypes).length > 0 && <Field label="Подтип">
              <select value={subtype} onChange={(event) => editor.update({ "extra_attributes_json.subtype": event.target.value || null })}>
                <option value="">Основной тип</option>
                {Object.keys(subtypes).map((key) => <option value={key} key={key}>{subtypeNames[key] || key}</option>)}
              </select>
            </Field>}
          </div>
          {dictionaryInput(4180, titleField, "Название", <div className="space-y-1">
            <Field label="Название"><input value={title} maxLength={titleField === "base_title" && defects && !hasDefectMarker(title, titleRules) ? Math.max(0, 499 - defectLabel.length) : 500}
              onChange={(event) => editor.update({ [titleField]: event.target.value || null })} /></Field>
            <p className={`text-sm tabular-nums ${[...titleWithDefect].length > 500 ? "text-red-800" : "text-slate-600"}`}>
              {[...titleWithDefect].length} / 500
            </p>
            {[...titleWithDefect].length > 500 && <Warn>Сократите название с учётом пометки о дефекте.</Warn>}
            <FieldFeedback item={item} name={titleField} editor={editor} />
            {titleField !== "title" && <FieldFeedback item={item} name="title" editor={editor} />}
          </div>, titleReview)}
          <div className="grid gap-3 sm:grid-cols-2">
            {paper && input("year", "Год издания", "number", 0, 9999)}
            {paper && input("pages", "Страницы", "number")}
            {bookControls}
            {paper && input("print_run", "Тираж", "number")}
          </div>
          <label className="settings-check"><input type="checkbox" checked={Boolean(editor.value("is_bundle"))}
            onChange={(event) => editor.update({ is_bundle: event.target.checked })} />Комплект</label>
          {Boolean(editor.value("is_bundle")) && <div className="grid gap-3 sm:grid-cols-2">
            {input("bundle_count", "Экземпляров в комплекте", "number", 1)}
            <div className="space-y-1">
              <Field label="Страницы по томам"><input placeholder="120 + 180" value={pagesInput} aria-invalid={!validPages}
                onChange={(event) => {
                  const value = event.target.value;
                  setPagesText(value);
                  const entries = value.trim() ? value.trim().split(/\s*[+,;]\s*/) : [];
                  if (entries.every((entry) => /^\d+$/.test(entry)) && entries.reduce((sum, entry) => sum + Number(entry), 0) <= 2147483647) {
                    editor.update({ pages_breakdown_json: entries.map(Number) });
                  }
                }} /></Field>
              {validPages ? <p className="text-sm text-slate-600">Сумма {parts.reduce((sum, part) => sum + Number(part), 0)} стр.</p>
                : <p className="text-sm text-red-800">Введите страницы каждого тома через «+».</p>}
            </div>
          </div>}
        </section>

        <div className="min-w-0 space-y-4">
          <section className="settings-panel space-y-3">
            <h3>Фото и распознавание</h3>
            <div className="flex flex-wrap gap-2">
              {(photos.length ? photos : cover ? [cover] : []).map((photo) => {
                const url = photoUrl(photo);
                return url && <img className="h-20 w-14 rounded border border-slate-200 object-contain" key={photo.id}
                  src={url} alt={photo.is_cover ? "Обложка" : "Фото товара"} referrerPolicy="no-referrer" />;
              })}
              {!cover && <p className="text-sm text-slate-600">Фото пока нет</p>}
            </div>
            {dictionaryInput(4184, "isbn_formatted", "ISBN", <div className="space-y-1">
              <Field label="ISBN · ввод или USB-сканер">
                <input value={isbn} maxLength={32} placeholder="978…" autoComplete="off"
                  onChange={(event) => editor.update({ isbn_formatted: event.target.value || null, isbn_clean: event.target.value || null })}
                  onKeyDown={(event) => {
                    if (event.key === "Enter" && hasIsbn(isbn) && !recognitionUnavailable) {
                      event.preventDefault();
                      recognize("keep_manual");
                    }
                  }} />
              </Field>
              <FieldFeedback item={item} name="isbn_checksum" editor={editor} />
            </div>, isbnReview)}
            <div className="flex flex-wrap gap-2">
              <button type="button" className="primary" disabled={recognitionUnavailable || (!photos.length && !hasIsbn(isbn))}
                onClick={() => recognize("keep_manual")}>{!photos.length ? "Распознать по ISBN" : "Распознать"}</button>
              <button type="button" className="secondary" disabled={recognitionUnavailable || (!photos.length && !hasIsbn(isbn))}
                onClick={() => recognize("keep_manual")}>Перераспознать с ручными правками</button>
              <button type="button" className="secondary" disabled={recognitionUnavailable || (!photos.length && !hasIsbn(isbn))}
                onClick={() => setConfirm({ mode: "reset_texts", repeat: false })}>Перераспознать со сбросом текстов</button>
              <button type="button" className="secondary" disabled={recognitionUnavailable || (!title && !editor.value("annotation_plot"))}
                onClick={() => recognize("annotation")}>Пересобрать аннотацию</button>
            </div>
            {job && <p role="status" className={job.status === "failed" ? "text-sm text-red-800" : "text-sm text-slate-600"}>
              {job.status === "queued" ? "В очереди" : job.status === "running" ? "Идёт распознавание…" :
                job.status === "done" ? "Распознавание завершено" : job.error_message || "Распознавание отменено"}
            </p>}
            {recognition?.warnings?.map((warning) => <Warn key={warning}>{warning}</Warn>)}
            {confirm && <div className="space-y-2">
              <Warn>{confirm.repeat ? "Эти исходные данные уже распознавались. Запустить повторно?" :
                "Сброс текстов позволит заменить прежние ручные тексты новым результатом. Цена и размеры сохранятся."}</Warn>
              <div className="flex gap-2">
                <button className="primary" type="button" onClick={() => recognize(confirm.mode, confirm.repeat)}>Подтвердить</button>
                <button className="secondary" type="button" onClick={() => setConfirm(null)}>Отмена</button>
              </div>
            </div>}
          </section>
          <section className="settings-panel space-y-3">
            <h3>Экземпляр</h3>
            <div className="grid gap-3 sm:grid-cols-2">
              {input("price", "Цена, ₽", "number")}
              {input("length_mm", "Длина, мм", "number", 1)}
              {input("width_mm", "Ширина, мм", "number", 1)}
              {input("height_mm", "Высота, мм", "number", 1)}
              {input("weight_g", "Вес, г", "number", 1)}
            </div>
            {!!prices.length && <div className="flex flex-wrap gap-2">{prices.map((price) =>
              <button key={price} type="button" className="secondary" onClick={() => editor.update({ price })}>{price} ₽</button>)}</div>}
            <label className="settings-check"><input type="checkbox" checked={Boolean(editor.value("dimensions_include_packaging"))}
              onChange={(event) => editor.update({ dimensions_include_packaging: event.target.checked })} />Размеры с упаковкой</label>
            <label className="settings-check"><input type="checkbox" checked={defects}
              onChange={(event) => editor.update({ has_defect: event.target.checked })} />Есть дефект</label>
            {!!visibleChips.length && <div className="flex flex-wrap gap-2">{visibleChips.map((chip) =>
              <button key={chip} type="button" className={activeChips.includes(chip) ? "primary" : "secondary"}
                aria-pressed={activeChips.includes(chip)}
                onClick={() => editor.update({ defect_chips_json: activeChips.includes(chip)
                  ? activeChips.filter((entry) => entry !== chip) : [...activeChips, chip] })}>{chip}</button>)}</div>}
            {input("defect_notes", "Заметка о дефектах", "multiline")}
          </section>
        </div>
      </div>

      <section className="settings-panel space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-3">
            <h3>Атрибуты Ozon</h3>
            {review && <span className={`text-sm font-medium ${statusColor[review.status ?? "green"]}`}>
              {statusLabel[review.status ?? "green"]}
            </span>}
          </div>
          <button type="button" className="secondary" disabled={editor.checking} onClick={() => perform("verify", () => editor.verify())}>Проверить справочники</button>
        </div>
        {editor.checkError && <p className="notice error" role="alert">{editor.checkError}</p>}
        {attributeError && <p className="notice error" role="alert">{attributeError}</p>}
        <div className="grid gap-4 sm:grid-cols-2">{dynamic}</div>
        {!!hidden.length && <details className="settings-details">
          <summary>Служебные поля</summary><div className="mt-3 grid gap-3 sm:grid-cols-2">{hidden}</div>
        </details>}
      </section>

      <section className="settings-panel space-y-3">
        <h3>Аннотация{annotationRequired && " · обязательно"}</h3>
        {input("annotation_plot", "Текст аннотации", "multiline")}
        {dictionaryInput(
          4191,
          "annotation_final",
          annotationReview?.name ?? "Аннотация",
          input("annotation_final", `Итоговая аннотация${annotationRequired ? " · обязательно" : ""}`, "multiline"),
          annotationReview,
        )}
        {item.manual_locks_json.includes("annotation_final") && <button type="button" className="plain-button"
          onClick={() => editor.update({}, ["annotation_final"])}>Применить шаблон категории</button>}
      </section>

      <section className="settings-panel space-y-2">
        <h3>Действия с карточкой</h3>
        {draft && accounts.length > 1 && <div className="flex flex-wrap items-end gap-2">
          <Field label="Кабинет назначения"><select value={destination} onChange={(event) => setDestination(event.target.value)}>
            <option value="">Выберите кабинет</option>
            {accounts.filter(({ id: accountId }) => accountId !== account.id).map((row) =>
              <option key={row.id} value={row.id}>{row.name}</option>)}
          </select></Field>
          <button type="button" className="secondary" disabled={!destination} onClick={transfer}>Перенести черновик</button>
        </div>}
        {!confirmTrash ? <button className="plain-button" type="button" onClick={() => setConfirmTrash(true)}>В корзину</button>
          : <div className="flex flex-wrap items-center gap-2">
            <p>Переместить карточку в корзину?</p>
            <button type="button" className="secondary" onClick={() => perform("trash", async () => {
              await editor.run(() => workspaceRequest(`/items/${id}`, "DELETE"));
              onTrash();
            })}>Переместить</button>
            <button type="button" className="plain-button" onClick={() => setConfirmTrash(false)}>Отмена</button>
          </div>}
      </section>
    </fieldset>
  </article>;
}
