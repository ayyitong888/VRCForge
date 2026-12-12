import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import ts from "typescript";

const sourceText = await readFile(new URL("../src/hooks/use-session-handoff.ts", import.meta.url), "utf8");
const source = ts.createSourceFile("use-session-handoff.ts", sourceText, ts.ScriptTarget.Latest, true);
const hookDeclaration = source.statements.find((node) => ts.isFunctionDeclaration(node) && node.name?.text === "useSessionHandoff");
assert(hookDeclaration, "the session handoff owner must expose one useSessionHandoff entry");
const hookText = hookDeclaration.getText(source).replace("export ", "");
const compiled = ts.transpileModule(hookText, { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText;
let resolveAction;
const apiCalls = [];
const updates = [];
const releasedIds = [];
const savedChats = [];
const navigationAttempts = [];
const original = { id: "card-1", handoffId: "handoff-AB", type: "handoff_card", status: "pending_review" };
const chats = [
  { id: "chat-B", projectPath: "C:/p", title: "B", items: [] },
  { id: "chat-D", projectPath: "c:/p", title: "D", items: [] },
  { id: "chat-X", projectPath: "C:/other", title: "X", items: [] },
];
const owner = {
  activeChatId: "chat-B",
  displayChat: { id: "chat-B", projectPath: "C:/p", items: [original] },
  closeSend: () => assert.fail("a late receipt must not close another chat’s form"),
  getChatById: (id) => chats.find((chat) => chat.id === id),
  loadChatOwner: async (chatId) => ({ id: chatId }),
  readReleasedChatItems: async (_chatId, ids) => { releasedIds.push(...ids); return [original]; },
  projectItems: [{ path: "C:/p", name: "Project" }],
  persistChatsNow: async (chatId) => { savedChats.push(chatId); },
  openCreatedConversation: async (chatId, navigationOnly, mayNavigate) => {
    navigationAttempts.push({ chatId, navigationOnly, mayNavigate: mayNavigate() });
  },
  reportChatSaveError: (error) => { throw error; },
  sidebarChats: chats,
  titleFallback: "Session",
  updateChat: (chatId, update) => updates.push({ chatId, update }),
};
const useState = (value) => [value, () => {}];
const sourceChatRef = { current: "" };
const useRef = (value) => { sourceChatRef.current = value; return sourceChatRef; };
const useCallback = (callback) => callback;
const useMemo = (callback) => callback();
const actOnSessionHandoff = (endpoint, id, action) => {
  apiCalls.push({ endpoint, id, action });
  return new Promise((resolve) => { resolveAction = resolve; });
};
const replyToSessionHandoff = () => {};
const invoke = new Function(
  "useCallback", "useMemo", "useRef", "useState", "actOnSessionHandoff", "replyToSessionHandoff", "normalizeProjectPathKey", "shortPath",
  `${compiled}; return useSessionHandoff;`,
);
const useSessionHandoff = invoke(useCallback, useMemo, useRef, useState, actOnSessionHandoff, replyToSessionHandoff, (value) => value.toLowerCase().replaceAll("\\\\", "/"), (value) => value);
const handoff = useSessionHandoff("http://fixture", owner);
assert.deepEqual(handoff.targetChats.map(({ id }) => id), ["chat-D"], "targets stay within the source project and exclude the source chat");
assert.deepEqual(handoff.targetProjects, [{ path: "C:/p", title: "Project" }]);
await handoff.beforeSend("chat-B");
assert.deepEqual(savedChats, ["chat-B"], "new-chat handoff saves its source before sending");
const pending = handoff.accept("handoff-AB");
owner.activeChatId = "chat-C";
useSessionHandoff("http://fixture", owner);
handoff.onCreated("created-chat", "chat-B");
resolveAction({ ok: true });
await pending;
assert.deepEqual(apiCalls, [{ endpoint: "http://fixture", id: "handoff-AB", action: "accept" }]);
assert.equal(updates.length, 1);
assert.equal(updates[0].chatId, "chat-B", "a late receipt updates the chat that owned the card when clicked");
assert.deepEqual(releasedIds, ["card-1"], "released-card restoration looks up the item's ID, not the handoff ID");
assert.deepEqual(navigationAttempts, [{ chatId: "created-chat", navigationOnly: false, mayNavigate: false }],
  "a handoff opened from B cannot navigate away from C after its receipt arrives");
assert.deepEqual(updates[0].update({ items: [] }).items, [{ ...original, status: "materialized" }]);
assert.deepEqual(updates[0].update({ items: [original, { id: "unrelated", type: "user" }] }).items, [
  { ...original, status: "materialized" }, { id: "unrelated", type: "user" },
]);
console.log("PASS: delayed handoff receipt updates only its original card and target choices stay scoped.");
