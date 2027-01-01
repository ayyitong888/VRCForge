import assert from "node:assert/strict";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { en, openWorkspace } from "./test_sidebar_project_navigation_ui.mjs";

const fixture = await createStartupBrowserFixture();
try {
  const { page, errors } = await openWorkspace(fixture.openStartup, {
    approvals: [{ id: "pending-review", status: "pending", tool: "fixture_tool" }],
    beforeNavigate: page => page.addInitScript(() => localStorage.setItem("vrcforge_developer_options_enabled", "true")),
  });
  const header = page.locator("header").first();
  const composer = page.locator("[data-chat-composer-dock]");
  const rail = page.locator("[data-vrcforge-environment-status]");
  await composer.getByRole("button", { name: en.executionMode.approval, exact: true }).waitFor();
  await rail.getByText(en.workspace.pendingConfirmation, { exact: true }).waitFor();
  await rail.locator('[data-vrcforge-status="core"]').getByText(en.workspace.online, { exact: true }).waitFor();
  assert.equal(await header.isVisible(), true);
  for (const label of [en.executionMode.approval, en.workspace.pendingConfirmation, en.workspace.online]) {
    assert.equal(await header.getByText(label, { exact: true }).count(), 0);
    assert.equal(await page.getByText(label, { exact: true }).count(), 1, label + " belongs to a single surface");
  }
  assert.deepEqual(errors, []);
  console.log("PASS: permissions stay in the composer and connection/approval status in the right rail.");
} finally {
  await fixture.close();
}
