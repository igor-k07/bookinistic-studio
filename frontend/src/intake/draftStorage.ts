import type { Schema } from "../settings/shared";

type Item = Schema["ItemResponse"];
export const coverField = "extra_attributes_json.9356";
export const paperField = "extra_attributes_json.10755";
export type PrintChoice = Pick<Schema["Candidate"], "value" | "dictionary_value_id">;

export function printChoice(raw: unknown): PrintChoice | undefined {
  if (!raw || typeof raw !== "object" || !("value" in raw) || typeof raw.value !== "string" || !raw.value.trim()
    || !("dictionary_value_id" in raw) || typeof raw.dictionary_value_id !== "number"
    || !Number.isSafeInteger(raw.dictionary_value_id) || raw.dictionary_value_id <= 0) return;
  return { value: raw.value, dictionary_value_id: raw.dictionary_value_id };
}

export type Fields = Partial<Pick<Schema["ItemPatchFields"],
  "category_code" | "length_mm" | "width_mm" | "height_mm" | "weight_g" | "price" |
  "defect_chips_json" | "defect_notes" | "is_bundle" | "bundle_count" | "pages_breakdown_json" | "pages" | "binding">>
  & Partial<Record<typeof coverField | typeof paperField, PrintChoice | null>>;

export type Draft = {
  id: string | null;
  version: number;
  pending: Fields;
  createId?: string;
  creationCategory?: string;
  snapshot?: Fields;
  pagesText?: string;
  editedAt?: number;
};

export const emptyDraft: Draft = { id: null, version: 0, pending: {} };

export function newDraftId() {
  // randomUUID requires HTTPS, but getRandomValues is available over LAN HTTP.
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6]! & 0x0f) | 0x40;
  bytes[8] = (bytes[8]! & 0x3f) | 0x80;
  const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join("-");
}

function documentEditorId() {
  const key = "bookinistic.intake.editor";
  const id = newDraftId();
  try {
    const navigation = performance.getEntriesByType("navigation")[0] as PerformanceNavigationTiming | undefined;
    const previous = sessionStorage.getItem(key);
    if (previous && (navigation?.type === "reload" || navigation?.type === "back_forward")) return previous;
    sessionStorage.setItem(key, id);
  } catch {
    // The local draft still has an independent slot and can be reopened explicitly.
  }
  return id;
}

export const editorId = documentEditorId();

export function readDraft(key: string): Draft | null {
  try {
    const saved: Draft | null = JSON.parse(localStorage.getItem(key) ?? "null");
    return saved?.pending ? saved : null;
  } catch {
    return null;
  }
}

export function recoverableDrafts(prefix: string, currentKey: string) {
  try {
    return Object.keys(localStorage)
      .filter((key) => key.startsWith(`${prefix}.draft.`) && key !== currentKey)
      .flatMap((key) => {
        const draft = readDraft(key);
        return draft ? [{ key, draft }] : [];
      })
      .sort((a, b) => (b.draft.editedAt ?? 0) - (a.draft.editedAt ?? 0));
  } catch {
    return [];
  }
}

export function hasLocalDraft(draft: Draft) {
  return Boolean(draft.id || draft.createId || draft.pagesText || Object.keys(draft.pending).length);
}

export function snapshotFields(item: Item): Fields {
  return {
    category_code: item.category_code,
    price: item.price,
    length_mm: item.length_mm,
    width_mm: item.width_mm,
    height_mm: item.height_mm,
    weight_g: item.weight_g,
    defect_chips_json: item.defect_chips_json,
    defect_notes: item.defect_notes,
    is_bundle: item.is_bundle,
    bundle_count: item.bundle_count,
    ...(item.book_details && {
      binding: item.book_details.binding,
      pages: item.book_details.pages,
      pages_breakdown_json: item.book_details.pages_breakdown_json,
      [coverField]: printChoice(item.extra_attributes_json?.["9356"]) ?? null,
      [paperField]: printChoice(item.extra_attributes_json?.["10755"]) ?? null,
    }),
  };
}
