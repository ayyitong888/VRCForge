import assert from 'node:assert/strict';
import { build } from 'esbuild';
import { createServer } from 'node:http';
import { chromium } from 'playwright';

// Keep the actual Tauri deep-link guest bindings: only the native IPC/event
// transport is replaced, so cold-start and running-instance APIs are exercised.
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: 'tsx', contents: `
    import React, {useState} from 'react';
    import {createRoot} from 'react-dom/client';
    import {useDeepLinkNavigation} from './src/app/navigation/use-deep-link-navigation';
    import {useComposerDraft} from './src/hooks/use-composer-draft';
    import {parseVrcforgeDeepLink, chatDeepLink} from './src/lib/chat-deep-link';
    window.parseLink = parseVrcforgeDeepLink;
    window.makeLink = chatDeepLink;
    const project = 'D:/Fixtures/已登记 工程';
    const makeNew = (scope, prompt, from) => 'vrcforge://new?' + new URLSearchParams({project:scope,prompt,from});
    const prompt = '继续比较 A & B\\n保留 + 号';
    window.fixture = {current:[makeNew('registered-id', prompt, 'cold')], opens:[], drafts:[], forks:[], notices:[], sends:0, reads:0, cleanups:0};
    window.makeNew = makeNew;
    const chats = ['cold', 'running', 'racing', 'chat space'];
    function Harness() {
      const [ready, setReady] = useState(false);
      const [active, setActive] = useState({id:'',path:''});
      const composer = useComposerDraft(active.id, active.path, true);
      window.ready = setReady;
      const {anchor,openLink} = useDeepLinkNavigation({
        ready, projects:[{projectId:'registered-id',name:'已登记 工程',path:project,projectType:'general',sources:['custom']},
          {name:'发现但未登记',path:'D:/Fixtures/Other',sources:['running-unity']}],
        isKnownChat: id => chats.includes(id),
        openChat: async id => {
          if (!chats.includes(id)) return false;
          window.fixture.opens.push(id);
          setActive({id,path:''});
          return true;
        },
        forkChat: async (id, messageId) => {
          window.fixture.forks.push([id,messageId]);
          const draftId = 'fork-' + window.fixture.forks.length;
          composer.seedLinkedConversationDraft(draftId,messageId ? '提示原话，等待人工发送' : '');
          setActive({id:draftId,path:''});
        },
        createLinkedDraft: (path,type) => {
          const id = 'draft-' + (window.fixture.drafts.length + 1);
          window.fixture.drafts.push({id,path,type});
          setActive({id,path});
          return id;
        },
        markLinkedDraft: id => { window.fixture.viewOnly = id; },
        seedLinkedConversationDraft: composer.seedLinkedConversationDraft,
        onLinkedDraft: (id,path,from) => { window.fixture.drafts.find(d => d.id === id).from = from; },
        notify: message => window.fixture.notices.push(message),
      });
      window.openLocal = openLink;
      return <form id="mounted" data-chat={active.id} data-anchor={anchor?.messageId} onSubmit={e => { e.preventDefault(); window.fixture.sends++; }}>
        <textarea value={composer.input} onChange={e=>composer.setInput(e.currentTarget.value)} /><button type="submit">Send</button>
      </form>;
    }
    const root = createRoot(document.getElementById('root'));
    window.unmount = () => root.render(null);
    window.mount = () => root.render(<Harness/>);
    window.mount();
  ` },
  bundle: true, write: false, format: 'iife', platform: 'browser', jsx: 'automatic',
  plugins: [{ name: 'native-transport', setup(b) {
    b.onResolve({ filter: /api\/http$/ }, a => a.importer.endsWith('use-chat-deep-links.ts') ? { path:'desktop', namespace:'fixture' } : undefined);
    b.onResolve({ filter: /^@tauri-apps\/api\/(core|event)$/ }, a => ({ path:a.path.endsWith('core')?'core':'event', namespace:'fixture' }));
    b.onLoad({ filter: /.*/, namespace:'fixture' }, a => ({ loader:'js', contents: a.path==='desktop'
      ? 'export const hasTauriInternals=()=>true;'
      : a.path==='core'
        ? `export const invoke=async command=>{if(command!=='plugin:deep-link|get_current')throw Error(command);return new Promise(resolve=>{window.resolveCurrent=()=>resolve(window.fixture.current);window.fixture.reads++;});};`
        : `export const listen=async(name,callback)=>{if(name!=='deep-link://new-url')throw Error(name);window.deliver=urls=>callback({payload:urls});return()=>{window.fixture.cleanups++;window.deliver=()=>{};};};`
    }));
  }}],
});
const server = createServer((_q,r) => {r.setHeader('Content-Type','text/html');r.end(`<div id="root"></div><script>${bundle.outputFiles[0].text.replaceAll('</script','<\\/script')}</script>`);});
let browser;
try {
  await new Promise(resolve => server.listen(0,'127.0.0.1',resolve));
  browser = await chromium.launch({headless:true,channel:'msedge'});
  const page = await browser.newPage();
  const errors = [];
  page.on('pageerror',error=>errors.push(error.message));
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.locator('#mounted').waitFor({state:'attached'});
  await page.waitForFunction(()=>window.fixture.reads===1);
  await page.evaluate(()=>window.resolveCurrent());
  assert.deepEqual(await page.evaluate(()=>window.fixture.drafts),[],'startup navigation waits for chat hydration');
  await page.evaluate(()=>window.ready(true));
  const draft = page.locator('textarea');
  await page.waitForFunction(()=>window.fixture.drafts.length===1);
  assert.equal(await page.evaluate(()=>window.fixture.viewOnly),'draft-1');
  assert.deepEqual(await page.evaluate(()=>window.fixture.drafts[0]),{id:'draft-1',path:'D:/Fixtures/已登记 工程',type:'general',from:'cold'});
  assert.equal(await draft.inputValue(), '继续比较 A & B\n保留 + 号');

  await page.evaluate(()=>window.deliver(['vrcforge://chat/running?msg=%E6%B6%88%E6%81%AF%20%26%201']));
  await page.waitForFunction(()=>document.querySelector('#mounted').dataset.anchor==='消息 & 1');
  assert.deepEqual(await page.evaluate(()=>window.fixture.opens),['running']);
  await page.evaluate(()=>window.deliver(['vrcforge://chat/unknown','vrcforge://chat/chat%20space']));
  await page.waitForFunction(()=>window.fixture.opens.length===2);
  assert.deepEqual(await page.evaluate(()=>window.fixture.notices),['chat.linkTargetMissing']);

  await page.evaluate(()=>window.openLocal(window.makeNew('D:/Fixtures/Other','未登记 & 中文','unknown')));
  await page.waitForFunction(()=>window.fixture.drafts.length===2);
  assert.deepEqual(await page.evaluate(()=>window.fixture.drafts[1]),{id:'draft-2',path:'',type:'general',from:undefined});
  assert.equal(await draft.inputValue(),'未登记 & 中文');
  assert.deepEqual(await page.evaluate(()=>window.fixture.notices),['chat.linkTargetMissing','chat.linkProjectUnavailable']);
  await page.evaluate(()=>window.deliver(['vrcforge://fork/running?at=user%20%E6%B6%88%E6%81%AF']));
  await page.waitForFunction(()=>window.fixture.forks.length===1);
  assert.deepEqual(await page.evaluate(()=>window.fixture.forks),[['running','user 消息']]);
  assert.equal(await draft.inputValue(),'提示原话，等待人工发送');

  const invalid=['https://chat/cold','vrcforge://chat/cold?command=write','vrcforge://chat/cold#run','vrcforge://chat/a/b','vrcforge://chat/%2Fetc','vrcforge://chat/%5Cfile','vrcforge://chat/%00','vrcforge://chat/%zz','vrcforge://user@chat/cold','vrcforge://chat/..','vrcforge://fork/running?at=','vrcforge://new?prompt=a&prompt=b'];
  assert.deepEqual(await page.evaluate(values=>values.map(window.parseLink),invalid),invalid.map(()=>null));
  assert.equal(await page.evaluate(()=>window.makeLink("試験 (2)")), "vrcforge://chat/%E8%A9%A6%E9%A8%93%20%282%29");
  await page.evaluate(()=>window.ready(false));
  await page.evaluate(()=>window.deliver(['vrcforge://chat/racing']));
  await page.evaluate(()=>window.deliver(['vrcforge://chat/cold']));
  assert.deepEqual(await page.evaluate(()=>window.fixture.opens),['running','chat space']);
  await page.evaluate(()=>window.ready(true));
  await page.waitForFunction(()=>window.fixture.opens.length===4);
  assert.deepEqual(await page.evaluate(()=>window.fixture.opens),['running','chat space','racing','cold']);
  assert.equal(await page.evaluate(()=>window.fixture.sends),0,'no cold, warm, Markdown or fork navigation submits a message');
  assert.equal(await page.evaluate(()=>window.fixture.reads),1,'rehydration never replays the previous native URL');
  await page.evaluate(()=>window.unmount());
  await page.waitForFunction(()=>window.fixture.cleanups===1);
  await page.evaluate(()=>{window.fixture.current=['vrcforge://chat/cold'];window.mount();});
  await page.waitForFunction(()=>window.fixture.reads===2);
  await page.evaluate(()=>{window.deliver(['vrcforge://chat/running']);window.resolveCurrent();window.ready(true);});
  await page.waitForFunction(()=>window.fixture.opens.length===5);
  assert.deepEqual(await page.evaluate(()=>window.fixture.opens),['running','chat space','racing','cold','running'],'stale startup read cannot replace a newly delivered link');
  await page.evaluate(()=>window.unmount());
  await page.waitForFunction(()=>window.fixture.cleanups===2);
  assert.deepEqual(errors,[]);
  console.log('PASS deep links: cold start, hydration, warm delivery, missing chat, URL validation, startup race, listener cleanup');
} finally {
  await browser?.close();
  await new Promise(resolve=>server.close(resolve));
}
