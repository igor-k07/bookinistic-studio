import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { Field, Notice, Panel, formData, nullableNumber, numberValue, request, send, useAction } from "./shared";
import type { Account, Category, Schema } from "./shared";

type Pool = Schema["SkuPoolState"];
type Summary = Schema["ShiftSummary"];

export function Pools({ account, category, onPoolReserved }: {
  account: Account;
  category: Category;
  onPoolReserved?: () => void;
}) {
  const base = `/accounts/${account.id}`;
  const poolPath = `${base}/pools/${encodeURIComponent(category.category_code)}`;
  const [state, setState] = useState<Pool | null>(null);
  const [loadError, setLoadError] = useState("");
  const [attempt, setAttempt] = useState(0);
  const [summary, setSummary] = useState<Summary | null>(null);
  const [shiftDate, setShiftDate] = useState("");
  const textarea = useRef<HTMLTextAreaElement>(null);
  const { busy, notice, run } = useAction();
  const { busy: summaryBusy, notice: summaryNotice, run: runSummary } = useAction();

  useEffect(() => {
    const controller = new AbortController();
    void request<Pool>(poolPath, { signal: controller.signal }).then(
      (pool) => { if (!controller.signal.aborted) setState(pool); },
      (error: unknown) => {
        if (!controller.signal.aborted) {
          setLoadError(error instanceof Error && !(error instanceof TypeError) ? error.message : "Пул не загрузился");
        }
      },
    );
    return () => controller.abort();
  }, [poolPath, attempt]);

  function reserve(count: number, startNumber: number | null) {
    void run(async () => {
      const updated = await send<Pool>(poolPath, "POST", { count, start_number: startNumber });
      setState(updated);
      setSummary(null);
      onPoolReserved?.();
      return `Добавлено номеров: ${updated.newly_added_count}. Сохранён остаток: ${updated.carried_over_count}.`;
    });
  }

  function reserveCustom(event: FormEvent<HTMLFormElement>) {
    const data = formData(event);
    reserve(numberValue(data, "count"), nullableNumber(data, "start"));
  }

  function loadSummary() {
    void runSummary(async () => {
      const query = shiftDate ? `?shift_date=${encodeURIComponent(shiftDate)}` : "";
      const result = await request<Summary>(`${base}/shift-summary${query}`);
      setSummary(result);
      setShiftDate(result.shift_date);
      return "";
    });
  }

  function copySummary() {
    if (!summary) return;
    void runSummary(async () => {
      try {
        await navigator.clipboard.writeText(summary.text);
        return "Сводка скопирована";
      } catch {
        textarea.current?.focus();
        textarea.current?.select();
        return document.execCommand("copy") ? "Сводка скопирована" : "Текст выделен. Скопируйте его с клавиатуры.";
      }
    });
  }

  return <div className="settings-form">
    <Panel title={`Пул артикулов · ${category.display_name}`}>
      <p className="settings-help">Зарезервируйте номера для программы и передайте диапазон коллегам, которые ведут Excel.</p>
      {loadError && <div className="settings-actions">
        <p role="alert" className="notice error">{loadError}</p>
        <button className="secondary" type="button" onClick={() => { setLoadError(""); setAttempt(attempt + 1); }}>
          Повторить
        </button>
      </div>}
      {!state && !loadError && <p role="status">Загружаем пул…</p>}
      {state && <dl className="pool-stats">
        <div><dt>Префикс</dt><dd>{state.prefix}</dd></div>
        <div><dt>Минимум цифр</dt><dd>{state.min_digits ?? category.sku_min_digits ?? 5}</dd></div>
        <div><dt>Свободных номеров</dt><dd>{state.remaining_count ?? "Без лимита"}</dd></div>
        <div><dt>Доступный диапазон</dt><dd>{state.remainder_start_offer_id
          ? `${state.remainder_start_offer_id} — ${state.remainder_end_offer_id}` : "—"}</dd></div>
      </dl>}
      <div className="settings-actions">
        {[10, 20, 30].map((count) => <button className="secondary" key={count} type="button" disabled={!state || busy}
          onClick={() => reserve(count, null)}>+{count}</button>)}
      </div>
      <form className="inline-form" onSubmit={reserveCustom}>
        <Field label="Первый номер"><input type="number" name="start" min={1} placeholder="Следующий" disabled={!state || busy} /></Field>
        <Field label="Количество"><input type="number" name="count" min={1} max={99999} required disabled={!state || busy} /></Field>
        <button className="primary" type="submit" disabled={!state || busy}>{busy ? "Проверяем…" : "Забронировать"}</button>
      </form>
      <Notice notice={notice?.text ? notice : null} />
    </Panel>
    <Panel title="Сводка смены для Excel">
      <div className="inline-form">
        <Field label="Дата смены"><input type="date" value={shiftDate} onChange={(event) => {
          setShiftDate(event.target.value);
          setSummary(null);
        }} disabled={summaryBusy} /></Field>
        <button className="secondary" type="button" onClick={loadSummary} disabled={summaryBusy || busy}>
          {summaryBusy ? "Загрузка…" : "Показать сводку"}
        </button>
        {summary && <button className="primary" type="button" onClick={copySummary}>Копировать сводку</button>}
      </div>
      {summary && <Field label="Текст сводки">
        <textarea readOnly value={summary.text} ref={textarea} className="json-input" rows={8} />
      </Field>}
      <Notice notice={summaryNotice?.text ? summaryNotice : null} />
    </Panel>
  </div>;
}
