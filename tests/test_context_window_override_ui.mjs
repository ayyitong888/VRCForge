import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const read = (relative) => readFile(path.join(root, relative), "utf8");

test("both model settings panels share exact window editing and keep the default work budget out of the provider ceiling", async () => {
  const [settings, oauth, editor, hook, app, api] = await Promise.all([
    read("src/components/settings/provider-settings.tsx"),
    read("src/features/chatgpt-oauth/settings.tsx"),
    read("src/components/settings/model-context-window-setting.tsx"),
    read("src/features/providers/use-provider-settings.ts"),
    read("src/App.tsx"),
    read("src/lib/api/app.ts"),
  ]);

  assert.match(settings, /<ModelContextWindowSetting /);
  assert.match(oauth, /<ModelContextWindowSetting /);
  assert.match(editor, /inputMode="numeric"/);
  assert.doesNotMatch(editor, /type="(?:range|number)"|maxLength=/);
  assert.doesNotMatch(hook, /context_window:/);
  assert.match(api, /function updateModelContextWindow\(endpoint: string, provider: string, model: string, contextWindow: string \| null\)/);
  assert.match(api, /"fetch_model_context_window"/);
  assert.match(api, /"update_model_context_window"/);
  assert.match(app, /contextWindowSource === "default"\s*\? undefined : apiConfig\?\.effectiveContextWindow/);
});

test("the dedicated vision description does not assume DeepSeek lacks vision", async () => {
  const zh = await read("src/locales/zh-CN.json");
  assert.doesNotMatch(zh, /主模型无法识图（如 DeepSeek）/);
});
