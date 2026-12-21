const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");
const ts = require("typescript");

const file = join(__dirname, "../src/settings/AccountSkuFormats.tsx");
const source = ts.transpileModule(readFileSync(file, "utf8"), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
}).outputText;

function createHarness() {
  const states = [];
  const effects = [];
  let cursor = 0;

  const formatModule = {
    exports: {},
    require(name) {
      if (name === "react") {
        const react = require("react");
        return {
          ...react,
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
      }
      if (name === "./shared") {
        return {
          Field: ({ label, children }) => ({ type: "label", props: { label, children: [label, children] } }),
          Panel: ({ title, children }) => ({ type: "section", props: { title, children } }),
          textValue: (data, field) => String(data.get(field) ?? ""),
        };
      }
      return require(name);
    },
  };
  runInNewContext(source, formatModule);

  return {
    exports: formatModule.exports,
    render(props) {
      cursor = 0;
      return formatModule.exports.AccountSkuFormats(props);
    },
  };
}

const defaultHarness = createHarness();
const {
  AccountSkuFormats,
  formatSkuExample,
  mergeSkuFormats,
  otherCategoryOverrides,
  validateSkuFormData,
} = defaultHarness.exports;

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
  const form = new FormData();
  for (const node of elements(tree)) {
    if ((node.type === "input" || node.type === "select") && node.props.name) {
      form.set(node.props.name, String(node.props.value ?? ""));
    }
  }
  return form;
}

test("SKU settings preserve other overrides and can return to the common category prefix", () => {
  const saved = {
    CS: { sku_code: "MC", sku_shop_separator: "-", sku_number_separator: "_", annotation_use_br: true },
    BK: { price_min: 104 },
  };
  const categories = [{ category_code: "CS" }, { category_code: "BK" }];
  const fields = otherCategoryOverrides(saved);
  assert.equal(JSON.stringify(fields), JSON.stringify({ CS: { annotation_use_br: true }, BK: { price_min: 104 } }));

  const form = new FormData();
  form.set("CS.sku_shop_separator", "-");
  form.set("CS.sku_number_separator", "_");
  const inherited = mergeSkuFormats(form, categories, fields);
  assert.equal(JSON.stringify(inherited), JSON.stringify({
    CS: { annotation_use_br: true, sku_shop_separator: "-", sku_number_separator: "_" },
    BK: { price_min: 104 },
  }));

  form.set("CS.sku_code", "MC");
  assert.equal(mergeSkuFormats(form, categories, fields).CS.sku_code, "MC");
});

test("SKU rows start collapsed with name, effective prefix, min digits, and example", () => {
  assert.equal(formatSkuExample("TS", "BK", "", "", 5), "TSBK00042");
  assert.equal(formatSkuExample("TS", "MC", "-", "_", 4), "TS-MC_0042");
  assert.equal(formatSkuExample("TS", "MC", "-", "_", 4, 9999), "TS-MC_9999");
  assert.equal(formatSkuExample("TS", "MC", "-", "_", 4, 10000), "TS-MC_10000");

  const harness = createHarness();
  const tree = harness.render({
    account: {
      id: 1,
      code: "TS",
      profile_overrides_json: {
        CS: { sku_code: "MC", sku_shop_separator: "-", sku_number_separator: "_" },
      },
    },
    categories: [
      { category_code: "BK", sku_code: "BK", display_name: "Книги", sku_min_digits: 5 },
      { category_code: "CS", sku_code: "CS", display_name: "Кассеты", sku_min_digits: 4 },
    ],
  });

  const nodes = [...elements(tree)];
  const detailsRows = nodes.filter(({ type }) => type === "details");
  assert.equal(detailsRows.length, 2);
  assert.deepEqual(detailsRows.map(({ props }) => props.open), [false, false]);

  const summaries = nodes.filter(({ type }) => type === "summary").map(textContent);
  assert.match(summaries[0], /Книги/);
  assert.match(summaries[0], /Префикс:\s*BK/);
  assert.match(summaries[0], /Мин\. цифр:\s*5/);
  assert.match(summaries[0], /TSBK00042/);
  assert.match(summaries[1], /Кассеты/);
  assert.match(summaries[1], /Префикс:\s*MC/);
  assert.match(summaries[1], /Мин\. цифр:\s*4/);
  assert.match(summaries[1], /TS-MC_0042/);

  const outputs = nodes.filter(({ type }) => type === "output").map(textContent);
  assert.deepEqual(outputs, ["TSBK00042", "TS-MC_0042"]);

  const readOnlyDigits = nodes.filter(
    ({ type, props }) => type === "input" && props.readOnly === true && props.name === undefined,
  );
  assert.deepEqual(readOnlyDigits.map(({ props }) => props.value), ["5", "4"]);
});

test("Collapsed vinyl summary keeps a 38-letter prefix and SKU example wrappable", () => {
  const prefix = "W".repeat(38);
  const tree = createHarness().render({
    account: {
      id: 1,
      code: "TS",
      profile_overrides_json: { VN: { sku_code: prefix, sku_shop_separator: "", sku_number_separator: "" } },
    },
    categories: [{ category_code: "VN", sku_code: "VN", display_name: "Винил", sku_min_digits: 4 }],
  });
  const row = [...elements(tree)].find(({ type }) => type === "details");
  assert.equal(row.props.open, false);

  const summary = row.props.children[0];
  const nodes = [...elements(summary)];
  const meta = nodes.find(({ props }) => props.className === "settings-sku-meta");
  const example = nodes.find(({ type }) => type === "output");
  assert.equal(textContent(meta.props.children[0]), `Префикс: ${prefix}`);
  assert.equal(textContent(example), `TS${prefix}0042`);

  const css = readFileSync(join(__dirname, "../src/settings/settings.css"), "utf8");
  for (const { props: { className } } of [meta, example]) {
    const rule = css.match(new RegExp(`\\.${className}\\s*\\{([^}]*)`))?.[1] ?? "";
    assert.match(rule, /overflow-wrap:\s*anywhere\s*;/, `${className} must wrap long unbroken text`);
  }
});

test("Collapsing rows preserves edits for two categories and includes them on save", () => {
  const harness = createHarness();
  const account = {
    id: 1,
    code: "TS",
    profile_overrides_json: {
      BK: { price_min: 104 },
    },
  };
  const categories = [
    { category_code: "BK", sku_code: "BK", display_name: "Книги", sku_min_digits: 5 },
    { category_code: "CS", sku_code: "CS", display_name: "Кассеты", sku_min_digits: 4 },
  ];

  let tree = harness.render({ account, categories });
  let detailsRows = [...elements(tree)].filter(({ type }) => type === "details");

  // Expand CS row via summary click
  const csSummary = [...elements(detailsRows[1])].find(({ type }) => type === "summary");
  csSummary.props.onClick({ preventDefault() {} });
  tree = harness.render({ account, categories });
  detailsRows = [...elements(tree)].filter(({ type }) => type === "details");
  assert.equal(detailsRows[1].props.open, true);

  // Edit CS prefix to MC and separators to "-" and "_"
  const csPrefixInput = [...elements(detailsRows[1])].find(
    ({ type, props }) => type === "input" && !props.readOnly,
  );
  csPrefixInput.props.onChange({ target: { value: "MC" } });
  const csSelects = [...elements(detailsRows[1])].filter(({ type }) => type === "select");
  csSelects[0].props.onChange({ target: { value: "-" } });
  csSelects[1].props.onChange({ target: { value: "_" } });

  // Collapse CS row
  tree = harness.render({ account, categories });
  detailsRows = [...elements(tree)].filter(({ type }) => type === "details");
  [...elements(detailsRows[1])].find(({ type }) => type === "summary").props.onClick({ preventDefault() {} });

  // Expand BK row and edit separator to "_"
  [...elements(detailsRows[0])].find(({ type }) => type === "summary").props.onClick({ preventDefault() {} });
  tree = harness.render({ account, categories });
  detailsRows = [...elements(tree)].filter(({ type }) => type === "details");
  assert.equal(detailsRows[0].props.open, true);
  assert.equal(detailsRows[1].props.open, false);

  const bkSelects = [...elements(detailsRows[0])].filter(({ type }) => type === "select");
  bkSelects[1].props.onChange({ target: { value: "_" } });

  // Collapse BK row too
  tree = harness.render({ account, categories });
  detailsRows = [...elements(tree)].filter(({ type }) => type === "details");
  [...elements(detailsRows[0])].find(({ type }) => type === "summary").props.onClick({ preventDefault() {} });
  tree = harness.render({ account, categories });
  detailsRows = [...elements(tree)].filter(({ type }) => type === "details");
  assert.deepEqual(detailsRows.map(({ props }) => props.open), [false, false]);

  // Verify collapsed summaries reflect both edits
  const outputs = [...elements(tree)].filter(({ type }) => type === "output").map(textContent);
  assert.deepEqual(outputs, ["TSBK_00042", "TS-MC_0042"]);

  // Verify FormData and mergeSkuFormats capture both collapsed rows and preserve BK.price_min
  const form = collectFormData(tree);
  assert.equal(JSON.stringify(validateSkuFormData(form, account.code, categories)), JSON.stringify({}));
  const merged = mergeSkuFormats(form, categories, otherCategoryOverrides(account.profile_overrides_json));
  assert.equal(JSON.stringify(merged), JSON.stringify({
    BK: { price_min: 104, sku_number_separator: "_" },
    CS: { sku_code: "MC", sku_shop_separator: "-", sku_number_separator: "_" },
  }));
});

test("Errors in a closed row stay visible in summary and auto-open on submit validation", () => {
  const harness = createHarness();
  const account = { id: 1, code: "TS", profile_overrides_json: {} };
  const categories = [
    { category_code: "BK", sku_code: "BK", display_name: "Книги", sku_min_digits: 5 },
    { category_code: "CS", sku_code: "CS", display_name: "Кассеты", sku_min_digits: 4 },
  ];

  // Open CS, clear prefix to empty string, then collapse CS
  let tree = harness.render({ account, categories, submitError: null });
  let detailsRows = [...elements(tree)].filter(({ type }) => type === "details");
  [...elements(detailsRows[1])].find(({ type }) => type === "summary").props.onClick({ preventDefault() {} });
  tree = harness.render({ account, categories, submitError: null });
  detailsRows = [...elements(tree)].filter(({ type }) => type === "details");
  [...elements(detailsRows[1])]
    .find(({ type, props }) => type === "input" && !props.readOnly)
    .props.onChange({ target: { value: "" } });
  [...elements(detailsRows[1])].find(({ type }) => type === "summary").props.onClick({ preventDefault() {} });

  // Closed row displays error alert right inside summary
  tree = harness.render({ account, categories, submitError: null });
  detailsRows = [...elements(tree)].filter(({ type }) => type === "details");
  assert.equal(detailsRows[1].props.open, false);
  assert.match(detailsRows[1].props.className, /has-error/);
  const csSummary = [...elements(detailsRows[1])].find(({ type }) => type === "summary");
  const alert = [...elements(csSummary)].find(({ props }) => props.role === "alert");
  assert.ok(alert);
  assert.match(textContent(alert), /Укажите префикс категории/);

  // FormData validation catches empty prefix in the closed row
  const form = collectFormData(tree);
  const formErrors = validateSkuFormData(form, account.code, categories);
  assert.match(formErrors.CS, /Укажите префикс категории/);

  // Submit error opens the invalid closed row
  const submitError = { text: "Кассеты: Укажите префикс категории", error: true };
  harness.render({ account, categories, submitError });
  tree = harness.render({ account, categories, submitError });
  detailsRows = [...elements(tree)].filter(({ type }) => type === "details");
  assert.equal(detailsRows[1].props.open, true);
  assert.equal(detailsRows[0].props.open, false);

  // Returning to common prefix clears the error
  const resetButton = [...elements(detailsRows[1])].find(({ type }) => type === "button");
  resetButton.props.onClick();
  tree = harness.render({ account, categories, submitError });
  detailsRows = [...elements(tree)].filter(({ type }) => type === "details");
  assert.doesNotMatch(detailsRows[1].props.className, /has-error/);
  assert.equal(JSON.stringify(validateSkuFormData(collectFormData(tree), account.code, categories)), JSON.stringify({}));
});

test("Duplicate effective prefix in a closed row is flagged on both categories", () => {
  const form = new FormData();
  form.set("CS.sku_code", "bk");
  const errors = validateSkuFormData(form, "TS", [
    { category_code: "BK", sku_code: "BK", display_name: "Книги", sku_min_digits: 5 },
    { category_code: "CS", sku_code: "CS", display_name: "Кассеты", sku_min_digits: 4 },
  ]);
  assert.match(errors.BK, /Префикс «BK» уже используется/);
  assert.match(errors.CS, /Префикс «BK» уже используется/);
});

test("Excel pool rejection is visible in the collapsed cassette row and preserves drafts", () => {
  const harness = createHarness();
  const account = { id: 1, code: "TS", profile_overrides_json: {} };
  const categories = [
    { category_code: "BK", sku_code: "BK", display_name: "Книги", sku_min_digits: 5 },
    { category_code: "CS", sku_code: "CS", display_name: "Кассеты", sku_min_digits: 4 },
  ];
  const props = { account, categories };
  const rows = (tree) => [...elements(tree)].filter(({ type }) => type === "details");
  const summary = (row) => row.props.children[0];
  const toggle = (row) => summary(row).props.onClick({ preventDefault() {} });
  const change = (row, name, value) => {
    const control = [...elements(row)].find(({ props }) => props.name === name);
    control.props.onChange({ target: { value } });
  };

  toggle(rows(harness.render(props))[1]);
  const [book, cassette] = rows(harness.render(props));
  [...elements(cassette)].find(({ type, props }) => type === "input" && !props.readOnly)
    .props.onChange({ target: { value: "MC" } });
  change(cassette, "CS.sku_shop_separator", "-");
  change(cassette, "CS.sku_number_separator", "_");
  toggle(cassette);
  change(book, "BK.sku_number_separator", "_");

  const submitted = collectFormData(harness.render(props));
  const message = "В категории есть действующий пул Excel. Используйте остаток перед сменой префикса или разделителей";
  const rejected = harness.render({
    ...props,
    submitError: { text: message, error: true, detail: { code: "sku_pool_active", category_codes: ["CS"], message } },
  });
  const [bookAfter, cassetteAfter] = rows(rejected);
  assert.equal(cassetteAfter.props.open, false);
  const alert = [...elements(summary(cassetteAfter))].find(({ props }) => props.role === "alert");
  assert.equal(textContent(alert), message);
  assert.doesNotMatch(textContent(summary(bookAfter)), /пул Excel/);
  assert.match(textContent(summary(cassetteAfter)), /TS-MC_0042/);
  assert.deepEqual(Object.fromEntries(collectFormData(rejected)), Object.fromEntries(submitted));
  assert.equal(submitted.get("BK.sku_number_separator"), "_");
});

test("TS magazine prefix uses Unicode code points in the field and on save", () => {
  const harness = createHarness();
  const account = { id: 1, code: "TS" };
  const categories = [
    { category_code: "MG", sku_code: "MG", display_name: "Журналы", sku_min_digits: 4 },
  ];
  const render = () => harness.render({ account, categories });
  const control = (type, predicate) => [...elements(render())].find(
    (node) => node.type === type && predicate(node.props),
  ).props;
  const prefixInput = () => control("input", (props) => !props.readOnly);
  const changePrefix = (value) => prefixInput().onChange({ target: { value } });
  const validate = () => validateSkuFormData(collectFormData(render()), account.code, categories);
  const prefix = "𐐀".repeat(19) + "A";

  control("summary", () => true).onClick({ preventDefault() {} });
  control("select", (props) => props.name === "MG.sku_number_separator")
    .onChange({ target: { value: "-" } });
  changePrefix(prefix);

  assert.deepEqual(Object.keys(validate()), []);
  assert.equal(prefixInput().maxLength, undefined);
  const payload = mergeSkuFormats(collectFormData(render()), categories, {});
  assert.equal(payload.MG.sku_code, prefix);
  assert.equal(payload.MG.sku_number_separator, "-");

  changePrefix(prefix + "A".repeat(17));
  assert.deepEqual(Object.keys(validate()), []);
  changePrefix(prefix + "A".repeat(18));
  assert.match(validate().MG, /должны помещаться в 40 символов/);
  changePrefix(prefix + "A".repeat(20));
  assert.match(validate().MG, /Префикс не длиннее 39 символов/);
});
