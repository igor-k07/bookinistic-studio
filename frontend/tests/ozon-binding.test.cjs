const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");
const ts = require("typescript");

function loadTsModule(relativePath, overrides = {}) {
  const file = join(__dirname, relativePath);
  const source = ts.transpileModule(readFileSync(file, "utf8"), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  const mod = {
    exports: {},
    require(name) {
      if (Object.hasOwn(overrides, name)) return overrides[name];
      return require(name);
    },
  };
  runInNewContext(source, mod);
  return mod.exports;
}

function* elements(node) {
  if (Array.isArray(node)) {
    for (const child of node) yield* elements(child);
    return;
  }
  if (!node || typeof node !== "object" || !node.props) return;
  yield node;
  yield* elements(node.props.children);
}

function textContent(node) {
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(textContent).join("");
  if (node && typeof node === "object" && node.props) return textContent(node.props.children);
  return "";
}

test("collectUploadBlockers reports unbound category, missing base fields, and missing Ozon attributes", () => {
  const { collectUploadBlockers } = loadTsModule("../src/workspace/eligibility.ts");

  const unbound = collectUploadBlockers({
    hasOzonTarget: false,
    schemaLoaded: true,
    title: "",
    price: null,
    lengthMm: null,
    widthMm: 100,
    heightMm: 10,
    weightG: 50,
    review: undefined,
  });
  assert.ok(unbound.some((msg) => msg.includes("не привязана к Ozon")));
  assert.ok(unbound.includes("Название товара"));
  assert.ok(unbound.includes("Цена, ₽"));
  assert.ok(unbound.includes("Длина, мм"));
  assert.ok(!unbound.includes("Ширина, мм"));

  const missingAttrs = collectUploadBlockers({
    hasOzonTarget: true,
    schemaLoaded: true,
    title: "Открытка 1965",
    price: 354,
    lengthMm: 150,
    widthMm: 105,
    heightMm: 2,
    weightG: 15,
    review: {
      account_id: 1,
      ozon_category_id: 9990002,
      ozon_type_id: 8880001,
      status: "red",
      append_missing: false,
      fields: {
        55501: {
          name: "Материал открытки",
          required: true,
          values: [{ source: "", status: "red", reason: "missing", skipped: false }],
        },
        23536: {
          name: "Нужен код маркировки",
          required: true,
          values: [{ source: "", status: "red", reason: "invalid_constant", skipped: false }],
        },
      },
    },
  });
  assert.ok(missingAttrs.some((msg) => msg.includes("Материал открытки")));
  assert.ok(missingAttrs.some((msg) => msg.includes("Несовместимая константа профиля: «Нужен код маркировки»")));

  const ready = collectUploadBlockers({
    hasOzonTarget: true,
    schemaLoaded: true,
    title: "Открытка 1965",
    price: 354,
    lengthMm: 150,
    widthMm: 105,
    heightMm: 2,
    weightG: 15,
    review: {
      account_id: 1,
      ozon_category_id: 9990002,
      ozon_type_id: 8880001,
      status: "green",
      append_missing: false,
      fields: {
        55501: {
          name: "Материал открытки",
          required: true,
          values: [{ source: "Картон", status: "green", reason: "cache", dictionary_value_id: 1001, value: "Картон", skipped: false }],
        },
      },
    },
  });
  assert.equal(ready.length, 0);
});

test("Publication renders pre-upload checklist and disables upload button until blockers are cleared", () => {
  const react = require("react");
  const mockReact = {
    ...react,
    useEffect: () => {},
    useState: (initial) => [typeof initial === "function" ? initial() : initial, () => {}],
  };
  const { Publication } = loadTsModule("../src/workspace/Publication.tsx", {
    react: mockReact,
    "./review": { errorText: (e) => String(e), publicationInFlight: () => false, workspaceRequest: async () => ({}) },
    "./eligibility": { canCheckPhotos: () => false, sharpChange: () => false },
  });

  const item = {
    id: "item-1",
    publishing: false,
    review_confirmed: false,
    field_meta_json: {},
    listings: [{
      account_id: 1,
      ozon_status: "draft",
      ozon_product_id: null,
      offer_id: null,
      can_poll: false,
      restore_stage: "none",
      observed_price: null,
      price_quarantine: false,
    }],
  };
  const editor = {
    checking: false,
    saving: false,
    pending: null,
    value: () => null,
    update: () => {},
    run: async (fn) => fn(),
    reload: async () => item,
  };
  const account = { id: 1, name: "TS", price_warning_pct: 50 };

  const blocked = Publication({
    item,
    editor,
    account,
    disabled: false,
    unboundCategory: false,
    uploadBlockers: ["Цена, ₽", "Обязательная характеристика: «Материал открытки»"],
    onOpen: () => {},
    onBusy: () => {},
  });
  const blockedText = textContent(blocked);
  assert.ok(blockedText.includes("Перед отправкой нужно заполнить:"));
  assert.ok(blockedText.includes("Материал открытки"));
  const uploadBtn = [...elements(blocked)].find((el) => el.type === "button" && textContent(el) === "Выгрузить на Ozon");
  assert.equal(uploadBtn.props.disabled, true);
  const skuBtn = [...elements(blocked)].find((el) => el.type === "button" && textContent(el) === "Присвоить артикул");
  assert.equal(skuBtn.props.disabled, false);

  const ready = Publication({
    item,
    editor,
    account,
    disabled: false,
    unboundCategory: false,
    uploadBlockers: [],
    onOpen: () => {},
    onBusy: () => {},
  });
  assert.ok(!textContent(ready).includes("Перед отправкой нужно заполнить:"));
  const readyBtn = [...elements(ready)].find((el) => el.type === "button" && textContent(el) === "Выгрузить на Ozon");
  assert.equal(readyBtn.props.disabled, false);
});

test("OzonBinding hides search and sync controls for non-admin employees", () => {
  const react = require("react");
  const mockReact = {
    ...react,
    useEffect: () => {},
    useRef: (initial) => ({ current: initial }),
    useState: (initial) => [typeof initial === "function" ? initial() : initial, () => {}],
  };
  const { OzonBinding } = loadTsModule("../src/settings/OzonBinding.tsx", {
    react: mockReact,
    "./shared": {
      Field: ({ label, children }) => ({ type: "label", props: { children: [label, children] } }),
      request: async () => [],
      send: async () => ({}),
    },
  });

  const adminTree = OzonBinding({
    accountId: 1,
    ozonCategoryId: 46590429,
    ozonTypeId: 971888493,
    constants: {},
    fallbacks: {},
    fieldRules: {},
    admin: true,
    onChangeBinding: () => {},
    onChangeConstants: () => {},
    onChangeFallbacks: () => {},
    onChangeFieldRules: () => {},
  });
  const adminButtons = [...elements(adminTree)].filter((el) => el.type === "button").map(textContent);
  assert.ok(adminButtons.includes("Найти в Ozon"));
  assert.ok(adminButtons.includes("Загрузить характеристики"));

  const managerTree = OzonBinding({
    accountId: 1,
    ozonCategoryId: 46590429,
    ozonTypeId: 971888493,
    constants: {},
    fallbacks: {},
    fieldRules: {},
    admin: false,
    onChangeBinding: () => {},
    onChangeConstants: () => {},
    onChangeFallbacks: () => {},
    onChangeFieldRules: () => {},
  });
  const managerButtons = [...elements(managerTree)].filter((el) => el.type === "button").map(textContent);
  assert.equal(managerButtons.length, 0);
});

function createHookRuntime() {
  const react = require("react");
  const instances = new Map();
  let current = null;
  let idCounter = 0;

  function getInstance(key) {
    if (!instances.has(key)) {
      instances.set(key, { states: [], refs: [], effects: [], ids: [], stateIdx: 0, refIdx: 0, effectIdx: 0, idIdx: 0 });
    }
    return instances.get(key);
  }

  function depsChanged(prev, next) {
    if (!prev || !next) return true;
    if (prev.length !== next.length) return true;
    return prev.some((v, i) => !Object.is(v, next[i]));
  }

  const pendingEffects = [];

  const mockReact = {
    ...react,
    useState(initial) {
      const inst = current;
      const idx = inst.stateIdx++;
      if (inst.states.length <= idx) {
        inst.states.push(typeof initial === "function" ? initial() : initial);
      }
      const setState = (value) => {
        inst.states[idx] = typeof value === "function" ? value(inst.states[idx]) : value;
      };
      return [inst.states[idx], setState];
    },
    useRef(initial) {
      const inst = current;
      const idx = inst.refIdx++;
      if (inst.refs.length <= idx) {
        inst.refs.push({ current: initial });
      }
      return inst.refs[idx];
    },
    useId() {
      const inst = current;
      const idx = inst.idIdx++;
      if (inst.ids.length <= idx) {
        inst.ids.push(`id-${++idCounter}`);
      }
      return inst.ids[idx];
    },
    useEffect(fn, deps) {
      const inst = current;
      const idx = inst.effectIdx++;
      const prev = inst.effects[idx];
      if (!prev || depsChanged(prev.deps, deps)) {
        pendingEffects.push({ inst, idx, fn, deps });
      }
    },
  };

  function expand(node, path = "root") {
    if (node == null || typeof node === "boolean" || typeof node === "string" || typeof node === "number") return node;
    if (Array.isArray(node)) return node.map((child, i) => expand(child, `${path}[${i}]`));
    if (typeof node !== "object") return node;
    if (typeof node.type === "function") {
      const key = `${path}:${node.type.name || "anon"}:${node.key ?? ""}`;
      const prev = current;
      const inst = getInstance(key);
      inst.stateIdx = 0;
      inst.refIdx = 0;
      inst.effectIdx = 0;
      inst.idIdx = 0;
      current = inst;
      let rendered;
      try {
        rendered = node.type(node.props || {});
      } finally {
        current = prev;
      }
      return expand(rendered, key);
    }
    if (node.props && "children" in node.props) {
      return { ...node, props: { ...node.props, children: expand(node.props.children, `${path}/${String(node.type)}`) } };
    }
    return node;
  }

  function flushEffects() {
    while (pendingEffects.length) {
      const item = pendingEffects.shift();
      const prev = item.inst.effects[item.idx];
      if (prev && typeof prev.cleanup === "function") prev.cleanup();
      const cleanup = item.fn();
      item.inst.effects[item.idx] = { deps: item.deps, cleanup };
    }
  }

  function render(Component, props) {
    const tree = expand({ type: Component, props });
    flushEffects();
    return tree;
  }

  return { mockReact, render, flushEffects };
}

function loadTsModuleWithGlobals(relativePath, overrides = {}, extraGlobals = {}) {
  const file = join(__dirname, relativePath);
  const source = ts.transpileModule(readFileSync(file, "utf8"), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  const mod = {
    exports: {},
    require(name) {
      if (Object.hasOwn(overrides, name)) return overrides[name];
      return require(name);
    },
    AbortController,
    Error,
    URLSearchParams,
    window: { setTimeout: (fn) => { fn(); return 1; }, clearTimeout: () => {} },
    ...extraGlobals,
  };
  runInNewContext(source, mod);
  return mod.exports;
}

function flushMicrotasks(turns = 6) {
  return (async () => {
    for (let i = 0; i < turns; i++) await Promise.resolve();
  })();
}

function makeAttr(overrides = {}) {
  return {
    attribute_id: 22232,
    name: "ТН ВЭД",
    attr_type: "String",
    is_required: true,
    is_collection: false,
    max_value_count: 1,
    is_aspect: false,
    category_dependent: true,
    attribute_complex_id: 0,
    complex_is_collection: false,
    dictionary_id: 91580,
    ...overrides,
  };
}

test("OzonBinding search inputs prevent Enter from submitting CategoryForm", async () => {
  const rt = createHookRuntime();
  const attrs = [makeAttr({ attribute_id: 22232, name: "ТН ВЭД", dictionary_id: 91580 })];
  const { OzonBinding } = loadTsModuleWithGlobals("../src/settings/OzonBinding.tsx", {
    react: rt.mockReact,
    "./shared": {
      Field: ({ label, children }) => ({ type: "label", props: { children: [label, children] } }),
      request: async (path) => {
        if (path.startsWith("/attributes/")) return attrs;
        if (path.includes("/values")) return { attribute_id: 22232, dictionary_id: 91580, values: [], has_more: false, from_cache: true };
        return [];
      },
      send: async () => ({}),
    },
  });

  const props = {
    accountId: 1,
    ozonCategoryId: 17028994,
    ozonTypeId: 97163,
    constants: {},
    fallbacks: {},
    fieldRules: {},
    admin: true,
    onChangeBinding: () => {},
    onChangeConstants: () => {},
    onChangeFallbacks: () => {},
    onChangeFieldRules: () => {},
  };

  rt.render(OzonBinding, props);
  await flushMicrotasks();
  let tree = rt.render(OzonBinding, props);

  const filterInput = [...elements(tree)].find(
    (el) => el.type === "input" && el.props.placeholder === "Название или ID характеристики",
  );
  assert.ok(filterInput, "attribute filter input must be rendered");
  let filterPrevented = false;
  assert.equal(typeof filterInput.props.onKeyDown, "function", "attribute filter input must define onKeyDown");
  filterInput.props.onKeyDown({ key: "Enter", preventDefault: () => { filterPrevented = true; } });
  assert.equal(filterPrevented, true, "pressing Enter in attribute filter must call preventDefault");

  const pickBtn = [...elements(tree)].find((el) => el.type === "button" && textContent(el) === "Выбрать значение");
  assert.ok(pickBtn);
  pickBtn.props.onClick();
  tree = rt.render(OzonBinding, props);

  const pickerInput = [...elements(tree)].find(
    (el) => el.type === "input" && el.props.placeholder === "Введите от 2 символов для поиска…",
  );
  assert.ok(pickerInput, "dictionary picker search input must be rendered");
  let pickerPrevented = false;
  assert.equal(typeof pickerInput.props.onKeyDown, "function", "picker search input must define onKeyDown");
  pickerInput.props.onKeyDown({ key: "Enter", preventDefault: () => { pickerPrevented = true; } });
  assert.equal(pickerPrevented, true, "pressing Enter in DictionaryValuePicker search must call preventDefault");
});

test("OzonBinding sync avoids GET /attributes race, preserves fast sync errors, and refreshes FieldRules", async () => {
  const rt = createHookRuntime();
  const syncedAttrs = [
    makeAttr({ attribute_id: 8229, name: "Тип", dictionary_id: 91565 }),
    makeAttr({ attribute_id: 22232, name: "ТН ВЭД", dictionary_id: 91580 }),
  ];

  // Part A: fast POST /sync failure must not be wiped by useEffect on pair change.
  const sharedA = {
    Field: ({ label, children }) => ({ type: "label", props: { children: [label, children] } }),
    request: async (path, options) => {
      if (path.startsWith("/ozon/category-types")) {
        return [{ description_category_id: 17028994, category_name: "Канцелярия", type_id: 97163, type_name: "Открытка", path: "Канцелярия > Открытка", disabled: false }];
      }
      if (path.includes("/sync") && options?.method === "POST") {
        throw new Error("Справочник Ozon временно недоступен");
      }
      if (path.startsWith("/attributes/")) return [];
      return [];
    },
    send: async () => ({}),
  };
  const { OzonBinding: OzonBindingA } = loadTsModuleWithGlobals("../src/settings/OzonBinding.tsx", {
    react: rt.mockReact,
    "./shared": sharedA,
  });

  let boundCat = null;
  let boundType = null;
  const getPropsA = () => ({
    accountId: 1,
    ozonCategoryId: boundCat,
    ozonTypeId: boundType,
    constants: {},
    fallbacks: {},
    fieldRules: {},
    admin: true,
    onChangeBinding: (c, t) => { boundCat = c; boundType = t; },
    onChangeConstants: () => {},
    onChangeFallbacks: () => {},
    onChangeFieldRules: () => {},
  });

  let treeA = rt.render(OzonBindingA, getPropsA());
  const searchBtnA = [...elements(treeA)].find((el) => el.type === "button" && textContent(el) === "Найти в Ozon");
  searchBtnA.props.onClick();
  await flushMicrotasks();
  treeA = rt.render(OzonBindingA, getPropsA());
  const entryBtnA = [...elements(treeA)].find((el) => el.type === "button" && el.props.className === "ozon-picker-option");
  assert.ok(entryBtnA);
  entryBtnA.props.onClick();
  await flushMicrotasks();
  treeA = rt.render(OzonBindingA, getPropsA());
  await flushMicrotasks();
  treeA = rt.render(OzonBindingA, getPropsA());

  assert.ok(
    textContent(treeA).includes("Справочник Ozon временно недоступен"),
    `Expected fast sync error to stay visible after pair change, got: ${textContent(treeA)}`,
  );

  // Part B: selecting a new pair syncs OzonBinding AND refreshes FieldRules without reload,
  // and a slow initial GET /attributes returning [] cannot overwrite synced attributes.
  const rtB = createHookRuntime();
  let dbSynced = false;
  let resolveSlowGet = null;
  let getCalls = 0;

  const sharedB = {
    Check: () => null,
    Field: ({ label, children }) => ({ type: "label", props: { children: [label, children] } }),
    JsonField: () => null,
    Notice: () => null,
    Panel: ({ title, children }) => ({ type: "section", props: { title, children } }),
    formData: (d) => d,
    jsonValue: () => ({}),
    nullableNumber: () => null,
    numberValue: () => 1,
    textValue: () => "",
    useAction: () => ({ busy: false, notice: null, run: () => {} }),
    send: async () => ({}),
    request: async (path, options) => {
      if (path.startsWith("/ozon/category-types")) {
        return [{ description_category_id: 17028994, category_name: "Канцелярия", type_id: 97163, type_name: "Открытка", path: "Канцелярия > Открытка", disabled: false }];
      }
      if (path.includes("/sync") && options?.method === "POST") {
        dbSynced = true;
        return syncedAttrs;
      }
      if (path === "/attributes/17028994/97163") {
        getCalls += 1;
        if (!dbSynced) {
          return new Promise((resolve) => { resolveSlowGet = resolve; });
        }
        return syncedAttrs;
      }
      return [];
    },
  };

  const ozonBindingModB = loadTsModuleWithGlobals("../src/settings/OzonBinding.tsx", {
    react: rtB.mockReact,
    "./shared": sharedB,
  });
  const categoryFieldsModB = loadTsModuleWithGlobals("../src/settings/CategoryFields.tsx", {
    react: rtB.mockReact,
    "../intake/requirements": { intakeFields: () => [] },
    "./shared": sharedB,
  });
  const categoriesModB = loadTsModuleWithGlobals("../src/settings/Categories.tsx", {
    react: rtB.mockReact,
    "../intake/requirements": { intakeFields: () => [], intakeRuleKey: (k) => k },
    "./CategoryFields": categoryFieldsModB,
    "./OzonBinding": ozonBindingModB,
    "./shared": sharedB,
  });

  const formProps = { category: null, admin: true, accountId: 1, onSaved: () => {} };
  let treeB = rtB.render(categoriesModB.CategoryForm, formProps);
  const searchBtnB = [...elements(treeB)].find((el) => el.type === "button" && textContent(el) === "Найти в Ozon");
  searchBtnB.props.onClick();
  await flushMicrotasks();
  treeB = rtB.render(categoriesModB.CategoryForm, formProps);
  const entryBtnB = [...elements(treeB)].find((el) => el.type === "button" && el.props.className === "ozon-picker-option");
  assert.ok(entryBtnB);

  entryBtnB.props.onClick();
  // Commit the pair change while sync is running / finishing, triggering FieldRules initial GET /attributes.
  treeB = rtB.render(categoriesModB.CategoryForm, formProps);
  await flushMicrotasks();
  treeB = rtB.render(categoriesModB.CategoryForm, formProps);
  if (resolveSlowGet) resolveSlowGet([]);
  await flushMicrotasks();
  treeB = rtB.render(categoriesModB.CategoryForm, formProps);

  const summary = [...elements(treeB)].find((el) => el.type === "summary" && textContent(el).startsWith("Атрибуты Ozon ("));
  assert.ok(summary, "FieldRules attributes summary must be rendered");
  assert.equal(textContent(summary), "Атрибуты Ozon (2)", "FieldRules must refresh attributes after OzonBinding sync");
  assert.ok(
    textContent(treeB).includes("Характеристики выбранного типа: 2"),
    "OzonBinding must keep synced attributes without being overwritten by slow GET /attributes",
  );
  assert.ok(getCalls >= 1);
});

test("DictionaryValuePicker Refresh button sends refresh=true", async () => {
  const rt = createHookRuntime();
  const requestedUrls = [];
  const attrs = [makeAttr({ attribute_id: 22232, name: "ТН ВЭД", dictionary_id: 91580 })];

  const { OzonBinding } = loadTsModuleWithGlobals("../src/settings/OzonBinding.tsx", {
    react: rt.mockReact,
    "./shared": {
      Field: ({ label, children }) => ({ type: "label", props: { children: [label, children] } }),
      request: async (path) => {
        requestedUrls.push(path);
        if (path.startsWith("/attributes/")) return attrs;
        if (path.includes("/values")) {
          return {
            attribute_id: 22232,
            dictionary_id: 91580,
            values: [{ dictionary_value_id: 500001, value: "4909000000 - Открытки", has_picture: false }],
            has_more: false,
            from_cache: !path.includes("refresh=true"),
          };
        }
        return [];
      },
      send: async () => ({}),
    },
  });

  const props = {
    accountId: 1,
    ozonCategoryId: 17028994,
    ozonTypeId: 97163,
    constants: {},
    fallbacks: {},
    fieldRules: {},
    admin: true,
    onChangeBinding: () => {},
    onChangeConstants: () => {},
    onChangeFallbacks: () => {},
    onChangeFieldRules: () => {},
  };

  rt.render(OzonBinding, props);
  await flushMicrotasks();
  let tree = rt.render(OzonBinding, props);

  const pickBtn = [...elements(tree)].find((el) => el.type === "button" && textContent(el) === "Выбрать значение");
  pickBtn.props.onClick();
  tree = rt.render(OzonBinding, props);
  await flushMicrotasks();
  tree = rt.render(OzonBinding, props);

  const valueRequestsBefore = requestedUrls.filter((u) => u.includes("/values"));
  assert.equal(valueRequestsBefore.length, 1);
  assert.ok(!valueRequestsBefore[0].includes("refresh=true"), "initial picker load must use cache");

  const refreshBtn = [...elements(tree)].find((el) => el.type === "button" && textContent(el) === "Обновить");
  assert.ok(refreshBtn, "Refresh button must be rendered in DictionaryValuePicker");
  refreshBtn.props.onClick();
  tree = rt.render(OzonBinding, props);
  await flushMicrotasks();

  const valueRequestsAfter = requestedUrls.filter((u) => u.includes("/values"));
  assert.equal(valueRequestsAfter.length, 2);
  assert.ok(
    valueRequestsAfter[1].includes("refresh=true"),
    `Expected refresh=true on Refresh click, got: ${valueRequestsAfter[1]}`,
  );

  // Typing a new query after Refresh must not keep refresh=true.
  const pickerInput = [...elements(tree)].find(
    (el) => el.type === "input" && el.props.placeholder === "Введите от 2 символов для поиска…",
  );
  pickerInput.props.onChange({ target: { value: "4909" } });
  rt.render(OzonBinding, props);
  await flushMicrotasks();
  const valueRequestsQuery = requestedUrls.filter((u) => u.includes("/values"));
  assert.equal(valueRequestsQuery.length, 3);
  assert.ok(valueRequestsQuery[2].includes("q=4909"));
  assert.ok(!valueRequestsQuery[2].includes("refresh=true"), "subsequent typing must not carry refresh=true");
});

test("OzonBinding reads object boolean values and handles extra_attributes_json.<ID> keys in selectEntry and clearIncompatible", async () => {
  const rt = createHookRuntime();
  const boolAttr = makeAttr({
    attribute_id: 23536,
    name: "Нужен код маркировки",
    attr_type: "Boolean",
    dictionary_id: 0,
    is_required: true,
  });

  let compatCalls = 0;
  const { OzonBinding } = loadTsModuleWithGlobals("../src/settings/OzonBinding.tsx", {
    react: rt.mockReact,
    "./shared": {
      Field: ({ label, children }) => ({ type: "label", props: { children: [label, children] } }),
      request: async (path, options) => {
        if (path.startsWith("/ozon/category-types")) {
          return [{ description_category_id: 17028994, category_name: "Канцелярия", type_id: 97163, type_name: "Открытка", path: "Канцелярия > Открытка", disabled: false }];
        }
        if (path.includes("/sync") && options?.method === "POST") return [boolAttr];
        if (path.startsWith("/attributes/")) return [boolAttr];
        return [];
      },
      send: async (path) => {
        if (path.startsWith("/ozon/check-compatibility")) {
          compatCalls += 1;
          return {
            ozon_category_id: 17028994,
            ozon_type_id: 97163,
            schema_loaded: true,
            required_attribute_ids: [23536],
            issues: [
              { attribute_id: 5012, attribute_name: null, source: "field_rule", code: "missing_attribute", message: "5012 missing" },
              { attribute_id: 5013, attribute_name: null, source: "field_rule", code: "missing_attribute", message: "5013 missing" },
              { attribute_id: 5014, attribute_name: null, source: "field_rule", code: "missing_attribute", message: "5014 missing" },
            ],
          };
        }
        return {};
      },
    },
  });

  let constants = { 23536: { value: "false" } };
  let fallbacks = { 23536: { value: "true" } };
  let fieldRules = {
    "extra_attributes_json.5012": { requirement: "shop_required", autofill: "auto", hide_constant: false, required_at_intake: false },
    "extra_attributes_json.5013": { requirement: "shop_required", autofill: "auto", hide_constant: false, required_at_intake: true },
    5014: { requirement: "shop_required", autofill: "auto", hide_constant: false, required_at_intake: false },
  };
  let catId = 200001485;
  let typeId = 971445087;

  const getProps = (override = {}) => ({
    accountId: 1,
    ozonCategoryId: catId,
    ozonTypeId: typeId,
    constants,
    fallbacks,
    fieldRules,
    admin: true,
    onChangeBinding: (c, t) => { catId = c; typeId = t; },
    onChangeConstants: (next) => { constants = next; },
    onChangeFallbacks: (next) => { fallbacks = next; },
    onChangeFieldRules: (next) => { fieldRules = next; },
    ...override,
  });

  // 1) Verify boolean object values { value: "false" } / { value: "true" } render properly.
  rt.render(OzonBinding, getProps());
  await flushMicrotasks();
  let tree = rt.render(OzonBinding, getProps());
  const constSelect = [...elements(tree)].find(
    (el) => el.type === "select" && el.props["aria-label"] === "Константа — Нужен код маркировки",
  );
  const fallbackSelect = [...elements(tree)].find(
    (el) => el.type === "select" && el.props["aria-label"] === "Заглушка — Нужен код маркировки",
  );
  assert.ok(constSelect && fallbackSelect);
  assert.equal(constSelect.props.value, "false", "object boolean constant { value: 'false' } must select 'false'");
  assert.equal(fallbackSelect.props.value, "true", "object boolean fallback { value: 'true' } must select 'true'");

  // 2) Verify selectEntry triggers compatibility check when ONLY extra_attributes_json.<ID> rules exist.
  constants = {};
  fallbacks = {};
  fieldRules = {
    "extra_attributes_json.5012": { requirement: "shop_required", autofill: "auto", hide_constant: false, required_at_intake: false },
    "extra_attributes_json.5013": { requirement: "shop_required", autofill: "auto", hide_constant: false, required_at_intake: true },
  };
  tree = rt.render(OzonBinding, getProps());
  const searchBtn = [...elements(tree)].find((el) => el.type === "button" && textContent(el) === "Найти в Ozon");
  searchBtn.props.onClick();
  await flushMicrotasks();
  tree = rt.render(OzonBinding, getProps());
  const entryBtn = [...elements(tree)].find((el) => el.type === "button" && el.props.className === "ozon-picker-option");
  assert.ok(entryBtn);
  entryBtn.props.onClick();
  await flushMicrotasks();
  assert.equal(compatCalls, 1, "selectEntry must run compatibility check for extra_attributes_json.<ID> rules");

  // 3) Verify clearIncompatible cleans both plain "5014" and prefixed "extra_attributes_json.5012/5013".
  fieldRules = {
    "extra_attributes_json.5012": { requirement: "shop_required", autofill: "auto", hide_constant: false, required_at_intake: false },
    "extra_attributes_json.5013": { requirement: "shop_required", autofill: "auto", hide_constant: false, required_at_intake: true },
    5014: { requirement: "shop_required", autofill: "auto", hide_constant: false, required_at_intake: false },
  };
  tree = rt.render(OzonBinding, getProps());
  const clearBtn = [...elements(tree)].find(
    (el) => el.type === "button" && textContent(el) === "Удалить несовместимые настройки",
  );
  assert.ok(clearBtn, "clearIncompatible button must be rendered");
  clearBtn.props.onClick();

  assert.equal(Object.hasOwn(fieldRules, "extra_attributes_json.5012"), false, "extra_attributes_json.5012 must be removed");
  assert.equal(Object.hasOwn(fieldRules, "5014"), false, "plain 5014 must be removed");
  assert.deepEqual({ ...fieldRules["extra_attributes_json.5013"] }, {
    requirement: "optional",
    autofill: "auto",
    hide_constant: false,
    required_at_intake: true,
  }, "extra_attributes_json.5013 with required_at_intake must keep intake flag and reset upload requirement");
});

test("ReviewCard ignores stale review after Ozon type change and useReview auto-rechecks new pair", async () => {
  // Part A: ReviewCard ignores pair A review when category profile switched to pair B.
  const rt = createHookRuntime();
  const requestedPaths = [];
  let publicationProps = null;
  let capturedResolveTarget = null;

  const staleReview = {
    account_id: 1,
    ozon_category_id: 17028994,
    ozon_type_id: 97163,
    status: "green",
    append_missing: false,
    fields: {
      55501: {
        name: "Материал открытки",
        required: true,
        values: [{ source: "Картон", status: "green", reason: "cache", dictionary_value_id: 1001, value: "Картон", skipped: false }],
      },
    },
  };
  const item = {
    id: "item-stale-1",
    version: 3,
    category_code: "PC",
    workflow_status: "review",
    title: "Открытка 1965",
    base_title: "Открытка 1965",
    price: 354,
    length_mm: 150,
    width_mm: 105,
    height_mm: 2,
    weight_g: 15,
    publishing: false,
    review_confirmed: false,
    manual_locks_json: [],
    extra_attributes_json: {},
    book_details: null,
    photos: [],
    field_meta_json: { dictionaries: staleReview },
    listings: [{
      account_id: 1,
      ozon_status: "draft",
      ozon_product_id: null,
      offer_id: null,
      can_poll: false,
      restore_stage: "none",
    }],
  };
  const categories = [{
    category_code: "PC",
    display_name: "Открытки",
    is_active: true,
    ozon_category_id: 200001485,
    ozon_type_id: 971445087,
    epoch_rules_json: null,
    subtype_profiles_json: {},
    field_rules_json: {},
    defect_chips_json: [],
    title_rules_json: null,
    price_presets_json: [],
  }];
  const account = { id: 1, name: "TS", code: "TS", profile_overrides_json: {} };

  const eligibilityMod = loadTsModule("../src/workspace/eligibility.ts");
  const { ReviewCard } = loadTsModuleWithGlobals("../src/workspace/ReviewCard.tsx", {
    react: rt.mockReact,
    "../settings/shared": {
      Field: ({ label, children }) => ({ type: "label", props: { children: [label, children] } }),
      request: async (path) => {
        requestedPaths.push(path);
        return [makeAttr({ attribute_id: 23536, name: "Нужен код маркировки", dictionary_id: 0 })];
      },
    },
    "./Publication": {
      Publication: (props) => {
        publicationProps = props;
        return null;
      },
    },
    "./DictionaryField": { DictionaryField: () => null },
    "./presentation": { coverPhoto: () => null, photoUrl: () => null, statuses: { review: "На проверке" } },
    "./eligibility": eligibilityMod,
    "./titleDefect": { applyDefectMarker: (t) => t, defectMarkerLabel: () => "", hasDefectMarker: () => false },
    "./review": {
      asNames: () => [],
      errorText: (e) => String(e),
      publicationInFlight: () => false,
      WorkspaceError: Error,
      workspaceRequest: async () => ({ items: [] }),
      useReview: (_id, _accountId, _employeeId, _reviewRef, _canResolve, resolveTarget) => {
        capturedResolveTarget = resolveTarget;
        return {
          item,
          loading: false,
          saving: false,
          checking: false,
          pending: null,
          loadError: "",
          saveError: "",
          storageError: false,
          conflict: false,
          checkError: "",
          value: (name) => {
            if (name.startsWith("extra_attributes_json.")) return item.extra_attributes_json?.[name.slice(22)];
            return item[name] ?? null;
          },
          update: () => {},
          run: async (fn) => fn(),
          load: () => {},
          retry: () => {},
          verify: async () => {},
          select: () => {},
          refreshAfterJob: async () => {},
          latest: () => item,
        };
      },
    },
  });

  rt.render(ReviewCard, {
    id: item.id,
    account,
    accounts: [account],
    categories,
    employeeId: 1,
    reviewRef: { current: null },
    onBack: () => {},
    onOpen: () => {},
    onMoved: () => {},
    onClone: () => null,
    onTrash: () => {},
  });
  await flushMicrotasks();

  assert.ok(
    requestedPaths.includes("/attributes/200001485/971445087"),
    `ReviewCard must load attributes for new pair B, got: ${JSON.stringify(requestedPaths)}`,
  );
  assert.ok(
    !requestedPaths.includes("/attributes/17028994/97163"),
    `ReviewCard must not load attributes for stale pair A, got: ${JSON.stringify(requestedPaths)}`,
  );
  assert.ok(
    publicationProps?.uploadBlockers?.includes("Проверка справочников Ozon ещё не выполнена"),
    `Stale review for pair A must block upload until rechecked, got blockers: ${JSON.stringify(publicationProps?.uploadBlockers)}`,
  );
  assert.equal(typeof capturedResolveTarget, "function", "ReviewCard must pass resolveTarget to useReview");
  assert.deepEqual({ ...capturedResolveTarget(item) }, { ozon_category_id: 200001485, ozon_type_id: 971445087 });

  // Part B: useReview automatically runs POST /dictionaries/<id>/resolve on load when saved pair != target pair.
  const calls = [];
  const rtHook = createHookRuntime();
  const { useReview } = loadTsModuleWithGlobals(
    "../src/workspace/review.ts",
    {
      react: {
        ...rtHook.mockReact,
        useImperativeHandle: () => {},
      },
      "../intake/draftStorage": { editorId: "tab-1" },
    },
    {
      AbortSignal,
      TypeError,
      localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
      window: {
        setTimeout: (fn) => { fn(); return 1; },
        clearTimeout: () => {},
        addEventListener: () => {},
        removeEventListener: () => {},
      },
      fetch: async (url, init) => {
        calls.push(`${init.method} ${url}`);
        if (url.includes("/dictionaries/") && url.includes("/resolve")) {
          return {
            status: 200,
            ok: true,
            json: async () => ({
              dictionaries: {
                account_id: 1,
                ozon_category_id: 200001485,
                ozon_type_id: 971445087,
                status: "green",
                append_missing: false,
                fields: {},
              },
            }),
          };
        }
        return { status: 200, ok: true, json: async () => item };
      },
    },
  );

  function HookHost() {
    useReview(
      item.id,
      1,
      1,
      undefined,
      () => true,
      () => ({ ozon_category_id: 200001485, ozon_type_id: 971445087 }),
    );
    return null;
  }
  rtHook.render(HookHost, {});
  await flushMicrotasks(12);

  assert.ok(
    calls.some((call) => call.startsWith("POST /api/dictionaries/item-stale-1/resolve?account_id=1")),
    `useReview must automatically recheck dictionaries when saved pair differs from target, got calls: ${JSON.stringify(calls)}`,
  );
});

test("ReviewCard links attribute 4191 to standard Annotation section and useReview rechecks on annotation/pages edits", async () => {
  // Part A: attribute 4191 must not appear as duplicate extra_attributes_json.4191 input in Ozon attributes.
  const rt = createHookRuntime();
  const updatedPayloads = [];
  const item = {
    id: "item-ann-1",
    version: 1,
    category_code: "PC",
    workflow_status: "draft",
    title: "Открытка 1965",
    base_title: "Открытка 1965",
    price: 354,
    length_mm: 150,
    width_mm: 105,
    height_mm: 2,
    weight_g: 15,
    annotation_plot: null,
    annotation_final: null,
    publishing: false,
    review_confirmed: false,
    manual_locks_json: [],
    extra_attributes_json: {},
    book_details: null,
    photos: [],
    field_meta_json: {
      dictionaries: {
        account_id: 1,
        ozon_category_id: 200001485,
        ozon_type_id: 971445087,
        status: "red",
        append_missing: false,
        fields: {
          4191: {
            name: "Аннотация",
            required: true,
            values: [{ source: "", status: "red", reason: "missing", skipped: false }],
          },
        },
      },
    },
    listings: [{
      account_id: 1,
      ozon_status: "draft",
      ozon_product_id: null,
      offer_id: null,
      can_poll: false,
      restore_stage: "none",
    }],
  };
  const categories = [{
    category_code: "PC",
    display_name: "Открытки",
    is_active: true,
    ozon_category_id: 200001485,
    ozon_type_id: 971445087,
    epoch_rules_json: null,
    subtype_profiles_json: {},
    field_rules_json: { 4191: { requirement: "shop_required" } },
    defect_chips_json: [],
    title_rules_json: null,
    price_presets_json: [],
  }];
  const account = { id: 1, name: "TS", code: "TS", profile_overrides_json: {} };
  const attrs = [
    makeAttr({ attribute_id: 4191, name: "Аннотация", attr_type: "String", dictionary_id: 0, is_required: false }),
    makeAttr({ attribute_id: 55501, name: "Материал", attr_type: "String", dictionary_id: 0, is_required: false }),
  ];

  const eligibilityMod = loadTsModule("../src/workspace/eligibility.ts");
  const { ReviewCard } = loadTsModuleWithGlobals("../src/workspace/ReviewCard.tsx", {
    react: rt.mockReact,
    "../settings/shared": {
      Field: ({ label, children }) => ({ type: "label", props: { "data-label": label, children: [label, children] } }),
      request: async () => attrs,
    },
    "./Publication": { Publication: () => null },
    "./DictionaryField": {
      DictionaryField: ({ attributeId, field }) => ({
        type: "div",
        props: { "data-dict-attr": attributeId, children: field?.values?.[0]?.reason ?? "" },
      }),
    },
    "./presentation": { coverPhoto: () => null, photoUrl: () => null, statuses: { draft: "Черновик" } },
    "./eligibility": eligibilityMod,
    "./titleDefect": { applyDefectMarker: (t) => t, defectMarkerLabel: () => "", hasDefectMarker: () => false },
    "./review": {
      asNames: () => [],
      errorText: (e) => String(e),
      publicationInFlight: () => false,
      WorkspaceError: Error,
      workspaceRequest: async () => ({ items: [] }),
      useReview: () => ({
        item,
        loading: false,
        saving: false,
        checking: false,
        pending: null,
        loadError: "",
        saveError: "",
        storageError: false,
        conflict: false,
        checkError: "",
        value: (name) => {
          if (name.startsWith("extra_attributes_json.")) return item.extra_attributes_json?.[name.slice(22)];
          return item[name] ?? null;
        },
        update: (fields) => { updatedPayloads.push(fields); },
        run: async (fn) => fn(),
        load: () => {},
        retry: () => {},
        verify: async () => {},
        select: () => {},
        refreshAfterJob: async () => {},
        latest: () => item,
      }),
    },
  });

  const props = {
    id: item.id,
    account,
    accounts: [account],
    categories,
    employeeId: 1,
    reviewRef: { current: null },
    onBack: () => {},
    onOpen: () => {},
    onMoved: () => {},
    onClone: () => null,
    onTrash: () => {},
  };
  rt.render(ReviewCard, props);
  await flushMicrotasks();
  const tree = rt.render(ReviewCard, props);

  const labels = [...elements(tree)]
    .filter((el) => el.type === "label" && el.props["data-label"])
    .map((el) => el.props["data-label"]);
  assert.ok(
    !labels.some((lbl) => lbl === "Аннотация · обязательно" || lbl === "Аннотация"),
    `Attribute 4191 must not be rendered as a duplicate input in Ozon attributes, got labels: ${JSON.stringify(labels)}`,
  );
  const dictNodes4191 = [...elements(tree)].filter((el) => el.props?.["data-dict-attr"] === 4191);
  assert.equal(dictNodes4191.length, 1, "Attribute 4191 status must be linked once in the standard Annotation section");

  // Part B: useReview triggers dictionary resolve when annotation_plot, annotation_final, or pages is edited.
  for (const fieldName of ["annotation_plot", "annotation_final", "pages"]) {
    const calls = [];
    const rtHook = createHookRuntime();
    let currentItem = {
      id: "item-ann-2",
      version: 1,
      category_code: "PC",
      publishing: false,
      listings: [{ account_id: 1, ozon_status: "draft", can_poll: false }],
      field_meta_json: {
        dictionaries: {
          account_id: 1,
          ozon_category_id: 200001485,
          ozon_type_id: 971445087,
          status: "red",
          append_missing: false,
          fields: {},
        },
      },
    };
    const { useReview } = loadTsModuleWithGlobals(
      "../src/workspace/review.ts",
      {
        react: { ...rtHook.mockReact, useImperativeHandle: () => {} },
        "../intake/draftStorage": { editorId: "tab-2" },
      },
      {
        AbortSignal,
        TypeError,
        localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
        window: {
          setTimeout: (fn) => { fn(); return 1; },
          clearTimeout: () => {},
          addEventListener: () => {},
          removeEventListener: () => {},
        },
        fetch: async (url, init) => {
          calls.push(`${init.method} ${url}`);
          if (init.method === "PATCH") {
            currentItem = { ...currentItem, version: currentItem.version + 1 };
            return { status: 200, ok: true, json: async () => currentItem };
          }
          if (url.includes("/dictionaries/") && url.includes("/resolve")) {
            return { status: 200, ok: true, json: async () => ({ dictionaries: currentItem.field_meta_json.dictionaries }) };
          }
          return { status: 200, ok: true, json: async () => currentItem };
        },
      },
    );

    let api = null;
    function HookHost() {
      api = useReview(
        currentItem.id,
        1,
        1,
        undefined,
        () => true,
        () => ({ ozon_category_id: 200001485, ozon_type_id: 971445087 }),
      );
      return null;
    }
    rtHook.render(HookHost, {});
    await flushMicrotasks(12);
    calls.length = 0;

    api.update({ [fieldName]: fieldName === "pages" ? 120 : "Сюжет открытки" });
    await new Promise((resolve) => setImmediate(resolve));
    await flushMicrotasks(20);

    assert.ok(
      calls.some((call) => call.startsWith("POST /api/dictionaries/item-ann-2/resolve?account_id=1")),
      `Editing ${fieldName} must trigger dictionary resolve, got calls: ${JSON.stringify(calls)}`,
    );
  }
});

test("Publication renders unbound-category notice without duplication", () => {
  const react = require("react");
  const mockReact = {
    ...react,
    useEffect: () => {},
    useState: (initial) => [typeof initial === "function" ? initial() : initial, () => {}],
  };
  const eligibilityMod = loadTsModule("../src/workspace/eligibility.ts");
  const { Publication } = loadTsModule("../src/workspace/Publication.tsx", {
    react: mockReact,
    "./review": { errorText: (e) => String(e), publicationInFlight: () => false, workspaceRequest: async () => ({}) },
    "./eligibility": eligibilityMod,
  });

  const item = {
    id: "item-unbound",
    publishing: false,
    review_confirmed: false,
    field_meta_json: {},
    listings: [{
      account_id: 1,
      ozon_status: "draft",
      ozon_product_id: null,
      offer_id: null,
      can_poll: false,
      restore_stage: "none",
      observed_price: null,
      price_quarantine: false,
    }],
  };
  const editor = {
    checking: false,
    saving: false,
    pending: null,
    value: () => null,
    update: () => {},
    run: async (fn) => fn(),
    reload: async () => item,
  };
  const account = { id: 1, name: "TS", price_warning_pct: 50 };

  const blockersWithPrice = eligibilityMod.collectUploadBlockers({
    hasOzonTarget: false,
    schemaLoaded: true,
    title: "Открытка",
    price: null,
    lengthMm: 150,
    widthMm: 105,
    heightMm: 2,
    weightG: 15,
    review: undefined,
  });
  const treeWithPrice = Publication({
    item,
    editor,
    account,
    disabled: false,
    unboundCategory: true,
    uploadBlockers: blockersWithPrice,
    onOpen: () => {},
    onBusy: () => {},
  });
  const textWithPrice = textContent(treeWithPrice);
  const matchesWithPrice = textWithPrice.match(/не привязана к Ozon/g) ?? [];
  assert.equal(matchesWithPrice.length, 1, `Unbound notice must appear once, got: ${textWithPrice}`);
  assert.ok(textWithPrice.includes("Цена, ₽"), "Other missing fields must still be listed");

  const blockersOnlyUnbound = eligibilityMod.collectUploadBlockers({
    hasOzonTarget: false,
    schemaLoaded: true,
    title: "Открытка",
    price: 354,
    lengthMm: 150,
    widthMm: 105,
    heightMm: 2,
    weightG: 15,
    review: undefined,
  });
  const treeOnlyUnbound = Publication({
    item,
    editor,
    account,
    disabled: false,
    unboundCategory: true,
    uploadBlockers: blockersOnlyUnbound,
    onOpen: () => {},
    onBusy: () => {},
  });
  const textOnlyUnbound = textContent(treeOnlyUnbound);
  const matchesOnlyUnbound = textOnlyUnbound.match(/не привязана к Ozon/g) ?? [];
  assert.equal(matchesOnlyUnbound.length, 1, `Unbound notice must appear once when no other blockers exist, got: ${textOnlyUnbound}`);
  assert.ok(!textOnlyUnbound.includes("Перед отправкой нужно заполнить:"), "Empty blockers checklist must not render");
});
