// Run against a production frontend directory or a Vite dev URL:
// node src/components/settings/checkpoint-storage-browser.test.mjs [dist]
// PowerShell: $env:VRCFORGE_TEST_FRONTEND_URL='http://127.0.0.1:1423'; node src/components/settings/checkpoint-storage-browser.test.mjs
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createServer } from "node:http";
import { extname, resolve, sep } from "node:path";
import { chromium } from "playwright";

const frontendUrl = process.env.VRCFORGE_TEST_FRONTEND_URL?.replace(/\/$/, "");
const frontend = resolve(process.argv[2] || "dist");
const contentTypes = { ".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".woff2": "font/woff2" };
const ui = frontendUrl ? null : createServer(async (request, response) => {
  const url = new URL(request.url, "http://localhost");
  const file = resolve(frontend, url.pathname === "/" ? "index.html" : "." + url.pathname);
  if (!file.startsWith(frontend + sep)) {
    response.writeHead(403).end();
    return;
  }
  try {
    const body = await readFile(file);
    response.writeHead(200, { "Content-Type": contentTypes[extname(file)] || "application/octet-stream" }).end(body);
  } catch {
    response.writeHead(404).end();
  }
});
if (ui) await new Promise((ready) => ui.listen(0, "127.0.0.1", ready));

const origin = frontendUrl || `http://127.0.0.1:${ui.address().port}`;
const endpoint = "http://127.0.0.1:8757";
const usage = { ok: true, directory: "/fixture", sizeBytes: 2 * 1024 * 1024,
  protectedSizeBytes: 1.5 * 1024 * 1024, maxSizeMb: 1, archiveCount: 1, archives: [] };
const bootstrap = { ok: true, app: { name: "VRCForge" }, health: { ok: true, version: "fixture", components: {} },
  apiConfig: { provider: "custom", configured: true, base_url: "", model: "fixture", api_type: "auto" }, permission: { pending: [] }, approvals: [] };
let browser;
let quotaPolls = 0;
let autoCheckpointsEnabled;
let failNextCheckpointSettingUpdate = false;
const checkpointSettingWrites = [];
try {
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage();
  page.setDefaultTimeout(8_000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("console", (message) => {
    if (message.text().startsWith("[vrcforge:render-crash]")) console.error(message.text());
  });
  await page.addInitScript(() => {
    localStorage.setItem("vrcforge_onboarded", "true");
    localStorage.setItem("vrcforge-locale", "en-US");
    localStorage.setItem("vrcforge_startup_animation", "false");
  });
  await page.route("**/*", async (route) => {
    const url = new URL(route.request().url());
    if (url.origin === origin) return route.continue();
    if (url.origin !== endpoint) return route.abort();
    let json;
    switch (url.pathname) {
      case "/api/app/bootstrap":
        json = bootstrap;
        break;
      case "/api/app/checkpoint-archive-usage":
        quotaPolls++;
        json = usage;
        break;
      case "/api/app/external-agent/connectors":
        json = { ok: true, clients: [], gateway: { checkpointArchiveMaxSizeMb: 1,
          ...(autoCheckpointsEnabled === undefined ? {} : { autoCheckpointsEnabled }), checkpointArchiveUsage: usage } };
        break;
      case "/api/app/external-agent/gateway": {
        assert.equal(route.request().method(), "POST");
        const request = route.request().postDataJSON();
        checkpointSettingWrites.push(request);
        if (failNextCheckpointSettingUpdate) {
          failNextCheckpointSettingUpdate = false;
          return route.fulfill({ status: 500, json: { detail: "simulated checkpoint setting failure" },
            headers: { "Access-Control-Allow-Origin": "*" } });
        }
        autoCheckpointsEnabled = request.autoCheckpointsEnabled;
        json = { ok: true, clients: [], gateway: { checkpointArchiveMaxSizeMb: 1, autoCheckpointsEnabled, checkpointArchiveUsage: usage } };
        break;
      }
      case "/api/app/agent-notes":
        json = { ok: true, content: "", path: "" };
        break;
      case "/api/app/diagnostics":
        json = { ok: true, logLevel: "info", debugLogging: false, retentionDays: 5,
          maxFiles: 10, maxTotalBytes: 1_048_576, maxFileBytes: 65_536 };
        break;
      case "/api/app/agent/memory/review":
        json = { ok: true, runStatus: { state: "idle" }, candidates: [] };
        break;
      case "/api/app/settings/data-root":
        json = { path: "/fixture/data", writable: true, inProgramFiles: false, migrated: false };
        break;
      default:
        json = { ok: true, entries: [], chats: [], tasks: [], actions: [], questions: [],
          runs: [], items: [], sources: [], recoveries: [], approvals: [], settings: {} };
    }
    return route.fulfill({ json, headers: { "Access-Control-Allow-Origin": "*" } });
  });

  async function openApp(reload = false) {
    const connected = page.waitForResponse((response) => response.url().startsWith(endpoint + "/api/app/bootstrap"));
    if (reload) await page.reload();
    else await page.goto(origin);
    await connected;
    await page.getByRole("button", { name: "Settings", exact: true }).waitFor();
  }

  await page.clock.install();
  await openApp();
  await page.clock.fastForward(61_000);
  await openApp(true);
  usage.sizeBytes++;
  await page.clock.fastForward(61_000);
  assert.equal(quotaPolls, 0, "daily quota must not be polled globally at startup or after reconnect");
  assert.equal(await page.getByRole("dialog").count(), 0, "daily quota must not interrupt the App");

  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await page.getByRole("button", { name: "Storage", exact: true }).click();
  const capacity = page.locator("[data-checkpoint-archive-quota=capacity]");
  await capacity.waitFor();
  await page.waitForFunction(() => document.querySelector("[data-checkpoint-archive-quota=capacity]")?.dataset.limitState === "over");
  await page.getByRole("status").filter({ hasText: "protected from automatic cleanup alone" }).waitFor();
  const automaticCheckpoints = page.getByRole("checkbox", { name: /automatic checkpoints/i });
  await automaticCheckpoints.waitFor();
  assert.equal(await automaticCheckpoints.getAttribute("aria-checked"), "true", "missing setting defaults to enabled");
  await automaticCheckpoints.click();
  await automaticCheckpoints.and(page.locator('[aria-checked="false"]')).waitFor();
  assert.deepEqual(checkpointSettingWrites, [{ autoCheckpointsEnabled: false }], "toggle sends the persisted field through the gateway API");

  failNextCheckpointSettingUpdate = true;
  await automaticCheckpoints.click();
  await page.locator("[data-workspace-error]").filter({ hasText: "simulated checkpoint setting failure" }).waitFor();
  assert.equal(await automaticCheckpoints.getAttribute("aria-checked"), "false", "failed save keeps the last confirmed setting");
  assert.deepEqual(checkpointSettingWrites, [{ autoCheckpointsEnabled: false }, { autoCheckpointsEnabled: true }]);
  assert.deepEqual(errors, []);
  console.log("PASS: no global quota reads or dialog after startup, 60-second intervals and reload; Storage shows the overage; automatic checkpoints default on, save the gateway setting, and retain the confirmed value after a failed save.");
} finally {
  await browser?.close();
  if (ui) {
    ui.closeAllConnections();
    await new Promise((done) => ui.close(done));
  }
}
