import assert from "node:assert/strict";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { en, history, openWorkspace, unity } from "./test_sidebar_project_navigation_ui.mjs";

const owner = history("owner", unity);
const other = history("other", unity);
const approval = {
  id: "operation-id", status: "pending", targetTool: "vrcforge_write_animation_curve",
  riskLevel: "raw-internal-risk", projectRoot: unity.path, allowFutureEligible: true,
  taskContext: { sessionId: owner.sessionId, clientTurnId: "turn", objective: "Review change" },
};
owner.items.push({
  id: "waiting", type: "agent", createdAt: owner.createdAt,
  response: { ok: true, sessionId: owner.sessionId, clientTurnId: "turn", turnId: "run",
    status: "blocked", approvalId: approval.id, plan: { nextStep: "needs_user_action", completionGate: { reason: "approval_pending" } } },
});
const approvals = [approval, { ...approval, id: "settled", status: "approved" },
  { ...approval, id: "another-project", projectRoot: "E:/other" }];
const worker = { id: "worker", displayName: "Reviewer", task: "Review", role: "llm_readonly", status: "running",
  parentChatId: owner.id, parentSessionId: owner.sessionId, revision: 2, createdAt: owner.createdAt };
let external = [];
const decisions = [];
const fixture = await createStartupBrowserFixture();
try {
  const { page, requests, errors, composer } = await openWorkspace(fixture.openStartup, {
    chats: [other, owner], selectedProjectPath: unity.path, approvals,
    beforeNavigate: page => page.clock.install(),
    async respond({ path, method, body }, route, bootstrap) {
      // Return accepted conversation items on subsequent history reads.
      if (path === "/api/app/chats/single" && body.chatId === owner.id) {
        for (const item of Object.values(body.chatPatch?.newItems ?? {})) {
          if (!owner.items.some(existing => existing.id === item.id)) owner.items.push(item);
        }
      }
      bootstrap.externalMcpConfirmations = external;
      const reply = async json => {
        await route.fulfill({ json, headers: { "Access-Control-Allow-Origin": "*" } });
        return true;
      };
      if (path === "/api/app/runtime/snapshot") return reply({ ok: true, approvals: { approvals } });
      if (path === "/api/app/sub-agents") return reply({ ok: true, tasks: [worker], count: 1, roles: [] });
      if (path.startsWith("/api/app/agent/approvals/") && method === "POST") {
        decisions.push([path, body]);
        if (path.endsWith("/revision")) {
          approvals[0] = { ...approval, status: "rejected" };
          return reply({ ok: true, approval: approvals[0] });
        }
        external = [];
        return reply({ ok: true, continuation: { ok: true, sessionId: owner.sessionId, turnId: "external-turn",
          plan: { nextStep: "done", reply: "External reply must not enter this chat" } } });
      }
    },
  });
  const strip = page.locator("[data-runtime-approval-panel]");
  const scoped = page.locator("[data-scoped-pending-approval]");
  const status = page.locator('[data-runtime-pending-kind="approval"]');
  await page.locator("[data-empty-chat-content]").waitFor();
  await page.locator('[data-vrcforge-chat-id="other"]').click();
  await page.getByText("other original transcript", { exact: true }).first().waitFor();
  await status.getByText(/owner history/).waitFor();
  assert.ok(await page.locator("[data-chat-history-scroll]").isVisible());
  assert.equal(await page.locator("[data-approval-id]").count(), 0);
  await status.click();
  await page.getByText("owner original transcript", { exact: true }).first().waitFor();
  for (const surface of [strip, scoped]) {
    const card = surface.locator("[data-approval-id]");
    await card.waitFor();
    assert.equal(await card.getAttribute("data-approval-id"), approval.id);
    const summary = await card.innerText();
    assert.ok(summary.includes(unity.name) && summary.includes(en.approval.presentation.rollback));
    assert.ok(!summary.includes(approval.riskLevel));
    await card.locator("summary").click();
    await card.getByText(/raw-internal-risk/).waitFor();
    await card.locator("summary").click();
  }
  await scoped.getByRole("button", { name: "Modify", exact: true }).click();
  const editor = scoped.locator("[data-approval-revision-editor]");
  await editor.getByRole("textbox").fill("keep this approval draft");
  await page.clock.fastForward(30_100);
  const sidebarToggle = page.locator("aside [data-approval-reopen]");
  await sidebarToggle.waitFor();
  assert.equal(await editor.getByRole("textbox").inputValue(), "keep this approval draft");
  await editor.getByRole("button", { name: "Cancel", exact: true }).click();
  await page.clock.fastForward(30_100);
  await scoped.waitFor({ state: "hidden" });
  await sidebarToggle.click();
  await strip.getByRole("button", { name: "Allow once", exact: true }).waitFor();
  await status.click();
  await scoped.getByRole("button", { name: "Allow once", exact: true }).waitFor();
  assert.deepEqual(decisions, [], "navigation must not accept a pending request");

  const externalLabel = strip.getByText(en.workspace.externalAgent, { exact: true });
  async function refreshWith(id) {
    external = [{ id, status: "pending", projectRoot: "D:/ExternalProject", approvalChannel: "external_mcp_confirmation" }];
    const reply = page.waitForResponse(response => new URL(response.url()).pathname === "/api/app/bootstrap");
    await page.clock.fastForward(5500);
    await (await reply).finished();
    await page.clock.runFor(50);
  }
  await page.getByRole("button", { name: "Hide runtime sidebar", exact: true }).click();
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  const back = page.getByRole("button", { name: "Back to App" });
  await back.waitFor();
  await refreshWith("mcpop_visibility");
  assert.equal(await strip.count(), 0, "settings never hosts a project or external decision");
  await back.press("Enter");
  await externalLabel.waitFor();
  await page.clock.fastForward(30_100);
  assert.ok(await externalLabel.isVisible(), "external requests must stay open");
  await strip.getByRole("button", { name: "Close", exact: true }).click();
  await strip.waitFor({ state: "hidden" });
  await refreshWith("mcpop_visibility");
  assert.equal(await strip.count(), 0, "a dismissed request stays closed after polling");
  await page.locator("[data-vrcforge-open-subagent-surface]").click();
  const subagents = page.locator("[data-vrcforge-subagent-sidebar-list]");
  await subagents.waitFor();
  for (const decision of ["approve", "reject"]) {
    const id = "mcpop_" + decision;
    await refreshWith(id);
    const card = strip.locator('[data-approval-id="' + id + '"]');
    await card.getByText(en.workspace.externalAgent, { exact: true }).waitFor();
    assert.equal(await subagents.count(), 0);
    assert.equal(await card.getByRole("button", { name: "Modify" }).count(), 0);
    await card.getByRole("button", { name: decision === "approve" ? "Allow once" : "Reject", exact: true }).click();
    await card.waitFor({ state: "detached" });
  }
  assert.deepEqual(decisions, ["approve", "reject"].map(decision => [
    "/api/app/agent/approvals/mcpop_" + decision + "/" + decision,
    { expectedProjectRoot: "D:/ExternalProject", globalOnly: false },
  ]));
  assert.equal(await page.getByText("External reply must not enter this chat").count(), 0);
  assert.equal(requests.some(({ path, body }) => path === "/api/app/chats/single" &&
    JSON.stringify(body).includes("external-turn")), false);
  await status.click();
  await scoped.getByRole("button", { name: "Modify", exact: true }).waitFor();
  await composer.fill("Keep this unsent message");
  assert.ok(await page.locator("[data-composer-send]").isDisabled());
  await scoped.getByRole("button", { name: "Modify", exact: true }).click();
  await editor.getByRole("textbox").fill("Change the requested curve");
  const stored = page.waitForResponse(response => new URL(response.url()).pathname === "/api/app/chats/single"
    && owner.items.some(item => item.type === "approval_revision"));
  await editor.getByRole("button", { name: "Request changes" }).click();
  await stored;
  // Returning from Settings restores the reading position before the new receipt.
  await page.getByRole("button", { name: "Jump to latest" }).click();
  await page.locator("[data-approval-revision]").getByText(/Change the requested curve/).waitFor();
  assert.equal(owner.items.filter(item => item.type === "approval_revision" && item.approvalId === approval.id).length, 1);
  assert.equal(await composer.inputValue(), "Keep this unsent message");
  assert.equal(decisions.length, 3);
  assert.equal(decisions[2][0], "/api/app/agent/approvals/" + approval.id + "/revision");
  assert.equal(decisions[2][1].expectedProjectRoot, unity.path);
  assert.equal(await page.locator("[data-approval-id]").count(), 0);
  assert.deepEqual(errors, []);
} finally {
  await fixture.close();
}
