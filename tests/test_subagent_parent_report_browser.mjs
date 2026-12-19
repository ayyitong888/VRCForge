import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { build } from "esbuild";
import { chromium } from "playwright";

const parent = { sessionId: "parent", clientTurnId: "request", turnId: "origin" };
const task = { id: "child", role: "llm_worker", status: "waiting_for_approval", resultAvailable: false,
  parentChatId: "chat", parentSessionId: parent.sessionId, parentClientTurnId: parent.clientTurnId,
  parentTurnId: parent.turnId, childSessionId: "worker", task: "Inspect the result", displayName: "Worker", revision: 2 };
const events = ["**Partial result**", "The second action remains unverified."].map((summary, i) => ({
  kind: "assistant", id: "part-" + i, sequence: i + 1, timestamp: "2026-01-01T00:00:00Z",
  payload: { phase: "final_answer", authorRole: "model", summary, messageId: "part-" + i },
}));
const replay = process.env.VRCFORGE_CHILD_REPORT_REPLAY;
const { chat, tasks, pages } = replay ? JSON.parse(await readFile(replay, "utf8")) : {
  chat: { id: task.parentChatId, sessionId: parent.sessionId, items: [
    { type: "agent", id: "owner", response: { ...parent, plan: { nextStep: "waiting_for_tool" } } },
  ] },
  tasks: [task],
  pages: { child: { run: { sessionId: task.childSessionId, clientTurnId: task.id, turnId: "report", status: "blocked" }, events } },
};
const waiting = tasks.find(t => t.status === "waiting_for_approval" || t.reason === "recovered_blocked_worker");
const actualWait = { ...task, parentChatId: chat.id, parentSessionId: chat.sessionId, parentClientTurnId: waiting.parentClientTurnId,
  id: "still-waiting", childSessionId: "approval", startedAt: new Date(Date.now() - 5000).toISOString() };
const recovered = waiting.reason === "recovered_blocked_worker" ? waiting : {
  ...waiting, status: "failed", reason: "recovered_blocked_worker", errorCode: "tool_not_visible", resultAvailable: true,
  revision: waiting.revision + 1, startedAt: waiting.startedAt || "2025-12-31T23:59:32Z",
  stoppedAt: pages[waiting.id].run.updatedAt || events[0].timestamp,
};
pages[actualWait.id] = { run: { sessionId: actualWait.childSessionId, clientTurnId: actualWait.id,
  turnId: "approval-request", status: "blocked" }, events: [{ ...events[0], payload: { phase: "commentary", summary: "Checking" } }] };
const bundle = await build({ stdin: { loader: "tsx", resolveDir: process.cwd(), contents: `
import React, { useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { initializeI18n } from "./src/i18n";
import { ChatPresentation } from "./src/components/chat/chat-presentation";
import { ChatHistory } from "./src/components/chat/chat-history";
import { ChatMarkdown } from "./src/components/chat/chat-markdown";
import { SubAgentConversation } from "./src/components/subagents/sub-agent-conversation";
import { SubAgentSidebar } from "./src/components/subagents/sub-agent-sidebar";
const { chat, tasks, pages, actualWait, recovered } = window.fixture;
const noop = () => {};
function App() {
  const ref = useRef(null);
  const [revision, update] = useState(0);
  window.refreshList = () => update(r => r + 1);
  const list = [...tasks, ...(revision === 1 ? [] : [actualWait])].map(t => revision >= 2 && t.id === recovered.id ? recovered : { ...t });
  return <>
    <main data-revision={revision}><ChatPresentation conversation={chat.items} runtimeSessionId={chat.sessionId}
      resourceChatId={chat.id} resourceImageEndpoint={location.origin} subAgentTasks={list} runtimeRuns={[]}
      agentQuestions={[]} sessionHandoffSourceChatId={chat.id} editingItemId="" onAnswerQuestion={noop}>
      {({history}) => <ChatHistory view={history} conversationEndRef={ref} onConversationScroll={noop}
          backgroundGoalDeliveries={[]} backgroundGoalProviderWarnings={[]} onBackgroundGoalCatchUpRendered={noop}
          onBackgroundGoalProviderWarningsRendered={noop} onBeginReading={noop} onOpenSubAgent={id => window.selectedTask = id} pendingApprovalForResponse={() => null}
          approvalActions={{}} onCopyItem={noop} />}
    </ChatPresentation></main>
    <SubAgentSidebar tasks={list} busyTaskIds={new Set()} openThread={false} onSelect={noop} onCancel={noop} />
    {[...new Set(tasks.map(t => t.childSessionId))].map(session =>
      <SubAgentConversation key={session} endpoint={location.origin} turns={tasks.filter(t => t.childSessionId === session)} onCopyItem={noop} />)}
    {tasks.map(t => <div hidden key={t.id} data-reference={t.id}>{pages[t.id].events.filter(e => e.payload.phase === "final_answer").map(e =>
      <div key={e.id}><ChatMarkdown text={e.payload.summary} /></div>)}</div>)}
  </>;
}
initializeI18n().then(() => createRoot(document.getElementById("root")).render(<App />));
` }, write: false, bundle: true, format: "iife", platform: "browser", jsx: "automatic" });
const browser = await chromium.launch({ channel: "msedge", headless: true });
try {
  const page = await browser.newPage();
  const reads = [], errors = [];
  page.on("pageerror", error => errors.push(error.stack));
  await page.route("**/*", route => {
    const url = new URL(route.request().url());
    assert.equal(route.request().method(), "GET");
    if (url.pathname === "/") return route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' });
    if (url.pathname === "/api/app/agent/runs/timeline") {
      const id = url.searchParams.get("clientTurnId");
      const { run, events } = pages[id];
      assert.equal(url.searchParams.get("sessionId"), run.sessionId);
      const after = Number(url.searchParams.get("afterSequence"));
      reads.push([id, after]);
      const slice = after || events.length === 1 ? events.slice(-1) : events.slice(0, -1);
      return route.fulfill({ json: { ok: true, run, events: slice, hasMore: events.length > 1 && !after,
        nextSequence: after ? events.length : events.length - 1 } });
    }
    if (url.pathname.startsWith("/api/app/sub-agents/")) {
      return route.fulfill({ json: { ok: true, task: tasks.find(t => t.id === url.pathname.split("/").pop()) } });
    }
    return route.fulfill({ json: { ok: true, questions: [] } });
  });
  await page.goto("http://fixture.test/");
  await page.evaluate(data => { window.fixture = data; }, { chat, tasks, pages, actualWait, recovered });
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  await page.waitForFunction(() => document.querySelector("main [data-subagent-report]") && window.fixture.tasks.every(t =>
    document.querySelector('[data-subagent-conversation-turn="' + t.id + '"] [data-vrcforge-final-reply]')),
  undefined, { timeout: 5000 });
  const report = page.locator("main [data-subagent-report]");
  const toggle = report.locator("button[aria-expanded]");
  assert.equal(await report.locator("[data-chat-quote-content]").count(), 0, "a long child report starts as a summary");
  await report.locator("button:not([aria-expanded])").click({ timeout: 3000 });
  assert.equal(await page.evaluate(() => window.selectedTask), waiting.id);
  await toggle.click({ timeout: 3000 });
  await report.locator("[data-chat-quote-content]").first().waitFor();
  const snapshot = () => page.evaluate(() => {
    const texts = selector => [...document.querySelectorAll(selector)].map(node => node.textContent.trim());
    return {
      parent: texts("main [data-subagent-report] [data-chat-quote-content]"),
      turns: window.fixture.tasks.map(t => ({
        expected: texts('[data-reference="' + t.id + '"] > div'),
        actual: texts('[data-subagent-conversation-turn="' + t.id + '"] [data-vrcforge-final-reply]'),
      })),
    };
  });
  await page.evaluate(() => window.refreshList());
  await page.waitForSelector('main[data-revision="1"]', { state: "attached" });
  const { parent, turns } = await snapshot();
  console.log({ parentParts: parent.length, childParts: turns.map(t => t.actual.length), reads: reads.length });
  assert.deepEqual(errors, []);
  assert.deepEqual(parent, turns[tasks.indexOf(waiting)].expected, "show only the blocked report with every part in order");
  for (const turn of turns) assert.deepEqual(turn.actual, turn.expected, "each child keeps its own full report outside the process fold");
  assert.equal(reads.filter(([id, after]) => id === actualWait.id && !after).length, 1, "refreshing the same task must not restart the read");
  await page.evaluate(() => window.refreshList());
  const elapsed = (section, session) => page.locator('[data-vrcforge-subagent-section="' + section + '"] '
    + '[data-vrcforge-subagent-thread-row="' + session + '"] .tabular-nums');
  const stopped = elapsed("done", recovered.childSessionId);
  const active = elapsed("active", actualWait.childSessionId);
  const atStop = await stopped.innerText({ timeout: 4000 });
  const live = await active.innerText({ timeout: 4000 });
  await page.waitForFunction(value => document.querySelector('[data-vrcforge-subagent-section="active"] .tabular-nums')?.innerText !== value,
    live, { timeout: 4000 });
  assert.equal(await stopped.innerText(), atStop, "a historical failure uses its recorded end time");
  assert.deepEqual((await snapshot()).parent, parent, "recovering a blocked worker retains the full parent report once");
  assert.equal(reads.filter(([id, after]) => id === waiting.id && !after).length, 2,
    "the child panel and parent read once each, unrelated task changes never reload the report");
  await toggle.click();
  assert.equal(await report.locator("[data-chat-quote-content]").count(), 0);
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
