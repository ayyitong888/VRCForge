// Real settings controller -> connector API with loopback-only fixture data.
import assert from "node:assert/strict";
import {createServer} from "node:http";
import {build} from "esbuild";
import {chromium} from "playwright";
const bundle=await build({stdin:{resolveDir:process.cwd(),loader:"tsx",contents:`
 import React,{useEffect} from 'react';import {createRoot} from 'react-dom/client';
 import i18n from 'i18next';import {initReactI18next} from 'react-i18next';
 import en from './src/locales/en-US.json';
 import {CheckpointStoragePanel} from './src/components/settings/checkpoint-storage-panel';
 import {useSettingsWorkspaceController} from './src/hooks/use-settings-workspace-controller';
 i18n.use(initReactI18next).init({lng:'en',resources:{en:{translation:en}},interpolation:{escapeValue:false}});
 window.errors=[];
 function Fixture(){
  const c=useSettingsWorkspaceController({endpoint:location.origin,runtimeConnected:true,activeProjectPath:'',
   setActiveView:()=>{},startRuntime:async()=>location.origin,refresh:async()=>{},
   setError:e=>window.errors.push(e)});
  useEffect(()=>{void c.connectors.onLoadConnectors()},[]);
  return <CheckpointStoragePanel {...c.storage} />;
 }
 createRoot(document.getElementById('root')).render(<Fixture/>);
`},bundle:true,write:false,format:'iife',jsx:'automatic',define:{'process.env.NODE_ENV':'"test"'}});
let budget=6000;const writes=[];
const baselineBytes=2048 * 1024 ** 2, budgetedBytes=4096 * 1024 ** 2 + 1;
const status=()=>({ok:true,clients:[],gateway:{checkpointArchiveMaxSizeMb:budget,
 checkpointArchiveUsage:{directory:'/fixture',archiveCount:7,ok:true,baselineBytes,budgetedBytes,
 sizeBytes:baselineBytes+budgetedBytes,protectedSizeBytes:baselineBytes+budgetedBytes,maxSizeMb:budget,archives:[]}}});
const server=createServer(async(req,res)=>{
 res.setHeader('Content-Type','application/json');
 if(req.url.startsWith('/api/app/external-agent/connectors'))return res.end(JSON.stringify(status()));
 if(req.url==='/api/app/external-agent/gateway'){
  let data='';for await(const chunk of req)data+=chunk;const args=JSON.parse(data);writes.push(args);budget=args.checkpointArchiveMaxSizeMb;
  return res.end(JSON.stringify(status()));
 }
 if(req.url==='/fixture.js'){res.setHeader('Content-Type','text/javascript');return res.end(bundle.outputFiles[0].text)}
 res.setHeader('Content-Type','text/html');res.end('<div id="root"></div><script src="/fixture.js"></script>');
});
await new Promise(done=>server.listen(0,'127.0.0.1',done));let browser;
try{
 browser=await chromium.launch({headless:true,channel:'msedge'});const page=await browser.newPage();
 const pageErrors=[];page.on('pageerror',e=>pageErrors.push(e.message));
 const origin=`http://127.0.0.1:${server.address().port}`;await page.goto(origin);
 const input=page.getByRole('spinbutton');
 await page.waitForFunction(()=>document.querySelector('input[type="number"]')?.value==='6000');
 assert.equal(await input.count(),1);
 assert.equal(await input.inputValue(),'6000');
 const capacity = page.locator('[data-checkpoint-archive-quota=capacity]');
 assert.equal(await capacity.getAttribute('data-limit-state',{timeout:1500}),'within');
 assert.match(await page.locator('body').innerText(),/including 2 GB for full backups/);
 assert.equal(await page.getByText('7',{exact:true}).isVisible(),true);
 await input.fill('4096');await page.getByRole('button',{name:'Save',exact:true}).click();
 await page.waitForFunction(()=>!document.querySelector('input[type="number"]').disabled);
 assert.deepEqual(writes,[{checkpointArchiveMaxSizeMb:4096}]);
 assert.equal(await capacity.getAttribute('data-limit-state'),'over');
 const warning = page.getByRole('status').filter({hasText:'Archives protected'});
 await warning.waitFor({timeout:1500});
 assert.match(await warning.innerText(),/exceeding the budget by <0\.1 MB/);
 await input.fill('0');await page.getByRole('button',{name:'Save',exact:true}).click();
 await page.waitForFunction(()=>!document.querySelector('input[type="number"]').disabled);
 assert.deepEqual(writes.at(-1),{checkpointArchiveMaxSizeMb:0});
 assert.equal(await capacity.getAttribute('data-limit-state',{timeout:1500}),'unlimited');
 assert.equal(await warning.count(),0);
 await input.fill('-1');await page.getByRole('button',{name:'Save',exact:true}).click();
 assert.equal(writes.length,2);assert.match((await page.evaluate(()=>window.errors)).at(-1),/0 or a positive number/i);
 await page.reload();await input.waitFor();
 await page.waitForFunction(()=>document.querySelector('input[type="number"]')?.value==='0');
 assert.equal(await input.inputValue(),'0');assert.deepEqual(pageErrors,[]);
 assert.match(await page.locator('body').innerText(),/default is 4 GB/i);
 console.log('PASS: existing 6000 MB, adjustable space budget, unlimited, validation, and reload via the real settings controller/API.');
}finally{await browser?.close();server.closeAllConnections();await new Promise(done=>server.close(done))}
