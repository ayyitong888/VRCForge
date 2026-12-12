import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { createRequire } from 'node:module';
import { build } from 'esbuild';

// Real useChatSessions browser regression. The loopback server owns only this
// fixture; no installed profile, credentials, provider, or external traffic.
const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || 'playwright');
const bundle = await build({
  stdin: {
    resolveDir: process.cwd(),
    loader: 'tsx',
    contents: `
      import React, {useState} from 'react';
      import {createRoot} from 'react-dom/client';
      import i18n from 'i18next';
      import {initReactI18next} from 'react-i18next';
      import {useChatSessions} from './src/hooks/use-chat-sessions';
      await i18n.use(initReactI18next).init({lng:'en', resources:{en:{translation:{
        chat:{
          sessionConcurrentConflict:'CONCURRENT_CONFLICT',
          sessionSaveBlocked:'SAVE_BLOCKED',
          sessionRecoveryBlocked:'RECOVERY_BLOCKED',
          sessionRestoreFailed:'RESTORE_FAILED'
        }
      }}}});
      const noop=()=>{};
      const initial={chats:[],activeChatId:''};
      function Fixture(){
        const [error,setError]=useState('');
        const sessions=useChatSessions({endpoint:location.origin,activeView:'chat',runtimeConnected:true,
          projectPrefsReady:true,projectPaths:[],customProjectPaths:[],activeProjectPath:'',
          setActiveProjectPath:noop,setActiveView:noop,setError,expandProjectGroup:noop,initialChatState:initial});
        window.testApi={sessions};
        return <pre id="state">{JSON.stringify({error,storageError:sessions.chatStorageError,blocked:sessions.chatPersistenceBlocked,title:sessions.chats[0]?.title || ''})}</pre>;
      }
      createRoot(document.getElementById('root')).render(<Fixture/>);
    `,
  },
  bundle: true,
  write: false,
  format: 'esm',
  jsx: 'automatic',
  define: {'process.env.NODE_ENV': '"test"'},
});

const localChat = {
  id:'chat', sessionId:'session', title:'initial', projectPath:'', projectType:'general', revision:0,
  createdAt:'2026-01-01T00:00:00Z', updatedAt:'2026-01-01T00:00:00Z',
  items:[{id:'u1',type:'user',text:'initial'}],
};
let remoteChat = structuredClone(localChat);
let remoteVersion = 'a'.repeat(64);
let remoteChanged = false;
const persistedCopies = new Map();
const shapeOf = chat => Object.fromEntries(Object.keys(chat).filter(key => key !== 'items').map(key => [key, true]));
const digestOf = () => 'c'.repeat(64);
const server = createServer(async (req, res) => {
  if (req.url?.startsWith('/api/app/chats')) {
    res.setHeader('Content-Type', 'application/json');
    if (req.method === 'POST') {
      let raw = '';
      for await (const chunk of req) raw += chunk;
      const body = JSON.parse(raw);
      if (!body.chat) {
        res.statusCode = 500;
        res.end(JSON.stringify({detail:'fixture expects a full new recovery copy'}));
        return;
      }
      persistedCopies.set(body.chat.id, structuredClone(body.chat));
      res.end(JSON.stringify({ok:true,count:1,sourceRevisions:[{storeId:'chat.app',scope:'app',exists:true,digest:digestOf(),status:'ok'}],
        chatDigests:{[body.chat.id]:digestOf()},chatMetadataShapes:{[body.chat.id]:shapeOf(body.chat)}}));
      return;
    }
    const url = new URL(req.url, 'http://127.0.0.1');
    const chatId = url.searchParams.get('chatId');
    const chat = chatId ? (chatId === 'chat' ? (remoteChanged ? remoteChat : localChat) : persistedCopies.get(chatId)) : null;
    const source = {storeId:'chat.app',scope:'app',exists:true,digest:remoteVersion,status:'ok'};
    if (url.searchParams.get('catalog') === '1') {
      const entries = [remoteChanged ? remoteChat : localChat, ...persistedCopies.values()].map(({items, ...metadata}) =>
        ({...metadata,sourceProjectPath:'',sourceStoreId:'chat.app'}));
      res.end(JSON.stringify({ok:true,entries,sources:[source],recoveries:[],writeBlocked:false,pendingChatIds:[]}));
      return;
    }
    if (!chat) { res.statusCode=404; res.end(JSON.stringify({detail:'fixture chat not found'})); return; }
    res.end(JSON.stringify({ok:true,chats:[chat],itemOrder:chat.items.map(item=>item.id),count:1,sources:[source],sourceRevision:source,hasOlder:false,nextBefore:null,
      chatDigests:{[chat.id]:chat.id==='chat'?remoteVersion:digestOf()},chatMetadataShapes:{[chat.id]:shapeOf(chat)}}));
    return;
  }
  if (req.url === '/fixture.js') {
    res.setHeader('Content-Type', 'text/javascript');
    res.end(bundle.outputFiles[0].text);
    return;
  }
  res.end('<div id="root"></div><script type="module" src="/fixture.js"></script>');
});

await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
let browser;
try {
  browser = await chromium.launch({headless:true, channel:process.env.VRCFORGE_BROWSER_CHANNEL || 'msedge'});
  const page = await browser.newPage();
  const origin = `http://127.0.0.1:${server.address().port}`;
  await page.route('**/*', (route) => route.request().url().startsWith(origin) ? route.continue() : route.abort());
  await page.goto(origin);
  await page.waitForFunction(() => window.testApi?.sessions?.chatStorageReady);
  await page.evaluate(() => window.testApi.sessions.loadChatOwner('chat'));
  await page.waitForFunction(() => window.testApi?.sessions?.chats.length === 1);
  await page.evaluate(() => window.testApi.sessions.updateChat('chat', (chat) => ({...chat, title:'local dirty'})));
  remoteChat = {...remoteChat, title:'remote dirty'};
  remoteVersion = 'b'.repeat(64);
  remoteChanged = true;
  await page.evaluate(() => window.testApi.sessions.notifyChatStorageChanged());
  await page.waitForFunction(() => window.testApi.sessions.chatPersistenceBlocked === true);
  await page.waitForFunction(() => document.querySelector('#state')?.textContent.includes('CONCURRENT_CONFLICT'));
  await page.waitForTimeout(1000);
  const state = await page.evaluate(() => JSON.parse(document.querySelector('#state').textContent));
  assert.equal(state.blocked, true, 'conflict remains persistence-blocked');
  assert.equal(state.title, 'local dirty', 'local dirty chat remains visible');
  assert.equal(state.storageError?.kind, 'conflict', 'the hook retains ownership of the unresolved conflict');
  assert.equal(state.storageError?.message, 'CONCURRENT_CONFLICT', 'autosave failure must not overwrite conflict reason');
  assert.equal(state.error, '', 'chat conflict state does not occupy the unrelated App error slot');
  assert.equal(await page.evaluate(() => window.testApi.sessions.resolveChatStorageConflict()), true,
    'explicit conflict resolution persists both versions');
  const catalog = await page.evaluate(async () => (await (await fetch('/api/app/chats?catalog=1')).json()).entries);
  assert.equal(catalog.length, 2, 'server catalog retains the remote chat and the local recovery copy');
  const versions = await page.evaluate(async entries => Promise.all(entries.map(async entry => {
    const query = new URLSearchParams({chatId:entry.id,full:'1'});
    const payload = await (await fetch(`/api/app/chats?${query}`)).json();
    return payload.chats[0];
  })), catalog);
  assert.equal(versions.find(chat => chat.id === 'chat')?.title, 'remote dirty', 'remote revision reads back under its original ID');
  assert.ok(versions.find(chat => chat.id !== 'chat')?.title.startsWith('local dirty'),
    'local revision reads back as a separate persisted chat');
  console.log('PASS conflict resolution preserves both local and remote versions on server readback');
} finally {
  await browser?.close();
  server.closeAllConnections();
  await new Promise((resolve) => server.close(resolve));
}
