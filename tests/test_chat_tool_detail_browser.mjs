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
const receipts = ["not_executed", "failed", "failed"].map((status, index) => ({
  ...events[0], id:"receipt-"+index, sequence:index,
  payload:{tool:"reader", status, actionId:"repeat", summary:"notice-"+index,
    detailRef:{chatId:"chat",itemId:"row",eventId:"receipt-"+index}}
}));
const child = ["delegate_subagent", "resume_subagent", "wait_for_subagent", "resume_subagent", "wait_for_subagent", "wait_for_subagent"].map((name, i) => ({
  ...events[0], id:"child-"+i, sequence:i+1, timestamp:new Date((i+1)*1000).toISOString(),
  payload:{tool:"vrcforge_"+name, status:["ok","completed","waiting","not_executed","failed","ok"][i],
    detailRef:{chatId:"chat",itemId:"row",eventId:"child-"+i}}
}));
const start = (id, ms) => ({id:"subagent-event-"+id+"-1",kind:"subagent",timestamp:new Date(ms).toISOString(),
  payload:{status:"started",dispatchBatchId:"parallel",label:id}});
function Fixture() {
  const [children, showChildren] = useState(false);
  if (children) return <ChatToolEndpoint.Provider value="http://fixture.local">
    {buildDurableTimelineRows([start("one",500),child[0],start("two",1500),...child.slice(1)], 1, [],
      {live:true,onOpenSubAgent:id=>window.opened=id})}</ChatToolEndpoint.Provider>;
  return <><button id="children" onClick={()=>showChildren(true)}>children</button><Ordinary/></>;
}
function Ordinary() {
  const [history, open] = useState(false);
  const [shown, show] = useState(true);
  const [batch, showBatch] = useState("");
  const members = ["ok","truncated","failed"].map((status,i) => ({
    ...events[0], id:"part-"+i, sequence:i, payload:{tool:"reader", status, batchActionId:"group",
      detailRef:{chatId:"chat",itemId:"row",eventId:"part-"+i}}
  }));
  const parent = {...events[0], id:"batch", sequence:3, payload:{tool:"call_batch",actionId:"group",status:"ok",
    detailRef:{sessionId:"s",clientTurnId:"client",turnId:"turn",eventId:"batch"}}};
  const standalone = {...events[1], payload:{...events[1].payload,tool:"reader"}};
  return <ChatToolEndpoint.Provider value="http://fixture.local"><button id="switch" onClick={()=>show(v=>!v)}>switch</button>
    <button id="history" onClick={()=>{open(true);show(true)}}>history</button>
    <button id="pending-batch" onClick={()=>showBatch("pending")}>pending</button>
    <button id="batch" onClick={()=>showBatch("settled")}>batch</button>
    {shown && buildDurableTimelineRows(batch === "pending" ? members.slice(0,2) :
      batch ? [...members,parent,standalone] : history ? receipts : events, 1, [], {live: true})}</ChatToolEndpoint.Provider>;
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
  const groups = page.locator("[data-agent-tool-call-group]");
  assert.equal(await groups.count(), 1, "switching tools keeps one open group");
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
  await page.evaluate(() => {
    window.fetch = async (_, options) => {
      const {eventId} = JSON.parse(options.body);
      const index = Number(eventId.split("-")[1]);
      window.reads.push(eventId);
      if (index === 2 && window.reads.filter(id => id === eventId).length === 1) return new Response("", {status:404});
      const step = {status:index ? "failed" : "not_executed", summary:"notice-"+index};
      if (index === 2) Object.assign(step, {arguments:{path:"specific-input"},error:"specific-error",
        summary:"HTTP 503 Service unavailable. Retry after 20 seconds."});
      return new Response(JSON.stringify({ok:true,step}));
    };
  });
  await page.locator("#history").click();
  await page.locator("[data-agent-tool-call-group] button").first().click();
  const rows = page.locator("button.group\\/run");
  await rows.nth(0).click();
  const output = page.locator("[data-agent-invocation-output-card]");
  assert.match(await output.innerText(), /Not executed/);
  assert.match(await output.innerText(), /notice-0/);
  await rows.nth(0).click();
  await rows.nth(1).click();
  await output.getByText("notice-1", {exact:true}).waitFor();
  assert.match(await output.innerText(), /Failed/);
  await rows.nth(1).click();
  await rows.nth(2).click();
  await page.getByRole("button", {name:"Retry"}).waitFor();
  assert.match(await output.innerText(), /notice-2/, "a missing detailed receipt cannot hide the public summary");
  await page.getByRole("button", {name:"Retry"}).click();
  await output.getByText("specific-error", {exact:true}).waitFor();
  assert.match(await output.innerText(), /HTTP 503 Service unavailable\. Retry after 20 seconds\./);
  assert.match(await page.locator("body").innerText(), /specific-input/);
  assert.deepEqual(await page.evaluate(() => window.reads.slice(4)), ["receipt-0","receipt-1","receipt-2","receipt-2"]);
  await page.evaluate(() => {
    window.reads = [];
    window.fetch = async (_, options) => {
      const {eventId} = JSON.parse(options.body);
      window.reads.push(eventId);
      const batchEvents = ["ok","truncated","failed"].map((status,i) => ({
        id:"part-"+i, sequence:i, kind:"tool_result", timestamp:new Date(i*1000).toISOString(),
        payload:{tool:"reader", status, detailRef:{chatId:"chat",itemId:"row",eventId:"part-"+i}}
      }));
      const step = eventId === "batch" ? {tool:"call_batch",status:"ok",batchEvents} : {result:"detail-"+eventId};
      return new Response(JSON.stringify({ok:true,step}));
    };
  });
  await page.locator("#pending-batch").click();
  assert.equal(await rows.count(), 1, "a partial stream starts with a single batch row");
  await tool("call_batch").click();
  assert.equal(await tool("reader").count(), 2);
  assert.deepEqual(await page.evaluate(() => window.reads), [], "no settlement to fetch while the batch is running");
  await page.locator("#batch").click();
  await page.locator("[data-agent-tool-call-group] button").first().click();
  assert.equal(await rows.count(), 2, "only the batch and the independent call belong at the top level");
  assert.equal(await tool("reader").count(), 1);
  await tool("call_batch").click();
  const parts = page.locator("[data-agent-run-detail] button.group\\/run");
  await parts.nth(2).waitFor();
  assert.equal(await rows.count(), 5, "opening the batch shows each child exactly once");
  assert.match(await parts.nth(1).innerText(), /Result truncated/);
  assert.match(await parts.nth(2).innerText(), /Failed/);
  assert.deepEqual(await page.evaluate(() => window.reads), ["batch"]);
  await parts.nth(1).click();
  await page.getByText("detail-part-1", {exact:true}).waitFor();
  assert.deepEqual(await page.evaluate(() => window.reads), ["batch","part-1"]);
  await tool("call_batch").click();
  assert.equal(await rows.count(), 2);
  assert.equal(await page.getByText("detail-part-1", {exact:true}).count(), 0);
  await page.evaluate(() => {
    window.reads = [];
    window.fetch = async (_, options) => {
      const {eventId} = JSON.parse(options.body);
      window.reads.push(eventId);
      return new Response(JSON.stringify({ok:true,step:{arguments:{task:"input-"+eventId},result:{message:"output-"+eventId},
        providerConfig:{apiKey:"private-sentinel"}}}));
    };
  });
  await page.locator("#children").click();
  const group = page.locator("[data-subagent-start-group]");
  assert.equal(await group.locator("[data-subagent-activity]").count(), 2);
  assert.equal(await group.locator("[data-subagent-member]").count(), 0);
  assert.equal(await rows.count(), 0, "dispatch, resume and wait receipts stay out of the main feed");
  assert.equal(await page.locator("details").count(), 0);
  assert.match(await page.locator("body").innerText(), /Couldn.t resume|Couldn.t continue|Failed to resume|childResumeFailed/i);
  await group.locator("button[aria-expanded=false]").click();
  assert.equal(await group.locator("[data-subagent-member]").count(), 2);
  await group.locator('[data-subagent-member="two"] button').click();
  assert.equal(await page.evaluate(() => window.opened), "two");
  await group.locator("button[aria-expanded=true]").click();
  assert.equal(await group.locator("[data-subagent-member]").count(), 0);
  assert.deepEqual(await page.evaluate(() => window.reads), [], "opening the group does not fetch internal tool receipts");
  console.log(`PASS two repeated action IDs, close/reopen, switch and late responses. 2 MiB detail display ${elapsed.toFixed(1)} ms after delivery, ${retained} retained parsed steps after GC.`);
} finally {
  await browser.close();
}
