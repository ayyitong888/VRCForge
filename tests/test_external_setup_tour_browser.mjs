import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { openWorkspace, unity } from "./test_sidebar_project_navigation_ui.mjs";
import { openAppSelect, selectAppOption } from "./fixtures/app-select.mjs";
// Local UI-only fixture: no provider credentials, connector config, or external requests.
// Test server is loopback-only, fixture-owned, and closed in finally.
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { readFile } from "node:fs/promises";
import { build } from "esbuild";
import postcss from "postcss";
import tailwindcss from "tailwindcss";

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const bundle = await build({ stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
import React,{StrictMode,useState} from 'react';import{createRoot}from'react-dom/client';
import i18n from 'i18next';import{initReactI18next}from'react-i18next';import en from './src/locales/en-US.json';
import{ExternalSetupTour}from'./src/components/onboarding/external-setup-tour';
i18n.use(initReactI18next).init({lng:'en-US',resources:{'en-US':{translation:en}}});
const clients=[['codexApp','Codex App'],['codexCli','Codex CLI'],['claudeCode','Claude Code CLI'],['claudeCowork','Claude Cowork App'],['deepseekHarness','DeepSeek Harness'],['generic','Generic client']];
function Fixture(){const[open,setOpen]=useState(false);const[mounted,setMounted]=useState(true);const[returned,setReturned]=useState(0);const[mutations,setMutations]=useState(0);const[gatewayEnabled,setGatewayEnabled]=useState(false);
window.fixture={open:()=>setOpen(true),enableGateway:()=>setGatewayEnabled(true),unmount:()=>setMounted(false),shiftLayout:()=>{const row=document.querySelector('[data-onboarding-client="deepseekHarness"]');const block=document.createElement('div');block.id='layout-shift';block.style.height='96px';row.before(block)},scrollInner:()=>{const el=document.querySelector('#client-scroll');el.scrollTop-=60;el.dispatchEvent(new Event('scroll'))}};
return <><output id="returned">{returned}</output><output id="mutations">{mutations}</output><div data-onboarding-external="gateway" style={{margin:'40px auto',maxWidth:600}}><button onClick={()=>setMutations(x=>x+1)}>Gateway toggle</button></div><div id="client-scroll" style={{height:260,overflowY:'auto',maxWidth:600,margin:'0 auto'}}>{clients.map(([id,label])=><div key={id} data-onboarding-client={id} data-onboarding-client-label={label} style={{height:150,marginBottom:20,padding:20,border:'1px solid gray'}}><span>{label}</span><button onClick={()=>setMutations(x=>x+1)}>Install</button><input type="checkbox" onChange={()=>setMutations(x=>x+1)}/></div>)}</div>{mounted&&<ExternalSetupTour open={open} gatewayEnabled={gatewayEnabled} onReturn={()=>{setReturned(x=>x+1);setOpen(false)}}/>}</>}
createRoot(document.getElementById('root')).render(<StrictMode><Fixture/></StrictMode>);` }, bundle: true, write: false, format: "iife", jsx: "automatic", loader: { ".css": "empty" }, define: { "process.env.NODE_ENV": '"development"' } });
const styles = await Promise.all(["node_modules/driver.js/dist/driver.css", "src/theme.css",
  "src/components/onboarding/provider-setup-tour.css"].map(path => readFile(path, "utf8")));
const { css } = await postcss([tailwindcss]).process(styles.join("\n") +
  "\n@tailwind base; @tailwind components; @tailwind utilities;", { from: "src/styles.css" });
const server = createServer((request,response)=>{
  if(request.url==="/fixture.js"){response.setHeader("Content-Type","text/javascript");response.end(bundle.outputFiles[0].text);return;}
  response.setHeader("Content-Type","text/html");response.end(`<style>:root{--card:0 0% 100%;--foreground:0 0% 10%;--muted-foreground:0 0% 30%;--border:0 0% 80%}${css}</style><div id="root"></div><script src="/fixture.js"></script>`);
});
await new Promise(resolve=>server.listen(0,"127.0.0.1",resolve));
let browser;
try {
  browser=await chromium.launch({headless:true,channel:process.env.VRCFORGE_BROWSER_CHANNEL||"msedge"});
  const page=await browser.newPage({viewport:{width:1100,height:720},reducedMotion:"no-preference"});
  page.setDefaultTimeout(5000);
  page.on("pageerror", error => console.error("fixture page error:", error.message));
  await page.goto(`http://127.0.0.1:${server.address().port}/`);
  await page.waitForFunction(()=>Boolean(window.fixture));
  await page.evaluate(()=>window.fixture.open());
  await page.waitForSelector(".driver-popover");
  assert.equal(await page.locator('[data-onboarding-external="gateway"].driver-active-element').count(),1);
  assert.equal(await page.locator(".driver-popover-next-btn").isDisabled(),true,"gateway-off must block progression");
  assert.equal(await page.locator(".vrcforge-provider-tour-return").count(),1,"return must remain available while gateway is off");
  assert.equal(await page.locator("#mutations").innerText(),"0");
  await page.evaluate(()=>window.fixture.enableGateway());
  await page.waitForFunction(()=>!document.querySelector(".driver-popover-next-btn")?.disabled);
  await page.locator(".driver-popover-next-btn").click();
  await page.waitForSelector('.vrcforge-external-tour-client-picker [role="combobox"]');
  const clientSelect=page.locator('.vrcforge-external-tour-client-picker [role="combobox"]');
  const listbox = await openAppSelect(clientSelect);
  assert.equal(await listbox.getByRole("option").count(),6);
  await clientSelect.press("Escape");
  assert.equal(await listbox.count(),0,"Escape dismisses the picker without leaving the tour");
  await selectAppOption(clientSelect, "deepseekHarness");
  await page.waitForFunction(()=>document.querySelector('[data-onboarding-client="deepseekHarness"]')?.classList.contains("driver-active-element"));
  assert.equal(await page.locator("#mutations").innerText(),"0","client selection must not install, click, or toggle anything");
  assert.equal(await page.locator(".driver-active-element").count(),1,"switching clients must clear the previous highlight");
  const beforeLayoutShift=await page.evaluate(()=>({top:document.querySelector(".driver-active-element").getBoundingClientRect().top,path:document.querySelector(".driver-overlay path")?.getAttribute("d")}));
  await page.evaluate(()=>window.fixture.shiftLayout());
  await page.waitForFunction((old)=>{const target=document.querySelector(".driver-active-element");const path=document.querySelector(".driver-overlay path")?.getAttribute("d");return target&&target.getBoundingClientRect().top>old.top+50&&path&&path!==old.path},beforeLayoutShift);
  const afterLayoutShift=await page.evaluate(()=>({top:document.querySelector(".driver-active-element").getBoundingClientRect().top,path:document.querySelector(".driver-overlay path")?.getAttribute("d")}));
  assert.ok(afterLayoutShift.top>beforeLayoutShift.top+50,"layout shift must move the active target");assert.notEqual(afterLayoutShift.path,beforeLayoutShift.path,"overlay spotlight must follow layout shift");
  const holeTop = Number(afterLayoutShift.path.match(/Z\s*M[-\d.]+,([-\d.]+)/)?.[1]);
  assert.ok(Math.abs(holeTop - (afterLayoutShift.top - 10)) < 1, "spotlight must align with the shifted target");
  const before=await page.evaluate(()=>({top:document.querySelector(".driver-active-element").getBoundingClientRect().top,path:document.querySelector(".driver-overlay path")?.getAttribute("d")}));
  await page.evaluate(()=>window.fixture.scrollInner());
  await page.waitForFunction((old)=>{const target=document.querySelector(".driver-active-element");const path=document.querySelector(".driver-overlay path")?.getAttribute("d");return target&&Math.abs(target.getBoundingClientRect().top-old.top)>50&&path&&path!==old.path},before);
  const after=await page.evaluate(()=>({top:document.querySelector(".driver-active-element").getBoundingClientRect().top,path:document.querySelector(".driver-overlay path")?.getAttribute("d")}));
  assert.ok(Math.abs(after.top-before.top)>50);assert.notEqual(after.path,before.path);
  await page.locator(".driver-popover-next-btn").click();
  await page.waitForFunction(()=>document.querySelector('[data-onboarding-client="deepseekHarness"]')?.classList.contains("driver-active-element"));
  assert.equal(await page.locator("#mutations").innerText(),"0");
  await page.keyboard.press("Escape");
  await page.waitForFunction(()=>document.querySelector("#returned").textContent==="1");
  assert.equal(await page.locator(".driver-overlay").count(),0);
  await page.evaluate(()=>window.fixture.open());await page.waitForSelector(".driver-popover");
  await page.evaluate(()=>window.fixture.unmount());await page.waitForSelector(".driver-popover",{state:"detached"});
  assert.equal(await page.locator("#returned").innerText(),"1","unmount must not return or mutate onboarding");
  console.log("external setup tour: gateway/client selection, no-op actions, nested scroll, Escape, unmount: ok");
} finally { if(browser)await browser.close(); await new Promise(resolve=>server.close(resolve)); }

// Run the actual App wiring as well. A gateway alone (or an expired self-test)
// cannot complete the onboarding checklist.
const startup = await createStartupBrowserFixture();
try {
  for (const fresh of [false, true]) {
    const { page, errors } = await openWorkspace(startup.openStartup, {
      selectedProjectPath: unity.path,
      beforeNavigate: page => page.addInitScript(() => localStorage.removeItem("vrcforge_onboarded")),
      respond: async ({ path }, route) => {
        if (path === "/api/app/agent/memory/review") {
          await route.fulfill({ json: { ok: true, runStatus: { state: "idle" }, candidates: [] } });
          return true;
        }
        if (path !== "/api/app/external-agent/connectors") return;
        await route.fulfill({ json: {
          ok: true, contextProjectPath: unity.path, gateway: { enabled: true },
          clients: { deepseekHarness: { installed: true } },
          connectorActions: { deepseekHarness: {
            action: "install", ok: true, verificationScope: "installation_self_test",
            verificationExpiresAt: Date.now() / 1000 + (fresh ? 120 : -120), handshake: { ready: true },
          } },
        } });
        return true;
      },
    });
    await page.locator("header").first().getByText(unity.name, { exact: true }).waitFor();
    const onboarding = page.locator("[data-vrcforge-onboarding]");
    await onboarding.getByRole("button", { name: "Configure MCP client" }).click();
    if (fresh) {
      await onboarding.locator('[data-vrcforge-onboarding-checklist-item][data-state=done][aria-current=step]').waitFor();
      assert.equal(await page.locator(".driver-popover").count(), 0);
    } else {
      await page.locator("[data-connector-verification=expired]").waitFor();
      await page.locator(".driver-popover").waitFor();
      assert.equal(await onboarding.isVisible(), false);
    }
    assert.deepEqual(errors, []);
    await page.close();
  }
} finally {
  await startup.close();
}
