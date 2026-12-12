import assert from "node:assert/strict";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { build } from "esbuild";

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const saved = {
  provider: "custom", configured: true, apiKeyPresent: true, base_url: "http://127.0.0.1:9/gateway/v1",
  model: "fixture-model", api_type: "auto", resolvedApiType: "chat_completions",
};
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import React, { useEffect, useState } from "react";
    import { createRoot } from "react-dom/client";
    import { initializeI18n } from "./src/i18n";
    import { ProviderSetup } from "./src/components/settings/provider-settings";
    import { useProviderSettings } from "./src/features/providers/use-provider-settings";
    function Fixture() {
      const [apiConfig, setApiConfig] = useState(${JSON.stringify(saved)});
      const refresh = async () => setApiConfig(await (await fetch("/fixture-config")).json());
      useEffect(() => { void refresh(); }, []);
      const { editor: h } = useProviderSettings({
        endpoint: location.origin, runtimeConnected: true, apiConfig, startRuntime: async () => location.origin,
        refresh, setError: console.error,
      });
      return <ProviderSetup {...h.api} endpoint={location.origin} runtimeConnected />;
    }
    void initializeI18n().then(() => createRoot(document.getElementById("root")).render(<Fixture />));
  ` },
  bundle: true, write: false, format: "iife", define: { "process.env.NODE_ENV": '"test"' },
});

const writes = [];
const probes = [];
const catalogRequests = [];
let catalogAvailable = false;
const sendJson = (res, value, status = 200) => {
  res.statusCode = status;
  res.setHeader("Content-Type", "application/json");
  res.end(JSON.stringify(value));
};
const server = createServer(async (req, res) => {
  const url = new URL(req.url, "http://127.0.0.1");
  if (url.pathname === "/") {
    res.end('<!doctype html><div id="root"></div><script src="/fixture.js"></script>');
  } else if (url.pathname === "/fixture.js") {
    res.setHeader("Content-Type", "text/javascript");
    res.end(bundle.outputFiles[0].text);
  } else if (url.pathname === "/fixture-config") {
    sendJson(res, saved);
  } else if (url.pathname === "/api/models") {
    let raw = "";
    for await (const chunk of req) raw += chunk;
    catalogRequests.push(JSON.parse(raw));
    sendJson(res, {
      provider: "custom", baseUrl: saved.base_url, models: catalogAvailable ? [{ id: "listed-only" }] : [],
    }, catalogAvailable ? 200 : 502);
  } else if (url.pathname === "/api/app/provider/test") {
    let raw = "";
    for await (const chunk of req) raw += chunk;
    probes.push(JSON.parse(raw));
    sendJson(res, { ok: true, capability: "text", status: "passed", message: "fixture probe" });
  } else if (url.pathname === "/api/config") {
    let raw = "";
    for await (const chunk of req) raw += chunk;
    const payload = JSON.parse(raw);
    writes.push(payload);
    Object.assign(saved, payload, { resolvedApiType: payload.api_type });
    sendJson(res, { ok: true });
  } else if (url.pathname === "/api/app/provider/reasoning-variants") {
    sendJson(res, { variants: [] });
  } else if (url.pathname === "/api/app/models/context-window") {
    sendJson(res, { provider: "custom", model: saved.model, contextWindow: "128000", contextWindowSource: "default", userContextWindow: null });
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
  const provider = page.getByRole("combobox").first();
  const model = page.locator('[data-onboarding-provider="model"] input');
  const baseUrl = page.getByRole("textbox", { name: "Base URL", exact: true });
  const key = page.locator('input[type="password"]');
  const select = async (name, value) => {
    const control = page.getByRole("combobox", { name });
    await control.click();
    await page.getByRole("option", { name: value, exact: true }).click();
  };
  await model.waitFor();
  assert.equal(await model.inputValue(), "fixture-model");
  assert.equal(await baseUrl.inputValue(), saved.base_url);
  assert.equal(await key.getAttribute("placeholder"), "Key saved; leave blank to keep current");

  await page.getByRole("button", { name: "Refresh model list", exact: true }).click();
  await page.waitForFunction(() => document.querySelector('[data-onboarding-provider="model"] input') !== null);
  assert.equal(await catalogRequests.at(-1).provider, "custom");
  await model.fill("manual/vendor-model-v2");
  catalogAvailable = true;
  await page.getByRole("button", { name: "Refresh model list", exact: true }).click();
  await page.locator('datalist option[value="listed-only"]').waitFor({ state: "attached" });
  assert.equal(await model.inputValue(), "manual/vendor-model-v2");
  await model.fill("manual/vendor-model-v3");
  assert.equal(await model.inputValue(), "manual/vendor-model-v3");
  await model.fill("manual/vendor-model-v2");
  const protocolOptions = [
    ["auto", "Auto"], ["responses", "Responses"], ["chat_completions", "Chat Completions"],
    ["messages", "Messages"], ["generate_content", "Generate Content"],
  ];
  for (const [protocol, label] of protocolOptions) {
    await select("API type", label);
    const requestPromise = page.waitForRequest((request) => request.url().endsWith("/api/app/provider/test"));
    await page.getByRole("button", { name: "Test connection", exact: true }).click();
    const request = await requestPromise;
    const probe = request.postDataJSON();
    assert.equal(probe.provider, "custom");
    assert.equal(probe.api_type, protocol);
    assert.equal(probe.model, "manual/vendor-model-v2");
    assert.equal(probe.base_url, saved.base_url);

    const responsePromise = page.waitForResponse((response) => response.url().endsWith("/api/config"));
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await responsePromise;
    assert.equal(writes.at(-1).api_type, protocol);
    assert.equal(writes.at(-1).model, "manual/vendor-model-v2");
    assert.equal(writes.at(-1).base_url, saved.base_url);
    assert.equal(writes.at(-1).api_key, "");
    await page.waitForFunction(() => document.querySelector('input[type="password"]')?.placeholder === "Key saved; leave blank to keep current");
    assert.equal(await page.getByRole("combobox", { name: "API type" }).getAttribute("value"), protocol);
  }
  assert.equal(probes.length, protocolOptions.length);
  await page.reload();
  await model.waitFor();
  assert.equal(await model.inputValue(), "manual/vendor-model-v2", "saved off-catalog model reloads");
  assert.equal(await baseUrl.inputValue(), saved.base_url, "configured gateway prefix reloads");
  assert.equal(await page.getByRole("combobox", { name: "API type" }).getAttribute("value"), "generate_content");
  await provider.click();
  await page.getByRole("option", { name: "OpenAI", exact: true }).click();
  assert.equal(await page.getByRole("combobox", { name: "API type" }).getAttribute("value"), "auto");
  assert.equal(writes.at(-1).provider, "custom", "switching provider only changes the draft");
  console.log("PASS Custom manual model survives failed catalog discovery, selected protocol reaches probe and save, and provider switch resets protocol");
} finally {
  await browser?.close();
  await new Promise((resolve) => server.close(resolve));
}
