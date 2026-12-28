import assert from "node:assert/strict";
import fs from "node:fs/promises";
import path from "node:path";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { build } from "esbuild";

const root = process.cwd();
const entry = `
import React, {useState} from "react";
import {createRoot} from "react-dom/client";
import {ConversationCard} from ${JSON.stringify(path.join(root,"src/components/chat/conversation-card.tsx"))};
import {submitWardrobeCoverageFollowup} from ${JSON.stringify(path.join(root,"src/features/chat/turns/use-wardrobe-coverage-followup.ts"))};
import {wardrobeCoverageFollowupMessage} from ${JSON.stringify(path.join(root,"src/lib/wardrobe-coverage.ts"))};
function Fixture(){
 const [notice,setNotice]=useState("The tool found missing post-change photos for one outfit.");
 const [turns,setTurns]=useState([]);
 const [draft,setDraft]=useState("Keep this draft");
 const coverage={notice,slots:[
  {name:"Evening outfit",value:1,parameterName:"Outfit",avatarPath:"Assets/Fixture.prefab",gmVerified:true,meshChecked:true,stale:false,viewCoverage:["full","upper"],captures:[]},
  {name:"Everyday outfit",value:2,parameterName:"Outfit",avatarPath:"Assets/Fixture.prefab",gmVerified:false,meshChecked:false,stale:true,viewCoverage:["full"],captures:[]},
 ]};
 const item={id:"assistant-review",type:"agent",response:{ok:true,session_id:"session-review",sessionId:"session-review",turn_id:"turn-review",turnId:"turn-review",observe:{},status:"completed",plan:{summary:"Final reply text.",reply:notice+"\\n\\nFinal reply text.",planner:"fixture",shellNeeded:false,wardrobeCoverage:coverage},timeline:[{kind:"assistant",timestamp:"2026-12-28T12:00:00Z",payload:{phase:"final_answer",summary:notice+"\\n\\nFinal reply text."}}]}};
 const message=wardrobeCoverageFollowupMessage("zh-CN");
 async function requestReview(text){return submitWardrobeCoverageFollowup({ownerChatId:"chat-review",owner:{agentMode:"execute"},message:text,provider:"openai",providerLabel:"OpenAI",model:"fixture-model",thinkingLevel:"low",submitTurn:async(turn,options)=>{setTurns(current=>[...current,{turn,options}]);return "started";},getChatById:id=>({id,sessionId:"session-review",items:[]}),reportFailure:error=>{throw error;}});}
 window.setNotice=setNotice;
 window.sent=()=>turns;
 return <main className="mx-auto max-w-4xl p-5" data-final-fixture>
  <ConversationCard item={item} chatResourceImageContext={{endpoint:"http://127.0.0.1",chatId:"chat-review",projectPath:"fixture-project"}}
   onRequestWardrobeCoverageReview={requestReview}/>
  <label className="grid gap-1 text-sm">Composer draft<textarea value={draft} onChange={event=>setDraft(event.target.value)}/></label>
  <output data-turn-count>{turns.length}</output>
  <output data-sent-message>{turns.at(-1)?.turn.text||""}</output>
  <output data-sent-attachments>{JSON.stringify(turns.at(-1)?.turn.attachments||[])}</output>
 </main>
}
createRoot(document.getElementById("root")).render(<Fixture/>);
`;
const bundle = await build({stdin:{contents:entry,resolveDir:root,sourcefile:"wardrobe-coverage-final.tsx",loader:"tsx"},write:false,bundle:true,format:"iife",platform:"browser",jsx:"automatic",
  plugins:[{name:"coverage-i18n",setup(plugin){plugin.onResolve({filter:/^react-i18next$/},()=>({path:"i18n",namespace:"coverage"}));plugin.onLoad({filter:/.*/,namespace:"coverage"},()=>({contents:'export const initReactI18next={type:"3rdParty",init(){}}; const messages={"questionCard.visualCheckpoint.coverage.gmVerified":"档位已切换并读回","questionCard.visualCheckpoint.coverage.gmMissing":"档位尚未核验","questionCard.visualCheckpoint.coverage.meshChecked":"已检查穿模","questionCard.visualCheckpoint.coverage.meshMissing":"尚未检查穿模","questionCard.visualCheckpoint.coverage.stale":"写入后需要重新核验","questionCard.visualCheckpoint.coverage.viewsLabel":"实拍视角：{{views}}","questionCard.visualCheckpoint.coverage.views.full":"全身","questionCard.visualCheckpoint.coverage.views.upper":"上半身","questionCard.visualCheckpoint.coverage.noModifiedCapture":"暂无修改后实拍","questionCard.visualCheckpoint.coverage.requestReview":"要","questionCard.visualCheckpoint.coverage.reviewRequested":"已提交"}; export const useTranslation=()=>({i18n:{language:"zh-CN",resolvedLanguage:"zh-CN"},t:(key,vars)=>String(messages[key]||key).replace(/{{(\\w+)}}/g,(_,name)=>vars?.[name]??"{{"+name+"}}")});',loader:"js"}));}}]});
const cssFiles = await fs.readdir(path.join(root,"dist","assets")).catch(()=>[]);
const cssName = cssFiles.find(name=>/^styles-.*\.css$/.test(name));
const css = cssName ? await fs.readFile(path.join(root,"dist","assets",cssName),"utf8") : "";
const script = bundle.outputFiles[0].text;
const server = createServer((_request,response)=>{response.writeHead(200,{"content-type":"text/html"});response.end(`<style>${css}</style><div id="root"></div><script>${script}</script>`);});
server.listen(0,"127.0.0.1");
const {chromium}=createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH||"playwright");
let browser;
try{
 browser=await chromium.launch({headless:true,channel:process.env.VRCFORGE_BROWSER_CHANNEL||"msedge"});
 const page=await browser.newPage({viewport:{width:1440,height:1000}});
 await page.goto(`http://127.0.0.1:${server.address().port}`);
 const button=page.locator("[data-wardrobe-coverage-final] [data-wardrobe-coverage-review]");
 await button.waitFor();
 assert.equal(await page.locator("[data-wardrobe-coverage-slot]").count(),2);
 assert.equal(await page.locator("[data-wardrobe-coverage-no-capture]").count(),2);
 assert.equal(await page.locator("[data-wardrobe-coverage-final]").innerText().then(text=>text.includes("实拍视角：全身、上半身")),true);
 const evidenceDir=process.env.VRCFORGE_UI_EVIDENCE_DIR;
 if(evidenceDir){
  await fs.mkdir(evidenceDir,{recursive:true});
  await page.screenshot({path:path.join(evidenceDir,"coverage-final-wide.png"),fullPage:true});
  await page.setViewportSize({width:390,height:844});
  await page.screenshot({path:path.join(evidenceDir,"coverage-final-narrow.png"),fullPage:true});
  await page.setViewportSize({width:1440,height:1000});
 }
 await button.click();
 await page.waitForFunction(()=>document.querySelector("[data-turn-count]")?.textContent==="1");
 assert.equal(await page.locator("[data-sent-message]").innerText(),"要，请按工具列出的缺项逐档补查，并补齐修改后实拍和核验状态。");
 assert.equal(await page.locator("[data-sent-attachments]").innerText(),"[]");
 assert.equal(await page.getByRole("textbox").inputValue(),"Keep this draft","a coverage follow-up preserves the composer draft");
 assert.equal(await button.isDisabled(),true,"an accepted follow-up cannot be sent twice");
 await page.evaluate(()=>window.setNotice(""));
 await page.locator("[data-wardrobe-coverage-final] [data-wardrobe-coverage-notice]").waitFor({state:"detached"});
 assert.equal(await page.locator("[data-wardrobe-coverage-final] [data-wardrobe-coverage-review]").count(),0,"clean coverage has no follow-up button");
 console.log("wardrobe coverage final CTA: normal user turn, explicit tool-listed request, retained composer draft, one send, no clean-state button");
}finally{await browser?.close();await new Promise(resolve=>server.close(resolve));}
