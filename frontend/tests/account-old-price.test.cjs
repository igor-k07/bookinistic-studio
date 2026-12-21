const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");
const ts = require("typescript");

const file = join(__dirname, "../src/settings/Accounts.tsx");
const source = ts.transpileModule(readFileSync(file, "utf8"), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
}).outputText;

function* elements(element) {
  if (Array.isArray(element)) {
    for (const child of element) yield* elements(child);
    return;
  }
  if (!element?.props) return;
  yield element;
  yield* elements(element.props.children);
}

function renderAccount(overrides = {}) {
  const requests = [];
  let action;
  const accountModule = {
    exports: {},
    require(name) {
      if (name === "./AccountSkuFormats") {
        return {
          AccountSkuFormats: () => null,
          mergeSkuFormats: () => ({}),
          otherCategoryOverrides: () => ({}),
          validateSkuFormData: () => ({}),
        };
      }
      if (name === "./shared") {
        return {
          Check: (props) => ({ type: "Check", props }),
          Field: (props) => ({ type: "Field", props }),
          JsonField: () => null,
          Notice: () => null,
          Panel: (props) => ({ type: "Panel", props }),
          formData: (data) => data,
          jsonValue: () => ({}),
          numberValue: (data, field) => Number(data.get(field)),
          textValue: (data, field) => String(data.get(field) ?? ""),
          send: async (path, method, body) => { requests.push({ path, method, body }); return body; },
          useAction: () => ({ run: (save) => { action = save(); } }),
        };
      }
      return require(name);
    },
  };
  runInNewContext(source, accountModule);
  const account = {
    id: 1,
    name: "Тестовый",
    color_hex: "#2563EB",
    vat_rate: "0",
    auto_action_enabled: "DISABLED",
    auto_generate_barcode: false,
    old_price_enabled: true,
    price_warning_pct: 50,
    old_price_markup_pct: 25,
    old_price_low_threshold_rub: 400,
    old_price_min_diff_rub: 21,
    old_price_min_discount_pct: 5,
    old_price_high_threshold_rub: 10000,
    old_price_high_min_diff_rub: 501,
    profile_overrides_json: {},
    ...overrides,
  };
  const form = accountModule.exports.AccountForm({
    account, accounts: [account], categories: [], admin: true, onSaved() {},
  });
  return {
    form,
    async save({ enabled, markup }) {
      const data = new FormData();
      data.set("name", account.name);
      data.set("color_hex", account.color_hex);
      data.set("vat_rate", account.vat_rate);
      data.set("auto_action_enabled", account.auto_action_enabled);
      data.set("price_warning_pct", String(account.price_warning_pct));
      if (enabled) data.set("old_price_enabled", "on");
      data.set("old_price_markup_pct", String(markup));
      form.props.onSubmit(data);
      await action;
      return requests.at(-1);
    },
  };
}

test("old price panel has auto checkbox, markup inside details, and read-only threshold reference", () => {
  const { form } = renderAccount({ old_price_enabled: true, old_price_markup_pct: 30 });
  const all = [...elements(form)];

  const check = all.find(({ props }) => props.name === "old_price_enabled");
  assert.ok(check, "old_price_enabled checkbox must exist");
  assert.equal(check.props.label, "Рассчитывать автоматически");
  assert.equal(check.props.checked, true);

  const details = all.find(({ type, props }) =>
    type === "details" && [...elements(props.children)].some((el) => el.type === "summary" && el.props.children === "Дополнительные настройки"),
  );
  assert.ok(details, "Markup and threshold hints must live inside 'Дополнительные настройки'");

  const detailsNodes = [...elements(details)];
  const markupInput = detailsNodes.find(({ type, props }) => type === "input" && props.name === "old_price_markup_pct");
  assert.ok(markupInput, "Editable markup input must be inside details");
  assert.equal(markupInput.props.defaultValue, 30);

  const editableThresholds = all.filter(({ type, props }) =>
    type === "input" && String(props.name ?? "").startsWith("old_price_") && props.name !== "old_price_markup_pct",
  );
  assert.equal(editableThresholds.length, 0, "Ozon thresholds must be read-only reference, not editable inputs");

  const hints = detailsNodes.filter(({ type }) => type === "li").map(({ props }) => props.children);
  assert.equal(hints.length, 3);
  assert.ok(hints.some((text) => text.includes("400") && text.includes("21")));
  assert.ok(hints.some((text) => text.includes("10 000") && text.includes("5%")));
  assert.ok(hints.some((text) => text.includes("501")));
});

test("disabling auto old_price preserves saved markup and thresholds", async () => {
  const { save } = renderAccount({ old_price_enabled: true, old_price_markup_pct: 35 });
  const disabledReq = await save({ enabled: false, markup: 35 });
  assert.equal(disabledReq.body.old_price_enabled, false);
  assert.equal(disabledReq.body.old_price_markup_pct, 35);
  assert.equal(disabledReq.body.old_price_low_threshold_rub, 400);
  assert.equal(disabledReq.body.old_price_min_diff_rub, 21);
  assert.equal(disabledReq.body.old_price_min_discount_pct, 5);
  assert.equal(disabledReq.body.old_price_high_threshold_rub, 10000);
  assert.equal(disabledReq.body.old_price_high_min_diff_rub, 501);

  const reenabled = renderAccount(disabledReq.body);
  const markupInput = [...elements(reenabled.form)].find(({ type, props }) => type === "input" && props.name === "old_price_markup_pct");
  assert.equal(markupInput.props.defaultValue, 35);
});
