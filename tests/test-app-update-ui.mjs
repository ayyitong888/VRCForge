import assert from "node:assert/strict";
import fs from "node:fs";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { openDesktop } from "./test_panel_toggle_dedupe_ui.mjs";
import { build } from "esbuild";

const bundle = await build({
  stdin: { resolveDir: process.cwd(), contents: `
    export * from "./src/lib/api/app-update";
    export * from "./src/lib/app-preferences";
  ` },
  bundle: true, write: false, format: "esm",
});
const api = await import("data:text/javascript;base64," + Buffer.from(bundle.outputFiles[0].text).toString("base64"));
const endpoint = "http://127.0.0.1:0";
const nativeFetch = globalThis.fetch;
const calls = [];
globalThis.window = { setTimeout, clearTimeout };
globalThis.fetch = async (url, init) => {
  calls.push([init.method || "GET", url]);
  return Response.json({ channel: new URL(url).searchParams.get("channel") });
};
await api.checkAppUpdate(endpoint, "stable");
await api.checkAppUpdate(endpoint, "pre", true);
assert.deepEqual(calls.splice(0), [
  ["GET", endpoint + "/api/app/update?channel=stable&refresh=false"],
  ["GET", endpoint + "/api/app/update?channel=pre&refresh=true"],
]);
window.__TAURI_INTERNALS__ = {
  invoke: async (command, { request }) => {
    calls.push([command, request]);
    return { channel: request.channel };
  },
};
await api.checkAppUpdate(endpoint, "pre");
await api.checkAppUpdate(endpoint, "stable", true);
const releaseUrl = "https://github.com/ayyitong888/VRCForge/releases/tag/v2.0.0-next.2";
await api.openAppReleaseUrl(releaseUrl);
assert.deepEqual(calls.splice(0), [
  ["check_app_update", { channel: "pre", refresh: false, timeoutMs: 4000 }],
  ["check_app_update", { channel: "stable", refresh: true, timeoutMs: 4000 }],
  ["open_app_release_url", { releaseUrl }],
]);
for (const version of ["2.0.0-next", "2.0.0-next.4+dev", "2.0.0-preview", "2.0.0-rc.1"]) {
  assert.equal(api.defaultAppUpdateChannel(version), "pre");
}
for (const version of ["2.0.0", "2.0.0+local-build"]) assert.equal(api.defaultAppUpdateChannel(version), "stable");

globalThis.fetch = nativeFetch;
delete globalThis.window;

// Desktop integration uses the real app, including its startup, persistence
// and tray handlers. No OS notification, file installer or URL is launched.
const fixture = await createStartupBrowserFixture();
const errors = [];
try {
  const page = await openDesktop(fixture, errors, async page => {
    page.setDefaultTimeout(9000);
    page.on("popup", () => errors.push("unexpected browser window"));
    await page.addInitScript(releaseUrl => {
      const host = window.__TAURI_INTERNALS__;
      const { invoke, transformCallback } = host;
      const callbacks = new Map();
      const log = window.updates = { checks: [], releases: [], sideEffects: [] };
      window.Notification = class {
        static permission = "granted";
        static async requestPermission() { log.sideEffects.push("notification permission"); return "granted"; }
        constructor() { log.sideEffects.push("notification"); }
      };
      host.transformCallback = (...args) => {
        const id = transformCallback(...args);
        callbacks.set(id, args[0]);
        return id;
      };
      host.invoke = async (command, args) => {
        if (command === "plugin:event|listen" && args.event === "vrcforge-tray-check-update") {
          const listener = callbacks.get(args.handler);
          window.trayUpdate = () => listener({ event: args.event, payload: null });
        }
        if (command === "check_app_update") {
          const { channel, refresh } = args.request;
          log.checks.push(refresh);
          return { ok: true, schema: "vrcforge.app_update.v1", channel, shouldNotify: true, currentVersion: "1.9.0",
            latestVersion: "2.0.0-next.2", latestPrerelease: true, status: "update_available", releaseUrl };
        }
        if (command === "open_app_release_url") { log.releases.push(args.request.releaseUrl); return; }
        if (/^plugin:(notification|updater|opener)\||download|install|show_main_window/.test(command)) log.sideEffects.push(command);
        return invoke(command, args);
      };
    }, releaseUrl);
  });
  const dialog = page.getByRole("dialog");
  const optOut = dialog.locator("[data-vrcforge-disable-automatic-update-check]");
  const dismiss = dialog.locator("[data-vrcforge-app-update-dismiss]");
  await optOut.click();
  await dismiss.click();
  assert.equal(await page.evaluate(key => localStorage.getItem(key), api.AUTOMATIC_UPDATE_CHECK_DISABLED_KEY), "true");
  assert.deepEqual(await page.evaluate(() => window.updates), { checks: [false], releases: [], sideEffects: [] });

  await page.evaluate(() => window.trayUpdate());
  await dialog.locator("[data-vrcforge-app-update-open]").click();
  assert.equal(await optOut.count(), 0, "the tray prompt is not the startup prompt");
  await dismiss.click();
  assert.deepEqual(await page.evaluate(() => window.updates), { checks: [false, true], releases: [releaseUrl], sideEffects: [] });
  assert.deepEqual(errors, []);
} finally {
  await fixture.close();
}

// Native dispatch, installer identity and backend ownership are structural
// boundaries. The mocked WebView above cannot execute these native branches.
const read = path => fs.readFileSync(path, "utf8");
const commands = read("src-tauri/src/commands.rs");
const tauriMain = read("src-tauri/src/main.rs");
assert.doesNotMatch(read("app_update_service.py"), /start_periodic|last_notified|periodic/i);
assert.doesNotMatch(read("backend/host/gateway.py"), /app_update|check_app_update/i);
assert.equal(JSON.parse(read("src-tauri/tauri.conf.json")).identifier, "app.vrcforge.agentic");
assert.equal(fs.existsSync("src/lib/app-update-notifications.ts"), false);
assert.match(commands, /validate_app_release_url/);
assert.match(commands, /ShellExecuteW/);
assert.match(tauriMain, /vrcforge-tray-check-update/);
const trayHandler = tauriMain.slice(tauriMain.indexOf('"check_update" => {'), tauriMain.indexOf('"quit" => {'));
assert.doesNotMatch(trayHandler, /show_main_window/);

for (const locale of ["en-US", "ja-JP", "zh-CN", "zh-TW"]) {
  const messages = JSON.parse(read(`src/locales/${locale}.json`)).appUpdate;
  for (const key of [
    "channel", "stable", "stableRelease", "pre", "stableDescription", "preDescription", "check", "checking",
    "dialogTitle", "dialogBody", "openRelease", "upToDateTitle", "upToDateBody", "failedTitle",
    "failedBody", "disableAutomaticCheck", "openReleaseFailed",
  ]) assert.ok(messages[key]?.trim(), `${locale} appUpdate.${key}`);
  assert.equal(messages.notificationTitle, undefined);
  assert.equal(messages.notificationBody, undefined);
}
console.log("Update channel defaults, HTTP and desktop commands, permissions and four locales passed.");
