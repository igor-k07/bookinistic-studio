const { test } = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { runInNewContext } = require("node:vm");
const ts = require("typescript");

const source = readFileSync(join(__dirname, "../src/workspace/titleDefect.ts"), "utf8");
const ctx = { exports: {} };
runInNewContext(ts.transpileModule(source, { compilerOptions: {
  module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
} }).outputText, ctx);
const { applyDefectMarker, hasDefectMarker } = ctx.exports;

test("applyDefectMarker supports prefix and suffix positions without duplicates", () => {
  const prefixRules = { defect_suffix: "(Дефект)", defect_position: "prefix" };
  const suffixRules = { defect_suffix: "(Дефект)", defect_position: "suffix" };

  assert.equal(applyDefectMarker("Мастер и Маргарита", true, prefixRules), "(Дефект) Мастер и Маргарита");
  assert.equal(applyDefectMarker("(Дефект) Мастер и Маргарита", true, prefixRules), "(Дефект) Мастер и Маргарита");
  assert.equal(applyDefectMarker("Мастер и Маргарита (дефект)", true, prefixRules), "(Дефект) Мастер и Маргарита");
  assert.equal(applyDefectMarker("(Дефект) Мастер и Маргарита", false, prefixRules), "Мастер и Маргарита");
  assert.equal(applyDefectMarker("(Дефект) Мастер и Маргарита", true, suffixRules), "Мастер и Маргарита (Дефект)");
  assert.equal(applyDefectMarker("Книга", true, {}), "Книга (дефект)");
  assert.equal(hasDefectMarker("(Дефект) Книга", prefixRules), true);
  assert.equal(hasDefectMarker("Книга", prefixRules), false);
});

