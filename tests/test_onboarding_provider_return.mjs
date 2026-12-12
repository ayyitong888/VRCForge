import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { build } from "esbuild";
import { chromium } from "playwright";

const app = await readFile("src/App.tsx", "utf8");
const providerHook = await readFile("src/features/providers/use-provider-settings.ts", "utf8");
assert.match(app, /const \{[\s\S]*?providerReadyForOnboarding[\s\S]*?\} = useProviderSettings\(/);
assert.match(app, /providerReadyForOnboarding\}\s*\/\/|providerReadyForOnboarding\s*[,}]/);
assert.match(providerHook, /providerTestPassedForPersistedConfig: persistedProviderTestPassed/);
assert.match(providerHook, /providerReadyForOnboarding: persistedProviderTestPassed/);

const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import React, { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { useOnboarding } from "./src/features/onboarding/use-onboarding";
    localStorage.setItem("vrcforge-locale", "ja-JP");
    window.navigation = [];
    function Fixture() {
      const [provider, verifyProvider] = useState(false);
      const [external, verifyExternal] = useState(false);
      const [picker, openPicker] = useState(false);
      const flow = useOnboarding({
        smokeMode: false, providerReadyForOnboarding: provider, externalAgentVerified: external,
        showProjectModal: picker, openSettingsSection: section => window.navigation.push(section),
        showChat: () => window.navigation.push("chat"), openProjectPicker: () => openPicker(true),
      });
      window.actions = { ...flow.dialog, verifyProvider, verifyExternal, openPicker, restart: flow.restart };
      return <output>{flow.dialog.languageOpen ? "language" : flow.dialogOpen ? "checklist" : flow.guide || "hidden"}:{flow.dialog.stepIndex}</output>;
    }
    createRoot(document.getElementById("root")).render(<Fixture />);
  ` },
  bundle: true, write: false, format: "iife", jsx: "automatic",
});
const browser = await chromium.launch({ channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage();
  await page.route("**/*", route => route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' }));
  await page.goto("http://127.0.0.1/");
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  const action = (name, value) => page.evaluate(([key, arg]) => window.actions[key](arg), [name, value]);
  const expectState = async (state, navigation, complete = null) => {
    await page.waitForFunction(text => document.querySelector("output")?.textContent === text, state);
    assert.deepEqual(await page.evaluate(() => [
      window.navigation, localStorage.getItem("vrcforge_onboarded"), localStorage.getItem("vrcforge-locale"),
    ]), [navigation, complete, "ja-JP"]);
  };
  await expectState("checklist:0", []);
  await action("onNextStep");
  await action("onNextStep");
  await action("onOpenSettings");
  await action("verifyExternal", true);
  await expectState("models:2", ["models"]);
  await action("verifyProvider", true);
  await expectState("checklist:2", ["models", "chat"]);
  await action("verifyExternal", false);
  await action("onOpenExternalSettings");
  await expectState("connectors:2", ["models", "chat", "connectors"]);
  await action("verifyExternal", true);
  const returned = ["models", "chat", "connectors", "chat"];
  await expectState("checklist:2", returned);
  await action("onOpenProjectPicker");
  await expectState("hidden:2", returned);
  await action("openPicker", false);
  await expectState("checklist:2", returned);
  await action("onFinish");
  await action("verifyProvider", false);
  await action("verifyProvider", true);
  await expectState("hidden:2", returned, "true");
  await action("restart");
  await expectState("checklist:0", [...returned, "chat"]);
  console.log("PASS onboarding returns only for its own verified target, retaining language and step");
} finally {
  await browser.close();
}
