import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { en, history, openWorkspace, unity } from "./test_sidebar_project_navigation_ui.mjs";

const { workspace: labels } = en;
const zh = JSON.parse(await readFile("src/locales/zh-CN.json", "utf8")).workspace;
assert.equal(zh.userAttachmentSources, "用户附件来源");
assert.equal(labels.userAttachmentSources, "User attachment sources");
assert.equal(labels.todo, "Todo");
assert.ok(zh.todo && zh.noUserAttachmentSources && labels.noUserAttachmentSources);

// Registration and CRUD are exercised through the native catalog and handlers in test_progress_tool_contract.py.
const statuses = ["pending", "in_progress", "blocked", "failed", "completed", "cancelled"];
const markers = [labels.progressPending, labels.progressInProgress, labels.progressBlocked, en.skillStatus.failed,
  labels.progressCompleted, labels.progressCancelled];
const items = statuses.map((status, i) => ({
  progressId: "item-" + i, title: "Step " + i, status, summary: "Internal detail " + i,
}));
const owner = history("project", unity), quick = history("quick");
const fixture = await createStartupBrowserFixture();
try {
  const { page, errors } = await openWorkspace(fixture.openStartup, {
    chats: [owner, quick], selectedProjectPath: unity.path,
    respond: async ({ path }, route) => {
      if (path !== "/api/app/runtime/snapshot") return;
      await route.fulfill({ json: { ok: true, progress: { items } } });
      return true;
    },
  });
  const todo = page.getByRole("region", { name: labels.todo, exact: true });
  for (const chat of [owner, quick]) {
    await page.locator('[data-vrcforge-chat-id="' + chat.id + '"]').click();
    await page.getByText(chat.items[0].text, { exact: true }).first().waitFor();
    const rail = page.locator(chat.projectPath ? "[data-vrcforge-project-workbench]" : "[data-vrcforge-environment-status]");
    await rail.getByText(items[0].title, { exact: true }).waitFor();
    assert.equal(await todo.count(), 1);
    assert.equal(await todo.locator("[data-runtime-section-count]").innerText(), "1/6");
    assert.equal(await rail.getByText(en.sidebar.doctor, { exact: true }).count(), 0);
    assert.equal(await rail.locator("[data-vrcforge-runtime-activity-panel]").count(), 0);
    const rows = todo.locator("ol").getByRole("listitem");
    assert.equal(await rows.count(), items.length);
    assert.equal(await todo.getByText(/Internal detail/).count(), 0);
    assert.equal(await todo.locator('[aria-current="step"]').count(), 1);
    for (const [i, item] of items.entries()) {
      const row = rows.nth(i);
      assert.ok(await row.getByText(item.title, { exact: true }).isVisible());
      assert.equal(await row.getAttribute("data-vrcforge-agent-todo-status"), item.status);
      assert.equal(await row.getAttribute("aria-current"), i === 1 ? "step" : null);
      const icon = row.getByRole("img", { name: markers[i], exact: true });
      assert.ok(await icon.isVisible());
      if (i < 2) assert.equal(await icon.innerText(), String(i + 1));
      else assert.equal(await icon.locator("svg").count(), 1);
    }
    const toggle = todo.getByRole("button", { name: labels.todo, exact: true });
    assert.equal(await toggle.evaluate(el => document.getElementById(el.getAttribute("aria-controls"))?.contains(el.closest("section").querySelector("ol"))), true);
    await toggle.click();
    assert.equal(await toggle.getAttribute("aria-expanded"), "false");
    assert.equal(await rows.first().isVisible(), false);
    await toggle.click();
    await rows.first().waitFor();
  }
  await page.getByRole("button", { name: en.sidebar.doctor, exact: true }).first().click();
  await page.locator("[data-vrcforge-environment-status]").waitFor({ state: "hidden" });
  assert.deepEqual(errors, []);
} finally {
  await fixture.close();
}
