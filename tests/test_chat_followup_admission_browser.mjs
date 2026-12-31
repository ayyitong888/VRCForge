import assert from 'node:assert/strict';
import {build} from 'esbuild';
import {createServer} from 'node:http';
import {createRequire} from 'node:module';
import {readFileSync} from 'node:fs';
const user=(id)=>({id:'user-'+id,type:'user',clientTurnId:id,text:id});
const owner={id:'opaque-owner',sessionId:'runtime-owner',title:'Existing owner',projectPath:'',items:[user('parent')]};
const other={id:'active-other',sessionId:'runtime-other',title:'Other visible chat',projectPath:'',items:[]};
const entry={queueId:'queued-answer',sequence:1,sessionId:'runtime-owner',runtimeSessionId:'runtime-owner',targetClientTurnId:'parent',clientTurnId:'opaque-input',message:'Original full task prompt',status:'claimed'};
const pending={...entry,sessionId:'opaque-owner',clientTurnId:'input',status:'pending'};
const restoredUser={...user('input'),queuedFrom:true,composerQueued:true,queueStatus:'delivery_unverified',queueEnvelope:{queueId:pending.queueId,sessionId:owner.sessionId,laneId:owner.id}};
const restoredAfterReload={...restoredUser,queueEnvelope:{...restoredUser.queueEnvelope,queueId:undefined,sequence:undefined}};
const nextUser={...user('next'),queuedFrom:true,composerQueued:true,queueStatus:'paused',queueEnvelope:{...restoredUser.queueEnvelope,queueId:'next-queue'}};
const withNext={...owner,items:[...owner.items,restoredUser,nextUser]};
const legacyReplay=process.env.VRCFORGE_OLD_LOOP_QUESTION_REPLAY;
const oldLoop=legacyReplay ? JSON.parse(readFileSync(legacyReplay,'utf8')).questions[0] : {
  sourceTool:'runtime_tool_loop',status:'pending',blocking:true,needsUserAction:true,
};
const retired={...oldLoop,sessionId:owner.sessionId,status:'cancelled',blocking:false,needsUserAction:false,retiredLoopPause:true};
const scenarios=[
 ...['timeout','denied','busy'].map(name=>({name,chats:[{...owner,items:[...owner.items,restoredUser]},other],entries:[]})),
 {name:'rejection',chats:[owner,other],entries:[pending]},
 {name:'paused-reclassification',chats:[{...owner,items:[...owner.items,restoredAfterReload]},other],entries:[{...pending,status:'claimed'}]},
 {name:'unknown',chats:[owner,other],entries:[pending]},
 {name:'model-failed',chats:[owner,other],entries:[{...pending,status:'paused'}]},
 ...['failure-before-reply','failure-after-reply','explicit-cancel'].map(name=>({name,chats:[owner,other],entries:[pending]})),
 {name:'recovered',chats:[{...owner,items:[...owner.items,restoredUser]},other],entries:[]},
 {name:'local-recovered',chats:[{...owner,items:[...owner.items,
   {...restoredAfterReload,createdAt:'2026-01-01T00:00:01.000Z'},
   {...restoredAfterReload,...user('later'),createdAt:'2026-01-01T00:00:02.000Z'}]},other],entries:[]},
 {name:'questions-race',chats:[withNext,other],entries:[]},
 {name:'queue-race',chats:[withNext,other],entries:[]},
 {name:'waiting-child',chats:[owner,other],entries:[pending],questions:[
   {sessionId:owner.sessionId,status:'pending',blocking:false,needsUserAction:true},
 ]},
 {name:'unseen-child-http',chats:[owner,other],entries:[]},
 {name:'unseen-child-ipc',chats:[owner,other],entries:[]},
 {name:'child-already-delivered',chats:[owner,other],entries:[]},
 {name:'different-conflict',chats:[owner,other],entries:[]},
 {name:'retired-loop',chats:[owner,other],entries:[pending],questions:[retired]},
 {name:'active-question',chats:[owner,other],entries:[pending],questions:[{...oldLoop,sessionId:owner.sessionId,sourceTool:'vrcforge_ask_user'}]},
];
const api=`
export const listAgentRunFollowups=async()=>({ok:true,items:window.fixture.entries});
const holdBoundary=async(name)=>{
  if(window.fixture.name===name)await new Promise(resolve=>{window.releaseBoundary=resolve;});
};
export const fetchAgentQuestions=async()=>{
  await holdBoundary('questions-race');
  return {ok:true,questions:window.fixture.questions||[]};
};
export const cancelAgentRunFollowup=async()=>({ok:true,status:'cancelled'});

export const requestAgentRunCancel=async()=>({ok:true});
export const requestChatTitle=async()=>({title:'Existing owner'});
export const recordAgentRunQueued=async(_endpoint,payload)=>{
  (window.queueWrites??=[]).push(payload);
  if(window.fixture.name==='timeout')throw new window.ApiError('Timeout',0,undefined,'runtime_transport_timeout');
  if(window.fixture.name==='denied')return {ok:false,accepted:false,reason:'invalid_attachment'};
  if(window.fixture.name==='busy')return {ok:true,accepted:false,status:'backpressure',reason:'durable_store_unavailable'};
  if(window.fixture.name==='paused-reclassification')return {ok:true,accepted:true,mode:'followup',queueId:'queued-answer',sequence:1,status:'paused'};
  await holdBoundary('queue-race');
  return {ok:true,accepted:true,mode:'followup',queueId:'queued-answer'};
};
export const sendAgentMessage=async(_e,_m,sessionId,_h,_a,options)=>{
  window.sends.push({sessionId,clientTurnId:options.clientTurnId,model:options.model,provider:options.provider});
  if((window.fixture.name.startsWith('unseen-child')||window.fixture.name==='child-already-delivered')&&window.sends.length===1){
    window.childNowVisible=window.fixture.name!=='child-already-delivered';
    const code='sub_agent_parent_delivery_pending';
    throw window.fixture.name==='unseen-child-ipc'?code:new window.ApiError(code,409,code);
  }
  if(window.fixture.name==='unknown')throw new Error('Transport response lost');
  if(window.fixture.name==='failure-before-reply'&&window.sends.length===2){
    const oldRun={sessionId,clientTurnId:options.clientTurnId,turnId:'failed-run',startedAt:new Date().toISOString()};
    window.controller.applyFollowupReceipt(oldRun);
    window.controller.applyRuntimeDelta({...oldRun,phase:'preparing'});
  }
  if(['failure-before-reply','failure-after-reply','explicit-cancel'].includes(window.fixture.name)&&window.sends.length===1){
    const cancelled=window.fixture.name==='explicit-cancel';
    window.fixture.entries=window.fixture.name==='failure-before-reply'?[{...window.fixture.entries[0],status:'paused'}]:[];
    return {ok:false,sessionId,clientTurnId:options.clientTurnId,turnId:'failed-run',startedAt:new Date().toISOString(),
      status:cancelled?'cancelled':'failed',plan:cancelled?{nextStep:'cancelled'}:{nextStep:'planner_failed',plannerFailure:{code:'timeout'}}};
  }
  if(window.sends.length===1&&!['waiting-child','retired-loop'].includes(window.fixture.name))throw new window.ApiError('HTTP 409',409,{code:'followup_admission_rejected',message:'not admitted'});
  return {ok:true,sessionId,clientTurnId:options.clientTurnId,turnId:'successful-retry',startedAt:new Date().toISOString(),observe:{},plan:{reply:'done',summary:'done',nextStep:'done',planner:'fixture',shellNeeded:false},timeline:[]};
};`;
const bundle=await build({stdin:{resolveDir:process.cwd(),loader:'tsx',contents:`
import {ApiError} from './src/lib/api/http';window.ApiError=ApiError;
import React,{useRef,useState,useCallback}from'react';import{createRoot}from'react-dom/client';import{useChatRunController}from'./src/features/chat/turns/use-chat-run-controller';
const cases=${JSON.stringify(scenarios)};window.fixture=structuredClone(cases.find(c=>c.name===new URL(location.href).searchParams.get('case')));window.ensureCalls=0;window.sends=[];window.errors=[];
function Harness(){const[chats,setChats]=useState(window.fixture.chats);const latest=useRef(chats);latest.current=chats;const updateChat=useCallback((id,fn)=>{latest.current=latest.current.map(c=>c.id===id?fn(c):c);setChats(latest.current);window.chats=latest.current;},[]);const c=useChatRunController({endpoint:'http://isolated-fixture',runtimeConnected:true,sessionId:'runtime-other',activeRuntimeProjectPath:'',getChatById:id=>latest.current.find(c=>c.id===id),ensureActiveChat:()=>{window.ensureCalls++;return'active-other';},updateChat,appendToChat:(id,item)=>updateChat(id,c=>({...c,items:[...c.items,item]})),touchChat:c=>c,startRuntime:async()=>'',refresh:async()=>{},refreshRuntimeRuns:async()=>{},refreshBackgroundGoals:()=>{},handleRuntimeSessionFailure:()=>{},setError:e=>window.errors.push(e),persistChatsNow:async()=>{},chats,chatStorageReady:true,hasPendingChildDelivery:id=>id==='runtime-owner'&&(window.childNowVisible||window.fixture.name==='waiting-child'&&!window.childDelivered)});window.controller=c;window.chats=chats;return <div id='mounted'/>;}createRoot(document.getElementById('root')).render(<Harness/>);
`},bundle:true,write:false,format:'iife',platform:'browser',jsx:'automatic',plugins:[{name:'restore-api-stub',setup(b){b.onResolve({filter:/^react-i18next$/},()=>({path:'i18n',namespace:'fixture'}));b.onResolve({filter:/^(?:\.\.\/){1,3}lib\/api$/},a=>a.importer.endsWith('use-chat-run-controller.ts')?{path:'api',namespace:'fixture'}:undefined);b.onResolve({filter:/^(?:\.\.\/){1,3}lib\/api\/agent-runtime$/},a=>a.importer.endsWith('use-chat-run-controller.ts')?{path:'constants',namespace:'fixture'}:undefined);b.onLoad({filter:/.*/,namespace:'fixture'},a=>({loader:'js',contents:a.path==='i18n'?"export const useTranslation=()=>({t:k=>k});":a.path==='constants'?'export const DEFAULT_BACKGROUND_MAX_AGENTIC_TURNS=12;':api}));}}]});
const server=createServer((_q,r)=>{r.setHeader('Content-Type','text/html');r.end(`<div id='root'></div><script>${bundle.outputFiles[0].text.replaceAll('</script','<\\/script')}</script>`);});const{chromium}=createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH||'playwright');let browser;
try {
 await new Promise(r=>server.listen(0,'127.0.0.1',r));
 browser=await chromium.launch({headless:true,channel:'msedge'});
 const page=await browser.newPage();const errors=[];page.on('pageerror',e=>errors.push(e.message));
 for(const name of ['unseen-child-http','unseen-child-ipc','different-conflict']) {
   await page.goto(`http://127.0.0.1:${server.address().port}/?case=${name}`);
   await page.waitForFunction(()=>window.controller);
   const result=await page.evaluate(()=>window.controller.submitTurn({id:'fresh-input',chatId:'opaque-owner',text:'Next input',attachments:[],provider:'fixture',model:'fixture'}));
   const view=await page.evaluate(()=>({writes:window.queueWrites||[],rows:window.chats[0].items.filter(i=>i.clientTurnId==='fresh-input')}));
   if(name==='different-conflict'){
     assert.equal(result,'failed');
     assert.equal(view.writes.length,0);
     continue;
   }
   assert.equal(result,'queued');
   assert.deepEqual(view.writes.map(x=>[x.sessionId,x.clientTurnId,x.laneId,x.message]),[['runtime-owner','fresh-input','opaque-owner','Next input']]);
   assert.equal(view.rows.length,1);
   assert.equal(view.rows[0].composerQueued,true);
   assert.equal(view.rows[0].queueEnvelope.sessionId,'runtime-owner');
   await page.evaluate(()=>{window.childNowVisible=false;return window.controller.resumeQueuedTurns();});
   await page.waitForFunction(()=>window.controller.queued.length===0&&window.chats[0].items.some(i=>i.type==='agent'));
   assert.deepEqual(await page.evaluate(()=>window.sends.map(x=>x.clientTurnId)),['fresh-input','fresh-input']);
   assert.deepEqual(await page.evaluate(()=>window.sends.map(x=>[x.provider ?? null,x.model ?? null])),
     [['fixture','fixture'],[null,null]],'fresh selection applies directly; drained default resolves on the host');
 }
 await page.goto(`http://127.0.0.1:${server.address().port}/?case=child-already-delivered`);
 await page.waitForFunction(()=>window.controller);
 assert.equal(await page.evaluate(()=>window.controller.submitTurn({id:'fresh-input',chatId:'opaque-owner',text:'Next input',attachments:[],provider:'fixture',model:'fixture'})),'queued');
 await page.waitForFunction(()=>window.chats[0].items.some(i=>i.type==='agent'),undefined,{timeout:5000});
 assert.equal(await page.evaluate(()=>window.queueWrites.length),1);
 assert.deepEqual(await page.evaluate(()=>window.sends.map(s=>[s.sessionId,s.clientTurnId])),[['runtime-owner','fresh-input'],['runtime-owner','fresh-input']]);
 assert.equal(await page.evaluate(()=>window.chats[1].items.length),0);
 await page.goto(`http://127.0.0.1:${server.address().port}/?case=rejection`);
 await page.waitForFunction(()=>window.controller?.queued[0]?.queueStatus==='paused');
 assert.equal(await page.evaluate(()=>window.sends.length),1);
 assert.equal(await page.evaluate(()=>window.chats.find(c=>c.id==='opaque-owner').items.find(i=>i.clientTurnId==='input').queueEnvelope.queueId),'queued-answer');
 await page.evaluate(()=>window.controller.resumeQueuedTurns());
 await page.waitForTimeout(150);
 assert.equal(await page.evaluate(()=>window.sends.length),1,'automatic drain must not retry admission errors');
 await page.evaluate(()=>window.controller.resumeQueuedTurns(true));
 await page.waitForFunction(()=>window.sends.length===2&&window.chats.some(c=>c.items.some(i=>i.type==='agent')));
 assert.equal(await page.evaluate(()=>window.controller.queued.length),0);
 assert.equal(await page.evaluate(()=>window.sends[1].clientTurnId),'input');
 await page.goto(`http://127.0.0.1:${server.address().port}/?case=paused-reclassification`);
 await page.waitForFunction(()=>window.controller?.queued[0]?.queueStatus==='delivery_unverified');
 await page.evaluate(()=>window.controller.resumeQueuedTurns(true));
 await page.waitForFunction(()=>window.controller?.queued[0]?.queueStatus==='paused');
 assert.equal(await page.evaluate(()=>window.sends.length),0,'a reclassified claim must not be replayed');
 assert.equal(await page.evaluate(()=>window.controller.queued[0].text),'Original full task prompt','the queue record remains authoritative over stale chat text');
 await page.goto(`http://127.0.0.1:${server.address().port}/?case=waiting-child`);
 await page.waitForFunction(()=>window.controller?.queued.length===1);
 await page.evaluate(()=>window.controller.resumeQueuedTurns());
 assert.equal(await page.evaluate(()=>window.sends.length),0,'the owning child report must precede queued input');
 await page.evaluate(()=>{window.childDelivered=true;return window.controller.resumeQueuedTurns();});
 await page.waitForFunction(()=>window.sends.length===1&&window.chats.some(c=>c.items.some(i=>i.type==='agent')));
 assert.equal(await page.evaluate(()=>window.controller.queued.length),0);

 for(const name of ['retired-loop','active-question']) {
   await page.goto(`http://127.0.0.1:${server.address().port}/?case=${name}`);
   await page.waitForFunction(()=>window.controller);
   if(name==='retired-loop'){
     await page.waitForFunction(()=>window.sends.length===1&&window.chats.some(c=>c.items.some(i=>i.type==='agent')));
     assert.equal(await page.evaluate(()=>window.controller.queued.length),0);
   }else{
     await page.waitForFunction(()=>window.controller.queued.length===1);
     await page.evaluate(()=>window.controller.resumeQueuedTurns());
     assert.equal(await page.evaluate(()=>window.sends.length),0);
   }
 }

 await page.goto(`http://127.0.0.1:${server.address().port}/?case=model-failed`);
 await page.waitForFunction(()=>window.controller?.queued[0]?.queueStatus==='paused');
 await page.evaluate(()=>window.controller.applyFollowupReceipt({
   sessionId:'runtime-owner',clientTurnId:'input',turnId:'failed-run',startedAt:new Date().toISOString(),
 }));
 assert.deepEqual(await page.evaluate(()=>window.controller.queued.map(t=>[t.id,t.queueId,t.queueStatus])),
   [['input','queued-answer','paused']], 'a previous start receipt cannot consume the failed attempt waiting for retry');
 assert.equal(await page.evaluate(()=>window.sends.length),0);
 for(const name of ['failure-before-reply','failure-after-reply','explicit-cancel']){
   await page.goto(`http://127.0.0.1:${server.address().port}/?case=${name}`);
   await page.waitForFunction(()=>window.sends.length===1&&!window.controller.isRunning('opaque-owner'));
   const state=await page.evaluate(()=>({
     queue:window.controller.queued.map(t=>[t.id,t.queueId,t.queueStatus]),
     paused:window.chats[0].items.filter(i=>i.type==='user'&&i.queueStatus==='paused').map(i=>i.queueEnvelope?.queueId),
     sends:window.sends.length,
   }));
   if(name==='failure-before-reply'){
     assert.deepEqual(state,{queue:[['input','queued-answer','paused']],paused:['queued-answer'],sends:1});
     await page.evaluate(()=>window.controller.resumeQueuedTurns(true));
     await page.waitForFunction(()=>window.sends.length===2&&!window.controller.isRunning('opaque-owner'));
     assert.deepEqual(await page.evaluate(()=>window.sends.map(s=>s.clientTurnId)),['input','input']);
     assert.equal(await page.evaluate(()=>window.controller.queued.length),0);
     assert.equal(await page.evaluate(()=>window.chats[0].items.some(i=>i.type==='agent'&&i.response.turnId==='successful-retry')),true,
       'a previous run snapshot must not replace the current retry receipt');
   }else assert.deepEqual(state,{queue:[],paused:[],sends:1});
 }
 for(const name of ['unknown','recovered']) {
   await page.goto(`http://127.0.0.1:${server.address().port}/?case=${name}`);
   await page.waitForFunction(()=>window.controller?.queued[0]?.queueStatus==='delivery_unverified'&&!window.controller.isRunning());
   const presentation=()=>page.evaluate(()=>({
     queued:window.controller.queued.length,
     sent:window.chats.find(c=>c.id==='opaque-owner').items.filter(i=>i.clientTurnId==='input'&&!i.composerQueued).length,
     sends:window.sends.length,
   }));
   const sends=name==='unknown'?1:0;
   assert.deepEqual(await presentation(),{queued:1,sent:0,sends});
   await page.evaluate(()=>window.controller.resumeQueuedTurns());
   const receipt={sessionId:'runtime-owner',clientTurnId:'input',turnId:'exact-run',startedAt:new Date().toISOString()};
   await page.evaluate(value=>window.controller.applyFollowupReceipt({...value,sessionId:'runtime-other'}),receipt);
   assert.deepEqual(await presentation(),{queued:1,sent:0,sends});
   await page.evaluate(value=>window.controller.applyFollowupReceipt(value),receipt);
   await page.waitForFunction(()=>window.controller.queued.length===0);
   assert.deepEqual(await presentation(),{queued:0,sent:1,sends});
 }
 await page.goto(`http://127.0.0.1:${server.address().port}/?case=local-recovered`);
 await page.waitForFunction(()=>window.controller?.queued[0]?.queueStatus==='delivery_unverified');
 assert.deepEqual(await page.evaluate(()=>({id:window.controller.queued[0].id,queueId:window.controller.queued[0].queueId,text:window.controller.queued[0].text})),
   {id:'input',queueId:undefined,text:'input'},'a local journal row keeps its retry identity after reload');
 await page.evaluate(()=>window.controller.resumeQueuedTurns(true));
 await page.waitForFunction(()=>window.controller.queued[0]?.queueStatus==='paused');
 assert.deepEqual(await page.evaluate(()=>window.chats[0].items.filter(i=>i.composerQueued).map(i=>[i.clientTurnId,i.createdAt])),
   [['input','2026-01-01T00:00:01.000Z'],['later','2026-01-01T00:00:02.000Z']],
   'rejected admission must not move the head behind a later correction on reload');
 for(const [name,status,failure] of [['timeout','delivery_unverified','timed_out'],['denied','paused','failed'],['busy','waiting_for_resources',null]]) {
   await page.goto(`http://127.0.0.1:${server.address().port}/?case=${name}`);
   await page.waitForFunction(()=>window.controller?.queued[0]?.queueStatus==='delivery_unverified');
   await page.evaluate(()=>window.controller.resumeQueuedTurns(true));
   await page.waitForFunction(()=>window.queueWrites?.length===1);
   const [head]=await page.evaluate(()=>window.controller.queued);
   assert.equal(head.id,'input');
   assert.equal(head.queueStatus,status,name);
   assert.deepEqual(head.queueActionError,failure?{action:'enqueue',failure}:undefined);
   assert.equal(await page.evaluate(()=>window.sends.length),0);
 }
 for(const name of ['questions-race','queue-race']) {
   await page.goto(`http://127.0.0.1:${server.address().port}/?case=${name}`);
   await page.waitForFunction(()=>window.controller?.queued.length===2);
   await page.evaluate(()=>{window.retry=window.controller.resumeQueuedTurns(true);});
   await page.waitForFunction(()=>typeof window.releaseBoundary==='function');
   await page.evaluate(()=>window.controller.applyFollowupReceipt({
     sessionId:'runtime-owner',clientTurnId:'input',turnId:'exact-run',startedAt:new Date().toISOString(),
   }));
   await page.waitForFunction(()=>window.controller.queued[0]?.id==='next');
   await page.evaluate(()=>{window.releaseBoundary();return window.retry;});
   assert.deepEqual(await page.evaluate(()=>window.controller.queued.map(turn=>turn.id)),['next'],name+' must preserve the following item');
   assert.equal(await page.evaluate(()=>window.sends.length),0,name+' must not replay the just-confirmed input');
 }
 assert.deepEqual(errors,[]);
 console.log('PASS rejected, unconfirmed and recovered follow-up delivery');
} finally {await browser?.close();await new Promise(r=>server.close(r));}
