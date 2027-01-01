import assert from "node:assert/strict";
import { deliveryPage, loadChatModules } from "./fixtures/chat-delivery.mjs";

const {
  buildTimelinePresentation, isFinalAssistantTimelineEvent, isFinalAssistantPresentationEntry,
  materializeRuntimeTimeline, projectRuntimeResponseForDisplay, applyAgentRuntimeDeltaBatch,
  applyAgentRuntimeDeltaToStreamingItem, finalizeCancelledStreamingTurn, normalizeAgentRuntimeTimelineEvent,
  agentReplyPreviewText, copyableAgentDialogueText, filterPersistableChats, normalizeStoredChatSnapshot,
  responseFromRuntimeTurnEvent,
} = await loadChatModules(`
  export * from "./src/lib/chat-timeline-presentation";
  export * from "./src/lib/chat-streaming";
  export * from "./src/lib/conversation-utils";
  export { filterPersistableChats } from "./src/lib/chat-thread";
  export { normalizeStoredChatSnapshot } from "./src/features/chat/history/stored-chat";
  export { responseFromRuntimeTurnEvent } from "./src/hooks/use-runtime-turn-continuation";
`);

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

const continued = responseFromRuntimeTurnEvent(commentaryOnlyResponse);
assert.equal(continued.plan.reason, "native_final_answer_missing");
assert.deepEqual(continued.plan.publicMessages, commentaryOnlyResponse.plan.publicMessages);
const persisted = normalizeStoredChatSnapshot(JSON.parse(JSON.stringify(filterPersistableChats([{
  id: "chat-phase", sessionId: "session-phase", title: "phase fixture",
  items: [{ id: "item-phase", type: "agent", response }],
}])))).chats[0];
assert.equal(persisted.items[0].timeline[0].payload.phase, "commentary");
assert.equal(persisted.items[0].timeline[0].payload.messageId, "public-message-1");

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
const sparse = { ...privateDelta, textDelta: "A sparse host update", authorRole: undefined,
  timelineEvent: { ...privateDelta.timelineEvent, payload: { status: "done" } } };
const sparseHostDelta = applyAgentRuntimeDeltaToStreamingItem(withPrivateDelta, sparse);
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

const batch = [privateDelta, sparse, {
  ...sparse, textDelta: " from model", timelineEvent: { ...sparse.timelineEvent, id: "different", sequence: 91 },
}].map(delta => ({delta, nowIso: runtimeOnly.timestamp}));
assert.equal(applyAgentRuntimeDeltaBatch(streaming, batch).text, "Model words from model",
  "a host update never consumes a separate model fragment in the same frame");
assert.equal(withPrivateDelta.timeline[0].payload.summary, runtimeOnly.payload.summary,
  "later patches do not mutate a published snapshot");

await deliveryPage(`
  import { initializeI18n } from "./src/i18n";
  import { ConversationCard } from "./src/components/chat/conversation-card";
  import { publishRuntimeTurnDelta, materializeLiveTurns } from "./src/lib/live-chat-turn";
  import { finalizeCancelledStreamingTurn, finalizeInterruptedStreamingTurn } from "./src/lib/chat-streaming";
  import { conversationItemText, buildChatHistory } from "./src/lib/conversation-utils";
  import { filterPersistableChats } from "./src/lib/chat-thread";
  import { normalizeStoredChatSnapshot } from "./src/features/chat/history/stored-chat";
  await initializeI18n();
  const stream = ${JSON.stringify(streaming)};
  const chat = { id:"chat", title:"Saved", sessionId:"session", items:[stream] };
  const copy = async item => { window.copied = conversationItemText(item); return true; };
  const show = item => render(<ConversationCard key={item.id} item={item} onCopyItem={copy}/>);
  show(stream);
  window.update = deltas => {
    for (const delta of deltas) publishRuntimeTurnDelta(stream, delta);
    return materializeLiveTurns(chat).items[0];
  };
  window.stop = (snapshot, interrupted) => {
    const finalize = interrupted ? finalizeInterruptedStreamingTurn : finalizeCancelledStreamingTurn;
    const item = finalize(snapshot, {elapsedSeconds:3, sessionId:chat.sessionId, cancelledText:"Cancellation status"});
    const archived = filterPersistableChats([{...chat,items:[item]}]);
    const restored = normalizeStoredChatSnapshot(JSON.parse(JSON.stringify(archived))).chats[0]?.items || [];
    show(interrupted ? restored[0] : item);
    return restored.length;
  };
  window.reply = (response, timeline) => {
    const item = { id:"response", type:"agent", response, timeline };
    show(item);
    return buildChatHistory([item], key => key);
  };
`, async page => {
  const snapshot = await page.evaluate(deltas => window.update(deltas), [privateDelta, sparse]);
  assert.equal(await page.locator("[data-chat-live-reply]").innerText(), streaming.text);
  for (const interrupted of [false, true]) {
    const count = await page.evaluate(args => window.stop(...args), [snapshot, interrupted]);
    assert.equal(count, interrupted ? 1 : 0, "only an unconfirmed interruption remains after recovery");
    assert.doesNotMatch(await page.locator("body").innerText(), /sparse host|supervisor summary/);
    await page.locator("[data-chat-message-actions] button").first().click();
    assert.equal(await page.evaluate(() => window.copied), streaming.text);
    await page.evaluate(() => { window.copied = undefined; });
  }
  const missing = { ...commentaryOnlyResponse, plan: { ...continued.plan, plannerFailure: undefined } };
  await page.evaluate(r => window.reply(r), missing);
  assert.equal(await page.locator("[data-vrcforge-missing-final-answer]").count(), 1);
  assert.equal(await page.locator("[data-vrcforge-final-reply]").count(), 0);
  const unpublished = { ...response, timeline: [], plan: {
    nextStep:"paused", reply:"Draft never sent", summary:"Host explanation", publicMessages:[],
    businessStatus:{code:"native_incomplete_reply_limit",message:"Rejected proposal"},
  } };
  const hidden = await page.evaluate(r => window.reply(r), unpublished);
  assert.deepEqual(hidden, []);
  assert.doesNotMatch(await page.locator("body").innerText(), /Draft never sent|Rejected proposal|Host explanation/);
  assert.equal(await page.locator("[data-chat-message-actions] button").count(), 0);
  const notices = ["Invoked. Result unverified.\n- Tools/Example", "One action remains unconfirmed."];
  const noticeResponse = {
    ...response, plan: { nextStep: "done", reply: finalAnswer.payload.summary,
      publicMessages: response.plan.publicMessages.slice(1) },
    timeline: [finalAnswer, runtimeOnly, ...notices.map((summary, index) => ({
      ...runtimeOnly, id: "event-" + index, sequence: 91 + index, payload: { authorRole: "runtime", status: "notice", summary },
    }))],
  };
  const saved = filterPersistableChats([{ id: "chat", title: "Saved", sessionId: response.sessionId,
    items: [{ type: "agent", id: "response", response: noticeResponse }] }]);
  const reloaded = normalizeStoredChatSnapshot(JSON.parse(JSON.stringify(saved))).chats[0].items[0];
  for (const received of [{ response: responseFromRuntimeTurnEvent(noticeResponse) }, reloaded]) {
    const history = await page.evaluate(item => window.reply(item.response, item.timeline), received);
    assert.deepEqual(history.map(item => item.text), [finalAnswer.payload.summary]);
    assert.deepEqual(await page.locator("[data-vrcforge-final-reply]").allInnerTexts(), [finalAnswer.payload.summary]);
    assert.deepEqual(await page.locator("[data-vrcforge-terminal-status] p").allTextContents(), notices);
    assert.doesNotMatch(await page.locator("body").innerText(), /supervisor summary/);
    await page.evaluate(() => { window.copied = undefined; });
    await page.locator("[data-chat-message-actions] button").first().click();
    assert.equal(await page.evaluate(() => window.copied), finalAnswer.payload.summary);
  }
  const published = await page.evaluate(r => window.reply(r), response);
  assert.equal(await page.locator("[data-vrcforge-final-reply]").innerText(), finalAnswer.payload.summary);
  assert.equal(published.at(-1).text, finalAnswer.payload.summary);
});
console.log("chat public message phase contract: ok");
