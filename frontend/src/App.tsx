import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import type { components } from "./api/schema";
import { Settings } from "./settings/Settings";

type Employee = components["schemas"]["EmployeeResponse"];
type EmployeeChoice = components["schemas"]["EmployeeChoice"];
type LoginRequest = components["schemas"]["LoginRequest"];

type Screen =
  | { kind: "loading" }
  | { kind: "login"; employees: EmployeeChoice[] }
  | { kind: "signed-in"; employee: Employee }
  | { kind: "error"; message: string };

async function readJson<T>(response: Response): Promise<T> {
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(
      typeof data?.detail === "string" ? data.detail : `Ошибка сервера (${response.status})`,
    );
  }
  return data as T;
}

function errorMessage(error: unknown): string {
  return error instanceof Error && !(error instanceof TypeError)
    ? error.message
    : "Не удалось связаться с сервером";
}

export function App() {
  const [screen, setScreen] = useState<Screen>({ kind: "loading" });
  const [attempt, setAttempt] = useState(0);
  const [userId, setUserId] = useState("");
  const [pin, setPin] = useState("");
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    const options = { signal: controller.signal };

    async function loadSession() {
      try {
        const response = await fetch("/api/auth/me", options);
        if (response.status !== 401) {
          const employee = await readJson<Employee>(response);
          if (!options.signal.aborted) setScreen({ kind: "signed-in", employee });
          return;
        }
        const employees = await readJson<EmployeeChoice[]>(
          await fetch("/api/auth/employees", options),
        );
        if (!options.signal.aborted) {
          setUserId(employees.length === 1 ? String(employees[0].id) : "");
          setScreen({ kind: "login", employees });
        }
      } catch (error) {
        if (!options.signal.aborted) setScreen({ kind: "error", message: errorMessage(error) });
      }
    }

    void loadSession();
    return () => controller.abort();
  }, [attempt]);

  useEffect(() => {
    function expireSession() {
      setScreen({ kind: "loading" });
      setAttempt((previous) => previous + 1);
    }
    window.addEventListener("session-expired", expireSession);
    return () => window.removeEventListener("session-expired", expireSession);
  }, []);

  function reloadSession() {
    setScreen({ kind: "loading" });
    setAttempt((previous) => previous + 1);
  }

  async function signIn(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    setActionError("");
    try {
      const body: LoginRequest = { pin, user_id: Number(userId) };
      const employee = await readJson<Employee>(
        await fetch("/api/auth/login", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        }),
      );
      setPin("");
      setScreen({ kind: "signed-in", employee });
    } catch (error) {
      setActionError(errorMessage(error));
    } finally {
      setBusy(false);
    }
  }

  async function signOut() {
    setBusy(true);
    setActionError("");
    try {
      const response = await fetch("/api/auth/logout", { method: "POST" });
      if (!response.ok) await readJson(response);
      reloadSession();
    } catch (error) {
      setActionError(errorMessage(error));
    } finally {
      setBusy(false);
    }
  }

  const fieldClass =
    "mt-1.5 w-full rounded-lg border border-stone-300 bg-white px-3 py-2.5 focus-visible:outline-2 focus-visible:outline-amber-700";
  const buttonClass =
    "rounded-lg bg-stone-900 px-4 py-2.5 font-medium text-white hover:bg-stone-700 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-700 disabled:opacity-50";

  if (screen.kind === "signed-in") {
    return <Settings key={screen.employee.id} employee={screen.employee} busy={busy}
      onSignOut={() => void signOut()} signOutError={actionError} />;
  }

  return (
    <div className="min-h-screen bg-stone-100 px-4 py-12 text-stone-900 sm:py-24">
      <main className="mx-auto max-w-md rounded-2xl border border-stone-200 bg-white p-6 shadow-sm sm:p-8">
        <h1 className="text-2xl font-semibold tracking-tight">Букинистика / Ozon Studio</h1>

        {screen.kind === "loading" && (
          <p role="status" className="mt-6 text-stone-600">Проверяем сессию…</p>
        )}

        {screen.kind === "error" && (
          <div className="mt-6 space-y-4">
            <p role="alert" className="text-red-700">{screen.message}</p>
            <button type="button" className={buttonClass} onClick={reloadSession}>
              Повторить
            </button>
          </div>
        )}

        {screen.kind === "login" && (
          <form className="mt-6 space-y-4" onSubmit={(event) => void signIn(event)}>
            <label className="block font-medium">
              PIN
              <input
                className={fieldClass}
                type="password"
                value={pin}
                onChange={(event) => setPin(event.target.value)}
                required
              />
            </label>
            <label className="block font-medium">
              Сотрудник
              <select
                className={fieldClass}
                value={userId}
                onChange={(event) => setUserId(event.target.value)}
                required
              >
                <option value="" disabled>Выберите сотрудника</option>
                {screen.employees.map((employee) => (
                  <option value={employee.id} key={employee.id}>{employee.name}</option>
                ))}
              </select>
            </label>
            {screen.employees.length === 0 && (
              <p role="status" className="text-stone-600">Нет активных сотрудников.</p>
            )}
            <button type="submit" className={`${buttonClass} w-full`} disabled={busy || !userId}>
              {busy ? "Входим…" : "Войти"}
            </button>
          </form>
        )}

        {actionError && <p role="alert" className="mt-4 text-red-700">{actionError}</p>}
      </main>
    </div>
  );
}
