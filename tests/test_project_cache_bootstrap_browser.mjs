import assert from "node:assert/strict";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { readFile } from "node:fs/promises";
import { build, stop } from "esbuild";

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
let releaseBootstrap;
const heldBootstrap = new Promise((resolve) => { releaseBootstrap = resolve; });
let bootstrapRequests = 0;
let failNextBootstrap = false;
let manualRefreshRequests = 0;
let releaseManual;
const heldManual = new Promise((resolve) => { releaseManual = resolve; });

const server = createServer(async (req, res) => {
  if (req.url === "/fixture.js") {
    res.setHeader("Content-Type", "text/javascript");
    res.end(bundle.outputFiles[0].text);
    return;
  }
  if (req.url === "/api/app/session") {
    res.setHeader("Content-Type", "application/json");
    res.end(JSON.stringify({ appSessionToken: "fixture-session" }));
    return;
  }
  if (req.url?.startsWith("/api/app/bootstrap")) {
    bootstrapRequests += 1;
    const url = new URL(req.url, "http://127.0.0.1");
    assert.equal(url.searchParams.get("refreshProjects"), bootstrapRequests === 1 ? "true" : null);
    assert.equal(url.searchParams.get("deferAgentCatalog"), "true");
    assert.equal(url.searchParams.get("includeContinuations"), "false");
    if (bootstrapRequests === 1) await heldBootstrap;
    if (failNextBootstrap) {
      failNextBootstrap = false;
      res.statusCode = 503;
      res.end("temporary bootstrap failure");
      return;
    }
    res.setHeader("Content-Type", "application/json");
    res.end(JSON.stringify({
      ok: true,
      health: { projects: { projects: [{ name: "Disk cached project" }], scan: { status: "ready", cached: true } }, components: {} },
      app: { name: "VRCForge", surface: "desktop", browserRequired: false, legacyDashboardDebugOnly: false },
      permission: {}, advancedSettings: {}, agentManifest: { skills: [] },
    }));
    return;
  }
  if (req.method === "POST" && req.url === "/api/projects/refresh") {
    manualRefreshRequests += 1;
    await heldManual;
    res.setHeader("Content-Type", "application/json");
    res.end(JSON.stringify({ projects: [{ name: "Fresh manual project" }], scan: { status: "ready", cached: false } }));
    return;
  }
  res.end('<div id="root"></div><div id="header"></div><script type="module" src="/fixture.js"></script>');
});

await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
const endpoint = `http://127.0.0.1:${server.address().port}`;
const bundle = await build({
  stdin: {
    resolveDir: process.cwd(),
    loader: "tsx",
    contents: `
      import React from "react";
      import { createRoot } from "react-dom/client";
      import i18n from "i18next";
      import { initReactI18next } from "react-i18next";
      import en from "./src/locales/en-US.json";
      import { useRuntimeConnection } from "./src/features/connection/use-runtime-connection";
      import { WorkspaceHeader } from "./src/components/workspace/workspace-header";
      await i18n.use(initReactI18next).init({ lng: "en", resources: { en: { translation: en } } });
      const root = createRoot(document.getElementById("root"));
      const headerRoot = createRoot(document.getElementById("header"));
      const noop = () => {};
      window.renderStartupHeader = (runtimeStartupPhase, cachedListAvailable = false) => headerRoot.render(
        <WorkspaceHeader activeProjectLabel="Project" activeView="chat" activeChatTitle="" theme="light"
          showDoctorStartupPrompt={false} hasStartupIssue={false} healthErrors={0} healthWarnings={0}
          startupIssue="" loadingDoctor={false} loading={false} error="" onToggleTheme={noop}
          onOpenDoctor={noop} onRetryStartupOrHealth={noop} onDismissDoctorPrompt={noop}
          onStartRuntime={noop} runtimeStartupPhase={runtimeStartupPhase} cachedListAvailable={cachedListAvailable} />
      );
      function Harness() {
        const connection = useRuntimeConnection({ setError: noop, onEndpointChanged: noop, actionErrorMessage: (key) => key });
        window.testApi = connection;
        return null;
      }
      root.render(<Harness />);
    `,
  },
  bundle: true,
  write: false,
  format: "esm",
  platform: "browser",
  target: "es2022",
  define: { "import.meta.env.DEV": "false" },
  plugins: [{
    name: "fixture-endpoint",
    setup(build) {
      build.onLoad({ filter: /app-runtime\.ts$/ }, async (args) => ({
        contents: (await readFile(args.path, "utf8")).replace('"http://127.0.0.1:8757"', JSON.stringify(endpoint)),
        loader: "ts",
      }));
    },
  }],
});

let browser;
try {
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage();
  await page.addInitScript(() => localStorage.setItem("vrcforge_project_snapshot_cache", JSON.stringify({ projects: [{ name: "Disk cached project" }], scan: { status: "ready", cached: true } })));
  const startupRequest = page.waitForRequest("**/api/app/bootstrap?*", { timeout: 3000 });
  await page.goto(endpoint);
  await startupRequest;
  await page.evaluate(() => window.renderStartupHeader("starting", true));
  const startupStatus = page.getByRole("status");
  await startupStatus.getByText("Starting the local runtime…").waitFor({ timeout: 3000 });
  await startupStatus.getByText("You can browse the cached list.").waitFor({ timeout: 3000 });
  assert.equal(await page.getByRole("button").first().isEnabled(), true, "the header remains usable while the runtime starts");
  await page.evaluate(() => window.renderStartupHeader("loadingWorkspace", true));
  await startupStatus.getByText("Runtime connected. Syncing the workspace…").waitFor({ timeout: 3000 });
  await page.evaluate(() => window.renderStartupHeader("loadingChats"));
  await startupStatus.getByText("Loading conversations…").waitFor({ timeout: 3000 });
  assert.equal(await startupStatus.getByText("You can browse the cached list.").count(), 0);
  await page.evaluate(() => window.renderStartupHeader());
  await startupStatus.waitFor({ state: "hidden", timeout: 3000 });
  assert.equal(bootstrapRequests, 1, "startup must fetch exactly one cached bootstrap snapshot");
  assert.equal(manualRefreshRequests, 0, "startup must not request a blocking manual scan");
  assert.equal(await page.evaluate(() => window.testApi.runtimeConnected), false, "a cache is not a connection");
  const manualRequest = page.waitForRequest("**/api/projects/refresh", { timeout: 3000 });
  const manual = page.evaluate(() => window.testApi.refreshProjectList(undefined, { allowDuringStartup: true, throwOnError: true }));
  await manualRequest;
  assert.equal(await page.evaluate(() => window.testApi.cachedProjectSnapshot.projects[0].name), "Disk cached project");
  releaseManual();
  await manual;
  assert.equal(manualRefreshRequests, 1, "explicit refresh must call the fresh-scan endpoint");
  assert.equal(await page.evaluate(() => window.testApi.bootstrap), null, "cached projects remain browseable before bootstrap arrives");
  releaseBootstrap();
  await page.waitForFunction(() => window.testApi.runtimeConnected, undefined, { timeout: 3000 });
  assert.equal(await page.evaluate(() => window.testApi.bootstrap.health.projects.projects[0].name), "Fresh manual project", "late startup bootstrap must preserve the newer manual project scan");
  assert.equal(await page.evaluate(() => window.testApi.cachedProjectSnapshot.projects[0].name), "Fresh manual project", "the newer scan must update the cached project list");

  failNextBootstrap = true;
  const failed = await page.evaluate(async () => {
    try {
      await window.testApi.refresh();
      return false;
    } catch {
      return true;
    }
  });
  assert.equal(failed, true, "a failed explicit bootstrap refresh must reject");
  const failedCount = bootstrapRequests;
  await page.evaluate(() => window.testApi.refresh());
  assert.equal(bootstrapRequests, failedCount + 1, "a later explicit refresh must retry after failure");
  assert.equal(await page.evaluate(() => window.testApi.bootstrap.health.projects.projects[0].name), "Disk cached project", "a later successful bootstrap must accept its current snapshot");
  console.log("PASS real connection hook startup, cached project scan race, and retry after failure");
} finally {
  releaseBootstrap();
  releaseManual();
  await browser?.close();
  server.closeAllConnections();
  await new Promise((resolve) => server.close(resolve));
  stop();
}
