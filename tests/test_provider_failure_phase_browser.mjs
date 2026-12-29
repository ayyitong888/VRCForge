import assert from 'node:assert/strict';
import {readFile, writeFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {createRequire} from 'node:module';
import {build} from 'esbuild';
import {pathToFileURL} from 'node:url';
const projection = await build({entryPoints:['src/lib/chat-timeline-presentation.ts'], bundle:true, write:false, format:'esm', platform:'node'});
const {projectRuntimeResponseForDisplay} = await import('data:text/javascript;base64,' + Buffer.from(projection.outputFiles[0].contents).toString('base64'));

const messages=JSON.parse(await readFile('src/locales/zh-CN.json','utf8'));
const translate=key=>key.split('.').reduce((value,part)=>value?.[part],messages)||key;
const fixture=process.env.VRCFORGE_TERMINAL_REPLAY
 ? JSON.parse(await readFile(process.env.VRCFORGE_TERMINAL_REPLAY,'utf8'))
 : {continuationEvent:{turnId:'failure-turn',sessionId:'session-fixture',plan:{reply:"Raw backend failure text.",nextStep:'planner_failed',plannerFailure:{code:'provider_connection_failed',phase:'post_tool',providerError:{type:'RuntimeError'}}},timeline:[]},steps:[{tool:'vrcforge_scene_save',status:'executed',result:{success:true}}]};
const originalTimeout = fixture.chat?.items.find(item => item.response?.plan.plannerFailure?.code === 'provider_timeout')?.response;
const originalShellRun = process.env.VRCFORGE_SHELL_TERMINAL_REPLAY
  ? JSON.parse(await readFile(process.env.VRCFORGE_SHELL_TERMINAL_REPLAY,'utf8'))[0]
  : null;
const response={...(originalTimeout || fixture.continuationEvent),steps:fixture.steps || originalTimeout?.steps,ok:true,status:'failed'};
const original=JSON.stringify(response);
const projected=projectRuntimeResponseForDisplay(response,translate);
const terminal = originalTimeout ? messages.chat.runtimeTerminal.providerTimeoutStatus : messages.chat.runtimeTerminal.providerConnectionFailedStatus;
const nextStep = originalTimeout ? messages.chat.providerResponseTimedOut : messages.chat.runtimeTerminal.providerConnectionFailedMessage;
const expectedText = messages.chat.runtimeTerminal.previousResultsKept + ' ' + nextStep;
assert.equal(response.plan.plannerFailure.phase,'post_tool');
assert.ok(response.steps?.some(step=>JSON.stringify(step).includes('vrcforge_scene_save')&&step.status==='executed')
 || response.timeline?.some(event=>event.kind==='tool_result'&&event.payload.status==='ok'));
assert.equal(projected.plan.reply, response.plan.reply);
assert.equal(projected.terminalNotice.text, expectedText, 'show retained results and the next action without a raw provider error');
assert.equal(JSON.stringify(response),original,'display never mutates raw runtime facts');
assert.deepEqual(projected.steps,response.steps);
if(process.env.VRCFORGE_TERMINAL_BEFORE_MODULE){
 const before=await import(pathToFileURL(process.env.VRCFORGE_TERMINAL_BEFORE_MODULE));
 const beforeLocale=JSON.parse(await readFile(process.env.VRCFORGE_TERMINAL_BEFORE_LOCALE,'utf8'));
 const red=before.projectRuntimeResponseForDisplay(response,key=>key.split('.').reduce((v,p)=>v?.[p],beforeLocale)||key);
 assert.doesNotMatch(red.plan.reply,/上一步的结果已保留/,'the identical original record must reproduce the misleading pre-fix assertion');
}
const polluted=structuredClone(response);
polluted.plan.reply='Provider 在响应开始前连接失败。本轮未执行工具，请在连接恢复后重试。';

const pollutedBefore=JSON.stringify(polluted);
assert.equal(projectRuntimeResponseForDisplay(polluted,translate).terminalNotice.text,expectedText,'typed evidence repairs only the display of old polluted copies');
assert.equal(JSON.stringify(polluted),pollutedBefore,'old history is never migrated');
for(const phase of [undefined,'initial']){
 const unknown=structuredClone(response);unknown.plan.plannerFailure.phase=phase;
 const text=projectRuntimeResponseForDisplay(unknown,translate).terminalNotice.text;
 assert.doesNotMatch(text,/未执行工具|响应开始前|上一步工具已经执行/,'unknown/initial phase must not invent execution facts');
}
const success=structuredClone(response);delete success.plan.plannerFailure;success.plan.nextStep='done';success.plan.reply='正常完成';
assert.equal(projectRuntimeResponseForDisplay(success,translate),success);

const {chromium}=createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH||'playwright');
const withoutFinal = structuredClone(polluted);
withoutFinal.timeline = [
  ...withoutFinal.timeline.filter(event => event.kind !== 'assistant'),
  { id: 'partial-commentary', kind: 'assistant', timestamp: '2026-01-01T00:00:00Z', sequence: 10_000,
    payload: { phase: 'commentary', summary: 'Progress already reported.' } },
];
const toolError = "HTTP 500 raw tool failure sentinel";
const invalidAction = structuredClone(response);
invalidAction.plan.plannerFailure = { code: 'planner_invalid_response', phase: 'post_tool' };
invalidAction.plan.unresolvedArgumentValidation = { actionId: 'rejected-inspection' };
const pendingShell = originalShellRun ? { ...originalShellRun.continuationEvent, steps: originalShellRun.steps } : {
  ...response, plan: { nextStep: 'planner_failed', plannerFailure: { code: 'planner_invalid_response', phase: 'post_tool' } },
  timeline: [
    { id: 'shell-result', sequence: 1, kind: 'tool_result', payload: { tool: 'shell', status: 'pending', summary: 'Shell command completed successfully.' } },
    { id: 'shell-final', sequence: 2, kind: 'assistant', payload: { status: 'planner_failed', phase: 'final_answer' } },
  ],
};
for (const tool of ["vrcforge_get_unitypackage_import_status", "read_other_job"]) {
  const nextDisplay = projectRuntimeResponseForDisplay({
    ...response, timeline: [], steps: [], plan: { nextStep: "tool_failed", businessStatus: {
      code: "tool_failed", message: "Stopped at step 2 of 2 (vrc_refresh_asset_database)",
      next: { action: "call_tool", tool, arguments: { jobId: "old-job" } },
    } },
  }, translate);
  assert.equal(nextDisplay.terminalNotice.text,
    messages.chat.toolFailure.skill + "\n" + messages.chat.toolFailure.nextTool + " · " + tool);
}
const shellBefore = JSON.stringify(pendingShell);
const shellDisplay = projectRuntimeResponseForDisplay(pendingShell, translate);
const pendingReceipt = shellDisplay.timeline.find(event => event.kind === 'tool_result' && event.payload.tool === 'shell');
assert.equal(pendingReceipt.payload.summary, messages.chat.runtimeTerminal.shellStillRunningReceipt);
assert.equal(shellDisplay.plan.reply, pendingShell.plan.reply);
assert.equal(shellDisplay.terminalNotice.text, messages.chat.runtimeTerminal.shellResultInterruptedMessage);
assert.equal(JSON.stringify(pendingShell), shellBefore);
const originalFinal = "    Wardrobe default: 0\n\nI verified the wardrobe binding.\n\nThe saved default is original.";
const publicFinal = {
  id: "public-final-event", sequence: 5, kind: "assistant", timestamp: "2026-01-01T00:00:00Z",
  payload: { phase: "final_answer", status: "done", messageId: "public-final", summary: originalFinal },
};
const publicFailure = (fixture, onlyInPlan = false) => ({
  ...fixture,
  plan: { ...fixture.plan, reply: "HOST FAILURE PLACEHOLDER", publicMessages: [
    { id: "public-final", phase: "final_answer", text: originalFinal },
  ] },
  timeline: [
    ...(fixture.timeline || []).filter(event => event.kind !== "assistant"),
    ...(onlyInPlan ? [{ id: "public-commentary", kind: "assistant", sequence: 3,
      timestamp: "2026-01-01T00:00:00Z", payload: { phase: "commentary", messageId: "commentary", summary: "Check in progress." } }]
      : [publicFinal]),
  ],
});
const identifiedFailures = [
  ["provider-public", publicFailure(response), nextStep],
  ["invalid-action-public", publicFailure(invalidAction), messages.chat.runtimeTerminal.invalidActionMessage],
  ["shell-public", publicFailure(pendingShell), messages.chat.runtimeTerminal.shellResultInterruptedMessage],
  ["question-public", publicFailure({ ...response, continuationSource: "question_answered",
    turnId: "interrupted:question:fixture", plan: { nextStep: "needs_user_action" } }, true),
  messages.chat.runtimeTerminal.questionContinuationInterruptedMessage],
  ["question-typed", publicFailure({ ...response, continuationSource: "question_answered",
    turnId: "interrupted:question:typed", plan: { nextStep: "needs_user_action",
      businessStatus: { code: "runtime_continuation_interrupted", message: "Raw question interruption" } } }),
  messages.chat.runtimeTerminal.questionContinuationInterruptedMessage],
];
const waitStatus = {
  code: "tool_observation_unavailable",
  message: "A separate operation still needs verification.",
  next: { action: "follow_instruction", instruction: "Query the existing job." },
  pollTarget: { tool: "vrcforge_get_runtime_observation", arguments: { jobId: "existing-observation-job" } },
};
const isolatedStatuses = [
  ["observation-wait", waitStatus, false],
  ...["plan_mode_blocked", "skill_policy_rejected", "shell_review", "write_readback_pending"].map(code =>
    [code, { code, message: `Business status ${code}` }, false]),
  ...["provider_not_found", "provider_rate_limited", "provider_server_error", "provider_timeout",
    "provider_connection_failed", "provider_auth_failed"].map(code =>
    [code, { code, message: `Infrastructure error ${code}` }, true]),
].map(([id, channel, hard]) => [id, {
  ...response,
  plan: { nextStep: "blocked", reply: "HOST FAILURE PLACEHOLDER",
    ...(hard ? { hardError: channel } : { businessStatus: channel }),
    ...(id === "observation-wait" || hard ? { publicMessages: [{ id: "public-final", phase: "final_answer", text: originalFinal }] } : {}),
  },
  timeline: [], steps: [],
}, channel, hard]);
const legacyTool = {
  ...response, plan: { nextStep: "done" }, timeline: [], steps: [],
  shell: { status: "failed", error: toolError },
};
const nativeTool = {
  ...response, plan: { nextStep: "done" }, steps: [],
  timeline: [{ id: "tool-error", sequence: 0, kind: "tool_result",
    payload: { tool: "vrcforge_read_text_file", status: "failed", summary: toolError } }],
};
const pendingDispatchText = "The command was invoked; inspect its actual result without repeating the dispatch.";
const linkedChatError = "409: {'code': 'chat_turn_source_unavailable', 'itemId': 'question-receipt'}";
const fixtureTool = (id, tool, status, summary) => ({ id, kind: "tool_result", sequence: 0,
  timestamp: "2026-12-10T19:00:00Z", payload: { actionId: id, label: tool, tool, status, summary } });
const legacyFailure = publicFailure({
  ...response,
  plan: { nextStep: "tool_failed", businessStatus: { code: "tool_failed", message: "Process exited unsuccessfully.",
    next: { instruction: "private retry instruction", arguments: { key: "private argument" } } } },
  timeline: [
    fixtureTool("other", "other_tool", "failed", "Unrelated failure"),
    { ...fixtureTool("run", "unity_shell", "unknown", "Process exited unsuccessfully."), sequence: 1 },
    { ...fixtureTool("doctor", "vrcforge_doctor_report", "ok", "Core ready"), sequence: 2 },
  ],
  steps: [{ actionId: "run", tool: "unity_shell", status: "failed", result: { exitCode: 1, stderr: "private stderr" } }],
});
const acceptanceFailure = { ...response, timeline: [], steps: [], plan: { nextStep: "paused", businessStatus: {
  code: "native_incomplete_reply_limit", blockerReason: "missing_acceptance_receipt", message: "private retry instruction",
  issues: [{ status: "missing", title: "Check the running assembly", summary: "Read the loaded version" },
    { status: "missing", title: "Inspect compiler errors" }],
} } };
const factRows = [
  ["missing-unnamed", { ...acceptanceFailure, plan: { nextStep: "paused", businessStatus: {
    code: "native_incomplete_reply_limit", blockerReason: "missing_acceptance_receipt",
    issues: [{ tool: "private_operation", status: "missing" }],
  } } }, [messages.chat.runtimeTerminal.incompleteAcceptance]],
  ["missing-named", { ...acceptanceFailure, plan: { nextStep: "paused", businessStatus: {
    code: "native_incomplete_reply_limit", blockerReason: "missing_acceptance_receipt",
    completedWork: "调整灯光", issues: [{ title: "夜间效果", tool: "private_operation", status: "missing" }],
  } } }, ["调整灯光", "夜间效果"]],
  ["failed-legacy", legacyFailure, ["unity_shell", "Process exited unsuccessfully.", "退出码 1"]],
  ["failed-typed", { ...legacyFailure, plan: { ...legacyFailure.plan, businessStatus: {
    ...legacyFailure.plan.businessStatus, issues: [{ tool: "read_assets", status: "not_executed",
      code: "folder_missing", summary: "HTTP 404 — Source folder is missing." }],
  } } }, ["read_assets", messages.skillStatus.notExecuted, "folder_missing", "HTTP 404 — Source folder is missing."]],
  ["missing-checks", acceptanceFailure, ["Check the running assembly", "Read the loaded version", "Inspect compiler errors"]],
  ["paused-legacy-tool", { ...legacyFailure, timeline: legacyFailure.timeline.slice(1), plan: { nextStep: "paused", businessStatus: {
    code: "native_incomplete_reply_limit", blockerReason: "tool_failed", message: "private retry instruction",
  } } }, [messages.chat.runtimeTerminal.incompleteTool, "unity_shell", "Process exited unsuccessfully.", "退出码 1"]],
  ["paused-tool", { ...acceptanceFailure, plan: { nextStep: "paused", businessStatus: {
    code: "native_incomplete_reply_limit", blockerReason: "tool_failed", message: "private retry instruction",
    issues: [{ tool: "unity_shell", status: "failed", exitCode: 7, summary: "退出码 7，缺少源文件" },
      { tool: "read_version", status: "missing" }],
  } } }, [messages.chat.runtimeTerminal.incompleteTool, "unity_shell", "退出码 7，缺少源文件",
    "read_version · " + messages.chat.runtimeTerminal.missingCheck]],
];
for (const [, row] of factRows) {
  const original = structuredClone(row);
  const projected = projectRuntimeResponseForDisplay(row, translate);
  assert.doesNotMatch(JSON.stringify(projected.plan.businessStatus), /private |other_tool|vrcforge_doctor_report|Unrelated failure/);
  assert.deepEqual(row, original);
}
const unsafe = structuredClone(legacyFailure);
unsafe.plan.businessStatus.message = unsafe.timeline[1].payload.summary = "HTTP 409 resource_busy The project is locked.";
assert.match(projectRuntimeResponseForDisplay(unsafe, translate).terminalNotice.text, /HTTP 409 resource_busy The project is locked\./);
unsafe.plan.businessStatus.message = unsafe.timeline[1].payload.summary = 'HTTP 500: {"trace":"private response"}';
const legacyHttp = projectRuntimeResponseForDisplay(unsafe, translate).terminalNotice.text;
assert.match(legacyHttp, /HTTP 500/);
assert.doesNotMatch(legacyHttp, /private/);
unsafe.plan.businessStatus.message = "Traceback (most recent call last):\nAuthorization: Bearer private-token";
assert.equal(projectRuntimeResponseForDisplay(unsafe, translate).terminalNotice.text, messages.chat.toolFailure.skill,
  "an unrelated receipt must not be used to explain an untrusted legacy message");
const corrected = structuredClone(legacyFailure);
corrected.timeline[2].payload.correctionForActionId = "run";
assert.doesNotMatch(projectRuntimeResponseForDisplay(corrected, translate).terminalNotice.text, /unity_shell|other_tool/);
const stepOnly = { ...legacyFailure, timeline: legacyFailure.timeline.slice(2), steps: [
  { status: "failed", tool: "read_project", summary: legacyFailure.plan.businessStatus.message,
    result: { errorCode: "invalid_root", arguments: { password: "private" } } },
] };
const oldStep = projectRuntimeResponseForDisplay(stepOnly, translate).terminalNotice.text;
assert.match(oldStep, /read_project.*invalid_root/);
assert.doesNotMatch(oldStep, /private/);
const buildOwner = { source: "unity", tool: "vrcforge_build_test_avatar", chatId: "original-chat", turnId: "original-build-turn",
  startedAt: "2026-12-10T19:00:00Z" };
const replayRows = process.env.VRCFORGE_G_PRESENTATION_REPLAY
  ? JSON.parse(await readFile(process.env.VRCFORGE_G_PRESENTATION_REPLAY, "utf8")) : [
    { plan: { nextStep: "paused", businessStatus: { code: "write_readback_pending", message: pendingDispatchText,
      next: { instruction: "Inspect the actual objects, assets or window." } } },
      timeline: [fixtureTool("pending-dispatch", "vrcforge_build_test_avatar", "pending", pendingDispatchText)] },
    { plan: { nextStep: "tool_failed", businessStatus: { code: "tool_failed", message: linkedChatError } },
      timeline: [fixtureTool("linked-history", "vrcforge_read_conversation", "failed", linkedChatError)] },
  ];
const gPendingBuild = { ...response, ...replayRows[0], steps: [] };
const gFailedHistory = { ...response, ...replayRows[1], timeline: [...replayRows[1].timeline,
  { ...fixtureTool("tool-navigation", "vrcforge_load_internal_tool_block", "ok", "Directory result"), sequence: 10 },
  { ...fixtureTool("blocked-build", "vrcforge_build_test_avatar", "not_executed", "The queued Unity request did not start."), sequence: 11 },
], steps: [
  { actionId: "tool-navigation", result: { loadCall: { name: "load_internal_tool_block" } } },
  { actionId: "blocked-build", result: { code: "cancelled_before_dispatch", cause: { writeOwner: buildOwner } } },
] };
const bundle=await build({stdin:{resolveDir:process.cwd(),loader:'tsx',contents:`
import React from 'react';import {createRoot} from 'react-dom/client';
import {ConversationCard, StreamingPhaseStatus} from './src/components/chat/conversation-card';
import i18n,{initializeI18n,setLocale} from './src/i18n';
import {conversationItemText} from './src/lib/conversation-utils';
import {responseFromRuntimeTurnEvent} from './src/hooks/use-runtime-turn-continuation';
import {chatTurnFields} from './src/lib/chat-timeline-presentation';
import {SubAgentConversation} from './src/components/subagents/sub-agent-conversation';
window.copied = [];
const requests = ${JSON.stringify(isolatedStatuses)};
for (const [id, raw] of requests) {
  const converted = responseFromRuntimeTurnEvent({ sessionId: raw.sessionId || "session-fixture", turnId: id, ...raw });
  window.requests ??= [];
  window.requests.push(converted);
}
void initializeI18n().then(()=>setLocale('zh-CN')).then(()=>{
  createRoot(document.getElementById('card')).render(<ConversationCard item={{id:'old-failure',type:'agent',response:${JSON.stringify(polluted)}}}/>);
  createRoot(document.getElementById('partial')).render(<ConversationCard item={{id:'partial',type:'agent',response:${JSON.stringify(withoutFinal)}}}/>);
  createRoot(document.getElementById('legacy')).render(<ConversationCard item={{id:'legacy',type:'error',text:'Runtime stack trace sentinel'}}/>);
  createRoot(document.getElementById('g-live-tool')).render(<StreamingPhaseStatus nowMs={75000} item={{type:'streaming', phase:'waiting_for_model', providerRequestIndex:6,
    providerLastActivityAt:new Date(-5000).toISOString(), phaseStartedAt:new Date(-5000).toISOString(),
    timeline:[{...${JSON.stringify(fixtureTool("active-control", "vrcforge_load_internal_tool_block", "started", ""))},kind:'tool_call', timestamp:new Date(0).toISOString()}]}} />);
  for (const [id, response, developerOptionsEnabled] of [
    ['legacy-tool', ${JSON.stringify(legacyTool)}, false],
    ['invalid-action', ${JSON.stringify(invalidAction)}, false],
    ['pending-shell', ${JSON.stringify(pendingShell)}, false],
    ['native-tool', ${JSON.stringify(nativeTool)}, true],
    ['g-pending-build', ${JSON.stringify(gPendingBuild)}, false],
    ['g-failed-history', ${JSON.stringify(gFailedHistory)}, false],
  ]) {
    createRoot(document.getElementById(id)).render(<ConversationCard item={{id,type:'agent',response}} developerOptionsEnabled={developerOptionsEnabled}/>);
  }
  const factRows = ${JSON.stringify(factRows)};
  for (const [id, response] of [...${JSON.stringify(identifiedFailures)}, ...factRows, ...requests.map(([id], index) => [id, window.requests[index]])]) {
    const fields = id === "failed-legacy" ? chatTurnFields(response)
      : id === "failed-typed" ? { response: responseFromRuntimeTurnEvent({ ...response, continuationSource:"approval_finished" }) }
      : { response };
    createRoot(document.getElementById(id)).render(<ConversationCard item={{id,type:'agent',...fields}}
      onCopyItem={async (item)=>{window.copied.push(conversationItemText(item,i18n.t));return true;}}/>);
  }
  const rawResult = { ...factRows.find(([id])=>id==="missing-checks")[1], clientTurnId:"child", sessionId:"child-session" };
  const {code, message} = rawResult.plan.businessStatus;
  const child = { id:"child", status:"paused", task:"Check the assembly", childSessionId:"child-session",
    reason:code, errorCode:code, error:message, summary:message, result:{rawResult,summaryText:message,runtimeError:{message}} };
  const childSection = document.createElement("section");
  childSection.id = "child-acceptance";
  document.body.appendChild(childSection);
  const listOnly = { ...child, id:"child-list", result:undefined, events:[{event:"paused",data:{error:message}}] };
  createRoot(childSection).render(<SubAgentConversation endpoint="" turns={[child,listOnly]} developerOptionsEnabled/>);
});
`},bundle:true,write:false,format:'iife',jsx:'automatic',platform:'browser'});
const server=createServer((_req,res)=>{res.setHeader('Content-Type','text/html');res.end(`<div id="card"></div><div id="partial"></div><div id="legacy"></div><div id="legacy-tool"></div><div id="native-tool"></div><div id="invalid-action"></div><div id="pending-shell"></div><div id="g-live-tool"></div><div id="g-pending-build"></div><div id="g-failed-history"></div>${[...identifiedFailures, ...isolatedStatuses, ...factRows].map(([id]) => `<section id="${id}"></section>`).join("")}<script>${bundle.outputFiles[0].text.replaceAll('</script','<\\/script')}</script>`)});
let browser;
try{
 await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));browser=await chromium.launch({headless:true,channel:'msedge'});
 const page=await browser.newPage();const errors=[];page.on('pageerror',e=>errors.push(e.message));await page.goto(`http://127.0.0.1:${server.address().port}`);
 await page.locator('#card [data-vrcforge-terminal-status]').waitFor();
 for (const [id, , facts] of factRows) {
   const section = page.locator("#" + id);
   const text = await section.locator("[data-vrcforge-terminal-status]").innerText();
   for (const fact of facts) assert.ok(text.includes(fact), id + " should render " + fact);
   assert.doesNotMatch(text, /private |other_tool|vrcforge_doctor_report/);
   if (id.startsWith("missing-")) assert.doesNotMatch(text, /private_operation|已暂停|\n/);
   if (id === "paused-tool") assert.equal(text.match(/退出码 7/g).length, 1);
   if (id.startsWith("failed")) {
     await section.getByRole("button", { name: messages.chat.copyMessage, exact: true }).click();
     assert.equal(await page.evaluate(() => window.copied.at(-1)), originalFinal);
   }
 }
 const child = page.locator("#child-acceptance");
 await child.locator("[data-vrcforge-terminal-status]").getByText("Check the running assembly").waitFor();
 for (const button of await child.locator("[data-subagent-technical-details]").all()) await button.click();
 assert.doesNotMatch(await child.textContent(), /private retry instruction/);
 await page.locator('#pending-shell [data-vrcforge-terminal-status]').getByText(messages.chat.runtimeTerminal.shellResultInterruptedMessage).waitFor();
 const invalidActionText = await page.locator('#invalid-action').innerText();
 assert.ok(invalidActionText.includes(messages.chat.runtimeTerminal.previousResultsKept));
 assert.match(invalidActionText, /助手没能修正下一步操作/);
 await page.locator('#partial [data-vrcforge-terminal-status]').waitFor();
 assert.equal(await page.locator('#partial [data-vrcforge-terminal-status]').count(),1,'commentary-only turns still get one error card');
 for (const [id, , failureText] of identifiedFailures) {
   const section = page.locator(`#${id}`);
   const status = section.locator("[data-vrcforge-terminal-status][role=status]");
   await status.getByText(failureText, { exact: id !== "provider-public" && id !== "invalid-action-public" }).waitFor();
   const reply = section.locator("[data-chat-quote-content]").filter({ hasText: "I verified the wardrobe binding." });
   await reply.getByText("The saved default is original.").waitFor();
   assert.equal((await reply.locator("pre").innerText()).trim(), "Wardrobe default: 0");
   assert.equal(await reply.locator("[role=status]").count(), 0);
   assert.doesNotMatch(await section.innerText(), /HOST FAILURE PLACEHOLDER/);
   await section.getByRole("button", { name: messages.chat.copyMessage, exact: true }).click();
   assert.equal(await page.evaluate(() => window.copied.at(-1)), originalFinal);
 }
 for (const [id, , channel, hard] of isolatedStatuses) {
   const section = page.locator(`#${id}`);
   const status = section.locator(`[data-vrcforge-terminal-status="${channel.code}"][role="${hard ? "alert" : "status"}"]`);
   const presentText = hard ? ({
     provider_rate_limited: messages.chat.runtimeTerminal.providerRateLimitedMessage,
     provider_timeout: messages.chat.providerResponseTimedOut,
     provider_connection_failed: messages.chat.runtimeTerminal.providerConnectionFailedMessage,
     provider_auth_failed: messages.chat.runtimeTerminal.providerAuthFailedMessage,
   }[channel.code] || messages.chat.runError)
     : ["observation-wait", "write_readback_pending"].includes(id) ? messages.chat.runtimeTerminal.operationAwaitingResult : channel.message;
   await status.getByText(presentText).waitFor();
   assert.doesNotMatch(await section.innerText(), /HOST FAILURE PLACEHOLDER/);
   const reply = section.locator("[data-chat-quote-content]");
   if (id === "observation-wait" || hard) {
     await reply.getByText("The saved default is original.").waitFor();
     assert.equal(await reply.locator("[role=status], [role=alert]").count(), 0);
     await section.getByRole("button", { name: messages.chat.copyMessage, exact: true }).click();
     assert.equal(await page.evaluate(() => window.copied.at(-1)), originalFinal);
   } else {
     assert.equal(await reply.count(), 0);
   }
 }
 assert.doesNotMatch(await page.locator("#observation-wait").innerText(), /vrcforge_get_runtime_observation|existing-observation-job/);
 const liveTool = page.locator("#g-live-tool [data-chat-current-activity]");
 assert.doesNotMatch(await liveTool.innerText(), /暂未收到模型的新响应|回复还没到/);
 assert.equal(await liveTool.locator("details").count(), 0);
 assert.match(await liveTool.locator("[data-chat-phase-elapsed]").innerText(), /1.*15/);
 await liveTool.getByText(messages.chat.toolDirectoryActivity).waitFor();
 assert.doesNotMatch(await liveTool.innerText(), /load_internal_tool_block/);
 for (const [id, terminal] of [["g-pending-build", messages.chat.runtimeTerminal.operationAwaitingResult],
   ["g-failed-history", "vrcforge_read_conversation"]]) {
   const card = page.locator(`#${id}`);
   await card.locator("[data-vrcforge-terminal-status]").getByText(terminal).waitFor({ timeout: 5000 });
   await card.locator("button:has([data-chat-turn-elapsed])").click();
   await card.locator("[data-agent-tool-call-group] button").first().click();
   const unopened = card.locator("[data-agent-tool-call-group] button[aria-expanded=false]");
   const count = await unopened.count();
   for (let index = 0; index < count; index++) await unopened.first().click();
   assert.doesNotMatch(await card.innerText(), /The command was invoked|Inspect the actual objects|load_internal_tool_block|chat_turn_source_unavailable|409:/);
 }
 const owner = page.locator("#g-failed-history [data-unity-write-owner]");
 await owner.getByText("original-chat").waitFor();
 await owner.getByText("original-build-turn").waitFor();
 await owner.getByText(messages.chat.localBuildTestActivity).waitFor();
 await owner.getByText(messages.chat.unityWriteOwner.since).waitFor();
 assert.ok((await page.locator('#legacy').innerText()).includes(messages.chat.runError));
 assert.doesNotMatch(await page.locator('#legacy').innerText(),/stack trace sentinel/);
 await page.locator('#legacy-tool button[aria-expanded]').first().click();
 await page.locator('#legacy-tool').getByText("HTTP 500", { exact: true }).waitFor();
 assert.doesNotMatch(await page.locator('#legacy-tool').textContent(), /raw tool failure sentinel/);
 await page.locator('#native-tool button:has([data-chat-turn-elapsed])').click();
 await page.locator('#native-tool [data-agent-tool-call-group] button').first().click();
 await page.locator('#native-tool [data-agent-tool-call-group] button[aria-expanded="false"]').click();
 await page.locator('#native-tool').getByText("HTTP 500", { exact: true }).waitFor();
 assert.doesNotMatch(await page.locator('#native-tool').innerText(), /raw tool failure sentinel/);
 const diagnostics = page.locator('#native-tool [data-chat-tool-diagnostics]');
 assert.equal(await diagnostics.getByText(toolError, { exact: true }).isVisible(), false);
 await diagnostics.locator('summary').click();
 await diagnostics.getByText(toolError, { exact: true }).waitFor();
 const body=await page.locator('#card').innerText();
 assert.ok(body.includes(expectedText),'real ConversationCard corrects old polluted display from typed post_tool phase');
 assert.doesNotMatch(body,/本轮未执行工具|响应开始前|连接失败 · 未完成/);
 assert.ok(body.includes(terminal));
 assert.deepEqual(errors,[]);
 if(process.env.VRCFORGE_TERMINAL_EVIDENCE_DIR){const dir=process.env.VRCFORGE_TERMINAL_EVIDENCE_DIR;await page.locator('#card').screenshot({path:dir+'/original-turn-card.png'});await writeFile(dir+'/replay-validation.json',JSON.stringify({originalTurnId:response.turnId,phase:response.plan.plannerFailure.phase,confirmedResultRetained:true,postToolReplyLocalized:true,legacyPollutionCorrectedOnlyInDisplay:true,unknownAndInitialNeutral:true,successIdentityUnchanged:true,realCardNoFalseZeroToolClaim:true,pageErrors:errors},null,2));}
 console.log('provider failure original-turn replay: phase-aware Card, missing final, legacy, and unknown/initial/success passed');
}finally{await browser?.close();await new Promise(resolve=>server.close(resolve));}
