import assert from 'node:assert/strict';
import {build} from 'esbuild';import {createServer} from 'node:http';import {createRequire} from 'node:module';
const bundle=await build({stdin:{resolveDir:process.cwd(),loader:'tsx',contents:`import React from 'react';import {createRoot} from 'react-dom/client';import { ChatMarkdown } from "./src/components/chat/chat-markdown";
import { ChatResourceImageContext } from "./src/features/chat/media/chat-resource-image"; const root=createRoot(document.getElementById('root'));window.mount=(text,context)=>root.render(<ChatResourceImageContext.Provider value={context}><ChatMarkdown text={text}/></ChatResourceImageContext.Provider>);window.calls=[];window.__TAURI_INTERNALS__={invoke:async(command,args)=>{window.calls.push({command,args});}};`},bundle:true,write:false,format:'iife',platform:'browser',jsx:'automatic'});
const server=createServer((req,res)=>{res.setHeader('Content-Type','text/html');res.end('<div id="root"></div><script>'+bundle.outputFiles[0].text.replaceAll('</script','<\\/script')+'</script>')});
await new Promise(r=>server.listen(0,'127.0.0.1',r));const require=createRequire(import.meta.url);const{chromium}=require(process.env.VRCFORGE_PLAYWRIGHT_PATH||'playwright');const browser=await chromium.launch({headless:true,channel:'msedge'});
try{const page=await browser.newPage();await page.goto('http://127.0.0.1:'+server.address().port);const context={endpoint:'fixture',chatId:'chat',projectPath:'E:/Project',sessionId:'session',clientTurnId:'turn'};
await page.evaluate(c=>window.mount('[Report](E:/Project/my%20report.json)\n\n[Bad](javascript:alert(1))\n\n[Network](file://server/share/a.exe)',c),context);
await page.getByRole('link',{name:'Report'}).click();const calls=await page.evaluate(()=>window.calls);assert.equal(calls.length,1);assert.equal(calls[0].command,'open_chat_file');assert.equal(calls[0].args.request.path,'E:/Project/my report.json');assert.equal(calls[0].args.request.clientTurnId,'turn');assert.equal(await page.getByRole('link',{name:'Bad'}).count(),0);assert.equal(await page.getByRole('link',{name:'Network'}).count(),0);assert.match(await page.getByRole('link',{name:'Report'}).getAttribute('class'),/\btext-primary\b.*\bunderline\b/);
const barePath = String.raw`D:\Clothes\_Outfit\.preview\#blue`;
await page.evaluate(({path, context}) => window.mount('打开' + path + '\n\n\\_plain\\_ and `' + path + '`', context), {path:barePath, context});
await page.locator('code').waitFor();
assert.equal(await page.locator('p').first().textContent(), '打开' + barePath);
assert.equal(await page.locator('p').last().textContent(), '_plain_ and ' + barePath);
await page.evaluate(()=>window.mount('[Report](E:/Project/my%20report.json)',null));await page.waitForTimeout(50);assert.equal(await page.getByRole('link',{name:'Report'}).count(),0);console.log('PASS local file click uses scoped native handler; unsafe URLs/contextless paths inert');}finally{await browser.close();server.close();}
