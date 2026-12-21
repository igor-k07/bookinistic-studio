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
  require(name) {
    if (name === "react") {
      const react = require("react");
      return { ...react, useState: (initial) => [typeof initial === "function" ? initial() : initial, () => {}] };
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
const { AccountSkuFormats, formatSkuExample, mergeSkuFormats, otherCategoryOverrides } = formatModule.exports;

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

test("SKU examples and read-only min digits in cabinet reflect each category profile", () => {
  assert.equal(formatSkuExample("TS", "BK", "", "", 5), "TSBK00042");
  assert.equal(formatSkuExample("TS", "MC", "-", "_", 4), "TS-MC_0042");
  assert.equal(formatSkuExample("TS", "MC", "-", "_", 4, 9999), "TS-MC_9999");
  assert.equal(formatSkuExample("TS", "MC", "-", "_", 4, 10000), "TS-MC_10000");

  const tree = AccountSkuFormats({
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
  const outputs = nodes.filter(({ type }) => type === "output").map(textContent);
  assert.deepEqual(outputs, ["TSBK00042", "TS-MC_0042"]);

  const readOnlyDigits = nodes.filter(
    ({ type, props }) => type === "input" && props.readOnly === true && props.name === undefined,
  );
  assert.deepEqual(readOnlyDigits.map(({ props }) => props.value), ["5", "4"]);
});
