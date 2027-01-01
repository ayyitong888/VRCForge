import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { mockIPC, clearMocks } from "@tauri-apps/api/mocks";
import { build } from "esbuild";

const { outputFiles } = await build({
  entryPoints: ["src/lib/api/app.ts"], bundle: true, write: false, format: "esm",
});
const api = await import(`data:text/javascript;base64,${Buffer.from(outputFiles[0].contents).toString("base64")}`);

test("desktop model capacity and provider preferences use separate IPC requests with exact values", async () => {
  const calls = [];
  globalThis.window = {};
  try {
    mockIPC((command, { request }) => {
      calls.push([command, request]);
      return { ok: true };
    });
    const endpoint = "http://fixture.invalid";
    const model = { provider: "custom", model: "team/deployment + 1" };
    const exact = "90071992547409931231";
    await api.fetchModelContextWindow(endpoint, model.provider, model.model);
    await api.updateModelContextWindow(endpoint, model.provider, model.model, exact);
    await api.updateModelContextWindow(endpoint, model.provider, model.model, null);
    const route = { ...model, api_type: "responses" };
    await api.fetchReasoningVariants(endpoint, route);
    await api.testProviderCapability(endpoint, { ...route, capability: "text", thinking_level: "high" });
    await api.updateApiConfig(endpoint, { ...route, api_key: "", thinking_level: "" });
    assert.deepEqual(calls, [
      ["fetch_model_context_window", { ...model, timeoutMs: 10000 }],
      ["update_model_context_window", { ...model, contextWindow: exact, timeoutMs: 30000 }],
      ["update_model_context_window", { ...model, contextWindow: null, timeoutMs: 30000 }],
      ["fetch_reasoning_variants", { ...route, timeoutMs: 10000 }],
      ["test_provider_capability", { ...route, capability: "text", thinking_level: "high", timeoutMs: 30000 }],
      ["update_api_config", { ...route, api_key: "", thinking_level: "", timeoutMs: 30000 }],
    ]);
  } finally {
    clearMocks();
    delete globalThis.window;
  }
});

test("the dedicated vision description does not assume DeepSeek lacks vision", async () => {
  const zh = JSON.parse(await readFile(new URL("../src/locales/zh-CN.json", import.meta.url), "utf8"));
  assert.doesNotMatch(zh.settings.visionProfileDesc, /主模型无法识图（如 DeepSeek）/);
});
