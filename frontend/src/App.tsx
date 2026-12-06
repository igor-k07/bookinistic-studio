import { useCallback, useEffect, useState } from "react";

interface HealthResponse {
  status: "ok";
  app: string;
  version: string;
  timezone: string;
  frontend_built: boolean;
}

type LoadState =
  | { kind: "loading" }
  | { kind: "ok"; data: HealthResponse }
  | { kind: "error"; message: string };

export function App() {
  const [state, setState] = useState<LoadState>({ kind: "loading" });

  const checkHealth = useCallback(async () => {
    setState({ kind: "loading" });
    try {
      const response = await fetch("/api/health", {
        headers: { Accept: "application/json" },
      });
      if (!response.ok) {
        throw new Error(`HTTP ${response.status}`);
      }
      const data = (await response.json()) as HealthResponse;
      setState({ kind: "ok", data });
    } catch (err) {
      const message =
        err instanceof Error ? err.message : "Не удалось подключиться к серверу";
      setState({ kind: "error", message });
    }
  }, []);

  useEffect(() => {
    void checkHealth();
  }, [checkHealth]);

  return (
    <div className="min-h-screen bg-stone-50 px-4 py-10 text-stone-900">
      <main className="mx-auto max-w-xl rounded-2xl border border-stone-200 bg-white p-6 shadow-sm sm:p-8">
        <div className="flex items-start justify-between gap-4">
          <div>
            <p className="text-xs font-semibold uppercase tracking-wider text-amber-700">
              Шаг 0.2 · Базовый каркас
            </p>
            <h1 className="mt-1 text-2xl font-bold tracking-tight text-stone-900">
              Букинистика / Ozon Studio
            </h1>
            <p className="mt-2 text-sm text-stone-600">
              FastAPI и собранный React + TypeScript + Tailwind фронтенд работают
              на одном порту <code className="rounded bg-stone-100 px-1.5 py-0.5 text-xs">:8000</code>.
            </p>
          </div>
        </div>

        <section className="mt-6 rounded-xl border border-stone-200 bg-stone-50 p-4">
          <div className="flex items-center justify-between gap-3">
            <h2 className="text-sm font-semibold text-stone-800">
              Статус сервера (<code className="text-xs">/api/health</code>)
            </h2>
            <button
              type="button"
              onClick={() => void checkHealth()}
              className="rounded-lg border border-stone-300 bg-white px-3 py-1.5 text-xs font-medium text-stone-700 transition hover:bg-stone-100 active:scale-[0.99]"
            >
              Проверить снова
            </button>
          </div>

          <div className="mt-3 text-sm">
            {state.kind === "loading" && (
              <p className="text-stone-500">Запрашиваем /api/health…</p>
            )}

            {state.kind === "error" && (
              <div className="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-red-800">
                Ошибка подключения: {state.message}
              </div>
            )}

            {state.kind === "ok" && (
              <dl className="grid grid-cols-2 gap-x-4 gap-y-2 text-xs sm:text-sm">
                <dt className="text-stone-500">Состояние</dt>
                <dd className="font-semibold text-emerald-700">
                  {state.data.status.toUpperCase()}
                </dd>
                <dt className="text-stone-500">Приложение</dt>
                <dd className="font-mono text-stone-800">{state.data.app}</dd>
                <dt className="text-stone-500">Версия</dt>
                <dd className="font-mono text-stone-800">{state.data.version}</dd>
                <dt className="text-stone-500">Часовой пояс</dt>
                <dd className="font-mono text-stone-800">{state.data.timezone}</dd>
                <dt className="text-stone-500">Сборка фронтенда</dt>
                <dd className="font-medium text-stone-800">
                  {state.data.frontend_built ? "Найдена (frontend/dist)" : "Отсутствует"}
                </dd>
              </dl>
            )}
          </div>
        </section>
      </main>
    </div>
  );
}

