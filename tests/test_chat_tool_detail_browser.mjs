import assert from "node:assert/strict";
import { build } from "esbuild";
import { createRequire } from "node:module";
const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");

const bundle = await build({ stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
import React, { useState } from "react";
import { createRoot } from "react-dom/client";
import { buildDurableTimelineRows } from "./src/components/chat/conversation-timeline";
import { ChatToolEndpoint } from "./src/components/chat/chat-tool-detail";
import i18n from "i18next";
import { initReactI18next } from "react-i18next";
import english from "./src/locales/en-US.json";
i18n.use(initReactI18next).init({lng:"en-US",resources:{"en-US":{translation:english}},interpolation:{escapeValue:false}});
const events = ["first", "second"].map((id, index) => ({ id, kind: "tool_result", sequence: index,
  timestamp: new Date(index * 1000).toISOString(), payload: { actionId:"repeated", status:"completed", tool:id,
    detailRef:{sessionId:"s",clientTurnId:"reused",turnId:"server-turn",eventId:id,stepIndex:index} } }));
function Fixture() {
  const [shown, show] = useState(true);
  return <ChatToolEndpoint.Provider value="http://fixture.local"><button id="switch" onClick={()=>show(v=>!v)}>switch</button>
    {shown && buildDurableTimelineRows(events, 1, [], {live: true})}</ChatToolEndpoint.Provider>;
}
createRoot(document.getElementById("root")).render(<Fixture/>);
` }, bundle: true, write: false, platform:"browser", format:"iife" });
const browser = await chromium.launch({ channel:"msedge", headless:true });
try {
  const page = await browser.newPage();
  page.setDefaultTimeout(8000);
  await page.setContent('<div id="root"></div>');
  // Simulate an IPC response which arrives even after cancellation. Keep only weak probes to decoded steps.
  await page.evaluate(() => {
    window.reads = [];
    window.probes = [];
    const parse = JSON.parse;
    JSON.parse = (...args) => {
      const record = parse(...args);
      if (record?.step?.probe) window.probes.push(new WeakRef(record.step));
      return record;
    };
    window.fetch = (url, options) => new Promise(resolve => {
      const ref = JSON.parse(options.body);
      const record = { id:ref.eventId, index:ref.stepIndex, signal:options.signal };
      window.reads.push(record);
      record.finish = (label, large = false) => {
        delete record.finish;
        resolve(new Response(JSON.stringify({ok:true, step:{probe:true,input:"input-"+label,
          result:{label, text:large ? "x".repeat(2 * 1024 * 1024) : label}}})));
      };
    });
  });
  await page.addScriptTag({content:bundle.outputFiles[0].text});
  await page.locator("[data-agent-tool-call-group] button").first().click();
  const tool = name => page.locator(".group\\/run").filter({hasText:name});
  assert.equal(await page.evaluate(() => window.reads.length), 0);
  await tool("first").click();
  await tool("first").click();
  await tool("first").click();
  await page.waitForFunction(() => window.reads.length === 2);
  assert.equal(await page.evaluate(() => window.reads[0].signal.aborted), true);
  await page.evaluate(() => window.reads[1].finish("second-open"));
  await page.getByText("input-second-open", {exact:true}).waitFor();
  await page.evaluate(() => window.reads[0].finish("stale-result"));
  await tool("first").click();
  await tool("second").click();
  await page.waitForFunction(() => window.reads.length === 3);
  const began = performance.now();
  await page.evaluate(() => window.reads[2].finish("different-invocation", true));
  await page.getByText("input-different-invocation", {exact:true}).waitFor();
  const elapsed = performance.now() - began;
  assert.deepEqual(await page.evaluate(() => window.reads.map(({id,index})=>[id,index])), [["first",0],["first",0],["second",1]]);
  assert.equal(await page.getByText("input-stale-result",{exact:true}).count(),0);
  await page.locator("#switch").click();
  const cdp = await page.context().newCDPSession(page);
  await cdp.send("HeapProfiler.collectGarbage");
  const retained = await page.evaluate(() => window.probes.filter(ref => ref.deref()).length);
  assert.equal(retained, 0, "no decoded detail step is reachable after unmount and test-only GC");
  await page.locator("#switch").click();
  await page.locator("[data-agent-tool-call-group] button").first().click();
  await tool("first").click();
  await page.waitForFunction(() => window.reads.length === 4);
  await page.locator("#switch").click();
  await page.evaluate(() => window.reads[3].finish("late-after-switch"));
  assert.equal(await page.getByText("input-late-after-switch",{exact:true}).count(),0);
  console.log(`PASS two repeated action IDs, close/reopen, switch and late responses. 2 MiB detail display ${elapsed.toFixed(1)} ms after delivery, ${retained} retained parsed steps after GC.`);
} finally {
  await browser.close();
}
