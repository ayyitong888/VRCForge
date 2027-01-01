import assert from "node:assert/strict";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { en, history, openWorkspace, unity } from "./test_sidebar_project_navigation_ui.mjs";

const owner = history("owner", unity);
const other = history("other", unity);
const task = {
  id: "review", parentChatId: owner.id, parentSessionId: owner.sessionId, role: "llm_readonly",
  task: "Inspect the materials", displayName: "Material review", revision: 3, status: "completed",
  result: { summaryText: "Inspection complete" },
};
const fixture = await createStartupBrowserFixture();
try {
  const { page, composer, requests, errors } = await openWorkspace(fixture.openStartup, {
    chats: [owner, other], selectedProjectPath: unity.path,
    respond: async ({ path }, route) => {
      if (path === "/api/app/sub-agents") {
        await route.fulfill({ json: { ok: true, tasks: [task], count: 1, roles: [] } });
        return true;
      }
      if (path === "/api/app/sub-agents/review") {
        await route.fulfill({ json: { ok: true, task } });
        return true;
      }
    },
  });
  await page.locator('[data-vrcforge-chat-id="owner"]').click();
  const summary = page.locator("[data-vrcforge-open-subagent-surface]");
  await summary.waitFor();
  assert.equal(await summary.count(), 1);
  assert.ok((await summary.getAttribute("aria-label")).includes(en.subagent.statusDone));
  assert.equal(await page.locator("[data-vrcforge-open-subagent-thread]").count(), 0);
  assert.ok(requests.some(({ path, query }) => path === "/api/app/sub-agents" &&
    query.get("parentChatId") === owner.id && query.get("includeEvents") === "true"));
  await composer.fill("Keep this parent draft");
  const rightOfComposer = async locator => {
    const [draft, child] = await Promise.all([composer.boundingBox(), locator.boundingBox()]);
    assert.ok(child.x >= draft.x + draft.width, "the child surface is in the right rail");
    assert.equal(await page.locator("[data-chat-history-scroll]").first().locator("[data-vrcforge-open-subagent-surface]").count(), 0);
  };
  await rightOfComposer(summary);
  await summary.click();
  const sidebar = page.getByRole("complementary", { name: en.workspace.subAgents, exact: true });
  await sidebar.locator("[data-vrcforge-subagent-sidebar-list]").waitFor();
  await rightOfComposer(sidebar);
  await sidebar.locator("[data-vrcforge-open-subagent-thread]").click();
  await sidebar.locator("[data-vrcforge-subagent-workspace-surface]").waitFor();
  await rightOfComposer(sidebar);
  assert.equal(await composer.inputValue(), "Keep this parent draft");
  await sidebar.locator("[data-vrcforge-close-subagent-sidebar]").click();
  await summary.waitFor();
  await page.locator('[data-vrcforge-chat-id="other"]').click();
  await page.getByText(other.items[0].text, { exact: true }).waitFor();
  assert.equal(await summary.count(), 0, "a different parent cannot inherit another chat's summary");
  assert.equal(requests.filter(({ path, method }) => path.startsWith("/api/app/sub-agents/") && method !== "GET").length, 0);
  assert.deepEqual(errors, []);
} finally {
  await fixture.close();
}
