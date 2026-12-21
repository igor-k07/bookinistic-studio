const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");
const ts = require("typescript");

const file = join(__dirname, "../src/settings/Categories.tsx");
const source = ts.transpileModule(readFileSync(file, "utf8"), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
}).outputText;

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

function renderCategory({ admin = true, skuMinDigits = 4, blockers = [] } = {}) {
  const requests = [];
  let action;
  const react = require("react");
  const mockReact = { ...react, useState: (initial) => [typeof initial === "function" ? initial() : initial, () => {}] };
  const mod = {
    exports: {},
    require(name) {
      if (name === "react") return mockReact;
      if (name === "../intake/requirements") return { intakeFields: () => [], intakeRuleKey: (k) => k };
      if (name === "./CategoryFields") return { FieldRules: () => null, SizePresets: () => null };
      if (name === "./OzonBinding") return { OzonBinding: () => null };
      if (name === "./shared") {
        return {
          Check: () => null,
          Field: ({ label, children }) => ({ type: "label", props: { children: [label, children] } }),
          JsonField: () => null,
          Notice: () => null,
          Panel: ({ title, children }) => ({ type: "section", props: { title, children } }),
          formData: (data) => data,
          jsonValue: () => ({}),
          nullableNumber: () => null,
          numberValue: (data, field) => Number(data.get(field) || 1),
          textValue: (data, field) => String(data.get(field) ?? ""),
          send: async (path, method, body) => { requests.push({ path, method, body }); return body; },
          useAction: () => ({ busy: false, notice: null, run: (save) => { action = save(); } }),
        };
      }
      return require(name);
    },
  };
  runInNewContext(source, mod);
  const category = {
    category_code: "CS",
    sku_code: "CS",
    sku_min_digits: skuMinDigits,
    display_name: "Кассеты",
    ozon_category_id: 46590429,
    ozon_type_id: 392547272,
    packaging_mm: 10,
    packaging_g: 30,
    price_presets_json: [],
    size_presets_json: [],
    defect_chips_json: [],
    title_rules_json: {},
    template_image_url: "",
    annotation_template: "",
    annotation_defect_warning: "",
    bundle_prompt_template: "",
    annotation_use_br: false,
    append_missing_attrs_to_annotation: false,
    max_photos_single: 8,
    max_photos_bundle: 15,
    field_rules_json: {},
    epoch_rules_json: { ranges: [] },
    subtype_profiles_json: {},
    constants_json: {},
    fallbacks_json: {},
    attribute_mapping_json: {},
  };
  const form = mod.exports.CategoryForm({ category, admin, skuPoolBlockers: blockers, onSaved() {} });
  return {
    form,
    async save(nextMinDigits = skuMinDigits) {
      const data = new FormData();
      data.set("display_name", "Кассеты");
      data.set("sku_code", "CS");
      data.set("sku_min_digits", String(nextMinDigits));
      data.set("ozon_category_id", "46590429");
      data.set("ozon_type_id", "392547272");
      data.set("packaging_mm", "10");
      data.set("packaging_g", "30");
      data.set("max_photos_single", "8");
      data.set("max_photos_bundle", "15");
      form.props.onSubmit(data);
      await action;
      return requests.at(-1);
    },
  };
}

test("category form edits sku_min_digits and shows blocking cabinets notice", async () => {
  const { form, save } = renderCategory({
    admin: true,
    skuMinDigits: 4,
    blockers: [
      { account_id: 2, account_code: "MN", account_name: "Основной магазин", remaining_count: 5 },
    ],
  });
  const nodes = [...elements(form)];
  const input = nodes.find(({ type, props }) => type === "input" && props.name === "sku_min_digits");
  assert.ok(input, "sku_min_digits input must exist");
  assert.equal(input.props.defaultValue, 4);
  assert.equal(input.props.min, 1);
  assert.equal(input.props.max, 10);

  const blockerNotice = nodes.find(
    ({ type, props }) => type === "p" && props.role === "status" && textContent(props.children).includes("Основной магазин"),
  );
  assert.ok(blockerNotice, "blocking cabinet notice must be rendered");
  assert.ok(textContent(blockerNotice).includes("MN, остаток 5 шт."));

  const request = await save(6);
  assert.equal(request.path, "/categories/CS");
  assert.equal(request.method, "PUT");
  assert.equal(request.body.sku_min_digits, 6);
});

test("category form disables sku_min_digits editing for non-admin employees", () => {
  const { form } = renderCategory({ admin: false, skuMinDigits: 4 });
  const fieldset = [...elements(form)].find(({ type }) => type === "fieldset");
  assert.ok(fieldset, "root fieldset must exist");
  assert.equal(fieldset.props.disabled, true);
});

