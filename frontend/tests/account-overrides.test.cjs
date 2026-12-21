const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");
const ts = require("typescript");

function transpile(relativePath) {
  return ts.transpileModule(readFileSync(join(__dirname, relativePath), "utf8"), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
}

const accountsSource = transpile("../src/settings/Accounts.tsx");
const skuFormatsSource = transpile("../src/settings/AccountSkuFormats.tsx");

function* elements(node) {
  if (Array.isArray(node)) {
    for (const child of node) yield* elements(child);
    return;
  }
  if (!node || typeof node !== "object") return;
  if (typeof node.type === "function") {
    yield* elements(node.type(node.props));
    return;
  }
  if (!node.props) return;
  yield node;
  yield* elements(node.props.children);
}

function textContent(node) {
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(textContent).join("");
  if (node && typeof node === "object" && node.props) return textContent(node.props.children);
  return "";
}

function collectFormData(tree) {
  const data = new FormData();
  for (const node of elements(tree)) {
    const { type, props } = node;
    if ((type === "input" || type === "select") && props.name) {
      if (props.type === "checkbox") {
        if (props.checked || props.defaultChecked) data.set(props.name, "on");
      } else {
        data.set(props.name, String(props.value ?? props.defaultValue ?? ""));
      }
    }
    if (type === "Check" && props.name && props.checked) {
      data.set(props.name, "on");
    }
  }
  return data;
}

function createHarness({ sendImpl } = {}) {
  const requests = [];
  const states = [];
  const effects = [];
  let cursor = 0;
  let lastAction = null;

  const reactMock = {
    ...require("react"),
    useState(initial) {
      const index = cursor++;
      if (!(index in states)) {
        states[index] = typeof initial === "function" ? initial() : initial;
      }
      const setState = (next) => {
        states[index] = typeof next === "function" ? next(states[index]) : next;
      };
      return [states[index], setState];
    },
    useEffect(fn, deps) {
      const index = cursor++;
      const prev = effects[index];
      const changed = !prev || !deps || deps.some((dep, i) => !Object.is(dep, prev[i]));
      effects[index] = deps;
      if (changed) fn();
    },
  };

  const sharedMock = {
    Check: (props) => ({ type: "Check", props }),
    Field: ({ label, children }) => ({ type: "label", props: { label, children: [label, children] } }),
    Notice: ({ notice }) => (notice ? { type: "Notice", props: { notice } } : null),
    Panel: ({ title, children }) => ({ type: "Panel", props: { title, children } }),
    formData: (data) => data,
    numberValue: (data, field) => Number(data.get(field)),
    textValue: (data, field) => String(data.get(field) ?? ""),
    send: async (path, method, body) => {
      requests.push({ path, method, body });
      if (sendImpl) return sendImpl(path, method, body);
      return body;
    },
    useAction() {
      const [notice, setNotice] = reactMock.useState(null);
      const [busy, setBusy] = reactMock.useState(false);
      return {
        busy,
        notice,
        run(fn) {
          setBusy(true);
          lastAction = (async () => {
            try {
              const text = await fn();
              setNotice({ text, error: false });
            } catch (error) {
              setNotice({ text: error.message, error: true, detail: error.detail });
            } finally {
              setBusy(false);
            }
          })();
          return lastAction;
        },
      };
    },
  };

  const skuModule = {
    exports: {},
    require(name) {
      if (name === "react") return reactMock;
      if (name === "./shared") return sharedMock;
      return require(name);
    },
  };
  runInNewContext(skuFormatsSource, skuModule);

  const accountsModule = {
    exports: {},
    require(name) {
      if (name === "react") return reactMock;
      if (name === "./AccountSkuFormats") return skuModule.exports;
      if (name === "./shared") return sharedMock;
      return require(name);
    },
  };
  runInNewContext(accountsSource, accountsModule);

  return {
    requests,
    render(props) {
      cursor = 0;
      const root = accountsModule.exports.AccountForm(props);
      // Render child function components eagerly so we get a single stable tree
      return root;
    },
    async waitAction() {
      if (lastAction) await lastAction;
    },
  };
}

const baseCategories = [
  { category_code: "BK", sku_code: "BK", display_name: "Книги", sku_min_digits: 5, is_active: true },
  { category_code: "CS", sku_code: "CS", display_name: "Кассеты", sku_min_digits: 4, is_active: true },
];

function normalize(value) {
  return JSON.parse(JSON.stringify(value));
}

function makeAccount(overrides = {}) {
  return {
    id: 1,
    name: "Тестовый кабинет",
    code: "TS",
    color_hex: "#5361ae",
    vat_rate: "0",
    auto_action_enabled: "DISABLED",
    auto_generate_barcode: false,
    old_price_enabled: true,
    price_warning_pct: 50,
    old_price_markup_pct: 20,
    old_price_low_threshold_rub: 400,
    old_price_min_diff_rub: 21,
    old_price_min_discount_pct: 5,
    old_price_high_threshold_rub: 10000,
    old_price_high_min_diff_rub: 501,
    credential_slot: "test",
    is_test: true,
    profile_overrides_json: null,
    ...overrides,
  };
}

test("account form omits category overrides JSON panel and hint while keeping collapsible SKU rows", () => {
  const harness = createHarness();
  const tree = harness.render({
    account: makeAccount({
      profile_overrides_json: {
        CS: { sku_code: "MC", annotation_use_br: true, price_min: 500 },
      },
    }),
    accounts: [],
    categories: baseCategories,
    admin: true,
    onSaved() {},
    onCancel() {},
  });

  const nodes = [...elements(tree)];
  assert.equal(
    nodes.some(({ type, props }) => type === "Panel" && props.title === "Переопределения категорий"),
    false,
  );
  assert.equal(
    nodes.some(({ props }) => props.name === "overrides"),
    false,
  );
  assert.equal(
    textContent(tree).includes("annotation_use_br"),
    false,
  );
  assert.equal(
    nodes.some(({ type, props }) => type === "Panel" && props.title === "Формат новых артикулов"),
    true,
  );
  assert.equal(nodes.filter(({ type }) => type === "details" && true).length >= 2, true);
});

test("saving a new empty account without overrides sends empty object without requiring JSON field", async () => {
  const harness = createHarness();
  const account = makeAccount({ profile_overrides_json: null });
  const tree = harness.render({
    account,
    accounts: [account],
    categories: baseCategories,
    admin: true,
    onSaved() {},
    onCancel() {},
  });

  const data = collectFormData(tree);
  data.set("name", "Новый магазин");
  assert.equal(data.has("overrides"), false);
  tree.props.onSubmit(data);
  await harness.waitAction();

  assert.equal(harness.requests.length, 1);
  assert.equal(harness.requests[0].path, "/accounts/1");
  assert.equal(harness.requests[0].method, "PUT");
  assert.equal(harness.requests[0].body.name, "Новый магазин");
  assert.deepEqual(normalize(harness.requests[0].body.profile_overrides_json), {});
});

test("renaming and changing VAT preserves non-SKU overrides, separators, and disabled categories", async () => {
  const harness = createHarness();
  const account = makeAccount({
    profile_overrides_json: {
      BK: { price_min: 104, field_rules_json: { pages: { requirement: "shop_required" } } },
      CS: {
        sku_code: "MC",
        sku_shop_separator: "-",
        sku_number_separator: "_",
        annotation_use_br: true,
        price_min: 500,
      },
      VN: {
        sku_code: "VL",
        sku_shop_separator: "_",
        sku_number_separator: "-",
        price_min: 300,
      },
    },
  });
  const props = {
    account,
    accounts: [account],
    categories: baseCategories, // VN is disabled / absent from form
    admin: true,
    onSaved() {},
    onCancel() {},
  };

  const tree = harness.render(props);
  const data = collectFormData(tree);
  data.set("name", "Переименованный TS");
  data.set("vat_rate", "0.22");
  tree.props.onSubmit(data);
  await harness.waitAction();

  assert.equal(harness.requests.length, 1);
  const body = harness.requests[0].body;
  assert.equal(body.name, "Переименованный TS");
  assert.equal(body.vat_rate, "0.22");
  assert.deepEqual(normalize(body.profile_overrides_json), {
    BK: { price_min: 104, field_rules_json: { pages: { requirement: "shop_required" } } },
    CS: {
      sku_code: "MC",
      sku_shop_separator: "-",
      sku_number_separator: "_",
      annotation_use_br: true,
      price_min: 500,
    },
    VN: {
      sku_code: "VL",
      sku_shop_separator: "_",
      sku_number_separator: "-",
      price_min: 300,
    },
  });
});

test("returning to common prefix clears only local sku_code and preserves separators and other rules", async () => {
  const harness = createHarness();
  const account = makeAccount({
    profile_overrides_json: {
      CS: {
        sku_code: "MC",
        sku_shop_separator: "-",
        sku_number_separator: "_",
        annotation_use_br: true,
        field_rules_json: { pages: { requirement: "shop_required" } },
      },
    },
  });
  const tree = harness.render({
    account,
    accounts: [account],
    categories: baseCategories,
    admin: true,
    onSaved() {},
    onCancel() {},
  });

  const data = collectFormData(tree);
  data.delete("CS.sku_code"); // simulates clicking "Использовать общий префикс"
  tree.props.onSubmit(data);
  await harness.waitAction();

  assert.deepEqual(normalize(harness.requests[0].body.profile_overrides_json), {
    CS: {
      sku_shop_separator: "-",
      sku_number_separator: "_",
      annotation_use_br: true,
      field_rules_json: { pages: { requirement: "shop_required" } },
    },
  });
});

test("failed save keeps error notice and allows retrying with entered data", async () => {
  let attempt = 0;
  const harness = createHarness({
    sendImpl: async (_path, _method, body) => {
      attempt += 1;
      if (attempt === 1) {
        const error = new Error("В категории есть действующий пул Excel");
        error.detail = {
          code: "sku_pool_active",
          category_codes: ["CS"],
          message: "В категории есть действующий пул Excel",
        };
        throw error;
      }
      return body;
    },
  });

  const account = makeAccount({
    profile_overrides_json: {
      CS: { sku_code: "MC", sku_shop_separator: "-", price_min: 500 },
    },
  });
  let savedAccount = null;
  const props = {
    account,
    accounts: [account],
    categories: baseCategories,
    admin: true,
    onSaved(saved) { savedAccount = saved; },
    onCancel() {},
  };

  let tree = harness.render(props);
  const data = collectFormData(tree);
  data.set("name", "Новое имя");
  data.set("CS.sku_number_separator", "_");
  tree.props.onSubmit(data);
  await harness.waitAction();

  assert.equal(savedAccount, null);
  tree = harness.render(props);
  const notice = [...elements(tree)].find(({ type }) => type === "Notice");
  assert.ok(notice);
  assert.equal(notice.props.notice.error, true);
  assert.match(notice.props.notice.text, /действующий пул Excel/);

  // Retry succeeds with the same entered values
  tree.props.onSubmit(data);
  await harness.waitAction();
  assert.equal(savedAccount.name, "Новое имя");
  assert.deepEqual(normalize(savedAccount.profile_overrides_json), {
    CS: { sku_code: "MC", sku_shop_separator: "-", sku_number_separator: "_", price_min: 500 },
  });
});

test("switching between accounts does not leak overrides from one account to another", async () => {
  const accountA = makeAccount({
    id: 1,
    code: "TS",
    name: "Первый",
    profile_overrides_json: { BK: { price_min: 900 } },
  });
  const accountB = makeAccount({
    id: 2,
    code: "DP",
    name: "Второй",
    profile_overrides_json: null,
  });

  const harnessA = createHarness();
  const treeA = harnessA.render({
    account: accountA,
    accounts: [accountA, accountB],
    categories: baseCategories,
    admin: true,
    onSaved() {},
    onCancel() {},
  });
  treeA.props.onSubmit(collectFormData(treeA));
  await harnessA.waitAction();
  assert.deepEqual(normalize(harnessA.requests[0].body.profile_overrides_json), { BK: { price_min: 900 } });

  const harnessB = createHarness();
  const treeB = harnessB.render({
    account: accountB,
    accounts: [accountA, accountB],
    categories: baseCategories,
    admin: true,
    onSaved() {},
    onCancel() {},
  });
  treeB.props.onSubmit(collectFormData(treeB));
  await harnessB.waitAction();
  assert.deepEqual(normalize(harnessB.requests[0].body.profile_overrides_json), {});
});
