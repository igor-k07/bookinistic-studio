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

function renderCategory({ admin = true, warning = "", template = "" } = {}) {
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
    category_code: "BK",
    sku_code: "BK",
    display_name: "Книги",
    ozon_category_id: 200001485,
    ozon_type_id: 971445087,
    packaging_mm: 10,
    packaging_g: 30,
    price_presets_json: [],
    size_presets_json: [],
    defect_chips_json: [],
    title_rules_json: {},
    template_image_url: "",
    annotation_template: template,
    annotation_defect_warning: warning,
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
  const form = mod.exports.CategoryForm({ category, admin, onSaved() {} });
  return {
    form,
    async save(overrides = {}) {
      const data = new FormData();
      data.set("display_name", "Книги");
      data.set("sku_code", "BK");
      data.set("ozon_category_id", "200001485");
      data.set("ozon_type_id", "971445087");
      data.set("packaging_mm", "10");
      data.set("packaging_g", "30");
      data.set("max_photos_single", "8");
      data.set("max_photos_bundle", "15");
      data.set("annotation_template", overrides.annotation_template ?? template);
      data.set("annotation_defect_warning", overrides.annotation_defect_warning ?? warning);
      form.props.onSubmit(data);
      await action;
      return requests.at(-1);
    },
  };
}

test("category form shows placeholder hint and saves annotation_defect_warning", async () => {
  const initialWarning = "ВНИМАНИЕ! КНИГА НЕ НОВАЯ.";
  const { form, save } = renderCategory({
    admin: true,
    template: "{defect_warning}\n\n{annotation_plot}",
    warning: initialWarning,
  });
  const nodes = [...elements(form)];
  const warningTextarea = nodes.find(({ type, props }) => type === "textarea" && props.name === "annotation_defect_warning");
  assert.ok(warningTextarea, "annotation_defect_warning textarea must exist");
  assert.equal(warningTextarea.props.defaultValue, initialWarning);

  const hint = nodes.find(({ type, props }) => type === "p" && props.className === "settings-help" && textContent(props.children).includes("{defect_warning}"));
  assert.ok(hint, "visible placeholder hint including {defect_warning} must be rendered");
  const hintText = textContent(hint);
  for (const placeholder of ["{annotation_plot}", "{defect_warning}", "{title}", "{base_title}", "{defect_chips}", "{defect_notes}", "{defects}"]) {
    assert.ok(hintText.includes(placeholder), `hint must mention ${placeholder}`);
  }

  const nextWarning = "ВНИМАНИЕ! Имеются повреждения, см. доп. фото.";
  const request = await save({
    annotation_template: "{annotation_plot}\n\n{defect_warning}",
    annotation_defect_warning: nextWarning,
  });
  assert.equal(request.path, "/categories/BK");
  assert.equal(request.method, "PUT");
  assert.equal(request.body.annotation_defect_warning, nextWarning);
  assert.equal(request.body.annotation_template, "{annotation_plot}\n\n{defect_warning}");
});

test("category form disables defect warning editing for non-admin employees", () => {
  const { form } = renderCategory({ admin: false, warning: "Только чтение" });
  const fieldset = [...elements(form)].find(({ type }) => type === "fieldset");
  assert.ok(fieldset, "root fieldset must exist");
  assert.equal(fieldset.props.disabled, true);
});
