import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { resolve } from "node:path";
import { build } from "esbuild";
const bundle = await build({
  stdin: {
    contents: 'export * from "./src/lib/chat-streaming"; export { mergeRuntimeTimelines } from "./src/lib/chat-timeline-presentation";',
    resolveDir: resolve(import.meta.dirname, ".."),
  },
  bundle: true, format: "esm", platform: "node", write: false,
});
const { visibleParts, normalizeAgentRuntimePhase, normalizeAgentRuntimeTimelineEvent, applyAgentRuntimeDeltaToStreamingItem, mergeRuntimeTimelines } =
  await import("data:text/javascript;base64," + Buffer.from(bundle.outputFiles[0].contents).toString("base64"));
import { RuntimeQueueArbitrator, takeNextRunnableQueuedTurn } from "../src/lib/runtime-queue-arbitration.ts";

const root = resolve(import.meta.dirname, "..");
const read = (path) => readFile(resolve(root, path), "utf8");
const [app, workspace, card, composer, projection, streaming, runController, capture, timeline, chatThread, timelinePresentation, queue, delivery] = await Promise.all([
  read("src/App.tsx"),
  read("src/components/chat/chat-history.tsx"),
  read("src/components/chat/conversation-card.tsx"),
  read("src/components/chat/composer.tsx"),
  read("src/lib/conversation-utils.ts"),
  read("src/lib/chat-streaming.ts"),
  read("src/features/chat/turns/use-chat-run-controller.ts"),
  read("src/lib/path-to-skill-context.ts"),
  read("src/components/chat/conversation-timeline.tsx"),
  read("src/lib/chat-thread.ts"),
  read("src/lib/chat-timeline-presentation.ts"),
  read("src/components/chat/pending-queue.tsx"),
  read("src/components/chat/chat-input-dock.tsx"),
]);

const receipt = await read("src/features/chat/turns/turn-receipt.ts");
const request = await read("src/features/chat/turns/prepare-turn-request.ts");
const userBranch = card.slice(card.indexOf('if (item.type === "user")'), card.indexOf('if (item.type === "question_answer")'));
const streamingBranch = card.slice(card.indexOf("const streamingRows = isStreaming"), card.indexOf("{[...unplacedQuestions].map", card.indexOf("const streamingRows = isStreaming")));
const streamingStatus = card.slice(card.indexOf("function StreamingPhaseStatus"), card.indexOf("function currentStreamingOperation"));

assert.match(userBranch, /onCopy=\{onCopyItem \? \(\) => onCopyItem\(\{ \.\.\.item, text \}\) : undefined\}/, "every durable user message must expose copy");
assert.match(projection, /if \(item\.type === "user" \|\| \(item\.type === "system_trigger"[\s\S]*return item\.text/);
assert.match(userBranch, /relative flex min-w-0 max-w-\[78%\] flex-col gap-1\.5", humanUser \? "items-end"/);

assert.match(composer, /queueAllowed/);
assert.match(composer, /data-composer-primary-action=\{primaryAction\}/);
assert.match(composer, /data-composer-queue=\{primaryAction === "queue"/);
assert.match(composer, /primaryAction === "stop" \? onStop : undefined/);
assert.match(composer, /primaryAction === "stop" \? "button" : "submit"/);
assert.match(composer, /primaryAction === "stop" \? stopDisabled : !canSubmit/);
assert.match(composer, /ArrowUp/);
assert.match(composer, /fill-current/);
assert.doesNotMatch(streamingStatus, /Loader2|animate-spin/, "the duplicate streaming spinner is removed while the real phase label remains");
assert.match(delivery, /queueAllowed: \(Boolean\(foreground\) \|\| pendingParentWork\) && !foreground\?\.stopRequested/, "foreground and question-continuation runs allow durable Enter queues; compaction alone and stopping runs do not");

assert.match(streaming, /export type AgentRuntimePhase/);
assert.match(streaming, /normalizeAgentRuntimePhase/);
assert.match(runController, /normalizeAgentRuntimePhase\(delta\.phase\)/);
assert.match(runController, /normalizeAgentRuntimeTimelineEvent\(delta\.timelineEvent\)/);
assert.match(runController, /admitted && !lane\.stopping && !lane\.sending && nextQueueTurn\(visibleOwnerChatId\) === durableTurn/, "queue fallback must self-drain if run ends after settlement but before enqueue");
const live = applyAgentRuntimeDeltaToStreamingItem({ type: "streaming", text: "", clientTurnId: "t" }, { textDelta: "reply" });
assert.equal(live.phase, "receiving_response");
assert.doesNotMatch(runController, /delta\.label/);
assert.match(streamingBranch, /StreamingPhaseStatus/);
assert.match(card, /function StreamingPhaseStatus/);
assert.match(card, /Loader2/);
assert.match(card, /streamingPhaseLabel/);
assert.match(streamingBranch, /data-vrcforge-live-runtime-timeline/);
assert.match(
  streamingBranch,
  /buildDurableTimelineRows\(item\.timeline(?:,[\s\S]*?)?\)/,
  "safe tool events must appear while the turn is still running",
);
assert.equal(applyAgentRuntimeDeltaToStreamingItem(live, { phase: "waiting_for_model" }).text, "",
  "a new model pass clears the previous reply");
assert.ok(streamingBranch.includes("<LiveReply ") && streamingBranch.indexOf("StreamingPhaseStatus") > streamingBranch.indexOf("<LiveReply "), "phase status must render after the optional text block, independently of whether text exists");
for (const regime of ["raw", "summary", "opaque"]) {
  const part = { itemId: "r1", regime, delta: "visible fragment", signature: "private" };
  const stream = applyAgentRuntimeDeltaToStreamingItem(live, { reasoningDelta: part });
  assert.equal(visibleParts(stream)?.[0]?.summary, regime === "opaque" ? undefined : part.delta);
  assert.doesNotMatch(JSON.stringify(stream), /visible fragment|private/);
  const event = normalizeAgentRuntimeTimelineEvent({ kind: "reasoning", id: "r", timestamp: "now", sequence: 2,
    payload: { ...part, summary: "v".repeat(18000) } });
  assert.equal(event?.payload.summary.length, regime === "opaque" ? undefined : 16384);
  assert.equal(event?.payload.signature, undefined);
}
const arb = new RuntimeQueueArbitrator(8);
const first = arb.reserve("q0", 0);
const second = arb.reserve("q1", 0);
assert.ok(first && second);
arb.settle("q1", { acceptedSteer: false, stopRequested: false }, true);
let secondResolved = false;
void second.decision.then(() => { secondResolved = true; });
await new Promise((resolvePromise) => setTimeout(resolvePromise, 0));
assert.equal(secondResolved, false, "a later network response must wait for the earlier submitted turn");
arb.settle("q0", { acceptedSteer: false, stopRequested: false }, false);
assert.equal(await first.decision, "start");
assert.equal(await second.decision, "enqueue");
const waiting = [{ id: "backpressured", queueStatus: "waiting_for_resources" }, { id: "later", queueStatus: "queued" }];
assert.equal(takeNextRunnableQueuedTurn(waiting), undefined, "normal drain must retain a backpressured head");
assert.equal(waiting[0].id, "backpressured", "backpressured input must remain FIFO-visible");
waiting[0].queueStatus = "queued";
assert.equal(takeNextRunnableQueuedTurn(waiting)?.id, "backpressured", "only explicit resume may make the item runnable");
const claimArb = new RuntimeQueueArbitrator(8);
const claimedStart = claimArb.reserve("claim-0", 0);
const claimedFollowup = claimArb.reserve("claim-1", 0);
assert.ok(claimedStart && claimedFollowup);
claimArb.settle("claim-0", { acceptedSteer: false, stopRequested: false }, false);
claimArb.settle("claim-1", { acceptedSteer: false, stopRequested: false }, false);
assert.equal(await claimedStart.decision, "start");
assert.equal(await claimedFollowup.decision, "enqueue", "only one pending turn may claim an idle runner");
const lateArb = new RuntimeQueueArbitrator(8);
const lateStart = lateArb.reserve("late-0", 0);
assert.ok(lateStart);
lateArb.settle("late-0", { acceptedSteer: false, stopRequested: false }, false);
assert.equal(await lateStart.decision, "start");
lateArb.runnerStarted();
const afterRunner = lateArb.reserve("late-1", 0);
assert.ok(afterRunner);
lateArb.settle("late-1", { acceptedSteer: false, stopRequested: false }, false);
assert.equal(await afterRunner.decision, "start", "a late fallback must start after the prior race-started runner has already exited");
for (let i = 0; i < 32; i++) assert.ok(arb.reserve(`unbounded-${i}`, 0));
assert.ok(arb.reserve("unbounded-32", 0), "message count must not reject a durable follow-up");
arb.stop();
const afterStop = arb.reserve("after-stop", 0);
assert.ok(afterStop, "stop must release every pending reservation");
arb.stop();
assert.equal(await afterStop.decision, "drop");
assert.match(runController, /const dispatch = lane\.dispatchTail[\s\S]*lane\.dispatchTail = dispatch\.then/, "queue API mutations must be serialized in submit order");
assert.match(runController, /void submitTurn\(durableTurn\)/, "a race-started follow-up must retain the normal FIFO drain loop");
assert.match(runController, /queueSequence[\s\S]*Number\.MAX_SAFE_INTEGER/, "restart recovery must sort by durable FIFO sequence");
assert.match(runController, /item\.queueStatus === "steering"[\s\S]*queueStatus: "delivery_unverified"/, "a crash-interrupted steer must become explicit and must not replay");
assert.match(runController, /!manual && \(head\.queueStatus === "paused" \|\| head\.queueStatus === "delivery_unverified"\)/, "ambiguous delivery must remain visible without automatic duplicate execution");
assert.match(runController, /result\.status === "acked"[\s\S]*"delivery_unverified"/, "an ack tombstone without a committed chat response must not be executed again");
await import("./test_chat_steer_terminal_delivery.mjs");
assert.match(chatThread, /mergeRuntimeTimelines/);
assert.match(timelinePresentation, /timestampValue\(left\.timestamp\) - timestampValue\(right\.timestamp\)/, "live phases and durable Runtime events must merge by their authoritative timestamps");
const events = ["02", "01"].map(id => ({ id, sequence: 7, timestamp: "2026-01-01T00:00:" + id + "Z", kind: "phase", payload: {} }));
assert.deepEqual(mergeRuntimeTimelines(events).map(event => [event.id, event.sequence]), [["01", 0], ["02", 1]]);
assert.match(receipt, /mergeRuntimeTimelines\(streamedTimeline, durableTimeline\)/);
assert.match(runController, /requestAgentRunCancel\(owner\.endpoint, \{\s*sessionId,\s*clientTurnId,/, "Stop must target the exact active session and client turn");
assert.match(request, /item\.type !== "user" && item\.type !== "system_trigger"\) \|\| item\.clientTurnId !== turn\.id/, "the pre-persisted queued user input must not be duplicated in provider history");
assert.match(runController, /resumeQueuedTurns/);
assert.match(runController, /cancelQueuedTurns/);
assert.doesNotMatch(runController, /MAX_QUEUED_TURNS|queue_full/);
assert.match(queue, /data-chat-resume-followups/);
assert.match(queue, /data-chat-cancel-followups/);
for (const forbidden of ["ReasoningTracePanel", "thinkingTraceLabel", "thinking.provider", "hiddenSummary", "opaqueRetained"]) {
  assert.doesNotMatch(timeline, new RegExp(forbidden.replace(/[.]/g, "\\.")), `timeline must not expose ${forbidden}`);
}
for (const phase of ["preparing", "waiting_for_model", "receiving_response", "running_tool", "waiting_for_approval", "verifying"]) {
  assert.equal(normalizeAgentRuntimePhase(phase), phase);
}
for (const untrusted of ["reasoning", "chain_of_thought", "I should reveal this", "running_tool: secret args", ""]) {
  assert.equal(normalizeAgentRuntimePhase(untrusted), undefined);
}
assert.deepEqual(
  normalizeAgentRuntimeTimelineEvent({ id: "evt-1", sequence: 4, timestamp: "2026-08-14T00:00:00Z", kind: "tool_call", payload: { tool: "vrcforge_list_directory", status: "started", actionId: "action-safe-1", arguments: { secret: true }, reasoning: "hidden" } }),
  { id: "evt-1", sequence: 4, timestamp: "2026-08-14T00:00:00Z", kind: "tool_call", payload: { status: "started", tool: "vrcforge_list_directory", actionId: "action-safe-1" } },
);
assert.equal(normalizeAgentRuntimeTimelineEvent({ kind: "reasoning", payload: { summary: "hidden" } }), undefined);

assert.doesNotMatch(app, /<RuntimeActivityPanel|activityPanel=\{runtimeActivityPanel\}/);
assert.doesNotMatch(workspace, /activityPanel\??:|\{activityPanel\}/);
assert.match(capture, /matchPathToSkillRuntimeOperation/);
assert.match(capture, /response\.clientTurnId/);
assert.match(workspace, /matchPathToSkillRuntimeOperation\(item\.response, runtimeRuns\)/);
assert.match(card, /data-vrcforge-save-operation-as-skill/);
assert.match(card, /onSaveOperationAsSkill\?\.\(saveOperationSummary\)/);

console.log("active chat UX contract: ok");
