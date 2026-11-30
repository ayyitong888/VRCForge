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
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import React, { useEffect, useState } from "react";
    import { createRoot } from "react-dom/client";
    import { initializeI18n } from "./src/i18n";
    import { ProviderSetup, VisionProfileSetup } from "./src/components/settings/provider-settings";
    import { useProviderSettings } from "./src/hooks/use-provider-settings";

    function Fixture() {
      const [apiConfig, setApiConfig] = useState(${JSON.stringify(saved)});
      const [visionConfig, setVisionConfig] = useState();
      const refresh = async () => {
        const payload = await (await fetch("/fixture-config")).json();
        setApiConfig(payload.apiConfig);
        setVisionConfig(payload.visionConfig);
      };
      useEffect(() => { void refresh(); }, []);
      const h = useProviderSettings({
        endpoint: location.origin, runtimeConnected: true, apiConfig, visionConfig, startRuntime: async () => location.origin,
        refresh, setError: console.error,
      });
      return <>
        <section id="api"><ProviderSetup
          provider={h.apiProvider} apiKey={h.apiKey} baseUrl={h.apiBaseUrl} model={h.apiModel}
          apiType={h.apiType} savedResolvedApiType={apiConfig.resolvedApiType}
          contextWindow={h.apiContextWindow} thinkingLevel={h.apiThinkingLevel} reasoningVariants={h.reasoningVariants}
          saving={h.savingApiConfig} models={h.modelOptions} loadingModels={h.loadingModels}
          modelsError={h.modelsError} testingProvider={h.testingProvider} providerTestMessage={h.providerTestMessage}
          runtimeConnected keySaved={h.apiKeySaved} onLoadModels={h.loadModels} onTestProvider={h.runProviderTest}
          onProviderChange={h.handleProviderChange} onApiKeyChange={h.setApiKey} onBaseUrlChange={h.setApiBaseUrl}
          onModelChange={h.setApiModel} onProtocolAutoNegotiationChange={h.handleProtocolAutoNegotiationChange}
          onApiTypeChange={h.setApiType} onContextWindowChange={h.setApiContextWindow}
          onThinkingLevelChange={h.setApiThinkingLevel} onSubmit={h.saveApiProvider} /></section>
        <section id="vision"><VisionProfileSetup
          provider={h.visionProvider} apiKey={h.visionApiKey} baseUrl={h.visionBaseUrl} model={h.visionModel}
          enabled={h.visionEnabled} saving={h.savingVisionConfig} runtimeConnected keySaved={visionConfig?.apiKeyPresent}
          onProviderChange={h.handleVisionProviderChange} onApiKeyChange={h.setVisionApiKey}
          onBaseUrlChange={h.setVisionBaseUrl} onModelChange={h.setVisionModel} onEnabledChange={h.setVisionEnabled}
          onSubmit={h.saveVisionProfile} onClear={h.clearVisionProfile} /></section>
      </>;
    }
    void initializeI18n().then(() => createRoot(document.getElementById("root")).render(<Fixture />));
  ` },
  bundle: true, write: false, format: "iife", define: { "process.env.NODE_ENV": '"test"' },
});

const writes = [];
const sendJson = (res, value) => {
  res.setHeader("Content-Type", "application/json");
  res.end(JSON.stringify(value));
};
const server = createServer(async (req, res) => {
  if (req.url === "/") {
    res.end('<!doctype html><div id="root"></div><script src="/fixture.js"></script>');
  } else if (req.url === "/fixture.js") {
    res.setHeader("Content-Type", "text/javascript");
    res.end(bundle.outputFiles[0].text);
  } else if (req.url === "/fixture-config") {
    sendJson(res, { apiConfig: saved, visionConfig: savedVision });
  } else if (req.url === "/api/models") {
    sendJson(res, {
      provider: saved.provider, baseUrl: saved.base_url,
      models: [{ id: "deepseek-v4-pro" }, { id: "deepseek-chat" }],
    });
  } else if (req.url === "/api/app/provider/reasoning-variants") {
    sendJson(res, { variants: [] });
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
  await page.goto(`http://127.0.0.1:${server.address().port}/`);
  const api = page.locator("#api");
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
  await page.getByRole("option", { name: "deepseek-chat" }).click();
  assert.equal(await protocol.getAttribute("value"), "chat_completions");
  await api.locator('button[type="submit"]').click();
  await api.getByText("Preferred protocol for saved settings: Chat Completions", { exact: true }).waitFor();
  assert.equal(writes[0][1].api_type, "chat_completions");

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
  console.log("PASS provider protocol and vision blank save, reload, explicit activation, and model clearing");
} finally {
  await browser?.close();
  await new Promise((resolve) => server.close(resolve));
}
