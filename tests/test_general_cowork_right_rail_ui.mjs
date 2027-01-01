import assert from "node:assert/strict";
import { build } from "esbuild";
import { readFile } from "node:fs/promises";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { en, general, history, openWorkspace } from "./test_sidebar_project_navigation_ui.mjs";

for (const locale of ["en-US", "zh-CN", "zh-TW", "ja-JP"]) {
  const { workspace } = JSON.parse(await readFile("src/locales/" + locale + ".json", "utf8"));
  for (const key of ["title", "project", "noProjectSelected", "local", "branch", "outputs", "noWorkspaceSummary", "sources",
    "desktopActionProviderUnknown", "backgroundAction", "noBackgroundActions", "progress", "changes"]) {
    assert.ok(workspace[key]?.trim(), locale + " workspace." + key);
  }
}

const owner = history("notes", general);
const image = { id: "photo", name: "sample.png", type: "image/png", size: 68, payloadKind: "data_url",
  dataUrl: "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=" };
const module = await build({ entryPoints: ["src/lib/attachment-payloads.ts"], bundle: true, write: false, platform: "node", format: "esm" });
const { collectCompactedAttachmentReferences, persistAttachmentReference } =
  await import("data:text/javascript;base64," + Buffer.from(module.outputFiles[0].text).toString("base64"));
const vault = {};
const other = history("unrelated", general);
const prior = { ...owner.items[0], id: "prior", text: "Earlier user message",
  attachments: [{ id: "history", name: "prior.txt", type: "text/plain", size: 7, text: "earlier" }] };
owner.items = [
  ...Array.from({length: 11}, (_, i) => ({ ...owner.items[0], id: "entry-" + i, text: ("Notes " + i + " ").repeat(50) })),
  { ...owner.items[0], attachments: [persistAttachmentReference(image, vault),
    { id: "brief", name: "brief.txt", type: "text/plain", size: 5, text: "draft" }] },
];
owner.attachmentPayloads = vault;
owner.compactedAttachmentRefs = collectCompactedAttachmentReferences([
  { type: "user", attachments: [{ ...image, id: "older", name: "previous.png" }] },
], vault);
const tasks = ["failed", "paused", "running", "running"].map((status, i) => ({
  id: "task-" + i, parentChatId: owner.id, parentSessionId: owner.sessionId, role: "llm_readonly",
  status, task: "Read notes " + i, displayName: "Reviewer " + i, revision: 1,
}));
const files = [
  ...Array.from({ length: 7 }, (_, i) => ({ path: "change-" + i, status: "M" })),
  ...Array.from({ length: 8 }, (_, i) => ({ path: "output-" + i, status: i % 2 ? "??" : "A" })),
];
const snapshot = {
  ok: true,
  workspaceDiff: { ok: true, status: "changed", requestedRoot: general.path, branch: "feature", fileCount: files.length, files },
  activeDesktopActions: { actions: [
    { actionId: "active", status: "running", appConsent: "Editor", action: "Format draft", promptSummary: "PRIVATE-PROMPT", credential: "PRIVATE-KEY" },
    { actionId: "done", status: "completed", provider: "Finished worker", action: "Already finished" },
  ] },
  progress: { items: [{ progressId: "task", title: "Check draft", status: "in_progress" }] },
};
const fixture = await createStartupBrowserFixture();
try {
  const { page, errors } = await openWorkspace(fixture.openStartup, {
    chats: [owner, other], customProjects: [general], selectedProjectPath: general.path,
    respond: async ({ path, query }, route) => {
      if (path === "/api/app/chats" && query.get("chatId") === owner.id) {
        const older = query.has("before");
        const items = query.has("owner") ? [] : older ? [prior] : owner.items;
        await route.fulfill({ json: {
          ok: true, chats: [{ ...owner, items }], itemOrder: [prior.id, ...owner.items.map(item => item.id)],
          nextBefore: older ? null : "older-page", nextAfter: older ? "newer-page" : null,
        } });
        return true;
      }
      if (path === "/api/app/runtime/snapshot") await route.fulfill({ json: snapshot });
      else if (path === "/api/app/sub-agents") await route.fulfill({ json: { ok: true, tasks, roles: [], count: tasks.length } });
      else return;
      return true;
    },
  });
  await page.locator('[data-vrcforge-chat-id="notes"]').click();
  const rail = page.locator("[data-vrcforge-project-workbench]");
  const section = name => rail.getByRole("region", { name, exact: true });
  const labels = en.workspace;
  const progress = section(labels.progress), agents = section(labels.subAgents), desktop = section(labels.desktopActions);
  const workspace = section(general.name), sources = section(labels.sources);
  await progress.getByText("Check draft").waitFor();
  const summary = agents.locator("[data-vrcforge-open-subagent-surface]");
  await summary.waitFor();
  const names = await rail.getByRole("heading").allTextContents();
  const order = [labels.progress, labels.subAgents, labels.desktopActions, general.name, labels.sources];
  assert.deepEqual(names.map(name => order.find(label => name.startsWith(label))).filter(Boolean), order);
  for (const label of [labels.memory, labels.skills, labels.context, labels.todo, en.sidebar.doctor].filter(Boolean)) {
    assert.equal(await section(label).count(), 0);
  }
  assert.equal(await agents.locator("[data-runtime-section-count]").innerText(), "4");
  for (const [key, count] of [["statusFailedCount", 1], ["statusPausedCount", 1], ["statusRunning", 2]]) {
    assert.ok((await summary.getAttribute("aria-label")).includes(en.subagent[key].replace("{{count}}", count)));
  }
  assert.equal(await desktop.locator("[data-runtime-section-count]").innerText(), "1");
  assert.ok(await desktop.getByText("Editor", { exact: true }).isVisible());
  assert.ok(await desktop.getByText("Format draft", { exact: true }).isVisible());
  assert.doesNotMatch(await rail.innerHTML(), /PRIVATE-PROMPT|PRIVATE-KEY|Already finished/);
  await workspace.getByRole("button", { name: general.name, exact: true }).click();
  for (const [label, value] of [[labels.local, general.path], [labels.branch, "feature"]]) {
    const row = workspace.locator('[data-app-tooltip="' + label + ': ' + value + '"]');
    assert.ok(await row.getByText(value, { exact: true }).isVisible());
    assert.equal(await row.getByText(label, { exact: true }).getAttribute("data-app-tooltip"), label);
    assert.equal(await row.getByText(value, { exact: true }).getAttribute("data-app-tooltip"), value);
  }
  const changes = workspace.getByText(/^change-/), outputs = workspace.getByText(/^output-/);
  assert.equal(await changes.count(), 6);
  assert.equal(await outputs.count(), 6);
  const more = count => workspace.getByRole("button", { name: labels.viewAll.replace("{{count}}", count), exact: true });
  await more(1).click();
  assert.equal(await changes.count(), 7);
  assert.equal(await outputs.count(), 6);
  await more(2).click();
  assert.equal(await outputs.count(), 8);
  await workspace.getByRole("button", { name: labels.showLess }).first().click();
  assert.equal(await changes.count(), 6);
  assert.equal(await outputs.count(), 8);

  const source = id => sources.locator('[data-vrcforge-user-attachment-source="' + id + '"]');
  assert.equal(await source("older").getByText("previous.png").count(), 1);
  assert.equal(await source("older").getByRole("button").count(), 0, "a compacted reference has no owning message or preview");
  assert.equal(await source("brief").getByRole("button").count(), 1);
  await source("brief").getByRole("button", { name: labels.locateAttachment }).click();
  await source("photo").getByRole("button", { name: labels.openAttachment }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("img", { name: image.name }).waitFor();
  await page.keyboard.press("Escape");
  await dialog.waitFor({ state: "hidden" });
  assert.ok(await sources.evaluate(el => {
    for (let node = el.parentElement; node; node = node.parentElement) {
      if (node.scrollTop > 0 && node.scrollHeight > node.clientHeight) return true;
    }
    return false;
  }), "the overflowing rail scrolls independently to the attachment actions");
  const historyView = page.locator("[data-chat-history-scroll]");
  await historyView.hover();
  await page.mouse.wheel(0, -10000);
  await historyView.getByText(prior.text).first().waitFor();
  await source("history").getByText("prior.txt").waitFor();
  assert.equal(await source("photo").count(), 1);
  await page.locator('[data-vrcforge-chat-id="unrelated"]').click();
  await historyView.getByText(other.items[0].text).first().waitFor();
  assert.equal(await sources.count(), 0, "a new chat cannot inherit attachments from either page");
  assert.deepEqual(errors, []);
} finally {
  await fixture.close();
}
