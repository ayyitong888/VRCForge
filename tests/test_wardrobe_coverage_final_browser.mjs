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
import {submitVisualReviewFollowup} from ${JSON.stringify(path.join(root,"src/features/chat/turns/use-visual-review-followup.ts"))};
function Fixture(){
 const [visible,setVisible]=useState(true);
 const [turns,setTurns]=useState([]);
 const [draft,setDraft]=useState("Keep this draft");
 const notice="The final visual review still needs a front and side comparison before delivery is ready.";
 const followup="Compare the front and side views and report any remaining differences.";
 const visualReview={notice,followup,groups:[
  {label:"Front view",captures:[],details:["Check the full subject in the front view."]},
  {label:"Side view",captures:[],details:["Check the profile and visible edges."]},
 ]};
 const item={id:"assistant-review",type:"agent",response:{ok:true,session_id:"session-review",sessionId:"session-review",turn_id:"turn-review",turnId:"turn-review",observe:{},status:"completed",plan:{summary:"Final reply text.",reply:notice+"\\n\\nFinal reply text.",planner:"fixture",shellNeeded:false,visualReview},timeline:[{kind:"assistant",timestamp:"2026-12-28T12:00:00Z",payload:{phase:"final_answer",summary:notice+"\\n\\nFinal reply text."}}]}};
 async function requestReview(message){return submitVisualReviewFollowup({ownerChatId:"chat-review",owner:{agentMode:"execute"},message,provider:"local",providerLabel:"Local",model:"fixture-model",thinkingLevel:"low",submitTurn:async(turn,options)=>{setTurns(current=>[...current,{turn,options}]);return "started";},getChatById:id=>({id,sessionId:"session-review",items:[]}),reportFailure:error=>{throw error;}});}
 window.hideReview=()=>setVisible(false);
 return <main className="mx-auto max-w-4xl p-5" data-final-fixture>
  {visible?<ConversationCard item={item} chatResourceImageContext={{endpoint:"http://127.0.0.1",chatId:"chat-review",projectPath:"fixture-project"}} onRequestVisualReview={requestReview}/>:null}
  <label className="grid gap-1 text-sm">Composer draft<textarea value={draft} onChange={event=>setDraft(event.target.value)}/></label>
  <output data-turn-count>{turns.length}</output>
  <output data-sent-message>{turns.at(-1)?.turn.text||""}</output>
  <output data-sent-attachments>{JSON.stringify(turns.at(-1)?.turn.attachments||[])}</output>
 </main>
}
createRoot(document.getElementById("root")).render(<Fixture/>);
`;
const bundle = await build({stdin:{contents:entry,resolveDir:root,sourcefile:"visual-review-final.tsx",loader:"tsx"},write:false,bundle:true,format:"iife",platform:"browser",jsx:"automatic",
  plugins:[{name:"visual-review-i18n",setup(plugin){plugin.onResolve({filter:/^react-i18next$/},()=>({path:"i18n",namespace:"review"}));plugin.onLoad({filter:/.*/,namespace:"review"},()=>({contents:'export const initReactI18next={type:"3rdParty",init(){}}; const messages={"questionCard.visualReview.pendingGroups":"Needs review: {{groups}}","questionCard.visualReview.groupsLabel":"Photo groups","questionCard.visualReview.requestReview":"Review now","questionCard.visualReview.reviewRequested":"Sent","common.expand":"Details","common.collapse":"Hide details"}; export const useTranslation=()=>({i18n:{language:"en-US",resolvedLanguage:"en-US"},t:(key,vars)=>String(messages[key]||key).replace(/{{(\\w+)}}/g,(_,name)=>vars?.[name]??"{{"+name+"}}")});',loader:"js"}));}}]});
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
 const button=page.locator("[data-visual-review-followup]");
 await button.waitFor();
 assert.equal(await page.getByRole("tab").count(),0,"groups without photos never become empty tabs");
 assert.equal(await page.locator("[data-question-capture-featured]").count(),0,"no blank photo placeholders are rendered");
 assert.match(await page.locator("[data-visual-review-notice]").innerText(),/Needs review: Front view · Side view/);
 assert.equal(await page.locator("[data-visual-review-details]").count(),1);
 const details=page.locator("[data-visual-review-details]");
 await details.locator("summary").click();
 assert.match(await details.innerText(),/The final visual review still needs a front and side comparison/);
 assert.match(await details.innerText(),/Check the profile and visible edges/);
 const finalBounds=await page.locator("[data-visual-review-evidence]").boundingBox();
 assert.ok(finalBounds.height<300,"the no-photo review stays compact");
 const noticeBounds=await page.locator("[data-visual-review-notice]").boundingBox();
 const buttonBounds=await button.boundingBox();
 assert.ok(buttonBounds.x>noticeBounds.x&&buttonBounds.y<noticeBounds.y+noticeBounds.height,"the follow-up action sits beside the warning");
 const evidenceDir=process.env.VRCFORGE_UI_EVIDENCE_DIR;
 if(evidenceDir){await fs.mkdir(evidenceDir,{recursive:true});await page.screenshot({path:path.join(evidenceDir,"visual-review-final-wide.png"),fullPage:true});}
 await page.setViewportSize({width:390,height:844});
 const narrowNotice=await page.locator("[data-visual-review-notice]").boundingBox();
 const narrowButton=await button.boundingBox();
 assert.ok(narrowButton.x>narrowNotice.x&&narrowButton.y<narrowNotice.y+narrowNotice.height
  &&narrowButton.y+narrowButton.height>narrowNotice.y,"the action stays beside a wrapped warning on narrow screens");
 assert.ok(narrowNotice.height<60,"the warning stays compact on narrow screens");
 if(evidenceDir) await page.screenshot({path:path.join(evidenceDir,"visual-review-final-narrow.png"),fullPage:true});
 await button.click();
 await page.waitForFunction(()=>document.querySelector("[data-turn-count]")?.textContent==="1");
 assert.equal(await page.locator("[data-sent-message]").innerText(),"Compare the front and side views and report any remaining differences.","the exact backend follow-up reaches the normal submit path");
 assert.equal(await page.locator("[data-sent-attachments]").innerText(),"[]");
 assert.equal(await page.getByRole("textbox").inputValue(),"Keep this draft","a follow-up preserves the composer draft");
 assert.equal(await button.isDisabled(),true,"an accepted follow-up cannot be sent twice");
 await page.evaluate(()=>window.hideReview());
 assert.equal(await page.locator("[data-visual-review-followup]").count(),0);
 console.log("generic final visual review: compact no-photo groups, details, responsive follow-up action, exact message, retained draft, one send");
}finally{await browser?.close();await new Promise(resolve=>server.close(resolve));}
