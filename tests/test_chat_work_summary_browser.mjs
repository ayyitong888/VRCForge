import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { createServer } from "node:http";
import { execFileSync } from "node:child_process";
import { readFile } from "node:fs/promises";
import { build } from "esbuild";
import postcss from "postcss";
import tailwindcss from "tailwindcss";

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const baseline = process.env.VRCFORGE_TIMELINE_BASELINE_REF;
const style = (await readFile("src/styles.css", "utf8")).replace('@import "./theme.css";',await readFile("src/theme.css", "utf8"));
const css = (await postcss([tailwindcss("./tailwind.config.ts")]).process(style, {from:"src/styles.css"})).css;
const result = await build({ stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
import {publishRuntimeTurnDelta} from './src/lib/live-chat-turn';
import {copyableAgentDialogueText} from './src/lib/conversation-utils';
import React, {useState} from 'react'; import {createRoot} from 'react-dom/client';
import {ConversationCard} from './src/components/chat/conversation-card'; import {ChatPresentation} from './src/components/chat/chat-presentation'; import {ChatHistory} from './src/components/chat/chat-history'; import {questionAnswerItem} from './src/lib/question-answer'; import {initializeI18n} from './src/i18n';
import {normalizeAgentRuntimeTimelineEvent} from './src/lib/chat-streaming';
import {materializeRuntimeTimeline,mergeRuntimeTimelines} from './src/lib/chat-timeline-presentation';
import {responseFromRuntimeTurnEvent} from './src/hooks/use-runtime-turn-continuation';
const e=(id,sequence,kind,payload)=>({id,sequence,kind,payload,timestamp:new Date(2026,0,1,0,0,sequence).toISOString()});
const timeline=[e('progress',0,'assistant',{summary:'Inspecting outfit bindings.',phase:'commentary'}),
e('a',1,'tool_call',{actionId:'a',tool:'vrcforge_list_directory',status:'started'}),e('ar',2,'tool_result',{actionId:'a',tool:'vrcforge_list_directory',status:'ok'}),
e('b',3,'tool_call',{actionId:'b',tool:'vrcforge_read_text_file',status:'started'}),e('br',4,'tool_result',{actionId:'b',tool:'vrcforge_read_text_file',status:'failed',summary:'Historical read failure'}),
e('final',5,'assistant',{summary:'The follow-up inspection completed.',phase:'final_answer',status:'done'})];
const durationTimeline=(seconds)=>[
 e('duration-start-'+seconds,0,'tool_call',{actionId:'duration-'+seconds,tool:'vrcforge_list_directory',status:'started'}),
 {...e('duration-end-'+seconds,seconds,'tool_result',{actionId:'duration-'+seconds,tool:'vrcforge_list_directory',status:'ok'}),sequence:1},
];
const directoryRoot='D:'+String.fromCharCode(92)+'Avatar';
const directoryFile=directoryRoot+String.fromCharCode(92)+'Material-'.repeat(30)+'.mat';
const item={id:'history',type:'agent',response:{clientTurnId:'history-turn',plan:{nextStep:'done',reply:'The follow-up inspection completed.'},timeline,
steps:[{actionId:'a',kind:'tool',result:{path:directoryRoot,totalCount:28,hasMore:true,truncated:true,
  entries:[{name:'Body material',path:directoryFile,type:'file'}]}}]}};
const revised={...item,id:'revised',response:{...item.response,timeline:[
  ...timeline.slice(0,-1),e('draft',4,'assistant',{phase:'final_answer',summary:'Earlier inspection result.'}),timeline.at(-1),
]}};
const mixedReceipts={...item,id:'mixed-receipts',response:{...item.response,steps:[],timeline:[
  ...['not_executed','done','not_executed'].map((status,i)=>e('receipt-'+i,i,'tool_result',{tool:'vrcforge_set_property',actionId:'edit-'+i,status})),
  timeline.at(-1),
]}};
const toolListItem=(count)=>({
  id:'tool-list-'+count,type:'agent',response:{clientTurnId:'tool-list-turn-'+count,plan:{nextStep:'done',reply:'Inspection finished.'},
  timeline:Array.from({length:count},(_,i)=>[
    e('list-call-'+i,i*2,'tool_call',{actionId:'list-'+i,tool:'vrcforge_read_text_file',status:'started'}),
    e('list-result-'+i,i*2+1,'tool_result',{actionId:'list-'+i,tool:'vrcforge_read_text_file',status:'ok'}),
  ]).flat(),
  steps:Array.from({length:count},(_,i)=>({kind:'tool',actionId:'list-'+i,result:{path:'file-'+i+'.txt',content:'Exact receipt '+i}})),
}});
const mixedToolItem={id:'mixed-tools',type:'agent',response:{clientTurnId:'mixed-tools-turn',plan:{nextStep:'done',reply:'Completed.'},timeline:['vrcforge_read_text_file','vrcforge_read_text_file','vrcforge_read_text_file','vrcforge_execute_shell','vrcforge_execute_shell','vrcforge_list_internal_tool_blocks','vrcforge_progress_update'].flatMap((tool,i)=>[e('mixed-call-'+i,i*2,'tool_call',{actionId:'mixed-'+i,tool,status:'started'}),e('mixed-result-'+i,i*2+1,'tool_result',{actionId:'mixed-'+i,tool,status:'ok'})])}};
const edits={...item,id:'mixed-edits',response:{...item.response,steps:[],timeline:[
  'execute_shell','read_text_file','edit_file','edit_file','edit_file','search_text','find_files','execute_shell',
].map((tool,i)=>e('action-'+i,i,'tool_result',{tool:'vrcforge_'+tool, actionId:'op-'+i, status:'ok',
  fileTargetId:[undefined,1,2,2,3][i],targetLabel:'same-name'}))}};
const commands={...item,id:'just-commands',response:{...item.response,steps:[],timeline:edits.response.timeline.filter(e=>e.payload.tool==='vrcforge_execute_shell')}};
const moreActivities={...item,id:'more-activities',response:{...item.response,steps:[],timeline:[
  ...[
    ['web_search','web_fetch'],['read_local_image','read_local_image'],['capture_scene_view'],['get_property'],
    ['list_directory'],['progress_update'],['ask_user'],['read_tool_result'],['list_internal_tool_blocks'],
  ].flatMap((tools,i)=>[
    ...tools.map((tool,j)=>e('task-'+i+'-'+j,3*i+j,'tool_result',{tool:'vrcforge_'+tool,actionId:'a-'+i+'-'+j,status:'ok'})),
    e('comment-'+i,3*i+2,'assistant',{phase:'commentary',summary:'Step '+i}),
  ]),
  e('task-ask-fail',40,'tool_result',{tool:'vrcforge_ask_user',actionId:'a-ask-fail',status:'failed'}),
  e('comment-ask-fail',41,'assistant',{phase:'commentary',summary:'Step fail'}),
]}};
const durationItem=(id,seconds)=>({id,type:'agent',response:{clientTurnId:id+'-turn',plan:{nextStep:'done',reply:'duration fixture'},timeline:durationTimeline(seconds)}});
const liveThought={type:'streaming',id:'thought',clientTurnId:'thought',text:''};
window.sendPart=delta=>publishRuntimeTurnDelta(liveThought,delta);
const reasoningEvent=e('r1',0,'reasoning',{itemId:'r',regime:'raw',durationMs:3100,summary:'Visible reasoning'});
const statusTools={id:"status-tools",type:"agent",response:{clientTurnId:"status-tools",plan:{nextStep:"done"},timeline:[
  e("fail",0,"tool_result",{tool:"vrcforge_install_unity_core",status:"failed"}),
  e("split",1,"assistant",{phase:"commentary",summary:"Checking packages"}),
  ...["done","done","done","failed","not_executed"].map((status,i)=>e("pkg"+i,2+i,"tool_result",{
    tool:"vrcforge_import_outfit_package",targetLabel:"Package"+i,status,actionId:"pkg"+i})),
  e("split2",7,"assistant",{phase:"commentary",summary:"Next project"}),
  e("prep",8,"tool_call",{tool:"vrcforge_open_unity_project",targetLabel:"Fixture",status:"prepared"}),
]}};
const reopened={id:'reopen',type:'agent',response:{clientTurnId:'reopen',plan:{nextStep:'done',reply:'Public answer'},timeline:[
  reasoningEvent,e('stored-summary',0,'reasoning',{regime:'summary',itemId:'archived',summary:'Saved summary',durationMs:2500}),
  ...['install_unity_core','open_unity_project','core_upgrade_status','doctor_report'].map((name,i)=>
    e('tool'+i,i+1,'tool_result',{tool:'vrcforge_'+name,targetLabel:'Fixture',status:'ok'})),
  e('answer',6,'assistant',{phase:'final_answer',summary:'Public answer',authorRole:'model'})]}};
window.copied=copyableAgentDialogueText(reopened.response);
const pending={id:'pending',type:'streaming',clientTurnId:'pending-turn',text:'',timeline:[e('p',0,'tool_call',{actionId:'p',tool:'vrcforge_write_file',status:'prepared'})]};
const recovered={id:'recovered',type:'streaming',clientTurnId:'recovered-turn',text:'',timeline:[e('r1',0,'tool_call',{actionId:'r1',tool:'unity_bind_execution_target',status:'started'}),e('r1r',1,'tool_result',{actionId:'r1',tool:'unity_bind_execution_target',status:'ok'}),e('r2',2,'tool_call',{actionId:'r2',tool:'unity_get_gameobject',status:'started'}),e('r2r',190,'tool_result',{actionId:'r2',tool:'unity_get_gameobject',status:'ok'})]};
const recoveredAgent={id:'recovered-agent',type:'agent',response:{sessionId:'session-recovered',clientTurnId:'recovered-agent-turn',status:'running',plan:{nextStep:'continue',reply:'Partial response'},timeline:[e('recovered-agent-call',0,'tool_call',{actionId:'recovered-agent-action',tool:'vrcforge_read_text_file',status:'started'})]}};
const legacySteps={id:'steps-only',type:'agent',response:{clientTurnId:'steps-only-turn',plan:{nextStep:'done'},steps:[
  {kind:'tool',tool:'inspect_first',status:'failed',result:{error:'Step failure'}},
  {kind:'tool',tool:'inspect_follow_up',status:'approval_pending'},
  {kind:'assistant',authorRole:'model',summary:'Saved step answer.'},
]}};
const interrupted={id:'interrupted',type:'agent',response:{clientTurnId:'interrupted-turn',status:'interrupted',continuationSource:'foreground_interrupted',plan:{nextStep:'interrupted',reply:'Accepted partial model text.'},timeline:[e('earlier',0,'assistant',{summary:'Earlier public update.',phase:'commentary'})]}};
const questionInterrupted={id:'question-interrupted',type:'agent',response:{turnId:'interrupted:question:receipt',continuationSource:'question_answered',plan:{planner:'runtime',nextStep:'needs_user_action',reply:'Your answer was saved, but the task continuation stopped. Native continuation has already been settled.'}}};
const questionReceipt={questionId:'visual-review',question:'Review the avatar from the front.',questionFeedbackRevision:1};
const skipped=questionAnswerItem({...questionReceipt,selectedOptionId:'skip'},'Skip');
const typed=questionAnswerItem({...questionReceipt,selectedOptionId:'custom'},'Skipped');
const legacy=questionAnswerItem(questionReceipt,'Skipped');
const visualReview=questionAnswerItem({...questionReceipt,kind:'visual_checkpoint',selectedOptionId:'request-adjustment'},'Hand and lower legs need review.');
const normal=questionAnswerItem({...questionReceipt,selectedOptionId:'custom'},'Keep the navy outfit.',[
  {id:'avatar-review',type:'image/png',name:'review.png',dataUrl:'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j05kAAAAASUVORK5CYII='},
]);
const longReply=questionAnswerItem({...questionReceipt,header:'Review',question:'Review the avatar from all angles. '.repeat(6).trim()},'Keep every detail visible. '.repeat(10).trim());
const withPlannerStep={id:'planner-step',type:'agent',response:{plan:{nextStep:'failed',reply:'Legacy unproven text.',businessStatus:{code:'project_not_selected',message:'Choose a project to continue.'}},steps:[{kind:'planner',status:'failed',summary:'Internal planner output'}]}};
const transitionTimeline=[e('transition-call',0,'tool_call',{actionId:'transition-action',tool:'vrcforge_read_text_file',status:'started'}),e('transition-result',1,'tool_result',{actionId:'transition-action',tool:'vrcforge_read_text_file',status:'ok'})];
const settledStaleItem={id:'settled-stale',type:'agent',response:{clientTurnId:'settled-stale-turn',status:'completed',plan:{nextStep:'done',reply:'Settled summary.'},timeline:[
  e('s-c1',0,'tool_call',{actionId:'s1',tool:'vrcforge_read_text_file',status:'started'}),
  e('s-c2',1,'file_edit',{actionId:'s2',tool:'vrcforge_edit_file',status:'running'}),
  e('s-c3',2,'command',{actionId:'s3',tool:'vrcforge_execute_shell',status:'pending'}),
  e('s-sub',3,'subagent',{label:'Inspect mesh',status:'started',subagentRole:'research'}),
  e('s-sub-wait',4,'tool_call',{actionId:'s4',tool:'vrcforge_wait_for_subagent',status:'pending'}),
  e('s-c4',5,'tool_call',{actionId:'s5',tool:'vrcforge_find_files',status:'prepared'}),
  e('s-final',6,'assistant',{summary:'Settled summary.',phase:'final_answer',status:'done'}),
],steps:[{actionId:'s1',kind:'tool',result:{path:'VeryLongFolderName/SubFolderName/TargetAvatarComponentFile.cs'}}]}};
function HistoryFeedRegression(){
  const [backfillCalls,setBackfillCalls]=useState(0);
  const noop=()=>{};
  const endRef=React.useRef(null);
  const sharedUser={id:'shared-user-1',type:'user',clientTurnId:'shared-turn',text:'Deduplicated prompt',createdAt:'2026-01-01T00:00:00Z'};
  const histQuestion={id:'hist-question',type:'agent',response:{clientTurnId:'shared-turn',status:'completed',plan:{nextStep:'done',completionGate:{reason:'question_pending',questionId:'old-q'},reply:'First segment'},timeline:[e('hq',0,'tool_call',{actionId:'hqa',tool:'vrcforge_read_text_file',status:'ok'})]}};
  const histTruncated={id:'hist-trunc',type:'agent',response:{clientTurnId:'shared-turn',status:'completed',timelineTruncated:true,plan:{nextStep:'done',reply:'Second segment'},timeline:[e('ht',0,'assistant',{summary:'Preview update',phase:'commentary'})]}};
  const fakePage={key:'hist-trunc',loading:false,failed:false,complete:false,getVersion:()=>0,subscribe:()=>noop,loadFirst:()=>setBackfillCalls(c=>c+1),loadMore:noop,project:x=>x};
  return <div id="history-regression" data-backfill-calls={backfillCalls} style={{height:420}}>
    <ChatPresentation conversation={[sharedUser,histQuestion,histTruncated]} sessionHandoffSourceChatId="hist-chat" agentQuestions={[]} onAnswerQuestion={noop} editingItemId="" runtimeRuns={[]} runtimeSessionId="sess">
      {({history})=><ChatHistory view={history} hasQueue={false} sending={false} projectPromptTitle="Test" hasNewerHistory={true}
        backgroundGoalDeliveries={[]} backgroundGoalProviderWarnings={[]}
        historyTimelinePageFor={entry=>entry.id==='hist-trunc'?fakePage:undefined}
        onBeginReading={noop} onRevealConversationItem={()=>false} onConversationScroll={noop}
        showScrollToBottom={false} onScrollToBottom={noop} conversationEndRef={endRef}
        pendingApprovalForResponse={()=>null} approvalActions={{}} latestRetryableItemId="" latestEditableUserItemId=""
        editingText="" editingAttachments={[]} onEditItemChangeText={noop} onEditItemRemoveAttachment={noop}
        onCopyItem={noop} onRetryItem={noop} onEditItem={noop} onEditItemSave={noop} onEditItemCancel={noop}
        onApprove={noop} onReject={noop} onModifyApproval={noop} onOpenDoctor={noop} onSaveOperationAsSkill={noop} />}
    </ChatPresentation>
  </div>;
}
function RunningToTerminal(){const [terminal,setTerminal]=useState(false); const current=terminal
  ? {id:'transition',type:'agent',response:{clientTurnId:'transition-turn',status:'completed',plan:{nextStep:'done',reply:'The live inspection finished.'},timeline:[...transitionTimeline,e('transition-final',2,'assistant',{summary:'The live inspection finished.',phase:'final_answer',status:'done'})]}}
  : {id:'transition',type:'streaming',clientTurnId:'transition-turn',text:'',timeline:transitionTimeline};
  return <><button id="transition-to-terminal" type="button" onClick={()=>setTerminal(true)}>Finish turn</button><ConversationCard item={current}/></>;}
const pageResult=(id,sequence,pagination)=>e(id,sequence,'tool_result',{actionId:id,tool:'vrcforge_read_tool_result',status:'ok',pagination});
const firstPage=pageResult('first-page',1,{sourceKey:'findings',offset:0,returnedItems:15,totalItems:25,hasMore:true,remainingPages:1});
const differentSource=pageResult('different-source',2,{sourceKey:'other',offset:15,returnedItems:10,totalItems:25,hasMore:false});
const lastPage=pageResult('last-page',3,{sourceKey:'findings',offset:15,returnedItems:10,totalItems:25,hasMore:false});
const unknownPage=normalizeAgentRuntimeTimelineEvent(pageResult('unknown-page',1,{sourceKey:'unknown',offset:5,textLength:3,totalChars:20,hasMore:true}));
const pagesFinishedReply='Read all 25 findings.';
function PaginatedTurn(){
  const [settled,setSettled]=useState(false);
  const [continued,setContinued]=useState(false);
  const timeline=[firstPage,differentSource,...(continued?[lastPage]:[])];
  const receipt=responseFromRuntimeTurnEvent({
    sessionId:'pages',turnId:'page-run',clientTurnId:'paged-turn',
    plan:{nextStep:'done',reply:pagesFinishedReply},
    timeline:[...timeline,e('page-final',4,'assistant',{summary:pagesFinishedReply,phase:'final_answer',status:'done'})],
  });
  const item=settled
    ? {id:'pages',type:'agent',response:{...receipt,timeline:materializeRuntimeTimeline(receipt)}}
    : {id:'pages',type:'streaming',clientTurnId:'paged-turn',text:'',timeline:timeline.map(normalizeAgentRuntimeTimelineEvent)};
  return <><button id="append-next-page" type="button" onClick={()=>setContinued(true)}>Read rest</button>
    <button id="settle-page-turn" type="button" onClick={()=>setSettled(true)}>Settle paged turn</button>
    <ConversationCard item={item}/></>;
}
const partialText='The findings list begins here, then cuts off.';
const partialFinal=e('partial-live',1,'assistant',{
  summary:partialText,phase:'final_answer',status:'output_length_limit',messageId:'partial-final',
});
function TruncatedTurn(){
  const [settled,setSettled]=useState(false);
  const liveEvents=[normalizeAgentRuntimeTimelineEvent(partialFinal)];
  const response=responseFromRuntimeTurnEvent({
    sessionId:'partial-session',turnId:'partial-run',clientTurnId:'partial-turn',
    plan:{nextStep:'output_length_limit',reply:partialText,
      outputTruncation:{reason:'output_limit_exhausted',extensions:3},
      publicMessages:[{id:'partial-final',phase:'final_answer',text:partialText}]},
    timeline:[{...partialFinal,id:'partial-durable'}],
  });
  const item=settled
    ? {id:'partial',type:'agent',response,timeline:mergeRuntimeTimelines(liveEvents,materializeRuntimeTimeline(response))}
    : {id:'partial',type:'streaming',clientTurnId:'partial-turn',text:'',timeline:liveEvents};
  return <><button id="settle-truncation" type="button" onClick={()=>setSettled(true)}>Settle truncated turn</button>
    <ConversationCard item={item}/></>;
}
const truncationRoot=document.createElement('section');
truncationRoot.id='truncated-output';
document.getElementById('root').after(truncationRoot);
const ready=initializeI18n();
void ready.then(()=>createRoot(truncationRoot).render(<TruncatedTurn/>));
void ready.then(()=>createRoot(document.getElementById('root')).render(<><section id="paginated"><PaginatedTurn/></section><section id="unknown-page-count"><ConversationCard item={{id:'unknown-page-count',type:'streaming',clientTurnId:'unknown-page-turn',text:'',timeline:[unknownPage]}}/></section><section id="transition"><RunningToTerminal/></section><section id="active-agent"><ConversationCard item={recoveredAgent} runtimeActive={true}/></section><section id="settled-stale"><ConversationCard item={settledStaleItem}/></section><HistoryFeedRegression/><section id="history"><ConversationCard item={item} developerOptionsEnabled/></section><section id="pending"><ConversationCard item={pending}/></section><section id="steps-only"><ConversationCard item={legacySteps}/></section><section id="interrupted"><ConversationCard item={interrupted}/></section><section id="question-interrupted"><ConversationCard item={questionInterrupted}/></section><section id="turn-failed"><ConversationCard item={{id:"failed",type:"agent",response:{plan:{nextStep:"failed",plannerFailure:{code:"turn_failed"},businessStatus:{code:"turn_failed",message:"The runtime turn failed before it could finish."}}}}}/></section><section id="planner-step"><ConversationCard item={withPlannerStep}/></section><section id="visual-review-answer"><ConversationCard item={visualReview}/></section>{[skipped,typed,legacy,normal,longReply].map((answer,index)=><section key={index} id={'review-'+index}><ConversationCard item={answer}/></section>)}<section id="recovered"><ConversationCard item={recovered}/></section><section id="revised"><ConversationCard item={revised}/></section>
<section id="mixed-receipts"><ConversationCard item={mixedReceipts}/></section>
<section id="edits"><ConversationCard item={edits}/></section>
<section id="status-tools"><ConversationCard item={statusTools}/></section>
<section id="object-scope"><ConversationCard item={{id:'scope',type:'agent',response:{clientTurnId:'scope',plan:{nextStep:'done'},
timeline:['package_install_request','list_avatars','open_unity_project','preview_project_asset_duplicate'].map((name,i)=>
e('scope'+i,i,'tool_result',{actionId:'scope'+i,tool:'vrcforge_'+name,projectLabel:'Workspace',status:'ok',
 targetLabel:['org.example.package',undefined,undefined,'Example.mat'][i]}))}}}/></section>
<section id="live-thought"><ConversationCard item={liveThought} streamingStatus={{}}/></section>
<section id="reopen"><ConversationCard item={reopened}/></section>
<section id="commands"><ConversationCard item={commands}/></section>
<section id="activities"><ConversationCard item={moreActivities}/></section>
<section id="mixed-tools"><ConversationCard item={mixedToolItem}/></section><section id="duration-59m59s"><ConversationCard item={durationItem('duration-59m59s',3599)}/></section><section id="duration-1h"><ConversationCard item={durationItem('duration-1h',3600)}/></section><section id="duration-1h10m45s"><ConversationCard item={durationItem('duration-1h10m45s',4245)}/></section>{[5,6].map(count=><section key={count} id={'tool-list-'+count}><ConversationCard item={toolListItem(count)}/></section>)}</>));
` }, bundle: true, write: false, format: "iife", platform: "browser", jsx: "automatic", plugins: baseline ? [{name:'frozen-timeline-baseline',setup(plugin){plugin.onLoad({filter:/conversation-timeline\.tsx$/},()=>({loader:'tsx',contents:execFileSync('git',['show',baseline+':src/components/chat/conversation-timeline.tsx'],{encoding:'utf8'})}));}}] : [] });
const server = createServer((_, response) => { response.setHeader("Content-Type", "text/html; charset=utf-8"); response.end(`<style>${css}</style><div id="root" style="width:720px"></div><script>${result.outputFiles[0].text.replaceAll("</script", "<\\/script")}</script>`); });
await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
let browser;
try {
  browser = await chromium.launch({headless:true,channel:process.env.VRCFORGE_BROWSER_CHANNEL || "msedge"});
  const page = await browser.newPage(); const errors=[]; page.on('pageerror',e=>errors.push(e.message));
  await page.clock.setFixedTime(new Date(2026, 0, 1, 0, 3, 10));
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  const expandSettledTools = async turn => {
    const elapsed = turn.locator("button[data-activity-toggle]:has([data-chat-turn-elapsed])");
    assert.equal(await elapsed.getAttribute("aria-expanded"), "false", "settled activity starts collapsed");
    assert.equal(await turn.locator("[data-agent-tool-call-group]").count(), 0);
    await elapsed.click();
  };
  const liveThought = page.locator("#live-thought");
  await page.waitForFunction(() => typeof window.sendPart === "function");
  const send = delta => page.evaluate(delta => window.sendPart(delta), delta);
  const part = reasoningDelta => send({ phase:"waiting_for_model", activity:true, providerRequestIndex:1, reasoningDelta });
  const activity = liveThought.locator("[data-chat-current-activity]");
  const label = activity.locator(".chat-current-activity__label[data-active]");
  await send({phase:"waiting_for_model",providerRequestIndex:1,providerRequestStarted:true});
  await part({itemId:"opaque",regime:"opaque",delta:"private"});
  await label.filter({hasText:/^Thinking$/}).waitFor({timeout:3000});
  assert.equal(await activity.innerText(),"Thinking");
  assert.doesNotMatch(await liveThought.innerText(),/private/);
  await part({itemId:"summary",regime:"summary",delta:"# First\n**Checking connection**\n"});
  await part({itemId:"summary",regime:"summary",delta:"Details"});
  await label.filter({hasText:"Details"}).waitFor({timeout:3000});
  assert.deepEqual(await label.locator("strong").allTextContents(), ["Checking connection"]);
  assert.doesNotMatch(await activity.innerText(), /\*\*|Thinking/);
  assert.equal(await label.evaluate(el=>getComputedStyle(el).animationName), "chat-status-shimmer");
  const first = await label.elementHandle();
  await part({itemId:"next",regime:"summary",delta:"Checking final evidence"});
  await part({itemId:"next",regime:"summary",done:true});
  await label.filter({hasText:"Checking final evidence"}).waitFor({timeout:3000});
  assert.ok(await first.evaluate(el=>el.isConnected),"a new summary replaces the old one in place");
  assert.doesNotMatch(await liveThought.innerText(),/Checking connection|Details/);
  await send({phase:"running_tool",runningTool:"vrcforge_read_text_file"});
  await liveThought.locator('[data-vrcforge-streaming-phase="running_tool"]').waitFor({timeout:3000});
  assert.doesNotMatch(await liveThought.innerText(),/Checking final evidence|Thinking/);
  assert.equal(await liveThought.locator("[data-reasoning]").count(),0);
  await send({phase:"waiting_for_model",providerRequestIndex:2,providerRequestStarted:true});
  await label.filter({hasText:/^Thinking$/}).waitFor({timeout:3000});
  await send({reasoningDelta:{itemId:"raw",regime:"raw",delta:"Line of thought\n".repeat(40)}});
  const body = liveThought.locator("[data-agent-process-content]");
  await body.waitFor({timeout:5000});
  assert.equal(await liveThought.locator("[data-reasoning]").count(),1);
  assert.ok(await body.evaluate(el => el.clientHeight <= 160 && el.scrollTop > 0));
  if (process.env.VRCFORGE_UX_SCREENSHOTS) await liveThought.screenshot({path:process.env.VRCFORGE_UX_SCREENSHOTS+"/raw.png"});
  await send({reasoningDelta:{itemId:"mixed",regime:"summary",delta:"Visible alongside the original"}});
  await label.filter({hasText:"Visible alongside the original"}).waitFor({timeout:3000});
  assert.ok(await body.isVisible(),"a summary must not hide the provider's visible original text");
  await send({textDelta:"Answer"});
  await body.waitFor({state:"hidden",timeout:3000});
  assert.doesNotMatch(await liveThought.innerText(),/Visible alongside the original/);
  const reopened = page.locator("#reopen");
  assert.equal(await page.evaluate(()=>window.copied),"Public answer");
  assert.equal(await reopened.locator("[data-reasoning=summary]").count(),0);
  const toggle=reopened.locator("[data-reasoning] button");
  assert.equal(await toggle.getAttribute("aria-expanded"),"false");
  assert.match(await toggle.innerText(),/Thought for 3s/);
  await toggle.click();
  assert.match(await reopened.innerText(),/Visible reasoning/);
  await expandSettledTools(reopened);
  const concrete = reopened.locator("[data-agent-tool-group-title]");
  assert.match(await concrete.innerText(),/Installed Core.*opened Fixture.*checked Core.*checked connection/i);
  assert.ok(await concrete.evaluate(el=>el.parentElement.clientHeight<=44));
  if (process.env.VRCFORGE_UX_SCREENSHOTS) await reopened.screenshot({path:process.env.VRCFORGE_UX_SCREENSHOTS+"/reopen.png"});
  const states=page.locator("#status-tools");
  await expandSettledTools(states);
  const titles=await states.locator("[data-agent-tool-group-title]").allInnerTexts();
  assert.deepEqual(titles,["Install Core","Imported package × 3, import package × 2","Open Fixture"]);
  const scope = page.locator("#object-scope");
  await expandSettledTools(scope);
  const heading = await scope.locator("[data-agent-tool-call-group]").first().innerText();
  assert.match(heading, /package · org\.example\.package/i);
  assert.match(heading, /opened Workspace/i);
  assert.match(heading, /asset · Example\.mat/i);
  assert.doesNotMatch(heading, /avatar · Workspace/i);
  assert.equal(heading.match(/Workspace/g)?.length, 1);
  assert.match(await states.innerText(),/failed|failure/i);
  const truncated = page.locator("#truncated-output");
  const truncatedReply = truncated.getByText("The findings list begins here, then cuts off.", {exact:true});
  await truncatedReply.waitFor();
  assert.equal(await truncated.locator("[data-agent-output-truncated]").count(), 0);
  await truncated.locator("#settle-truncation").click();
  assert.equal(await truncatedReply.count(), 1, "the live and durable public message share one final");
  const truncationStatus = truncated.locator("[data-agent-output-truncated][role=status]");
  assert.equal(await truncationStatus.count(), 1);
  assert.match(await truncationStatus.innerText(), /3 automatic continuations/);
  assert.equal(await truncated.locator("[data-chat-quote-content]").innerText(),"The findings list begins here, then cuts off.");
  const paginated = page.locator("#paginated");
  const pageGroup = paginated.locator("[data-agent-tool-call-group]");
  await pageGroup.locator("[data-agent-tool-group-pagination]").waitFor();
  assert.equal(await pageGroup.locator("[data-agent-tool-group-pagination]").innerText(), "More results available");
  await pageGroup.locator("button").first().click();
  assert.equal(await pageGroup.locator("[data-agent-tool-pagination-more]").innerText(), "1 page remaining");
  assert.match(await pageGroup.locator("[data-agent-tool-pagination]").first().innerText(), /Items 1–15 of 25 read/);
  await paginated.locator("#append-next-page").click();
  assert.equal(await pageGroup.locator("[data-agent-tool-group-pagination], [data-agent-tool-pagination-more]").count(), 0);
  assert.equal(await pageGroup.locator("[data-agent-tool-pagination]").count(), 3, "all page ranges remain visible");
  await paginated.locator("#settle-page-turn").click();
  assert.equal(await paginated.locator("[data-chat-quote-content]").innerText(), "Read all 25 findings.");
  assert.equal(await pageGroup.locator("[data-agent-tool-group-pagination]").count(), 0);
  await expandSettledTools(paginated);
  const pageToggle = pageGroup.locator("button").first();
  if (await pageToggle.getAttribute("aria-expanded") === "false") await pageToggle.click();
  assert.equal(await pageGroup.locator("[data-agent-tool-pagination]").last().innerText(), "Items 16–25 of 25 read");
  const unknownGroup = page.locator("#unknown-page-count [data-agent-tool-call-group]");
  await unknownGroup.locator("button").first().click();
  assert.equal(await unknownGroup.locator("[data-agent-tool-pagination-more]").innerText(), "More results available");
  assert.match(await unknownGroup.locator("[data-agent-tool-pagination]").innerText(), /Characters 6–8 of 20 read/);
  const recovered=page.locator('#recovered');
  const skipped = page.locator('#review-0 [data-question-skipped]');
  await skipped.waitFor({timeout: 5000});
  assert.equal(await skipped.locator('summary').innerText(), 'Skipped confirmation');
  assert.equal(await skipped.getByText('Review the avatar from the front.').isVisible(), false);
  await skipped.locator('summary').click();
  assert.equal(await skipped.getByText('Review the avatar from the front.').isVisible(), true);
  for (const [id, answer] of [['#review-1', 'Skipped'], ['#review-2', 'Skipped'], ['#review-3', 'Keep the navy outfit.']]) {
    const item = page.locator(id);
    assert.equal(await item.locator('[data-question-skipped]').count(), 0, 'only a recorded skip action receives skipped status');
    assert.equal(await item.locator('[data-user-message-bubble]').count(), 1, 'a saved answer is a user bubble');
    assert.equal(await item.locator('[data-chat-question-prompt]').innerText(), 'Review the avatar from the front.', 'a legacy question is restored to the timeline');
    assert.equal(await item.locator('[data-question-answer-value]').innerText(), answer);
    assert.equal(await item.locator('[data-question-answer-value]').isVisible(), true);
    const originalQuestion = item.locator('[data-chat-question-prompt]');
    assert.equal(await originalQuestion.isVisible(), true, 'saved answers always show the original question');
    const bubble = item.locator('[data-user-message-bubble]');
    const prompt = item.locator('[data-chat-question-prompt]');
    assert.equal(await bubble.locator('[data-chat-question-prompt]').count(), 1);
    const bounds = await bubble.boundingBox();
    const row = await item.boundingBox();
    assert.ok(Math.abs(bounds.x + bounds.width - row.x - row.width) < 1, 'the reply is aligned to the right');
    assert.ok((await prompt.boundingBox()).y < (await item.locator('[data-question-answer-value]').boundingBox()).y);
    assert.notEqual(await bubble.locator('[data-question-answer-anchor] .chat-markdown').evaluate(el => getComputedStyle(el).color), await bubble.evaluate(el => getComputedStyle(el.querySelector('[data-question-answer-value] .chat-markdown')).color), 'the question reference in the answer is muted');
    assert.equal(await originalQuestion.innerText(), 'Review the avatar from the front.');
  }

  const visualAnswer = page.locator('#visual-review-answer');
  assert.equal(await visualAnswer.locator('[data-question-answer-value]').innerText(), 'Hand and lower legs need review.');
  assert.equal(await visualAnswer.locator('[data-chat-question-prompt]').count(), 0,
    'visual review answers keep question context out of the user bubble');
  assert.equal(await visualAnswer.locator('[data-user-message-bubble]').innerText(), 'Hand and lower legs need review.');

  const longBubble = page.locator('#review-4 [data-user-message-bubble]');
  const quote = longBubble.locator('details');
  assert.equal(await quote.evaluate(el => el.open), false);
  assert.equal(await longBubble.locator('[data-question-answer-value]').innerText(), 'Keep every detail visible. '.repeat(10).trim());
  await quote.locator('summary').click();
  assert.equal(await quote.locator('.chat-markdown').innerText(), 'Review the avatar from all angles. '.repeat(6).trim());
  assert.equal(await page.locator('#review-3 [data-chat-quote-content][data-question-answer-value]').count(), 1, 'saved reply remains selectable as a chat quote');
  await page.locator('#review-3').getByRole('button', {name:'Image preview'}).click();
  await page.locator('dialog[open]').getByAltText('review.png').waitFor();
  await page.keyboard.press('Escape');
  await page.locator('dialog[open]').waitFor({state:'detached'});
  await recovered.locator('[data-agent-turn-process-title]').waitFor();
  assert.equal((await page.locator('#question-interrupted').innerText()).trim(), 'Your answer was saved. Send a message to continue the task.');
  assert.match(await page.locator("#turn-failed").innerText(), /Task interrupted/);
  assert.doesNotMatch(await page.locator("#turn-failed").innerText(), /The runtime turn failed/);
  assert.equal((await page.locator('#planner-step').innerText()).trim(), 'Choose a project to continue.');
  assert.equal(await page.locator('#planner-step [data-chat-quote-content]').count(), 0);
  assert.equal(await recovered.locator('[data-agent-turn-process-title]').innerText(), 'Elapsed 3 min 10s', 'restored timeline keeps its known elapsed duration in the process heading');
  assert.equal(await page.locator('#duration-59m59s [data-agent-turn-process-title]').innerText(), 'Elapsed 59 min 59s', 'sub-hour duration keeps minutes and seconds');
  assert.equal(await page.locator('#duration-1h [data-agent-turn-process-title]').innerText(), 'Elapsed 1h 0min', 'one-hour duration switches to hours and minutes');
  assert.equal(await page.locator('#duration-1h10m45s [data-agent-turn-process-title]').innerText(), 'Elapsed 1h 10min', 'hour-plus duration omits seconds');
  assert.doesNotMatch(await recovered.locator('[data-agent-tool-group-title]').first().innerText(), /unity_|vrcforge_/, 'folded tool headings stay readable while exact tool names remain in detail');
  const stepsOnly=page.locator('#steps-only');
  const stepHeader=stepsOnly.locator('button[data-activity-toggle]:has([data-chat-turn-elapsed])');
  assert.equal(await stepHeader.getAttribute('aria-expanded'), 'false');
  assert.match(await stepHeader.locator('[data-agent-operation-summary-status]').innerText(), /1/);
  assert.doesNotMatch(await stepsOnly.innerText(), /inspect_first/);
  assert.match(await stepsOnly.innerText(), /inspect_follow_up.*Saved step answer/s);
  await stepHeader.click();
  assert.match(await stepsOnly.innerText(), /inspect_first.*inspect_follow_up.*Saved step answer/s);
  const interrupted=page.locator('#interrupted'); await interrupted.locator('[data-vrcforge-agent-client-turn]').waitFor();
  assert.ok((await interrupted.innerText()).includes('Accepted partial model text.'),'transport interruption retains accepted partial words outside a false final answer');
  assert.equal(await interrupted.locator('[data-agent-transport-interrupted]').count(),1,'transport interruption has an unconfirmed-status notice');
  assert.equal(await interrupted.locator('[data-agent-turn-cancelled]').count(),0,'transport interruption does not claim backend cancellation');
  const history=page.locator('#history');
  await history.locator('[data-chat-turn-elapsed]').waitFor();
  assert.match(await history.locator(':has(> [data-chat-turn-elapsed]) > [data-agent-operation-summary-status]').innerText(), /1/, 'elapsed row discloses historical failures');
  assert.ok((await history.innerText()).includes('The follow-up inspection completed.'), 'history failure does not hide the final result');
  assert.match(await history.innerText(), /Inspecting outfit bindings/, 'inline commentary renders chronologically in the flat feed');
  assert.equal(await history.locator('[role="alert"]').count(), 0, 'historical failure does not declare a new current blocker');
  const colors=(button)=>button.evaluate(async element=>{
    const style=getComputedStyle(element);
    void style.color;
    await Promise.all(element.getAnimations().map(animation=>animation.finished));
    return {text:style.color,background:style.backgroundColor};
  });
  const checkTextHover=async button=>{
    await page.mouse.move(1000, 100);
    await button.evaluate(element => element.blur());
    const resting=await colors(button);
    await button.hover();
    const hovered=await colors(button);
    assert.notEqual(hovered.text,resting.text,'hover emphasizes the row text');
    assert.equal(hovered.background,resting.background,'hover adds no background fill');
  };
  const revised = page.locator('#revised');
  assert.equal(await revised.locator('[data-vrcforge-final-reply]').innerText(), 'The follow-up inspection completed.');
  assert.doesNotMatch(await revised.innerText(), /Earlier inspection result/);
  await expandSettledTools(revised);
  assert.equal(await revised.getByText('Earlier inspection result.', {exact:true}).count(), 1);
  assert.equal(await revised.locator('[data-vrcforge-final-reply]').count(), 1);
  const receipts = page.locator('#mixed-receipts');
  await expandSettledTools(receipts);
  assert.match(await receipts.locator('[data-agent-tool-call-group] [data-agent-operation-summary-status]').innerText(), /2 not executed/i);
  await expandSettledTools(history);
  const group=history.locator('[data-agent-tool-call-group]');
  const title=await group.locator('[data-agent-tool-group-title]').innerText();
  assert.doesNotMatch(title,/Called 2 tools|调用了 2 个工具/,'group heading describes operations rather than only count');
  assert.match(await group.locator('[data-agent-operation-summary-status]').innerText(),/1/,'group preserves failure records while collapsed');
  const toolGroupButton=group.locator('button').first();
  assert.equal(await toolGroupButton.getAttribute('aria-expanded'),'false','completed work leaves consecutive tool groups folded');
  assert.equal(await group.locator('[data-agent-process-content]').count(),0,'folded tool groups mount no tool rows');
  await checkTextHover(toolGroupButton);
  await toolGroupButton.click();
  assert.equal(await group.locator('button.group\\/run').count(),2,'clicking the tool group reveals individual calls');
  await checkTextHover(group.locator('button.group\\/run').first());
  await group.locator('button.group\\/run').first().click();
  const directory = group.locator('[data-directory-tool-result]');
  assert.match(await directory.innerText(), /1 of 28 entries.*More entries available/);
  assert.match(await directory.innerText(), /Body material.*File/s);
  assert.equal(await directory.evaluate(node => node.scrollWidth <= node.clientWidth + 1), true);
  assert.equal(await group.locator('[data-chat-tool-diagnostics] pre').isVisible(), false);
  await group.locator('button.group\\/run').first().click();
  await group.locator('button.group\\/run').last().click();
  await group.locator('[data-chat-tool-diagnostics] summary').click();
  assert.ok((await group.locator('[data-agent-invocation-output-card]').innerText()).includes('Historical read failure'),'exact error detail stays inspectable');
  const pending=page.locator('#pending');
  assert.equal(await pending.locator('[data-agent-turn-process-title]').innerText(), 'Elapsed 3 min 10s', 'the first timeline event supplies the round start if the streaming item has no timestamp');
  const pendingGroup=pending.locator('[data-agent-tool-call-group]'); await pendingGroup.locator('button').first().click();
  await pendingGroup.locator('button.group\\/run').click();
  assert.doesNotMatch(await pendingGroup.locator('[data-agent-invocation-output-card]').innerText(),/Done|已完成/,'prepared request is not a completed write');
  const transition=page.locator('#transition');
  await transition.locator('[data-agent-turn-process-title]').waitFor();
  await transition.locator('#transition-to-terminal').click();
  await transition.locator('[data-agent-turn-process-title]').waitFor();
  await expandSettledTools(transition);
  assert.equal(await transition.locator('[data-agent-tool-call-group] button').first().getAttribute('aria-expanded'), 'false', 'terminal tool group starts collapsed');
  const activeAgent=page.locator('#active-agent');
  await activeAgent.locator('[data-agent-turn-process-title]').waitFor();
  for (const count of [5,6]) {
    const tools=page.locator('#tool-list-'+count);
    await expandSettledTools(tools);
    await tools.locator('[data-agent-tool-call-group] button').first().click();
    const list=tools.locator('[data-agent-tool-call-group] [data-agent-process-content]');
    const height=await list.evaluate(element=>element.clientHeight);
    const rowGap=await list.evaluate(element=>{
      const [first,next]=element.children;
      return next.getBoundingClientRect().top-first.getBoundingClientRect().bottom;
    });
    assert.ok(rowGap<=4,`expanded tool rows should have at most 4px between them, got ${rowGap}px`);
    assert.equal(await list.evaluate(element=>element.scrollHeight>element.clientHeight),false,'the main transcript owns scrolling for short and long groups');
    assert.equal(await list.locator('button').count(),count,'all calls remain available');
    if (count>5) {
      await list.locator('button').last().scrollIntoViewIfNeeded();
      await list.locator('button').last().click();
      assert.match(await list.locator('[data-agent-invocation-output-card]').innerText(),/Exact receipt 5/,'the last scrolled row opens its own full receipt');
      assert.ok(await list.evaluate(element=>element.clientHeight)>height,'opening detail grows the activity in the transcript');
    }
  }
  const mixed=page.locator('#mixed-tools');
  await expandSettledTools(mixed);
  const mixedTitle=await mixed.locator('[data-agent-tool-group-title]').first().innerText();
  assert.match(mixedTitle,/Read files 3 times, ran 2 commands/i,'unknown file identities count reads, not distinct files');
  const edits = page.locator('#edits');
  await expandSettledTools(edits);
  const editGroup = edits.locator('[data-agent-tool-call-group]');
  assert.equal(await editGroup.locator('[data-agent-tool-group-title]').innerText(), 'Edited 2 files, read a file, searched files 2 times, ran 2 commands');
  assert.equal(await editGroup.locator('button svg').first().getAttribute('data-activity-icon'), 'edit');
  await editGroup.locator('button').first().click();
  const entries = editGroup.locator('button.group\\/run');
  assert.equal(await entries.count(), 8, 'a repeated file target still has all receipts');
  assert.match(await entries.first().innerText(), /Ran a command/, 'expanded operations preserve execution order');
  assert.deepEqual(await entries.evaluateAll(rows=>rows.map(row=>row.querySelector('svg').dataset.activityIcon)),
    ['command','read','edit','edit','edit','search','search','command'], 'each receipt uses the icon of its own action');
  const activities = page.locator('#activities');
  await expandSettledTools(activities);
  const headers = activities.locator('[data-agent-tool-call-group] button');
  assert.deepEqual(await headers.evaluateAll(rows=>rows.map(row=>row.querySelector('svg').dataset.activityIcon)),
    ['web','image','capture','inspect','list','progress','history','tools','question']);
  await headers.first().click();
  assert.equal(await activities.locator('svg.lucide-globe').count(),3,'web summary, search and fetch all use the globe');
  const commands = page.locator('#commands');
  await expandSettledTools(commands);
  assert.equal(await commands.locator('[data-agent-tool-call-group] button svg').first().getAttribute('data-activity-icon'), 'command');
  assert.equal(await commands.locator('[data-agent-tool-group-title]').innerText(), 'Ran 2 commands');
  assert.doesNotMatch(mixedTitle,/Called 7 tools|available tools|progress update/i,'internal discovery and progress calls do not inflate business-action summary');
  assert.deepEqual(errors,[]);
  // Regression checks: single-line tool batch + separate subagent + settled stale normalization + hasNewerHistory gating + initialUser dedupe + automatic history loading.
  const staleSection = page.locator('#settled-stale');
  await expandSettledTools(staleSection);
  const staleToolGroups = staleSection.locator('[data-agent-tool-call-group]');
  assert.equal(await staleToolGroups.count(), 2, 'subagent dispatch splits non-subagent tool batches while keeping subagent separate');
  const firstBatchBtn = staleToolGroups.nth(0).locator('button').first();
  const btnMetrics = await firstBatchBtn.evaluate(btn => ({ h: btn.getBoundingClientRect().height, sw: btn.scrollWidth, cw: btn.clientWidth }));
  assert.ok(btnMetrics.h <= 44, `tool-group summary button stays single-line (height=${btnMetrics.h})`);
  await firstBatchBtn.click();
  await staleToolGroups.nth(1).locator('button').first().click();
  const staleText = await staleSection.innerText();
  assert.doesNotMatch(staleText, /Waiting for this operation's result|Working on|Prepared/, 'settled turn normalizes lingering in-flight statuses');
  const histReg = page.locator('#history-regression');
  assert.equal(await histReg.locator('[data-turn-initial-user]').count(), 1, 'shared clientTurnId renders initialUser only once');
  assert.equal(await histReg.locator('[data-chat-awaiting-user]').count(), 0, 'hasNewerHistory=true prevents historical question_pending from becoming awaiting-user');
  await histReg.locator('button[data-activity-toggle]:has([data-chat-turn-elapsed])').last().click();
  await page.waitForFunction(() => document.querySelector('#history-regression')?.getAttribute('data-backfill-calls') === '1');
  assert.equal(await histReg.locator('[data-chat-show-earlier-activity]').count(), 0, 'opening activity loads earlier timeline without a second control');
  console.log('work summary, historical failure, original detail and prepared stage browser passed');
} finally { await browser?.close(); await new Promise(resolve=>server.close(resolve)); }
