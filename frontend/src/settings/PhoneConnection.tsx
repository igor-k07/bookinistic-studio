import { useEffect, useState } from "react";
import { apiRequest } from "./shared";
import type { Schema } from "./shared";

const storageKey = "bookinistic.phone-lan-url";
type Connection = Schema["LanConnection"];

function savedUrl() {
  try {
    return localStorage.getItem(storageKey) ?? "";
  } catch {
    return "";
  }
}

export function PhoneConnection() {
  const [connections, setConnections] = useState<Connection[] | null>(null);
  const [selectedUrl, setSelectedUrl] = useState(savedUrl);
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const active = connections?.find(({ url }) => url === selectedUrl) ?? connections?.[0];

  useEffect(() => {
    const controller = new AbortController();
    async function loadConnections() {
      try {
        const result = await apiRequest<Connection[]>("/api/lan", { signal: controller.signal });
        if (!controller.signal.aborted) setConnections(result);
      } catch {
        if (!controller.signal.aborted) setFailed(true);
      }
    }
    void loadConnections();
    return () => controller.abort();
  }, [attempt]);

  function refresh() {
    setFailed(false);
    setConnections(null);
    setAttempt((value) => value + 1);
  }

  function select(url: string) {
    setSelectedUrl(url);
    try {
      localStorage.setItem(storageKey, url);
    } catch {
      // The switcher still works without browser storage.
    }
  }

  return <section className="settings-panel w-full max-w-xl">
    <div className="space-y-4">
      {failed ? <p role="alert">Не удалось загрузить локальные адреса.</p>
        : connections === null ? <p role="status">Ищем локальные адреса…</p>
        : !active ? <p role="status">Нет доступных LAN IP. Подключите компьютер к локальной сети и обновите список.</p>
        : <>
          <p>Подключите телефон к той же локальной сети и отсканируйте QR-код камерой.</p>
          {connections.length > 1 && <label className="block max-w-xs">
            <span className="mb-1 block font-medium">LAN IP</span>
            <select className="w-full rounded-md border border-slate-400 bg-white px-3 py-2"
              value={active.url} onChange={(event) => select(event.target.value)}>
              {connections.map(({ url }) => <option key={url} value={url}>{new URL(url).hostname}</option>)}
            </select>
          </label>}
          <img className="h-auto w-64 max-w-full" width="256" height="256"
            src={`data:image/png;base64,${active.qr_png_base64}`} alt={`QR-код для ${active.url}`} />
          <a className="inline-block break-all font-medium underline" href={active.url}>{active.url}</a>
        </>}
      {(connections !== null || failed) && <div>
        <button className="secondary" type="button" onClick={refresh}>Обновить адреса</button>
      </div>}
    </div>
  </section>;
}
