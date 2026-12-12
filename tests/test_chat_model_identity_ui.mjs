import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { build } from "esbuild";

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { initializeI18n } from "./src/i18n";
    import { Composer } from "./src/components/chat/composer";
    import { SubAgentRoutePicker } from "./src/components/chat/subagent-route-picker";
    import { ConversationCard } from "./src/components/chat/conversation-card";
    import { RuntimeRunRow } from "./src/components/runtime/runtime-sidebar-ui";
    const route = { provider: "openrouter", providerLabel: "VendorFixture", model: "vendor/model-x" };
    const vision = { ...route, status: "analyzed", imageCount: 1 };
    function History({ id, ...fields }) {
      const response = { ok: true, observe: {}, plan: { planner: "runtime", plannerFailure: { code: "failed" } }, ...fields };
      return <section id={id}><ConversationCard item={{ id, type: "agent", ...route, response }} /></section>;
    }
    void initializeI18n().then(() => createRoot(document.getElementById("root")).render(<>
      <section id="empty"><Composer input="" setInput={()=>{}} mainProvider="openrouter" model="  "
        onSubmit={()=>{}} onSwitchMode={()=>{}} onOpenModelSettings={()=>{}} /></section>
      <section id="worker"><SubAgentRoutePicker mainProvider="custom" mainModel="main"
        route={route} onChange={()=>{}} /></section>
      <section id="live"><ConversationCard item={{id:"live", type:"streaming", ...route,
        clientTurnId:"live-turn", text:"streamed answer"}} /></section>
      <History id="failure" model="team/custom-model" />
      <History id="missing" />
      <History id="legacy" vision={vision} />
      <History id="step" steps={[{ ...vision, kind: "vision" }]} />
      <History id="durable" model="actual-model" timeline={[{id:"a", sequence:1, kind:"assistant",
        payload:{phase:"final_answer", status:"completed", summary:"raw vendor/model-x"}}]} />
      <section id="ledger"><RuntimeRunRow run={route} /></section>
      <section id="custom"><RuntimeRunRow run={{...route,provider:"custom"}} /></section>
    </>));
  ` },
  bundle: true, write: false, platform: "browser", format: "iife", jsx: "automatic",
});
const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage({ locale: "en-US" });
  page.on("pageerror", error => console.error(error));
  await page.setContent('<div id="root"></div>');
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  await page.locator("#ledger").waitFor({ timeout: 4000 });
  assert.equal(await page.locator('#empty button[aria-label^="Change model"]').count(), 0);
  assert.equal(await page.locator("#empty [data-context-percent]").getAttribute("data-context-percent"), "unknown");
  assert.doesNotMatch(await page.locator("#root").innerText(), /VendorFixture|OpenRouter|�/i);
  assert.equal(await page.locator("#worker button").innerText(), "model-x");
  assert.match(await page.locator("#live").innerText(), /streamed answer/);
  assert.match(await page.locator("#failure").innerText(), /team\/custom-model/);
  assert.doesNotMatch(await page.locator("#missing").innerText(), /model-x|·/);
  for (const id of ["legacy", "step", "ledger"]) {
    const text = await page.locator("#" + id).innerText();
    assert.match(text, /model-x/);
    assert.doesNotMatch(text, /vendor\//);
  }
  assert.match(await page.locator("#custom").innerText(), /vendor\/model-x/);
  assert.match(await page.locator("#durable").innerText(), /raw vendor\/model-x/);
  assert.match(await page.locator("#durable").innerText(), /actual-model/);
  console.log("PASS chat model labels, missing metadata, failure, history, vision and ledger");
} finally {
  await browser.close();
}
