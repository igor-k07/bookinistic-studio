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
