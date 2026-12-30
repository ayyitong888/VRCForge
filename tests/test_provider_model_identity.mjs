import assert from "node:assert/strict";
import { createRequire } from "node:module";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { build } from "esbuild";

const bundle = await build({
  stdin: { contents: [
    'export * as context from "./src/lib/context-compaction";',
    'export * as info from "./src/lib/conversation-utils";',
    'export { usePredictionModelPreferences } from "./src/features/providers/use-prediction-model-preferences";',
  ].join("\n"), resolveDir: process.cwd() },
  bundle: true, platform: "node", format: "cjs", write: false, external: ["react"],
});
const mod = { exports: {} };
new Function("module", "require", bundle.outputFiles[0].text)(mod, createRequire(import.meta.url));
const { context, info, usePredictionModelPreferences } = mod.exports;

test("Gemini and Vertex keep distinct context scopes and usage", () => {
  assert.equal(context.normalizeContextProvider("gemini"), "gemini");
  assert.equal(context.normalizeContextProvider("vertexai"), "vertexai");
  const model = "projects/demo/locations/us-central1/publishers/google/models/gemini-3-pro";
  assert.equal(context.contextUsageMatchesModel({ provider: "vertexai", model }, "gemini", model), false);
  assert.equal(context.contextUsageMatchesModel({ provider: "gemini", model }, "gemini", model), true);
  assert.equal(context.contextUsageMatchesModel({ provider: "gemini", model: "gemini-3-pro" }, "gemini", model), false,
    "usage without the complete model ID cannot be attributed safely");
  assert.equal(context.contextUsageMatchesModel({ provider: "gemini", model: "projects/b/locations/us-central1/models/gemini-3-pro" },
    "gemini", "projects/a/locations/us-central1/models/gemini-3-pro"), false, "same-tail full IDs do not share usage");
});

test("full model IDs select exact metadata and ambiguous suffixes stay unknown", () => {
  const first = "projects/a/locations/us-central1/models/gemini-3-pro";
  const second = "projects/b/locations/us-central1/models/gemini-3-pro";
  const models = [{ id: first, contextWindow: 1 }, { id: second, contextWindow: 2 }];
  assert.equal(info.findProviderModelInfo(models, second), models[1]);
  assert.equal(info.findProviderModelInfo([models[0]], second), undefined);
  assert.equal(info.findProviderModelInfo([models[0]], first.replace("/a/", "/A/")), undefined);
  assert.equal(context.contextUsageMatchesModel({ provider: "custom-gemini", model: first }, "gemini", first), false);
  const usage = { provider: "vertexai", model: first, contextLimit: 555, lastInputTokens: 30, exact: true };
  const chat = { contextUsageCache: usage, compaction: { ...usage, status: "applied", afterTokens: 80 } };
  assert.equal(info.buildChatContextUsage(usage, chat, "vertexai", second, undefined, String), undefined);
  assert.equal(info.findProviderModelInfo(models, "gemini-3-pro"), undefined);
  assert.equal(info.findProviderModelInfo([{ id: first }], "gemini-3-pro").id, first);
});

function readPreferences(provider, url, protocol = "auto") {
  let prefs;
  function ReadSettings() {
    prefs = usePredictionModelPreferences(provider, "saved", url, protocol);
    return null;
  }
  renderToStaticMarkup(createElement(ReadSettings));
  return prefs;
}

test("prediction settings persist per actual provider and public endpoint, preserving low", () => {
  const store = new Map([["vrcforge_input_prediction_models", JSON.stringify({ gemini: "legacy-shared" })]]);
  globalThis.window = { localStorage: { getItem: key => store.get(key), setItem: (key, value) => store.set(key, value) } };
  const gemini = url => readPreferences("gemini", url);
  const vertex = region => readPreferences("vertexai", "project=demo;location=" + region);
  const a = "https://api.example/A";
  const b = "https://api.example/a";
  try {
    assert.equal(gemini(a).effectiveInputPredictionModel, "saved");
    gemini("https://user:secret@API.example/A/?key=secret#secret").onSaveInputPredictionModel("model-a");
    gemini(a).onInputPredictionReasoningChange("low");
    gemini(b).onSaveInputPredictionModel("model-b");
    vertex("asia-east1").onSaveInputPredictionModel("model-v");
    vertex("asia-east1").onInputPredictionReasoningChange("medium");
    assert.equal(gemini(a).effectiveInputPredictionModel, "model-a");
    assert.equal(gemini(a).inputPredictionReasoningEffort, "low");
    assert.equal(gemini(b).effectiveInputPredictionModel, "model-b");
    assert.equal(gemini(b).inputPredictionReasoningEffort, "");
    assert.equal(readPreferences("vertexai", a).effectiveInputPredictionModel, "saved");
    assert.equal(readPreferences("gemini", a, "generate_content").effectiveInputPredictionModel, "saved");
    assert.equal(vertex("asia-east1").inputPredictionReasoningEffort, "medium");
    assert.equal(vertex("us-central1").effectiveInputPredictionModel, "saved");
    assert.doesNotMatch([...store.values()].join(" "), /secret/);
  } finally {
    delete globalThis.window;
  }
});
