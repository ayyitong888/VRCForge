import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { assertLocaleKeysAndPlaceholders, flattenLocale } from "./fixtures/locale-contract.mjs";
import { build } from "esbuild";
import { chromium } from "playwright";
import * as challengeLogic from "../src/components/settings/developer-options-challenge.ts";
import * as logLevelLogic from "../src/components/settings/diagnostic-log-levels.ts";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const read = (relativePath) => readFile(path.join(root, relativePath), "utf8");
const releaseVersion = (await read("VERSION")).trim();

assert.equal(challengeLogic.DEVELOPER_OPTIONS_MINIMUM_WAIT_MS, 5_000);
assert.equal(challengeLogic.developerChallengeCountdown(5_000, 0), 5);
assert.equal(challengeLogic.developerChallengeCountdown(5_000, 1), 5);
assert.equal(challengeLogic.developerChallengeCountdown(5_000, 4_001), 1);
assert.equal(challengeLogic.developerChallengeCountdown(5_000, 5_000), 0);
assert.equal(challengeLogic.developerChallengeReady(5_000, 4_999.999), false);
assert.equal(challengeLogic.developerChallengeReady(5_000, 5_000), true);
const submitOnce = challengeLogic.createDeveloperChallengeSubmitGuard();
assert.equal(submitOnce(), true);
assert.equal(submitOnce(), false);
assert.deepEqual(logLevelLogic.availableDiagnosticLogLevels(false), ["error", "warn", "info", "debug"]);
assert.deepEqual(logLevelLogic.availableDiagnosticLogLevels(true), ["error", "warn", "info", "debug", "trace"]);
assert.equal(logLevelLogic.normalizeDiagnosticLogLevel("trace", false), "debug");
assert.equal(logLevelLogic.normalizeDiagnosticLogLevel("trace", true), "trace");
assert.equal(logLevelLogic.normalizeDiagnosticLogLevel("debug", false), "debug");
assert.equal(logLevelLogic.normalizeDiagnosticLogLevel(undefined, false), "info");

const localeNames = ["en-US", "ja-JP", "zh-CN", "zh-TW"];
const locales = await Promise.all(
  localeNames.map(async (name) => [name, JSON.parse(await read(`src/locales/${name}.json`))]),
);
const flattened = locales.map(([name, locale]) => [name, flattenLocale(locale)]);
for (const [name, entries] of flattened) {
  assertLocaleKeysAndPlaceholders(name, entries, flattened[0][1]);
  for (const level of ["Error", "Warn", "Info", "Debug", "Trace"]) {
    const description = entries.get(`settings.logLevel${level}Desc`) || "";
    assert.ok(description.trim().length >= 20, `${name}:settings.logLevel${level}Desc must explain the level`);
  }
  assert.equal(entries.get("settings.aboutProduct") || "", "VRCForge {{version}}");
  assert.match(entries.get("settings.aboutMcp") || "", /Unity Core.*MCP/s);
  assert.match(entries.get("settings.aboutSafety") || "", /(permission|权限|權限|権限).*?(checkpoint|检查点|檢查點|チェックポイント).*?(restor|恢复|還原|復元)/is);
  assert.match(entries.get("settings.aboutLicense") || "", /GPL-3\.0-only.*NOTICE.*DEPENDENCIES/is);
}

const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { useEffect, useState } from "react";
    import { createRoot } from "react-dom/client";
    import { mockIPC } from "@tauri-apps/api/mocks";
    import { SettingsWorkspace } from "./src/components/settings/settings-workspace";
    import { useSettingsWorkspaceController } from "./src/hooks/use-settings-workspace-controller";
    import { initializeI18n } from "./src/i18n";
    import { updateAdvancedSettings } from "./src/lib/api/app";
    window.calls = [];
    window.enableDesktop = () => mockIPC((command, args) => {
      window.calls.push({ command, args });
      if (command === "begin_developer_options_challenge") return { challengeId: "desktop", waitMs: 100 };
      return { ok: true };
    });
    function Fixture() {
      const [section, setSection] = useState("about");
      const [developer, setDeveloper] = useState(false);
      const [error, setError] = useState("");
      const controller = useSettingsWorkspaceController({
        endpoint: location.origin, runtimeConnected: true, activeProjectPath: "",
        setActiveView() {}, setError,
      });
      useEffect(() => { void controller.openSettings(); }, []);
      return <>
        <button onClick={() => setSection("developer")}>Developer section</button>
        <button onClick={() => setSection("about")}>About section</button>
        <output>{error}</output>
        <SettingsWorkspace activeSection={section} endpoint={location.origin} runtimeConnected
          onSectionChange={setSection} developerOptionsEnabled={developer} developerOptionsEverEnabled={false}
          onDeveloperOptionsChange={async (enabled, developerChallengeId) => {
            const result = await updateAdvancedSettings(location.origin, { developerOptionsEnabled: enabled, developerChallengeId });
            setDeveloper(result.settings.developerOptionsEnabled);
          }}
          developer={{compactDebugEntries: []}} diagnostics={controller.diagnostics} renderModels={() => null}
          selectedProjectPath="" />
      </>;
    }
    void initializeI18n().then(() => createRoot(document.getElementById("root")).render(<Fixture />));
  ` },
  bundle: true, write: false, format: "esm", jsx: "automatic",
});

const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage({ locale: "en-US", viewport: { width: 1000, height: 900 } });
  page.setDefaultTimeout(5000);
  await page.clock.install();
  const errors = [];
  const changes = [];
  const levels = [];
  const cancelled = [];
  let challenge = 0;
  let feedback;
  let levelRequest;
  let current = "trace";
  const diagnostics = () => ({
    logLevel: current, logsDir: "private-directory", activeLogFile: "private-directory/example.log",
    retentionDays: 123, identities: [{ kind: "project", alias: "private-alias", projectName: "private-project" }],
  });
  page.on("pageerror", e => errors.push(e.message));
  await page.route("**/*", route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === "/") return route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' });
    if (path === "/api/app/diagnostics") {
      if (request.method() === "POST") {
        levels.push(request.postDataJSON());
        if (levels.length === 1) { levelRequest = route; return; }
        current = levels.at(-1).logLevel;
      }
      return route.fulfill({ json: diagnostics() });
    }
    if (path === "/api/app/advanced-settings/developer-challenge" && request.method() === "POST") {
      challenge += 1;
      return route.fulfill({ json: { challengeId: `one/${challenge}?&`, waitMs: challenge === 1 ? 100 : 8000 } });
    }
    if (request.method() === "DELETE") {
      cancelled.push(path);
      return route.fulfill({ json: { ok: true, cancelled: true } });
    }
    if (path === "/api/app/advanced-settings" && request.method() === "POST") {
      changes.push(request.postDataJSON());
      return route.fulfill({ json: { ok: true, settings: changes.at(-1) } });
    }
    if (path === "/api/app/support-feedback/preview") {
      if (request.postDataJSON().summary === "draft") { feedback = route; return; }
      return route.fulfill({ json: { text: "current preview" } });
    }
    if (path === "/api/app/support-feedback/bundle-preview") {
      return route.fulfill({ json: { available: true, members: [{ name: "entry", bytes: 7, preview: "content" }] } });
    }
    if (path === "/api/app/support-bundle") {
      return route.fulfill({ json: { ok: true, bundlePath: "support.zip" } });
    }
    return route.fulfill({ json: { ok: true, runStatus: { state: "idle" }, candidates: [], content: "", gateway: {} } });
  });

  await page.goto("http://settings.test/");
  await page.addScriptTag({ type: "module", content: bundle.outputFiles[0].text });
  const button = name => page.getByRole("button", { name, exact: true });
  const panel = page.locator("[data-vrcforge-diagnostics-settings]");
  const slider = panel.getByRole("slider");
  const about = page.locator("[data-vrcforge-about]");
  const en = locales.find(([code]) => code === "en-US")[1].settings;
  await panel.waitFor();
  assert.equal(await panel.count(), 1);
  assert.equal(await about.isVisible(), true);
  for (const text of [en.aboutTitle, en.aboutProduct.replace("{{version}}", releaseVersion), en.aboutSafety, en.aboutMcp, en.aboutLicense]) {
    await page.getByText(text, { exact: true }).first().waitFor();
  }
  await button("Developer section").click();
  assert.equal(await panel.isVisible(), true);
  assert.equal(await page.locator("[data-vrcforge-log-identities]").count(), 0);
  await button("About section").click();
  assert.doesNotMatch(await panel.innerText(), /private-directory|private-project|private-alias|123 days/);
  assert.equal(await slider.getAttribute("max"), "3");
  await panel.locator('[data-vrcforge-log-level="debug"]').waitFor();
  assert.equal(await slider.inputValue(), "3");
  assert.equal(await panel.locator("[data-vrcforge-log-trace-locked]").isVisible(), true);
  for (const label of ["Error", "Warn", "Info", "Debug"]) {
    assert.equal(await panel.getByText(label, { exact: true }).first().isVisible(), true);
  }
  // A late failing write cannot supersede the newer slider request.
  const firstWrite = page.waitForRequest(request => request.method() === "POST" && request.url().endsWith("/diagnostics"));
  await slider.press("Home");
  await firstWrite;
  await slider.press("ArrowRight");
  assert.equal(await slider.getAttribute("data-vrcforge-log-level"), "warn");
  assert.ok((await slider.getAttribute("aria-valuetext")).includes(en.logLevelWarnDesc));
  await panel.getByText(en.logLevelWarnDesc, { exact: true }).waitFor();
  assert.deepEqual(levels, [{ logLevel: "error" }]);
  const secondWrite = page.waitForResponse(response => response.url().endsWith("/diagnostics") && response.ok());
  await levelRequest.fulfill({ status: 503, json: { error: "stale write" } });
  await secondWrite;
  assert.deepEqual(levels, [{ logLevel: "error" }, { logLevel: "warn" }]);
  assert.equal(await page.locator("output").textContent(), "");

  const support = panel.locator("[data-vrcforge-support-feedback]");
  const summary = support.getByRole("textbox").first();
  const preview = button(en.supportFeedbackPreview);
  const copy = button(en.supportFeedbackCopy);
  await summary.fill("draft");
  const sent = page.waitForRequest("**/support-feedback/preview");
  await preview.click();
  await sent;
  await summary.fill("edited");
  await feedback.fulfill({ json: { text: "obsolete preview" } });
  await preview.click({ trial: true });
  assert.equal(await copy.isDisabled(), true);
  assert.equal(await support.getByText("obsolete preview").count(), 0);
  await support.getByRole("checkbox").check();
  await preview.click();
  await support.getByText("current preview").waitFor();
  assert.equal(await copy.isEnabled(), true);
  await button(en.supportFeedbackReviewBundle).click();
  await support.locator("[data-vrcforge-support-bundle-preview]").waitFor();
  assert.equal(await support.getByRole("checkbox").isChecked(), false);
  assert.equal(await copy.isDisabled(), true);
  const exported = page.waitForRequest("**/api/app/support-bundle");
  await panel.locator("[data-vrcforge-export-support]").click();
  assert.deepEqual((await exported).postDataJSON(), { logLimit: 200 });
  await panel.getByText(/support\.zip/).waitFor();

  const toggle = page.locator("[data-vrcforge-developer-toggle]");
  const warning = page.locator("[data-vrcforge-developer-warning]");
  const cancel = warning.locator("[data-vrcforge-developer-cancel]");
  const confirm = warning.locator("[data-vrcforge-developer-confirm]");
  await toggle.click();
  await warning.waitFor();
  assert.equal(await warning.getAttribute("data-vrcforge-developer-warning"), "true");
  assert.equal((await warning.evaluate(element => element.outerHTML)).includes("one/1?&"), false);
  assert.equal(await confirm.isDisabled(), true);
  await page.clock.fastForward(3000);
  assert.equal(await confirm.isDisabled(), true);
  assert.equal(await cancel.isEnabled(), true);
  const deleted = page.waitForResponse(response => response.request().method() === "DELETE");
  await cancel.click();
  await deleted;
  assert.deepEqual(cancelled, ["/api/app/advanced-settings/developer-challenge/one%2F1%3F%26"]);
  assert.deepEqual(changes, []);

  await toggle.click();
  await warning.waitFor();
  await page.clock.fastForward(5500);
  assert.equal(await confirm.isDisabled(), true, "a longer server wait takes precedence");
  assert.equal(await cancel.isEnabled(), true);
  await page.clock.fastForward(3000);
  await warning.locator('[data-vrcforge-developer-countdown="0"]').waitFor();
  await confirm.evaluate(element => { element.click(); element.click(); });
  await panel.locator('input[type="range"][max="4"]').waitFor();
  assert.deepEqual(changes, [{ developerOptionsEnabled: true, developerChallengeId: "one/2?&" }]);
  assert.equal(await panel.locator("[data-vrcforge-log-trace-locked]").count(), 0);
  const trace = page.waitForResponse(response => response.url().endsWith("/diagnostics") && response.request().method() === "POST");
  await slider.press("End");
  await trace;
  assert.equal(await slider.getAttribute("data-vrcforge-log-level"), "trace");
  assert.deepEqual(levels.at(-1), { logLevel: "trace" });
  await panel.getByText(en.logLevelTraceDesc, { exact: true }).waitFor();
  await button("Developer section").click();
  await page.locator("[data-vrcforge-log-identities]").getByText("private-alias").waitFor();
  assert.equal(await panel.count(), 0);
  await button("About section").click();
  await toggle.click();
  await panel.locator('input[type="range"][max="3"]').waitFor();
  assert.deepEqual(changes[1], { developerOptionsEnabled: false });
  assert.equal(await slider.getAttribute("data-vrcforge-log-level"), "debug");

  await page.evaluate(() => window.enableDesktop());
  await panel.locator("[data-vrcforge-open-logs]").click();
  await toggle.click();
  await cancel.click();
  const calls = await page.evaluate(() => window.calls);
  assert.ok(calls.some(call => call.command === "open_logs_folder"));
  assert.ok(calls.some(call => call.command === "begin_developer_options_challenge"));
  assert.equal(calls.find(call => call.command === "cancel_developer_options_challenge").args.request.challengeId, "desktop");
  assert.deepEqual(errors, []);
  console.log("PASS settings diagnostics, ordered writes, feedback preview, desktop IPC and developer controls");
} finally {
  await browser.close();
}
