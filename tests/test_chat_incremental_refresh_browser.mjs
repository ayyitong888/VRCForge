import assert from 'node:assert/strict';
import {createServer} from 'node:http';
import {createRequire} from 'node:module';
import {createHash} from 'node:crypto';
import {build} from 'esbuild';
const require=createRequire(import.meta.url);
const {chromium}=require(process.env.VRCFORGE_PLAYWRIGHT_PATH||'playwright');
const {applyPatch}=require('fast-json-patch');
const bundle=await build({stdin:{resolveDir:process.cwd(),loader:'tsx',contents:`
import React from 'react';import {createRoot} from 'react-dom/client';
import i18n from 'i18next';import {initReactI18next} from 'react-i18next';
import {useChatSessions} from './src/hooks/use-chat-sessions';
await i18n.use(initReactI18next).init({lng:'en',resources:{en:{translation:{}}}});
const noop=()=>{};const paths=[];const initial={chats:[],activeChatId:'old'};
function Fixture(){const [error,setError]=React.useState('');
const sessions=useChatSessions({endpoint:location.origin,activeView:'chat',runtimeConnected:true,
projectPrefsReady:true,projectPaths:paths,customProjectPaths:paths,activeProjectPath:'',setActiveProjectPath:noop,
setActiveView:noop,setError,expandProjectGroup:noop,initialChatState:initial});
window.reload=sessions.reloadChatStorageState;
window.append=(id='local-extra')=>sessions.appendToChat('old',{id,type:'user',text:id==='local-extra'?'local-added':'local-added-after-refresh'});
window.testApi=sessions;
return <pre id="state">{JSON.stringify({chats:sessions.chats,displayed:sessions.displayChat?.items,blocked:sessions.chatPersistenceBlocked,error})}</pre>}
createRoot(document.getElementById('root')).render(<Fixture/>);
`},bundle:true,write:false,format:'esm',jsx:'automatic',define:{'process.env.NODE_ENV':'"test"'}});
function chat(id){return {id,sessionId:'session-'+id,title:id,revision:0,projectPath:'',projectType:'general',createdAt:'2026-01-01T00:00:00Z',updatedAt:'2026-01-01T00:00:00Z',items:[{id:'item-'+id,type:'user',text:'initial-'+id,createdAt:'2026-01-01T00:00:00Z'}]};}
let chats=[chat('old'),chat('edited')], invalid=false;
const reads=[],writes=[];
const digest=chat=>createHash('sha256').update(JSON.stringify(chat)).digest('hex');
const shape=value=>value&&typeof value==='object'&&!Array.isArray(value)?Object.fromEntries(Object.entries(value).map(([k,v])=>[k,shape(v)])):true;
function metadata(){return {chatDigests:Object.fromEntries(chats.map(c=>[c.id,digest(c)])),chatMetadataShapes:Object.fromEntries(chats.map(c=>{const {items,...rest}=c;return [c.id,shape(rest)];}))};}
function sourceRevision(){return {storeId:'chat.app',scope:'app',exists:true,status:'ok',digest:createHash('sha256').update(chats.map(digest).join('')).digest('hex')};}
const server=createServer(async(req,res)=>{
  if(req.url.startsWith('/api/app/chats')){
    res.setHeader('Content-Type','application/json');
    if(req.method==='POST'){
      let raw='';for await(const chunk of req)raw+=chunk;const body=JSON.parse(raw);writes.push(body);
      const id=body.chatId;
      if(body.chatPatch){
        const before=chats.find(v=>v.id===id);assert.equal(body.chatPatch.baseDigest,digest(before));
        const after=applyPatch(structuredClone(before),body.chatPatch.metadataPatch).newDocument;
        after.items=body.chatPatch.itemOrder.map(itemId=>body.chatPatch.newItems[itemId]??applyPatch(structuredClone(before.items.find(v=>v.id===itemId)),body.chatPatch.itemPatches[itemId]||[]).newDocument);
        chats=chats.map(c=>c.id===id?after:c);
      }
      res.end(JSON.stringify({ok:true,sourceRevisions:[sourceRevision()],...metadata()}));return;
    }
    const url=new URL(req.url,'http://fixture');
    if(url.searchParams.get('catalog')==='1'){
      reads.push({kind:'catalog'});
      res.end(JSON.stringify({ok:true,entries:invalid?null:chats.map(({items,...entry})=>({...entry,sourceProjectPath:'',sourceStoreId:'chat.app'})),
        sources:[sourceRevision()],recoveries:[],writeBlocked:false,pendingChatIds:[]}));return;
    }
    const chat=chats.find(value=>value.id===url.searchParams.get('chatId'));
    assert.ok(chat,'record reads must name a catalog entry');
    reads.push({kind:url.searchParams.has('owner')?'owner':'page',id:chat.id});
    const {chatDigests,chatMetadataShapes}=metadata();
    res.end(JSON.stringify({ok:true,chats:[chat],itemOrder:chat.items.map(item=>item.id),sourceRevision:sourceRevision(),hasOlder:false,nextBefore:null,
      chatDigests:{[chat.id]:chatDigests[chat.id]},chatMetadataShapes:{[chat.id]:chatMetadataShapes[chat.id]}}));return;
  }
  if(req.url==='/fixture.js'){res.setHeader('Content-Type','text/javascript');res.end(bundle.outputFiles[0].text);return;}
  res.end('<div id="root"></div><script type="module" src="/fixture.js"></script>');
});
await new Promise(done=>server.listen(0,'127.0.0.1',done));let browser;
try{
  browser=await chromium.launch({headless:true,channel:process.env.VRCFORGE_BROWSER_CHANNEL||'msedge'});
  const page=await browser.newPage();const origin='http://127.0.0.1:'+server.address().port;
  await page.route('**/*',route=>route.request().url().startsWith(origin)?route.continue():route.abort());
  await page.goto(origin);
  await page.waitForFunction(()=>window.testApi?.chatStorageReady);
  await page.evaluate(()=>Promise.all(['old','edited'].map(id=>window.testApi.loadChatOwner(id))));
  assert.equal(JSON.parse(await page.locator('#state').textContent()).chats.length,2);
  await page.evaluate(()=>window.testApi.setActiveChatId('edited'));
  const start=reads.length;
  await page.evaluate(()=>window.append());
  chats=chats.map(c=>c.id==='edited'?{...c,updatedAt:'2026-02-01T00:00:00Z',items:[...c.items,{id:'remote-extra',type:'user',text:'remote-added'}]}:c);
  assert.equal(await page.evaluate(()=>window.reload()),true);
  try { await page.waitForFunction(()=>{
    const s=JSON.parse(document.querySelector('#state').textContent);
    return s.displayed?.some(i=>i.id==='remote-extra');
  },undefined,{timeout:4000}); } catch (error) { console.error('refresh diagnostics',JSON.stringify({state:await page.locator('#state').textContent(),reads,writes})); throw error; }
  assert.ok(reads.slice(start).some(read=>read.kind==='owner'&&read.id==='edited'),'changed history is read through its named owner');
  assert.ok(reads.slice(start).some(read=>read.kind==='owner'&&read.id==='old'));
  assert.ok(chats.find(c=>c.id==='old').items.some(i=>i.id==='local-extra'),'the reload persists the local dirty append alongside the remote edit');
  assert.ok(chats.find(c=>c.id==='edited').items.some(i=>i.id==='remote-extra'),'the isolated store retains the independent remote append');
  await page.waitForFunction(()=>JSON.parse(document.querySelector('#state').textContent).blocked===false);
  await page.evaluate(()=>window.testApi.setActiveChatId('old'));
  await page.evaluate(()=>window.append('local-after-refresh'));
  await page.waitForFunction(()=>JSON.parse(document.querySelector('#state').textContent).chats.find(c=>c.id==='old')?.items.some(i=>i.id==='local-after-refresh'));
  const before=JSON.parse(await page.locator('#state').textContent());
  const catalogReads=reads.filter(read=>read.kind==='catalog').length;
  invalid=true;
  await assert.rejects(page.evaluate(()=>window.reload()),'malformed catalog fails the requested reload');
  assert.equal(reads.filter(read=>read.kind==='catalog').length,catalogReads+1,'refresh requests the current catalog contract');
  const after=JSON.parse(await page.locator('#state').textContent());
  assert.ok(after.chats.find(c=>c.id==='old')?.items.some(i=>i.id==='local-after-refresh'),'a malformed catalog does not discard the new dirty local edit');
  assert.ok(chats.find(c=>c.id==='old').items.some(i=>i.id==='local-extra'),'the previously confirmed local append remains stored');
  assert.deepEqual(after.displayed,before.displayed,'a failed catalog read leaves the selected page unchanged');
  assert.ok(chats.find(c=>c.id==='edited').items.some(i=>i.id==='remote-extra'),'the remote addition remains in the isolated store');
  assert.deepEqual(after.chats,before.chats);
  assert.equal(after.chats.length,2);
  console.log('PASS catalog and owner refresh: dirty append merges with remote history, malformed catalog retains local state');
}finally{await browser?.close();server.closeAllConnections();await new Promise(done=>server.close(done));}
