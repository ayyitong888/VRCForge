import assert from "node:assert/strict";
import { withHeader } from "./test_workspace_header_conflict_dom.mjs";
import { en } from "./test_sidebar_project_navigation_ui.mjs";

await withHeader(async (page, render) => {
  const startupIssue = "backend startup failed";
  const startup = { startupIssue, hasStartupIssue: true, showDoctorStartupPrompt: true };
  const error = "2 chats changed in another window";
  const alerts = page.getByRole("alert");
  const conflict = alerts.and(page.locator("[data-workspace-error]"));

  await render({ ...startup, error });
  assert.equal(await alerts.count(), 2);
  assert.ok(await conflict.getByText(error, { exact: true }).isVisible());
  assert.ok(await alerts.getByText(en.header.startupIssueDetected, { exact: true }).isVisible());
  assert.equal(await page.getByText(startupIssue).count(), 0, "startup details require Developer Options");
  await render({ ...startup, error, developerOptionsEnabled: true });
  assert.ok(await alerts.getByText(startupIssue, { exact: true }).isVisible());
  assert.ok(await conflict.getByText(error, { exact: true }).isVisible());

  for (const showDoctorStartupPrompt of [true, false]) {
    await render({ ...startup, showDoctorStartupPrompt, developerOptionsEnabled: true, error: "  " + startupIssue + "\n" });
    assert.equal(await alerts.count(), 1);
    assert.equal(await conflict.count(), 0);
    assert.equal(await alerts.getByText(startupIssue, { exact: true }).count(), 1);
    assert.equal(await alerts.getByRole("button", { name: en.common.dismiss }).count(), 0);
  }
  await alerts.getByRole("button", { name: en.doctor.retry }).click();
  assert.deepEqual(await page.evaluate(() => window.actions), ["startup"]);
  console.log("PASS: concurrent startup/storage errors remain accessible and duplicate notices collapse.");
});
