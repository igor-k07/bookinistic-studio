import { useState } from "react";
import type { Schema } from "../settings/shared";
import { message } from "./draft";
import { newDraftId } from "./draftStorage";

type Item = Schema["ItemResponse"];

export function MovePhoto({ sourceId, photoNumber, locked, loadTargets, move, close }: {
  sourceId: string;
  photoNumber: number;
  locked: boolean;
  loadTargets: (offset: number) => Promise<Item[]>;
  move: (targetId: string, createTarget: boolean) => Promise<void>;
  close: () => void;
}) {
  const [targets, setTargets] = useState<Item[]>([]);
  const [selected, setSelected] = useState("new");
  const [newTarget] = useState(newDraftId);
  const [offset, setOffset] = useState(0);
  const [loaded, setLoaded] = useState(false);
  const [hasMore, setHasMore] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function more() {
    setBusy(true);
    setError("");
    try {
      const batch = await loadTargets(offset);
      setTargets((current) => [...current, ...batch.filter((item) =>
        item.id !== sourceId && !current.some(({ id }) => id === item.id)
      )]);
      setOffset(offset + batch.length);
      setHasMore(batch.length === 20);
      setLoaded(true);
    } catch (failure) {
      setError(message(failure));
    } finally {
      setBusy(false);
    }
  }

  async function submit() {
    setBusy(true);
    setError("");
    try {
      await move(selected === "new" ? newTarget : selected, selected === "new");
    } catch (failure) {
      setError(message(failure));
    } finally {
      setBusy(false);
    }
  }

  return <section aria-label={`Перенос фото ${photoNumber}`} className="space-y-2 rounded-xl border border-blue-200 bg-blue-50 p-3">
    <h3 className="font-semibold">Куда перенести фото {photoNumber}?</h3>
    <label className="block text-sm">Карточка назначения
      <select value={selected} onChange={(event) => setSelected(event.target.value)} disabled={busy || locked}
        className="mt-1 min-h-11 w-full rounded-lg border border-slate-300 bg-white px-2 text-base">
        <option value="new">Новый черновик</option>
        {targets.map((item) => <option value={item.id} key={item.id}>
          {item.title || item.base_title || item.category_code} · {new Date(item.updated_at).toLocaleString("ru-RU")} · {item.id.slice(0, 6)}
        </option>)}
      </select>
    </label>
    {(!loaded || hasMore) && <button type="button" className="min-h-11 text-sm font-medium text-blue-900 underline"
      disabled={busy || locked} onClick={() => void more()}>
      {loaded ? "Показать ещё черновики" : "Показать существующие черновики"}
    </button>}
    {loaded && targets.length === 0 && !hasMore && <p className="text-sm">Других черновиков в этом кабинете нет.</p>}
    {error && <p role="alert" className="text-sm text-red-800">{error}</p>}
    <div className="flex flex-wrap gap-2">
      <button type="button" disabled={busy || locked} onClick={() => void submit()}
        className="min-h-11 rounded-lg bg-blue-800 px-3 text-sm font-medium text-white disabled:opacity-45">
        {busy ? "Подождите…" : "Перенести фото"}
      </button>
      <button type="button" className="min-h-11 rounded-lg px-3 text-sm" disabled={busy} onClick={close}>Отмена</button>
    </div>
  </section>;
}
