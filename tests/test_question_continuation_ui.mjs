import assert from "node:assert/strict";
import { deliveryPage, loadChatModules } from "./fixtures/chat-delivery.mjs";

const continuation = await loadChatModules('export * from "./src/hooks/use-runtime-turn-continuation";');
const { applyQuestionContinuationDelta, projectAgentQuestionContinuation, projectQuestionContinuationActivity, questionContinuationCancelTarget, questionContinuationDisplay, questionContinuationStatus, responseFromRuntimeTurnEvent, runtimeContinuationDeliveryState } = continuation;
assert.equal(questionContinuationDisplay({ status: "answered", runtimeContinuation: { status: "queued", clientTurnId: "run-live" } }), "active");
assert.deepEqual(
  questionContinuationCancelTarget({ sessionId: "session", runtimeContinuation: { turnId: "turn", clientTurnId: "client" } }),
  { sessionId: "session", turnId: "turn", clientTurnId: "client" },
);
assert.equal(questionContinuationCancelTarget({ sessionId: "session", runtimeContinuation: { status: "queued" } }), null);
assert.equal(questionContinuationStatus("delivered", "needs_user_action"), "blocked");
assert.equal(questionContinuationStatus("delivered", "cancel_requested"), "cancelling");
assert.equal(questionContinuationStatus("delivered"), "delivered");
const responseWithActualModel = responseFromRuntimeTurnEvent({ sessionId: "s", turnId: "t", model: "provider-confirmed-model", plan: { reply: "Done" } });
assert.equal(responseWithActualModel.model, "provider-confirmed-model", "final summary carries only the backend-reported actual model");
const responseWithoutActualModel = responseFromRuntimeTurnEvent({ sessionId: "s", turnId: "t", plan: { reply: "Done" } });
assert.equal(responseWithoutActualModel.model, undefined, "missing model evidence is not guessed from provider settings");
const projected = projectAgentQuestionContinuation(
  { questionId: "q-run", sessionId: "s", status: "answered", runtimeContinuationStatus: "claimed" },
  [{ sessionId: "s", turnId: "t", clientTurnId: "c:question:q-run", status: "running" }],
);
assert.equal(projected.runtimeContinuation?.status, "running");
assert.equal(projected.runtimeContinuation?.clientTurnId, "c:question:q-run");

const interruptedQuestionReply = { id: "stopped", type: "agent", response: {
  sessionId: "s", turnId: "t", clientTurnId: "c:question:q-run", status: "interrupted", dispatchStopped: true,
  plan: { nextStep: "interrupted" },
} };
const cancelledQuestionReceipt = {
  schema: "vrcforge.runtime_turn_event.v1", continuationSource: "question_answered", sessionId: "s",
  turnId: "t", clientTurnId: "c:question:q-run", status: "cancelled", dispatchStopped: true,
  plan: { nextStep: "cancelled" },
};
assert.equal(runtimeContinuationDeliveryState(cancelledQuestionReceipt, [interruptedQuestionReply]), "replace-failed",
  "the exact cancellation receipt replaces its stopped-question placeholder");
assert.equal(runtimeContinuationDeliveryState({ ...cancelledQuestionReceipt, status: "completed", plan: { nextStep: "done" } }, [interruptedQuestionReply]), "stale",
  "a successful reply sharing the identity cannot masquerade as a cancellation receipt");
assert.equal(runtimeContinuationDeliveryState({ ...cancelledQuestionReceipt, dispatchStopped: false }, [interruptedQuestionReply]), "stale",
  "a cancellation-shaped event without backend dispatch-stop acknowledgement cannot settle the turn");
assert.equal(runtimeContinuationDeliveryState({ ...cancelledQuestionReceipt, continuationSource: "foreground_completed" }, [interruptedQuestionReply]), "stale",
  "another continuation source cannot replace a stopped question placeholder");
assert.equal(runtimeContinuationDeliveryState({ ...cancelledQuestionReceipt, turnId: "other-turn" }, [interruptedQuestionReply]), "stale",
  "a cancellation receipt for another turn cannot replace the stopped placeholder");

// Replay the production trace's blocked -> answered/running -> terminal lifecycle.
const replayChat = {
  id: "chat-low-outfit", sessionId: "session-turn-1792377836765-342daa27c80c58", title: "Outfit", projectPath: "", items: [
    { id: "question-answer-q-live", type: "user", text: "Use the low outfit" },
  ],
};
const replayQuestion = {
  questionId: "q-live", sessionId: replayChat.sessionId, status: "answered", runtimeContinuationStatus: "delivered",
  runtimeContinuation: { status: "blocked", sessionId: replayChat.sessionId, clientTurnId: "run-live:question:q-live" },
};
const blockedRun = [{ sessionId: replayChat.sessionId, turnId: "turn-blocked", clientTurnId: "run-live:question:q-live", status: "blocked", nextStep: "pending_approval" }];
assert.equal(projectQuestionContinuationActivity(replayChat, [replayQuestion], blockedRun).items.some((item) => item.type === "streaming"), false);
const runningQuestion = { ...replayQuestion, runtimeContinuation: { ...replayQuestion.runtimeContinuation, status: "queued" } };
const runningRun = [{ sessionId: replayChat.sessionId, turnId: "turn-live", clientTurnId: "run-live:question:q-live", status: "running", startedAt: "2026-10-19T02:52:15.249Z", createdAt: "2026-10-19T02:52:16.200Z", lastEvent: "provider_request_metrics", providerLabel: "Test provider", model: "test-model" }];
const runningChat = projectQuestionContinuationActivity(replayChat, [runningQuestion], runningRun);
const liveActivity = runningChat.items.find((item) => item.type === "streaming");
assert.equal(liveActivity?.id, "question-continuation:run-live:question:q-live");
assert.equal(liveActivity?.clientTurnId, "run-live:question:q-live");
assert.equal(liveActivity?.providerLabel, undefined, "live continuation must not show the old run's provider signature");
assert.equal(liveActivity?.model, undefined, "live continuation must not show the old run's model signature");
assert.equal(liveActivity?.createdAt, "2026-10-19T02:52:15.249Z", "continuation activity uses the ledger-backed runtime_turn_started timestamp, not the latest run event");
const unverifiedStart = projectQuestionContinuationActivity(replayChat, [runningQuestion], [{ ...runningRun[0], startedAt: undefined }]);
assert.equal(unverifiedStart.items.find((item) => item.type === "streaming")?.createdAt, undefined, "missing runtime_turn_started evidence never fabricates elapsed time");
const queuedWithoutStart = projectQuestionContinuationActivity(replayChat, [runningQuestion], [{ ...runningRun[0], startedAt: undefined }]);
const queuedRow = queuedWithoutStart.items.find((item) => item.type === "streaming");
const queuedWithProgress = { ...queuedWithoutStart, items: queuedWithoutStart.items.map((item) => item.type === "streaming" ? { ...item, text: "kept progress", timeline: [{ id: "kept-event", sequence: 1 }] } : item) };
const startedAfterQueue = projectQuestionContinuationActivity(queuedWithProgress, [runningQuestion], runningRun);
const updatedStartedRow = startedAfterQueue.items.find((item) => item.type === "streaming");
assert.equal(updatedStartedRow?.createdAt, runningRun[0].startedAt, "later ledger start enriches an existing queued activity row");
assert.equal(updatedStartedRow?.text, "kept progress", "start enrichment preserves progress text");
assert.equal(updatedStartedRow?.timeline?.[0]?.id, "kept-event", "start enrichment preserves timeline without reordering the row");
assert.equal(startedAfterQueue.items.indexOf(updatedStartedRow), queuedWithProgress.items.indexOf(queuedWithProgress.items.find((item) => item.type === "streaming")), "same CID update preserves row position");
let deltaChat = runningChat;
assert.equal(applyQuestionContinuationDelta([deltaChat], (chatId, updater) => {
  assert.equal(chatId, replayChat.id);
  const next = updater(deltaChat);
  const changed = next !== deltaChat;
  deltaChat = next;
  return changed;
}, { type: "agentRuntimeDelta", sessionId: replayChat.sessionId, clientTurnId: liveActivity.clientTurnId, phase: "running_tool", timelineEvent: { id: "tool-1", sequence: 1, timestamp: "2026-10-19T02:52:16Z", kind: "tool_call", payload: { tool: "read_scene" } } }), true);
const deltaActivity = deltaChat.items.find((item) => item.type === "streaming");
assert.equal(deltaActivity?.phase, "running_tool");
assert.equal(deltaActivity?.timeline?.[0]?.payload.tool, "read_scene");
const terminalRun = [{ ...runningRun[0], status: "completed", nextStep: "done" }];
const terminalChat = projectQuestionContinuationActivity(deltaChat, [runningQuestion], terminalRun);
assert.equal(terminalChat.items.find((item) => item.id === liveActivity.id)?.timeline?.[0]?.payload.tool, "read_scene", "terminal snapshots preserve progress until the authoritative receipt transfers it");
// A delayed stale run snapshot after the terminal event must not resurrect the row.
const settledChat = projectQuestionContinuationActivity(deltaChat, [runningQuestion], runningRun, new Set([liveActivity.clientTurnId]));
assert.equal(settledChat.items.find((item) => item.id === liveActivity.id)?.timeline?.[0]?.payload.tool, "read_scene", "a settled flag cannot delete progress before receipt delivery");
const foregroundItem = { id: "stream-foreground", type: "streaming", clientTurnId: "foreground-turn", text: "", phase: "waiting_for_model" };
const foregroundChat = { ...replayChat, items: [...replayChat.items, foregroundItem] };
assert.equal(projectQuestionContinuationActivity(foregroundChat, [], []).items.some((item) => item.clientTurnId === "foreground-turn"), true);
for (const [runStatus, nextStep, expected] of [
  ["cancel_requested", "", "cancelling"],
  ["blocked", "pending_approval", "blocked"],
  ["completed", "done", "completed"],
  ["cancelled", "cancelled", "cancelled"],
]) {
  const actual = projectAgentQuestionContinuation(
    { questionId: "q-run", sessionId: "s", status: "answered", runtimeContinuationStatus: "delivered" },
    [{ sessionId: "s", clientTurnId: "c:question:q-run", status: runStatus, nextStep }],
  );
  assert.equal(actual.runtimeContinuation?.status, expected, `wrong projection for ${runStatus}`);
}


await deliveryPage(`
  import { initializeI18n } from "./src/i18n";
  import { ChatPresentation } from "./src/components/chat/chat-presentation";
  import { ChatInputDock, deliveryControls } from "./src/components/chat/chat-input-dock";
  import { ConversationCard, StreamingPhaseStatus } from "./src/components/chat/conversation-card";
  import { createQuestionAnswerActions } from "./src/features/chat/turns/answer-question";
  import { questionContinuationCancelTarget } from "./src/hooks/use-runtime-turn-continuation";
  await initializeI18n();
  let question = { questionId:"q", sessionId:"owner-session", status:"pending", kind:"decision",
    question:"Which outfit?", options:[{id:"original", label:"Original clothing"}] };
  const saved = window.saved = [];
  const actions = createQuestionAnswerActions({
    endpoint: location.origin, getQuestion: () => question,
    loadOwner: async () => ({id:"owner",sessionId:"owner-session"}),
    inFlight:new Set(), activateChat() {}, updateQuestion: q => question = q,
    persistAnswer: (id, item) => saved.push(item), refreshContinuations: () => window.show("queued"),
    reportFailure: e => e.message, unavailableMessage: () => "unavailable",
  });
  const stream = { id: "question-continuation:turn:question:q", type: "streaming", text: "",
    clientTurnId: "turn:question:q", phase: "waiting_for_model", model:"stale-model" };
  import { persistAttachmentReference } from "./src/lib/attachment-payloads";
  const attachmentPayloads = {};
  const image = persistAttachmentReference({ id:"image", name:"review.png", type:"image/png", dataUrl:"data:image/png;base64,AA==" }, attachmentPayloads);
  window.commands = [];
  window.show = (status, input = "") => {
    const active = status === "queued" || status === "running" || status === "cancelling";
    const current = status === "pending" ? question : { ...question, runtimeContinuation: {
      ...question.runtimeContinuation, status, ...(status !== "queued" && {clientTurnId:stream.clientTurnId, turnId:"run"}),
    }};
    const controls = deliveryControls({
      sending:false, pendingParentWork:active, activeChat:{sessionId:"owner-session", items:[]},
      submitMessage: (_, mode) => window.commands.push(mode), stopInteractiveActivity: () => window.commands.push("wrong"),
    });
    render(<ChatPresentation conversation={saved.slice()} sessionHandoffSourceChatId="" runtimeRuns={[]}
      runtimeSessionId="owner-session" agentQuestions={[current]} editingItemId=""
      reviewQuestionReveal={{questionId:"q"}} onAnswerQuestion={actions.answerFromCard} onDismissQuestion={() => {}}>
      {({dock}) => <>
        <div id="empty"><ConversationCard item={stream} /></div>
        {dock.activeQuestionContinuation && <StreamingPhaseStatus item={stream} />}
        {saved.map(item => <ConversationCard key={item.id} item={{...item, attachments:[image]}} attachmentPayloads={attachmentPayloads}/>)}
        <ChatInputDock {...controls} input={input} setInput={()=>{}} view={dock} scopedPendingApprovals={[]} approvalActions={{}}
          onStopQuestionContinuation={q => window.commands.push(questionContinuationCancelTarget(q))} />
      </>}
    </ChatPresentation>);
  };
  window.show("pending");
`, async page => {
  const requests = [];
  await page.route("**/api/app/agent/questions/q/answer", route => {
    requests.push(route.request().postDataJSON());
    return route.fulfill({ json: {ok:true, question:{questionId:"q",status:"answered",sessionId:"owner-session"},
      runtimeContinuation:{status:"queued",sessionId:"owner-session"}} });
  });
  const option = page.getByRole("button", { name: "Original clothing" });
  await option.click();
  const answer = page.locator('[data-question-answer="q"]');
  await answer.waitFor();
  assert.deepEqual(requests, [{ answer:"Original clothing", answerAction:"option", selectedOptionId:"original", sessionId:"owner-session" }]);
  assert.equal(await answer.locator("[data-question-answer-text]").innerText(), "Original clothing");
  assert.equal(await answer.locator("img").getAttribute("src"), "data:image/png;base64,AA==");
  assert.equal(await page.locator("#empty").innerHTML(), "");
  assert.equal(await option.count(), 0);
  const stop = page.locator("[data-composer-stop]");
  assert.equal(await stop.count(), 0, "no cancellation without a concrete continuation target");
  await page.evaluate(() => window.show("running", "extra input"));
  assert.equal(await page.locator("[data-chat-current-activity]").count(), 1);
  assert.equal(await page.getByRole("status").count(), 1);
  assert.equal(await page.locator("[data-composer-queue]").count(), 1);
  await page.locator("textarea").press("Enter");
  await page.evaluate(() => window.show("running"));
  await stop.click();
  assert.deepEqual(await page.evaluate(() => window.commands),
    ["queue", {sessionId:"owner-session", clientTurnId:"turn:question:q", turnId:"run"}]);
  await page.evaluate(() => window.show("cancelling"));
  assert.equal(await stop.isDisabled(), true);
  for (const status of ["blocked", "cancelled", "failed", "completed"]) {
    await page.evaluate(value => window.show(value), status);
    assert.equal(await option.count(), 0);
    assert.equal(await stop.count(), 0);
    assert.equal(await answer.count(), 1);
  }
});
console.log("question continuation projection, card answer and stop controls: ok");
