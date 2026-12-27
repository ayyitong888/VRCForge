import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import ts from "typescript";
import { build } from "esbuild";

// Composer's real three-state picker is covered by the Chromium fixture;
// this unit keeps only the request/replay contracts below.
const composerSource = readFileSync("src/components/chat/composer.tsx", "utf8");
assert.match(composerSource, /data-composer-agent-mode-trigger/);
assert.match(composerSource, /data-composer-agent-mode-option=\{mode\.value\}/);
assert.match(composerSource, /execute[\s\S]*plan[\s\S]*orchestrator/);

// Test real request construction for both browser and Tauri routes.
const bundle = await build({ entryPoints: ["src/lib/api/agent-runtime.ts"], bundle: true, write: false, format: "esm", platform: "node" });
const api = await import(`data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString("base64")}`);
globalThis.window = { setTimeout, clearTimeout };
const requests = [];
globalThis.fetch = async (_url, init) => { requests.push(JSON.parse(init.body)); return new Response('{"ok":true}'); };
await api.sendAgentMessage("http://fixture.invalid", "read", "s1");
await api.sendAgentMessage("http://fixture.invalid", "plan", "s2", [], undefined, { planMode: true });
assert.deepEqual(requests.map((request) => request.planMode), [false, true]);
const queuedRoute = {clientTurnId: "queued-orchestrator", agentMode: "orchestrator", thinkingLevel: "low", subAgentRoute: {model: "worker"}};
await api.recordAgentRunQueued("http://fixture.invalid", queuedRoute);
assert.deepEqual(requests.at(-1), queuedRoute);
window.__TAURI_INTERNALS__ = { invoke: async (command, args) => { requests.push({ command, ...args.request }); return { ok: true }; } };
await api.sendAgentMessage("http://fixture.invalid", "plan", "s3", [], undefined, { planMode: true });
assert.equal(requests.at(-1).command, "send_agent_message");
assert.equal(requests.at(-1).planMode, true);
await api.recordAgentRunQueued("http://fixture.invalid", { clientTurnId: "queued", planMode: true });
assert.equal(requests.at(-1).planMode, true);
await api.recordAgentRunQueued("http://fixture.invalid", queuedRoute);
assert.deepEqual(requests.at(-1), {command: "record_agent_run_queued", ...queuedRoute, timeoutMs: 30000});

const submitBundle = await build({ entryPoints: ["src/features/chat/turns/submit-composer-turn.ts"], bundle: true, write: false, format: "esm", platform: "node" });
const { submitComposerTurn } = await import("data:text/javascript;base64," + Buffer.from(submitBundle.outputFiles[0].text).toString("base64"));
const selectedRoute = {provider: "fixture", model: "worker", thinkingLevel: "high"};
for (const agentMode of ["execute", "orchestrator", "plan"]) {
  let sent;
  await submitComposerTurn({ ownerChatId: "chat", owner: {agentMode, subAgentRoute: selectedRoute}, thinkingLevel: "low", message: "inspect", deliveryMode: "queue" }, {
    submitTurn: async turn => { sent = turn; return "started"; },
    getChatById: () => undefined, finishSubmission: () => {}, reportFailure: error => { throw error; },
  });
  assert.deepEqual(sent.subAgentRoute, agentMode === "orchestrator" ? selectedRoute : undefined);
  assert.equal(sent.thinkingLevel, agentMode === "orchestrator" ? "low" : undefined);
}

// Execute the real retry function against an unrelated active composer mode.
const app = readFileSync("src/App.tsx", "utf8");
const edit = readFileSync("src/hooks/use-message-edit.ts", "utf8");
assert.match(edit, /const editAgentMode = resolveAgentMode\(item\.agentMode, item\.planMode\)/, "edit replays the source item's mode");
const retrySource = edit.slice(edit.indexOf("  async function saveMessageEdit("), edit.indexOf("  return {\n    editingMessage,"));
const retryJs = ts.transpileModule(retrySource, { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText;
for (const [originalMode, agentMode, sourceRoute] of [
  [true], [false], [undefined], [false, "execute", {model: "original-worker"}], [false, "orchestrator", {model: "original-worker"}], [false, "orchestrator"],
]) {
  const plannerRoute = {provider: "fixture", model: "original-planner", thinkingLevel: "low"};
  const chat = { id: "a", agentMode: "execute", planMode: !originalMode, subAgentRoute: { model: "new-worker" },
    items: [{ id: "u", type: "user", text: "original", planMode: originalMode, agentMode, plannerRoute, subAgentRoute: sourceRoute }] };
  let sent;
  const handlers = new Function("isChatRunActive", "compacting", "readContextChat", "activeChatId", "latestConversationItemId", "isRetryableConversationItem", "resolveContextLimit", "providerSnapshot", "currentModelInfo", "apiConfig", "cloneChatAttachments", "runTurnNow", "fixtureChat", `
    const retryStateRef = { current: { busy: false, chatId: "a", runs: [], tasks: [] } };
    const pendingConversationRetry = () => false;
    const getChatById = () => ({ ...fixtureChat });
    const resolveAgentMode = (mode, plan) => mode || (plan ? "plan" : "execute");
    const normalizeSubAgentRoute = (route) => route;
    const displayedUserMessageText = (item) => item.text;
    const replayInputIdentity = (item) => ({ id: item.id, chatId: "a", relayAttribution: undefined });
    const editingMessage = {chatId: "a", itemId: "u", draftText: "edited", draftAttachments: [], priorAttachments: []};
    const messageEditSaveInFlightRef = {current: false};
    const messageEditSnapshotRef = {current: {draft: editingMessage, chatId: "a"}};
    const hasQueue = false, hasUnresolvedRuntimeState = () => false, validateMessageAttachmentCounts = () => true;
    const setSavingMessageEdit = () => {}, setEditingMessage = () => {}, setInput = () => {}, setAttachments = () => {};
    ${retryJs}; return {retryConversationItem, saveMessageEdit};`)(
    () => false, false, async () => chat, "a", () => "u", () => true, () => ({ known: false }), {}, null, null, (items) => items,
    (_id, turn) => { sent = turn; }, chat,
  );
  for (const replay of [() => handlers.retryConversationItem("u"), () => handlers.saveMessageEdit()]) {
    sent = undefined;
    await replay();
    assert.equal(sent.planMode, originalMode === true);
    assert.equal(sent.agentMode, agentMode || (originalMode ? "plan" : "execute"));
    assert.equal(sent.model, agentMode === "orchestrator" ? plannerRoute.model : undefined);
    assert.equal(sent.thinkingLevel, agentMode === "orchestrator" ? plannerRoute.thinkingLevel : undefined);
    assert.deepEqual(sent.subAgentRoute, sourceRoute, "retry and edit retain the source route, including follow-main");
  }
}
const sessions = readFileSync("src/features/chat/history/stored-chat.ts", "utf8");
assert.match(sessions, /planMode: chat\.planMode === true/);
assert.match(app, /composerModes\(displayChat,/, "indicator is scoped to the displayed chat");
const modeBundle = await build({ entryPoints: ["src/components/chat/composer-options.ts"], bundle: true, write: false, format: "esm", platform: "node" });
const { composerModes } = await import("data:text/javascript;base64," + Buffer.from(modeBundle.outputFiles[0].text).toString("base64"));
const changes = [];
const first = composerModes({ planMode: true }, patch => changes.push(patch));
const second = composerModes({ agentMode: "orchestrator" }, patch => changes.push(patch));
assert.equal(first.planMode, true);
assert.equal(second.planMode, false);
assert.equal(second.agentMode, "orchestrator");
first.onAgentModeChange("orchestrator");
second.onPlanModeChange(true);
second.onSubAgentRouteChange(undefined);
assert.deepEqual(changes, [
  { agentMode: "orchestrator", planMode: false },
  { agentMode: "plan", planMode: true },
  { subAgentRoute: undefined },
]);
const controller = readFileSync("src/features/chat/turns/use-chat-run-controller.ts", "utf8");
assert.match(controller, /const requestedMode = resolveAgentMode\(turn\.agentMode, turn\.planMode\)/, "turn mode is resolved before steering");
assert.match(controller, /resolveAgentMode\(ownerTurn\?\.agentMode, ownerTurn\?\.planMode\) === requestedMode/, "different mode must enqueue instead of steering current turn");
for (const locale of ["en-US", "zh-CN", "zh-TW", "ja-JP"]) {
  const strings = JSON.parse(readFileSync(`src/locales/${locale}.json`, "utf8")).composerAction;
  for (const key of ["plan", "planDesc", "planEnabledDesc", "planDisable", "planPlaceholder"]) assert.ok(strings[key]);
}
console.log("explicit plan UI, mode isolation, retry, queue, and HTTP/IPC requests: passed");
