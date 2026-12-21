import { useState } from "react";
import type { FormEvent, ReactNode } from "react";
import type { components } from "../api/schema";

export type Schema = components["schemas"];
export type Account = Schema["AccountResponse"];
export type Category = Schema["CategoryResponse"];

class ApiResponseError extends Error {
  constructor(message: string, readonly detail: unknown) {
    super(message);
  }
}

export type ActionNotice = { text: string; error: boolean; detail?: unknown };

export async function request<T>(path: string, options?: RequestInit): Promise<T> {
  return apiRequest<T>(`/api/settings${path}`, options);
}

export async function apiRequest<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await fetch(path, options);
  const data = await response.json().catch(() => null);
  if (response.status === 401) window.dispatchEvent(new Event("session-expired"));
  if (!response.ok) {
    const detail = data?.detail;
    const message = typeof detail === "string" ? detail : detail?.message;
    throw new ApiResponseError(typeof message === "string" ? message : `Ошибка сервера (${response.status})`, detail);
  }
  return data as T;
}

export function send<T>(path: string, method: "POST" | "PUT" | "PATCH", body: unknown): Promise<T> {
  return request<T>(path, {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export function useAction() {
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<ActionNotice | null>(null);

  async function run(action: () => Promise<string>) {
    setBusy(true);
    setNotice(null);
    try {
      setNotice({ text: await action(), error: false });
    } catch (error) {
      setNotice({
        text: error instanceof Error && !(error instanceof TypeError)
          ? error.message
          : "Не удалось связаться с сервером",
        error: true,
        detail: error instanceof ApiResponseError ? error.detail : undefined,
      });
    } finally {
      setBusy(false);
    }
  }

  return { busy, notice, run };
}

export function Notice({ notice }: { notice: ReturnType<typeof useAction>["notice"] }) {
  if (!notice) return null;
  return <p className={notice.error ? "notice error" : "notice"} role={notice.error ? "alert" : "status"}>{notice.text}</p>;
}

export function Panel({ title, children }: { title: string; children: ReactNode }) {
  return <section className="settings-panel"><h3>{title}</h3>{children}</section>;
}

export function Field({ label, children }: { label: string; children: ReactNode }) {
  return <label className="settings-field"><span>{label}</span>{children}</label>;
}

export function Check({ label, name, checked }: { label: string; name: string; checked?: boolean }) {
  return <label className="settings-check"><input type="checkbox" name={name} defaultChecked={checked} />{label}</label>;
}

export function JsonField({ label, name, value }: { label: string; name: string; value: unknown }) {
  return <Field label={label}>
    <textarea className="json-input" name={name} defaultValue={JSON.stringify(value, null, 2)} spellCheck={false} rows={4} />
  </Field>;
}

export function textValue(data: FormData, name: string): string {
  return String(data.get(name) ?? "");
}

export function jsonValue<T>(data: FormData, name: string, label: string): T {
  try {
    return JSON.parse(textValue(data, name)) as T;
  } catch {
    throw new Error(`Проверьте формат JSON в поле «${label}»`);
  }
}

export function numberValue(data: FormData, name: string): number {
  return Number(textValue(data, name));
}

export function nullableNumber(data: FormData, name: string): number | null {
  return textValue(data, name) === "" ? null : numberValue(data, name);
}

export function formData(event: FormEvent<HTMLFormElement>): FormData {
  event.preventDefault();
  return new FormData(event.currentTarget);
}
