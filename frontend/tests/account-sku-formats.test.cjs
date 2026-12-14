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
const formatModule = {
  exports: {},
  require: (name) => name === "./shared" ? { textValue: (data, field) => String(data.get(field) ?? "") } : require(name),
};
runInNewContext(source, formatModule);
const { mergeSkuFormats, otherCategoryOverrides } = formatModule.exports;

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
