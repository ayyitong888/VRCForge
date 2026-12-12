import assert from "node:assert/strict";
import { build } from "esbuild";

const bundle = await build({ entryPoints: ["src/lib/chat-thread.ts"], bundle: true, write: false, format: "esm", platform: "node" });
const { normalizeAgentItemTimeline, mergeConversationTimelineItems } = await import(`data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString("base64")}`);
const event = (id, sequence) => ({ id, sequence, timestamp: "2026-12-04T00:00:00Z", kind: "tool_result", payload: { actionId: id } });
const responseTimeline = [{ ...event("middle", 1), payload: { actionId: "legacy-inner", tool: "test-tool", status: "completed", summary: "Only the inner record retained this explanation" } }, event("old", 0), event("old", 0)];
const recovery = [{ sourceDigest: "digest", sourceEntries: [{ role: "user", text: "cold source" }] }];
const raw = { id: "agent", type: "agent", compactionRecovery: recovery, response: { clientTurnId: "turn", plan: {}, contextCompaction: { recovery }, timeline: responseTimeline }, timeline: [{ ...event("middle", 1), payload: { actionId: "outer-owner" } }, event("new", 2)] };
const original = structuredClone(raw);
const normalized = normalizeAgentItemTimeline(raw);
for (const item of [normalized, mergeConversationTimelineItems([raw])[0]]) {
  assert.deepEqual(item.timeline.map(event => event.id), ["old", "middle", "new"]);
  assert.deepEqual(item.timeline[1].payload, { ...responseTimeline[0].payload, actionId: "outer-owner" });
}
assert.deepEqual(raw, original);

assert.equal(normalized.response.timeline, undefined, "live agent state has no inner response timeline");
assert.deepEqual(normalized.timeline.map((item) => item.id), ["old", "middle", "new"]);
assert.equal(normalized.timeline[1].payload.actionId, "outer-owner", "outer owner wins over duplicate inner payload");
assert.equal(normalized.compactionRecovery, undefined, "cold recovery source entries are not kept in client state");
assert.equal(normalized.response.contextCompaction.recovery, undefined, "nested cold recovery source entries are not kept in client state");
assert.deepEqual(raw.response.timeline.map((item) => item.id), ["middle", "old", "old"], "raw input is not mutated");
assert.equal(normalized.timeline[1].id, "middle");
console.log("PASS agent timeline normalization keeps one outer client timeline and leaves raw input intact");

const ackBundle = await build({entryPoints: ["src/features/chat/history/use-chat-storage.ts"], bundle: true, write: false, platform: "browser", format: "esm"});
const {projectAcknowledgedColdRecovery} = await import(`data:text/javascript;base64,${Buffer.from(ackBundle.outputFiles[0].text).toString("base64")}`);
const prior = {type: "user", id: "prior", text: "earlier"};
const sent = {id: "chat", items: [prior, raw]};
const refs = [{chatId: "chat", itemId: raw.id}];
const ack = projectAcknowledgedColdRecovery(sent, sent, refs);
assert.equal(ack.items[0], prior);
assert.equal(ack.items[1].compactionRecovery, undefined);
assert.equal(projectAcknowledgedColdRecovery(ack, ack, refs), ack);
const edited = {...raw, compactionRecovery: [{sourceDigest: "new", sourceEntries: [{text: "new source"}]}]};
const newer = projectAcknowledgedColdRecovery({...sent, items: [prior, edited]}, sent, refs);
assert.equal(newer.items[1], edited, "a stale ACK cannot evict a newer recovery body");
