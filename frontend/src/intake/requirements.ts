import type { Account, Category } from "../settings/shared";
import type { Fields, PrintChoice } from "./draftStorage";
import { coverField, paperField, printChoice } from "./draftStorage";

export const measurements = [
  ["length_mm", "Длина, мм"], ["width_mm", "Ширина, мм"],
  ["height_mm", "Высота, мм"], ["weight_g", "Вес, г"],
] as const;

const bookFields = [
  [coverField, "Тип обложки"], [paperField, "Тип бумаги в книге"], ["pages", "Количество страниц"],
] as const;
const physicalFields = [["price", "Цена, ₽"], ...measurements] as const;
const defectFields = [["defect_chips_json", "Дефекты"], ["defect_notes", "Примечание о дефектах"]] as const;

export function isPrintedEdition(categoryCode: string) {
  return categoryCode === "BK" || categoryCode === "MG";
}

export function intakeFields(category: Category) {
  return [
    ...physicalFields,
    ...(isPrintedEdition(category.category_code) ? bookFields : []),
    ...defectFields.filter(([field]) => field !== "defect_chips_json" || category.defect_chips_json?.length),
  ];
}

export function intakeRuleKey(field: string) {
  return field.startsWith("extra_attributes_json.") ? field.slice("extra_attributes_json.".length) : field;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function requiredIntakeFields(category: Category, account: Account) {
  const overrides = account.profile_overrides_json?.[category.category_code]?.field_rules_json;
  return intakeFields(category).filter(([field]) => {
    const key = intakeRuleKey(field);
    const rule = isRecord(overrides) ? overrides[key] : undefined;
    if (isRecord(rule) && typeof rule.required_at_intake === "boolean") return rule.required_at_intake;
    if (field === coverField && category.field_rules_json?.[key]?.required_at_intake === undefined) {
      const legacyOverride = isRecord(overrides) ? overrides.binding : undefined;
      if (isRecord(legacyOverride) && typeof legacyOverride.required_at_intake === "boolean") {
        return legacyOverride.required_at_intake;
      }
      return category.field_rules_json?.binding?.required_at_intake === true;
    }
    return category.field_rules_json?.[key]?.required_at_intake === true;
  });
}

type PrintField = typeof coverField | typeof paperField;
type PrintOptions = Partial<Record<PrintField, readonly PrintChoice[]>>;

export function confirmedPrintChoice(field: PrintField, values: Fields, options?: readonly PrintChoice[]) {
  const choice = printChoice(values[field]);
  if (!choice || (field === coverField && values.binding !== choice.value)) return;
  return options?.find(({ dictionary_value_id }) => dictionary_value_id === choice.dictionary_value_id);
}

export function missingIntakeFields(category: Category, account: Account, values: Fields, options: PrintOptions) {
  return requiredIntakeFields(category, account).filter(([field]) => {
    const value = values[field];
    if (field === coverField || field === paperField) return !confirmedPrintChoice(field, values, options[field]);
    if (typeof value === "number") return value <= 0;
    if (typeof value === "string") return !value.trim();
    if (Array.isArray(value)) return !value.length;
    return value == null;
  });
}
