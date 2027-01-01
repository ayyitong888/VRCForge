import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { build } from "esbuild";
import { chromium } from "playwright";
import { en } from "./test_sidebar_project_navigation_ui.mjs";

export async function withHeader(check) {
  const bundle = await build({
    stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
      import React from "react";
      import { createRoot } from "react-dom/client";
      import { flushSync } from "react-dom";
      import i18n from "i18next";
      import { initReactI18next } from "react-i18next";
      import en from "./src/locales/en-US.json";
      import { WorkspaceHeader } from "./src/components/workspace/workspace-header";
      i18n.use(initReactI18next).init({ lng: "en", resources: { en: { translation: en } } });
      const root = createRoot(document.getElementById("root"));
      const actions = window.actions = [];
      window.render = props => flushSync(() => root.render(
        <WorkspaceHeader activeProjectLabel="Project" activeView="chat" activeChatTitle="Chat"
          theme="dark" startupIssue="" error="" healthErrors={0} healthWarnings={0}
          onDismissError={() => actions.push("dismiss")} onOpenDoctor={() => actions.push("doctor")}
          onRetryStartupOrHealth={() => actions.push("startup")} onRetryChatStorage={() => actions.push("storage")}
          {...props} />
      ));
    ` }, bundle: true, write: false, format: "iife", platform: "browser",
  });
  const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  try {
    const page = await browser.newPage();
    page.setDefaultTimeout(4000);
    await page.setContent('<div id="root"></div>');
    await page.addScriptTag({ content: bundle.outputFiles[0].text });
    await check(page, props => page.evaluate(props => window.render(props), props));
  } finally {
    await browser.close();
  }
}

async function checkRecovery(page, render) {
  await render({ error: "runtime disconnected" });
  const alerts = page.getByRole("alert");
  assert.ok(await alerts.getByText("runtime disconnected", { exact: true }).isVisible());
  assert.deepEqual(await alerts.getByRole("button").allInnerTexts(), [en.common.dismiss]);
  await alerts.getByRole("button", { name: en.common.dismiss }).click();

  await render({ runtimeStarting: true });
  assert.equal(await page.getByRole("status").innerText(), en.header.reconnecting);
  assert.equal(await alerts.count(), 0);
  await render({ chatStorageError: "Save is blocked", chatStorageNeedsDoctor: true });
  const storage = alerts.and(page.locator("[data-workspace-chat-storage-error]"));
  assert.ok(await storage.getByText("Save is blocked", { exact: true }).isVisible());
  assert.deepEqual(await storage.getByRole("button").allInnerTexts(), [en.sidebar.doctor]);
  await storage.getByRole("button", { name: en.sidebar.doctor }).click();

  await render({ chatStorageError: "Temporary outage" });
  await storage.getByRole("button", { name: en.doctor.retry }).click();
  await render({ chatStorageError: "Temporary outage", chatStorageRetrying: true });
  assert.equal(await storage.getByRole("button", { name: en.doctor.retrying }).isDisabled(), true);
  assert.deepEqual(await page.evaluate(() => window.actions), ["dismiss", "doctor", "storage"]);
  console.log("PASS: startup status, error dismissal and storage-specific recovery use their own actions.");
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) await withHeader(checkRecovery);
