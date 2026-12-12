import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { build } from "esbuild";

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const { outputFiles: [bundle] } = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import React from 'react';
    import {createRoot} from 'react-dom/client';
    import {useChatSessions} from './src/hooks/use-chat-sessions';
    import {ConversationCard} from './src/components/chat/conversation-card';
    import {initializeI18n} from './src/i18n';
    const noop=()=>{};
    const paths=[];
    const initial={chats:[],activeChatId:''};
    function Fixture(){
      const sessions=useChatSessions({endpoint:location.origin,activeView:'chat',runtimeConnected:true,
        projectPrefsReady:true,projectPaths:paths,customProjectPaths:paths,activeProjectPath:'',
        setActiveProjectPath:noop,setActiveView:noop,setError:noop,expandProjectGroup:noop,initialChatState:initial});
      window.sessions=sessions;
      const [diagnostics, setDiagnostics] = React.useState(false);
      window.setDiagnostics = setDiagnostics;
      return <>{sessions.sidebarChats.map(chat=><button key={chat.id} onClick={()=>sessions.openChat(chat)}>{chat.title}</button>)}
        <main data-loaded-item-count={sessions.displayChat?.items.length}>
          {sessions.displayChat?.items.map(item=><ConversationCard key={item.id} item={item} developerOptionsEnabled={diagnostics}/>)}
        </main></>;
    }
    void initializeI18n().then(()=>createRoot(document.getElementById('root')).render(<Fixture/>));
  ` }, bundle: true, write: false, format: "esm", jsx: "automatic",
});

const pauseStatus = { reason: "model_turn_budget_exhausted", limit: 3, canResume: true };
const original = "The sampled wardrobe was restored and saved.";
const now = "2026-11-29T06:00:00Z";
function storedChat(id, title, items) {
  return { id, title, items, sessionId: id, createdAt: now, updatedAt: now, projectPath: "", projectType: "general" };
}
const currentGoal = { id: "goal-user-current", type: "system_trigger", source: "goal", goalDeliveryId: "current",
  clientTurnId: "goal-turn-current", text: "Resume goal: Current\nContext: scheduling context" };
const paused = storedChat("paused", "Pause chat", [
  { id: "goal-user-goal_delivery_archived", type: "user", text: "Resume goal: Archived\nContext: old scheduling context" },
  { id: "empty-pause", type: "agent", response: { plan: {
    planner: "llm", shellNeeded: false, nextStep: "paused", reply: "", summary: "", pauseStatus,
  } } },
  { id: "retained-model-statuses", type: "agent", response: { clientTurnId: "retained-model-statuses", plan: {
    planner: "llm", shellNeeded: false, nextStep: "blocked", reply: original, summary: "",
    publicMessages: [{ id: "reloaded-model-reply", text: original, phase: "final_answer" }],
    hardError: { code: "provider_not_found", message: "Provider returned 404." },
    businessStatus: { code: "tool_observation_unavailable", message: "Verify the remaining operation.",
      pollTarget: { tool: "read_status", arguments: { jobId: "retained-job" } } },
  } } },
]);
const other = storedChat("other", "Other chat", [{ id: "ordinary", type: "user", text: "Resume goal: typed by a human" }]);
const chats = [paused, other];
const source = { storeId: "chat.app", scope: "app", exists: true, digest: "a".repeat(64), status: "ok" };
const reads = [];
let includeCurrentGoal = false;
const server = createServer((request, response) => {
  const url = new URL(request.url, "http://127.0.0.1");
  if (url.pathname === "/fixture.js") {
    response.setHeader("Content-Type", "text/javascript");
    response.end(bundle.text);
  } else if (url.pathname === "/api/app/chats") {
    response.setHeader("Content-Type", "application/json");
    if (url.searchParams.get("catalog") === "1") {
      response.end(JSON.stringify({ ok: true, sources: [source], recoveries: [], writeBlocked: false, pendingChatIds: [],
        entries: chats.map(({ items, ...metadata }) => ({ ...metadata, sourceProjectPath: "", sourceStoreId: source.storeId })) }));
    } else {
      const stored = chats.find(item => item.id === url.searchParams.get("chatId"));
      if (!stored) { response.writeHead(404).end(); return; }
      const chat = stored === paused && includeCurrentGoal ? { ...stored, items: [currentGoal, ...stored.items] } : stored;
      reads.push(chat.id);
      response.end(JSON.stringify({ ok: true, chats: [chat], hasOlder: false, nextBefore: null, sourceRevision: source,
        chatDigests: { [chat.id]: createHash("sha256").update(JSON.stringify(chat)).digest("hex") },
        chatMetadataShapes: { [chat.id]: {} } }));
    }
  } else if (url.pathname === "/") {
    response.end('<div id="root"></div><script type="module" src="/fixture.js"></script>');
  } else {
    response.writeHead(404).end();
  }
});
await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
const origin = `http://127.0.0.1:${server.address().port}`;
let browser;
async function openPaused(page) {
  await page.getByRole("button", { name: "Pause chat" }).click();
  const expectedItemCount = paused.items.length + Number(includeCurrentGoal);
  await page.locator(`main[data-loaded-item-count="${expectedItemCount}"]`).waitFor();
  assert.equal(await page.locator("main [data-user-message-bubble]").count(), 0, "background Goal is not authored by a human");
  if (includeCurrentGoal) {
    await page.locator('main [data-chat-system-trigger="goal"][data-goal-delivery-id="current"][role="status"]').waitFor();
  }
  await page.locator('main [data-chat-system-trigger="goal"][data-goal-delivery-id="goal_delivery_archived"][role="status"]').waitFor();
  assert.doesNotMatch(await page.locator("main").textContent(), /scheduling context/);
  const pause = page.locator("main [data-agent-model-turn-budget-paused][role=status]");
  await pause.waitFor();
  assert.match(await pause.innerText(), /limit \(3\).*continue/i);
  const reloaded = page.locator("main [data-vrcforge-agent-client-turn=retained-model-statuses]");
  await reloaded.locator("[data-chat-quote-content]").getByText(original).waitFor();
  assert.equal(await page.locator("main [data-chat-quote-content]").count(), 1);
  const alert = reloaded.getByRole("alert");
  const status = reloaded.getByRole("status");
  assert.match(await alert.innerText(), /interrupted this message/);
  assert.equal(await reloaded.locator("[data-chat-tool-diagnostics]").count(), 0);
  await page.evaluate(() => window.setDiagnostics(true));
  for (const channel of [alert, status]) await channel.locator("summary").click();
  assert.equal(JSON.parse(await alert.locator("pre").innerText()).message, "Provider returned 404.");
  assert.equal(JSON.parse(await status.locator("pre").innerText()).pollTarget.arguments.jobId, "retained-job");
  await page.evaluate(() => window.setDiagnostics(false));
}
try {
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage({ locale: "en-US" });
  await page.route("**/*", route => route.request().url().startsWith(origin) ? route.continue() : route.abort());
  await page.goto(origin);
  await openPaused(page);
  await page.getByRole("button", { name: "Other chat" }).click();
  await page.locator("main [data-user-message-bubble]").getByText("Resume goal: typed by a human").waitFor();
  assert.equal(await page.locator("[data-agent-model-turn-budget-paused]").count(), 0);
  await openPaused(page);
  includeCurrentGoal = true;
  await page.reload();
  await openPaused(page);
  assert.ok(reads.filter(id => id === paused.id).length >= 2, "reload fetched a new chat snapshot");
  console.log("Goal authorship and terminal channels survive switching and cold reload");
} finally {
  await browser?.close();
  server.closeAllConnections();
  await new Promise(resolve => server.close(resolve));
}
