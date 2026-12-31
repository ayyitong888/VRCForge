import assert from 'node:assert/strict';
import { build } from 'esbuild';
import { readFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { createRequire } from 'node:module';

const bundle = await build({ stdin: { resolveDir: process.cwd(), loader: 'tsx', contents: `
import React from 'react';
import {createRoot} from 'react-dom/client';
import {useRuntimeWorkspace} from './src/hooks/use-runtime-workspace';
import {useDesktopEvents} from './src/app/desktop-events';
import {useApprovalNotifications} from './src/features/attention/use-approval-notifications';
import {runtimeReviewTargets} from './src/lib/runtime-scope';
const noop=()=>{};
function Harness(){
  const [selectedSessionId,setSelectedSessionId]=React.useState(window.fixture.selectedSessionId ?? window.fixture.sessionId);
  window.selectSession=setSelectedSessionId;
  window.state=useRuntimeWorkspace({endpoint:'fixture',runtimeConnected:true,sessionId:selectedSessionId,
    activeRuntimeProjectPath:'fixture-project',activeProjectPath:'fixture-project',sending:false,pendingApprovals:0,
    chatForSessionId:id=>window.fixture.chats?.[id],
    applyConfirmedHealth:noop,setAgentApprovals:noop,setError:noop});
  useDesktopEvents('fixture', {
    applyFollowupReceipt:noop,patchRuntimeRun:noop,deliverRuntimeTurnContinuation:noop,refreshBootstrap:noop,
    refreshRuntimeRuns:noop,refreshSubAgents:noop,resumeContinuations:noop,
    refreshRuntimeNotifications:window.state.refreshRuntimeNotifications,
  });
  const [inbox,update]=React.useState({rows:window.fixture.approvals??[]});
  window.updateInbox=update;
  useApprovalNotifications(inbox.rows,inbox.rows.filter(a=>a.status==='pending'&&a.id!==inbox.processing),noop);
  window.reviews=runtimeReviewTargets(Object.values(window.fixture.chats??{}),window.state.runtimeAttention,[]);
  return <div>Runtime notification harness</div>;
}
createRoot(document.getElementById('root')).render(<Harness/>);
` }, bundle: true, write: false, platform: 'browser', format: 'iife', plugins: [{name:'runtime-fixtures',setup(b){
  if(process.env.VRCFORGE_NOTIFICATION_BASELINE_HOOK) b.onLoad({filter:/use-runtime-workspace\.ts$/},async()=>({loader:'ts',contents:await readFile(process.env.VRCFORGE_NOTIFICATION_BASELINE_HOOK,'utf8')}));
  b.onResolve({filter:/^react-i18next$/},()=>({path:'i18n',namespace:'fixture'}));
  b.onResolve({filter:/^@tauri-apps\/api\/event$/},()=>({path:'events',namespace:'fixture'}));
  b.onResolve({filter:/notification-sound-delivery$/},()=>({path:'sound',namespace:'fixture'}));
  b.onResolve({filter:/^(?:\.\.\/){1,2}lib\/api$/},a=>/use-runtime-(workspace|snapshot|notifications)\.ts$/.test(a.importer)?{path:'api',namespace:'fixture'}:undefined);
  b.onResolve({filter:/^(?:\.\.\/){1,2}lib\/api\/agent-runtime$/},a=>/use-runtime-(workspace|snapshot|notifications)\.ts$/.test(a.importer)?{path:'receipt',namespace:'fixture'}:undefined);
  b.onLoad({filter:/.*/,namespace:'fixture'},a=>({loader:'js',contents:a.path==='i18n'?`const t=k=>k;export const useTranslation=()=>({t});`:
    a.path==='events'?`export async function listen(name,fn){window.events[name]=payload=>fn({payload});return ()=>delete window.events[name];}`:
    a.path==='sound'?`export const playNotificationSoundOnce=async(...args)=>{window.calls.push({sound:args});if(window.fixture.pauseSound)await new Promise(resolve=>window.releaseSound=resolve);return true;};`:
    a.path==='receipt'?`export const fetchAgentRuns=async(...args)=>{window.calls.push({ledger:args});const result=structuredClone(window.fixture.snapshot.runs);if(window.fixture.pauseLedger)await new Promise(resolve=>window.releaseLedger=resolve);return result;};export const fetchAgentTurnResponse=async(...args)=>{window.calls.push({receipt:args});return structuredClone(window.fixture.receipt);};`:
    `export const fetchDesktopRuntimeSnapshot=async()=>structuredClone(window.fixture.snapshot);
     export const cancelAgentDesktopAction=async()=>({}); export const fetchActiveAgentDesktopActions=async()=>({actions:[]});
     export const fetchWorkspaceDiff=async()=>({});export const refreshUnityReadiness=async()=>({});`}));
}}]});
const server=createServer((req,res)=>{res.setHeader('Content-Type','text/html');res.end('<div id="root"></div><script>'+bundle.outputFiles[0].text.replaceAll('</script','<\\/script')+'</script>');});
await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
const require=createRequire(import.meta.url);
const {chromium}=require(process.env.VRCFORGE_PLAYWRIGHT_PATH || 'playwright');
let browser;
try {
  browser=await chromium.launch({headless:true,channel:process.env.VRCFORGE_BROWSER_CHANNEL || 'msedge'});
  const errors=[];
  const open=async fixture=>{
    const page=await browser.newPage();
    await page.addInitScript(()=>{window.events={};window.emit=message=>window.events['vrcforge-backend-event'](message);});
    page.on('pageerror',e=>errors.push(e.message));
    await page.addInitScript(value=>{window.fixture=value;window.calls=[];const timers=new Map();let timerId=0;window.setInterval=fn=>{timers.set(++timerId,fn);return timerId;};window.clearInterval=id=>timers.delete(id);window.tick=()=>{for(const fn of [...timers.values()])fn();};window.__TAURI_INTERNALS__={invoke:async(command,args)=>{window.calls.push({command,args});}};},fixture);
    await page.goto(`http://127.0.0.1:${server.address().port}`);
    return page;
  };
  const identity={sessionId:'session',clientTurnId:'client-turn',turnId:'backend-turn'};
  const run={...identity,status:'blocked',startedAt:'2026-01-01T00:00:00Z'};
  const response={...identity,plan:{completionGate:{status:'needs_user_action',reason:'question_pending'}}};
  const approval={id:'curve',status:'pending',taskContext:{sessionId:'session'}};
  const blockedApproval={...run,completionReason:'approval_pending',nextStep:'needs_user_action'};
  const resumed={...identity,status:'running',turnId:'next',clientTurnId:'next',startedAt:'2026-01-01T00:00:06Z'};
  const flush=page=>page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve()))));
  const done={...run,status:'completed'};
  // The first time this chat appears in the ledger, the following turn is already running.
  // Simulate a terminal event during an older poll, then change chats while sound loads.
  const fast=await open({sessionId:'other',pauseLedger:true,pauseSound:true,snapshot:{runs:{runs:[resumed,done]}}});
  await fast.waitForFunction(()=>!!window.releaseLedger);
  await fast.evaluate(done=>{
    window.emit({type:'agentRuntimeTurn',payload:done});
    window.emit({type:'agentRuntimeRuns'});
    window.fixture.pauseLedger=false;
  },done);
  await fast.evaluate(()=>window.releaseLedger());
  await fast.waitForFunction(()=>!!window.releaseSound,null,{timeout:2500});
  assert.equal(await fast.evaluate(()=>window.calls.filter(c=>c.ledger).length),2,'a burst while busy schedules one follow-up read');
  await fast.evaluate(()=>{window.selectSession('session');window.tick();});
  await fast.waitForFunction(()=>window.calls.filter(c=>c.ledger).length===3);
  await flush(fast);
  await fast.evaluate(()=>{window.fixture.pauseSound=false;window.releaseSound();});
  await fast.waitForFunction(()=>window.calls.some(c=>c.command),null,{timeout:2500});
  await fast.evaluate(()=>{
    const [next,previous]=window.fixture.snapshot.runs.runs;
    next.status='completed';
    window.fixture.snapshot.runs.runs.push({...previous,sessionId:'third',clientTurnId:'third',turnId:'third'});
    window.emit({type:'agentRuntimeRuns'});
  });
  await fast.waitForFunction(()=>window.calls.filter(c=>c.command).length===3,null,{timeout:2500});
  assert.deepEqual(await fast.evaluate(()=>window.calls.filter(c=>c.command).map(c=>c.args.request.title)),
    Array(3).fill('workspace.notificationCompletedTitle'),'each completed turn notifies once, including background sessions');
  await fast.close();

  const polled=await open({sessionId:'',snapshot:{runs:{runs:[]}}});
  await polled.waitForFunction(()=>window.calls.some(c=>c.ledger));
  await polled.evaluate(({done,resumed})=>{
    window.fixture.snapshot.runs.runs=[resumed,done,{...done,sessionId:'stale',status:'blocked'},
      {...resumed,sessionId:'stale'}];
    window.tick();
  },{done,resumed});
  await polled.waitForFunction(()=>window.calls.some(c=>c.command),null,{timeout:2500});
  await flush(polled);
  assert.deepEqual(await polled.evaluate(()=>window.calls.filter(c=>c.command).map(c=>c.args.request.title)),
    ['workspace.notificationCompletedTitle'],'poll fallback keeps terminal turns but drops superseded blockers');
  await polled.close();

  // An approval can arrive before the next ledger poll, even in a background chat.
  const gated=await open({sessionId:'other',approvals:[approval],chats:{session:{id:'owner',sessionId:'session',items:[]}},
    snapshot:{runs:{runs:[blockedApproval]}}});
  await gated.waitForFunction(()=>window.calls.some(c=>c.command==='show_approval_notification'));
  await flush(gated);
  assert.deepEqual(await gated.evaluate(()=>window.calls.filter(c=>c.command).map(c=>c.command)),['show_approval_notification'],
    'the actionable approval owns its only notification');
  assert.equal(await gated.evaluate(()=>window.reviews.length),0,'the same approval cannot also be a blocked review');
  await gated.evaluate(resumed=>{
    window.updateInbox({rows:window.fixture.approvals,processing:'curve'});
    window.fixture.snapshot.runs.runs.unshift(resumed);
    window.tick();
  },resumed);
  await gated.waitForFunction(()=>window.calls.filter(c=>c.ledger).length>=2);
  await flush(gated);
  assert.equal(await gated.evaluate(()=>window.calls.filter(c=>c.sound).length),1,'a resumed approval must not sound again');
  await gated.evaluate(()=>window.updateInbox({rows:[{...window.fixture.approvals[0],status:'applied'}]}));
  await flush(gated);
  await gated.evaluate(()=>window.updateInbox({rows:window.fixture.approvals}));
  await flush(gated);
  assert.equal(await gated.evaluate(()=>window.calls.filter(c=>c.command).length),1,'a stale snapshot cannot re-announce the same approval');
  // Sanitized sequence: three later approvals were already answered before their
  // first notification poll, which arrived 5.05 s, 3.12 s and 8.86 s after resume.
  for(const [index,offset] of [5053,3116,8863].entries()){
    await gated.evaluate(index=>{
      window.updateInbox({rows:[{...window.fixture.approvals[0],id:'action-'+index}]});
    },index);
    await gated.waitForFunction(n=>window.calls.filter(c=>c.command==='show_approval_notification').length===n,index+2);
    await gated.evaluate(({index,offset,blockedApproval,resumed})=>{
      window.updateInbox({rows:[]});
      const poll=Date.UTC(2026,0,1,0,index+1);
      const time=ms=>new Date(poll-offset-ms).toISOString();
      window.fixture.snapshot.runs.runs.unshift(
        {...resumed,startedAt:time(0),turnId:'resume-'+index,clientTurnId:'resume-'+index},
        {...blockedApproval,startedAt:time(8000),turnId:'old-'+index,clientTurnId:'old-'+index});
      window.tick();
    },{index,offset,blockedApproval,resumed});
    await flush(gated);
  }
  assert.deepEqual(await gated.evaluate(()=>window.calls.filter(c=>c.command).map(c=>c.args.request.approvalId)),
    ['curve','action-0','action-1','action-2'],'every distinct approval notifies once with no historical blocker');
  await gated.close();

  const late=await open({sessionId:'other',approvals:[approval],pauseSound:true,snapshot:{runs:{runs:[]}}});
  await late.waitForFunction(()=>!!window.releaseSound);
  await late.evaluate(()=>window.updateInbox({rows:window.fixture.approvals,processing:'curve'}));
  await flush(late);
  await late.evaluate(()=>window.releaseSound());
  assert.equal(await late.evaluate(()=>window.calls.filter(c=>c.command).length),0,'a click while audio is loading cancels the stale toast');
  await late.close();
  const childRuns = process.env.VRCFORGE_CHILD_NOTIFICATION_REPLAY
    ? JSON.parse(await readFile(process.env.VRCFORGE_CHILD_NOTIFICATION_REPLAY, 'utf8'))
    : ['sub-agent', 'sub-agent-worker'].flatMap(agent => ['failed', 'completed', 'blocked'].map(status =>
      ({...run, sessionId:agent + '-' + status, agent, status})));
  const pending = await open({sessionId:identity.sessionId, snapshot:{runs:{runs:childRuns}}});
  await pending.waitForFunction(() => window.calls.some(call => call.ledger));
  const final = {...run, agent:'desktop-agent', continuationSource:'sub_agent_finished', status:'completed'};
  await pending.evaluate(parent => {
    window.fixture.snapshot.runs.runs.push(parent);
    window.tick();
  }, final);
  await pending.waitForFunction(() => window.calls.some(c => c.command === 'show_background_goal_notification'));
  assert.deepEqual(await pending.evaluate(() => window.calls.filter(c => c.command).map(c => c.args.request.title)),
    ['workspace.notificationCompletedTitle'], 'the main turn alone notifies after the child receipts and a second poll');
  assert.equal(await pending.evaluate(() => window.calls.filter(c => c.sound).length), 1);
  await pending.close();
  // A parent can ask for a decision while it continues other work.
  const asyncQuestion = process.env.VRCFORGE_ASYNC_QUESTION_REPLAY
    ? JSON.parse(await readFile(process.env.VRCFORGE_ASYNC_QUESTION_REPLAY, 'utf8'))
    : {questionId:'async-decision', sessionId:identity.sessionId, kind:'decision', question:'Keep the existing outfit?',
      status:'pending', blocking:false, needsUserAction:true, notifyOnCreate:true};
  const suppressedQuestion = {...asyncQuestion, questionId:'internal', notifyOnCreate:false};
  const ongoing = await open({sessionId:asyncQuestion.sessionId, chats:{[asyncQuestion.sessionId]:{id:'parent-chat'}},
    snapshot:{questions:{questions:[asyncQuestion,suppressedQuestion]},
      runs:{runs:[{...identity, sessionId:asyncQuestion.sessionId, agent:'desktop-agent', status:'running'}]}}});
  await ongoing.waitForFunction(id => window.state.agentQuestions.some(q => q.questionId === id), asyncQuestion.questionId);
  await ongoing.evaluate(() => window.state.refreshRuntimeRuns());
  const actual = await ongoing.evaluate(() => window.calls.filter(c => c.command || c.sound));
  assert.deepEqual(actual.filter(c => c.command).map(c => [c.command,c.args.request.chatId,c.args.request.questionId]),
    [['show_agent_question_notification','parent-chat',asyncQuestion.questionId]]);
  assert.equal(actual.find(c => c.command).args.request.body, asyncQuestion.question.replace(/\s+/g, ' ').trim());
  assert.deepEqual(actual.filter(c => c.sound).map(c => c.sound[1]), ['ordinary']);
  await ongoing.close();
  // A pending call_user question and its terminal run arrive through independent observers.
  const questionReplay = process.env.VRCFORGE_BLOCKED_QUESTION_REPLAY
    ? JSON.parse(await readFile(process.env.VRCFORGE_BLOCKED_QUESTION_REPLAY, 'utf8'))
    : { run: {...run, notificationQuestionId:'decision'}, question: {
      sessionId:identity.sessionId, originTurnId:identity.turnId, originClientTurnId:identity.clientTurnId,
      questionId:'decision', status:'pending', sourceTool:'call_user', notifyOnCreate:true, needsUserAction:true, question:'Which project?',
    }};
  for (const ledgerFirst of [true, false]) {
    const {run:blocked, question} = questionReplay;
    const both = await open({sessionId:blocked.sessionId, selectedSessionId:ledgerFirst ? blocked.sessionId : 'other',
      chats:{[blocked.sessionId]:{id:'owner-chat'}},
      snapshot:{runs:{runs:ledgerFirst ? [blocked] : []}}});
    await both.waitForFunction(() => window.calls.some(c => c.ledger));
    if (ledgerFirst) await both.waitForFunction(() => window.state.runtimeAttention.length === 1);
    else {
      await both.evaluate(question => window.state.notifyPendingAgentQuestions([question]), question);
      await both.waitForFunction(() => window.calls.some(c => c.command === 'show_agent_question_notification'));
    }
    await both.evaluate(({blocked, question}) => {
      window.fixture.snapshot.runs.runs = [blocked];
      window.state.notifyPendingAgentQuestions([question]);
      window.tick();
    }, {blocked, question});
    await both.waitForFunction(() => window.calls.some(c => c.command === 'show_agent_question_notification')
      && window.calls.filter(c => c.ledger).length >= 2);
    await both.evaluate(() => window.tick());
    const deliveries = await both.evaluate(() => window.calls.filter(c => c.command || c.sound));
    assert.deepEqual(deliveries.filter(c => c.command).map(c => c.command), ['show_agent_question_notification'],
      'the clickable question owns the only toast in either arrival order');
    const request = deliveries.find(c => c.command).args.request;
    assert.equal(request.questionId, question.questionId);
    assert.equal(request.chatId, 'owner-chat');
    assert.deepEqual(deliveries.filter(c => c.sound).map(c => c.sound[1]), ['blocking']);
    await both.evaluate(question => window.state.notifyPendingAgentQuestions([
      question, {...question, questionId:'second-decision'},
    ]), question);
    await both.waitForFunction(() => window.calls.filter(c => c.command === 'show_agent_question_notification').length === 2);
    assert.equal(await both.evaluate(() => window.calls.filter(c => c.sound).length), 2, 'a new question in the same chat sounds once');
    await both.close();
  }
  const page=await open({sessionId:identity.sessionId,snapshot:{runs:{runs:[run]}},receipt:{...identity,ok:true,status:'missing'}});
  const waitToasts=async count=>page.waitForFunction(n=>window.calls.filter(c=>c.command==='show_background_goal_notification').length===n,count);
  const read=()=>page.evaluate(()=>({toasts:window.calls.filter(c=>c.command==='show_background_goal_notification'),sounds:window.calls.filter(c=>c.sound),reads:window.calls.filter(c=>c.receipt).length,attention:window.state.runtimeAttention}));
  await waitToasts(1);
  let state=await read();
  assert.equal(state.attention.length,1);
  assert.equal(state.sounds[0].sound[1],'blocking');
  assert.equal(state.toasts[0].args.request.title,'workspace.notificationBlockedTitle');

  // Same IDs, later durable lifecycle state after the response cache was lost.
  await page.evaluate(async()=>{window.fixture.snapshot.runs.runs[0].status='completed';window.tick();});
  await waitToasts(2);
  state=await read();
  assert.equal(state.reads,0,'durable lifecycle notification must not depend on volatile response cache');
  assert.equal(state.attention.length,0,'only blocked remains in review sidebar');
  assert.equal(state.sounds[1].sound[1],'ordinary');
  assert.equal(state.toasts[1].args.request.title,'workspace.notificationCompletedTitle');
  await page.evaluate(async()=>{window.tick();});
  await page.waitForTimeout(100);
  assert.equal((await read()).toasts.length,2,'polling does not redeliver terminal toast');

  let count=2;
  for (const status of ['failed','cancelled','stopped']) {
    await page.evaluate(async status=>{
      const run=window.fixture.snapshot.runs.runs[0];
      Object.assign(run,{status,clientTurnId:status,turnId:'backend-'+status});
      // Provider/transport failure can have no final model response at all.
      window.fixture.receipt={ok:true,status:'failed',sessionId:run.sessionId,clientTurnId:run.clientTurnId,error:'transport closed'};
      window.tick();
    },status);
    await waitToasts(++count);
    state=await read();
    assert.equal(state.attention.length,0,`${status} is not human blockage`);
    assert.equal(state.sounds.at(-1).sound[1],'ordinary');
    assert.equal(state.toasts.at(-1).args.request.title,`workspace.notification${status==='failed'?'Failed':'Stopped'}Title`);
  }
  await page.close();
  const detailed=await open({sessionId:'elsewhere',chats:{session:{id:'owner-chat',title:'工程依赖检查'},elsewhere:{id:'foreign-chat',title:'另一个对话'}},
    snapshot:{runs:{runs:[{...identity,status:'completed',notificationPreview:'**VRCFury** 已安装。\n\n已读取版本。'},
      {...identity,turnId:'different-backend',clientTurnId:'different-client',sessionId:'missing-chat',status:'failed',messageSummary:'检查包配置',notificationPreview:'无法读取包清单。'}]}}});
  await detailed.waitForFunction(()=>window.calls.filter(c=>c.command==='show_background_goal_notification').length===2);
  assert.deepEqual(await detailed.evaluate(()=>window.calls.filter(c=>c.command==='show_background_goal_notification').map(c=>c.args.request).sort((a,b)=>a.title.localeCompare(b.title))),
    [{title:'工程依赖检查',body:'VRCFury 已安装。 已读取版本。',silent:true},{title:'检查包配置',body:'workspace.notificationFailedTitle · 无法读取包清单。',silent:true}]);
  await detailed.close();
  const saveWarning=await open({sessionId:identity.sessionId,chats:{session:{id:'owner-chat',title:'资产交付'}},
    snapshot:{runs:{runs:[{...identity,status:'completed',completionReason:'accepted_with_save_warning',
      notificationPreview:'长预览内容'.repeat(120)}]}}});
  await saveWarning.waitForFunction(()=>window.calls.some(c=>c.command==='show_background_goal_notification'));
  const saveWarningRequest=await saveWarning.evaluate(()=>window.calls.find(c=>c.command==='show_background_goal_notification').args.request);
  assert.equal(saveWarningRequest.title,'资产交付','the completed run keeps its conversation title');
  assert.ok(saveWarningRequest.body.startsWith('长预览内容'), 'a completed run uses the supplied preview');
  await saveWarning.close();
  const manual = process.env.VRCFORGE_MANUAL_STOP_REPLAY
    ? JSON.parse(await readFile(process.env.VRCFORGE_MANUAL_STOP_REPLAY,'utf8'))
    : {...identity,status:'cancelled',cancellationReason:'user_stop'};
  // A fresh window has never seen the click. The durable reason still suppresses both deliveries.
  const reopened = await open({sessionId:manual.sessionId,snapshot:{runs:{runs:[manual,{
    ...identity,clientTurnId:'independent-failure',turnId:'failure',status:'failed',
  }]}},receipt:{ok:true,status:'missing'}});
  await reopened.waitForFunction(()=>window.calls.some(c=>c.command==='show_background_goal_notification'));
  const stoppedCalls = await reopened.evaluate(()=>window.calls);
  assert.deepEqual(stoppedCalls.filter(c=>c.command==='show_background_goal_notification').map(c=>c.args.request.title),
    ['workspace.notificationFailedTitle']);
  assert.equal(stoppedCalls.filter(c=>c.sound).length,1,'only the independent failure plays a sound');
  await reopened.close();
  const empty=await open({sessionId:identity.sessionId,selectedSessionId:'',snapshot:{runs:{runs:[run]}},receipt:{...identity,ok:true,status:'missing'}});
  await empty.waitForFunction(()=>window.calls.some(c=>c.command==='show_background_goal_notification'));
  assert.equal(await empty.evaluate(()=>window.state.runtimeAttention.length),1,'blocked reviews are available from an empty new-task view');
  await empty.evaluate(()=>window.selectSession('session'));
  await empty.waitForFunction(()=>window.state.runtimeAttention.length===1);
  await empty.evaluate(()=>{window.selectSession('other-chat');window.tick();});
  await empty.waitForFunction(()=>window.state.runtimeAttention.length===1);
  assert.equal(await empty.evaluate(()=>window.calls.filter(c=>c.command==='show_background_goal_notification').length),1,'scope switching does not duplicate app-wide notification');
  assert.deepEqual(
    await empty.evaluate(()=>window.calls.find(c=>c.ledger)?.ledger[1]),
    {limit:200,scope:'notifications'},
    'notification polls the app-wide lifecycle projection',
  );
  await empty.close();
  const multi=await open({sessionId:'',selectedSessionId:'',snapshot:{runs:{runs:[
    {sessionId:'older',clientTurnId:'older',turnId:'older',status:'blocked',startedAt:'2026-01-01T00:00:00Z'},
    {sessionId:'newer',clientTurnId:'newer',turnId:'newer',status:'completed',startedAt:'2026-01-01T01:00:00Z'},
  ]}},receipt:{ok:true,status:'missing'}});
  await multi.waitForFunction(()=>window.calls.filter(c=>c.command==='show_background_goal_notification').length===2);
  assert.deepEqual((await multi.evaluate(()=>window.calls.filter(c=>c.sound).map(c=>c.sound[1]))).sort(),['blocking','ordinary']);
  await multi.close();
  if(process.env.VRCFORGE_ATTENTION_RECEIPT && process.env.VRCFORGE_ATTENTION_SNAPSHOT){
    const receipt=JSON.parse(await readFile(process.env.VRCFORGE_ATTENTION_RECEIPT,'utf8'));
    const snapshot=JSON.parse(await readFile(process.env.VRCFORGE_ATTENTION_SNAPSHOT,'utf8'));
    const actual=snapshot.runs.runs.find(run=>run.sessionId===receipt.sessionId && run.clientTurnId===receipt.clientTurnId);
    assert.ok(actual);
    // Keep original raw run and receipt, excluding unrelated sessions/questions.
    const replay=await open({sessionId:receipt.sessionId,receipt,snapshot:{runs:{runs:[actual]}}});
    await replay.waitForFunction(()=>window.calls.some(c=>c.command==='show_background_goal_notification'));
    const observed=await replay.evaluate(()=>({toasts:window.calls.filter(c=>c.command==='show_background_goal_notification'),sounds:window.calls.filter(c=>c.sound),attention:window.state.runtimeAttention}));
    assert.equal(observed.toasts.length,1);
    assert.equal(observed.toasts[0].args.request.title,'workspace.notificationFailedTitle');
    assert.equal(observed.sounds[0].sound[1],'ordinary');
    assert.equal(observed.attention.length,0);
    await replay.close();
  }
  assert.deepEqual(errors,[]);
  console.log('PASS real workspace hook: all terminal notifications, blocked-only critical/sidebar, durable restart-safe lifecycle, no-response failure, optional original receipt replay');
} finally {
  await browser?.close();
  await new Promise(resolve=>server.close(resolve));
}
