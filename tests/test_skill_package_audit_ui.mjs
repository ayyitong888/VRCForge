import assert from "node:assert/strict";
import { selectAppOption } from "./fixtures/app-select.mjs";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { en, history, openWorkspace, unity } from "./test_sidebar_project_navigation_ui.mjs";

const chat = history("capture", unity);
const tool = "vrcforge_build_test_readiness";
const steps = [{ kind: "validation", tool, status: "completed" }];
const run = {
  id: "run", status: "completed", skillTool: tool, skillStatus: "executed", steps,
  turnId: "turn-1", clientTurnId: "client-1", sessionId: chat.sessionId, projectRoot: unity.path,
};
const runs = [run, { ...run, id: "other", sessionId: "other-session", clientTurnId: "client-2", turnId: "turn-2" }];
chat.items = runs.flatMap(({ turnId, clientTurnId }) => [
  { id: "user-" + turnId, type: "user", text: "Inspect project", createdAt: chat.createdAt },
  { id: turnId, type: "agent", createdAt: chat.createdAt, response: {
    ok: true, sessionId: chat.sessionId, turnId, clientTurnId, status: "completed",
    plan: { nextStep: "done", reply: "Inspected " + turnId },
  } },
]);
const audit = Array.from({ length: 12 }, (_, index) => ({
  event: index % 2 ? "installed" : "disabled",
  skill_id: "entry-" + index, package_version: "1.0." + index,
  signer_fingerprint: "signer-" + index, risk_level: "high", enabled: Boolean(index % 2),
}));
const startup = await createStartupBrowserFixture();
try {
  const { page, requests, errors } = await openWorkspace(startup.openStartup, {
    chats: [chat], selectedProjectPath: unity.path,
    respond: async ({ path, body }, route) => {
      const reply = async json => { await route.fulfill({ json }); return true; };
      if (path === "/api/app/runtime/snapshot") return reply({ ok: true, runs: { runs } });
      if (path === "/api/app/skill-packages") return reply({ ok: true, installed: [], audit });
      if (path === "/api/app/skills/check") return reply({ ok: true, checks: [] });
      if (path === "/api/app/path-to-skill/preview" || path === "/api/app/path-to-skill/write") {
        return reply({ ok: true, manifest: { id: body.packageId }, files: ["SKILL.md"] });
      }
    },
  });

  // Only the matched response should offer capture in the chat.
  const row = page.locator('[data-vrcforge-chat-id="capture"]');
  await row.click();
  const message = page.locator('[data-vrcforge-agent-client-turn="client-1"]');
  const other = page.locator('[data-vrcforge-agent-client-turn="client-2"]');
  await other.waitFor();
  const capture = message.locator("button[data-vrcforge-save-operation-as-skill]");
  await capture.waitFor();
  assert.equal(await row.getAttribute("data-vrcforge-chat-active"), "true");
  assert.equal(await capture.getAttribute("data-vrcforge-save-operation-tool"), tool);
  assert.equal(await other.locator("[data-vrcforge-save-operation-as-skill]").count(), 0, "wrong session");
  assert.equal(await page.locator("[data-vrcforge-runtime-activity-panel]").count(), 0);
  assert.equal(await page.locator("[data-vrcforge-environment-status], [data-vrcforge-project-environment]")
    .locator("[data-vrcforge-save-operation-as-skill]").count(), 0);
  await capture.click();

  const manager = page.locator("[data-vrcforge-installed-skills]");
  const panel = manager.locator("[data-vrcforge-path-to-skill-panel=true]");
  const labels = en.package.pathToSkill;
  await manager.getByText(en.package.pathToSkillAdvanced, { exact: true }).click();
  await panel.locator("[data-vrcforge-path-to-skill-prefilled]").waitFor();
  const summary = JSON.parse(await panel.locator("[data-vrcforge-path-to-skill-operation-summary]").inputValue());
  assert.deepEqual(summary.steps, steps);
  assert.equal(summary.projectPath, "{{projectPath}}");
  assert.equal(JSON.stringify(summary).includes(unity.path), false);
  const identity = panel.locator("[data-vrcforge-path-to-skill-package-id]");
  const preview = panel.locator("[data-vrcforge-path-to-skill-preview]");
  const confirm = panel.locator("[data-vrcforge-path-to-skill-confirmation]");
  const write = panel.getByRole("button", { name: labels.writeSource, exact: true });
  const output = panel.getByLabel(labels.sourceOutput, { exact: true });
  await identity.fill("example.first");
  await preview.click();
  await output.fill("first");
  await confirm.click();
  assert.ok(await write.isEnabled());
  await identity.fill("example.second");
  assert.equal(await confirm.count(), 0);
  assert.equal(await write.count(), 0);
  await preview.click();
  await confirm.waitFor();
  assert.equal(await confirm.getAttribute("aria-checked"), "false");
  assert.ok(await write.isDisabled());
  await confirm.click();
  await output.fill("second");
  assert.ok(await write.isDisabled());
  assert.equal(await confirm.getAttribute("aria-checked"), "false");
  assert.equal(requests.some(({ path }) => path.endsWith("/path-to-skill/write")), false);
  await confirm.click();
  await write.click();
  await panel.getByText(labels.sourceWritten, { exact: true }).waitFor();
  const writes = requests.filter(({ path }) => path.endsWith("/path-to-skill/write")).map(item => item.body);
  assert.deepEqual(writes, [{ summary, packageId: "example.second", outputPath: "second", writeSource: true, useTempOutput: false }]);

  await manager.getByText(en.package.governance, { exact: true }).click();
  const list = manager.locator("[data-vrcforge-skill-audit=true]");
  const rows = list.locator("[data-vrcforge-skill-audit-row]");
  const next = list.locator("[data-vrcforge-skill-audit-next]");
  const status = list.locator("[data-vrcforge-skill-audit-status]");
  await rows.first().waitFor();
  assert.equal(await rows.count(), 10);
  assert.equal(await rows.first().getAttribute("data-vrcforge-skill-audit-version"), "1.0.11");
  assert.equal(await rows.first().getAttribute("data-vrcforge-skill-audit-event"), "installed");
  const signer = rows.first().locator('[data-vrcforge-skill-audit-field="signerFingerprint"] [data-vrcforge-skill-audit-field-value]');
  assert.equal(await signer.innerText(), "signer-11");
  await next.click();
  assert.equal(await rows.count(), 2);
  assert.ok(await next.isDisabled());
  assert.match(await status.textContent(), /12 records.*Page 2 of 2/);
  await selectAppOption(list.locator("[data-vrcforge-skill-audit-event-filter]"), "disabled");
  assert.equal(await rows.count(), 6);
  assert.match(await status.textContent(), /6 records.*Page 1 of 1/);
  const search = list.locator("[data-vrcforge-skill-audit-search]");
  await search.fill("SIGNER-11");
  assert.equal(await rows.count(), 0, "query and event filter must both match");
  await list.getByText(en.package.auditView.empty).waitFor();
  await search.fill("SIGNER-10");
  assert.equal(await rows.count(), 1);
  assert.equal(await rows.first().getAttribute("data-vrcforge-skill-audit-version"), "1.0.10");
  assert.equal(await rows.first().locator('[data-vrcforge-skill-audit-field="enabled"] [data-vrcforge-skill-audit-field-value]').innerText(), "false");
  assert.deepEqual(errors, []);
} finally {
  await startup.close();
}
