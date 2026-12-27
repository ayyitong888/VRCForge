import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { resolve } from "node:path";
import { build } from "esbuild";
import postcss from "postcss";
import tailwindcss from "tailwindcss";

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const root = process.cwd();
function syntheticBenchmarkChat() {
  const base = Date.parse("2026-12-04T10:00:00Z");
  const stamp = (index) => new Date(base + index * 1000).toISOString();
  const user = (id, text, index) => ({ id, type: "user", text, createdAt: stamp(index) });
  const agent = (id, clientTurnId, index, extra = {}) => {
    const timeline = [{
      id: `${id}-phase`, sequence: 1, timestamp: stamp(index), kind: "phase",
      payload: { phase: "completed", status: "done", summary: extra.summary || "Fixture inspection completed." },
    }];
    const response = {
      ok: true, status: "done", sessionId: "fixture-session", clientTurnId,
      turnId: `${clientTurnId}-turn`, startedAt: stamp(index), completedAt: stamp(index + 1),
      plan: { nextStep: "done", reply: extra.reply || "Fixture inspection completed." }, timeline, ...extra,
    };
    return { id, type: "agent", response, timeline, createdAt: stamp(index), completedAt: stamp(index + 1) };
  };
  const items = Array.from({ length: 79 }, (_, index) => user(`fixture-user-${index}`, `Fixture history item ${index}`, index));
  items[19] = user("fixture-visual-review-prompt", "已展示示例头像的前方与左侧实际效果", 19);
  items[20] = {
    id: "fixture-visual-review-answer", type: "question_answer", questionId: "fixture-visual-review-question",
    header: "确认示例头像外观", question: "确认示例头像外观", text: "胸部存在穿模", updatedAt: stamp(20),
  };
  const processRootIndex = items.length - 5;
  items[processRootIndex - 2] = user("fixture-four-angle-prompt", "请查看刚展示的示例头像四角度预览", processRootIndex - 2);
  items[processRootIndex - 1] = user("fixture-four-angle-followup", "这次四角度图中，胸和双腿已完整显示", processRootIndex - 1);
  items[processRootIndex] = agent("fixture-process-root", "fixture-process-root", processRootIndex, {
    reply: "示例头像四角度预览已完成。",
  });
  items[processRootIndex + 1] = { id: "fixture-process-bridge", type: "timeline_event", createdAt: stamp(processRootIndex + 1), event: {
    id: "fixture-process-bridge-event", sequence: 1, timestamp: stamp(processRootIndex + 1), kind: "assistant",
    clientTurnId: "fixture-process-root", turnId: "fixture-process-root-turn",
    payload: { phase: "completed", status: "done", summary: "Fixture continuation boundary." },
  } };
  items[processRootIndex + 2] = agent("fixture-process-continuation", "fixture-process-continuation", processRootIndex + 2, {
    parentClientTurnId: "fixture-process-root", parentTurnId: "fixture-process-root-turn",
    continuationSource: "sub_agent_finished", reply: "胸和双腿已完整显示。",
  });
  return { id: "fixture-chat", items };
}

const benchmarkPath = process.env.VRCFORGE_VISUAL_BENCHMARK_PATH || "";
let benchmarkChat = syntheticBenchmarkChat();
if (benchmarkPath) {
  assert.equal(existsSync(benchmarkPath), true, `Frozen benchmark missing: ${benchmarkPath}`);
  const benchmarkData = JSON.parse(readFileSync(benchmarkPath, "utf8"));
  const requestedChatId = process.env.VRCFORGE_VISUAL_BENCHMARK_CHAT_ID || "";
  benchmarkChat = requestedChatId
    ? benchmarkData.chats.find((chat) => chat.id === requestedChatId)
    : benchmarkData.chats[0];
  assert.ok(benchmarkChat, `Frozen benchmark chat ${requestedChatId || "first chat"} must exist`);
}
assert.equal(benchmarkChat.items.length, 79, "Visual benchmark fixture must have 79 items");

const questionAnswer = benchmarkChat.items.find((item) => item.type === "question_answer" && item.questionId && item.header && item.text);
assert.ok(questionAnswer, "Visual benchmark must contain a question-answer item");
const visibleMarkdownText = (value) => String(value || "")
  .replace(/!\[([^\]]*)\]\([^)]*\)/g, "$1")
  .replace(/[`*_~]/g, "")
  .replace(/\s+/g, " ")
  .trim();
const questionAnswerIndex = benchmarkChat.items.indexOf(questionAnswer);
const precedingUserPrompt = [...benchmarkChat.items.slice(0, questionAnswerIndex)]
  .reverse()
  .find((item) => item.type === "user" && item.text)?.text;
const questionPrompt = visibleMarkdownText(questionAnswer.question || questionAnswer.prompt);
const sampleAPrompt = questionPrompt && questionPrompt !== visibleMarkdownText(questionAnswer.header)
  ? questionPrompt
  : visibleMarkdownText(precedingUserPrompt);
assert.ok(sampleAPrompt, "Visual benchmark must contain a visible question prompt");
const processSegments = benchmarkChat.items.filter((item) => {
  const response = item.type === "agent" ? item.response : item;
  return (item.type === "agent" || item.type === "streaming") && response?.clientTurnId;
});
const processVisibleText = (item) => {
  const response = item.type === "agent" ? item.response : item;
  const publicMessage = response?.publicMessages?.map((message) => message.text).filter(Boolean).at(-1);
  const planText = typeof response?.plan === "string"
    ? response.plan
    : response?.plan?.reply || response?.plan?.businessStatus?.message;
  return visibleMarkdownText(response?.reply || planText || publicMessage);
};
const processPromptForSegment = (segment) => {
  const response = segment.type === "agent" ? segment.response : segment;
  const linkedQuestion = benchmarkChat.items.find((item) => (
    item.type === "question_answer" && item.originClientTurnId === response.clientTurnId && item.question
  ));
  return visibleMarkdownText(linkedQuestion?.question || processVisibleText(segment));
};
const continuationSegment = [...processSegments].reverse().find((item) => {
  const response = item.type === "agent" ? item.response : item;
  return response.parentClientTurnId && processVisibleText(item);
});
const rootSegment = continuationSegment && processSegments.find((item) => {
  const response = item.type === "agent" ? item.response : item;
  const child = continuationSegment.type === "agent" ? continuationSegment.response : continuationSegment;
  return response.clientTurnId === child.parentClientTurnId;
});
assert.ok(rootSegment && continuationSegment, "Visual benchmark must contain a parent and continuation segment");
const rootSegmentIndex = benchmarkChat.items.indexOf(rootSegment);
const precedingProcessPrompts = benchmarkChat.items.slice(0, rootSegmentIndex)
  .filter((item) => item.type === "user" && item.text)
  .slice(-2)
  .map((item) => visibleMarkdownText(item.text));
const processPrompts = benchmarkPath
  ? [processPromptForSegment(rootSegment), processPromptForSegment(continuationSegment)]
  : precedingProcessPrompts;
assert.equal(processPrompts.length, 2, "Visual benchmark must contain two preceding process prompts");

const css = (await postcss([tailwindcss(resolve(root, "tailwind.config.ts"))]).process(
  readFileSync(resolve(root, "src/styles.css"), "utf8").replace(
    '@import "./theme.css";',
    readFileSync(resolve(root, "src/theme.css"), "utf8"),
  ),
  { from: resolve(root, "src/styles.css") },
)).css;

function countOccurrences(haystack, needle) {
  if (!needle) return 0;
  let count = 0;
  let offset = 0;
  while (true) {
    const idx = haystack.indexOf(needle, offset);
    if (idx < 0) return count;
    count += 1;
    offset = idx + needle.length;
  }
}

const perfInstrumentPlugin = {
  name: "vrcforge-perf-counters",
  setup(plugin) {
    const wrapExact = async (filePath, needle, counterKey, loader) => {
      const source = readFileSync(filePath, "utf8");
      assert.ok(source.includes(needle), `Expected instrumentation anchor in ${filePath}: ${needle}`);
      const replacement = `${needle}\n  if (globalThis.__perfCounts) globalThis.__perfCounts.${counterKey} += 1;`;
      return { contents: source.replace(needle, replacement), loader };
    };
    plugin.onLoad({ filter: /src[\\/]components[\\/]chat[\\/]chat-history\.tsx$/ }, (args) => (
      wrapExact(args.path, "  const { t } = useTranslation();", "chatHistoryRenders", "tsx")
    ));
    plugin.onLoad({ filter: /src[\\/]lib[\\/]chat-process-rounds\.ts$/ }, (args) => (
      wrapExact(args.path, "  const orderedItems = [...items];", "projectProcessRounds", "ts")
    ));
    plugin.onLoad({ filter: /src[\\/]lib[\\/]chat-timeline-presentation\.ts$/ }, (args) => (
      wrapExact(args.path, "  const ordered = sortAndDedupeTimelineEvents(events);", "buildTimelinePresentation", "ts")
    ));
    plugin.onLoad({ filter: /src[\\/]components[\\/]chat[\\/]conversation-timeline\.tsx$/ }, (args) => (
      wrapExact(args.path, "  const presentation = options.presentation ?? buildTimelinePresentation(events, elapsedSeconds);", "buildDurableTimelineRows", "tsx")
    ));
  },
};

const fixtureCode = `
import React, { useMemo, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import { initializeI18n } from "./src/i18n";
import { ChatWorkspace } from "./src/components/chat/chat-workspace";
import { ChatPresentation } from "./src/components/chat/chat-presentation";
import { ChatHistory } from "./src/components/chat/chat-history";
import { ChatAttention } from "./src/components/chat/chat-attention";
import { ChatInputDock } from "./src/components/chat/chat-input-dock";
import { Composer } from "./src/components/chat/composer";
import { ConversationCard } from "./src/components/chat/conversation-card";
import { SubAgentSidebar } from "./src/components/subagents/sub-agent-sidebar";
import { SubAgentWorkspaceSurface } from "./src/components/subagents/sub-agent-workspace-surface";
import { chatInputPredictionOwner, useChatInputPrediction } from "./src/hooks/use-chat-input-prediction";
import { useComposerDraft } from "./src/hooks/use-composer-draft";
import { sendAgentMessage } from "./src/lib/api/agent-runtime";
import { submitComposerTurn } from "./src/features/chat/turns/submit-composer-turn";
import { subAgentLifecycleItems } from "./src/lib/chat-timeline-presentation";

globalThis.__perfCounts = {
  chatHistoryRenders: 0,
  projectProcessRounds: 0,
  buildTimelinePresentation: 0,
  buildDurableTimelineRows: 0,
};

const noop = () => {};
const asyncNoop = async () => false;

function BenchmarkHarness({ initialItems }) {
  const [items, setItems] = useState(initialItems);
  const [questions, setQuestions] = useState([]);
  const [runs, setRuns] = useState([]);
  const [sending, setSending] = useState(false);
  const endRef = useRef(null);
  const viewport = useRef(null);
  const { store, scope, setInput } = useComposerDraft("bench-chat", "D:/fixture/bench", true, "", undefined, false);

  const predictionOwner = chatInputPredictionOwner(window.location.origin, "bench-chat", "bench-session");
  const prediction = useMemo(() => ({
    options: {
      endpoint: window.location.origin,
      owner: predictionOwner,
      provider: "openai",
      model: "gpt-4.1-mini",
      eligible: true,
      busy: sending,
      latestReply: {
        owner: predictionOwner,
        turnId: "bench-tail",
        context: {
          recent_user_messages: ["继续验收当前服装效果"],
          assistant_tail: "bench-tail",
        },
      },
    },
  }), [predictionOwner, sending]);

  window.__bench = {
    reveal: (id) => viewport.current?.scrollToMessage(id),
    setItems: (next) => flushSync(() => setItems(next)),
    setQuestions: (next) => flushSync(() => setQuestions(next)),
    setRuns: (next) => flushSync(() => setRuns(next)),
    setSending: (next) => flushSync(() => setSending(next)),
    getDraft: () => store.read(scope).input,
  };

  return (
    <div className="flex h-screen flex-col">
      <ChatPresentation
        conversation={items} agentQuestions={questions} onAnswerQuestion={noop} editingItemId="" runtimeRuns={runs}
        runtimeSessionId="bench-session" sessionHandoffSourceChatId="bench-chat"
      >
        {({ history, dock, attention }) => (
          <ChatWorkspace
            history={<ChatHistory view={history} hasQueue={false}
              projectPromptTitle="" sending={sending} backgroundGoalDeliveries={[]} backgroundGoalProviderWarnings={[]}
              onBackgroundGoalCatchUpRendered={noop} onBackgroundGoalProviderWarningsRendered={noop}
              onBackgroundGoalCatchUpDismiss={noop} conversationEndRef={endRef} conversationViewportRef={viewport} onBeginReading={noop} onConversationMouseUp={noop}
              onConversationScroll={noop} showScrollToBottom={false} onScrollToBottom={noop}
              pendingApprovalForResponse={() => null} approvalActions={{}} latestRetryableItemId=""
              latestEditableUserItemId="" editingText="" editingAttachments={[]} onEditItemChangeText={noop}
              onEditItemRemoveAttachment={noop} onCopyItem={asyncNoop} onRetryItem={noop} onEditItem={noop}
              onEditItemSave={noop} onEditItemCancel={noop} onApprove={noop} onReject={noop} onModifyApproval={noop}
              onOpenDoctor={noop} onSaveOperationAsSkill={noop}
            />}
            dock={<ChatInputDock view={dock}
              input="" setInput={setInput} composerDraftStore={store} composerDraftScope={scope} prediction={prediction}
              sending={sending} queueAllowed={false} onSubmit={noop} onSwitchMode={noop} commands={[]} actions={[]}
              onAction={noop} disabledReason="" attachments={[]} onAttachFiles={noop} onRemoveAttachment={noop}
              model="gpt-4.1" activeGoal={null} goalEndpoint="" projects={[]} onBindProject={noop} approvalActions={{}}
              scopedPendingApprovals={[]} onApprove={noop} onReject={noop} onModifyApproval={noop}
              attention={<ChatAttention view={attention}
                activeGoal={null} onChangeGoalStatus={noop}
              />}
            />}
          />
        )}
      </ChatPresentation>
    </div>
  );
}

function OrchestratorHarness({ task }) {
  const [input, setInput] = useState("Inspect chest mesh weights");
  const [agentMode, setAgentMode] = useState("execute");
  const [subAgentRoute, setSubAgentRoute] = useState(undefined);
  const [sentPayloads, setSentPayloads] = useState([]);
  const [lastApiPayload, setLastApiPayload] = useState(null);

  const workerItem = useMemo(() => {
    const lifecycle = subAgentLifecycleItems(task, "Execution worker");
    return {
      id: "agent-worker-owner",
      type: "agent",
      response: {
        ok: true,
        clientTurnId: "turn-orch-1",
        status: "done",
        startedAt: "2026-12-04T10:00:00Z",
        completedAt: "2026-12-04T10:01:00Z",
        plan: {
          nextStep: "done",
          reply: "Delegated weight check completed.",
          publicMessages: [{ phase: "final_answer", text: "Delegated weight check completed." }],
        },
        timeline: [
          ...lifecycle.map((entry) => entry.event),
          {
            id: "orch-final",
            sequence: 99,
            timestamp: "2026-12-04T10:01:00Z",
            kind: "assistant",
            payload: { phase: "final_answer", status: "done", summary: "Delegated weight check completed." },
          },
        ],
      },
      timeline: [
        ...lifecycle.map((entry) => entry.event),
        {
          id: "orch-final",
          sequence: 99,
          timestamp: "2026-12-04T10:01:00Z",
          kind: "assistant",
          payload: { phase: "final_answer", status: "done", summary: "Delegated weight check completed." },
        },
      ],
    };
  }, [task]);

  window.__orch = {
    getSentPayloads: () => sentPayloads,
    getLastApiPayload: () => lastApiPayload,
    getState: () => ({ agentMode, subAgentRoute }),
  };

  async function handleSubmit(event) {
    event?.preventDefault();
    await submitComposerTurn({
      ownerChatId: "chat", owner: {agentMode, subAgentRoute}, message: input,
      provider: "anthropic", model: "claude-sonnet-4", thinkingLevel: "high",
    }, {
      submitTurn: async (turn) => {
        const {text, agentMode, subAgentRoute, planMode} = turn;
        await sendAgentMessage(window.location.origin, text, "orch-session", [], undefined, turn);
        const payload = {text, agentMode, subAgentRoute, planMode};
        setSentPayloads((current) => [...current, payload]);
        setLastApiPayload(payload);
        return "started";
      },
      getChatById: () => undefined, finishSubmission: noop, reportFailure: error => { throw error; },
    });
  }

  return (
    <div className="space-y-4 p-4">
      <section data-test-orchestrator-composer style={{ paddingTop: "360px" }}>
        <Composer
          input={input}
          setInput={setInput}
          sending={false}
          onSubmit={(event) => { void handleSubmit(event); }}
          onSwitchMode={noop}
          agentMode={agentMode}
          onAgentModeChange={setAgentMode}
          subAgentRoute={subAgentRoute}
          onSubAgentRouteChange={setSubAgentRoute}
          subAgentRouteEndpoint={window.location.origin}
          mainProvider="anthropic"
          model="claude-sonnet-4"
          providerReasoningLevel="high" apiReasoning={{ efforts: ["low", "high"], disabled: false, save: noop }}
          planMode={agentMode === "plan"}
          onPlanModeChange={(enabled) => setAgentMode(enabled ? "plan" : "execute")}
          commands={[]}
          actions={[]}
          attachments={[]}
          onAttachFiles={noop}
          onRemoveAttachment={noop}
        />
      </section>
      <section data-test-worker-timeline>
        <ConversationCard
          item={workerItem}
          activeSubAgentEvents={new Map([[task.id, task.status]])}
          onOpenSubAgent={noop}
        />
      </section>
      <section data-test-worker-sidebar className="max-w-sm border border-border p-2">
        <SubAgentSidebar
          openThread={false}
          loading={false}
          onBack={noop}
          onClose={noop}
          tasks={[task]}
          selected={null}
          roles={[]}
          error=""
          busyTaskIds={new Set()}
          onSelect={noop}
          onCancel={noop}
          onResume={asyncNoop}
          onMerge={noop}
          endpoint={window.location.origin}
        />
      </section>
      <section data-test-worker-surface className="border border-border">
        <SubAgentWorkspaceSurface
          tasks={[task]}
          selected={task}
          endpoint={window.location.origin}
          developerOptionsEnabled={false}
          busyTaskIds={new Set()}
          timelineCache={new Map()}
          onClose={noop}
          onCancel={noop}
          onResume={asyncNoop}
          onMerge={noop}
        />
      </section>
    </div>
  );
}

let root;
let currentMode = "idle";
window.__mountBenchmark = (items) => {
  currentMode = "bench";
  flushSync(() => {
    root.render(<BenchmarkHarness initialItems={items} />);
  });
};
window.__mountOrchestrator = (task) => {
  currentMode = "orch";
  flushSync(() => {
    root.render(<OrchestratorHarness task={task} />);
  });
};
window.__getMode = () => currentMode;

void initializeI18n("zh-CN").then(() => {
  root = createRoot(document.getElementById("root"));
  window.__appReady = true;
});
`;

const bundle = await build({
  stdin: { resolveDir: root, loader: "tsx", contents: fixtureCode },
  bundle: true,
  write: false,
  format: "iife",
  jsx: "automatic",
  platform: "browser",
  plugins: [perfInstrumentPlugin],
});

const serverRequests = { agentMessages: [], predictionCalls: [] };
const server = createServer(async (req, res) => {
  if (req.method === "POST") {
    let body = "";
    for await (const chunk of req) body += chunk;
    const parsed = body ? JSON.parse(body) : {};
    res.setHeader("Content-Type", "application/json");
    if (req.url === "/api/app/chat/input-prediction" || req.url === "/chat/input-prediction") {
      serverRequests.predictionCalls.push(parsed);
      res.end(JSON.stringify({ suggestion: "继续微调裙摆穿模" }));
      return;
    }
    if (req.url === "/api/app/chat/input-prediction/cancel" || req.url === "/chat/input-prediction/cancel") {
      res.end("{}");
      return;
    }
    if (req.url === "/api/models") {
      res.end(JSON.stringify({
        models: [
          { id: "gpt-4.1-mini", label: "gpt-4.1-mini", reasoningEfforts: ["low", "medium", "high"] },
          { id: "gpt-4.1", label: "gpt-4.1", reasoningEfforts: ["medium", "high"] },
        ],
      }));
      return;
    }
    if (req.url === "/api/app/provider/reasoning-variants") {
      res.end(JSON.stringify({
        variants: [{ level: "low" }, { level: "medium" }, { level: "high" }],
      }));
      return;
    }
    if (req.url === "/agent/message" || req.url.includes("/agent/message")) {
      serverRequests.agentMessages.push(parsed);
      res.end(JSON.stringify({ ok: true }));
      return;
    }
    res.end("{}");
    return;
  }
  if (req.url === "/bundle.js") {
    res.setHeader("Content-Type", "application/javascript; charset=utf-8");
    res.end(bundle.outputFiles[0].text);
    return;
  }
  if (req.url.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    res.end("{}");
    return;
  }
  res.setHeader("Content-Type", "text/html; charset=utf-8");
  res.end(`<!doctype html><html><head><style>${css}html,body{margin:0;height:100%}#root{min-height:100vh}</style></head><body><main id="root"></main><script src="/bundle.js"></script></body></html>`);
});

let browser;
try {
  await new Promise((done) => server.listen(0, "127.0.0.1", done));
  const baseUrl = `http://127.0.0.1:${server.address().port}`;
  browser = await chromium.launch({ channel: "msedge", headless: true });
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 }, reducedMotion: "reduce" });
  const pageErrors = [];
  page.on("pageerror", (error) => pageErrors.push(error.message));

  await page.goto(baseUrl);
  await page.waitForFunction(() => window.__appReady === true);

  // =========================================================================
  // 1) Visual benchmark replay (portable default fixture, 79 items)
  // =========================================================================
  await page.evaluate((items) => window.__mountBenchmark(items), benchmarkChat.items);
  // The two samples occupy different windows of the virtualized transcript.
  await page.waitForFunction(id => window.__bench?.reveal(id), questionAnswer.id);
  await page.waitForSelector(`[data-question-answer="${questionAnswer.questionId}"]`);

  const workText = () => page.locator("#root").evaluate(root => {
    const copy = root.cloneNode(true);
    copy.querySelectorAll("[data-question-answer-anchor]").forEach(node => node.remove());
    return copy.textContent;
  });
  const sampleAText = await workText();
  // Sample A: visual review question and answer
  assert.equal(
    countOccurrences(sampleAText, sampleAPrompt),
    1,
    `Sample A prompt must appear strictly once in benchmark DOM, got ${countOccurrences(sampleAText, sampleAPrompt)}`,
  );
  const sampleACard = page.locator(`[data-question-answer="${questionAnswer.questionId}"]`);
  const sampleAAnchorText = await sampleACard.locator("[data-question-answer-anchor]").innerText();
  const quotedQuestion = visibleMarkdownText(questionAnswer.question || questionAnswer.header);
  assert.ok(sampleAAnchorText.includes(quotedQuestion), `Expected Sample A question quote, got: ${sampleAAnchorText}`);
  const sampleAValueText = await sampleACard.locator("[data-question-answer-value]").innerText();
  assert.ok(sampleAValueText.includes(questionAnswer.text), `Expected Sample A value, got: ${sampleAValueText}`);
  const sampleABubbleText = await sampleACard.locator("[data-user-message-bubble]").innerText();
  assert.equal(
    countOccurrences(sampleABubbleText, quotedQuestion),
    1,
    "Sample A answer bubble quotes its question once",
  );

  // Sample B: four-angle review + shared process round container
  await page.waitForFunction(id => window.__bench.reveal(id), rootSegment.id);
  await page.locator('[data-conversation-item-id="' + rootSegment.id + '"]').waitFor({ state: "attached" });
  const benchText = await workText();
  const [sampleBPrompt1, sampleBPrompt2] = processPrompts;
  assert.equal(
    countOccurrences(benchText, sampleBPrompt1),
    1,
    `Sample B prompt 1 must appear strictly once, got ${countOccurrences(benchText, sampleBPrompt1)}`,
  );
  assert.equal(
    countOccurrences(benchText, sampleBPrompt2),
    1,
    `Sample B prompt 2 must appear strictly once, got ${countOccurrences(benchText, sampleBPrompt2)}`,
  );

  const item74Id = rootSegment.id;
  const item76Id = continuationSegment.id;
  const roundSectionCount = await page.locator("[data-chat-process-round]").count();
  assert.ok(roundSectionCount >= 1, "Multi-segment shared process rounds must render inside [data-chat-process-round]");
  const urbanGraceRound = page.locator("[data-chat-process-round]").filter({
    has: page.locator(`[data-conversation-item-id="${item74Id}"]`),
  });
  assert.equal(await urbanGraceRound.count(), 1, "Sample B segment 74 must belong to one unified process round container");
  assert.equal(
    await urbanGraceRound.locator(`[data-conversation-item-id="${item76Id}"]`).count(),
    1,
    "Sample B continuation segment 76 must sit inside the same [data-chat-process-round] container (no headless floating card)",
  );
  assert.equal(
    await urbanGraceRound.locator("[data-chat-process-round-rail]").count(),
    1,
    "Sample B shared round container must render its entries wrapper",
  );
  const roundHeaderToggle = urbanGraceRound.locator("button[data-activity-toggle]:has([data-chat-turn-elapsed])");
  assert.equal(await roundHeaderToggle.getAttribute("aria-expanded"), "false");
  await roundHeaderToggle.click();
  assert.equal(await roundHeaderToggle.getAttribute("aria-expanded"), "true");
  await roundHeaderToggle.click();
  assert.equal(await roundHeaderToggle.getAttribute("aria-expanded"), "false");
  assert.equal(countOccurrences(await workText(), sampleBPrompt2), 1, "the second prompt stays visible when activity collapses");

  // =========================================================================
  // 2) Batch 1–2 Performance Check: 79 items + active prediction + typing 20 chars
  // =========================================================================
  await page.waitForSelector("[data-composer-input-suggestion]");
  const predictionText = await page.locator("[data-composer-input-suggestion]").innerText();
  assert.ok(predictionText.includes("继续微调裙摆穿模"), `Expected active prediction candidate, got: ${predictionText}`);

  const composerTextarea = page.locator("textarea.composite-text-input").last();
  await composerTextarea.click();
  await page.evaluate(() => {
    globalThis.__perfCounts = {
      chatHistoryRenders: 0,
      projectProcessRounds: 0,
      buildTimelinePresentation: 0,
      buildDurableTimelineRows: 0,
    };
  });
  await page.keyboard.type("1234567890abcdefghij");
  const typedValue = await composerTextarea.inputValue();
  assert.equal(typedValue, "1234567890abcdefghij", "Composer textarea must accept all 20 typed characters");
  const perfAfterTyping = await page.evaluate(() => ({ ...globalThis.__perfCounts }));
  assert.deepEqual(
    perfAfterTyping,
    {
      chatHistoryRenders: 0,
      projectProcessRounds: 0,
      buildTimelinePresentation: 0,
      buildDurableTimelineRows: 0,
    },
    `Expected zero rerenders/rebuilds while typing 20 chars with active prediction, got ${JSON.stringify(perfAfterTyping)}`,
  );

  // =========================================================================
  // 3) Streaming -> Settled DOM Identity, Fold Preservation & Heartbeat Retreat
  // =========================================================================
  const streamingTurnId = "turn-stable-1";
  const streamCreatedAt = "2026-12-04T12:00:00Z";
  const streamTimeline = [
    {
      id: "st-tool-call",
      sequence: 1,
      timestamp: "2026-12-04T12:00:01Z",
      kind: "tool_call",
      payload: { actionId: "act-inspect-1", tool: "vrcforge_inspect_scene", status: "started", summary: "Inspecting scene" },
    },
    {
      id: "st-tool-res",
      sequence: 2,
      timestamp: "2026-12-04T12:00:02Z",
      kind: "tool_result",
      payload: { actionId: "act-inspect-1", tool: "vrcforge_inspect_scene", status: "ok", summary: "Inspected scene" },
    },
    {
      id: "st-commentary",
      sequence: 3,
      timestamp: "2026-12-04T12:00:03Z",
      kind: "assistant",
      payload: { phase: "commentary", status: "progress", summary: "Checking skirt colliders now." },
    },
  ];
  await page.evaluate(({ cid, createdAt, timeline }) => {
    window.__bench.setSending(true);
    window.__bench.setRuns([{ sessionId: "bench-session", clientTurnId: cid, status: "running" }]);
    window.__bench.setQuestions([]);
    window.__bench.setItems([
      { id: "u-stable-1", type: "user", clientTurnId: cid, text: "Check skirt colliders", createdAt },
      {
        id: "stream-stable-1",
        type: "streaming",
        clientTurnId: cid,
        turnId: "rt-stable-1",
        sessionId: "bench-session",
        phase: "running_tool",
        text: "Checking skirt colliders...",
        createdAt,
        timeline,
      },
    ]);
  }, { cid: streamingTurnId, createdAt: streamCreatedAt, timeline: streamTimeline });

  const turnCard = page.locator(`[data-vrcforge-turn-card="${streamingTurnId}"]`);
  await turnCard.waitFor();
  assert.equal(await turnCard.getAttribute("data-vrcforge-turn-state"), "streaming");
  assert.equal(
    await turnCard.locator("[data-chat-current-activity]").count(),
    1,
    "StreamingPhaseStatus heartbeat must render inside the turn card",
  );
  assert.equal(
    await page.locator("[data-chat-current-activity]").count(),
    1,
    "StreamingPhaseStatus must not duplicate outside the turn card",
  );

  assert.equal(await page.locator("[data-chat-working-elapsed]").count(), 0,
    "the shared process header already shows the total duration");

  // A blocking question replaces live activity with one untimed waiting label.
  await page.evaluate((cid) => {
    window.__bench.setQuestions([{
      questionId: "q-dock-1",
      status: "pending",
      blocking: true,
      originClientTurnId: cid,
      question: "Dock question: keep current collider setup?",
      options: [{ id: "yes", label: "Keep" }, { id: "no", label: "Adjust" }],
    }]);
  }, streamingTurnId);
  await page.locator("[data-chat-question-dock]").waitFor();
  const assertWaiting = async () => {
    const status = page.locator("[data-chat-current-activity]");
    await page.locator('[data-vrcforge-streaming-phase="waiting_for_user"]').waitFor({ timeout: 5000 });
    assert.equal(await status.count(), 1);
    assert.equal(await status.getAttribute("data-vrcforge-streaming-phase"), "waiting_for_user");
    assert.equal(await status.locator("[data-chat-phase-elapsed]").count(), 0);
  };
  await assertWaiting();

  // Heartbeat also retreats when inline manual action question card is active
  await page.evaluate((cid) => {
    window.__bench.setQuestions([{
      questionId: "q-inline-1",
      status: "pending",
      originClientTurnId: cid,
      sourceTool: "call_user",
      kind: "decision",
      needsUserAction: true,
      userActionSummary: {
        completedWork: "Prepared the scene.",
        userAction: "Pause and check Unity scene before continuing.",
        afterUserAction: "Verify the settings.",
      },
      question: "Inline check: ready to continue?",
    }]);
  }, streamingTurnId);
  await page.locator("[data-chat-user-action]").first().waitFor({ timeout: 5000 });
  await assertWaiting();

  // Clear questions -> heartbeat returns while still streaming
  await page.evaluate(() => window.__bench.setQuestions([]));
  await turnCard.locator("[data-chat-current-activity]").waitFor();

  // Save exact DOM reference of turnCard before streaming -> settled transition
  await page.evaluate((cid) => {
    window.__turnCardBefore = document.querySelector(`[data-vrcforge-turn-card="${cid}"]`);
    window.__turnTimelineBefore = window.__turnCardBefore?.querySelector("[data-vrcforge-turn-timeline]");
  }, streamingTurnId);

  const settledTimeline = [
    ...streamTimeline,
    {
      id: "st-final",
      sequence: 4,
      timestamp: "2026-12-04T12:00:05Z",
      kind: "assistant",
      payload: { phase: "final_answer", status: "done", summary: "Skirt collider check finished." },
    },
  ];
  await page.evaluate(({ cid, createdAt, timeline }) => {
    window.__bench.setSending(false);
    window.__bench.setRuns([]);
    window.__bench.setItems([
      { id: "u-stable-1", type: "user", clientTurnId: cid, text: "Check skirt colliders", createdAt },
      {
        id: "agent-stable-1",
        type: "agent",
        completedAt: "2026-12-04T12:00:05Z",
        elapsedSeconds: 5,
        response: {
          ok: true,
          clientTurnId: cid,
          turnId: "rt-stable-1",
          sessionId: "bench-session",
          status: "done",
          startedAt: createdAt,
          completedAt: "2026-12-04T12:00:05Z",
          plan: {
            nextStep: "done",
            reply: "Skirt collider check finished.",
            publicMessages: [{ phase: "final_answer", text: "Skirt collider check finished." }],
          },
          timeline,
        },
        timeline,
      },
    ]);
  }, { cid: streamingTurnId, createdAt: streamCreatedAt, timeline: settledTimeline });

  await page.waitForFunction((cid) => (
    document.querySelector(`[data-vrcforge-turn-card="${cid}"]`)?.getAttribute("data-vrcforge-turn-state") === "settled"
  ), streamingTurnId);
  const sameDomNode = await page.evaluate((cid) => ({
    cardSame: document.querySelector(`[data-vrcforge-turn-card="${cid}"]`) === window.__turnCardBefore,
    timelineSame: document.querySelector(`[data-vrcforge-turn-card="${cid}"] [data-vrcforge-turn-timeline]`) === window.__turnTimelineBefore,
  }), streamingTurnId);
  assert.equal(sameDomNode.cardSame, true, "Streaming -> settled transition must keep the exact same turn card DOM node (0 remounts)");
  assert.equal(sameDomNode.timelineSame, true, "Streaming -> settled transition must keep the persistent timeline wrapper DOM node");
  assert.equal(await turnCard.locator("[data-chat-current-activity]").count(), 0, "Streaming phase status clears upon settlement");

  const settledProcessButton = turnCard.locator("[data-vrcforge-turn-timeline] button[aria-expanded]").first();
  assert.equal(
    await settledProcessButton.getAttribute("aria-expanded"),
    "false",
    "Settled turn converges smoothly to default collapsed process state",
  );
  await settledProcessButton.click();
  assert.equal(await settledProcessButton.getAttribute("aria-expanded"), "true", "User can expand settled process log");

  // Push unrelated update -> manual expanded state is preserved
  await page.evaluate(({ cid, createdAt, timeline }) => {
    window.__bench.setItems([
      { id: "u-stable-1", type: "user", clientTurnId: cid, text: "Check skirt colliders", createdAt },
      {
        id: "agent-stable-1",
        type: "agent",
        completedAt: "2026-12-04T12:00:05Z",
        elapsedSeconds: 5,
        response: {
          ok: true,
          clientTurnId: cid,
          turnId: "rt-stable-1",
          sessionId: "bench-session",
          status: "done",
          startedAt: createdAt,
          completedAt: "2026-12-04T12:00:05Z",
          plan: {
            nextStep: "done",
            reply: "Skirt collider check finished.",
            publicMessages: [{ phase: "final_answer", text: "Skirt collider check finished." }],
          },
          timeline,
        },
        timeline,
      },
      { id: "u-followup-2", type: "user", clientTurnId: "turn-2", text: "Next check shoes", createdAt: "2026-12-04T12:01:00Z" },
    ]);
  }, { cid: streamingTurnId, createdAt: streamCreatedAt, timeline: settledTimeline });
  assert.equal(
    await settledProcessButton.getAttribute("aria-expanded"),
    "true",
    "Manual process fold state must persist across subsequent updates",
  );

  // =========================================================================
  // 4) Orchestrator Mode + subAgentRoute Picker + llm_worker Subagent View
  // =========================================================================
  const workerTask = {
    id: "sub_worker_001",
    role: "llm_worker",
    handler: "llm_worker",
    displayName: "Weight Fix Worker",
    status: "completed",
    provider: "openai",
    model: "gpt-4.1-mini",
    thinkingLevel: "medium",
    providerRoute: { provider: "openai", model: "gpt-4.1-mini", thinkingLevel: "medium" },
    parentChatId: "bench-chat",
    parentSessionId: "orch-session",
    parentClientTurnId: "turn-orch-1",
    childSessionId: "child-session-1",
    startedAt: "2026-12-04T10:00:05Z",
    stoppedAt: "2026-12-04T10:00:55Z",
    summary: "Adjusted upper chest blend weights.",
    result: {
      summary: "Adjusted upper chest blend weights.",
      rawResult: {
        ok: true,
        sessionId: "child-session-1",
        clientTurnId: "sub_worker_001",
        turnId: "child-turn-1",
        model: "gpt-4.1-mini-2025-04-14",
        plan: {
          nextStep: "done",
          reply: "Adjusted upper chest blend weights.",
        },
      },
    },
    events: [
      {
        event: "started",
        revision: 1,
        timestamp: "2026-12-04T10:00:05Z",
        provider: "openai",
        model: "gpt-4.1-mini",
        providerRoute: { provider: "openai", model: "gpt-4.1-mini", thinkingLevel: "medium" },
        data: {},
      },
      {
        event: "completed",
        revision: 2,
        timestamp: "2026-12-04T10:00:55Z",
        provider: "openai",
        model: "gpt-4.1-mini",
        providerRoute: { provider: "openai", model: "gpt-4.1-mini", thinkingLevel: "medium" },
        data: { summary: "Adjusted upper chest blend weights." },
      },
    ],
  };
  await page.evaluate((task) => window.__mountOrchestrator(task), workerTask);
  await page.locator("[data-composer-agent-mode-trigger]").waitFor();

  // Switch execute -> plan
  await page.locator("[data-composer-agent-mode-trigger]").click();
  await page.locator('[data-composer-agent-mode-option="plan"]').click();
  assert.equal(await page.locator("[data-composer-agent-mode-trigger]").getAttribute("data-agent-mode"), "plan");
  assert.equal(await page.locator("[data-composer-plan-mode]").count(), 1, "Plan chip must stay visible in plan mode");
  assert.equal(await page.locator("[data-subagent-route-trigger]").count(), 0, "Subagent route picker must stay hidden in plan mode");

  // Switch plan -> orchestrator
  await page.locator("[data-composer-agent-mode-trigger]").click();
  await page.locator('[data-composer-agent-mode-option="orchestrator"]').click();
  assert.equal(await page.locator("[data-composer-agent-mode-trigger]").getAttribute("data-agent-mode"), "orchestrator");
  const routeTrigger = page.locator("[data-subagent-route-trigger]");
  await routeTrigger.waitFor();
  assert.match(await page.locator("[data-test-orchestrator-composer]").innerText(), /规划与验收|Plan & review/);
  assert.match(await routeTrigger.innerText(), /执行|Execute/);
  assert.equal(await routeTrigger.getAttribute("data-subagent-route-configured"), "false");
  assert.match(await routeTrigger.innerText(), /跟随主模型|Follow main model/);

  // Configure subAgentRoute: openai / gpt-4.1-mini / medium
  await routeTrigger.click();
  await page.locator("[data-subagent-route-popover]").waitFor();
  await page.locator("[data-subagent-route-provider]").click();
  await page.locator('[role="listbox"] [role="option"][data-value="openai"]').click();
  await page.waitForSelector('[data-subagent-route-model][role="combobox"]');
  await page.locator("[data-subagent-route-model]").click();
  await page.locator('[role="listbox"] [role="option"][data-value="gpt-4.1-mini"]').click();
  await page.locator("[data-subagent-route-thinking]").click();
  await page.locator('[role="listbox"] [role="option"][data-value="medium"]').click();
  assert.equal(await routeTrigger.getAttribute("data-subagent-route-configured"), "true");

  assert.match(await routeTrigger.innerText(), /gpt-4\.1-mini/);
  assert.doesNotMatch(await routeTrigger.innerText(), /openai/i);
  // Close popover & submit -> verify payload + HTTP body
  await routeTrigger.click();
  await page.locator("[data-composer-send]").click();
  await page.waitForFunction(() => window.__orch.getSentPayloads().length === 1);
  const firstSent = await page.evaluate(() => window.__orch.getSentPayloads()[0]);
  assert.deepEqual(firstSent, {
    text: "Inspect chest mesh weights",
    agentMode: "orchestrator",
    subAgentRoute: { provider: "openai", model: "gpt-4.1-mini", thinkingLevel: "medium" },
    planMode: false,
  });
  assert.equal(serverRequests.agentMessages.length, 1);
  assert.equal(serverRequests.agentMessages[0].agentMode, "orchestrator");
  assert.equal(serverRequests.agentMessages[0].thinkingLevel, "high");
  assert.equal(serverRequests.agentMessages[0].model, "claude-sonnet-4");
  assert.deepEqual(serverRequests.agentMessages[0].subAgentRoute, {
    provider: "openai",
    model: "gpt-4.1-mini",
    thinkingLevel: "medium",
  });
  assert.equal(serverRequests.agentMessages[0].planMode, false);

  // Clear subAgentRoute -> returns to Follow main model & omits subAgentRoute on submit
  await routeTrigger.click();
  await page.locator("[data-subagent-route-clear]").click();
  assert.equal(await routeTrigger.getAttribute("data-subagent-route-configured"), "false");
  assert.match(await routeTrigger.innerText(), /跟随主模型|Follow main model/);
  await routeTrigger.click();
  await page.locator("[data-composer-send]").click();
  await page.waitForFunction(() => window.__orch.getSentPayloads().length === 2);
  const secondSent = await page.evaluate(() => window.__orch.getSentPayloads()[1]);
  assert.equal(secondSent.agentMode, "orchestrator");
  assert.equal(secondSent.subAgentRoute, undefined);
  assert.equal(serverRequests.agentMessages[1].subAgentRoute, undefined);

  // The main feed summarizes a child. Assigned and reported models belong to its workspace.
  const workerRow = page.locator("[data-test-worker-timeline] [data-subagent-start-group]").last();
  await workerRow.waitFor();
  assert.equal(await workerRow.locator("button[aria-expanded]").count(), 0);
  assert.equal(await workerRow.locator("[data-subagent-role], [data-subagent-assigned-model]").count(), 0);
  assert.doesNotMatch(await workerRow.innerText(), /gpt-4.1-mini/);

  const sidebarSection = page.locator("[data-test-worker-sidebar]");
  assert.match(await sidebarSection.locator("[data-subagent-role]").innerText(), /执行 Worker|Execution worker/);
  assert.ok((await sidebarSection.locator("[data-subagent-assigned-model]").innerText()).includes("gpt-4.1-mini"));

  const workspaceSurface = page.locator("[data-test-worker-surface]");
  assert.match(await workspaceSurface.locator("[data-subagent-role]").innerText(), /执行 Worker|Execution worker/);
  assert.ok((await workspaceSurface.locator("[data-subagent-assigned-model]").innerText()).includes("gpt-4.1-mini"));
  for (const surface of [sidebarSection, workspaceSurface]) {
    assert.doesNotMatch(await surface.locator("[data-subagent-assigned-model]").innerText(), /openai/i);
  }
  assert.ok((await workspaceSurface.locator("[data-subagent-model]").innerText()).includes("gpt-4.1-mini-2025-04-14"));
  assert.ok((await workspaceSurface.locator("[data-subagent-reported-model]").innerText()).includes("gpt-4.1-mini-2025-04-14"));

  assert.deepEqual(pageErrors, [], `Unexpected page errors: ${pageErrors.join("; ")}`);
  console.log("PASS visual orchestration, benchmark replay, streaming stability, perf isolation, and orchestrator route");
} finally {
  await browser?.close();
  server.close();
}
