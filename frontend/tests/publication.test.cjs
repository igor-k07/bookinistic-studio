const { test } = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { runInNewContext } = require("node:vm");
const ts = require("typescript");

const source = readFileSync(join(__dirname, "../src/workspace/eligibility.ts"), "utf8");
const ctx = { exports: {} };
runInNewContext(ts.transpileModule(source, { compilerOptions: {
  module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
} }).outputText, ctx);
const { eligible, canCheckPhotos, sharpChange } = ctx.exports;
const item = {
  title: "Сборник", price: 504, length_mm: 100, width_mm: 90, height_mm: 25, weight_g: 80,
  listings: [{ ozon_status: "draft", restore_stage: "none" }],
  field_meta_json: { dictionaries: { status: "green" } },
};

test("selection requires a checked card and never includes red or occupied cards", () => {
  assert.ok(eligible(item));
  assert.ok(!eligible({ ...item, field_meta_json: {} }));
  assert.ok(!eligible({ ...item, publishing: true }));
  assert.ok(!eligible({ ...item, field_meta_json: { ...item.field_meta_json, restoration: {} } }));
  for (const status of ["yellow", "red"]) {
    const warned = { ...item, field_meta_json: { ...item.field_meta_json, title: { status } } };
    assert.ok(!eligible(warned));
    assert.equal(eligible({ ...warned, review_confirmed: true }), status === "yellow");
  }
});

test("photo check is hidden during publication and returns after final confirmation", () => {
  const active = { ...item, workflow_status: "ozon_needs_photos",
    listings: [{ ozon_status: "active", ozon_product_id: 1, restore_stage: "none" }] };
  assert.ok(canCheckPhotos(active));
  assert.ok(!canCheckPhotos({ ...active, publishing: true }));
  assert.ok(!canCheckPhotos({ ...active, listings: [{ ...active.listings[0], can_poll: true }] }));
  assert.ok(!canCheckPhotos({ ...active, workflow_status: "ready" }));
});

test("price hint uses the configured boundary in both directions", () => {
  assert.ok(sharpChange(200, 300, 50));
  assert.ok(sharpChange(200, 100, 50));
  assert.ok(!sharpChange(200, 300, 51));
  assert.ok(!sharpChange(0, 300, 50));
});
