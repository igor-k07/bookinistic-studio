import type { Schema } from "../settings/shared";
import type { Item } from "./review";

export const statuses: Record<string, string> = {
  draft: "Черновик",
  recognizing: "Распознаётся",
  review: "На проверке",
  error: "Ошибка",
  ozon_processing: "В обработке Ozon",
  ozon_needs_photos: "На Ozon · нужны фото",
  ready: "Готово",
  archived: "Архив",
};

export function coverPhoto(item: Item) {
  const local = item.photos.filter(({ thumb_path }) => thumb_path);
  const photos = local.length ? local : item.photos;
  return photos.find(({ is_cover }) => is_cover) ?? photos[0];
}

export function photoUrl(photo: Schema["PhotoResponse"]) {
  return photo.thumb_path ? `/api/photos/${photo.id}/file/thumb` : photo.remote_url;
}
