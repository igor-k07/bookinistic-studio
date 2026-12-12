const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");
const ts = require("typescript");

function compile(file) {
  const filename = join(__dirname, "..", "src", file);
  return ts.transpileModule(readFileSync(filename, "utf8"), {
    fileName: filename,
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
}

const reviewSource = compile("workspace/review.ts");
const settingsSource = compile("settings/Settings.tsx");
const drain = () => new Promise((resolve) => setImmediate(resolve));
function gate() {
  let release;
  const wait = new Promise((resolve) => { release = resolve; });
  return { wait, release };
}
const initial = {
  id: "card", version: 1, price: 314, weight_g: null, listings: [{ account_id: 1 }],
  field_meta_json: { dictionaries: {} },
};
const account = { id: 1, name: "Test", code: "TS", is_test: true };
const accounts = [account, { id: 2, name: "Second", code: "QA" }];
const storedLocation = { section: "workspace", categoryCode: "BK", itemId: initial.id };
const bufferKey = (clientId) => `bookinistic.workspace.1.1.card.${clientId}`;
const response = (data, status = 200) => ({ status, ok: status < 400, json: async () => data });

function storage(values) {
  return {
    getItem: (key) => values[key] ?? null,
    setItem: (key, value) => { values[key] = value; },
    removeItem: (key) => { delete values[key]; },
  };
}

// The component slots are kept across renders. Timers and unmounts are driven by the test.
function component(source, dependencies, environment = {}) {
  const slots = [];
  const effects = [];
  let cursor;
  const react = {
    useState(initialValue) {
      const index = cursor++;
      if (!(index in slots)) slots[index] = typeof initialValue === "function" ? initialValue() : initialValue;
      return [slots[index], (value) => { slots[index] = typeof value === "function" ? value(slots[index]) : value; }];
    },
    useRef(initialValue) {
      const index = cursor++;
      return slots[index] ??= { current: initialValue };
    },
    useEffect(effect, dependencies) {
      const index = cursor++;
      const previous = slots[index];
      if (!previous || !dependencies || dependencies.some((value, i) => value !== previous.dependencies?.[i])) {
        effects.push(() => {
          previous?.cleanup?.();
          slots[index] = { dependencies, cleanup: effect() };
        });
      }
    },
  };
  react.useImperativeHandle = (ref, create, dependencies) => react.useEffect(() => {
    if (!ref) return;
    ref.current = create();
    return () => { ref.current = null; };
  }, dependencies);
  const jsx = (type, props) => ({ type, props });
  const context = {
    exports: {}, AbortController, AbortSignal, TypeError, ...environment,
    require: (name) => name === "react" ? react : name === "react/jsx-runtime" ? { jsx, jsxs: jsx } : dependencies[name] ?? {},
  };
  runInNewContext(source, context);
  return {
    render(name, ...args) {
      cursor = 0;
      const result = context.exports[name](...args);
      effects.splice(0).forEach((effect) => effect());
      return result;
    },
    unmount() { slots.forEach((slot) => slot?.cleanup?.()); },
  };
}

function find(node, condition) {
  if (!node) return undefined;
  if (Array.isArray(node)) return node.map((child) => find(child, condition)).find(Boolean);
  if (condition(node)) return node;
  return find(node.props?.children, condition);
}

function editor(fetch, local = {}, clientId = "tab", reviewRef) {
  const timers = new Map();
  let timer = 0;
  const review = component(reviewSource, { "../intake/draftStorage": { editorId: clientId } }, {
    localStorage: storage(local),
    window: {
      setTimeout: (callback) => { timers.set(++timer, callback); return timer; },
      clearTimeout: (id) => timers.delete(id),
      addEventListener() {},
      removeEventListener() {},
    },
    fetch: (path, request) => fetch(request.method, request.body ? JSON.parse(request.body) : undefined, path),
  });
  return {
    render: () => review.render("useReview", initial.id, 1, 1, reviewRef),
    unmount: review.unmount,
    debounce() {
      const callbacks = [...timers.values()];
      timers.clear();
      callbacks.forEach((callback) => callback());
    },
  };
}

async function studio(fetch, local = {}, clientId = "tab") {
  const Workspace = () => undefined;
  const settings = component(settingsSource, {
    "../workspace/Workspace": { Workspace },
    "./shared": { request: async (path) => path === "/accounts" ? accounts : [] },
  }, {
    localStorage: storage(local),
    sessionStorage: storage({ "bookinistic.settings-location.1": JSON.stringify(storedLocation) }),
  });
  const render = () => settings.render("Settings", { employee: { id: 1, role: "admin" } });
  render();
  await drain();
  const workspace = find(render(), (node) => node.type === Workspace);
  const card = editor(fetch, local, clientId, workspace.props.reviewRef);
  card.render();
  await drain();
  return {
    card,
    workspace: () => find(render(), (node) => node.type === Workspace)?.props,
    navigate(destination) {
      if (destination === "back") return workspace.props.onClose();
      const tree = render();
      if (destination === "account") {
        const picker = find(tree, (node) => node.type === "select" && node.props.value === 1);
        return picker.props.onChange({ target: { value: "2" } });
      }
      const button = find(tree, (node) => node.type === "button" && node.props.children === destination);
      return button.props.onClick();
    },
  };
}

for (const destination of ["Список смены", "Каталог", "account", "back"]) {
  test(`quick exit to ${destination} saves price before the first GET without reopening the editor`, async () => {
    let item = initial;
    const fetch = async (method, body) => {
      if (method === "PATCH") item = { ...item, ...body.dirty_fields, version: item.version + 1 };
      return response(item);
    };
    const app = await studio(fetch);
    app.card.render().update({ price: 444 });
    await app.navigate(destination);
    assert.notEqual(app.workspace()?.itemId, initial.id);
    app.card.unmount();
    assert.equal((await (await fetch("GET")).json()).price, 444);
  });
}

test("navigation waits for the running PATCH and the latest edit queued behind it", async () => {
  let item = initial;
  const firstPatch = gate();
  const sent = [];
  const app = await studio(async (method, body, path) => {
    if (method === "PATCH") {
      assert.equal(path, "/api/items/card?expected_account_id=1");
      sent.push(body.dirty_fields.price);
      if (sent.length === 1) await firstPatch.wait;
      item = { ...item, ...body.dirty_fields, version: item.version + 1 };
    }
    return response(item);
  });
  app.card.render().update({ price: 444 });
  app.card.debounce();
  await drain();
  app.card.render().update({ price: 544 });
  const leaving = app.navigate("Каталог");
  await drain();
  assert.equal(app.workspace().itemId, initial.id);
  assert.deepEqual(sent, [444]);
  firstPatch.release();
  await leaving;
  assert.deepEqual(sent, [444, 544]);
  assert.equal(app.workspace(), undefined);
  assert.equal(item.price, 544);
});

test("network failure blocks the transition and keeps the local price available to retry", async () => {
  let item = initial;
  let offline = true;
  const local = {};
  const app = await studio(async (method, body) => {
    if (method === "PATCH") {
      if (offline) throw new TypeError("Denied by test network");
      item = { ...item, ...body.dirty_fields, version: item.version + 1 };
    }
    return response(item);
  }, local);
  app.card.render().update({ price: 444 });
  await app.navigate("Список смены");
  assert.equal(app.workspace().itemId, initial.id);
  assert.equal(app.card.render().saveError, "Связь с сервером прервалась");
  assert.equal(app.card.render().value("price"), 444);
  assert.equal(JSON.parse(local[bufferKey("tab")]).fields.price, 444);
  assert.equal(item.price, 314);

  offline = false;
  app.card.render().retry();
  await drain();
  assert.equal(app.card.render().saveError, "");
  assert.equal(local[bufferKey("tab")], undefined);
  await app.navigate("Список смены");
  assert.equal(app.workspace().itemId, undefined);
  assert.equal(item.price, 444);
});

test("a reload during a PATCH replays the latest buffered price with the same client ID", async () => {
  const local = {};
  const responseLost = gate();
  const sent = [];
  let item = initial;
  const fetch = async (method, body) => {
    if (method === "PATCH") {
      sent.push([body.client_id, body.dirty_fields.price]);
      item = { ...item, ...body.dirty_fields, version: item.version + 1 };
      if (sent.length === 1) {
        await responseLost.wait;
        throw new TypeError("Response lost on reload");
      }
    }
    return response(item);
  };
  const before = editor(fetch, local);
  before.render();
  await drain();
  before.render().update({ price: 444 });
  before.debounce();
  await drain();
  before.render().update({ price: 544 });
  before.unmount();
  responseLost.release();
  await drain();
  assert.equal(JSON.parse(local[bufferKey("tab")]).fields.price, 544);

  const after = editor(fetch, local);
  after.render();
  await drain();
  assert.deepEqual(sent, [["tab", 444], ["tab", 544]]);
  assert.equal(after.render().value("price"), 544);
  assert.equal(local[bufferKey("tab")], undefined);
});

test("an edit queued behind a different field cannot overwrite another tab's price", async () => {
  const local = {};
  const firstPatch = gate();
  const sent = [];
  let item = initial;
  let priceVersion = 0;
  let priceClient;
  const fetch = async (method, body) => {
    if (method !== "PATCH") return response(item);
    sent.push(body);
    if (Object.hasOwn(body.dirty_fields, "weight_g")) await firstPatch.wait;
    if (Object.hasOwn(body.dirty_fields, "price") && priceVersion > body.base_version && body.client_id !== priceClient) {
      return response({ detail: { reason: "field_conflict", conflicting_fields: ["price"] } }, 409);
    }
    item = { ...item, ...body.dirty_fields, version: item.version + 1 };
    if (Object.hasOwn(body.dirty_fields, "price")) {
      priceVersion = item.version;
      priceClient = body.client_id;
    }
    return response(item);
  };
  const first = await studio(fetch, local, "first");
  const second = editor(fetch, local, "second");
  second.render();
  await drain();
  first.card.render().update({ weight_g: 350 });
  first.card.debounce();
  await drain();
  first.card.render().update({ price: 444 });
  second.render().update({ price: 544 });
  second.debounce();
  await drain();
  const leaving = first.navigate("account");
  firstPatch.release();
  await leaving;

  assert.equal(first.workspace().account.id, 1);
  assert.equal(first.card.render().conflict, true);
  assert.equal(item.price, 544);
  assert.equal(item.weight_g, 350);
  assert.equal(JSON.parse(local[bufferKey("first")]).fields.price, 444);
  assert.equal(local[bufferKey("second")], undefined);
  assert.deepEqual(sent.map((body) => [body.client_id, body.base_version]), [["first", 1], ["second", 1], ["first", 1]]);

  first.card.render().retry(true);
  await drain();
  assert.equal(item.price, 444);
  assert.equal(local[bufferKey("first")], undefined);
});
