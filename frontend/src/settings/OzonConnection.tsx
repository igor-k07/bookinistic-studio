import { useState } from "react";
import { Panel, request } from "./shared";
import type { Schema } from "./shared";

export type KeyStatus = Schema["KeyStatus"];

const connectionText: Record<KeyStatus["connection"], string> = {
  pending: "Ожидается первая проверка",
  not_configured: "Реквизиты кабинета не заполнены",
  connected: "Подключение подтверждено",
  insufficient_permissions: "Ключу не хватает прав для синхронизации или выгрузки",
  rejected: "Ozon отклонил подключение",
  unavailable: "Не удалось обновить данные Ozon",
};

const expiryText: Record<KeyStatus["expiry"], string> = {
  unknown: "",
  valid: "",
  expiring: "Ключ истекает в ближайшие 14 дней. Запланируйте замену.",
  urgent: "Ключ истекает в ближайшие 3 дня. Замените его как можно скорее.",
  expired: "Срок действия ключа истёк.",
};

export function keyNeedsAttention(status: KeyStatus | undefined) {
  return !!status && status.connection !== "pending" && status.connection !== "not_configured"
    && (status.connection !== "connected" || status.expiry !== "valid");
}

const dateFormat = new Intl.DateTimeFormat("ru-RU", { dateStyle: "medium", timeStyle: "short" });

export function OzonConnection({ accountId, status, loadError, onChecked }: {
  accountId: number;
  status: KeyStatus | undefined;
  loadError: boolean;
  onChecked: (id: number, result: KeyStatus) => void;
}) {
  const [checking, setChecking] = useState(false);
  const [checkError, setCheckError] = useState(false);
  const expiry = status?.expiry ?? "unknown";
  const stale = status?.connection === "unavailable" || status?.connection === "rejected";

  async function check() {
    setChecking(true);
    setCheckError(false);
    try {
      onChecked(accountId, await request<KeyStatus>(`/accounts/${accountId}/check-connection`, { method: "POST" }));
    } catch {
      setCheckError(true);
    } finally {
      setChecking(false);
    }
  }

  return <Panel title="Подключение к Ozon">
    <div role="status">
      <p>{status ? connectionText[status.connection] : loadError ? "Статус подключения недоступен" : "Загружаем статус подключения…"}</p>
      {status?.expires_at
        ? <p>{stale ? "Последний известный срок" : "Ключ действует до"}{" "}
            <time dateTime={status.expires_at}>{dateFormat.format(new Date(status.expires_at))}</time>
          </p>
        : status && status.connection !== "pending" && <p>Срок не удалось определить</p>}
      <p>Последняя проверка{" "}{status?.checked_at
        ? <time dateTime={status.checked_at}>{dateFormat.format(new Date(status.checked_at))}</time>
        : "ещё не проводилась"}</p>
      {expiryText[expiry] && <p className={expiry === "expiring" ? "ozon-key-warning" : "notice error"}>{expiryText[expiry]}</p>}
    </div>
    <div className="settings-actions">
      <button type="button" className="secondary" disabled={checking} onClick={() => void check()}>
        {checking ? "Проверяем…" : "Проверить подключение"}
      </button>
    </div>
    {checkError && <p className="notice error" role="alert">Не удалось запустить проверку. Повторите попытку.</p>}
    <p className="settings-help">Для замены ключа запустите утилиту «rotate_ozon_key» на машине со Студией. После замены перезапустите Студию.</p>
  </Panel>;
}
