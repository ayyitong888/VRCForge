import assert from "node:assert/strict";
import fs from "node:fs/promises";
import path from "node:path";
import { chromium } from "playwright";
import { build } from "esbuild";

const root = process.cwd();
for (const locale of ["en-US", "zh-CN", "zh-TW", "ja-JP"]) {
  const messages = JSON.parse(await fs.readFile(path.join(root, "src", "locales", `${locale}.json`), "utf8"));
  assert.ok(messages.questionCard?.visualCheckpoint?.options, `${locale} visual checkpoint options must live under questionCard`);
  for (const key of ["pass", "fail", "uncertain", "later"]) {
    assert.equal(typeof messages.questionCard.visualCheckpoint.options[key], "string", `${locale} missing questionCard visual option ${key}`);
    assert.equal(messages.encryption?.visualCheckpoint?.options?.[key], undefined, `${locale} must not source visual options from encryption`);
  }
}
const mocks = {
  "./composer": 'export const Composer=(props)=>{globalThis.__questionDockComposerProps=props; return React.createElement(React.Fragment,null,React.createElement("textarea",{"data-ordinary-composer":true,defaultValue:props.input}),React.createElement("input",{type:"file","data-composer-attachment":true,onChange:()=>{}}),props.sending?React.createElement("button",{"data-composer-stop":true,disabled:props.stopDisabled,onClick:props.onStop},"Stop"):null);};',
  "./background-goal-catch-up-card": "export const BackgroundGoalCatchUpCard=()=>null;",
  "./conversation-card": 'export const ConversationCard=()=>React.createElement("p",null,"Earlier conversation"); export const MessageDateSeparator=()=>null; export const StreamingPhaseStatus=()=>null;',
  "./session-handoff-card": "export const SessionHandoffCard=()=>null;",
  "./session-handoff-send": "export const SessionHandoffSend=()=>null;",
  "../approvals/scoped-pending-approval-card": 'export const ScopedPendingApprovalCard=()=>React.createElement("section",{"data-approval-card":true},"Approve or reject");',
  "../ui/button": "export const Button=({children,...props})=>React.createElement('button',props,children);",
  "../../lib/path-to-skill-context": "export const matchPathToSkillRuntimeOperation=()=>null;",
  "../../lib/chat-thread": "export const mergeConversationTimelineItems=x=>x;",
};
const entry = `
import React from 'react';
import {createRoot} from 'react-dom/client';
import {flushSync} from 'react-dom';
import {initializeI18n} from './src/i18n';
const host = document.querySelector('main');
const root = createRoot(host);
window.ready = initializeI18n();
import {ChatPresentation} from ${JSON.stringify(path.join(root, "src/components/chat/chat-presentation.tsx"))};
import {ChatWorkspace} from ${JSON.stringify(path.join(root, "src/components/chat/chat-workspace.tsx"))};
import {ChatHistory} from ${JSON.stringify(path.join(root, "src/components/chat/chat-history.tsx"))};
import {ChatInputDock} from ${JSON.stringify(path.join(root, "src/components/chat/chat-input-dock.tsx"))};
import {ChatAttention} from ${JSON.stringify(path.join(root, "src/components/chat/chat-attention.tsx"))};
window.render = function render(questions=[],approvals=[],hasHistory=true,sending=false,pendingReplyQuestionId='',answers=[]){
  let stoppedQuestionId=''; let ordinaryStopCount=0; globalThis.__questionDockComposerProps=undefined;
  const conversation=[...(hasHistory?[{id:'old',type:'user',text:'Earlier conversation'}]:[]),...answers];
  flushSync(() => root.render(React.createElement(ChatPresentation,{
    conversation,sessionHandoffSourceChatId:"chat",runtimeRuns:[],agentQuestions:questions,editingItemId:"",
    onAnswerQuestion:()=>{},onDismissQuestion:()=>{},reviewQuestionReveal:questions[0]&&{questionId:questions[0].questionId},
    pendingReplyQuestionId,onReplyInChat:()=>{},
  },({history,dock,attention})=>React.createElement(ChatWorkspace,{
    history:React.createElement(ChatHistory,{view:history,projectPromptTitle:"",hasQueue:false,sending,
      backgroundGoalDeliveries:[],backgroundGoalProviderWarnings:[],onBackgroundGoalCatchUpRendered:()=>{},
      onBackgroundGoalProviderWarningsRendered:()=>{},onBackgroundGoalCatchUpDismiss:()=>{},onBeginReading:()=>{},
      onRevealConversationItem:()=>{},conversationEndRef:null,onConversationMouseUp:()=>{},onConversationScroll:()=>{},
      showScrollToBottom:false,onScrollToBottom:()=>{},pendingApprovalForResponse:()=>null,approvalActions:{},
      latestRetryableItemId:"",latestEditableUserItemId:"",editingText:"",editingAttachments:[],
      onEditItemChangeText:()=>{},onEditItemRemoveAttachment:()=>{},onCopyItem:async()=>false,onRetryItem:()=>{},
      onEditItem:()=>{},onEditItemSave:()=>{},onEditItemCancel:()=>{},onApprove:()=>{},onReject:()=>{},
      onModifyApproval:()=>{},onOpenDoctor:()=>{},onSaveOperationAsSkill:()=>{}}),
    dock:React.createElement(ChatInputDock,{
    view:dock,input:'Keep my draft',setInput:()=>{},sending,queueAllowed:sending,onSubmit:()=>{},onStop:()=>{ordinaryStopCount++;},
    onStopQuestionContinuation:question=>{stoppedQuestionId=question.questionId;},attachments:[],commands:[],actions:[],projects:[],
    scopedPendingApprovals:approvals,approvalActions:{},onApprove:()=>{},onReject:()=>{},onModifyApproval:()=>{},
    attention:React.createElement(ChatAttention,{view:attention,activeGoal:null,onChangeGoalStatus:async()=>{},onCancelReply:()=>{}}),
  })}))));
  const {sending:busy, stopDisabled, questionPromptVisible, submissionBlocked, onStop} = globalThis.__questionDockComposerProps;
  window.stopComposer = () => {onStop();return {stoppedQuestionId, ordinaryStopCount};};
  return {html:host.innerHTML,composer:{sending:busy,stopDisabled,questionPromptVisible,submissionBlocked}};
}
`;
const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const bundle = await build({ stdin: { contents: entry, resolveDir: root, sourcefile: "question-dock-entry.mjs" },
    write: false, bundle: true, format: "iife", platform: "browser", jsx: "automatic",
    plugins: [{ name: "dock-ports", setup(plugin) {
      plugin.onResolve({ filter: /.*/ }, args => ["chat-presentation.tsx", "chat-history.tsx", "chat-workspace.tsx", "chat-input-dock.tsx", "chat-approval.tsx", "chat-attention.tsx"].includes(path.basename(args.importer)) && mocks[args.path]
        ? { path: args.path, namespace: "dock" } : undefined);
      plugin.onLoad({ filter: /.*/, namespace: "dock" }, args => ({ contents: `import React from 'react';${mocks[args.path]}`, resolveDir: root }));
      if (process.env.QUESTION_DOCK_COUNTERFACTUAL === "1") {
        plugin.onLoad({ filter: /chat-presentation\.tsx$/ }, async args => ({
          contents: (await fs.readFile(args.path, "utf8"))
            .replaceAll('questionContinuationDisplay(question) !== "settled"', 'Boolean(question.runtimeContinuation) || question.status === "pending"'), loader: "tsx",
        }));
      }
    } }],
  });
  const page = await browser.newPage({locale: "en-US"});
  await page.setContent("<style>[data-chat-history-scroll]{height:360px;overflow:auto}</style><main></main>");
  await page.addScriptTag({content: bundle.outputFiles[0].text});
  await page.evaluate(() => window.ready);
  const render = (...args) => page.evaluate(values => window.render(...values), args);
  const pending = { questionId: "q", status: "pending", question: "Choose a repair", options: [
    { id: "install", label: "Reinstall", description: "Keep all user tools and the wardrobe." },
    { id: "later", label: "Later", description: "Leave the project unchanged." },
  ] };
  for (const hasHistory of [false, true]) {
    // The compact layout starts after the mounted question card reports visibility.
    const {html} = await render([pending], [], hasHistory);
    assert.match(html, /data-ordinary-composer/, "pending Question must retain the ordinary composer");
    assert.match(html, /data-composer-attachment/, "normal chat attachments remain available below ask");
    assert.equal((html.match(/data-ordinary-composer/g) || []).length, 1);
    assert.match(html, /Reinstall/); assert.match(html, /Later/);
    const custom = html.match(/<textarea\b[^>]*>/)?.[0];
    assert.ok(custom && !custom.includes("disabled"), "pending custom reply must be editable");
    if (hasHistory) await page.getByText("Earlier conversation", {exact: true}).waitFor({timeout: 4000});
    const settled = (await render([{ ...pending, status: "answered", runtimeContinuation: { status: "blocked" } }], [], hasHistory)).html;
    assert.ok(!settled.includes("Choose a repair"), "answered historical cards must leave the dock");
    assert.match(settled, /data-ordinary-composer/); assert.match(settled, /Keep my draft/);
    assert.equal((await render([], [], hasHistory)).composer.questionPromptVisible, false, "without ask the ordinary composer height is restored");
    const approval = await render([], [{ id: "a", status: "pending" }], hasHistory);
    assert.match(approval.html, /data-approval-card/);
    assert.match(approval.html, /data-ordinary-composer/);
    assert.equal(approval.composer.submissionBlocked, true);
  }
  const running = await render([{ ...pending, status: "answered", runtimeContinuation: { status: "running", turnId: "t" } }]);
  assert.ok(!running.html.includes("data-question-continuation-status"), "active continuation must not leave a question-specific dock bar");
  assert.ok(!running.html.includes("Choose a repair"), "answered question card must leave the dock");
  assert.equal((running.html.match(/data-composer-stop/g) || []).length, 1, "active continuation uses the ordinary Composer Stop control");
  assert.equal(running.composer.sending, true, "continuation state must reach the shared Composer busy state");
  assert.equal(running.composer.stopDisabled, false, "the shared Stop is enabled once the continuation has a cancellable identity");
  const runningStop = await page.evaluate(() => window.stopComposer());
  assert.equal(runningStop.stoppedQuestionId, "q", "shared Composer Stop cancels the active question continuation");
  const concurrent = await render([{ ...pending, status: "answered", runtimeContinuation: { status: "running", turnId: "t" } }], [], true, true);
  const concurrentStop = await page.evaluate(() => window.stopComposer());
  assert.equal(concurrentStop.ordinaryStopCount, 1, "an existing chat run keeps ownership of the shared Stop control");
  assert.equal(concurrentStop.stoppedQuestionId, "", "question Stop does not intercept an unrelated active chat run");
  const queued = await render([{ ...pending, status: "answered", runtimeContinuation: { status: "queued", clientTurnId: "queued-turn" } }]);
  assert.equal(queued.composer.sending, true, "queued continuation reaches the shared Composer busy state");
  assert.equal(queued.composer.stopDisabled, false, "queued continuation can be stopped by its client turn ID");
  const unresolved = await render([{ ...pending, status: "answered", runtimeContinuation: { status: "queued" } }]);
  assert.ok(!unresolved.html.includes("data-composer-stop"), "a queued receipt needs a turn identity to own the Composer Stop control");
  const cancelling = await render([{ ...pending, status: "answered", runtimeContinuation: { status: "cancelling", turnId: "t" } }]);
  assert.equal(cancelling.composer.sending, true, "cancelling continuation remains in the shared Composer busy state");
  assert.equal(cancelling.composer.stopDisabled, true, "a second stop is disabled while cancellation is pending");
  const replying = await render([pending], [{ id: "a", status: "pending" }], true, false, "q");
  assert.match(replying.html, /data-question-reply-mode/);
  assert.match(replying.html, /data-ordinary-composer/);
  assert.match(replying.html, /data-composer-attachment/);
  assert.equal(replying.composer.submissionBlocked, false, "a custom answer can still be sent during a concurrent approval");
  assert.ok(!replying.html.includes("Reinstall"), "reply mode hides the option card while retaining the composer");
  const restored = await render([pending], [], true, false, "");
  assert.match(restored.html, /Reinstall/);
  assert.ok(!restored.html.includes("data-question-reply-mode"));
  const sameRevisionAnswer = { id: "question-answer-q-0", type: "question_answer", questionId: "q", revision: 0, text: "Reinstall" };
  for (const kind of ["decision", "visual_checkpoint"]) {
    const stalePending = { ...pending, kind, questionFeedbackRevision: 0 };
    const dismissed = await render([stalePending], [], true, false, "", [sameRevisionAnswer]);
    assert.ok(!dismissed.html.includes("Choose a repair"), `${kind} answer revision 0 suppresses a stale pending card at revision 0`);
    const newFeedback = await render([{ ...stalePending, questionFeedbackRevision: 1 }], [], true, false, "", [sameRevisionAnswer]);
    assert.match(newFeedback.html, /Choose a repair/, `${kind} revision 1 can reopen after the revision 0 answer`);
  }
  console.log("question dock: pending retains composer and attachments; custom reply editable; success exits; continuation uses shared Composer Stop");
} finally {
  await browser.close();
}
