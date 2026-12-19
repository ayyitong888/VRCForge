import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { resolve } from "node:path";
import { build } from "esbuild";
import postcss from "postcss";
import tailwindcss from "tailwindcss";

const root = process.cwd();
const replayPath = process.env.VRCFORGE_ROUND_REPLAY_PATH;
const replay = replayPath ? JSON.parse(readFileSync(replayPath, "utf8")) : null;
const overlayPath = process.env.VRCFORGE_ROUND_OVERLAY_PATH;
const overlay = overlayPath ? JSON.parse(readFileSync(overlayPath, "utf8")) : null;
const taskReplayPath = process.env.VRCFORGE_TASK_REPLAY_PATH;
const taskReplay = taskReplayPath ? JSON.parse(readFileSync(taskReplayPath, "utf8")) : null;
const questionOwnerReplayPath = process.env.VRCFORGE_QUESTION_OWNER_REPLAY_PATH;
const questionOwnerReplay = questionOwnerReplayPath ? JSON.parse(readFileSync(questionOwnerReplayPath, "utf8")) : null;
const actionWaitReplayPath = process.env.VRCFORGE_ACTION_WAIT_REPLAY_PATH;
const actionWaitReplay = actionWaitReplayPath ? JSON.parse(readFileSync(actionWaitReplayPath, "utf8")) : null;
const questionOrderReplayPath = process.env.VRCFORGE_QUESTION_ORDER_REPLAY;
const questionOrderReplay = questionOrderReplayPath ? JSON.parse(readFileSync(questionOrderReplayPath, "utf8")) : null;
const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const css = (await postcss([tailwindcss(resolve(root, "tailwind.config.ts"))]).process(
  readFileSync(resolve(root, "src/styles.css"), "utf8").replace(
    '@import "./theme.css";',
    readFileSync(resolve(root, "src/theme.css"), "utf8"),
  ),
  { from: resolve(root, "src/styles.css") },
)).css;

const bundled = await build({
  stdin: {
    resolveDir: root,
    loader: "tsx",
    contents: `
import React, { useState, useRef } from "react";
import { createRoot } from "react-dom/client";
import { ChatWorkspace } from "./src/components/chat/chat-workspace";
import { ChatPresentation } from "./src/components/chat/chat-presentation";
import { ChatHistory } from "./src/components/chat/chat-history";
import { ChatAttention } from "./src/components/chat/chat-attention";
import { ChatInputDock } from "./src/components/chat/chat-input-dock";
import { scheduleInputPrediction } from "./src/lib/input-prediction-scheduler";
import { useComposerDraft } from "./src/hooks/use-composer-draft";
import { projectQuestionContinuationActivity } from "./src/hooks/use-runtime-turn-continuation";
import { publishRuntimeTurnDelta, materializeLiveTurns } from "./src/lib/live-chat-turn";
import { finalizeCancelledStreamingTurn } from "./src/lib/chat-streaming";
import { initializeI18n } from "./src/i18n";
import { questionAnswerItem } from "./src/lib/question-answer";
const noop = () => {};
function Fixture() {
  const [conversation, setConversation] = useState([]);
  const [questions, setQuestions] = useState([]);
  const [dismissedQuestionIds, setDismissedQuestionIds] = useState(new Set());
  const [runs, setRuns] = useState([]);
  const draft = useComposerDraft("fixture", "", true, "", undefined, false);
  const owner = JSON.stringify(["", "fixture", "question-replay"]);
  window.offerPrediction = () => scheduleInputPrediction({ endpoint: "", owner, provider: "", model: "" }, {
    owner: JSON.stringify(["", "fixture", "question-replay"]), turnId: "predicted", context: {},
  });
  const [reviewQuestionReveal, setReviewQuestionReveal] = useState(null);
  const [pendingReplyQuestionId, setPendingReplyQuestionId] = useState("");
  const conversationEndRef = useRef(null);
  window.setConversation = setConversation;
  window.setQuestions = setQuestions;
  window.setRuns = setRuns;
  const sessionId = "question-replay";
  window.streamText = (text) => publishRuntimeTurnDelta(conversation.at(-1), {
    clientTurnId: conversation.at(-1).clientTurnId, textDelta: text,
  });
  window.stopBeforePaint = () => {
    const base = { id: "fixture", items: conversation };
    window.streamText(" before stop");
    const settled = materializeLiveTurns(base);
    const receipt = finalizeCancelledStreamingTurn(settled.items.at(-1), { elapsedSeconds: 0, cancelledText: "Stopped" });
    return { text: receipt.response.plan.reply,
      priorItemsShared: conversation.slice(0, -1).every((item, i) => settled.items[i] === item) };
  };
  const chat = projectQuestionContinuationActivity({ id: "fixture", sessionId, items: conversation }, questions, runs);
  return <><ChatPresentation
        conversation={chat.items} agentQuestions={questions} dismissedQuestionIds={dismissedQuestionIds}
        reviewQuestionReveal={reviewQuestionReveal} onReplyInChat={setPendingReplyQuestionId}
        pendingReplyQuestionId={pendingReplyQuestionId}
        onDismissQuestion={(id) => { setDismissedQuestionIds(new Set([id])); setReviewQuestionReveal(null); }}
        onReopenQuestion={(questionId) => { setDismissedQuestionIds(new Set()); setReviewQuestionReveal({ questionId }); }}
        onAnswerQuestion={(id, option, value) => {
          window.answerCalls = [...(window.answerCalls || []), { id, option, value }];
          const answered = { ...questions.find((question) => question.questionId === id), status: "answered", selectedOptionId: option };
          setQuestions([answered]);
          setConversation((items) => [...items, questionAnswerItem(answered, value)]);
        }}
        editingItemId="" runtimeRuns={runs} runtimeSessionId={sessionId} sessionHandoffSourceChatId=""
      >
        {({ history, dock, attention }) => (
          <ChatWorkspace
            history={<ChatHistory view={history} hasQueue={false}
              projectPromptTitle="New task welcome" conversationPending={false}
              conversationPendingMessage="Loading selected conversation…" sending={false} backgroundGoalDeliveries={[]}
              backgroundGoalProviderWarnings={[]} onBackgroundGoalCatchUpRendered={noop}
              onBackgroundGoalProviderWarningsRendered={noop} onBackgroundGoalCatchUpDismiss={noop}
              conversationEndRef={conversationEndRef} onConversationMouseUp={noop} onConversationScroll={noop} onBeginReading={noop}
              showScrollToBottom={false} onScrollToBottom={noop} pendingApprovalForResponse={() => null}
              approvalActions={{}} latestRetryableItemId="" latestEditableUserItemId="" editingText=""
              editingAttachments={[]} onEditItemChangeText={noop} onEditItemRemoveAttachment={noop} onCopyItem={noop}
              onRetryItem={noop} onEditItem={noop} onEditItemSave={noop} onEditItemCancel={noop} onApprove={noop}
              onReject={noop} onModifyApproval={noop} onOpenDoctor={noop} onSaveOperationAsSkill={noop}
            />}
            dock={<ChatInputDock view={dock}
              composerDraftStore={draft.store} composerDraftScope={draft.scope}
              prediction={{ options: { owner: JSON.stringify(["", "fixture", "question-replay"]),
                eligible: true, busy: false, provider: "fixture", model: "fixture", endpoint: "" } }}
              input={draft.read().input} setInput={draft.setInput} sending={false} queueAllowed={false} onSubmit={noop}
              onSwitchMode={noop} commands={[]} actions={[]} onAction={noop} disabledReason="" attachments={[]}
              onAttachFiles={noop} onRemoveAttachment={noop} model="" activeGoal={null} goalEndpoint="" projects={[]}
              onBindProject={noop} onCancelReply={() => setPendingReplyQuestionId("")} approvalActions={{}}
              scopedPendingApprovals={[]} onApprove={noop} onReject={noop} onModifyApproval={noop}
              attention={<ChatAttention view={attention}
                conversationPending={false} activeGoal={null} onChangeGoalStatus={noop}
                onCancelReply={() => setPendingReplyQuestionId("")}
              />}
            />}
          />
        )}
      </ChatPresentation>
    <aside className="fixed right-0 top-0 w-72">
      {questions.some(question => question.status === "pending") ? <button type="button" data-open-sidebar-questions
        onClick={() => {
          setDismissedQuestionIds(new Set());
          setReviewQuestionReveal({ questionId: questions.find(question => question.status === "pending").questionId });
        }}>Open questions</button> : null}
    </aside>
  </>;
}
void initializeI18n().then(() => createRoot(document.getElementById("root")).render(<Fixture />));
`,
  },
  bundle: true,
  write: false,
  format: "iife",
  jsx: "automatic",
  platform: "browser",
});

const server = createServer((_request, response) => {
  response.setHeader("Content-Type", "text/html; charset=utf-8");
  response.end(`<style>${css}</style><main id="root"></main><script>${bundled.outputFiles[0].text.replaceAll("</script", "<\\/script")}</script>`);
});
await new Promise((resolveListen) => server.listen(0, "127.0.0.1", resolveListen));

let browser;
try {
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage({ viewport: { width: 1100, height: 800 } });
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("console", (message) => { if (message.type() === "error") errors.push(message.text()); });
  await page.goto(`http://127.0.0.1:${server.address().port}`);

  const separators = page.locator("[data-chat-date-separator]");
  const user = (id, at, turn = id) => ({ id, type: "user", text: id, clientTurnId: turn, createdAt: at });
  const agent = (id, at, nextStep = "done", turn = id) => ({
    id, type: "agent", completedAt: at,
    response: { ok: true, clientTurnId: turn, plan: { reply: id, summary: id, planner: "fixture", shellNeeded: false, nextStep }, observe: {} },
  });
  const stream = (id, at, turn = id) => ({ id, type: "streaming", clientTurnId: turn, createdAt: at, text: "", phase: "waiting_for_model" });
  const firstCompleted = "2026-10-23T12:10:00Z";
  const nextStarted = "2026-10-23T12:45:00Z";
  const start = "2026-10-23T12:00:00Z";
  const later = "2026-10-23T14:00:00Z";
  const nextDay = "2026-10-24T14:00:00Z";
  const render = async (items) => {
    await page.evaluate((value) => window.setConversation(value), items);
    await page.waitForTimeout(80);
  };
  await page.waitForFunction(() => typeof window.setConversation === "function");
  // Count actual production functions, without adding instrumentation to the app.
  const cdp = await page.context().newCDPSession(page);
  await cdp.send("Profiler.enable");
  await cdp.send("Profiler.startPreciseCoverage", { callCount: true, detailed: false });
  const counts = async () => {
    const { result } = await cdp.send("Profiler.takePreciseCoverage");
    const names = ["ChatWorkspace", "ChatHistory", "useChatPresentation", "projectProcessRounds", "buildAgentTimelineRows", "buildDurableTimelineRows"];
    return Object.fromEntries(names.map(name => [name, result.flatMap(script => script.functions)
      .filter(fn => fn.functionName === name).reduce((sum, fn) => sum + fn.ranges[0].count, 0)]));
  };
  const history = [user("first-user", start)];
  for (let index = 0; index < 78; index++) {
    const item = agent("history-" + index, start);
    item.response.timeline = Array.from({ length: 43 + Number(index < 32) }, (_, sequence) => ({
      id: item.id + "-event-" + sequence, sequence, timestamp: start, kind: "tool_result",
      payload: { actionId: item.id + "-action-" + sequence, tool: "list_directory", status: "ok" },
    }));
    history.push(item);
  }
  assert.equal(history.reduce((n, item) => n + (item.response?.timeline.length || 0), 0), 3386);
  await render(history);
  assert.deepEqual(errors, []);
  await page.locator('[data-conversation-item-id="history-77"]').waitFor({ state: "attached" });
  const mounted = await counts();
  assert.ok(Object.values(mounted).every(n => n > 0), JSON.stringify(mounted));
  await page.evaluate(() => {
    localStorage.setItem("vrcforge_input_prediction_result:fixture", JSON.stringify({ turnId: "predicted", text: "example suggestion" }));
    window.offerPrediction();
  });
  await page.getByText("example suggestion", { exact: true }).first().waitFor({ state: "attached" });
  const predicted = await counts();
  assert.ok(Object.values(predicted).every(n => n === 0), JSON.stringify(predicted));
  const field = page.locator("textarea").last();
  const sample = "abcdefghijklmnopqrst";
  await field.pressSequentially(sample);
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  assert.equal(await field.inputValue(), sample);
  const typed = await counts();
  assert.ok(Object.values(typed).every(n => n === 0), JSON.stringify(typed));
  const disclosure = page.locator("[data-agent-turn-process-group] button[aria-expanded]").first();
  await disclosure.click();
  assert.equal(await disclosure.getAttribute("aria-expanded"), "true");
  await disclosure.click();
  assert.equal(await disclosure.getAttribute("aria-expanded"), "false");
  await field.fill("");
  console.log("79 items, 3386 events, 20 keystrokes:", typed);
  await render([...history, stream("live")]);
  await page.locator('[data-conversation-streaming-turn="live"]').waitFor({ state: "attached" });
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  await counts();
  await page.evaluate(() => { window.streamText("stream"); window.streamText(" replay"); });
  await page.getByText("stream replay", { exact: true }).first().waitFor();
  const streamed = await counts();
  assert.ok(Object.values(streamed).every(n => n === 0), JSON.stringify(streamed));
  assert.deepEqual(await page.evaluate(() => window.stopBeforePaint()), { text: "stream replay before stop", priorItemsShared: true });
  await cdp.detach();
  const event = (id, kind, payload, timestamp = start) => ({ id, kind, sequence: 1, timestamp, payload });
  {
    const owner = { sessionId: "question-replay", clientTurnId: "stop", turnId: "stop-turn" };
    const timeline = [event("before-stop", "assistant", { phase: "commentary", summary: "Work before stop" })];
    const stopped = agent("local-stop", later, "interrupted", owner.clientTurnId);
    Object.assign(stopped.response, { ...owner, timeline, dispatchStopped: true, continuationSource: "foreground_interrupted" });
    await page.evaluate(run => window.setRuns([run]), { ...owner, status: "cancel_requested" });
    await render([stopped]);
    await page.locator("[data-agent-transport-interrupted]").waitFor();
    assert.equal(await disclosure.getAttribute("aria-expanded"), "true", "confirmed Stop keeps the work visible");
    assert.equal(await disclosure.isEnabled(), true, "a pending ledger update cannot lock the disclosure");
    await disclosure.click();
    const receipt = agent("final-stop", later, "cancelled", owner.clientTurnId);
    Object.assign(receipt.response, { ...owner, timeline });
    await page.evaluate(() => window.setRuns([]));
    await render([receipt]);
    await page.locator("[data-agent-turn-cancelled]").waitFor();
    assert.equal(await disclosure.getAttribute("aria-expanded"), "false", "a late receipt preserves the manual fold");
    await disclosure.click();
    assert.equal(await page.getByText("Work before stop", { exact: true }).count(), 1);
  }
  {
    const run = { sessionId: "question-replay", clientTurnId: "new-message", turnId: "new-run",
      status: "running", startedAt: "2026-12-01T03:34:41.524Z" };
    const question = {
      questionId: "queued-old-question", sessionId: run.sessionId, originClientTurnId: "asked-earlier",
      originTurnId: "old-run", question: "How should I proceed with the outfit?", status: "answered",
      createdAt: "2026-12-01T03:33:58.122Z", answeredAt: "2026-12-01T03:34:48.668Z",
      runtimeContinuation: { sessionId: run.sessionId, clientTurnId: "asked-earlier:question:queued-old-question", status: "queued" },
    };
    const old = agent(question.question, "2026-12-01T03:33:58.705Z", "needs_user_action", question.originClientTurnId);
    old.response.turnId = question.originTurnId;
    old.response.timeline = [event("old-progress", "assistant", { phase: "commentary", summary: "Outfit inspected." }),
      event("old-close", "assistant", { phase: "final_answer", summary: question.question }, old.completedAt)];
    const answer = { type: "question_answer", id: "late-answer", questionId: question.questionId,
      originClientTurnId: question.originClientTurnId, askedAt: question.createdAt, question: question.question,
      updatedAt: question.answeredAt, text: "Use the inspected files." };
    const fresh = { ...stream("new-live-render", run.startedAt, run.clientTurnId), turnId: run.turnId,
      timeline: [event("waiting-phase", "phase", { phase: "waiting_for_model" }, "2026-12-01T03:34:42.562Z")] };
    const input = user("Try to resolve this", "2026-12-01T03:34:40.951Z", run.clientTurnId);
    const cases = [{ items: [old, input, answer, fresh], questions: [question], runs: [run] }];
    if (questionOrderReplay) cases.push(questionOrderReplay);
    for (const replay of cases) {
      const active = replay.items.find(item => item.type === "streaming");
      const answered = replay.items.find(item => item.type === "question_answer");
      const sent = replay.items.find(item => item.type === "user" && item.clientTurnId === active.clientTurnId);
      await page.evaluate(({ questions, runs }) => { window.setQuestions(questions); window.setRuns(runs); }, replay);
      await render(replay.items);
      const working = page.locator(`[data-conversation-streaming-turn="${active.clientTurnId}"]`);
      const displayedAnswer = page.locator(`[data-question-answer="${answered.questionId}"]`);
      await working.waitFor({ state: "attached" });
      assert.equal(await working.locator(`[data-question-answer="${answered.questionId}"]`).count(), 1,
        "a late answer stays visible in the active turn even before its first public event");
      const activeStatus = page.locator("[data-chat-current-activity]");
      assert.equal(await activeStatus.count(), 1,
        "a queued answer must not show a second active phase while another turn is working");
      const activeOrder = await working.innerText();
      assert.ok(activeOrder.includes(sent.text) && activeOrder.indexOf(sent.text) < activeOrder.indexOf(answered.text),
        "the regular message still opens its turn before the answer to the earlier question");
      assert.ok(await displayedAnswer.isVisible(), "the actual answer is visible once");

      // A durable response fetched before the chat is reopened has no replayed
      // public event before the answer. Its ledger start still anchors the answer.
      const receipt = replay.following?.receipt
        ?? agent("The regular message has a result.", "2026-12-01T03:53:59.296Z", "needs_user_action", active.clientTurnId);
      receipt.response.startedAt ??= active.createdAt;
      receipt.response.timeline ??= [event("regular-final", "assistant",
        { phase: "final_answer", summary: receipt.response.plan.reply }, receipt.completedAt)];
      const savedItems = [...replay.items.filter(item => item !== active), receipt];
      await page.reload();
      await page.waitForFunction(() => typeof window.setConversation === "function");
      await render(savedItems);
      const history = page.locator("[data-chat-history-scroll]");
      const order = await history.innerText();
      assert.equal(await displayedAnswer.count(), 1);
      assert.ok(order.includes(sent.text) && order.indexOf(sent.text) < order.indexOf(answered.text)
        && order.indexOf(answered.text) < order.indexOf(receipt.response.plan.reply),
        "reopened history keeps the ordinary message, answer, and later response in time order");

      const continuation = replay.following?.stream ?? {
        ...stream("answer-continuation", "2026-12-01T03:54:02.421Z", replay.questions[0].runtimeContinuation.clientTurnId),
        turnId: "answer-backend-turn",
        timeline: [event("continued-work", "assistant", { phase: "commentary", summary: "I will proceed with the outfit." },
          "2026-12-01T03:54:24.462Z")],
      };
      const separateAnswer = replay.following?.answer ?? {
        type: "question_answer", id: "visual-confirmation", questionId: "visual-confirmation",
        originClientTurnId: active.clientTurnId, askedAt: "2026-12-01T03:53:58.778Z",
        updatedAt: "2026-12-01T03:54:46.469Z", question: receipt.response.plan.reply, text: "Visual check passed.",
      };
      await render([...savedItems, continuation, separateAnswer]);
      const afterResume = await history.innerText();
      const events = [answered.text, receipt.response.plan.reply, continuation.timeline[0].payload.summary, separateAnswer.text];
      assert.ok(events.every((text, index) => afterResume.includes(text)
        && (index === 0 || afterResume.indexOf(events[index - 1]) < afterResume.indexOf(text))),
        "actual continuation and the later visual answer don't move the original answer");
      assert.equal(await displayedAnswer.count(), 1, "starting the continuation does not redisplay the old answer");
      assert.equal(await page.locator(`[data-question-answer="${separateAnswer.questionId}"]`).count(), 1);
    }
    await render([]);
  }
  const activitySpacing = [];
  if (process.env.VRCFORGE_ACTION_WAIT_ONLY !== "1") {
  const parked = agent("parked", start, "waiting_for_tool", "root");
  parked.response.plan.completionGate = { reason: "action_not_terminal" };
  parked.response.timeline = [event("progress-1", "assistant", { phase: "commentary", summary: "Before tool wait" })];
  const resumedAt = "2026-10-23T13:59:00Z";
  const resumed = agent("Verified result", later, "done", "opaque-receipt");
  resumed.response.startedAt = resumedAt;
  resumed.response.parentClientTurnId = "root";
  resumed.response.timeline = [
    event("progress-2", "assistant", { phase: "commentary", summary: "After tool wait" }, resumedAt),
    { ...event("reply", "assistant", { phase: "final_answer", summary: "Verified result" }, later), sequence: 2 },
  ];
  const secondUser = user("intervening request", firstCompleted);
  await render([user("root", start), parked, secondUser, resumed]);
  const workTitle = page.locator("[data-agent-turn-process-title]");
  assert.equal(await workTitle.count(), 1, "an automatic continuation has a single work disclosure across dispatches");
  await workTitle.click();
  assert.equal(await page.getByText("Before tool wait", {exact:true}).count(), 1);
  assert.equal(await page.getByText("After tool wait", {exact:true}).count(), 1);
  const rows = await page.locator("[data-conversation-item-id]").evaluateAll(nodes => nodes.map(n => n.dataset.conversationItemId));
  assert.ok(rows.indexOf(parked.id) < rows.indexOf(secondUser.id) && rows.indexOf(secondUser.id) < rows.indexOf(resumed.id));
  await workTitle.click();
  assert.equal(await page.getByText("After tool wait", {exact:true}).count(), 0);
  assert.equal(await page.getByText("Verified result", {exact:true}).count(), 1, "the final answer stays outside the shared disclosure");
  const liveResume = { ...stream("live receipt", resumedAt, "opaque-receipt"), parentClientTurnId: "root",
    timeline: resumed.response.timeline.slice(0, 1) };
  await render([user("root", start), parked, liveResume]);
  assert.equal(await workTitle.count(), 1);
  assert.ok(await page.getByText("After tool wait", {exact:true}).isVisible(), "live continuation expands the same work disclosure");
  await render([user("root", start), resumed, secondUser, parked]);
  assert.equal(await workTitle.count(), 1, "recovered child arriving before parent still renders in one round");
  const recoveredOrder = await page.locator("[data-conversation-item-id]").evaluateAll(nodes => nodes.map(n => n.dataset.conversationItemId));
  assert.ok(recoveredOrder.indexOf(parked.id) < recoveredOrder.indexOf(secondUser.id) && recoveredOrder.indexOf(secondUser.id) < recoveredOrder.indexOf(resumed.id));
  await render([user("root", start), parked, {
    id: "rail-bridge", type: "timeline_event", createdAt: later,
    event: { ...event("rail-bridge-event", "assistant", { phase: "completed", status: "done", summary: "rail boundary" }, later),
      clientTurnId: "root", turnId: "root-turn" },
  }, resumed]);
  const roundRail = page.locator("[data-chat-process-round-rail]").first();
  assert.equal(await roundRail.count(), 1, "a shared process round renders its entries wrapper");
  assert.equal(
    await roundRail.evaluate((node) => getComputedStyle(node).borderLeftWidth),
    "0px",
    "the shared round wrapper must not draw a left continuity rail",
  );
  const shellReplayPath = process.env.VRCFORGE_PROCESS_ROUND_REPLAY_PATH;
  if (shellReplayPath) {
    const history = JSON.parse(readFileSync(shellReplayPath, "utf8"));
    await render(history);
    assert.equal(await workTitle.count(), 1, "original archived wait and resumed shell receipt share one round");
    assert.equal(await page.locator("[data-vrcforge-agent-client-turn]").count(), 2, "both physical run identities remain inspectable");
    assert.doesNotMatch(await page.locator("main").innerText(), /shell is still running|已转入后台处理|Continued in the background/i);
    await workTitle.click();
    for (const card of await page.locator("[data-vrcforge-agent-client-turn]").all()) {
      assert.ok(await card.locator("[data-agent-tool-call-group]").count() > 0, "original tool calls remain available on both sides of the wait");
    }
  }
  const browserPrompt = "The website asks you to confirm your age.";
  const browserTurn = agent(browserPrompt, later, "needs_user_action", "original:question:open-website");
  const questionOwner = questionOwnerReplay || {
    items: [agent("Open this website?", start, "needs_user_action", "original"),
      { id: "open-answer", type: "question_answer", questionId: "open-website", text: "Open this page" }, browserTurn],
    question: { questionId: "confirm-age", status: "pending", sourceTool: "browser", question: browserPrompt,
      originClientTurnId: browserTurn.response.clientTurnId, options: [{ id: "deny", label: "Leave the page as it is" }] },
    ownerItemId: browserTurn.id,
  };
  await render(questionOwner.items);
  await page.evaluate((question) => window.setQuestions([question]), questionOwner.question);
  const browserQuestion = page.locator(`[data-chat-answer-question="${questionOwner.question.questionId}"]`);
  await browserQuestion.waitFor({ timeout: 3000 });
  const questionRound = browserQuestion.locator("xpath=ancestor::*[@data-chat-process-round]");
  assert.equal(await questionRound.locator(`[data-conversation-item-id="${questionOwner.ownerItemId}"]`).count(), 1,
    "the pending action and its originating continuation share a single process round");
  assert.equal(await browserQuestion.count(), 1, "the pending question has one inline entry");
  await page.evaluate(() => window.setQuestions([]));
  await render([
    { ...user("markdown-user", start), text: "Inspect **the project** and `Renderer`." },
    {
      id: "markdown-answer", type: "question_answer", questionId: "markdown-question",
      question: "Review **this project**.\n\n1. Check the editor.\n2. Verify `Renderer`.",
      text: "I checked `Renderer`.\n\n- The editor is open.",
    },
  ]);
  const userMarkdown = page.locator('[data-conversation-item-id="markdown-user"] [data-user-message-bubble]');
  assert.equal(await userMarkdown.locator("strong").innerText(), "the project");
  assert.equal(await userMarkdown.locator("code").innerText(), "Renderer");
  const answerQuestion = page.locator('[data-chat-question-prompt="markdown-question"]');
  assert.equal(await answerQuestion.isVisible(), true, "a historical answered question is visible without interaction");
  const quote = answerQuestion.locator("details");
  assert.equal(await quote.evaluate(node => node.open), false, "only the quoted prompt starts compact");
  await quote.locator("summary").click();
  assert.equal(await quote.evaluate(node => node.open), true, "the complete prompt expands in the same bubble");
  assert.doesNotMatch(await answerQuestion.innerText(), /\*\*/, "the question does not expose synthetic emphasis delimiters");
  assert.equal(await answerQuestion.locator("strong").innerText(), "this project");
  assert.equal(await answerQuestion.locator("ol > li").count(), 2, "the quoted question retains its ordered list");
  assert.equal(await answerQuestion.locator("ol code").innerText(), "Renderer");
  const answerValue = page.locator("[data-question-answer-value]");
  assert.equal(await answerValue.locator("code").innerText(), "Renderer");
  assert.equal(await answerValue.locator("ul > li").innerText(), "The editor is open.");
  assert.ok(await answerValue.locator("ul > li").evaluate((node) => Number(getComputedStyle(node).fontWeight) < 600));
  if (process.env.VRCFORGE_TASK_REPLAY_ONLY !== "1") {
  const referencePrompt = "示例 Question：查看头像截图时，你想先看哪一部分？";
  const referenceTurn = agent(referencePrompt, later, "needs_user_action", "first");
  referenceTurn.response.model = "fixture-question-model";
  referenceTurn.response.timeline = [{
    id: "reference-reply", timestamp: later, sequence: 1, kind: "assistant",
    payload: { summary: referencePrompt, status: "done", phase: "final_answer" },
  }];
  await render([user("first", start), referenceTurn]);
  await page.clock.install();
  await page.evaluate(({ prompt, createdAt, updatedAt }) => window.setQuestions([{
    questionId: "reference-q", status: "pending", originClientTurnId: "first", question: prompt,
    createdAt, updatedAt,
    options: ["脸部细节", "全身效果", "侧面轮廓"].map((label) => ({ id: label, label })),
  }]), { prompt: referencePrompt, createdAt: start, updatedAt: later });
  const questionDock = page.locator("[data-chat-composer-dock] [data-chat-question-dock]");
  const questionEntry = page.locator('[data-chat-answer-question="reference-q"]');
  const questionButton = page.locator("[data-open-sidebar-questions]");
  await questionEntry.waitFor({ timeout: 3000 });
  assert.equal(await page.locator("[data-chat-question-dock]").count(), 0, "settled questions stay collapsed until opened");
  assert.equal(await questionEntry.count(), 1, "the original unanswered prompt retains its inline action");
  await questionButton.click();
  await questionDock.waitFor();
  assert.equal(await page.locator("aside [data-chat-question-dock]").count(), 0);
  await page.clock.runFor(30_000);
  assert.equal(await questionDock.count(), 1, "idle time does not close an explicitly opened question");
  await questionDock.getByRole("button", { name: /close|关闭/i }).click();
  assert.equal(await questionDock.count(), 0, "close hides the question card");
  await questionButton.click();
  await questionDock.locator("[data-question-reply-in-chat]").click();
  await page.locator("[data-question-reply-mode]").waitFor();
  assert.equal(await questionDock.count(), 0, "explicit Reply in Chat uses the existing composer");
  await page.locator("[data-question-reply-mode] button").click();
  await questionDock.waitFor();
  await questionDock.getByRole("button", { name: /脸部细节/ }).click();
  const referenceAnswer = page.locator('[data-question-answer="reference-q"]');
  await referenceAnswer.waitFor();
  assert.equal(await questionEntry.count(), 0, "the answered question leaves no pending action");
  assert.equal(await questionDock.count(), 0);
  assert.equal(await referenceAnswer.locator("[data-chat-question-prompt]").count(), 0, "the original assistant prompt is kept in its original turn without duplication");
  const referenceQuote = page.locator('[data-chat-question-prompt="reference-q"]');
  assert.equal(await referenceQuote.isVisible(), true, "the question remains visible as soon as the answer arrives");
  assert.equal(await referenceAnswer.locator("[data-question-answer-value]").innerText(), "脸部细节");
  assert.equal(await referenceAnswer.locator("[data-question-answer-value]").isVisible(), true);
  assert.equal(await referenceQuote.innerText(), referencePrompt);
  await page.evaluate(() => window.setQuestions([]));
  const historicalTurn = agent("historic final reply", later, "done", "first");
  historicalTurn.response.timeline = [{
    id: "historic-question", timestamp: start, sequence: 1, kind: "assistant",
    payload: { summary: referencePrompt, status: "done", phase: "commentary" },
  }];
  await render([user("first", start), historicalTurn,
    { id: "historic-answer", type: "question_answer", questionId: "historic-q", question: referencePrompt, text: "脸部细节" },
    { id: "historic-answer-2", type: "question_answer", questionId: "historic-q", question: referencePrompt, text: "侧面轮廓" },
  ]);
  assert.equal(await page.locator('[data-chat-question-prompt="historic-q"]').count(), 1, "an unattributed answer shows its prompt once, not per revision");
  assert.equal(await page.locator('[data-question-answer="historic-q"] [data-user-message-bubble]').count(), 2);
  assert.equal(await page.locator('[data-question-answer="historic-q"] [data-question-answer-anchor]:visible').count(), 2);

  const openingAnswer = { id: "opening-answer", type: "question_answer", questionId: "opening-q", question: referencePrompt, text: "脸部细节" };
  await render([agent(referencePrompt, later, "done", "opening"), openingAnswer]);
  assert.equal(await page.locator('[data-question-answer="opening-q"] [data-chat-question-prompt]').isVisible(), true,
    "the opening question keeps its prompt visible without interaction");

  await render([user("first", start), stream("running", nextDay, "first")]);
  assert.equal(await separators.count(), 0, "first task and its long-running model request have no between-task separator");
  await render([user("first", start), agent("pending", later, "needs_user_action", "first"),
    { id: "answer", type: "question_answer", questionId: "question", text: "continue" }, stream("question-continuation", nextDay)]);
  assert.equal(await separators.count(), 0, "question answer and continuation remain the unfinished task even across dates");
  const questionAnswer = { id: "visual-answer", type: "question_answer", questionId: "visual-q", text: "The left shoulder still clips." };
  const visualQuestion = {
    questionId: "visual-q", kind: "visual_checkpoint", status: "answered", sessionId: "question-replay",
    questionFeedbackRevision: 2, runtimeContinuationStatus: "claimed",
  };
  const visualCid = "original:question:visual-q:feedback:2";
  const liveVisualRun = { sessionId: visualQuestion.sessionId, clientTurnId: visualCid, turnId: "visual-runtime", status: "running", startedAt: nextDay };
  const activity = page.locator("[data-chat-current-activity]");
  await render([questionAnswer]);
  await page.evaluate(({ question, cid }) => {
    window.setQuestions([{
      ...question, runtimeContinuationStatus: "queued",
      runtimeContinuation: { sessionId: question.sessionId, clientTurnId: cid, status: "queued" },
    }]);
  }, { question: visualQuestion, cid: visualCid });
  await activity.waitFor({ timeout: 3000 });
  assert.match(await activity.innerText(), /Preparing/i, "an admitted answer shows preparation before the runtime starts");
  await page.evaluate(({ question, run }) => {
    window.setQuestions([question]);
    window.setRuns([run]);
  }, { question: visualQuestion, run: liveVisualRun });
  await activity.waitFor({ timeout: 3000 });
  await activity.getByRole("status").getByText("Working on it", { exact: true }).waitFor({ timeout: 3000 });
  assert.equal(await activity.count(), 1, "a question continuation uses one activity row");
  await page.evaluate(run => window.setRuns([{ ...run, status: "completed", nextStep: "done" }]), liveVisualRun);
  await activity.waitFor({ state: "detached", timeout: 3000 });
  await page.evaluate(question => {
    window.setQuestions([{ ...question, runtimeContinuationStatus: "delivered", runtimeContinuationClientTurnId: "original:question:visual-q:feedback:2" }]);
    window.setRuns([]);
  }, visualQuestion);
  await render([questionAnswer, stream("question-continuation:" + visualCid, nextDay, visualCid)]);
  assert.equal(await activity.count(), 0, "a stale live row cannot outrank a settled answer when its run leaves the snapshot");
  await page.evaluate(() => window.setQuestions([]));
  await render([user("first", start), agent("approval", later, "approval", "first"),
    { id: "approval-result", type: "result", approvalId: "approval", createdAt: nextDay }, stream("approval-continuation", nextDay)]);
  assert.equal(await separators.count(), 0, "approval and result do not create a new task boundary");
  await render([user("first", start), { ...agent("interrupted", later, "interrupted", "first"),
    response: { ...agent("interrupted", later, "interrupted", "first").response, continuationSource: "foreground_interrupted", status: "interrupted" } },
    user("followup-after-transport", nextDay), stream("resumed-after-transport", nextDay, "followup-after-transport")]);
  assert.equal(await separators.count(), 0, "transport interruption does not finish the logical Agent task");
  await render([user("first", start), agent("failed", later, "failed", "first"), user("followup-after-failure", nextDay)]);
  assert.equal(await separators.count(), 0, "runtime failure is not Agent task completion");
  await render([user("first", start), agent("done", later, "done", "first"), user("next", nextDay), stream("next-running", nextDay, "next")]);
  assert.equal(await separators.count(), 1, "completed task followed by next user task receives one date separator");
  const markerOwner = await separators.first().evaluate((node) => node.parentElement.getAttribute("data-conversation-item-id"));
  assert.equal(markerOwner, "next-running", "projected initial user owns boundary instead of an arbitrary assistant timestamp");

  await render([user("first", start), agent("done", later, "done", "first"), user("near", "2026-10-23T14:01:00Z")]);
  assert.equal(await separators.count(), 0, "existing quiet-period threshold is preserved");
  await render([user("first", start), agent("done", firstCompleted, "done", "first"), user("next", nextStarted), agent("next-done", nextDay, "done", "next")]);
  assert.equal(await separators.count(), 1, "marker survives settling the next task without using its completion time");
  const settledLabel = await separators.innerText();
  await render([user("first", start), agent("done", firstCompleted, "done", "first"), user("next", nextStarted), stream("next-live", nextDay, "next")]);
  assert.equal(await separators.innerText(), settledLabel, "live and durable projections show the same user-start marker");
  await render([user("first", start), agent("pending", later, "needs_user_action", "first"), user("answer-as-user", nextDay), stream("answered-running", nextDay, "answer-as-user")]);
  assert.equal(await separators.count(), 0, "legacy user-shaped question answer continues the pending task");
  await render([user("first", start), agent("done", firstCompleted, "done", "first"), stream("recovered-request", nextDay, "first")]);
  assert.equal(await separators.count(), 0, "resaved runtime request cannot become a new user task");
  const midnightEnd = new Date(2026, 9, 23, 23, 59).toISOString();
  const midnightStart = new Date(2026, 9, 24, 0, 1).toISOString();
  await render([user("first", start), agent("midnight-done", midnightEnd, "done", "first"), user("after-midnight", midnightStart)]);
  assert.equal(await separators.count(), 1, "crossing local midnight still separates completed tasks without waiting thirty minutes");
  await render([user("first", start), agent("done", undefined, "done", "first"), user("unknown-end", nextDay)]);
  assert.equal(await separators.count(), 0, "unknown prior completion time does not invent a boundary date");
  if (replay) {
    const snapshots = replay.items.filter((item) => item.type !== "streaming");
    // Replay the canonical pending question with its later continuation overlay.
    await render([...snapshots, stream("question-overlay", "2026-10-23T21:41:00Z", "question-runtime")]);
    assert.equal(await separators.count(), 0, "canonical interrupted-recovery chat and question overlay stay in one task");
    if (overlay) {
      const live = { ...stream("question-continuation:" + overlay.run.clientTurnId, overlay.run.startedAt, overlay.run.clientTurnId), timeline: overlay.timeline.events };
      await render([...snapshots, live]);
      assert.equal(await separators.count(), 0, "real question runtime events do not split the original task");
      const beforeRestore = await separators.count();
      await render(JSON.parse(JSON.stringify([...snapshots, live, { ...live, id: "runtime-activity:" + overlay.run.clientTurnId }])));
      assert.equal(await separators.count(), beforeRestore, "duplicate restore overlay cannot introduce a date marker");
    }
  }
  }
  if (taskReplay) {
    await page.evaluate((questions) => window.setQuestions(questions), taskReplay.questions);
    await render(taskReplay.items);
    const humanAnswer = page.locator("[data-question-answer]");
    assert.equal(await humanAnswer.locator("[data-user-message-bubble]").count(), 1, "human answer is one user bubble within the existing task");
    const fullQuestion = humanAnswer.locator("[data-question-answer-question]");
    assert.equal(await fullQuestion.count(), 1, "the complete original question is quoted on the first line of the answer bubble");
    assert.equal(await fullQuestion.innerText(), taskReplay.questions[0].question, "legacy answer uses the full exact-qid question without truncating to its header");
    assert.equal(await humanAnswer.locator("[data-question-answer-value] strong").count(), 0, "the answer's ordinary text is not made bold with the question");
    assert.notEqual(await fullQuestion.evaluate((node) => getComputedStyle(node.querySelector(".chat-markdown")).color), await humanAnswer.locator("[data-question-answer-value]").evaluate((node) => getComputedStyle(node.querySelector(".chat-markdown")).color), "the quoted question is visually secondary");
    assert.ok(await humanAnswer.locator("[data-question-answer-value]").evaluate((node) => Number(getComputedStyle(node).fontWeight) < 600), "the answer retains ordinary font weight");
    assert.equal(await fullQuestion.isVisible(), true, "the recovered question remains visible without interaction");
    const questionBounds = await humanAnswer.locator("[data-question-answer-question]").boundingBox();
    const answerValueBounds = await humanAnswer.locator("[data-question-answer-value]").boundingBox();
    assert.ok(questionBounds.y + questionBounds.height <= answerValueBounds.y, "the complete question occupies the line above the answer");
    assert.ok((await humanAnswer.locator("[data-question-answer-value]").innerText()).includes(taskReplay.questions[0].answer.slice(0, 20)), "the next line retains the actual answer");
    const answerBlock = page.locator("[data-conversation-item-id]").filter({ has: page.locator("[data-question-answer]") });
    const continuationBlock = page.locator("[data-conversation-item-id]").filter({ has: page.locator("[data-conversation-streaming-turn]") });
    const answerBounds = await answerBlock.boundingBox();
    const continuationBounds = await continuationBlock.boundingBox();
    assert.ok(continuationBounds.y - answerBounds.y - answerBounds.height <= 16,
      "answer and continuation use continuous task spacing instead of the gap reserved for a new task");
    const tasks = page.locator("[data-chat-task]");
    const taskOwners = await tasks.evaluateAll((nodes) => nodes.map((node) => node.getAttribute("data-chat-task")));
    assert.equal(new Set(taskOwners).size, 1, "original question, answer, and exact runtime continuation stay in one visible logical task");
    assert.equal(taskOwners.length, 3, "original run, answer, and continuation retain their separate runtime presentation");
    assert.equal(await tasks.locator("[data-vrcforge-agent-client-turn]").count(), 1, "original asking run remains inside its logical task");
    assert.equal(await tasks.locator("[data-question-answer]").count(), 1, "actual user answer stays visible in the same logical task");
    assert.equal(await tasks.locator("[data-conversation-streaming-turn]").count(), 1, "the actual question continuation does not start a second task card");
    assert.equal(await separators.count(), 0, "the actual answer does not insert a completed-task separator");
    assert.ok((await page.locator("main").innerText()).includes(taskReplay.questions[0].answer.slice(0, 20)), "actual answer content is retained");
    assert.equal(await tasks.locator("[data-turn-initial-user]").count(), 1, "answering does not duplicate the original user prompt");
    assert.equal(await page.locator("[data-chat-task-continuation]").count(), 2, "answer and follow-on run keep visibly continuous task spacing");
    if (process.env.VRCFORGE_TASK_EVIDENCE_DIR) {
      await page.locator("main").screenshot({path:process.env.VRCFORGE_TASK_EVIDENCE_DIR + "/question-task-continuation.png"});
    }
  }
  for (const phase of ["preparing", "waiting_for_model", "running_tool", "waiting_for_approval", "verifying"]) {
    await render([{ ...stream("status-spacing", start), phase, text: "Complete the requested editor action, then reply so the inspection can continue." }]);
    const body = await page.locator("[data-conversation-streaming-turn] [data-chat-quote-content]").boundingBox();
    const status = await page.locator("[data-chat-current-activity]").boundingBox();
    const gap = status.y - body.y - body.height;
    activitySpacing.push({ phase, gap });
  }
  assert.deepEqual(errors, [], "real ChatWorkspace renders without browser errors");
  }
  const actionSummary = {
    completedWork: "Prepared the target scene.",
    userAction: "Apply the settings in the editor window.",
    afterUserAction: "Verify the updated bindings.",
  };
  const actionTurn = agent("action-wait", undefined, "needs_user_action", "action-turn");
  Object.assign(actionTurn.response, {
    turnId: "action-runtime", sessionId: "question-replay", status: "blocked",
    timeline: [event("action-progress", "assistant", { phase: "commentary", summary: "The editor window is open." })],
  });
  actionTurn.response.plan.reply = "";
  actionTurn.response.plan.businessStatus = {
    code: "question_pending", questionId: "action-q", userActionSummary: actionSummary,
  };
  actionTurn.response.plan.completionGate = { status: "needs_user_action", reason: "question_pending", questionId: "action-q" };
  const actionReplay = actionWaitReplay || {
    items: [user("original-action", start, "action-turn"), actionTurn],
    question: { questionId: "action-q", sessionId: "question-replay", originClientTurnId: "action-turn",
      originTurnId: "action-runtime", status: "pending", sourceTool: "call_user", kind: "decision", createdAt: later,
      question: actionSummary.userAction, userActionSummary: actionSummary, blocking: false, needsUserAction: true, updatedAt: later,
      options: [{ id: "done", label: "Done", value: "settings-applied" }, { id: "blocked", label: "Something went wrong" }] },
    expectedAnswer: { id: "action-q", option: "done", value: "settings-applied" },
  };
  const actionPage = await browser.newPage({ locale: actionReplay.locale || "en-US", viewport: { width: 540, height: 720 } });
  actionPage.on("pageerror", (error) => errors.push(error.message));
  actionPage.setDefaultTimeout(6000);
  await actionPage.goto(`http://127.0.0.1:${server.address().port}`);
  const waiting = actionPage.locator("[data-chat-user-action]");
  const paused = actionPage.locator("[data-chat-awaiting-user]");
  const actionHeader = actionPage.locator("[data-agent-turn-process-title]").first();
  const expanded = () => actionHeader.evaluate(node => node.closest("button").ariaExpanded);
  const done = waiting.getByRole("button", { name: actionReplay.doneLabel || "Done", exact: true });
  for (let attempt = 0; attempt < 2; attempt += 1) {
    if (attempt) await actionPage.reload();
    await actionPage.waitForFunction(() => typeof window.setConversation === "function");
    await actionPage.evaluate(items => window.setConversation(items), actionReplay.items);
    if (!actionWaitReplay) {
      await actionPage.locator("[data-chat-user-action-awaiting-receipt]").waitFor();
      assert.equal(await paused.count(), 1);
      assert.equal(await expanded(), "true");
      assert.equal(await done.count(), 0, "only a loaded question receipt can answer a waiting turn");
    }
    await actionPage.evaluate(question => window.setQuestions([question]), actionReplay.question);
    await waiting.waitFor();
    assert.equal(await waiting.count(), 1, "a waiting action appears once, including after reload");
    assert.equal(await actionPage.locator("[data-chat-question-dock], [data-vrcforge-terminal-status=question_pending]").count(), 0);
    assert.equal(await done.count(), 1, "there is one completion button");
    if (!actionWaitReplay) {
      assert.equal(await paused.count(), 1);
      assert.equal(await actionPage.locator("[data-user-action-summary]").count(), 1);
      assert.equal(await actionPage.locator("[data-chat-round-pending-actions] [data-chat-user-action]").count(), 1);
      assert.deepEqual(await waiting.locator("dd").allTextContents(), Object.values(actionSummary));
      assert.equal(await waiting.getByRole("button", { name: /Something went wrong/ }).count(), 1,
        "semantic alternatives remain available");
      if (!attempt) {
        await waiting.locator("input").fill("Applied manually");
        await waiting.locator("input").press("Enter");
        await actionPage.locator("[data-question-answer]").waitFor();
        assert.deepEqual(await actionPage.evaluate(() => window.answerCalls), [{ id: "action-q", option: "custom", value: "Applied manually" }]);
        assert.equal(await paused.count(), 0);
        assert.equal(await expanded(), "true");
      }
    }
  }
  if (process.env.VRCFORGE_ACTION_WAIT_EVIDENCE) {
    await waiting.screenshot({ path: process.env.VRCFORGE_ACTION_WAIT_EVIDENCE });
  }
  const actionY = (await waiting.boundingBox()).y;
  await done.click();
  await actionPage.locator("[data-question-answer]").first().waitFor();
  assert.deepEqual(await actionPage.evaluate(() => window.answerCalls), [actionReplay.expectedAnswer]);
  assert.equal(await waiting.count(), 0, "the answered action stops waiting");
  if (!actionWaitReplay) {
    const compact = actionPage.locator("[data-question-answer]");
    assert.equal(await paused.count(), 0);
    assert.equal(await expanded(), "true");
    assert.ok(Math.abs((await compact.boundingBox()).y - actionY) < 2);
    await actionPage.evaluate(q => window.setQuestions([q]), actionReplay.question);
    await actionPage.waitForTimeout(80);
    assert.equal(await actionPage.locator("[data-chat-user-action], [data-chat-awaiting-user]").count(), 0, "late pending receipt cannot reopen an answered action");
    const resume = { ...stream("resume", nextDay), parentTurnId: "action-runtime", sessionId: "question-replay" };
    await actionPage.evaluate(item => window.setConversation(items => [...items, item]), resume);
    await actionPage.locator("[data-chat-current-activity]").first().waitFor();
    assert.equal(await actionPage.locator("[data-chat-process-round]").count(), 1);
    assert.equal(await expanded(), "true");
    assert.ok(Math.abs((await compact.boundingBox()).y - actionY) < 2);
    for (const status of ["done", "failed", "cancelled"]) {
      const end = agent("resume", nextDay, status);
      Object.assign(end.response, { parentTurnId: "action-runtime", sessionId: "question-replay" });
      await actionPage.evaluate(item => window.setConversation(items => [...items.slice(0, -1), item]), end);
      if (status === "cancelled") {
        await actionPage.locator("[data-agent-turn-cancelled]").waitFor();
        assert.equal(await expanded(), "true", "stopping the continuation retains the whole round");
        await actionHeader.click();
        assert.equal(await expanded(), "false");
        assert.equal(await compact.count(), 1, "the answer stays visible when manually folded");
      } else {
        await actionPage.waitForFunction(() => document.querySelector("[data-agent-turn-process-title]")?.closest("button").ariaExpanded === "false");
      }
      assert.equal(await paused.count(), 0);
    }
    const independent = { ...stream("independent", start, "action-turn"), turnId: "action-runtime" };
    await actionPage.evaluate(item => window.setConversation([item]), independent);
    await waiting.waitFor();
    assert.equal(await paused.count(), 0, "a nonblocking request leaves ongoing work running");
    const failed = agent("failed", later, "planner_failed", "action-turn");
    failed.response.turnId = "action-runtime";
    await actionPage.evaluate(item => window.setConversation([item]), failed);
    await actionPage.waitForFunction(() => document.querySelector("[data-agent-turn-process-title]")?.closest("button").ariaExpanded === "false");
    assert.equal(await paused.count(), 0);
  }
  const completed = agent("normal-turn", later);
  completed.response.status = "completed";
  completed.response.timeline = [event("normal-final", "assistant", {
    phase: "final_answer", messageId: "normal-final", summary: "Verified normally",
  })];
  await actionPage.evaluate(item => { window.setQuestions([]); window.setConversation([item]); }, completed);
  await actionPage.getByText("Verified normally", { exact: true }).waitFor();
  assert.equal(await actionPage.locator("[data-chat-user-action], [data-chat-user-action-awaiting-receipt]").count(), 0,
    "normal completion does not show a user-action card");
  await actionPage.close();
  assert.deepEqual(errors, []);
  // Keep the independent action and reload checks reachable when spacing regresses.
  for (const { phase, gap } of activitySpacing) {
    assert.ok(Math.abs(gap - 12) <= 1, `${phase}: compact activity spacing should be 12 px (gap=${gap})`);
  }
  console.log(process.env.VRCFORGE_ACTION_WAIT_ONLY === "1"
    ? "PASS user-action closing card, refresh, answer, and normal completion"
    : "PASS full-task date boundaries, question/approval continuation, user-action closing card, and canonical replay");
} finally {
  await browser?.close();
  server.closeAllConnections();
  await new Promise((resolveClose) => server.close(resolveClose));
}
