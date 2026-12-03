// Deterministic history-read reproduction for switching chat sessions.
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { build } from "esbuild";

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const itemCount = 1200;
const chatCount = 24;
const fixtureRun = { sessionId: "archive-session", clientTurnId: "archive-client", turnId: "archive-turn", status: "completed" };
const fixtureEvents = Array.from({ length: 676 }, (_, sequence) => ({
  id: `archived-action-${sequence}`, sequence, timestamp: new Date(Date.UTC(2026, 11, 2, 0, 0, sequence)).toISOString(),
  kind: sequence === 675 ? "assistant" : sequence % 2 ? "tool_result" : "tool_call",
  payload: sequence === 675 ? { phase: "final_answer", summary: "Archived final reply" }
    : { tool: "vrcforge_read_text_file", actionId: `action-${Math.floor(sequence / 2)}`, status: sequence % 2 ? "ok" : "started" },
}));
const originalTimeline = process.env.VRCFORGE_BATCH2_CHAT_REPLAY
  ? JSON.parse(await readFile(process.env.VRCFORGE_BATCH2_CHAT_REPLAY, "utf8"))
  : {
    run: fixtureRun, events: fixtureEvents,
    terminal: { plan: { reply: "Archived final reply", nextStep: "done" }, timeline: [...fixtureEvents.slice(0, 255), fixtureEvents[675]] },
  };
const bundle = await build({
  stdin: {
    resolveDir: process.env.VRCFORGE_TEST_SOURCE_ROOT || process.cwd(), loader: "tsx",
    contents: `
      import React, { useState } from "react";
      import { createRoot } from "react-dom/client";
      import i18n from "i18next";
      import { initReactI18next } from "react-i18next";
      import { useChatSessions } from "./src/hooks/use-chat-sessions";
      import { useChatHistoryTimeline } from "./src/hooks/use-chat-history-timeline";
      import { ConversationCard } from "./src/components/chat/conversation-card";
      import english from "./src/locales/en-US.json";
      i18n.use(initReactI18next).init({lng:"en-US",resources:{"en-US":{translation:english}},interpolation:{escapeValue:false}});
      const archive = ${JSON.stringify({ run: originalTimeline.run, terminal: originalTimeline.terminal })};
      const archivePlan = { summary: "", planner: "llm", shellNeeded: false, ...archive.terminal.plan };
      // The archived ledger need not carry a final model event. The saved response owns its display.
      if (!archive.terminal.timeline.some(event => event.payload.phase === "final_answer")) {
        archivePlan.publicMessages = [{ id: "saved-reply", text: archivePlan.reply, phase: "final_answer" }];
      }
      const archiveChat = { id: "archive-chat", sessionId: archive.run.sessionId, projectPath: "", items: [
        { id: "archived-receipt", type: "agent", response: { ...archive.run, ...archive.terminal, timelineTruncated: true,
          plan: archivePlan } },
      ] };
      function ArchivedActivity() {
        const { chat, timelinePageFor } = useChatHistoryTimeline(window.location.origin, true, archiveChat);
        const item = chat.items[0];
        window.projectedEventIds = item.response.timeline.filter(event => event.id !== "public-saved-reply").map(event => event.id);
        return <ConversationCard item={item} historyTimelinePage={timelinePageFor(item)} runtimeActive={false} />;
      }
      let historyReads = 0;
      const chats = Array.from({length:${chatCount}},(_,chatIndex)=>{
        const items = new Proxy(Array.from({length:${itemCount}},(_,itemIndex)=>({
          id:"item-"+chatIndex+"-"+itemIndex,type:"assistant",text:"synthetic history"
        })),{get(target,key,receiver){
          if(typeof key==="string" && /^(0|[1-9][0-9]*)$/.test(key)) historyReads++;
          return Reflect.get(target,key,receiver);
        }});
        return {id:"chat-"+chatIndex,sessionId:"session-"+chatIndex,title:"History "+chatIndex,
          projectPath:"",projectType:"general",createdAt:"2026-01-01T00:00:00Z",
          updatedAt:"2026-01-01T00:00:00Z",revision:0,items};
      });
      window.resetHistoryReads=()=>{historyReads=0};
      window.readHistoryReads=()=>historyReads;
      const noop=()=>{};
      function Fixture(){
        const [showArchive, setShowArchive] = useState(false);
        const sessions=useChatSessions({activeView:"chat",endpoint:"",runtimeConnected:false,projectPrefsReady:true,
          projectPaths:[],customProjectPaths:[],activeProjectPath:"",activeProjectType:"general",
          setActiveProjectPath:noop,setActiveProjectType:noop,setActiveView:noop,setError:noop,
          expandProjectGroup:noop,initialChatState:{chats,activeChatId:chats[0].id}});
        return <><output data-testid="active">{sessions.activeChatId}</output>
          <button onClick={()=>sessions.openChat(chats[1])}>open target</button>
          <button onClick={()=>setShowArchive(true)}>open archive</button>
          {showArchive && <ArchivedActivity/>}</>;
      }
      createRoot(document.getElementById("root")).render(<Fixture/>);
    `,
  },
  bundle: true, write: false, format: "iife", platform: "browser",
});
// Task-owned loopback fixture: synthetic public data, no credentials/auth needed.
// Browser and ephemeral server are both closed in finally.
const timelineCursors = [];
let wrongTurn = false;
const server = createServer((request, response) => {
  const url = new URL(request.url, "http://127.0.0.1");
  if (url.pathname === "/api/app/agent/runs/timeline") {
    const cursor = Number(url.searchParams.get("afterSequence"));
    const end = Math.min(cursor + 200, originalTimeline.events.length);
    timelineCursors.push(cursor);
    response.setHeader("Content-Type", "application/json");
    response.end(JSON.stringify({ ok: true, run: wrongTurn ? { ...originalTimeline.run, turnId: "different-turn" } : originalTimeline.run,
      events: originalTimeline.events.slice(cursor, end), nextSequence: end, hasMore: end < originalTimeline.events.length }));
    return;
  }
  response.setHeader("Content-Type", "text/html; charset=utf-8");
  response.end('<!doctype html><div id="root"></div><script>'+bundle.outputFiles[0].text.replaceAll("</script", "<\\/script")+'</script>');
});
let browser;
try {
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  browser = await chromium.launch({ channel: "msedge", headless: true });
  const page = await browser.newPage();
  page.setDefaultTimeout(8000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.getByTestId("active").waitFor();
  await page.evaluate(() => window.resetHistoryReads());
  await page.getByRole("button", { name: "open target" }).click();
  await page.getByTestId("active").filter({ hasText: "chat-1" }).waitFor();
  const reads = await page.evaluate(() => window.readHistoryReads());
  assert.ok(reads <= itemCount * 2,
    `one switch scanned ${reads} history entries; target-only lastViewed scan budget is ${itemCount * 2}`);
  await page.getByRole("button", { name: "open archive" }).click();
  const processHeader = page.locator("[data-agent-turn-process-group] button").first();
  const reply = page.getByText(originalTimeline.terminal.plan.reply, { exact: true }).first();
  await reply.waitFor();
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  assert.deepEqual(timelineCursors, [], "an unopened timeline requests no ledger pages");

  const loadMore = page.getByRole("button", { name: "Load more activity" });
  await processHeader.click();
  await loadMore.waitFor();
  assert.deepEqual(timelineCursors, [0], "expansion requests only the first page");
  await processHeader.click();
  await processHeader.click();
  await loadMore.waitFor();
  assert.deepEqual(timelineCursors, [0], "reopening uses the page already read");

  const beforeMismatch = await page.evaluate(() => window.projectedEventIds);
  wrongTurn = true;
  await loadMore.click();
  const retry = page.getByRole("button", { name: "Retry loading activity" });
  await retry.waitFor();
  assert.deepEqual(await page.evaluate(() => window.projectedEventIds), beforeMismatch, "another invocation cannot modify the receipt");
  wrongTurn = false;
  await retry.click();
  await loadMore.click();
  await loadMore.click();
  await page.waitForFunction(count => window.projectedEventIds.length === count, originalTimeline.events.length);
  const ids = await page.evaluate(() => window.projectedEventIds);
  assert.deepEqual(new Set(ids), new Set(originalTimeline.events.map(event => event.id)));
  assert.deepEqual(timelineCursors, [0, 200, 200, 400, 600], "each click reads one cursor and rejection leaves it retryable");
  assert.equal(await reply.isVisible(), true);
  assert.equal(await loadMore.count(), 0, "the final page removes the pagination control");
  assert.deepEqual(errors, []);
  console.log(`PASS: ${chatCount} synthetic histories × ${itemCount} entries; switching read ${reads} history entries.`);
  console.log(`PASS: ${originalTimeline.events.length} ${process.env.VRCFORGE_BATCH2_CHAT_REPLAY ? "original replay" : "fixture"} events retained; no unopened requests and one request per expansion/page.`);
} finally {
  await browser?.close();
  await new Promise((resolve) => server.close(resolve));
}
