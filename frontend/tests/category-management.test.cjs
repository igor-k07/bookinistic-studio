const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");
const ts = require("typescript");

function loadTsModule(relativePath, overrides = {}) {
  const file = join(__dirname, relativePath);
  const source = ts.transpileModule(readFileSync(file, "utf8"), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  const mod = {
    exports: {},
    require(name) {
      if (Object.hasOwn(overrides, name)) return overrides[name];
      return require(name);
    },
  };
  runInNewContext(source, mod);
  return mod.exports;
}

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

function makeCategory(overrides = {}) {
  return {
    category_code: "CS",
    is_active: true,
    sku_code: "CS",
    sku_min_digits: 4,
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
    ...overrides,
  };
}

function loadCategoriesModule() {
  const requests = [];
  let action;
  const react = require("react");
  const mockReact = { ...react, useState: (initial) => [typeof initial === "function" ? initial() : initial, () => {}] };
  const exports = loadTsModule("../src/settings/Categories.tsx", {
    react: mockReact,
    "../intake/requirements": { intakeFields: () => [], intakeRuleKey: (k) => k },
    "./CategoryFields": { FieldRules: () => null, SizePresets: () => null },
    "./OzonBinding": { OzonBinding: () => null },
    "./shared": {
      Check: () => null,
      Field: ({ label, children }) => ({ type: "label", props: { children: [label, children] } }),
      JsonField: () => null,
      Notice: () => null,
      Panel: ({ title, children }) => ({ type: "section", props: { title, children } }),
      formData: (data) => data,
      jsonValue: () => ({}),
      nullableNumber: (data, field) => {
        const raw = data.get(field);
        return raw === null || raw === "" ? null : Number(raw);
      },
      numberValue: (data, field) => Number(data.get(field) || 1),
      textValue: (data, field) => String(data.get(field) ?? ""),
      send: async (path, method, body) => { requests.push({ path, method, body }); return { ...makeCategory(), ...body }; },
      useAction: () => ({ busy: false, notice: null, run: (fn) => { action = fn(); } }),
    },
  });
  return { exports, requests, waitAction: () => action };
}

test("creating a category from scratch posts unbound Ozon target and default intake rules", async () => {
  const { exports, requests, waitAction } = loadCategoriesModule();
  let saved = null;
  const form = exports.CategoryForm({
    category: null,
    admin: true,
    onSaved: (row) => { saved = row; },
    onCancel: () => {},
  });
  const nodes = [...elements(form)];
  const codeInput = nodes.find(({ type, props }) => type === "input" && props.name === "category_code");
  assert.ok(codeInput, "category_code input must exist in create mode");
  const ozonCatInput = nodes.find(({ type, props }) => type === "input" && props.name === "ozon_category_id");
  assert.equal(ozonCatInput.props.required, undefined, "ozon_category_id must be optional");

  const data = new FormData();
  data.set("category_code", "POSTER");
  data.set("display_name", "Плакаты");
  data.set("sku_code", "PL");
  data.set("sku_min_digits", "4");
  data.set("packaging_mm", "10");
  data.set("packaging_g", "30");
  data.set("max_photos_single", "8");
  data.set("max_photos_bundle", "15");
  form.props.onSubmit(data);
  await waitAction();

  const req = requests.at(-1);
  assert.equal(req.path, "/categories");
  assert.equal(req.method, "POST");
  assert.equal(req.body.category_code, "POSTER");
  assert.equal(req.body.ozon_category_id, null);
  assert.equal(req.body.ozon_type_id, null);
  assert.equal(req.body.field_rules_json.price.required_at_intake, true);
  assert.ok(saved);
});

test("duplicating a category posts to /categories/{code}/duplicate", async () => {
  const { exports, requests, waitAction } = loadCategoriesModule();
  const form = exports.CategoryDuplicateForm({
    source: makeCategory({ category_code: "CS", display_name: "Кассеты" }),
    admin: true,
    onCreated: () => {},
    onCancel: () => {},
  });

  const data = new FormData();
  data.set("category_code", "CS_CHROME");
  data.set("display_name", "Кассеты хром");
  data.set("sku_code", "CH");
  form.props.onSubmit(data);
  await waitAction();

  const req = requests.at(-1);
  assert.equal(req.path, "/categories/CS/duplicate");
  assert.equal(req.method, "POST");
  assert.deepEqual({ ...req.body }, {
    category_code: "CS_CHROME",
    display_name: "Кассеты хром",
    sku_code: "CH",
  });
});

test("toggling category status sends PATCH /categories/{code}/status and non-admin hides controls", async () => {
  const { exports, requests, waitAction } = loadCategoriesModule();
  const adminForm = exports.CategoryForm({
    category: makeCategory({ category_code: "VN", is_active: true }),
    admin: true,
    onSaved: () => {},
    onDuplicate: () => {},
  });
  const toggleBtn = [...elements(adminForm)].find(
    ({ type, props }) => type === "button" && textContent(props.children).includes("Отключить категорию"),
  );
  assert.ok(toggleBtn, "disable button must be rendered for admin");
  toggleBtn.props.onClick();
  await waitAction();

  assert.equal(requests.at(-1).path, "/categories/VN/status");
  assert.equal(requests.at(-1).method, "PATCH");
  assert.deepEqual({ ...requests.at(-1).body }, { is_active: false });

  const managerForm = exports.CategoryForm({
    category: makeCategory({ category_code: "VN", is_active: true }),
    admin: false,
    onSaved: () => {},
    onDuplicate: () => {},
  });
  const managerToggle = [...elements(managerForm)].find(
    ({ type, props }) => type === "button" && textContent(props.children).includes("Отключить категорию"),
  );
  assert.equal(managerToggle, undefined, "disable button must not be rendered for non-admin");
});

test("mergeSkuFormats preserves SKU overrides of disabled categories hidden from the form", () => {
  const react = require("react");
  const mod = loadTsModule("../src/settings/AccountSkuFormats.tsx", {
    react,
    "./shared": {
      Field: () => null,
      Panel: () => null,
      textValue: (data, field) => String(data.get(field) ?? ""),
    },
  });
  const data = new FormData();
  data.set("BK.sku_code", "BK");
  data.set("BK.sku_shop_separator", "-");
  data.set("BK.sku_number_separator", "");

  const visibleCategories = [makeCategory({ category_code: "BK", sku_code: "BK" })];
  const savedOverrides = {
    BK: { sku_code: "BK" },
    CS: { sku_code: "MC", sku_shop_separator: "_", annotation_use_br: true },
  };
  const otherOverrides = { CS: { annotation_use_br: true } };

  const merged = mod.mergeSkuFormats(data, visibleCategories, otherOverrides, savedOverrides);
  assert.deepEqual({ ...merged.CS }, {
    annotation_use_br: true,
    sku_code: "MC",
    sku_shop_separator: "_",
  });
  assert.deepEqual({ ...merged.BK }, {
    sku_code: "BK",
    sku_shop_separator: "-",
  });
});

function makeItem(overrides = {}) {
  return {
    id: "item-1",
    version: 1,
    category_code: "VN",
    title: "Пластинка 1975",
    base_title: "Пластинка 1975",
    price: 904,
    old_price: null,
    length_mm: null,
    width_mm: null,
    height_mm: null,
    weight_g: null,
    dimensions_include_packaging: false,
    is_bundle: false,
    bundle_count: 1,
    defect_chips_json: [],
    defect_notes: null,
    has_defect: false,
    annotation_plot: null,
    annotation_final: null,
    extra_attributes_json: {},
    review_confirmed: false,
    stock_status: "in_stock",
    storage_location: "ozon_warehouse",
    hall_external_id: null,
    created_by: 1,
    created_at: "2026-12-21T12:00:00Z",
    updated_at: "2026-12-21T12:00:00Z",
    shift_activity_at: "2026-12-21T12:00:00Z",
    deleted_at: null,
    workflow_status: "draft",
    publishing: false,
    manual_locks_json: [],
    field_meta_json: {},
    book_details: null,
    listings: [{
      account_id: 1,
      ozon_status: "draft",
      offer_id: null,
      ozon_product_id: null,
      price_quarantine: false,
      restore_stage: "none",
      pending_offer_id: null,
      last_task_id: null,
      can_poll: false,
      publication_error: null,
      error_field: null,
      error_details: null,
      publication_warning: null,
      can_fallback: false,
      observed_price: null,
    }],
    photos: [],
    photos_hash: "hash",
    ...overrides,
  };
}

test("Workspace hides clone button for items in disabled categories while keeping card accessible", () => {
  const react = require("react");
  const vnItem = makeItem({ id: "vn-1", category_code: "VN", title: "Старая пластинка" });
  const bkItem = makeItem({ id: "bk-1", category_code: "BK", title: "Активная книга" });
  let stateCall = 0;
  const mockReact = {
    ...react,
    useEffect: () => {},
    useRef: (initial) => ({ current: initial }),
    useState: (initial) => {
      stateCall += 1;
      // 2nd useState in Workspace is `rows`
      if (stateCall === 2) return [[vnItem, bkItem], () => {}];
      return [typeof initial === "function" ? initial() : initial, () => {}];
    },
  };
  const mod = loadTsModule("../src/workspace/Workspace.tsx", {
    react: mockReact,
    "../intake/draftStorage": { newDraftId: () => "draft-1" },
    "./eligibility": { eligible: () => false },
    "./ReviewCard": { ReviewCard: () => null },
    "./presentation": { coverPhoto: () => null, photoUrl: () => null, statuses: { draft: "Черновик" } },
    "./review": { asNames: () => [], errorText: (e) => String(e), workspaceRequest: async () => [] },
  });

  const tree = mod.Workspace({
    account: { id: 1, name: "TS", code: "TS", profile_overrides_json: {} },
    accounts: [{ id: 1, name: "TS", code: "TS", profile_overrides_json: {} }],
    categories: [
      makeCategory({ category_code: "BK", display_name: "Книги", is_active: true }),
      makeCategory({ category_code: "VN", display_name: "Винил", is_active: false }),
    ],
    employeeId: 1,
    reviewRef: { current: null },
    onOpen: () => {},
    onMoved: () => {},
    onClose: () => {},
  });

  const listItems = [...elements(tree)].filter(({ type }) => type === "li");
  assert.equal(listItems.length, 2);

  const vnRow = listItems.find((li) => textContent(li).includes("Старая пластинка"));
  const bkRow = listItems.find((li) => textContent(li).includes("Активная книга"));
  assert.ok(vnRow, "disabled-category item must remain visible in the list");
  assert.ok(bkRow, "active-category item must remain visible in the list");

  const vnClone = [...elements(vnRow)].find(({ type }) => typeof type === "function" && type.name === "CloneButton");
  const bkClone = [...elements(bkRow)].find(({ type }) => typeof type === "function" && type.name === "CloneButton");
  assert.equal(vnClone, undefined, "CloneButton must be hidden for disabled-category item in Workspace list");
  assert.ok(bkClone, "CloneButton must remain visible for active-category item in Workspace list");
});

test("ReviewCard hides clone control when the card belongs to a disabled category", () => {
  const react = require("react");
  const renderCard = (categoryCode, categories) => {
    const item = makeItem({ id: "card-1", category_code: categoryCode });
    let cloneCalled = false;
    const mockReact = {
      ...react,
      useEffect: () => {},
      useRef: (initial) => ({ current: initial }),
      useState: (initial) => [typeof initial === "function" ? initial() : initial, () => {}],
    };
    const mod = loadTsModule("../src/workspace/ReviewCard.tsx", {
      react: mockReact,
      "../settings/shared": { Field: ({ children }) => ({ type: "div", props: { children } }), request: async () => [] },
      "./Publication": { Publication: () => null },
      "./DictionaryField": { DictionaryField: () => null },
      "./presentation": { coverPhoto: () => null, photoUrl: () => null, statuses: { draft: "Черновик" } },
      "./eligibility": { collectUploadBlockers: () => [] },
      "./titleDefect": { applyDefectMarker: (t) => t, defectMarkerLabel: () => "", hasDefectMarker: () => false },
      "./review": {
        asNames: () => [],
        errorText: (e) => String(e),
        publicationInFlight: () => false,
        WorkspaceError: Error,
        workspaceRequest: async () => ({ items: [] }),
        useReview: () => ({
          item,
          loading: false,
          saving: false,
          checking: false,
          pending: null,
          loadError: "",
          saveError: "",
          storageError: false,
          conflict: false,
          checkError: "",
          value: (name) => (name === "category_code" ? item.category_code : item[name] ?? null),
          update: () => {},
          run: async (fn) => fn(),
          load: () => {},
          retry: () => {},
          verify: async () => {},
          select: () => {},
          refreshAfterJob: async () => {},
          latest: () => item,
        }),
      },
    });

    mod.ReviewCard({
      id: item.id,
      account: { id: 1, name: "TS", code: "TS", profile_overrides_json: {} },
      accounts: [{ id: 1, name: "TS", code: "TS", profile_overrides_json: {} }],
      categories,
      employeeId: 1,
      reviewRef: { current: null },
      onBack: () => {},
      onOpen: () => {},
      onMoved: () => {},
      onClone: () => { cloneCalled = true; return { type: "button", props: { children: "Создать похожую" } }; },
      onTrash: () => {},
    });
    return cloneCalled;
  };

  const categories = [
    makeCategory({ category_code: "BK", display_name: "Книги", is_active: true }),
    makeCategory({ category_code: "VN", display_name: "Винил", is_active: false }),
  ];

  assert.equal(renderCard("VN", categories), false, "ReviewCard must not render clone button for disabled category");
  assert.equal(renderCard("BK", categories), true, "ReviewCard must render clone button for active category");
});

test("ReviewCard canResolve matches target calculation for range-only and subtype-only categories", () => {
  const react = require("react");
  const inspectCard = (item, categories) => {
    let capturedCanResolve;
    let publicationProps;
    const mockReact = {
      ...react,
      useEffect: () => {},
      useRef: (initial) => ({ current: initial }),
      useState: (initial) => [typeof initial === "function" ? initial() : initial, () => {}],
    };
    const mod = loadTsModule("../src/workspace/ReviewCard.tsx", {
      react: mockReact,
      "../settings/shared": { Field: ({ children }) => ({ type: "div", props: { children } }), request: async () => [] },
      "./Publication": {
        Publication: (props) => {
          publicationProps = props;
          return null;
        },
      },
      "./DictionaryField": { DictionaryField: () => null },
      "./presentation": { coverPhoto: () => null, photoUrl: () => null, statuses: { draft: "Черновик" } },
      "./eligibility": { collectUploadBlockers: () => [] },
      "./titleDefect": { applyDefectMarker: (t) => t, defectMarkerLabel: () => "", hasDefectMarker: () => false },
      "./review": {
        asNames: () => [],
        errorText: (e) => String(e),
        publicationInFlight: () => false,
        WorkspaceError: Error,
        workspaceRequest: async () => ({ items: [] }),
        useReview: (_id, _accountId, _employeeId, _reviewRef, canResolve) => {
          capturedCanResolve = canResolve;
          return {
            item,
            loading: false,
            saving: false,
            checking: false,
            pending: null,
            loadError: "",
            saveError: "",
            storageError: false,
            conflict: false,
            checkError: "",
            value: (name) => {
              if (name.startsWith("extra_attributes_json.")) return item.extra_attributes_json?.[name.slice(22)];
              if (name === "year") return item.book_details?.year ?? null;
              return item[name] ?? null;
            },
            update: () => {},
            run: async (fn) => fn(),
            load: () => {},
            retry: () => {},
            verify: async () => {},
            select: () => {},
            refreshAfterJob: async () => {},
            latest: () => item,
          };
        },
      },
    });

    const tree = mod.ReviewCard({
      id: item.id,
      account: { id: 1, name: "TS", code: "TS", profile_overrides_json: {} },
      accounts: [{ id: 1, name: "TS", code: "TS", profile_overrides_json: {} }],
      categories,
      employeeId: 1,
      reviewRef: { current: null },
      onBack: () => {},
      onOpen: () => {},
      onMoved: () => {},
      onClone: () => null,
      onTrash: () => {},
    });
    const pubNode = [...elements(tree)].find(({ type }) => typeof type === "function" && type.name === "Publication");
    if (pubNode) publicationProps = pubNode.props;
    return { canResolve: capturedCanResolve(item), unboundCategory: publicationProps?.unboundCategory };
  };

  const rangeOnlyCategory = makeCategory({
    category_code: "RANGED",
    display_name: "По годам",
    ozon_category_id: null,
    ozon_type_id: null,
    epoch_rules_json: {
      ranges: [{ min_year: 1900, max_year: 1950, ozon_category_id: 17028922, ozon_type_id: 92989 }],
    },
    subtype_profiles_json: {},
  });
  const subtypeOnlyCategory = makeCategory({
    category_code: "SUBTYPED",
    display_name: "По подтипам",
    ozon_category_id: null,
    ozon_type_id: null,
    epoch_rules_json: { ranges: [] },
    subtype_profiles_json: {
      special: { ozon_category_id: 17028922, ozon_type_id: 92989 },
    },
  });
  const categories = [rangeOnlyCategory, subtypeOnlyCategory];

  const outOfRange = inspectCard(
    makeItem({ category_code: "RANGED", book_details: { year: 1980 } }),
    categories,
  );
  assert.equal(outOfRange.unboundCategory, true);
  assert.equal(outOfRange.canResolve, false, "canResolve must be false when year is outside epoch ranges and no default/base target exists");

  const noYear = inspectCard(
    makeItem({ category_code: "RANGED", book_details: null }),
    categories,
  );
  assert.equal(noYear.unboundCategory, true);
  assert.equal(noYear.canResolve, false, "canResolve must be false when year is unset and no default/base target exists");

  const inRange = inspectCard(
    makeItem({ category_code: "RANGED", book_details: { year: 1925 } }),
    categories,
  );
  assert.equal(inRange.unboundCategory, false);
  assert.equal(inRange.canResolve, true, "canResolve must be true when year matches an epoch range");

  const noSubtype = inspectCard(
    makeItem({ category_code: "SUBTYPED", extra_attributes_json: {} }),
    categories,
  );
  assert.equal(noSubtype.unboundCategory, true);
  assert.equal(noSubtype.canResolve, false, "canResolve must be false when subtype is unset and no default/base target exists");

  const withSubtype = inspectCard(
    makeItem({ category_code: "SUBTYPED", extra_attributes_json: { subtype: "special" } }),
    categories,
  );
  assert.equal(withSubtype.unboundCategory, false);
  assert.equal(withSubtype.canResolve, true, "canResolve must be true when selected subtype matches subtype_profiles_json");
});
