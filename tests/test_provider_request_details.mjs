import assert from "node:assert/strict";
import { build } from "esbuild";
import { createRequire } from "node:module";

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const fixture = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import React from "react";
    import { createRoot } from "react-dom/client";
    import i18n from "i18next";
    import { initReactI18next } from "react-i18next";
    import en from "./src/locales/en-US.json";
    import { ProviderRequestDetails } from "./src/components/chat/provider-request-details";
    i18n.use(initReactI18next).init({ lng: "en-US", resources: { "en-US": { translation: en } } });
    createRoot(document.getElementById("root")).render(<ProviderRequestDetails endpoint="https://fixture.invalid"
      sessionId="s" chatId="c" clientTurnId="t" projectPath="" />);
  ` },
  jsx: "automatic", bundle: true, write: false, platform: "browser",
});
const browser = await chromium.launch({ headless: true });
try {
  const page = await browser.newPage();
  const queries = [];
  await page.route("https://fixture.invalid/**", route => {
    if (!route.request().url().endsWith("/diagnostics/requests"))
      return route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' });
    const query = route.request().postDataJSON();
    queries.push(query);
    const requests = ["a", "b"].map((id, i) => ({
      localDispatchId: id, requestOrdinal: i + 1, model: "fixture", status: "completed", tools: [],
      availability: "text", ...(query.localDispatchId ? { items: [{kind:"text", text:"sample-" + id}] } : {}),
    })).filter(row => !query.localDispatchId || query.localDispatchId === row.localDispatchId);
    return route.fulfill({ json: { requests } });
  });
  await page.goto("https://fixture.invalid/");
  await page.addScriptTag({ content: fixture.outputFiles[0].text });
  await page.getByText("Provider requests").waitFor();
  assert.equal(queries.length, 0);
  await page.getByText("Provider requests").click();
  await page.locator("details details summary").nth(1).click();
  await page.getByText("sample-b").waitFor();
  assert.equal(await page.getByText("sample-a").count(), 0);
  assert.deepEqual(queries.map(q => [q.localDispatchId, q.export]), [["", false], ["b", false]]);
  const download = page.waitForEvent("download");
  await page.getByRole("button", { name: /Export this request/ }).click();
  assert.equal((await download).suggestedFilename(), "VRCForge-request-b.json");
  assert.deepEqual(queries.map(q => [q.localDispatchId, q.export]), [["", false], ["b", false], ["b", true]]);
  console.log("Lazy request list, selected details and explicit single-request export passed.");
} finally {
  await browser.close();
}
