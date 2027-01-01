import assert from "node:assert/strict";
import { build } from "esbuild";
import { chromium } from "playwright";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { en, openWorkspace } from "./test_sidebar_project_navigation_ui.mjs";

// Mount the connection owner and defer acknowledgements at desktop IPC, including endpoint changes.
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { useRuntimeConnection } from "./src/features/connection/use-runtime-connection";
    import { mockIPC } from "@tauri-apps/api/mocks";
    const calls = window.calls = [], scans = window.scans = [];
    window.nextEndpoint = "https://first.invalid";
    mockIPC((command, args) => {
      if (command === "start_backend") return { mode: "starting", endpoint: window.nextEndpoint, started: true };
      if (command === "fetch_app_bootstrap") return new Promise(resolve => calls.push({ options: args.request, resolve }));
      if (command === "refresh_projects") return new Promise(resolve => scans.push(resolve));
    }, { shouldMockEvents: true });
    function View() {
      const [error, setError] = React.useState("");
      const actions = window.actions = useRuntimeConnection({
        setError, onEndpointChanged: () => {}, actionErrorMessage: key => key,
      });
      return <output>{actions.bootstrap?.id || error || "waiting"}</output>;
    }
    createRoot(document.querySelector("main")).render(<View/>);
  ` }, bundle: true, write: false, platform: "browser", define: { "import.meta.env.DEV": "false" },
});
const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  await page.route("**/*", route => route.request().isNavigationRequest()
    ? route.fulfill({ contentType: "text/html", body: "<main></main>" }) : route.abort());
  await page.goto("https://connection.invalid/");
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  await page.waitForFunction(() => window.actions?.endpoint === window.nextEndpoint && !window.actions.loading);
  const count = () => page.evaluate(() => window.calls.length);
  const display = page.locator("output");
  const release = (index, id) => page.evaluate(async ([index, id]) => {
    window.calls[index].resolve({ ok: true, id, health: { projects: { projects: [] } } });
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  }, [index, id]);
  const burst = n => page.evaluate(n => {
    for (let i = 0; i < n; ++i) void window.actions.refreshSilently();
  }, n);
  await page.evaluate(() => window.actions.refreshProjectList());
  assert.equal(await page.evaluate(() => window.scans.length), 0, "no implicit scan while still starting");
  await burst(20);
  assert.equal(await count(), 1);
  await release(0, "progress-1");
  assert.equal(await display.innerText(), "progress-1");
  assert.equal(await count(), 2);
  await burst(8);
  await release(1, "progress-2");
  assert.equal(await display.innerText(), "progress-2");
  assert.equal(await count(), 3);
  await release(2, "latest");
  assert.equal(await display.innerText(), "latest");
  assert.equal(await count(), 3, "a burst leaves one coalesced follow-up");

  await burst(1);
  await page.evaluate(() => { void window.actions.refresh(); });
  await burst(1);
  assert.equal(await count(), 5);
  await release(3, "stale-silent");
  assert.equal(await display.innerText(), "latest");
  await release(4, "foreground");
  assert.equal(await display.innerText(), "foreground");
  assert.equal(await count(), 6);
  await release(5, "after-foreground");
  assert.equal(await display.innerText(), "after-foreground");

  await page.evaluate(() => { void window.actions.refreshProjectList(); void window.actions.refreshProjectList(); });
  assert.equal(await page.evaluate(() => window.scans.length), 1);
  await page.evaluate(() => window.scans[0]({ projects: [{ path: "/project" }] }));
  await burst(1);
  await page.evaluate(async () => {
    window.previous = window.actions;
    window.nextEndpoint = "https://second.invalid";
    await window.actions.startRuntime({ waitForBootstrap: false, retry: true });
  });
  await page.waitForFunction(() => window.actions.endpoint === window.nextEndpoint);
  await burst(1);
  assert.equal(await count(), 7);
  await release(6, "stale-before-ready");
  assert.equal(await display.innerText(), "waiting", "a stale reply must not restore a disconnected session");
  assert.equal(await count(), 8);
  await release(7, "new-session");
  assert.equal(await display.innerText(), "new-session");
  await page.evaluate(async () => {
    await window.previous.refreshSilently();
    await window.previous.refresh();
    window.actions.applyConfirmedHealth(window.previous.endpoint, { stale: true });
  });
  assert.equal(await count(), 8);
  assert.equal(await page.evaluate(() => window.actions.bootstrap.health.stale), undefined);
  await page.evaluate(() => window.actions.applyConfirmedHealth(window.actions.endpoint, { ok: true }));
  await page.waitForFunction(() => window.actions.bootstrap.health.ok);
  for (const options of await page.evaluate(() => window.calls.map(call => call.options))) {
    assert.equal(options.deferAgentCatalog, true);
    assert.equal(options.includeContinuations, false);
  }
  console.log("PASS: background progress, foreground priority, scan coalescing and endpoint ownership.");
} finally {
  await browser.close();
}

const fixture = await createStartupBrowserFixture();
const dispatch = Promise.withResolvers();
const reconnectTurn = Promise.withResolvers();
try {
  let requestDiagnostics = false;
  const { page, requests, composer, errors } = await openWorkspace(fixture.openStartup, {
    projects: [], health: { deferredDiagnostics: true }, beforeNavigate: page => page.clock.install(),
    respond: async ({ path }, route, bootstrap) => {
      const reply = json => route.fulfill({ json, headers: { "Access-Control-Allow-Origin": "*" } });
      if (path === "/api/app/bootstrap" && requestDiagnostics) {
        bootstrap.health.deferredDiagnostics = true;
        requestDiagnostics = false;
      }
      if (path === "/api/health") {
        bootstrap.health.deferredDiagnostics = false;
        await reply(bootstrap.health);
        return true;
      }
      if (path === "/api/app/agent/message") await dispatch.promise;
      if (path === "/api/app/skills/check") {
        await reply({ ok: true, checks: [] });
        return true;
      }
    },
  });
  const reads = path => requests.filter(entry => entry.path === path);
  await page.locator("html[data-vrcforge-sidebars=ready]").waitFor();
  const ready = await page.evaluate(() => ({
    shell: document.documentElement.dataset.vrcforgeShell, center: document.documentElement.dataset.vrcforgeCenter,
    mounted: window.__vrcforgeStartupMetrics.sidebarsMountedMs, hydrated: window.__vrcforgeStartupMetrics.sidebarsHydratedMs,
  }));
  assert.equal(ready.shell, "ready");
  assert.equal(ready.center, "ready");
  assert.ok(ready.mounted <= ready.hydrated);
  assert.equal(reads("/api/app/bootstrap").length, 1, "mounting a connected empty conversation is not a send boundary");
  assert.equal(reads("/api/app/skills").length, 0);
  assert.equal(reads("/api/app/runtime/snapshot").length, 0);
  assert.ok(reads("/api/app/agent/desktop-actions").length > 0);
  assert.ok(reads("/api/app/agent/desktop-actions").every(entry => entry.query.get("activeOnly") === "true"));
  const fullHealth = page.waitForResponse("**/api/health");
  await page.clock.fastForward(1400);
  await fullHealth;
  await page.clock.fastForward(1500);
  assert.equal(reads("/api/health").length, 1, "completed diagnostics do not start a refresh loop");

  await composer.fill("Check the workspace");
  await composer.click({ button: "right" });
  for (const label of [en.contextMenu.cut, en.contextMenu.copy, en.contextMenu.paste, en.contextMenu.selectAll]) {
    await page.getByText(label, { exact: true }).first().waitFor();
  }
  await page.getByText(en.contextMenu.selectAll, { exact: true }).click();
  assert.equal(await composer.evaluate(node => node.value.slice(node.selectionStart, node.selectionEnd)), "Check the workspace");
  const starting = page.waitForResponse("**/api/app/bootstrap?*");
  const message = page.waitForRequest("**/api/app/agent/message");
  await composer.press("Enter");
  await Promise.all([starting, message]);
  assert.equal(reads("/api/app/bootstrap").length, 2);
  const finishing = page.waitForResponse("**/api/app/bootstrap?*");
  dispatch.resolve();
  await finishing;
  assert.equal(reads("/api/app/bootstrap").length, 3, "the terminal boundary refreshes configuration once");
  assert.equal(reads("/api/app/skills").length, 0);
  const firstCatalog = page.waitForResponse("**/api/app/skills");
  await page.locator('[data-vrcforge-sidebar-nav="skills"]').click();
  await firstCatalog;
  requestDiagnostics = true;
  const deferredAgain = page.waitForResponse("**/api/app/bootstrap?*");
  const secondCatalog = page.waitForResponse("**/api/app/skills");
  await page.clock.fastForward(30000);
  await Promise.all([secondCatalog, deferredAgain]);
  const nextHealth = page.waitForResponse("**/api/health");
  await page.clock.fastForward(1500);
  await nextHealth;
  assert.equal(reads("/api/health").length, 2, "a newly deferred bootstrap re-arms complete diagnostics");
  assert.equal(reads("/api/app/skills").length, 2);
  await page.getByRole("button", { name: en.sidebar.tempChat, exact: true }).click();
  await page.clock.fastForward(30000);
  assert.equal(reads("/api/app/skills").length, 2, "leaving Skills stops its catalog polling");
  for (const { query } of reads("/api/app/bootstrap")) {
    assert.equal(query.get("deferAgentCatalog"), "true");
    assert.equal(query.get("includeContinuations"), "false");
  }
  assert.deepEqual(errors, []);
  console.log("PASS: app health, text editor menu, send/terminal lease refresh and deferred Skills polling.");
  await page.close();

  let connected = true;
  const reconnect = await openWorkspace(fixture.openStartup, {
    projects: [],
    beforeNavigate: async page => {
      await page.clock.install();
      await page.addInitScript(() => localStorage.setItem("vrcforge_developer_options_enabled", "true"));
    },
    respond: async ({ path }, route, bootstrap) => {
      if (path === "/api/app/bootstrap") bootstrap.ok = connected;
      if (path === "/api/app/agent/message") await reconnectTurn.promise;
    },
  });
  const app = reconnect.page;
  const core = app.locator('[data-vrcforge-status="core"]');
  await core.getByText(en.workspace.online, { exact: true }).waitFor();
  const bootCount = () => reconnect.requests.filter(entry => entry.path === "/api/app/bootstrap").length;
  async function poll(online) {
    connected = online;
    const read = app.waitForResponse("**/api/app/bootstrap?*");
    await app.clock.fastForward(5000);
    await read;
    await core.getByText(online ? en.workspace.online : en.workspace.notLoaded, { exact: true }).waitFor();
  }
  await poll(false);
  await poll(true);
  assert.equal(bootCount(), 3, "an idle reconnect needs no extra lease read");
  const started = app.waitForResponse("**/api/app/bootstrap?*");
  const firstPost = app.waitForRequest("**/api/app/agent/message");
  await reconnect.composer.fill("Hold this operation");
  await reconnect.composer.press("Enter");
  await Promise.all([started, firstPost]);
  assert.equal(bootCount(), 4);
  await poll(false);
  const refreshed = app.waitForResponse(response =>
    new URL(response.url()).pathname === "/api/app/bootstrap" && bootCount() === 7);
  await poll(true);
  await refreshed;
  assert.equal(bootCount(), 7, "an active run refreshes the configuration lease on reconnect");
  assert.deepEqual(reconnect.errors, []);
  console.log("PASS: idle and active runtime reconnection preserve their distinct refresh behavior.");
} finally {
  dispatch.resolve();
  reconnectTurn.resolve();
  await fixture.close();
}
