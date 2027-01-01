import assert from "node:assert/strict";
import { settleTerminalSteerDelivery } from "../src/lib/chat-steer-delivery.ts";
import { deliveryPage, runController, startRun } from "./fixtures/chat-delivery.mjs";

await deliveryPage(runController, async page => {
  const parent = await startRun(page);
  await page.route("**/api/app/agent/runs/queue", route => {
    const id = route.request().postDataJSON().clientTurnId;
    if (id === "lost") return route.abort();
    if (id === "denied") return route.fulfill({ json: { ok: true, accepted: false } });
    return route.fulfill({ json: { ok: true, accepted: true, mode: "steer" } });
  });
  await page.evaluate(() => { window.failSave = true; });
  assert.equal(await page.evaluate(() => window.submit("guide")), "steered");
  await page.evaluate(() => { window.failSave = false; });
  const failed = await page.evaluate(() => window.events.filter(e => e.stage === "persist_rejected"));
  assert.deepEqual(failed.map(e => e.clientTurnId), ["guide"], "admission survives a failed transcript save");
  await parent.fulfill({ status: 400, json: { detail: "invalid request" } });
  assert.equal(await page.evaluate(() => window.run), "failed");
  const item = await page.evaluate(() => window.chat.items.find(i => i.clientTurnId === "guide"));
  assert.equal(item.queueStatus, "delivery_unverified");
  assert.equal(item.queueEnvelope.sessionId, "session");
  assert.equal(item.text, "input guide");

  // Failed RPC and explicit refusal carry different retry semantics.
  for (const [id, stage, status] of [["lost", "rpc_failed", "delivery_unverified"], ["denied", "rpc_rejected", "paused"]]) {
    await page.evaluate(() => window.mountController([{
      type: "streaming", id: "continuation", text: "", clientTurnId: "target",
    }]));
    assert.equal(await page.evaluate(id => window.submit(id), id), "queued");
    const state = await page.evaluate(id => ({
      stages: window.events.filter(e => e.clientTurnId === id).map(e => e.stage),
      status: window.chat.items.find(i => i.clientTurnId === id)?.queueStatus,
    }), id);
    assert.ok(state.stages.includes(stage));
    assert.equal(state.status, status);
  }
});

const failedSessionId = "session-turn-1792380605669-1d17324ffaf8b8";
const originalSteerTurnId = "turn-1792391617440-980e0e15a65b58";
const persistedUserItem = {
  id: "user-turn-1792391617440-980e0e15a65b58",
  type: "user",
  text: "Unity Console 里有报错，先看一下具体错误，确认是不是这次操作引起的，再继续。",
  clientTurnId: originalSteerTurnId,
  queueStatus: "steering",
  queueEnvelope: { sessionId: failedSessionId },
};
const unrelatedSteer = {
  id: "user-unrelated-steer",
  type: "user",
  clientTurnId: "turn-unrelated",
  queueStatus: "steering",
};
const intents = new Map([
  [originalSteerTurnId, { chatId: "chat-sample-session", sessionId: failedSessionId }],
  ["turn-other-chat", { chatId: "chat-other", sessionId: failedSessionId }],
]);

const replay = settleTerminalSteerDelivery(
  [persistedUserItem, unrelatedSteer],
  intents,
  { chatId: "chat-sample-session", sessionId: failedSessionId },
);

assert.deepEqual(replay.settledIds, [originalSteerTurnId]);
assert.equal(replay.items[0].queueStatus, "delivery_unverified");
assert.equal(replay.items[0].queueEnvelope.sessionId, failedSessionId, "retain the immutable context for an explicit user retry");
assert.equal(replay.items[1].queueStatus, "steering", "do not change another chat's pending input");
assert.equal(intents.has(originalSteerTurnId), false, "terminal failure must release the in-memory pending intent");
assert.equal(intents.has("turn-other-chat"), true, "terminal failure must retain other chat intents");

console.log("terminal failed-run steer recovery replay: ok");
