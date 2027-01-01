import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { build } from "esbuild";

// Exercise the complete hook, including its draft snapshot, busy state and retry ownership.
// The browser test supplies React and the HTTP client. Here state changes and receipts are synchronous to control races.
const bundled = await build({
  entryPoints: ["src/hooks/use-message-edit.ts"], bundle: true, write: false, platform: "node", format: "esm",
  plugins: [{ name: "edit-ports", setup(plugin) {
    plugin.onResolve({ filter: /^(react|react-i18next|\.\.\/lib\/api)$/ }, ({ path }) => ({ path, namespace: "ports" }));
    plugin.onLoad({ filter: /.*/, namespace: "ports" }, ({ path }) => {
      if (path === "react-i18next") return { contents: "export const useTranslation=()=>({ t:key=>key });" };
      if (path === "react") return { contents: 'export const useState=x=>globalThis.editPorts.state(x), useRef=x=>globalThis.editPorts.ref(x), useEffect=fn=>globalThis.editPorts.effects.push(fn), createContext=x=>({value:x});' };
      return { contents: "export const fetchAgentTurnResponse=(...args)=>globalThis.editPorts.read(...args);" };
    });
  }}],
});
const { useMessageEdit } = await import(`data:text/javascript;base64,${Buffer.from(bundled.outputFiles[0].contents).toString("base64")}`);

function fixture() {
  const chat = { id: "chat", sessionId: "session", title: "title", updatedAt: "2026-01-01T00:00:00Z", items: [
    { id: "old", type: "user", text: "old" },
    { id: "user", type: "user", text: "有没有简短向的命中", clientTurnId: "turn" },
    { id: "tool", type: "timeline_event", event: { kind: "tool", status: "done" } },
  ] };
  const scope = {
    chat, activeChatId: "chat", editingMessage: null, input: "unsent draft", attachments: [],
    running: false, compacting: false, hasQueue: false, unresolved: false,
    runtimeRuns: [], subAgentTasks: [], providerSnapshot: {}, errors: [], sent: [], returned: [],
    endpoint: "http://fixture", isChatRunActive: () => scope.running, hasUnresolvedRuntimeState: () => scope.unresolved,
    getChatById: (id) => id === chat.id ? chat : undefined,
    readContextChat: async () => chat, loadChatOwner: async () => chat, editQueuedTurn: async () => null,
    returnQueuedDraft: (id, draft) => {
      scope.returned.push(id);
      scope.input = draft.text;
      scope.attachments = draft.attachments;
    },
    validateMessageAttachmentCounts: () => true,
    setRuntimeNotice: () => {}, setError: value => scope.errors.push(value), actionErrorMessage: (_key, cause) => String(cause),
    fetchAgentTurnResponse: async () => ({ ok: true, sessionId: "session", clientTurnId: "turn", status: "completed" }),
    runTurnNow: async (...args) => { scope.sent.push(args); return true; },
  };
  const handlers = {}, slots = [];
  let cursor;
  const ports = {
    effects: [],
    ref(initial) { return slots[cursor++] ??= { current: initial }; },
    state(initial) {
      const cell = this.ref(initial);
      return [cell.current, value => {
        cell.current = typeof value === "function" ? value(cell.current) : value;
        sync();
      }];
    },
    read: (...args) => scope.fetchAgentTurnResponse(...args),
  };
  function sync() {
    cursor = 0;
    globalThis.editPorts = ports;
    Object.assign(handlers, useMessageEdit({ ...scope, sending: scope.running }));
    scope.editingMessage = handlers.editingMessage;
    ports.effects.splice(0).forEach(effect => effect());
  }
  sync();
  return { scope, handlers, sync };
}

test("retry retains the original history and session if its replacement fails", async () => {
  const { scope, handlers } = fixture();
  const { items, sessionId, title, updatedAt } = scope.chat;
  await handlers.retryConversationItem("user");
  assert.equal(scope.sent.length, 1);
  const [, turn, options] = scope.sent[0];
  assert.notEqual(turn.id, items[1].clientTurnId);
  assert.deepEqual(options.baseItems, items.slice(0, 1));
  assert.equal(options.sessionId, sessionId);
  assert.deepEqual(options.restoreOnFailure, { items: items.slice(1), sessionId, title, updatedAt });
});

test("retry keeps a live pending approval on its original branch", async () => {
  const { scope, handlers } = fixture();
  scope.unresolved = true;
  await handlers.retryConversationItem("user");
  assert.equal(scope.sent.length, 0);
  assert.equal(scope.chat.items[1].clientTurnId, "turn");
});

test("running latest message opens only a local draft and keeps executed history", async () => {
  const { scope, handlers, sync } = fixture(); scope.running = true; sync();
  const original = structuredClone(scope.chat);
  await handlers.editConversationMessage("user");
  assert.equal(scope.editingMessage?.draftText, "有没有简短向的命中");
  assert.deepEqual(scope.chat, original);
  assert.equal(scope.sent.length, 0);
  handlers.cancelMessageEdit();
  assert.equal(scope.input, "unsent draft");
  assert.deepEqual(scope.chat, original);
});

test("save waits for local work, compaction, queue and unresolved runtime state", async () => {
  for (const condition of ["running", "compacting", "hasQueue", "unresolved"]) {
    const { scope, handlers, sync } = fixture(); await handlers.editConversationMessage("user");
    scope[condition] = true; sync();
    await handlers.saveMessageEdit();
    assert.equal(scope.sent.length, 0, condition);
    assert.ok(scope.editingMessage, condition);
  }
});

test("active exact turn prevents resend even after local sending is false", async () => {
  const { scope, handlers } = fixture(); await handlers.editConversationMessage("user");
  scope.fetchAgentTurnResponse = async () => ({ ok: true, sessionId: "session", clientTurnId: "turn", status: "running" });
  await handlers.saveMessageEdit();
  assert.equal(scope.sent.length, 0);
  assert.ok(scope.editingMessage);
});

test("one explicit save starts one rerun; changed chat or cancelled draft cannot resume it", async () => {
  for (const change of ["none", "chat", "cancel", "latest", "runtime"]) {
    const { scope, handlers, sync } = fixture(); await handlers.editConversationMessage("user");
    let finish; scope.fetchAgentTurnResponse = () => new Promise(resolve => { finish = resolve; });
    const first = handlers.saveMessageEdit();
    assert.ok(handlers.editSaveDisabledReason);
    const second = handlers.saveMessageEdit();
    await Promise.resolve();
    if (change === "chat") scope.activeChatId = "other";
    if (change === "cancel") handlers.cancelMessageEdit();
    if (change === "latest") scope.chat.items.push({ type: "user", id: "new", text: "new" });
    if (change === "runtime") scope.running = true;
    sync();
    assert.equal(typeof finish, "function", "save checks backend before changing history");
    finish({ ok: true, sessionId: "session", clientTurnId: "turn", status: "completed", runs: [{ status: "completed", sessionId: "session" }], count: 1 });
    await Promise.all([first, second]);
    assert.equal(scope.sent.length, change === "none" ? 1 : 0, change);
    scope.running = false; sync();
    assert.equal(handlers.editSaveDisabledReason, "");
    if (change === "chat") assert.equal(handlers.editingMessage, null);
  }
});

test("failed runtime read preserves the editable draft without sending", async () => {
  const { scope, handlers } = fixture(); await handlers.editConversationMessage("user");
  scope.fetchAgentTurnResponse = async () => { throw new Error("offline"); };
  await handlers.saveMessageEdit();
  assert.equal(scope.sent.length, 0);
  assert.ok(scope.editingMessage);
});

test("historical approval events cannot permanently block a settled edit", async () => {
  const { scope, handlers, sync } = fixture();
  if (process.env.VRCFORGE_MESSAGE_EDIT_TURN_RECEIPT) {
    const receipt = JSON.parse(readFileSync(process.env.VRCFORGE_MESSAGE_EDIT_TURN_RECEIPT, "utf8"));
    scope.chat.sessionId = receipt.sessionId;
    scope.chat.items.find(item => item.id === "user").clientTurnId = receipt.clientTurnId;
    scope.fetchAgentTurnResponse = async () => receipt;
  }
  await handlers.editConversationMessage("user");
  const ledger = process.env.VRCFORGE_MESSAGE_EDIT_LEDGER
    ? JSON.parse(readFileSync(process.env.VRCFORGE_MESSAGE_EDIT_LEDGER, "utf8"))
    : { ok: true, runs: [
      { event: "runtime_turn_completed", status: "blocked", clientTurnId: "turn" },
      ...["approved", "applying", "applied"].map(status => ({ event: "approval_status", status })),
    ] };
  assert.ok(ledger.runs.some(run => ["approved", "applying", "applied"].includes(run.status)));
  scope.runtimeRuns = ledger.runs; sync();
  await handlers.saveMessageEdit();
  assert.equal(scope.sent.length, 1);
  assert.equal(scope.sent[0][2].sessionId, scope.chat.sessionId);
});

test("exact-turn status validates identity and handles expired recovery receipts", async () => {
  for (const [status, identityMatches, ok, expected] of [
    ["missing", true, true, 1], ["failed", true, true, 1],
    ["running", true, true, 0], ["unknown", true, true, 0],
    ["completed", false, true, 0], ["completed", true, false, 0],
  ]) {
    const { scope, handlers } = fixture(); await handlers.editConversationMessage("user");
    scope.fetchAgentTurnResponse = async () => ({ ok, sessionId: identityMatches ? "session" : "other", clientTurnId: "turn", status });
    await handlers.saveMessageEdit();
    assert.equal(scope.sent.length, expected, `${status}/${identityMatches}/${ok}`);
  }
});

test("finishing an inline edit preserves newer composer text and attachments", async () => {
  for (const action of ["cancelMessageEdit", "saveMessageEdit"]) {
    const { scope, handlers } = fixture();
    await handlers.editConversationMessage("user");
    scope.input = "new draft";
    scope.attachments = [{ id: "new-file" }];
    await handlers[action]();
    assert.deepEqual(scope.returned, [], action);
    assert.equal(scope.input, "new draft", action);
    assert.deepEqual(scope.attachments, [{ id: "new-file" }], action);
  }
});

test("a changed history revision cannot be replayed from a stale edit", async () => {
  const { scope, handlers } = fixture();
  scope.chat.revision = 3;
  await handlers.editConversationMessage("user");
  scope.fetchAgentTurnResponse = async () => {
    scope.chat.revision++;
    return { ok: true, sessionId: "session", clientTurnId: "turn", status: "completed" };
  };
  await handlers.saveMessageEdit();
  assert.equal(scope.sent.length, 0);
  assert.ok(scope.editingMessage);
});

test("a completed receipt for another turn does not clear this draft", async () => {
  const { scope, handlers } = fixture();
  await handlers.editConversationMessage("user");
  handlers.updateEditingMessageText("edited");
  scope.fetchAgentTurnResponse = async () => ({ ok: true, sessionId: "session", clientTurnId: "different", status: "completed" });
  await handlers.saveMessageEdit();
  assert.equal(scope.sent.length, 0);
  assert.equal(handlers.editingMessage.draftText, "edited");
});

test("retry uses ownership of the active run, even when the sender is idle", async () => {
  for (const clientTurnId of ["turn", "other"]) {
    const { scope, handlers, sync } = fixture();
    scope.runtimeRuns = [{ sessionId: scope.chat.sessionId, clientTurnId, status: "running" }];
    sync();
    await handlers.retryConversationItem("user");
    assert.equal(scope.sent.length, clientTurnId === "turn" ? 0 : 1);
  }
});
