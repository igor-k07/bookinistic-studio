import { useState } from "react";
import type { FormEvent } from "react";
import { intakeFields, intakeRuleKey } from "../intake/requirements";
import { FieldRules, SizePresets } from "./CategoryFields";
import {
  Check, Field, JsonField, Notice, Panel, formData, jsonValue, nullableNumber,
  numberValue, send, textValue, useAction,
} from "./shared";
import type { Category, Schema } from "./shared";

export function CategoryForm({ category, admin, skuPoolBlockers = [], onSaved }: {
  category: Category;
  admin: boolean;
  skuPoolBlockers?: Schema["SkuMinDigitsPoolBlocker"][];
  onSaved: (category: Category) => void;
}) {
  const { busy, notice, run } = useAction();
  const [fieldRules, setFieldRules] = useState(category.field_rules_json ?? {});
  const [sizes, setSizes] = useState((category.size_presets_json ?? []).map((preset, key) => ({ preset, key })));
  const [priceRows, setPriceRows] = useState<{ key: number; price: number | null }[]>(
    () => (category.price_presets_json ?? []).map((price, key) => ({ key, price })),
  );

  const titleRules = (category.title_rules_json ?? {}) as Record<string, unknown>;
  const defaultDefectLabel = typeof titleRules.defect_suffix === "string" ? titleRules.defect_suffix : "";
  const defaultDefectPosition = titleRules.defect_position === "prefix" ? "prefix" : "suffix";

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

      const body: Schema["CategoryValues"] = {
        display_name: textValue(data, "display_name"),
        sku_code: textValue(data, "sku_code"),
        sku_min_digits: numberValue(data, "sku_min_digits"),
        ozon_category_id: numberValue(data, "ozon_category_id"),
        ozon_type_id: numberValue(data, "ozon_type_id"),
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
        constants_json: jsonValue(data, "constants_json", "Константы"),
        fallbacks_json: jsonValue(data, "fallbacks_json", "Заглушки"),
        attribute_mapping_json: jsonValue(data, "attribute_mapping_json", "Связь полей с атрибутами"),
      };
      const saved = await send<Category>(`/categories/${encodeURIComponent(category.category_code)}`, "PUT", body);
      onSaved(saved);
      return "Профиль категории сохранён";
    });
  }

  return <form className="settings-form" onSubmit={save}>
    <fieldset disabled={!admin || busy}>
      <Panel title="Профиль категории">
        <div className="settings-grid">
          <Field label="Название"><input name="display_name" defaultValue={category.display_name} required maxLength={120} /></Field>
          <Field label="Префикс артикула"><input name="sku_code" defaultValue={category.sku_code} required /></Field>
          <Field label="Минимум цифр номера">
            <input
              name="sku_min_digits"
              type="number"
              min={1}
              max={10}
              step={1}
              required
              defaultValue={category.sku_min_digits ?? 5}
            />
          </Field>
        </div>
        <p className="settings-help">
          Общий минимум цифр для всех магазинов. Слева дописываются нули, после 9999 или 99999 номер растёт автоматически без обрезки.
        </p>
        {skuPoolBlockers.length > 0 && <p className="settings-help" role="status">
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
            defaultValue={category.price_must_end_with ?? ""} /></Field>
          <Field label="Мягкий минимум цены, ₽"><input name="price_min" type="number" min={0} defaultValue={category.price_min ?? ""} /></Field>
          <Field label="Мягкий максимум цены, ₽"><input name="price_max" type="number" min={0} defaultValue={category.price_max ?? ""} /></Field>
        </div>
        <Field label="Чипы дефектов · по одному на строку">
          <textarea name="defects" defaultValue={(category.defect_chips_json ?? []).join("\n")} rows={3} />
        </Field>
      </Panel>
      <Panel title="Размеры и упаковка">
        <div className="settings-grid">
          <Field label="Надбавка к каждому размеру, мм"><input name="packaging_mm" type="number" min={0} defaultValue={category.packaging_mm} required /></Field>
          <Field label="Надбавка к весу, г"><input name="packaging_g" type="number" min={0} defaultValue={category.packaging_g} required /></Field>
        </div>
        <SizePresets rows={sizes} onChange={setSizes} admin={admin} />
      </Panel>
      <Panel title="Шаблоны и фотографии">
        <Field label="Ссылка на шаблонное изображение"><input name="template_image_url" type="url" defaultValue={category.template_image_url} placeholder="https://" /></Field>
        <Field label="Шаблон аннотации"><textarea name="annotation_template" defaultValue={category.annotation_template} rows={4} /></Field>
        <p className="settings-help">
          Доступные плейсхолдеры: <code>{"{annotation_plot}"}</code> (сюжет), <code>{"{defect_warning}"}</code> (предупреждение о дефекте — подставляется только при наличии дефекта), <code>{"{title}"}</code>, <code>{"{base_title}"}</code>, <code>{"{defect_chips}"}</code>, <code>{"{defect_notes}"}</code>, <code>{"{defects}"}</code>.
        </p>
        <Field label="Предупреждение о дефекте для аннотации ({defect_warning})">
          <textarea
            name="annotation_defect_warning"
            defaultValue={category.annotation_defect_warning ?? ""}
            placeholder="Например: ВНИМАНИЕ! КНИГА НЕ НОВАЯ. Имеются определённые нюансы (повреждения), см. дополнительные фото."
            rows={3}
          />
        </Field>
        <Field label="Промпт аннотации комплекта"><textarea name="bundle_prompt_template" defaultValue={category.bundle_prompt_template} rows={3} /></Field>
        <div className="settings-checks">
          <Check label="Передавать переносы строк в Ozon как <br>" name="annotation_use_br" checked={category.annotation_use_br} />
          <Check label="Дописывать пропущенные атрибуты в аннотацию" name="append_missing_attrs_to_annotation" checked={category.append_missing_attrs_to_annotation} />
        </div>
        <div className="settings-grid">
          <Field label="Лимит фото экземпляра"><input name="max_photos_single" type="number" min={1} required defaultValue={category.max_photos_single} /></Field>
          <Field label="Лимит фото комплекта"><input name="max_photos_bundle" type="number" min={1} required defaultValue={category.max_photos_bundle} /></Field>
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
          {intakeFields(category).map(([field, label]) => {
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
      <Panel title="Схема и правила полей">
        <FieldRules category={category} rules={fieldRules} onChange={setFieldRules} admin={admin} />
        <details className="settings-details">
          <summary>Категории Ozon, эпохи, подтипы и маппинг</summary>
          <div className="settings-grid">
            <Field label="ID категории Ozon"><input name="ozon_category_id" type="number" min={1} required defaultValue={category.ozon_category_id} /></Field>
            <Field label="ID типа Ozon"><input name="ozon_type_id" type="number" min={1} required defaultValue={category.ozon_type_id} /></Field>
            <JsonField name="epoch_rules_json" label="Эпохи издания (JSON)" value={category.epoch_rules_json} />
            <JsonField name="subtype_profiles_json" label="Подтипы (JSON)" value={category.subtype_profiles_json} />
            <JsonField name="constants_json" label="Константы (JSON)" value={category.constants_json} />
            <JsonField name="fallbacks_json" label="Заглушки (JSON)" value={category.fallbacks_json} />
            <JsonField name="attribute_mapping_json" label="Связь полей с атрибутами (JSON)" value={category.attribute_mapping_json} />
          </div>
        </details>
      </Panel>
      {admin && <div className="settings-actions">
        <button className="primary" type="submit">{busy ? "Сохраняем…" : "Сохранить категорию"}</button>
      </div>}
    </fieldset>
    <Notice notice={notice} />
  </form>;
}
