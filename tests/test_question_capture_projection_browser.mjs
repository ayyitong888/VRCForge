import assert from "node:assert/strict";
import { build } from "esbuild";
import fs from "node:fs/promises";
import path from "node:path";
import { pathToFileURL } from "node:url";

const root = process.cwd();
const temp = await fs.mkdtemp(path.join(root, "tests", ".question-capture-projection-"));
const bundle = path.join(temp, "projection.mjs");
await build({
  stdin: {
    contents: `export { capturePreviewsForQuestion } from ${JSON.stringify(path.join(root, "src/features/chat/questions/capture-previews.ts"))};`,
    resolveDir: root,
    sourcefile: "question-capture-entry.mjs",
  },
  outfile: bundle,
  bundle: true,
  format: "esm",
  platform: "node",
});

const { capturePreviewsForQuestion } = await import(pathToFileURL(bundle));
const uri = "vrcforge://scene-capture-preview/11111111-1111-4111-8111-111111111111?context=runtime%3Asession-a&revision=1&store=11111111111111111111111111111111";
const otherUri = "vrcforge://scene-capture-preview/22222222-2222-4222-8222-222222222222?context=runtime%3Asession-b&revision=1&store=22222222222222222222222222222222";
const capture = (resourceUri, angle) => ({
  id: `capture-${angle}`,
  sequence: 1,
  kind: "tool_result",
  payload: { captures: [{ angle, preview: { schema: "vrcforge.scene_capture_preview.v1", mimeType: "image/png", captureId: "capture", resourceUri } }] },
});
const agent = (clientTurnId, sessionId, timeline) => ({
  id: `agent-${clientTurnId}`,
  type: "agent",
  response: { ok: true, sessionId, session_id: sessionId, clientTurnId, turnId: clientTurnId, turn_id: clientTurnId, observe: {}, plan: { summary: "" }, timeline },
});

const current = { questionId: "new", originClientTurnId: "turn-new:question:q1", sessionId: "session-a" };
assert.deepEqual(capturePreviewsForQuestion(current, [
  agent("turn-new", "session-a", [capture(uri, "previous")]),
  agent(current.originClientTurnId, "session-a", [capture(uri, "front")]),
]), [
  { resourceUri: uri, label: "front", sessionId: "session-a" },
], "new visual checkpoints reuse their own approved capture resource");
assert.deepEqual(capturePreviewsForQuestion(current, [agent("turn-other", "session-a", [capture(otherUri, "back")])]), [], "unrelated turns never provide a latest-image fallback");
assert.deepEqual(capturePreviewsForQuestion(current, [agent("turn-new", "session-a", [capture(uri, "front")])]), [], "a continuation never borrows the parent's screenshots");
assert.deepEqual(capturePreviewsForQuestion(current, [agent(current.originClientTurnId, "session-a", [])]), [], "questions without a capture remain text-only");
assert.deepEqual(capturePreviewsForQuestion({ ...current, sessionId: "session-b" }, [agent(current.originClientTurnId, "session-a", [capture(uri, "front")])]), [], "same client turn in another session is rejected");
assert.deepEqual(capturePreviewsForQuestion(current, [agent(current.originClientTurnId, "session-a", [capture(otherUri, "front")])]), [], "foreign capture context is rejected");
const cited = { ...current, reviewedVisualActionIds: ["view"] };
const shot = (uri, action) => {
  const event = capture(uri, "front");
  event.payload.actionId = action;
  return event;
};
const laterUri = uri.replace("11111111-", "33333333-");
const original = agent(current.originClientTurnId, "session-a", [shot(uri, "diagnostic"), shot(laterUri, "view")]);
assert.deepEqual(capturePreviewsForQuestion(cited, [original]).map(x => x.resourceUri), [laterUri]);
original.response.timeline[0].payload.actionId = "view";
assert.deepEqual(capturePreviewsForQuestion(cited, [original]), [], "a repeated action alone cannot identify a historical capture");
const comparison = { ...cited, reviewedCaptures: [
  { resourceUri: uri, label: "before", clientTurnId: "earlier" },
  { resourceUri: laterUri, label: "after", clientTurnId: current.originClientTurnId },
] };
assert.deepEqual(capturePreviewsForQuestion(comparison, []), comparison.reviewedCaptures.map(c => ({ ...c, sessionId: current.sessionId })),
  "explicit comparison uses both owning turns without loading their timelines into the question");
const childUri = uri.replace("session-a", "sub-session-task-1");
const childReview = { ...current, reviewedCaptures: [
  { resourceUri: childUri, label: "child front", clientTurnId: "sub_task_1", sessionId: "sub-session-task-1" },
] };
assert.deepEqual(capturePreviewsForQuestion(childReview, []), [{
  resourceUri: childUri, label: "child front", clientTurnId: "sub_task_1", sessionId: "sub-session-task-1",
}], "reviewed child captures retain their source session and task owner");
const resource = new URL(uri);
resource.searchParams.set("projectStore", "b".repeat(32));
resource.searchParams.sort();
const withUri = resourceUri => capturePreviewsForQuestion({ ...current, reviewedCaptures: [
  { resourceUri, label: "front", clientTurnId: "owner" },
] });
assert.equal(withUri(resource.href)[0].resourceUri, resource.href, "query ordering does not alter the signed resource reference");
for (const invalid of [uri + "&context=runtime%3Asession-a", uri + "&extra=x", uri + "#bad",
    uri.replace("revision=1", "revision=0"), uri.replace("store=", "store=wrong"), uri.replace("://", "://user@")]) {
  assert.deepEqual(withUri(invalid), [], "invalid image credentials or parameters are never displayed");
}
assert.deepEqual(capturePreviewsForQuestion({ ...current, reviewedCaptures: [
  { ...childReview.reviewedCaptures[0], sessionId: current.sessionId },
] }, []), [], "capture session must match the runtime session encoded in its URI");
assert.deepEqual(capturePreviewsForQuestion({ ...current, reviewedCaptures: [
  { resourceUri: childUri, label: "child front", clientTurnId: "sub_task_1" },
] }, []), [], "missing source session keeps the parent session and rejects a child URI");
await fs.rm(temp, { recursive: true, force: true });
console.log("question capture projection: new/old turn binding, no-image fallback, and cross-session isolation passed");
