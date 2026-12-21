import { useEffect, useId, useState } from "react";
import { intakeFields } from "../intake/requirements";
import { Field, request } from "./shared";
import type { Category, Schema } from "./shared";

export type Rule = Schema["FieldRule"];

function targetPath(target: Schema["OzonTarget"]) {
  return `${target.ozon_category_id}/${target.ozon_type_id}`;
}

function epochLabel({ min_year, max_year }: Schema["EpochRange"]) {
  if (min_year != null && max_year != null) {
    return min_year === max_year ? `${min_year}` : `${min_year}–${max_year}`;
  }
  if (min_year != null) return `С ${min_year} года`;
  if (max_year != null) return `До ${max_year} года включительно`;
  return "Все годы";
}

export function FieldRules({ category, rules, onChange, admin, schemaVersion = 0 }: {
  category: Pick<Category, "category_code" | "ozon_category_id" | "ozon_type_id" | "epoch_rules_json" | "subtype_profiles_json">;
  rules: Record<string, Rule>;
  onChange: (rules: Record<string, Rule>) => void;
  admin: boolean;
  schemaVersion?: number;
}) {
  const id = useId();
  const defaultPath = category.ozon_category_id != null && category.ozon_type_id != null
    ? `${category.ozon_category_id}/${category.ozon_type_id}` : "";
  const epochsByPath = new Map<string, string[]>();
  for (const epoch of category.epoch_rules_json?.ranges ?? []) {
    const key = targetPath(epoch);
    epochsByPath.set(key, [...(epochsByPath.get(key) ?? []), epochLabel(epoch)]);
  }
  const options = new Map<string, string>();
  if (defaultPath) options.set(defaultPath, "Основная схема");
  for (const [key, labels] of epochsByPath) {
    options.set(key, labels.join(", "));
  }
  for (const [label, target] of Object.entries(category.subtype_profiles_json ?? {})) {
    const key = targetPath(target);
    if (!options.has(key)) options.set(key, label);
  }
  const [selected, setSelected] = useState("");
  const [attributes, setAttributes] = useState<Schema["AttributeResponse"][]>([]);
  const [error, setError] = useState("");
  const [newKey, setNewKey] = useState("");
  const firstPath = options.keys().next().value ?? "";
  const path = options.has(selected) ? selected : (defaultPath || firstPath);

  useEffect(() => {
    if (!path) {
      setAttributes([]);
      setError("");
      return;
    }
    const controller = new AbortController();
    void request<Schema["AttributeResponse"][]>(`/attributes/${path}`, { signal: controller.signal }).then(
      (rows) => { if (!controller.signal.aborted) { setAttributes(rows); setError(""); } },
      () => { if (!controller.signal.aborted) { setAttributes([]); setError("Схема Ozon недоступна"); } },
    );
    return () => controller.abort();
  }, [path, schemaVersion]);

  function addRule() {
    const key = newKey.trim();
    if (key && !Object.hasOwn(rules, key)) {
      onChange({ ...rules, [key]: { requirement: "optional", autofill: "auto", hide_constant: false, required_at_intake: false } });
      setNewKey("");
    }
  }

  function update(key: string, changes: Partial<Rule>) {
    onChange({ ...rules, [key]: { ...rules[key], ...changes } });
  }

  return <>
    {options.size > 0 ? <>
      <div className="settings-grid">
        <Field label="Схема Ozon">
          <select value={path} onChange={(event) => setSelected(event.target.value)}>
            {[...options].map(([key, label]) => <option key={key} value={key}>{label} · {key}</option>)}
          </select>
        </Field>
      </div>
      {error && <p className="settings-help" role="alert">{error}</p>}
      <details className="settings-details">
        <summary>Атрибуты Ozon ({attributes.length})</summary>
        {attributes.length > 0 ? <ul className="attribute-list">
          {attributes.map((attr) => <li key={attr.attribute_id}>
            <span>{attr.name} <code>{attr.attribute_id}</code></span>
            {attr.is_required && <strong>Обязательно в Ozon</strong>}
          </li>)}
        </ul> : <p className="settings-help">Для этой пары категории и типа нет локальной схемы.</p>}
      </details>
    </> : <p className="settings-help">
      Привязка к Ozon пока не задана. Вы можете создавать и редактировать черновики; перед отправкой на Ozon укажите категорию и тип товара Ozon.
    </p>}
    <div className="rule-list">
      {Object.entries(rules).map(([key, rule]) => {
        const name = attributes.find((attr) => String(attr.attribute_id) === key)?.name
          ?? intakeFields(category as Category).find(([field]) => field === key)?.[1];
        const hasUploadRule = rule.requirement !== "optional" || rule.autofill !== "auto" || rule.hide_constant;
        return <div key={key} className="rule-row">
          <strong>{name ?? key}{name && <> <code>{key}</code></>}</strong>
          <Field label="Требование магазина">
            <select value={rule.requirement} onChange={(event) => update(key, { requirement: event.target.value as Rule["requirement"] })}>
              <option value="optional">Необязательно</option>
              <option value="shop_recommended">Рекомендуется</option>
              <option value="shop_required">Обязательно</option>
            </select>
          </Field>
          <Field label="Заполнение">
            <select value={rule.autofill} onChange={(event) => update(key, { autofill: event.target.value as Rule["autofill"] })}>
              <option value="auto">Автоматически</option><option value="manual">Вручную</option>
            </select>
          </Field>
          <label className="settings-check"><input type="checkbox" checked={rule.hide_constant}
            onChange={(event) => update(key, { hide_constant: event.target.checked })} />Скрыть константу</label>
          {admin && (hasUploadRule || !rule.required_at_intake) && <button className="plain-button" type="button" aria-label={`Убрать правило выгрузки ${key}`}
            onClick={() => onChange(rule.required_at_intake
              ? { ...rules, [key]: { requirement: "optional", autofill: "auto", hide_constant: false, required_at_intake: true } }
              : Object.fromEntries(Object.entries(rules).filter(([existing]) => existing !== key))
            )}>Убрать</button>}
        </div>;
      })}
    </div>
    {admin && <div className="inline-form">
      <Field label="ID атрибута или ключ поля"><input list={id} value={newKey} onChange={(event) => setNewKey(event.target.value)}
        onKeyDown={(event) => { if (event.key === "Enter") { event.preventDefault(); addRule(); } }} /></Field>
      <datalist id={id}>{attributes.map((attr) => <option key={attr.attribute_id} value={attr.attribute_id}>{attr.name}</option>)}</datalist>
      <button className="secondary" type="button" disabled={!newKey.trim() || Object.hasOwn(rules, newKey.trim())}
        onClick={addRule}>Добавить правило</button>
    </div>}
  </>;
}

type Size = Schema["SizePreset"];
type SizeRow = { key: number; preset: Size };

export function SizePresets({ rows, onChange, admin }: {
  rows: SizeRow[];
  onChange: (rows: SizeRow[]) => void;
  admin: boolean;
}) {
  function edit(key: number, patch: Partial<Size>) {
    onChange(rows.map((row) => row.key === key ? { ...row, preset: { ...row.preset, ...patch } } : row));
  }

  return <>
    {rows.map(({ key, preset }) => <div className="size-row" key={key}>
      <Field label="Формат"><input value={preset.name} onChange={(event) => edit(key, { name: event.target.value })} required /></Field>
      {([["length_mm", "Длина, мм"], ["width_mm", "Ширина, мм"], ["height_mm", "Высота, мм"], ["weight_g", "Вес, г"]] as const)
        .map(([field, label]) => <Field key={field} label={label}>
          <input type="number" min={1} value={preset[field] || ""} required={field !== "weight_g"}
            onChange={(event) => edit(key, { [field]: event.target.value === "" && field === "weight_g" ? null : Number(event.target.value) })} />
        </Field>)}
      {admin && <button className="plain-button" type="button" aria-label={`Убрать формат ${preset.name}`}
        onClick={() => onChange(rows.filter((row) => row.key !== key))}>Убрать</button>}
    </div>)}
    {admin && <button type="button" className="secondary" onClick={() => onChange([
      ...rows, { key: (rows.at(-1)?.key ?? 0) + 1, preset: { name: "", length_mm: 0, width_mm: 0, height_mm: 0 } },
    ])}>Добавить размер</button>}
  </>;
}
