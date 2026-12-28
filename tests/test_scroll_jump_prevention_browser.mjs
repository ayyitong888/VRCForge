import assert from "node:assert/strict";
import { createServer } from "node:http";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { build } from "esbuild";
import postcss from "postcss";
import tailwindcss from "tailwindcss";

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");

const bundle = await build({
  stdin: {
    resolveDir: process.cwd(),
    loader: "tsx",
    contents: `
import React, { useMemo, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { initializeI18n } from "./src/i18n";
import { useChatHistoryPages } from "./src/hooks/use-chat-history-pages";
import { useConversationScroll } from "./src/hooks/use-conversation-scroll";
import { ChatPresentation } from "./src/components/chat/chat-presentation";
import { ChatHistory } from "./src/components/chat/chat-history";
import { ChatHistoryViewport } from "./src/components/chat/chat-history-viewport";
import { historyNavigation } from "./src/components/chat/history-navigation";
import { materializeLiveTurns, publishRuntimeTurnDelta } from "./src/lib/live-chat-turn";
import { SubAgentWorkspaceSurface } from "./src/components/subagents/sub-agent-workspace-surface";

const noop = () => {};
const asyncNoop = async () => false;
const captureUri = (i) =>
  "vrcforge://scene-capture-preview/8d886299-9be1-4baf-8e1f-e205f3a8" + String(i).padStart(4, "0") + "?context=runtime%3As1&revision=1&store=" + "1".repeat(32);

function VirtuosoTallJumpFixture() {
  const endRef = useRef(null);
  const viewportRef = useRef(null);
  const items = useMemo(() => Array.from({ length: 60 }, (_, i) => ({
    id: "msg-" + i,
    text: "Message #" + i + "\\n\\n" + (i % 5 === 0 ? ("Tall block line.\\n\\n").repeat(28) : ("Normal line.\\n\\n").repeat(4)),
  })), []);
  const scroll = useConversationScroll({
    chatKey: "tall-virtuoso",
    endRef,
    scrollToMessage: (...args) => viewportRef.current?.scrollToMessage(...args),
  });
  window.__PINNED__ = () => scroll.pinned;
  const rows = items.map(item => ({
    key: item.id,
    messageIds: [item.id],
    element: (
      <div data-conversation-item-id={item.id} style={{ padding: 12, border: "1px solid #ddd" }}>
        <div className="chat-markdown"><p style={{ whiteSpace: "pre-wrap" }}>{item.text}</p></div>
      </div>
    ),
  }));
  return (
    <div className="flex h-screen flex-col overflow-hidden bg-background text-foreground">
      <ChatHistoryViewport
        scopeKey="tall-virtuoso" markers={[]} header={null} footer={null} rows={rows}
        onBeginReading={scroll.beginReading} onRevealConversationItem={scroll.revealItem}
        conversationEndRef={endRef} conversationViewportRef={viewportRef}
        onConversationScroll={scroll.onScroll} showScrollToBottom={!scroll.pinned}
        onScrollToBottom={scroll.scrollToBottom}
      />
    </div>
  );
}

function CaptureExpandPinnedFixture() {
  const captures = useMemo(() => Array.from({ length: 12 }, (_, i) => ({
    angle: "front",
    preview: { schema: "vrcforge.scene_capture_preview.v1", mimeType: "image/png", captureId: "cap-" + i, resourceUri: captureUri(i) },
  })), []);
  const conversation = useMemo(() => [
    ...Array.from({ length: 8 }, (_, i) => ({
      id: "u-" + i, type: "user", text: ("Filler message " + i + "\\n\\n").repeat(3), createdAt: "2026-12-24T01:00:0" + i + "Z",
    })),
    {
      id: "agent-cap", type: "agent", createdAt: "2026-12-24T01:05:00Z", elapsedSeconds: 30,
      timeline: [
        { id: "c1", kind: "tool_call", sequence: 1, timestamp: "2026-12-24T01:05:01Z", payload: { tool: "unity_capture_screenshot", actionId: "cap", status: "started" } },
        { id: "r1", kind: "tool_result", sequence: 2, timestamp: "2026-12-24T01:05:02Z", payload: { tool: "unity_capture_screenshot", actionId: "cap", status: "ok", captures } },
      ],
      response: {
        sessionId: "s1", clientTurnId: "t-cap", completedAt: "2026-12-24T01:05:10Z",
        plan: { reply: ("Final summary line.\\n\\n").repeat(8) },
      },
    },
  ], [captures]);
  return <HistoryFixture conversation={conversation} />;
}

function LiveActivityFixture({scenario}) {
  const live = useMemo(() => ({
    id: "stream", type: "streaming", clientTurnId: "turn", sessionId: "s1", text: "",
    createdAt: new Date().toISOString(), phase: "waiting_for_model",
    timeline: [{id: "tool", kind: "tool_result", sequence: 0, timestamp: new Date().toISOString(),
      payload: {tool: "vrcforge_core_upgrade_status", status: "ok"}}],
  }), []);
  const [conversation, setConversation] = useState(() => [
    ...Array.from({length: 12}, (_, i) => ({
      id: "prior-" + i, type: "user", text: "第 " + (i + 1) + " 项检查记录\\n\\n请核对项目连接和组件状态。",
    })), live,
    ...(scenario === "above" ? [{id: "registry", type: "timeline_event", event: {
      id: "registry-start", kind: "subagent", clientTurnId: live.clientTurnId, timestamp: live.createdAt,
      sequence: 1, payload: {label: "Review", subagentStatus: "started"},
    }}] : []),
  ]);
  const part = {itemId: "check", regime: "raw"};
  const summary = Array.from({length: 42}, (_, i) => "步骤 " + (i + 1) + "　核对项目中各组件的连接状态。").join("\\n");
  const reply = Array.from({length: 40}, (_, i) => "第 " + (i + 1) + " 段　已核对项目连接，组件状态如下。").join("\\n\\n");
  const publish = delta => publishRuntimeTurnDelta(live, {clientTurnId: live.clientTurnId, ...delta});
  const receipt = {id: "thought", sequence: 1, timestamp: live.createdAt, kind: "reasoning",
    payload: {...part, summary, durationMs: 3200}};
  window.flow = {
    tools: () => {
      for (let i = 1; i <= 14; i++) publish({timelineEvent: {
        id: "read-" + i, sequence: i, timestamp: live.createdAt, kind: "tool_result",
        payload: {tool: "vrcforge_read_text_file", status: "ok", summary: "Output line\\n".repeat(40)},
      }});
    },
    begin: () => publish({reasoningDelta: {...part, delta: summary.slice(0, 320)}}),
    grow: () => publish({reasoningDelta: {...part, delta: summary.slice(320)}}),
    longReply: () => publish({textDelta: reply}),
    answer: () => publish({textDelta: "连接检查已完成。"}),
    record: () => publish({timelineEvent: receipt}),
    settle: () => {
      const snapshot = materializeLiveTurns({items: [live]}).items[0];
      const final = {id: "answer", sequence: 2, timestamp: new Date().toISOString(), kind: "assistant",
        payload: {summary: snapshot.text, phase: "final_answer", authorRole: "model", status: "done"}};
      setConversation(items => items.map(item => item !== live ? item : {
        id: "settled", type: "agent", createdAt: live.createdAt,
        response: {sessionId: "s1", clientTurnId: live.clientTurnId, status: "completed", completedAt: final.timestamp,
          plan: {nextStep: "done", reply: snapshot.text}, timeline: [...snapshot.timeline, final]},
      }));
    },
  };
  return <HistoryFixture conversation={conversation} />;
}

function HistoryFixture({conversation}) {
  const endRef = useRef(null);
  const viewportRef = useRef(null);
  const scroll = useConversationScroll({
    chatKey: "cap-chat", endRef,
    scrollToMessage: (...args) => viewportRef.current?.scrollToMessage(...args),
  });
  window.__PINNED__ = () => scroll.pinned;
  return (
    <div className="flex h-screen flex-col overflow-hidden bg-background text-foreground">
      <ChatPresentation conversation={conversation} sessionHandoffSourceChatId="cap-chat" runtimeRuns={[]} agentQuestions={[]}
        resourceImageEndpoint={location.origin} resourceChatId="cap-chat" resourceProjectPath="E:/p" runtimeSessionId="s1"
        subAgentTasks={[]} editingItemId="" onAnswerQuestion={asyncNoop} onDismissQuestion={noop}>
        {(view) => (
          <ChatHistory view={view.history} hasQueue={false} projectPromptTitle="" sending={false}
            developerOptionsEnabled={false} backgroundGoalDeliveries={[]} backgroundGoalProviderWarnings={[]}
            onBackgroundGoalCatchUpRendered={noop} onBackgroundGoalProviderWarningsRendered={noop} onBackgroundGoalCatchUpDismiss={noop}
            conversationEndRef={endRef} conversationViewportRef={viewportRef} onConversationMouseUp={noop}
            {...historyNavigation({ id: "cap-chat" }, undefined, scroll)}
            pendingApprovalForResponse={() => null} approvalActions={{}} latestRetryableItemId="" latestEditableUserItemId=""
            editingText="" editSaveDisabledReason="" editingAttachments={[]}
            onEditItemChangeText={noop} onEditItemRemoveAttachment={noop} onCopyItem={asyncNoop}
            onRetryItem={noop} onEditItem={noop} onEditItemSave={noop} onEditItemCancel={noop}
            onApprove={noop} onReject={noop} onModifyApproval={noop} onOpenDoctor={noop} onSaveOperationAsSkill={noop} />
        )}
      </ChatPresentation>
    </div>
  );
}

function SubAgentFoldPinnedFixture() {
  const timeline = useMemo(() => Array.from({ length: 16 }, (_, i) => ({
    id: "ev-" + i, kind: "tool_result", sequence: i,
    timestamp: "2026-12-24T01:00:" + String(i).padStart(2, "0") + "Z",
    payload: { tool: "unity_inspect", actionId: "a-" + i, status: "ok", summary: "Inspected item " + i },
  })), []);
  const turn1 = useMemo(() => ({
    id: "sub-1", childSessionId: "sub-sess-1", parentChatId: "c1", projectPath: "E:/p",
    handler: "llm_worker", role: "llm_worker", displayName: "Execution worker",
    task: ("First task paragraph.\\n\\n").repeat(10), status: "completed", canResume: true,
    startedAt: "2026-12-24T01:00:00Z", stoppedAt: "2026-12-24T01:02:00Z", updatedAt: "2026-12-24T01:02:00Z",
    result: {
      rawResult: {
        sessionId: "sub-sess-1", clientTurnId: "sub-1", turnId: "sub-t1",
        completedAt: "2026-12-24T01:02:00Z",
        plan: { reply: "First turn done." },
        timeline,
      },
    },
  }), [timeline]);
  const turn2 = useMemo(() => ({
    ...turn1, id: "sub-2", task: "Second task",
    startedAt: "2026-12-24T01:03:00Z", stoppedAt: "2026-12-24T01:05:00Z", updatedAt: "2026-12-24T01:05:00Z",
    result: {
      rawResult: {
        sessionId: "sub-sess-1", clientTurnId: "sub-2", turnId: "sub-t2",
        completedAt: "2026-12-24T01:05:00Z",
        plan: { reply: "Short final reply." },
        timeline,
      },
    },
  }), [turn1, timeline]);
  return (
    <div className="flex h-screen w-[520px] flex-col overflow-hidden bg-background text-foreground">
      <SubAgentWorkspaceSurface
        tasks={[turn1, turn2]} selected={turn2} roles={[]} endpoint=""
        busyTaskIds={new Set()} onClose={noop} onRetry={noop} onCancel={noop}
        onResume={asyncNoop} onMerge={noop}
      />
    </div>
  );
}

function RoundMergePrependFixture() {
  const endRef = useRef(null);
  const viewportRef = useRef(null);
  const history = useChatHistoryPages(location.origin, "merge-chat", "", null, "1", true, true, console.error);
  const scroll = useConversationScroll({
    chatKey: "merge-chat", endRef, pageCommit: history.pageCommit,
    loadOlder: history.hasOlder ? history.loadOlder : undefined,
    loadNewer: history.hasNewer ? history.loadNewer : undefined,
    loadLatest: history.loadLatest, rememberAnchor: history.rememberAnchor,
    scrollToMessage: (...args) => viewportRef.current?.scrollToMessage(...args),
  });
  const conversation = history.chat?.items ?? [];
  window.__STATE__ = () => ({ pinned: scroll.pinned, count: conversation.length, hasOlder: history.hasOlder });
  return (
    <div className="flex h-screen flex-col overflow-hidden bg-background text-foreground">
      <ChatPresentation conversation={conversation} sessionHandoffSourceChatId="merge-chat" runtimeRuns={[]} agentQuestions={[]}
        resourceImageEndpoint={location.origin} resourceChatId="merge-chat" resourceProjectPath="" runtimeSessionId="s-merge"
        subAgentTasks={[]} editingItemId="" onAnswerQuestion={asyncNoop} onDismissQuestion={noop}>
        {(view) => (
          <ChatHistory view={view.history} hasQueue={false} projectPromptTitle="" sending={false}
            developerOptionsEnabled={false} backgroundGoalDeliveries={[]} backgroundGoalProviderWarnings={[]}
            onBackgroundGoalCatchUpRendered={noop} onBackgroundGoalProviderWarningsRendered={noop} onBackgroundGoalCatchUpDismiss={noop}
            conversationEndRef={endRef} conversationViewportRef={viewportRef} onConversationMouseUp={noop}
            {...historyNavigation(history.chat, undefined, scroll)}
            pendingApprovalForResponse={() => null} approvalActions={{}} latestRetryableItemId="" latestEditableUserItemId=""
            editingText="" editSaveDisabledReason="" editingAttachments={[]}
            onEditItemChangeText={noop} onEditItemRemoveAttachment={noop} onCopyItem={asyncNoop}
            onRetryItem={noop} onEditItem={noop} onEditItemSave={noop} onEditItemCancel={noop}
            onApprove={noop} onReject={noop} onModifyApproval={noop} onOpenDoctor={noop} onSaveOperationAsSkill={noop} />
        )}
      </ChatPresentation>
    </div>
  );
}

void initializeI18n("zh-CN").then(() => {
  const mode = new URLSearchParams(location.search).get("mode") || "tall";
  const el = mode === "tall" ? <VirtuosoTallJumpFixture />
    : mode === "capture" ? <CaptureExpandPinnedFixture />
    : mode === "activity" ? <LiveActivityFixture scenario={new URLSearchParams(location.search).get("scenario")} />
    : mode === "subagent" ? <SubAgentFoldPinnedFixture />
    : <RoundMergePrependFixture />;
  createRoot(document.getElementById("root")).render(el);
});
`,
  },
  bundle: true,
  format: "esm",
  jsx: "automatic",
  write: false,
});

const css = (await postcss([tailwindcss("./tailwind.config.ts")]).process(
  (await readFile("src/styles.css", "utf8")).replace('@import "./theme.css";', await readFile("src/theme.css", "utf8")),
  { from: "src/styles.css" },
)).css;

const tinyPng = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=";
const seg = (i, parentCid, reply) => ({
  id: "seg-" + i, type: "agent",
  createdAt: "2026-12-24T01:00:" + String(i).padStart(2, "0") + "Z",
  elapsedSeconds: 30,
  timeline: [
    { id: "c-" + i, kind: "assistant", sequence: 1, timestamp: "2026-12-24T01:00:" + String(i).padStart(2, "0") + "Z", payload: { phase: "commentary", authorRole: "model", summary: ("Segment " + i + " commentary. ").repeat(12) } },
    { id: "t-" + i, kind: "tool_result", sequence: 2, timestamp: "2026-12-24T01:00:" + String(i).padStart(2, "0") + "Z", payload: { tool: "unity_inspect", actionId: "a-" + i, status: "ok" } },
  ],
  response: {
    sessionId: "s-merge", clientTurnId: "cid-" + i, turnId: "tid-" + i,
    ...(parentCid ? { parentClientTurnId: parentCid, continuationSource: "sub_agent_finished" } : {}),
    completedAt: "2026-12-24T01:01:" + String(i).padStart(2, "0") + "Z",
    plan: { nextStep: reply ? "done" : "waiting_for_tool", ...(reply ? { reply } : { completionGate: { reason: "sub_agent_pending" } }) },
  },
});
const page0 = [
  { id: "u-0", type: "user", clientTurnId: "cid-0", text: "Start big multi-segment task", createdAt: "2026-12-24T00:59:59Z" },
  seg(0, null, ""), seg(1, "cid-0", ""), seg(2, "cid-1", ""),
];
const page1 = [seg(3, "cid-2", ""), seg(4, "cid-3", ""), seg(5, "cid-4", ("Final reply paragraph.\n\n").repeat(12))];

const server = createServer(async (req, res) => {
  const url = new URL(req.url, "http://127.0.0.1");
  if (url.pathname === "/bundle.js") {
    res.setHeader("Content-Type", "text/javascript; charset=utf-8");
    res.end(bundle.outputFiles[0].text);
    return;
  }
  if (url.pathname === "/api/app/chats") {
    const beforeRaw = url.searchParams.get("before");
    const cursor = beforeRaw ? JSON.parse(beforeRaw) : null;
    const isOlder = cursor && cursor[2] !== "after" && cursor[2] !== "around";
    res.setHeader("Content-Type", "application/json");
    res.end(JSON.stringify({
      ok: true,
      chats: [{ id: "merge-chat", sessionId: "s-merge", projectPath: "", title: "Merge", items: isOlder ? page0 : page1 }],
      hasOlder: !isOlder,
      nextBefore: !isOlder ? JSON.stringify(["merge-chat", "3"]) : null,
      nextAfter: isOlder ? JSON.stringify(["merge-chat", "2", "after"]) : null,
    }));
    return;
  }
  if (url.pathname === "/api/app/agent/resource-image") {
    let body = "";
    for await (const c of req) body += c;
    const parsed = JSON.parse(body || "{}");
    res.setHeader("Content-Type", "application/json");
    res.end(JSON.stringify({ uri: parsed.uri, mimeType: "image/png", sha256: "a".repeat(64), pngBase64: tinyPng }));
    return;
  }
  res.setHeader("Content-Type", "text/html; charset=utf-8");
  res.end(`<!doctype html><html><head><style>${css}</style></head><body><div id="root"></div><script type="module" src="/bundle.js"></script></body></html>`);
});

let browser;
try {
  await new Promise(r => server.listen(0, "127.0.0.1", r));
  const baseUrl = `http://127.0.0.1:${server.address().port}`;
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge", ignoreDefaultArgs: ["--hide-scrollbars"] });
  const page = await browser.newPage({ viewport: { width: 1000, height: 640 } });
  const pageErrors = [];
  page.on("pageerror", error => pageErrors.push(error.message));

  // 1. Virtuoso upward-scrolling compensation must NOT teleport scrollTop downward by thousands of pixels.
  await page.goto(baseUrl + "/?mode=tall");
  await page.waitForSelector("[data-chat-history-scroll] [data-conversation-item-id]");
  await page.waitForTimeout(250);
  await page.mouse.move(400, 300);
  for (let i = 0; i < 12; i++) {
    await page.mouse.wheel(0, -200);
    await page.waitForTimeout(30);
  }
  await page.waitForTimeout(200);
  const tallJump = await page.evaluate(async () => {
    const s = document.querySelector("[data-chat-history-scroll]");
    const vis = () => {
      const vp = s.getBoundingClientRect();
      const el = [...s.querySelectorAll("[data-conversation-item-id]")].find(e => e.getBoundingClientRect().bottom > vp.top && e.getBoundingClientRect().top < vp.bottom);
      return el ? { id: el.dataset.conversationItemId, y: Math.round(el.getBoundingClientRect().top - vp.top) } : null;
    };
    const requestedTop = Math.max(0, s.scrollTop - 2500);
    s.scrollTop = requestedTop;
    await new Promise(r => requestAnimationFrame(r));
    const landed = vis();
    await new Promise(r => setTimeout(r, 250));
    const settled = vis();
    return { requestedTop: Math.round(requestedTop), settledTop: Math.round(s.scrollTop), landed, settled };
  });
  assert.ok(Math.abs(tallJump.settledTop - tallJump.requestedTop) <= 4,
    `Virtuoso upward compensation must not teleport scrollTop (${JSON.stringify(tallJump)})`);
  assert.equal(tallJump.settled?.id, tallJump.landed?.id,
    `visible message must stay put after upward jump (${JSON.stringify(tallJump)})`);

  // 2. Clicking CaptureImageActivity ("已查看 N 张图像 >") while pinned at bottom must unpin and keep the button stationary.
  await page.goto(baseUrl + "/?mode=capture");
  await page.waitForSelector("[data-chat-history-scroll] [data-conversation-item-id]");
  await page.waitForTimeout(200);
  await page.locator("button[data-activity-toggle]:has([data-chat-turn-elapsed])").click();
  await page.waitForTimeout(150);
  await page.locator("[data-agent-tool-call-group] button[data-activity-toggle]").first().click();
  await page.waitForTimeout(150);
  const stb = page.locator("[data-chat-scroll-to-bottom]");
  if (await stb.count()) {
    await stb.click();
    await page.waitForTimeout(150);
  }
  const capBefore = await page.evaluate(() => {
    const s = document.querySelector("[data-chat-history-scroll]");
    const b = document.querySelector("[data-agent-capture-images] button");
    return { pinned: window.__PINNED__(), btnY: Math.round(b.getBoundingClientRect().top - s.getBoundingClientRect().top) };
  });
  assert.equal(capBefore.pinned, true);
  await page.locator("[data-agent-capture-images] button").first().click({ force: true });
  await page.waitForTimeout(250);
  const capAfter = await page.evaluate(() => {
    const s = document.querySelector("[data-chat-history-scroll]");
    const b = document.querySelector("[data-agent-capture-images] button");
    return { pinned: window.__PINNED__(), btnY: Math.round(b.getBoundingClientRect().top - s.getBoundingClientRect().top) };
  });
  assert.equal(capAfter.pinned, false, "expanding CaptureImageActivity detaches pinned follow");
  assert.ok(Math.abs(capAfter.btnY - capBefore.btnY) <= 2,
    `CaptureImageActivity toggle must remain stationary (before=${capBefore.btnY}, after=${capAfter.btnY})`);

  // 3. SubAgentWorkspaceSurface: expanding a visible process fold while pinned at bottom must keep the fold stationary (no snap to bottom).
  await page.goto(baseUrl + "/?mode=subagent");
  await page.waitForSelector("[data-vrcforge-subagent-conversation-scroll]");
  await page.waitForTimeout(250);
  const subScroller = page.locator("[data-vrcforge-subagent-conversation-scroll]");
  assert.equal(await subScroller.evaluate(el => getComputedStyle(el).overflowAnchor), "none",
    "sub-agent scroller disables browser overflow-anchor");
  const lastToggle = subScroller.locator("button[data-activity-toggle]:has([data-chat-turn-elapsed])").last();
  const subBefore = await lastToggle.evaluate(btn => {
    const s = btn.closest("[data-vrcforge-subagent-conversation-scroll]");
    return { top: Math.round(s.scrollTop), btnY: Math.round(btn.getBoundingClientRect().top - s.getBoundingClientRect().top) };
  });
  assert.ok(subBefore.btnY >= 0 && subBefore.btnY < 600, `toggle must be visible before click (${JSON.stringify(subBefore)})`);
  await lastToggle.click();
  await page.waitForTimeout(250);
  const subAfter = await lastToggle.evaluate(btn => {
    const s = btn.closest("[data-vrcforge-subagent-conversation-scroll]");
    return { top: Math.round(s.scrollTop), h: Math.round(s.scrollHeight), btnY: Math.round(btn.getBoundingClientRect().top - s.getBoundingClientRect().top) };
  });
  assert.ok(Math.abs(subAfter.btnY - subBefore.btnY) <= 2,
    `sub-agent fold button must stay stationary on expand (before=${JSON.stringify(subBefore)}, after=${JSON.stringify(subAfter)})`);

  // 4. Merging a prepended page into an existing process_round must not destroy/remount Virtuoso.
  await page.goto(baseUrl + "/?mode=merge");
  await page.waitForSelector("[data-chat-history-scroll] [data-conversation-item-id]");
  await page.waitForTimeout(200);
  await page.evaluate(() => {
    const list = document.querySelector("[data-virtuoso-scroller]");
    if (list) list.dataset.virtuosoInstanceMarker = "alive";
  });
  await page.mouse.move(400, 300);
  await page.mouse.wheel(0, -180);
  await page.waitForFunction(() => window.__STATE__().count === 7, null, { timeout: 3000 });
  await page.waitForTimeout(200);
  const keptVirtuoso = await page.evaluate(() => document.querySelector("[data-virtuoso-scroller]")?.dataset.virtuosoInstanceMarker === "alive");
  assert.equal(keptVirtuoso, true, "round-key merge on prepend keeps the same Virtuoso instance without remount");

  const shots = process.env.VRCFORGE_UX_SCREENSHOTS;
  const scroller = page.locator("[data-chat-history-scroll]");
  const thought = scroller.locator('[data-reasoning="raw"][data-chat-reading-id="check"]');
  const toggle = thought.locator("button[data-activity-toggle][aria-expanded]");
  const pane = thought.locator("[data-agent-process-content]");
  const advance = step => page.evaluate(async step => {
    window.flow[step]();
    // Measure painted positions, including changes from the leaf subscription and Virtuoso's size observer.
    const frames = [];
    for (let i = 0; i < 8; i++) {
      await new Promise(resolve => requestAnimationFrame(resolve));
      if (window.measure) frames.push(window.measure());
    }
    return frames;
  }, step);

  // Keep the transcript steady when the expanded tool's title scrolls inside the list.
  await page.goto(baseUrl + "/?mode=activity");
  await scroller.locator('[data-vrcforge-turn-state="streaming"]').waitFor();
  await advance("tools");
  const tools = scroller.locator("[data-agent-tool-call-group]");
  await tools.locator("button[data-activity-toggle]").first().click();
  const list = tools.locator("[data-agent-process-content]").first();
  await scroller.evaluate(el => { el.scrollTop = el.scrollHeight; });
  await list.locator("button[data-activity-toggle]").nth(3).click();
  await list.locator("[data-agent-invocation-output-card]").waitFor();
  const outer = await scroller.evaluate(el => el.scrollTop);
  const box = await list.boundingBox();
  await page.mouse.move(box.x + 6, box.y + 50);
  await page.mouse.wheel(0, 140);
  await page.waitForFunction(el => el.scrollTop > 0, await list.elementHandle());
  const inner = await list.evaluate(el => el.scrollTop);
  await advance("answer");
  assert.equal(await scroller.evaluate(el => el.scrollTop), outer, "a live reply must not pull the transcript up");
  assert.equal(await list.evaluate(el => el.scrollTop), inner, "the tool list keeps the reader's position");

  for (const scenario of ["pinned", "above", "reply", "manual"]) {
    await page.goto(baseUrl + "/?mode=activity&scenario=" + scenario);
    await scroller.locator('[data-vrcforge-turn-state="streaming"]').waitFor();
    // A late reasoning part can arrive with reply text already on screen.
    if (scenario === "reply") await advance("longReply");
    await advance("begin");
    await pane.waitFor({state: "attached"});
    const original = await pane.evaluate(el => ({
      height: el.clientHeight, top: el.scrollTop, transition: getComputedStyle(el).transitionDuration,
    }));
    assert.ok(original.height <= 160 && original.top > 0 && original.transition === "0s");
    await advance("grow");
    assert.ok(await pane.evaluate((el, top) => el.scrollTop > top && el.scrollHeight - el.clientHeight - el.scrollTop <= 1,
      original.top), "live reasoning follows only its own tail");
    assert.equal(await toggle.getAttribute("aria-expanded"), "true");
    if (scenario === "above" || scenario === "reply") {
      await page.mouse.move(84, 300);
      await page.mouse.wheel(0, -330);
      await page.waitForFunction(() => !window.__PINNED__());
    } else if (scenario === "manual") {
      await advance("answer");
      await toggle.click();
      // Hover would scroll a partially clipped pane into view, moving the history itself.
      const box = await pane.boundingBox();
      await page.mouse.move(box.x + 40, box.y + 40);
      await page.mouse.wheel(0, 190);
      await page.waitForFunction(() => document.querySelector("[data-reasoning] [data-agent-process-content]").scrollTop > 0);
    }
    await page.waitForTimeout(150);
    const before = await scroller.evaluate((s, scenario) => {
      const row = s.querySelector("[data-vrcforge-turn-card=turn]").closest("[data-item-index]");
      const reply = ":is([data-chat-live-reply],[data-vrcforge-final-reply]) .chat-markdown p";
      const top = s.getBoundingClientRect().top;
      const visible = el => el.getBoundingClientRect().top >= top && el.getBoundingClientRect().bottom <= top + s.clientHeight;
      const paragraph = [...s.querySelectorAll(reply)].find(visible)?.textContent;
      const prior = [...s.querySelectorAll("[data-conversation-item-id^=prior-]")].find(visible);
      const anchor = () => scenario === "above" ? prior
        : scenario === "reply" ? [...s.querySelectorAll(reply)].find(p => p.textContent === paragraph)
        : s.querySelector("[data-reasoning] button");
      if (!row || (scenario !== "pinned" && (!anchor() || !visible(anchor())))) throw Error("Missing visible reading target: " + scenario);
      window.measure = () => ({
        y: scenario === "pinned" ? s.scrollHeight - s.scrollTop - s.clientHeight : anchor().getBoundingClientRect().top - top,
        pinned: window.__PINNED__(), sameRow: row.isConnected,
        inner: s.querySelector("[data-reasoning] [data-agent-process-content]")?.scrollTop,
      });
      return window.measure();
    }, scenario);
    if (shots) await page.screenshot({path: shots + "/" + scenario + "-live.png"});
    const frames = [];
    if (scenario !== "manual") {
      frames.push(...await advance("answer"));
      assert.equal(await toggle.getAttribute("aria-expanded"), "false", "first answer closes automatic reasoning");
      assert.equal(await pane.count(), 0);
    }
    frames.push(...await advance("record"));
    await scroller.locator("[data-vrcforge-live-runtime-timeline] [data-reasoning]").waitFor({state: "attached"});
    frames.push(...await advance("settle"));
    await scroller.locator('[data-vrcforge-turn-state="settled"] [data-reasoning]').waitFor({state: "attached"});
    if (shots) await page.screenshot({path: shots + "/" + scenario + "-settled.png"});
    const maxDrift = Math.max(...frames.map(f => Math.abs(f.y - before.y)));
    console.log(scenario, JSON.stringify({before, after: frames.at(-1), maxDrift}));
    assert.equal(await toggle.getAttribute("aria-expanded"), String(scenario === "manual"));
    assert.ok(frames.every(f => f.sameRow && f.pinned === (scenario === "pinned")), scenario + " preserves row and follow mode");
    assert.ok(maxDrift <= 2 && (scenario !== "pinned" || Math.abs(before.y) <= 2), scenario + " holds its reading position");
    if (scenario === "manual") assert.ok(frames.every(f => f.inner === before.inner), "keep the manually opened pane's reading line");
  }

  assert.deepEqual(pageErrors, [], `Unexpected page errors: ${pageErrors.join("; ")}`);
  console.log("PASS scroll jump prevention (upward scrollBy, captures, subagents, round merge, nested tool details, live reasoning)");
} finally {
  await browser?.close();
  server.close();
}
