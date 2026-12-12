import assert from "node:assert/strict";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { build } from "esbuild";

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const saved = {
  credentialFingerprint: "fixture-fingerprint", provider: "custom", configured: true, apiKeyPresent: true, base_url: "http://127.0.0.1:9/gateway/v1",
  model: "fixture-model", api_type: "auto", resolvedApiType: "chat_completions",
  gateway: { mode: "bearer", headers: [{ name: "X-Team", value: "" }] },
};
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import React, { useEffect, useState } from "react";
    import { createRoot } from "react-dom/client";
    import { initializeI18n } from "./src/i18n";
    import { Composer } from "./src/components/chat/composer";
    import { ProviderSetup, VisionProfileSetup } from "./src/components/settings/provider-settings";
    import { useProviderSettings } from "./src/features/providers/use-provider-settings";
    function Fixture() {
      const [apiConfig, setApiConfig] = useState(${JSON.stringify(saved)});
      const refresh = async () => setApiConfig(await (await fetch("/fixture-config")).json());
      useEffect(() => { void refresh(); }, []);
      const { editor: h, providerTestPassedForPersistedConfig, providerSnapshot } = useProviderSettings({
        visionConfig: { provider: "custom", base_url: "https://api.x.ai/v1", model: "vision-A", apiKeyPresent: true, api_type: "messages", gateway: { mode: "bearer", headers: [{name:"X-Vision",value:""}] } },
        endpoint: location.origin, runtimeConnected: true, apiConfig, startRuntime: async () => location.origin,
        refresh, setError: console.error,
      });
      return <>
        <button id="refresh" onClick={refresh}>Silent refresh</button>
        <output id="verified">{String(providerTestPassedForPersistedConfig)}</output>
        <section id="chat"><Composer input="" setInput={()=>{}} mainProvider={providerSnapshot.provider}
          model={providerSnapshot.model} onSubmit={()=>{}} onSwitchMode={()=>{}} onOpenModelSettings={()=>{}} /></section>
        {location.search === "?vision" ? <VisionProfileSetup {...h.vision} runtimeConnected />
          : <ProviderSetup {...h.api} endpoint={location.origin} runtimeConnected />}
      </>;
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
    res.end('<!doctype html><style>[role=listbox]{position:fixed;overflow:auto;background:white;z-index:1}</style><div id="root"></div><script src="/fixture.js"></script>');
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
  } else if (url.pathname === "/api/config/vision") {
    let raw = "";
    for await (const chunk of req) raw += chunk;
    writes.push(JSON.parse(raw));
    sendJson(res, { ok: true });
  } else if (url.pathname === "/api/config") {
    let raw = "";
    for await (const chunk of req) raw += chunk;
    const payload = JSON.parse(raw);
    writes.push(JSON.parse(JSON.stringify(payload)));
    Object.assign(saved, payload, { api_key: undefined, apiKeyPresent: Boolean(payload.api_key || payload.gateway?.mode !== "none"), resolvedApiType: payload.api_type });
    if (saved.gateway) saved.gateway.headers = saved.gateway.headers.map(({ name }) => ({ name, value: "" }));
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
  const page = await browser.newPage({ locale: "en-US", viewport: { width: 1280, height: 1600 } });
  page.setDefaultTimeout(5000);
  await page.goto(`http://127.0.0.1:${server.address().port}/`);
  const provider = page.locator('[data-onboarding-provider="connection"] [role=combobox]');
  const model = page.locator('[data-onboarding-provider="model"] input');
  const baseUrl = page.getByRole("textbox", { name: "Base URL", exact: true });
  const key = page.getByRole("textbox", { name: "API Key" });
  const select = async (name, value) => {
    const control = page.getByRole("combobox", { name });
    await control.click();
    await page.getByRole("option", { name: value, exact: true }).click();
  };
  await model.waitFor();
  assert.equal(await model.inputValue(), "fixture-model");
  assert.equal(await baseUrl.inputValue(), saved.base_url);
  assert.equal(await key.getAttribute("placeholder"), "Key saved; leave blank to keep current");
  assert.equal(await page.getByRole("combobox", { name: "Gateway authentication" }).getAttribute("value"), "bearer");
  const extraHeader = page.getByRole("textbox", { name: "Header name" });
  const extraValue = page.getByRole("textbox", { name: "Header value" });
  assert.equal(await extraHeader.inputValue(), "X-Team");
  const test = page.getByRole("button", { name: "Test connection", exact: true });
  const silentRefresh = async () => {
    const done = page.waitForResponse((response) => response.url().endsWith("/fixture-config"));
    await page.locator("#refresh").click();
    await (await done).finished();
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  };
  await test.click();
  await page.waitForFunction(() => document.querySelector("#verified").textContent === "true");
  await silentRefresh();
  assert.equal(await page.locator("#verified").innerText(), "true", "equal gateway snapshots keep valid proof");
  probes.length = 0;
  await model.fill("unsaved-model");
  await extraValue.fill("fixture-gateway-secret");
  await silentRefresh();
  assert.equal(await model.inputValue(), "unsaved-model");
  assert.equal(await extraValue.inputValue(), "fixture-gateway-secret");
  assert.equal(await page.locator("#verified").innerText(), "false");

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
    await extraValue.fill("fixture-gateway-secret");
    await select("API type", label);
    const requestPromise = page.waitForRequest((request) => request.url().endsWith("/api/app/provider/test"));
    await page.getByRole("button", { name: "Test connection", exact: true }).click();
    const request = await requestPromise;
    const probe = request.postDataJSON();
    assert.equal(probe.provider, "custom");
    assert.equal(probe.api_type, protocol);
    assert.equal(probe.model, "manual/vendor-model-v2");
    assert.equal(probe.base_url, saved.base_url);
    assert.equal(probe.gateway.mode, "bearer");
    assert.deepEqual(probe.gateway.headers, [{ name: "X-Team", value: "fixture-gateway-secret" }]);

    const responsePromise = page.waitForResponse((response) => response.url().endsWith("/api/config"));
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await responsePromise;
    assert.equal(writes.at(-1).api_type, protocol);
    assert.equal(writes.at(-1).model, "manual/vendor-model-v2");
    assert.equal(writes.at(-1).base_url, saved.base_url);
    assert.equal(writes.at(-1).api_key, "");
    assert.deepEqual(writes.at(-1).gateway.headers, [{ name: "X-Team", value: "fixture-gateway-secret" }]);
    await page.waitForFunction(() => document.querySelector('[aria-label="Header value"]')?.value === "");
    assert.equal(await page.getByRole("combobox", { name: "API type" }).getAttribute("value"), protocol);
  }
  assert.equal(probes.length, protocolOptions.length);
  await page.reload();
  await model.waitFor();
  assert.equal(await model.inputValue(), "manual/vendor-model-v2", "saved off-catalog model reloads");
  assert.equal(await baseUrl.inputValue(), saved.base_url, "configured gateway prefix reloads");
  assert.equal(await page.getByRole("combobox", { name: "API type" }).getAttribute("value"), "generate_content");
  assert.equal(await extraValue.inputValue(), "", "saved gateway header values are not returned to the editor");
  await key.fill("fixture-old-endpoint-key");
  await baseUrl.fill("http://127.0.0.1:9/other-gateway/v1");
  assert.equal(await page.getByRole("textbox", { name: "Header name" }).count(), 0, "changing endpoint clears saved header drafts");
  assert.equal(await key.inputValue(), "", "changing endpoint clears the unsaved key draft");
  assert.notEqual(await key.getAttribute("placeholder"), "Key saved; leave blank to keep current", "a different gateway cannot reuse the old key");
  await select("Gateway authentication", "No authentication");
  const switchedProbePromise = page.waitForRequest((request) => request.url().endsWith("/api/app/provider/test"));
  await page.getByRole("button", { name: "Test connection", exact: true }).click();
  const switchedProbe = (await switchedProbePromise).postDataJSON();
  assert.deepEqual(switchedProbe.gateway.headers, [], "new endpoint receives no previous custom headers");
  assert.equal(switchedProbe.gateway.mode, "none");
  assert.equal(switchedProbe.api_key, "");
  await page.getByRole("button", { name: "Save", exact: true }).click();
  assert.equal(writes.at(-1).api_key, "");
  assert.equal(writes.at(-1).gateway.mode, "none", "local no-key configuration can be saved explicitly");
  await provider.click();
  await page.getByRole("option", { name: "OpenAI", exact: true }).click();
  assert.equal(await page.getByRole("combobox", { name: "API type" }).getAttribute("value"), "auto");
  const otherProviderProbe = page.waitForRequest((request) => request.url().endsWith("/api/app/provider/test"));
  await page.getByRole("button", { name: "Test connection", exact: true }).click();
  assert.equal((await otherProviderProbe).postDataJSON().gateway, undefined, "non-Custom providers keep their existing request shape");
  assert.equal(writes.at(-1).provider, "custom", "switching provider only changes the draft");
  const choose = async (name) => {
    await provider.click();
    await page.getByRole("option", { name, exact: true }).click();
  };
  const vendors = [
    ["Azure OpenAI v1", "https://fixture.openai.azure.com/openai/v1"],
    ["Qwen / Alibaba Cloud Bailian", "https://fixture.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"],
    ["Kimi / Moonshot (CN)", "https://api.moonshot.cn/v1"],
    ["GLM / Zhipu AI (CN)", "https://open.bigmodel.cn/api/paas/v4"],
    ["Groq", "https://api.groq.com/openai/v1"],
    ["xAI", "https://api.x.ai/v1"],
  ];
  for (const [name, url] of vendors) {
    await choose(name);
    if ((await baseUrl.inputValue()).includes("{")) {
      assert.equal(await test.isDisabled(), true);
      await baseUrl.fill(url);
    }
    assert.equal(await baseUrl.inputValue(), url);
    assert.equal(await model.inputValue(), "");
    assert.equal(await test.isDisabled(), true, "a preset needs an explicit model or deployment");
    assert.equal(await key.inputValue(), "");
    assert.equal(await extraHeader.count(), 0);
    await key.fill("fixture-" + name);
    await model.fill("deployment-A");
    const response = page.waitForResponse(r => r.url().endsWith("/api/app/provider/test"));
    await test.click();
    await response;
    const probe = probes.at(-1);
    assert.deepEqual([probe.provider, probe.base_url, probe.api_key, probe.api_type, probe.model, probe.gateway],
      ["custom", url, "fixture-" + name, "chat_completions", "deployment-A", { mode: "default", headers: [] }]);
  }
  await page.getByRole("button", {name: "Save", exact: true}).click();
  await page.locator("#chat").getByText("deployment-A", {exact:true}).waitFor();
  await page.reload();
  await page.waitForFunction(() => document.querySelector('[data-onboarding-provider="model"] input')?.value === "deployment-A");
  assert.equal(await provider.innerText(), "xAI");
  assert.equal(await key.inputValue(), "");
  const pending = [];
  const hold = route => new Promise(resolve => pending.push(async body => {
    await route.fulfill({json:body});
    resolve();
  }));
  await page.route("**/api/models", hold);
  await page.route("**/api/app/provider/test", hold);
  await page.getByRole("button", { name: "Refresh model list", exact: true }).click();
  await test.click();
  await choose("Ollama");
  assert.equal(pending.length, 2);
  for (const release of pending) await release({provider:"custom",baseUrl:"https://api.x.ai/v1",
    models:[{id:"stale-model"}],ok:true,capability:"text",status:"passed",message:"stale-proof"});
  await silentRefresh();
  assert.doesNotMatch(await page.locator("form:not([data-vrcforge-composer-dropzone])").innerText(), /stale-proof/);
  assert.equal(await page.locator("#verified").innerText(), "false");
  await page.unroute("**/api/models", hold);
  await page.unroute("**/api/app/provider/test", hold);
  assert.equal(await baseUrl.inputValue(), "http://127.0.0.1:11434/v1");
  assert.equal(await key.isEditable(), false);
  await choose("xAI");
  assert.equal(await baseUrl.inputValue(), "https://api.x.ai/v1");
  assert.equal(await key.getAttribute("placeholder"), "Key saved; leave blank to keep current");
  assert.equal(await page.locator('datalist option[value="stale-model"]').count(), 0);
  await choose("Groq");
  assert.notEqual(await key.getAttribute("placeholder"), "Key saved; leave blank to keep current");
  await page.locator("#chat").getByText("deployment-A", {exact:true}).waitFor();
  assert.doesNotMatch(await page.locator("#chat").innerText(), /xAI|Groq|Custom/i);
  const before = catalogRequests.length;
  await model.fill("deployment-A");
  await silentRefresh();
  assert.equal(catalogRequests.length, before, "an identical model name at another vendor cannot reload the saved catalog");

  await page.goto(page.url() + "?vision");
  const visionPicker = page.getByRole("combobox", { name: "API Provider", exact: true });
  const chooseVision = async (name) => {
    await visionPicker.click();
    await page.getByRole("option", { name, exact: true }).click();
  };
  await extraHeader.waitFor();
  assert.equal(await key.inputValue(), "");
  assert.equal(await key.getAttribute("placeholder"), "Key saved; leave blank to keep current");
  await key.fill("fixture-vision-A");
  await extraValue.fill("fixture-header-A");
  await chooseVision("Ollama");
  assert.equal(await key.isEditable(), false);
  assert.equal(await baseUrl.inputValue(), "http://127.0.0.1:11434/v1");
  await chooseVision("Groq");
  assert.equal(await key.inputValue(), "");
  assert.notEqual(await key.getAttribute("placeholder"), "Key saved; leave blank to keep current");
  assert.equal(await extraHeader.count(), 0);
  const visionModel = page.getByRole("textbox", { name: "Model", exact: true });
  assert.equal(await visionModel.inputValue(), "");
  await visionModel.fill("vision-B");
  await key.fill("fixture-vision-B");
  await page.locator("form:not([data-vrcforge-composer-dropzone])").getByRole("checkbox").click();
  const visionSave = page.waitForResponse(r => r.url().endsWith("/api/config/vision"));
  await page.locator("form:not([data-vrcforge-composer-dropzone]) button[type=submit]").click();
  await visionSave;
  const vision = writes.at(-1);
  assert.deepEqual([vision.provider, vision.base_url, vision.api_type, vision.model, vision.api_key, vision.enabled, vision.gateway],
    ["custom", "https://api.groq.com/openai/v1", "chat_completions", "vision-B", "fixture-vision-B", true, {mode:"default",headers:[]}]);
  await chooseVision("xAI");
  assert.equal(await baseUrl.inputValue(), "https://api.x.ai/v1");
  assert.equal(await key.inputValue(), "");
  console.log("PASS Custom protocol, gateway authentication and header secrets reach probe/save, saved values stay masked, and endpoint changes clear old headers");
} finally {
  await browser?.close();
  await new Promise((resolve) => server.close(resolve));
}
