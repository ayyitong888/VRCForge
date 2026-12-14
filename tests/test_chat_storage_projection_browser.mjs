import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { createHash } from 'node:crypto';
import { createRequire } from 'node:module';
import { build } from 'esbuild';
import jsonpatch from 'fast-json-patch';

// Test-owned loopback server/browser, no authentication or external traffic.
// Resources are released in finally. No installed profile or model requests.
const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || 'playwright');
const bundle = await build({ stdin: { resolveDir: process.cwd(), loader: 'tsx', contents: `
import React from 'react';import {createRoot} from 'react-dom/client';
import i18n from 'i18next';import {initReactI18next} from 'react-i18next';
import {useChatSessions} from './src/hooks/use-chat-sessions';
import {useRendererRecovery} from './src/hooks/use-renderer-recovery';
import {useRuntimeTurnActivity} from './src/hooks/use-runtime-turn-activity';
import {useRuntimeTurnContinuationDelivery} from './src/hooks/use-runtime-turn-continuation';
await i18n.use(initReactI18next).init({lng:'en',resources:{en:{translation:{}}}});
const noop=()=>{};const paths=[];const initial={chats:[],activeChatId:'chat'};
function Fixture(){const [covered,setCovered]=React.useState(false);
window.setCovered=setCovered;window.covered=covered;
const s=useChatSessions({endpoint:location.origin,activeView:'chat',chatContentVisible:!covered,runtimeConnected:true,
projectPrefsReady:true,projectPaths:paths,customProjectPaths:paths,activeProjectPath:'',setActiveProjectPath:noop,
setActiveView:noop,setError:noop,expandProjectGroup:noop,initialChatState:initial});
const recovery=useRendererRecovery({endpoint:location.origin,ready:s.chatStorageReady,catalog:s.sidebarChats,loadChat:s.loadChatOwner,runs:paths});
const deliver=useRuntimeTurnContinuationDelivery({endpoint:location.origin,chats:s.chats,catalogChats:s.sidebarChats,
  lookupReleasedChatItems:s.lookupReleasedChatItems,reportChatSaveError:s.reportChatSaveError,
  onContinuation:event=>window.delivered?.push(event.turnId),
  appendToChat:s.appendToChat,updateChat:s.updateChat,loadChat:s.loadChatOwner,chatStorageReady:s.chatStorageReady});
useRuntimeTurnActivity({endpoint:location.origin,runtimeConnected:true,chats:s.chats,runs:recovery.runs,
  updateChat:s.updateChat,deliver,recovery:recovery.recovery,historyOwnsBackfill:true});
window.deliver=deliver;window.sessions=s;return <>{recovery.notice}<pre>{JSON.stringify({chats:s.chats,blocked:s.chatPersistenceBlocked})}</pre></>}
createRoot(document.getElementById('root')).render(<Fixture/>);
 ` }, bundle: true, write: false, format: 'esm', jsx: 'automatic', define: { 'process.env.NODE_ENV': '"test"' },
 plugins: [{name:'recovery-marker',setup(builder){
   builder.onResolve({filter:/^@tauri-apps\/api\/core$/},args=>args.importer.endsWith('use-renderer-recovery.tsx')
     ? {path:'marker',namespace:'recovery'}:undefined);
   builder.onLoad({filter:/.*/,namespace:'recovery'},()=>({contents:`
     export const isTauri=()=>true;
     export const invoke=async command=>command==='take_renderer_recovery' && location.search==='?recover';
   `}));
 }}] });
let chats = [{id:'chat',sessionId:'session',title:'initial',projectPath:'',projectType:'general',revision:0,
createdAt:'2026-01-01T00:00:00Z',updatedAt:'2026-01-01T00:00:00Z',opaqueExtension:{keep:'raw'},items:[{id:'u1',type:'user',text:'initial'},
{id:'a0',type:'agent',response:{plan:{reply:'restored'},contextUsage:{exact:true,inputTokens:5,totalTokens:10}}}]}];
const digests = () => Object.fromEntries(chats.map(c => [c.id, createHash('sha256').update(JSON.stringify(c)).digest('hex')]));
const shapeOf = value => value && typeof value==='object' && !Array.isArray(value)
  ? Object.fromEntries(Object.entries(value).filter(([key])=>key!=='items').map(([key,child])=>[key,shapeOf(child)])) : true;
const shapes = () => Object.fromEntries(chats.map(c=>[c.id,shapeOf(c)]));
const projection = () => {
  const copy=structuredClone(chats);
  for(const c of copy)for(const i of c.items)if(i.response?.task)i.response.task.objective='[redacted]';
  return copy;
};
let gets=0,posts=0,omitDigests=false,omitAckShapes=false,receivedPatches=[];
const source=()=>({storeId:'chat.app',scope:'app',exists:true,digest:createHash('sha256').update(JSON.stringify(chats)).digest('hex'),status:'ok'});
const server=createServer(async(req,res)=>{
  if(req.url.startsWith('/api/app/chats')){
    const url=new URL(req.url,'http://127.0.0.1');
    res.setHeader('Content-Type','application/json');
    if(req.method==='POST'){
      let body='';for await(const b of req)body+=b;const parsed=JSON.parse(body);const chatId=parsed.chatId;
      if(parsed.chatPatch)receivedPatches.push({chatId,chatPatch:parsed.chatPatch});
      const index=chats.findIndex(c=>c.id===chatId);const raw=index>=0?chats[index]:undefined;let saved=parsed.chat;
      if(parsed.chatPatch&&raw){const patch=parsed.chatPatch;const merged=jsonpatch.applyPatch(structuredClone(raw),patch.metadataPatch,true).newDocument;const byId=new Map(raw.items.map(item=>[item.id,item]));
        for(const [id,ops] of Object.entries(patch.itemPatches||{}))byId.set(id,jsonpatch.applyPatch(structuredClone(byId.get(id)),ops,true).newDocument);
        for(const [id,item] of Object.entries(patch.newItems||{}))byId.set(id,item);merged.items=patch.itemOrder.map(id=>byId.get(id));saved=merged;}
      assert.ok(saved,'single-owner save has a chat or patch');if(index>=0)chats[index]=saved;else chats.push(saved);posts++;
      const revision=saved.projectPath?{...source(),scope:'project',storeId:'chat.project',projectPath:saved.projectPath.replaceAll('/','\\')}:source();
      const ack={ok:true,sourceRevisions:[revision]};if(!omitDigests)ack.chatDigests={[chatId]:digests()[chatId]};if(!omitAckShapes)ack.chatMetadataShapes={[chatId]:shapes()[chatId]};res.end(JSON.stringify(ack));return;
    }
    gets++;
    if(url.searchParams.get('catalog')==='1'){
      const snapshot={ok:true,entries:projection().map(({items,...chat})=>({...chat,sourceProjectPath:'',sourceStoreId:'chat.app'})),sources:[source()],recoveries:[],writeBlocked:false,pendingChatIds:[]};
      if(!omitDigests)snapshot.chatDigests=digests();snapshot.chatMetadataShapes=shapes();res.end(JSON.stringify(snapshot));return;
    }
    const chatId=url.searchParams.get('chatId');const full=url.searchParams.has('full');const requested=new Set(JSON.parse(url.searchParams.get('ownerItems')||'[]'));
    const selected=chats.find(c=>c.id===chatId);assert.ok(selected,'requested chat exists');
    const items=full||url.searchParams.has('context')?selected.items:selected.items.filter((item,index)=>index>=selected.items.length-12||requested.has(item.id));
    const shown=projection().find(chat=>chat.id===chatId);const shownItems=full||url.searchParams.has('context')?shown.items:shown.items.filter((item,index)=>index>=shown.items.length-12||requested.has(item.id));
    const snapshot={ok:true,chats:[{...shown,items:shownItems}],count:1,sources:[source()],sourceRevision:source(),recoveries:[],writeBlocked:false,
      itemOrder:selected.items.map(item=>item.id),hasOlder:selected.items.length>items.length,nextBefore:null};
    if(!omitDigests)snapshot.chatDigests={[chatId]:digests()[chatId]};snapshot.chatMetadataShapes={[chatId]:shapes()[chatId]};res.end(JSON.stringify(snapshot));return;
  }
  if(req.url==='/fixture.js'){res.setHeader('Content-Type','text/javascript');res.end(bundle.outputFiles[0].text);return;}
  res.end('<div id="root"></div><script type="module" src="/fixture.js"></script>');
});
await new Promise(done=>server.listen(0,'127.0.0.1',done));let browser;
try{
  browser=await chromium.launch({headless:true,channel:process.env.VRCFORGE_BROWSER_CHANNEL||'msedge'});
  const page=await browser.newPage();const origin='http://127.0.0.1:'+server.address().port;
  await page.route('**/*',r=>r.request().url().startsWith(origin)?r.continue():r.abort());
  await page.goto(origin);await page.waitForFunction(()=>window.sessions?.chatStorageReady && window.sessions.sidebarChats.some(entry=>entry.id==='chat'));
  await page.evaluate(()=>window.sessions.loadChatOwner('chat'));
  await page.waitForFunction(()=>window.sessions?.chats.length===1);
  assert.deepEqual(chats[0].opaqueExtension,{keep:'raw'},'unknown raw metadata survives scoped deltas');
  await page.evaluate(async()=>{
    window.sessions.updateChat('chat',c=>({...c,items:[...c.items,{id:'a1',type:'agent',response:{plan:{reply:'remembered'},task:{objective:'the public field api_key'}}}]}));
    await window.sessions.persistChatsNow();
    window.sessions.updateChat('chat',c=>({...c,items:[...c.items,{id:'u2',type:'user',text:'read-only tool request'}]}));
    window.sessions.notifyChatStorageChanged();
  });
  assert.ok(receivedPatches.at(-1)?.chatPatch?.metadataPatch.some(op=>op.op==='add'&&op.path==='/contextUsageCache'),
    'cold restore synthesizes a cache and first save must add its absent raw parent');
  const before=gets;await page.waitForTimeout(400);assert.ok(gets>before);
  assert.equal(await page.evaluate(()=>window.sessions.chatPersistenceBlocked),false,
    'a changed display projection of the acknowledged version must not look like a remote edit');
  assert.equal(await page.evaluate(()=>window.sessions.chats[0].items.find(item=>item.id==='a1')?.response?.task?.objective),'the public field api_key');
  await page.evaluate(async()=>{
    window.sessions.updateChat('chat',c=>({...c,items:[...c.items.map(i=>i.id==='a0'?{...i,response:{...i.response,contextUsage:{exact:true,inputTokens:99,totalTokens:99}}}:i),{id:'a2',type:'agent',response:{plan:{reply:'tool result'}}}]}));
    await window.sessions.persistChatsNow();
  });
  assert.ok(receivedPatches.at(-1)?.chatPatch,
    'an acknowledged existing chat must be saved through a raw-preserving patch');
  assert.deepEqual(receivedPatches.at(-1).chatPatch.itemOrder, ['u1','a0','a1','u2','a2']);
  assert.ok(receivedPatches.at(-1).chatPatch.metadataPatch.some(op=>op.path.startsWith('/contextUsageCache')),
    'second cache mutation after ACK is diffed against acknowledged persisted shape');
  assert.equal(chats[0].items.length,5,'reply after the storage notification remains saveable');
  await page.waitForTimeout(1000); // Let the outstanding autosave tick finish before measuring the echo.
  const savedPosts=posts;await page.evaluate(()=>window.sessions.notifyChatStorageChanged());await page.waitForTimeout(900);
  assert.equal(posts,savedPosts,'unchanged projected echo must not start an autosave loop');
  // Reopen from the projected server record, then change an opaque value without changing the display projection.
  await page.close();
  const conflictPage=await browser.newPage();await conflictPage.goto(origin);
  await conflictPage.waitForFunction(()=>window.sessions?.chatStorageReady && window.sessions.sidebarChats.some(entry=>entry.id==='chat'));
  await conflictPage.evaluate(()=>window.sessions.loadChatOwner('chat'));
  await conflictPage.waitForFunction(()=>window.sessions.chats.length===1);
  const projectedObjective=async()=>conflictPage.evaluate(async()=>{
    const query=new URLSearchParams({chatId:'chat',chatProjectPath:'',full:'1'});
    const payload=await (await fetch(`/api/app/chats?${query}`)).json();
    return payload.chats[0].items.find(item=>item.id==='a1').response.task.objective;
  });
  assert.equal(await projectedObjective(),'[redacted]','the re-opened owner establishes the redacted display baseline');
  chats=structuredClone(chats);chats[0].items.find(item=>item.id==='a1').response.task.objective='different external private value';
  assert.equal(await projectedObjective(),'[redacted]','external opaque edits leave the owner GET projection unchanged');
  await conflictPage.evaluate(()=>{
    window.sessions.updateChat('chat',c=>({...c,title:'local edit'}));
    window.sessions.notifyChatStorageChanged();
  });
  await conflictPage.waitForFunction(()=>window.sessions.chatPersistenceBlocked,undefined,{timeout:4000});
  assert.equal(await conflictPage.evaluate(()=>window.sessions.chats[0].title),'local edit');
  assert.equal(chats[0].items.find(item=>item.id==='a1').response.task.objective,'different external private value');
  await conflictPage.close();
  const page2=await browser.newPage();
  await page2.goto(origin);await page2.waitForFunction(()=>window.sessions?.chatStorageReady && window.sessions.sidebarChats.some(entry=>entry.id==='chat'));
  await page2.evaluate(()=>window.sessions.loadChatOwner('chat'));await page2.waitForFunction(()=>window.sessions?.chats.length===1);
  omitDigests=true;
  const missingDigestAck=await page2.evaluate(async()=>{
    window.sessions.updateChat('chat',c=>({...c,title:'missing-ack-local'}));
    try{await window.sessions.persistChatsNow();return ''}catch(e){return String(e?.message||e)}
  });
  assert.match(missingDigestAck,/omitted chat version metadata/,'a save without the persisted digest is rejected');
  assert.equal(await page2.evaluate(()=>window.sessions.chats[0].title),'missing-ack-local',
    'the unconfirmed local candidate remains visible');
  omitDigests=false;
  chats=structuredClone(chats);chats[0].title='external during unconfirmed ACK';
  await page2.evaluate(()=>window.sessions.notifyChatStorageChanged());
  await page2.waitForFunction(()=>window.sessions.chatPersistenceBlocked,undefined,{timeout:4000});
  assert.equal(await page2.evaluate(()=>window.sessions.chats[0].title),'missing-ack-local',
    'an external edit during the unconfirmed save cannot replace the local candidate');
  assert.equal(await page2.evaluate(()=>window.sessions.resolveChatStorageConflict()),true);
  const recoveredCatalog=await page2.evaluate(async()=>(await(await fetch('/api/app/chats?catalog=1')).json()).entries);
  assert.equal(recoveredCatalog.length,2,'conflict recovery durably keeps two versions after an uncertain ACK');
  const recoveredVersions=await page2.evaluate(async entries=>Promise.all(entries.map(async entry=>{
    const query=new URLSearchParams({chatId:entry.id,chatProjectPath:'',full:'1'});
    return (await(await fetch(`/api/app/chats?${query}`)).json()).chats[0];
  })),recoveredCatalog);
  assert.equal(recoveredVersions.find(chat=>chat.id==='chat')?.title,'external during unconfirmed ACK');
  assert.ok(recoveredVersions.find(chat=>chat.id!=='chat')?.title.startsWith('missing-ack-local'));
  await page2.close();
  const page3=await browser.newPage();await page3.goto(origin);await page3.waitForFunction(()=>window.sessions?.chatStorageReady && window.sessions.sidebarChats.some(entry=>entry.id==='chat'));
  await page3.evaluate(()=>window.sessions.loadChatOwner('chat'));await page3.waitForFunction(()=>window.sessions?.chats.length===1);
  omitAckShapes=true;
  const missingShapeAck=await page3.evaluate(async()=>{window.sessions.updateChat('chat',c=>({...c,title:'missing-shape-ack'}));try{await window.sessions.persistChatsNow();return ''}catch(e){return String(e?.message||e)}});
  omitAckShapes=false;
  assert.match(missingShapeAck,/omitted chat metadata shape/,'a digest ACK without persisted shape must not be accepted');
  assert.equal(await page3.evaluate(()=>window.sessions.getChatById('chat').title),'missing-shape-ack');
  await page3.close();
  const replay=await browser.newPage();
  const receipt=(turnId,clientTurnId,continuationSource)=>({
    schema:'vrcforge.runtime_turn_event.v1',sessionId:'replay',turnId,clientTurnId,continuationSource,
    plan:{summary:'Preview',reply:'Preview',planner:'runtime',shellNeeded:false},
  });
  const ordinary=receipt('ordinary','original','foreground_completed');
  const waiting=receipt('continued','child','sub_agent_waiting');
  const retry=receipt('retry','retry-request','foreground_completed');
  const failed={id:retry.turnId,type:'agent',response:{...retry,status:'failed'}};
  const durable=[
    {id:'runtime-reply-child',type:'agent',response:{...waiting,skill:{tool:'inspect',result:{ok:true}}}},
    {id:ordinary.turnId,type:'agent',response:ordinary},
    failed,
    ...Array.from({length:16},(_,i)=>({id:'later-'+i,type:'user',text:'Later'})),
  ];
  chats=[{id:'chat',sessionId:'replay',title:'Replay',projectPath:'',projectType:'general',items:structuredClone(durable)}];
  await replay.goto(origin);
  await replay.waitForFunction(()=>window.sessions?.chatStorageReady && window.sessions.sidebarChats.some(c=>c.id==='chat'));
  await replay.evaluate(()=>window.sessions.loadChatOwner('chat'));
  await replay.waitForFunction(()=>window.sessions.getChatById('chat')?.items.length>0);
  assert.equal(await replay.evaluate(()=>window.sessions.getChatById('chat').items.some(i=>i.type==='agent')),false);
  const reads=[];
  replay.on('request',request=>{
    const requested=new URL(request.url()).searchParams.get('ownerItems');
    if(requested)reads.push(JSON.parse(requested));
  });
  await replay.evaluate(receipts=>{
    window.delivered=[];
    for(const receipt of receipts) window.deliver(receipt);
  },[ordinary,waiting,{...retry,status:'completed'},receipt('new-turn','new-request','foreground_completed')]);
  await replay.waitForFunction(()=>window.delivered.length===4);
  await replay.evaluate(()=>window.sessions.persistChatsNow('chat'));
  assert.deepEqual(chats[0].items.slice(0,-1).map(i=>i.id),durable.map(i=>i.id));
  assert.deepEqual(chats[0].items.slice(0,2),durable.slice(0,2),'replayed replies keep their full data');
  assert.equal(chats[0].items[2].response.status,'completed','a real correction still replaces a failed receipt in place');
  assert.equal(chats[0].items.at(-1).response.turnId,'new-turn');
  assert.deepEqual(reads.map(ids=>ids.sort()),[[ordinary.turnId,'runtime-reply-child',retry.turnId].sort()],
    'one scoped read for the entire replay, excluding new and unrelated rows');
  await replay.close();
  const run={sessionId:'background',clientTurnId:'foreground:subagent:resume',turnId:'accepted',status:'completed',projectRoot:'A',
    parentClientTurnId:'foreground',parentTurnId:'parked-turn',continuationSource:'sub_agent_finished'};
  const prior=[
    {id:'first',type:'user',text:'Begin'},
    {id:'first-reply',type:'agent',response:{plan:{reply:'Ready',nextStep:'done'}}},
    {id:'input',type:'user',clientTurnId:run.parentClientTurnId,text:'Continue'},
    {id:'notice-1',type:'timeline_event',event:{id:'one',kind:'subagent',sequence:0,payload:{}}},
    {id:'notice-2',type:'timeline_event',event:{id:'two',kind:'subagent',sequence:1,payload:{}}},
    {id:'parked',type:'agent',response:{sessionId:run.sessionId,turnId:run.parentTurnId,
      clientTurnId:run.parentClientTurnId,status:'parked',plan:{reply:'Waiting',nextStep:'waiting_for_tool'}}},
    {id:'notice-3',type:'timeline_event',event:{id:'three',kind:'subagent',sequence:2,payload:{}}},
  ];
  chats.push({id:'background-chat',sessionId:run.sessionId,projectPath:'A',projectType:'unity',title:'Background',
    items:prior,revision:0});
  const recovered=await browser.newPage();
  const events=Array.from({length:73},(_,sequence)=>({id:'read-'+sequence,sequence,
    timestamp:new Date(1792972800000+sequence*1000).toISOString(),
    kind:sequence===26?'assistant':(sequence-(sequence>26?1:0))%2?'tool_result':'tool_call',
    payload:sequence===26?{phase:'commentary',summary:'Working'}:{actionId:'read-'+sequence}}));
  await recovered.route('**/api/app/agent/**',route=>{
    const url=new URL(route.request().url());
    assert.equal(route.request().method(),'GET');
    if(url.pathname.endsWith('/runs'))return route.fulfill({json:{ok:true,runs:[run]}});
    assert.equal(url.searchParams.get('clientTurnId'),run.clientTurnId);
    if(url.pathname.endsWith('/timeline'))return route.fulfill({json:{ok:true,run,events,nextSequence:73,hasMore:false}});
    assert.ok(url.pathname.endsWith('/session/background'));
    return route.fulfill({json:{ok:true,...run,response:{...run,ok:true,plan:{reply:'Recovered',nextStep:'done'}}}});
  });
  const savedResponse=recovered.waitForResponse(response=>response.request().method()==='POST'
    && response.url().includes('/api/app/chats') && response.request().postDataJSON()?.chatId==='background-chat',{timeout:5000});
  await recovered.goto(origin+'/?recover');
  await recovered.waitForFunction(()=>document.querySelector('[role=status]')?.textContent.includes('rendererRecovery.restored'),null,{timeout:5000});
  assert.ok((await savedResponse).ok());
  const saved=chats.find(chat=>chat.id==='background-chat').items;
  assert.deepEqual(saved.slice(0,-1),prior);
  assert.equal(saved.at(-1).response.plan.reply,'Recovered');
  assert.equal(saved.at(-1).response.clientTurnId,run.clientTurnId);
  assert.equal(saved.at(-1).response.parentTurnId,run.parentTurnId);
  assert.deepEqual(saved.at(-1).timeline.map(event=>event.id),events.map(event=>event.id));
  assert.equal(receivedPatches.at(-1).chatId,'background-chat');
  await recovered.close();
  console.log('PASS renderer recovery: seven prior rows, parked parent, independent continuation saved via normal patch with 73 events and final reply');
  const blocked={...run,status:'blocked',nextStep:'planner_failed'};
  const ledger=Array.from({length:126},(_,sequence)=>({
    id:'event-'+sequence,sequence,timestamp:new Date(1792972800000+sequence*1000).toISOString(),
    kind:[26,110,119].includes(sequence)?'assistant':sequence%2?'tool_call':'tool_result',
    payload:[26,110,119].includes(sequence)?{phase:'commentary',summary:'Working'}:{actionId:'action-'+sequence},
  }));
  const tail={schema:'vrcforge.runtime_turn_event.v1',displayTurn:true,timelineTruncated:true,
    sessionId:run.sessionId,turnId:run.turnId,clientTurnId:run.clientTurnId,parentTurnId:run.parentTurnId,
    parentClientTurnId:run.parentClientTurnId,continuationSource:run.continuationSource,
    plan:{reply:'',nextStep:'planner_failed'},timeline:ledger.slice(-24)};
  for(const mode of ['late','stored','silent']){
    const owner=chats.find(chat=>chat.id==='background-chat');
    owner.items=structuredClone(prior);
    if(mode==='stored'){
      const {timeline,...response}=tail;
      owner.items.push({id:'stored-tail',type:'agent',response,timeline});
    }
    const tab=await browser.newPage();
    await tab.clock.install();
    const cursors=[];
    await tab.route('**/api/app/agent/**',async route=>{
      const url=new URL(route.request().url());
      assert.equal(route.request().method(),'GET');
      if(url.pathname.endsWith('/runs')){
        const others=Array.from({length:15},(_,i)=>({...run,projectRoot:'other',sessionId:'other-'+i}));
        const runs=[...others,mode==='silent'?{...run,status:'running'}:blocked];
        return route.fulfill({json:{ok:true,runs:runs.slice(0,Number(url.searchParams.get('limit')))}});
      }
      assert.equal(url.searchParams.get('clientTurnId'),run.clientTurnId);
      if(url.pathname.endsWith('/timeline')){
        const start=Number(url.searchParams.get('afterSequence'));
        cursors.push(start);
        const live=mode==='silent'&&start===0;
        const nextSequence=live?72:126;
        return route.fulfill({json:{ok:true,run:live?{...run,status:'running'}:blocked,
          events:ledger.slice(start,nextSequence),nextSequence,hasMore:false}});
      }
      if(mode==='late')await tab.evaluate(event=>{window.deliver(event);window.deliver(event)},tail);
      return route.fulfill({json:{...run,ok:true,response:tail}});
    });
    await tab.goto(origin+'/?recover');
    if(mode==='silent'){
      await tab.getByRole('status').filter({hasText:'rendererRecovery.live'}).waitFor({timeout:4000});
      await tab.clock.fastForward(15000);
    }
    await tab.getByRole('status').filter({hasText:'rendererRecovery.restored'}).waitFor({timeout:4000});
    await tab.evaluate(()=>window.sessions.persistChatsNow('background-chat'));
    const items=chats.find(chat=>chat.id==='background-chat').items;
    assert.deepEqual(items.slice(0,-1),prior);
    const last=items.at(-1);
    assert.deepEqual(last.timeline.map(event=>event.id),ledger.map(event=>event.id));
    assert.equal(last.response.status,'blocked');
    assert.equal(last.response.plan.nextStep,'planner_failed');
    assert.equal(last.response.plan.reply,'');
    assert.notEqual(last.response.timelineTruncated,true);
    assert.deepEqual(cursors,mode==='silent'?[0,72]:[0]);
    await tab.close();
  }
  console.log('PASS renderer recovery: late duplicate, stored tail and silent background completion all retain 126 events and blocked status');
  console.log('PASS versioned storage projection: own echo, completed reply save, no loop, hidden remote conflict');
  const parent=await browser.newPage();
  await parent.goto(origin);
  await parent.waitForFunction(()=>window.sessions?.chatStorageReady);
  const id=await parent.evaluate(async()=>{
    const s=window.sessions;
    const id=s.ensureActiveChat();
    s.updateChat(id,c=>({...c,projectPath:'C:/fixture/project',title:'Parent',sessionId:'parent',
      items:[{id:'question',type:'user',text:'Start a task'},{id:'reply',type:'agent',response:{status:'parked',plan:{reply:'Delegated'}}}]}));
    await s.persistChatsNow(id);
    return id;
  });
  await parent.evaluate(()=>window.setCovered(true));
  await parent.waitForFunction(()=>window.covered);
  await parent.evaluate(async id=>{
    const s=window.sessions;
    s.appendToChat(id,{id:'result',type:'agent',response:{plan:{reply:'Worker finished'}}});
    await s.persistChatsNow(id);
  },id);
  const expected=['question','reply','result'];
  assert.deepEqual(await parent.evaluate(()=>window.sessions.activeChat.items.map(i=>i.id)),expected,
    'covering the active chat must not evict its rows during a background save');
  await parent.evaluate(()=>window.setCovered(false));
  await parent.waitForFunction(()=>!window.covered);
  await parent.evaluate(id=>window.sessions.openChat(window.sessions.sidebarChats.find(c=>c.id===id)),id);
  assert.deepEqual(await parent.evaluate(()=>window.sessions.displayChat.items.map(i=>i.id)),expected);
  await parent.evaluate(()=>window.sessions.newConversation());
  await parent.waitForFunction(id=>!window.sessions.getChatById(id).items.length,id);
  await parent.evaluate(id=>window.sessions.openChat(window.sessions.sidebarChats.find(c=>c.id===id)),id);
  await parent.waitForFunction(()=>window.sessions.displayChat?.items.some(i=>i.id==='question'));
  assert.deepEqual(await parent.evaluate(()=>window.sessions.displayChat.items.map(i=>i.id)),expected,
    'the saved Windows project path must resolve the same chat after leaving and returning');
  await parent.close();
}finally{await browser?.close();server.closeAllConnections();await new Promise(done=>server.close(done));}
