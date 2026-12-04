import assert from "node:assert/strict";
import { build } from "esbuild";

const bundle = async (entryPoint) => {
  const built = await build({ entryPoints: [entryPoint], bundle: true, write: false, platform: "node", format: "esm" });
  return import(`data:text/javascript;base64,${Buffer.from(built.outputFiles[0].text).toString("base64")}`);
};
const delta = await bundle("src/lib/chat-storage-delta.ts");
const reconcile = await bundle("src/lib/chat-storage-reconcile.ts");

const eventCount = 3386;
const chats = [{
  id: "chat",
  title: "chat",
  items: Array.from({ length: 79 }, (_, itemIndex) => ({
      id: `item-${itemIndex}`,
      type: itemIndex % 2 ? "agent" : "user",
      text: `event ${itemIndex}`,
      timeline: Array.from({ length: itemIndex === 0 ? 3386 - 78 : 1 }, (_, eventIndex) => ({
        eventId: `${itemIndex}-${eventIndex}`, value: `value-${itemIndex}-${eventIndex}`,
      })),
    })),
}];
const baseline = reconcile.snapshotChatFingerprints(chats);
const untouched = baseline.chat;
const untouchedItem = untouched.items[0];
const target = baseline.chat;
const targetItem = target.items[0];
const submitted = structuredClone(chats[0]);
submitted.title = "updated";
submitted.items[0].timeline[0].value = "changed";
const shape = (value) => value && typeof value === "object" && !Array.isArray(value)
  ? Object.fromEntries(Object.entries(value).filter(([key]) => key !== "items").map(([key, child]) => [key, shape(child)])) : true;
const metadataOnly = structuredClone(chats[0]);
metadataOnly.title = "metadata-only";
metadataOnly.newMetadata = { nested: { value: "new" } };
const metadataPatch = delta.buildChatStoragePatches([metadataOnly], baseline, { chat: "a".repeat(64) }, { chat: shape(target) }).chat;
const metadataAck = delta.buildChatStorageAcknowledgedBaseline(target, metadataOnly, metadataPatch);
assert.equal(metadataAck.title, "metadata-only");
assert.equal(metadataAck.items, target.items, "metadata-only ACK reuses the entire frozen item array");
assert(metadataAck.items.every((item, index) => item === target.items[index]), "metadata-only ACK reuses every item");
assert.equal(metadataAck.items[0].timeline, target.items[0].timeline, "metadata key addition does not clone timeline");
assert.equal(metadataAck.items[0].timeline[1], target.items[0].timeline[1], "metadata key addition preserves event references");
const appended = structuredClone(chats[0]);
appended.items[0].timeline.push({ eventId: "append", value: "append" });
const appendPatch = delta.buildChatStoragePatches([appended], baseline, { chat: "a".repeat(64) }, { chat: shape(target) }).chat;
const appendAck = delta.buildChatStorageAcknowledgedBaseline(target, appended, appendPatch);
assert.equal(appendAck.items[0].timeline.length, 3309);
assert.equal(appendAck.items[0].timeline[0], target.items[0].timeline[0], "timeline append preserves old event references");
assert.equal(appendAck.items[0].timeline[3307], target.items[0].timeline[3307], "timeline append preserves the last old event");
const shortened = structuredClone(chats[0]);
shortened.items[0].timeline = shortened.items[0].timeline.slice(0, 3307);
const shortenPatch = delta.buildChatStoragePatches([shortened], baseline, { chat: "a".repeat(64) }, { chat: shape(target) }).chat;
const shortenAck = delta.buildChatStorageAcknowledgedBaseline(target, shortened, shortenPatch);
assert.equal(shortenAck.items[0].timeline.length, 3307);
assert.notEqual(shortenAck.items[0].timeline, target.items[0].timeline, "timeline shortening creates a new array");
assert.equal(shortenAck.items[0].timeline[3306], target.items[0].timeline[3306], "timeline shortening preserves the prefix references");
const patch = delta.buildChatStoragePatches([submitted], baseline, { chat: "a".repeat(64) }, { chat: shape(target) }).chat;
const acknowledged = delta.buildChatStorageAcknowledgedBaseline(target, submitted, patch);

assert.equal(acknowledged.title, "updated");
assert.equal(acknowledged.items.length, 79, "all submitted item order is retained at the ACK boundary");
assert.notEqual(acknowledged, target);
assert.notEqual(acknowledged.items, target.items);
assert.notEqual(acknowledged.items[0], targetItem);
assert.ok(acknowledged.items.slice(1).every((item, index) => item === target.items[index + 1]), "all 78 untouched items are shared");
assert.equal(acknowledged.items[0].timeline.length, 3308);
assert.notEqual(acknowledged.items[0].timeline[0], targetItem.timeline[0]);
assert.equal(acknowledged.items[0].timeline[1], targetItem.timeline[1], "unchanged timeline events are shared");
for (const [itemIndex, item] of acknowledged.items.entries()) {
  for (const [eventIndex, event] of item.timeline.entries()) {
    assert.equal(event === target.items[itemIndex].timeline[eventIndex], itemIndex !== 0 || eventIndex !== 0);
  }
}
submitted.items[0].timeline[0].value = "later edit";
assert.equal(acknowledged.items[0].timeline[0].value, "changed", "inflight edits do not change the accepted baseline");
assert.equal(baseline.chat.title, "chat", "old baseline remains unchanged");
assert.equal(baseline.chat.items[0].timeline[0].value, "value-0-0");
assert.equal(baseline.chat, untouched, "the original chat baseline remains available");
assert.equal(baseline.chat.items[0], untouchedItem, "unchanged item remains shared with original baseline");
assert(Object.isFrozen(acknowledged) && Object.isFrozen(acknowledged.items[0].timeline[0]), "ACK baseline is deeply immutable");
console.log(`PASS ACK structural sharing: 1 chat, 79 items, ${eventCount} timeline events`);
