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
      'import { DataRootSettingsPanel } from "./src/components/settings/data-root-settings-panel";',
      'void i18n.use(initReactI18next).init({lng:"en",resources:{en:{translation:en}},interpolation:{escapeValue:false}}).then(() =>',
      '  createRoot(document.getElementById("root")).render(<DataRootSettingsPanel endpoint={location.origin}/>));',
    ].join("\n"),
  },
  bundle: true,
  write: false,
  format: "iife",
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
    } else {
      response.end(JSON.stringify(status));
    }
  } else {
    response.setHeader("Content-Type", "text/html");
    response.end('<!doctype html><div id="root"></div><script src="/fixture.js"></script>');
  }
});
await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
let browser;
try {
  browser = await chromium.launch({ channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge", headless: true });
  const page = await browser.newPage();
  const url = "http://127.0.0.1:" + server.address().port;
  await page.goto(url);
  const panel = page.locator("[data-vrcforge-data-root-split]");
  await panel.waitFor();
  assert.match(await panel.innerText(), /Two data directories detected/);
  assert.match(await panel.innerText(), /C:\/profile\/current/);
  assert.match(await panel.innerText(), /D:\/profile\/migrated/);
  assert.match(await panel.innerText(), /avoid overwriting files: logs/);
  const adopt = panel.getByRole("button", { name: /Use the merged directory/ });
  assert.equal(await adopt.isEnabled(), false);
  assert.equal(await page.getByRole("button", { name: "Save", exact: true }).isEnabled(), false);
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
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await success.waitFor();
  assert.deepEqual(posted.at(-1), { path: "D:/profile/plain", adoptExisting: false });
  assert.equal(await page.locator("[data-vrcforge-data-root-path]").innerText(), current);

  const desktop = await browser.newPage();
  await desktop.addInitScript(({ activeRoot, oldRoot }) => {
    window.openedFolders = [];
    window.__TAURI_INTERNALS__ = {
      invoke: async (cmd, args) => {
        if (cmd === "fetch_data_root") {
          return {
            path: activeRoot, writable: true, inProgramFiles: false, migrated: false,
            retainedRoots: [
              { path: oldRoot, bytes: 1_610_612_736, sizeComplete: true, containsLiveData: true },
              { path: "D:/profile/another", bytes: 3, sizeComplete: false, containsLiveData: false },
            ],
          };
        }
        if (cmd === "open_local_folder") {
          window.openedFolders.push(args.path);
          return;
        }
        throw new Error("Unexpected desktop invocation: " + cmd);
      },
    };
  }, { activeRoot: migrated, oldRoot: current });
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
  console.log("PASS Edge: split, reviewed adoption, scheduled copy, retained sizes, and confirmed manual folder access");
} finally {
  await browser?.close();
  server.closeAllConnections();
  await new Promise((resolve) => server.close(resolve));
}
