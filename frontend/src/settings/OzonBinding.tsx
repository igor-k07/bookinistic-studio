import { useEffect, useRef, useState } from "react";
import { Field, request, send } from "./shared";
import type { Schema } from "./shared";

type OzonCategoryType = Schema["OzonCategoryTypeResponse"];
type Attribute = Schema["AttributeResponse"];
type DictionaryValues = Schema["AttributeDictionaryValuesResponse"];
type DictionaryOption = Schema["DictionaryValueOption"];
type CompatibilityReport = Schema["BindingCompatibilityReport"];
type Rule = Schema["FieldRule"];

function parseAttributeKey(key: string): number | null {
  const clean = key.startsWith("extra_attributes_json.")
    ? key.slice("extra_attributes_json.".length)
    : key;
  return /^\d+$/.test(clean) ? Number(clean) : null;
}

function formatConfiguredValue(raw: unknown): string {
  if (raw == null) return "";
  if (typeof raw === "boolean") return raw ? "Да" : "Нет";
  if (typeof raw === "object" && !Array.isArray(raw)) {
    const obj = raw as Record<string, unknown>;
    const val = typeof obj.value === "string" ? obj.value : "";
    const id = obj.dictionary_value_id != null ? String(obj.dictionary_value_id) : "";
    if (val && id) return `${val} (${id})`;
    return val || id;
  }
  if (raw === "true") return "Да";
  if (raw === "false") return "Нет";
  return String(raw);
}

function scalarInputValue(raw: unknown): string {
  if (raw == null) return "";
  if (typeof raw === "object" && !Array.isArray(raw)) {
    const val = (raw as Record<string, unknown>).value;
    return val == null ? "" : String(val);
  }
  return String(raw);
}

function attrTypeLabel(attr: Attribute): string {
  if (attr.dictionary_id > 0) return attr.is_collection ? "Справочник (список)" : "Справочник";
  const t = attr.attr_type.toLowerCase();
  if (t === "boolean" || t === "bool") return "Да / Нет";
  if (t === "integer" || t === "int") return "Целое число";
  if (t === "decimal" || t === "number" || t === "float") return "Число";
  return attr.is_collection ? "Текст (список)" : "Текст";
}

function DictionaryValuePicker({
  accountId,
  categoryId,
  typeId,
  attribute,
  title,
  onPick,
  onClose,
}: {
  accountId: number | null;
  categoryId: number;
  typeId: number;
  attribute: Attribute;
  title: string;
  onPick: (option: DictionaryOption) => void;
  onClose: () => void;
}) {
  const [query, setQuery] = useState("");
  const [data, setData] = useState<DictionaryValues | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [requestState, setRequestState] = useState({ attempt: 0, refresh: false });

  useEffect(() => {
    if (!accountId) {
      setError("Выберите активный кабинет Ozon в шапке для загрузки справочника.");
      return;
    }
    const controller = new AbortController();
    const cleaned = query.trim();
    const timer = window.setTimeout(() => {
      setLoading(true);
      setError("");
      const params = new URLSearchParams({ account_id: String(accountId), limit: "100" });
      if (cleaned) params.set("q", cleaned);
      if (requestState.refresh) params.set("refresh", "true");
      void request<DictionaryValues>(
        `/ozon/attributes/${categoryId}/${typeId}/${attribute.attribute_id}/values?${params}`,
        { signal: controller.signal },
      ).then(
        (result) => {
          if (!controller.signal.aborted) {
            setData(result);
            setLoading(false);
          }
        },
        (failure: unknown) => {
          if (!controller.signal.aborted) {
            setError(failure instanceof Error ? failure.message : "Справочник Ozon недоступен");
            setLoading(false);
          }
        },
      );
    }, cleaned && !requestState.refresh ? 250 : 0);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [accountId, categoryId, typeId, attribute.attribute_id, query, requestState]);

  return <div className="ozon-dict-picker">
    <div className="ozon-dict-picker-header">
      <strong>{title}: «{attribute.name}»</strong>
      <button type="button" className="plain-button" onClick={onClose}>Закрыть</button>
    </div>
    <div className="inline-form">
      <Field label="Поиск допустимых значений Ozon">
        <input
          type="search"
          value={query}
          placeholder="Введите от 2 символов для поиска…"
          onChange={(event) => {
            setQuery(event.target.value);
            setRequestState((prev) => (prev.refresh ? { attempt: prev.attempt, refresh: false } : prev));
          }}
          onKeyDown={(event) => {
            if (event.key === "Enter") event.preventDefault();
          }}
        />
      </Field>
      <button
        type="button"
        className="secondary"
        disabled={loading}
        onClick={() => setRequestState((prev) => ({ attempt: prev.attempt + 1, refresh: true }))}
      >
        Обновить
      </button>
    </div>
    {loading && <p className="settings-help" role="status">Загружаем допустимые значения…</p>}
    {error && <div className="notice error" role="alert">
      {error}{" "}
      <button
        type="button"
        className="plain-button"
        onClick={() => setRequestState((prev) => ({ attempt: prev.attempt + 1, refresh: prev.refresh }))}
      >
        Повторить
      </button>
    </div>}
    {data && !loading && <>
      {data.has_more && <p className="settings-help">
        Показана часть справочника. Введите название в поиск (от 2 символов), чтобы найти нужное значение.
      </p>}
      {(data.values ?? []).length > 0 ? <ul className="ozon-picker-list">
        {(data.values ?? []).map((option) => <li key={option.dictionary_value_id}>
          <button type="button" className="ozon-picker-option" onClick={() => onPick(option)}>
            <span>{option.value}</span>
            <code>{option.dictionary_value_id}</code>
          </button>
        </li>)}
      </ul> : <p className="settings-help">Подходящие значения не найдены.</p>}
    </>}
  </div>;
}

export function OzonBinding({
  accountId,
  ozonCategoryId,
  ozonTypeId,
  constants,
  fallbacks,
  fieldRules,
  admin,
  onChangeBinding,
  onChangeConstants,
  onChangeFallbacks,
  onChangeFieldRules,
  onAttributesSynced,
}: {
  accountId: number | null;
  ozonCategoryId: number | null;
  ozonTypeId: number | null;
  constants: Record<string, unknown>;
  fallbacks: Record<string, unknown>;
  fieldRules: Record<string, Rule>;
  admin: boolean;
  onChangeBinding: (catId: number | null, typeId: number | null) => void;
  onChangeConstants: (next: Record<string, unknown>) => void;
  onChangeFallbacks: (next: Record<string, unknown>) => void;
  onChangeFieldRules: (next: Record<string, Rule>) => void;
  onAttributesSynced?: (catId: number, typeId: number, rows: Attribute[]) => void;
}) {
  const [boundEntry, setBoundEntry] = useState<OzonCategoryType | null>(null);
  const [treeQuery, setTreeQuery] = useState("");
  const [treeResults, setTreeResults] = useState<OzonCategoryType[] | null>(null);
  const [treeLoading, setTreeLoading] = useState(false);
  const [treeError, setTreeError] = useState("");

  const [attributes, setAttributes] = useState<Attribute[]>([]);
  const [attrsLoading, setAttrsLoading] = useState(false);
  const [attrsError, setAttrsError] = useState("");
  const [attrFilter, setAttrFilter] = useState("");
  const [onlyImportant, setOnlyImportant] = useState(true);

  const [compatibility, setCompatibility] = useState<CompatibilityReport | null>(null);
  const [compatLoading, setCompatLoading] = useState(false);
  const [compatError, setCompatError] = useState("");

  const [picker, setPicker] = useState<{ attributeId: number; target: "constant" | "fallback" } | null>(null);

  const attrsRequestSeqRef = useRef(0);
  const loadControllerRef = useRef<AbortController | null>(null);
  const syncControllerRef = useRef<AbortController | null>(null);
  const managedPairRef = useRef<string | null>(null);

  const hasBinding = ozonCategoryId != null && ozonTypeId != null && ozonCategoryId > 0 && ozonTypeId > 0;

  useEffect(() => () => {
    loadControllerRef.current?.abort();
    syncControllerRef.current?.abort();
  }, []);

  // Resolve human-readable label for currently selected (ozonCategoryId, ozonTypeId)
  useEffect(() => {
    if (!hasBinding || !accountId) {
      setBoundEntry(null);
      return;
    }
    if (boundEntry && boundEntry.description_category_id === ozonCategoryId && boundEntry.type_id === ozonTypeId) {
      return;
    }
    const controller = new AbortController();
    const params = new URLSearchParams({
      account_id: String(accountId),
      description_category_id: String(ozonCategoryId),
      type_id: String(ozonTypeId),
      include_disabled: "true",
      limit: "5",
    });
    void request<OzonCategoryType[]>(`/ozon/category-types?${params}`, { signal: controller.signal }).then(
      (rows) => {
        if (!controller.signal.aborted) setBoundEntry(rows[0] ?? null);
      },
      () => {
        // Keep IDs visible if Ozon tree is temporarily offline.
      },
    );
    return () => controller.abort();
  }, [hasBinding, accountId, ozonCategoryId, ozonTypeId, boundEntry]);

  // Load locally cached attributes for the selected pair
  useEffect(() => {
    const pairKey = hasBinding ? `${ozonCategoryId}/${ozonTypeId}` : null;
    if (pairKey !== null && managedPairRef.current === pairKey) {
      return;
    }
    managedPairRef.current = null;
    syncControllerRef.current?.abort();
    syncControllerRef.current = null;
    loadControllerRef.current?.abort();
    loadControllerRef.current = null;
    setPicker(null);
    setAttrsError("");
    setAttrsLoading(false);
    if (!hasBinding) {
      attrsRequestSeqRef.current += 1;
      setAttributes([]);
      setCompatibility(null);
      return;
    }
    const reqId = ++attrsRequestSeqRef.current;
    const controller = new AbortController();
    loadControllerRef.current = controller;
    void request<Attribute[]>(`/attributes/${ozonCategoryId}/${ozonTypeId}`, { signal: controller.signal }).then(
      (rows) => {
        if (!controller.signal.aborted && attrsRequestSeqRef.current === reqId) {
          setAttributes(rows);
        }
      },
      () => {
        if (!controller.signal.aborted && attrsRequestSeqRef.current === reqId) {
          setAttributes([]);
        }
      },
    );
    return () => {
      controller.abort();
      if (loadControllerRef.current === controller) {
        loadControllerRef.current = null;
      }
    };
  }, [hasBinding, ozonCategoryId, ozonTypeId]);

  async function searchTree(refresh = false) {
    if (!accountId) {
      setTreeError("Выберите активный кабинет Ozon в шапке, чтобы искать категории Ozon.");
      return;
    }
    setTreeLoading(true);
    setTreeError("");
    try {
      const params = new URLSearchParams({ account_id: String(accountId), limit: "60" });
      if (treeQuery.trim()) params.set("q", treeQuery.trim());
      if (refresh) params.set("refresh", "true");
      const rows = await request<OzonCategoryType[]>(`/ozon/category-types?${params}`);
      setTreeResults(rows);
    } catch (failure) {
      setTreeError(failure instanceof Error ? failure.message : "Не удалось загрузить справочник категорий Ozon");
    } finally {
      setTreeLoading(false);
    }
  }

  async function syncAttributes(catId: number, typeId: number, checkCompatAfter = false) {
    loadControllerRef.current?.abort();
    loadControllerRef.current = null;
    syncControllerRef.current?.abort();
    const controller = new AbortController();
    syncControllerRef.current = controller;
    const reqId = ++attrsRequestSeqRef.current;

    if (!accountId) {
      setAttrsLoading(false);
      setAttrsError("Выберите активный кабинет Ozon в шапке для загрузки характеристик.");
      return;
    }
    setAttrsLoading(true);
    setAttrsError("");
    try {
      const rows = await request<Attribute[]>(
        `/ozon/attributes/${catId}/${typeId}/sync?account_id=${accountId}`,
        { method: "POST", signal: controller.signal },
      );
      if (controller.signal.aborted || attrsRequestSeqRef.current !== reqId) return;
      setAttributes(rows);
      onAttributesSynced?.(catId, typeId, rows);
      if (checkCompatAfter) {
        await runCompatibilityCheck(catId, typeId, controller.signal);
      }
    } catch (failure) {
      if (controller.signal.aborted || attrsRequestSeqRef.current !== reqId) return;
      setAttrsError(failure instanceof Error ? failure.message : "Не удалось загрузить характеристики Ozon");
    } finally {
      if (syncControllerRef.current === controller) {
        syncControllerRef.current = null;
      }
      if (!controller.signal.aborted && attrsRequestSeqRef.current === reqId) {
        setAttrsLoading(false);
      }
    }
  }

  async function runCompatibilityCheck(catId: number, typeId: number, signal?: AbortSignal) {
    setCompatLoading(true);
    setCompatError("");
    try {
      const query = accountId ? `?account_id=${accountId}` : "";
      const body: Schema["BindingCompatibilityRequest"] = {
        ozon_category_id: catId,
        ozon_type_id: typeId,
        constants_json: constants as Schema["BindingCompatibilityRequest"]["constants_json"],
        fallbacks_json: fallbacks as Schema["BindingCompatibilityRequest"]["fallbacks_json"],
        field_rules_json: fieldRules,
        verify_remote: Boolean(accountId),
      };
      const report = await send<CompatibilityReport>(`/ozon/check-compatibility${query}`, "POST", body);
      if (!signal?.aborted) setCompatibility(report);
    } catch (failure) {
      if (!signal?.aborted) {
        setCompatError(failure instanceof Error ? failure.message : "Не удалось проверить совместимость значений");
      }
    } finally {
      if (!signal?.aborted) setCompatLoading(false);
    }
  }

  async function selectEntry(entry: OzonCategoryType) {
    const changed = entry.description_category_id !== ozonCategoryId || entry.type_id !== ozonTypeId;
    managedPairRef.current = `${entry.description_category_id}/${entry.type_id}`;
    if (changed) {
      setAttributes([]);
      setPicker(null);
    }
    setBoundEntry(entry);
    setTreeResults(null);
    setCompatibility(null);
    onChangeBinding(entry.description_category_id, entry.type_id);
    const hasConfigured = Object.keys(constants).some((k) => parseAttributeKey(k) !== null)
      || Object.keys(fallbacks).some((k) => parseAttributeKey(k) !== null)
      || Object.keys(fieldRules).some((k) => parseAttributeKey(k) !== null);
    await syncAttributes(entry.description_category_id, entry.type_id, changed && hasConfigured);
  }

  function clearIncompatible() {
    const issues = compatibility?.issues ?? [];
    if (!compatibility || !issues.length) return;
    const nextConstants = { ...constants };
    const nextFallbacks = { ...fallbacks };
    const nextRules = { ...fieldRules };
    for (const issue of issues) {
      const keys = [String(issue.attribute_id), `extra_attributes_json.${issue.attribute_id}`];
      if (issue.source === "constant") {
        for (const key of keys) delete nextConstants[key];
      } else if (issue.source === "fallback") {
        for (const key of keys) delete nextFallbacks[key];
      } else if (issue.source === "field_rule") {
        for (const key of keys) {
          if (!Object.hasOwn(nextRules, key)) continue;
          const existing = nextRules[key];
          if (existing?.required_at_intake) {
            nextRules[key] = { requirement: "optional", autofill: "auto", hide_constant: false, required_at_intake: true };
          } else {
            delete nextRules[key];
          }
        }
      }
    }
    onChangeConstants(nextConstants);
    onChangeFallbacks(nextFallbacks);
    onChangeFieldRules(nextRules);
    setCompatibility({ ...compatibility, issues: [] });
  }

  function setRule(key: string, patch: Partial<Rule>) {
    const current: Rule = fieldRules[key] ?? {
      requirement: "optional",
      autofill: "auto",
      hide_constant: false,
      required_at_intake: false,
    };
    const merged: Rule = { ...current, ...patch };
    const isDefault = merged.requirement === "optional"
      && merged.autofill === "auto"
      && !merged.hide_constant
      && !merged.required_at_intake;
    if (isDefault) {
      const next = { ...fieldRules };
      delete next[key];
      onChangeFieldRules(next);
    } else {
      onChangeFieldRules({ ...fieldRules, [key]: merged });
    }
  }

  function setConstant(key: string, value: unknown) {
    const next = { ...constants };
    if (value == null || value === "") delete next[key];
    else next[key] = value;
    onChangeConstants(next);
  }

  function setFallback(key: string, value: unknown) {
    const next = { ...fallbacks };
    if (value == null || value === "") delete next[key];
    else next[key] = value;
    onChangeFallbacks(next);
  }

  const normalizedFilter = attrFilter.trim().toLowerCase();
  const visibleAttributes = attributes.filter((attr) => {
    const key = String(attr.attribute_id);
    if (normalizedFilter) {
      const hay = `${attr.name} ${attr.attribute_id}`.toLowerCase();
      if (!hay.includes(normalizedFilter)) return false;
    }
    if (onlyImportant && !normalizedFilter) {
      return attr.is_required
        || Object.hasOwn(constants, key)
        || Object.hasOwn(fallbacks, key)
        || (fieldRules[key] && (fieldRules[key].requirement !== "optional" || fieldRules[key].autofill !== "auto" || fieldRules[key].hide_constant));
    }
    return true;
  });

  const requiredCount = attributes.filter((attr) => attr.is_required).length;

  return <div className="ozon-binding">
    <div className="ozon-binding-summary">
      {hasBinding ? <>
        <p className="ozon-binding-current">
          <strong>{boundEntry ? boundEntry.path : `Категория ${ozonCategoryId} · тип ${ozonTypeId}`}</strong>
          {" "}<code>{ozonCategoryId} / {ozonTypeId}</code>
        </p>
        {boundEntry?.disabled && <p className="notice error" role="alert">
          Этот тип товара помечен как отключённый в дереве Ozon. Выберите актуальный тип товара.
        </p>}
      </> : <p className="settings-help">
        Привязка к Ozon не выбрана. Черновики можно создавать и редактировать; перед выгрузкой на Ozon выберите категорию и тип товара.
      </p>}
    </div>

    {admin && <div className="ozon-tree-search">
      <div className="inline-form">
        <Field label="Категория и тип товара Ozon">
          <input
            type="search"
            value={treeQuery}
            placeholder="Например: Печатная книга, Открытка, Пластинка виниловая"
            onChange={(event) => setTreeQuery(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter") {
                event.preventDefault();
                void searchTree(false);
              }
            }}
          />
        </Field>
        <button type="button" className="secondary" disabled={treeLoading} onClick={() => void searchTree(false)}>
          {treeLoading ? "Ищем…" : "Найти в Ozon"}
        </button>
        <button type="button" className="plain-button" disabled={treeLoading} onClick={() => void searchTree(true)}>
          Обновить справочник
        </button>
        {hasBinding && <button
          type="button"
          className="plain-button"
          onClick={() => {
            setBoundEntry(null);
            setCompatibility(null);
            onChangeBinding(null, null);
          }}
        >
          Снять привязку
        </button>}
      </div>
      {treeError && <div className="notice error" role="alert">
        {treeError}{" "}
        <button type="button" className="plain-button" onClick={() => void searchTree(false)}>Повторить</button>
      </div>}
      {treeResults && <div className="ozon-tree-results">
        {treeResults.length > 0 ? <ul className="ozon-picker-list">
          {treeResults.map((entry) => <li key={`${entry.description_category_id}:${entry.type_id}`}>
            <button type="button" className="ozon-picker-option" onClick={() => void selectEntry(entry)}>
              <span>
                <strong>{entry.type_name}</strong> · {entry.category_name}
                <small className="ozon-picker-path">{entry.path}</small>
              </span>
              <code>{entry.description_category_id}/{entry.type_id}</code>
            </button>
          </li>)}
        </ul> : <p className="settings-help">Категории и типы Ozon по запросу не найдены.</p>}
      </div>}
    </div>}

    {hasBinding && <div className="ozon-attrs-section">
      <div className="settings-actions" style={{ justifyContent: "space-between", alignItems: "center" }}>
        <p className="settings-help" style={{ margin: 0 }}>
          Характеристики выбранного типа: <strong>{attributes.length}</strong> (обязательных в Ozon: <strong>{requiredCount}</strong>).
          Требования выгрузки настраиваются отдельно от «Приёмки с телефона».
        </p>
        {admin && <div className="settings-actions">
          <button
            type="button"
            className="secondary"
            disabled={attrsLoading}
            onClick={() => void syncAttributes(ozonCategoryId!, ozonTypeId!, false)}
          >
            {attrsLoading ? "Загружаем…" : attributes.length > 0 ? "Обновить характеристики" : "Загрузить характеристики"}
          </button>
          {attributes.length > 0 && <button
            type="button"
            className="secondary"
            disabled={compatLoading}
            onClick={() => void runCompatibilityCheck(ozonCategoryId!, ozonTypeId!)}
          >
            {compatLoading ? "Проверяем…" : "Проверить совместимость"}
          </button>}
        </div>}
      </div>

      {attrsError && <div className="notice error" role="alert">
        {attrsError}{" "}
        {admin && <button
          type="button"
          className="plain-button"
          onClick={() => void syncAttributes(ozonCategoryId!, ozonTypeId!, false)}
        >
          Повторить
        </button>}
      </div>}

      {compatError && <p className="notice error" role="alert">{compatError}</p>}

      {compatibility && (compatibility.issues ?? []).length > 0 && <div className="notice error ozon-compat-box" role="alert">
        <strong>Обнаружены несовместимые настройки для выбранного типа Ozon:</strong>
        <ul>
          {(compatibility.issues ?? []).map((issue, idx) => <li key={`${issue.source}-${issue.attribute_id}-${idx}`}>
            {issue.message}
          </li>)}
        </ul>
        {admin && <button type="button" className="secondary" onClick={clearIncompatible}>
          Удалить несовместимые настройки
        </button>}
      </div>}

      {compatibility && compatibility.schema_loaded && (compatibility.issues ?? []).length === 0 && (
        <p className="notice success" role="status">Все настроенные значения совместимы с выбранным типом Ozon.</p>
      )}

      {attributes.length === 0 && !attrsLoading && !attrsError && <p className="settings-help">
        Локальная схема характеристик для пары {ozonCategoryId}/{ozonTypeId} ещё не загружена. Нажмите «Загрузить характеристики».
      </p>}

      {attributes.length > 0 && <>
        <div className="inline-form">
          <Field label="Фильтр характеристик">
            <input
              type="search"
              value={attrFilter}
              placeholder="Название или ID характеристики"
              onChange={(event) => setAttrFilter(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter") event.preventDefault();
              }}
            />
          </Field>
          <label className="settings-check">
            <input
              type="checkbox"
              checked={onlyImportant}
              onChange={(event) => setOnlyImportant(event.target.checked)}
            />
            Только обязательные и настроенные
          </label>
        </div>

        <div className="ozon-attr-list">
          {visibleAttributes.map((attr) => {
            const key = String(attr.attribute_id);
            const rule: Rule = fieldRules[key] ?? {
              requirement: "optional",
              autofill: "auto",
              hide_constant: false,
              required_at_intake: false,
            };
            const hasConst = Object.hasOwn(constants, key);
            const hasFallback = Object.hasOwn(fallbacks, key);
            const isBool = attr.dictionary_id === 0 && /^(boolean|bool)$/i.test(attr.attr_type);
            const isNum = attr.dictionary_id === 0 && /^(integer|int|decimal|number|float)$/i.test(attr.attr_type);
            const attrIssues = (compatibility?.issues ?? []).filter((i) => i.attribute_id === attr.attribute_id);

            return <div key={attr.attribute_id} className={`ozon-attr-row${attrIssues.length ? " has-issue" : ""}`}>
              <div className="ozon-attr-head">
                <div>
                  <strong>{attr.name}</strong> <code>{attr.attribute_id}</code>{" "}
                  <span className="ozon-attr-meta">{attrTypeLabel(attr)}</span>
                </div>
                <div className="ozon-attr-badges">
                  {attr.is_required && <span className="ozon-badge required">Обязательно в Ozon</span>}
                  {attr.is_aspect && <span className="ozon-badge aspect">Аспект</span>}
                </div>
              </div>

              {attrIssues.map((issue, idx) => <p key={idx} className="notice error" role="alert">{issue.message}</p>)}

              <div className="ozon-attr-controls">
                <Field label="Требование выгрузки">
                  <select
                    value={rule.requirement}
                    onChange={(event) => setRule(key, { requirement: event.target.value as Rule["requirement"] })}
                  >
                    <option value="optional">Необязательно</option>
                    <option value="shop_recommended">Рекомендуется</option>
                    <option value="shop_required">Обязательно в магазине</option>
                  </select>
                </Field>

                <Field label="Заполнение">
                  <select
                    value={rule.autofill}
                    onChange={(event) => setRule(key, { autofill: event.target.value as Rule["autofill"] })}
                  >
                    <option value="auto">Автоматически</option>
                    <option value="manual">Вручную</option>
                  </select>
                </Field>

                <div className="ozon-attr-value-control">
                  <span className="settings-field-label">Константа (фиксированное значение)</span>
                  {attr.dictionary_id > 0 ? <div className="ozon-dict-value">
                    <span>{hasConst ? formatConfiguredValue(constants[key]) : "Не задана"}</span>
                    {admin && <div className="settings-actions">
                      <button
                        type="button"
                        className="plain-button"
                        onClick={() => setPicker({ attributeId: attr.attribute_id, target: "constant" })}
                      >
                        Выбрать значение
                      </button>
                      {hasConst && <button
                        type="button"
                        className="plain-button"
                        onClick={() => setConstant(key, null)}
                      >
                        Сбросить
                      </button>}
                    </div>}
                  </div> : isBool ? <select
                    aria-label={`Константа — ${attr.name}`}
                    value={hasConst ? scalarInputValue(constants[key]).trim().toLowerCase() : ""}
                    onChange={(event) => setConstant(key, event.target.value || null)}
                  >
                    <option value="">Не задана</option>
                    <option value="true">Да</option>
                    <option value="false">Нет</option>
                  </select> : <input
                    aria-label={`Константа — ${attr.name}`}
                    type={isNum ? "number" : "text"}
                    step={/decimal|float|number/i.test(attr.attr_type) ? "any" : undefined}
                    value={hasConst ? scalarInputValue(constants[key]) : ""}
                    placeholder="Не задана"
                    onChange={(event) => setConstant(key, event.target.value || null)}
                  />}
                </div>

                {attr.is_required && <div className="ozon-attr-value-control">
                  <span className="settings-field-label">Заглушка (если пусто)</span>
                  {attr.dictionary_id > 0 ? <div className="ozon-dict-value">
                    <span>{hasFallback ? formatConfiguredValue(fallbacks[key]) : "Не задана"}</span>
                    {admin && <div className="settings-actions">
                      <button
                        type="button"
                        className="plain-button"
                        onClick={() => setPicker({ attributeId: attr.attribute_id, target: "fallback" })}
                      >
                        Выбрать заглушку
                      </button>
                      {hasFallback && <button
                        type="button"
                        className="plain-button"
                        onClick={() => setFallback(key, null)}
                      >
                        Сбросить
                      </button>}
                    </div>}
                  </div> : isBool ? <select
                    aria-label={`Заглушка — ${attr.name}`}
                    value={hasFallback ? scalarInputValue(fallbacks[key]).trim().toLowerCase() : ""}
                    onChange={(event) => setFallback(key, event.target.value || null)}
                  >
                    <option value="">Не задана</option>
                    <option value="true">Да</option>
                    <option value="false">Нет</option>
                  </select> : <input
                    aria-label={`Заглушка — ${attr.name}`}
                    type={isNum ? "number" : "text"}
                    step={/decimal|float|number/i.test(attr.attr_type) ? "any" : undefined}
                    value={hasFallback ? scalarInputValue(fallbacks[key]) : ""}
                    placeholder="Не задана"
                    onChange={(event) => setFallback(key, event.target.value || null)}
                  />}
                </div>}

                <label className="settings-check">
                  <input
                    type="checkbox"
                    checked={rule.hide_constant}
                    onChange={(event) => setRule(key, { hide_constant: event.target.checked })}
                  />
                  Скрыть константу
                </label>
              </div>

              {picker?.attributeId === attr.attribute_id && admin && <DictionaryValuePicker
                accountId={accountId}
                categoryId={ozonCategoryId!}
                typeId={ozonTypeId!}
                attribute={attr}
                title={picker.target === "constant" ? "Константа" : "Заглушка"}
                onPick={(option) => {
                  const payload = { dictionary_value_id: option.dictionary_value_id, value: option.value };
                  if (picker.target === "constant") setConstant(key, payload);
                  else setFallback(key, payload);
                  setPicker(null);
                }}
                onClose={() => setPicker(null)}
              />}
            </div>;
          })}
          {visibleAttributes.length === 0 && <p className="settings-help">
            Нет характеристик по текущему фильтру. Снимите «Только обязательные и настроенные», чтобы увидеть все {attributes.length}.
          </p>}
        </div>
      </>}
    </div>}
  </div>;
}
