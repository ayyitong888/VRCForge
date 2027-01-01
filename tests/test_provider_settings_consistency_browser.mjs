import assert from "node:assert/strict";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { build } from "esbuild";

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const saved = {
  provider: "deepseek", configured: true, apiKeyPresent: true, base_url: "https://api.deepseek.com",
  model: "deepseek-v4-pro", api_type: "responses", resolvedApiType: "responses",
};
let savedVision;
let catalog = [{ id: "deepseek-v4-pro", contextWindow: 1048576, modelContextWindow: 1000000 }, { id: "deepseek-chat" }];
let pendingCatalog;
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import React, { useEffect, useState } from "react";
    import { createRoot } from "react-dom/client";
    import { initializeI18n } from "./src/i18n";
    import { ProviderSetup, VisionProfileSetup } from "./src/components/settings/provider-settings";
    import { ChatGptOAuthSettings } from "./src/features/chatgpt-oauth/settings";
    import { useProviderSettings } from "./src/features/providers/use-provider-settings";

    function Fixture() {
      const [apiConfig, setApiConfig] = useState(${JSON.stringify(saved)});
      const [visionConfig, setVisionConfig] = useState();
      const refresh = async () => {
        const payload = await (await fetch("/fixture-config")).json();
        setApiConfig(payload.apiConfig);
        setVisionConfig(payload.visionConfig);
      };
      useEffect(() => { void refresh(); }, []);
      const { editor: h } = useProviderSettings({
        endpoint: location.origin, runtimeConnected: true, apiConfig, visionConfig, startRuntime: async () => location.origin,
        refresh, setError: console.error,
      });
      return <>
        <section id="picker"><ProviderSetup {...h.api} provider="chatgpt" providerPickerOnly /></section>
        <section id="api"><ProviderSetup {...h.api} endpoint={location.origin} runtimeConnected /></section>
        <section id="oauth"><ChatGptOAuthSettings {...h.oauth} endpoint={location.origin} runtimeConnected developerOptionsEnabled={false} /></section>
        <section id="vision"><VisionProfileSetup {...h.vision} runtimeConnected /></section>
      </>;
    }
    void initializeI18n().then(() => createRoot(document.getElementById("root")).render(<Fixture />));
  ` },
  bundle: true, write: false, format: "iife", define: { "process.env.NODE_ENV": '"test"' },
});

const writes = [];
const probes = [];
const variants = [];
let options = [];
const capacityWrites = [];
const modelOverrides = new Map();
const chatgptFixture = { accounts: [{ id: "fixture-account", label: "Fixture", email: "", connected: true }],
  activeAccountId: "fixture-account", activeModel: "gpt-fixture", pending: false, error: "" };
const sendJson = (res, value) => {
  res.setHeader("Content-Type", "application/json");
  res.end(JSON.stringify(value));
};
const server = createServer(async (req, res) => {
  const url = new URL(req.url, "http://127.0.0.1");
  if (req.url === "/") {
    res.end('<!doctype html><div id="root"></div><script src="/fixture.js"></script>');
  } else if (req.url === "/fixture.js") {
    res.setHeader("Content-Type", "text/javascript");
    res.end(bundle.outputFiles[0].text);
  } else if (req.url === "/fixture-config") {
    sendJson(res, { apiConfig: saved, visionConfig: savedVision });
  } else if (req.url === "/api/app/provider/test") {
    let body = "";
    for await (const chunk of req) body += chunk;
    const probe = JSON.parse(body);
    probes.push(probe);
    sendJson(res, { ok: true, capability: probe.capability, status: "passed", message: "fixture",
      recommendedModel: "different-model",
      attempts: [{ model: probe.model, apiType: "responses", status: "rejected" },
        { model: probe.model, apiType: "chat_completions", status: "passed" }] });
  } else if (req.url === "/api/models") {
    if (pendingCatalog) await pendingCatalog.promise;
    sendJson(res, {
      provider: saved.provider, baseUrl: saved.base_url,
      models: catalog,
    });
  } else if (req.url === "/api/app/provider/reasoning-variants") {
    let body = "";
    for await (const chunk of req) body += chunk;
    variants.push(JSON.parse(body));
    sendJson(res, { variants: options });
  } else if (req.url === "/api/chatgpt/status") {
    sendJson(res, chatgptFixture);
  } else if (req.url === "/api/chatgpt/models") {
    sendJson(res, { models: [{ id: "gpt-fixture", name: "GPT fixture" }] });
  } else if (url.pathname === "/api/app/models/context-window") {
    let provider = url.searchParams.get("provider");
    let model = url.searchParams.get("model");
    if (req.method === "PUT") {
      let raw = "";
      for await (const part of req) raw += part;
      const payload = JSON.parse(raw);
      ({ provider, model } = payload);
      capacityWrites.push(payload);
      modelOverrides.set(`${provider}:${model}`, payload.contextWindow);
    }
    const userContextWindow = modelOverrides.get(`${provider}:${model}`) ?? null;
    const official = null;
    sendJson(res, { provider, model, contextWindow: userContextWindow ?? official ?? "128000",
      contextWindowSource: userContextWindow ? "user" : official ? "official" : "default", userContextWindow });
  } else if (req.url === "/api/config/vertex-account") {
    let raw = "";
    for await (const part of req) raw += part;
    const body = JSON.parse(raw);
    if (body.action === "import" && body.serviceAccountJson === "{") {
      res.writeHead(400).end("{}");
      return;
    }
    saved.vertexAccount = body.action === "clear"
      ? { configured: false, projectId: "", credentialFingerprint: "" }
      : { configured: true, projectId: JSON.parse(body.serviceAccountJson).project_id, credentialFingerprint: "fixture" };
    sendJson(res, saved.vertexAccount);
  } else if (req.url === "/api/config" || req.url === "/api/config/vision") {
    let raw = "";
    for await (const part of req) raw += part;
    const payload = JSON.parse(raw);
    writes.push([req.url, payload]);
    if (req.url === "/api/config") {
      Object.assign(saved, payload, { resolvedApiType: payload.api_type });
    } else {
      savedVision = {
        provider: payload.provider, base_url: payload.base_url, model: payload.model ?? "",
        enabled: payload.enabled, apiKeyPresent: Boolean(payload.api_key || savedVision?.apiKeyPresent),
      };
    }
    sendJson(res, { ok: true });
  } else {
    res.writeHead(404).end();
  }
});
await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
let browser;
try {
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage({ locale: "en-US" });
  page.setDefaultTimeout(6500);
  await page.goto(`http://127.0.0.1:${server.address().port}/`);
  const api = page.locator("#api");
  for (const selector of ["#picker", "#api", "#vision"]) {
    const picker = page.locator(selector).getByRole("combobox").first();
    await picker.click();
    await page.getByRole("option", { name: "DeepSeek", exact: true }).waitFor();
    assert.equal(await page.getByRole("option", { name: "ChatGPT", exact: true }).count(), selector === "#vision" ? 0 : 1);
    await page.keyboard.press("Escape");
  }
  const capacity = api.getByRole("textbox", { name: "Context window in tokens" });
  const apiSaveWindow = api.getByRole("button", { name: "Save context window" });
  const apiResetWindow = api.getByRole("button", { name: "Restore automatic window" });
  await api.getByText("1048576 tokens (provider capacity)", { exact: true }).waitFor({ timeout: 3500 });
  assert.equal(await capacity.inputValue(), "1048576", "official values retain exact tokens");
  await capacity.fill("90071992547409931231");
  await apiSaveWindow.click();
  await api.getByText("90071992547409931231 tokens (user setting)", { exact: true }).waitFor();
  assert.deepEqual(capacityWrites[0], { provider: "deepseek", model: "deepseek-v4-pro", contextWindow: "90071992547409931231" });
  assert.equal(writes.length, 0, "saving capacity does not save provider credentials");
  const protocol = api.getByRole("combobox", { name: /API type/i });
  await api.getByText("Preferred protocol for saved settings: Responses", { exact: true }).waitFor();
  assert.equal(await protocol.getAttribute("value"), "responses");
  const model = api.locator('[data-onboarding-provider="model"]').getByRole("combobox");
  const auto = api.getByRole("checkbox", { name: "Automatically negotiate protocol" });
  await auto.check();
  assert.equal(await protocol.getAttribute("value"), "auto");
  assert.equal(await model.getAttribute("value"), "deepseek-v4-pro");
  await auto.uncheck();
  assert.equal(await protocol.getAttribute("value"), "responses");
  await model.click();
  assert.equal(await page.getByRole("option", { name: "deepseek-auto", exact: true }).count(), 0);
  await page.getByRole("option", { name: "deepseek-chat" }).click();
  assert.equal(await protocol.getAttribute("value"), "responses", "changing to another supported model preserves the pinned protocol");
  await protocol.click();
  await page.getByRole("option", { name: "Chat Completions", exact: true }).click();
  assert.equal(await protocol.getAttribute("value"), "chat_completions");
  await api.getByText("128000 tokens (default work budget)", { exact: true }).waitFor();
  assert.equal(await apiResetWindow.isDisabled(), true, "a different model has no override to clear");
  await model.click();
  await page.getByRole("option", { name: "deepseek-v4-pro" }).click();
  await api.getByText("90071992547409931231 tokens (user setting)", { exact: true }).waitFor();
  await apiResetWindow.click();
  await api.getByText("1048576 tokens (provider capacity)", { exact: true }).waitFor();
  assert.deepEqual(capacityWrites[1], { provider: "deepseek", model: "deepseek-v4-pro", contextWindow: null });
  await model.click();
  await page.getByRole("option", { name: "deepseek-chat" }).click();
  await api.locator('button[type="submit"]').click();
  await api.getByText("Preferred protocol for saved settings: Chat Completions", { exact: true }).waitFor();
  assert.equal(writes[0][1].api_type, "chat_completions");
  assert.equal(Object.hasOwn(writes[0][1], "context_window"), false, "routing edits do not rewrite capacity");

  const oauth = page.locator("#oauth");
  const oauthCapacity = oauth.getByRole("textbox", { name: "Context window in tokens" });
  const oauthSaveWindow = oauth.getByRole("button", { name: "Save context window" });
  await oauth.getByText("128000 tokens (default work budget)", { exact: true }).waitFor();
  for (const field of [capacity, oauthCapacity]) {
    assert.equal(await field.getAttribute("inputmode"), "numeric");
    assert.equal(await field.evaluate(input => input.type), "text");
    assert.equal(await field.getAttribute("maxlength"), null);
  }
  for (const bad of ["0", "-1", "1.25", "1e4"]) {
    await oauthCapacity.fill(bad);
    assert.equal(await oauthSaveWindow.isDisabled(), true);
  }
  await oauthCapacity.fill("1");
  await oauthCapacity.press("Enter");
  await oauth.getByText("1 tokens (user setting)", { exact: true }).waitFor();
  assert.deepEqual(capacityWrites[2], { provider: "chatgpt", model: "gpt-fixture", contextWindow: "1" });
  await oauth.getByRole("button", { name: "Restore automatic window" }).click();
  await oauth.getByText("128000 tokens (default work budget)", { exact: true }).waitFor();
  assert.deepEqual(capacityWrites[3], { provider: "chatgpt", model: "gpt-fixture", contextWindow: null });

  const vision = page.locator("#vision");
  const toggle = vision.getByRole("checkbox");
  const saveVision = async () => {
    const response = page.waitForResponse((item) => item.url().endsWith("/api/config/vision") && item.request().method() === "POST");
    await vision.locator('button[type="submit"]').click();
    assert.equal((await response).ok(), true);
  };
  assert.equal(await toggle.isDisabled(), true);
  await vision.getByRole("combobox").click();
  await page.getByRole("option", { name: "DeepSeek" }).click();
  const visionModel = vision.getByRole("textbox", { name: "Model", exact: true });
  const visionBaseUrl = vision.getByRole("textbox", { name: "Base URL", exact: true });
  await visionModel.waitFor();
  assert.equal(await visionModel.inputValue(), "");
  assert.equal(await toggle.isDisabled(), true);
  await vision.locator('input[type="password"]').fill("fixture-vision-key");
  await visionBaseUrl.fill("http://127.0.0.1:9/vision");
  await saveVision();
  assert.deepEqual(writes[1], ["/api/config/vision", {
    provider: "deepseek", api_key: "fixture-vision-key", base_url: "http://127.0.0.1:9/vision", enabled: false,
  }]);
  await page.reload();
  await visionModel.waitFor();
  assert.equal(await visionModel.inputValue(), "");
  assert.equal(await visionBaseUrl.inputValue(), "http://127.0.0.1:9/vision");
  assert.equal(await toggle.isChecked(), false);
  assert.equal(await toggle.isDisabled(), true);

  await visionModel.fill("deepseek-v4-pro");
  await toggle.check();
  await saveVision();
  assert.equal(writes[2][1].model, "deepseek-v4-pro");
  assert.equal(writes[2][1].enabled, true);

  await visionModel.fill("");
  await visionBaseUrl.fill("http://127.0.0.1:9/new-vision");
  assert.equal(await toggle.isChecked(), false);
  await saveVision();
  assert.deepEqual(writes[3], ["/api/config/vision", {
    provider: "deepseek", api_key: "", base_url: "http://127.0.0.1:9/new-vision", enabled: false,
  }]);
  const mainId = "team/custom-main";
  const visionId = "team/custom-vision";
  Object.assign(saved, { model: mainId, api_type: "auto", resolvedApiType: "auto" });
  Object.assign(savedVision, { model: visionId, enabled: true });
  catalog = [];
  const loaded = page.waitForResponse(response => response.url().endsWith("/api/models"));
  await page.reload();
  await loaded;
  const manual = api.locator('[data-onboarding-provider="model"] input');
  await page.waitForFunction(id => document.querySelector('#api [data-onboarding-provider="model"] input')?.value === id, mainId);
  pendingCatalog = Promise.withResolvers();
  catalog = [{ id: "deepseek-chat" }];
  const requested = page.waitForRequest(request => request.url().endsWith("/api/models"));
  await api.locator('[data-onboarding-provider="models-refresh"]').click();
  await requested;
  assert.equal(await manual.inputValue(), mainId);
  assert.equal(await visionModel.inputValue(), visionId);
  pendingCatalog.resolve();
  await model.waitFor();
  assert.equal(await model.getAttribute("value"), mainId);
  const probe = page.waitForRequest(request => request.url().endsWith("/api/app/provider/test"));
  await api.getByRole("button", { name: "Test connection", exact: true }).click();
  assert.equal((await probe).postDataJSON().model, mainId);
  const savedMain = page.waitForResponse(response => response.url().endsWith("/api/config"));
  await api.locator('button[type="submit"]').click();
  await savedMain;
  assert.equal(writes.at(-1)[1].model, mainId);
  await saveVision();
  assert.equal(writes.at(-1)[1].model, visionId);
  await page.reload();
  await model.waitFor();
  assert.equal(await model.getAttribute("value"), mainId);
  assert.equal(await visionModel.inputValue(), visionId);
  const chooseVertex = async (section) => {
    await section.getByRole("combobox").first().click();
    await page.getByRole("option", { name: "Vertex AI", exact: true }).click();
  };
  const upload = async (section, content) => {
    await section.locator('input[type="file"]').setInputFiles({
      name: "fixture.json", mimeType: "application/json", buffer: Buffer.from(content),
    });
    const result = page.waitForResponse("**/api/config/vertex-account");
    await section.getByRole("button", { name: "Import and save" }).click();
    return (await result).status();
  };
  const project = (section) => section.getByRole("textbox", { name: "Google Cloud project ID" });
  await chooseVertex(api);
  await api.getByRole("textbox", { name: "Vertex AI region" }).fill("asia-east1");
  assert.equal(await upload(api, '{"project_id":"first-project"}'), 200);
  await api.getByRole("button", { name: "Remove imported credential" }).waitFor();
  assert.equal(await project(api).inputValue(), "first-project");
  await project(api).fill("target-project");
  assert.equal(await upload(api, "{"), 400);
  await api.getByText(/could not be imported/).waitFor();
  assert.equal(await project(api).inputValue(), "target-project");
  await chooseVertex(vision);
  assert.equal(await upload(vision, '{"project_id":"vision-project"}'), 200);
  await page.waitForFunction(() => Array.from(document.querySelectorAll("#vision input")).some(input => input.value === "vision-project"));
  assert.equal(await project(api).inputValue(), "target-project");
  const mainWrite = page.waitForResponse("**/api/config");
  await api.locator('button[type="submit"]').click();
  await mainWrite;
  assert.equal(writes.at(-1)[1].base_url, "project=target-project;location=asia-east1");
  assert.equal(writes.at(-1)[1].api_key, "");
  assert.ok(!JSON.stringify(writes).includes("serviceAccountJson"));
  await page.reload();
  await api.getByRole("button", { name: "Remove imported credential" }).click();
  await api.getByText(/No service account imported/).waitFor();
  assert.equal(await project(api).inputValue(), "target-project");
  for (const [provider, protocol, capacity] of [
    ["openai", "responses", { contextWindow: 333001 }],
    ["anthropic", "messages", { maxInputTokens: 333002 }],
    ["gemini", "generate_content", { inputTokenLimit: 333003 }],
    ["vertexai", "generate_content", { inputTokenLimit: 333004 }],
    ["openrouter", "chat_completions", { contextWindow: 333005 }],
    ["ollama", "chat_completions", { contextWindow: 333006 }],
    ["custom", "chat_completions", { contextWindow: 333007 }],
  ]) {
    Object.assign(saved, { provider, model: "model-fixture", api_type: protocol, resolvedApiType: protocol,
      base_url: provider === "vertexai" ? "project=target-project;location=asia-east1" : "https://fixture.invalid/v1" });
    catalog = [{ id: saved.model, ...capacity }];
    await page.reload();
    await api.getByText(`${Object.values(capacity)[0]} tokens (provider capacity)`, {exact:true}).waitFor({timeout:5000});
  }
  Object.assign(saved, { provider: "deepseek", model: "deployment-fixture", api_type: "responses", resolvedApiType: "responses",
    base_url: "https://api.deepseek.com", thinking_level: "retired", api_key: "not-for-editors", apiKeyPresent: true });
  catalog = [{ id: saved.model }];
  savedVision = { provider: "deepseek", enabled: true, model: "vision", api_key: "not-for-editors", apiKeyPresent: true };
  options = [{ key: "dynamic-level", displayKey: "provider.fixtureVariant" }];
  await page.reload();
  const effort = api.getByRole("combobox", { name: /Reasoning effort/ });
  const test = api.getByRole("button", { name: "Test connection", exact: true });
  const save = api.locator('button[type="submit"]');
  await api.getByText("Unsupported saved level: retired", { exact: true }).waitFor();
  assert.equal(await save.isDisabled(), true);
  assert.equal(await test.isDisabled(), true);
  assert.deepEqual(variants.at(-1), { provider: saved.provider, model: saved.model, api_type: "responses" });
  for (const editor of [api, vision]) {
    const key = editor.locator('input[type="password"]');
    assert.equal(await key.inputValue(), "");
    assert.equal(await key.getAttribute("placeholder"), "Key saved; leave blank to keep current");
  }
  await effort.click();
  assert.equal(await page.getByRole("option", { name: /Unsupported saved level/ }).isDisabled(), true);
  await page.getByRole("option", { name: "dynamic-level" }).click();
  await test.click();
  await api.getByText(/deployment-fixture \/ responses: rejected; deployment-fixture \/ chat_completions: passed/).waitFor();
  assert.equal(probes.at(-1).thinking_level, "dynamic-level");
  assert.equal(probes.at(-1).api_key, "");
  assert.equal(await model.getAttribute("value"), saved.model);
  const negotiated = page.waitForRequest(request => request.url().endsWith("/reasoning-variants") && request.postDataJSON().api_type === "auto");
  await auto.check();
  assert.equal((await negotiated).postDataJSON().model, saved.model);
  await api.getByText(/Negotiate an available communication protocol/).waitFor();
  await effort.click();
  await page.getByRole("option", { name: "Default", exact: true }).click();
  const defaultProbe = page.waitForRequest("**/api/app/provider/test");
  await test.click();
  assert.equal((await defaultProbe).postDataJSON().thinking_level, "");
  const defaultSave = page.waitForRequest("**/api/config");
  await save.click();
  const payload = (await defaultSave).postDataJSON();
  assert.equal(payload.thinking_level, "");
  assert.equal(payload.model, saved.model);
  assert.equal(payload.api_type, "auto");
  assert.equal(Object.hasOwn(payload, "context_window"), false);
  Object.assign(saved, { provider: "chatgpt", model: "gpt-fixture", api_type: "responses", thinking_level: "" });
  await page.reload();
  const oauthProbe = page.waitForRequest("**/api/app/provider/test");
  await oauth.getByRole("button", { name: "Test connection", exact: true }).click();
  const accountProbe = (await oauthProbe).postDataJSON();
  assert.equal(accountProbe.capability, "text");
  assert.equal(accountProbe.provider, "chatgpt");
  assert.equal(accountProbe.model, "gpt-fixture");
  console.log("PASS dynamic reasoning choices, disabled unsupported levels, probe evidence, and saved default");
  console.log("PASS Vertex import, failed replacement, independent project drafts, reopen and ADC");
  console.log("PASS off-catalog main and vision IDs survive empty and delayed lists, probe, save and reopen");
  console.log("PASS provider protocol and vision blank save, reload, explicit activation, and model clearing");
  console.log("PASS exact API and OAuth context windows, per-model isolation, and restore to provider/default capacity");
} finally {
  pendingCatalog?.resolve();
  await browser?.close();
  await new Promise((resolve) => server.close(resolve));
}
