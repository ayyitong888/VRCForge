import assert from "node:assert/strict";
import { createServer } from "node:http";
import { build } from "esbuild";
import { readFile } from "node:fs/promises";
import { chromium } from "playwright";

const available = Array.from({ length: 144 }, (_, index) => ({
  type: "user", id: String(index), text: "message " + index,
}));
const requests = [];
let delayedPage;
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
import { ChatHistoryViewport } from "./src/components/chat/chat-history-viewport";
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
  const [id,setId] = useState(location.search === "?short" ? "short" : "one");
  const [version,revision] = useState(0);
  const [settings, setSettings] = useState(false);
  const [heights, setHeights] = useState({});
  window.settings = setSettings;
  window.setHeights = setHeights;
  const viewport = useRef(null);
  const [link,setLink] = useState();
  window.link = setLink;
  const page = useChatHistoryPages(location.origin, settings ? "" : id, "", null, String(version), true, true, console.error,link?.messageId);
  const endRef = useRef(null);
  const scroll = useConversationScroll({chatKey: id, endRef, onReaderInput:link && page.pending ? ()=>setLink(undefined) : undefined,
    loadOlder: page.hasOlder ? page.loadOlder : undefined,
    loadNewer: page.hasNewer ? page.loadNewer : undefined, loadLatest: page.loadLatest, rememberAnchor:page.rememberAnchor,
    pageCommit:page.pageCommit, scrollToMessage: (...args) => viewport.current?.scrollToMessage(...args)});
  const items = page.chat?.items ?? [];
  window.actions = page.visibleActionIds;
  window.read = () => items.map(item => Number(item.id));
  window.change = setId;
  window.refresh = () => revision(n=>n+1);
  window.latest = scroll.scrollToBottom;
  const rows=items.map(item=>({key:item.id,messageIds:[item.id],element:<div data-conversation-item-id={item.id}
      style={{height:heights[item.id] ?? (id==="short" ? ({35:156,37:160,38:160,39:213}[item.id] ?? 120) : 60+(Number(item.id)%4)*10)}}>{item.text}</div>}));
  if (settings || !items.length) return null;
  return <><style>{'[data-chat-history-scroll]{height:'+(id==='short'?652:250)+'px;overflow:auto}'}</style>
    <ChatHistoryViewport deepLinkAnchor={page.pending ? undefined : link} onBeginReading={scroll.beginReading} scopeKey={id} rows={rows} markers={[]} conversationViewportRef={viewport}
      conversationEndRef={endRef} onConversationScroll={scroll.onScroll} onRevealConversationItem={scroll.revealItem}
      showScrollToBottom={!scroll.pinned} onScrollToBottom={scroll.scrollToBottom}/></>;
}
void initializeI18n().then(()=>createRoot(document.getElementById("root")).render(location.search === "?large" ? <LongMessages/> : <Fixture/>));
` },
  bundle: true, format: "esm", jsx: "automatic", write: false,
});
const server = createServer(async (request,response) => {
  const url = new URL(request.url,"http://127.0.0.1");
  if (url.pathname === "/fixture.js") {
    response.setHeader("Content-Type","text/javascript");
    response.end(bundle.outputFiles[0].text);
  } else if (url.pathname === "/api/app/chats") {
    const chatId = url.searchParams.get("chatId");
    const pageLimit = chatId === "small-pages" ? 4 : 12;
    const cursor = JSON.parse(url.searchParams.get("before"));
    const anchor = cursor && Number(cursor[1]);
    let start = cursor?.[2] === "after" ? anchor + 1 : Math.max(0, (cursor ? anchor : available.length) - pageLimit);
    if (cursor?.[2] === "around") start = Math.max(0,anchor - 5);
    let end = start + pageLimit;
    if (chatId === "short" && !cursor?.[2]) {
      end = anchor ?? 40;
      start = ({40:39,39:37,37:36,36:34})[end] ?? Math.max(0,end-12);
    }
    const items = available.slice(start,end);
    requests.push({chatId,start,count:items.length,direction:cursor?.[2] ?? "before"});
    if (chatId==="short" && cursor?.[2]==="after") await new Promise(resolve=>setTimeout(resolve,500));
    if (delayedPage) {
      delayedPage.requested.resolve(cursor);
      await delayedPage.release.promise;
    }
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
  browser = await chromium.launch({headless:true,channel:"msedge",ignoreDefaultArgs:["--hide-scrollbars"]});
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
  const history=page.locator("[data-chat-history-scroll]");
  const read=()=>page.evaluate(()=>window.read());
  // Measure in transcript coordinates so eviction at either end cannot hide a jump.
  const sample = () => history.evaluate(el => {
    const top = el.getBoundingClientRect().top;
    const rows = [...el.querySelectorAll("[data-conversation-item-id]")].flatMap(row => {
      const rect = row.getBoundingClientRect();
      return rect.bottom > top && rect.top < top + el.clientHeight
        ? [[Number(row.dataset.conversationItemId), Math.round(rect.top - top)]] : [];
    });
    return { rows, ids: window.read(), top:el.scrollTop, bottom:el.scrollHeight-el.clientHeight-el.scrollTop };
  });
  // Byte-limited archives may form three pages with only four visible messages.
  await page.goto("http://127.0.0.1:"+server.address().port+"/?short");
  await history.hover();
  const shortRequests = () => requests.filter(q=>q.chatId==="short");
  await page.mouse.wheel(0,-120);
  await page.waitForFunction(()=>window.read()[0]<=37,null,{timeout:2000});
  await page.waitForTimeout(150);
  const filled = (await read())[0]===36;
  if (!filled) await page.mouse.wheel(0,-120);
  await page.waitForTimeout(150);
  assert.deepEqual(shortRequests().slice(0,3).map(q=>q.count),[1,2,1]);
  const short = await sample();
  assert.equal(short.top+short.bottom,1);
  await history.evaluate(el=>{
    window.frames=[];
    const record=()=>{
      const row=el.querySelector('[data-conversation-item-id="36"]');
      const y=row && Math.round(row.getBoundingClientRect().top-el.getBoundingClientRect().top);
      window.frames.push([el.scrollTop,y,window.read().at(-1)]);
      window.recording=requestAnimationFrame(record);
    };
    record();
  });
  await page.mouse.wheel(0,-120);
  await page.waitForTimeout(650);
  const frames=await page.evaluate(()=>{cancelAnimationFrame(window.recording);return window.frames;});
  console.log("up only",short,shortRequests(),frames.filter((f,i)=>!i||String(f)!==String(frames[i-1])));
  assert.ok(shortRequests().every(q=>q.direction==="before"),"prepend compensation must not request a newer page");
  assert.ok(frames.every(([,y,last])=>y!==null && Math.abs(y)<=2 && last===39),"retain visible rows through every frame of a variable-height prepend");
  assert.ok(filled,"one gesture loads underfilled pages until the viewport can scroll");
  assert.ok((await sample()).top>=239);
  await page.mouse.wheel(0,120);
  await page.waitForFunction(()=>window.read().at(-1)>39,null,{timeout:2000});
  assert.equal(shortRequests().at(-1).direction,"after","a real reversal loads newer history");
  await page.goto("http://127.0.0.1:"+server.address().port);
  await page.waitForFunction(()=>window.read?.().length===12);
  const offsets = [0];
  for (let i=0; i<available.length; i++) offsets.push(offsets[i]+60+i%4*10);
  const position = state => {
    assert.ok(state.rows.length, JSON.stringify(state));
    const [first, y] = state.rows[0];
    const x = offsets[first]-y;
    const expected = available.flatMap((_,i) =>
      offsets[i+1]>x && offsets[i]<x+250 ? [[i,offsets[i]-x]] : []);
    assert.deepEqual(state.rows, expected);
    assert.ok(state.ids.length<=36);
    return x;
  };
  await history.hover();
  await page.waitForTimeout(150);
  const tail = offsets.at(-1)-250;
  // Content may grow after wheel intent but before Chromium delivers its first scroll.
  const initial = await sample();
  await history.evaluate(el => {
    el.dispatchEvent(new WheelEvent("wheel", { deltaY: -80, bubbles: true }));
    el.firstElementChild.lastElementChild.style.height = "140px";
  });
  await page.waitForTimeout(80);
  assert.equal(position(await sample()), position(initial), "the first upward wheel detaches before a tail resize");
  await history.evaluate(el => { el.firstElementChild.lastElementChild.style.height = ""; });
  await page.evaluate(() => window.latest());
  await page.waitForTimeout(80);
  async function travel(step, target) {
    let state = await sample();
    const direction = Math.sign(step);
    for (let i=0; i<200; i++) {
      const x = position(state);
      if (direction*(target-x)<=0) {
        console.log("wheel",step,i,x);
        return;
      }
      await page.mouse.wheel(0,step);
      await page.waitForTimeout(Math.abs(step)>100 ? 35 : 60);
      const next = await sample();
      const moved = (position(next)-x)*direction;
      // A forward wheel within the existing 24px tail threshold finishes at
      // the real bottom. Intermediate page edges never have this allowance.
      if (step>0 && tail-x-step>=0 && tail-x-step<24) {
        assert.equal(position(next),tail);
        assert.equal(next.bottom,0);
      } else {
        assert.ok(moved>=0 && moved<=Math.abs(step), JSON.stringify({step,state,next}));
      }
      state = next;
    }
    assert.fail("wheel stalled "+JSON.stringify(state));
  }
  for (const step of [90,220]) {
    await travel(-step,0);
    await travel(step,tail);
    await travel(-step,tail-2100);
    await travel(step,tail);
  }
  // Return an adjacent page only after the reader has reversed direction.
  await travel(-180,tail-3800);
  for (const step of [-180,180]) {
    delayedPage = { requested:Promise.withResolvers(), release:Promise.withResolvers() };
    try {
      for (let i=0; i<18; i++) {
        await page.mouse.wheel(0,step);
        await page.waitForTimeout(55);
        const state = await sample();
        position(state);
        if ((step<0 ? state.top : state.bottom)===0) break;
      }
      const cursor = await Promise.race([delayedPage.requested.promise,page.waitForTimeout(1500)]);
      assert.ok(cursor);
      assert.equal(cursor[2]==="after",step>0);
      const edge = await sample();
      await page.mouse.wheel(0,-step);
      await page.waitForTimeout(90);
      const reversed = await sample();
      assert.equal(position(reversed),position(edge)-step);
      await history.evaluate((el,id)=>{
        window.frames=[];
        const record=()=>{
          const row=el.querySelector('[data-conversation-item-id="'+id+'"]');
          window.frames.push(row && Math.round(row.getBoundingClientRect().top-el.getBoundingClientRect().top));
          window.recording=requestAnimationFrame(record);
        };
        record();
      },reversed.rows[0][0]);
      delayedPage.release.resolve();
      await page.waitForFunction(first=>window.read()[0]!==first,edge.ids[0]);
      await page.waitForTimeout(150);
      const positions=await page.evaluate(()=>{cancelAnimationFrame(window.recording);return window.frames;});
      console.log("page frames",step,positions);
      assert.ok(positions.every(y=>y!==null && Math.abs(y-reversed.rows[0][1])<=2),"no intermediate jump during a page commit");
      assert.deepEqual((await sample()).rows,reversed.rows,"late page preserves the reversed reading position");
      const above = history.locator("[data-conversation-item-id]").first();
      assert.ok(Number(await above.getAttribute("data-conversation-item-id")) < reversed.rows[0][0]);
      const height = await above.evaluate(row=>row.offsetHeight);
      for (const size of [height+72,height]) {
        await above.evaluate((row,size)=>row.style.height=size+"px",size);
        await page.waitForTimeout(120);
        assert.deepEqual((await sample()).rows,reversed.rows,"reflow above the reader preserves the viewport");
      }
      console.log("reversed before",step,"response and resized",reversed.rows);
    } finally {
      delayedPage.release.resolve();
      delayedPage = undefined;
    }
  }
  await page.reload();
  await page.waitForFunction(()=>window.read?.().length===12);
  await history.hover();
  await page.waitForTimeout(120);
  delayedPage = { requested:Promise.withResolvers(), release:Promise.withResolvers() };
  try {
    await page.evaluate(()=>window.link({chatId:"one",messageId:"24",sequence:1}));
    assert.deepEqual(await Promise.race([delayedPage.requested.promise,page.waitForTimeout(1500)]),["one","24","around"]);
    await page.mouse.wheel(0,-180);
    await page.waitForTimeout(150);
    const reading = await sample();
    delayedPage.release.resolve();
    await page.waitForTimeout(220);
    assert.deepEqual((await sample()).rows,reading.rows,"a late message link cannot replace the current page");
  } finally {
    delayedPage.release.resolve();
    delayedPage=undefined;
  }
  // Keep a late latest-page response behind real input in the current window.
  for (let i=0; i<3; i++) {
    const first=(await read())[0];
    await history.evaluate(el=>el.scrollTop=0);
    await page.waitForFunction(old=>window.read()[0]<old, first);
    await page.waitForTimeout(120);
  }
  for (const input of ["wheel", "PageUp"]) {
    delayedPage = { requested:Promise.withResolvers(), release:Promise.withResolvers() };
    try {
      await page.locator("[data-chat-scroll-to-bottom]").click();
      assert.equal(await Promise.race([delayedPage.requested.promise,page.waitForTimeout(1500)]),null);
      await page.waitForTimeout(120);
      const before=(await sample()).top;
      if (input==="wheel") {
        await history.hover();
        await page.mouse.wheel(0,-180);
      } else await history.press(input);
      await page.waitForTimeout(350);
      const takeover = await sample();
      assert.ok(before-takeover.top>125,"native input moves at least half of the 250px viewport");
      delayedPage.release.resolve();
      await page.waitForTimeout(220);
      const settled = await sample();
      console.log("takeover",input,before-takeover.top,takeover.rows,settled.rows);
      assert.deepEqual(settled.rows,takeover.rows,"late latest page must not replace the reader's window");
    } finally {
      delayedPage.release.resolve();
      delayedPage = undefined;
    }
  }
  delayedPage = { requested:Promise.withResolvers(), release:Promise.withResolvers() };
  // Native thumb drags can report a one-pixel scrollTop correction
  // between two pointer positions. Only a real reversal should fetch newer rows.
  const box=await history.boundingBox();
  const gutter=await history.evaluate(el=>el.offsetWidth-el.clientWidth);
  assert.ok(gutter>0);
  const x=box.x+box.width-gutter/2, y=box.y+box.height-22;
  await page.locator('[data-chat-scroll-to-bottom]').click();
  await page.waitForTimeout(120);
  assert.equal(await Promise.race([delayedPage.requested.promise,page.waitForTimeout(1500)]),null);
  const start=(await sample()).top;
  const callsBeforeDrag=requests.length;
  await page.mouse.move(x,y);
  await page.mouse.down();
  try {
    await page.mouse.move(x,y-5);
    await page.waitForTimeout(100);
    assert.ok((await sample()).top<start);
    delayedPage.release.resolve();
    await history.evaluate(el=>el.scrollTop+=1);
    await page.waitForTimeout(100);
    assert.equal(requests.length,callsBeforeDrag,"scrollbar rounding cannot reverse history paging");
    await page.mouse.move(x,y);
    await page.waitForFunction(()=>window.read().at(-1)===143);
    assert.equal(requests.at(-1).direction,"after","real reverse drag loads newer rows");
  } finally {
    delayedPage.release.resolve();
    delayedPage=undefined;
    await page.mouse.up();
  }
  await page.reload();
  await page.waitForFunction(()=>window.read?.().length===12);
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
  // Regression 1: 4-item small pages still retain up to MAX_WINDOW_ITEMS=36.
  await page.evaluate(() => window.change("small-pages"));
  await page.waitForFunction(() => window.read().length === 4);
  for (let k = 0; k < 10; k++) {
    const first = (await read())[0];
    await history.evaluate(el => el.scrollTop = 0);
    await page.waitForFunction(f => window.read()[0] < f, first);
  }
  assert.equal((await read()).length, 36, "small pages retain up to MAX_WINDOW_ITEMS=36");
  // Regression 2: 2400px row crossing loadNewer + mixed 80px..1800px upward wheel + live-streaming unpin.
  await page.evaluate(() => { window.change("one"); window.setHeights({ "95": 1800, "98": 80, "100": 2400 }); });
  await page.waitForFunction(() => window.read().at(-1) === 144);
  while ((await read())[0] > 84) {
    const first = (await read())[0];
    await history.evaluate(el => el.scrollTop = 0);
    await page.waitForFunction(f => window.read()[0] < f, first);
  }
  while (!(await history.evaluate(el => Boolean(el.querySelector('[data-conversation-item-id="100"]'))))) {
    await history.evaluate(el => { el.scrollTop += 240; });
    await page.waitForTimeout(40);
  }
  await history.evaluate(() => {
    const el = document.querySelector("[data-chat-history-scroll]");
    const row = el.querySelector('[data-conversation-item-id="100"]');
    if (row) el.scrollTop += row.getBoundingClientRect().top - el.getBoundingClientRect().top + 900;
  });
  await page.waitForTimeout(120);
  const top100Before = await history.evaluate(() => {
    const el = document.querySelector("[data-chat-history-scroll]");
    return Math.round(el.querySelector('[data-conversation-item-id="100"]').getBoundingClientRect().top - el.getBoundingClientRect().top);
  });
  const tailBeforeNewer = (await read()).at(-1);
  await history.evaluate(el => { el.scrollTop = el.scrollHeight - el.clientHeight; });
  await page.waitForFunction(last => window.read().at(-1) > last, tailBeforeNewer);
  await page.waitForTimeout(120);
  const row100After = await history.evaluate(() => {
    const el = document.querySelector("[data-chat-history-scroll]");
    const row = el.querySelector('[data-conversation-item-id="100"]');
    return row ? Math.round(row.getBoundingClientRect().top - el.getBoundingClientRect().top) : null;
  });
  if (row100After !== null) {
    assert.ok(Math.abs(row100After - top100Before) <= 2 || row100After <= 0, `2400px row must not teleport to center/top across loadNewer: before=${top100Before}, after=${row100After}`);
  }
  await history.hover();
  for (let tick = 0; tick < 12; tick++) {
    const beforeTick = await history.evaluate(el => {
      const top = el.getBoundingClientRect().top;
      const anchor = [...el.querySelectorAll("[data-conversation-item-id]")].find(r => r.getBoundingClientRect().bottom > top);
      return anchor ? [anchor.dataset.conversationItemId, Math.round(anchor.getBoundingClientRect().top - top)] : null;
    });
    await page.mouse.wheel(0, -160);
    await page.waitForTimeout(55);
    const afterTick = await history.evaluate((el, id) => {
      const row = id ? el.querySelector('[data-conversation-item-id="' + id + '"]') : null;
      return row ? Math.round(row.getBoundingClientRect().top - el.getBoundingClientRect().top) : null;
    }, beforeTick?.[0] ?? null);
    if (beforeTick && afterTick !== null) {
      assert.ok(afterTick >= beforeTick[1] - 1, `upward wheel over mixed heights must not reverse: before=${beforeTick[1]}, after=${afterTick}`);
    }
  }
  await page.evaluate(() => { window.setHeights({}); window.latest(); });
  await page.waitForFunction(() => window.read().at(-1) === 144);
  available.push({ type: "user", id: "145", text: "streaming tail 1" });
  await page.evaluate(() => window.refresh());
  await page.waitForFunction(() => window.read().at(-1) === 145);
  await page.mouse.wheel(0, -140);
  await page.waitForTimeout(80);
  const gapAfterUnpin = await history.evaluate(el => el.scrollHeight - el.clientHeight - el.scrollTop);
  assert.ok(gapAfterUnpin > 40, `upward wheel while streaming must unpin immediately (gap=${gapAfterUnpin})`);
  const anchorBeforeGrowth = await visible();
  await page.evaluate(() => window.setHeights({ "145": 420 }));
  await page.waitForTimeout(120);
  const gapAfterGrowth = await history.evaluate(el => el.scrollHeight - el.clientHeight - el.scrollTop);
  assert.deepEqual(await visible(), anchorBeforeGrowth, "live tail growth must not pull an unpinned reader back to bottom");
  assert.ok(gapAfterGrowth > gapAfterUnpin + 200, `unpinned live tail growth must leave reader stationary (before=${gapAfterUnpin}, after=${gapAfterGrowth})`);
  available.push({ type: "user", id: "146", text: "streaming tail 2" });
  await page.evaluate(() => window.refresh());
  await page.waitForTimeout(120);
  const gapAfterRefresh = await history.evaluate(el => el.scrollHeight - el.clientHeight - el.scrollTop);
  assert.ok(gapAfterRefresh >= gapAfterUnpin - 2, `background refresh while unpinned must not pull reader to bottom (gap=${gapAfterRefresh})`);
  available.length = 145;
  await page.evaluate(() => { window.setHeights({}); window.refresh(); window.latest(); });
  await page.waitForFunction(() => window.read().at(-1) === 144);
  await page.waitForFunction(() => document.querySelector("[data-chat-history-scroll]").scrollHeight - document.querySelector("[data-chat-history-scroll]").clientHeight - document.querySelector("[data-chat-history-scroll]").scrollTop < 2);
  // Regression 3a: Live in-place row growth (2600px) without changing rows prop must never evict or show blank spacer frames.
  await history.evaluate(el => {
    const row = el.querySelector('[data-conversation-item-id="138"]');
    if (row) row.style.height = "2600px";
  });
  await page.waitForTimeout(100);
  await history.evaluate(el => {
    const row = el.querySelector('[data-conversation-item-id="138"]');
    if (row) el.scrollTop += row.getBoundingClientRect().top - el.getBoundingClientRect().top;
  });
  await page.waitForTimeout(80);
  await history.hover();
  for (let tick = 0; tick < 24; tick++) {
    const snap = await history.evaluate(el => {
      const cr = el.getBoundingClientRect();
      const mounted = el.querySelectorAll("[data-conversation-item-id]");
      const firstRow = mounted[0].getBoundingClientRect();
      const lastRow = mounted[mounted.length - 1].getBoundingClientRect();
      const row138 = el.querySelector('[data-conversation-item-id="138"]');
      const r138 = row138 ? row138.getBoundingClientRect() : null;
      return {
        topIntrude: firstRow.top > cr.top + 1,
        botIntrude: lastRow.bottom < cr.bottom - 1,
        rowMounted: Boolean(row138),
        rowBottom: r138 ? r138.bottom - cr.top : null,
        gap: el.scrollHeight - el.clientHeight - el.scrollTop,
      };
    });
    assert.equal(snap.topIntrude, false, `top spacer must never intrude into visible viewport on in-place growth (tick=${tick})`);
    assert.equal(snap.botIntrude, false, `bottom spacer must never intrude into visible viewport on in-place growth (tick=${tick})`);
    if (snap.gap <= 2) break;
    await page.mouse.wheel(0, 180);
    await page.waitForTimeout(50);
  }
  await history.evaluate(el => {
    const row = el.querySelector('[data-conversation-item-id="138"]');
    if (row) row.style.height = "";
  });
  // Regression 3b: Continuous upward wheel from bottom over unmeasured wildly varying rows (70px user + 900..1500px agent) stays smooth with 0 reverse jumps or >220px lurches.
  const mixedUpHeights = {};
  for (let i = 100; i <= 144; i++) {
    mixedUpHeights[String(i)] = i % 2 === 0 ? 70 : (900 + (i % 4) * 200);
  }
  await page.evaluate(h => { window.change("two"); window.setHeights(h); }, mixedUpHeights);
  await page.waitForFunction(() => window.read().length > 0);
  await page.evaluate(() => { window.change("one"); window.latest(); });
  await page.waitForFunction(() => window.read().at(-1) === 144);
  await page.waitForFunction(() => document.querySelector("[data-chat-history-scroll]").scrollHeight - document.querySelector("[data-chat-history-scroll]").clientHeight - document.querySelector("[data-chat-history-scroll]").scrollTop < 2);
  const reqCountBeforeUp = requests.length;
  await history.hover();
  let prevUp = await history.evaluate(el => {
    const cr = el.getBoundingClientRect();
    return [...el.querySelectorAll("[data-conversation-item-id]")].flatMap(r => {
      const rr = r.getBoundingClientRect();
      return rr.bottom > cr.top && rr.top < cr.bottom ? [[r.dataset.conversationItemId, Math.round(rr.top - cr.top)]] : [];
    });
  });
  for (let tick = 0; tick < 100; tick++) {
    if ((await read())[0] <= 108) break;
    await page.mouse.wheel(0, -120);
    await page.waitForTimeout(40);
    const snap = await history.evaluate(el => {
      const cr = el.getBoundingClientRect();
      const mounted = el.querySelectorAll("[data-conversation-item-id]");
      const firstRow = mounted[0].getBoundingClientRect();
      const lastRow = mounted[mounted.length - 1].getBoundingClientRect();
      const vis = [...el.querySelectorAll("[data-conversation-item-id]")].flatMap(r => {
        const rr = r.getBoundingClientRect();
        return rr.bottom > cr.top && rr.top < cr.bottom ? [[r.dataset.conversationItemId, Math.round(rr.top - cr.top)]] : [];
      });
      return { vis, topIntrude: firstRow.top > cr.top + 1, botIntrude: lastRow.bottom < cr.bottom - 1 };
    });
    assert.equal(snap.topIntrude, false, `upward wheel over mixed unmeasured rows left blank top spacer (tick=${tick})`);
    assert.equal(snap.botIntrude, false, `upward wheel over mixed unmeasured rows left blank bottom spacer (tick=${tick})`);
    const shared = prevUp.find(([id]) => snap.vis.some(([nid]) => nid === id));
    if (shared) {
      const nextPos = snap.vis.find(([nid]) => nid === shared[0])[1];
      const movedDown = nextPos - shared[1];
      assert.ok(movedDown >= -1, `upward wheel reversed on row ${shared[0]}: prev=${shared[1]}, next=${nextPos}`);
      assert.ok(movedDown <= 220, `upward wheel lurched on row ${shared[0]}: delta=${movedDown}`);
    }
    prevUp = snap.vis;
  }
  assert.equal(requests.slice(reqCountBeforeUp).filter(q => q.direction === "after").length, 0, "upward wheel must trigger zero loadNewer requests");
  await page.evaluate(() => { window.setHeights({}); window.latest(); });
  await page.waitForFunction(() => window.read().at(-1) === 144);
  await page.waitForFunction(() => document.querySelector("[data-chat-history-scroll]").scrollHeight - document.querySelector("[data-chat-history-scroll]").clientHeight - document.querySelector("[data-chat-history-scroll]").scrollTop < 2);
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
