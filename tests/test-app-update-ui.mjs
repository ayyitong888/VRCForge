import assert from "node:assert/strict";
import fs from "node:fs";
import { build } from "esbuild";

const bundle = await build({
  stdin: { resolveDir: process.cwd(), contents: `
    export * from "./src/lib/api/app-update";
    export * from "./src/lib/app-preferences";
  ` },
  bundle: true, write: false, format: "esm",
});
const api = await import("data:text/javascript;base64," + Buffer.from(bundle.outputFiles[0].text).toString("base64"));
const endpoint = "http://127.0.0.1:8757";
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

// Updates remain app infrastructure. Only the official release viewer is exposed.
const read = path => fs.readFileSync(path, "utf8");
const app = read("src/App.tsx");
const hook = read("src/hooks/use-app-update.ts");
const popup = read("src/components/ui/app-update-popup.tsx");
const commands = read("src-tauri/src/commands.rs");
const tauriMain = read("src-tauri/src/main.rs");
assert.doesNotMatch(read("src/lib/api/app-update.ts"), /periodic|download|install/i);
assert.doesNotMatch(hook, /notifyAppUpdate|app-update-notifications|setTimeout|setInterval|retry|periodic/i);
assert.doesNotMatch(read("app_update_service.py"), /start_periodic|last_notified|periodic/i);
assert.doesNotMatch(read("backend/host/gateway.py"), /app_update|check_app_update/i);
assert.equal(JSON.parse(read("src-tauri/tauri.conf.json")).identifier, "app.vrcforge.agentic");
assert.equal(fs.existsSync("src/lib/app-update-notifications.ts"), false);
assert.doesNotMatch(popup + read("src/components/ui/app-release.tsx") + read("src/components/settings/app-update-settings.tsx"),
  /sendNotification|requestPermission|isPermissionGranted|@tauri-apps\/plugin-notification|target="_blank"/);
assert.match(app, /useTrayAndQuit\(\{[^]*?checkForAppUpdateNow,[^]*?showUpdate: \(result\) => setAppUpdatePrompt\(\{ source: "tray", result \}\)/);
assert.match(app, /persistAutomaticUpdateCheckEnabled/);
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
