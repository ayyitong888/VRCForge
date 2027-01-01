// Isolated component acceptance: synthetic quota/files only; never a live backend.
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { build } from "esbuild";

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import React, { useState } from "react";
    import { createRoot } from "react-dom/client";
    import i18n from "i18next";
    import { initReactI18next } from "react-i18next";
    import en from "./src/locales/en-US.json";
    import { CheckpointStoragePanel } from "./src/components/settings/checkpoint-storage-panel";
    import { useSettingsWorkspaceController } from "./src/hooks/use-settings-workspace-controller";
    i18n.use(initReactI18next).init({ lng: "en", resources: { en: { translation: en } }, interpolation: { escapeValue: false } });
    window.deleted = [];
    window.commands = [];
    window.__TAURI_INTERNALS__ = { invoke: async (command, args) => {
      window.commands.push([command, args]);
      if (command === "select_folder") return window.nextFolder ?? null;
      if (command === "update_external_agent_gateway") {
        const directory = args.request.checkpointArchiveDirectory;
        if (directory.startsWith("/")) {
          const ok = directory.startsWith("/new folder/");
          return { gateway: {
            checkpointArchiveUsage: { directory: ok ? directory : window.previousMove },
            checkpointArchiveRelocate: ok ? { ok, copiedCount: 0 } : { ok, error: "restore in progress" },
          } };
        }
        window.previousMove = directory;
        return new Promise(resolve => {
          window.finishMove = () => resolve({ gateway: {
            checkpointArchiveUsage: { directory: args.request.checkpointArchiveDirectory },
            checkpointArchiveRelocate: { ok: true, copiedCount: 3 },
          } });
        });
      }
    } };
    function Fixture() {
      const { storage } = useSettingsWorkspaceController({
        endpoint: location.origin, runtimeConnected: true, activeProjectPath: "", refresh: async () => {},
        setError: () => {}, setActiveView: () => {}, startRuntime: async () => null,
      });
      const [quota, setQuota] = useState({ maxSizeMb: 1, protectedSizeBytes: 0 });
      window.setQuota = (next) => setQuota(quota => ({ ...quota, ...next }));
      const [archives, setArchives] = useState([
        { checkpointId: "latest1", sizeBytes: 786432, protected: false, autoCleanupProtected: true, protectionReason: "recent" },
        { checkpointId: "latest2", sizeBytes: 262144, protected: false, autoCleanupProtected: true, protectionReason: "recent" },
        { checkpointId: "recovering", sizeBytes: 524288, protected: true, autoCleanupProtected: true, protectionReason: "active_recovery" },
      ]);
      window.setWriteActive = active => setArchives(rows => rows.map(row => row.checkpointId === "latest2"
        ? { ...row, label: active ? "Running write" : "Interrupted write", protected: active,
            autoCleanupProtected: active, protectionReason: active ? "active_write" : "" }
        : row));
      const sizeBytes = archives.reduce((sum, archive) => sum + archive.sizeBytes, 0);
      const status = { gateway: { checkpointArchiveMaxSizeMb: quota.maxSizeMb, checkpointArchiveUsage: {
        ok: true, directory: storage.status?.gateway.checkpointArchiveUsage.directory ?? "/fixture",
        defaultDirectory: "D:/data/checkpoint-archives",
        archives, sizeBytes, protectedSizeBytes: Math.min(quota.protectedSizeBytes, sizeBytes),
        archiveCount: archives.length, maxSizeMb: quota.maxSizeMb,
        cleanupLogPath: "/fixture/checkpoint-archive-cleanup.jsonl",
        recentAutoCleanup: [{ deletedAt: "2026-01-01T12:00:00Z", maxSizeMb: 1,
          deleted: [{ checkpointId: "auto-deleted-1", path: "/fixture/auto-deleted-1.zip", sizeBytes: 64 }] }],
      } } };
      return <>
        <CheckpointStoragePanel {...storage} status={status}
          onDeleteSelected={ids => { window.deleted.push(ids); setArchives(v => v.filter(a => !ids.includes(a.checkpointId))); }} />
      </>;
    }
    createRoot(document.getElementById("root")).render(<Fixture />);
  ` },
  bundle: true, write: false, format: "iife", jsx: "automatic", define: { "process.env.NODE_ENV": '"test"' },
});

// Loopback-only, fixture data without secrets; server/browser live only in this test.
const server = createServer((request, response) => {
  if (request.url === "/fixture.js") {
    response.setHeader("Content-Type", "text/javascript");
    response.end(bundle.outputFiles[0].text);
  } else if (request.url === "/") {
    response.setHeader("Content-Type", "text/html");
    response.end('<!doctype html><div id="root"></div><script src="/fixture.js"></script>');
  } else { response.statusCode = 404; response.end(); }
});
await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
let browser;
try {
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage();
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.goto(`http://127.0.0.1:${server.address().port}/`);
  const dialog = page.getByRole("dialog");
  const capacity = page.locator("[data-checkpoint-archive-quota=capacity]");
  const inlineOverage = page.getByRole("status").filter({ hasText: "Archives protected for recovery" });
  async function refresh(next, expectedCapacity, expectedNotice) {
    await page.evaluate(next => window.setQuota(next), next);
    await page.waitForFunction(state => document.querySelector("[data-checkpoint-archive-quota=capacity]")?.dataset.limitState === state,
      expectedCapacity);
    await inlineOverage.waitFor({ state: expectedNotice ? "visible" : "hidden" });
    assert.equal(await dialog.isVisible(), false, "Storage shows quota inline without opening a dialog");
    assert.deepEqual(await page.evaluate(() => window.deleted), [], "observing storage usage cannot delete archives");
  }
  await capacity.waitFor();
  await page.getByRole("button", { name: "Open folder", exact: true }).click();
  assert.deepEqual(await page.evaluate(() => window.commands), [["open_checkpoint_archive_folder", {}]]);
  const choose = page.getByRole("button", { name: /^Choose/ });
  await choose.click();
  assert.deepEqual(await page.evaluate(() => window.commands.slice(1)), [
    ["select_folder", { initialPath: "/fixture" }],
  ], "canceling the picker leaves the archive store alone");
  await page.evaluate(() => { window.nextFolder = "E:\\Test folder"; });
  await choose.click();
  await page.waitForFunction(() => Boolean(window.finishMove), null, { timeout: 3000 });
  assert.equal(await page.getByRole("button", { name: "Moving…", exact: true }).isDisabled(), true);
  assert.equal(await page.getByRole("textbox").count(), 0, "the desktop picker needs no manual path or second submit");
  const moves = await page.evaluate(() => window.commands
    .filter(([command]) => command === "update_external_agent_gateway")
    .map(([, args]) => args.request.checkpointArchiveDirectory));
  assert.deepEqual(moves, ["E:\\Test folder\\checkpoint-archives"]);
  assert.ok(await page.getByText("/fixture", { exact: true }).isVisible(), "only a confirmed move changes the path");
  await page.evaluate(() => window.finishMove());
  await page.getByText(moves[0], { exact: true }).waitFor({ timeout: 3000 });
  await page.getByText("Moved 3 archive(s) to the new directory.").waitFor({ timeout: 3000 });
  assert.deepEqual(await page.evaluate(() => window.deleted), []);
  await refresh({}, "over", false);
  assert.match(await capacity.innerText(), /1.5 MB/);
  await refresh({ protectedSizeBytes: 1_572_864 }, "over", true);
  assert.match(await inlineOverage.innerText(), /1.5 MB, exceeding the budget by 0.5 MB/);
  await refresh({}, "over", true);
  assert.equal(await inlineOverage.count(), 1, "unchanged observations keep one inline notice");
  await refresh({ protectedSizeBytes: 1_048_576 }, "over", false);
  await refresh({ protectedSizeBytes: 1_572_864 }, "over", true);
  await refresh({ maxSizeMb: 0 }, "unlimited", false);
  await refresh({ maxSizeMb: 1.5 }, "at", false);
  await refresh({ maxSizeMb: 1 }, "over", true);
  const automatic = page.getByRole("checkbox", { name: "Automatic checkpoints" });
  assert.equal(await automatic.isChecked(), true);
  const boxes = page.getByRole("listitem").getByRole("checkbox");
  assert.equal(await page.getByText("Latest retained", { exact: true }).count(), 2);
  assert.equal(await page.getByText("Retained for recovery", { exact: true }).count(), 1);
  assert.equal(await boxes.count(), 3);
  assert.equal(await boxes.nth(0).isEnabled(), true);
  assert.equal(await boxes.nth(1).isEnabled(), true);
  assert.equal(await boxes.nth(2).isDisabled(), true, "a pending recovery still needs its archive");
  await page.evaluate(() => window.setWriteActive(true));
  const running = page.getByRole("checkbox", { name: "Running write" });
  assert.equal(await running.isDisabled(), true);
  await page.getByRole("button", { name: "Select all", exact: true }).click();
  assert.equal(await running.isChecked(), false);
  await page.evaluate(() => window.setWriteActive(false));
  const interrupted = page.getByRole("checkbox", { name: "Interrupted write" });
  assert.equal(await interrupted.isEnabled(), true);
  await interrupted.check();
  assert.equal(await interrupted.isChecked(), true);
  await page.getByRole("button", { name: "Invert", exact: true }).click();
  assert.equal(await automatic.isChecked(), true, "archive selections never toggle automatic backups");
  await boxes.nth(0).check();
  assert.equal(await boxes.nth(2).isChecked(), false);
  await page.getByRole("button", { name: "Delete selected", exact: true }).click();
  assert.deepEqual(await page.evaluate(() => window.deleted), []);
  const warning = page.getByRole("alert");
  assert.match(await warning.innerText(), /permanently remove/);
  assert.doesNotMatch(await warning.innerText(), /recovering/);
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  assert.deepEqual(await page.evaluate(() => window.deleted), []);
  await page.getByRole("button", { name: "Delete selected", exact: true }).click();
  const confirm = page.getByRole("button", { name: /Delete 1 selected archive/ });
  // Adding another target must first update the confirmation, even though the original remains selected.
  await interrupted.check();
  await confirm.click();
  assert.deepEqual(await page.evaluate(() => window.deleted), []);
  await page.getByRole("button", { name: /Delete 2 selected archive/ }).waitFor();
  await interrupted.uncheck();
  await warning.waitFor({ state: "detached", timeout: 3000 });
  await page.getByRole("button", { name: "Delete selected", exact: true }).click();
  await confirm.evaluate(button => button.click());
  assert.deepEqual(await page.evaluate(() => window.deleted), [], "synthetic click cannot confirm a deletion");
  await confirm.click();
  assert.deepEqual(await page.evaluate(() => window.deleted), [["latest1"]]);
  assert.equal(await boxes.count(), 2, "list refreshes and leaves the recovery intact");
  assert.equal(await inlineOverage.count(), 0, "the issue no longer appears when usage falls under budget");
  const cleanupId = page.getByText("auto-deleted-1", { exact: true });
  assert.equal(await cleanupId.isVisible(), false);
  await page.getByText("Automatic cleanup history", { exact: true }).click();
  assert.equal(await cleanupId.isVisible(), true);
  assert.equal(await page.getByText("/fixture/checkpoint-archive-cleanup.jsonl", { exact: true }).isVisible(), true);
  await page.evaluate(() => { window.nextFolder = "/blocked"; });
  await choose.click();
  await page.getByText("Could not move archives: restore in progress").waitFor({ timeout: 5000 });
  assert.ok(await page.getByText(moves[0], { exact: true }).isVisible());
  await page.evaluate(() => { window.nextFolder = "/new folder"; });
  await choose.click();
  await page.getByText("Archive folder changed. New backups will be saved there.").waitFor({ timeout: 5000 });
  assert.ok(await page.getByText("/new folder/checkpoint-archives", { exact: true }).isVisible());
  assert.equal(await page.getByText(/restore in progress/).count(), 0);
  await page.evaluate(() => { delete window.__TAURI_INTERNALS__; window.setQuota({}); });
  await page.getByText("Use the desktop app to delete or move archives.").waitFor({ timeout: 3000 });
  assert.equal(await choose.count(), 0);
  assert.equal(await boxes.nth(0).isDisabled(), true);
  assert.equal(await page.getByRole("button", { name: "Delete selected", exact: true }).isDisabled(), true);
  assert.deepEqual(errors, []);
  console.log("PASS browser fixture: Storage capacity and protected overage, cancel, confirmed delete, and automatic cleanup history");
} finally {
  await browser?.close();
  await new Promise(resolve => server.close(resolve));
}
