import type { FormEvent } from "react";
import { AccountSkuFormats, mergeSkuFormats, otherCategoryOverrides, validateSkuFormData } from "./AccountSkuFormats";
import {
  Check, Field, JsonField, Notice, Panel, formData, jsonValue, numberValue, send, textValue, useAction,
} from "./shared";
import type { Account, Category, Schema } from "./shared";

type Values = Schema["AccountValues"];
type Slot = Schema["AccountCreate"]["credential_slot"];

const slots: Record<Slot, string> = {
  test: "Тестовый · OZON_TEST",
  main: "Основной · OZON_MAIN",
  owner1: "Личный 1 · OZON_OWNER1",
  owner2: "Личный 2 · OZON_OWNER2",
};

const vatRates = [
  ["0", "Не облагается"],
  ["0.05", "5%"],
  ["0.07", "7%"],
  ["0.1", "10%"],
  ["0.22", "22%"],
] as const;

const ozonThresholdHints = [
  "до 400 ₽ — зачёркнутая цена выше цены продажи минимум на 21 ₽;",
  "от 401 до 10 000 ₽ — скидка строго больше 5% от зачёркнутой цены;",
  "выше 10 000 ₽ — зачёркнутая цена выше цены продажи минимум на 501 ₽.",
] as const;

export function AccountForm({ account, accounts, categories, admin, onSaved, onCancel }: {
  account: Account | null;
  accounts: Account[];
  categories: Category[];
  admin: boolean;
  onSaved: (account: Account) => void;
  onCancel: () => void;
}) {
  const { busy, notice, run } = useAction();
  const freeSlots = (Object.keys(slots) as Slot[]).filter(
    (slot) => !accounts.some((entry) => entry.credential_slot === slot),
  );
  const hasCustomVatRate = !vatRates.some(([value]) => value === account?.vat_rate);

  function save(event: FormEvent<HTMLFormElement>) {
    const data = formData(event);
    void run(async () => {
      if (!account) {
        const created = await send<Account>("/accounts", "POST", {
          name: textValue(data, "name"), color_hex: textValue(data, "color_hex"),
          code: textValue(data, "code"), credential_slot: textValue(data, "credential_slot"),
        });
        onSaved(created);
        return "Кабинет добавлен";
      }
      const overrides = jsonValue<Values["profile_overrides_json"]>(data, "overrides", "Переопределения категорий");
      if (overrides == null || Array.isArray(overrides) || typeof overrides !== "object"
          || Object.values(overrides).some((fields) => !fields || Array.isArray(fields) || typeof fields !== "object")) {
        throw new Error("Переопределения категорий должны содержать объекты с настройками");
      }
      const skuErrors = validateSkuFormData(data, account.code, categories);
      const firstInvalid = categories.find(({ category_code }) => skuErrors[category_code]);
      if (firstInvalid) {
        throw new Error(`${firstInvalid.display_name}: ${skuErrors[firstInvalid.category_code]}`);
      }
      const body: Values = {
        name: textValue(data, "name"),
        color_hex: textValue(data, "color_hex"),
        vat_rate: textValue(data, "vat_rate"),
        auto_action_enabled: textValue(data, "auto_action_enabled") as Values["auto_action_enabled"],
        auto_generate_barcode: data.has("auto_generate_barcode"),
        old_price_enabled: data.has("old_price_enabled"),
        price_warning_pct: numberValue(data, "price_warning_pct"),
        old_price_markup_pct: numberValue(data, "old_price_markup_pct"),
        old_price_low_threshold_rub: account.old_price_low_threshold_rub ?? 400,
        old_price_min_diff_rub: account.old_price_min_diff_rub ?? 21,
        old_price_min_discount_pct: account.old_price_min_discount_pct ?? 5,
        old_price_high_threshold_rub: account.old_price_high_threshold_rub ?? 10000,
        old_price_high_min_diff_rub: account.old_price_high_min_diff_rub ?? 501,
        profile_overrides_json: mergeSkuFormats(data, categories, overrides, account.profile_overrides_json ?? {}),
      };
      const saved = await send<Account>(`/accounts/${account.id}`, "PUT", body);
      onSaved(saved);
      return "Настройки кабинета сохранены";
    });
  }

  return <form className="settings-form" onSubmit={save}>
    <fieldset disabled={!admin || busy}>
      <Panel title="Кабинет Ozon">
        <div className="settings-grid">
          <Field label="Название кабинета"><input name="name" defaultValue={account?.name} required maxLength={120} /></Field>
          <Field label="Цвет шапки"><input type="color" name="color_hex" defaultValue={account?.color_hex ?? "#5361ae"} /></Field>
          <Field label="Код магазина"><input name="code" defaultValue={account?.code} readOnly={!!account} required /></Field>
          <Field label="Комплект реквизитов из .env">
            {account
              ? <input value={account.credential_slot ? slots[account.credential_slot] : "Задан в базе"} readOnly />
              : <select name="credential_slot" required>{freeSlots.map((slot) => <option key={slot} value={slot}>{slots[slot]}</option>)}</select>}
          </Field>
        </div>
      </Panel>
      {account && <>
        <Panel title="Цены и выгрузка">
          <div className="settings-grid">
            <Field label="Предупреждать об изменении цены от, %">
              <input name="price_warning_pct" type="number" step={1} min={1} max={10000} required defaultValue={account.price_warning_pct} />
            </Field>
            <Field label="Ставка НДС для выгрузки">
              <select key={account.vat_rate} name="vat_rate" defaultValue={account.vat_rate} required>
                {hasCustomVatRate && <option value={account.vat_rate}>
                  {`Текущая ставка (${Math.round(Number(account.vat_rate) * 100)}%)`}
                </option>}
                {vatRates.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
              </select>
            </Field>
            <Field label="Автоакции"><select name="auto_action_enabled" defaultValue={account.auto_action_enabled}>
              <option value="DISABLED">Отключены</option><option value="ENABLED">Включены</option>
            </select></Field>
          </div>
          <Check label="Генерировать штрихкод Ozon" name="auto_generate_barcode" checked={account.auto_generate_barcode} />
        </Panel>
        <Panel title="Зачёркнутая цена">
          <Check label="Рассчитывать автоматически" name="old_price_enabled" checked={account.old_price_enabled} />
          <p className="settings-help">
            Если зачёркнутая цена не проходит проверку Ozon, Студия попробует выгрузить товар без неё. Цена продажи останется прежней.
          </p>
          <details className="settings-details">
            <summary>Дополнительные настройки</summary>
            <div className="settings-grid">
              <Field label="Наценка, %">
                <input
                  key={`${account.id}-${account.old_price_markup_pct}`}
                  name="old_price_markup_pct"
                  type="number"
                  step={1}
                  min={0}
                  required
                  defaultValue={account.old_price_markup_pct}
                />
              </Field>
            </div>
            <div className="settings-help">
              <strong>Проверенные пороги Ozon (справочно):</strong>
              <ul>
                {ozonThresholdHints.map((hint) => <li key={hint}>{hint}</li>)}
              </ul>
            </div>
          </details>
        </Panel>
        <AccountSkuFormats
          key={JSON.stringify(account.profile_overrides_json)}
          account={account}
          categories={categories}
          submitError={notice?.error ? notice : null}
        />
        <Panel title="Переопределения категорий">
          <details className="settings-details">
            <summary>Поля профиля для этого кабинета</summary>
            <p className="settings-help">Используйте код категории и поля профиля, например <code>{'{"CS": {"annotation_use_br": true}}'}</code>.</p>
            <JsonField name="overrides" label="Переопределения категорий (JSON)" value={otherCategoryOverrides(account.profile_overrides_json ?? {})} />
          </details>
        </Panel>
      </>}
      {admin && <div className="settings-actions">
        <button className="primary" type="submit">{busy ? "Сохраняем…" : account ? "Сохранить кабинет" : "Добавить кабинет"}</button>
        {!account && <button className="secondary" type="button" onClick={onCancel}>Отмена</button>}
      </div>}
    </fieldset>
    <Notice notice={notice} />
  </form>;
}
