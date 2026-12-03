import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { resolve } from "node:path";
import {
  buildTimelinePresentation,
  isFinalAssistantTimelineEvent,
  isFinalAssistantPresentationEntry,
  materializeRuntimeTimeline,
  projectRuntimeResponseForDisplay,
} from "../src/lib/chat-timeline-presentation.ts";
import { applyAgentRuntimeDeltaToStreamingItem, finalizeCancelledStreamingTurn, normalizeAgentRuntimeTimelineEvent } from "../src/lib/chat-streaming.ts";
import { agentReplyPreviewText, copyableAgentDialogueText } from "../src/lib/conversation-utils.ts";

const commentary = {
  id: "assistant-commentary-1",
  sequence: 0,
  timestamp: "2026-10-14T01:00:00.000Z",
  kind: "assistant",
  payload: {
    summary: "same public text",
    status: "done",
    phase: "commentary",
    messageId: "public-message-1",
  },
};
const duplicateCommentary = {
  ...commentary,
  id: "assistant-commentary-2",
  sequence: 1,
  payload: { ...commentary.payload, messageId: "public-message-2" },
};
const finalAnswer = {
  id: "assistant-final",
  sequence: 2,
  timestamp: "2026-10-14T01:00:02.000Z",
  kind: "assistant",
  payload: {
    summary: "final answer",
    status: "progress",
    phase: "final_answer",
    messageId: "public-message-final",
  },
};

assert.equal(isFinalAssistantTimelineEvent(commentary), false, "commentary never becomes final because status is done");
assert.equal(isFinalAssistantTimelineEvent(finalAnswer), true, "final_answer phase wins over a nonterminal status");
const normalized = normalizeAgentRuntimeTimelineEvent(commentary);
assert.equal(normalized?.payload.phase, "commentary");
assert.equal(normalized?.payload.messageId, "public-message-1");

const presentation = buildTimelinePresentation([commentary, duplicateCommentary, finalAnswer]);
assert.equal(presentation.elapsedSeconds, 2, "commentary without tools still has a real elapsed process header");
assert.equal(buildTimelinePresentation([commentary, finalAnswer], 9).elapsedSeconds, 9, "explicit turn duration wins over derived timestamps");
assert.equal(buildTimelinePresentation([finalAnswer], 9).elapsedSeconds, undefined, "a plain final reply keeps its existing presentation");
assert.deepEqual(
  presentation.entries.filter((entry) => entry.type === "assistant").map((entry) => ({
    text: entry.text,
    phase: entry.phase,
    messageId: entry.messageId,
  })),
  [
    { text: "same public text", phase: "commentary", messageId: "public-message-1" },
    { text: "same public text", phase: "commentary", messageId: "public-message-2" },
    { text: "final answer", phase: "final_answer", messageId: "public-message-final" },
  ],
  "same-text public messages remain independent and ordered",
);

const response = {
  ok: true,
  session_id: "session-phase",
  sessionId: "session-phase",
  turn_id: "turn-phase",
  turnId: "turn-phase",
  observe: {},
  plan: {
    summary: "summary",
    reply: "raw failure",
    planner: "fixture",
    shellNeeded: false,
    publicMessages: [
      { id: "public-message-1", text: "same public text", phase: "commentary" },
      { id: "public-message-final", text: "final answer", phase: "final_answer" },
    ],
    plannerFailure: { code: "provider_request_failed" },
  },
  timeline: [commentary, finalAnswer],
};
const projected = projectRuntimeResponseForDisplay(response, (key) => key === "chat.runtimeTerminal.providerRequestFailedMessage" ? "localized failure" : key);
assert.equal(projected.timeline[0].payload.summary, "same public text", "failure projection leaves commentary untouched");
assert.deepEqual(projected.timeline[1], finalAnswer, "failure projection keeps the identified public model final");
assert.equal(projected.plan.reply, response.plan.reply, "display does not rewrite stored reply");
assert.equal(copyableAgentDialogueText(projected), finalAnswer.payload.summary);
assert.equal(projected.terminalNotice.text, "localized failure");
const commentaryOnlyResponse = {
  ...response,
  plan: { ...response.plan, publicMessages: response.plan.publicMessages.slice(0, 1),
    reply: "", summary: "The turn ended without a final answer.", reason: "native_final_answer_missing" },
  timeline: [commentary],
};
const projectedCommentaryOnly = projectRuntimeResponseForDisplay(commentaryOnlyResponse, (key) => key === "chat.runtimeTerminal.providerRequestFailedMessage" ? "localized failure" : key);
assert.equal(projectedCommentaryOnly.plan.reply, "", "commentary-only projection cannot synthesize a final reply");
assert.equal(projectedCommentaryOnly.timeline[0].payload.summary, "same public text");
assert.equal(projectedCommentaryOnly.terminalNotice.text, "localized failure");
const projectedFinalOnlyInPlan = projectRuntimeResponseForDisplay({ ...response, timeline: [commentary] }, () => "Failure notice.");
assert.equal(projectedFinalOnlyInPlan.plan.reply, response.plan.reply);
assert.equal(materializeRuntimeTimeline(projectedFinalOnlyInPlan).at(-1).payload.summary, finalAnswer.payload.summary);
assert.equal(copyableAgentDialogueText(projectedFinalOnlyInPlan), finalAnswer.payload.summary);
const timelineSource = await readFile(resolve(import.meta.dirname, "../src/components/chat/conversation-timeline.tsx"), "utf8");
assert.match(timelineSource, /native_final_answer_missing/, "missing-final reason is handled explicitly");
assert.match(timelineSource, /data-vrcforge-missing-final-answer/, "missing-final status has a stable DOM marker");

const materialized = materializeRuntimeTimeline(response);
assert.equal(materialized[0].payload.phase, "commentary");
assert.equal(materialized[0].payload.messageId, "public-message-1");

const longModelReply = "  start\n\n" + "字".repeat(35_000) + "\n\n  end  ";
const longModelEvent = { ...finalAnswer, payload: { ...finalAnswer.payload, summary: longModelReply } };
assert.equal(normalizeAgentRuntimeTimelineEvent(longModelEvent).payload.summary, longModelReply);
const longResponse = { ...response,
  plan: { ...response.plan, publicMessages: [{ id: finalAnswer.payload.messageId, phase: "final_answer", text: longModelReply }] },
  timeline: [finalAnswer],
};
assert.equal(materializeRuntimeTimeline(longResponse)[0].payload.summary, longModelReply,
  "the exact public model text wins over the shorter timeline copy");
assert.equal(copyableAgentDialogueText(longResponse), longModelReply);

const chatStorageSource = await readFile(resolve(import.meta.dirname, "../src/lib/chat-thread.ts"), "utf8");
assert.match(chatStorageSource, /items: referencedItems/, "chat persistence keeps durable response items in its storage projection");
const continuationSource = await readFile(resolve(import.meta.dirname, "../src/hooks/use-runtime-turn-continuation.ts"), "utf8");
assert.match(continuationSource, /publicMessages/, "continuation response retains the public message contract");
assert.match(continuationSource, /reason: event\.plan\?\.reason/, "continuation response retains the missing-final reason");
const persisted = JSON.parse(JSON.stringify([{
  id: "chat-phase",
  sessionId: "session-phase",
  title: "phase fixture",
  items: [{ id: "item-phase", type: "agent", response }],
}]))[0];
assert.equal(persisted.items[0].response.timeline[0].payload.phase, "commentary", "chat storage retains assistant phase");
assert.equal(persisted.items[0].response.timeline[0].payload.messageId, "public-message-1", "chat storage retains public message identity");
console.log("chat public message phase contract: ok");

const accepted = { ...finalAnswer, id: "accepted-control", sequence: 3,
  timestamp: "2026-10-14T01:00:03.000Z", payload: { summary: "Accepted final.", status: "done" } };
const acceptanceResponse = { ...response, plan: { ...response.plan, reply: "Accepted final.", publicMessages: [response.plan.publicMessages[0]], plannerFailure: undefined },
  timeline: [commentary, accepted] };
const roundtripped = JSON.parse(JSON.stringify(acceptanceResponse));
const acceptanceTimeline = materializeRuntimeTimeline(roundtripped);
assert.equal(acceptanceTimeline.length, 2, "materialization never manufactures another final");
assert.equal(isFinalAssistantTimelineEvent(commentary), false);
const acceptanceEntries = buildTimelinePresentation(acceptanceTimeline).entries;
assert.deepEqual(acceptanceEntries.filter(isFinalAssistantPresentationEntry).map(e => e.text), ["Accepted final."]);
const cancelled = { ...accepted, payload: { summary: "Request cancelled.", status: "cancelled" } };
const cancelledProjection = projectRuntimeResponseForDisplay({ ...acceptanceResponse,
  plan: { ...response.plan, nextStep: "cancelled", summary: "Runtime turn was cancelled by the user.",
    reply: cancelled.payload.summary, plannerFailure: { code: "provider_request_failed" } }, timeline: [commentary, cancelled] }, () => "Failure notice.");
assert.equal(cancelledProjection.timeline[0].payload.summary, "same public text", "failure projection preserves commentary");
assert.equal(cancelledProjection.timeline.length, 2, "display never mutates saved timeline entries");
assert.doesNotMatch(copyableAgentDialogueText(cancelledProjection), /Request cancelled/);
assert.equal(cancelledProjection.terminalNotice.text, "Failure notice.");
assert.match(timelineSource, /\.find\(isFinalAssistantPresentationEntry\)/, "folding uses the shared final predicate");

const runtimeOnly = { ...cancelled, id: "host-final", sequence: 90, payload: {
  status: "done", phase: "final_answer", summary: "This supervisor summary is private.", authorRole: "runtime", messageId: "host-id",
} };
const unmarkedModel = { ...cancelled, id: "legacy-final", payload: { status: "done", summary: "Request cancelled." } };
const authored = JSON.parse(JSON.stringify({ ...response, plan: {
  summary: runtimeOnly.payload.summary, reply: runtimeOnly.payload.summary, nextStep: "done",
}, timeline: [unmarkedModel, runtimeOnly] }));
assert.equal(normalizeAgentRuntimeTimelineEvent(runtimeOnly).payload.authorRole, "runtime");
assert.deepEqual(buildTimelinePresentation(materializeRuntimeTimeline(authored)).entries
  .filter(entry => entry.type === "assistant").map(entry => entry.text), ["Request cancelled."]);
assert.equal(copyableAgentDialogueText(authored), "Request cancelled.", "authorship, not wording or public ID, owns copy");
assert.equal(copyableAgentDialogueText({ ...authored, timeline: [runtimeOnly] }), "", "host-only summaries have no reply to copy");
assert.equal(agentReplyPreviewText({ ...authored, timeline: [
  { ...unmarkedModel, payload: { summary: "Old final without status" } },
  { ...commentary, sequence: 99, timestamp: "2026-10-14T02:00:00.000Z" },
] }), "Old final without status");
assert.equal(copyableAgentDialogueText({ ...authored, timeline: [], steps: [
  { kind: "assistant_reply", authorRole: "runtime", summary: "Host-only step" },
  { kind: "assistant_reply", summary: "Unattributed old step" },
  { kind: "assistant_reply", authorRole: "model", summary: "Recorded model step" },
] }), "Recorded model step");

const streaming = { id: "stream", type: "streaming", clientTurnId: "turn", phase: "receiving_response", text: "Model words", timeline: [] };
const usageIdentity = { type: "agentRuntimeDelta", sessionId: "session", turnId: "run", clientTurnId: "turn" };
const firstUsage = { snapshotSequence: 1, lastInputTokens: 800, windowId: "original" };
const secondUsage = { snapshotSequence: 2, lastInputTokens: 600, peakInputTokens: 800, windowId: "original" };
const compacted = { snapshotSequence: 3, windowId: "compacted", workBudgetTokens: 64_000 };
const afterFirstUsage = applyAgentRuntimeDeltaToStreamingItem({ ...streaming, sessionId: "session" }, { ...usageIdentity, contextUsage: firstUsage });
assert.equal(afterFirstUsage.contextUsage.lastInputTokens, 800);
const afterSecondUsage = applyAgentRuntimeDeltaToStreamingItem(afterFirstUsage, { ...usageIdentity, contextUsage: secondUsage });
assert.equal(afterSecondUsage.contextUsage.lastInputTokens, 600);
const afterCompaction = applyAgentRuntimeDeltaToStreamingItem(afterSecondUsage, { ...usageIdentity, contextUsage: compacted });
assert.deepEqual(afterCompaction.contextUsage, compacted);
assert.equal(afterCompaction.phase, streaming.phase);
assert.equal(afterCompaction.text, streaming.text);
assert.equal(applyAgentRuntimeDeltaToStreamingItem(afterCompaction, { ...usageIdentity, contextUsage: secondUsage }), afterCompaction);
assert.equal(applyAgentRuntimeDeltaToStreamingItem(afterCompaction, { ...usageIdentity, turnId: "older-run",
  contextUsage: { ...secondUsage, snapshotSequence: 100 } }), afterCompaction);

const privateDelta = { type: "agentRuntimeDelta", clientTurnId: "turn", authorRole: "runtime",
  textDelta: "Only the harness may see this text.", timelineEvent: { ...runtimeOnly,
    payload: { ...runtimeOnly.payload, authorRole: undefined } } };
const withPrivateDelta = applyAgentRuntimeDeltaToStreamingItem(streaming, privateDelta);
assert.equal(withPrivateDelta.text, streaming.text);
const sparseHostDelta = applyAgentRuntimeDeltaToStreamingItem(withPrivateDelta, { ...privateDelta, textDelta: "A sparse host update", authorRole: undefined,
  timelineEvent: { ...privateDelta.timelineEvent, payload: { status: "done" } } });
assert.equal(sparseHostDelta.text, streaming.text);
assert.equal(sparseHostDelta.timeline.find(event => event.id === runtimeOnly.id).payload.authorRole, "runtime");
assert.equal(sparseHostDelta.timeline.find(event => event.id === runtimeOnly.id).payload.summary, undefined);
assert.equal(buildTimelinePresentation(sparseHostDelta.timeline).entries.filter(entry => entry.type === "assistant").length, 0);
const stopped = finalizeCancelledStreamingTurn(sparseHostDelta, { elapsedSeconds: 3, cancelledText: "Cancellation status" });
assert.equal(stopped.response.plan.summary, "Cancellation status");
assert.equal(copyableAgentDialogueText(stopped.response), "Model words");
const jsonReplyStream = applyAgentRuntimeDeltaToStreamingItem({ ...streaming, text: "" }, {
  type: "agentRuntimeDelta", clientTurnId: "turn", textDelta: '{"action":"reply","reply":"Partial model words',
});
const stoppedJsonReply = finalizeCancelledStreamingTurn(jsonReplyStream, { elapsedSeconds: 1, cancelledText: "Cancellation status" });
assert.equal(copyableAgentDialogueText(stoppedJsonReply.response), "Partial model words");
