import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { createRequire } from "node:module";
import { build } from "esbuild";
import postcss from "postcss";
import tailwind from "tailwindcss";
import {readFileSync} from "node:fs";
const css=(await postcss([tailwind("tailwind.config.ts")]).process("@tailwind base; @tailwind utilities;",{from:undefined})).css;

const root = process.cwd();
const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const bundled = await build({
  stdin: { resolveDir: root, loader: "tsx", contents: `
    import React, {useState} from 'react';
    import {createRoot} from 'react-dom/client';
    import {bindChatQueue} from './src/features/chat/turns/chat-queue';
    import {ChatPresentation} from './src/components/chat/chat-presentation';
    import {ChatWorkspace} from './src/components/chat/chat-workspace';
    import {ChatHistory} from './src/components/chat/chat-history';
    import {ChatInputDock} from './src/components/chat/chat-input-dock';
    import {PendingQueue} from './src/components/chat/pending-queue';
    window.queueCalls=[];
    window.nextQueueActionFailure=null;
    const finishQueueAction=async action=>{
      if(window.delayQueueAction) await new Promise(resolve=>setTimeout(resolve,100));
      if(window.nextQueueActionFailure?.action!==action)return "completed";
      const outcome=window.nextQueueActionFailure.outcome;
      window.nextQueueActionFailure=null;
      return outcome;
    };
    function Fixture(){
      const pending={id:'queued-turn-1',text:'待发送提示',attachments:[{id:'queued-image',name:'model.png',size:9,type:'image/png',dataUrl:'data:image/png;base64,AA=='}],queueStatus:'queued',composerQueued:true};
      const [queued,setQueued]=useState([pending]);
      const [sent,setSent]=useState(false);
      window.queueState=queued;
      window.setQueueText=text=>setQueued(current=>current.map(turn=>({...turn,text})));
      window.setDeferredStatus=queueStatus=>setQueued([{...pending,queueStatus,deferredSteer:true}]);
      window.setQueuePhase=queueTransition=>setQueued(current=>current.map(turn=>({...turn,queueTransition})));
      window.markSent=()=>{setQueued([]);setSent(true);};
      window.restoreQueue=()=>setQueued([pending]);
      window.stackQueue=()=>setQueued(Array.from({length:7},(_,index)=>({...pending,id:'stack-'+index,text:'Message '+(index+1)})));
      const [input,setInput]=useState('');
      const edit=async id=>{const turn=queued.find(turn=>turn.id===id);window.queueCalls.push({kind:'edit',id,attachments:turn.attachments});const outcome=await finishQueueAction('edit');if(outcome!=='completed'){setQueued(current=>current.map(item=>item.id===id?{...item,queueActionError:{action:'edit',failure:outcome}}:item));return;}setInput(turn.text);setQueued(current=>current.filter(turn=>turn.id!==id));};
      const remove=async id=>{window.queueCalls.push({kind:'remove',id});const outcome=await finishQueueAction('remove');if(outcome!=='completed'){setQueued(current=>current.map(item=>item.id===id?{...item,queueActionError:{action:'remove',failure:outcome}}:item));return;}setQueued(current=>current.filter(turn=>turn.id!==id));};
      const steer=async id=>{window.queueCalls.push({kind:'steer',id});const outcome=await finishQueueAction('steer');if(outcome!=='completed')setQueued(current=>current.map(item=>item.id===id?{...item,queueActionError:{action:'steer',failure:outcome}}:item));};
      const actions=bindChatQueue("queue-owner",queued,{
        validateMessageAttachmentCounts:files=>files.length===1 && files[0].name==="model.png",
        removeQueuedTurn:(id,owner)=>{window.removeOwner=owner;return remove(id);},
        steerQueuedTurn:(id,owner)=>{window.steerOwner=owner;return steer(id);},
      });
      const conversation=[{id:'old',type:'user',text:'已发送历史'},{id:'queued-user',type:'user',text:'待发送提示',queuedFrom:!sent,queueStatus:sent?undefined:'queued'}];
      return <ChatPresentation conversation={conversation} sessionHandoffSourceChatId="fixture" runtimeRuns={[]} agentQuestions={[]} editingItemId="" onAnswerQuestion={()=>{}} onDismissQuestion={()=>{}}>
        {({history,dock})=><ChatWorkspace history={<ChatHistory view={history} projectPromptTitle="" hasQueue={queued.length>0} sending={true}
          backgroundGoalDeliveries={[]} backgroundGoalProviderWarnings={[]} onBackgroundGoalCatchUpRendered={()=>{}} onBackgroundGoalProviderWarningsRendered={()=>{}} onBackgroundGoalCatchUpDismiss={()=>{}}
          onBeginReading={()=>{}} onRevealConversationItem={()=>{}} conversationEndRef={null} onConversationMouseUp={()=>{}} onConversationScroll={()=>{}} showScrollToBottom={false} onScrollToBottom={()=>{}}
          pendingApprovalForResponse={()=>null} approvalActions={{}} latestRetryableItemId="" latestEditableUserItemId="" editingText="" editingAttachments={[]}
          onEditItemChangeText={()=>{}} onEditItemRemoveAttachment={()=>{}} onCopyItem={async()=>false} onRetryItem={()=>{}} onEditItem={()=>{}} onEditItemSave={()=>{}} onEditItemCancel={()=>{}}
          onApprove={()=>{}} onReject={()=>{}} onModifyApproval={()=>{}} onOpenDoctor={()=>{}} onSaveOperationAsSkill={()=>{}}/>}
        dock={<ChatInputDock view={dock} input={input} setInput={setInput} sending={true} queueAllowed={true} onSubmit={()=>{}}
          onQueue={()=>{}} onSteerNow={()=>{}} onSwitchMode={()=>{}} commands={[]} actions={[]} attachments={[]} projects={[]}
          activeGoal={null} disabledReason="" scopedPendingApprovals={[]} approvalActions={{}}
          onApprove={()=>{}} onReject={()=>{}} onModifyApproval={()=>{}}
          queue={queued.length ? sending=><PendingQueue queued={queued} sending={sending} onEditQueuedTurn={edit} onRemoveQueuedTurn={actions.remove}
            onSteerQueuedTurn={actions.steer} onResumeQueue={()=>{}} onCancelQueue={()=>{}}/> : undefined} />}/>}
      </ChatPresentation>;
    }
    createRoot(document.getElementById('root')).render(<Fixture/>);
  ` },
  bundle: true,
  write: false,
  format: "iife",
  platform: "browser",
  jsx: "automatic",
  plugins: [{
    name: "pending-queue-stubs",
    setup(plugin) {
      const baseline = process.env.VRCFORGE_QUEUE_BASELINE;
      if (baseline) {
        plugin.onLoad({ filter: /[\\/](pending-queue|chat-input-dock|chat-presentation)\.tsx$/ }, ({ path }) => ({
          loader: "tsx",
          contents: execFileSync("git", ["show", `${baseline}:src/components/chat/${path.split(/[\\/]/).at(-1)}`], { encoding: "utf8" }),
        }));
      }
      const mocks = {
        "./composer": 'export const Composer=(props)=>React.createElement("textarea",{"data-composer":true,"aria-label":"composer",value:props.input,onChange:()=>{}});',
        "./agent-question-card": 'export const AgentQuestionCard=()=>null,isManualActionQuestion=()=>false;',
        "./conversation-timeline": 'export const SharedTurnProcessHeader=()=>null,approvalReceiptStatus=()=>undefined;',
        "./chat-markdown": 'export const ChatMarkdown=()=>null;',
        "./chat-fork-boundary": 'export const ChatForkBoundary=()=>null,ChatForkCheckpointNotice=()=>null;',
        "../ui/action-dialog": 'export const ActionDialog=()=>null;',
        "../../hooks/use-chat-input-prediction": 'export const useChatInputPrediction=()=>({suggestion:null,onInputActivity:()=>{},dismiss:()=>{}});',
        "../../hooks/use-composer-draft": 'export const useComposerDraftSubscription=(_store,_scope,{input,attachments})=>({input,attachments,unityCaptureRequested:false});',
        "../../hooks/use-runtime-turn-continuation": 'export const projectAgentQuestionContinuation=()=>({}),questionContinuationCancelTarget=()=>null,questionContinuationDisplay=()=>"pending";',
        "../../hooks/use-chat-question-sources": 'export const useChatQuestionSources=()=>({});',
        "../../lib/chat-question-dock": 'export const useQuestionDockPresentation=()=>null;',
        "./background-goal-catch-up-card": "export const BackgroundGoalCatchUpCard=()=>null;",
        "./conversation-card": 'export const MessageDateSeparator=()=>null,StreamingPhaseStatus=()=>null;export const ConversationCard=({item})=>React.createElement("p",{"data-history-item":item?.id},item?.text||"history item");',
        "./session-handoff-card": "export const SessionHandoffCard=()=>null;",
        "./session-handoff-send": "export const SessionHandoffSend=()=>null;",
        "../approvals/scoped-pending-approval-card": "export const ScopedPendingApprovalCard=()=>null;",
        "../ui/button": 'export const Button=({children,size,variant,...props})=>React.createElement("button",{...props,style:{width:size==="icon-sm"?32:undefined,height:size==="icon-sm"?32:undefined}},children);',
        "../../lib/path-to-skill-context": "export const matchPathToSkillRuntimeOperation=()=>null;",
        "../../lib/chat-thread": "export const mergeConversationTimelineItems=x=>x;",
      };
      plugin.onResolve({filter:/^react-i18next$/},()=>({path:"translation",namespace:"mock"}));
      plugin.onResolve({filter:/^lucide-react$/},()=>({path:"icons",namespace:"mock"}));
      plugin.onLoad({filter:/.*/,namespace:"mock"},args=>({resolveDir:root,contents:args.path==="icons"
        ? 'import React from "react";export const AlertTriangle=()=>null,Archive=()=>null,ArrowDown=()=>null,ArrowUp=()=>null,ArrowUpRight=()=>null,ChevronRight=()=>null,Camera=()=>null,Check=()=>null,ChevronDown=()=>null,ClipboardList=()=>null,Globe=()=>null,HelpCircle=()=>null,ListEnd=()=>null,Loader2=(props)=>React.createElement("span",props),MessageSquare=()=>null,Minus=()=>null,MousePointer2=()=>null,Network=()=>null,Paperclip=()=>null,Pause=()=>null,Pencil=()=>null,Play=()=>null,Plus=()=>null,RotateCcw=()=>null,Shield=()=>null,ShieldAlert=()=>null,ShieldCheck=()=>null,Square=()=>null,Target=()=>null,X=()=>null;'
        : 'export const initReactI18next={};export const useTranslation=()=>({t:key=>key});'}));
      plugin.onResolve({filter:/.*/},args=>(["chat-workspace.tsx","chat-presentation.tsx","chat-history.tsx","chat-input-dock.tsx","pending-queue.tsx"].some(name=>args.importer.endsWith(name)))&&mocks[args.path]
        ? {path:args.path,namespace:"pending-queue"}:undefined);
      plugin.onLoad({filter:/.*/,namespace:"pending-queue"},args=>({contents:`import React from 'react';${mocks[args.path]}`,resolveDir:root}));
    },
  }],
});

const browser = await chromium.launch({ channel: "msedge", headless: true });
try {
  const page = await browser.newPage();
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("console", message => { if(message.type()==="error") errors.push(message.text()); });
  await page.setContent('<div id="root"></div>');
  await page.addStyleTag({content:css+readFileSync("src/theme.css","utf8")});
  await page.addScriptTag({ content: bundled.outputFiles[0].text });
  const row = page.locator('[data-chat-pending-turn="queued-turn-1"]');
  await row.waitFor().catch(cause=>{throw new Error(`pending queue fixture did not render: ${errors.join(" | ") || cause.message}`);});
  assert.doesNotMatch(await page.locator("[data-chat-pending-queue]").innerText(), /chat\.(queued|pendingQueue)/);
  for (const [state, label] of [["queued", "chat.queued"], ["delivery_unverified", "chat.deliveryUnverifiedShort"], ["paused", "chat.paused"]]) {
    await page.evaluate(status => window.setDeferredStatus(status), state);
    await page.waitForFunction(text => document.querySelector("[data-chat-pending-turn]")?.innerText.includes(text), label);
    assert.equal(await row.getByRole("status").innerText(), label, "the visible row distinguishes a deferred steer from an uncertain delivery");
  }
  await page.evaluate(() => window.restoreQueue());
  assert.equal(await page.locator("[data-chat-history-scroll] [data-history-item='queued-user']").count(), 0, "pending queued user input is hidden from sent history");
  assert.equal(await page.locator("[data-chat-history-scroll] [data-history-item='old']").innerText(), "已发送历史", "ordinary sent history remains visible");
  assert.equal(await row.locator("[data-chat-pending-turn-preview]").innerText(), "待发送提示", "queued message appears as a compact preview above composer");
  assert.equal(await row.locator("[data-chat-pending-turn-attachments] img").getAttribute("alt"), "model.png");
  for (const phase of ["enqueue", "dispatch", undefined]) {
    await page.evaluate((value) => window.setQueuePhase(value), phase);
    await page.waitForFunction((value)=>window.queueState[0].queueTransition===value, phase);
    assert.equal(await row.locator(".animate-spin").count(),0,"queued work never shows an activity spinner");
  }
  for (const width of [1100, 700]) {
    await page.setViewportSize({width,height:900});
    await page.evaluate(()=>window.setQueueText(('很长的引导消息\n').repeat(300)));
    await page.waitForFunction(()=>document.querySelector('[data-chat-pending-turn-preview]').textContent.length>1000);
    const rect=await row.boundingBox();
    assert.ok(rect.height<=48,'long multiline messages stay in one compact row');
    const preview=await row.locator('[data-chat-pending-turn-preview]').evaluate(el=>({whiteSpace:getComputedStyle(el).whiteSpace,overflow:el.scrollWidth>el.clientWidth}));
    assert.equal(preview.whiteSpace,'nowrap'); assert.equal(preview.overflow,true);
  }
  await page.evaluate(()=>window.setQueueText('待发送提示'));
  await page.setViewportSize({width:1100,height:900});
  assert.equal(await row.locator("[data-chat-pending-turn-steer]").getAttribute("aria-label"), "chat.sendQueuedNow");
  await row.locator("[data-chat-pending-turn-steer]").click();

  await row.locator("[data-chat-pending-turn-edit]").click();
  assert.equal(await page.locator('[data-composer]').inputValue(), '待发送提示', 'edit returns the complete message to the main composer');
  assert.equal(await row.count(),0,'editing withdraws the queued row instead of sending again');
  await page.evaluate(()=>window.restoreQueue());
  await row.locator("[data-chat-pending-turn-remove]").click();
  assert.equal(await row.count(), 0, "cancel removes the pending row");
  assert.deepEqual(await page.evaluate(()=>[window.removeOwner,window.steerOwner]), ["queue-owner","queue-owner"]);
  assert.deepEqual(await page.evaluate(()=>window.queueCalls), [
    {kind:'steer',id:'queued-turn-1'},
    {kind:'edit',id:'queued-turn-1',attachments:[{id:'queued-image',name:'model.png',size:9,type:'image/png',dataUrl:'data:image/png;base64,AA=='}]},
    {kind:'remove',id:'queued-turn-1'},
  ]);
  await page.evaluate(()=>{window.restoreQueue();window.nextQueueActionFailure={action:'steer',outcome:'timed_out'};});
  await row.locator('[data-chat-pending-turn-steer]').click();
  await row.locator('[data-chat-pending-action-status]').waitFor();
  assert.equal(await row.locator('[data-chat-pending-action-status]').innerText(),'chat.queueActionTimedOut');
  assert.equal(await row.count(),1,'a timed out steer keeps the original message available');
  assert.equal(await row.locator('[data-chat-pending-turn-steer]').isDisabled(),false,'a failed action can be retried');
  await page.evaluate(()=>{window.setDeferredStatus('paused');window.nextQueueActionFailure={action:'edit',outcome:'failed'};});
  await row.locator('[data-chat-pending-turn-edit]').click();
  await page.waitForFunction(()=>document.querySelector('[data-chat-pending-action-status]')?.textContent==='chat.queueActionFailed');
  assert.equal(await row.count(),1,'a failed edit keeps the original message queued');
  await page.evaluate(()=>window.nextQueueActionFailure={action:'remove',outcome:'timed_out'});
  await row.locator('[data-chat-pending-turn-remove]').click();
  await page.waitForFunction(()=>document.querySelector('[data-chat-pending-action-status]')?.textContent==='chat.queueActionTimedOut');
  assert.equal(await row.count(),1,'a timed out cancellation keeps the original message queued');
  await page.evaluate(()=>{window.nextQueueActionFailure=null;window.restoreQueue();});
  await page.evaluate(()=>window.stackQueue());
  const scroll = page.locator("[data-chat-pending-queue-scroll]");
  await page.waitForFunction(()=>document.querySelector("[data-chat-pending-queue-scroll]")?.scrollTop>0);
  assert.equal(await scroll.locator("[data-chat-pending-turn]").count(), 7);
  const stack = await scroll.evaluate((el) => ({
    height: el.clientHeight,
    contentHeight: el.scrollHeight,
    rowHeight: el.firstElementChild.getBoundingClientRect().height,
    scrollTop: el.scrollTop,
  }));
  assert.equal(stack.height, stack.rowHeight * 5, "only five queued rows fit in the scroll region");
  assert.equal(stack.scrollTop, stack.contentHeight - stack.height, "new rows reveal the end of the queue");
  const composerBox = await page.locator("[data-composer]").boundingBox();
  await scroll.hover();
  await page.mouse.wheel(0, -300);
  await page.waitForFunction(()=>document.querySelector("[data-chat-pending-queue-scroll]")?.scrollTop===0);
  assert.equal((await page.locator("[data-composer]").boundingBox()).y, composerBox.y, "wheel only scrolls queued messages");
  await page.evaluate(()=>window.markSent());
  await page.locator("[data-chat-history-scroll] [data-history-item='queued-user']").waitFor();
  assert.equal(await page.locator("[data-chat-pending-queue]").count(),0,"the queue row yields to one sent user message");
  assert.deepEqual(errors, []);
  console.log("chat pending queue: hidden from history, editable, steerable, and removable");
} finally {
  await browser.close();
}
