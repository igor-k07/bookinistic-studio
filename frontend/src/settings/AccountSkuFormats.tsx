import { useState } from "react";
import { Field, Panel, textValue } from "./shared";
import type { Account, Category } from "./shared";

type Overrides = NonNullable<Account["profile_overrides_json"]>;

const skuFields = ["sku_code", "sku_shop_separator", "sku_number_separator"] as const;

export function otherCategoryOverrides(overrides: Overrides): Overrides {
  const entries = Object.entries(overrides).map(([category, fields]) => [
    category, Object.fromEntries(Object.entries(fields).filter(([key]) => !skuFields.some((field) => field === key))),
  ] as const);
  return Object.fromEntries(entries.filter(([, fields]) => Object.keys(fields).length));
}

export function mergeSkuFormats(data: FormData, categories: Category[], overrides: Overrides): Overrides {
  const result = otherCategoryOverrides(overrides);
  for (const { category_code } of categories) {
    const fields = { ...result[category_code] };
    for (const field of skuFields) {
      const value = textValue(data, `${category_code}.${field}`);
      if (value) fields[field] = value;
    }
    if (Object.keys(fields).length) result[category_code] = fields;
  }
  return result;
}

const separatorOptions = [
  ["", "Без разделителя"],
  ["-", "Дефис (-)"],
  ["_", "Подчёркивание (_)"],
] as const;

const separatorFields = [
  ["sku_shop_separator", "После кода магазина"],
  ["sku_number_separator", "Перед номером"],
] as const;

export function formatSkuExample(
  accountCode: string,
  categoryPrefix: string,
  shopSeparator: string,
  numberSeparator: string,
  minDigits: number,
  sampleNumber = 42,
): string {
  const displayPrefix = categoryPrefix.trim().normalize("NFC").toUpperCase();
  const width = Number.isInteger(minDigits) && minDigits >= 1 ? minDigits : 5;
  return `${accountCode}${shopSeparator}${displayPrefix}${numberSeparator}${String(sampleNumber).padStart(width, "0")}`;
}

function SkuFormatRow({ account, category }: { account: Account; category: Category }) {
  const code = category.category_code;
  const fields = account.profile_overrides_json?.[code];
  const minDigits = category.sku_min_digits ?? 5;
  const [prefix, setPrefix] = useState(typeof fields?.sku_code === "string" ? fields.sku_code : null);
  const [separators, setSeparators] = useState(() => ({
    sku_shop_separator: String(fields?.sku_shop_separator ?? ""),
    sku_number_separator: String(fields?.sku_number_separator ?? ""),
  }));
  const example = formatSkuExample(
    account.code,
    prefix ?? category.sku_code,
    separators.sku_shop_separator,
    separators.sku_number_separator,
    minDigits,
  );

  return <div className="settings-sku-row" role="group" aria-label={category.display_name}>
    <h4>{category.display_name} · {code}</h4>
    <div className="settings-grid">
      <Field label="Префикс категории">
        <input value={prefix ?? category.sku_code} onChange={(event) => setPrefix(event.target.value)}
          name={prefix === null ? undefined : `${code}.sku_code`} required maxLength={39} />
      </Field>
      <div className="settings-sku-source">
        <span>{prefix === null ? "Общий префикс" : "Префикс кабинета"}</span>
        <button type="button" className="secondary" onClick={() => setPrefix(null)} disabled={prefix === null}>
          Использовать общий префикс
        </button>
      </div>
      {separatorFields.map(([field, label]) => <Field label={label} key={field}>
        <select name={`${code}.${field}`} value={separators[field]} onChange={(event) => {
          const value = event.target.value;
          setSeparators((current) => ({ ...current, [field]: value }));
        }}>
          {separatorOptions.map(([value, text]) => <option key={value} value={value}>{text}</option>)}
        </select>
      </Field>)}
      <Field label="Минимум цифр (из профиля категории)">
        <input value={String(minDigits)} readOnly aria-readonly="true" />
      </Field>
    </div>
    <div className="settings-help">Пример артикула <output aria-label="Пример артикула">{example}</output></div>
  </div>;
}

export function AccountSkuFormats({ account, categories }: { account: Account; categories: Category[] }) {
  return <Panel title="Формат новых артикулов">
    {categories.map((category) => <SkuFormatRow key={category.category_code} account={account} category={category} />)}
  </Panel>;
}
