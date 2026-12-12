import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const repo = fileURLToPath(new URL("..", import.meta.url));
const bundle = await build({
  stdin: {
    resolveDir: repo,
    loader: "tsx",
    contents: `
      import { useState } from "react";
      import { createRoot } from "react-dom/client";
      import { initializeI18n } from "./src/i18n";
      import { DoctorWorkspace } from "./src/components/doctor/doctor-workspace";
      import { useDoctorFixController } from "./src/features/doctor/use-doctor-fix-controller";
      const checks = Array.from({ length: 10 }, (_, index) => ({
        id: "warning." + index, title: "Warning " + index, status: "warning", howToFix: "Review warning " + index,
      }));
      checks.unshift({ id: "unknown", title: "Unknown check", status: "unknown", howToFix: "Review status" });
      checks.push({
        id: "late-error", title: "Late error", status: "error", howToFix: "Review the error",
        fixable: true, fixCommand: "vrcforge doctor --fix late-error", detail: { rawCode: "INTERNAL_TRACE_42" },
      });
      function Fixture() {
        const [developerOptionsEnabled, setDeveloperOptionsEnabled] = useState(false);
        const [projectPath, setProject] = useState("A");
        window.setProject = setProject;
        const doctor = useDoctorFixController({
          endpoint: "fixture", projectPath,
          onRefresh: async () => { window.refreshed = projectPath; },
          onMessage: message => { window.message = message; },
          onError: message => { window.error = message; },
        });
        window.runFix = () => doctor.fixCheck("late-error");
        window.setDoctorDevMode = setDeveloperOptionsEnabled;
        return <DoctorWorkspace
          report={{ ok: false, checks, version: projectPath }} loading={false} message="" messageTone="warn" fixingCheckId=""
          lastFixResult={doctor.lastFixResult} chatRecoveries={[]} chatPersistenceBlocked={false} resolvingChatStorageConflict={false}
          exportingSupportBundle={false} developerOptionsEnabled={developerOptionsEnabled}
          onRefresh={() => {}} onFix={() => { window.repaired = true; }}
          onResolveChatConflict={() => {}} onOpenSettings={() => {}} onExportSupportBundle={() => {}}
          onCopy={() => {}} formatPayload={(value) => JSON.stringify(value)} />;
      }
      void initializeI18n().then(() => createRoot(document.getElementById("root")).render(<Fixture />));
    `,
  },
  bundle: true,
  write: false,
  jsx: "automatic",
});

const browser = await chromium.launch({ headless: true, channel: "msedge" });
try {
  const page = await browser.newPage({ locale: "en-US" });
  await page.setContent('<div id="root"></div>');
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  const suggestions = page.locator("section").filter({ has: page.getByRole("heading", { name: "Suggested fixes" }) });
  assert.match(await suggestions.innerText(), /Late error[\s\S]+Warning 0[\s\S]+Warning 1/);
  assert.doesNotMatch(await suggestions.innerText(), /Unknown check|Warning 7/);
  await suggestions.getByRole("button", { name: "Late error" }).click();
  const focused = page.locator(":focus");
  assert.match(await focused.innerText(), /Late error/);
  assert.equal(await page.evaluate(() => window.repaired), undefined, "Opening details must not run a repair");
  await page.getByRole("button", { name: "Safe fix" }).click();
  assert.equal(await page.evaluate(() => window.repaired), true, "The existing repair action remains available");
  assert.equal(await page.getByText("INTERNAL_TRACE_42", { exact: false }).count(), 0);
  assert.equal(await page.getByText("vrcforge doctor --fix late-error", { exact: true }).count(), 0);
  await page.evaluate(() => window.setDoctorDevMode(true));
  await page.getByText("INTERNAL_TRACE_42", { exact: false }).waitFor();
  await page.getByText("vrcforge doctor --fix late-error", { exact: true }).waitFor();
  await page.evaluate(() => {
    window.__TAURI_INTERNALS__ = { invoke: () => new Promise(resolve => { window.finishFix = resolve; }) };
    window.pendingFix = window.runFix();
    window.setProject("B");
  });
  await page.getByText("B", { exact: true }).waitFor();
  await page.evaluate(async () => {
    window.finishFix({ checkId: "late-error", status: "repaired", phases: [] });
    await window.pendingFix;
  });
  assert.equal(await page.evaluate(() => window.refreshed), undefined, "A late repair must not refresh the previous project");
  assert.equal(await page.evaluate(() => window.message || window.error), "");
  assert.equal(await page.getByText("Repaired", { exact: true }).count(), 0);
} finally {
  await browser.close();
}
