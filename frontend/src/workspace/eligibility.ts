import type { Item, Review } from "./review";

export function eligible(item: Item) {
  const listing = item.listings[0];
  const review = item.field_meta_json.dictionaries as Review | undefined;
  if (!listing || item.deleted_at || item.publishing || listing.can_poll || listing.pending_offer_id
    || item.field_meta_json.restoration || listing.restore_stage !== "none" || !review
    || ["archived", "processing"].includes(listing.ozon_status)
    || ["recognizing", "ozon_processing", "archived"].includes(item.workflow_status)
    || (listing.ozon_product_id && !item.field_meta_json.has_unpublished_changes)
    || !item.price || !item.length_mm || !item.width_mm || !item.height_mm || !item.weight_g
    || !(item.title || item.base_title)?.trim()) return false;
  const colors = Object.values(item.field_meta_json).map((field) => (field as { status?: string } | null)?.status);
  if (colors.includes("red")) return false;
  return Boolean(item.review_confirmed || (review.status === "green" && !colors.includes("yellow")));
}

export function sharpChange(before: number, after: number, threshold: number) {
  return before > 0 && after > 0 && Math.abs(after - before) * 100 >= before * threshold;
}

export function canCheckPhotos(item: Item) {
  const listing = item.listings[0];
  return !item.publishing && item.workflow_status === "ozon_needs_photos" && listing?.ozon_status === "active"
    && listing.ozon_product_id != null && !listing.pending_offer_id && listing.restore_stage === "none"
    && !listing.can_poll && !item.field_meta_json.restoration;
}

export const UNBOUND_CATEGORY_BLOCKER =
  "Категория не привязана к Ozon — настройте категорию и тип товара в «Профилях категорий»";

export function collectUploadBlockers({
  hasOzonTarget,
  schemaLoaded,
  title,
  price,
  lengthMm,
  widthMm,
  heightMm,
  weightG,
  review,
}: {
  hasOzonTarget: boolean;
  schemaLoaded: boolean;
  title: string;
  price: number | null;
  lengthMm: number | null;
  widthMm: number | null;
  heightMm: number | null;
  weightG: number | null;
  review?: Review;
}): string[] {
  const blockers: string[] = [];
  if (!hasOzonTarget) {
    blockers.push(UNBOUND_CATEGORY_BLOCKER);
  } else if (!schemaLoaded) {
    blockers.push("Схема характеристик Ozon не загружена — обновите её в «Профилях категорий»");
  }
  const trimmedTitle = title.trim();
  if (!trimmedTitle) blockers.push("Название товара");
  else if ([...trimmedTitle].length > 500) blockers.push("Название длиннее 500 символов");
  if (!price || price < 1) blockers.push("Цена, ₽");
  if (!lengthMm || lengthMm < 1) blockers.push("Длина, мм");
  if (!widthMm || widthMm < 1) blockers.push("Ширина, мм");
  if (!heightMm || heightMm < 1) blockers.push("Высота, мм");
  if (!weightG || weightG < 1) blockers.push("Вес, г");

  if (hasOzonTarget && schemaLoaded) {
    if (!review) {
      blockers.push("Проверка справочников Ozon ещё не выполнена");
    } else {
      for (const [attrId, field] of Object.entries(review.fields ?? {})) {
        if (attrId === "4180") continue;
        const values = field.values ?? [];
        if (values.some((v) => v.reason === "invalid_constant")) {
          blockers.push(`Несовместимая константа профиля: «${field.name}»`);
        } else if (
          field.required
          && (values.length === 0 || values.some((v) => v.status === "red" || v.reason === "ambiguous"))
        ) {
          blockers.push(`Обязательная характеристика: «${field.name}»`);
        }
      }
    }
  }
  return blockers;
}
