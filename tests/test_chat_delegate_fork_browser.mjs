import assert from "node:assert/strict";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { build } from "esbuild";

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const sessionId = "delegated-session";
const schema = "vrcforge.runtime_turn_event.v1";
const timestamp = "2026-01-02T03:04:05Z";
const nextTimestamp = "2026-01-02T03:05:00Z";
const waitMessage = "Waiting for the delegated task to finish.";
const commentary = "I will inspect both assets.";
const parent = { sessionId, turnId: "parent-run", clientTurnId: "parent-input" };
const resumed = { sessionId, turnId: "resumed-run", clientTurnId: "resumed-input",
  parentTurnId: parent.turnId, parentClientTurnId: parent.clientTurnId, continuationSource: "sub_agent_finished" };
const parkedPlan = {
  nextStep: "waiting_for_tool", reason: "sub_agent_pending",
  businessStatus: { code: "sub_agent_pending", message: waitMessage },
  publicMessages: [{ id: "parent-commentary", phase: "commentary", text: commentary }],
};
const legacyPark = { ...parent, schema, status: "parked", completedAt: timestamp,
  continuationSource: "foreground_completed", plan: parkedPlan };
const currentPark = { ...parent, schema, status: "parked", continuationSource: "sub_agent_waiting",
  plan: { ...parkedPlan, businessStatus: { code: "sub_agent_pending" } } };
const finalText = "I checked both assets and finished the inspection.";
const final = { ...resumed, schema, status: "completed", startedAt: nextTimestamp, completedAt: nextTimestamp,
  plan: { nextStep: "done", publicMessages: [{ id: "final", phase: "final_answer", text: finalText }] } };

const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import React, { useRef, useState } from "react";
    import { createRoot } from "react-dom/client";
    import { ChatWorkspace } from "./src/components/chat/chat-workspace";
    import { ChatPresentation } from "./src/components/chat/chat-presentation";
    import { ChatHistory } from "./src/components/chat/chat-history";
    import { initializeI18n } from "./src/i18n";
    import { applyRuntimeActivityDelta, projectRuntimeTurnActivity } from "./src/hooks/use-runtime-turn-activity";
    import { useRuntimeTurnContinuationDelivery } from "./src/hooks/use-runtime-turn-continuation";
    const sessionId = ${JSON.stringify(sessionId)};
    const noop = () => {};
    function Harness() {
      const [chat, setChat] = useState(() => ({ id: "fixture-chat", sessionId,
        items: JSON.parse(sessionStorage.getItem("chat-items") || "[]") }));
      const [forkPoint, setForkPoint] = useState("");
      const endRef = useRef(null);
      const updateChat = (_id, update) => { setChat(update); return true; };
      const deliver = useRuntimeTurnContinuationDelivery({ chats: [chat], updateChat,
        appendToChat: (_id, item) => setChat(current => ({ ...current, items: [...current.items, item] })) });
      window.fixture = {
        start: (run) => setChat(current => applyRuntimeActivityDelta(
          projectRuntimeTurnActivity(current, { ...run, status: "running" }),
          { ...run, type: "agentRuntimeDelta", phase: "preparing" },
        )),
        deliver,
        completeChild: (item) => setChat(current => ({ ...current, items: [...current.items, item] })),
        save: () => sessionStorage.setItem("chat-items", JSON.stringify(chat.items.filter(item => item.type !== "streaming"))),
        reset: () => { sessionStorage.removeItem("chat-items"); setChat(current => ({ ...current, items: [] })); },
      };
      return <>
        <output id="fork-point">{forkPoint}</output>
        <ChatPresentation conversation={chat.items} sessionHandoffSourceChatId={chat.id} runtimeRuns={[]} agentQuestions={[]}
          runtimeSessionId={sessionId} editingItemId="" onAnswerQuestion={noop} onDismissQuestion={noop}>
          {({history})=><ChatWorkspace history={<ChatHistory view={history} projectPromptTitle="Fixture" hasQueue={false} sending={false}
            onForkItem={setForkPoint} backgroundGoalDeliveries={[]} backgroundGoalProviderWarnings={[]}
            onBackgroundGoalCatchUpRendered={noop} onBackgroundGoalProviderWarningsRendered={noop}
            onBackgroundGoalCatchUpDismiss={noop} onBeginReading={noop} onRevealConversationItem={noop}
            conversationEndRef={endRef} onConversationMouseUp={noop} onConversationScroll={noop}
            showScrollToBottom={false} onScrollToBottom={noop} pendingApprovalForResponse={() => null} approvalActions={{}}
            latestRetryableItemId="" latestEditableUserItemId="" editingText="" editingAttachments={[]}
            onEditItemChangeText={noop} onEditItemRemoveAttachment={noop} onCopyItem={async()=>false} onRetryItem={noop}
            onEditItem={noop} onEditItemSave={noop} onEditItemCancel={noop} onApprove={noop} onReject={noop}
            onModifyApproval={noop} onOpenDoctor={noop} onSaveOperationAsSkill={noop}/>} dock={null}/>}
        </ChatPresentation>
      </>;
    }
    void initializeI18n().then(async (i18n) => {
      await i18n.changeLanguage("zh-CN");
      createRoot(document.getElementById("root")).render(<Harness />);
    });
  ` },
  bundle: true, jsx: "automatic", platform: "browser", write: false,
});

const server = createServer((request, response) => {
  if (request.url === "/fixture.js") {
    response.setHeader("Content-Type", "text/javascript");
    response.end(bundle.outputFiles[0].text);
  } else {
    response.setHeader("Content-Type", "text/html; charset=utf-8");
    response.end("<style>svg{width:16px;height:16px}</style><main id=root></main><script src=/fixture.js></script>");
  }
});
await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
let browser;
try {
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage({ locale: "zh-CN" });
  page.setDefaultTimeout(5000);
  const origin = `http://127.0.0.1:${server.address().port}`;
  await page.route("**/*", (route) => route.request().url().startsWith(`${origin}/`) ? route.continue() : route.abort());
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.goto(origin);
  await page.waitForFunction(() => window.fixture);
  const fork = page.getByRole("button", { name: "从此消息分支" });
  const waiting = page.getByRole("status").filter({ hasText: "等待子 Agent" });
  const awaitingParent = page.getByRole("status").filter({ hasText: "等待主助手接手" });
  const hasNoFork = async () => assert.equal(await fork.count(), 0);

  // Reproduce the stored legacy wait receipt (including its stale completedAt).
  assert.equal(await page.evaluate(event => window.fixture.deliver(event), legacyPark), true);
  await page.locator(`[data-vrcforge-agent-client-turn="${parent.clientTurnId}"]`).waitFor({ state: "attached" })
    .catch((cause) => { throw new Error(errors.join("\n"), { cause }); });
  assert.equal(await page.getByText(waitMessage).count(), 0, "the legacy English status is not part of the transcript");
  await hasNoFork();
  await waiting.waitFor();
  await page.evaluate(() => window.fixture.save());
  await page.reload();
  await waiting.waitFor();
  await hasNoFork();
  await page.evaluate(() => window.fixture.reset());
  await waiting.waitFor({ state: "detached" });

  // Replay a live parent, durable park, child completion, callback, and final reply.
  await page.evaluate(run => window.fixture.start(run), { ...parent, startedAt: timestamp });
  await page.locator(`[data-conversation-streaming-turn="${parent.clientTurnId}"]`).waitFor({ state: "attached" });
  await hasNoFork();
  assert.equal(await page.evaluate(event => window.fixture.deliver(event), currentPark), true);
  await waiting.waitFor();
  await hasNoFork();
  const childEvent = (revision, status) => {
    const id = `subagent-event-fixture-worker-${revision}`;
    return { id, type: "timeline_event", createdAt: nextTimestamp,
      event: { ...parent, id, kind: "subagent", timestamp: nextTimestamp, sequence: revision,
        payload: { status, label: "Worker" } } };
  };
  await page.evaluate(item => window.fixture.completeChild(item), childEvent(2, "completed"));
  await awaitingParent.waitFor();
  await hasNoFork();
  await page.evaluate(item => window.fixture.completeChild(item), childEvent(1, "started"));
  await page.evaluate(() => window.fixture.save());
  await page.reload();
  await awaitingParent.waitFor();
  assert.equal(await waiting.count(), 0, "archived child completion keeps the older wait retired");
  await page.evaluate(run => window.fixture.start(run), { ...resumed, startedAt: nextTimestamp });
  await page.locator(`[data-conversation-streaming-turn="${resumed.clientTurnId}"]`).waitFor({ state: "attached" });
  assert.equal(await awaitingParent.count(), 0, "the child callback retires the parked status");
  await hasNoFork();
  assert.equal(await page.evaluate(event => window.fixture.deliver(event), final), true);
  await page.getByText(finalText).waitFor();
  assert.equal(await fork.count(), 1);
  assert.equal(await waiting.count(), 0);
  await fork.click();
  assert.equal(await page.locator("#fork-point").textContent(), `runtime-reply-${resumed.clientTurnId}`);
  await page.evaluate(() => window.fixture.save());
  await page.reload();
  await page.getByText(finalText).waitFor();
  assert.equal(await page.evaluate(event => window.fixture.deliver(event), currentPark), true);
  assert.equal(await fork.count(), 1);
  assert.equal(await waiting.count(), 0);
  assert.equal(await awaitingParent.count(), 0);
  assert.equal(await page.getByText(waitMessage).count(), 0);
  assert.deepEqual(errors, []);
  console.log("PASS delegated turn waiting, callback, final-only fork, and cold history reload");
} finally {
  await browser?.close();
  server.closeAllConnections();
  await new Promise((resolve) => server.close(resolve));
}
