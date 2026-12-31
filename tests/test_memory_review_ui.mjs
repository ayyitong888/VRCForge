import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";
import { chromium } from "playwright";
import postcss from "postcss";
import tailwind from "tailwindcss";
import { assertLocaleKeysAndPlaceholders, flattenLocale } from "./fixtures/locale-contract.mjs";

const root = fileURLToPath(new URL("../", import.meta.url));
const fixture = await build({
  stdin: { resolveDir: root, loader: "tsx", contents: `
    import { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { mockIPC } from "@tauri-apps/api/mocks";
    import { AppSidebar } from "./src/components/sidebar/app-sidebar";
    import { SettingsWorkspace } from "./src/components/settings/settings-workspace";
    import { initializeI18n, setLocale } from "./src/i18n";

    // Keep the production components, hook, API client and translations. Pause only the IPC replies.
    window.pending = [];
    mockIPC((command, { request }) => new Promise((resolve, reject) => {
      window.pending.push({ command, request, resolve, reject });
    }));
    const i18n = await initializeI18n();
    window.language = async code => {
      await setLocale(code);
      return i18n.getResourceBundle(code, "translation");
    };
    function Settings() {
      const [section, navigate] = useState("models");
      const [connected, setConnected] = useState(false);
      window.connect = setConnected;
      return <>
        <AppSidebar activeView="settings" activeSettingsSection={section} onOpenSettingsSection={navigate}
          projectItems={[]} chatSidebar={{temporaryChats: [], testChats: [], projectChatsByPath: new Map()}} />
        <SettingsWorkspace activeSection={section} onSectionChange={navigate} renderModels={() => null}
          selectedProjectPath="Project A" endpoint="" runtimeConnected={connected} />
      </>;
    }
    createRoot(document.getElementById("root")).render(<Settings />);
  ` },
  bundle: true, write: false, platform: "browser", format: "esm", jsx: "automatic", target: "es2022",
});
const css = await postcss([tailwind(root + "tailwind.config.ts")]).process(
  "@tailwind base; @tailwind components; @tailwind utilities;\n" + await readFile(root + "src/theme.css", "utf8"),
  { from: root + "src/styles.css" },
);

const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage({ locale: "en-US", viewport: { width: 1280, height: 860 } });
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on("pageerror", (error) => { errors.push(error.message); console.error(error); });
  // A document origin lets the desktop modules resolve their assets without starting a server.
  const html = '<!doctype html><main id="root" style="display:grid;height:100vh;grid-template-columns:260px minmax(0,1fr)"></main>';
  await page.route("**/*", (route) => route.request().url() === "https://memory.test/"
    ? route.fulfill({ contentType: "text/html", body: html })
    : route.abort());
  await page.goto("https://memory.test/");
  await page.addStyleTag({ content: css.css });
  await page.addScriptTag({ type: "module", content: fixture.outputFiles[0].text });
  await page.waitForFunction(() => Boolean(window.connect));

  async function request(command) {
    await page.waitForFunction(() => window.pending.length);
    const next = await page.evaluate(() => {
      const { command, request } = window.pending[0];
      return { command, request };
    });
    assert.equal(next.command, command);
    return next.request;
  }
  const reply = (snapshot) => page.evaluate(data => window.pending.shift().resolve(data), snapshot);
  const fail = (status) => page.evaluate(code => window.pending.shift().reject({
    errorType: "backendJsonError", status: code, detail: "Memory request failed",
  }), status);
  const language = (code) => page.evaluate(name => window.language(name), code);
  const english = await language("en-US");
  const labels = english.settings;
  const panel = page.locator('[data-settings-panel="memory"]');
  const navigate = (name) => page.locator("aside").getByRole("button", { name, exact: true }).click();
  const button = (name) => panel.getByRole("button", { name, exact: true });
  const text = (value) => panel.getByText(value, { exact: true });
  const memory = panel.getByRole("switch", { name: labels.memoryEnabled, exact: true });
  const cross = panel.getByRole("switch", { name: labels.crossSessionMemory, exact: true });
  const run = button(labels.memoryReviewRun);

  await panel.waitFor({ state: "attached" });
  assert.ok(await panel.isHidden());
  await navigate(labels.navMemory);
  await panel.locator("[data-memory-preferences]").waitFor();
  assert.ok(await memory.isDisabled() && await cross.isDisabled() && await run.isDisabled());
  assert.equal(await page.evaluate(() => window.pending.length), 0);

  const fetchReview = async () => {
    const query = await request("fetch_agent_memory_review");
    assert.equal(query.projectRoot, "Project A");
  };
  await page.evaluate(() => window.connect(true));
  await fetchReview();
  assert.ok(await memory.isDisabled() && await cross.isDisabled() && await run.isDisabled());
  assert.equal(await text(labels.memoryPreferencesLoading).count(), 0);

  const config = {
    scope: "project", projectRoot: "Project A/", provider: "local", model: "review",
    cadenceMinutes: 60, inputCharCap: 5000, tokenCap: 1024, costCapUsd: 0.2,
    inputCostPerMillionUsd: 1, outputCostPerMillionUsd: 2, retentionDays: 30,
  };
  const snapshot = {
    ...config, revision: 7, mode: "auto_safe", automaticCaptureEnabled: true,
    runStatus: { state: "idle" }, providerDisclosure: { paidRun: true }, candidates: [],
    journal: [{ event: "proposed" }], usage: { totalTokens: 9876, costUsd: 0.15 },
  };
  // Missing preferences default to enabled. A numeric revision must be sent back as a number.
  await reply({ ...snapshot, revision: "7" });
  await memory.and(page.locator(":enabled")).waitFor();
  assert.ok(await memory.isChecked() && await cross.isEnabled() && await cross.isChecked());
  assert.ok(await run.isEnabled());

  const reference = flattenLocale(english);
  for (const code of ["ja-JP", "zh-CN", "zh-TW", "en-US"]) {
    const locale = await language(code);
    const entries = flattenLocale(locale);
    assertLocaleKeysAndPlaceholders(code, entries, reference);
    const s = locale.settings;
    for (const key of ["memoryPreferencesTitle", "memoryPreferencesDesc", "memoryPreferencesLoading",
      "memoryEnabled", "memoryEnabledDesc", "crossSessionMemory", "crossSessionMemoryDesc"]) {
      assert.ok(entries.get("settings." + key)?.trim(), code + " missing " + key);
    }
    await panel.getByRole("heading", { name: s.memoryPreferencesTitle, exact: true }).waitFor();
    for (const label of [s.memoryPreferencesDesc, s.memoryEnabledDesc, s.crossSessionMemoryDesc, s.memoryReviewPaidRun]) {
      await text(label).waitFor();
    }
    assert.equal(await panel.getByRole("switch").count(), 2);
    for (const [name, marker] of [[s.memoryEnabled, "memory"], [s.crossSessionMemory, "cross-session"]]) {
      const control = panel.getByRole("switch", { name, exact: true });
      assert.equal(await control.getAttribute("data-memory-toggle"), marker);
      assert.ok(await control.isChecked() && await control.isEnabled());
    }
    assert.ok(await button(s.memoryReviewRun).isVisible());
    assert.ok(await page.getByRole("textbox", { name: s.memoryAdd, exact: true }).isHidden());
    for (const role of ["combobox", "slider", "spinbutton", "radio"]) {
      assert.equal(await panel.getByRole(role).count(), 0, code + " unexpected advanced setting " + role);
    }
    for (const key of ["memoryAdd", "memoryPreferencesLoading", "memoryReviewModeLabel", "memoryReviewModeShadow",
      "memoryReviewModeSuggest", "memoryReviewModeBackground", "memoryReviewModeAutoSafe", "memoryConsolidationStages",
      "memoryConsolidationStageOrganize", "memoryConsolidationStageDedupe", "memoryConsolidationStagePromote",
      "memoryConsolidationStageRollback", "memoryReviewJournal", "memoryReviewTokenCap", "memoryReviewTokenUsage",
      "memoryReviewCostCap", "memoryReviewActualCost", "memoryReviewCostUnavailable"]) {
      assert.ok(await text(s[key]).isHidden(), code + " unexpectedly shows " + key);
    }
  }

  const off = { memoryEnabled: false, crossSessionEnabled: false, mode: "off", automaticCaptureEnabled: false };
  const local = { ...off, memoryEnabled: true };
  const on = { memoryEnabled: true, crossSessionEnabled: true, mode: "auto_safe", automaticCaptureEnabled: true };
  async function save(control, preferences, revision) {
    await control.click();
    const { body } = await request("update_agent_memory_review");
    assert.deepEqual(body, { ...config, ...preferences, expectedRevision: revision });
    assert.ok(await memory.isDisabled() && await cross.isDisabled());
    await reply({ ...snapshot, ...preferences, revision: revision + 1 });
    await memory.and(page.locator(":enabled")).waitFor();
    assert.equal(await memory.isChecked(), preferences.memoryEnabled);
    assert.equal(await cross.isEnabled(), preferences.memoryEnabled);
    assert.equal(await cross.isChecked(), preferences.crossSessionEnabled);
    assert.equal(await run.isEnabled(), preferences.crossSessionEnabled);
  }
  await save(memory, off, 7);
  await save(memory, local, 8);
  await save(cross, on, 9);
  await fetchReview();
  assert.ok(await memory.isEnabled() && await cross.isEnabled(), "background refresh must keep settings usable");
  assert.equal(await text(labels.memoryPreferencesLoading).count(), 0);
  await reply({ ...snapshot, ...on, revision: 10 });

  // A failed update must refresh on a conflict, without replaying the user's write.
  await cross.press("Space");
  const conflict = await request("update_agent_memory_review");
  assert.deepEqual(conflict.body, { ...config, ...local, expectedRevision: 10 });
  await fail(409);
  await fetchReview();
  await text(labels.memoryReviewStaleRevision).waitFor();
  assert.ok(await memory.isEnabled() && await cross.isEnabled());
  await reply({ ...snapshot, ...off, crossSessionEnabled: true, revision: 16 });
  await text(labels.memoryReviewStaleRevision).waitFor({ state: "hidden" });
  assert.ok(!await memory.isChecked() && !await cross.isChecked() && await cross.isDisabled());
  await save(memory, local, 16);
  await save(cross, on, 17);
  await fetchReview();
  await reply({ ...snapshot, ...on, revision: 18 });

  const start = async () => {
    await run.click();
    assert.deepEqual((await request("run_agent_memory_review")).body, {
      scope: "project", projectRoot: config.projectRoot, expectedRevision: 18,
    });
  };
  await start();
  await fail(503);
  await text(labels.memoryReviewRequestFailed).waitFor();
  assert.ok(await run.isEnabled());
  await start();
  const proposal = {
    proposalId: "cleanup", scope: "project", projectRoot: "Project A", revision: 4, state: "proposed", stale: false,
    groups: [{ keepId: "keep", keepText: "Keep this version", removeIds: ["old"], removeTexts: ["Earlier version"] }],
  };
  const candidate = {
    candidateId: "project-note", scope: "project", kind: "preference",
    proposedText: "Show the preview", state: "proposed", evidenceCount: 2,
  };
  const results = { ...snapshot, ...on, revision: 20, candidates: [candidate], dreamingProposal: proposal };
  await reply(results);
  await text(candidate.proposedText).waitFor();
  assert.ok(await text(labels.memoryReviewRequestFailed).isHidden());
  const cleanup = panel.locator("[data-memory-dreaming-proposal]");
  await cleanup.getByText(proposal.groups[0].keepText).waitFor();
  await cleanup.getByText(proposal.groups[0].removeTexts[0]).waitFor();

  // Switching sections must hide the existing panel, not throw away an unsubmitted edit.
  const inbox = panel.locator("[data-memory-review-inbox]");
  const edit = inbox.getByRole("button", { name: labels.memoryReviewAcceptEdited, exact: true });
  await edit.click();
  const draft = inbox.getByRole("textbox", { name: labels.memoryReviewEditLabel });
  assert.equal(await draft.inputValue(), candidate.proposedText);
  await draft.fill("  Show the side preview  ");
  await navigate(labels.navModels);
  await panel.waitFor({ state: "hidden" });
  assert.equal(await inbox.getByRole("textbox", { includeHidden: true }).count(), 1);
  await navigate(labels.navMemory);
  assert.equal(await draft.inputValue(), "  Show the side preview  ");
  await edit.click();
  async function decision(id, action, body) {
    const sent = await request("mutate_agent_memory_review_candidate");
    assert.deepEqual({ id: sent.id, action: sent.action, body: sent.body }, { id, action, body });
  }
  await decision(candidate.candidateId, "accept", {
    expectedRevision: 20, projectRoot: config.projectRoot, editedText: "Show the side preview",
  });
  await reply({ ...results, revision: 21, candidates: [] });
  await text(labels.memoryReviewEmpty).waitFor();

  // Cleanup has its own revision and project. An unscoped project proposal uses the review root.
  await button(labels.memoryDreamingApprove).click();
  await decision("dreaming:cleanup", "accept", { expectedRevision: 4, projectRoot: proposal.projectRoot });
  await reply({ ...results, revision: 22, candidates: [], dreamingProposal: {
    ...proposal, proposalId: "second", projectRoot: "", revision: 5,
  } });
  await button(labels.memoryDreamingReject).click();
  await decision("dreaming:second", "reject", { expectedRevision: 5, projectRoot: config.projectRoot });
  await reply({ ...snapshot, ...on, revision: 23 });
  await cleanup.waitFor({ state: "detached" });
  await page.evaluate(() => window.connect(false));
  await memory.and(page.locator(":disabled")).waitFor();
  assert.ok(await cross.isDisabled() && await run.isDisabled());
  assert.equal(await page.evaluate(() => window.pending.length), 0);
  assert.deepEqual(errors, []);
  console.log("Memory settings: navigation, locales, switches, revisions, errors, inbox and cleanup passed");
} finally {
  await browser.close();
}
