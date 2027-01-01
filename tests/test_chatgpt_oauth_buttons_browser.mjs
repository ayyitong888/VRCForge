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
  window.open = () => ({ opener: null, location: { replace() {} }, close() {} });
  function Fixture() {
    return <ChatGptOAuthSettings
      endpoint={location.origin}
      runtimeConnected={true}
      apiProvider="custom"
      apiModel=""
      savingApiConfig={false}
      testingProvider=""
      providerTestMessage=""
      onTestProvider={() => {}}
      onProviderConfigChanged={() => {}}
    />;
  }
  // Observe the committed account list before the passive effect reconciles the selection.
  function onCommit() {
    const panel = document.querySelector("[data-chatgpt-oauth-panel]");
    const selected = panel?.querySelector('[role="combobox"]');
    if (!selected || selected.value !== window.clickOnSelection) return;
    delete window.clickOnSelection;
    const login = [...panel.querySelectorAll("button")].find(b => b.textContent.includes(en.chatgptOAuth.continue));
    login.click();
  }
  createRoot(document.getElementById("root")).render(<React.Profiler id="accounts" onRender={onCommit}><Fixture /></React.Profiler>);
`;

const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: fixtureSource },
  bundle: true,
  write: false,
  format: "iife",
  jsx: "automatic",
  define: { "process.env.NODE_ENV": '"test"' },
});

const requests = [];
const pending = [];
let holdLogin = false;
let account = "current-account";
const server = createServer((req, res) => {
  if (req.url === "/api/chatgpt/status" && req.method === "GET") {
    const accounts = account ? [{ id: account, label: account, email: "", connected: false }] : [];
    res.setHeader("Content-Type", "application/json");
    return res.end(JSON.stringify({ accounts, pending: false, error: "", activeAccountId: "", activeModel: "" }));
  }
  if (req.url === "/api/chatgpt/login" && req.method === "POST") {
    let body = "";
    req.on("data", (chunk) => { body += chunk; });
    req.on("end", () => {
      requests.push(JSON.parse(body));
      if (holdLogin) {
        pending.push(res);
        return;
      }
      res.setHeader("Content-Type", "application/json");
      res.end(JSON.stringify({ authorizationUrl: "https://auth.openai.com/api/accounts/authorize?synthetic=1" }));
    });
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

let browser;
try {
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage();
  page.setDefaultTimeout(4500);
  const wait = async (predicate, label) => {
    for (let i = 0; i < 300; i += 1) {
      if (await predicate()) return;
      await new Promise((resolveWait) => setTimeout(resolveWait, 10));
    }
    assert.fail(`timed out: ${label}`);
  };
  await page.goto(`http://127.0.0.1:${server.address().port}/`);
  await wait(async () => (await page.getByRole("combobox").first().getAttribute("value")) === "current-account", "initial account selection");

  await page.getByRole("button", { name: "Sign in to ChatGPT" }).click();
  await wait(() => requests.length === 1, "ordinary login request");
  assert.equal(requests[0].account_id, "current-account", "ordinary login uses the selected existing account");
  await page.getByRole("button", { name: "Add another account" }).click();
  await wait(() => requests.length === 2, "add-account request");
  assert.equal(requests[1].account_id, "", "add-account always uses dynamic registration");
  const refresh = page.getByRole("button", { name: "Refresh model list" });
  const login = page.getByRole("button", { name: "Sign in to ChatGPT" });
  await refresh.click({ trial: true });
  holdLogin = true;
  account = "replacement-account";
  await page.evaluate((value) => { window.clickOnSelection = value; }, account);
  await refresh.click();
  await wait(() => pending.length === 1, "stale selection at account replacement");
  assert.equal(requests[2].account_id, "", "a stale ID must not be sent or silently replaced with another ID");

  // The change of account invalidated the first action. A new login must be
  // available even while the old request is outstanding.
  await login.click();
  await wait(() => pending.length === 2, "login with the replacement account");
  assert.equal(requests[3].account_id, account);
  const stale = page.waitForResponse(response => response.status() === 409);
  pending.shift().writeHead(409, { "content-type": "application/json" }).end(JSON.stringify({ error: "previous account" }));
  await (await stale).finished();
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  assert.equal(await login.isDisabled(), true, "old completion must not release the new login");
  assert.equal(await page.getByRole("alert").count(), 0, "old error must not surface for the new account");
  pending.shift().writeHead(200, { "content-type": "application/json" }).end(JSON.stringify({ authorizationUrl: "https://example.invalid/authorize" }));
  holdLogin = false;
  await refresh.click({ trial: true });
  account = "";
  await page.evaluate(() => { window.clickOnSelection = ""; });
  await refresh.click();
  await wait(() => requests.length === 5, "stale selection with empty account list");
  assert.equal(requests[4].account_id, "");
  await login.click();
  await wait(() => requests.length === 6, "empty account list login");
  assert.equal(requests[5].account_id, "");
  await page.route("**/api/chatgpt/status", (route) => route.fulfill({ status: 503, json: { error: "no status" } }));
  await page.reload();
  await page.getByRole("button", { name: "Sign in to ChatGPT" }).click();
  await wait(() => requests.length === 7, "login with unavailable status");
  assert.equal(requests.at(-1).account_id, "");

  console.log("Rendered OAuth login and add-account buttons sent current, replaced and empty account payloads");
} finally {
  for (const response of pending) response.end();
  if (browser) await browser.close();
  await new Promise((resolveServer) => server.close(resolveServer));
}
