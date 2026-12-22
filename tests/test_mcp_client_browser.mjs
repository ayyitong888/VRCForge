import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { build } from "esbuild";
import { chromium } from "playwright";
import postcss from "postcss";
import tailwindcss from "tailwindcss";
import { selectAppOption } from "./fixtures/app-select.mjs";

const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { createRoot } from "react-dom/client";
    import { initializeI18n, setLocale } from "./src/i18n";
    import { setAppSessionToken } from "./src/lib/api/http";
    import { McpSettingsSection } from "./src/components/settings/mcp-settings-section";
    setAppSessionToken("fixture");
    window.setLocale = setLocale;
    initializeI18n().then(() => createRoot(document.getElementById("root")).render(
      <McpSettingsSection endpoint={location.origin} runtimeConnected>Gateway</McpSettingsSection>
    ));
  ` },
  bundle: true, write: false, format: "iife", jsx: "automatic",
});
const css = await postcss([tailwindcss]).process("@tailwind base; @tailwind components; @tailwind utilities;", { from: "src/styles.css" });
const theme = await readFile("src/theme.css", "utf8");
const browser = await chromium.launch({ channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge", headless: true });
try {
  const page = await browser.newPage({ viewport: { width: 800, height: 840 }, locale: "en-US" });
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  const requests = [];
  let servers = [];
  let failure;
  const origin = "http://127.0.0.1:8757";
  // Fulfill every request in memory, including the document. Never use a live runtime.
  await page.route("**/*", async (route) => {
    const req = route.request();
    if (req.url() === origin + "/") return route.fulfill({ contentType: "text/html",
      body: `<!doctype html><meta charset=utf-8><style>${theme}\n${css.css}</style><div id="root"></div><script src="/fixture.js"></script>` });
    if (req.url() === origin + "/fixture.js") return route.fulfill({ contentType: "text/javascript", body: bundle.outputFiles[0].text });
    if (req.url() !== origin + "/api/app/mcp-client") return route.abort();
    if (req.headers().authorization !== "Bearer fixture") errors.push("missing app auth");
    requests.push(req.method() === "POST" ? req.postDataJSON() : req.method());
    if (failure) return route.fulfill({ status: 400, json: { detail: failure } });
    return route.fulfill({ json: { ok: true, servers } });
  });
  const button = (name, root = page) => root.getByRole("button", { name, exact: true });
  const field = (name) => page.getByLabel(name, { exact: true });
  const tab = (name) => page.getByRole("tab", { name, exact: true });
  const row = (name) => page.getByRole("region", { name, exact: true });
  const last = () => requests.at(-1);
  await page.goto(origin);
  await page.getByText("Gateway").waitFor();
  assert.deepEqual(requests, []);
  await tab("Client").click();
  await button("Add server").click();
  assert.deepEqual(requests, ["GET"]);
  await field("Server name").fill("local");
  await field("Command").fill("node");
  await button("Add argument").click();
  await field("Argument 1").fill("folder with spaces/server.js");
  await button("Add variable").click();
  await field("Key").fill("API_KEY");
  await field("Value").fill("dummy-value");
  assert.equal(await field("Value").getAttribute("type"), "password");
  const local = { name: "local", type: "stdio", command: "node", args: ["folder with spaces/server.js"],
    enabled: false, status: "disabled", tools: [], readOnlyTools: [], envKeys: ["API_KEY"], headerKeys: [] };
  servers = [local];
  await button("Save").click();
  await row("local").getByText("Disabled").waitFor();
  assert.deepEqual(last(), { action: "save", name: "local", config: {
    type: "stdio", command: "node", args: local.args, env: { API_KEY: "dummy-value" } } });
  await button("Edit").click();
  assert.ok(await field("Server name").evaluate((element) => element.readOnly));
  assert.equal(await page.locator('input[type="password"]').count(), 0);
  assert.ok(!(await page.content()).includes("dummy-value"));
  await button("Save").click();
  await button("Edit").waitFor();
  assert.deepEqual(last().config, { type: "stdio", command: "node", args: local.args });
  await button("Edit").click();
  await field("Command").fill("node-new");
  assert.ok(await button("Save").isDisabled());
  assert.ok(await button("Cancel").isEnabled());
  await page.getByRole("checkbox").click();
  servers = [{ ...local, command: "node-new", envKeys: [] }];
  await button("Save").click();
  await button("Enable").waitFor();
  assert.deepEqual(last().config.env, {});

  const connecting = { ...servers[0], enabled: true, status: "connecting" };
  servers = [connecting];
  await button("Enable").click();
  await page.getByText("Connecting", { exact: true }).waitFor();
  assert.deepEqual(last(), { action: "enable", name: "local" });
  servers = [{ ...connecting, status: "error", error: "Offline fixture" }];
  await page.getByText("Offline fixture").waitFor();
  assert.equal(last(), "GET");
  servers = [connecting];
  await button("Retry").click();
  await page.getByText("Connecting", { exact: true }).waitFor();
  assert.deepEqual(last(), { action: "retry", name: "local" });
  const connected = { ...connecting, status: "connected",
    tools: [{ name: "raw.lookup", description: "Read a document" }, { name: "write", description: "Change a document" }] };
  servers = [connected];
  await page.getByText("Tools (2)").click();
  await page.getByText("Read a document").waitFor();
  assert.equal(await page.getByRole("checkbox", { checked: true }).count(), 0);
  await field("Trust raw.lookup as read-only").click();
  servers = [{ ...connected, readOnlyTools: ["raw.lookup"] }];
  await button("Save tool trust").click();
  await page.locator("details:not([open])").waitFor();
  assert.deepEqual(last(), { action: "trust", name: "local", readOnlyTools: ["raw.lookup"] });
  await page.getByText("Tools (2)").click();
  assert.ok(await field("Trust raw.lookup as read-only").isChecked());
  assert.ok(!await field("Trust write as read-only").isChecked());
  if (process.env.VRCFORGE_SCREENSHOT_DIR) await page.screenshot({ path: process.env.VRCFORGE_SCREENSHOT_DIR + "/mcp-client.png" });
  servers = [local];
  await button("Disable").click();
  await button("Enable").waitFor();
  assert.deepEqual(last(), { action: "disable", name: "local" });
  await button("Import JSON").click();
  await field("mcpServers JSON").fill("{");
  await button("Import JSON").click();
  await page.getByRole("alert").waitFor();
  assert.equal(last().action, "disable");
  const mcpServers = { remote: { url: "https://example.org/mcp", headers: { Authorization: "dummy-http" } } };
  await field("mcpServers JSON").fill(JSON.stringify({ mcpServers }));
  failure = "Duplicate fixture";
  await button("Import JSON").click();
  await page.getByText("Duplicate fixture").waitFor();
  failure = undefined;
  const remote = { name: "remote", type: "http", url: mcpServers.remote.url, headerKeys: ["Authorization"],
    enabled: false, status: "disabled", tools: [], readOnlyTools: [], envKeys: [] };
  servers = [local, remote];
  await button("Import JSON").click();
  await row("remote").waitFor();
  assert.deepEqual(last(), { action: "import", mcpServers });
  assert.equal(await button("Enable").count(), 2);
  await button("Edit", row("remote")).click();
  assert.equal(await field("Server URL").inputValue(), remote.url);
  assert.ok(!(await page.content()).includes("dummy-http"));
  await page.getByRole("checkbox").click();
  await button("Add header").click();
  await field("Key").fill("Authorization");
  await field("Value").fill("replacement");
  await page.setViewportSize({ width: 320, height: 820 });
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await button("Save").click();
  await row("remote").waitFor();
  assert.deepEqual(last(), { action: "save", name: "remote", config: {
    type: "http", url: remote.url, headers: { Authorization: "replacement" } } });
  await button("Remove", row("remote")).click();
  await button("Cancel", page.getByRole("dialog")).click();
  assert.equal(last().action, "save");
  await button("Remove", row("remote")).click();
  servers = [local];
  await button("Remove", page.getByRole("dialog")).click();
  await row("remote").waitFor({ state: "detached" });
  assert.deepEqual(last(), { action: "remove", name: "remote" });
  await button("Add server").click();
  await selectAppOption(page.getByRole("combobox"), "http");
  await field("Server URL").waitFor();
  await button("Cancel").click();
  const http = { ...remote, headerKeys: [], enabled: true, status: "error" };
  servers = [
    http, connected,
    { ...http, name: "off", enabled: false, status: "disabled" },
    { ...http, name: "custom", headerKeys: ["aUtHoRiZaTiOn"] },
    { ...http, name: "insecure", url: "http://127.0.0.1.example.org/mcp" },
    { ...http, name: "ipv4", url: "http://127.0.0.1:9001/mcp" },
    { ...http, name: "ipv6", url: "http://[::1]:9002/mcp" },
    { ...http, name: "hostname", url: "http://localhost:9003/mcp" },
  ];
  const login = (name) => button("Sign in with browser", row(name));
  await button("Refresh").click();
  await login("remote").waitFor();
  for (const name of ["ipv4", "ipv6", "hostname"]) assert.ok(await login(name).isVisible(), name);
  for (const name of ["local", "off", "custom", "insecure"]) assert.equal(await login(name).count(), 0, name);
  const authorizing = { ...http, status: "authorizing" };
  servers = [authorizing];
  await login("remote").click();
  await page.getByText("Waiting for browser sign-in").waitFor();
  assert.deepEqual(last(), { action: "login", name: "remote" });
  assert.equal(await login("remote").count(), 0);
  servers = [{ ...http, enabled: false, status: "disabled" }];
  await button("Cancel sign-in and disable").click();
  await button("Enable").waitFor();
  assert.deepEqual(last(), { action: "disable", name: "remote" });
  servers = [{ ...http, oauthSignedIn: true, error: "Session expired" }];
  await button("Enable").click();
  await page.getByText("Session expired").waitFor();
  assert.ok(await button("Sign out").isEnabled());
  servers = [authorizing];
  await button("Sign in again with browser").click();
  await page.getByText("Waiting for browser sign-in").waitFor();
  assert.deepEqual(last(), { action: "login", name: "remote" });
  servers = [{ ...http, status: "connected", oauthSignedIn: true, capabilities: ["resources", "prompts"] }];
  await page.getByText("The agent can read resources from this server.").waitFor();
  assert.equal(last(), "GET");
  assert.ok(await page.getByText("The agent can retrieve prompt templates from this server.").isVisible());
  assert.ok(await page.getByText("Tools (0)").isVisible());
  assert.equal(await login("remote").count(), 0);
  for (const [locale, client, logout] of [["zh-CN", "客户端", "退出登录"], ["zh-TW", "用戶端", "登出"], ["ja-JP", "クライアント", "ログアウト"], ["en-US", "Client", "Sign out"]]) {
    await page.evaluate((locale) => window.setLocale(locale), locale);
    await tab(client).waitFor();
    await button(logout).waitFor();
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), locale);
  }
  servers = [{ ...http, enabled: false, status: "disabled", oauthSignedIn: false }];
  await button("Sign out").click();
  await button("Enable").waitFor();
  assert.deepEqual(last(), { action: "logout", name: "remote" });
  assert.equal(await button("Sign out").count(), 0);
  assert.equal(await page.getByText("The agent can read resources from this server.").count(), 0);
  await tab("Server").click();
  await page.evaluate(() => {
    window.calls = [];
    window.__TAURI_INTERNALS__ = { invoke: async (command, args) => {
      window.calls.push({ command, args });
      return { ok: true, servers: [] };
    } };
  });
  const count = requests.length;
  await tab("Client").click();
  await button("Import JSON").click();
  await field("mcpServers JSON").fill(JSON.stringify({ mcpServers }));
  await button("Import JSON").click();
  await button("Add server").waitFor();
  assert.deepEqual(await page.evaluate(() => window.calls), [
    { command: "fetch_mcp_client", args: {} },
    { command: "update_mcp_client", args: { request: { action: "import", mcpServers } } },
  ]);
  assert.equal(requests.length, count);
  assert.deepEqual(errors, []);
  console.log("PASS MCP client: authenticated HTTP, typed IPC, editing, secrets, import, lifecycle, polling, tool trust, browser login, capabilities, locales and narrow layout.");
} finally {
  await browser.close();
}
