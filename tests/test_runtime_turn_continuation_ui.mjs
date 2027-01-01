import assert from "node:assert/strict";
import { deliveryPage, loadChatModules } from "./fixtures/chat-delivery.mjs";

const { runtimeContinuationDeliveryState } = await loadChatModules(
  'export { runtimeContinuationDeliveryState } from "./src/hooks/use-runtime-turn-continuation";',
);
const event = { sessionId: "session", clientTurnId: " client ", turnId: "backend-turn", continuationSource: "foreground_completed" };
const stored = (response) => [{ type: "agent", response }];
assert.equal(runtimeContinuationDeliveryState(event, stored({ sessionId: "session", clientTurnId: "client" })), "stored");
assert.equal(runtimeContinuationDeliveryState(event, stored({ session_id: "session", turn_id: "backend-turn" })), "stored");
assert.equal(runtimeContinuationDeliveryState(event, stored({ sessionId: "previous", clientTurnId: "client", turnId: "backend-turn" })), "append");
assert.equal(runtimeContinuationDeliveryState(event, stored({ sessionId: "session", clientTurnId: "different", turnId: "backend-turn" })), "append");
const retriedTurn = { type: "agent", completedAt: "2026-12-07T10:03:00Z",
  response: { sessionId: "session", clientTurnId: "client", turnId: "retry-turn", status: "failed" } };
assert.equal(runtimeContinuationDeliveryState({ ...event, completedAt: "2026-12-07T10:02:00Z" }, [retriedTurn]), "stale");
assert.equal(runtimeContinuationDeliveryState({ ...event, completedAt: "2026-12-07T10:04:00Z" }, [retriedTurn]), "replace-failed");
const parked = { sessionId: "session", clientTurnId: "client", turnId: "backend-turn", status: "parked",
  continuationSource: "question_answered", plan: { nextStep: "waiting_for_tool" } };
const stopped = { ...parked, continuationSource: "foreground_interrupted", status: "interrupted",
  dispatchStopped: true, plan: { nextStep: "interrupted" } };
assert.equal(runtimeContinuationDeliveryState(stopped, stored(parked)), "replace-stopped");
assert.equal(runtimeContinuationDeliveryState(stopped, stored(stopped)), "stored");
assert.equal(runtimeContinuationDeliveryState(parked, stored(stopped)), "stale");
assert.equal(runtimeContinuationDeliveryState(event, stored(stopped)), "stale");
assert.equal(runtimeContinuationDeliveryState(stopped, [retriedTurn]), "stale", "an older stop cannot replace a retry");
const child = { ...event, clientTurnId: "child", turnId: "child-turn", continuationSource: "sub_agent_finished",
  parentClientTurnId: "client", parentTurnId: "backend-turn" };
assert.equal(runtimeContinuationDeliveryState(child, stored(stopped)), "stale");
assert.equal(runtimeContinuationDeliveryState({ ...child, parentTurnId: "retry-turn" }, stored(stopped)), "append");

await deliveryPage(`
  import { useRuntimeTurnContinuationDelivery } from "./src/hooks/use-runtime-turn-continuation";
  import { fetchRuntimeContinuations } from "./src/lib/api/app";
  const chats = [{id:"visible", sessionId:"other", items:[]}, {id:"owner", sessionId:"session", items:[]}];
  const received = [];
  function Harness() {
    window.deliver = useRuntimeTurnContinuationDelivery({
      endpoint: location.origin, chats, appendToChat: (chatId, item) => received.push({chatId, item}),
    });
    return null;
  }
  render(<Harness/>);
  window.recover = async () => {
    const records = await fetchRuntimeContinuations(location.origin, new AbortController().signal);
    return { accepted: records.map(record => window.deliver(record)), received };
  };
`, async page => {
  const receipt = { ...event, schema: "vrcforge.runtime_turn_event.v1", status: "completed", plan: { nextStep: "done" } };
  const completedAt = "2026-12-07T10:04:00Z";
  const records = [receipt, receipt, { ...receipt, clientTurnId: "", turnId: "server-id",
    continuationSource: "sub_agent_finished", completedAt },
    { ...receipt, sessionId: "unknown" }, { ...receipt, continuationSource: "other" }];
  await page.route("**/api/app/runtime/continuations", route => route.fulfill({ json: records }));
  const { accepted, received } = await page.evaluate(() => window.recover());
  assert.deepEqual(accepted, [true, true, true, false, false]);
  assert.deepEqual(received.map(({chatId, item}) => [chatId, item.id, item.completedAt]), [
    ["owner", "runtime-reply-client", undefined], ["owner", "runtime-reply-server-id", completedAt],
  ]);
  assert.equal((await page.evaluate(() => window.recover())).received.length, 2);
});
console.log("runtime turn continuation UI contract passed");
