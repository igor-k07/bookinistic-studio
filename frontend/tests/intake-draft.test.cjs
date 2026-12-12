const assert = require("node:assert/strict");
const { webcrypto } = require("node:crypto");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");
const jsxRuntime = require("react/jsx-runtime");
const ts = require("typescript");

function compile(name, extension = "ts") {
  const file = join(__dirname, "..", "src", "intake", `${name}.${extension}`);
  return ts.transpileModule(readFileSync(file, "utf8"), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
}

const storageSource = compile("draftStorage");
const draftSource = compile("draft");
const intakeSource = compile("NewItem", "tsx");
const printStorage = { exports: {}, crypto: webcrypto };
runInNewContext(storageSource, printStorage);
const requirements = { exports: {}, require: () => printStorage.exports };
runInNewContext(compile("requirements"), requirements);
const { intakeRuleKey, missingIntakeFields } = requirements.exports;
const { coverField, paperField } = printStorage.exports;
const prefix = "bookinistic.intake.1.1";
const editorKey = "bookinistic.intake.editor";
const item = { id: "card", version: 2, listings: [{ account_id: 1 }], category_code: "MG", price: 314 };
const response = (status, data) => ({ status, json: async () => data });
const drain = () => new Promise((resolve) => setImmediate(resolve));

function storage(initial) {
  return Object.assign(Object.create(null), {
    getItem: (key) => Object.hasOwn(initial, key) ? initial[key] : null,
    setItem: (key, value) => { initial[key] = value; },
    removeItem: (key) => { delete initial[key]; },
  });
}

// Each render uses the same component slots; asynchronous effects are flushed explicitly.
function editor(local, session, navigation, server) {
  const rootSlots = [];
  let slots = rootSlots;
  const effects = [];
  let cursor = 0;
  const react = {
    useState(initial) {
      const index = cursor++;
      const componentSlots = slots;
      if (!(index in componentSlots)) componentSlots[index] = typeof initial === "function" ? initial() : initial;
      return [componentSlots[index], (value) => {
        componentSlots[index] = typeof value === "function" ? value(componentSlots[index]) : value;
      }];
    },
    useRef(initial) {
      const index = cursor++;
      return slots[index] ??= { current: initial };
    },
    useMemo(factory) { return factory(); },
    useEffect(effect, dependencies) {
      const index = cursor++;
      const componentSlots = slots;
      const previous = componentSlots[index];
      if (!previous || !dependencies || dependencies.some((value, i) => value !== previous.dependencies?.[i])) {
        effects.push(() => {
          previous?.cleanup?.();
          componentSlots[index] = { dependencies, cleanup: effect() };
        });
      }
    },
  };
  const environment = {
    AbortSignal, TypeError, crypto: webcrypto,
    localStorage: storage(local), sessionStorage: storage(session),
    performance: { getEntriesByType: () => [{ type: navigation }] },
    window: { addEventListener() {}, removeEventListener() {}, scrollTo() {} },
    fetch: (path, request) => server(path, request.method, request.body ? JSON.parse(request.body) : {}),
  };
  const store = { exports: {}, ...environment };
  runInNewContext(storageSource, store);
  const context = { exports: {}, ...environment, require: (name) => name === "react" ? react : store.exports };
  runInNewContext(draftSource, context);
  const modules = {
    react,
    "react/jsx-runtime": jsxRuntime,
    "./draft": context.exports,
    "./draftStorage": store.exports,
    "./requirements": requirements.exports,
    "./printDictionary": { usePrintDictionary: () => ({}) },
    "./Photos": { Photos: () => null },
  };
  const intake = { exports: {}, ...environment, require: (name) => modules[name] };
  runInNewContext(intakeSource, intake);
  let mounted = new Map();

  function renderIntake(props) {
    const components = new Map();
    const elements = [];
    function visit(node, path) {
      if (Array.isArray(node)) {
        node.forEach((child, index) => visit(child, `${path}/${index}`));
      } else if (node?.type) {
        const key = `${path}/${node.key ?? ""}`;
        if (typeof node.type === "function") {
          const previous = mounted.get(key);
          slots = previous?.type === node.type ? previous.slots : [];
          components.set(key, { type: node.type, slots });
          cursor = 0;
          visit(node.type(node.props), `${key}/render`);
        } else {
          elements.push(node);
          visit(node.props.children, key);
        }
      }
    }
    visit(jsxRuntime.jsx(intake.exports.NewItem, props), "");
    mounted = components;
    effects.splice(0).forEach((effect) => effect());
    return elements;
  }

  return {
    renderIntake,
    render(active = true) {
      slots = rootSlots;
      cursor = 0;
      const value = context.exports.useDraft(1, 1, active);
      effects.splice(0).forEach((effect) => effect());
      return value;
    },
  };
}

test("a second tab cannot overwrite the first tab's offline changes", async () => {
  const local = { [prefix]: JSON.stringify({ id: item.id, version: 1, pending: {} }) };
  const legacySession = {};
  const first = editor(local, legacySession, "navigate", async (_, method) => {
    if (method === "GET") return response(200, item);
    throw new TypeError("offline");
  });
  first.render();
  await drain();
  first.render().edit({ price: 444 });
  await drain();

  const secondSession = { ...legacySession };
  const second = editor(local, secondSession, "navigate", async (_, method, body) =>
    response(method === "POST" ? 201 : 200, { ...item, id: "second", ...body.dirty_fields }));
  second.render().edit({ weight_g: 350 });
  await drain();
  assert.notEqual(legacySession[editorKey], secondSession[editorKey]);
  assert.equal(local[prefix], undefined);
  assert.equal(JSON.parse(local[`${prefix}.draft.${secondSession[editorKey]}`]).snapshot.weight_g, 350);
  const restored = editor(local, legacySession, "reload", async () => { throw new TypeError("offline"); });
  assert.equal(restored.render().draft.pending.price, 444);
});

test("intake blocks both next actions when a saved price is replaced with invalid input", async () => {
  const dimensions = { length_mm: 120, width_mm: 120, height_mm: 10, weight_g: 100 };
  const category = {
    category_code: "CD", price_presets_json: [304],
    size_presets_json: [{ name: "Коробка CD", ...dimensions }],
    field_rules_json: Object.fromEntries([...Object.keys(dimensions), "price"].map(
      (field) => [field, { required_at_intake: true }],
    )),
  };
  let saved = { ...item, ...dimensions, category_code: "CD", price: null, photos_hash: "photo", field_meta_json: {} };
  const patches = [];
  const draft = editor({ [prefix]: JSON.stringify({ id: item.id, version: 2, pending: {} }) }, {}, "navigate",
    async (_, method, body) => {
      if (method === "PATCH") {
        patches.push(body.dirty_fields);
        saved = { ...saved, ...body.dirty_fields, version: saved.version + 1 };
      }
      return response(200, saved);
    });
  const props = { account: { id: 1 }, categories: [category], employeeId: 1, visible: true, onBusy() {} };
  const render = () => draft.renderIntake(props);
  function button(label) {
    const element = render().find(({ type, props }) =>
      type === "button" && [props.children].flat().join("") === label);
    assert.ok(element, label);
    return element.props;
  }
  function field(label) {
    const element = render().find(({ type, props }) => type === "label" && props.children[0] === label);
    assert.ok(element, label);
    return element.props.children.find((child) => child?.type === "input").props;
  }
  function change(label, value) {
    field(label).onChange({ currentTarget: { value } });
  }
  function assertBlocked(blocked) {
    assert.equal(button("Сохранить и следующая").disabled, blocked, "save and next");
    assert.equal(button("Распознать и следующая").disabled, blocked, "recognize and next");
  }
  const price = "Цена, ₽";
  render();
  await drain();
  change(price, "304");
  await drain();
  assert.equal(saved.price, 304);
  assertBlocked(false);

  change(price, "0");
  assert.equal(field(price)["aria-invalid"], true);
  assert.ok(render().some(({ props }) => props.role === "alert" && props.children === "Минимум — 1"));
  assertBlocked(true);
  field(price).onBlur?.();
  await drain();
  assert.equal(field(price).value, "0");
  assertBlocked(true);
  assert.deepEqual(patches, [{ price: 304 }]);

  change(price, "314");
  field(price).onBlur?.();
  await drain();
  assert.deepEqual(patches, [{ price: 304 }, { price: 314 }]);
  assert.equal(saved.price, 314);
  assertBlocked(false);

  change(price, "0");
  change("Длина, мм", "0");
  button("304 ₽").onClick();
  assert.equal(String(field(price).value), "304");
  assert.equal(field(price)["aria-invalid"], false);
  assertBlocked(true);
  button("Коробка CD").onClick();
  await drain();
  assert.equal(String(field("Длина, мм").value), "120");
  assertBlocked(false);

  change(price, "314");
  button("Сохранить и следующая").onClick();
  await drain();
  assert.equal(saved.price, 314);
  assert.equal(field(price).value, "");
  assert.equal(button("Сохранить и следующая").disabled, true);
});

test("reloading a pending first POST reuses its UUID and sends the fields without another edit", async () => {
  const local = {};
  const session = {};
  let originalId;
  const offline = editor(local, session, "navigate", async (_, method, body) => {
    assert.equal(method, "POST");
    originalId = body.draft_id;
    throw new TypeError("response lost");
  });
  offline.render().edit({ category_code: "MG", price: 444 });
  await drain();

  const requests = [];
  const online = editor(local, session, "reload", async (_, method, body) => {
    requests.push({ method, body });
    return response(method === "POST" ? 201 : 200, { ...item, id: originalId, ...body.dirty_fields });
  });
  online.render();
  await drain();
  assert.match(originalId, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
  assert.equal(requests[0].body.draft_id, originalId);
  assert.deepEqual(requests[1].body.dirty_fields, { price: 444 });
  assert.equal(online.render().draft.snapshot.price, 444);
});

test("after a 404 and reload, a copy uses the confirmed snapshot and the latest pending fields", async () => {
  const session = { [editorKey]: "previous" };
  const local = { [`${prefix}.draft.previous`]: JSON.stringify({
    id: item.id, version: 2, snapshot: { category_code: "MG", price: 314 },
    pending: { weight_g: 350, price: 444 },
  }) };
  const requests = [];
  const active = editor(local, session, "reload", async (_, method, body) => {
    requests.push({ method, body });
    if (method === "GET") return response(404, { detail: "Карточка не найдена" });
    return response(method === "POST" ? 201 : 200, { ...item, id: "copy", ...body.dirty_fields });
  });
  active.render();
  await drain();
  assert.equal(active.render().loadMissing, true);
  active.render().detachAndSave();
  await drain();
  assert.equal(requests[1].body.category_code, "MG");
  assert.deepEqual(requests[2].body.dirty_fields, { weight_g: 350, price: 444 });
});

test("an edit made during PATCH keeps its original base for conflict detection", async () => {
  const session = { [editorKey]: "previous" };
  const local = { [`${prefix}.draft.previous`]: JSON.stringify({ id: item.id, version: 2, pending: {} }) };
  const patches = [];
  let releaseFirst;
  const pendingResponse = new Promise((resolve) => { releaseFirst = resolve; });
  const active = editor(local, session, "reload", async (_, method, body) => {
    if (method === "GET") return response(200, item);
    patches.push(body);
    if (patches.length === 1) return pendingResponse;
    return response(409, { detail: { reason: "field_conflict" } });
  });
  active.render();
  await drain();
  active.render().edit({ weight_g: 350 });
  await drain();
  active.render().edit({ price: 444 });
  releaseFirst(response(200, { ...item, version: 4, price: 454, weight_g: 350 }));
  await drain();
  assert.equal(patches[1].base_version, 2);
  assert.equal(active.render().conflict, true);
  assert.equal(active.render().draft.pending.price, 444);
});

test("binding and pages stay available in the local snapshot after reloading offline", async () => {
  const local = { [prefix]: JSON.stringify({ id: item.id, version: 1, pending: {} }) };
  const session = {};
  const book = { ...item, book_details: { binding: "Мягкая обложка", pages: 48 } };
  const active = editor(local, session, "navigate", async () => response(200, book));
  active.render();
  await drain();

  const reloaded = editor(local, session, "reload", async () => { throw new TypeError("offline"); });
  const { snapshot } = reloaded.render().draft;
  assert.equal(snapshot.binding, "Мягкая обложка");
  assert.equal(snapshot.pages, 48);
});

test("mobile requirements use category rules and explicit cabinet flags independently from export", () => {
  const books = { category_code: "BK", field_rules_json: {
    length_mm: { requirement: "shop_required" },
    price: { requirement: "optional", required_at_intake: true },
    binding: { required_at_intake: true },
    pages: { required_at_intake: false },
  } };
  const account = { profile_overrides_json: { BK: { field_rules_json: {
    price: { required_at_intake: false },
    binding: { requirement: "shop_recommended" },
    pages: { required_at_intake: true },
  } } } };
  const missingNames = (category, values) => Array.from(
    missingIntakeFields(category, account, values, { [coverField]: [cover] }), ([key]) => key,
  );
  const cover = { value: "Мягкая обложка", dictionary_value_id: 75705 };
  assert.deepEqual(missingNames(books, { binding: "   " }), [coverField, "pages"]);
  assert.deepEqual(missingNames(books, { binding: cover.value, [coverField]: cover, pages: 48 }), []);
  assert.deepEqual(missingNames({ ...books, category_code: "VN" }, {}), ["price"]);
  assert.deepEqual(missingNames({ ...books, category_code: "MG" }, { price: 314 }), [coverField]);
});

test("mobile completion requires positive measurements and selected Ozon print values", () => {
  const fields = ["length_mm", "width_mm", "height_mm", "weight_g", "price", "pages", coverField, paperField];
  const books = { category_code: "BK", field_rules_json: Object.fromEntries(
    fields.map((field) => [intakeRuleKey(field), { required_at_intake: true }]),
  ) };
  const values = {
    length_mm: 100, width_mm: 100, height_mm: 10, weight_g: 200, price: 314, pages: 48,
    binding: "Твердый переплет",
    [coverField]: { value: "Твердый переплет", dictionary_value_id: 75706 },
    [paperField]: { value: "Газетная", dictionary_value_id: 970742421 },
  };
  const options = { [coverField]: [values[coverField]], [paperField]: [values[paperField]] };
  const missing = (current) => Array.from(missingIntakeFields(books, {}, current, options), ([field]) => field);
  assert.deepEqual(missing(values), []);
  for (const field of fields) assert.deepEqual(missing({ ...values, [field]: null }), [field]);
  assert.deepEqual(missing({ ...values, price: 0, pages: 0 }), ["price", "pages"]);
  assert.deepEqual(missing({ ...values, binding: "Ручной текст", [paperField]: "Газетная" }), [coverField, paperField]);
});

test("mobile completion checks saved print IDs against the current pair after changing category", () => {
  const books = { category_code: "BK", field_rules_json: {
    9356: { required_at_intake: true },
    10755: { required_at_intake: true, requirement: "shop_required" },
  } };
  const magazines = { ...books, category_code: "MG" };
  const cover = { value: "Твердый переплет", dictionary_value_id: 75706 };
  const paper = { value: "Газетная", dictionary_value_id: 970742421 };
  const values = { binding: cover.value, [coverField]: cover, [paperField]: paper };
  const allChoices = { [coverField]: [cover], [paperField]: [paper] };
  const magazineChoices = { [coverField]: [{ value: "Мягкая обложка", dictionary_value_id: 75705 }],
    [paperField]: [{ value: "Офсетная", dictionary_value_id: 970742427 }] };
  const missing = (category, options, account = {}) => Array.from(
    missingIntakeFields(category, account, values, options), ([field]) => field,
  );

  assert.deepEqual(missing(books, allChoices), []);
  assert.deepEqual(missing(magazines, allChoices), []);
  assert.deepEqual(missing(magazines, magazineChoices), [coverField, paperField]);
  assert.deepEqual(missing(magazines, { ...magazineChoices, [coverField]: [cover] }), [paperField]);
  assert.deepEqual(missing(magazines, { ...magazineChoices, [paperField]: [paper] }), [coverField]);
  assert.deepEqual(missing(magazines, {}), [coverField, paperField]);
  assert.deepEqual(missing(magazines, magazineChoices, { profile_overrides_json: { MG: { field_rules_json: {
    10755: { required_at_intake: false, requirement: "shop_required" },
  } } } }), [coverField]);
});
