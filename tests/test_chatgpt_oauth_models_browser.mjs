import { appSelectOption, openAppSelect, selectAppOption } from "./fixtures/app-select.mjs";
// Real React/browser regression for per-account ChatGPT model catalogs.
// All account IDs, models, and responses are synthetic; no OAuth/provider call
// is made by this fixture.
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { build } from "esbuild";

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const fixtureSource = `
  import React from "react";
  import { createRoot } from "react-dom/client";
  import i18n from "i18next";
  import { initReactI18next } from "react-i18next";
  import en from "./src/locales/en-US.json";
  import { ChatGptOAuthSettings } from "./src/features/chatgpt-oauth/settings";
  i18n.use(initReactI18next).init({ lng: "en-US", resources: { "en-US": { translation: en } } });
  function Fixture() {
    return <ChatGptOAuthSettings
      endpoint={location.origin}
      runtimeConnected={true}
      apiProvider="chatgpt"
      apiModel="gpt-6.1-sol"
      savingApiConfig={false}
      testingProvider=""
      providerTestMessage=""
      providerTestPassed={true}
      developerOptionsEnabled={false}
      onTestProvider={() => {}}
      onProviderConfigChanged={() => {}}
    />;
  }
  createRoot(document.getElementById("root")).render(<Fixture />);
`;
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: fixtureSource },
  bundle: true,
  write: false,
  format: "iife",
  jsx: "automatic",
  define: { "process.env.NODE_ENV": '"test"' },
});

const modelRequests = [];
const activations = [];
const logouts = [];
let rejectNextActivation = false;
let activeModel = "o3";
let activeThinkingLevel = "medium";
let activeFastMode = false;
const server = createServer((req, res) => {
  if (req.url === "/api/chatgpt/status" && req.method === "GET") {
    res.setHeader("Content-Type", "application/json");
    res.end(JSON.stringify({
      accounts: [
        { id: "account-a", label: "Account A", email: "", connected: true },
        { id: "account-b", label: "Account B", email: "", connected: true },
      ].filter(account => !logouts.some(request => request.account_id === account.id)),
      pending: false,
      error: "",
      activeAccountId: "account-a",
      activeModel,
      activeThinkingLevel,
      activeFastMode,
    }));
    return;
  }
  if (req.url === "/api/chatgpt/logout" && req.method === "POST") {
    let body = "";
    req.on("data", chunk => { body += chunk; });
    req.on("end", () => {
      logouts.push(JSON.parse(body));
      res.setHeader("Content-Type", "application/json");
      res.end(JSON.stringify({ revoked: true, localCleared: true }));
    });
    return;
  }
  if (req.url === "/api/chatgpt/activate" && req.method === "POST") {
    let body = "";
    req.on("data", (chunk) => { body += chunk; });
    req.on("end", () => {
      const activation = JSON.parse(body);
      if (rejectNextActivation) {
        rejectNextActivation = false;
        res.statusCode = 400;
        res.setHeader("Content-Type", "application/json");
        res.end(JSON.stringify({ detail: "Synthetic activation rejection." }));
        return;
      }
      activations.push(activation);
      activeModel = activation.model;
      activeThinkingLevel = activation.thinking_level;
      activeFastMode = activation.fast_mode === true;
      res.setHeader("Content-Type", "application/json");
      res.end(JSON.stringify({ ok: true }));
    });
    return;
  }
  if (req.url === "/api/chatgpt/models" && req.method === "POST") {
    let body = "";
    req.on("data", (chunk) => { body += chunk; });
    req.on("end", () => { modelRequests.push({ accountId: JSON.parse(body).account_id, res }); });
    return;
  }
  if (req.url === "/fixture.js") {
    res.setHeader("Content-Type", "text/javascript");
    res.end(bundle.outputFiles[0].text);
    return;
  }
  if (req.url === "/") {
    res.setHeader("Content-Type", "text/html");
    res.end("<div id=\"root\"></div><script src=\"/fixture.js\"></script>");
    return;
  }
  res.statusCode = 404;
  res.end();
});
await new Promise((resolveServer) => server.listen(0, "127.0.0.1", resolveServer));

function replyNext(accountId, payload, status = 200, newest = false) {
  const matches = request => request.accountId === accountId;
  const index = newest ? modelRequests.findLastIndex(matches) : modelRequests.findIndex(matches);
  assert.notEqual(index, -1, `no pending model request for ${accountId}`);
  const [{ res }] = modelRequests.splice(index, 1);
  res.statusCode = status;
  res.setHeader("Content-Type", "application/json");
  res.end(JSON.stringify(payload));
}

const firstCatalog = { models: [
  { id: "o3", name: "o3", supportedReasoningLevels: ["low", "medium", "high"].map((effort) => ({ effort })), defaultReasoningLevel: "medium" },
  { id: "gpt-4o", name: "GPT-4o" },
  { id: "gpt-5.6-sol", name: "GPT-5.6 Sol", supportsFastMode: true, supportedReasoningLevels: ["none", "low", "medium", "high", "xhigh", "max"].map((effort) => ({ effort })), defaultReasoningLevel: "low" },
  { id: "gpt-6.1-sol", name: "GPT-6.1 Sol", supportedReasoningLevels: ["low", "medium", "high", "xhigh", "max", "ultra"].map((effort) => ({ effort })), defaultReasoningLevel: "low" },
] };

const wait = async (predicate, label) => {
  for (let i = 0; i < 300; i += 1) {
    if (await predicate()) return;
    await new Promise((resolveWait) => setTimeout(resolveWait, 10));
  }
  assert.fail(`timed out: ${label}`);
};

let browser;
try {
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage({ viewport: { width: 520, height: 800 } });
  await page.goto(`http://127.0.0.1:${server.address().port}/`);
  const model = page.locator("[data-chatgpt-model-select]");
  const reasoning = page.locator("[data-chatgpt-reasoning-select]");
  const fastMode = page.getByRole("switch", { name: "Fast mode" });
  async function optionCount(control, value) {
    const listbox = await openAppSelect(control);
    const count = await appSelectOption(listbox, value).count();
    await control.press("Escape");
    return count;
  }
  await wait(async () => (await page.getByRole("combobox").first().getAttribute("value")) === "account-a", "saved active account selection");
  await wait(() => modelRequests.length === 1, "automatic catalog load");
  assert.equal(modelRequests[0].accountId, "account-a");
  replyNext("account-a", firstCatalog);
  await wait(async () => (await model.getAttribute("value")) === "o3", "active model selection");
  await wait(async () => (await reasoning.count()) === 1, "model-specific reasoning choices");
  assert.equal(await reasoning.getAttribute("value"), "medium", "saved effort is restored when settings open");
  assert.equal(await fastMode.count(), 0, "models without Fast mode omit its switch");
  assert.equal(await optionCount(reasoning, "default"), 0, "supported model requires a concrete effort");
  await selectAppOption(reasoning, "high");
  await page.getByRole("button", { name: "Use this model" }).click();
  await wait(() => activations.length === 1, "OAuth activation saves selected effort");
  assert.deepEqual(activations[0], { account_id: "account-a", model: "o3", thinking_level: "high" });
  await page.reload();
  await wait(() => modelRequests.length === 1, "model catalog after reopening settings");
  replyNext("account-a", firstCatalog);
  await wait(async () => (await reasoning.count()) === 1, "persisted reasoning selector after reopen");
  assert.equal(await reasoning.getAttribute("value"), "high", "saved effort survives reopening");
  await selectAppOption(model, "gpt-5.6-sol");
  await wait(async () => (await optionCount(reasoning, "max")) === 1, "GPT-5.6 model-specific maximum effort");
  assert.equal(await reasoning.getAttribute("value"), "", "new model requires an explicit effort selection");
  assert.equal(await page.getByRole("button", { name: "Use this model" }).isDisabled(), true, "activation remains disabled until effort is selected");
  await selectAppOption(reasoning, "low");
  assert.equal(await fastMode.isChecked(), false, "Fast mode starts disabled");
  await fastMode.check();
  await page.getByRole("button", { name: "Use this model" }).click();
  await wait(() => activations.length === 2, "OAuth activation saves Fast mode");
  assert.deepEqual(activations[1], { account_id: "account-a", model: "gpt-5.6-sol", thinking_level: "low", fast_mode: true });
  await page.reload();
  await wait(() => modelRequests.length === 1, "catalog reload after enabling Fast mode");
  replyNext("account-a", firstCatalog);
  await wait(async () => await fastMode.count() === 1 && await fastMode.isChecked(), "saved Fast mode after reopen");
  await fastMode.uncheck();
  await page.getByRole("button", { name: "Use this model" }).click();
  await wait(() => activations.length === 3, "OAuth activation saves Standard mode");
  assert.equal(activations[2].fast_mode, false);
  await wait(async () => (await model.isEnabled()), "model selection after saving Standard mode");
  await selectAppOption(model, "gpt-6.1-sol");
  await wait(async () => (await optionCount(reasoning, "max")) === 1, "GPT-6.1 Sol reasoning choices");
  assert.equal(await optionCount(reasoning, "ultra"), 1, "model-advertised ultra level is preserved");
  assert.equal(await reasoning.getAttribute("value"), "", "another model also requires explicit effort selection");
  await selectAppOption(reasoning, "low");
  await selectAppOption(model, "gpt-4o");
  await wait(async () => (await reasoning.count()) === 0, "unsupported model hides reasoning control");
  await selectAppOption(model, "o3");
  await wait(async () => (await reasoning.count()) === 1, "supported model restores reasoning control");
  assert.equal(await optionCount(reasoning, "max"), 0, "o3 choices differ from GPT-5.6 choices");
  assert.equal(await optionCount(model, "o3"), 1);
  await new Promise((resolveWait) => setTimeout(resolveWait, 100));
  assert.equal(modelRequests.length, 0, "status refreshes do not storm model requests");

  await page.getByRole("button", { name: "Refresh model list" }).click();
  await wait(() => modelRequests.length === 1, "explicit account A refresh");
  await selectAppOption(page.getByRole("combobox").first(), "account-b");
  await wait(() => modelRequests.some((request) => request.accountId === "account-b"), "automatic account B catalog load");
  replyNext("account-b", { models: [{ id: "b-model", name: "B Model" }] });
  await wait(async () => (await model.getAttribute("value")) === "b-model", "account B model selection");
  assert.equal(await optionCount(model, "a-model"), 0, "old account catalog is hidden immediately");
  replyNext("account-a", { models: [{ id: "a-late", name: "Late A Model" }] });
  await new Promise((resolveWait) => setTimeout(resolveWait, 100));
  assert.equal(await optionCount(model, "a-late"), 0, "late account A response is rejected");

  await page.getByRole("button", { name: "Refresh model list" }).click();
  await wait(() => modelRequests.length === 1, "explicit account B refresh failure");
  replyNext("account-b", { detail: "synthetic failure" }, 500);
  await wait(async () => (await model.getAttribute("value")) === "b-model", "catalog retained after refresh failure");

  await page.getByRole("button", { name: "Refresh model list" }).click();
  await wait(() => modelRequests.length === 1, "explicit account B empty refresh");
  replyNext("account-b", { models: [] });
  await wait(async () => (await model.getAttribute("value")) === "", "empty catalog placeholder");
  assert.equal(await page.getByText("No models were returned.", { exact: true }).count(), 1);

  // Failed activation error survives status refresh and clears when activation succeeds.
  await selectAppOption(page.getByRole("combobox").first(), "account-a");
  await wait(() => modelRequests.some((request) => request.accountId === "account-a"), "reload account A for error isolation");
  replyNext("account-a", firstCatalog);
  await wait(async () => (await model.getAttribute("value")) === "gpt-5.6-sol", "account A restored");
  rejectNextActivation = true;
  await page.getByRole("button", { name: "Use this model" }).click();
  await page.getByRole("alert").getByText("Synthetic activation rejection.", { exact: true }).waitFor();
  await page.locator("[data-chatgpt-refresh]").click();
  await wait(() => modelRequests.some((request) => request.accountId === "account-a"), "status/model refresh after failed activation");
  replyNext("account-a", firstCatalog);
  await wait(async () => (await model.isEnabled()), "catalog ready after refresh");
  assert.equal(await page.getByRole("alert").getByText("Synthetic activation rejection.", { exact: true }).count(), 1, "refresh cannot wipe failed save error");
  await page.getByRole("button", { name: "Use this model" }).click();
  await wait(() => activations.length === 4, "succeeding activation clears prior save error");
  assert.equal(await page.getByRole("alert").getByText("Synthetic activation rejection.", { exact: true }).count(), 0);
  const account = page.getByRole("combobox").first();
  const signOut = page.getByRole("button", { name: "Sign out", exact: true });
  // Capture the first account change, before a later render can hide an enabled button.
  await account.evaluate((control, button) => {
    const observer = new MutationObserver(() => {
      observer.disconnect();
      window.logoutDisabledOnSelection = button.disabled;
    });
    observer.observe(control, { attributes: true, attributeFilter: ["value"] });
  }, await signOut.elementHandle());
  await selectAppOption(account, "account-b");
  await wait(() => modelRequests.some(request => request.accountId === "account-b"), "pending B catalog");
  assert.equal(await page.evaluate(() => window.logoutDisabledOnSelection), true, "logout is disabled on account change");
  assert.equal(await signOut.isDisabled(), true, "logout waits for the selected catalog");
  // Switch away to cancel B's first read. Its server response arrives after logout.
  await selectAppOption(account, "account-a");
  await wait(() => modelRequests.some(request => request.accountId === "account-a"), "read A before removing B");
  replyNext("account-a", firstCatalog);
  await wait(async () => await model.isEnabled(), "A catalog loaded");
  await selectAppOption(account, "account-b");
  await wait(() => modelRequests.filter(request => request.accountId === "account-b").length === 2, "fresh B catalog");
  replyNext("account-b", {models:[{id:"b-model", name:"B Model"}]}, 200, true);
  await signOut.click({timeout:3000});
  await wait(() => modelRequests.some(request => request.accountId === "account-a"), "return to active A after logout");
  assert.deepEqual(logouts, [{account_id: "account-b"}]);
  replyNext("account-a", firstCatalog);
  await wait(async () => await model.getAttribute("value") === activeModel, "active model restored");
  replyNext("account-b", {models:[{id:"removed-model", name:"Removed model"}]});
  assert.equal(await optionCount(account, "account-b"), 0);
  assert.equal(await optionCount(model, "removed-model"), 0);
  assert.equal(await account.getAttribute("value"), "account-a");
  await page.getByRole("button", { name: "Use this model" }).click();
  await wait(() => activations.length === 5, "remaining account can still activate its model");
  assert.equal(activations.at(-1).account_id, "account-a");
  assert.equal(activations.at(-1).model, activations[3].model);
  console.log("PASS: inactive account logout during catalog read preserves active account and model");
  console.log("ChatGPT OAuth model catalog: fast mode, auto-load, account isolation, late response rejection, and refresh retention passed");
} finally {
  if (browser) await browser.close();
  await new Promise((resolveServer) => server.close(resolveServer));
}
