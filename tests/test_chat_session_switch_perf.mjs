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
const fixtureEvents = Array.from({ length: 1276 }, (_, sequence) => ({
  id: `archived-action-${sequence}`, sequence,
  timestamp: sequence === 450 ? "" : new Date(Date.UTC(2026, 11, 2, 0, 0, sequence)).toISOString(),
  kind: sequence === 1275 || sequence === 188 ? "assistant" : sequence % 2 ? "tool_result" : "tool_call",
  payload: sequence === 1275 ? { phase: "final_answer", summary: "Archived final reply" }
    : sequence === 188 ? { phase: "commentary", summary: "Earlier public dialogue" }
    : { tool: "vrcforge_read_text_file", actionId: `action-${Math.floor(sequence / 2)}`, status: sequence % 2 ? "ok" : "started" },
}));
const originalTimeline = process.env.VRCFORGE_BATCH2_CHAT_REPLAY
  ? JSON.parse(await readFile(process.env.VRCFORGE_BATCH2_CHAT_REPLAY, "utf8"))
  : {
    run: fixtureRun, events: fixtureEvents,
    terminal: { plan: { reply: "Archived final reply", nextStep: "done" }, timeline: [...fixtureEvents.slice(0, 12), fixtureEvents.at(-1)] },
  };
const bundle = await build({
  stdin: {
    resolveDir: process.env.VRCFORGE_TEST_SOURCE_ROOT || process.cwd(), loader: "tsx",
    contents: `
      import React, { useEffect, useState } from "react";
      import { createRoot } from "react-dom/client";
      import i18n from "i18next";
      import { initReactI18next } from "react-i18next";
      import { useChatSessions } from "./src/hooks/use-chat-sessions";
      import { readChatDialogueForCopy, useChatHistoryTimeline } from "./src/hooks/use-chat-history-timeline";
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
        const handle = timelinePageFor(item);
        useEffect(() => {
          window.copyTimeline = async () => (await readChatDialogueForCopy(window.location.origin, item, new AbortController().signal))
            .timeline.filter(event => event.kind === "assistant").map(event => event.id);
          window.readProjectedEventIds = () => {
            const visible = handle.project(item);
            return (visible.timeline ?? visible.response.timeline)
              .filter(event => event.id !== "public-saved-reply").map(event => event.id);
          };
          window.watchBackfill = id => {
            const event = handle.project(item).timeline.find(entry => entry.id === id);
            window.backfilledEvent = new WeakRef(event);
          };
          return () => { delete window.copyTimeline; delete window.readProjectedEventIds; delete window.watchBackfill; };
        }, [item, handle]);
        return <ConversationCard item={item} historyTimelinePage={handle} runtimeActive={false} />;
      }
      const liveEvents = Array.from({length:1276}, (_,i)=>({id:"speech-"+i, sequence:i, timestamp:new Date(1000*i).toISOString(),
        kind:"assistant", payload:{phase:"commentary",authorRole:"model",summary:"Live commentary "+i}}));
      const liveItem = {id:"live",type:"streaming",clientTurnId:"local-work",text:"",timeline:liveEvents};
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
        const [live, setLive] = useState(false);
        const sessions=useChatSessions({activeView:"chat",endpoint:"",runtimeConnected:false,projectPrefsReady:true,
          projectPaths:[],customProjectPaths:[],activeProjectPath:"",activeProjectType:"general",
          setActiveProjectPath:noop,setActiveProjectType:noop,setActiveView:noop,setError:noop,
          expandProjectGroup:noop,initialChatState:{chats,activeChatId:chats[0].id}});
        return <><output data-testid="active">{sessions.activeChatId}</output>
          <button onClick={()=>sessions.openChat(chats[1])}>open target</button>
          <button onClick={()=>setShowArchive(true)}>open archive</button>
          <button onClick={()=>setLive(true)}>open live</button>
          {live ? <ConversationCard item={liveItem} runtimeActive /> : showArchive && <ArchivedActivity/>}</>;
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
  const processHeader = page.locator("button[data-activity-toggle]:has([data-chat-turn-elapsed])");
  const reply = page.getByText(originalTimeline.terminal.plan.reply, { exact: true }).first();
  await reply.waitFor();
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  assert.deepEqual(timelineCursors, [], "an unopened timeline requests no ledger pages");
  const previewIds = await page.evaluate(() => window.readProjectedEventIds());

  const loadMore = page.getByRole("button", { name: "Load more activity" });
  await processHeader.click();
  await page.locator("[data-chat-show-earlier-activity]").click();
  await loadMore.waitFor();
  assert.deepEqual(timelineCursors, [0], "expansion requests only the first page");
  const watchedId = (await page.evaluate(() => window.readProjectedEventIds())).find(id => !previewIds.includes(id));
  if (watchedId) await page.evaluate(id => window.watchBackfill(id), watchedId);
  await processHeader.click();
  await page.waitForFunction(ids => JSON.stringify(ids) === JSON.stringify(window.readProjectedEventIds()), previewIds);
  if (watchedId) {
    const cdp = await page.context().newCDPSession(page);
    await cdp.send("HeapProfiler.collectGarbage");
    assert.equal(await page.evaluate(() => Boolean(window.backfilledEvent.deref())), false,
      "a closed card releases its backfilled event, including its former React props");
    await cdp.detach();
  }
  await processHeader.click();
  await loadMore.waitFor();
  assert.deepEqual(timelineCursors, [0, 0], "reopening rereads the released page");

  const beforeMismatch = await page.evaluate(() => window.readProjectedEventIds());
  wrongTurn = true;
  await loadMore.click();
  const retry = page.getByRole("button", { name: "Retry loading activity" });
  await retry.waitFor();
  assert.deepEqual(await page.evaluate(() => window.readProjectedEventIds()), beforeMismatch, "another invocation cannot modify the receipt");
  wrongTurn = false;
  const seen = new Set(beforeMismatch);
  const expectedCursors = [0, 0, 200];
  await retry.click();
  for (let cursor = 200; cursor < originalTimeline.events.length; cursor += 200) {
    if (cursor > 200) await loadMore.click();
    await page.waitForFunction(id => window.readProjectedEventIds().includes(id), originalTimeline.events[cursor].id);
    const ids = await page.evaluate(() => window.readProjectedEventIds());
    assert.ok(ids.length <= 201, "only this page and the persistent final reply are projected");
    for (const id of ids) seen.add(id);
    expectedCursors.push(cursor);
  }
  assert.deepEqual(seen, new Set(originalTimeline.events.map(event => event.id)));
  assert.deepEqual(timelineCursors, expectedCursors);
  assert.equal(await reply.isVisible(), true);
  assert.equal(await loadMore.count(), 0, "the final page removes the pagination control");
  const previous = page.getByRole("button", { name: "Previous activity page" });
  await previous.click();
  await loadMore.waitFor();
  await processHeader.click();
  await page.waitForFunction(ids => JSON.stringify(ids) === JSON.stringify(window.readProjectedEventIds()), previewIds);
  await processHeader.click();
  await loadMore.waitFor();
  assert.equal(timelineCursors.at(-1), 0);
  const copied = await page.evaluate(() => window.copyTimeline());
  assert.ok(originalTimeline.events.filter(event => event.kind === "assistant").every(event => copied.includes(event.id)),
    "explicit copy includes dialogue outside the displayed page");
  await page.getByRole("button", {name:"open live"}).click();
  await page.getByText("Live commentary 1275", {exact:true}).waitFor();
  assert.equal(await page.getByText("Live commentary 3", {exact:true}).count(), 0);
  await page.getByRole("button", {name:"Previous activity page"}).click();
  await page.getByText("Live commentary 876", {exact:true}).waitFor();
  assert.equal(await page.getByText("Live commentary 1275", {exact:true}).count(), 0);
  assert.deepEqual(errors, []);
  console.log(`PASS: ${chatCount} synthetic histories × ${itemCount} entries; switching read ${reads} history entries.`);
  console.log(`PASS: ${originalTimeline.events.length} ${process.env.VRCFORGE_BATCH2_CHAT_REPLAY ? "original replay" : "fixture"} events accessible, at most 201 visible, ${previewIds.length} after collapse; previous/next/reopen verified.`);
} finally {
  await browser?.close();
  await new Promise((resolve) => server.close(resolve));
}
