import { useEffect, useState } from "react";
import type { Schema } from "../settings/shared";
import { errorText, workspaceRequest } from "./review";

type Decision = Schema["Decision"];
type Candidate = Schema["Candidate"];
type Field = Schema["DictionaryField"];
type ChoiceAction = "replace" | "select";

const textColor = { green: "text-emerald-800", yellow: "text-amber-900", red: "text-red-800" };
const labels = { green: "Проверено", yellow: "Нужна проверка", red: "Не найдено" };
const compact = new Set([4189, 4389, 23273, 9356, 10755, 22232, 8857, 8862, 9236, 22391, 8229, 9300, 22405, 20688, 22958]);

function DictionaryChoice({ decision, name, attributeId, index, available, scope, path, locked, onPick }: {
  decision?: Decision;
  name: string;
  attributeId: number;
  index: number;
  available: boolean;
  scope: string;
  path: string;
  locked: boolean;
  onPick: (candidate: Candidate, action: ChoiceAction) => Promise<void>;
}) {
  const [action, setAction] = useState<ChoiceAction>();
  const [query, setQuery] = useState("");
  const [rows, setRows] = useState<Candidate[] | null>(null);
  const [error, setError] = useState("");
  const [choosing, setChoosing] = useState(false);
  const browse = compact.has(attributeId);
  const search = query.trim();
  const canSearch = search.length >= 2 || (browse && search === "");

  useEffect(() => {
    if (!action || !available || locked || !canSearch) return;
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      const params = new URLSearchParams({ q: search, attribute_id: String(attributeId) });
      void workspaceRequest<Candidate[]>(`${path}&${params}`, "GET", undefined, controller.signal).then((result) => {
        if (!controller.signal.aborted) setRows(result);
      }).catch((failure) => {
        if (!controller.signal.aborted) setError(errorText(failure));
      });
    }, search ? 275 : 0);
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [action, available, locked, canSearch, search, path, attributeId, scope]);

  function openPicker(mode: ChoiceAction) {
    setAction(mode);
    setRows(null);
    setError("");
    setQuery(browse ? "" : decision?.source ?? "");
  }

  async function pick(candidate: Candidate) {
    setChoosing(true);
    setError("");
    try {
      await onPick(candidate, action ?? "select");
      setAction(undefined);
    } catch (failure) {
      setError(errorText(failure));
    } finally { setChoosing(false); }
  }

  const fixed = decision?.reason === "constant" || decision?.reason === "invalid_constant";
  const displayValue = fixed && decision?.dictionary_value_id == null
    ? ({ true: "Да", false: "Нет" } as Record<string, string>)[decision?.value ?? ""] ?? decision?.value
    : decision?.value;
  const automatic = decision?.candidates ?? [];
  const options = action ? rows ?? [] : automatic;
  const canMatch = decision?.source && (decision.source !== decision.value || decision.status !== "green");

  return <div className="space-y-2">
    {decision && <p className={`text-sm ${textColor[decision.status]}`} role="status">
      {decision.source && decision.source !== decision.value && <span>{decision.source} · </span>}
      {decision.reason === "invalid_constant" ? "Ошибка настройки профиля" :
        decision.reason === "constant" ? "Фиксированное значение" :
          decision.reason === "manual" || decision.reason === "selected" ? "Выбрано вручную" :
            decision.skipped ? "Можно пропустить" : labels[decision.status]}
      {displayValue && <> · <strong>{displayValue}</strong></>}
      {decision.dictionary_value_id != null && <> <span className="tabular-nums">({decision.dictionary_value_id})</span></>}
    </p>}
    {!fixed && available && <>
      {!action && <div className="flex flex-wrap gap-2">
        <button className="plain-button" type="button" disabled={locked || choosing} onClick={() => openPicker("replace")}>
          {decision?.source ? "Заменить значение" : browse ? "Значения справочника" : "Поиск в справочнике"}
        </button>
        {canMatch && <button className="plain-button" type="button" disabled={locked || choosing} onClick={() => openPicker("select")}>
          Сопоставить исходный текст
        </button>}
      </div>}
      {action && <div className="flex items-center gap-2">
        <label className="settings-field grow">
          <span className="text-sm">{action === "replace" ? "Значение карточки" : `Соответствие для «${decision?.source}»`}</span>
          <input type="search" maxLength={512} value={query} placeholder={`Поиск Ozon · ${name}`}
            aria-label={`Поиск Ozon · ${name} ${index + 1}`}
            onChange={(event) => { setQuery(event.target.value); setRows(null); setError(""); }} />
        </label>
        <button type="button" className="plain-button" onClick={() => { setAction(undefined); setError(""); }}>Закрыть</button>
      </div>}
      {error && <p className="text-sm text-red-800" role="alert">{error}</p>}
      {action && canSearch && rows === null && !error && <p className="text-sm text-slate-600" role="status">Ищем в справочнике…</p>}
      {action && rows?.length === 0 && <p className="text-sm text-slate-600">Совпадений нет</p>}
      {!action && automatic.length > 0 && <p className="text-sm">Соответствия для «{decision?.source}»</p>}
      {options.length > 0 && <ul className="max-h-48 divide-y divide-slate-100 overflow-auto rounded-lg border border-slate-200 bg-white">
        {options.map((candidate) => <li key={candidate.dictionary_value_id}>
          <button type="button" disabled={locked || choosing} onClick={() => void pick(candidate)}
            className="w-full px-3 py-2 text-left text-sm hover:bg-slate-50 disabled:opacity-60">
            {candidate.value} <span className="text-slate-600">({candidate.dictionary_value_id})</span>
            {candidate.initials_conflict && <span className="ml-2 text-amber-900">Различаются инициалы</span>}
          </button>
        </li>)}
      </ul>}
    </>}
  </div>;
}

export function DictionaryField({ field, name, attributeId, dictionaryId, scope, searchPath, locked, addValue, onRemove, onVerify, onPick }: {
  field?: Field;
  name: string;
  attributeId: number;
  dictionaryId: number;
  scope: string;
  searchPath: string;
  locked: boolean;
  addValue?: boolean;
  onRemove?: (index: number) => void;
  onVerify: () => void;
  onPick: (index: number, candidate: Candidate, action: ChoiceAction) => Promise<void>;
}) {
  const resolved = field?.values.length ? field.values : [undefined];
  const fixed = resolved.some((entry) => entry?.reason === "constant" || entry?.reason === "invalid_constant");
  const values = addValue && !fixed && resolved.some((entry) => entry?.source) ? [...resolved, undefined] : resolved;
  return <div className="space-y-2">
    {values.map((entry, index) => <div key={`${scope}/${index}/${entry?.source ?? ""}`} className="space-y-1">
      <DictionaryChoice decision={entry} attributeId={attributeId} index={index} name={name} available={Boolean(dictionaryId)}
        scope={scope} path={searchPath} locked={locked} onPick={(candidate, action) => onPick(index, candidate, action)} />
      {onRemove && !fixed && entry?.source && <button className="plain-button" type="button" disabled={locked}
        aria-label={`Убрать значение · ${name} ${index + 1}`} onClick={() => onRemove(index)}>Убрать значение</button>}
    </div>)}
    {!!dictionaryId && !fixed && <button type="button" className="plain-button" disabled={locked} onClick={onVerify}>Проверить снова</button>}
  </div>;
}
