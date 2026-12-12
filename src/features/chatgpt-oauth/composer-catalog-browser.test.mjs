import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { createServer } from "node:http";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";
import { chromium } from "playwright";

const account = "fixture-account";
const fingerprint = createHash("sha256").update(account).digest("hex");
const bundle = await build({
  stdin: {
    resolveDir: fileURLToPath(new URL("../../../", import.meta.url)),
    loader: "tsx",
    contents: `
      import React from "react";
      import { createRoot } from "react-dom/client";
      import i18n from "i18next";
      import { initReactI18next } from "react-i18next";
      import english from "./src/locales/en-US.json";
      import { useProviderSettings } from "./src/features/providers/use-provider-settings";
      import { ChatGptOAuthComposerReasoningControl } from "./src/features/chatgpt-oauth/composer-reasoning-control";
      await i18n.use(initReactI18next).init({ lng: "en-US", resources: { "en-US": { translation: english } } });
      const endpoint = location.origin;
      const config = { provider: "chatgpt", configured: true, model: "fixture", thinking_level: "xhigh",
        credentialFingerprint: ${JSON.stringify(fingerprint)}, base_url: "https://api.openai.com/v1" };
      function Fixture() {
        useProviderSettings({ endpoint, runtimeConnected: true, apiConfig: config,
          startRuntime: async () => endpoint, refresh: async () => {}, setError: () => {} });
        return <ChatGptOAuthComposerReasoningControl endpoint={endpoint} model={config.model}
          credentialFingerprint={config.credentialFingerprint} thinkingLevel={config.thinking_level}
          disabled={false} onActivated={() => {}} />;
      }
      createRoot(document.getElementById("root")).render(<Fixture />);
    `,
  },
  bundle: true, write: false, format: "esm", jsx: "automatic",
  define: { "process.env.NODE_ENV": '"test"' },
});

let genericReads = 0;
let releaseCatalog = Promise.withResolvers();
const server = createServer(async (request, response) => {
  const json = (value) => response.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify(value));
  if (request.url === "/") {
    response.writeHead(200, { "Content-Type": "text/html" }).end(
      '<div id="root"></div><script type="module" src="/fixture.js"></script>',
    );
  } else if (request.url === "/fixture.js") {
    response.writeHead(200, { "Content-Type": "text/javascript" }).end(bundle.outputFiles[0].text);
  } else if (request.url === "/api/chatgpt/status") {
    json({ activeAccountId: account, activeModel: "fixture", accounts: [{ id: account, connected: true }] });
  } else if (request.url === "/api/chatgpt/models") {
    const efforts = await releaseCatalog.promise;
    json({ models: [{ id: "fixture", supportedReasoningLevels: efforts.map((effort) => ({ effort })) }] });
  } else if (request.url === "/api/models") {
    genericReads++;
    json({ models: [] });
  } else {
    response.writeHead(404).end();
  }
});
await new Promise((ready) => server.listen(0, "127.0.0.1", ready));
let browser;
try {
  const origin = `http://127.0.0.1:${server.address().port}`;
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage();
  await page.route("**/*", (route) => new URL(route.request().url()).origin === origin ? route.continue() : route.abort());
  const trigger = page.locator("[data-chatgpt-composer-reasoning-trigger]");
  const waitForCatalog = () => page.waitForRequest((request) => request.url() === origin + "/api/chatgpt/models");
  const coldCatalog = waitForCatalog();
  await page.goto(origin);
  await coldCatalog;
  assert.equal(await trigger.getAttribute("data-reasoning-value"), "xhigh", "show saved effort while catalog is held");
  assert.equal(await trigger.isDisabled(), true);
  assert.equal(genericReads, 0, "OAuth startup must skip the generic model catalog");
  releaseCatalog.resolve(["low", "xhigh"]);
  await page.waitForFunction(() => !document.querySelector("[data-chatgpt-composer-reasoning-trigger]")?.disabled);

  releaseCatalog = Promise.withResolvers();
  const backgroundCatalog = waitForCatalog();
  await page.reload();
  await backgroundCatalog;
  assert.equal(await trigger.getAttribute("data-reasoning-value"), "xhigh");
  assert.equal(await trigger.isDisabled(), false, "persisted catalog is usable during the background refresh");
  assert.equal(genericReads, 0);
  console.log("PASS: saved effort first paint, no generic OAuth discovery, and cached catalog across reload.");
} finally {
  releaseCatalog.resolve([]);
  await browser?.close();
  server.closeAllConnections();
  await new Promise((done) => server.close(done));
}
