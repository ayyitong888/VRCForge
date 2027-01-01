import assert from "node:assert/strict";
import { createSteerDeliveryTrace } from "../src/lib/chat-steer-delivery.ts";
import { deliveryPage, runController, startRun } from "./fixtures/chat-delivery.mjs";

await deliveryPage(runController + `
  import { readLocalChatInputs } from "./src/lib/chat-local-inputs";
  window.inputs = () => readLocalChatInputs(location.origin);
  // Observe the real transaction, including its completion before the first fetch.
  const transaction = IDBDatabase.prototype.transaction;
  IDBDatabase.prototype.transaction = function(...args) {
    const tx = transaction.apply(this, args);
    if (args[1] === "readwrite") tx.addEventListener("complete", () => {
      window.events.push({ stage: "committed", clientTurnId: tx.inputId });
    });
    return tx;
  };
  const put = IDBObjectStore.prototype.put;
  IDBObjectStore.prototype.put = function(value, ...args) {
    this.transaction.inputId = value.item?.clientTurnId;
    return put.call(this, value, ...args);
  };
`, async page => {
  const parent = await startRun(page);
  assert.deepEqual(await page.evaluate(() => window.events.map(e => e.stage)), ["submit_received", "submit_direct", "committed"]);
  const writes = [];
  const first = Promise.withResolvers();
  await page.route("**/api/app/agent/runs/queue", async route => {
    const body = route.request().postDataJSON();
    writes.push(body);
    if (body.clientTurnId === "one") await first.promise;
    await route.fulfill({ json: { ok: true, accepted: true, mode: "steer" } });
  });
  await page.evaluate(() => {
    window.first = window.submit("one");
    window.second = window.submit("two");
    window.duplicate = window.submit("two");
  });
  await page.waitForFunction(() => window.events.some(e => e.clientTurnId === "two" && e.stage === "committed"));
  const saved = await page.evaluate(() => window.inputs());
  assert.deepEqual(saved.sort((a,b) => a.itemIndex - b.itemIndex).map(r => [r.owner.id, r.owner.sessionId, r.item.text]),
    ["parent", "one", "two"].map(id => ["owner", "session", "input " + id]));
  assert.equal(writes.some(r => r.clientTurnId === "two"), false);
  first.resolve();
  assert.deepEqual(await page.evaluate(() => Promise.all([window.first, window.second])), ["steered", "steered"]);
  assert.deepEqual(writes.map(r => [r.chatId, r.sessionId, r.clientTurnId, r.targetClientTurnId, r.message]),
    ["one", "two"].map(id => ["owner", "session", id, "parent", "input " + id]));
  const events = await page.evaluate(() => window.events);
  assert.equal(await page.evaluate(() => window.duplicate), "queued");
  assert.equal(events.filter(e => e.stage === "reservation_rejected").length, 1);
  for (const id of ["one", "two"]) {
    const trace = events.filter(e => e.clientTurnId === id);
    if (id === "two") assert.deepEqual(trace.splice(4, 2).map(e => e.stage), ["submit_received", "reservation_rejected"]);
    assert.deepEqual(trace.map(e => e.stage), [
      "submit_received", "reservation_acquired", "steer_context_resolved", "dispatch_wait_started",
      "committed", "dispatch_wait_resolved", "rpc_started", "rpc_ack", "persist_started", "persist_resolved",
    ]);
    assert.ok(trace.some(e => e.stage === "rpc_ack" && e.targetClientTurnId === "parent" && e.accepted));
    for (const event of trace.filter(e => e.stage !== "committed")) {
      assert.ok(Number.isFinite(event.elapsedMs) && event.elapsedMs >= 0);
      assert.ok(!("message" in event || "body" in event));
    }
  }
  assert.deepEqual(events.filter(e => ["rpc_started", "rpc_ack"].includes(e.stage)).map(e => e.clientTurnId),
    ["one", "one", "two", "two"]);
  const statuses = () => page.evaluate(() => window.chat.items.filter(i => i.type === "user" && i.clientTurnId !== "parent")
    .map(i => [i.clientTurnId, i.queueStatus ?? null]));
  assert.deepEqual(await statuses(), [["one", "steering"], ["two", "steering"]]);
  await parent.fulfill({ json: { ok: true, sessionId: "session", clientTurnId: "parent", turnId: "run",
    status: "completed", plan: { nextStep: "done" }, consumedSteerInputIds: ["one"] } });
  await page.evaluate(() => window.run);
  assert.deepEqual(await statuses(), [["one", null], ["two", "delivery_unverified"]]);

  // A late follow-up receipt must restart the idle lane without another Enter.
  const nextParent = await startRun(page, "next-parent");
  const admission = Promise.withResolvers();
  await page.route("**/api/app/agent/runs/queue", route => { admission.resolve(route); });
  await Promise.all([
    page.waitForRequest("**/api/app/agent/runs/queue"),
    page.evaluate(() => { window.follow = window.submit("follow"); }),
  ]);
  const pending = await admission.promise;
  await nextParent.fulfill({ json: { ok:true, sessionId:"session", clientTurnId:"next-parent", turnId:"another",
    status:"completed", plan:{nextStep:"done"} } });
  await page.evaluate(() => window.run);
  const dispatched = page.waitForRequest("**/api/app/agent/message");
  await page.route("**/api/app/agent/message", route => route.fulfill({ json: {
    ok:true, sessionId:"session", clientTurnId:"follow", turnId:"last", startedAt:new Date().toISOString(),
    status:"completed", plan:{nextStep:"done"},
  }}));
  await pending.fulfill({json:{ok:true,accepted:true,mode:"followup",queueId:"queue-follow",sequence:1}});
  assert.equal(await page.evaluate(() => window.follow), "queued");
  const sent = (await dispatched).postDataJSON();
  assert.equal(sent.clientTurnId, "follow");
  assert.equal(sent.followupQueueId, "queue-follow");
  assert.ok(!sent.history.some(entry => entry.text === "input follow"));
  await page.waitForFunction(() => window.chat.items.some(item => item.id === "last"));
});

const throwingTrace = createSteerDeliveryTrace(() => { throw new Error("diagnostics are isolated"); }, {
  chatId: "chat-safe-id", clientTurnId: "turn-safe-id",
});
assert.doesNotThrow(() => throwingTrace("persist_started"));
console.log("steer delivery trace: committed, dispatched in order, consumption confirmed separately");
