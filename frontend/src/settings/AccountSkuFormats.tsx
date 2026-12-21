import { useEffect, useState } from "react";
import { Field, Panel, textValue } from "./shared";
import type { Account, ActionNotice, Category } from "./shared";

type Overrides = NonNullable<Account["profile_overrides_json"]>;

const skuFields = ["sku_code", "sku_shop_separator", "sku_number_separator"] as const;
const MAX_SKU_CODE_LENGTH = 39;
const MAX_SKU_PREFIX_LENGTH = 40;

export type SkuFormatDraft = {
  prefix: string | null;
  sku_shop_separator: string;
  sku_number_separator: string;
};

export function otherCategoryOverrides(overrides: Overrides): Overrides {
  const entries = Object.entries(overrides).map(([category, fields]) => [
    category, Object.fromEntries(Object.entries(fields).filter(([key]) => !skuFields.some((field) => field === key))),
  ] as const);
  return Object.fromEntries(entries.filter(([, fields]) => Object.keys(fields).length));
}

export function mergeSkuFormats(
  data: FormData,
  categories: Category[],
  overrides: Overrides,
  savedOverrides: Overrides = {},
): Overrides {
  const result = otherCategoryOverrides(overrides);
  const visibleCodes = new Set(categories.map(({ category_code }) => category_code));
  for (const [categoryCode, savedFields] of Object.entries(savedOverrides)) {
    if (visibleCodes.has(categoryCode) || !savedFields) continue;
    const preserved = { ...result[categoryCode] };
    for (const field of skuFields) {
      if (savedFields[field] !== undefined && savedFields[field] !== "") {
        preserved[field] = savedFields[field];
      }
    }
    if (Object.keys(preserved).length) result[categoryCode] = preserved;
  }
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

function normalizeSkuPrefix(raw: string): string {
  return raw.trim().normalize("NFC").toUpperCase();
}

function initialDraft(account: Account, category: Category): SkuFormatDraft {
  const fields = account.profile_overrides_json?.[category.category_code];
  return {
    prefix: typeof fields?.sku_code === "string" ? fields.sku_code : null,
    sku_shop_separator: String(fields?.sku_shop_separator ?? ""),
    sku_number_separator: String(fields?.sku_number_separator ?? ""),
  };
}

export function formatSkuExample(
  accountCode: string,
  categoryPrefix: string,
  shopSeparator: string,
  numberSeparator: string,
  minDigits: number,
  sampleNumber = 42,
): string {
  const displayPrefix = normalizeSkuPrefix(categoryPrefix);
  const width = Number.isInteger(minDigits) && minDigits >= 1 ? minDigits : 5;
  return `${accountCode}${shopSeparator}${displayPrefix}${numberSeparator}${String(sampleNumber).padStart(width, "0")}`;
}

export function validateSkuFormatDrafts(
  accountCode: string,
  categories: Category[],
  drafts: Record<string, SkuFormatDraft>,
): Record<string, string> {
  const errors: Record<string, string> = {};
  const effectivePrefixes: Array<{ code: string; prefix: string }> = [];
  const normalizedShop = normalizeSkuPrefix(accountCode);

  for (const category of categories) {
    const code = category.category_code;
    const draft = drafts[code];
    const rawPrefix = draft?.prefix ?? category.sku_code;
    const effective = normalizeSkuPrefix(rawPrefix);
    const shopSep = draft?.sku_shop_separator ?? "";
    const numberSep = draft?.sku_number_separator ?? "";

    if (!effective) {
      errors[code] = "Укажите префикс категории";
      continue;
    }
    if (!/^\p{L}+$/u.test(effective)) {
      errors[code] = "Префикс должен содержать только буквы";
      continue;
    }
    if ([...effective].length > MAX_SKU_CODE_LENGTH) {
      errors[code] = `Префикс не длиннее ${MAX_SKU_CODE_LENGTH} символов`;
      continue;
    }
    const fullPrefix = `${normalizedShop}${shopSep}${effective}${numberSep}`;
    if ([...fullPrefix].length > MAX_SKU_PREFIX_LENGTH) {
      errors[code] = `Код магазина, префикс и разделители должны помещаться в ${MAX_SKU_PREFIX_LENGTH} символов`;
      continue;
    }
    effectivePrefixes.push({ code, prefix: effective });
  }

  const counts = new Map<string, number>();
  for (const { prefix } of effectivePrefixes) {
    counts.set(prefix, (counts.get(prefix) ?? 0) + 1);
  }
  for (const { code, prefix } of effectivePrefixes) {
    if ((counts.get(prefix) ?? 0) > 1 && !errors[code]) {
      errors[code] = `Префикс «${prefix}» уже используется другой категорией`;
    }
  }

  return errors;
}

export function validateSkuFormData(
  data: FormData,
  accountCode: string,
  categories: Category[],
): Record<string, string> {
  const drafts: Record<string, SkuFormatDraft> = {};
  for (const { category_code } of categories) {
    const prefixKey = `${category_code}.sku_code`;
    drafts[category_code] = {
      prefix: data.has(prefixKey) ? textValue(data, prefixKey) : null,
      sku_shop_separator: textValue(data, `${category_code}.sku_shop_separator`),
      sku_number_separator: textValue(data, `${category_code}.sku_number_separator`),
    };
  }
  return validateSkuFormatDrafts(accountCode, categories, drafts);
}

export function AccountSkuFormats({
  account,
  categories,
  submitError = null,
}: {
  account: Account;
  categories: Category[];
  submitError?: ActionNotice | null;
}) {
  const [drafts, setDrafts] = useState<Record<string, SkuFormatDraft>>(() => Object.fromEntries(
    categories.map((category) => [category.category_code, initialDraft(account, category)]),
  ));
  const [openRows, setOpenRows] = useState<Record<string, boolean>>({});
  const errors = validateSkuFormatDrafts(account.code, categories, drafts);
  const detail = submitError?.detail;
  const blockedCodes = detail && typeof detail === "object"
    && "code" in detail && detail.code === "sku_pool_active"
    && "category_codes" in detail && Array.isArray(detail.category_codes)
    ? detail.category_codes
    : [];

  useEffect(() => {
    if (!submitError?.error) return;
    const invalidCodes = Object.keys(errors);
    if (!invalidCodes.length) return;
    setOpenRows((current) => {
      const next = { ...current };
      for (const code of invalidCodes) next[code] = true;
      return next;
    });
  }, [submitError]);

  function updateDraft(category: Category, patch: Partial<SkuFormatDraft>) {
    const code = category.category_code;
    setDrafts((current) => ({
      ...current,
      [code]: { ...(current[code] ?? initialDraft(account, category)), ...patch },
    }));
  }

  function toggleRow(code: string) {
    setOpenRows((current) => ({ ...current, [code]: !current[code] }));
  }

  return <Panel title="Формат новых артикулов">
    <div className="settings-sku-list">
      {categories.map((category) => {
        const code = category.category_code;
        const draft = drafts[code] ?? initialDraft(account, category);
        const minDigits = category.sku_min_digits ?? 5;
        const effectivePrefix = normalizeSkuPrefix(draft.prefix ?? category.sku_code);
        const example = effectivePrefix
          ? formatSkuExample(
            account.code,
            draft.prefix ?? category.sku_code,
            draft.sku_shop_separator,
            draft.sku_number_separator,
            minDigits,
          )
          : "—";
        const error = errors[code] ?? (blockedCodes.includes(code) ? submitError?.text : undefined);
        const isOpen = Boolean(openRows[code]);

        return <details
          key={code}
          className={error ? "settings-sku-row has-error" : "settings-sku-row"}
          open={isOpen}
          aria-label={category.display_name}
        >
          <summary
            className="settings-sku-summary"
            onClick={(event) => {
              event.preventDefault();
              toggleRow(code);
            }}
          >
            <span className="settings-sku-title">
              <strong>{category.display_name}</strong>
              <span className="settings-sku-code">{code}</span>
            </span>
            <span className="settings-sku-meta">
              <span>Префикс: <strong>{effectivePrefix || "—"}</strong></span>
              <span>Мин. цифр: <strong>{minDigits}</strong></span>
            </span>
            <output className="settings-sku-example" aria-label={`Пример артикула для ${category.display_name}`}>
              {example}
            </output>
            {error && <span className="settings-sku-error" role="alert">{error}</span>}
          </summary>
          <div className="settings-sku-body">
            <div className="settings-grid">
              <Field label="Префикс категории">
                <input
                  value={draft.prefix ?? category.sku_code}
                  onChange={(event) => updateDraft(category, { prefix: event.target.value })}
                  name={draft.prefix === null ? undefined : `${code}.sku_code`}
                  aria-invalid={error ? "true" : undefined}
                />
              </Field>
              <div className="settings-sku-source">
                <span>{draft.prefix === null ? "Общий префикс" : "Префикс кабинета"}</span>
                <button
                  type="button"
                  className="secondary"
                  onClick={() => updateDraft(category, { prefix: null })}
                  disabled={draft.prefix === null}
                >
                  Использовать общий префикс
                </button>
              </div>
              {separatorFields.map(([field, label]) => <Field label={label} key={field}>
                <select
                  name={`${code}.${field}`}
                  value={draft[field]}
                  onChange={(event) => updateDraft(category, { [field]: event.target.value })}
                >
                  {separatorOptions.map(([value, text]) => <option key={value} value={value}>{text}</option>)}
                </select>
              </Field>)}
              <Field label="Минимум цифр (из профиля категории)">
                <input value={String(minDigits)} readOnly aria-readonly="true" />
              </Field>
            </div>
          </div>
        </details>;
      })}
    </div>
  </Panel>;
}
