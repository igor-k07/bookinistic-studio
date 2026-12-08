import { useEffect, useRef, useState } from "react";
import type { Schema } from "../settings/shared";
import { ApiError, message } from "./draft";
import { MovePhoto } from "./MovePhoto";

const button = "min-h-11 rounded-lg border border-slate-300 px-3 text-sm font-medium hover:bg-slate-50 disabled:opacity-45";
type Upload = {
  id: number;
  file: File;
  progress: number;
  status: "queued" | "active" | "failed";
  error?: string;
  interrupted?: boolean;
};

export function Photos({ photos, itemId, hint, limit, locked, upload, changePhoto, movePhoto, openMovedDraft, photoTargets, onPending }: {
  photos: Schema["PhotoResponse"][];
  itemId?: string;
  hint: string;
  limit: number;
  locked: boolean;
  upload: (file: File, progress: (value: number) => void) => Promise<void>;
  changePhoto: (id: string, action: "cover" | "delete") => Promise<void>;
  movePhoto: (id: string, targetId: string, createTarget: boolean) => Promise<void>;
  openMovedDraft: (id: string) => Promise<void>;
  photoTargets: (offset: number) => Promise<Schema["ItemResponse"][]>;
  onPending: (pending: boolean) => void;
}) {
  const [uploads, setUploads] = useState<Upload[]>([]);
  const [action, setAction] = useState("");
  const [error, setError] = useState("");
  const [moveId, setMoveId] = useState("");
  const [moved, setMoved] = useState<{ targetId: string; created: boolean } | null>(null);
  const sequence = useRef(0);
  const processing = useRef(false);
  const picker = useRef<HTMLInputElement>(null);

  function update(id: number, patch: Partial<Upload>) {
    setUploads((rows) => rows.map((row) => row.id === id ? { ...row, ...patch } : row));
  }

  useEffect(() => {
    onPending(uploads.length > 0 || Boolean(action) || Boolean(moveId));
    const next = uploads.find((row) => row.status === "queued");
    if (!next || processing.current || action || locked) return;
    processing.current = true;
    update(next.id, { status: "active", progress: 0 });
    void upload(next.file, (progress) => update(next.id, { progress })).then(
      () => {
        processing.current = false;
        setUploads((rows) => rows.filter((row) => row.id !== next.id));
      },
      (failure: unknown) => {
        processing.current = false;
        update(next.id, {
          status: "failed",
          error: message(failure),
          interrupted: !(failure instanceof ApiError),
        });
      },
    );
  }, [uploads, action, moveId, locked, upload, onPending]);

  useEffect(() => {
    function reconnect() {
      setUploads((rows) => rows.map((row) => row.status === "failed" && row.interrupted
        ? { ...row, status: "queued" } : row));
    }
    window.addEventListener("online", reconnect);
    return () => window.removeEventListener("online", reconnect);
  }, []);

  async function mutate(id: string, operation: "cover" | "delete") {
    setError("");
    setAction(id);
    try {
      await changePhoto(id, operation);
    } catch (failure) {
      setError(message(failure));
    } finally {
      setAction("");
    }
  }

  const isMutating = Boolean(action) || uploads.some(({ status }) => status !== "failed");
  const moveIndex = photos.findIndex((photo) => photo.id === moveId);

  return <section className="space-y-3 rounded-2xl border border-slate-200 bg-white p-3.5 sm:p-5" aria-labelledby="intake-photos">
    <div className="flex items-center justify-between gap-2">
      <h2 id="intake-photos" className="text-lg font-semibold">Фото</h2>
      <span className="rounded-full bg-slate-100 px-2.5 py-1 text-xs tabular-nums text-slate-600">{photos.length} / {limit}</span>
    </div>
    <p className="text-sm text-slate-600">{hint}</p>
    <input ref={picker} type="file" className="sr-only" tabIndex={-1} aria-label="Файлы фотографий"
      accept="image/*,.heic,.heif" multiple onChange={(event) => {
        const batch = Array.from(event.currentTarget.files ?? []).map((file): Upload => ({
          id: ++sequence.current, file, progress: 0, status: "queued",
        }));
        if (batch.length) onPending(true);
        setUploads((rows) => [...rows, ...batch]);
        event.currentTarget.value = "";
      }} />
    <button type="button" className="min-h-12 w-full rounded-xl border border-dashed border-blue-400 bg-blue-50 px-3 font-semibold text-blue-900 hover:bg-blue-100 disabled:opacity-45"
      disabled={locked || Boolean(moveId)} onClick={() => picker.current?.click()}>+ Добавить фото</button>
    {uploads.length > 0 && <ul aria-label="Очередь загрузки" className="space-y-2">
      {uploads.map(({ id, file, progress, status, error: detail }) => <li key={id} className="space-y-1.5 rounded-lg bg-slate-50 p-2.5">
        <p className="truncate text-sm font-medium" title={file.name}>{file.name}</p>
        {status === "queued" && <p className="text-xs text-slate-600">В очереди</p>}
        {status === "active" && <div className="flex items-center gap-2 text-xs text-slate-700">
          <progress aria-label={`Загрузка ${file.name}`} className="h-2 w-full accent-blue-700" max={100} value={progress} />
          <span className="shrink-0">{progress === 100 ? "Обработка…" : `${progress}%`}</span>
        </div>}
        {status === "failed" && <>
          <p role="alert" className="text-sm text-red-800">{detail}</p>
          <div className="flex flex-wrap gap-2">
            <button type="button" className={button} disabled={locked} onClick={() => update(id, { status: "queued" })}>Повторить загрузку</button>
            <button type="button" className={button} disabled={locked}
              onClick={() => setUploads((rows) => rows.filter((row) => row.id !== id))}>Убрать из очереди</button>
          </div>
        </>}
      </li>)}
    </ul>}
    {error && <p role="alert" className="text-sm text-red-800">{error}</p>}
    {moved && <div className="space-y-2">
      <p role="status" className="text-sm text-emerald-800">
        {moved.created ? "Фото перенесено в новый черновик." : "Фото перенесено в выбранный черновик."}
      </p>
      <button type="button" className={button} disabled={locked || uploads.length > 0 || Boolean(action || moveId)}
        onClick={async () => {
          setAction(moved.targetId);
          setError("");
          try {
            await openMovedDraft(moved.targetId);
          } catch (failure) {
            setError(message(failure));
          } finally {
            setAction("");
          }
        }}>Открыть карточку назначения</button>
    </div>}
    {itemId && moveIndex !== -1 && <MovePhoto key={moveId} sourceId={itemId} photoNumber={moveIndex + 1}
      locked={locked || isMutating} loadTargets={photoTargets} close={() => setMoveId("")}
      move={async (targetId, createTarget) => {
        await movePhoto(moveId, targetId, createTarget);
        setMoveId("");
        setMoved({ targetId, created: createTarget });
      }} />}
    {photos.length > 0 && <ul className="grid grid-cols-2 gap-2 sm:grid-cols-3">
      {photos.map((photo, index) => <li key={photo.id} className="min-w-0 overflow-hidden rounded-xl border border-slate-200 bg-slate-50">
        <div className="relative aspect-[4/3] bg-slate-100">
          <img className="h-full w-full object-contain" src={photo.thumb_path ? `/api/photos/${photo.id}/file/thumb` : photo.remote_url ?? undefined}
            alt={`Фото ${index + 1}`} />
          {photo.is_cover && <span className="absolute left-1.5 top-1.5 rounded-md bg-slate-900 px-2 py-1 text-xs font-medium text-white">Обложка</span>}
        </div>
        <div className="grid gap-1 border-t border-slate-200 p-1.5">
          {!photo.is_cover && <button type="button" className={button} disabled={locked || isMutating || Boolean(moveId)}
            aria-label={`Сделать обложкой фото ${index + 1}`} onClick={() => void mutate(photo.id, "cover")}>На обложку</button>}
          {photo.local_path && <button type="button" className={button} disabled={locked || isMutating || Boolean(moveId)}
            aria-label={`Перенести фото ${index + 1}`} onClick={() => {
              setMoved(null);
              setMoveId(photo.id);
            }}>Перенести</button>}
          <button type="button" className="min-h-11 rounded-lg px-2 text-sm font-medium text-red-800 hover:bg-red-50 disabled:opacity-45"
            disabled={locked || isMutating || Boolean(moveId)} aria-label={`Удалить фото ${index + 1}`} onClick={() => void mutate(photo.id, "delete")}>Удалить</button>
        </div>
      </li>)}
    </ul>}
  </section>;
}
