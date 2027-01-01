// Real settings, startup and tray handlers in Edge. Only the desktop IPC response is a fixture.
import assert from "node:assert/strict";
import { readFile, mkdir } from "node:fs/promises";
import { resolve } from "node:path";
import { build } from "esbuild";
import { chromium } from "playwright";
import postcss from "postcss";
import tailwind from "tailwindcss";
import { selectAppOption } from "./fixtures/app-select.mjs";

const screenshotDir = process.env.VRCFORGE_SCREENSHOT_DIR;
if (screenshotDir) await mkdir(screenshotDir, { recursive: true });
const installed = "2.0.0-next.3";
const preview = "2.0.0-next.4";
const releaseUrl = "https://github.com/ayyitong888/VRCForge/releases/tag/v" + preview;
const bundle = await build({
  plugins: [{
    name: "preview-package",
    setup(build) {
      build.onLoad({ filter: /package\.json$/ }, ({ path }) =>
        path === resolve("package.json") ? { loader: "json", contents: JSON.stringify({ version: installed }) } : undefined);
    },
  }],
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { useCallback, useState } from "react";
    import { createRoot } from "react-dom/client";
    import { mockIPC, mockWindows } from "@tauri-apps/api/mocks";
    import { emit } from "@tauri-apps/api/event";
    import i18n from "i18next";
    import { initReactI18next } from "react-i18next";
    import zh from "./src/locales/zh-CN.json";
    import { SettingsWorkspace } from "./src/components/settings/settings-workspace";
    import { AppUpdatePopup } from "./src/components/ui/app-update-popup";
    import { useAppUpdate } from "./src/hooks/use-app-update";
    import { useTrayAndQuit } from "./src/app/shell/use-tray-and-quit";
    import { loadAutomaticUpdateCheckEnabled, persistAutomaticUpdateCheckEnabled } from "./src/lib/app-preferences";
    import { version } from "./package.json";

    await i18n.use(initReactI18next).init({ lng: "zh-CN", resources: { "zh-CN": { translation: zh } } });
    window.requests = [];
    window.opened = [];
    window.trayCheck = () => emit("vrcforge-tray-check-update");
    mockWindows("main");
    mockIPC(async (command, args) => {
      if (command === "open_app_release_url") {
        if (window.failOpen) throw Error("shell unavailable");
        return window.opened.push(args.request.releaseUrl);
      }
      if (command !== "check_app_update") return;
      const { channel, refresh } = args.request;
      window.requests.push([channel, refresh]);
      if (window.hold) {
        window.hold = false;
        await new Promise(resolve => { window.release = resolve; });
      }
      if (window.fail) throw Error("offline");
      const better = channel === "pre";
      const latestVersion = better ? window.stableWinner ? "2.0.0" : "2.0.0-next.4" : "1.9.0";
      return { ok: true, schema: "vrcforge.app_update.v1", channel, shouldNotify: better, currentVersion: version,
        latestVersion, latestPrerelease: latestVersion.includes("-next"), currentPrerelease: true,
        status: better ? "update_available" : "up_to_date",
        releaseUrl: better ? "https://github.com/ayyitong888/VRCForge/releases/tag/v" + latestVersion : "" };
    }, { shouldMockEvents: true });
    function Fixture() {
      const [automatic, setAutomatic] = useState(loadAutomaticUpdateCheckEnabled);
      const [prompt, setPrompt] = useState(null);
      const startup = useCallback(result => setPrompt({ source: "startup", result }), []);
      const checkForAppUpdateNow = useAppUpdate(location.origin, true, automatic, startup);
      useTrayAndQuit({ checkForAppUpdateNow, showUpdate: result => setPrompt({ source: "tray", result }) });
      return <main className="flex h-screen flex-col bg-background text-foreground">
        <SettingsWorkspace activeSection="about" endpoint={location.origin} runtimeConnected={false}
          developerOptionsEnabled={false} diagnostics={{}} selectedProjectPath="" renderModels={() => null} />
        <AppUpdatePopup prompt={prompt} automaticCheckEnabled={automatic}
          onAutomaticCheckEnabledChange={value => { setAutomatic(value); persistAutomaticUpdateCheckEnabled(value); }}
          onDismiss={() => setPrompt(null)} />
      </main>;
    }
    createRoot(document.getElementById("root")).render(<Fixture />);
  ` },
  bundle: true, write: false, format: "esm", jsx: "automatic",
});
const css = (await postcss([tailwind("tailwind.config.ts")]).process(
  "@tailwind base; @tailwind utilities;\n" + await readFile("src/theme.css", "utf8"), { from: undefined },
)).css;
const browser = await chromium.launch({ channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage({ viewport: { width: 920, height: 860 } });
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  await page.context().route("**/*", route => route.fulfill({ contentType: "text/html", body: '<!DOCTYPE html><div id="root"></div>' }));
  await page.clock.install();
  const load = async () => {
    await page.goto("http://127.0.0.1/");
    await page.addStyleTag({ content: css });
    await page.addScriptTag({ type: "module", content: bundle.outputFiles[0].text });
    await page.locator("[data-vrcforge-about]").waitFor();
  };
  const capture = async name => {
    if (screenshotDir) await page.screenshot({ path: resolve(screenshotDir, name + ".png"), animations: "disabled" });
  };
  const calls = () => page.evaluate(() => window.requests.splice(0));
  const dialog = page.getByRole("dialog");
  const channel = page.getByRole("combobox", { name: "更新通道" });
  const panel = page.locator('[data-settings-panel="app-update"]');
  const check = panel.getByRole("button", { name: "检查更新" });
  const open = panel.getByRole("button", { name: "查看 GitHub Releases" });
  const status = panel.getByRole("status");
  await load();
  assert.equal(await channel.count(), 1, "About must expose a channel selector");
  assert.equal(await channel.getAttribute("value"), "pre");
  await dialog.getByText("测试版", { exact: true }).waitFor();
  assert.deepEqual(await calls(), [["pre", false]]);
  await capture("startup-preview");
  await page.clock.fastForward(48 * 60 * 60 * 1000);
  assert.deepEqual(await calls(), [], "startup checks must not schedule polling");
  await dialog.locator("[data-vrcforge-disable-automatic-update-check]").click();
  await dialog.locator("[data-vrcforge-app-update-dismiss]").click();
  await selectAppOption(channel, "stable");
  await status.getByText(/暂无更高版本/).waitFor();
  assert.match(await status.textContent(), /2\.0\.0-next\.3/);
  assert.doesNotMatch(await status.textContent(), /1\.9\.0/);
  assert.equal(await open.count(), 0);
  assert.deepEqual(await calls(), [["stable", true]]);
  await capture("stable-no-downgrade");

  await load();
  assert.equal(await channel.getAttribute("value"), "stable", "explicit stable survives reload of a preview package");
  assert.deepEqual(await calls(), [], "automatic checking remains disabled");
  await check.click();
  await status.getByText(/暂无更高版本/).waitFor();
  assert.deepEqual(await calls(), [["stable", true]]);
  await selectAppOption(channel, "pre");
  await status.getByText("测试版", { exact: true }).waitFor();
  assert.ok((await status.textContent()).includes(preview));
  assert.deepEqual(await calls(), [["pre", true]]);
  await capture("preview-ready");
  await page.evaluate(() => { window.failOpen = true; });
  await open.click();
  await panel.getByRole("alert").waitFor();
  await page.evaluate(() => { window.failOpen = false; });
  await open.click();
  assert.equal(await panel.getByRole("alert").count(), 0);
  assert.deepEqual(await page.evaluate(() => window.opened), [releaseUrl]);

  await page.evaluate(() => { window.stableWinner = true; });
  await check.click();
  await status.getByText("正式版", { exact: true }).waitFor();
  assert.deepEqual(await calls(), [["pre", true]]);
  await capture("stable-on-preview-channel");
  await page.evaluate(() => { window.stableWinner = false; window.fail = true; });
  await check.click();
  await status.getByText(/无法连接/).waitFor();
  assert.equal(await open.count(), 0);
  await page.clock.fastForward(48 * 60 * 60 * 1000);
  assert.deepEqual(await page.evaluate(() => window.requests), [["pre", true]], "no automatic retry after an offline check");
  await page.evaluate(() => { window.fail = false; window.hold = true; });
  await check.click();
  await page.waitForFunction(() => window.release);
  await selectAppOption(channel, "stable");
  await status.getByText(/暂无更高版本/).waitFor();
  await page.evaluate(() => { window.release(); delete window.release; });
  await page.evaluate(() => window.trayCheck());
  await page.waitForFunction(() => window.requests.length === 4);
  assert.deepEqual(await calls(), [["pre", true], ["pre", true], ["stable", true], ["stable", true]]);
  assert.equal(await dialog.count(), 0);
  assert.equal(await open.count(), 0);

  await selectAppOption(channel, "pre");
  await open.waitFor();
  await page.evaluate(() => { window.hold = true; return window.trayCheck(); });
  await page.waitForFunction(() => window.release);
  await selectAppOption(channel, "stable");
  await status.getByText(/暂无更高版本/).waitFor();
  await selectAppOption(channel, "pre");
  await open.waitFor();
  await page.evaluate(() => window.release());
  assert.equal(await dialog.count(), 0, "a stale tray result cannot display after changing channel");
  await page.evaluate(() => window.trayCheck());
  await dialog.getByText("测试版", { exact: true }).waitFor();
  assert.equal(await dialog.locator("[data-vrcforge-disable-automatic-update-check]").count(), 0);
  assert.deepEqual(await calls(), [["pre", true], ["pre", true], ["stable", true], ["pre", true], ["pre", true]]);

  // On the web, noopener isolates the new tab even when it opens successfully.
  await page.evaluate(() => { delete window.__TAURI_INTERNALS__; });
  const [release] = await Promise.all([
    page.context().waitForEvent("page", { timeout: 5000 }),
    dialog.locator("[data-vrcforge-app-update-open]").click(),
  ]);
  await release.waitForLoadState();
  assert.equal(release.url(), releaseUrl);
  assert.equal(await release.evaluate(() => window.opener), null);
  assert.equal(await dialog.getByRole("alert").count(), 0, "opening an isolated release tab must not report a failure");
  assert.deepEqual(errors, []);
  console.log("Edge passed: preview default, saved stable, disabled startup, fresh manual/switch, no downgrade, release type, official page, failed and stale checks, tray.");
} finally {
  await browser.close();
}
