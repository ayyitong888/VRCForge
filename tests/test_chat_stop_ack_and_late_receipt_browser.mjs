import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { createRequire } from 'node:module';
import { build } from 'esbuild';
import { readFile } from 'node:fs/promises';

const unreachable = JSON.parse(await readFile('src/locales/en-US.json','utf8')).errors.runtime.runtime_unreachable;
const recoveryResponse = process.env.VRCFORGE_LATE_RECEIPT_REPLAY_PATH
 ? JSON.parse(await readFile(process.env.VRCFORGE_LATE_RECEIPT_REPLAY_PATH,'utf8')) : undefined;
const recoveryChat = process.env.VRCFORGE_RECOVERY_CHAT_PATH
 ? JSON.parse(await readFile(process.env.VRCFORGE_RECOVERY_CHAT_PATH,'utf8')) : undefined;

const api = `
export const fetchProviderModels = async () => ({models:[]});
export const fetchReasoningVariants = async () => ({});
export const testProviderCapability = async () => { throw new Error('Unexpected provider probe'); };
export const updateApiConfig = async () => ({});
export const updateVisionConfig = async () => ({});
export const cancelAgentRunFollowup = async () => ({ok:true,status:'cancelled'});
export const listAgentRunFollowups = async () => ({ok:true,items:[]});
export const fetchAgentQuestions = async () => ({ok:true,questions:[]});

export const requestChatTitle = async () => ({title:'Fixture'});
export const recordAgentRunQueued = async (_endpoint,payload) => {window.queueRequests.push(payload);return {ok:true,accepted:true,mode:'followup',queueId:'q',sequence:1};};
export const requestAgentRunCancel = (endpoint,payload) => new Promise((resolve,reject) => {window.cancelRequests.push({...payload,endpoint});window.cancelResolve=resolve;window.cancelReject=reject;});
export const sendAgentMessage = (endpoint,_message,session,_history,_agent,options) => new Promise((resolve,reject) => {
 window.sendCount++;window.sendEndpoint=endpoint;window.sentSession=session;window.sendSignal=options.signal;window.sendResolve=resolve;window.sendReject=reject;
 window.dispatches.push({session,signal:options.signal,resolve,reject,projectPath:options.projectPath,projectType:options.projectType});
 options.signal.addEventListener('abort',()=>reject(new Error('Request cancelled.')),{once:true});
});
export const fetchAgentRunTimeline = async (_endpoint,sessionId,clientTurnId,afterSequence) => {
 window.reads.push({sessionId,clientTurnId,afterSequence});
 if(window.replayEvents){const events=window.replayEvents.filter(e=>e.sequence>=afterSequence).slice(0,200);const next=events.length?events.at(-1).sequence+1:afterSequence;return {ok:true,run:{...window.identity,status:window.ledgerStatus},events,nextSequence:next,hasMore:window.replayEvents.some(e=>e.sequence>=next)};}
 return {ok:true,run:{...window.identity,status:window.ledgerStatus},events:afterSequence===0?[{id:'accepted-progress',kind:'assistant',sequence:0,timestamp:'2026-10-23T23:41:00Z',payload:{phase:'commentary',summary:'Accepted public progress'}}]:[],nextSequence:Math.max(1,afterSequence),hasMore:false};
};
export const fetchAgentTurnResponse = async () => {window.receiptReads++;return window.receipt;};
`;
const bundle=await build({stdin:{resolveDir:process.cwd(),loader:'tsx',contents:`
import React,{useRef,useState,useCallback} from 'react';
import {createRoot} from 'react-dom/client';
import {useChatRunController} from './src/features/chat/turns/use-chat-run-controller';
import {useProviderSettings} from './src/features/providers/use-provider-settings';
import {resolveRuntimeAuthorizationStatus} from './src/lib/runtime-authorization-status';
import {AgentTurnDeliveryUnconfirmedError,ApiError} from './src/lib/api/http';
import {createInteractiveStop} from './src/features/chat/turns/interactive-stop';
import {materializeLiveTurns} from './src/lib/live-chat-turn';
import {ConversationCard} from './src/components/chat/conversation-card';
import {ChatInputDock,deliveryControls} from './src/components/chat/chat-input-dock';
import {runtimeActivityCancelTarget,useRuntimeTurnActivity} from './src/hooks/use-runtime-turn-activity';
import {useRuntimeTurnContinuationDelivery} from './src/hooks/use-runtime-turn-continuation';
const initial={id:'owner',sessionId:'session',projectPath:'',title:'Existing',items:[]};
const other={id:'other',sessionId:'other-session',projectPath:'',title:'Other',items:[{type:'streaming',id:'runtime-activity:peer',clientTurnId:'peer',text:''}]};
window.identity={sessionId:'session',clientTurnId:'cid',turnId:'backend-turn'};
window.cancelRequests=[];window.queueRequests=[];window.observedStops=[];window.desktopStops=[];window.errors=[];window.sendCount=0;window.reads=[];window.receiptReads=0;window.ledgerStatus='running';
window.dispatches=[];
window.receipt={ok:true,sessionId:'session',clientTurnId:'cid',status:'running'};
function Harness(){
 const[chats,setChats]=useState([initial,other]);const latest=useRef(chats);latest.current=chats;
 const[runs,setRuns]=useState([]);
 const[activeChatId,setActiveChatId]=useState('owner');
 const endpoint='http://isolated-fixture';
 const [apiConfig,setApiConfig]=useState({configured:true,provider:'chatgpt',model:'fixture',apiKeyPresent:true,credentialFingerprint:'first'});
 const settings=useProviderSettings({endpoint,runtimeConnected:true,apiConfig,startRuntime:async()=>endpoint,refresh:async()=>{},setError:()=>{}});
 const auth=resolveRuntimeAuthorizationStatus({runtimeConnected:true,apiConfig,providerRuntimeConnectedAt:settings.providerRuntimeConnectedAt});
 window.rotateCredential=()=>setApiConfig(config=>({...config,credentialFingerprint:'changed'}));
 const updateChat=useCallback((id,fn)=>{let changed=false;latest.current=latest.current.map(c=>{if(c.id!==id)return c;const n=fn(materializeLiveTurns(c));changed||=n!==c;return n;});if(changed)setChats(latest.current);window.chats=latest.current;return changed;},[]);
 window.readLiveChat=id=>materializeLiveTurns(window.chats.find(chat=>chat.id===id));
 const appendToChat=useCallback((id,item)=>updateChat(id,c=>({...c,items:[...c.items,item]})),[updateChat]);
 const prepareTurnContext=()=>window.holdPreparation?new Promise(resolve=>{window.finishPreparation=resolve;}):Promise.resolve(null);
 const controller=useChatRunController({endpoint,runtimeConnected:!new URLSearchParams(location.search).has('cold'),sessionId:'session',activeRuntimeProjectPath:'',getChatById:id=>latest.current.find(c=>c.id===id),ensureActiveChat:()=> 'owner',updateChat,appendToChat,touchChat:c=>c,startRuntime:async()=> 'http://started-runtime',refresh:()=>window.holdTerminalRefresh?new Promise(()=>{}):Promise.resolve(),refreshRuntimeRuns:async()=>{},refreshBackgroundGoals:()=>{},handleRuntimeSessionFailure:()=>{},setError:e=>window.errors.push(e),prepareTurnContext,persistChatsNow:()=>window.holdStopPersistence?new Promise(resolve=>{window.releaseStopPersistence=resolve;}):Promise.resolve(),chats,bindRuntimeProviderConnection:settings.bindRuntimeProviderConnection});
 const deliver=useRuntimeTurnContinuationDelivery({chats,appendToChat,updateChat});
 const delta=useRuntimeTurnActivity({endpoint:'http://isolated-fixture',runtimeConnected:true,chats,runs,updateChat,deliver});
 window.controller=controller;window.chats=chats;window.delta=delta;
 window.failPreflight=()=>window.sendReject(new ApiError('VRCForge runtime is still starting.',0,undefined,'runtime_unreachable','hardError'));
 window.failStatusRead=()=>window.sendReject(new AgentTurnDeliveryUnconfirmedError('temporary read failure'));
 window.failDeliveryUnconfirmed=()=>window.sendReject(new AgentTurnDeliveryUnconfirmedError('Response transport cancellation uncertain'));
 window.start=()=>{window.turnPromise=controller.submitTurn({id:'cid',text:'fixture only',attachments:[],provider:'chatgpt',providerLabel:'ChatGPT',model:'fixture',sessionId:'session',planMode:false});};
 window.startBranch=(id)=>{window.turnPromise=controller.runTurnNow('owner',{id,text:'fixture only',attachments:[],provider:'chatgpt',providerLabel:'ChatGPT',model:'fixture',planMode:false},{baseItems:[],sessionId:''});};
 window.startEditedRetry=()=>{
   const items=[
     {id:'before-edit',type:'user',clientTurnId:'before-edit',text:'Keep this prefix'},
     {id:'edited-original',type:'user',clientTurnId:'edited-original',text:'Original edited text',attachments:[{id:'original-file',name:'original.txt',type:'text/plain',payloadHash:'b'.repeat(64)}]},
     {id:'after-edit',type:'agent',response:{ok:true,sessionId:'session',clientTurnId:'after-edit',turnId:'after-edit-turn',plan:{reply:'Keep this later reply',summary:'',nextStep:'done',planner:'fixture',shellNeeded:false},timeline:[]}},
     {id:'later-file',type:'user',clientTurnId:'later-file',text:'Later message',attachments:[{id:'later-image',name:'later.png',type:'image/png',payloadHash:'c'.repeat(64)}]},
   ];
   const attachmentPayloads={["b".repeat(64)]:{text:'original attachment body'},["c".repeat(64)]:{dataUrl:'data:image/png;base64,AAAA'}};
   const snapshot={...initial,sessionId:'session',items,attachmentPayloads};
   latest.current=[snapshot,latest.current[1]];setChats(latest.current);window.chats=latest.current;
   window.turnPromise=controller.runTurnNow('owner',{id:'edited-retry',text:'Changed text',attachments:[{id:'changed-file',name:'changed.txt',type:'text/plain'}],provider:'chatgpt',providerLabel:'ChatGPT',model:'fixture',planMode:false},{baseItems:items.slice(0,1),sessionId:'session',restoreOnFailure:{items,sessionId:'session',title:'Existing'}});
 };
 window.steerOther=(id='steer')=>controller.submitTurn({id,chatId:'other',text:'steer other chat',attachments:[],provider:'chatgpt',providerLabel:'ChatGPT',model:'fixture',planMode:false});
 window.makeOtherIdle=()=>setChats([{...initial,projectPath:'D:/fixture/a',projectType:'unity'},{...other,items:[],projectType:'general'}]);
 window.replace=(items,nextRuns)=>{latest.current=[{...initial,items}];setChats(latest.current);setRuns(nextRuns);};
 window.replaceChat=(chat,nextRuns)=>{latest.current=[chat];setChats(latest.current);setRuns(nextRuns);};
 window.setRuns=setRuns;
 const {foreground,stopCurrentRun}=controller;
 const activeRuntimeCancelTarget=runtimeActivityCancelTarget(chats,chats.find(chat=>chat.id===activeChatId),runs);
 window.observedCancelTarget=activeRuntimeCancelTarget;
 const activeDesktopActions=[{actionId:'desktop-b',sessionId:'other-session',clientTurnId:'peer'}];
 const stopObservedRuntimeTurn=(target,reason)=>window.observedStops.push({...target,reason});
 const cancelDesktopAction=id=>window.desktopStops.push(id);
 const compacting=false;
 const cancelCompaction=()=>{};
 const stopInteractiveActivity=createInteractiveStop({cancelPrediction:()=>{},activeDesktopActions,foreground,stopCurrentRun,cancelDesktopAction,activeChatId,activeRuntimeCancelTarget,stopObservedRuntimeTurn,compacting,cancelCompaction});
 const outcome=chats[0]?.items.find(i=>i.type==='error'||i.response?.plan?.hardError||i.response?.continuationSource==='foreground_interrupted');
 const selected=foreground.find(({turn})=>turn.chatId===activeChatId);
 return <div id='mounted' data-provider-status={auth.status} data-credential={apiConfig.credentialFingerprint} data-chat-id={activeChatId}>
   <ChatInputDock view={{hasHistory:true,attachedApprovalIds:new Set(),isLiveApproval:()=>false}} scopedPendingApprovals={[]}
     input="" setInput={()=>{}} onSwitchMode={()=>{}} actions={[]} commands={[]}
     {...deliveryControls({sending:Boolean(selected),foreground:selected,activeChat:chats.find(c=>c.id===activeChatId),
       pendingParentWork:false,submitMessage:()=>{},stopInteractiveActivity})}/>
   <button id='select-other' onClick={()=>setActiveChatId('other')}>Open other chat</button>
   <button id='stop' onClick={()=>stopInteractiveActivity()}>Stop</button>
   <button id='stop-desktop' onClick={()=>stopInteractiveActivity('desktop-b')}>Stop desktop action</button>
   {outcome && <ConversationCard item={outcome} canRetry onOpenDoctor={()=>{}} onRetryItem={()=>{window.retryClicked=true;}}/>}
 </div>;
}
createRoot(document.getElementById('root')).render(<Harness/>);
`},bundle:true,write:false,format:'iife',jsx:'automatic',platform:'browser',plugins:[{name:'isolated-stop-receipt-api',setup(b){
 b.onResolve({filter:/^react-i18next$/},()=>({path:'translation',namespace:'fixture'}));
 b.onResolve({filter:/^(?:\.\.\/){1,3}lib\/api$/},a=>/use-(chat-run-controller|provider-settings)\.ts$/.test(a.importer)?{path:'api',namespace:'fixture'}:undefined);
 b.onResolve({filter:/^(?:\.\.\/){1,3}lib\/api\/agent-runtime$/},a=>a.importer.endsWith('use-chat-run-controller.ts')?{path:'constants',namespace:'fixture'}:a.importer.endsWith('use-runtime-turn-activity.ts')?{path:'api',namespace:'fixture'}:undefined);
 b.onLoad({filter:/.*/,namespace:'fixture'},a=>({loader:'js',contents:a.path==='translation'?"export const useTranslation=()=>({t:k=>k==='errors.runtime.runtime_unreachable'?"+JSON.stringify(unreachable)+":k}); export const initReactI18next={type:'3rdParty',init(){}};":a.path==='constants'?'export const DEFAULT_BACKGROUND_MAX_AGENTIC_TURNS=12;':api}));
}}]});
const server=createServer((_req,res)=>{res.setHeader('Content-Type','text/html');res.end(`<div id='root'></div><script>${bundle.outputFiles[0].text.replaceAll('</script','<\\/script')}</script>`);});
const{chromium}=createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH||'playwright');
let browser;
try{
 await new Promise(r=>server.listen(0,'127.0.0.1',r));browser=await chromium.launch({headless:true,channel:'msedge'});const page=await browser.newPage();const errors=[];page.on('pageerror',e=>errors.push(e.message));
 const reload=async()=>{await page.goto(`http://127.0.0.1:${server.address().port}`);await page.locator('#mounted').waitFor({state:'attached'});};
 await reload();
 if(!process.env.VRCFORGE_STOP_TEST_CASE?.startsWith('late')){
 const mounted=page.locator('#mounted');
 const progress={type:'agentRuntimeDelta',sessionId:'session',clientTurnId:'cid',turnId:'backend-turn',timelineEvent:{
   id:'first-model-progress',sequence:0,kind:'assistant',timestamp:'2026-11-08T14:26:21Z',
   payload:{messageId:'model-message-fixture',phase:'commentary',status:'progress',summary:'Accepted model progress'},
 }};
 await page.evaluate(()=>window.start());await page.waitForFunction(()=>window.sendCount===1);
 await page.evaluate(delta=>{
   window.controller.applyRuntimeDelta({...delta,clientTurnId:'another-turn'});
   window.controller.applyRuntimeDelta({...delta,sessionId:'other-session',textDelta:'foreign delta'});
   window.controller.applyRuntimeDelta({type:'agentRuntimeDelta',sessionId:'session',clientTurnId:'cid',phase:'waiting_for_model'});
 },progress);
 assert.equal(await mounted.getAttribute('data-provider-status'),'warning','dispatch and unrelated model events leave the connection unverified');
 assert.equal(await page.evaluate(()=>window.chats[0].items.find(item=>item.type==='streaming').text),'','another session cannot append text even with the same client turn ID');
 await page.evaluate(delta=>window.controller.applyRuntimeDelta(delta),progress);
 await page.waitForFunction(()=>document.querySelector('#mounted').dataset.providerStatus==='ok',null,{timeout:2000});
 assert.equal(await page.evaluate(()=>window.sendCount),1,'real Agent output makes the status green without a separate probe');
 await page.evaluate(()=>window.rotateCredential());
 await page.waitForFunction(()=>document.querySelector('#mounted').dataset.credential==='changed');
 assert.equal(await mounted.getAttribute('data-provider-status'),'warning','changing the saved credential invalidates the old green status');
 await reload();await page.evaluate(()=>window.start());await page.waitForFunction(()=>window.sendCount===1);
 await page.evaluate(()=>window.rotateCredential());
 await page.waitForFunction(()=>document.querySelector('#mounted').dataset.credential==='changed');
 await page.evaluate(delta=>window.controller.applyRuntimeDelta(delta),progress);
 assert.equal(await mounted.getAttribute('data-provider-status'),'warning','late output for the old credential cannot verify the new credential');
 console.log('PASS real owned model output verifies only its saved provider connection');
 await reload();await page.evaluate(()=>window.start());await page.waitForFunction(()=>window.sendCount===1);
 await page.evaluate(progress=>{
   window.controller.applyRuntimeDelta({...progress,textDelta:'owned delta'});
   window.controller.applyRuntimeDelta({...progress,turnId:'other-backend-turn',textDelta:'foreign turn'});
   window.sendResolve({ok:true,sessionId:'session',clientTurnId:'cid',turnId:'other-backend-turn',observe:{},plan:{reply:'foreign answer',summary:'',nextStep:'done',planner:'fixture',shellNeeded:false},timeline:[]});
 },progress);
 await page.waitForFunction(()=>window.chats[0].items.some(i=>i.type==='agent'));
 assert.equal(await page.evaluate(()=>window.chats[0].items.find(i=>i.type==='agent').response.status),'interrupted');
 assert.equal(await page.evaluate(()=>window.chats[0].items.find(i=>i.type==='agent').response.plan.reply),'owned delta','wrong backend turn ID cannot replace accepted output or add delta text');
 await reload();await page.evaluate(()=>window.start());await page.waitForFunction(()=>window.sendCount===1);
 await page.evaluate(()=>window.sendResolve({ok:true,sessionId:'other-session',clientTurnId:'other-cid',turnId:'foreign-turn',observe:{},plan:{reply:'foreign answer',summary:'',nextStep:'done',planner:'fixture',shellNeeded:false},timeline:[]}));
 await page.waitForFunction(()=>window.chats[0].items.some(i=>i.type==='agent'));
 assert.deepEqual(await page.evaluate(()=>({sessionId:window.chats[0].sessionId,status:window.chats[0].items.find(i=>i.type==='agent').response.status})),{sessionId:'session',status:'interrupted'},'a foreign direct response cannot rebind the chat');
 console.log('PASS direct receipts and progress share the dispatched identity');
 await page.goto(`http://127.0.0.1:${server.address().port}/?cold=1`);
 await page.locator('#mounted').waitFor({state:'attached'});
 await page.evaluate(()=>window.start());await page.waitForFunction(()=>window.sendCount===1);
 await page.evaluate(progress=>window.controller.applyRuntimeDelta(progress),progress);
 await page.locator('#stop').click();
 assert.deepEqual(await page.evaluate(()=>({sent:window.sendEndpoint,stopped:window.cancelRequests[0]})),{sent:'http://started-runtime',stopped:{endpoint:'http://started-runtime',sessionId:'session',clientTurnId:'cid',turnId:'backend-turn',reason:'user_stop'}},'Stop uses the endpoint and backend turn ID owned by dispatch');
 await reload();await page.evaluate(()=>window.start());await page.waitForFunction(()=>window.sendCount===1);
 await page.evaluate(()=>window.setRuns([{sessionId:'other-session',clientTurnId:'peer',turnId:'backend-peer',status:'running'}]));
 await page.locator('#select-other').click();
 assert.equal(await mounted.getAttribute('data-chat-id'),'other');
 await page.locator('#stop').click();
 assert.deepEqual(await page.evaluate(()=>window.observedStops),[{sessionId:'other-session',clientTurnId:'peer',turnId:'backend-peer',reason:'user_stop'}],'the Stop click belongs to the selected observed chat');
 await page.locator('#stop-desktop').click();
 assert.deepEqual(await page.evaluate(()=>window.desktopStops),['desktop-b'],'an explicitly selected desktop action cannot cancel another chat');
 await page.evaluate(()=>window.steerOther());
 const crossChatSteer = await page.evaluate(()=>window.queueRequests[0]);
 assert.equal(crossChatSteer.sessionId,'other-session');
 assert.equal(crossChatSteer.targetClientTurnId,'peer','cross-chat steer targets the visible chat turn rather than the local run in another chat');
 assert.equal(await page.evaluate(()=>window.cancelRequests.length),0);
 console.log('PASS Stop endpoint and chat-scoped Stop/steer routing');
 await reload();
 await page.evaluate(()=>window.makeOtherIdle());
 await page.waitForFunction(()=>window.chats[1].items.length===0);
 await page.evaluate(()=>window.start());
 await page.waitForFunction(()=>window.sendCount===1);
 await page.locator('#select-other').click();
 await page.evaluate(()=>{void window.steerOther();});
 await page.waitForFunction(()=>window.sendCount===2||window.queueRequests.length>0);
 assert.deepEqual(await page.evaluate(()=>window.dispatches.map(d=>d.session)),['session','other-session'],
   'an idle second chat starts immediately while first response remains unresolved');
 assert.deepEqual(await page.evaluate(()=>window.dispatches.map(d=>[d.projectPath??null,d.projectType])),
   [['D:/fixture/a','unity'],[null,'general']]);
 await page.evaluate(()=>{
   window.controller.applyRuntimeDelta({sessionId:'session',clientTurnId:'cid',turnId:'backend-turn',textDelta:'A first'});
   window.controller.applyRuntimeDelta({sessionId:'other-session',clientTurnId:'steer',turnId:'backend-other',textDelta:'B first'});
   void window.steerOther('same-chat-steer');
 });
 await page.waitForFunction(()=>window.queueRequests.length===1);
 await page.waitForFunction(()=>window.controller.queued.some(t=>t.id==='same-chat-steer'&&t.queueId));
 assert.deepEqual(await page.evaluate(()=>['owner','other'].map(id=>window.readLiveChat(id)?.items.find(i=>i.type==='streaming')?.text)),['A first','B first']);
 assert.equal(await page.evaluate(()=>window.queueRequests[0].targetClientTurnId),'steer');
 assert.equal(await page.evaluate(()=>window.sendCount),2);
 await page.locator('#stop').click();
 assert.deepEqual(await page.evaluate(()=>window.cancelRequests.map(({sessionId,clientTurnId,turnId})=>({sessionId,clientTurnId,turnId}))),
   [{sessionId:'other-session',clientTurnId:'steer',turnId:'backend-other'}]);
 assert.equal(await page.evaluate(()=>window.dispatches.some(d=>d.signal.aborted)),false,'Stop waits for the backend acknowledgement');
 await page.evaluate(()=>window.cancelResolve({ok:true,dispatchStopped:true}));
 await page.waitForFunction(()=>window.dispatches[1].signal.aborted && !window.controller.isRunning('other'));
 assert.equal(await page.evaluate(()=>window.dispatches[0].signal.aborted),false,'stopping B leaves A running');
 await page.evaluate(async()=>{await window.controller.cancelQueuedTurns('other');void window.steerOther('other-next');});
 await page.waitForFunction(()=>window.sendCount===3);
 assert.deepEqual(await page.evaluate(()=>window.dispatches.map(d=>d.session)),['session','other-session','other-session']);
 await page.evaluate(()=>window.controller.applyRuntimeDelta({sessionId:'session',clientTurnId:'cid',turnId:'backend-turn',textDelta:' A continued'}));
 assert.equal(await page.evaluate(()=>window.readLiveChat('owner')?.items.find(i=>i.type==='streaming')?.text),'A first A continued');
 await page.evaluate(()=>window.dispatches[2].reject(new Error('B fixture provider failure')));
 await page.waitForFunction(()=>!window.controller.isRunning('other'));
 assert.deepEqual(await page.evaluate(()=>window.chats.map(chat=>chat.items.filter(item=>item.type==='agent'
   && item.response.plan.businessStatus?.code==='request_failed').map(item=>item.response.plan.businessStatus.message))),
   [[],['chat.runError']]);
 assert.equal(await page.evaluate(()=>window.controller.isRunning('owner')),true);
 console.log('PASS isolated foreground dispatch, stream, same-chat steer, Stop and restart');
 await reload();await page.evaluate(()=>window.startEditedRetry());await page.waitForFunction(()=>window.sendCount===1);
 await page.evaluate(()=>window.sendReject(new Error('Edited retry was rejected before acceptance')));
 await page.waitForFunction(()=>!window.controller.isRunning('owner'));
 assert.deepEqual(await page.evaluate(()=>window.chats[0].items.map(item=>item.id)),['before-edit','edited-original','after-edit','later-file'],
   'a rejected edit restores every original message and the complete suffix');
 assert.deepEqual(await page.evaluate(()=>window.chats[0].items.filter(item=>item.type==='user').map(item=>item.attachments?.[0]?.name)),
   [undefined,'original.txt','later.png'],'a rejected edit preserves original and suffix attachments');
 assert.deepEqual(await page.evaluate(()=>Object.keys(window.chats[0].attachmentPayloads).sort()),['b'.repeat(64),'c'.repeat(64)].sort(),
   'rollback restores both attachment bodies without retaining the edited payload');
 await page.evaluate(()=>{window.turnPromise=window.controller.runTurnNow('owner',{id:'normal-after-edit',text:'Normal next send',attachments:[],provider:'chatgpt',providerLabel:'ChatGPT',model:'fixture',planMode:false});});
 await page.waitForFunction(()=>window.sendCount===2);
 await page.evaluate(()=>window.sendReject(new Error('Fixture completes the ordinary send')));
 await page.waitForFunction(()=>!window.controller.isRunning('owner'));
 console.log('PASS rejected edit restores the original suffix and attachments, then allows a normal send');
 await reload();
 await page.evaluate(()=>{window.holdPreparation=true;window.start();});await page.waitForFunction(()=>typeof window.finishPreparation==='function');await page.evaluate(async()=>{window.controller.stopCurrentRun();window.finishPreparation(null);await window.turnPromise;});
 assert.equal(await page.evaluate(()=>window.sendCount),0,'Stop before runtime dispatch prevents admission instead of abandoning a pending turn into execution');
 assert.equal(await page.evaluate(()=>window.cancelRequests.length),0,'local preparation Stop does not claim to cancel an unadmitted backend turn');
 assert.equal(await page.evaluate(()=>window.chats[0].items.some(i=>i.type==='agent'&&i.response.status==='cancelled')),false,'local preparation interruption does not invent a backend cancelled receipt');
 assert.equal(await page.evaluate(()=>window.chats[0].items.some(i=>i.clientTurnId==='cid'||i.response?.clientTurnId==='cid')),false,'a stopped preparation leaves no user input or interrupted reply');
 console.log('PASS Stop during context preparation prevents runtime admission');
 for (const id of ['edit-fixture', 'retry-fixture']) {
   await reload();
   await page.evaluate(id=>window.startBranch(id),id);
   await page.waitForFunction(()=>window.sendCount===1);
   await page.locator('#stop').click();
   const result=await page.evaluate(()=>({send:window.sentSession,cancel:window.cancelRequests[0]}));
   assert.equal(result.send, 'session-'+id);
   assert.equal(result.cancel.sessionId, result.send, 'Stop must use the dispatched branch session');
   assert.equal(result.cancel.clientTurnId, id);
 }
 console.log('PASS edited and retried messages cancel their dispatched session');
 await reload();
 await page.evaluate(()=>window.start());await page.waitForFunction(()=>window.sendCount===1);
 const stopButton=page.locator('[data-composer-stop]');
 await stopButton.click();
 assert.equal(await stopButton.innerText(),'chat.stopping','the clicked button reports Stop before the network response');
 assert.equal(await stopButton.isDisabled(),true,'the same pending stop cannot be submitted twice');
 assert.equal(await page.evaluate(()=>window.sendSignal.aborted),false,'pending cancel acknowledgement must not abort the owned response reader');
 assert.equal(await page.evaluate(()=>window.chats[0].items.some(i=>i.type==='agent'&&i.response.status==='cancelled')),false,'pending stop cannot invent a cancelled receipt');
 await page.evaluate(()=>window.cancelResolve({ok:false,status:'rejected'}));await page.waitForTimeout(30);
 assert.equal(await page.evaluate(()=>window.sendSignal.aborted),false,'rejected cancellation leaves the real turn and reader active');
 assert.equal(await stopButton.isEnabled(),true,'a rejected Stop allows another attempt');
 assert.deepEqual(await page.evaluate(()=>window.errors),['chat.stopUnconfirmed'],'rejected cancellation is visible instead of swallowed');
 await page.evaluate(()=>window.controller.stopCurrentRun());await page.evaluate(()=>window.cancelReject(new Error('fixture cancellation identity mismatch')));await page.waitForTimeout(30);
 assert.equal(await page.evaluate(()=>window.sendSignal.aborted),false,'failed cancellation request does not abort the reader');
 assert.deepEqual(await page.evaluate(()=>window.errors),['chat.stopUnconfirmed','chat.stopUnconfirmed'],'HTTP cancellation failure shows the same next step without exposing the raw diagnostic');
 await page.evaluate(()=>window.controller.stopCurrentRun());await page.evaluate(()=>window.cancelResolve({ok:true,status:'cancel_requested'}));await page.waitForTimeout(30);
 assert.equal(await page.evaluate(()=>window.sendSignal.aborted),false,'accepted request is not a terminal stop acknowledgement');
 await page.evaluate(()=>window.sendResolve({ok:true,status:'cancelled',...window.identity,observe:{},plan:{reply:'',summary:'',nextStep:'cancelled',planner:'fixture',shellNeeded:false},timeline:[]}));
 await page.waitForFunction(()=>window.chats[0].items.some(i=>i.type==='agent'&&i.response.plan.nextStep==='cancelled'));
 assert.equal(await page.evaluate(()=>window.sendCount),1,'stop requests never resubmit a write-bearing model turn');
 console.log('PASS pending/rejected/accepted Stop acknowledgements retain the real reader until backend terminal receipt');
 await reload();await page.evaluate(()=>window.start());await page.waitForFunction(()=>window.sendCount===1);
 await stopButton.click();
 await page.evaluate(()=>window.cancelResolve({ok:true,status:'cancel_requested',dispatchStopped:true,unityWriteMayHaveExecuted:true,waitingForStep:true}));
 await page.waitForFunction(()=>document.querySelector('[data-composer-stop]')?.innerText==='chat.stopAfterStep',null,{timeout:2000});
 assert.equal(await page.evaluate(()=>window.sendSignal.aborted),false,'a write already in progress keeps its receipt reader');
 await page.evaluate(()=>window.sendResolve({ok:true,status:'cancelled',...window.identity,observe:{},plan:{reply:'',summary:'',nextStep:'cancelled',planner:'fixture',shellNeeded:false},timeline:[]}));
 await page.waitForFunction(()=>!window.controller.sending);
 assert.equal(await stopButton.count(),0,'the actual receipt releases the waiting state');
 await reload();await page.evaluate(()=>window.start());await page.waitForFunction(()=>window.sendCount===1);
 await page.evaluate(()=>{window.holdStopPersistence=true;window.controller.stopCurrentRun();window.cancelResolve({ok:true,status:'cancel_requested',dispatchStopped:true,unityWriteMayHaveExecuted:true});});
 await page.waitForFunction(()=>window.sendSignal.aborted && window.controller.foreground.length===0 && !window.controller.sending,null,{timeout:2000});
 assert.equal(await page.evaluate(()=>typeof window.releaseStopPersistence),'function','stopped turn still persists');
 await page.evaluate(()=>{window.holdStopPersistence=false;window.releaseStopPersistence();});
 await page.getByText('chat.stoppedUnityWriteUnconfirmed',{exact:true}).waitFor();
 assert.equal(await page.getByRole('button',{name:'chat.retryMessage',exact:true}).count(),0,'a stopped Unity write cannot be replayed from the chat');
 await page.evaluate(()=>{window.setRuns([{...window.identity,status:'cancel_requested',dispatchStopped:true,unityWriteMayHaveExecuted:true,updatedAt:'stopped'}]);});
 await page.waitForFunction(()=>!window.observedCancelTarget);
 assert.equal(await page.evaluate(()=>window.sendCount),1,'a confirmed stop never resubmits');
 await page.evaluate(()=>{window.ledgerStatus='cancelled';window.receipt={ok:true,sessionId:'session',clientTurnId:'cid',status:'completed',response:{ok:true,status:'cancelled',...window.identity,observe:{},plan:{reply:'',summary:'',nextStep:'cancelled',planner:'fixture',shellNeeded:false},timeline:[]}};window.setRuns([{...window.identity,status:'cancelled',updatedAt:'settled'}]);});
 await page.waitForFunction(()=>window.chats[0].items.find(i=>i.type==='agent')?.response.status==='cancelled');
 assert.equal(await page.evaluate(()=>window.chats[0].items.filter(i=>i.type==='agent').length),1,'late terminal receipt replaces the local stop marker');
 console.log('PASS confirmed Stop frees the chat while a dispatched Unity write is settling');
 await reload();await page.evaluate(()=>window.start());await page.waitForFunction(()=>window.sendCount===1);
 await page.evaluate(()=>{
   window.holdTerminalRefresh=true;
   window.controller.stopCurrentRun();
   window.sendResolve({ok:true,status:'cancelled',dispatchStopped:true,...window.identity,observe:{},plan:{reply:'',summary:'',nextStep:'cancelled',planner:'fixture',shellNeeded:false},timeline:[]});
 });
 await page.waitForFunction(()=>window.controller.foreground.length===0 && !window.controller.sending,null,{timeout:2000});
 assert.equal(await page.evaluate(()=>window.sendCount),1,'a terminal stop arriving before the acknowledgement never resubmits');


 await reload();await page.evaluate(()=>window.start());await page.waitForFunction(()=>window.sendCount===1);
 await page.evaluate(()=>{window.controller.applyRuntimeDelta({type:'agentRuntimeDelta',sessionId:'session',clientTurnId:'cid',textDelta:'Accepted partial dialogue'});window.failDeliveryUnconfirmed();});
 await page.waitForFunction(()=>window.chats[0].items.some(i=>i.type==='agent'));
 assert.equal(await page.evaluate(()=>window.chats[0].items.find(i=>i.type==='agent').response.status),'interrupted','transport cancellation wording is not backend cancellation proof');
 assert.equal(await page.evaluate(()=>window.chats[0].items.find(i=>i.type==='agent').response.plan.reply),'Accepted partial dialogue','transport interruption retains model dialogue');
 assert.equal(await page.evaluate(()=>window.chats[0].items.find(i=>i.type==='agent').response.turnId),'','local interruption does not fabricate a backend turn identity');
 await page.evaluate(()=>{window.ledgerStatus='completed';window.receipt={ok:true,sessionId:'session',clientTurnId:'cid',status:'completed',response:{ok:true,...window.identity,observe:{},plan:{reply:'Recovered after transport interruption',summary:'actual',nextStep:'done',planner:'fixture',shellNeeded:false},timeline:[]}};window.setRuns([{...window.identity,status:'completed',updatedAt:'transport-terminal'}]);});
 await page.waitForFunction(()=>window.chats[0].items.find(i=>i.type==='agent')?.response.plan.reply==='Recovered after transport interruption');
 assert.equal(await page.evaluate(()=>window.chats[0].items.filter(i=>i.type==='agent').length),1,'actual late receipt replaces the new interrupted placeholder once');
 assert.equal(await page.evaluate(()=>window.sendCount),1,'transport recovery never redispatches model work');
 console.log('PASS unknown transport cancellation preserves partial dialogue without claiming backend stop');

 await reload();await page.evaluate(()=>window.start());await page.waitForFunction(()=>window.sendCount===1);
 await page.evaluate(()=>window.failStatusRead());
 await page.waitForFunction(()=>window.chats[0].items.some(i=>i.type==='agent'||i.type==='error'));
 assert.deepEqual(await page.evaluate(()=>({
   outcomes:window.chats[0].items.filter(i=>i.type==='agent'||i.type==='error').map(i=>i.response?.status||i.type),
   globalErrors:window.errors,
   posts:window.sendCount,
 })),{outcomes:['interrupted'],globalErrors:[],posts:1},'an unreadable receipt leaves one unconfirmed turn and does not resubmit');
 await page.locator('[data-agent-transport-interrupted]').waitFor();
 assert.equal(await page.getByRole('button',{name:'chat.retryMessage',exact:true}).count(),0,'uncertain delivery is read back instead of offered for replay');

 await reload();await page.evaluate(()=>window.start());await page.waitForFunction(()=>window.sendCount===1);
 await page.evaluate(()=>window.failPreflight());
 await page.waitForFunction(()=>window.chats[0].items.some(i=>i.response?.plan?.hardError));
 assert.deepEqual(await page.evaluate(()=>({
   failures:window.chats[0].items.filter(i=>i.type==='agent').map(i=>[i.response.status,i.response.plan.hardError]),
   globalErrors:window.errors,
   posts:window.sendCount,
 })),{failures:[['failed',{code:'runtime_unreachable',message:unreachable}]],globalErrors:[],posts:1},
   'the preflight rejection must stay in the source conversation with its transport code');
 await page.locator('[role="alert"][data-vrcforge-terminal-status="runtime_unreachable"]').getByText(unreachable,{exact:true}).waitFor();
 await page.getByRole('button',{name:'chat.retryMessage',exact:true}).click();
 assert.equal(await page.evaluate(()=>window.retryClicked),true);
 // Previously persisted error rows must still expose the same localized alert and retry.
 await page.evaluate(()=>{window.retryClicked=false;window.replace([{type:'error',id:'legacy',text:'VRCForge runtime is still starting.'}],[]);});
 await page.getByRole('alert').getByText(unreachable,{exact:true}).waitFor();
 await page.getByRole('button',{name:'chat.retryMessage',exact:true}).click();
 assert.equal(await page.evaluate(()=>window.retryClicked),true);
 }
 await reload();
 await page.evaluate(synthetic=>{
 window.replace([{id:'user-cid',type:'user',text:'fixture',clientTurnId:'cid'},{id:'cancelled-cid',type:'agent',response:{ok:false,status:'cancelled',continuationSource:synthetic?undefined:'foreground_interrupted',sessionId:'session',clientTurnId:'cid',turnId:synthetic?'cid':'backend-turn',plan:{reply:'partial accepted dialogue',summary:'',nextStep:'cancelled',planner:'runtime',shellNeeded:false}}}],[{...window.identity,status:'running',updatedAt:'one'}]);
 }, process.env.VRCFORGE_STOP_TEST_CASE!=='late-exact');
 await page.waitForFunction(()=>window.reads.length===1);await page.waitForTimeout(50);
 await page.evaluate(()=>{
 window.ledgerStatus='completed';window.receipt={ok:true,sessionId:'session',clientTurnId:'cid',status:'completed',response:{ok:true,...window.identity,observe:{},plan:{reply:'Actual late tool receipt',summary:'actual',nextStep:'done',planner:'fixture',shellNeeded:false},timeline:[]}};
 window.setRuns([{...window.identity,status:'completed',updatedAt:'two'}]);
 });
 await page.waitForTimeout(150);
 assert.equal(await page.evaluate(()=>window.chats[0].items.filter(i=>i.type==='agent').length),1,'same CID late response replaces its local placeholder exactly once');
 assert.equal(await page.evaluate(()=>window.chats[0].items.find(i=>i.type==='agent')?.response.plan.reply),'Actual late tool receipt','running snapshot catchup cannot seal a placeholder before the late terminal receipt');
 assert.equal(await page.evaluate(()=>window.sendCount),0,'late recovery performs readback only, never model/write replay');
 const count=await page.evaluate(()=>window.reads.length);
 await page.evaluate(()=>window.setRuns([{...window.identity,status:'running',updatedAt:'stale'}]));await page.waitForTimeout(50);
 assert.equal(await page.evaluate(()=>window.chats[0].items.some(i=>i.type==='streaming')),false,'stale running ledger cannot resurrect a terminal reply');
 assert.equal(await page.evaluate(()=>window.reads.length),count,'stale running ledger does not refetch an already authoritative receipt');
 assert.deepEqual(errors,[]);console.log('PASS synthetic legacy cancelled placeholder, late exact receipt, stale snapshot protection, no write replay');
 await reload();
 await page.evaluate(()=>{window.ledgerStatus='completed';window.replace([{id:'user-cid',type:'user',text:'fixture without CID field'}],[{...window.identity,status:'completed',updatedAt:'same-terminal-stamp'}]);});
 await page.waitForFunction(()=>window.receiptReads===1);
 await page.evaluate(()=>{window.receipt={ok:true,sessionId:'session',clientTurnId:'cid',status:'completed',response:{ok:true,...window.identity,observe:{},plan:{reply:'Receipt persisted after terminal ledger',summary:'actual',nextStep:'needs_user_action',planner:'fixture',shellNeeded:false},timeline:[]}};window.setRuns([{...window.identity,status:'completed',updatedAt:'same-terminal-stamp'}]);});
 await page.waitForTimeout(100);
 assert.equal(await page.evaluate(()=>window.chats[0].items.find(i=>i.type==='agent')?.response.plan.reply),'Receipt persisted after terminal ledger','unchanged terminal snapshot retries an exact receipt that was not yet durable');
 assert.equal(await page.evaluate(()=>window.sendCount),0,'terminal-receipt persistence race never redispatches the model');
 console.log('PASS same-stamp terminal ledger before response persistence, legacy exact user-id owner, readback-only retry');
 for(const status of ['failed','cancelled','error']){
  await reload();
  await page.evaluate(status=>{window.ledgerStatus=status;window.replace([{id:'user-cid',type:'user',text:'fixture',clientTurnId:'cid'},{id:'actual-terminal',type:'agent',response:{ok:false,...window.identity,status,observe:{},plan:{reply:'Actual backend terminal '+status,summary:'actual',nextStep:status,planner:'runtime',shellNeeded:false}}}],[{...window.identity,status:'running',updatedAt:'stale-after-reload'}]);},status);
  await page.waitForTimeout(50);
  assert.equal(await page.evaluate(()=>window.reads.length),0,'authoritative backend '+status+' receipt blocks stale running history reads after reload');
  await page.evaluate(()=>window.setRuns([{...window.identity,status:'completed',updatedAt:'another-stale-snapshot'}]));await page.waitForTimeout(50);
  assert.equal(await page.evaluate(()=>window.receiptReads),0,'authoritative backend '+status+' terminal does not request another receipt');
  assert.equal(await page.evaluate(()=>window.chats[0].items.some(i=>i.type==='streaming')),false,'authoritative failed/cancelled terminal does not regain activity');
  assert.equal(await page.evaluate(()=>window.chats[0].items.find(i=>i.type==='agent').response.status),status,'authoritative backend terminal stays unchanged');
 }
 console.log('PASS authoritative backend failed/cancelled/error replies survive stale snapshots after reload without reads');
 if(recoveryResponse&&recoveryChat){
  await reload();
  const response={ok:recoveryResponse.ok,sessionId:recoveryResponse.sessionId,clientTurnId:recoveryResponse.clientTurnId,turnId:recoveryResponse.turnId,observe:{},plan:recoveryResponse.plan,timeline:recoveryResponse.timeline,startedAt:recoveryResponse.startedAt,completedAt:recoveryResponse.completedAt,model:recoveryResponse.model};
  assert.equal(recoveryChat.items.some(i=>i.type==='agent'&&i.response.clientTurnId===response.clientTurnId),false,'original disk snapshot reproduces the missing terminal reply');
  await page.evaluate(({response,chat})=>{window.identity={sessionId:response.sessionId,clientTurnId:response.clientTurnId,turnId:response.turnId};window.replayEvents=response.timeline;window.ledgerStatus='completed';window.receipt={ok:true,sessionId:response.sessionId,clientTurnId:response.clientTurnId,status:'completed',response};window.replaceChat(chat,[{...window.identity,status:'completed',updatedAt:'actual-terminal'}]);},{response,chat:recoveryChat});
  await page.waitForFunction(cid=>window.chats[0].items.some(i=>i.type==='agent'&&i.response.clientTurnId===cid),response.clientTurnId);
  const recovered=await page.evaluate(cid=>window.chats[0].items.filter(i=>i.type==='agent'&&i.response.clientTurnId===cid),response.clientTurnId);
  assert.equal(recovered.length,1,'actual missing wardrobe response is recovered once');
  assert.equal(recovered[0].response.plan.reply,response.plan.reply,'actual wardrobe terminal words survive readback exactly');
  assert.equal(recovered[0].response.plan.nextStep,response.plan.nextStep,'actual needs-user-action stays distinct from completion');
  const timeline=[...(recovered[0].response.timeline||[]),...(recovered[0].timeline||[])];
  assert.deepEqual(new Set(timeline.map(e=>e.id)),new Set(response.timeline.map(e=>e.id)),'all original wardrobe event occurrences survive paginated recovery');
  assert.equal(await page.evaluate(()=>window.sendCount),0,'actual wardrobe replay never dispatches model work or asset writes');
  assert.ok(await page.evaluate(()=>window.reads.length)>=Math.ceil(response.timeline.length/200),'actual original timeline follows bounded history pagination');
  console.log('PASS original missing wardrobe response replay ('+response.timeline.length+' events; exact CID; paginated; no model/write replay)');
 }
}finally{await browser?.close();await new Promise(r=>server.close(r));}
