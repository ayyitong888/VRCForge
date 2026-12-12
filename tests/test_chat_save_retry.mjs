import assert from "node:assert/strict";
import fs from "node:fs";
import ts from "typescript";

// Execute the actual hook's save/reconcile and enqueue functions with local ports.
// No renderer, provider, backend, or live chat storage is involved.
const source = fs.readFileSync("src/features/chat/history/use-chat-storage.ts", "utf8");
const saveErrorHelperStart = source.indexOf("function chatSaveErrorMessage(");
assert.notEqual(saveErrorHelperStart, -1, "chat save errors need an explicit transient classification");
const saveErrorHelperEnd = source.indexOf("\nfunction projectDurableChatFingerprint", saveErrorHelperStart);
const saveErrorHelper = ts.transpileModule(
  source.slice(saveErrorHelperStart, saveErrorHelperEnd),
  { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS } },
).outputText;
class HelperApiError extends Error { constructor(status, message, detail) { super(message); this.status = status; this.detail = detail; } }
const chatSaveErrorMessage = new Function("ApiError", `${saveErrorHelper}\nreturn chatSaveErrorMessage;`)(HelperApiError);
const translate = key => key;
const failureCopy = (cause) => chatSaveErrorMessage(cause, "chat.saveUnavailable", translate);
assert.equal(failureCopy(new HelperApiError(413, "Chat payload exceeds the 16 MiB save limit.")), "chat.saveTooLarge");
assert.equal(failureCopy(new HelperApiError(500, "Internal Server Error")), "chat.saveUnavailable");
assert.equal(failureCopy(new HelperApiError(409, "HTTP 409", { code: "chat_snapshot_conflict" })), "chat.sessionSaveConflict");
assert.equal(failureCopy(new HelperApiError(409, "HTTP 409", { detail: { code: "chat_store_recovery_required" } })), "chat.sessionSaveBlocked");
assert.equal(failureCopy(new Error("Local bridge temporarily unavailable.")), "chat.saveUnavailable");
// Reproduce a passive effect from an earlier render arriving between deltas.
// Execute the real chats-only effects, if any, against that earlier snapshot.
const chatsOnlyEffects = [];
const hookAst = ts.createSourceFile("hook.ts", source, ts.ScriptTarget.Latest, true);
function collectEffects(node) {
  if (ts.isCallExpression(node) && node.expression.getText(hookAst) === "useEffect") {
    const [callback, dependencies] = node.arguments;
    if (dependencies && ts.isArrayLiteralExpression(dependencies)
      && dependencies.elements.length === 1 && dependencies.elements[0].getText(hookAst) === "chats") {
      chatsOnlyEffects.push(callback.getText(hookAst));
    }
  }
  ts.forEachChild(node, collectEffects);
}
collectEffects(hookAst);
const mutatorSource = source.slice(
  source.indexOf("  function updateChatIfRevision("),
  source.indexOf("\n  function appendToChat(", source.indexOf("  function updateChatIfRevision(")),
);
const mutatorJs = ts.transpileModule(mutatorSource, { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText;
const mutatorPorts = {
  chatBaselineFingerprintsRef: { current: {} }, chatOrdersRef: { current: {} }, readDisplayedPage: () => null,
  materializeLiveTurns: chat => chat,
  chatsRef: { current: [{ id: "stream-chat", items: [{ id: "stream", type: "streaming", clientTurnId: "turn-1", text: "" }] }] },
  applyRevisionedChatUpdate: (chat, _revision, updater) => ({ applied: true, chat: updater(chat) }),
  stripSupersededStreamingItems: items => items,
  cacheChatContextUsageFast: chat => chat,
  markChatsDirty: () => { mutatorPorts.dirty += 1; },
  setChats: chats => { mutatorPorts.savedSnapshot = chats; },
  dirty: 0,
  savedSnapshot: null,
};
const updateChatIfRevision = new Function(
  ...Object.keys(mutatorPorts),
  `${mutatorJs}\nreturn updateChatIfRevision;`,
)(...Object.values(mutatorPorts));
updateChatIfRevision("stream-chat", undefined, current => ({
  ...current,
  items: [{ ...current.items[0], text: `${current.items[0].text}first` }],
}));
const earlierRender = mutatorPorts.savedSnapshot;
updateChatIfRevision("stream-chat", undefined, current => ({
  ...current,
  items: [{ ...current.items[0], text: `${current.items[0].text}second` }],
}));
for (const effect of chatsOnlyEffects) {
  new Function("chatsRef", "chats", `(${effect})();`)(mutatorPorts.chatsRef, earlierRender);
}
assert.equal(mutatorPorts.chatsRef.current[0].items[0].text, "firstsecond", "rapid deltas must retain both mutations in the ref");
assert.equal(mutatorPorts.savedSnapshot[0].items[0].text, "firstsecond", "the persisted snapshot must read the mutation-owned ref");
assert.equal(mutatorPorts.dirty, 2);
const functions = [
  source.slice(source.indexOf("function isStableChatSaveRejection("), source.indexOf("type ChatStorageParams")),
  source.slice(source.indexOf("  function unchangedChatSaveFailure("), source.indexOf("  async function reconcileFetchedChatStorage(")),
  source.slice(source.indexOf("  async function saveWithOneReconcileRetryWithinStorageOperation("), source.indexOf("\n  useEffect(() => {", source.indexOf("  async function saveWithOneReconcileRetryWithinStorageOperation("))),
  source.slice(source.indexOf("  function enqueueChatSave("), source.indexOf("\n  function touchChat(", source.indexOf("  function enqueueChatSave("))),
].join("\n");
const js = ts.transpileModule(functions, { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText;
class ApiError extends Error { constructor(status) { super(`HTTP ${status}`); this.status = status; } }

function fixture(status, failures = 1) {
  const calls = { save: 0, fetch: 0, reconcile: 0 };
  const chatsRef = { current: [{ id: "unsaved-new-chat", items: [{ id: "user", type: "user", text: "Keep this" }] }] };
  const dirtyOwnersRef = { current: new Map([["unsaved-new-chat", 1]]) };
  const chatSaveFailuresRef = { current: new Map() };
  const pendingChatSaveRef = { current: null };
  const chatsSaveVersionRef = { current: 1 };
  const error = new ApiError(status);
  const ports = {
    dirtyOwnersRef, chatSaveFailuresRef, pendingChatSaveRef,
    ApiError, chatsSaveVersionRef, endpoint: "fixture",
    chatPersistenceBlockedRef: { current: false },
    chatBaselineFingerprintsRef: { current: {} },
    getChatById: id => chatsRef.current.find(chat => chat.id === id),
    prepareChatOwnerSave: async (chatId, saveVersion) => {
      pendingChatSaveRef.current = { chatId, saveVersion, endpoint: "fixture" };
    },
    settlePendingChatSave: async () => {
      const { chatId } = pendingChatSaveRef.current;
      pendingChatSaveRef.current = null;
      if (++calls.save <= failures) throw error;
      dirtyOwnersRef.current.delete(chatId);
      chatSaveFailuresRef.current.delete(chatId);
    },
    recordChatSaveFailure: (chatId, version, cause) => chatSaveFailuresRef.current.set(chatId, { endpoint: "fixture", version, cause }),
    refreshChatStorageError: () => {},
    collectChatStorageProjectPaths: () => [],
    enqueueChatStorageOperation: fn => fn(),
    fetchLoadedChatSnapshot: async () => { calls.fetch++; return {}; },
    reconcileFetchedChatStorage: async () => { calls.reconcile++; return { status: "ready" }; },
  };
  const { save, retry } = new Function(...Object.keys(ports), js + `
    return { save: persistChatsNow, retry: () => saveWithOneReconcileRetryWithinStorageOperation([...dirtyOwnersRef.current.keys()], true, true) };
  `)(...Object.values(ports));
  return { save, retry, calls, chatsRef, dirtyOwnersRef, error };
}
for (const status of [422, 413, 500, 0]) {
  const f = fixture(status);
  await assert.rejects(f.save(), error => error === f.error);
  assert.deepEqual(f.calls, { save: 1, fetch: 0, reconcile: 0 }, "non-conflict errors must not setChats via reconcile and restart debounce");
  assert.equal(f.dirtyOwnersRef.current.size, 1);
  assert.equal(f.chatsRef.current[0].id, "unsaved-new-chat");
  await f.retry(); // Only the explicit retry bypasses a stable rejection.
  assert.equal(f.calls.save, 2);
  assert.equal(f.dirtyOwnersRef.current.size, 0);
}
const conflict = fixture(409);
await conflict.save();
assert.deepEqual(conflict.calls, { save: 2, fetch: 1, reconcile: 1 });
const repeated = fixture(409, 2);
await assert.rejects(repeated.save());
assert.deepEqual(repeated.calls, { save: 2, fetch: 1, reconcile: 1 });
assert.equal(repeated.dirtyOwnersRef.current.size, 1);
console.log("chat save retry: ok");
