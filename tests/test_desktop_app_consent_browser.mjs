import assert from "node:assert/strict";
import { build } from "esbuild";
import { chromium } from "playwright";

const { outputFiles } = await build({
  stdin: { loader: "tsx", resolveDir: process.cwd(), contents: `
    import React from "react";
    import { createRoot } from "react-dom/client";
    import i18next from "i18next";
    import { initReactI18next } from "react-i18next";
    import en from "./src/locales/en-US.json";
    import { ComputerUseActivitySurface } from "./src/components/runtime/computer-use-activity-surface";
    import { SettingsWorkspace } from "./src/components/settings/settings-workspace";
    i18next.use(initReactI18next).init({ lng: "en", resources: { en: { translation: en } } });
    const root = createRoot(document.getElementById("root"));
    window.showConsent = () => root.render(<ComputerUseActivitySurface theme="light"
      actions={[{action: "computer_use", actionId: "a", status: "claimed", provider: "embedded-ctypes-win32", appConsent: "Fixture A"}]}
      cancellingActionIds={[]} onChooseApp={(...args) => window.answer = args} onCancel={() => window.stopped = true} />);
    window.showPermissions = (permission) => root.render(<SettingsWorkspace activeSection="permissions" developerOptionsEnabled={false}
      visionProvider="" apiProvider="" inputPredictionModelOptions={[]} computerUseApps={["Fixture A"]} permission={permission}
      onRemoveDesktopApp={app => window.revoked = app} />);
  ` },
  bundle: true, write: false, platform: "browser", jsx: "automatic",
  define: { "import.meta.url": '"https://fixture.invalid/main.js"', "process.env.NODE_ENV": '"production"' },
});
const browser = await chromium.launch({ channel: "msedge", headless: true });
try {
  const page = await browser.newPage();
  await page.setContent('<div id="root"></div>');
  await page.addScriptTag({ content: outputFiles[0].text });
  await page.evaluate(() => window.showConsent());
  for (const [name, choice] of [["Just this time", "once"], ["Always allow", "always"], ["Deny", "deny"]]) {
    await page.getByRole("button", {name, exact: true}).click();
    assert.deepEqual(await page.evaluate(() => window.answer), ["a", "Fixture A", choice]);
  }
  await page.evaluate(() => window.showPermissions());
  await page.getByRole("button", {name: "Remove access", exact: true}).click({ timeout: 4000 });
  assert.equal(await page.evaluate(() => window.revoked), "Fixture A");
  assert.equal(await page.getByText("Enabled before", {exact:true}).count(), 0);
  await page.evaluate(() => window.showPermissions({executionMode:"approval",roslynFullAutoEverEnabled:true,roslynRiskAcknowledged:false}));
  const formerFull = page.getByText("Enabled before", {exact:true});
  await formerFull.waitFor();
  assert.match(await formerFull.getAttribute("class"), /text-warning/);
  assert.ok(await page.getByText("The current permission mode controls approvals.", {exact:true}).isVisible());
  await page.evaluate(() => window.showPermissions({executionMode:"roslyn_full_auto",roslynFullAutoEverEnabled:true,roslynRiskAcknowledged:false}));
  await formerFull.waitFor({state:"hidden"});
  assert.ok(await page.getByText("High Risk", {exact:true}).isVisible());
  console.log("Passed consent, revocation, and the former full-permission safety notice.");
} finally {
  await browser.close();
}
