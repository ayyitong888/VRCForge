import assert from "node:assert/strict";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { en, history, openWorkspace } from "./test_sidebar_project_navigation_ui.mjs";

const chat = history("dialogue");
const date = seq => new Date(Date.parse(chat.createdAt) + seq * 1000).toISOString();
const event = (sequence, kind, payload) => ({ id: "ev-" + sequence, sequence, timestamp: date(sequence), kind, payload });
const first = "Checking **inventory**";
const final = "Found _two_ entries";
const tool = "vrcforge_find_files";
const full = Array.from({ length: 42 }, (_, index) => "row " + index + ": retained detail").join("\n");
const calls = [
  event(1, "assistant", { authorRole: "model", messageId: "progress", phase: "commentary", summary: first, status: "done" }),
  event(2, "tool_call", { actionId: "a", tool, status: "started" }),
  event(3, "tool_result", { actionId: "a", tool, status: "ok", summary: "bounded result" }),
  event(4, "tool_call", { actionId: "b", tool, status: "started" }),
  event(5, "tool_result", { actionId: "b", tool, status: "ok", summary: "another summary" }),
  event(6, "assistant", { authorRole: "model", messageId: "answer", phase: "final_answer", summary: final, status: "done" }),
];
chat.items[0].clientTurnId = "turn";
chat.items.push({ type: "agent", id: "reply", createdAt: date(1), response: {
  ok: true, sessionId: chat.sessionId, clientTurnId: "turn", turnId: "reply", status: "completed",
  plan: { reply: final, nextStep: "done", planner: "deterministic-local" }, timeline: calls,
  steps: [{ actionId: "b", result: "Second full payload" }, { actionId: "a", result: full }],
} });
const fixture = await createStartupBrowserFixture();
try {
  const { page, requests, errors } = await openWorkspace(fixture.openStartup, {
    chats: [chat],
    async respond({ path, query, body }, route) {
      if (path === "/api/app/agent/message") {
        const reply = "Saved replacement response";
        await route.fulfill({ headers: { "Access-Control-Allow-Origin": "*" }, json: {
          ok: true, status: "completed", sessionId: body.session_id, clientTurnId: body.clientTurnId,
          turnId: "replacement-reply", plan: { nextStep: "done", reply },
          timeline: [event(8, "assistant", { messageId: "saved", phase: "final_answer", authorRole: "model", summary: reply, status: "done" })],
        } });
        return true;
      }
      if (path !== "/api/app/agent/session/" + chat.sessionId) return;
      await route.fulfill({ headers: { "Access-Control-Allow-Origin": "*" }, json: {
        ok: true, sessionId: chat.sessionId, clientTurnId: query.get("clientTurnId"), status: "completed",
      } });
      return true;
    },
  });
  await page.context().grantPermissions(["clipboard-read", "clipboard-write"]);
  const link = page.locator('[data-vrcforge-chat-id="dialogue"]');
  await link.click();
  const feed = page.locator("[data-chat-history-scroll]");
  const turn = feed.locator("[data-vrcforge-turn-state=settled]");
  const process = feed.locator("button[data-activity-toggle]:has([data-chat-turn-elapsed])").first();
  if (await process.getAttribute("aria-expanded") === "false") await process.click();
  const group = feed.locator("[data-agent-tool-call-group]");
  const header = group.locator(":scope > div > button[aria-expanded]").first();
  if (await header.getAttribute("aria-expanded") === "false") await header.click();
  const details = group.locator("[data-agent-process-row] > button[aria-expanded=false]");
  await details.first().click();
  await details.first().click();
  const outputs = group.locator("[data-agent-invocation-output-card]");
  assert.deepEqual(await outputs.locator("pre").allTextContents(), [full, "Second full payload"],
    "repeated calls keep their own full results even when stored steps arrive in reverse order");
  const order = await turn.locator("strong, [data-agent-tool-call-group], em").evaluateAll(
    rows => rows.map(row => row.getBoundingClientRect().top));
  assert.ok(order.length === 3 && order[0] < order[1] && order[1] < order[2]);
  assert.equal(await turn.locator("strong").innerText(), "inventory");
  assert.equal(await turn.locator("em").innerText(), "two");
  assert.equal(await outputs.first().locator("pre").evaluate(pre => {
    const panel = pre.parentElement;
    const style = getComputedStyle(panel);
    return panel.clientHeight <= 208 && panel.scrollHeight > panel.clientHeight &&
      style.overflowY === "auto" && style.overscrollBehaviorY === "contain" && pre.innerText.includes("\nrow 41:");
  }), true, "a long result preserves its line breaks in a bounded independent scroll region");
  assert.equal(await outputs.getByText(en.step.done, { exact: true }).count(), 2);
  assert.equal(await outputs.locator("svg.lucide-check").count(), 2);
  assert.equal(await turn.locator("svg.lucide-thumbs-up,svg.lucide-thumbs-down").count(), 0);
  assert.equal((await turn.innerText()).includes("deterministic-local"), false);
  assert.deepEqual(await turn.locator("[data-chat-message-actions] time").evaluateAll(times => times.map(el => el.dateTime)),
    [date(0), date(6)], "only the initial message and final answer have dialogue timestamps");
  const copy = turn.getByRole("button", { name: en.chat.copyMessage, exact: true });
  assert.equal(await copy.count(), 2);
  const readClipboard = async () => (await page.evaluate(() => navigator.clipboard.readText())).replaceAll("\r\n", "\n");
  await copy.last().click();
  await turn.getByRole("button", { name: en.chat.copied, exact: true }).waitFor();
  assert.equal(await readClipboard(), first + "\n\n" + final, "copy excludes expanded tools and preserves raw dialogue");
  const initial = turn.locator("[data-turn-initial-user]");
  await initial.getByRole("button", { name: en.chat.copyMessage, exact: true }).click();
  await initial.getByRole("button", { name: en.chat.copied, exact: true }).waitFor();
  assert.equal(await readClipboard(), chat.items[0].text);

  const copyLink = async () => {
    await link.click({ button: "right" });
    await page.getByRole("menuitem", { name: en.contextMenu.copyChatLink }).click();
  };
  const toast = page.locator(".transient-failure-toast");
  await copyLink();
  await toast.getByRole("status").getByText(en.chat.copiedChatLink).waitFor();
  assert.equal(await readClipboard(), "vrcforge://chat/" + chat.id);
  await page.evaluate(() => {
    navigator.clipboard.writeText = async () => { throw new DOMException("Copy refused", "NotAllowedError"); };
  });
  await copyLink();
  await toast.getByRole("alert").getByText(en.chat.copyUnknownReason).waitFor();
  await toast.getByRole("button", { name: en.notifications.dismiss }).click();

  const edit = feed.getByRole("button", { name: en.chat.editMessage, exact: true });
  const editor = feed.locator("textarea");
  await edit.click();
  assert.equal(await editor.inputValue(), chat.items[0].text);
  await editor.fill("Discarded edit");
  await feed.getByRole("button", { name: en.chat.cancelEdit, exact: true }).click();
  await feed.getByText(chat.items[0].text, { exact: true }).waitFor();
  const sends = () => requests.filter(request => request.path === "/api/app/agent/message");
  assert.equal(sends().length, 0);
  await edit.click();
  assert.equal(await editor.inputValue(), chat.items[0].text);
  await editor.fill("Replacement request");
  await feed.getByRole("button", { name: en.chat.saveEdit, exact: true }).click();
  await feed.getByText("Replacement request", { exact: true }).waitFor();
  await feed.getByText("Saved replacement response", { exact: true }).waitFor();
  assert.deepEqual(sends().map(({ body }) => [body.chatId, body.session_id, body.message]),
    [[chat.id, chat.sessionId, "Replacement request"]]);

  // Use real cards for persisted shapes that the current App normally folds
  // into a turn or moves to the secondary pane.
  const records = [
    { type: "result", id: "result", result: { command: "inspect", ok: true, stdout: "tool output", exitCode: 0 } },
    { type: "approval_revision", id: "revision", approvalId: "revision", reason: "narrow the scope" },
    { type: "subagent", id: "child" },
    { type: "timeline_event", id: "event", event: event(9, "tool_call", { tool, status: "started", actionId: "later" }) },
    { type: "agent", id: "approval", response: { plan: { reply: "", nextStep: "needs_user_action",
      completionGate: { reason: "approval_pending" } } } },
    { type: "agent", id: "waiting", response: { plan: { reply: "", nextStep: "waiting_for_tool", reason: "sub_agent_pending" } } },
    { type: "agent", id: "legacy", response: { plan: { reply: "Earlier format", nextStep: "done" },
      skill: { tool: "fallback", status: "ok", result: "unrelated fallback" },
      steps: [
        { index: 7, kind: "skill", tool: "Earlier in source", status: "ok", result: "First detail" },
        { index: 7, kind: "skill", tool: "Later in source", status: "ok", result: "Second detail" },
        { index: 3, kind: "skill", tool: "Old operation", historical: true, status: "ok" },
        { index: 5, kind: "skill", status: "ok", result: "Fallback label only" },
      ] } },
  ].map(item => ({ createdAt: date(0), completedAt: date(7), ...item }));
  await page.evaluate(async records => {
    const { default: React } = await import("/@id/react");
    const { default: { createRoot } } = await import("/@id/react-dom/client");
    const { ConversationCard } = await import("/src/components/chat/conversation-card.tsx");
    const host = document.body.appendChild(document.createElement("aside"));
    host.id = "saved-cards";
    host.style.cssText = "position:fixed;inset:0;z-index:1000;background:white;overflow:auto";
    createRoot(host).render(records.map(item => React.createElement("section", { key: item.id, id: "saved-" + item.id },
      React.createElement(ConversationCard, { item, processOpen: true, onCopyItem: async () => true }))));
  }, records);
  const saved = page.locator("#saved-cards");
  await saved.locator("#saved-legacy").waitFor({ state: "attached" });
  for (const id of ["result", "revision", "event", "child", "approval", "waiting"]) {
    const section = saved.locator("#saved-" + id);
    assert.equal(await section.getByRole("button", { name: en.chat.copyMessage, exact: true }).count(), 0);
    if (id !== "result" && id !== "revision") assert.equal(await section.locator("time").count(), 0);
  }
  await saved.locator("[data-vrcforge-timeline-event=tool_call]").waitFor();
  assert.equal(await saved.locator("#saved-child").innerText(), "");
  const legacy = saved.locator("#saved-legacy");
  assert.deepEqual((await legacy.innerText()).split("\n").filter(line => line.includes("in source") || line === "fallback"),
    ["fallback", "Earlier in source", "Later in source"]);
  assert.equal((await legacy.innerText()).includes("Old operation"), false);
  for (const title of ["fallback", "Earlier in source", "Later in source"]) {
    await legacy.getByRole("button", { name: title, exact: true }).click();
  }
  const expanded = await legacy.innerText();
  assert.ok(expanded.includes("Fallback label only") && expanded.includes("First detail") && expanded.includes("Second detail"));
  assert.equal(expanded.includes("unrelated fallback"), false);
  assert.deepEqual(errors, []);
  console.log("PASS: chronological tool receipts, dialogue copy, editing, timestamps, waiting states and legacy step details");
} finally {
  await fixture.close();
}
