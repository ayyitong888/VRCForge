import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { build } from "esbuild";
import { chromium } from "playwright";
import postcss from "postcss";
import tailwind from "tailwindcss";

const replayPath = process.env.VRCFORGE_APPROVAL_COMPOSER_REPLAY;
const replay = replayPath ? JSON.parse(readFileSync(replayPath, "utf8")) : undefined;
const chat = replay?.chat ?? {
  id: "project-chat",
  sessionId: "project-session",
  projectPath: "D:/TestProject",
  items: [{ id: "request", type: "user", text: "Restore the saved checkpoint." }],
};
const approval = replay?.approval ?? {
  id: "restore-approval",
  status: "pending",
  projectRoot: chat.projectPath,
  targetTool: "vrcforge_restore_checkpoint",
  arguments: { checkpointId: "saved-checkpoint", restoreMode: "history" },
  allowFutureEligible: false,
  taskContext: { objective: "Confirm the requested project operation. ".repeat(150) },
};
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import React, { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { ChatWorkspace } from "./src/components/chat/chat-workspace";
import { ChatPresentation } from "./src/components/chat/chat-presentation";
import { ChatHistory } from "./src/components/chat/chat-history";
import { ChatAttention } from "./src/components/chat/chat-attention";
import { ChatInputDock } from "./src/components/chat/chat-input-dock";
    import { PendingApprovalsStrip } from "./src/components/approvals/pending-approvals-strip";
    import { RightRuntimeSidebar } from "./src/features/runtime/runtime-sidebar";
    import { useApprovalExecution } from "./src/features/approvals/use-approval-execution";
    import { questionAnswerItem } from "./src/lib/question-answer";
    import { pendingApprovalOwner, pendingApprovalReviewTarget, pendingQuestionReviewTargets, runtimeProgressOwner } from "./src/lib/runtime-scope";
    import { initializeI18n, setLocale } from "./src/i18n";
    const chat = ${JSON.stringify(chat)};
    const approval = ${JSON.stringify(approval)};
    const noop = () => {};
    async function mount() {
      await initializeI18n();
      await setLocale("en-US");
      createRoot(document.getElementById("root")).render(location.search ? <NavigationFixture /> : <Fixture />);
    }
    window.composerSubmitted = 0;
    function Fixture() {
      const [input, setInput] = useState("");
      const [approvals, setApprovals] = useState([]);
      const [approvalOpen, setApprovalOpen] = useState(false);
      const [history, setHistory] = useState([]);
      const [questions, setQuestions] = useState([]);
      const [reviewQuestionReveal, setReviewQuestionReveal] = useState(null);
      const [pendingReplyQuestionId, setPendingReplyQuestionId] = useState("");
      window.showDecision = (items, questions, approvals) => {
        setHistory(items);
        setQuestions(questions);
        setApprovals(approvals);
      };
      window.resume = item => setHistory(items => [...items, item]);
      window.showTestQuestion = (live) => {
        setReviewQuestionReveal(null);
        setQuestions([{ questionId: "question", status: "pending", sessionId: chat.sessionId,
          originClientTurnId: "question-turn", question: "Which side should we check?", options: [{ id: "front", label: "Front" }] }]);
        setHistory(live ? [{ id: "question-live", type: "streaming", clientTurnId: "question-turn", sessionId: chat.sessionId, text: "" }]
          : [{ id: "question-settled", type: "agent", response: { ok: true, status: "blocked", sessionId: chat.sessionId,
            clientTurnId: "question-turn", turnId: "question-backend-turn", plan: { summary: "", nextStep: "needs_user_action" } } }]);
      };
      window.showNextSpeech = () => setHistory((items) => [...items, {
        id:"next-speech", type:"streaming", clientTurnId:"later-agent-turn", sessionId:chat.sessionId,
        text:"I checked the scene and will review the assets next.",
      }]);
      window.setTestHistory = (hasHistory) => setHistory(hasHistory ? chat.items : []);
      window.showTestApproval = () => setApprovals([approval]);
      const execution = useApprovalExecution({
        endpoint: location.origin, activeRuntimeProjectPath: chat.projectPath,
        checkpointsVisible: false,
        pendingApprovalItems: approvals, externalApprovalItems: [],
        setRuntimeNotice: noop, setError: (error) => { window.approvalError = error; },
        appendToChat: noop, chatIdForSessionId: () => chat.id,
        refresh: async () => { setApprovals([]); setHistory(chat.items); }, refreshRuntimeRuns: async () => {},
        loadCheckpoints: async () => { window.checkpointsRefreshed = (window.checkpointsRefreshed || 0) + 1; },
        reloadChatStorageState: async () => false,
      });
      const pending = approvals.filter(execution.awaitingDecision);
      const chatApprovals = [...pending, ...execution.executingApprovals];
      return <div className="flex min-h-0 flex-1"><ChatPresentation
        conversation={history} runtimeRuns={[]} agentQuestions={questions} runtimeSessionId={chat.sessionId}
        scopedPendingApprovals={chatApprovals}
        reviewQuestionReveal={reviewQuestionReveal}
        onReopenQuestion={(questionId) => setReviewQuestionReveal({questionId})}
        pendingReplyQuestionId={pendingReplyQuestionId} onReplyInChat={setPendingReplyQuestionId}
        onDismissQuestion={() => setReviewQuestionReveal(null)}
        onAnswerQuestion={(id, choice, value) => {
          const option = choice.selectedOptionId ?? choice.answerAction;
          window.answeredOption = option;
          const question = questions.find(q => q.questionId === id);
          if (question.blocking) setHistory(items => [...items, questionAnswerItem({
            ...question, answeredAt: new Date().toISOString(), ...choice,
          }, value)]);
          setQuestions([]);
        }}
        sessionHandoffSourceChatId={chat.id}
      >
        {({ history, dock, attention }) => (
          <ChatWorkspace
            history={<ChatHistory view={history} hasQueue={false}
              sending={false} backgroundGoalDeliveries={[]} backgroundGoalProviderWarnings={[]}
              approvalActions={execution.approvalActions} pendingApprovalForResponse={execution.pendingApprovalForResponse}
              onApprove={execution.approveShell} onReject={execution.rejectShell}
              onModifyApproval={execution.modifyApprovalInComposer} onConversationScroll={noop} onBeginReading={noop}
              onConversationMouseUp={noop}
            />}
            dock={<ChatInputDock view={dock}
              input={input} setInput={setInput} inputSuggestion="Check the result" sending={false} queueAllowed={false}
              onSubmit={(event) => { event?.preventDefault(); window.composerSubmitted++; }} onSwitchMode={noop}
              commands={[]} actions={[]} attachments={[]} projects={[]} activeGoal={null} disabledReason=""
              focusInput={Boolean(pendingReplyQuestionId)} onCancelReply={() => setPendingReplyQuestionId("")}
              scopedPendingApprovals={chatApprovals} approvalActions={execution.approvalActions}
              onApprove={execution.approveShell} onReject={execution.rejectShell}
              onModifyApproval={execution.modifyApprovalInComposer}
              attention={<ChatAttention view={attention}
                activeGoal={null} onCancelReply={() => setPendingReplyQuestionId("")}
              />}
            />}
          />
        )}
      </ChatPresentation>
        <div style={{width:320,flexShrink:0}}><RightRuntimeSidebar runtimeConnected loadingUnityStatus={false} workspaceProjectLabel="Fixture"
          workspaceProjectType="general" projectWorkspace authorizationStatus={{source:"none",status:"unknown"}}
          agentProgress={[]} userAttachmentSources={[]} approvalsLoaded pendingApprovals={pending.length}
          pendingItems={questions.map((question) => ({id:question.questionId, kind:"question", title:question.question,
            chatTitle:"Fixture", onOpen:() => setReviewQuestionReveal({questionId:question.questionId})}))}
          approvalPanel={approvalOpen ? <PendingApprovalsStrip approvals={pending} actions={execution.approvalActions}
            loading={false} onApprove={execution.approveShell} onReject={execution.rejectShell} /> : undefined}
          workspaceSummary={null} activeDesktopActions={[]} refreshUnityStatus={noop} providerTestAttempted={false}
          onHideSidebar={noop} onOpenPendingApprovals={() => setApprovalOpen((value) => !value)}
          localizeHealthMessage={() => ""} /></div>
      </div>;
    }
    function NavigationFixture() {
      const chats = ["different", "todo", "approval", "otherApproval", "question", "otherQuestion"].map((id) => ({
        id, sessionId: id + "-session", projectPath: "D:/NavigationFixture", items: [],
      }));
      const [active, setActive] = useState(chats[0].id);
      const [approvalOpen, setApprovalOpen] = useState(false);
      const [approvalReveal, setApprovalReveal] = useState(null);
      const [reviewQuestionReveal, setReviewQuestionReveal] = useState(null);
      const approvals = chats.slice(2, 4).map(({ id, sessionId, projectPath }) => ({
        id, status: "pending", projectRoot: projectPath, targetTool: "vrcforge_restore_checkpoint", taskContext: { sessionId },
      }));
      const questions = [chats[4], chats[4], chats[5], chats[5]].map((chat, index) => ({
        questionId: "pending-" + index, status: "pending", sessionId: chat.sessionId, projectRoot: chat.projectPath,
        question: "Question " + (index+1) + " in " + chat.id + "?", options: [{ id: "continue", label: "Continue" }],
      }));
      const questionReview = pendingQuestionReviewTargets(chats, questions, active);
      const openApproval = (approval) => {
        const owner = pendingApprovalOwner(approval, chats);
        if (!owner) return false;
        setActive(owner.id);
        setApprovalReveal({ approvalId: approval.id });
        setApprovalOpen(true);
        return true;
      };
      return <div className="flex min-h-0 flex-1">
        <output data-fixture-active-chat>{active}</output>
        <ChatPresentation
        conversation={[]} runtimeRuns={[]}
        agentQuestions={questions.filter((question) => question.sessionId === active + "-session")}
        reviewQuestionReveal={reviewQuestionReveal?.chatId === active ? reviewQuestionReveal : null}
        onAnswerQuestion={noop} onDismissQuestion={() => setReviewQuestionReveal(null)}
        sessionHandoffSourceChatId={active}
      >
        {({ history, dock, attention }) => (
          <ChatWorkspace
            history={<ChatHistory view={history} hasQueue={false}
              sending={false} backgroundGoalDeliveries={[]} backgroundGoalProviderWarnings={[]} approvalActions={{}}
              pendingApprovalForResponse={() => null} onConversationScroll={noop} onConversationMouseUp={noop} onBeginReading={noop}
            />}
            dock={<ChatInputDock view={dock}
              input="" setInput={noop} sending={false} queueAllowed={false} onSubmit={noop} onSwitchMode={noop}
              commands={[]} actions={[]} attachments={[]} projects={[]} activeGoal={null} disabledReason=""
              scopedPendingApprovals={[]} approvalActions={{}}
              attention={<ChatAttention view={attention}
                activeGoal={null}
              />}
            />}
          />
        )}
      </ChatPresentation>
        <div style={{ width: 320, flexShrink: 0 }}><RightRuntimeSidebar runtimeConnected loadingUnityStatus={false}
          workspaceProjectLabel="Fixture" workspaceProjectType="unity" projectWorkspace authorizationStatus={{ source:"none", status:"unknown" }}
          agentProgress={[{ progressId: "step", title: "Inspect the fixture", sessionId: chats[1].sessionId, projectRoot: chats[1].projectPath }]}
          onOpenTodo={(progress) => {
            const owner = runtimeProgressOwner(progress, chats);
            if (owner) setActive(owner.id);
          }}
          userAttachmentSources={[]} approvalsLoaded pendingApprovals={approvals.length}
          onOpenPendingApprovals={() => openApproval(pendingApprovalReviewTarget(approvals, chats, active))}
          approvalPanel={approvalOpen ? <PendingApprovalsStrip approvals={approvals} actions={{}} loading={false}
            onApprove={noop} onReject={noop} onOpenConversation={openApproval} reveal={approvalReveal} /> : undefined}
          pendingItems={questionReview.targets.map(({chat, question}) => ({
            id: question.questionId, kind: "question", title: question.question, chatTitle: chat.id,
            onOpen: () => {
              setActive(chat.id);
              setReviewQuestionReveal({ chatId: chat.id, questionId: question.questionId });
            },
          }))}
          workspaceSummary={null} activeDesktopActions={[]} refreshUnityStatus={noop} providerTestAttempted={false}
          onHideSidebar={noop} localizeHealthMessage={() => ""} /></div>
      </div>;
    }
    void mount();
  ` },
  bundle: true, write: false, platform: "browser", format: "iife", jsx: "automatic",
});
const css = (await postcss([tailwind("tailwind.config.ts")]).process(
  "@tailwind base; @tailwind utilities; " + readFileSync("src/theme.css", "utf8"), { from: "src/styles.css" },
)).css;
const browser = await chromium.launch({
  headless: true,
  channel: process.env.VRCFORGE_BROWSER_CHANNEL || (process.platform === "win32" ? "msedge" : undefined),
});
try {
  for (const hasHistory of [true, false]) {
    const page = await browser.newPage({ viewport: { width: 960, height: 520 } });
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    const requests = [];
    let releaseApproval;
    const approvalResponse = new Promise((resolve) => { releaseApproval = resolve; });
    await page.route("http://approval-composer.test/**", async (route) => {
      const pathname = new URL(route.request().url()).pathname;
      if (pathname === "/") return route.fulfill({
        contentType: "text/html", body: '<main id="root" class="flex h-screen flex-col"></main>',
      });
      if (pathname !== `/api/app/agent/approvals/${encodeURIComponent(approval.id)}/approve`) return route.abort();
      requests.push(route.request().postDataJSON());
      await approvalResponse;
      await route.fulfill({ json: {
        ok: true, approval: { ...approval, status: "approved" },
        execution: { targetTool: approval.targetTool, status: "applied", result: { ok: true } },
      } });
    });
    await page.goto("http://approval-composer.test/");
    await page.addStyleTag({ content: css });
    await page.addScriptTag({ content: bundle.outputFiles[0].text });
    const input = page.locator("[data-chat-composer-dock] textarea");
    await input.waitFor();
    await page.evaluate((value) => window.setTestHistory(value), hasHistory);
    await page.locator(hasHistory ? "[data-chat-history-scroll]" : "[data-empty-chat-content]").waitFor({ state: "attached" });
    await page.evaluate(() => window.showTestApproval());
    const card = page.locator("[data-runtime-approval-panel]");
    const approvalEntry = page.locator('[data-vrcforge-status="approval"]');
    await approvalEntry.waitFor();
    assert.equal(await card.count(), 0, "settled approval stays collapsed until the right-side button is used");
    const composerDock = page.locator("[data-chat-composer-dock]");
    assert.equal(await composerDock.locator("[data-scoped-pending-approval]").count(), 0);
    const review = composerDock.getByRole("button", { name: "Review request", exact: true });
    await review.press("Enter");
    await composerDock.getByRole("button", { name: "Allow once", exact: true }).waitFor();
    if (!replay) assert.match(await composerDock.innerText(), /A full restore replaces later edits.*deletes files/);
    assert.equal(requests.length, 0, "reviewing the pending request does not approve it");
    const permanentChoice = 'button[aria-haspopup="menu"]';
    assert.equal(await composerDock.locator("[data-scoped-pending-approval]").locator(permanentChoice).count(), 0);
    const collapse = composerDock.getByRole("button", { name: "Collapse request", exact: true });
    assert.ok(await collapse.evaluate((button) => button === document.activeElement),
      "the review toggle retains focus as keyboard users expand it");
    await collapse.click();
    assert.equal(await composerDock.getByRole("button", { name: "Allow once", exact: true }).count(), 0);
    assert.equal(await page.locator("[data-composer-input-suggestion]").innerText(), "Check the result");
    assert.equal(await page.locator("[data-composer-send]").isDisabled(), true, "prediction does not permit sending past approval");
    await input.fill("Keep this draft");
    const framePadding = () => input.evaluate(node => {
      const frame = getComputedStyle(node.closest(".chat-composer-frame"));
      const rem = parseFloat(getComputedStyle(document.documentElement).fontSize);
      return [parseFloat(frame.paddingInlineStart) / rem, parseFloat(frame.paddingBlockStart) / rem];
    });
    assert.deepEqual(await framePadding(), hasHistory ? [0.625, 0.5] : [0.75, 0.625]);
    await input.evaluate((node) => { window.originalInput = node; node.setSelectionRange(5, 9); });
    const inputState = () => page.evaluate(() => ({
      attached: window.originalInput.isConnected,
      focused: document.activeElement === window.originalInput,
      draft: window.originalInput.value,
      selection: [window.originalInput.selectionStart, window.originalInput.selectionEnd],
    }));
    await approvalEntry.evaluate((button) => button.click());
    const approve = card.getByRole("button", { name: "Allow once", exact: true });
    await approve.waitFor({ timeout: 4000 });
    assert.equal(await card.locator(permanentChoice).count(), 0, "this request can only be approved once");
    if (!replay) assert.match(await card.innerText(), /A full restore replaces later edits.*deletes files/);
    const panel = await card.boundingBox();
    const decision = await approve.boundingBox();
    assert.ok(panel && decision && decision.y + decision.height <= Math.min(panel.y + panel.height, page.viewportSize().height),
      "approval controls remain in the viewport before scrolling a long sidebar request");
    const pendingState = await inputState();
    if (pendingState.attached) {
      assert.equal(await page.locator("[data-composer-send]").isDisabled(), true);
      await input.press("Enter");
      assert.equal(await page.evaluate(() => window.composerSubmitted), 0);
    }
    const request = page.waitForRequest((entry) => entry.url().endsWith("/approve"));
    await approve.evaluate((button) => { button.click(); button.click(); });
    await request;
    await card.waitFor({ state: "hidden" });
    assert.equal(await approvalEntry.count(), 0, "the sidebar clears before the operation finishes");
    const expected = { attached: true, focused: true, draft: "Keep this draft", selection: [5, 9] };
    assert.deepEqual(await inputState(), expected, "the composer remains mounted and focused during an unresolved rollback");
    assert.deepEqual(pendingState, expected, "revealing approval keeps the original input and selection");
    assert.deepEqual(requests, [{ expectedProjectRoot: approval.projectRoot, globalOnly: false }]);
    assert.equal(await page.locator("[data-composer-send]").isDisabled(), true);
    releaseApproval();
    await page.waitForFunction(() => window.checkpointsRefreshed === 1);
    await page.waitForFunction(() => !document.querySelector("[data-composer-send]").disabled);
    assert.deepEqual(await inputState(), expected, "the receipt preserves the active draft and focus");
    assert.deepEqual(await framePadding(), [0.625, 0.5]);
    await input.press("Enter");
    assert.equal(await page.evaluate(() => window.composerSubmitted), 1);
    assert.equal(requests.length, 1);
    assert.equal(await page.evaluate(() => window.approvalError), "");
    if (hasHistory) {
      await page.evaluate(() => window.showTestQuestion(true));
      const questionCard = page.locator("[data-chat-composer-dock] [data-chat-question-dock]");
      await questionCard.waitFor();
      await page.locator("[data-chat-answer-question]").click();
      await questionCard.waitFor({ timeout: 1500 });
      assert.equal(await page.locator("aside [data-chat-question-dock]").count(), 0);
      await page.evaluate(() => window.showNextSpeech());
      await questionCard.waitFor({ state: "detached" });
      assert.equal(await page.locator("[data-chat-answer-question]").count(), 1);
      await page.locator('[data-vrcforge-status="runtime-question"]').click();
      await questionCard.waitFor({ timeout: 1500 });
      assert.equal(await page.locator("aside [data-chat-question-dock]").count(), 0);
      assert.ok(await questionCard.evaluate((card) => {
        const input = card.closest("[data-chat-composer-dock]").querySelector("textarea");
        return Boolean(card.compareDocumentPosition(input) & Node.DOCUMENT_POSITION_FOLLOWING);
      }), "the answer card belongs above the existing input");
      await questionCard.locator("[data-question-reply-in-chat]").click();
      await page.locator("[data-question-reply-mode]").waitFor();
      await input.press("Escape");
      await page.locator("[data-question-reply-mode]").waitFor({ state: "detached" });
      assert.equal(await page.evaluate(() => window.composerSubmitted), 1, "Escape exits question reply mode without sending");
      await questionCard.locator("[data-question-reply-in-chat]").click();
      await page.locator("[data-question-reply-mode]").waitFor();
      await page.locator("[data-question-reply-mode] button").click();
      await page.locator("[data-question-reply-mode]").waitFor({ state: "detached" });
      await questionCard.getByRole("button", { name: /Front/ }).click();
      await questionCard.waitFor({ state: "detached" });
      assert.equal(await page.evaluate(() => window.answeredOption), "front");

      await page.clock.install();
      const time = await page.evaluate(() => Date.now());
      const at = offset => new Date(time + offset).toISOString();
      const origin = { clientTurnId: "origin", turnId: "first", sessionId: chat.sessionId };
      const timeline = [{ id: "progress", kind: "assistant", timestamp: at(-6000),
        payload: { phase: "commentary", summary: "Checking the available views. ".repeat(30) } }];
      const question = { questionId: "view", originClientTurnId: origin.clientTurnId, sessionId: chat.sessionId,
        status: "pending", blocking: true, createdAt: at(-1000), question: "Choose a view",
        options: [{ id: "side", label: "Side view", value: "Side view" }] };
      const wait = { type: "agent", id: "wait", timeline, elapsedSeconds: 6, response: { ...origin,
        plan: { nextStep: "needs_user_action", completionGate: { reason: "question_pending", questionId: question.questionId } } } };
      await page.evaluate(([item, q]) => window.showDecision([item], [q], []), [wait, { ...question, blocking: false }]);
      const reopen = page.locator("[data-chat-answer-question]");
      await reopen.waitFor({ timeout: 3000 });
      await page.locator("[data-chat-history-scroll]").evaluate(el => el.scrollTop = el.scrollHeight);
      await reopen.click();
      assert.equal(await page.locator("[data-chat-process-round]").evaluate(el => el.style.minHeight), "",
        "opening a question in the composer must not freeze the height of the entire process");
      await page.evaluate(([item, q]) => window.showDecision([item], [q], []), [wait, question]);
      const round = page.locator("[data-chat-process-round]");
      const tail = round.locator("[data-chat-round-pending-actions]");
      const header = round.locator("[data-agent-turn-process-title]");
      const visibleProcess = async () => {
        await header.waitFor();
        assert.equal(await header.isVisible(), true);
      };
      const choice = tail.getByRole("button", { name: /Side view/ });
      await choice.waitFor({ timeout: 3000 });
      await visibleProcess();
      assert.ok(await tail.evaluate(el => !el.nextElementSibling));
      const scroller = page.locator("[data-chat-history-scroll]");
      await scroller.evaluate(el => el.scrollTop = el.scrollHeight);
      const top = await scroller.evaluate(el => el.scrollTop);
      assert.ok(top > 0);
      const y = (await tail.boundingBox()).y;
      await choice.click();
      const receipt = round.locator("[data-question-answer]");
      await receipt.waitFor();
      await visibleProcess();
      assert.ok(await receipt.boundingBox() && Math.abs((await receipt.boundingBox()).y - y) <= 1);
      assert.equal(await receipt.locator("[data-user-message-bubble] [data-question-answer-value]").innerText(), "Side view");
      assert.equal(await receipt.locator("[data-question-answer-question]").innerText(), question.question);
      assert.match(await receipt.innerText(), /Side view/);
      const next = { id: "next", type: "streaming", sessionId: chat.sessionId, clientTurnId: "next",
        parentTurnId: origin.turnId, createdAt: at(1000), phase: "waiting_for_model", text: "Reviewing the selected view." };
      await page.evaluate(item => window.resume(item), next);
      await round.getByText(next.text).waitFor();
      await visibleProcess();
      assert.ok(Math.abs((await receipt.boundingBox()).y - y) <= 1);

      const pending = { ...approval, id: "follow-up-request", taskContext: { clientTurnId: next.clientTurnId } };
      await page.evaluate(([items, request]) => window.showDecision(items, [], [request]),
        [[wait, { ...next, phase: "waiting_for_approval" }], pending]);
      await tail.getByRole("button", { name: "Allow once", exact: true }).waitFor();
      assert.equal(await composerDock.locator("[data-scoped-pending-approval]").count(), 0);
      await visibleProcess();
      assert.equal(await round.locator(".animate-spin, .chat-current-activity__label[data-active]").count(), 0);
      const frozen = await header.innerText();
      await page.clock.fastForward(12000);
      assert.equal(await header.innerText(), frozen);
      await page.evaluate(items => window.showDecision(items, [], []), [wait, next]);
      await tail.waitFor({ state: "detached" });
      assert.equal(await header.innerText(), frozen, "resuming excludes time spent waiting");
      await page.clock.fastForward(3000);
      assert.notEqual(await header.innerText(), frozen);

      const receiptItem = { ...wait, response: { ...origin, plan: {
        nextStep: "needs_user_action", completionGate: { reason: "approval_pending" },
      } } };
      await page.evaluate(([item, request]) => window.showDecision([item], [], [request]),
        [receiptItem, { ...pending, taskContext: origin }]);
      let finish;
      const held = new Promise(resolve => { finish = resolve; });
      await page.route("**/follow-up-request/approve", async route => {
        await held;
        await route.fulfill({ json: { ok: true, approval: { ...pending, status: "approved" } } });
      });
      await tail.getByRole("button", { name: "Allow once", exact: true }).click();
      const executing = round.locator('[data-vrcforge-streaming-phase="running_tool"]');
      await executing.waitFor({ timeout: 3000 });
      await page.evaluate(item => window.showDecision([item], [], []), receiptItem);
      assert.equal(await round.locator("[data-chat-awaiting-user]").count(), 0);
      await page.clock.fastForward(75000);
      assert.match(await executing.innerText(), /1.*15/);
      finish();
      await executing.waitFor({ state: "detached", timeout: 3000 });
    }
    assert.deepEqual(errors, []);
    await page.close();
  }
  const navigation = await browser.newPage();
  await navigation.route("http://approval-composer.test/**", (route) => route.fulfill({
    contentType: "text/html", body: '<main id="root" class="flex h-screen flex-col"></main>',
  }));
  await navigation.goto("http://approval-composer.test/?navigation");
  await navigation.addStyleTag({ content: css });
  await navigation.addScriptTag({ content: bundle.outputFiles[0].text });
  const activeChat = navigation.locator("[data-fixture-active-chat]");
  const waitForChat = async (chatId) => {
    await activeChat.filter({ hasText: new RegExp("^" + chatId + "$") }).waitFor();
  };
  await waitForChat("different");
  await navigation.getByRole("button", { name: "Inspect the fixture", exact: true }).click();
  await waitForChat("todo");
  await navigation.locator('[data-vrcforge-status="approval"]').click();
  await waitForChat("approval");
  await navigation.locator('[data-approval-id="otherApproval"] [data-app-tooltip="Open conversation"]').click();
  await waitForChat("otherApproval");
  const list = navigation.locator("[data-runtime-pending-list]");
  const geometry = await list.evaluate((node) => ({
    fullHeight: node.scrollHeight,
    viewportHeight: node.clientHeight,
    rowHeight: node.querySelector("button").getBoundingClientRect().height,
    thumb: getComputedStyle(node, "::-webkit-scrollbar-thumb").backgroundColor,
  }));
  assert.equal(await list.locator("[data-runtime-pending-kind=question]").count(),4);
  assert.equal(geometry.viewportHeight,geometry.rowHeight*3);
  assert.equal(geometry.fullHeight,geometry.rowHeight*4);
  await navigation.evaluate(() => document.documentElement.style.setProperty("--primary", "290 70% 44%"));
  const customThumb = await list.evaluate((node) => getComputedStyle(node, "::-webkit-scrollbar-thumb").backgroundColor);
  assert.notEqual(geometry.thumb,"rgba(0, 0, 0, 0)");
  assert.notEqual(customThumb,geometry.thumb, "scrollbar follows the active theme");
  await list.getByRole("button", {name:/Question 4 in otherQuestion/}).click();
  await waitForChat("otherQuestion");
  const reviewed = navigation.locator("[data-chat-composer-dock] [data-chat-question-dock]");
  await reviewed.getByText("Question 4 in otherQuestion?",{exact:true}).waitFor();
  await list.getByRole("button", {name:/Question 1 in question/}).click();
  await waitForChat("question");
  await reviewed.getByText("Question 1 in question?",{exact:true}).waitFor();
  assert.equal(await navigation.locator("aside [data-chat-question-dock]").count(), 0);
  assert.equal(await navigation.locator("[data-chat-composer-dock] [data-scoped-pending-approval]").count(), 0);
  await navigation.getByRole("button", { name: /^Todo$/i }).click();
  await waitForChat("todo");
  await navigation.close();
} finally {
  await browser.close();
}
console.log("settled approvals reopen in the sidebar; question entries reveal the answer immediately above the composer");
