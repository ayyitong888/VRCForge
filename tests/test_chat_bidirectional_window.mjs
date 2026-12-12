import assert from "node:assert/strict";
import { createServer } from "node:http";
import { build } from "esbuild";
import { readFile } from "node:fs/promises";
import { chromium } from "playwright";

const available = Array.from({ length: 144 }, (_, index) => ({
  type: "user", id: String(index), text: "message " + index,
}));
const requests = [];
const userBody = process.env.VRCFORGE_LONG_MESSAGE_FILE
  ? await readFile(process.env.VRCFORGE_LONG_MESSAGE_FILE, "utf8")
  : "## User input\n\n" + "An ordinary user paragraph.\n\n".repeat(600);
const agentBody = "## Agent reply\n\n" + "An ordinary response paragraph. ".repeat(2600) + "END_OF_MESSAGE";

const source = {
  storeId: "app", scope: "app", exists: true, digest: "a".repeat(64), status: "ok",
};
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
import React, { useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { useChatHistoryPages } from "./src/hooks/use-chat-history-pages";
import { useConversationScroll } from "./src/hooks/use-conversation-scroll";
import { initializeI18n } from "./src/i18n";
import { ConversationCard } from "./src/components/chat/conversation-card";
import { ChatTranscriptViewport } from "./src/components/chat/chat-transcript-viewport";
import { conversationItemText } from "./src/lib/conversation-utils";
function LongMessages() {
  const [scroller,setScroller]=useState(null);
  const user={type:"user",id:"source",text:${JSON.stringify(userBody)}};
  const body=${JSON.stringify(agentBody)};
  const agent={type:"agent",id:"answer",response:{plan:{publicMessages:[{id:"final",phase:"final_answer",text:body}],nextStep:"done"}}};
  const copy=async item=>{await navigator.clipboard.writeText(conversationItemText(item,k=>k));return true;};
  const rows=[user,agent].map(item=>({key:item.id,messageIds:[item.id],element:<div id={item.id}><ConversationCard item={item} onCopyItem={copy}/></div>}));
  rows.push({key:"filler",messageIds:[],element:<div style={{height:2000}}/>});
  return <main ref={setScroller} data-chat-history-scroll style={{height:280,overflow:"auto"}}>
    {scroller && <ChatTranscriptViewport rows={rows} scroller={scroller}/>}
  </main>;
}
function Fixture() {
  const [id,setId] = useState("one");
  const [version,revision] = useState(0);
  const [settings, setSettings] = useState(false);
  window.settings = setSettings;
  const viewport = useRef(null);
  const page = useChatHistoryPages(location.origin, settings ? "" : id, "", null, String(version), true, true, console.error);
  const endRef = useRef(null);
  const [scroller,setScroller]=useState(null);
  const scroll = useConversationScroll({chatKey: id, endRef, loadOlder: page.hasOlder ? page.loadOlder : undefined,
    loadNewer: page.hasNewer ? page.loadNewer : undefined, loadLatest: page.loadLatest, rememberAnchor:page.rememberAnchor,
    pageCommit:page.pageCommit, scrollToMessage: id => viewport.current?.scrollToMessage(id)});
  const items = page.chat?.items ?? [];
  window.actions = page.visibleActionIds;
  window.read = () => items.map(item => Number(item.id));
  window.change = setId;
  window.refresh = () => revision(n=>n+1);
  window.latest = scroll.scrollToBottom;
  const rows=items.map(item=>({key:item.id,messageIds:[item.id],element:<div data-conversation-item-id={item.id}
      style={{height:60+(Number(item.id)%4)*10}}>{item.text}</div>}));
  if (settings || !items.length) return null;
  return <main ref={setScroller} data-chat-history-scroll style={{height:250,overflow:"auto"}}
    onScroll={e=>scroll.onScroll(e.currentTarget)}><section>
    {scroller && <ChatTranscriptViewport ref={viewport} key={id} rows={rows} scroller={scroller}/>}
    <div ref={endRef}/></section></main>;
}
void initializeI18n().then(()=>createRoot(document.getElementById("root")).render(location.search ? <LongMessages/> : <Fixture/>));
` },
  bundle: true, format: "esm", jsx: "automatic", write: false,
});
const server = createServer((request,response) => {
  const url = new URL(request.url,"http://127.0.0.1");
  if (url.pathname === "/fixture.js") {
    response.setHeader("Content-Type","text/javascript");
    response.end(bundle.outputFiles[0].text);
  } else if (url.pathname === "/api/app/chats") {
    const chatId = url.searchParams.get("chatId");
    const cursor = JSON.parse(url.searchParams.get("before"));
    const anchor = cursor && Number(cursor[1]);
    let start = cursor?.[2] === "after" ? anchor + 1 : Math.max(0, (cursor ? anchor : available.length) - 12);
    if (cursor?.[2] === "around") start = Math.max(0,anchor - 5);
    const items = available.slice(start,start+12);
    requests.push({chatId,start});
    response.setHeader("Content-Type","application/json");
    response.end(JSON.stringify({ok:true, chats:[{id:chatId,items, projectPath:"", sessionId:"s", title:"fixture"}],
      sourceRevision:source, lastActionable:{editableUser:available.at(-1).id,retry:available.at(-1).id}, hasOlder:start>0, nextBefore:start>0 ? JSON.stringify([chatId,String(start)]) : null,
      nextAfter:start + items.length < available.length ? JSON.stringify([chatId,items.at(-1).id,"after"]) : null }));
  } else {
    response.end('<div id="root"></div><script type="module" src="/fixture.js"></script>');
  }
});
await new Promise(resolve=>server.listen(0,"127.0.0.1",resolve));
let browser;
try {
  browser = await chromium.launch({headless:true,channel:"msedge"});
  const page = await browser.newPage();
  // Keep this test's clipboard isolated from the workstation clipboard.
  await page.addInitScript(() => {
    let copied;
    Object.defineProperty(navigator,"clipboard",{value:{
      writeText:async text=>{copied=text}, readText:async()=>copied,
    }});
  });
  page.on("pageerror",error=>console.error(error.message));
  const started=performance.now();
  await page.goto("http://127.0.0.1:"+server.address().port);
  await page.waitForFunction(()=>window.read?.().length===12);
  const coldMs=Math.round(performance.now()-started);
  const history=page.locator("main");
  const read=()=>page.evaluate(()=>window.read());
  const costs=[];
  for(let i=0;i<6;i++) {
    const old=await read();
    const start=performance.now();
    await history.evaluate(el=>el.scrollTop=0);
    await page.waitForFunction(first=>window.read()[0]<first,old[0]);
    assert.deepEqual(await history.evaluate((el,id)=> {
      const row=el.querySelector('[data-conversation-item-id="'+id+'"]');
      return Math.round(row.getBoundingClientRect().top-el.getBoundingClientRect().top);
    },old[0]),0,"prepending preserves the first visible row at its previous position");
    costs.push(Math.round(performance.now()-start));
  }
  const historical=await read();
  console.log(JSON.stringify({coldMs,olderMs:costs,retained:historical.length,start:historical[0],end:historical.at(-1)}));
  assert.ok(historical.length<=36 && historical.at(-1)<143,"the retained window moves away from the latest messages");
  assert.ok(await history.locator("[data-conversation-item-id]").count() < historical.length,
    "only the Virtuoso viewport renders message bodies from the bounded history window");
  assert.deepEqual(await page.evaluate(()=>window.actions),{editableUser:"143",retry:"143"},"edit/retry keep their true latest target while reading history");
  available.push({type:"user",id:"144",text:"new while reading"});
  await page.evaluate(()=>window.refresh());
  await page.waitForTimeout(100);
  assert.equal((await read()).includes(144),false,"new content does not pull a history reader to the tail");
  const before = (await read()).at(-1);
  await history.evaluate(el=>el.scrollTop=el.scrollHeight);
  await page.waitForFunction(last=>window.read().at(-1)>last,before);
  await page.evaluate(()=>window.latest());
  await page.waitForFunction(()=>window.read().at(-1)===144);
  let calls=requests.length;
  await page.evaluate(()=>window.change("two"));
  await page.waitForFunction(()=>window.read().length>0);
  await page.waitForTimeout(80);
  await page.evaluate(()=>window.change("one"));
  await page.waitForFunction(()=>window.read().at(-1)===144);
  assert.equal(requests.slice(calls).filter(q=>q.chatId==="one").length,0,"warm return reuses the latest page");
  // Remount the actual bounded list after a scroll larger than its overscan.
  // The saved pixel position in a 36-row window is meaningless in an around page.
  {
    const old = await read();
    await history.evaluate(el => el.scrollTop = 170);
    await page.waitForTimeout(100);
    const text = history.locator('[data-conversation-item-id="' + old[3] + '"]');
    const box = await text.boundingBox();
    await page.mouse.move(box.x + 1, box.y + 8);
    await page.mouse.down();
    await page.mouse.move(box.x + 120, box.y + 8, {steps: 8});
    await page.mouse.up();
    assert.equal(await page.evaluate(() => getSelection().toString()), "message " + old[3]);
    await history.evaluate(el => el.scrollTop = 0);
    await page.waitForFunction(first => window.read()[0] < first, old[0]);
    await page.waitForTimeout(180);
    assert.equal(await page.evaluate(() => getSelection().toString()), "message " + old[3],
      "prepending keeps the browser selection in the shared row");
    assert.equal(await history.evaluate((el, id) => Math.round(
      el.querySelector('[data-conversation-item-id="' + id + '"]').getBoundingClientRect().top - el.getBoundingClientRect().top
    ), old[0]), 0, "measuring variable-height rows must not move the selected page");
  }
  for (let i = 0; i < 2; i++) {
    const first = (await read())[0];
    await history.evaluate(el => el.scrollTop = 0);
    await page.waitForFunction(first => window.read()[0] < first, first);
    await page.waitForTimeout(100);
  }
  const visible = () => history.evaluate(el => {
    const top = el.getBoundingClientRect().top;
    const row = [...el.querySelectorAll("[data-conversation-item-id]")].find(r =>
      r.getBoundingClientRect().bottom > top && r.getBoundingClientRect().top < top + el.clientHeight);
    return row && [row.dataset.conversationItemId, Math.round(row.getBoundingClientRect().top - top)];
  });
  await history.evaluate(el => el.scrollTop = 1820);
  await page.waitForTimeout(150);
  await history.evaluate(el => el.scrollTop = 380);
  await page.waitForTimeout(150);
  const reading = await visible();
  assert.ok(reading && Number(reading[0]) < 133);
  await history.evaluate(el => {
    const row = el.querySelector("[data-conversation-item-id]");
    row.style.height = (row.offsetHeight + 92) + "px";
  });
  await page.waitForTimeout(180);
  assert.deepEqual(await visible(), reading, "late growth above an unpinned reader preserves the visible row and offset");
  await history.evaluate(el => el.style.display = "none");
  await page.waitForTimeout(120);
  await history.evaluate(el => el.style.display = "");
  await page.waitForTimeout(180);
  assert.deepEqual(await visible(), reading, "zero-size layout cannot overwrite the reading anchor");
  await page.evaluate(() => window.settings(true));
  await history.waitFor({state:"detached"});
  await page.evaluate(() => window.settings(false));
  await history.waitFor();
  await page.waitForTimeout(180);
  assert.deepEqual(await visible(), reading, "return from settings restores the same message and offset after repaging");
  await page.evaluate(() => window.change("two"));
  await page.waitForFunction(() => window.read().length > 0);
  await page.evaluate(() => window.change("one"));
  await page.waitForTimeout(180);
  assert.deepEqual(await visible(), reading, "switching chats retains the old reading position");
  await page.evaluate(() => window.latest());
  await page.waitForFunction(()=>window.read().at(-1)===144);
  calls=requests.length;
  await page.clock.install();
  await page.evaluate(()=>window.change("two"));
  await page.clock.fastForward(42_000);
  await page.evaluate(()=>window.change("one"));
  await page.waitForFunction(()=>window.read().at(-1)===144);
  await page.clock.fastForward(25_000);
  assert.equal(requests.slice(calls).filter(q=>q.chatId==="one").length,0,"re-entering cancels the first leave timer");
  await page.evaluate(()=>window.change("two"));
  await page.waitForTimeout(20);
  await page.clock.fastForward(60_001);
  await page.evaluate(()=>window.change("one"));
  await page.waitForFunction(()=>window.read().at(-1)===144);
  assert.equal(requests.slice(calls).filter(q=>q.chatId==="one").length,1,"the second full absence expires the tail");
  await page.goto("http://127.0.0.1:"+server.address().port+"/?large");
  const user=page.locator("#source"), agent=page.locator("#answer");
  const disclosure=user.locator("details[data-user-message-disclosure]");
  await disclosure.waitFor({timeout:4000});
  assert.equal(await user.locator("[data-testid^=chat-markdown]").count(),0,"an unopened long input owns no Markdown tree");
  await user.locator("button[data-app-tooltip]").last().click();
  assert.ok(await page.evaluate(()=>navigator.clipboard.readText()) === userBody,"copy retains the complete original user input");
  await disclosure.locator("summary").click();
  await user.locator("[data-testid^=chat-markdown]").waitFor();
  await disclosure.locator("summary").click();
  await user.locator("[data-testid^=chat-markdown]").waitFor({state:"detached"});
  await agent.locator("details[data-chat-large-markdown] summary").click();
  await agent.getByText("END_OF_MESSAGE",{exact:false}).last().waitFor();
  await agent.locator("button[data-app-tooltip]").last().click();
  assert.ok(await page.evaluate(()=>navigator.clipboard.readText()) === agentBody,"copy retains the complete agent reply");
  await page.locator("main").evaluate(el=>el.scrollTop=el.scrollHeight);
  await agent.locator("[data-vrcforge-turn-card]").waitFor({state:"detached"});
  await user.locator("details[data-user-message-disclosure]").waitFor({state:"detached"});
  console.log("Real card copy/disclosure:",userBody.length,"user characters and",agentBody.length,"agent characters; both trees unmounted");
  console.log("PASS bidirectional variable-height history, anchor, live append, jump to latest and warm return");
} finally {
  await browser?.close();
  await new Promise(resolve=>server.close(resolve));
}
