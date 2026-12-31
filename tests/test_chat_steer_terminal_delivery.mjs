import assert from "node:assert/strict";
import { build } from "esbuild";

const { outputFiles } = await build({
  stdin: {
    contents: 'export * from "./src/features/chat/turns/turn-receipt"; export * from "./src/features/chat/turns/steer-queue";',
    resolveDir: process.cwd(),
  },
  format: "esm", platform: "node", bundle: true, write: false,
});
const { classifySteerReceipt, applyRuntimeResponseToChat, settleSteerQueue, orderQueuedTurns } =
  await import("data:text/javascript;base64," + Buffer.from(outputFiles[0].contents).toString("base64"));
const restored = [
  { id: "separate", chatId: "other", queueSequence: 9 },
  { id: "unconfirmed", chatId: "a", queueStatus: "delivery_unverified" },
  { id: "later", chatId: "a", queueSequence: 3 }, { id: "earlier", chatId: "a", queueSequence: 2 },
];
orderQueuedTurns(restored);
assert.deepEqual(restored.map(t => t.id), ["separate", "unconfirmed", "earlier", "later"],
  "another chat's server sequence cannot move an item ahead of an unresolved submission");
const intents = new Map(["consumed", "deferred", "busy", "unknown", "other"].map(id =>
  [id, { id, chatId: id === "other" ? "b" : "a", sessionId: "session" }]));
const response = {
  turnId: "receipt", clientTurnId: "input", sessionId: "session", plan: { reply: "ok", nextStep: "done" },
  consumedSteerInputIds: ["consumed"],
  deferredSteerFollowups: [{ inputId: "deferred", queueId: "queue", sequence: 4 }],
  deferredSteerFollowupOutcomes: [{ inputId: "busy", status: "waiting_for_resources" }],
};
const steer = classifySteerReceipt(response, intents, "a", "session");
assert.deepEqual([...steer.terminalUnverifiedSteerInputIds], ["unknown"]);
const chat = { sessionId: "session", items: Array.from(intents.keys(), id =>
  ({ id, type: "user", clientTurnId: id, text: id, queueStatus: "steering" })) };
const queue = [];
assert.equal(settleSteerQueue(steer, intents, queue), true);
assert.deepEqual([...intents.keys()], ["other"], "the terminal receipt retires this chat's intents only");
assert.deepEqual(queue.map(turn => [turn.id, turn.queueStatus]), [["deferred", "queued"], ["busy", "waiting_for_resources"]]);
assert.equal(settleSteerQueue(steer, intents, queue), false, "a replay cannot requeue or resend a settled input");
const { chat: updated } = applyRuntimeResponseToChat(chat, {
  turn: { id: "input" }, response, responseTurnId: "receipt", startedAt: 0, elapsedSeconds: 1,
  request: { chatSessionId: "session" }, steer, touchChat: value => value, t: key => key,
});
assert.deepEqual(updated.items.filter(item => item.type === "user").map(item => [item.id, item.queueStatus]), [
  ["consumed", undefined], ["deferred", "queued"], ["busy", "waiting_for_resources"],
  ["unknown", "delivery_unverified"], ["other", "steering"],
]);
assert.equal(updated.items.find(item => item.id === "deferred").queueEnvelope.queueId, "queue");
console.log("terminal steer delivery contract: ok");
