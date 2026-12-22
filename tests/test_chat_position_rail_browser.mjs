// Production workspace and scroll owner, synthetic conversations, no model or asset writes.
import { checkAgentDisplay } from "./fixtures/chat-agent-display.mjs";
import assert from "node:assert/strict";
import { readFileSync, mkdirSync } from "node:fs";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { resolve } from "node:path";
import { build } from "esbuild";
import postcss from "postcss";
import tailwindcss from "tailwindcss";

const { chromium } = createRequire(import.meta.url)("playwright");
const root = process.cwd();
const css = (await postcss([tailwindcss(resolve(root, "tailwind.config.ts"))]).process(
  readFileSync("src/styles.css", "utf8").replace('@import "./theme.css";', readFileSync("src/theme.css", "utf8")),
  { from: resolve(root, "src/styles.css") },
)).css;
const bundled = await build({ stdin: { resolveDir: root, loader: "tsx", contents: `
import React, {useCallback, useState, useRef} from 'react';
import {createRoot} from 'react-dom/client';
import {SubAgentWorkspaceSurface} from './src/components/subagents/sub-agent-workspace-surface';
import {ChatWorkspace} from './src/components/chat/chat-workspace';
import { ChatPresentation } from "./src/components/chat/chat-presentation";
import { ChatHistory } from "./src/components/chat/chat-history";
import { ChatAttention } from "./src/components/chat/chat-attention";
import { ChatInputDock } from "./src/components/chat/chat-input-dock";
import {useChatHistoryPages} from './src/hooks/use-chat-history-pages';
import {useConversationScroll} from './src/hooks/use-conversation-scroll';
import {initializeI18n} from './src/i18n';
const noop=()=>{};
const user=(i)=>({id:'user-'+i,type:'user',clientTurnId:'turn-'+i,text:'Prompt '+i+': inspect this part of the conversation.',createdAt:'2026-10-26T00:00:00Z'});
const publicReply=(id,text)=>({reply:text,publicMessages:text?[{id:'public-'+id,phase:'final_answer',text}]:[]});
const answer=(i)=>({id:'answer-'+i,type:'agent',response:{ok:true,clientTurnId:'turn-'+i,plan:{nextStep:'done',...publicReply(i,('Answer '+i+'. Content that makes this a scrollable conversation.\\n\\n').repeat(7))},observe:{}}});
const history=Array.from({length:80},(_,i)=>[user(i),answer(i)]).flat();
function Fixture(){
 const [chat,setChat]=useState('chat-a');const [items,setItems]=useState(history);const [draft,setDraft]=useState('');const [runs,setRuns]=useState([]);const endRef=useRef(null);
 const [paged,setPaged]=useState(false);const [anchor,setAnchor]=useState();const viewportRef=useRef(null);
 const scrollToMessage=useCallback((...args)=>Boolean(viewportRef.current?.scrollToMessage(...args)),[]);
 window.revealAnchor=messageId=>setAnchor(messageId?{chatId:chat,messageId,sequence:1}:undefined);
 const [activity,setActivity]=useState({});
 const pages=useChatHistoryPages(location.origin,paged ? chat : '', '',null,activity.revision ?? '1',paged,true,console.error);
 window.paged=(id='persisted',revision)=>{setChat(id);setPaged(true);setActivity({revision});};
 const scroll=useConversationScroll({chatKey:chat,endRef,scrollToMessage,
  pageCommit:pages.pageCommit,loadOlder:pages.hasOlder?pages.loadOlder:undefined,
  loadNewer:pages.hasNewer?pages.loadNewer:undefined,loadLatest:pages.loadLatest,rememberAnchor:pages.rememberAnchor});
 window.switchChat=()=>{setChat('chat-b');setItems([user(100),answer(100),user(101),answer(101)]);};
 window.showActivity=({key,turns,runs=[],...activity})=>{
   setChat(key);
   setItems([...history.slice(0,6),user(12),...turns]);
   setRuns(runs);
   setActivity(activity);
 };
 window.reading=(state)=>{
   setPaged(false);
   const running=state==='running' || state==='details', long=state==='long';
   const text=long?Array.from({length:240},(_,i)=>'Sentence number '+i+'.').join(' ')
     :Array.from({length:state==='short'?2:21},(_,i)=>'Reading paragraph '+i+'.').join('\\n\\n');
   const timeline=[];
   const count=state==='details'?36:state==='short'?5:10;
   for(let i=0;i<count;i++){
     const tool={tool:'vrcforge_read_text_file',actionId:'read-'+i};
     timeline.push({id:'tool-'+i,sequence:timeline.length,kind:'tool_call',payload:{...tool,status:'started'}});
     timeline.push({id:'receipt-'+i,sequence:timeline.length,kind:'tool_result',payload:{...tool,status:'ok'}});
     if(state!=='details')timeline.push({id:'progress-'+i,sequence:timeline.length,kind:'assistant',
       payload:{phase:'commentary',summary:'Checking item '+i+'.'}});
   }
   const clientTurnId='turn-12', sessionId='fixture-session';
   setChat(long?'long':'reading');
   setRuns([{sessionId,clientTurnId,status:running?'running':'completed'}]);
   setItems([user(11),answer(11),user(12),running
     ?{id:'stream-12',type:'streaming',clientTurnId,sessionId,phase:'receiving_response',timeline,text}
     :{id:'answer-12',type:'agent',response:{ok:true,clientTurnId,sessionId,timeline,
       plan:{nextStep:'done',...publicReply(12,text)}}}]);
 };
 window.grow=()=>setItems(s=>s.map((item,i)=>i===s.length-1?{...item,response:{...item.response,plan:{...item.response.plan,...publicReply(item.id,item.response.plan.reply+'\\n\\nExtra streamed content.'.repeat(80))}}}:item));
 window.longAnswer=(i)=>setItems(s=>s.map(item=>item.id==='answer-'+i?{...item,response:{...item.response,plan:{...item.response.plan,...publicReply(i,('Answer '+i+'. Long preview text for independent scrolling. ').repeat(120))}}}:item));
 window.single=()=>setItems([user(1),answer(1)]);
 window.streaming=()=>setItems([user(1),answer(1),user(2),{id:'stream-2',type:'streaming',clientTurnId:'turn-2',text:'Working',phase:'receiving_response'}]);
 window.settle=()=>setItems([user(1),answer(1),user(2),answer(2)]);
 window.userOnly=()=>setItems([user(1),answer(1),{id:'notification',type:'user',text:'<task-notification-trigger/>'},{id:'chosen-answer',type:'question_answer',questionId:'q-choice',question:'Assistant question should not be the preview',text:'My selected answer'},answer(2)]);
 window.hiddenSteer=()=>{
   const cid='turn-6:question:review-outfit:feedback:1';
   setItems([...history.slice(0,12),
     {id:'outfit-review',type:'question_answer',questionId:'review-outfit',revision:1,text:'Use the outfit',updatedAt:'2026-10-26T00:01:00Z'},
     {id:'texture-steer',type:'user',clientTurnId:'texture-input',text:'Fix the body texture first',createdAt:'2026-10-26T00:01:10Z'},
     {id:'pending-steer',type:'user',clientTurnId:'pending-input',text:'Pending follow-up',queueStatus:'queued',composerQueued:true,createdAt:'2026-10-26T00:01:13Z'},
     {id:'outfit-reply',type:'agent',response:{ok:true,clientTurnId:cid,continuationSource:'question_answered',consumedSteerInputIds:['texture-input'],completedAt:'2026-10-26T00:01:50Z',plan:{nextStep:'done',reply:'The body texture is fixed.'},timeline:[
       {id:'before-steer',kind:'assistant',sequence:0,timestamp:'2026-10-26T00:01:05Z',payload:{phase:'commentary',summary:'Checking the outfit.'}},
       {id:'tool-start',kind:'tool_call',sequence:1,timestamp:'2026-10-26T00:01:07Z',payload:{actionId:'read-texture',tool:'vrcforge_read_text_file',status:'started'}},
       {id:'tool-receipt',kind:'tool_result',sequence:2,timestamp:'2026-10-26T00:01:08Z',payload:{actionId:'read-texture',tool:'vrcforge_read_text_file',status:'ok'}},
       {id:'after-steer',kind:'assistant',sequence:3,timestamp:'2026-10-26T00:01:20Z',payload:{phase:'commentary',summary:'Switching to the body texture.'}},
       {id:'done',kind:'assistant',sequence:4,timestamp:'2026-10-26T00:01:50Z',payload:{phase:'final_answer',status:'done',summary:'The body texture is fixed.'}},
     ]}},...history.slice(14,24)]);
 };
 window.cancelledPreview=(reply=true)=>setItems([user(1),answer(1),user(2),{...answer(2),response:{ok:false,status:'cancelled',clientTurnId:'turn-2',plan:{nextStep:'cancelled',summary:'Runtime turn was cancelled by the user.',...publicReply(2,reply?'继续，只修你确认的这两处。保存后展示静态效果，状态标为待你验收。':'')},timeline:[{id:'cancelled-tool',sequence:0,kind:'tool_call',payload:{tool:'unity_preview_add_modular_avatar_component',actionId:'ma-preview',status:'ok'}}]}}]);
 window.commentaryPreview=()=>setItems([user(1),answer(1),user(2),{...answer(2),response:{ok:false,status:'cancelled',clientTurnId:'turn-2',plan:{nextStep:'cancelled',summary:'Runtime turn was cancelled by the user.'},timeline:[{id:'spoken',sequence:0,kind:'assistant',payload:{phase:'commentary',status:'progress',summary:'正在检查衣服引用。'}},{id:'cancelled-tool',sequence:1,kind:'tool_result',payload:{tool:'unity_bind_execution_target',actionId:'bind',status:'ok',summary:'UNRELATED TOOL RESULT'}}]}}]);
 window.internalFailurePreview=()=>setItems([user(1),answer(1),user(2),{...answer(2),response:{ok:true,clientTurnId:'turn-2',plan:{nextStep:'failed',summary:'',reply:'native conversation has pending tool calls'},timeline:[]}}]);
 window.modelFailureExplanationPreview=()=>setItems([user(1),answer(1),user(2),{...answer(2),response:{ok:false,status:'failed',clientTurnId:'turn-2',plan:{nextStep:'failed',reply:'model fallback should not win',publicMessages:[{id:'explanation',phase:'final_answer',text:'## Could not finish\\n\\nThe model explains the failure: **the outfit reference is missing**.'}]},timeline:[]}}]);
 window.markdownPreview=()=>setItems([user(1),answer(1),user(2),{...answer(2),response:{ok:true,clientTurnId:'turn-2',plan:{nextStep:'done',...publicReply(2,'## Result\\n\\n**Fixed** and \`verified\`.\\n\\n![no image request](https://example.invalid/paid-image.png)')},timeline:[]}}]);
 window.long=()=>setItems(Array.from({length:260},(_,i)=>[user(i),answer(i)]).flat());
 window.restoreRun=(status,sessionId='fixture-session')=>{setItems([user(5),{...answer(5),response:{...answer(5).response,sessionId:'fixture-session',timeline:[{id:'tool-start',sequence:0,kind:'tool_call',payload:{actionId:'read-5',tool:'vrcforge_read_text_file',status:'started'}}]}}]);setRuns([{sessionId,clientTurnId:'turn-5',status}]);};
 return <><output id='pinned' className='sr-only'>{String(scroll.pinned)}</output><ChatPresentation
        conversation={paged ? pages.chat?.items ?? [] : items} agentQuestions={activity.questions ?? []} onAnswerQuestion={noop}
        subAgentTasks={activity.tasks} resourceChatId={chat} resourceProjectPath="fixture" resourceImageEndpoint={activity.tasks || activity.image ? location.origin : undefined}
        editingItemId='' runtimeRuns={runs} runtimeSessionId='fixture-session' sessionHandoffSourceChatId={chat}
      >
        {({ history, dock, attention }) => (
          <ChatWorkspace
            history={<ChatHistory view={history} hasQueue={false}
              sending={false} conversationPending={paged && pages.pending} chatNavigationTurns={paged ? pages.navigationTurns : undefined}
              onBeginReading={scroll.beginReading} onLoadNavigationTurn={pages.loadAround}
              onPreviewNavigationTurn={pages.previewAround} backgroundGoalDeliveries={[]}
              backgroundGoalProviderWarnings={[]} onBackgroundGoalCatchUpRendered={noop}
              onBackgroundGoalProviderWarningsRendered={noop} onBackgroundGoalCatchUpDismiss={noop}
              conversationEndRef={endRef} conversationViewportRef={viewportRef} deepLinkAnchor={anchor}
              onRevealConversationItem={scroll.revealItem} onConversationMouseUp={noop}
              onConversationScroll={scroll.onScroll} showScrollToBottom={!scroll.pinned}
              onScrollToBottom={scroll.scrollToBottom} pendingApprovalForResponse={()=>null} approvalActions={{}}
              latestRetryableItemId='' latestEditableUserItemId='' editingText='' editingAttachments={[]}
              onEditItemChangeText={noop} onEditItemRemoveAttachment={noop} onCopyItem={noop} onRetryItem={noop}
              onEditItem={noop} onEditItemSave={noop} onEditItemCancel={noop} onApprove={noop} onReject={noop}
              onModifyApproval={noop} onOpenDoctor={noop} onSaveOperationAsSkill={noop}
            />}
            dock={<ChatInputDock view={dock}
              input={draft} setInput={setDraft} sending={false} queueAllowed={false} onSubmit={noop} onSwitchMode={noop}
              commands={[]} actions={[]} onAction={noop} disabledReason='' attachments={[]} onAttachFiles={noop}
              onRemoveAttachment={noop} model='' activeGoal={null} goalEndpoint='' projects={[]} onBindProject={noop}
              approvalActions={{}} scopedPendingApprovals={[]} onApprove={noop} onReject={noop} onModifyApproval={noop}
              attention={<ChatAttention view={attention}
                activeGoal={null} onChangeGoalStatus={noop}
              />}
            />}
          />
        )}
      </ChatPresentation>
      {activity.panel && <aside style={{position:'fixed',right:0,top:0,width:360,height:420,zIndex:30}}>
        <SubAgentWorkspaceSurface tasks={activity.tasks} selected={activity.tasks[0]} endpoint={location.origin}
          busyTaskIds={new Set()} onClose={noop} onCopyItem={noop}/>
      </aside>}</>;
}
void initializeI18n().then(()=>createRoot(document.getElementById('root')).render(<React.StrictMode><Fixture/></React.StrictMode>));
` }, bundle: true, write: false, format: "iife", jsx: "automatic", platform: "browser" });
// Loopback fixture belongs to this test; always closed below.
const persisted = Array.from({length:80}, (_,i) => {
  const text = "Archived answer " + i;
  return [{id:"p-"+i,type:"user",clientTurnId:"t-"+i,text:"Archived prompt "+i},
    {id:"a-"+i,type:"agent",response:{ok:true,clientTurnId:"t-"+i,plan:{nextStep:"done",
      publicMessages:[{id:"final-"+i,phase:"final_answer",text}]}}}];
}).flat();
const navigationReads = [];
const server = createServer((req, res) => {
  const url = new URL(req.url, "http://127.0.0.1");
  if (url.pathname === "/api/app/chats") {
    const cursor = JSON.parse(url.searchParams.get("before"));
    const start = cursor ? persisted.findIndex(item => item.id === cursor[1]) + Number(cursor[2] === "after") : persisted.length - 12;
    const page = persisted.slice(start, start + (cursor?.[1] === "p-17" && cursor[2] === "around" ? 1 : 12));
    navigationReads.push(cursor);
    res.setHeader("Content-Type","application/json");
    res.end(JSON.stringify({ok:true,chats:[{id:"persisted",sessionId:"fixture",projectPath:"",items:page}],
      hasOlder:start>0,nextBefore: start ? JSON.stringify(["persisted",page[0].id]) : null,
      nextAfter:start+page.length < persisted.length ? JSON.stringify(["persisted",page.at(-1).id,"after"]) : null,
      navigationTurns:persisted.filter(item=>item.type==="user").map(item=>({id:item.id,preview:item.text}))}));
    return;
  }
  res.setHeader("Content-Type", "text/html; charset=utf-8");
  res.end(`<style>${css}html,body{margin:0;height:100%}#root{display:flex;flex-direction:column;height:100vh}</style><main id="root"></main><script>${bundled.outputFiles[0].text.replaceAll("</script", "<\\/script")}</script>`);
});
let browser;
try {
  await new Promise(r => server.listen(0, "127.0.0.1", r));
  browser = await chromium.launch({ channel: "msedge", headless: true });
  const page = await browser.newPage({ viewport: { width: 1200, height: 850 }, reducedMotion: "reduce" });
  const errors = []; page.on("pageerror", e => errors.push(e.message));
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  const rail = page.locator("[data-chat-position-rail]");
  const marks = rail.locator("button[data-chat-position-marker]");
  const scroller = page.locator("[data-chat-history-scroll]");
  await rail.waitFor(); assert.equal(await marks.count(), 80, "each human turn has exactly one reachable marker");
  const bottomButton = page.locator("[data-chat-scroll-to-bottom]");
  const scrollPosition = () => scroller.evaluate(node => ({
    top: node.scrollTop, gap: node.scrollHeight - node.clientHeight - node.scrollTop, height: node.clientHeight,
  }));
  await page.waitForFunction(() => {
    const node = document.querySelector("[data-chat-history-scroll]");
    return node.scrollHeight - node.clientHeight - node.scrollTop < 1;
  });
  const deepTarget = scroller.locator('[data-conversation-item-id="answer-30"]');
  assert.equal(await deepTarget.count(),0,"an offscreen reply is outside the Virtuoso DOM");
  await page.evaluate(()=>window.revealAnchor('answer-30'));
  await scroller.locator('[data-conversation-item-id="answer-30"][data-deep-link-highlight]').waitFor();
  const targetBox = await deepTarget.boundingBox();
  const panelBox = await scroller.boundingBox();
  assert.ok(targetBox.y < panelBox.y + panelBox.height
    && targetBox.y + targetBox.height > panelBox.y,"a deep link mounts and reveals the exact virtual row");
  await page.evaluate(()=>window.revealAnchor());
  await bottomButton.click();
  await bottomButton.waitFor({state:"hidden"});
  const heightAtBottom = (await scrollPosition()).height;
  const scrollBox = await scroller.boundingBox();
  await page.mouse.move(scrollBox.x + scrollBox.width / 2, scrollBox.y + 24);
  // The desktop report scrolled up four 100px ticks, then returned in short downward bursts.
  for (let tick = 0; tick < 4; tick++) await page.mouse.wheel(0, -100);
  await bottomButton.waitFor();
  assert.equal((await scrollPosition()).height, heightAtBottom,
    "showing the return-to-bottom button must preserve the transcript's viewport height");
  for (const ticks of [5, 5, 3, 2]) {
    for (let tick = 0; tick < ticks; tick++) await page.mouse.wheel(0, 100);
    await page.waitForTimeout(90);
  }
  await bottomButton.waitFor({ state: "hidden" });
  const atBottom = await scrollPosition();
  assert.ok(atBottom.gap < 1, "the downward wheel bursts reach the actual bottom");
  for (let tick = 0; tick < 5; tick++) await page.mouse.wheel(0, 100);
  await page.waitForTimeout(150);
  assert.deepEqual(await scrollPosition(), atBottom, "extra downward ticks must leave viewport geometry and position unchanged");
  const lastMarkBox = await marks.last().boundingBox(); const initialRailBox = await rail.boundingBox();
  assert.ok(lastMarkBox.y + lastMarkBox.height <= initialRailBox.y + initialRailBox.height, "80 ticks fit in the rail without a second long scroll");
  await marks.first().hover();
  const preview = page.locator("[data-chat-position-preview]");
  await preview.waitFor({ state: "visible" });
  assert.match(await preview.textContent(), /Prompt 0: inspect this part of the conversation\./, "hover shows the corresponding user-message preview");
  assert.match(await preview.textContent(), /Answer 0\./, "hover also shows the associated public assistant response");
  const firstPreviewBox = await preview.boundingBox();
  assert.ok(firstPreviewBox.y >= 0 && firstPreviewBox.y + firstPreviewBox.height <= 850, "preview card stays within the viewport beside the top tick");
  const key = await marks.nth(30).getAttribute("data-chat-position-marker");
  const scrollBeforeHover = await scroller.evaluate(e => e.scrollTop);
  const currentBeforeHover = await rail.locator('[aria-current="location"]').getAttribute("data-chat-position-marker");
  await marks.nth(30).hover();
  await page.waitForFunction(() => document.querySelector('[data-chat-position-preview]')?.textContent?.includes("Prompt 30:"));
  await page.waitForFunction(() => {
    const ticks = document.querySelectorAll("[data-chat-position-marker] span");
    return [30,31,32,33].every(i => ticks[i].offsetWidth > ticks[i+1].offsetWidth);
  });
  const previewBox = await preview.boundingBox();
  await page.mouse.move(previewBox.x + previewBox.width / 2, previewBox.y + previewBox.height / 2);
  await page.waitForTimeout(220);
  assert.equal(await preview.isVisible(), true, "pointer can move from a tick onto its preview without the card flickering away");
  assert.equal(await scroller.evaluate(e => e.scrollTop), scrollBeforeHover, "hovering a marker does not navigate the conversation");
  assert.equal(await rail.locator('[aria-current="location"]').getAttribute("data-chat-position-marker"), currentBeforeHover, "hovering does not change the current reading position");
  await page.evaluate(() => window.longAnswer(30));
  await page.waitForFunction(() => {
    const card = document.querySelector('[data-chat-position-preview]');
    return card && card.scrollHeight > card.clientHeight;
  });
  assert.equal((await preview.textContent()).split("Long preview text").length - 1, 120, "a preview keeps the entire answer");
  const scrollBeforePreviewWheel = await scroller.evaluate(e => e.scrollTop);
  const longPreviewBox = await preview.boundingBox();
  await page.mouse.move(longPreviewBox.x + longPreviewBox.width / 2, longPreviewBox.y + longPreviewBox.height / 2);
  await page.mouse.wheel(0, 220);
  await page.waitForFunction(() => document.querySelector('[data-chat-position-preview]')?.scrollTop > 0);
  assert.equal(await scroller.evaluate(e => e.scrollTop), scrollBeforePreviewWheel, "preview scrolling stays inside the card instead of scrolling the conversation");
  assert.equal(await preview.isVisible(), true, "wheel scrolling keeps the hovered preview open");
  await page.mouse.move(600, 20);
  await preview.waitFor({ state: "hidden" });
  await marks.nth(30).click();
  await page.waitForFunction(() => document.getElementById("pinned").textContent === "false");
  await page.waitForFunction(key => document.querySelector('[data-chat-position-marker][aria-current="location"]')?.getAttribute('data-chat-position-marker') === key, key);
  const top = await scroller.evaluate(e => e.scrollTop);
  const jump = page.locator('[data-chat-scroll-to-bottom]');
  const jumpBox = await jump.boundingBox();
  const historyBox = await scroller.boundingBox();
  const composerBox = await page.locator('[data-chat-composer-dock]').boundingBox();
  assert.ok(jumpBox.y >= historyBox.y + historyBox.height && jumpBox.y + jumpBox.height <= composerBox.y,
    "return to latest leaves the history controls and composer unobstructed");
  await page.evaluate(() => window.grow());
  assert.ok(Math.abs(await scroller.evaluate(e => e.scrollTop) - top) < 3, "rail navigation must stop automatic follow of streamed replies");
  await scroller.evaluate(e => { e.scrollTop = 0; });
  await page.waitForFunction(() => document.querySelector('[data-chat-position-marker][aria-current="location"]') === document.querySelector('[data-chat-position-marker]'));
  await marks.nth(10).focus();
  await preview.waitFor({ state: "visible" });
  assert.match(await preview.textContent(), /Prompt 10:/, "keyboard focus reveals the matching message preview");
  assert.equal(await marks.nth(10).getAttribute("aria-describedby"), await preview.getAttribute("id"), "focused tick is associated with its preview for assistive technology");
  await marks.nth(10).press("Enter");
  await page.waitForFunction(() => document.querySelector('[data-chat-history-scroll]').scrollTop > 100);
  const out = process.env.VRCFORGE_RAIL_SCREENSHOT_DIR;
  if (out) { mkdirSync(out, { recursive: true }); await page.screenshot({ path: resolve(out, "rail-wide.png") }); }
  await page.setViewportSize({ width: 480, height: 750 });
  const railBox = await rail.boundingBox(); const dockBox = await page.locator('[data-chat-composer-dock]').boundingBox();
  assert.ok(railBox.y + railBox.height <= dockBox.y + 1, "rail stays above the composer");
  assert.ok(railBox.width <= 40, "navigation stays a narrow left edge rail");
  if (out) await page.screenshot({ path: resolve(out, "rail-narrow.png") });
  await page.evaluate(() => window.switchChat());
  await page.waitForFunction(() => document.querySelectorAll('[data-chat-position-marker]').length === 2);
  assert.equal(await marks.count(), 2, "switching chats removes all previous anchors");
  await page.evaluate(() => window.streaming()); await page.waitForFunction(() => document.querySelectorAll('[data-chat-position-marker]').length === 2);
  const before = await marks.evaluateAll(nodes => nodes.map(n => n.getAttribute('data-chat-position-marker')));
  await page.evaluate(() => window.settle());
  assert.deepEqual(await marks.evaluateAll(nodes => nodes.map(n => n.getAttribute('data-chat-position-marker'))), before, "settling a stream preserves turn identity");
  await page.evaluate(() => window.userOnly());
  await page.waitForFunction(() => document.querySelectorAll('[data-chat-position-marker]').length === 2);
  const labels = await marks.evaluateAll(nodes => nodes.map(n => n.getAttribute('aria-label')));
  assert.ok(labels[0].includes('Prompt 1') && labels[1].includes('My selected answer'), 'previews contain only human input, including submitted answers');
  assert.ok(labels.every(label => !label.includes('Assistant question') && !label.includes('Answer 2') && !label.includes('notification-trigger')), 'assistant, tool and internal notification content never becomes a navigation preview');
  await page.evaluate(() => window.cancelledPreview());
  await marks.last().hover();
  await preview.waitFor({ state: 'visible' });
  assert.match(await preview.textContent(), /继续，只修你确认的这两处/);
  assert.doesNotMatch(await preview.textContent(), /Runtime turn|Completed or in flight|unity_preview_add_modular_avatar_component|\(ok\)/, 'cancelled preview contains model reply only, without runtime or tool evidence');
  await page.evaluate(() => window.cancelledPreview(false));
  await page.waitForFunction(() => !document.querySelector('[data-chat-position-preview]')?.textContent?.includes('继续，只修'));
  assert.equal((await preview.textContent()).trim(), 'Prompt 2: inspect this part of the conversation.', 'tool-only turn has no synthetic assistant preview');
  await page.evaluate(() => window.commentaryPreview());
  await page.waitForFunction(() => document.querySelector('[data-chat-position-preview]')?.textContent?.includes('正在检查衣服引用。'));
  assert.doesNotMatch(await preview.textContent(), /Runtime turn|Completed or in flight|unity_bind_execution_target|UNRELATED TOOL RESULT/, 'public model commentary survives without execution metadata');
  await page.evaluate(() => window.internalFailurePreview());
  await page.waitForFunction(() => document.querySelector('[data-chat-position-marker]'));
  await marks.last().hover();
  await preview.waitFor({ state: 'visible' });
  assert.equal((await preview.textContent()).trim(), 'Prompt 2: inspect this part of the conversation.', 'runtime failure text without assistant provenance is not shown as an agent answer');
  await page.evaluate(() => window.modelFailureExplanationPreview());
  await page.waitForFunction(() => document.querySelector('[data-chat-position-preview]')?.textContent?.includes('Could not finish'));
  assert.ok(await preview.locator('h2').count(), 'a real model failure explanation keeps Markdown headings');
  assert.ok(await preview.locator('strong').count(), 'a real model failure explanation keeps Markdown emphasis');
  await page.evaluate(() => window.markdownPreview());
  await page.waitForFunction(() => document.querySelector('[data-chat-position-preview]')?.textContent?.includes('Result'));
  assert.ok(await preview.locator('h2').count(), 'public assistant preview renders Markdown headings');
  assert.ok(await preview.locator('strong').count(), 'public assistant preview renders Markdown emphasis');
  assert.ok(await preview.locator('code').count(), 'public assistant preview renders inline code');
  assert.equal(await preview.locator('img').count(), 0, 'hover preview does not load Markdown images');
  await page.evaluate(() => window.hiddenSteer());
  const steerMarker = rail.getByRole('button', { name: /Fix the body texture first/ });
  await steerMarker.waitFor({ timeout: 3000 });
  assert.equal(await rail.getByRole('button', { name: /Pending follow-up/ }).count(), 0, 'queued items never masquerade as sent steering markers');
  const steerTurn = page.locator('[data-conversation-item-id="outfit-reply"]');
  await rail.getByRole('button', { name: /Use the outfit/ }).click();
  await steerTurn.waitFor();
  const steerBubble = steerTurn.locator('[data-chat-steering-message="texture-steer"]');
  assert.equal(await steerBubble.count(), 1, 'consumed steering message renders inline in chronological order');
  assert.ok(await steerTurn.getByText('The body texture is fixed.', { exact: true }).isVisible(), 'final answer remains visible inline');
  assert.deepEqual(await steerTurn.locator('[data-chat-quote-content]').allTextContents(), [
    'Checking the outfit.', 'Fix the body texture first', 'Switching to the body texture.', 'The body texture is fixed.',
  ]);
  await steerMarker.hover();
  await page.waitForFunction(() => document.querySelector('[data-chat-position-preview]')?.textContent?.includes('Fix the body texture first'));
  const steerFold = steerTurn.locator('button[data-activity-toggle]:has([data-chat-turn-elapsed])');
  assert.equal(await steerFold.getAttribute('aria-expanded'), 'false');
  assert.equal(await steerTurn.locator('[data-agent-tool-call-group]').count(), 0);
  const visibleText = await steerTurn.locator('[data-chat-quote-content]').allTextContents();
  await steerFold.click();
  assert.equal(await steerTurn.locator('[data-agent-tool-call-group]').count(), 1);
  assert.deepEqual(await steerTurn.locator('[data-chat-quote-content]').allTextContents(), visibleText);
  await steerFold.click();
  assert.equal(await steerTurn.locator('[data-agent-tool-call-group]').count(), 0);
  assert.deepEqual(await steerTurn.locator('[data-chat-quote-content]').allTextContents(), visibleText,
    'folding hides only activity, preserving progress, consumed steering, and final reply');
  await scroller.evaluate(e => { e.scrollTop = 0; });
  await steerMarker.click();
  await page.waitForFunction(() => {
    const bubble = document.querySelector('[data-chat-steering-message="texture-steer"]');
    const scroll = document.querySelector('[data-chat-history-scroll]');
    return bubble && scroll && Math.abs(bubble.getBoundingClientRect().top - scroll.getBoundingClientRect().top) <= 2;
  });
  assert.equal(await steerFold.getAttribute('aria-expanded'), 'false', 'navigation keeps tool activity folded');
  await scroller.evaluate(e => { e.scrollTop = 0; });
  await steerMarker.press('Enter');
  await page.waitForFunction(() => {
    const bubble = document.querySelector('[data-chat-steering-message="texture-steer"]');
    const scroll = document.querySelector('[data-chat-history-scroll]');
    return bubble && scroll && Math.abs(bubble.getBoundingClientRect().top - scroll.getBoundingClientRect().top) <= 2;
  });
  assert.equal(await steerFold.getAttribute('aria-expanded'), 'false', 'keyboard navigation keeps tool activity folded');
  await page.evaluate(() => window.long());
  await page.waitForFunction(() => document.querySelectorAll('[data-chat-position-marker]').length === 260);
  await jump.click();
  await jump.waitFor({ state: "hidden" });
  await page.waitForFunction(() => {
    const marker=document.querySelector('[data-chat-position-marker][aria-current="location"]');
    if(!marker)return false;const r=marker.getBoundingClientRect(),p=marker.parentElement.getBoundingClientRect();
    return r.top>=p.top && r.bottom<=p.bottom;
  });
  const railList = rail.locator('[data-chat-position-marker-list]');
  await railList.evaluate(e => { e.scrollTop = 0; });
  const scrollBeforeRailWheel = await scroller.evaluate(e => e.scrollTop);
  const currentBeforeRailWheel = await rail.locator('[aria-current="location"]').getAttribute("data-chat-position-marker");
  const railListBox = await railList.boundingBox();
  await page.mouse.move(railListBox.x + railListBox.width / 2, railListBox.y + railListBox.height / 2);
  await page.mouse.wheel(0, 240);
  await page.waitForFunction(() => document.querySelector('[data-chat-position-marker-list]')?.scrollTop > 0);
  assert.equal(await scroller.evaluate(e => e.scrollTop), scrollBeforeRailWheel, "wheel scrolling a long rail does not scroll the conversation");
  assert.equal(await rail.locator('[aria-current="location"]').getAttribute("data-chat-position-marker"), currentBeforeRailWheel, "wheel scrolling the rail preserves the current conversation position");
  await page.evaluate(() => window.single()); await rail.waitFor({ state: "detached" });
  for (const status of ["running", "waiting_for_model", "waiting_for_tool"]) {
    await page.evaluate(status => window.restoreRun(status), status);
    await page.locator('[data-chat-turn-elapsed]').first().waitFor();
    const toolGroup = page.locator('[data-agent-tool-call-group] button').first();
    await toolGroup.waitFor();
    if (await toolGroup.getAttribute('aria-expanded') === 'false') await toolGroup.click();
    assert.match(await page.locator('[data-agent-tool-call-group]').innerText(), /Working on/, `restored ${status} turn keeps live running indicator on active invocation`);
  }
  const heading = page.locator("button[data-activity-toggle]:has([data-chat-turn-elapsed])").first();
  await page.evaluate(() => window.restoreRun('running', 'different-session'));
  await page.waitForFunction(() => document.querySelector('button:has([data-chat-turn-elapsed])')?.getAttribute('aria-expanded') === 'false');
  await heading.click();
  const toolToggle = page.locator('[data-agent-tool-call-group] button').first();
  await toolToggle.click();
  assert.doesNotMatch(await page.locator('[data-agent-tool-call-group]').innerText(), /Working on/,
    'a different runtime session cannot keep this tool active');
  await heading.click();
  await page.evaluate(() => window.restoreRun('completed'));
  assert.equal(await heading.getAttribute('aria-expanded'), 'false');
  await heading.click();
  const beforeToggle = await toolToggle.getAttribute('aria-expanded');
  await toolToggle.click();
  assert.notEqual(await toolToggle.getAttribute('aria-expanded'), beforeToggle, 'terminal turn tool group remains collapsible');
  await heading.click();
  assert.equal(await heading.getAttribute("aria-expanded"), "false", "a terminal turn can be folded manually");
  // Track text inside the real card across local folds and a streaming turn's completion.
  await page.setViewportSize({width:1040,height:820});
  const frames = (n = 8) => page.evaluate(async n => {
    while (n--) await new Promise(requestAnimationFrame);
  }, n);
  await checkAgentDisplay(page, frames);
  await page.evaluate(() => window.reading('done'));
  const card = scroller.locator('[data-vrcforge-turn-card="turn-12"]');
  const toggle = card.locator('button[data-activity-toggle]:has([data-chat-turn-elapsed])').first();
  await toggle.waitFor();
  await frames();
  await page.evaluate(() => {
    window.readingSample = (what, offset) => {
      const el = document.querySelector('[data-chat-history-scroll]');
      const turn = el.querySelector('[data-vrcforge-turn-card="turn-12"]');
      const body = turn.querySelector('[data-vrcforge-final-reply] p') ??
        [...turn.querySelectorAll('p')].find(p => p.textContent.startsWith('Reading paragraph'));
      const target = what === 'title' ? turn.querySelector('[data-activity-toggle]') : body;
      let rect = target.getBoundingClientRect();
      if (what === 'sentence') {
        const range = document.createRange();
        range.setStart(body.firstChild, offset);
        range.setEnd(body.firstChild, offset + 1);
        rect = range.getBoundingClientRect();
      }
      return {y:rect.top-el.getBoundingClientRect().top, top:el.scrollTop, max:el.scrollHeight-el.clientHeight};
    };
  });
  const place = async (what, y) => {
    await scroller.evaluate((el, {what,y}) => { el.scrollTop += window.readingSample(what).y - y; }, {what,y});
    await frames();
  };
  const traces = {};
  const track = async (name, what, change) => {
    await scroller.evaluate((el, what) => {
      const b = el.getBoundingClientRect();
      const offset = what === 'sentence' ? document.caretRangeFromPoint(b.x+b.width/2,b.y+12).startOffset : 0;
      window.samples = [];
      const sample = () => {
        window.samples.push(window.readingSample(what,offset));
        window.sampleFrame = requestAnimationFrame(sample);
      };
      sample();
    },what);
    await change();
    await frames(14);
    const samples = await page.evaluate(() => { cancelAnimationFrame(window.sampleFrame); return window.samples; });
    traces[name] = samples;
    console.log(name, JSON.stringify(samples.filter((s,i)=>!i || i===samples.length-1 || JSON.stringify(s)!==JSON.stringify(samples[i-1]))));
  };
  assert.equal(await toggle.getAttribute('aria-expanded'), 'false', 'completed activity starts folded');
  await place('title',150);
  await track('expand','title',()=>toggle.click());
  await track('collapse','title',()=>toggle.click());
  await toggle.click();
  await frames();
  await place('body',90);
  assert.ok((await page.evaluate(()=>window.readingSample('title'))).y < 0);
  await track('offscreen click','body',()=>toggle.evaluate(button=>button.click()));
  await page.evaluate(() => window.reading('running'));
  await page.locator('[data-conversation-item-id="stream-12"]').waitFor();
  await frames();
  assert.equal(await toggle.isDisabled(),true);
  assert.equal(await toggle.getAttribute('aria-expanded'),'true');
  await place('body',90);
  await track('completion','body',()=>page.evaluate(()=>window.reading('done')));
  assert.equal(await toggle.getAttribute('aria-expanded'),'false');
  assert.ok(traces.completion[0].top > traces.completion.at(-1).max, 'the old scroll position would be clamped');
  // If the selected detail vanishes and no reply was visible, its heading survives.
  await page.evaluate(() => window.reading('details'));
  await card.locator('[data-agent-tool-call-group] button').first().click();
  await frames();
  await place('title',-180);
  assert.ok((await page.evaluate(()=>window.readingSample('body'))).y > (await scroller.boundingBox()).height);
  await page.evaluate(() => window.reading('done'));
  await frames();
  const surviving = await page.evaluate(()=>window.readingSample('title'));
  console.log('detail removed', surviving);
  assert.ok(Math.abs(surviving.y)<=2, 'the nearest surviving heading is visible');

  // Not enough content remains below the title to preserve its former position.
  await page.evaluate(() => window.reading('short'));
  await frames();
  await toggle.click();
  await frames();
  await place('title',180);
  const beforeClamp = await page.evaluate(()=>window.readingSample('title'));
  await toggle.click();
  await frames();
  const clamped = await page.evaluate(()=>window.readingSample('title'));
  console.log('physical boundary', beforeClamp, clamped);
  assert.ok(beforeClamp.top > clamped.max && clamped.top === clamped.max);
  assert.ok(Math.abs(clamped.y-beforeClamp.y-(beforeClamp.top-clamped.max))<=2, 'no extra spacer remains');

  await page.evaluate(() => window.reading('long'));
  await frames();
  await place('body',-500);
  await track('reflow','sentence',()=>page.setViewportSize({width:640,height:820}));
  const viewportHeight = (await scroller.boundingBox()).height;
  for (const [name, samples] of Object.entries(traces)) {
    const start = samples[0];
    assert.ok(start.y >= 0 && start.y < viewportHeight, name+' starts on screen');
    assert.ok(samples.every(s=>Math.abs(s.y-start.y)<=2), name+' must keep the same text on screen throughout');
  }
  await page.evaluate(() => window.paged());
  await page.waitForFunction(() => document.querySelectorAll("[data-chat-position-marker]").length === 80);
  assert.equal(await page.locator('[data-conversation-item-id="p-3"]').count(), 0);
  const pendingRead = Promise.withResolvers();
  const releaseRead = Promise.withResolvers();
  await page.route("**/api/app/chats?**", async route => {
    const cursor = JSON.parse(new URL(route.request().url()).searchParams.get("before"));
    if (cursor?.[1] === "p-42") {
      pendingRead.resolve();
      await releaseRead.promise;
    }
    await route.continue();
  });
  await bottomButton.waitFor({state:"hidden"});
  await marks.nth(42).press("Enter");
  await pendingRead.promise;
  assert.equal(await page.textContent("#pinned"), "false", "leave follow mode before the requested rows mount");
  const area = await scroller.boundingBox();
  await page.mouse.move(area.x + 180, area.y + 100);
  await page.mouse.wheel(0, -120);
  await page.waitForFunction(() => {
    const el = document.querySelector("[data-chat-history-scroll]");
    return el.scrollHeight - el.clientHeight - el.scrollTop > 50;
  });
  releaseRead.resolve();
  await page.waitForLoadState("networkidle");
  assert.equal(await scroller.locator('[data-conversation-item-id="p-42"]').count(), 0, "a late page cannot undo manual reading");
  await page.mouse.wheel(0, 600);
  await bottomButton.waitFor({state:"hidden"});
  await marks.nth(17).hover();
  await page.waitForFunction(() => document.querySelector("[data-chat-position-preview]")?.textContent.includes("Archived answer 17"));
  assert.ok(navigationReads.some(cursor => cursor?.[1] === "p-17" && cursor[2] === "after"));
  assert.equal(await page.locator('[data-conversation-item-id="p-17"]').count(), 0, "a split preview leaves the main window alone");
  const remote = rail.getByRole("button",{name:/Archived prompt 3$/});
  await remote.hover();
  await page.waitForFunction(() => document.querySelector("[data-chat-position-preview]")?.textContent.includes("Archived answer 3"));
  assert.equal(await page.locator('[data-conversation-item-id="p-3"]').count(), 0, "hover only loads the off-window preview");
  const delayed = Promise.withResolvers();
  const started = Promise.withResolvers();
  await page.route("**/api/app/chats?**", async route => {
    const cursor = JSON.parse(new URL(route.request().url()).searchParams.get("before"));
    if (cursor?.[1] === "p-19") {
      started.resolve();
      await delayed.promise;
    }
    await route.continue();
  });
  await marks.nth(19).hover();
  await started.promise;
  await remote.press("Enter");
  delayed.resolve();
  await page.locator('[data-conversation-item-id="p-3"]').waitFor();
  await page.waitForFunction(()=>document.querySelector("[data-chat-position-marker][aria-current=location]")?.getAttribute("aria-label")?.includes("Archived prompt 3"));
  assert.equal(await page.locator('[data-conversation-item-id="p-79"]').count(), 0, "jump replaces the tail with the target page");
  await page.waitForFunction(() => {
    const node = document.querySelector('[data-conversation-item-id="p-3"]');
    const container = document.querySelector("[data-chat-history-scroll]");
    return node && Math.abs(node.getBoundingClientRect().top - container.getBoundingClientRect().top) < 2;
  });
  await marks.nth(3).hover();
  await page.waitForFunction(() => document.querySelector("[data-chat-position-preview]")?.textContent.includes("Archived answer 3"));
  assert.doesNotMatch(await preview.textContent(), /Archived answer 19/);
  assert.ok(navigationReads.some(cursor => cursor?.[1] === "p-3" && cursor[2] === "around"));
  for (const index of [61, 8]) {
    const id = "p-" + index;
    assert.equal(await scroller.locator(`[data-conversation-item-id="${id}"]`).count(), 0);
    if (index === 61) await marks.nth(index).click();
    else await marks.nth(index).press("Enter");
    await page.waitForFunction(id => {
      const row = document.querySelector(`[data-conversation-item-id="${id}"]`);
      const el = document.querySelector("[data-chat-history-scroll]");
      return row && Math.abs(row.getBoundingClientRect().top - el.getBoundingClientRect().top) < 2;
    }, id);
    await page.waitForLoadState("networkidle");
    assert.ok(Math.abs((await scroller.locator(`[data-conversation-item-id="${id}"]`).boundingBox()).y - area.y) < 2,
      "re-measuring the new window keeps the selected turn aligned");
  }
  await bottomButton.click();
  await bottomButton.waitFor({state:"hidden"});
  await scroller.locator('[data-conversation-item-id="p-79"]').waitFor();
  assert.deepEqual(errors, []);
  console.log("PASS: intra-message folds, completion, reflow, physical limits, workspace rail, 80 turns, click and keyboard jump, reading position, streaming follow, chat switch, narrow layout; restored running summaries stay open until terminal.");
} finally { await browser?.close(); await new Promise(r => server.close(r)); }
