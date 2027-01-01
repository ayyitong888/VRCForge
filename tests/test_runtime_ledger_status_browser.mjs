import assert from "node:assert/strict";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { execFileSync } from "node:child_process";
import { build } from "esbuild";

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const sourceRoot = process.env.VRCFORGE_LEDGER_SOURCE_ROOT || process.cwd();
const bundle=await build({stdin:{resolveDir:sourceRoot,loader:"tsx",contents:`
import React,{useState} from 'react';import {createRoot} from 'react-dom/client';
import {RuntimeActivityPanel} from './src/components/runtime/runtime-activity-panel';
import {initializeI18n} from './src/i18n';
function Fixture(){const [status,setStatus]=useState('waiting_for_model');window.setStatus=setStatus;
return <RuntimeActivityPanel key={status} endpoint={window.location.origin} runs={[{id:'fixture-run-a',sessionId:'fixture-session',clientTurnId:'fixture-turn',turnId:'turn-a',status,messageSummary:'Run A',skillTool:'vrcforge_build_test_readiness',skillStatus:'executed',steps:[{kind:'validation',tool:'vrcforge_build_test_readiness',status:'completed'}]}, {id:'fixture-run-b',sessionId:'fixture-session',clientTurnId:'fixture-turn',turnId:'turn-b',status,messageSummary:'Run B'}]} onSaveOperationAsSkill={summary=>{window.savedSummary=summary}}/>}
void initializeI18n().then(()=>createRoot(document.getElementById('root')).render(<Fixture/>));
`},bundle:true,write:false,format:"iife",platform:"browser",plugins:process.env.VRCFORGE_LEDGER_BASELINE==='1'?[{name:'actual-head-ledger',setup(build){build.onLoad({filter:/runtime-(activity-panel|sidebar-ui)\.tsx$/},args=>({contents:execFileSync('git',['show','HEAD:'+args.path.replaceAll('\\','/').split('/src/')[1].replace(/^/,'src/')],{encoding:'utf8'}),loader:'tsx'}));}}]:[]});
const server=createServer((req,res)=>{const url=new URL(req.url,'http://127.0.0.1');if(url.pathname.endsWith('/api/app/agent/runs/detail')){const turn=url.searchParams.get('turnId');const run={id:'fixture-run-'+turn.slice(-1),sessionId:'fixture-session',clientTurnId:'fixture-turn',turnId:turn,status:'completed',messageSummary:'Detail '+turn,steps:[{summary:'loaded'}]};return setTimeout(()=>{res.setHeader('Content-Type','application/json');res.end(JSON.stringify({ok:true,run}));},turn==='turn-a'?80:5);}res.setHeader('Content-Type','text/html');res.end(`<style>svg{width:14px;height:14px}</style><div id="root"></div><script>${bundle.outputFiles[0].text.replaceAll('</script','<\\/script')}</script>`)});
let browser;
try {await new Promise(r=>server.listen(0,'127.0.0.1',r));browser=await chromium.launch({channel:'msedge',headless:true});const page=await browser.newPage();const errors=[];page.on('pageerror',e=>errors.push(e.message));await page.goto('http://127.0.0.1:'+server.address().port);
for(const status of ['waiting_for_model','waiting_for_tool','starting','queued','claimed','cancelling','cancel_requested','in_progress','running','applying','dispatching']){
await page.evaluate(s=>window.setStatus(s),status);const row=page.locator('[data-vrcforge-runtime-run-status="'+status+'"]').first();await row.waitFor({timeout:1500});
assert.equal(await row.locator('.animate-pulse').count(),1,status+' must use active visual state');
if(status!=='running' && status!=='applying') assert.ok(!(await row.innerText()).includes(status),status+' must have a user-facing translated label');}
const detailsButton=page.locator('[data-vrcforge-runtime-run-details]').first();await detailsButton.click();
await page.locator('[data-vrcforge-runtime-run-details]').nth(1).click();
await page.waitForFunction(()=>document.querySelector('[data-vrcforge-runtime-run-detail]')?.innerText.includes('Detail turn-b'));
assert.ok(!(await page.locator('[data-vrcforge-runtime-run-detail]').innerText()).includes('Detail turn-a'),'late A detail must not replace B');
await page.locator('[data-vrcforge-runtime-run-detail]').waitFor({timeout:1500});
await page.locator('[data-vrcforge-runtime-run-detail-close]').click();
assert.equal(await page.locator('[data-vrcforge-runtime-run-detail]').count(),0,'run detail must close from the real list');
const panel = page.locator("[data-vrcforge-runtime-activity-panel]");
for (const status of ["completed", "failed"]) {
  await page.evaluate(value => window.setStatus(value), status);
  await page.locator("[data-vrcforge-current-run-ledger]").waitFor({ state: "detached" });
  await panel.getByRole("button").first().click();
  const first = panel.locator('[data-vrcforge-runtime-run-turn-id="turn-a"]');
  await first.waitFor();
  assert.equal(await first.getAttribute("data-vrcforge-runtime-run-capturable"), String(status === "completed"));
  const save = panel.locator("[data-vrcforge-save-operation-as-skill]");
  if (status === "completed") {
    assert.equal(await save.count(), 1, "only the run with recorded steps can be captured");
    assert.equal(await save.getAttribute("data-vrcforge-save-operation-tool"), "vrcforge_build_test_readiness");
    await save.click();
    assert.deepEqual(await page.evaluate(() => window.savedSummary.steps), [
      { kind: "validation", tool: "vrcforge_build_test_readiness", status: "completed" },
    ]);
  } else {
    assert.equal(await save.count(), 0, "failed runs must not become reusable operations");
  }
}
assert.deepEqual(errors,[]);console.log('PASS: real run ledger opens and translates all shared active states, terminal rows remain folded.');
}finally{await browser?.close();await new Promise(r=>server.close(r));}
