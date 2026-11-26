import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import ts from "typescript";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const read = (relativePath) => readFile(path.join(root, relativePath), "utf8");
const releaseVersion = (await read("VERSION")).trim();

const challengeLogicPath = path.join(root, "src/components/settings/developer-options-challenge.ts");
const challengeLogicSource = await readFile(challengeLogicPath, "utf8");
const transpiled = ts.transpileModule(challengeLogicSource, {
  compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2020 },
  fileName: challengeLogicPath,
}).outputText;
const challengeLogic = await import(`data:text/javascript;base64,${Buffer.from(transpiled).toString("base64")}`);

const logLevelLogicPath = path.join(root, "src/components/settings/diagnostic-log-levels.ts");
const logLevelLogicSource = await readFile(logLevelLogicPath, "utf8");
const logLevelTranspiled = ts.transpileModule(logLevelLogicSource, {
  compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2020 },
  fileName: logLevelLogicPath,
}).outputText;
const logLevelLogic = await import(`data:text/javascript;base64,${Buffer.from(logLevelTranspiled).toString("base64")}`);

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

const [workspace, panel, control, dialog, controller, api, app] = await Promise.all([
  read("src/components/settings/settings-workspace.tsx"),
  read("src/components/settings/diagnostics-settings-panel.tsx"),
  read("src/components/settings/developer-options-control.tsx"),
  read("src/components/settings/developer-options-warning-dialog.tsx"),
  read("src/hooks/use-settings-workspace-controller.ts"),
  read("src/lib/api/app.ts"),
  read("src/App.tsx"),
]);
const feedback = await read("src/components/settings/support-feedback-panel.tsx");

assert.ok(workspace.includes("<DiagnosticsSettingsPanel"));
assert.ok(
  workspace.indexOf('{visibleSection === "about"') < workspace.indexOf("<DiagnosticsSettingsPanel")
    && workspace.indexOf("<DiagnosticsSettingsPanel") < workspace.indexOf('{visibleSection === "permissions"'),
  "normal diagnostics must render under About & Support",
);
assert.equal((workspace.match(/<DiagnosticsSettingsPanel/g) || []).length, 1);
assert.ok(workspace.includes("developerOptionsEnabled={developerOptionsEnabled}"));
assert.ok(workspace.includes("data-vrcforge-about"));
for (const key of ["aboutTitle", "aboutProduct", "aboutMcp", "aboutSafety", "aboutLicense"]) {
  assert.match(workspace, new RegExp(`t\\("settings\\.${key}"(?:[,\\)])`), `About must render settings.${key}`);
}
assert.ok(!workspace.includes("onSetDebugLogging"));
assert.ok(!workspace.includes("diagnosticsStatus?.logsDir"));
assert.ok(panel.includes("data-vrcforge-diagnostics-settings"));
assert.ok(panel.includes("<Slider"), "diagnostics uses the shared native slider control");
assert.ok(panel.includes("developerOptionsEnabled: boolean"));
assert.ok(panel.includes("availableDiagnosticLogLevels(developerOptionsEnabled)"));
assert.ok(panel.includes("normalizeDiagnosticLogLevel("));
assert.ok(panel.includes("const effectiveSelectedLevel = normalizeDiagnosticLogLevel(selectedLevel, developerOptionsEnabled)"));
assert.ok(panel.includes("max={availableLevels.length - 1}"));
assert.ok(panel.includes("availableLevels.map((level) =>"), "every available log level needs its visible label");
assert.ok(panel.includes("data-vrcforge-log-level-description={effectiveSelectedLevel}"));
assert.ok(panel.includes("data-vrcforge-log-trace-locked"));
assert.ok(panel.includes('t("settings.logLevelAriaValue"'));
assert.ok(panel.includes("const selectedDescription = t(logLevelDescriptionKey(effectiveSelectedLevel))"));
assert.ok(panel.includes("onChange={(event) => handleLevelChange"));
assert.ok(panel.includes("onLogLevelChange(level)"));
assert.ok(panel.includes("const level = availableLevels[nextIndex]"));
assert.ok(panel.includes("data-vrcforge-log-level={effectiveSelectedLevel}"));
assert.ok(panel.includes("data-vrcforge-open-logs"));
assert.ok(panel.includes("data-vrcforge-export-support"));
assert.match(feedback, /const requestSequence = \+\+previewRequestSequence\.current;/);
assert.match(feedback, /setPreview\(""\);[\s\S]*setBundleReady\(false\);/);
assert.match(feedback, /if \(requestSequence !== previewRequestSequence\.current\) return;/);
assert.ok(!panel.includes('t("settings.logRedaction")'));
assert.ok(!panel.includes('t("settings.logRetention")'));
assert.ok(!panel.includes("retentionDays"));
assert.ok(panel.includes("data-vrcforge-log-identities"));
assert.ok(panel.includes("export function DiagnosticIdentityMap"));
assert.ok(workspace.includes("<DiagnosticIdentityMap status={diagnosticsStatus}"));
assert.ok(
  workspace.indexOf('{visibleSection === "developer" && developerOptionsEnabled')
    < workspace.indexOf("<DiagnosticIdentityMap status={diagnosticsStatus}"),
  "the local identity map must live only inside the Developer section",
);
assert.ok(!panel.includes("logsDir"));

assert.ok(control.includes("beginDeveloperOptionsChallenge(endpoint)"));
assert.ok(control.includes("cancelDeveloperOptionsChallenge(endpoint"));
assert.ok(control.includes("onChange(true, active.challengeId)"));
assert.ok(control.includes("data-vrcforge-developer-toggle"));
assert.ok(dialog.includes("Math.max(DEVELOPER_OPTIONS_MINIMUM_WAIT_MS, waitMs)"));
assert.ok(dialog.includes("performance.now()"));
assert.ok(dialog.includes("disabled={!ready}"));
assert.ok(dialog.includes("data-vrcforge-developer-cancel"));
assert.ok(dialog.includes("data-vrcforge-developer-confirm"));
assert.ok(dialog.includes("data-vrcforge-developer-countdown"));
assert.match(dialog, /dataAttributes=\{\{ "data-vrcforge-developer-warning": "true" \}\}/);
assert.ok(!dialog.includes("data-vrcforge-developer-warning={challengeId}"));
const cancelButton = dialog.match(/<Button[\s\S]*?data-vrcforge-developer-cancel[\s\S]*?>/)?.[0] || "";
assert.ok(cancelButton);
assert.ok(!cancelButton.includes("disabled="), "Cancel must never be disabled");

assert.ok(controller.includes("diagnosticsRequestSequenceRef"));
assert.ok(controller.includes("diagnosticsWriteQueueRef"));
assert.match(controller, /diagnosticsWriteQueueRef\.current\s*\.catch/);
assert.ok(controller.includes("updateDiagnostics(targetEndpoint, { logLevel: level })"));
assert.ok(controller.includes('invoke("open_logs_folder")'));
assert.ok(api.includes('"begin_developer_options_challenge"'));
assert.ok(api.includes('"cancel_developer_options_challenge"'));
assert.ok(api.includes("encodeURIComponent(challengeId)"));
assert.ok(app.includes("developerChallengeId: next.developerChallengeId"));

const localeNames = ["en-US", "ja-JP", "zh-CN", "zh-TW"];
const locales = await Promise.all(
  localeNames.map(async (name) => [name, JSON.parse(await read(`src/locales/${name}.json`))]),
);
const flatten = (value, prefix = "", output = new Map()) => {
  for (const [key, entry] of Object.entries(value)) {
    const next = prefix ? `${prefix}.${key}` : key;
    if (entry && typeof entry === "object" && !Array.isArray(entry)) {
      flatten(entry, next, output);
    } else {
      output.set(next, String(entry));
    }
  }
  return output;
};
const flattened = locales.map(([name, locale]) => [name, flatten(locale)]);
const referenceKeys = [...flattened[0][1].keys()].sort();
const placeholders = (value) => [...value.matchAll(/{{\s*([^}\s]+)\s*}}/g)].map((match) => match[1]).sort();
for (const [name, entries] of flattened) {
  assert.deepEqual([...entries.keys()].sort(), referenceKeys, `${name} locale keys differ`);
  for (const key of referenceKeys) {
    assert.deepEqual(placeholders(entries.get(key)), placeholders(flattened[0][1].get(key)), `${name}:${key} placeholders differ`);
  }
  for (const level of ["Error", "Warn", "Info", "Debug", "Trace"]) {
    const description = entries.get(`settings.logLevel${level}Desc`) || "";
    assert.ok(description.trim().length >= 20, `${name}:settings.logLevel${level}Desc must explain the level`);
  }
  assert.equal(entries.get("settings.aboutProduct") || "", "VRCForge {{version}}");
  assert.match(entries.get("settings.aboutMcp") || "", /MCP 2\.0.*2026-07-28.*95/s);
  assert.match(entries.get("settings.aboutSafety") || "", /(approval|审批|審批|承認).*?(checkpoint|检查点|檢查點|チェックポイント).*?(rollback|回滚|回滾|ロールバック)/is);
  assert.match(entries.get("settings.aboutLicense") || "", /GPL-3\.0-only.*NOTICE.*DEPENDENCIES/is);
}

console.log("settings diagnostics/developer challenge contract: ok");
