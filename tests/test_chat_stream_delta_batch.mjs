import assert from "node:assert/strict";
import { applyAgentRuntimeDeltaBatch } from "../src/lib/chat-streaming.ts";

const nowIso = "2026-12-04T10:00:00Z";
const event = (id, sequence) => ({ id, sequence, timestamp: nowIso, kind: "tool_result", payload: {} });
const update = (delta) => ({ delta: { clientTurnId: "live", ...delta }, nowIso });
const original = {
  id: "active", type: "streaming", clientTurnId: "live", phase: "receiving_response", text: "initial",
  timeline: Array.from({ length: 3386 }, (_, i) => event(String(i), i)),
};
const textOnly = applyAgentRuntimeDeltaBatch(original, [
  update({ textDelta: " A" }), update({ textDelta: " B" }),
]);
assert.equal(textOnly.text, "initial A B");
assert.equal(textOnly.timeline, original.timeline);

const revised = applyAgentRuntimeDeltaBatch(textOnly, [
  update({ timelineEvent: event("tail", 3390) }),
  update({ timelineEvent: event("3385", 3388) }),
  update({ timelineEvent: event("late", 3387) }),
  update({ timelineEvent: event("tail", 3386) }),
]);
assert.deepEqual(revised.timeline.slice(-3).map(e => e.id), ["tail", "late", "3385"]);
assert.equal(revised.timeline.length, original.timeline.length + 2);
assert.ok(original.timeline.slice(0, -1).every((e, i) => e === revised.timeline[i]));
assert.equal(original.timeline.at(-1).sequence, 3385);
for (const fork of [revised, revised]) {
  const published = applyAgentRuntimeDeltaBatch(fork, [
    update({ phase: "waiting_for_model" }), update({ textDelta: "new" }), update({ textDelta: " text" }),
  ]);
  assert.equal(published.text, "new text");
  assert.equal(published.timeline.at(-1).kind, "phase");
  assert.equal(fork.timeline.at(-1).id, "3385");
}
console.log("Indexed stream batches preserve order, text boundaries and prior snapshots.");
