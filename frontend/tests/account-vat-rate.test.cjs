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

function renderAccount(vatRate) {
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
          Check: () => null, Field: () => null, JsonField: () => null, Notice: () => null, Panel: () => null,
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
  const form = accountModule.exports.AccountForm({
    account: { id: 1, vat_rate: vatRate }, accounts: [], categories: [], admin: true, onSaved() {},
  });
  const select = [...elements(form)].find(({ type, props }) => type === "select" && props.name === "vat_rate");
  assert.ok(select, "VAT rate must be a select");
  const options = [...elements(select)].filter(({ type }) => type === "option");
  return {
    select, options,
    async save(value = select.props.defaultValue) {
      const option = options.find(({ props }) => props.value === value);
      assert.ok(option, "The selected rate must be present in the form");
      const data = new FormData();
      data.set("name", "Новое название");
      data.set(select.props.name, option.props.value);
      form.props.onSubmit(data);
      await action;
      return requests.at(-1);
    },
  };
}

test("account form sends the approved VAT rate for each visible choice", async () => {
  const { options, save } = renderAccount("0");
  const expected = [
    ["Не облагается", "0"], ["5%", "0.05"], ["7%", "0.07"], ["10%", "0.1"], ["22%", "0.22"],
  ];
  assert.deepEqual(options.map(({ props }) => [props.children, props.value]), expected);
  for (const [, value] of expected) {
    const { path, method, body } = await save(value);
    assert.equal(path, "/accounts/1");
    assert.equal(method, "PUT");
    assert.equal(body.vat_rate, value);
  }
});

test("renaming an account preserves its saved VAT rate until an explicit selection", async () => {
  for (const [savedRate, label] of [["0.20", "20%"], ["0.10", "10%"]]) {
    const { options, save } = renderAccount(savedRate);
    assert.equal(options.length, 6);
    assert.equal(options[0].props.children, `Текущая ставка (${label})`);
    const { body } = await save();
    assert.equal(body.name, "Новое название");
    assert.equal(body.vat_rate, savedRate);
    assert.equal((await save("0.22")).body.vat_rate, "0.22");
  }
});
