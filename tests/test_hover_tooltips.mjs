// Production hover surfaces, replaying reported usage values without provider calls.
import assert from "node:assert/strict";
import { readFileSync, mkdirSync } from "node:fs";
import { createRequire } from "node:module";
import { resolve } from "node:path";
import { build } from "esbuild";
import postcss from "postcss";
import tailwindcss from "tailwindcss";
import ts from "typescript";

const root = resolve(import.meta.dirname, "..");
const nativeTitles = [];
for (const file of ts.sys.readDirectory(resolve(root, "src"), [".tsx", ".jsx"])) {
 const source = ts.createSourceFile(file, readFileSync(file, "utf8"), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
 const visit = (node) => {
  if ((ts.isJsxOpeningElement(node) || ts.isJsxSelfClosingElement(node))
      && /^[a-z][\w-]*$/.test(node.tagName.getText(source))
      && node.attributes.properties.some(attr => ts.isJsxAttribute(attr) && attr.name.getText(source) === "title")) {
    nativeTitles.push(`${file}:${source.getLineAndCharacterOfPosition(node.getStart(source)).line + 1}`);
  }
  ts.forEachChild(node, visit);
 };
 visit(source);
}
assert.deepEqual(nativeTitles, [], "HTML and SVG elements use app tooltips instead of native title attributes");

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const bundle = await build({ stdin: {resolveDir:root,loader:"tsx",contents:`
import React,{useState} from 'react';
import {createRoot} from 'react-dom/client';
import {Composer,AttachmentStrip} from './src/components/chat/composer';
import {AppTooltipLayer} from './src/components/ui/app-tooltip';
import {buildChatContextUsage} from './src/lib/conversation-utils';
import i18n from './src/i18n';
import {initReactI18next} from 'react-i18next';
import messages from './src/locales/zh-CN.json';
i18n.use(initReactI18next).init({lng:'zh-CN',resources:{'zh-CN':{translation:messages}},interpolation:{escapeValue:false}});
const selected={id:'selection',name:'Selected text',size:12,type:'text/plain',text:'给你三个不同风格的名字，都适合黑白配色的模型：',payloadKind:'text'};
const regular={...selected,id:'regular',name:'notes.txt'};
function MeterFixture(){
 const [stage,setStage]=useState('empty');
 window.setMeterStage=setStage;
 const chat={compaction:{status:'applied',generation:'compact',provider:'fixture',model:'fixture',afterTokens:50000}};
 const received={exact:true,inputTokens:120000,lastInputTokens:120000};
 const usage=stage==='empty' ? undefined : stage==='before'
  ? {source:'provider_usage',limitKnown:true,exact:true,ratio:30297/272000,used:30297,limit:272000,label:'',cacheHitRatio:0.7199,cacheUsageStatus:'complete'}
  : buildChatContextUsage(stage==='measured'?received:undefined,stage==='capacity'?null:chat,'fixture','fixture',{contextWindow:500000},i18n.t);
 return <div data-meter-stage={stage}>
   <Composer input="" setInput={()=>{}} sending={false} onSubmit={()=>{}} onSwitchMode={()=>{}}
     providerLabel="ChatGPT" model="gpt-5.6-terra" contextUsage={usage}/>
 </div>;
}
createRoot(document.getElementById('root')).render(<main style={{paddingTop:180}}>
<AppTooltipLayer/>
<div data-split-panes style={{display:'grid',gridTemplateColumns:'minmax(0, 1fr) min(30vw, 270px)'}}>
  <div data-center-pane style={{overflow:'hidden',paddingTop:120}}><MeterFixture/></div>
  <aside aria-label="Runtime sidebar" style={{background:'hsl(var(--sidebar))'}}/>
</div>
{[false,true].map(compact=><section key={String(compact)} data-variant={String(compact)} style={{marginTop:80}}><AttachmentStrip compact={compact} attachments={[selected,regular]} onRemove={()=>{}}/></section>)}
</main>);`},bundle:true,write:false,format:'iife',platform:'browser',jsx:'automatic'});
const css=(await postcss([tailwindcss(resolve(root,'tailwind.config.ts'))]).process(
readFileSync(resolve(root,'src/styles.css'),'utf8').replace('@import "./theme.css";',readFileSync(resolve(root,'src/theme.css'),'utf8')),
{from:resolve(root,'src/styles.css')})).css;
const browser=await chromium.launch({headless:true,channel:'msedge'});
try {
 const page=await browser.newPage({viewport:{width:900,height:800}});
 await page.setContent(`<style>${css}</style><div id="root"></div>`);
 await page.addScriptTag({content:bundle.outputFiles[0].text});
 const meter=page.locator('[data-context-meter]');
 await page.locator('textarea').waitFor();
 assert.equal(await meter.count(),0,'an empty chat shows no context indicator');
 await page.evaluate(()=>window.setMeterStage('capacity'));
 await page.locator('[data-meter-stage="capacity"]').waitFor();
 assert.equal(await meter.count(),0,'model capacity alone shows no context indicator');
 await page.evaluate(()=>window.setMeterStage('before'));
 await meter.waitFor();
 await meter.hover();
 const popup=page.getByText('上下文窗口',{exact:true}).locator('..');
 await popup.waitFor();
 assert.equal(await popup.count(),1,'one custom usage popup on hover');
 assert.match(await popup.innerText(),/71.99%/);
 const initial=await popup.evaluate(element=>new Promise(resolve=>{
   const observer=new IntersectionObserver(([entry])=>{
     observer.disconnect();
     resolve({visibleWidth:entry.intersectionRect.width,width:entry.boundingClientRect.width,right:entry.boundingClientRect.right,
       paneRight:document.querySelector('[data-center-pane]').getBoundingClientRect().right});
   });
   observer.observe(element);
 }));
 assert.ok(initial.right>initial.paneRight,'usage popup crosses the split pane boundary');
 assert.equal(initial.visibleWidth,initial.width,'right sidebar boundary cannot crop any part of the usage popup');
 const screenshot=process.env.VRCFORGE_TOOLTIP_SCREENSHOT;
 if(screenshot){mkdirSync(resolve(screenshot,'..'),{recursive:true});await page.screenshot({path:screenshot});}
 const titles=await meter.evaluate(el=>{const values=[];for(let node=el;node;node=node.parentElement) if(node.getAttribute('title')) values.push(node.getAttribute('title'));return values});
 assert.deepEqual(titles,[],'hover target and ancestors must not also supply native title');
 assert.match(await meter.getAttribute('aria-label'),/30,297/);
 await page.mouse.move(880,780);
 await popup.waitFor({state:'hidden'});
 await meter.focus();
 await popup.waitFor();
 await page.evaluate(()=>window.setMeterStage('compacted'));
 await page.waitForFunction(()=>document.querySelector('[data-context-meter]')?.getAttribute('data-context-percent')==='10');
 assert.match(await meter.getAttribute('aria-label'),/压缩后估算已用 10%/);
 await page.evaluate(()=>window.setMeterStage('measured'));
 await page.waitForFunction(()=>document.querySelector('[data-context-meter]')?.getAttribute('data-context-percent')==='24');
 assert.match(await meter.getAttribute('aria-label'),/24% 已用/);
 assert.match(await popup.innerText(),/24% 已用/);
 await page.keyboard.press('Escape');
 await popup.waitFor({state:'hidden'});
 await page.evaluate(()=>document.querySelector('[data-split-panes]').style.gridTemplateColumns='minmax(0, 1fr)');
 await page.setViewportSize({width:360,height:800});
 await meter.hover();
 await popup.waitFor();
 const viewport=await popup.evaluate(element=>{
   const {left,right}=element.getBoundingClientRect();
   return {left,right,width:document.documentElement.clientWidth};
 });
 assert.ok(viewport.left>=8 && viewport.right<=viewport.width-8,'usage popup stays inside a narrow viewport');
 for(const variant of ['false','true']) {
  const section=page.locator(`[data-variant="${variant}"]`);
  const remove=section.getByRole('button',{name:'移除',exact:true});
  await remove.first().hover();
  assert.equal(await remove.first().getAttribute('data-app-tooltip'),null,'selected-text remove does not stack native tooltip over quote preview');
  assert.equal(await section.locator('span[aria-hidden="true"]:visible').count(),1);
  assert.equal(await remove.last().getAttribute('data-app-tooltip'),'移除','ordinary attachment keeps its only tooltip');
 }
 console.log('PASS: screenshot usage values, mouse/focus single popup, full and compact selected-text remove, ordinary attachment title');
} finally {await browser.close();}
