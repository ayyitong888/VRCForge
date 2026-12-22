import assert from "node:assert/strict";
import { build } from "esbuild";
import { chromium } from "playwright";

const run = { sessionId: "session", clientTurnId: "client", turnId: "turn", status: "completed" };
const events = Array.from({ length: 410 }, (_, sequence) => ({
  id: "event-" + sequence, sequence, timestamp: new Date(1700000000000 + sequence * 1000).toISOString(),
  kind: "tool_result", payload: { actionId: "action-" + sequence, tool: "vrcforge_read_text_file", targetLabel: "tool_" + sequence, status: "completed" },
}));
for (const sequence of [1, 201]) {
  events[sequence] = { ...events[sequence], kind: "context_compaction", payload: { status: "completed" } };
}
events[199].kind = "tool_call";
events[199].payload.status = "started";
events[200].payload = { ...events[199].payload, status: "truncated", summary: "partial result" };
events[409] = { ...events[409], kind: "assistant", payload: { phase: "final_answer", summary: "Accepted answer" } };
const bundle = await build({ stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
import React from "react";
import { createRoot } from "react-dom/client";
import { useChatHistoryTimeline } from "./src/hooks/use-chat-history-timeline";
import { ConversationCard } from "./src/components/chat/conversation-card";
import { initializeI18n } from "./src/i18n";
const run = ${JSON.stringify(run)}, events = ${JSON.stringify(events)};
const receipt = { id:"receipt", type:"agent", response:{ ...run, timelineTruncated:true,
  plan:{reply:"Accepted answer", nextStep:"done"}, timeline:[events[0], events.at(-1)] }};
const chat = { id:"chat", sessionId:run.sessionId };
function Fixture() {
  const { timelinePageFor } = useChatHistoryTimeline("http://fixture.local", true, chat);
  return <>
    <section id="live" data-chat-history-scroll style={{ height:180, overflowY:"auto" }}><ConversationCard item={{id:"live",type:"streaming",clientTurnId:"live",text:"",timeline:events}} /></section>
    <section id="history" data-chat-history-scroll style={{ height:180, overflowY:"auto" }}>
      <ConversationCard item={receipt} historyTimelinePage={timelinePageFor(receipt)} />
    </section>
    <section id="legacy"><ConversationCard item={{id:"old",type:"agent",response:{plan:{nextStep:"done"},
      steps:[{kind:"tool",tool:"inspect",input:"old arguments",result:"old output"}]}}} /></section>
    <section id="cancelled"><ConversationCard item={{...receipt, response:{...receipt.response,
      timelineTruncated:false, status:"cancelled", plan:{nextStep:"cancelled",reply:"Cancelled"}}}} /></section>
  </>;
}
initializeI18n().then(() => createRoot(document.getElementById("root")).render(<Fixture/>));
` }, bundle: true, write: false, platform: "browser", format: "iife" });

const browser = await chromium.launch({ channel: "msedge", headless: true });
try {
  const page = await browser.newPage({ locale: "en-US" });
  page.setDefaultTimeout(6000);
  const reads = [];
  const writes = [];
  await page.route("**/*", route => {
    const request = route.request(), url = new URL(request.url());
    if (request.method() !== "GET" || !url.pathname.endsWith("/timeline")) {
      writes.push(url.pathname);
      return route.abort();
    }
    const start = Number(url.searchParams.get("afterSequence"));
    reads.push(start);
    const end = Math.min(start + 200, events.length);
    const stalled = reads.length === 2;
    return route.fulfill({ headers: { "Access-Control-Allow-Origin": "*" }, json: {
      ok: true, run, events: events.slice(start, end), nextSequence: stalled ? start : end, hasMore: end < events.length,
    } });
  });
  await page.setContent('<style>svg{height:14px;width:14px}button{display:block;height:32px}</style><div id="root"></div>');
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  const history = page.locator("#history");
  const header = history.locator("[data-agent-turn-process-title]");
  await header.waitFor();
  assert.deepEqual(reads, []);
  const legacy = page.locator("#legacy");
  assert.doesNotMatch(await legacy.innerText(), /old arguments|old output/);
  await legacy.locator("button:has([data-chat-turn-elapsed])").click();
  await legacy.locator('[class~="group/run"]').click();
  assert.match(await legacy.innerText(), /old arguments[\s\S]*old output/);
  const cancelled = page.locator("#cancelled");
  assert.equal(await cancelled.getByText("Accepted answer", { exact: true }).count(), 1);
  assert.equal(await cancelled.locator("[data-agent-turn-cancelled]").count(), 1);
  await header.click();
  assert.deepEqual(reads, [], "expanding a saved preview does not fetch earlier activity");
  await history.locator("[data-chat-show-earlier-activity]").click();
  const retry = history.getByRole("button", { name:"Retry loading activity" });
  await retry.waitFor();
  await page.waitForTimeout(120);
  assert.deepEqual(reads, [0, 200], "stalled cursor stops automatic reads");
  assert.equal(await history.locator("[data-agent-context-compaction]").count(), 1);
  await retry.click();
  await history.evaluate(node => node.scrollTop = node.scrollHeight);
  await page.waitForFunction(() => document.querySelector("#history").innerText.includes("207 tools"));
  assert.deepEqual(reads, [0, 200, 200, 400]);
  // Keep the cursor in the transcript. No element focusing, scrolling into
  // view or clicking a continuation is allowed during either reading pass.
  async function readThrough(scope, direction) {
    await scope.hover();
    const seen = new Set();
    let previous;
    for (let step=0; step<180; step++) {
      const { top, end, visible, result } = await scope.evaluate(el => {
        const bounds = el.getBoundingClientRect();
        const inView = node => node.getBoundingClientRect().bottom > bounds.top &&
          node.getBoundingClientRect().top < bounds.bottom;
        const visible = [...el.querySelectorAll('[class~="group/run"]')].flatMap((node,index) =>
          inView(node) ? [index] : []);
        return { top:el.scrollTop, end:el.scrollHeight-el.clientHeight, visible,
          result:inView(el.querySelector("[data-agent-invocation-output-card]")) };
      });
      if (previous !== undefined) {
        const delta = (top-previous)*direction;
        assert.ok(delta>=0 && delta<=150, JSON.stringify({top,previous,direction}));
      }
      previous = top;
      for (const index of visible) seen.add(index);
      if (result) seen.add("output");
      if (direction>0 ? top===end : top===0) return seen;
      await page.mouse.wheel(0,150*direction);
      await page.waitForTimeout(35);
    }
    assert.fail("activity stopped advancing");
  }
  for (const scope of [page.locator("#live"), history]) {
    assert.equal(await scope.locator("[data-agent-context-compaction]").count(), 2);
    assert.doesNotMatch(await scope.innerText(), /Previous activity page|Load more activity/);
    for (const group of await scope.locator("[data-agent-tool-call-group]").all()) await group.locator("button").first().click();
    const tools = scope.locator('[class~="group/run"]');
    assert.equal(await tools.count(), 406, "one start and end across the boundary form a single invocation");
    assert.match(await tools.first().innerText(), /tool_0/);
    assert.match(await tools.last().innerText(), /tool_408/);
    await tools.filter({ hasText:"tool_199" }).click();
    const output = scope.locator("[data-agent-invocation-output-card]");
    assert.match(await output.innerText(), /partial result/);
    assert.match(await output.innerText(), /Result truncated/);
    assert.equal(await tools.first().evaluate(el => getComputedStyle(el.closest("[data-agent-process-content]")).overflowY), "visible");
    await readThrough(scope,-1);
    for (const direction of [1,-1]) {
      const seen = await readThrough(scope,direction);
      assert.ok(seen.delete("output"),"the expanded result actually crossed the viewport");
      assert.equal(seen.size,406);
      assert.equal(await tools.filter({ hasText:"tool_199" }).getAttribute("aria-expanded"),"true");
      console.log(await scope.getAttribute("id"),direction,seen.size,"visible tools and expanded output");
    }
  }
  await header.click();
  assert.equal(await history.getByText("Accepted answer", { exact:true }).count(), 1);
  await header.click();
  assert.equal(await history.locator("[data-agent-context-compaction]").count(), 2);
  assert.deepEqual(reads, [0, 200, 200, 400]);
  assert.deepEqual(writes, []);
  console.log("PASS live and restored activity, stalled cursor retry, cross-page tool result, cancellation and collapse");
} finally {
  await browser.close();
}
