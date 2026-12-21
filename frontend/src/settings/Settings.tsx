import { useEffect, useRef, useState } from "react";
import type { CSSProperties } from "react";
import { AccountForm } from "./Accounts";
import { CategoryDuplicateForm, CategoryForm } from "./Categories";
import { Pools } from "./Pools";
import { PhoneConnection } from "./PhoneConnection";
import { OzonConnection, keyNeedsAttention } from "./OzonConnection";
import type { KeyStatus } from "./OzonConnection";
import { Field, request } from "./shared";
import type { Account, Category, Schema } from "./shared";
import { Catalog } from "../catalog/Catalog";
import { NewItem } from "../intake/NewItem";
import { Workspace } from "../workspace/Workspace";
import type { ReviewSaveHandle } from "../workspace/review";
import "./settings.css";

const sections = [
  ["workspace", "Список смены", ""],
  ["catalog", "Каталог", ""],
  ["accounts", "Кабинеты Ozon", "Реквизиты, цвет шапки и параметры выгрузки"],
  ["categories", "Профили категорий", "Поля, шаблоны, цены, размеры и дефекты"],
  ["pools", "Пулы артикулов", "Бронирование номеров и сводка смены для Excel"],
  ["phone", "Подключить телефон", ""],
] as const;
type SettingsLocation = {
  section: typeof sections[number][0];
  categoryCode: string;
  intake?: boolean;
  itemId?: string;
};
const categoryOrder = ["BK", "MG", "VN", "CS", "CD"];

function sortCategories(rows: Category[]) {
  return [...rows].sort((a, b) => {
    const order = (code: string) => categoryOrder.includes(code) ? categoryOrder.indexOf(code) : categoryOrder.length;
    return order(a.category_code) - order(b.category_code) || a.display_name.localeCompare(b.display_name);
  });
}

function textOnColor(color: string) {
  const channels = [1, 3, 5].map((offset) => {
    const channel = parseInt(color.slice(offset, offset + 2), 16) / 255;
    return channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4;
  });
  const luminance = channels[0] * 0.2126 + channels[1] * 0.7152 + channels[2] * 0.0722;
  return luminance > 0.179 ? "#000000" : "#ffffff";
}

function storedAccount(key: string) {
  try {
    return Number(localStorage.getItem(key)) || null;
  } catch {
    return null;
  }
}

function storedLocation(key: string): SettingsLocation {
  try {
    const saved: Partial<SettingsLocation> | null = JSON.parse(sessionStorage.getItem(key) ?? "null");
    const section = sections.find(([name]) => name === saved?.section)?.[0] ?? "workspace";
    const categoryCode = typeof saved?.categoryCode === "string" ? saved.categoryCode : "BK";
    return { section, categoryCode, intake: saved?.intake === true, itemId: typeof saved?.itemId === "string" ? saved.itemId : undefined };
  } catch {
    return { section: "workspace", categoryCode: "BK" };
  }
}

export function Settings({ employee, onSignOut, busy, signOutError }: {
  employee: Schema["EmployeeResponse"];
  onSignOut: () => void;
  busy: boolean;
  signOutError: string;
}) {
  const storageKey = `bookinistic.active-ozon.${employee.id}`;
  const locationKey = `bookinistic.settings-location.${employee.id}`;
  const [accounts, setAccounts] = useState<Account[] | null>(null);
  const [categories, setCategories] = useState<Category[]>([]);
  const [accountId, setAccountId] = useState(() => storedAccount(storageKey));
  const [location, setLocation] = useState(() => storedLocation(locationKey));
  const { section, categoryCode, intake } = location;
  const [intakeBusy, setIntakeBusy] = useState(false);
  const [adding, setAdding] = useState(false);
  const [categoryMode, setCategoryMode] = useState<"edit" | "create" | "duplicate">("edit");
  const [loadError, setLoadError] = useState("");
  const [attempt, setAttempt] = useState(0);
  const [skuPoolBlockers, setSkuPoolBlockers] = useState<Record<string, Schema["SkuMinDigitsPoolBlocker"][]>>({});
  const [blockersAttempt, setBlockersAttempt] = useState(0);
  const [keyStatuses, setKeyStatuses] = useState<Record<number, KeyStatus>>({});
  const [keyLoadError, setKeyLoadError] = useState(false);
  const reviewRef = useRef<ReviewSaveHandle>(null);
  const leavingReview = useRef(false);
  const admin = employee.role === "admin";
  const active = accounts?.find(({ id }) => id === accountId) ?? accounts?.[0];
  const activeCategories = categories.filter((row) => row.is_active !== false);
  const category = categories.find(({ category_code }) => category_code === categoryCode) ?? categories[0];
  const poolCategory = activeCategories.find(({ category_code }) => category_code === categoryCode) ?? activeCategories[0];
  const [, title, description] = sections.find(([key]) => key === section) ?? sections[0];
  const attention = admin ? accounts?.filter(({ id }) => keyNeedsAttention(keyStatuses[id])) ?? [] : [];

  function updateKeyStatuses(results: Record<number, KeyStatus>) {
    setKeyStatuses((previous) => {
      const next = { ...previous };
      for (const [account, result] of Object.entries(results)) {
        const id = Number(account);
        const checkedAt = Date.parse(result.checked_at ?? "") || 0;
        const previousCheck = Date.parse(previous[id]?.checked_at ?? "") || 0;
        if (checkedAt >= previousCheck) next[id] = result;
      }
      return next;
    });
  }

  useEffect(() => {
    try {
      sessionStorage.setItem(locationKey, JSON.stringify(location));
    } catch {
      // Navigation still works when browser storage is disabled.
    }
  }, [locationKey, location]);

  useEffect(() => {
    const controller = new AbortController();
    const options = { signal: controller.signal };
    void Promise.all([request<Account[]>("/accounts", options), request<Category[]>("/categories", options)])
      .then(([nextAccounts, nextCategories]) => {
        if (controller.signal.aborted) return;
        setAccounts(nextAccounts);
        setCategories(sortCategories(nextCategories));
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted) return;
        setLoadError(error instanceof Error && !(error instanceof TypeError) ? error.message : "Настройки не загрузились");
      });
    return () => controller.abort();
  }, [attempt]);

  useEffect(() => {
    if (section !== "categories" && blockersAttempt === 0) return;
    const controller = new AbortController();
    void request<Record<string, Schema["SkuMinDigitsPoolBlocker"][]>>(
      "/categories/sku-pool-blockers",
      { signal: controller.signal },
    ).then(
      (result) => { if (!controller.signal.aborted) setSkuPoolBlockers(result); },
      () => { /* Keep last known blockers if refresh fails transiently. */ },
    );
    return () => controller.abort();
  }, [section, blockersAttempt, attempt]);

  useEffect(() => {
    if (!admin) return;
    const controller = new AbortController();
    async function refreshStatuses() {
      try {
        const results = await request<Record<number, KeyStatus>>("/ozon-key-status", { signal: controller.signal });
        if (controller.signal.aborted) return;
        updateKeyStatuses(results);
        setKeyLoadError(false);
      } catch {
        if (!controller.signal.aborted) setKeyLoadError(true);
      }
    }
    void refreshStatuses();
    const interval = window.setInterval(() => void refreshStatuses(), 30_000);
    return () => { controller.abort(); window.clearInterval(interval); };
  }, [admin, accounts?.length]);

  async function navigate(change: () => void) {
    if (leavingReview.current) return;
    const save = reviewRef.current?.saveBeforeLeave();
    if (save) {
      leavingReview.current = true;
      try {
        await save;
      } catch {
        // Keep the editor open with its buffered changes and retry controls.
        return;
      } finally {
        leavingReview.current = false;
      }
    }
    change();
  }

  function activate(id: number) {
    if (id !== active?.id) setLocation((previous) => ({ ...previous, itemId: undefined }));
    setAccountId(id);
    setAdding(false);
    try {
      localStorage.setItem(storageKey, String(id));
    } catch {
      // The selection still works with browser storage disabled.
    }
  }

  function pickAccount(id: number) {
    if (id !== active?.id) return navigate(() => activate(id));
  }

  function accountSaved(saved: Account) {
    const isNew = !accounts?.some(({ id }) => id === saved.id);
    setAccounts((previous) => isNew ? [...(previous ?? []), saved]
      : (previous ?? []).map((account) => account.id === saved.id ? saved : account));
    if (isNew) activate(saved.id);
  }

  function categorySaved(saved: Category) {
    const isNew = !categories.some(({ category_code }) => category_code === saved.category_code);
    setCategories((rows) => sortCategories(
      isNew ? [...rows, saved] : rows.map((row) => row.category_code === saved.category_code ? saved : row),
    ));
    if (isNew) {
      setCategoryMode("edit");
      setLocation((previous) => ({ ...previous, categoryCode: saved.category_code }));
    }
  }

  const accent = /^#[\da-f]{6}$/i.test(active?.color_hex ?? "") ? active!.color_hex : "#29365d";
  const theme = { "--account-accent": accent, "--account-contrast": textOnColor(accent) } as CSSProperties;

  return <div className="settings-app" style={theme}>
    <header className={intake ? "intake-account" : "studio-header"}>
      {intake ? <label className="mx-auto flex min-h-11 max-w-[42rem] items-center gap-2 px-3 text-xs font-medium sm:px-6">
        <span className="shrink-0">Активный кабинет</span>
        <select className="min-h-11 min-w-0 grow bg-transparent px-1 text-base font-semibold"
          value={active?.id ?? ""} disabled={!accounts?.length || intakeBusy} onChange={(event) => pickAccount(Number(event.target.value))}>
          {!accounts?.length && <option value="">Кабинет не выбран</option>}
          {accounts?.map((row) => <option className="bg-white text-slate-950" key={row.id} value={row.id}>
            {row.name} · {row.code}{row.is_test ? " (тестовый)" : ""}
          </option>)}
        </select>
      </label> : <>
      <div className="studio-header-inner">
        <div className="studio-name">Букинистика <span>/ Ozon Studio</span></div>
        <label className="account-picker">
          <span>Активный кабинет</span>
          <select value={active?.id ?? ""} disabled={!accounts?.length || intakeBusy} onChange={(event) => pickAccount(Number(event.target.value))}>
            {!accounts?.length && <option value="">Кабинет не выбран</option>}
            {accounts?.map((account) => <option value={account.id} key={account.id}>
              {account.name} · {account.code}{account.is_test ? " (тестовый)" : ""}
            </option>)}
          </select>
        </label>
        <div className="studio-user">
          <span>{employee.name}</span>
          <button type="button" onClick={onSignOut} disabled={busy}>{busy ? "Выходим…" : "Выйти"}</button>
        </div>
      </div>
      </>}
      {attention.length > 0 && <div className="studio-key-alert">
        <button type="button" onClick={() => { void navigate(() => {
          activate(attention[0].id);
          setLocation({ ...location, section: "accounts", itemId: undefined, intake: false });
        }); }}>
          Ключи Ozon · требуют внимания: {attention.length}
        </button>
      </div>}
    </header>
    {active && <div hidden={!intake}>
      <NewItem key={active.id} account={active} categories={categories} employeeId={employee.id} visible={Boolean(intake)}
        onSettings={() => setLocation({ ...location, intake: false })} onBusy={setIntakeBusy} />
    </div>}
    {intake && !active && <main className="mx-auto max-w-[42rem] space-y-3 p-4">
      <p role="status">{loadError || (accounts ? "Добавьте кабинет Ozon в настройках." : "Загружаем настройки…")}</p>
      <button className="secondary" type="button" onClick={() => setLocation({ ...location, intake: false })}>Настройки</button>
    </main>}
    {!intake && <div className="settings-layout">
      <aside className="settings-sidebar">
        <h1>Настройки</h1>
        <button className="intake-entry" type="button"
          onClick={() => navigate(() => setLocation({ ...location, intake: true }))}>+ Новый товар</button>
        <nav aria-label="Разделы студии">
          {sections.map(([key, label]) => <button type="button" key={key} aria-current={section === key ? "page" : undefined}
            onClick={() => navigate(() => {
              setLocation({ ...location, section: key, itemId: undefined });
              setAdding(false);
              setCategoryMode("edit");
            })}>{label}</button>)}
        </nav>
      </aside>
      <main className="settings-content">
        {signOutError && <p className="notice error" role="alert">{signOutError}</p>}
        {loadError ? <div className="settings-panel">
          <p role="alert">{loadError}</p>
          <button className="secondary" type="button" onClick={() => { setLoadError(""); setAttempt(attempt + 1); }}>Повторить</button>
        </div> : !accounts ? <p role="status">Загружаем настройки…</p> : <>
          <div className="settings-heading">
            <div>
              <h2>
                {adding ? "Новый кабинет"
                  : section === "categories" && categoryMode === "create" ? "Новая категория"
                    : section === "categories" && categoryMode === "duplicate" ? "Дублирование категории"
                      : section === "workspace" && location.itemId ? "Проверка карточки" : title}
              </h2>
              {description && <p>{description}</p>}
            </div>
            {section === "accounts" && !adding && admin && accounts.length < 4
              && <button type="button" className="secondary" onClick={() => setAdding(true)}>+ Кабинет</button>}
            {section === "categories" && categoryMode === "edit" && admin
              && <button type="button" className="secondary" onClick={() => setCategoryMode("create")}>+ Категория</button>}
          </div>
          {section === "categories" && categoryMode === "edit" && category && <div className="section-filter">
            <Field label="Категория"><select value={category.category_code}
              onChange={(event) => setLocation({ ...location, categoryCode: event.target.value })}>
              {categories.map((row) => <option key={row.category_code} value={row.category_code}>
                {row.display_name} · {row.category_code}{row.is_active === false ? " (отключена)" : ""}
              </option>)}
            </select></Field>
          </div>}
          {section === "pools" && poolCategory && <div className="section-filter">
            <Field label="Категория"><select value={poolCategory.category_code}
              onChange={(event) => setLocation({ ...location, categoryCode: event.target.value })}>
              {activeCategories.map((row) => <option key={row.category_code} value={row.category_code}>{row.display_name} · {row.category_code}</option>)}
            </select></Field>
          </div>}
          {section === "workspace" && active && <Workspace key={active.id} account={active} accounts={accounts}
            categories={categories} employeeId={employee.id} itemId={location.itemId} reviewRef={reviewRef}
            onOpen={(id) => navigate(() => setLocation({ ...location, itemId: id }))}
            onClose={() => navigate(() => setLocation({ ...location, itemId: undefined }))}
            onMoved={(id, itemId) => { activate(id); setLocation({ ...location, itemId }); }} />}
          {section === "catalog" && active && <Catalog key={active.id} accountId={active.id} employeeId={employee.id}
            onOpen={(id) => setLocation({ ...location, section: "workspace", itemId: id })} />}
          {section === "accounts" && (adding || active) && <div className="settings-form">
            {admin && !adding && active && <OzonConnection key={`connection-${active.id}`}
              accountId={active.id} status={keyStatuses[active.id]} loadError={keyLoadError}
              onChecked={(id, status) => updateKeyStatuses({ [id]: status })} />}
            <AccountForm key={adding ? "new" : active?.id} account={adding ? null : active ?? null}
              accounts={accounts} categories={activeCategories} admin={admin} onSaved={accountSaved} onCancel={() => setAdding(false)} />
          </div>}
          {section === "categories" && categoryMode === "create" && <CategoryForm
            key="new-category"
            category={null}
            admin={admin}
            accountId={active?.id ?? null}
            onSaved={categorySaved}
            onCancel={() => setCategoryMode("edit")}
          />}
          {section === "categories" && categoryMode === "duplicate" && category && <CategoryDuplicateForm
            key={`dup-${category.category_code}`}
            source={category}
            admin={admin}
            onCreated={categorySaved}
            onCancel={() => setCategoryMode("edit")}
          />}
          {section === "categories" && categoryMode === "edit" && category && <CategoryForm
            key={category.category_code}
            category={category}
            admin={admin}
            accountId={active?.id ?? null}
            skuPoolBlockers={skuPoolBlockers[category.category_code] ?? []}
            onSaved={categorySaved}
            onDuplicate={() => setCategoryMode("duplicate")}
          />}
          {section === "pools" && active && poolCategory && <Pools key={`${active.id}/${poolCategory.category_code}`} account={active} category={poolCategory}
            onPoolReserved={() => setBlockersAttempt((value) => value + 1)} />}
          {section === "phone" && <PhoneConnection />}
          {section !== "categories" && section !== "phone" && !active && !adding && <p className="settings-panel">Добавьте кабинет Ozon.</p>}
          {section === "categories" && categoryMode === "edit" && !category && <p className="settings-panel">Профили категорий пока отсутствуют.</p>}
          {section === "pools" && !poolCategory && <p className="settings-panel">Нет активных категорий для бронирования пулов.</p>}
        </>}
      </main>
    </div>}
  </div>;
}
