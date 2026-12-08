const assert = require("node:assert/strict");
const { webcrypto } = require("node:crypto");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");
const ts = require("typescript");

function compile(name) {
  const file = join(__dirname, "..", "src", "intake", `${name}.ts`);
  return ts.transpileModule(readFileSync(file, "utf8"), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
}

const storageSource = compile("draftStorage");
const draftSource = compile("draft");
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
  const slots = [];
  const effects = [];
  let cursor = 0;
  const react = {
    useState(initial) {
      const index = cursor++;
      if (!(index in slots)) slots[index] = typeof initial === "function" ? initial() : initial;
      return [slots[index], (value) => { slots[index] = typeof value === "function" ? value(slots[index]) : value; }];
    },
    useRef(initial) {
      const index = cursor++;
      return slots[index] ??= { current: initial };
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
  const environment = {
    AbortSignal, TypeError, crypto: webcrypto,
    localStorage: storage(local), sessionStorage: storage(session),
    performance: { getEntriesByType: () => [{ type: navigation }] },
    window: { addEventListener() {}, removeEventListener() {} },
    fetch: (path, request) => server(path, request.method, request.body ? JSON.parse(request.body) : {}),
  };
  const store = { exports: {}, ...environment };
  runInNewContext(storageSource, store);
  const context = { exports: {}, ...environment, require: (name) => name === "react" ? react : store.exports };
  runInNewContext(draftSource, context);
  return {
    render(active = true) {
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
