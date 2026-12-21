import { useState } from "react";
import type { FormEvent } from "react";
import { intakeFields, intakeRuleKey } from "../intake/requirements";
import { FieldRules, SizePresets } from "./CategoryFields";
import { OzonBinding } from "./OzonBinding";
import {
  Check, Field, JsonField, Notice, Panel, formData, jsonValue, nullableNumber,
  numberValue, send, textValue, useAction,
} from "./shared";
import type { Category, Schema } from "./shared";

const defaultIntakeFieldRules: Record<string, Schema["FieldRule"]> = {
  price: { requirement: "optional", autofill: "auto", hide_constant: false, required_at_intake: true },
  length_mm: { requirement: "optional", autofill: "auto", hide_constant: false, required_at_intake: true },
  width_mm: { requirement: "optional", autofill: "auto", hide_constant: false, required_at_intake: true },
  height_mm: { requirement: "optional", autofill: "auto", hide_constant: false, required_at_intake: true },
  weight_g: { requirement: "optional", autofill: "auto", hide_constant: false, required_at_intake: true },
};

function emptyCategory(): Category {
  return {
    category_code: "",
    is_active: true,
    display_name: "",
    sku_code: "",
    sku_min_digits: 5,
    ozon_category_id: null,
    ozon_type_id: null,
    epoch_rules_json: { field_rules_by_pair: {}, ranges: [], default: null },
    subtype_profiles_json: {},
    template_image_url: "",
    packaging_mm: 10,
    packaging_g: 30,
    size_presets_json: [],
    price_presets_json: [],
    price_min: null,
    price_max: null,
    price_must_end_with: "4",
    defect_chips_json: [],
    title_rules_json: {},
    annotation_template: "",
    annotation_defect_warning: "",
    annotation_use_br: false,
    bundle_prompt_template: "",
    constants_json: {},
    fallbacks_json: {},
    field_rules_json: { ...defaultIntakeFieldRules },
    attribute_mapping_json: {},
    append_missing_attrs_to_annotation: false,
    max_photos_single: 8,
    max_photos_bundle: 15,
  };
}

export function CategoryDuplicateForm({ source, admin, onCreated, onCancel }: {
  source: Category;
  admin: boolean;
  onCreated: (category: Category) => void;
  onCancel: () => void;
}) {
  const { busy, notice, run } = useAction();

  function submit(event: FormEvent<HTMLFormElement>) {
    const data = formData(event);
    void run(async () => {
      const body: Schema["CategoryDuplicate"] = {
        category_code: textValue(data, "category_code"),
        display_name: textValue(data, "display_name"),
        sku_code: textValue(data, "sku_code"),
      };
      const created = await send<Category>(
        `/categories/${encodeURIComponent(source.category_code)}/duplicate`,
        "POST",
        body,
      );
      onCreated(created);
      return "Копия категории создана";
    });
  }

  return <form className="settings-form" onSubmit={submit}>
    <fieldset disabled={!admin || busy}>
      <Panel title={`Дублирование профиля «${source.display_name}» (${source.category_code})`}>
        <p className="settings-help">
          Будут скопированы настройки профиля, шаблоны, пресеты, правила полей и привязка Ozon.
          Счётчики артикулов, пулы Excel, история выдачи и переопределения кабинетов не копируются.
        </p>
        <div className="settings-grid">
          <Field label="Внутренний код новой категории">
            <input
              name="category_code"
              required
              maxLength={16}
              pattern="[A-Za-z0-9][A-Za-z0-9_\-]{0,15}"
              placeholder="Например: POSTER"
              autoFocus
            />
          </Field>
          <Field label="Название">
            <input name="display_name" defaultValue={`${source.display_name} (копия)`} required maxLength={120} />
          </Field>
          <Field label="Префикс артикула">
            <input name="sku_code" required placeholder="Только буквы, например PS" />
          </Field>
        </div>
      </Panel>
      {admin && <div className="settings-actions">
        <button className="primary" type="submit">{busy ? "Создаём…" : "Создать копию"}</button>
        <button className="secondary" type="button" onClick={onCancel}>Отмена</button>
      </div>}
    </fieldset>
    <Notice notice={notice} />
  </form>;
}

export function CategoryForm({ category, admin, accountId = null, skuPoolBlockers = [], onSaved, onCancel, onDuplicate }: {
  category: Category | null;
  admin: boolean;
  accountId?: number | null;
  skuPoolBlockers?: Schema["SkuMinDigitsPoolBlocker"][];
  onSaved: (category: Category) => void;
  onCancel?: () => void;
  onDuplicate?: () => void;
}) {
  const isNew = category === null;
  const initial = category ?? emptyCategory();
  const { busy, notice, run } = useAction();
  const [bindingCategoryId, setBindingCategoryId] = useState<number | null>(initial.ozon_category_id ?? null);
  const [bindingTypeId, setBindingTypeId] = useState<number | null>(initial.ozon_type_id ?? null);
  const [schemaVersion, setSchemaVersion] = useState(0);
  const [constants, setConstants] = useState<Record<string, unknown>>((initial.constants_json ?? {}) as Record<string, unknown>);
  const [fallbacks, setFallbacks] = useState<Record<string, unknown>>((initial.fallbacks_json ?? {}) as Record<string, unknown>);
  const [constantsText, setConstantsText] = useState(() => JSON.stringify(initial.constants_json ?? {}, null, 2));
  const [fallbacksText, setFallbacksText] = useState(() => JSON.stringify(initial.fallbacks_json ?? {}, null, 2));
  const [fieldRules, setFieldRules] = useState(initial.field_rules_json ?? {});
  const [sizes, setSizes] = useState((initial.size_presets_json ?? []).map((preset, key) => ({ preset, key })));
  const [priceRows, setPriceRows] = useState<{ key: number; price: number | null }[]>(
    () => (initial.price_presets_json ?? []).map((price, key) => ({ key, price })),
  );

  function updateConstants(next: Record<string, unknown>) {
    setConstants(next);
    setConstantsText(JSON.stringify(next, null, 2));
  }

  function updateFallbacks(next: Record<string, unknown>) {
    setFallbacks(next);
    setFallbacksText(JSON.stringify(next, null, 2));
  }

  const titleRules = (initial.title_rules_json ?? {}) as Record<string, unknown>;
  const defaultDefectLabel = typeof titleRules.defect_suffix === "string" ? titleRules.defect_suffix : "";
  const defaultDefectPosition = titleRules.defect_position === "prefix" ? "prefix" : "suffix";

  function toggleStatus() {
    if (!category) return;
    const nextActive = !category.is_active;
    void run(async () => {
      const updated = await send<Category>(
        `/categories/${encodeURIComponent(category.category_code)}/status`,
        "PATCH",
        { is_active: nextActive } satisfies Schema["CategoryStatusUpdate"],
      );
      onSaved(updated);
      return nextActive
        ? "Категория снова включена и доступна для новых товаров"
        : "Категория отключена. Существующие карточки, черновики, история и пулы сохранены";
    });
  }

  function save(event: FormEvent<HTMLFormElement>) {
    const data = formData(event);
    void run(async () => {
      const nextTitleRules: Record<string, unknown> = { ...titleRules };
      const defectLabel = textValue(data, "defect_suffix");
      if (defectLabel) nextTitleRules.defect_suffix = defectLabel;
      else delete nextTitleRules.defect_suffix;
      const defectPosition = textValue(data, "defect_position") === "prefix" ? "prefix" : "suffix";
      if (defectPosition === "prefix") nextTitleRules.defect_position = "prefix";
      else delete nextTitleRules.defect_position;

      const ozonCategoryId = data.has("ozon_category_id")
        ? nullableNumber(data, "ozon_category_id")
        : bindingCategoryId;
      const ozonTypeId = data.has("ozon_type_id")
        ? nullableNumber(data, "ozon_type_id")
        : bindingTypeId;
      if ((ozonCategoryId == null) !== (ozonTypeId == null)) {
        throw new Error("Укажите одновременно ID категории и ID типа Ozon или оставьте оба поля пустыми");
      }

      const nextConstants = data.has("constants_json")
        ? jsonValue<Schema["CategoryValues"]["constants_json"]>(data, "constants_json", "Константы")
        : constants as Schema["CategoryValues"]["constants_json"];
      const nextFallbacks = data.has("fallbacks_json")
        ? jsonValue<Schema["CategoryValues"]["fallbacks_json"]>(data, "fallbacks_json", "Заглушки")
        : fallbacks as Schema["CategoryValues"]["fallbacks_json"];

      const body: Schema["CategoryValues"] = {
        is_active: initial.is_active,
        display_name: textValue(data, "display_name"),
        sku_code: textValue(data, "sku_code"),
        sku_min_digits: numberValue(data, "sku_min_digits"),
        ozon_category_id: ozonCategoryId,
        ozon_type_id: ozonTypeId,
        packaging_mm: numberValue(data, "packaging_mm"),
        packaging_g: numberValue(data, "packaging_g"),
        price_presets_json: data.getAll("price_preset").map(Number),
        price_min: nullableNumber(data, "price_min"),
        price_max: nullableNumber(data, "price_max"),
        price_must_end_with: textValue(data, "price_must_end_with") || null,
        defect_chips_json: textValue(data, "defects").split("\n").map((line) => line.trim()).filter(Boolean),
        size_presets_json: sizes.map(({ preset }) => preset),
        template_image_url: textValue(data, "template_image_url"),
        annotation_template: textValue(data, "annotation_template"),
        annotation_defect_warning: textValue(data, "annotation_defect_warning"),
        bundle_prompt_template: textValue(data, "bundle_prompt_template"),
        annotation_use_br: data.has("annotation_use_br"),
        append_missing_attrs_to_annotation: data.has("append_missing_attrs_to_annotation"),
        max_photos_single: numberValue(data, "max_photos_single"),
        max_photos_bundle: numberValue(data, "max_photos_bundle"),
        field_rules_json: fieldRules,
        epoch_rules_json: jsonValue(data, "epoch_rules_json", "Эпохи издания"),
        subtype_profiles_json: jsonValue(data, "subtype_profiles_json", "Подтипы"),
        title_rules_json: nextTitleRules,
        constants_json: nextConstants,
        fallbacks_json: nextFallbacks,
        attribute_mapping_json: jsonValue(data, "attribute_mapping_json", "Связь полей с атрибутами"),
      };
      if (isNew) {
        const createBody: Schema["CategoryCreate"] = {
          ...body,
          category_code: textValue(data, "category_code"),
        };
        const created = await send<Category>("/categories", "POST", createBody);
        onSaved(created);
        return "Категория создана";
      }
      const saved = await send<Category>(`/categories/${encodeURIComponent(category.category_code)}`, "PUT", body);
      onSaved(saved);
      return "Профиль категории сохранён";
    });
  }

  return <form className="settings-form" onSubmit={save}>
    <fieldset disabled={!admin || busy}>
      <Panel title={isNew ? "Новая категория" : "Профиль категории"}>
        {!isNew && <div className="settings-actions" style={{ justifyContent: "space-between", alignItems: "center" }}>
          <p className="settings-help" style={{ margin: 0 }}>
            Внутренний код: <code>{category.category_code}</code> · Статус:{" "}
            <strong>{category.is_active ? "Активна" : "Отключена"}</strong>
          </p>
          {admin && <div className="settings-actions">
            {onDuplicate && <button className="secondary" type="button" onClick={onDuplicate}>Дублировать</button>}
            <button className="secondary" type="button" onClick={toggleStatus}>
              {category.is_active ? "Отключить категорию" : "Включить категорию"}
            </button>
          </div>}
        </div>}
        {!isNew && !category.is_active && <p className="settings-help" role="status">
          Категория отключена и скрыта при создании новых товаров. Существующие карточки, черновики, история и пулы сохранены.
        </p>}
        <div className="settings-grid">
          {isNew && <Field label="Внутренний код категории">
            <input
              name="category_code"
              required
              maxLength={16}
              pattern="[A-Za-z0-9][A-Za-z0-9_\-]{0,15}"
              placeholder="Например: POSTER"
              autoFocus
            />
          </Field>}
          <Field label="Название"><input name="display_name" defaultValue={initial.display_name} required maxLength={120} /></Field>
          <Field label="Префикс артикула"><input name="sku_code" defaultValue={initial.sku_code} required placeholder="Только буквы" /></Field>
          <Field label="Минимум цифр номера">
            <input
              name="sku_min_digits"
              type="number"
              min={1}
              max={10}
              step={1}
              required
              defaultValue={initial.sku_min_digits ?? 5}
            />
          </Field>
        </div>
        <p className="settings-help">
          {isNew
            ? "Внутренний код фиксируется при создании и используется как ключ счётчиков и пулов во всех кабинетах. Минимум цифр общий для всех магазинов."
            : "Общий минимум цифр для всех магазинов. Слева дописываются нули, после 9999 или 99999 номер растёт автоматически без обрезки."}
        </p>
        {!isNew && skuPoolBlockers.length > 0 && <p className="settings-help" role="status">
          Смену минимума цифр сейчас блокирует действующий пул Excel:{" "}
          {skuPoolBlockers.map((blocker) => (
            `${blocker.account_name} (${blocker.account_code}, остаток ${blocker.remaining_count} шт.)`
          )).join(", ")}.
        </p>}
      </Panel>
      <Panel title="Цены и дефекты">
        <fieldset className="price-presets">
          <legend>Пресеты цен</legend>
          {priceRows.map(({ key, price }, index) => <div className="price-preset-row" key={key}>
            <Field label="Цена, ₽"><input name="price_preset" type="number" min={1} step={1} required
              defaultValue={price ?? ""} autoFocus={price === null} /></Field>
            {admin && <button className="plain-button" type="button" aria-label={`Убрать цену из строки ${index + 1}`}
              onClick={() => setPriceRows((rows) => rows.filter((row) => row.key !== key))}>Убрать</button>}
          </div>)}
          {admin && <button className="secondary" type="button" onClick={() => setPriceRows((rows) => [
            ...rows, { key: (rows.at(-1)?.key ?? 0) + 1, price: null },
          ])}>Добавить цену</button>}
          {!admin && priceRows.length === 0 && <p className="settings-help">Пресеты пока не заданы.</p>}
        </fieldset>
        <div className="settings-grid">
          <Field label="Окончание цены"><input name="price_must_end_with" inputMode="numeric" pattern="[0-9]{1,8}" maxLength={8}
            defaultValue={initial.price_must_end_with ?? ""} /></Field>
          <Field label="Мягкий минимум цены, ₽"><input name="price_min" type="number" min={0} defaultValue={initial.price_min ?? ""} /></Field>
          <Field label="Мягкий максимум цены, ₽"><input name="price_max" type="number" min={0} defaultValue={initial.price_max ?? ""} /></Field>
        </div>
        <Field label="Чипы дефектов · по одному на строку">
          <textarea name="defects" defaultValue={(initial.defect_chips_json ?? []).join("\n")} rows={3} />
        </Field>
      </Panel>
      <Panel title="Размеры и упаковка">
        <div className="settings-grid">
          <Field label="Надбавка к каждому размеру, мм"><input name="packaging_mm" type="number" min={0} defaultValue={initial.packaging_mm} required /></Field>
          <Field label="Надбавка к весу, г"><input name="packaging_g" type="number" min={0} defaultValue={initial.packaging_g} required /></Field>
        </div>
        <SizePresets rows={sizes} onChange={setSizes} admin={admin} />
      </Panel>
      <Panel title="Шаблоны и фотографии">
        <Field label="Ссылка на шаблонное изображение"><input name="template_image_url" type="url" defaultValue={initial.template_image_url} placeholder="https://" /></Field>
        <Field label="Шаблон аннотации"><textarea name="annotation_template" defaultValue={initial.annotation_template} rows={4} /></Field>
        <p className="settings-help">
          Доступные плейсхолдеры: <code>{"{annotation_plot}"}</code> (сюжет), <code>{"{defect_warning}"}</code> (предупреждение о дефекте — подставляется только при наличии дефекта), <code>{"{title}"}</code>, <code>{"{base_title}"}</code>, <code>{"{defect_chips}"}</code>, <code>{"{defect_notes}"}</code>, <code>{"{defects}"}</code>.
        </p>
        <Field label="Предупреждение о дефекте для аннотации ({defect_warning})">
          <textarea
            name="annotation_defect_warning"
            defaultValue={initial.annotation_defect_warning ?? ""}
            placeholder="Например: ВНИМАНИЕ! КНИГА НЕ НОВАЯ. Имеются определённые нюансы (повреждения), см. дополнительные фото."
            rows={3}
          />
        </Field>
        <Field label="Промпт аннотации комплекта"><textarea name="bundle_prompt_template" defaultValue={initial.bundle_prompt_template} rows={3} /></Field>
        <div className="settings-checks">
          <Check label="Передавать переносы строк в Ozon как <br>" name="annotation_use_br" checked={initial.annotation_use_br} />
          <Check label="Дописывать пропущенные атрибуты в аннотацию" name="append_missing_attrs_to_annotation" checked={initial.append_missing_attrs_to_annotation} />
        </div>
        <div className="settings-grid">
          <Field label="Лимит фото экземпляра"><input name="max_photos_single" type="number" min={1} required defaultValue={initial.max_photos_single} /></Field>
          <Field label="Лимит фото комплекта"><input name="max_photos_bundle" type="number" min={1} required defaultValue={initial.max_photos_bundle} /></Field>
        </div>
        <div className="settings-grid">
          <Field label="Метка дефекта в названии">
            <input name="defect_suffix" defaultValue={defaultDefectLabel} placeholder="(дефект)" maxLength={80} />
          </Field>
          <Field label="Позиция метки дефекта">
            <select name="defect_position" defaultValue={defaultDefectPosition}>
              <option value="suffix">В конце названия</option>
              <option value="prefix">В начале названия</option>
            </select>
          </Field>
        </div>
      </Panel>
      <Panel title="Приёмка с телефона">
        <div className="settings-grid">
          {intakeFields(initial).map(([field, label]) => {
            const key = intakeRuleKey(field);
            return <div key={key}>
              <strong className="text-sm">{label}</strong>
              <label className="settings-check">
                <input type="checkbox" checked={fieldRules[key]?.required_at_intake ?? false}
                  aria-label={`Обязательно при приёмке — ${label}`}
                  onChange={(event) => {
                    const required = event.currentTarget.checked;
                    setFieldRules((rules) => ({
                      ...rules,
                      [key]: {
                        ...(rules[key] ?? { requirement: "optional", autofill: "auto", hide_constant: false }),
                        required_at_intake: required,
                      },
                    }));
                  }} />
                Обязательно при приёмке
              </label>
            </div>;
          })}
        </div>
      </Panel>
      <Panel title="Привязка к Ozon и характеристики">
        <OzonBinding
          accountId={accountId}
          ozonCategoryId={bindingCategoryId}
          ozonTypeId={bindingTypeId}
          constants={constants}
          fallbacks={fallbacks}
          fieldRules={fieldRules}
          admin={admin}
          onChangeBinding={(catId, typeId) => {
            setBindingCategoryId(catId);
            setBindingTypeId(typeId);
          }}
          onChangeConstants={updateConstants}
          onChangeFallbacks={updateFallbacks}
          onChangeFieldRules={setFieldRules}
          onAttributesSynced={() => setSchemaVersion((version) => version + 1)}
        />
      </Panel>
      <Panel title="Схема и правила полей">
        <FieldRules
          category={{ ...initial, ozon_category_id: bindingCategoryId, ozon_type_id: bindingTypeId }}
          rules={fieldRules}
          onChange={setFieldRules}
          admin={admin}
          schemaVersion={schemaVersion}
        />
        <details className="settings-details">
          <summary>Дополнительно: ID Ozon, эпохи, подтипы и JSON</summary>
          <div className="settings-grid">
            <Field label="ID категории Ozon">
              <input
                name="ozon_category_id"
                type="number"
                min={1}
                placeholder="Не привязано"
                value={bindingCategoryId ?? ""}
                onChange={(event) => setBindingCategoryId(event.target.value ? Number(event.target.value) : null)}
              />
            </Field>
            <Field label="ID типа Ozon">
              <input
                name="ozon_type_id"
                type="number"
                min={1}
                placeholder="Не привязано"
                value={bindingTypeId ?? ""}
                onChange={(event) => setBindingTypeId(event.target.value ? Number(event.target.value) : null)}
              />
            </Field>
            <JsonField name="epoch_rules_json" label="Эпохи издания (JSON)" value={initial.epoch_rules_json} />
            <JsonField name="subtype_profiles_json" label="Подтипы (JSON)" value={initial.subtype_profiles_json} />
            <Field label="Константы (JSON)">
              <textarea
                className="json-input"
                name="constants_json"
                rows={4}
                spellCheck={false}
                value={constantsText}
                onChange={(event) => {
                  const text = event.target.value;
                  setConstantsText(text);
                  try {
                    const parsed = JSON.parse(text);
                    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
                      setConstants(parsed as Record<string, unknown>);
                    }
                  } catch {
                    // Keep raw text for form validation on submit.
                  }
                }}
              />
            </Field>
            <Field label="Заглушки (JSON)">
              <textarea
                className="json-input"
                name="fallbacks_json"
                rows={4}
                spellCheck={false}
                value={fallbacksText}
                onChange={(event) => {
                  const text = event.target.value;
                  setFallbacksText(text);
                  try {
                    const parsed = JSON.parse(text);
                    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
                      setFallbacks(parsed as Record<string, unknown>);
                    }
                  } catch {
                    // Keep raw text for form validation on submit.
                  }
                }}
              />
            </Field>
            <JsonField name="attribute_mapping_json" label="Связь полей с атрибутами (JSON)" value={initial.attribute_mapping_json} />
          </div>
        </details>
      </Panel>
      {admin && <div className="settings-actions">
        <button className="primary" type="submit">
          {busy ? "Сохраняем…" : isNew ? "Создать категорию" : "Сохранить категорию"}
        </button>
        {isNew && onCancel && <button className="secondary" type="button" onClick={onCancel}>Отмена</button>}
      </div>}
    </fieldset>
    <Notice notice={notice} />
  </form>;
}
