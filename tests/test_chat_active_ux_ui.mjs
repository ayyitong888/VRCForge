import assert from "node:assert/strict";
import { deliveryPage, loadChatModules, runController, startRun } from "./fixtures/chat-delivery.mjs";
import { RuntimeQueueArbitrator, takeNextRunnableQueuedTurn } from "../src/lib/runtime-queue-arbitration.ts";

const { visibleParts, normalizeAgentRuntimePhase, normalizeAgentRuntimeTimelineEvent, applyAgentRuntimeDeltaToStreamingItem, mergeRuntimeTimelines } =
  await loadChatModules(`
    export * from "./src/lib/chat-streaming";
    export { mergeRuntimeTimelines } from "./src/lib/chat-timeline-presentation";
  `);

const live = applyAgentRuntimeDeltaToStreamingItem({ type: "streaming", text: "", clientTurnId: "t" }, { textDelta: "reply" });
assert.equal(live.phase, "receiving_response");
assert.equal(applyAgentRuntimeDeltaToStreamingItem(live, { phase: "waiting_for_model" }).text, "",
  "a new model pass clears the previous reply");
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
await import("./test_chat_steer_terminal_delivery.mjs");
const events = ["02", "01"].map(id => ({ id, sequence: 7, timestamp: "2026-01-01T00:00:" + id + "Z", kind: "phase", payload: {} }));
assert.deepEqual(mergeRuntimeTimelines(events).map(event => [event.id, event.sequence]), [["01", 0], ["02", 1]]);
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

await deliveryPage(runController + `
  import { initializeI18n } from "./src/i18n";
  import { ChatPresentation } from "./src/components/chat/chat-presentation";
  import { ChatHistory } from "./src/components/chat/chat-history";
  import { ChatInputDock, deliveryControls } from "./src/components/chat/chat-input-dock";
  import { ConversationCard } from "./src/components/chat/conversation-card";
  import { PendingQueue } from "./src/components/chat/pending-queue";
  import { conversationItemText } from "./src/lib/conversation-utils";
  await initializeI18n();
  const ui = createRoot(document.body.appendChild(document.createElement("main")));
  const user = { id:"user", type:"user", clientTurnId:"active", text:"Copy this" };
  const run = { sessionId:"session", clientTurnId:"active", status:"completed",
    steps:[{ kind:"validation", tool:"vrcforge_build_test_readiness", status:"completed" }] };
  const agent = { id:"result", type:"agent", response:{ ...run,
    plan:{ nextStep:"done", publicMessages:[{ id:"final", phase:"final_answer", text:"Done" }] } } };
  const queued = ["one","two"].map(id => ({ id, text:id, attachments:[], queueStatus:"paused" }));
  const actions = window.actions = [];
  window.show = ({foreground, sending = true, pendingParentWork = false, input = "", runtimeRuns = [],
    waitingForUser = false, phase = "running_tool", stopRequested = false, suppressed = false} = {}) => {
    const stream = { id:"live", type:"streaming", clientTurnId:"live", text:"Progress", phase, stopRequested,
      timeline:phase === "running_tool" ? [{ id:"reading", kind:"tool_call", sequence:1, timestamp:new Date().toISOString(),
        payload:{actionId:"read", tool:"vrcforge_read_text_file", status:"started", arguments:{secret:"hidden input"} } }] : [] };
    const controls = deliveryControls({sending, foreground, pendingParentWork, runtimeRuns,
      activeChat:{ sessionId:"session", items:[stream] },
      submitMessage:(event, mode) => { event?.preventDefault(); actions.push(mode || "send"); },
      stopInteractiveActivity:() => actions.push("stop"),
    });
    flushSync(() => ui.render(<ChatPresentation conversation={[user,agent]} sessionHandoffSourceChatId=""
      runtimeRuns={[run]} agentQuestions={[]} editingItemId="" onAnswerQuestion={()=>{}} onDismissQuestion={()=>{}}>
      {({history,dock}) => <>
        <ChatHistory view={history} hasQueue={false} sending={false} backgroundGoalDeliveries={[]}
          backgroundGoalProviderWarnings={[]} approvalActions={{}} pendingApprovalForResponse={()=>null}
          conversationEndRef={null} onBeginReading={()=>{}} onCopyItem={async item => { actions.push(conversationItemText(item)); return true; }}
          onSaveOperationAsSkill={summary => actions.push(summary.steps[0].tool)} />
        <ConversationCard item={stream} streamingStatus={{waitingForUser, suppressed}} runtimeActive />
        <PendingQueue queued={queued} sending={false}
          onResumeQueue={() => actions.push("resume")} onCancelQueue={() => actions.push("cancel")} />
        <ChatInputDock view={dock} {...controls} input={input} setInput={()=>{}} scopedPendingApprovals={[]} approvalActions={{}}/>
      </>}
    </ChatPresentation>));
  };
`, async page => {
  const show = args => page.evaluate(args => window.show(args), args);
  const primary = page.locator("[data-composer-primary-action]");
  await show({ foreground: {}, input:"follow up" });
  const user = page.locator('[data-conversation-item-id="user"]');
  await user.locator("[data-chat-message-actions] button").first().click();
  await page.locator("[data-vrcforge-save-operation-as-skill]").click();
  const status = page.locator("[data-chat-current-activity]");
  assert.equal(await status.count(), 1);
  assert.equal(await status.getAttribute("data-vrcforge-streaming-phase"), "running_tool");
  assert.ok(await page.locator("[data-vrcforge-live-runtime-timeline]").innerText());
  assert.ok(await page.locator("[data-chat-live-reply]").evaluate(el =>
    Boolean(el.compareDocumentPosition(document.querySelector("[data-chat-current-activity]")) & Node.DOCUMENT_POSITION_FOLLOWING)));
  assert.doesNotMatch(await page.locator("main").innerText(), /hidden input/);
  assert.equal(await primary.getAttribute("type"), "submit");
  await primary.click();
  await show({foreground:{}, waitingForUser:true, phase:"waiting_for_model"});
  assert.equal(await status.getAttribute("data-vrcforge-streaming-phase"), "waiting_for_user");
  assert.equal(await status.locator("[data-chat-phase-elapsed], [data-active]").count(), 0);
  assert.equal(await primary.getAttribute("type"), "button");
  await primary.click();
  await show({input:"during compaction", suppressed:true});
  assert.equal(await status.count(), 0);
  assert.equal(await primary.getAttribute("data-composer-primary-action"), "stop");
  for (const state of [{foreground:{stopRequested:true}}, {pendingParentWork:true,stopRequested:true},
    {pendingParentWork:true, runtimeRuns:[{sessionId:"session",status:"cancel_requested",waitingForStep:true}]}]) {
    await show({...state, input:"late input"});
    assert.equal(await primary.getAttribute("data-composer-primary-action"), "stop");
    assert.equal(await primary.isDisabled(), true);
  }
  await show({sending:false, input:"ready"});
  await primary.click();
  await page.locator("[data-chat-resume-followups]").click();
  await page.locator("[data-chat-cancel-followups]").click();
  assert.deepEqual(await page.evaluate(() => window.actions),
    ["Copy this", "vrcforge_build_test_readiness", "queue", "stop", "send", "resume", "cancel"]);

  const parent = await startRun(page);
  const cancel = page.waitForRequest("**/api/app/agent/runs/cancel");
  await page.route("**/api/app/agent/runs/cancel", route => route.fulfill({json:{ok:true,dispatchStopped:true}}));
  assert.equal(await page.evaluate(() => {
    window.controller.applyRuntimeDelta({sessionId:"session", clientTurnId:"parent", turnId:"server", phase:"preparing"});
    window.late = window.submit("late");
    return window.controller.stopCurrentRun("owner");
  }), true);
  assert.deepEqual((await cancel).postDataJSON(), {sessionId:"session",clientTurnId:"parent",turnId:"server",reason:"user_stop"});
  await page.evaluate(() => window.run);
  await parent.abort();
  await page.evaluate(() => window.late);
  const late = await page.evaluate(() => window.events.filter(e => e.clientTurnId === "late").map(e => e.stage));
  assert.ok(late.includes("dispatch_skipped_stop"));
  assert.ok(!late.includes("rpc_started"));

  await page.route("**/api/app/agent/questions?**", route => route.fulfill({json:{ok:true, questions:[]}}));
  const admissions = [];
  await page.route("**/api/app/agent/runs/queue", route => {
    admissions.push(route.request().postDataJSON().clientTurnId);
    return route.fulfill({json:{ok:true,accepted:true,mode:"followup",queueId:"recovered",status:"acked"}});
  });
  await page.evaluate(() => {
    const restored = (id,status) => ({id,type:"user",text:id,clientTurnId:id,queuedFrom:true,queueStatus:status,
      composerQueued:status !== "steering",queueEnvelope:{sessionId:"session",laneId:"owner"}});
    window.mountController([restored("interrupted","steering"),restored("unconfirmed","delivery_unverified")]);
    return window.controller.resumeQueuedTurns();
  });
  assert.deepEqual(admissions, []);
  assert.deepEqual(await page.evaluate(() => window.chat.items.map(i=>i.queueStatus)),
    ["delivery_unverified","delivery_unverified"]);
  await page.evaluate(() => window.controller.resumeQueuedTurns(true));
  assert.deepEqual(admissions, ["unconfirmed"]);
  assert.equal(await page.evaluate(() => window.chat.items[1].queueEnvelope.queueId), "recovered");
  assert.equal(await page.evaluate(() => window.chat.items[1].queueStatus), "delivery_unverified");
});
console.log("active chat UX contract: ok");
