import { useEffect, useState } from "react";
import type { Account, Schema } from "../settings/shared";
import type { Item, useReview } from "./review";
import { errorText, publicationInFlight, workspaceRequest } from "./review";
import { canCheckPhotos, sharpChange, UNBOUND_CATEGORY_BLOCKER } from "./eligibility";

const remoteStatus: Record<string, string> = {
  draft: "Ещё не отправлено", archived: "В архиве", processing: "В обработке", active: "Активна", error: "Нужна сверка",
};
const stages: Record<string, string> = {
  none: "Ревизия экземпляра", unarchived: "Выведено из архива",
  attributes_submitted: "Атрибуты отправлены", offer_id_updated: "Артикул подтверждён",
};

export function Publication({
  item, editor, account, disabled, unboundCategory = false, uploadBlockers = [], onOpen, onBusy,
}: {
  item: Item; editor: ReturnType<typeof useReview>; account: Account; disabled: boolean;
  unboundCategory?: boolean;
  uploadBlockers?: string[];
  onOpen: (id: string) => void; onBusy: (busy: boolean) => void;
}) {
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const [confirm, setConfirm] = useState(false);
  const listing = item.listings[0];
  const restoring = Boolean(item.field_meta_json.restoration);
  const canAssignSku = !restoring && listing.ozon_status === "draft"
    && listing.ozon_product_id == null && !listing.offer_id;
  const legacy = restoring && Boolean((item.field_meta_json.annotation_plot as { legacy_ozon_annotation?: boolean })?.legacy_ozon_annotation);
  const previous = Number(listing.observed_price);
  const price = Number(editor.value("price"));
  const action = listing.can_poll ? "poll" : restoring ? "restore" : "upload";
  const busy = item.publishing || disabled || editor.checking || editor.saving
    || (action !== "poll" && (publicationInFlight(item) || Boolean(editor.pending)));
  const label = listing.can_poll ? "Проверить статус" : restoring
    ? listing.restore_stage === "none" ? "Восстановить на Ozon" : "Продолжить восстановление"
    : listing.ozon_product_id ? "Обновить на Ozon" : "Выгрузить на Ozon";

  useEffect(() => {
    if (!item.publishing) return;
    let stopped = false;
    let timer: number;
    async function refresh() {
      try {
        const next = await editor.reload();
        if (stopped) return;
        setError("");
        if (!next.publishing) return;
      } catch (failure) {
        if (stopped) return;
        setError(errorText(failure));
      }
      timer = window.setTimeout(() => void refresh(), 1200);
    }
    timer = window.setTimeout(() => void refresh(), 700);
    return () => { stopped = true; window.clearTimeout(timer); };
    // reload reads the current card through the autosave queue.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [item.publishing]);

  async function perform(kind: "send" | "fallback" | "photos" | "assign-sku") {
    setError("");
    setMessage("");
    setConfirm(false);
    onBusy(true);
    try {
      await editor.run(async () => {
        if (kind === "fallback") {
          const draft = await workspaceRequest<Item>(`/uploads/${item.id}/fallback?account_id=${account.id}`, "POST");
          onOpen(draft.id);
        } else if (kind === "assign-sku") {
          await workspaceRequest<Item>(`/items/${item.id}/assign-sku?account_id=${account.id}`, "POST");
        } else if (kind === "photos") {
          const result = await workspaceRequest<Schema["PhotoCheckResponse"]>(
            `/catalog/${item.id}/check-photos?account_id=${account.id}`, "POST",
          );
          setMessage(result.outcome === "checked" ? "Фото сверены с Ozon." :
            result.outcome === "incomplete" ? "Ozon пока не вернул все данные о фото." : "Проверка сейчас недоступна.");
        } else {
          const body: Schema["UploadRequest"] = { account_id: account.id, item_ids: [item.id], action };
          await workspaceRequest("/uploads", "POST", body);
        }
      }, false);
      if (kind !== "fallback") await editor.reload();
    } catch (failure) { setError(errorText(failure)); }
    finally { onBusy(false); }
  }

  const visibleBlockers = unboundCategory
    ? uploadBlockers.filter((blocker) => blocker !== UNBOUND_CATEGORY_BLOCKER)
    : uploadBlockers;

  return <section className="settings-panel space-y-3" aria-label="Выгрузка на Ozon">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <div className="space-y-1">
        <h3>{restoring ? "Восстановление" : "Выгрузка"} · {account.name}</h3>
        <p className="text-sm text-slate-600">В Ozon · {remoteStatus[listing.ozon_status]}
          {restoring && ` · ${stages[listing.restore_stage]}`}
          {listing.pending_offer_id && ` · Новый артикул ${listing.pending_offer_id}`}
          {listing.last_task_id && ` · Задача №${listing.last_task_id}`}</p>
      </div>
      {item.publishing ? <p role="status" className="text-sm font-semibold">Выполняется операция Ozon…</p> :
        <div className="flex flex-wrap gap-2">
          {canAssignSku && <button className="secondary" type="button" disabled={busy}
            onClick={() => void perform("assign-sku")}>Присвоить артикул</button>}
          {canCheckPhotos(item) && <button className="secondary" type="button" disabled={busy}
            onClick={() => void perform("photos")}>Проверить фото</button>}
          {!confirm && <button className="primary" type="button"
            disabled={busy || (action !== "poll" && (unboundCategory || uploadBlockers.length > 0))
              || (action === "restore" && (legacy || !item.review_confirmed))}
            onClick={() => action === "restore" ? setConfirm(true) : void perform("send")}>{label}</button>}
        </div>}
    </div>
    {unboundCategory && <p className="rounded-lg bg-amber-50 p-3 text-sm text-amber-950" role="status">
      Категория пока не привязана к Ozon. Черновик можно заполнять и сохранять; перед отправкой настройте категорию и тип товара Ozon в «Профилях категорий».
    </p>}
    {!listing.can_poll && !item.publishing && visibleBlockers.length > 0 && (
      <div className="rounded-lg border border-amber-300 bg-amber-50 p-3 text-sm text-amber-950" role="status">
        <p className="font-semibold">Перед отправкой нужно заполнить:</p>
        <ul className="mt-1 list-disc space-y-0.5 pl-5">
          {visibleBlockers.map((blocker) => <li key={blocker}>{blocker}</li>)}
        </ul>
      </div>
    )}
    {listing.price_quarantine && <p className="rounded-lg bg-amber-100 p-3 text-amber-950">
      Карантин цен · Подтвердите цену в кабинете Ozon.</p>}
    {sharpChange(previous, price, account.price_warning_pct) && <p className="rounded-lg bg-amber-50 p-3 text-amber-950">
      Возможен карантин цен. Цена меняется с {previous} ₽ на {price} ₽.</p>}
    {restoring && !listing.can_poll && <p className="text-sm text-amber-900">
      Сверьте название, цену, дефекты и аннотацию. Старые фото при восстановлении заменятся шаблоном.
      Остаток выставьте вручную в кабинете Ozon.</p>}
    {legacy && <p className="rounded-lg bg-amber-50 p-3 text-sm text-amber-950">
      В старой аннотации может быть подвал. Перенесите только сюжет в поле «Текст аннотации», затем проверьте итоговый текст.</p>}
    {!listing.can_poll && !item.publishing && <label className="settings-check">
      <input type="checkbox" checked={Boolean(editor.value("review_confirmed"))}
        disabled={busy || legacy} onChange={(event) => editor.update({ review_confirmed: event.target.checked })} />
      {restoring ? "Сверил данные нового экземпляра" : "Проверил жёлтые предупреждения для пакетной выгрузки"}
    </label>}
    {confirm && <div className="flex flex-wrap items-center gap-2">
      <button className="primary" type="button" disabled={busy || !item.review_confirmed || legacy}
        onClick={() => void perform("send")}>Подтвердить восстановление и сброс фото</button>
      <button className="secondary" type="button" onClick={() => setConfirm(false)}>Отмена</button>
    </div>}
    {listing.publication_error && !item.publishing && <div className="space-y-2 rounded-lg bg-red-50 p-3 text-sm text-red-900">
      <p role="alert">{listing.publication_error}</p>
      {listing.error_details != null && <details><summary>Техдетали</summary>
        <pre className="mt-2 max-h-56 overflow-auto whitespace-pre-wrap break-all">{JSON.stringify(listing.error_details, null, 2)}</pre>
      </details>}
      {listing.can_fallback && <button className="secondary" type="button" disabled={busy}
        onClick={() => void perform("fallback")}>Создать новую карточку на основе архивной с новым артикулом</button>}
    </div>}
    {listing.publication_warning && <p className="text-amber-900">{listing.publication_warning}</p>}
    {message && <p role="status">{message}</p>}
    {error && <p className="notice error" role="alert">{error}</p>}
  </section>;
}
