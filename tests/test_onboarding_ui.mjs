import assert from "node:assert/strict";
import { build } from "esbuild";

const { outputFiles } = await build({
  stdin: { resolveDir: process.cwd(), contents: `
    export * as gateLogic from "./src/features/onboarding/onboarding-language-gate-state";
    export * as checklistLogic from "./src/components/onboarding/onboarding-checklist-state";
    export * as unityReadiness from "./src/lib/unity-readiness";
    export { hasRecentConnectorSelfTest } from "./src/lib/connector-verification";
  ` },
  bundle: true, write: false, format: "esm",
});
const { gateLogic, checklistLogic, unityReadiness, hasRecentConnectorSelfTest } =
  await import(`data:text/javascript;base64,${Buffer.from(outputFiles[0].contents).toString("base64")}`);

assert.deepEqual(checklistLogic.onboardingChecklistItemState(true, true), { completion: "done", position: "current" });
assert.deepEqual(checklistLogic.onboardingChecklistItemState(true, false), { completion: "done", position: "other" });
assert.deepEqual(checklistLogic.onboardingChecklistItemState(false, true), { completion: "pending", position: "current" });
assert.deepEqual(checklistLogic.onboardingChecklistItemState(false, false), { completion: "pending", position: "other" });

const readyTools = { status: "ok", detail: { readiness: { ready: true, inspectionMode: "core_version_only", inspectionSkipped: true } } };
assert.equal(unityReadiness.isVrcForgeUnityToolsReady(true, readyTools), true);
assert.equal(unityReadiness.isVrcForgeUnityToolsReady(false, readyTools), false);
assert.equal(unityReadiness.isVrcForgeUnityToolsReady(true, { status: "warning", detail: { readiness: { ready: true } } }), false);
assert.equal(unityReadiness.isVrcForgeUnityToolsReady(true, { status: "ok", detail: { readiness: { ready: false, blockerCode: "unity_editor_reload_dialog" } } }), false);
assert.equal(unityReadiness.isVrcForgeUnityToolsReady(true, { status: "ok", detail: {} }), false);

const resolve = (stored, smokeMode = false) => gateLogic.resolveOnboardingLaunchState(stored, smokeMode);
const savedLocaleStorage = new Map([
  ["vrcforge-locale", "ja-JP"],
]);
assert.deepEqual(gateLogic.readOnboardingStoredState(() => ({
  getItem: (key) => savedLocaleStorage.get(key) || null,
  setItem: (key, value) => savedLocaleStorage.set(key, value),
})), {
  onboardingComplete: false,
  hasSavedLocale: true,
  languageGateComplete: false,
});
assert.deepEqual(gateLogic.readOnboardingStoredState(() => { throw new Error("blocked"); }), {
  onboardingComplete: false,
  hasSavedLocale: false,
  languageGateComplete: false,
});
assert.deepEqual(resolve({ onboardingComplete: false, hasSavedLocale: false, languageGateComplete: false }), {
  showOnboarding: true,
  showLanguageGate: true,
  migrateLanguageGateCompletion: false,
});
assert.deepEqual(resolve({ onboardingComplete: false, hasSavedLocale: true, languageGateComplete: false }), {
  showOnboarding: true,
  showLanguageGate: false,
  migrateLanguageGateCompletion: true,
});
assert.deepEqual(resolve({ onboardingComplete: true, hasSavedLocale: false, languageGateComplete: false }), {
  showOnboarding: false,
  showLanguageGate: false,
  migrateLanguageGateCompletion: true,
});
assert.deepEqual(resolve({ onboardingComplete: false, hasSavedLocale: false, languageGateComplete: true }), {
  showOnboarding: true,
  showLanguageGate: false,
  migrateLanguageGateCompletion: false,
});
assert.deepEqual(resolve({ onboardingComplete: false, hasSavedLocale: false, languageGateComplete: false }, true), {
  showOnboarding: false,
  showLanguageGate: false,
  migrateLanguageGateCompletion: false,
});
assert.equal(gateLogic.persistOnboardingLanguageGateCompletion(() => ({ setItem: () => { throw new Error("blocked"); } })), false);
assert.equal(gateLogic.persistOnboardingLanguageGateCompletion(() => ({
  getItem: (key) => savedLocaleStorage.get(key) || null,
  setItem: (key, value) => savedLocaleStorage.set(key, value),
})), true);
assert.equal(savedLocaleStorage.get("vrcforge_onboarding_language_gate_completed"), "true");

const connector = {
  gateway: { enabled: true }, contextProjectPath: "selected",
  clients: { peer: { installed: true } },
  connectorActions: { peer: { ok: true, action: "install", verificationScope: "installation_self_test",
    verificationExpiresAt: 123, handshake: { ready: true } } },
};
assert.equal(hasRecentConnectorSelfTest(connector, true, "other", 122000), false);
assert.equal(hasRecentConnectorSelfTest(connector, true, "selected", 123000), false);
assert.equal(hasRecentConnectorSelfTest(connector, false, "selected", 122000), false);
assert.equal(hasRecentConnectorSelfTest(connector, true, "selected", 122000), true);
