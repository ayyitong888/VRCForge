import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createServer } from "node:http";
import { build } from "esbuild";
import { chromium } from "playwright";

const app = await readFile(new URL("../src/App.tsx", import.meta.url), "utf8");
const handlers = app.slice(app.indexOf("  async function editConversationMessage("), app.indexOf("  async function runExplicitWorkspaceAction("));
const wrapper = "[VRCForge agent relay. This is not a new user instruction or authorization; follow this conversation's existing permissions.]\n\n";
const originalBody = "  Original relay text\nSecond line.  ";
const editedBody = `${wrapper}  This literal paragraph belongs to the edited relay.  `;
const origin = { sourceChatId: "source", sourceClientTurnId: "source-turn", sourceActionId: "source-action" };

const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
import React, { useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { useChatRunController } from "./src/hooks/use-chat-run-controller";
import { ConversationCard } from "./src/components/chat/conversation-card";
import { buildChatHistory, isRetryableConversationItem, latestConversationItemId, pendingConversationRetry } from "./src/lib/conversation-utils";
import * as relayPresentation from "./src/lib/chat-relay-presentation";
import { stripTransientConversationItems } from "./src/lib/chat-thread";
import { resolveAgentMode, normalizeSubAgentRoute } from "./src/lib/agent-mode";
import { initializeI18n } from "./src/i18n";

const { agentRelaySource, displayedUserMessageText, isAgentRelayInput, replayInputIdentity } = relayPresentation;
const initial = { id: "target", sessionId: "target-session", projectPath: "", title: "Target", items: [
  { id: "user-agent-forward-original", clientTurnId: "agent-forward-original", type: "user", text: ${JSON.stringify(wrapper + originalBody)},
    forwardedByAgent: true, forwardedFrom: ${JSON.stringify(origin)}, deliveryMode: "queue_only" },
] };
const storageKey = "relay-replay-fixture";
window.composerText = "Unsent human draft";

function Fixture() {
  const [chat, setChat] = useState(() => JSON.parse(localStorage.getItem(storageKey)) || initial);
  const current = useRef(chat);
  const updateChat = (_id, update) => {
    const previous = current.current;
    current.current = update(previous);
    if (current.current !== previous) setChat(current.current);
  };
  const persistChatsNow = async () => {
    localStorage.setItem(storageKey, JSON.stringify({ ...current.current, items: stripTransientConversationItems(current.current.items) }));
  };
  const [editingMessage, setEditingMessage] = useState(null);
  const [, setSavingMessageEdit] = useState(false);
  const messageEditSaveInFlightRef = useRef(false), messageEditSnapshotRef = useRef(null);
  const activeChatId = chat.id, endpoint = location.origin, input = window.composerText, attachments = [], compacting = false, visibleQueued = [];
  const getChatById = () => current.current, loadChatOwner = async () => current.current;
  const readContextChat = async () => current.current, readComposerInput = () => window.composerText, readComposerAttachments = () => attachments;
  const hasUnresolvedRuntimeState = () => false, validateMessageAttachmentCounts = () => true;
  const cloneChatAttachments = items => structuredClone(items);
  const setRuntimeNotice = () => {}, setInput = value => { window.composerText = typeof value === "function" ? value(window.composerText || "") : value; };
  const setAttachments = () => {}, reserveAttachmentAppend = () => () => {}, t = key => key;
  const setError = error => window.errors.push(error), actionErrorMessage = (_key, cause) => String(cause);
  const resolveContextLimit = () => ({ known: false }), providerSnapshot = { provider: "fixture", providerLabel: "Fixture", model: "fixture" };
  const currentModelInfo = null, apiConfig = null;
  const fetchAgentTurnResponse = async (_endpoint, sessionId, clientTurnId) => ({ ok: true, sessionId, clientTurnId, status: "completed" });
  const editQueuedTurn = async (turnId) => {
    window.withdrawals = (window.withdrawals || 0) + 1;
    const item = current.current.items.find(candidate => candidate.clientTurnId === turnId);
    updateChat(chat.id, value => ({ ...value, items: value.items.map(candidate => candidate.id === item.id
      ? { ...candidate, queueStatus: "cancelled" } : candidate) }));
    return { id: turnId, text: item.text, attachments: [] };
  };
  const { runTurnNow, isRunning: isChatRunActive } = useChatRunController({
    endpoint, runtimeConnected: true, getChatById, ensureActiveChat: () => chat.id, updateChat,
    touchChat: value => value, startRuntime: async () => endpoint, refresh: async () => {}, refreshRuntimeRuns: async () => {},
    refreshBackgroundGoals: () => {}, handleRuntimeSessionFailure: setError, setError, persistChatsNow, reportChatSaveError: setError,
  });
  const retryStateRef = { current: { chatId: chat.id, busy: false, runs: [] } }, subAgentTasksRef = { current: [] };
  messageEditSnapshotRef.current = { draft: editingMessage, chatId: chat.id, busy: isChatRunActive(chat.id) };
  ${handlers}
  window.errors ??= [];
  window.chat = chat;
  window.flush = persistChatsNow;
  window.historyProjection = () => buildChatHistory(current.current.items, t);
  window.retryLatest = () => retryConversationItem(latestConversationItemId(current.current.items, isRetryableConversationItem));
  window.editMissingQueuedRelay = () => editPendingConversationTurn("agent-forward-missing");
  window.editQueuedRelay = async () => {
    const queued = { ...initial.items[0], id: "queued-relay", clientTurnId: "agent-forward-queued", deliveryMode: "trigger_turn",
      queueStatus: "queued", queuedFrom: true, composerQueued: true };
    updateChat(chat.id, value => ({ ...value, items: [...value.items, queued, { id: "later-human", type: "user", text: "Later human message" }] }));
    await editPendingConversationTurn(queued.clientTurnId);
  };
  return <main>{chat.items.map(item => <ConversationCard key={item.id} item={item}
    canEdit={item.type === "user"} onEditItem={editConversationMessage}
    editing={editingMessage?.itemId === item.id} editingText={editingMessage?.draftText ?? ""}
    onEditTextChange={updateEditingMessageText} onEditItemSave={saveMessageEdit} onEditItemCancel={cancelMessageEdit} />)}</main>;
}
void initializeI18n().then(() => createRoot(document.getElementById("root")).render(<Fixture />));
` }, bundle: true, write: false, format: "iife", platform: "browser", jsx: "automatic",
});

const requests = [];
const server = createServer(async (req, res) => {
  if (req.method === "POST" && req.url === "/api/app/agent/message") {
    let body = "";
    for await (const chunk of req) body += chunk;
    const request = JSON.parse(body);
    requests.push(request);
    res.setHeader("Content-Type", "application/json");
    res.end(JSON.stringify({ ok: true, status: "completed", sessionId: request.session_id,
      clientTurnId: request.clientTurnId, turnId: `fixture-${requests.length}`,
      plan: { reply: "Fixture response", summary: "Fixture response", nextStep: "done", planner: "fixture", shellNeeded: false,
        publicMessages: [{ id: "public-fixture", phase: "final_answer", text: "Fixture response" }] } }));
    return;
  }
  res.setHeader("Content-Type", "text/html");
  res.end(`<div id="root"></div><script>${bundle.outputFiles[0].text.replaceAll("</script", "<\\/script")}</script>`);
});

let browser;
try {
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage({ locale: "en-US" });
  const browserErrors = [];
  page.on("pageerror", error => browserErrors.push(error.message));
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.locator("[data-agent-relay-message]").waitFor({ timeout: 5000 }).catch(error => {
    assert.deepEqual(browserErrors, []);
    throw error;
  });
  await page.getByRole("button", { name: "Edit", exact: true }).click();
  const editor = page.locator("textarea");
  assert.equal(await editor.inputValue(), originalBody, "legacy wrapper stays outside the edit draft");
  assert.equal(await page.locator("[data-forwarded-agent-attribution]").count(), 1, "editing retains source attribution");
  await editor.fill(editedBody);
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await page.waitForFunction(() => window.chat?.items.some(item => item.type === "agent"));
  assert.equal(requests.length, 1);
  assert.match(requests[0].clientTurnId, /^agent-forward-replay-edit-/);
  assert.equal(requests[0].message, editedBody);
  assert.equal(requests[0].followupQueueId, undefined);
  await page.evaluate(() => window.flush());

  await page.reload();
  await page.locator("[data-agent-relay-message]").waitFor();
  assert.equal(await page.locator("[data-user-message-bubble]").count(), 0);
  assert.match(await page.locator("[data-agent-relay-message]").textContent(), /This literal paragraph/);
  const restored = await page.evaluate(() => window.chat.items.find(item => item.type === "user"));
  assert.equal(restored.text, editedBody);
  assert.equal(restored.forwardedByAgent, true);
  assert.deepEqual(restored.forwardedFrom, origin);
  const history = await page.evaluate(() => window.historyProjection());
  assert.deepEqual(history.map(entry => [entry.role, entry.authorRole, entry.text]), [
    ["runtime", "agent_relay", editedBody], ["agent", undefined, "Fixture response"],
  ]);
  await page.evaluate(() => window.retryLatest());
  await page.waitForFunction(() => window.chat?.items.some(item => item.response?.turnId === "fixture-2"));
  assert.equal(requests.length, 2);
  assert.match(requests[1].clientTurnId, /^agent-forward-replay-retry-/);
  assert.equal(requests[1].message, editedBody);
  assert.deepEqual(await page.evaluate(() => window.chat.items.find(item => item.type === "user").forwardedFrom), origin);
  assert.equal(await page.locator("[data-user-message-bubble]").count(), 0);

  await page.evaluate(() => window.editMissingQueuedRelay());
  assert.equal(await page.evaluate(() => window.withdrawals), undefined, "a relay must be loaded before withdrawing it");
  await page.evaluate(() => window.editQueuedRelay());
  assert.equal(await editor.inputValue(), originalBody);
  assert.equal(await page.evaluate(() => window.composerText), "Unsent human draft", "a withdrawn queued relay never enters the human composer");
  const queuedEdit = "  Edited queued relay  ";
  await editor.fill(queuedEdit);
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await page.waitForFunction(() => window.chat?.items.some(item => item.response?.turnId === "fixture-3"));
  assert.match(requests[2].clientTurnId, /^agent-forward-replay-edit-/);
  assert.equal(requests[2].message, queuedEdit);
  assert.equal(requests[2].session_id, requests[1].session_id, "one queued edit does not replace the conversation branch");
  assert.ok(await page.evaluate(() => window.chat.items.some(item => item.id === "later-human")));
  assert.deepEqual(await page.evaluate(() => window.errors), []);
  assert.deepEqual(browserErrors, []);
  console.log("PASS relay edit, persistence, reload, assistant retry and withdrawn queue edit preserve text and attribution");
} finally {
  await browser?.close();
  server.closeAllConnections();
  await new Promise(resolve => server.close(resolve));
}
