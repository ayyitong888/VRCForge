import assert from "node:assert/strict";
import { build } from "esbuild";
import { mockIPC, clearMocks } from "@tauri-apps/api/mocks";

const bundle = await build({
  entryPoints: ["src/lib/api/session-handoff.ts"], bundle: true, write: false, format: "esm", platform: "node",
});
const api = await import(`data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].contents).toString("base64")}`);
const endpoint = "https://fixture.invalid";
const id = "handoff/A+B";
const chatId = "chat + 甲 & #";
const clientTurnId = "turn / β + & ?";
const body = { sourceChatId: "origin", targetChatId: chatId, payload: { goal: "Continue here" } };
const result = { ok: true, context: { contextId: "delivery", clientTurnId } };
const actions = ["deliver", "accept", "dismiss", "cancel", "pause", "resume"];
const calls = [];
const original = { window: globalThis.window, fetch: globalThis.fetch };
globalThis.window = { setTimeout, clearTimeout };
globalThis.fetch = async (url, init) => {
  calls.push([init.method, url, init.body && JSON.parse(init.body)]);
  return Response.json(result);
};

async function exerciseHandoff() {
  await api.sendSessionHandoff(endpoint, body);
  for (const action of actions) await api.actOnSessionHandoff(endpoint, id, action);
  assert.deepEqual(await api.consumeSessionHandoffContext(endpoint, chatId, clientTurnId), result);
}

try {
  await exerciseHandoff();
  const base = endpoint + "/api/app/session-handoff/";
  assert.deepEqual(calls, [
    ["POST", base + "send", body],
    ...actions.map((action) => ["POST", base + encodeURIComponent(id) + "/" + action, undefined]),
    ["POST", base + "consume?chatId=" + encodeURIComponent(chatId) + "&clientTurnId=" + encodeURIComponent(clientTurnId), undefined],
  ]);
  calls.length = 0;
  mockIPC((command, args) => { calls.push([command, args]); return result; });
  await exerciseHandoff();
  assert.deepEqual(calls, [
    ["session_handoff_action", { request: { handoffId: "send", action: "send", body, timeoutMs: 60000 } }],
    ...actions.map((action) => ["session_handoff_action", { request: { handoffId: id, action, timeoutMs: 60000 } }]),
    ["consume_session_handoff_context", { request: { chatId, clientTurnId, timeoutMs: 60000 } }],
  ]);
} finally {
  clearMocks();
  Object.assign(globalThis, original);
}
console.log("PASS: HTTP and desktop handoff requests preserve the independent chat and turn IDs.");
