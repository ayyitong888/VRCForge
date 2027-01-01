import assert from "node:assert/strict";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { en, general, history, openWorkspace, unity } from "./test_sidebar_project_navigation_ui.mjs";

// The companion test_project_type_backend.py exercises real directories, including a rejected Unity root.
const fixture = await createStartupBrowserFixture();
const release = Promise.withResolvers();
try {
  const { page, composer, errors } = await openWorkspace(fixture.openStartup, {
    selectedProjectPath: unity.path,
    respond: async ({ path, method }, route) => {
      if (path === "/api/app/agent/message") await release.promise;
      if (path === "/api/app/agent/runs/queue" && method === "POST") {
        await route.fulfill({ json: { ok: true, accepted: true, mode: "queue", queueId: "queued", sequence: 1 },
          headers: { "Access-Control-Allow-Origin": "*" } });
        return true;
      }
    },
  });
  await page.locator("[data-vrcforge-project-drag-row]").waitFor();
  await page.getByRole("button", { name: en.sidebar.newProject, exact: true }).click();
  await page.getByText(en.project.selectProjectTitle, { exact: true }).waitFor();
  const modes = page.getByRole("radiogroup", { name: en.project.chooseProjectType });
  assert.equal(await modes.getByRole("radio").count(), 2);
  const unityMode = modes.getByRole("radio", { name: en.project.unityProject });
  const generalMode = modes.getByRole("radio", { name: en.project.generalProject });
  await unityMode.check();
  await page.getByPlaceholder(en.project.pathPlaceholder).waitFor();
  await generalMode.check();
  await page.getByPlaceholder(en.project.generalPathPlaceholder).fill(general.path);
  const preferences = page.waitForRequest(request =>
    request.method() === "POST" && request.url().endsWith("/api/app/projects/prefs"));
  await page.getByRole("button", { name: en.common.add, exact: true }).click();
  assert.deepEqual((await preferences).postDataJSON().customProjects, [{ path: general.path, projectType: "general" }]);
  await page.locator("header").first().getByText(general.name, { exact: true }).waitFor();
  assert.ok(await page.locator('[data-vrcforge-project-drag-row="Notes"]').isVisible());

  const send = page.waitForRequest("**/api/app/agent/message");
  const save = page.waitForRequest("**/api/app/chats/single");
  await composer.fill("Check this folder");
  await composer.press("Enter");
  const turn = (await send).postDataJSON();
  const saved = (await save).postDataJSON().chat;
  const workbench = page.locator("[data-vrcforge-project-workbench]");
  await workbench.waitFor();
  assert.equal(await workbench.getAttribute("data-vrcforge-project-path"), general.path);
  await workbench.getByRole("button", { name: general.name, exact: true }).click();
  assert.equal(await workbench.locator('[data-vrcforge-status="unity"]').count(), 0);
  assert.equal(await workbench.getByText(en.workspace.progress, { exact: true }).isVisible(), true);

  const queue = page.waitForRequest(request =>
    request.method() === "POST" && request.url().endsWith("/api/app/agent/runs/queue"));
  await composer.fill("Save this follow-up for later");
  await page.locator("[data-composer-queue]").click();
  const waiting = (await queue).postDataJSON();
  for (const value of [turn, saved, waiting]) {
    assert.equal(value.projectType, "general");
    assert.equal(value.projectPath, general.path);
  }
  assert.equal(waiting.chatId, turn.chatId);
  assert.equal(waiting.sessionId, turn.session_id);
  assert.equal(waiting.projectRoot, general.path);
  assert.equal(saved.id, turn.chatId);
  assert.notEqual(waiting.clientTurnId, turn.clientTurnId);
  release.resolve();
  assert.deepEqual(errors, []);
  await page.close();

  const restored = await openWorkspace(fixture.openStartup, {
    chats: [history("unity", unity), history("quick")], selectedProjectPath: unity.path, customProjects: [general],
    beforeNavigate: p => p.addInitScript(() => localStorage.setItem("vrcforge_developer_options_enabled", "true")),
  });
  const app = restored.page;
  await app.locator('[data-vrcforge-project-drag-row="Notes"]').waitFor();
  await app.locator('[data-vrcforge-chat-id="unity"]').click();
  const rail = app.locator("[data-vrcforge-project-workbench]");
  await rail.getByText(en.workspace.todo, { exact: true }).first().waitFor();
  const details = rail.getByRole("button", { name: en.workspace.environmentDetails, exact: true });
  if (await details.getAttribute("aria-expanded") !== "true") await details.click();
  for (const status of ["project", "core", "unity", "mcp-core", "mcp-bridge", "tools"]) {
    await rail.locator('[data-vrcforge-status="' + status + '"]').waitFor();
  }
  await app.locator('[data-vrcforge-chat-id="quick"]').click();
  await app.getByText("quick original transcript", { exact: true }).first().waitFor();
  await app.locator("[data-vrcforge-environment-status]").waitFor();
  const quickPost = app.waitForRequest("**/api/app/agent/message");
  await restored.composer.fill("Unbound question");
  await restored.composer.press("Enter");
  const quick = (await quickPost).postDataJSON();
  assert.equal(quick.projectType, "general");
  assert.equal(quick.projectPath, undefined, "a quick chat must not inherit the active Unity project");
  assert.deepEqual(restored.errors, []);
  console.log("PASS: picker, durable project identity, queue, workbench and temporary chats.");
} finally {
  release.resolve();
  await fixture.close();
}
