import assert from "node:assert/strict";
import { createServer } from "node:http";
import { build } from "esbuild";
import { chromium } from "playwright";

const { outputFiles } = await build({
  stdin: {
    resolveDir: process.cwd(),
    loader: "tsx",
    contents: [
      'import React from "react";',
      'import { createRoot } from "react-dom/client";',
      'import i18n from "i18next";',
      'import { initReactI18next } from "react-i18next";',
      'import en from "./src/locales/en-US.json";',
      'import { dataRootUpdateOutcome } from "./src/components/settings/data-root-settings-panel";',
      'import { SettingsWorkspace } from "./src/components/settings/settings-workspace";',
      'window.dataRootUpdateOutcome = dataRootUpdateOutcome;',
      'void i18n.use(initReactI18next).init({lng:"en",resources:{en:{translation:en}},interpolation:{escapeValue:false}}).then(() =>',
      '  createRoot(document.getElementById("root")).render(<SettingsWorkspace activeSection="storage" renderModels={() => null} storage={{loading: false, limitInput: ""}} endpoint={location.origin} runtimeConnected={false} selectedProjectPath="" />));',
    ].join("\n"),
  },
  bundle: true,
  write: false,
  format: "esm",
  jsx: "automatic",
  define: { "process.env.NODE_ENV": '"test"' },
});

const current = "C:/profile/current";
const migrated = "D:/profile/migrated";
const active = { path: current, writable: true, inProgramFiles: false, migrated: false };
const split = { currentPath: current, targetPath: migrated, currentItems: ["logs"], targetItems: ["logs", "artifacts"], conflicts: ["logs"] };
let status = { ...active, split };
const posted = [];
const server = createServer(async (request, response) => {
  if (request.url === "/fixture.js") {
    response.setHeader("Content-Type", "text/javascript");
    response.end(outputFiles[0].text);
  } else if (request.url === "/api/app/settings/data-root") {
    response.setHeader("Content-Type", "application/json");
    if (request.method === "POST") {
      let body = "";
      for await (const part of request) body += part;
      posted.push(JSON.parse(body));
      status = { ...active, pendingPath: posted.at(-1).path };
      response.end(JSON.stringify({ ok: true, errors: [], migrated: [], dataRoot: status }));
    } else if (request.method === "GET") {
      response.end(JSON.stringify(status));
    } else {
      response.writeHead(405).end();
    }
  } else {
    response.setHeader("Content-Type", "text/html");
    response.end('<!doctype html><div id="root"></div><script type="module" src="/fixture.js"></script>');
  }
});
await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
let browser;
try {
  browser = await chromium.launch({ channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge", headless: true });
  const errorsOnPage = [];
  const page = await browser.newPage();
  page.on("pageerror", e => { errorsOnPage.push(e.message); console.error(e); });
  const url = "http://127.0.0.1:" + server.address().port;
  await page.goto(url);
  page.setDefaultTimeout(5000);
  const dataRootUpdateOutcome = (result, fallback) =>
    page.evaluate(args => window.dataRootUpdateOutcome(...args), [result, fallback]);
  assert.deepEqual(
    await dataRootUpdateOutcome({ ok: true, errors: [], migrated: ["a", "b"] }, "fallback"),
    { ok: true, errors: [], migrated: ["a", "b"] },
    "success must keep the migrated list",
  );
  assert.deepEqual(
    await dataRootUpdateOutcome({ ok: false, errors: ["bad path"], migrated: [] }, "fallback"),
    { ok: false, errors: ["bad path"], migrated: [] },
    "failure must surface the backend error list verbatim",
  );
  assert.deepEqual(
    await dataRootUpdateOutcome({ ok: false, errors: [], migrated: ["x"] }, "fallback"),
    { ok: false, errors: ["fallback"], migrated: [] },
    "an empty error list must fall back to the locale message",
  );

  const panel = page.locator("[data-vrcforge-data-root-split]");
  await panel.waitFor();
  assert.equal(await page.locator("[data-vrcforge-data-root]").count(), 1);
  assert.equal(await page.locator('[data-settings-panel="data-root"]').getByRole("heading", { name: "Data directory", exact: true }).count(), 1);
  assert.match(await panel.innerText(), /Two data directories detected/);
  assert.match(await panel.innerText(), /C:\/profile\/current/);
  assert.match(await panel.innerText(), /D:\/profile\/migrated/);
  assert.match(await panel.innerText(), /avoid overwriting files: logs/);
  const adopt = panel.getByRole("button", { name: /Use the merged directory/ });
  assert.equal(await adopt.isEnabled(), false);
  assert.equal(await page.locator("[data-vrcforge-data-root]").getByRole("button", { name: "Save", exact: true }).isEnabled(), false);
  await panel.getByRole("checkbox").click();
  assert.equal(await adopt.isEnabled(), true);
  assert.deepEqual(posted, []);
  await adopt.click();
  const success = page.locator("[data-vrcforge-data-root-success]");
  await success.waitFor();
  assert.deepEqual(posted, [{ path: migrated, adoptExisting: true }]);
  assert.match(await success.innerText(), /Directory scheduled for restart: D:\/profile\/migrated/);
  assert.equal(await page.locator("[data-vrcforge-data-root-path]").innerText(), current);

  status = active;
  await page.reload();
  const input = page.locator("[data-vrcforge-data-root-input]");
  await page.waitForFunction(() => document.querySelector("[data-vrcforge-data-root-input]")?.value === "C:/profile/current");
  await input.fill("D:/profile/plain");
  await page.locator("[data-vrcforge-data-root]").getByRole("button", { name: "Save", exact: true }).click();
  await success.waitFor();
  assert.deepEqual(posted.at(-1), { path: "D:/profile/plain", adoptExisting: false });
  assert.equal(await page.locator("[data-vrcforge-data-root-path]").innerText(), current);

  const desktop = await browser.newPage();
  desktop.on("pageerror", e => { errorsOnPage.push(e.message); console.error(e); });
  desktop.setDefaultTimeout(5000);
  await desktop.addInitScript(({ activeRoot, oldRoot, split }) => {
    window.saves = [];
    window.openedFolders = [];
    window.__TAURI_INTERNALS__ = {
      invoke: async (cmd, args) => {
        if (cmd === "fetch_data_root") {
          return {
            path: activeRoot, writable: false, inProgramFiles: true, migrated: false, split,
            retainedRoots: [
              { path: oldRoot, bytes: 1_610_612_736, sizeComplete: true, containsLiveData: true },
              { path: "D:/profile/another", bytes: 3, sizeComplete: false, containsLiveData: false },
            ],
          };
        }
        if (cmd === "update_data_root") {
          const { path, adoptExisting } = args.request;
          window.saves.push({ path, adoptExisting });
          if (window.saves.length === 1) return { ok: false, errors: ["Busy", "Try again"] };
          if (window.saves.length === 2) return { ok: false, errors: [] };
          return { ok: true, errors: [], migrated: [], dataRoot: { path: activeRoot, writable: true, pendingPath: path } };
        }
        if (cmd === "open_local_folder") {
          window.openedFolders.push(args.path);
          return;
        }
        throw new Error("Unexpected desktop invocation: " + cmd);
      },
    };
  }, { activeRoot: migrated, oldRoot: current, split: { ...split, currentPath: migrated, targetPath: current } });
  await desktop.goto(url);
  const retained = desktop.locator("[data-vrcforge-data-root-retained]");
  await retained.waitFor();
  assert.match(await retained.innerText(), /Previous data directories are still on disk/);
  assert.match(await retained.innerText(), /File size: 1.5 GB/);
  assert.match(await retained.innerText(), /at least 3 B \(measurement incomplete\)/);
  const oldProfile = retained.getByRole("listitem").filter({ hasText: current });
  assert.match(await oldProfile.innerText(), /also contains data still in use, such as the app profile or settings/);
  const openOldProfile = oldProfile.getByRole("button", { name: "Open old directory" });
  assert.equal(await openOldProfile.isEnabled(), false);
  await oldProfile.getByRole("checkbox").click();
  assert.equal(await openOldProfile.isEnabled(), true);
  assert.deepEqual(await desktop.evaluate(() => window.openedFolders), []);
  await openOldProfile.click();
  await desktop.waitForFunction(() => window.openedFolders.length === 1);
  assert.deepEqual(await desktop.evaluate(() => window.openedFolders), [current]);
  assert.equal(await openOldProfile.isEnabled(), false);
  const settings = desktop.locator("[data-vrcforge-data-root]");
  assert.ok(await settings.getByText("Not writable", { exact: true }).isVisible());
  assert.ok(await settings.getByText(/inside Program Files/).isVisible());
  const merge = settings.getByRole("button", { name: /Use the merged directory/ });
  assert.ok(await merge.isDisabled());
  await settings.getByRole("checkbox", { name: /reviewed and kept/ }).check();
  await merge.click();
  const errors = settings.locator("[data-vrcforge-data-root-errors] li");
  await settings.getByText("Busy", { exact: true }).waitFor();
  assert.deepEqual(await errors.allTextContents(), ["Busy", "Try again"]);
  assert.equal(await settings.locator("[data-vrcforge-data-root-success]").count(), 0);
  await merge.click();
  await settings.getByText("Failed to update the data directory.").waitFor();
  assert.equal(await errors.count(), 1);
  await merge.click();
  await settings.getByText("Data directory saved.").waitFor();
  assert.equal(await errors.count(), 0);
  assert.equal(await settings.locator("[data-vrcforge-data-root-path]").innerText(), migrated);
  assert.ok(await settings.getByText("Restart the app for the change to take effect.").isVisible());
  assert.ok(await settings.getByText("Writable", { exact: true }).isVisible());
  assert.equal(await settings.getByText(/inside Program Files/).count(), 0);
  assert.equal(await settings.getByRole("textbox").inputValue(), current);
  await settings.getByRole("textbox").fill("  D:/profile/other  ");
  await settings.getByRole("button", { name: "Save", exact: true }).click();
  await settings.getByText("Directory scheduled for restart: D:/profile/other").waitFor();
  assert.deepEqual(await desktop.evaluate(() => window.saves), [
    ...Array(3).fill({ path: current, adoptExisting: true }),
    { path: "D:/profile/other", adoptExisting: false },
  ]);
  assert.deepEqual(errorsOnPage, []);
  console.log("PASS Edge: split, reviewed adoption, scheduled copy, retained sizes, and confirmed manual folder access");
} finally {
  await browser?.close();
  server.closeAllConnections();
  await new Promise((resolve) => server.close(resolve));
}
