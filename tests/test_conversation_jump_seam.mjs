import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { en, history, openWorkspace, unity } from "./test_sidebar_project_navigation_ui.mjs";

const require = createRequire(import.meta.url);
for (const locale of ["zh-CN", "zh-TW", "en-US", "ja-JP"]) {
  const chat = require(`../src/locales/${locale}.json`).chat;
  for (const key of ["forwardedByAgent", "openSourceConversation", "openConversation"]) {
    assert.ok(chat[key]?.trim(), `${locale}: chat.${key} present`);
  }
}

const source = history("origin", unity);
const target = history("destination");
const date = source.createdAt;
target.items.push({ id: "relay", type: "user", text: "Transferred request", createdAt: date,
  forwardedByAgent: true, forwardedFrom: { sourceChatId: source.id, sourceActionId: "transfer" } });
function receipt(tool, result, id = tool, project = unity) {
  const chat = history(id, project);
  const actionId = id + "-action";
  chat.items.push({ id: id + "-reply", type: "agent", createdAt: date, response: {
    ok: true, sessionId: chat.sessionId, turnId: id + "-turn",
    plan: { reply: "Receipt recorded" }, steps: [{ actionId, result }],
    timeline: [
      { id: "call", kind: "tool_call", timestamp: date, sequence: 1, payload: { actionId, tool, status: "started" } },
      { id: "receipt", kind: "tool_result", timestamp: date, sequence: 2,
        payload: { actionId, tool, status: "ok", summary: "Ignore this prose about origin" } },
    ],
  } });
  return chat;
}
const send = receipt("vrcforge_send_message", { chatId: target.id });
const followup = receipt("vrcforge_followup_task", { result: { chatId: " destination " } });
const create = receipt("vrcforge_create_conversation", { chatId: target.id, summary: "Use origin" });
const prose = receipt("vrcforge_send_message", { summary: "chatId: destination" }, "prose");
const other = receipt("vrcforge_list_directory", { chatId: target.id }, "unrelated", null);
const fixture = await createStartupBrowserFixture();
try {
  const { page, errors, requests } = await openWorkspace(fixture.openStartup, {
    selectedProjectPath: unity.path, chats: [source, target, send, followup, create, prose, other],
  });
  const select = chat => page.locator(`[data-vrcforge-chat-id="${chat.id}"]`).click();
  async function openReceipt(chat) {
    await select(chat);
    await page.getByText(chat.items[0].text, { exact: true }).waitFor();
    const process = page.locator("button[data-activity-toggle]:has([data-chat-turn-elapsed])").first();
    if (await process.getAttribute("aria-expanded") === "false") await process.click();
    const group = page.locator("[data-agent-tool-call-group]");
    const header = group.locator(":scope > div > button[aria-expanded]").first();
    if (await header.getAttribute("aria-expanded") === "false") await header.click();
    const detail = group.locator("[data-agent-process-row] > button[aria-expanded]").last();
    if (await detail.getAttribute("aria-expanded") === "false") await detail.click();
    await group.locator("[data-agent-invocation-output-card]").waitFor();
    return group;
  }
  for (const chat of [send, followup, create]) {
    const group = await openReceipt(chat);
    await group.getByRole("button", { name: en.chat.openConversation, exact: true }).click();
    await page.getByText(target.items[0].text, { exact: true }).waitFor();
    const attribution = page.locator("[data-forwarded-agent-attribution]");
    await attribution.getByText(en.chat.forwardedByAgent, { exact: true }).waitFor();
    const jump = attribution.getByRole("link", { name: source.title, exact: true });
    assert.equal(await jump.getAttribute("data-app-tooltip"), en.chat.openSourceConversation);
    await jump.click();
    await page.getByText(source.items[0].text, { exact: true }).waitFor();
  }
  for (const chat of [prose, other]) {
    const group = await openReceipt(chat);
    assert.equal(await group.locator("[data-open-conversation]").count(), 0);
  }
  assert.equal(requests.some(({ path }) => path === "/api/app/agent/message"), false);
  assert.deepEqual(errors, []);
  console.log("PASS: real conversation jumps for forwarded messages and structured send, followup and creation receipts only");
} finally {
  await fixture.close();
}
