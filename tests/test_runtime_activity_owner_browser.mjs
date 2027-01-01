import assert from "node:assert/strict";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { readFileSync } from "node:fs";
import { build } from "esbuild";
const original = process.env.VRCFORGE_CHAT_METADATA_REPLAY ? JSON.parse(readFileSync(process.env.VRCFORGE_CHAT_METADATA_REPLAY, "utf8")) : { id: "chat", sessionId: "session", items: [] };
const bundle = await build({ stdin: { loader: "tsx", resolveDir: process.cwd(), contents: `
import React, { useCallback, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { useRuntimeTurnActivity } from './src/hooks/use-runtime-turn-activity';
import { useQuestionContinuationActivity, useRuntimeTurnContinuationDelivery } from './src/hooks/use-runtime-turn-continuation';
import { StreamingPhaseStatus } from './src/components/chat/conversation-card';
import { materializeLiveTurns, useRuntimeTurnValue } from './src/lib/live-chat-turn';
import { elapsedSecondsSince } from './src/lib/chat-streaming';
import { initializeI18n, setLocale } from './src/i18n';
const original = ${JSON.stringify(original)};
const replayLongId = location.search.includes('continuation-replay');
const replayCompaction = location.search.includes('compaction-replay');
const suffix = ':question:owned';
const clientTurnId = replayLongId ? 'q'.repeat(177 - suffix.length) + suffix : 'continuation' + suffix;
const identity = {sessionId:original.sessionId,clientTurnId,turnId:'backend-owned'};
const run = {...identity,status:'running',startedAt:'2026-10-24T00:00:00Z'};
const question={questionId:'owned',sessionId:identity.sessionId,status:'answered',runtimeContinuationStatus:'running',runtimeContinuation:{...identity,status:'running'}};
const alias={...original,id:'session-alias-first',items:[]};
const answerOwner={...original,items:[...original.items,{id:'owned-answer',type:'question_answer',questionId:'owned',text:'answer'}]};
const other={id:'other-chat',sessionId:'other-session',items:[{id:'other-stream',type:'streaming',
 clientTurnId,sessionId:'other-session',turnId:'other-turn',phase:'preparing',text:'',createdAt:run.startedAt}]};
const withAlias=location.search.includes('alias-first');
window.identity=identity;window.pending=[];
function FixtureTurn({item,nowMs}){
 const live=useRuntimeTurnValue(item,current=>current);
 return <section data-owner={live.id}>
   <output data-turn-elapsed={elapsedSecondsSince(live.createdAt,nowMs)}>{live.text}</output>
   {(live.timeline||[]).map(e=><p data-event={e.id} key={e.id}>{e.payload?.summary}</p>)}
   {replayLongId&&<StreamingPhaseStatus item={item} nowMs={nowMs??Date.now()}/>}
 </section>
}
function Harness(){
 const [chats,setChats]=useState(withAlias ? [alias,answerOwner] : replayCompaction ? [original,other] : [original]); const ref=useRef(chats);ref.current=chats;
 const [visible,setVisible]=useState(original.id); const [nowMs,setNowMs]=useState();
 const [questions,setQuestions]=useState(location.search ? [question] : []);const [runs,setRuns]=useState([run]);
 const updateChat=useCallback((id,updater)=>{let changed=false;ref.current=ref.current.map(c=>{if(c.id!==id)return c;const live=materializeLiveTurns(c);const n=updater(live);changed ||= n!==live;return n===live?c:n});if(changed)setChats(ref.current);return changed},[]);
 const append=useCallback((id,item)=>updateChat(id,c=>({...c,items:[...c.items,item]})),[updateChat]);
 const deliver=useRuntimeTurnContinuationDelivery({chats,updateChat,appendToChat:append});
 const questionDelta=useQuestionContinuationActivity({chats,questions,runs,updateChat,settledContinuationKeys:new Set()});
 const externalDelta=useRuntimeTurnActivity({endpoint:'http://fixture',runtimeConnected:true,chats,runs,updateChat,deliver});
 window.discoverQuestion=()=>setQuestions([question]);
 window.delta=d=>{questionDelta(d);externalDelta(d)};window.deliver=deliver;window.chats=chats;window.setRuns=setRuns;
 window.selectChat=setVisible;window.setNowMs=setNowMs;
 window.stream=()=>materializeLiveTurns(ref.current.find(c=>c.id===original.id)).items.find(i=>i.type==='streaming'&&i.clientTurnId===identity.clientTurnId);
 return <main>{chats.find(c=>c.id===visible).items.filter(i=>i.type==='streaming'&&(replayLongId||i.clientTurnId===identity.clientTurnId)).map(i=><FixtureTurn item={i} nowMs={nowMs} key={i.id}/>)}</main>
}
void initializeI18n().then(()=>setLocale('zh-CN')).then(()=>createRoot(document.getElementById('root')).render(<Harness/>));
` }, bundle:true,write:false,platform:"browser",format:"iife",jsx:"automatic",plugins:[{name:"transport",setup(b){
 b.onResolve({filter:/^\.\.\/lib\/api\/agent-runtime$/},args=>args.importer.endsWith('use-runtime-turn-activity.ts')?{path:'transport',namespace:'fixture'}:undefined);
 b.onLoad({filter:/.*/,namespace:'fixture'},()=>({loader:'js',contents:`export const fetchAgentRunTimeline=()=>new Promise(resolve=>window.pending.push(resolve));export const fetchAgentTurnResponse=async()=>({ok:false});`}));
}}]});
const server=createServer((_q,r)=>{r.setHeader('Content-Type','text/html');r.end(`<div id="root"></div><script>${bundle.outputFiles[0].text.replaceAll('</script','<\\/script')}</script>`)});

async function replayReopenedCompaction(browser, url) {
  const page = await browser.newPage();
  const start = Date.parse("2026-10-24T00:00:00Z");
  const time = seconds => new Date(start + seconds * 1000);
  const event = (sequence, status, seconds) => ({ id: `reopen-${sequence}`, sequence,
    timestamp: time(seconds).toISOString(), kind: "context_compaction", payload: { status } });
  const delta = payload => page.evaluate(data => window.delta({ type: "agentRuntimeDelta", ...window.identity, ...data }), payload);
  const snapshot = () => page.evaluate(() => window.stream());
  try {
    await page.clock.setFixedTime(time(15));
    await page.goto(`${url}?continuation-replay&compaction-replay`);
    await page.waitForSelector("[data-owner]", { state: "attached" });
    assert.equal((await snapshot()).phase, undefined, "reopened owner has no live phase before its first ledger page");
    await page.waitForFunction(() => window.pending.length > 0);
    const started = event(0, "started", 0);
    await page.evaluate(timelineEvent => window.pending.shift()({
      ok: true, run: { ...window.identity, status: "running" }, events: [timelineEvent], nextSequence: 1, hasMore: false,
    }), started);
    await page.locator('[data-vrcforge-streaming-phase="compacting_context"]').waitFor();
    assert.equal((await snapshot()).phaseStartedAt, time(0).toISOString());
    await page.clock.setFixedTime(time(40));
    await delta({ phase: "compacting_context", providerRequestIndex: 1, activity: true });
    await page.waitForFunction(() => window.stream()?.providerRequestIndex === 1);
    assert.equal((await snapshot()).providerLastActivityAt, time(40).toISOString());
    assert.equal((await snapshot()).phaseStartedAt, time(0).toISOString());

    await page.clock.setFixedTime(time(113));
    await delta({ timelineEvent: event(1, "completed", 112) });
    await page.locator('[data-vrcforge-streaming-phase="preparing"]').waitFor();
    await delta({ phase: "waiting_for_model", providerRequestIndex: 2, providerRequestStarted: true });
    await page.locator('[data-vrcforge-streaming-phase="waiting_for_model"]').waitFor();
    await page.clock.setFixedTime(time(129));
    await delta({ timelineEvent: started });
    // Even if the old start was absent from the first page, its timestamp predates the live request.
    await delta({ timelineEvent: event(2, "started", 111) });
    await delta({ phase: "compacting_context", providerRequestIndex: 1, activity: true });
    await delta({ phase: "compacting_context", activity: true });
    const resumed = await snapshot();
    assert.equal(resumed.phase, "waiting_for_model");
    assert.equal(resumed.providerRequestIndex, 2);
    assert.equal(resumed.phaseStartedAt, time(113).toISOString());
    assert.equal(resumed.providerLastActivityAt, time(113).toISOString());
    assert.equal(resumed.createdAt, "2026-10-24T00:00:00Z");
    assert.equal(resumed.timeline.some(row => row.payload.phase === "compacting_context"), false);
    console.log("PASS reopened streaming row and ledger backfill preserve compaction, request timing and stale-event protection");
  } finally {
    await page.close();
  }
}

async function replayReopenedTool(browser, url) {
  const page = await browser.newPage();
  const start = Date.parse("2026-10-24T00:00:00Z");
  const at = seconds => new Date(start + seconds * 1000).toISOString();
  const call = { id: "poll", sequence: 2, timestamp: at(6), kind: "tool_call",
    payload: { tool: "vrcforge_core_upgrade_status", status: "started", startedAt: at(5), targetLabel: "Fixture" } };
  const delta = data => page.evaluate(data => window.delta({ type: "agentRuntimeDelta", ...window.identity, ...data }), data);
  try {
    await page.clock.setFixedTime(new Date(at(80)));
    await page.goto(url + "?continuation-replay&compaction-replay");
    await page.waitForFunction(() => window.pending.length > 0);
    await page.evaluate(event => window.pending.shift()({
      ok: true, run: { ...window.identity, status: "running" }, events: [event], nextSequence: 3, hasMore: false,
    }), call);
    const status = page.locator("[data-chat-current-activity]");
    await status.locator("[data-chat-phase-elapsed]").waitFor({ timeout: 3000 });
    await delta({ phase: "waiting_for_model", activity: true, providerRequestIndex: 6 });
    assert.match(await status.innerText(), /正在检查 Core.*Fixture.*1分15秒.*仍在执行/s);
    assert.equal(await status.locator("details").count(), 0);
    await delta({ turnSeq: 9, timelineEvent: { id: "done", sequence: 3, timestamp: at(80), kind: "tool_result",
      payload: { callEventId: call.id, status: "ok" } } });
    await delta({ turnSeq: 10, phase: "waiting_for_model", providerRequestIndex: 7, providerRequestStarted: true });
    await delta({ timelineEvent: call });
    await page.waitForFunction(() => window.stream().providerRequestIndex === 7, null, { timeout: 3000 });
    assert.equal((await page.evaluate(() => window.stream())).phase, "waiting_for_model");
    console.log("PASS reconnect restores the 75s tool clock and ignores a closed call");
  } finally { await page.close(); }
}

let browser;
try {
 await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
 const {chromium}=createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH||'playwright');
 browser=await chromium.launch({headless:true,channel:'msedge'});
 for (const mode of ['', '?question-first', '?alias-first']) {
 const page=await browser.newPage();const errors=[];page.on('pageerror',e=>errors.push(e.message));
 await page.goto(`http://127.0.0.1:${server.address().port}${mode}`);await page.waitForSelector('[data-owner]', { state: 'attached' });
 const event={id:'accepted-before-question',sequence:0,timestamp:'2026-10-24T00:00:01Z',kind:'assistant',payload:{phase:'commentary',summary:'保留已经接收的进度'}};
 if(mode==='?alias-first') assert.deepEqual(await page.evaluate(()=>window.chats[0].items),[], 'a shared session alias without the answer receives no activity');
 await page.evaluate(e=>window.delta({type:'agentRuntimeDelta',...window.identity,timelineEvent:e}),event);
 await page.waitForSelector('[data-event="accepted-before-question"]');await page.evaluate(()=>window.discoverQuestion());
 await page.waitForTimeout(100);assert.equal(await page.locator('[data-owner]').count(),1,'question discovery reuses the runtime owner in the DOM');
 await page.evaluate(()=>window.delta({type:'agentRuntimeDelta',...window.identity,textDelta:'once'}));
 await page.waitForFunction(()=>document.querySelector('output')?.textContent==='once');
 assert.equal(await page.locator('[data-event="accepted-before-question"]').count(),1);
 const final={schema:'vrcforge.runtime_turn_event.v1',continuationSource:'question_answered',sessionId:original.sessionId,clientTurnId:'continuation:question:owned',turnId:'backend-owned',plan:{reply:'需要确认下一步',nextStep:'needs_user_action'},timeline:[]};
 await page.evaluate(e=>window.deliver(e),final);await page.waitForFunction(()=>!document.querySelector('[data-owner]'));
 await page.evaluate(e=>window.deliver(e),final);
 const result=await page.evaluate(id=>window.chats.find(chat=>chat.id===id), original.id);
 assert.equal(result.items.filter(i=>i.type==='agent'&&i.response.clientTurnId===final.clientTurnId).length,1,'one durable reply survives replay');
 assert.equal(result.items.find(i=>i.type==='agent'&&i.response.clientTurnId===final.clientTurnId).timeline[0].id,event.id,'terminal delivery keeps accepted history');
 if (mode === '?question-first') {
   const stopped = { ...final, continuationSource: 'foreground_interrupted', status: 'interrupted', dispatchStopped: true,
     plan: { nextStep: 'interrupted' } };
   await page.evaluate(receipt => window.deliver(receipt, true), stopped);
   await page.waitForFunction(id => window.chats[0].items.some(item => item.type === 'agent'
     && item.response.clientTurnId === id && item.response.status === 'interrupted'), final.clientTurnId);
   const lateChild = { ...final, continuationSource: 'sub_agent_finished', turnId: 'late-child-turn', clientTurnId: 'late-child',
     parentTurnId: final.turnId, parentClientTurnId: final.clientTurnId, plan: { nextStep: 'done', reply: 'Late child result' } };
   assert.equal(await page.evaluate(receipt => window.deliver(receipt, true), lateChild), false);
   const saved = await page.evaluate(chatId => window.chats.find(chat => chat.id === chatId).items, original.id);
   assert.equal(saved.some(item => item.type === 'agent' && item.response.clientTurnId === lateChild.clientTurnId), false);
   const interrupted = saved.find(item => item.type === 'agent' && item.response.clientTurnId === final.clientTurnId);
   assert.equal(interrupted.response.plan.nextStep, 'interrupted');
   assert.equal(interrupted.timeline[0].id, event.id);
 }
 if(mode==='?alias-first') assert.deepEqual(await page.evaluate(()=>window.chats[0].items),[], 'the alias receives neither deltas nor terminal receipts');
 assert.deepEqual(errors,[]);await page.close();
 }
 // Replay the two old transport projections and the exact question receipt.
 // Then replay the corrected phase and provider-activity transports.
 for (const oldTransport of [true, false]) {
   const page = await browser.newPage();
   await page.goto(`http://127.0.0.1:${server.address().port}?continuation-replay`);
   await page.waitForSelector('[data-owner]', { state: 'attached' });
   await page.getByText("处理中", { exact:true }).waitFor();
   await page.evaluate(old => {
     const id = window.identity.clientTurnId;
     window.delta({type:'agentRuntimeDelta',...window.identity,
       clientTurnId:old ? id.slice(0,159) + '…' : id,phase:'waiting_for_model'});
   }, oldTransport);
   if (oldTransport) await page.waitForFunction(() => document.querySelectorAll('[data-owner]').length === 2);
   await page.evaluate(old => {
     const id = window.identity.clientTurnId;
     window.delta({type:'agentRuntimeDelta',...window.identity,
       clientTurnId:old ? id.slice(0,160) : id,phase:'waiting_for_model',activity:true});
   }, oldTransport);
   await page.waitForFunction(expected => document.querySelectorAll('[data-owner]').length === expected, oldTransport ? 3 : 1);
   if (!oldTransport) {
     await page.getByText("正在等待模型", { exact:true }).waitFor();
     assert.equal(await page.locator("[data-reasoning]").count(),0);
     await page.evaluate(() => window.delta({
       type:'agentRuntimeDelta',...window.identity,phase:'running_tool',
       timelineEvent:{id:'tool',sequence:10,timestamp:new Date().toISOString(),kind:'tool_call',
         payload:{tool:'fixture_tool',actionId:'test-tool',status:'started'}},
     }));
     await page.getByText("正在调用 fixture tool", { exact:true }).waitFor();
   }
   await page.evaluate(() => window.deliver({
     schema:'vrcforge.runtime_turn_event.v1',continuationSource:'question_answered',
     ...window.identity,plan:{reply:'完成',nextStep:'done'},timeline:[],
   }));
   await page.waitForFunction(expected => document.querySelectorAll('[data-owner]').length === expected, oldTransport ? 2 : 0);
   await page.close();
 }
 const page = await browser.newPage();
 const startMs = Date.parse("2026-10-24T00:00:00Z");
 await page.clock.setFixedTime(new Date(startMs));
 await page.goto(`http://127.0.0.1:${server.address().port}?continuation-replay&compaction-replay`);
 await page.waitForSelector("[data-owner]", { state: "attached" });
 const at = async seconds => {
   const now = startMs + seconds * 1000;
   await page.clock.setFixedTime(new Date(now));
   await page.evaluate(ms => window.setNowMs(ms), now);
 };
 const delta = payload => page.evaluate(data => window.delta({ type:"agentRuntimeDelta", ...window.identity, ...data }), payload);
 const compactionEvent = (sequence, status, seconds) => ({
   id: `compaction-${sequence}`, sequence, timestamp: new Date(startMs + seconds * 1000).toISOString(),
   kind: "context_compaction", payload: { status },
 });
 const phaseLabel = label => page.getByText(label, { exact:true }).waitFor();
 const compacting = "正在整理上下文，完成后继续";
 const phaseElapsed = page.locator("[data-chat-phase-elapsed]");
 // A dispatched request shows Thinking without the timer until the idle warning.
 const thinkingAt = async seconds => {
   const phase = page.locator('[data-vrcforge-streaming-phase="waiting_for_model"]');
   await phase.getByText("思考中", { exact: true }).waitFor();
   assert.equal(await phaseElapsed.count(), 0);
   assert.equal(await page.evaluate(() => (Date.now() - Date.parse(window.stream().phaseStartedAt)) / 1000), seconds);
 };
 await delta({ phase:"compacting_context", timelineEvent:compactionEvent(0,"started",0) });
 await phaseLabel(compacting);
 await at(40);
 await delta({ phase:"compacting_context", providerRequestIndex:1, activity:true });
 await phaseLabel(compacting);
 await phaseElapsed.getByText("40秒", { exact:true }).waitFor();
 await page.evaluate(() => window.selectChat("other-chat"));
 await page.locator('[data-owner="other-stream"]').waitFor();
 await delta({ phase:"waiting_for_model", providerRequestIndex:9, providerRequestStarted:true, turnId:"older-turn" });
 await at(113);
 assert.equal(await page.locator("[data-vrcforge-streaming-phase]").getAttribute("data-vrcforge-streaming-phase"), "preparing");
 await page.evaluate(() => window.selectChat(window.chats[0].id));
 await phaseLabel(compacting);
 await phaseElapsed.getByText("1分53秒", { exact:true }).waitFor();
 assert.equal(await page.getByText("暂未收到模型的新响应", { exact:true }).count(), 0);
 await delta({ phase:"preparing", timelineEvent:compactionEvent(1,"completed",113) });
 await page.locator('[data-vrcforge-streaming-phase="preparing"]').waitFor();
 await delta({ phase:"compacting_context", providerRequestIndex:1, activity:true });
 assert.equal(await page.locator('[data-vrcforge-streaming-phase="compacting_context"]').count(), 0);
 await delta({ phase:"waiting_for_model", providerRequestIndex:2, providerRequestStarted:true });
 await thinkingAt(0);
 await at(129);
 await thinkingAt(16);
 assert.equal(await page.locator("[data-turn-elapsed]").getAttribute("data-turn-elapsed"), "129");
 await delta({ phase:"compacting_context", timelineEvent:compactionEvent(0,"started",0) });
 await delta({ phase:"preparing", timelineEvent:compactionEvent(1,"completed",113) });
 await thinkingAt(16);
 const stream = await page.evaluate(() => window.stream());
 assert.equal(stream.createdAt, "2026-10-24T00:00:00Z");
 assert.equal(stream.timeline.filter(event => event.kind === "context_compaction" && event.payload.status === "completed").length, 1);
 assert.equal(stream.timeline.some(event => event.payload.phase === "compacting_context"), false);
 await delta({ phase:"waiting_for_model", providerRequestIndex:3, providerRequestStarted:true });
 await thinkingAt(0);
 await at(188);
 await delta({ phase:"waiting_for_model", providerRequestIndex:2, activity:true });
 assert.equal(await page.getByText("暂未收到模型的新响应", { exact:true }).count(), 0);
 await at(189);
 await phaseLabel("暂未收到模型的新响应");
 await phaseElapsed.getByText("1分0秒", { exact: true }).waitFor();
 await page.close();
 console.log("PASS actual component and runtime ownership, virtual 113s compaction + 16s model; same-phase start resets request clock and 60s idle threshold");
 await replayReopenedTool(browser, `http://127.0.0.1:${server.address().port}`);
 await replayReopenedCompaction(browser, `http://127.0.0.1:${server.address().port}`);
 console.log(`PASS browser actual hooks + DOM (${original.items.length} original items), long question replay: 3 → 1 live owners and 2 → 0 after completion`);
} finally {await browser?.close();await new Promise(resolve=>server.close(resolve));}
