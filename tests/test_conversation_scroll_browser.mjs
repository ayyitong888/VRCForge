import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { build } from "esbuild";

const baseline = process.env.VRCFORGE_SCROLL_BASELINE === "1";
const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const app = readFileSync(process.env.VRCFORGE_SCROLL_SOURCE_APP || "src/App.tsx", "utf8");
const oldEffects = app.slice(app.indexOf("  useEffect(() => {\n    updateConversationPinned(true);"), app.indexOf("  useEffect(() => {\n    if (projectInitRef", app.indexOf("  useEffect(() => {\n    updateConversationPinned(true);")));
if (baseline) assert.match(oldEffects, /\[activeChatId, conversation.length\]/, "baseline must replay the actual old App effects");
else {
  assert.match(app, /const conversationScroll = useConversationScroll\(/, "App must use the tested transcript scroll owner");
  assert.match(app, /historyNavigation\(displayChat, deepLinkAnchor, conversationScroll,/);
  const navigation = readFileSync("src/components/chat/history-navigation.ts", "utf8");
  assert.match(navigation, /onScrollToBottom: scroll\.scrollToBottom/);
  assert.doesNotMatch(app, /\[activeChatId, conversation.length\]/, "remove the incomplete old follow effect");
}
const bundle = await build({ stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
import React, {useState,useRef,useEffect,useCallback} from 'react';
import {createRoot} from 'react-dom/client';
import {ConversationCard} from './src/components/chat/conversation-card';
${baseline ? "" : "import {ChatPresentation} from './src/components/chat/chat-presentation';\nimport {ChatHistory} from './src/components/chat/chat-history';\nimport {initializeI18n} from './src/i18n';\nimport {questionAnswerItem} from './src/lib/question-answer';"}
${baseline ? "" : "import {useConversationScroll} from './src/hooks/use-conversation-scroll';"}
${baseline ? `function useConversationScroll({chatKey:activeChatId,conversation,endRef:conversationEndRef}) {
const conversationPinnedRef=useRef(true); const [pinned,setPinned]=useState(true);
const updateConversationPinned=useCallback(v=>{conversationPinnedRef.current=v;setPinned(v)},[]);
${oldEffects}
return {pinned,onScroll:e=>updateConversationPinned(e.scrollHeight-e.scrollTop-e.clientHeight<24),scrollToBottom:()=>{updateConversationPinned(true);conversationEndRef.current?.scrollIntoView({block:'end'})}};
}` : ""}
const mk=(text)=>({id:'same-stream',type:'streaming',clientTurnId:'fixture-turn',createdAt:'2026-10-23T23:00:00Z',text,phase:'receiving_response'});
const seed=Array.from({length:45},(_,i)=>'Original paragraph '+i+' in conversation.').join('\\n\\n');
function Fixture(){const [id,setId]=useState('a');const [visible,setVisible]=useState(true);const [chats,setChats]=useState({a:[mk(seed)],b:[mk(seed)]}); const endRef=useRef(null);
const conversation=chats[id];const scroll=useConversationScroll({chatKey:id,${baseline ? "conversation," : ""}endRef});
window.grow=()=>setChats(s=>({...s,[id]:[mk(s[id][0].text+'\\n\\n'+seed)]}));
window.switchChat=setId;window.setVisible=setVisible;window.lateGrow=()=>{document.getElementById('late-size').style.height='600px'};
return <><output id='chat'>{id}</output><output id='pinned'>{String(scroll.pinned)}</output><button id='bottom' onClick={scroll.scrollToBottom}>bottom</button>
{visible?<main data-chat-history-scroll onScroll={e=>scroll.onScroll(e.currentTarget)} style={{height:400,overflowY:'auto',overflowAnchor:'none'}}><section>
{conversation.map(i=><ConversationCard key={i.id} item={i}/>)}<div id='late-size'/><div ref={endRef}/></section></main>:null}</>}
${baseline ? "createRoot(document.getElementById('root')).render(<React.StrictMode><Fixture/></React.StrictMode>);" : `function TallQuestionFixture(){
  const noop=()=>{};
  const endRef=useRef(null);
  const initialQ={questionId:'tall-q',status:'pending',header:'Review',question:Array.from({length:35},(_,i)=>'Line '+i+' review details for avatar configuration.').join('\\n\\n'),originClientTurnId:'q-turn',options:[{id:'ok',label:'Confirm'}]};
  const [questions,setQuestions]=useState([initialQ]);
  const [conv,setConv]=useState([
    {id:'u-tall',type:'user',clientTurnId:'q-turn',text:'Please check setup',createdAt:'2026-10-23T23:00:00Z'},
    {id:'a-tall',type:'agent',createdAt:'2026-10-23T23:00:01Z',response:{clientTurnId:'q-turn',status:'paused',plan:{nextStep:'needs_user_action',completionGate:{reason:'question_pending',questionId:'tall-q'},reply:''},timeline:[{id:'t1',sequence:1,kind:'assistant',payload:{summary:'Checking avatar',phase:'commentary'},timestamp:'2026-10-23T23:00:01Z'}]}},
  ]);
  const scroll=useConversationScroll({chatKey:'tall-chat',endRef});
  const answer=async(qId,optId,val)=>{
    const answered={...initialQ,status:'answered',selectedOptionId:optId,answer:val};
    setQuestions([answered]);
    setConv(c=>[...c,questionAnswerItem(answered,val)]);
  };
  return <div style={{height:420,display:'flex',flexDirection:'column'}}>
    <ChatPresentation conversation={conv} sessionHandoffSourceChatId="tall-chat" agentQuestions={questions} onAnswerQuestion={answer} editingItemId="" runtimeRuns={[]} runtimeSessionId="sess">
      {({history})=><ChatHistory view={history} hasQueue={false} sending={false} projectPromptTitle="Test"
        backgroundGoalDeliveries={[]} backgroundGoalProviderWarnings={[]}
        onBeginReading={scroll.beginReading} onRevealConversationItem={scroll.revealItem} onConversationScroll={scroll.onScroll}
        showScrollToBottom={!scroll.pinned} onScrollToBottom={scroll.scrollToBottom} conversationEndRef={endRef}
        pendingApprovalForResponse={()=>null} approvalActions={{}} latestRetryableItemId="" latestEditableUserItemId=""
        editingText="" editingAttachments={[]} onEditItemChangeText={noop} onEditItemRemoveAttachment={noop}
        onCopyItem={async()=>true} onRetryItem={noop} onEditItem={noop} onEditItemSave={noop} onEditItemCancel={noop}
        onApprove={noop} onReject={noop} onModifyApproval={noop} onOpenDoctor={noop} onSaveOperationAsSkill={noop} />}
    </ChatPresentation>
  </div>;
}
function SnapDownFixture(){
  const noop=()=>{};
  const endRef=useRef(null);
  const longText=Array.from({length:40},(_,i)=>'Streaming paragraph '+i+' checking scroll behavior.').join('\\n\\n');
  const [conv,setConv]=useState([
    {id:'u-snap',type:'user',clientTurnId:'snap-turn',text:'Start task',createdAt:'2026-10-23T23:00:00Z'},
    {id:'same-stream',type:'streaming',clientTurnId:'snap-turn',createdAt:'2026-10-23T23:00:01Z',text:longText,phase:'receiving_response'},
  ]);
  const scroll=useConversationScroll({chatKey:'snap-chat',endRef});
  window.appendStream=()=>setConv(c=>c.map(it=>it.type==='streaming'?{...it,text:it.text+'\\n\\n'+longText}:it));
  window.settleStream=()=>setConv([
    {id:'u-snap',type:'user',clientTurnId:'snap-turn',text:'Start task',createdAt:'2026-10-23T23:00:00Z'},
    {id:'settled-snap',type:'agent',createdAt:'2026-10-23T23:00:01Z',response:{clientTurnId:'snap-turn',status:'completed',plan:{nextStep:'done',planner:'runtime',reply:longText},timeline:[{id:'sf',sequence:0,kind:'assistant',payload:{summary:longText,phase:'final_answer',status:'done'}}]}},
    {id:'u-next',type:'user',clientTurnId:'next-turn',text:'Follow up',createdAt:'2026-10-23T23:00:02Z'},
  ]);
  return <div style={{height:420,display:'flex',flexDirection:'column'}} data-snap-pinned={String(scroll.pinned)}>
    <ChatPresentation conversation={conv} sessionHandoffSourceChatId="snap-chat" agentQuestions={[]} onAnswerQuestion={noop} editingItemId="" runtimeRuns={[]} runtimeSessionId="sess">
      {({history})=><ChatHistory view={history} hasQueue={false} sending={false} projectPromptTitle="Test"
        backgroundGoalDeliveries={[]} backgroundGoalProviderWarnings={[]}
        onBeginReading={scroll.beginReading} onRevealConversationItem={scroll.revealItem} onConversationScroll={scroll.onScroll}
        showScrollToBottom={!scroll.pinned} onScrollToBottom={scroll.scrollToBottom} conversationEndRef={endRef}
        pendingApprovalForResponse={()=>null} approvalActions={{}} latestRetryableItemId="" latestEditableUserItemId=""
        editingText="" editingAttachments={[]} onEditItemChangeText={noop} onEditItemRemoveAttachment={noop}
        onCopyItem={async()=>true} onRetryItem={noop} onEditItem={noop} onEditItemSave={noop} onEditItemCancel={noop}
        onApprove={noop} onReject={noop} onModifyApproval={noop} onOpenDoctor={noop} onSaveOperationAsSkill={noop} />}
    </ChatPresentation>
  </div>;
}
if(location.search==='?question'){void initializeI18n().then(()=>createRoot(document.getElementById('root')).render(<TallQuestionFixture/>));}
else if(location.search==='?snapdown'){void initializeI18n().then(()=>createRoot(document.getElementById('root')).render(<SnapDownFixture/>));}
else{createRoot(document.getElementById('root')).render(<React.StrictMode><Fixture/></React.StrictMode>);}`}
` }, bundle: true, write: false, format: "iife", platform: "browser" });
const server = createServer((_req, res) => { res.setHeader("Content-Type", "text/html"); res.end(`<style>svg{width:14px;height:14px}p{line-height:22px;margin:12px 0}body{font:14px sans-serif}[data-chat-history-scroll]{height:360px;overflow:auto}</style><div id="root"></div><script>${bundle.outputFiles[0].text.replaceAll("</script", "<\\/script")}</script>`); });
let browser;
try {
  await new Promise(r => server.listen(0, "127.0.0.1", r));
  browser = await chromium.launch({ channel: "msedge", headless: true, ignoreDefaultArgs: ["--hide-scrollbars"] });
  const page = await browser.newPage(); const errors=[];page.on("pageerror", e=>errors.push(e.message));
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  const scroller=page.locator('[data-chat-history-scroll]');
  const metrics=()=>scroller.evaluate(e=>({top:e.scrollTop,max:e.scrollHeight-e.clientHeight}));
  await page.waitForFunction(()=>{let e=document.querySelector('[data-chat-history-scroll]');return e.scrollTop>500});
  await page.evaluate(()=>window.grow());
  await page.waitForTimeout(120);
  let m=await metrics();assert.ok(m.max-m.top<2,`same stream item content growth must follow bottom: ${JSON.stringify(m)}`);
  await scroller.evaluate(e=>{e.scrollTop=250});await page.waitForFunction(()=>document.getElementById('pinned').textContent==='false');
  await page.evaluate(()=>window.grow());await page.waitForTimeout(100);
  assert.ok(Math.abs((await metrics()).top-250)<2,'reading old messages must not jump on stream growth');
  await page.evaluate(()=>window.switchChat('b'));await page.waitForFunction(()=>document.getElementById('chat').textContent==='b');
  await page.evaluate(()=>window.switchChat('a'));await page.waitForFunction(()=>document.getElementById('chat').textContent==='a');
  assert.ok(Math.abs((await metrics()).top-250)<2,'returning to a chat must restore its reading position');
  await page.evaluate(()=>window.setVisible(false));await scroller.waitFor({state:'detached'});
  await page.evaluate(()=>window.setVisible(true));await scroller.waitFor();
  assert.ok(Math.abs((await metrics()).top-250)<2,'returning from another workspace view must restore reading position');
  await page.locator('#bottom').click();await page.waitForFunction(()=>document.getElementById('pinned').textContent==='true');
  await page.evaluate(()=>window.lateGrow());await page.waitForTimeout(100);
  m=await metrics();assert.ok(m.max-m.top<2,'late image/layout height changes must follow bottom');
  // A virtual window can shrink and refill before the browser delivers the clamped scroll position.
  const clamped = await scroller.evaluate(e => {
    const row = document.getElementById("late-size");
    const end = row.nextSibling;
    row.remove();
    const top = e.scrollTop;
    end.before(row);
    return top;
  });
  assert.ok(clamped < m.top, "the shorter window must actually clamp scrollTop");
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  m = await metrics();
  assert.ok(m.max - m.top < 2, "refilling the virtual window must keep following the bottom");
  assert.equal(await page.locator("#pinned").textContent(), "true");
  const reading = await scroller.evaluate(e => {
    e.scrollTop -= 115;
    const top = e.scrollTop;
    document.getElementById("late-size").style.height = "675px";
    e.dispatchEvent(new Event("scroll"));
    return top;
  });
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  assert.equal((await metrics()).top, reading, "upward reading wins over a concurrent resize");
  assert.equal(await page.locator("#pinned").textContent(), "false");
  if (!baseline) {
    await page.goto(`http://127.0.0.1:${server.address().port}/?question`);
    const qScroller = page.locator('[data-chat-history-scroll]');
    await page.getByRole('button', { name: 'Confirm' }).waitFor();
    await qScroller.evaluate(el => { el.scrollTop = el.scrollHeight - el.clientHeight; });
    await page.waitForTimeout(80);
    await page.getByRole('button', { name: 'Confirm' }).click();
    await page.locator('[data-question-answer]').waitFor();
    await qScroller.hover();
    for (let i = 0; i < 4; i++) {
      await page.mouse.wheel(0, 180);
      await page.waitForTimeout(40);
    }
    const qState = await qScroller.evaluate(el => {
      const cr = el.getBoundingClientRect();
      const round = el.querySelector('[data-chat-process-round]');
      const ans = el.querySelector('[data-question-answer]');
      const ar = ans ? ans.getBoundingClientRect() : null;
      return {
        minHeight: round ? round.style.minHeight : null,
        roundHeight: round ? round.offsetHeight : 0,
        ansVisible: Boolean(ar && ar.bottom > cr.top && ar.top < cr.bottom),
        gap: Math.round(el.scrollHeight - el.clientHeight - el.scrollTop),
      };
    });
    assert.equal(qState.minHeight, '', 'wheeling down after answering a tall question clears stale minHeight reservation');
    assert.ok(qState.ansVisible, 'answered receipt remains visible at bottom after scrolling down (no blank white void)');
    assert.ok(qState.gap <= 2, `tall question answer leaves viewport settled at bottom (gap=${qState.gap})`);

    await page.goto(`http://127.0.0.1:${server.address().port}/?snapdown`);
    const sScroller = page.locator('[data-chat-history-scroll]');
    await page.waitForFunction(() => {
      const el = document.querySelector('[data-chat-history-scroll]');
      return el && el.scrollTop > 300;
    });
    // 1. Small upward wheel near bottom + tiny 1px rebound must NOT auto-repin back to bottom.
    const box = await sScroller.boundingBox();
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
    await page.mouse.wheel(0, -16);
    await page.waitForFunction(() => document.querySelector('[data-snap-pinned]')?.getAttribute('data-snap-pinned') === 'false');
    await sScroller.evaluate(el => { el.scrollTop = el.scrollHeight - el.clientHeight - 10; });
    await page.waitForTimeout(80);
    assert.equal(await page.locator('[data-snap-pinned]').getAttribute('data-snap-pinned'), 'false', 'tiny rebound right after upward wheel must not auto-repin');

    // 2. Scrollbar gutter pointerdown unpins immediately so live stream growth cannot pull reader back down.
    await page.locator('[data-chat-scroll-to-bottom]').click();
    await page.waitForFunction(() => document.querySelector('[data-snap-pinned]')?.getAttribute('data-snap-pinned') === 'true');
    // Drag the native thumb, not the track, which would start an animated page-up.
    const gutter = await sScroller.evaluate(el => el.offsetWidth - el.clientWidth);
    assert.ok(gutter > 0);
    const x = box.x + box.width - gutter / 2;
    const y = box.y + box.height - 22;
    const beforeDrag = await sScroller.evaluate(el => el.scrollTop);
    await page.mouse.move(x, y);
    await page.mouse.down();
    await page.waitForFunction(() => document.querySelector('[data-snap-pinned]')?.getAttribute('data-snap-pinned') === 'false');
    await page.mouse.move(x, y - 45);
    await page.waitForFunction(top => document.querySelector('[data-snap-pinned]')?.getAttribute('data-snap-pinned') === 'false'
      && document.querySelector('[data-chat-history-scroll]').scrollTop < top, beforeDrag);
    await page.mouse.up();
    const topBeforeDragGrow = await sScroller.evaluate(el => el.scrollTop);
    await page.evaluate(() => window.appendStream());
    await page.waitForTimeout(100);
    const topAfterDragGrow = await sScroller.evaluate(el => el.scrollTop);
    assert.ok(Math.abs(topAfterDragGrow - topBeforeDragGrow) <= 2, `scrollbar drag + live growth must stay stationary (${topBeforeDragGrow} -> ${topAfterDragGrow})`);

    // 3. Settling the streaming item into a new agent ID while scrolled up must not snap downward.
    // The status line disappears at completion, changing scrollTop by its own height.
    // Compare the paragraph the reader sees, relative to the viewport.
    await sScroller.evaluate(el => { el.scrollTop = 220; });
    await page.waitForTimeout(60);
    const firstVisibleLine = () => sScroller.evaluate(el => {
      const viewport = el.getBoundingClientRect();
      const paragraph = [...el.querySelectorAll('p')].find(p => {
        const rect = p.getBoundingClientRect();
        return rect.bottom > viewport.top && rect.top < viewport.bottom;
      });
      return { text: paragraph.textContent, y: paragraph.getBoundingClientRect().top - viewport.top };
    });
    const before = await firstVisibleLine();
    await page.evaluate(() => window.settleStream());
    await sScroller.locator('[data-conversation-item-id="settled-snap"]').waitFor();
    await page.waitForTimeout(100);
    const after = await firstVisibleLine();
    assert.equal(after.text, before.text, 'streaming replacement keeps the same paragraph visible');
    assert.ok(Math.abs(after.y - before.y) <= 2, 'streaming replacement preserves the paragraph position');
  }
  assert.deepEqual(errors,[]);console.log('PASS: actual ConversationCard same-stream growth, manual reading, chat return, bottom action and late layout growth.');
} finally {await browser?.close();await new Promise(r=>server.close(r));}
