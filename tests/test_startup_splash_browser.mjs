import assert from "node:assert/strict";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createRequire } from "node:module";
import { pathToFileURL } from "node:url";
import { createServer } from "vite";

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
export const splash = "main[data-vrcforge-startup-shell]";
const statusEvent = "vrcforge-backend-start-status";

async function checkStartupReads(page, retry) {
  const { starts, bootstrap, catalogs } = await page.evaluate(() => {
    const { starts, bootstrap, catalogs } = window.startupReplay;
    return { starts, bootstrap, catalogs };
  });
  assert.deepEqual(starts, retry ? [{ retry: false, listeners: 1 }, { retry: true, listeners: 1 }]
    : [{ retry: false, listeners: 1 }], "register exactly one status listener before starting");
  assert.equal(bootstrap.length, 1, "only the successful startup reads bootstrap");
  assert.equal(bootstrap[0].refreshProjects, true);
  assert.equal(bootstrap[0].deferAgentCatalog, true);
  assert.equal(bootstrap[0].includeContinuations, false);
  assert.equal(catalogs, 0, "the first chat screen must not load the Skills catalog");
}

export async function createStartupBrowserFixture() {
  const cacheDir = await mkdtemp(join(tmpdir(), "vrcforge-browser-"));
  let browser, server;
  async function close() {
    try {
      await Promise.all([browser?.close(), server?.close()]);
    } finally {
      await rm(cacheDir, { recursive: true, force: true, maxRetries: 3 });
    }
  }
  try {
    server = await createServer({ cacheDir, configLoader: "runner",
      server: { host: "127.0.0.1", port: 0, strictPort: false, hmr: false },
    });
    await server.listen();
    const origin = `http://127.0.0.1:${server.httpServer.address().port}`;
    browser = await chromium.launch({
      headless: true,
      channel: process.env.VRCFORGE_BROWSER_CHANNEL || (process.platform === "win32" ? "msedge" : undefined),
    });

    async function openStartup({
      desktop = true,
      locale = "en-US",
      enabled = true,
      reducedMotion = "no-preference",
      listenerFails = false,
      connected = false,
      debug,
      viewport = { width: 1120, height: 800 },
      beforeNavigate,
      expectLoadFailure = false,
    } = {}) {
      const page = await browser.newPage({ viewport, reducedMotion });
      await page.route("**/*", (route) => new URL(route.request().url()).origin === origin ? route.continue() : route.abort());
      await page.addInitScript(({ desktop, enabled, locale, splash, statusEvent, listenerFails, connected }) => {
        localStorage.setItem("vrcforge_onboarded", "true");
        localStorage.setItem("vrcforge-locale", locale);
        if (!enabled) localStorage.setItem("vrcforge_startup_animation", "false");

        const replay = window.startupReplay = { removedAt: null, mountedAtRemoval: false, invoked: 0, phases: [], starts: [], bootstrap: [], catalogs: 0 };
        const observer = new MutationObserver((records) => {
          for (const record of records) {
            if (record.attributeName === "data-startup-phase" && record.target.matches(splash)) {
              const phase = record.target.dataset.startupPhase;
              if (phase !== replay.phases.at(-1)?.phase) replay.phases.push({ phase, at: performance.now() });
            }
            const removedShell = [...record.removedNodes].find((node) => node instanceof Element && node.matches(splash));
            if (removedShell) {
              replay.removedAt = performance.now();
              replay.mountedAtRemoval = document.documentElement.dataset.vrcforgeShell === "ready";
              replay.sketch = removedShell.querySelector("canvas.startup-sketch");
              observer.disconnect();
            }
          }
        });
        observer.observe(document, { subtree: true, childList: true, attributes: true, attributeFilter: ["data-startup-phase"] });

        if (!desktop) return;
        const handlers = new Map();
        const listeners = new Map();
        let nextId = 0;
        window.__TAURI_EVENT_PLUGIN_INTERNALS__ = { unregisterListener: (_event, id) => listeners.delete(id) };
        window.__TAURI_INTERNALS__ = {
          metadata: { currentWindow: { label: "main" }, currentWebview: { label: "main" } },
          transformCallback(callback) {
            handlers.set(++nextId, callback);
            return nextId;
          },
          async invoke(command, args) {
            if (command === "plugin:event|listen") {
              if (listenerFails && args.event === statusEvent) throw new Error("Fixture event registration failed");
              listeners.set(++nextId, args);
              return nextId;
            }
            if (command === "start_backend") {
              replay.starts.push({
                retry: Boolean(args?.retry),
                listeners: [...listeners.values()].filter(item => item.event === statusEvent).length,
              });
              replay.invoked += 1;
              return { mode: "starting", started: true, endpoint: "http://127.0.0.1:8757", message: "starting" };
            }
            if (connected && command === "fetch_app_bootstrap") {
              replay.bootstrap.push(args.request);
              return { ok: true, app: { name: "VRCForge" }, health: { components: {}, projects: { projects: [] } },
                permission: { pending: [] }, approvals: [], agentCatalogDeferred: true };
            }
            if (command === "fetch_skills") replay.catalogs += 1;
            return undefined;
          },
        };
        replay.send = (payload) => {
          for (const [id, listener] of listeners) {
            if (listener.event === statusEvent) handlers.get(listener.handler)({ event: statusEvent, id, payload });
          }
        };
      }, { desktop, enabled, locale, splash, statusEvent, listenerFails, connected });
      await beforeNavigate?.(page);
      const url = debug === undefined ? origin : `${origin}/?startupDebug=${debug}`;
      await page.goto(url, { waitUntil: "domcontentloaded" });
      if (expectLoadFailure) {
        await page.waitForFunction(() => document.documentElement.dataset.vrcforgeStartupShell === "error");
        return page;
      }
      await page.waitForFunction(() => document.documentElement.dataset.vrcforgeShell === "ready");
      if (desktop && debug === undefined) await page.waitForFunction(() => window.startupReplay.invoked > 0);
      return page;
    }

    return { openStartup, close };
  } catch (error) {
    await close();
    throw error;
  }
}

async function expectPhase(page, phase, timeout = 7000) {
  await page.locator(`${splash}[data-startup-phase="${phase}"]`).waitFor({ state: "visible", timeout });
}

async function expectDismissed(page) {
  await page.locator(splash).waitFor({ state: "detached", timeout: 11000 });
  assert.equal(await page.locator("#root").evaluate((root) => root.inert), false);
  const receipt = await page.evaluate(() => ({
    removedAt: window.startupReplay.removedAt,
    mountedAtRemoval: window.startupReplay.mountedAtRemoval,
    paintedAt: window.__vrcforgeStartupMetrics.startupShellPaintedMs,
    mountedAt: window.__vrcforgeStartupMetrics.shellCommittedMs,
    phases: window.startupReplay.phases,
  }));
  assert.equal(receipt.mountedAtRemoval, true, "the React shell must be mounted before splash dismissal");
  return receipt;
}

function phaseTime(receipt, phase) {
  const at = receipt.phases.find((item) => item.phase === phase)?.at;
  assert.ok(at !== undefined, `missing phase ${phase} in ${JSON.stringify(receipt)}`);
  return at;
}

function assertDuration(actual, lower, upper, label) {
  assert.ok(actual >= lower && actual <= upper, `${label}: expected ${lower}–${upper} ms, got ${actual.toFixed(0)} ms`);
}

async function runTests() {
  const fixture = await createStartupBrowserFixture();
  const { openStartup } = fixture;
  try {
    const web = await openStartup({ desktop: false });
    const webReceipt = await expectDismissed(web);
    assert.ok(webReceipt.removedAt - webReceipt.mountedAt < 300, "web startup dismisses without the desktop animation");
    await web.close();

    const original = await openStartup({ debug: "0.2" });
    const early = await expectDismissed(original);
    assertDuration(phaseTime(early, "leaving") - Math.max(early.paintedAt + 200, early.mountedAt), -50, 350, "0.2 s readiness transitions immediately to crossfade without minimum hold");
    assertDuration(early.removedAt - phaseTime(early, "leaving"), 90, 350, "instant crossfade duration");
    const finishedCheek = await original.evaluate(() => [...window.startupReplay.sketch.getContext("2d").getImageData(518, 314, 1, 1).data]);
    assert.ok(finishedCheek[3] === 255 && finishedCheek[0] > finishedCheek[1], "the final portrait is fully colored before the crossfade");
    await original.close();

    const laterInk = await openStartup({ debug: "1.5" });
    const later = await expectDismissed(laterInk);
    assertDuration(phaseTime(later, "leaving") - Math.max(later.paintedAt + 1500, later.mountedAt), -50, 350, "1.5 s readiness crossfades immediately upon ready");
    assertDuration(later.removedAt - phaseTime(later, "leaving"), 90, 350, "1.5 s instant crossfade duration");
    await laterInk.close();

    // Inspect the painted document while the actual app dependency is still outstanding.
    let earlyShell;
    const coloring = await openStartup({ locale: "zh-CN", beforeNavigate: async page => {
      await page.addInitScript(() => performance.setResourceTimingBufferSize(4000));
      await page.route(url => url.pathname === "/src/App.tsx", async route => {
        earlyShell = await page.locator(splash).evaluate(shell => {
          const root = document.getElementById("root");
          return {
            hidden: shell.hidden, rootInert: root.inert, beforeRoot: shell.nextElementSibling === root,
            painted: document.documentElement.dataset.vrcforgeStartupShell,
            duration: getComputedStyle(shell).animationDuration,
            illustrationIgnored: shell.querySelector("canvas")?.getAttribute("aria-hidden"),
            statusHidden: shell.querySelector('[role="status"]')?.hidden,
            recoveryHidden: shell.querySelector('[role="alertdialog"]')?.hidden,
            retry: shell.querySelectorAll('[role="alertdialog"] button').length,
            interactive: [...shell.querySelectorAll("button,input,a,select,textarea,[tabindex]")]
              .filter(element => element.getClientRects().length > 0 && element.tabIndex >= 0).length,
          };
        });
        await route.fallback();
      });
    } });
    assert.deepEqual(earlyShell, {
      hidden: false, rootInert: true, beforeRoot: true, painted: "ready", duration: "3.55s",
      illustrationIgnored: "true", statusHidden: true, recoveryHidden: true, retry: 1, interactive: 0,
    });
    await coloring.waitForFunction(() => window.__vrcforgeStartupMetrics.sidebarsMountedMs !== undefined);
    const { metrics, resources } = await coloring.evaluate(() => ({
      metrics: window.__vrcforgeStartupMetrics,
      resources: performance.getEntriesByType("resource").map(({ name, startTime, responseEnd }) =>
        ({ path: new URL(name).pathname, startTime, responseEnd })),
    }));
    const resource = file => {
      const value = resources.find(entry => entry.path.endsWith("/" + file));
      assert.ok(value, "missing browser resource " + file);
      return value;
    };
    const entryResources = ["react.js", "react-dom_client.js", "i18n.ts", "App.tsx", "styles.css"].map(resource);
    assert.ok(entryResources.every(item => Math.round(item.startTime) >= metrics.startupShellPaintedMs));
    assert.ok(entryResources.every(item => Math.round(item.responseEnd) <= metrics.appDependenciesReadyMs));
    assert.ok(Math.max(...entryResources.map(item => item.startTime)) < Math.min(...entryResources.map(item => item.responseEnd)),
      "the app, styles, React and i18n begin loading together after paint");
    const fallback = resource("en-US.json"), chosen = resource("zh-CN.json");
    assert.ok(Math.max(fallback.startTime, chosen.startTime) < Math.min(fallback.responseEnd, chosen.responseEnd),
      "fallback and selected translations load concurrently");
    assert.ok(Math.round(Math.max(fallback.responseEnd, chosen.responseEnd)) <= metrics.appDependenciesReadyMs);
    assert.ok(metrics.appDependenciesReadyMs <= metrics.appRenderRequestedMs);
    assert.ok(metrics.appRenderRequestedMs <= metrics.shellCommittedMs && metrics.shellCommittedMs <= metrics.shellPaintedMs);
    assert.ok(metrics.centerUsableMs <= metrics.sidebarsRequestedMs);
    for (const [file, mounted] of [["app-sidebar.tsx", metrics.leftSidebarMountedMs], ["runtime-sidebar.tsx", metrics.rightSidebarMountedMs]]) {
      const item = resource(file);
      assert.ok(metrics.sidebarsRequestedMs <= Math.round(item.startTime));
      assert.ok(Math.round(item.responseEnd) <= mounted && mounted <= metrics.sidebarsMountedMs);
    }
    assert.ok(resource("sub-agent-sidebar.tsx").startTime < metrics.centerUsableMs);
    await expectPhase(coloring, "coloring");
    await coloring.evaluate(() => window.startupReplay.send({ ok: true, status: "ready" }));
    const midColor = await expectDismissed(coloring);
    assertDuration(midColor.removedAt - phaseTime(midColor, "leaving"), 90, 350, "readiness during coloring crossfades cleanly");
    await coloring.close();

    const shortWait = await openStartup({ debug: "3.5" });
    const short = await expectDismissed(shortWait);
    assertDuration(phaseTime(short, "waiting") - phaseTime(short, "drawing"), 2900, 3250, "short delay begins idle once the drawing is complete");
    assertDuration(phaseTime(short, "leaving") - short.paintedAt, 3400, 4300, "3.5 s ready leaves from idle");
    await shortWait.close();

    const delayed = await openStartup({ connected: true });
    const framing = await delayed.locator(`${splash} canvas`).evaluate((canvas) => {
      const { width, height } = canvas.getBoundingClientRect();
      return { width, height, fit: getComputedStyle(canvas).objectFit };
    });
    assert.deepEqual(framing, { width: 1120, height: 800, fit: "cover" });
    await delayed.evaluate(() => window.startupReplay.send({ status: "progress", step: "listen" }));
    await expectPhase(delayed, "waiting");
    await delayed.locator(splash).evaluate((node) => {
      const context = node.querySelector("canvas").getContext("2d");
      const samples = window.startupReplay.idleSamples = { eye: new Set(), lamp: new Set() };
      node.addEventListener("startup-frame", ({ detail }) => {
        if (detail.idle <= 0) return;
        samples.eye.add(context.getImageData(477, 278, 1, 1).data.join(","));
        samples.lamp.add(context.getImageData(687, 193, 1, 1).data.join(","));
      });
    });
    const status = delayed.locator(splash).getByRole("status");
    assert.equal(await status.isVisible(), false, "status text stays hidden before six seconds");
    await status.waitFor({ state: "visible", timeout: 5000 });
    const listenText = await status.innerText();
    assert.equal(listenText, createRequire(import.meta.url)("../src/locales/en-US.json").startupSplash.listen);
    const idle = await delayed.evaluate(() => ({
      eye: window.startupReplay.idleSamples.eye.size,
      lamp: window.startupReplay.idleSamples.lamp.size,
    }));
    assert.ok(idle.eye > 1 && idle.lamp > 1, "the original portrait blinks and the headset light changes in idle");
    await delayed.evaluate(() => window.startupReplay.send({ status: "progress", step: "verify" }));
    await delayed.waitForFunction(({ splash, previous }) => {
      const current = document.querySelector(`${splash} [role="status"]`)?.textContent?.trim();
      return current && current !== previous.trim();
    }, { splash, previous: listenText });
    await delayed.evaluate(() => window.startupReplay.send({ ok: true, status: "ready" }));
    await expectDismissed(delayed);
    await checkStartupReads(delayed, false);
    await delayed.close();

    const exited = await openStartup({ connected: true });
    const exitedAt = await exited.evaluate(() => {
      const at = performance.now();
      window.startupReplay.send({ ok: false, status: "exited", error: "Fixture process exited with code 7", exitCode: 7, logDir: "fixture/logs" });
      return at;
    });
    await expectPhase(exited, "error");
    assert.equal(await exited.locator(splash).getAttribute("data-startup-reason"), "exited");
    assert.doesNotMatch(await exited.locator(splash).innerText(), /code 7|fixture\/logs/);
    assert.match(await exited.locator(splash).innerText(), /restart the VRCForge service/);
    assertDuration(await exited.evaluate(() => window.startupReplay.phases.find(({ phase }) => phase === "error").at) - exitedAt,
      0, 350, "process exit surfaces immediately");
    const invoked = await exited.evaluate(() => window.startupReplay.invoked);
    await exited.locator(splash).getByRole("button", { name: /retry|重试/i }).click();
    await exited.waitForFunction((count) => window.startupReplay.invoked > count, invoked);
    await exited.evaluate(() => window.startupReplay.send({ ok: true, status: "ready" }));
    await expectDismissed(exited);
    await checkStartupReads(exited, true);
    await exited.close();

    const diagnostics = await openStartup({ beforeNavigate: page =>
      page.addInitScript(() => localStorage.setItem("vrcforge_developer_options_enabled", "true")) });
    await diagnostics.evaluate(() => window.startupReplay.send({
      status: "exited", error: "Fixture process exited with code 7", logDir: "fixture/logs",
    }));
    await expectPhase(diagnostics, "error");
    assert.match(await diagnostics.locator(splash).innerText(), /code 7/);
    assert.match(await diagnostics.locator(splash).innerText(), /fixture\/logs/);
    await diagnostics.close();

    const failedModule = "**/src/App.tsx*";
    const failed = await openStartup({ enabled: false, desktop: false, expectLoadFailure: true,
      beforeNavigate: page => page.route(failedModule, route => route.abort()) });
    const recovery = failed.getByRole("alertdialog");
    await recovery.getByRole("button", { name: "Retry" }).waitFor();
    assert.match(await recovery.innerText(), /VRCForge could not continue/);
    assert.doesNotMatch(await recovery.innerText(), /https?:|imported module/);
    await failed.unroute(failedModule);
    await recovery.getByRole("button", { name: "Retry" }).click();
    await failed.waitForFunction(() => document.documentElement.dataset.vrcforgeShell === "ready");
    await failed.close();

    const listenerFailure = await openStartup({ listenerFails: true });
    await expectPhase(listenerFailure, "waiting");
    await expectPhase(listenerFailure, "error", 22000);
    assert.equal(await listenerFailure.locator(splash).getAttribute("data-startup-reason"), "timeout");
    const timeoutElapsed = await listenerFailure.evaluate(() =>
      window.startupReplay.phases.find(({ phase }) => phase === "error").at
      - window.startupReplay.phases.find(({ phase }) => phase === "drawing").at);
    assertDuration(timeoutElapsed, 19700, 20700, "timeout follows its own 20-second deadline even if subscription fails");
    assert.equal(await listenerFailure.locator(splash).getByRole("button", { name: /retry|重试/i }).isVisible(), true);
    await listenerFailure.close();

    const reduced = await openStartup({ reducedMotion: "reduce", debug: "0.2" });
    const reducedReceipt = await expectDismissed(reduced);
    assertDuration(reducedReceipt.removedAt - Math.max(reducedReceipt.paintedAt + 200, reducedReceipt.mountedAt), -50, 350, "reduced motion releases the workspace as soon as it is ready");
    const reducedPortrait = await reduced.evaluate(async () => {
      const canvas = window.startupReplay.sketch;
      const source = new Image();
      source.src = "/vrcforge-startup-portrait.webp";
      await source.decode();
      const pixel = document.createElement("canvas").getContext("2d");
      pixel.drawImage(source, source.width - canvas.width, 320, 1, 1, 0, 0, 1, 1);
      return {
        edge: [...canvas.getContext("2d").getImageData(0, 320, 1, 1).data],
        croppedSource: [...pixel.getImageData(0, 0, 1, 1).data],
        croppedPixels: source.width - canvas.width,
      };
    });
    assert.equal(reducedPortrait.croppedPixels, 40);
    assert.deepEqual(reducedPortrait.edge, reducedPortrait.croppedSource, "still art uses the same lettering-free crop");
    await reduced.close();

    const disabled = await openStartup({ enabled: false });
    assert.equal(await disabled.locator(splash).isVisible(), false);
    assert.equal(await disabled.locator("#root").evaluate((root) => root.inert), false);
    assert.equal(await disabled.evaluate(() => window.__vrcforgeStartupMetrics.startupShellPaintedMs), undefined);
    await disabled.close();
    console.log("Startup browser replay passed: early ink, original-speed coloring, idle, progress, process exit, retry, timeout, reduced motion, disabled preference and web.");
  } finally {
    await fixture.close();
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) await runTests();
