import assert from "node:assert/strict";
import { createServer } from "node:http";
import { build } from "esbuild";
import { createRequire } from "node:module";

const { chromium } = createRequire(import.meta.url)(
  process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright",
);
const apiStub = `
export const cancelAgentRunFollowup = async (_endpoint, queueId) => {
  window.__cancelRequests.push(queueId);
  return { ok: true, queueId, status: "cancelled" };
};
export const listAgentRunFollowups = async () => ({ ok: true, items: window.__recoveryQueue || window.__durableQueue || [] });
export const fetchAgentQuestions = async (_endpoint, params = {}) => ({
  ok: true,
  questions: window.__agentQuestions.filter((question) => (!params.sessionId || question.sessionId === params.sessionId)
    && (params.activeOnly || params.includeAnswered || question.status === "pending")),
});

export const requestAgentRunCancel = async () => ({ ok: true });
export const requestChatTitle = async () => ({ title: "Fixture" });
export const sendAgentMessage = (_endpoint, message, _session, history, _agent, options) => new Promise((resolve, reject) => {
  const { provider, providerLabel, model, thinkingLevel, subAgentRoute, followupQueueId, clientTurnId } = options;
  window.__providerRequests.push({ message, history, provider, providerLabel, model, thinkingLevel, subAgentRoute, followupQueueId, clientTurnId });
  if (window.__agentQuestions.some((question) => question.sessionId === _session && question.status === "pending")) {
    window.__questionBlockedDispatches.push(options?.followupQueueId || "direct");
    reject(new Error("409 native conversation has pending tool calls"));
    return;
  }
  window.__providerSignal = options?.signal;
  window.__resolveProvider = (response) => resolve({
    clientTurnId: options?.clientTurnId,
    startedAt: new Date().toISOString(),
    ...response,
  });
  window.__providerStarted = true;
});
export const recordAgentRunQueued = async (endpoint, payload) => {
  if (window.__holdQueueAdmission) {
    window.__holdQueueAdmission = false;
    await new Promise(resolve => { window.__releaseQueueAdmission = resolve; });
  }
  window.__queueRequests.push(payload);
  if (window.__loseSteerReply) throw new Error("Transport response lost after acceptance");
  window.__queueObserved = { sessionId: payload.sessionId, clientTurnId: payload.clientTurnId, targetClientTurnId: payload.targetClientTurnId };
  const result = payload.targetClientTurnId && !window.__sendNowBecomesFollowup
    ? { ok: true, accepted: true, mode: "steer" }
    : { ok: true, accepted: true, mode: "followup", queueId: "queue-" + payload.clientTurnId, sequence: window.__queueRequests.length };
  if (result.mode === "followup") window.__durableQueue.push({
    ...payload, queueId: result.queueId, sequence: result.sequence, sessionId: payload.laneId || payload.sessionId,
    runtimeSessionId: payload.sessionId, status: "pending",
  });
  return result;
};
`;

const bundle = await build({
  stdin: {
    resolveDir: process.cwd(),
    loader: "tsx",
    contents: `
import React from "react";
import { createRoot } from "react-dom/client";
import { useState } from "react";
import { useChatRunController } from "./src/features/chat/turns/use-chat-run-controller";
import { useMessageEdit } from "./src/hooks/use-message-edit";
import { normalizeStoredChatSnapshot } from "./src/features/chat/history/stored-chat";

const chat = { id: "chat-fixture", sessionId: "session-fixture", projectPath: "", items: [], title: "Existing chat" };
let releasePersist;
let releaseQueuePersist;
let releaseQueuePreparation;
let persistCalls = 0;
let failNextPersist = false;
const persist = () => {
  persistCalls += 1;
  if (failNextPersist) {
    failNextPersist = false;
    return Promise.reject(new Error("fixture chat snapshot save failed"));
  }
  if (persistCalls === 1) return new Promise((resolve) => { releasePersist = resolve; });
  if (window.__holdQueuePersist) {
    window.__holdQueuePersist = false;
    return new Promise((resolve) => { releaseQueuePersist = resolve; });
  }
  return Promise.resolve();
};
function Harness({ initialItems = [] }) {
  const [chatState, setChatState] = useState([{ ...chat, items: initialItems }]);
  const controller = useChatRunController({
    endpoint: "http://127.0.0.1:8757", runtimeConnected: true, sessionId: "session-fixture",
    activeRuntimeProjectPath: "", getChatById: (id) => id === chat.id ? chat : undefined,
    ensureActiveChat: () => chat.id,
    updateChat: (id, update) => { if (id === chat.id) Object.assign(chat, update(chat)); },
    appendToChat: (id, item) => { if (id === chat.id) chat.items = [...chat.items, item]; },
    touchChat: (value) => value,
    startRuntime: async () => "http://127.0.0.1:8757", refresh: async () => {},
    refreshRuntimeRuns: async () => {}, refreshBackgroundGoals: () => {},
    handleRuntimeSessionFailure: () => {}, setError: () => {},
    persistChatsNow: persist,
    prepareTurnContext: async ({ turn }) => {
      if (turn.id === "edited-resubmitted") {
        await new Promise((resolve) => { releaseQueuePreparation = resolve; });
      }
      return null;
    },
    reportChatSaveError: () => {},
    traceSteerDelivery: (event) => window.__traceEvents.push(event),
    chats: chatState,
  });
  window.__controller = controller;
  const [providerSnapshot, selectProvider] = useState({ provider: "fixture", providerLabel: "Planner", model: "A", thinkingLevel: "high" });
  const { retryConversationItem } = useMessageEdit({
    activeChatId: chat.id, sending: controller.sending, hasQueue: controller.queued.length > 0,
    runtimeRuns: [], subAgentTasks: [], providerSnapshot, isChatRunActive: controller.isRunning,
    hasUnresolvedRuntimeState: () => false,
    readContextChat: async () => chat, runTurnNow: controller.runTurnNow,
    setError: message => { throw new Error(message); },
  });
  window.__retry = retryConversationItem;
  window.__provider = providerSnapshot;
  window.__selectProvider = selectProvider;
  window.__restoreChat = stored => Object.assign(chat, normalizeStoredChatSnapshot([stored]).chats[0]);
  window.__setQuestionActivity = (active) => {
    chat.items = active ? [{
      id: "question-continuation:question-fixture", type: "streaming", clientTurnId: "question-turn", text: "",
    }] : [];
    setChatState([{ ...chat }]);
  };
  window.__chat = chat;
  window.__queuedTurns = () => controller.queued;
  window.__isRunning = () => controller.isRunning();
  window.__releasePersist = () => releasePersist?.();
  window.__releaseQueuePersist = () => releaseQueuePersist?.();
  window.__releaseQueuePreparation = () => releaseQueuePreparation?.();
  window.__persistCalls = () => persistCalls;
  window.__failNextPersist = () => { failNextPersist = true; };
  return <div id="hook-mounted" />;
}
const root = createRoot(document.getElementById("root"));
root.render(<Harness />);
window.__mountRestoredController = (items) => {
  const host = document.createElement("div");
  document.body.append(host);
  const restoredRoot = createRoot(host);
  restoredRoot.render(<Harness initialItems={items} />);
};
window.__traceEvents = [];
window.__providerStarted = false;
window.__providerRequests = [];
window.__agentQuestions = [];
window.__questionBlockedDispatches = [];
window.__queueObserved = null;
window.__queueRequests = [];
window.__cancelRequests = [];
window.__durableQueue = [];
window.__activeRunPromise = null;
window.__steerPromise = null;
window.__startFixture = (routing = {}) => {
  window.__providerStarted = false;
  window.__activeRunPromise = window.__controller.submitTurn({
    id: "active-turn-fixture", text: "read-only active turn", attachments: [], provider: "fixture",
    providerLabel: "Fixture", model: "fixture", sessionId: "session-fixture", planMode: false,
    ...routing,
  });
};
window.__submitFixtureSteer = () => {
  window.__steerPromise = window.__controller.submitTurn({
    id: "console-steer-fixture", text: "sensitive fixture text must not enter trace", attachments: [],
    provider: "fixture", providerLabel: "Fixture", model: "fixture", sessionId: "session-fixture", planMode: false,
  });
};
window.__submitFixtureQueued = () => window.__controller.submitTurn({
  id: "console-queued-fixture", text: "queued fixture text", attachments: [], provider: "fixture",
  providerLabel: "Fixture", model: "fixture", sessionId: "session-fixture", planMode: false,
}, { deliveryMode: "queue" });
window.__editFixtureQueued = () => window.__controller.editQueuedTurn("console-queued-fixture");
window.__queueFixture = (id, text, attachments = []) => window.__controller.submitTurn({
  id, text, attachments, provider: "fixture", providerLabel: "Fixture", model: "fixture",
  sessionId: "session-fixture", planMode: false,
}, { deliveryMode: "queue" });
window.__removeFixtureQueued = (id) => window.__controller.removeQueuedTurn(id);
window.__steerFixtureQueued = (id) => window.__controller.steerQueuedTurn(id);
`,
  },
  bundle: true,
  write: false,
  format: "iife",
  jsx: "automatic",
  platform: "browser",
  plugins: [{
    name: "steer-hook-test-stubs",
    setup(buildApi) {
      buildApi.onResolve({ filter: /lib\/chat-local-inputs$/ }, args => args.importer.endsWith("use-chat-run-controller.ts")
        ? { path: "local-input", namespace: "local-input" } : undefined);
      buildApi.onLoad({ filter: /.*/, namespace: "local-input" }, () => ({
        resolveDir: process.cwd(),
        contents: `
          import { recordLocalChatInput as persist } from "./src/lib/chat-local-inputs";
          export { forgetLocalChatInputs } from "./src/lib/chat-local-inputs";
          export async function recordLocalChatInput(...args) {
            await persist(...args);
            if (window.__holdInput === args[2]) await new Promise(resolve => { window.__releaseInput = resolve; });
            if (window.__failedInput === args[2]) throw new Error("local save failed");
            window.__savedInput = args[2];
          }
        `,
      }));
      buildApi.onResolve({ filter: /^react-i18next$/ }, () => ({ path: "react-i18next", namespace: "steer-stub" }));
      buildApi.onResolve({ filter: /^(?:\.\.\/){1,3}lib\/api$/ }, (args) => args.importer.endsWith("use-chat-run-controller.ts")
        ? ({ path: "app-api", namespace: "steer-stub" }) : undefined);
      buildApi.onResolve({ filter: /^(?:\.\.\/){1,3}lib\/api\/agent-runtime$/ }, (args) => args.importer.endsWith("use-chat-run-controller.ts")
        ? ({ path: "agent-runtime-api", namespace: "steer-stub" }) : undefined);
      buildApi.onLoad({ filter: /.*/, namespace: "steer-stub" }, (args) => ({
        contents: args.path === "react-i18next"
          ? "export const useTranslation = () => ({ t: (key) => key });"
          : args.path === "agent-runtime-api"
            ? "export const DEFAULT_BACKGROUND_MAX_AGENTIC_TURNS = 12;"
            : apiStub,
        loader: "js",
      }));
    },
  }],
});

const server = createServer((_req, res) => {
  res.setHeader("Content-Type", "text/html");
  res.end(`<div id="root"></div><script>${bundle.outputFiles[0].text.replaceAll("</script", "<\\/script")}</script>`);
});
let browser;
try {
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage();
  const pageErrors = [];
  page.on("pageerror", (error) => pageErrors.push(error.message));
  for (const mode of ["steer", "queue"]) {
    await page.goto(`http://127.0.0.1:${server.address().port}`);
    await page.locator("#hook-mounted").waitFor({ state: "attached" });
    await page.evaluate(() => window.__startFixture());
    await page.waitForFunction(() => window.__providerStarted);
    await page.evaluate(deliveryMode => {
      window.__post = (id, text) => window.__controller.submitTurn({
        ...window.__provider, id, text, attachments: [], sessionId: "session-fixture",
      }, { deliveryMode });
      if (deliveryMode === "steer") window.__holdInput = "first";
      else window.__holdQueueAdmission = true;
      window.__first = window.__post("first", "Use the original outfit.");
    }, mode);
    await page.waitForFunction(() => !!(window.__releaseInput || window.__releaseQueueAdmission));
    await page.evaluate(() => {
      window.__failedInput = "second";
      window.__second = window.__post("second", "Change the default to the second outfit.");
      window.__third = window.__post("third", "Keep the boots.");
    });
    await page.waitForFunction(() => window.__savedInput === "third");
    const requests = await page.evaluate(async () => {
      (window.__releaseInput || window.__releaseQueueAdmission)();
      await Promise.all([window.__first, window.__second, window.__third]);
      return window.__queueRequests.map(({clientTurnId, targetClientTurnId}) => [clientTurnId, targetClientTurnId]);
    });
    assert.deepEqual(requests, ["first", "second", "third"].map(id => [id, mode === "steer" ? "active-turn-fixture" : undefined]),
      "the submitted order survives a slow local save, a failed save and a delayed admission");
  }
  for (const terminalFirst of [false, true]) for (const consumed of [false, true]) {
    await page.goto(`http://127.0.0.1:${server.address().port}`);
    await page.waitForFunction(() => window.__controller);
    await page.evaluate(() => window.__startFixture());
    await page.waitForFunction(() => window.__providerStarted);
    await page.evaluate(early => {
      window.__holdQueueAdmission = early;
      window.__loseSteerReply = true;
      window.__submitFixtureSteer();
    }, terminalFirst);
    if (terminalFirst) await page.waitForFunction(() => window.__releaseQueueAdmission);
    else await page.evaluate(() => window.__steerPromise);
    await page.evaluate(accepted => window.__resolveProvider({
      ok: true, sessionId: "session-fixture", turnId: "active-turn", plan: { nextStep: "done" },
      ...(accepted ? { consumedSteerInputIds: ["console-steer-fixture"] }
        : { deferredSteerFollowups: [{ inputId: "console-steer-fixture", queueId: "paused-row", sequence: 2, status: "paused" }] }),
    }), consumed);
    await page.waitForFunction(() => window.__chat.items.some(i => i.type === "agent"));
    if (terminalFirst) await page.evaluate(() => window.__releaseQueueAdmission());
    await page.evaluate(() => Promise.all([window.__activeRunPromise, window.__steerPromise]));
    assert.deepEqual(await page.evaluate(() => ({
      queued: window.__controller.queued.map(t => [t.queueId, t.queueStatus]), calls: window.__providerRequests.length,
      rows: window.__chat.items.filter(i => i.clientTurnId === "console-steer-fixture" && !i.composerQueued && !i.queueStatus).length,
    })), { queued: consumed ? [] : [["paused-row", "paused"]], calls: 1, rows: Number(consumed) },
      "the terminal receipt supersedes a lost admission response in either order");
  }
  for (const [agentMode, deliveryMode] of [["orchestrator", "steer"], ["orchestrator", "queue"], ["execute", "steer"]]) {
    await page.goto(`http://127.0.0.1:${server.address().port}`);
    await page.locator("#hook-mounted").waitFor({ state: "attached" });
    const route = await page.evaluate(agentMode => {
      const route = { ...window.__provider, agentMode,
        subAgentRoute: agentMode === "orchestrator" ? { model: "B", thinkingLevel: "low" } : undefined };
      window.__startFixture(route);
      return route;
    }, agentMode);
    await page.waitForFunction(() => window.__providerStarted);
    const completed = await page.evaluate(async ({ route, deliveryMode }) => {
      const result = await window.__controller.submitTurn({
        ...route, id: "append", text: "additional instruction", attachments: [],
      }, { deliveryMode });
      if (result === "queued") await window.__controller.steerQueuedTurn("append");
      const steer = window.__queueRequests.at(-1);
      window.__resolveProvider({
        ok: true, status: "completed", sessionId: "session-fixture", turnId: "guided-turn",
        consumedSteerInputIds: [steer.clientTurnId],
        plan: { reply: "done", summary: "done", nextStep: "done", planner: "fixture", shellNeeded: false }, timeline: [],
      });
      await window.__activeRunPromise;
      return { chat: window.__chat, steer, result };
    }, { route, deliveryMode });
    assert.equal(completed.result, deliveryMode === "queue" ? "queued" : "steered");
    assert.equal(completed.steer.targetClientTurnId, "active-turn-fixture");
    const reply = completed.chat.items.at(-1);
    assert.equal(reply.type, "agent");
    if (deliveryMode === "queue") {
      await page.reload();
      await page.locator("#hook-mounted").waitFor({ state: "attached" });
      await page.evaluate(chat => window.__restoreChat(chat), completed.chat);
    }
    const changed = { provider: "other", providerLabel: "Changed", model: "C", thinkingLevel: "medium" };
    await page.evaluate(selected => window.__selectProvider(selected), changed);
    await page.waitForFunction(() => window.__provider.model === "C" && !window.__controller.sending);
    await page.evaluate(id => window.__retry(id), reply.id);
    if (deliveryMode === "queue") {
      await page.waitForFunction(() => window.__persistCalls() > 0);
      await page.evaluate(() => window.__releasePersist());
    }
    await page.waitForFunction(() => window.__providerRequests.at(-1)?.message === "additional instruction");
    const retry = await page.evaluate(() => window.__providerRequests.at(-1));
    const expected = agentMode === "orchestrator" ? route : changed;
    for (const key of ["provider", "providerLabel", "model", "thinkingLevel"]) assert.equal(retry[key], expected[key], key);
    assert.deepEqual(retry.subAgentRoute, route.subAgentRoute);
  }
  for (const agentMode of ["execute", "orchestrator"]) {
    await page.goto(`http://127.0.0.1:${server.address().port}`);
    await page.locator("#hook-mounted").waitFor({ state: "attached" });
    await page.evaluate(agentMode => window.__startFixture({agentMode, subAgentRoute: {model: "A"}}), agentMode);
    await page.waitForFunction(() => window.__providerStarted);
    for (const [id, model, shouldSteer] of [["same", "A", true], ["changed", "B", false], ["inherited", undefined, false]]) {
      const payload = await page.evaluate(async ({id, model, agentMode}) => {
        await window.__controller.submitTurn({
          id, text: id, attachments: [], provider: "fixture", providerLabel: "Fixture", model: "main",
          sessionId: "session-fixture", agentMode, subAgentRoute: model ? {model} : undefined,
        });
        return window.__queueRequests.at(-1);
      }, {id, model, agentMode});
      assert.equal(payload.targetClientTurnId, shouldSteer ? "active-turn-fixture" : undefined);
      assert.equal(payload.agentMode, agentMode);
      assert.deepEqual(payload.subAgentRoute, model ? {model} : undefined);
    }
  }
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.locator("#hook-mounted").waitFor({ state: "attached" });
  await page.evaluate(() => window.__startFixture());
  await page.waitForFunction(() => window.__providerRequests.length === 1);
  await page.evaluate(() => window.__failNextPersist());
  await page.evaluate(() => window.__submitFixtureSteer());
  await page.waitForFunction(() => window.__traceEvents.some((event) => event.stage === "persist_rejected"));
  let state = await page.evaluate(() => ({
    stages: window.__traceEvents.map((event) => event.stage),
    rpcCalls: window.__queueObserved ? 1 : 0,
  }));
  assert.ok(state.stages.includes("persist_started"), "the archive attempt is tracked independently");
  assert.equal(state.rpcCalls, 1, "text steer reaches the running turn while the unrelated full transcript save remains unresolved");
  assert.equal(state.stages.includes("rpc_started"), true);

  await page.evaluate(() => window.__releasePersist());
  await page.waitForFunction(() => window.__traceEvents.some((event) => event.stage === "rpc_ack"));
  state = await page.evaluate(() => ({ events: window.__traceEvents, queue: window.__queueObserved }));
  assert.deepEqual(state.queue, {
    sessionId: "session-fixture",
    clientTurnId: "console-steer-fixture",
    targetClientTurnId: "active-turn-fixture",
  }, "the native RPC receives the submitted ID and current active target separately");
  assert.ok(state.events.findIndex((event) => event.stage === "rpc_ack")
    < state.events.findIndex((event) => event.stage === "persist_rejected"), "an archive conflict cannot retract the admitted steer");
  const traceJson = JSON.stringify(state.events);
  assert.equal(traceJson.includes("sensitive fixture text"), false, "diagnostics never retain message text");
  assert.equal(pageErrors.length, 0, pageErrors.join("\n"));

  await page.evaluate(() => window.__resolveProvider({
    ok: true, status: "completed", sessionId: "session-fixture", turnId: "active-turn",
    plan: { reply: "fixture done", summary: "fixture done", nextStep: "done", planner: "fixture", shellNeeded: false },
    timeline: [],
  }));
  await page.evaluate(() => window.__activeRunPromise);

  await page.evaluate(() => window.__startFixture());
  await page.waitForFunction(() => window.__providerRequests.length === 2);
  await page.evaluate(() => {
    window.__holdQueuePersist = true;
    window.__holdQueueAdmission = true;
    window.__queuedSubmission = window.__submitFixtureQueued();
  });
  await page.waitForFunction(() => window.__queuedTurns().some(turn => turn.id === "console-queued-fixture" && turn.queueTransition === "enqueue"));
  assert.equal(await page.evaluate(() => window.__providerRequests.length), 2, "pending queue admission must not dispatch into the current turn");
  await page.waitForFunction(() => typeof window.__releaseQueueAdmission === "function");
  await page.evaluate(() => window.__releaseQueueAdmission());
  const queueResult = await page.evaluate(() => window.__queuedSubmission);
  assert.equal(queueResult, "queued");
  await page.evaluate(() => window.__releaseQueuePersist());
  let queueState = await page.evaluate(() => ({
    request: window.__queueRequests.at(-1),
    queued: window.__queuedTurns().map((turn) => ({ id: turn.id, queueId: turn.queueId, status: turn.queueStatus })),
    item: window.__chat.items.find((item) => item.clientTurnId === "console-queued-fixture"),
  }));
  assert.equal(Object.hasOwn(queueState.request, "targetClientTurnId"), false, "Enter queue mode omits the active target so the backend stores a durable follow-up");
  assert.deepEqual(queueState.queued.at(-1), { id: "console-queued-fixture", queueId: "queue-console-queued-fixture", status: "queued" });
  assert.equal(queueState.item.composerQueued, true, "pending entry remains durable but is marked for queue UI instead of transcript history");
  const beforeEditRequests = await page.evaluate(()=>window.__queueRequests.length);
  const withdrawn = await page.evaluate(() => window.__editFixtureQueued());
  assert.equal(withdrawn.id, "console-queued-fixture", "editing returns the withdrawn message");
  assert.equal(await page.evaluate(()=>window.__queueRequests.length),beforeEditRequests,"editing must not re-enqueue or send");
  assert.equal(await page.evaluate(()=>window.__queuedTurns().some(turn=>turn.id==='console-queued-fixture')),false);
  await page.evaluate(()=>window.__queueFixture("edited-resubmitted", "edited queued fixture"));
  const edited = {id:"edited-resubmitted"};
  queueState = await page.evaluate(() => ({
    request: window.__queueRequests.at(-1),
    queued: window.__queuedTurns().map((turn) => turn.id),
    retained: window.__chat.items.some((item) => item.clientTurnId === "console-queued-fixture"),
  }));
  assert.equal(queueState.request.message, "edited queued fixture");
  assert.equal(queueState.retained, false, "editing withdraws the old input completely");
  assert.ok(queueState.queued.includes(edited.id));
  assert.equal(await page.evaluate(() => window.__queueFixture("console-remove-fixture", "remove fixture")), "queued");
  const removalId = await page.evaluate(() => window.__queuedTurns().find((turn) => turn.id === "console-remove-fixture")?.id);
  assert.equal(await page.evaluate((id) => window.__removeFixtureQueued(id), removalId), true, "removing a pending entry confirms backend cancellation first");
  await page.evaluate(() => window.__resolveProvider({
    ok: true, status: "completed", sessionId: "session-fixture", turnId: "active-turn-2",
    plan: { reply: "fixture done", summary: "fixture done", nextStep: "done", planner: "fixture", shellNeeded: false },
    timeline: [],
  }));
  await page.waitForFunction(() => window.__queuedTurns().some(turn => turn.id === "edited-resubmitted" && turn.queueTransition === "dispatch"));
  assert.equal(await page.evaluate(() => window.__providerRequests.length), 2, "the pending row survives next-turn preparation");
  await page.evaluate(() => {
    window.__holdQueuePersist = true;
    window.__releaseQueuePreparation();
  });
  await page.waitForFunction(() => window.__holdQueuePersist === false);
  const followupPresentation = (id) => page.evaluate((turnId) => ({
    queuedRows: window.__queuedTurns().filter((turn) => turn.id === turnId).length,
    messages: window.__chat.items.filter((item) => item.type === "user" && item.clientTurnId === turnId && !item.composerQueued).length,
  }), id);
  assert.deepEqual(await followupPresentation(edited.id), { queuedRows: 1, messages: 0 }, "pre-dispatch transcript save must not publish the user message");
  await page.waitForFunction(() => window.__providerRequests.length === 3);
  await page.evaluate(() => window.__releaseQueuePersist());
  const delivered = await page.evaluate((id) => ({
    request: window.__providerRequests.at(-1),
    item: window.__chat.items.find((item) => item.clientTurnId === id),
  }), edited.id);
  assert.equal(delivered.request.followupQueueId, `queue-${edited.id}`, "the existing durable follow-up id is claimed by the normal runtime delivery path");
  assert.equal(delivered.item.composerQueued, true, "request submission is not a delivery receipt");
  assert.deepEqual(await followupPresentation(edited.id), { queuedRows: 1, messages: 0 });
  await page.evaluate((clientTurnId) => {
    const preparing = { type: "agentRuntimeDelta", phase: "preparing", clientTurnId, turnId: "queued-turn", sessionId: "session-fixture" };
    window.__controller.applyRuntimeDelta(preparing);
    window.__controller.applyRuntimeDelta({ ...preparing, startedAt: new Date().toISOString(), sessionId: "wrong-session" });
    window.__controller.applyRuntimeDelta({ ...preparing, startedAt: new Date().toISOString(), clientTurnId: "wrong-turn" });
  }, edited.id);
  assert.deepEqual(await followupPresentation(edited.id), { queuedRows: 1, messages: 0 }, "an unverified or differently owned event must not publish the message");
  await page.evaluate((clientTurnId) => window.__controller.applyRuntimeDelta({
    type: "agentRuntimeDelta", phase: "preparing", clientTurnId, turnId: "queued-turn", sessionId: "session-fixture", startedAt: new Date().toISOString(),
  }), edited.id);
  await page.waitForFunction((id) => !window.__queuedTurns().some((turn) => turn.id === id), edited.id);
  assert.deepEqual(await followupPresentation(edited.id), { queuedRows: 0, messages: 1 }, "only the matching durable start converts the pending row to one user message");
  await page.evaluate(() => window.__resolveProvider({
    ok: true, status: "completed", sessionId: "session-fixture", turnId: "queued-turn",
    plan: { reply: "queued fixture done", summary: "queued fixture done", nextStep: "done", planner: "fixture", shellNeeded: false },
    timeline: [],
  }));
  await page.evaluate(() => window.__activeRunPromise);
  assert.deepEqual(await followupPresentation(edited.id), { queuedRows: 0, messages: 1 }, "terminal settlement must not duplicate the admitted user message");
  await page.evaluate(() => window.__startFixture());
  await page.waitForFunction(() => window.__providerRequests.length === 4);
  assert.equal(await page.evaluate(() => window.__queueFixture("console-guide-fixture", "不用创建", [
    { id: "quote", name: "Selected text", type: "text/plain", size: 12, payloadKind: "text", text: "执行前会创建检查点。" },
    { id: "image", name: "layout.png", type: "image/png", size: 16, payloadKind: "data_url", dataUrl: "data:image/png;base64,AAAA" },
    { id: "file", name: "materials.zip", type: "application/zip", size: 1024, payloadKind: "vault_file", payloadHash: "a".repeat(64) },
  ])), "queued");
  const guideId = await page.evaluate(() => window.__queuedTurns().find((turn) => turn.id === "console-guide-fixture")?.id);
  await page.evaluate((id) => {
    const stored = window.__chat.items.find((item) => item.clientTurnId === id);
    window.__queuedTurns().find((turn) => turn.id === id).attachments = stored.attachments;
  }, guideId);
  const beforeSteerRows = await page.evaluate(() => window.__chat.items.length);
  const beforeSteerCancels = await page.evaluate(() => window.__cancelRequests.length);
  await page.evaluate(() => { window.__holdQueueAdmission = true; });
  const firstGuideSteer = page.evaluate((id) => window.__steerFixtureQueued(id), guideId);
  await page.waitForFunction(() => typeof window.__releaseQueueAdmission === "function");
  const duplicateGuideSteer = page.evaluate((id) => window.__steerFixtureQueued(id), guideId);
  assert.equal(await page.evaluate((id) => window.__queuedTurns().some(turn => turn.id === id), guideId), true,
    "the durable queue row remains locally visible before runtime acceptance");
  await page.evaluate(() => window.__releaseQueueAdmission());
  assert.deepEqual(await Promise.all([firstGuideSteer, duplicateGuideSteer]), ["steered", "failed"],
    "a concurrent duplicate click cannot consume or dispatch the same queued input twice");
  assert.equal(await page.evaluate(() => window.__cancelRequests.length), beforeSteerCancels,
    "queue-to-steer leaves the durable queue row in place until runtime acceptance");
  const guideDispatch = await page.evaluate(() => window.__queueRequests.at(-1));
  assert.equal(guideDispatch.targetClientTurnId, "active-turn-fixture");
  assert.equal(guideDispatch.clientTurnId, guideId, "steer preserves the queued client's message ID");
  assert.equal(await page.evaluate(() => window.__chat.items.length), beforeSteerRows,
    "the queue row stays in the transcript while the runtime decides whether it consumed the steer");
  assert.equal(await page.evaluate((id) => window.__chat.items.filter(item => item.type === "user" && item.clientTurnId === id).length, guideId), 1);
  assert.equal(guideDispatch.attachments[0].text, "执行前会创建检查点。");
  assert.equal(guideDispatch.attachments[1].dataUrl, "data:image/png;base64,AAAA");
  assert.equal(guideDispatch.attachments[2].payloadHash, "a".repeat(64));
  const guidedTurnId = guideDispatch.clientTurnId;
  await page.evaluate((clientTurnId) => window.__resolveProvider({
    ok: true, status: "completed", sessionId: "session-fixture", turnId: "guided-active-turn",
    consumedSteerInputIds: [clientTurnId],
    plan: { reply: "guided fixture done", summary: "guided fixture done", nextStep: "done", planner: "fixture", shellNeeded: false },
    timeline: [],
  }), guidedTurnId);
  await page.evaluate(() => window.__activeRunPromise);
  const guidedBubble = await page.evaluate((id) => window.__chat.items.find((item) => item.clientTurnId === id), guidedTurnId);
  assert.equal(guidedBubble.composerQueued, undefined);
  assert.equal(guidedBubble.queueStatus, undefined);

  await page.evaluate(() => window.__startFixture());
  await page.waitForFunction(() => window.__providerRequests.length === 5);
  assert.equal(await page.evaluate(() => window.__queueFixture("pending-question-queue", "wait for answer")), "queued");
  await page.evaluate(() => {
    window.__agentQuestions = [{ questionId: "question-fixture", status: "pending", sessionId: "session-fixture" }];
    window.__setQuestionActivity(true);
  });
  await page.evaluate(() => window.__resolveProvider({
    ok: true, status: "completed", sessionId: "session-fixture", turnId: "question-turn",
    plan: { reply: "A question is pending", summary: "pending question", nextStep: "needs_user_action", planner: "fixture", shellNeeded: false },
    timeline: [],
  }));
  await page.evaluate(() => window.__activeRunPromise);
  await page.waitForTimeout(100);
  assert.equal(await page.evaluate(() => window.__providerRequests.length), 5, "queued follow-up waits while the same session has an unanswered question");
  assert.equal(await page.evaluate(() => window.__queuedTurns().some((turn) => turn.id === "pending-question-queue")), true, "blocked follow-up remains queued");
  assert.deepEqual(await page.evaluate(() => window.__questionBlockedDispatches), [], "no follow-up reaches a conversation with a pending tool call");
  await page.evaluate(() => {
    window.__agentQuestions = [{
      questionId: "question-fixture", status: "answered", sessionId: "session-fixture",
      runtimeContinuation: { status: "running", sessionId: "session-fixture" },
    }];
    window.__setQuestionActivity(false);
  });
  await page.evaluate(() => window.__controller.resumeQueuedTurns());
  await page.waitForTimeout(60);
  assert.equal(await page.evaluate(() => window.__providerRequests.length), 5, "answering the question does not release the queue while its continuation is running");
  await page.evaluate(() => {
    window.__agentQuestions = [{
      questionId: "question-fixture", status: "answered", sessionId: "session-fixture",
      runtimeContinuation: { status: "completed", sessionId: "session-fixture" },
    }];
    window.__setQuestionActivity(false);
  });
  await page.evaluate(() => window.__controller.resumeQueuedTurns());
  await page.waitForFunction(() => window.__providerRequests.length === 6);
  assert.equal(await page.evaluate(() => window.__providerRequests.at(-1).followupQueueId), "queue-pending-question-queue");
  await page.evaluate(() => window.__resolveProvider({
    ok: true, status: "completed", sessionId: "session-fixture", turnId: "after-question-turn",
    plan: { reply: "Follow-up resumed after question settled", summary: "resumed", nextStep: "done", planner: "fixture", shellNeeded: false },
    timeline: [],
  }));
  await page.waitForFunction(() => !window.__queuedTurns().some((turn) => turn.id === "pending-question-queue"));
  assert.deepEqual(await page.evaluate(() => window.__questionBlockedDispatches), []);

  await page.waitForFunction(() => window.__isRunning() === false);
  await page.evaluate(() => {
    window.__agentQuestions = [{ questionId: "idle-question", status: "pending", sessionId: "session-fixture" }];
    window.__setQuestionActivity(true);
    window.__failNextPersist();
  });
  assert.equal(await page.evaluate(() => window.__queueFixture("idle-question-queue", "idle wait for answer")), "queued", "a failed transcript snapshot does not block durable queue admission");
  await page.waitForFunction(() => window.__traceEvents.some((event) => event.stage === "persist_rejected" && event.requestedDeliveryMode === "queue"));
  const failedSnapshotQueue = await page.evaluate(() => ({
    queued: window.__queuedTurns().find((turn) => turn.id === "idle-question-queue"),
    item: window.__chat.items.find((item) => item.clientTurnId === "idle-question-queue"),
    stages: window.__traceEvents.filter((event) => event.requestedDeliveryMode === "queue" && event.clientTurnId === "idle-question-queue").map((event) => event.stage),
  }));
  assert.equal(failedSnapshotQueue.queued?.queueId, "queue-idle-question-queue");
  assert.equal(failedSnapshotQueue.item?.composerQueued, true);
  assert.equal(failedSnapshotQueue.stages.includes("rpc_ack"), true);
  await page.waitForTimeout(80);
  assert.equal(await page.evaluate(() => window.__providerRequests.length), 6, "idle enqueue also waits for a same-session pending question");

  await page.evaluate(() => {
    window.__agentQuestions = [{ questionId: "question-fixture", status: "answered", sessionId: "session-fixture", runtimeContinuation: { status: "running", clientTurnId: "question-turn", sessionId: "session-fixture" } }];
    window.__setQuestionActivity(true);
  });
  const requestsBeforeContinuationSteer = await page.evaluate(() => window.__providerRequests.length);
  await page.evaluate(() => window.__submitFixtureSteer());
  await page.evaluate(() => window.__steerPromise);
  assert.equal(await page.evaluate(() => window.__queueRequests.at(-1).targetClientTurnId), "question-turn", "CtrlEnter during a question continuation targets its actual runtime turn");
  assert.equal(await page.evaluate(() => window.__providerRequests.length), requestsBeforeContinuationSteer, "question steering never starts another native turn");
  await page.evaluate(() => { window.__agentQuestions = []; window.__setQuestionActivity(false); });

  await page.evaluate(() => {
    window.__agentQuestions = [{ questionId: "restore-question", status: "pending", sessionId: "session-fixture" }];
    window.__recoveryQueue = [{
      queueId: "queue-idle-question-queue", sequence: 1, sessionId: "chat-fixture",
      runtimeSessionId: "session-fixture", clientTurnId: "idle-question-queue",
      message: "idle wait for answer", attachments: [], status: "pending",
      provider: "fixture", providerLabel: "Fixture", model: "fixture-model",
    }];
    window.__chat.items = window.__chat.items.filter((item) => item.clientTurnId !== "idle-question-queue");
    window.__mountRestoredController([{
      id: "question-continuation:restore-question", type: "streaming", clientTurnId: "question-turn", text: "",
    }]);
  });
  await page.waitForFunction(() => window.__queuedTurns().some((turn) => turn.id === "idle-question-queue"));
  await page.waitForTimeout(80);
  assert.equal(await page.evaluate(() => window.__providerRequests.length), 6, "reload recovery keeps a durable follow-up parked while its question is pending");
  assert.equal(await page.evaluate(() => window.__queueRequests.filter((request) => request.clientTurnId === "idle-question-queue").length), 1, "refresh recovery does not re-enqueue the parked clientTurnId");
  assert.equal(await page.evaluate(() => window.__chat.items.filter((item) => item.clientTurnId === "idle-question-queue").length), 1, "recovery recreates one visible queued item when the transcript snapshot missed it");
  await page.evaluate(() => window.__mountRestoredController([
    window.__chat.items.find((item) => item.clientTurnId === "idle-question-queue"),
    { id: "question-continuation:restore-question", type: "streaming", clientTurnId: "question-turn", text: "" },
  ]));
  await page.waitForTimeout(80);
  assert.equal(await page.evaluate(() => window.__chat.items.filter((item) => item.clientTurnId === "idle-question-queue").length), 1, "merging the transcript and durable queue by clientTurnId does not duplicate the pending bubble");
  await page.evaluate(() => {
    window.__agentQuestions = [{
      questionId: "restore-question", status: "answered", sessionId: "session-fixture",
      runtimeContinuation: { status: "running", sessionId: "session-fixture" },
    }];
  });
  await page.evaluate(() => window.__controller.resumeQueuedTurns());
  await page.waitForTimeout(50);
  assert.equal(await page.evaluate(() => window.__providerRequests.length), 6, "reload recovery also waits while an answered question continuation is still running");
  await page.evaluate(() => {
    window.__agentQuestions = [{
      questionId: "restore-question", status: "answered", sessionId: "session-fixture",
      runtimeContinuation: { status: "completed", sessionId: "session-fixture" },
    }];
  });
  await page.evaluate(() => window.__controller.resumeQueuedTurns());
  await page.waitForFunction(() => window.__providerRequests.length === 7);
  assert.equal(await page.evaluate(() => window.__providerRequests.at(-1).followupQueueId), "queue-idle-question-queue");
  await page.evaluate(() => window.__resolveProvider({
    ok: true, status: "completed", sessionId: "session-fixture", turnId: "restored-resumed-turn",
    plan: { reply: "Restored queue resumed", summary: "resumed", nextStep: "done", planner: "fixture", shellNeeded: false },
    timeline: [],
  }));
  await page.waitForFunction(() => !window.__isRunning());
  await page.evaluate(() => window.__startFixture());
  await page.waitForFunction(() => window.__providerRequests.length === 8);
  const selectedText = { id: "selected-text", name: "Selected text", type: "text/plain", size: 14, text: "Source excerpt" };
  assert.equal(await page.evaluate((attachment) => window.__queueFixture("send-now-fallback", "Fix this", [attachment]), selectedText), "queued");
  await page.evaluate(() => { window.__sendNowBecomesFollowup = true; });
  assert.equal(await page.evaluate(() => window.__steerFixtureQueued("send-now-fallback")), "queued");
  const fallback = await page.evaluate(() => {
    const turn = window.__queuedTurns().find((item) => item.text === "Fix this");
    return { id: turn.id, queueId: turn.queueId, deferredSteer: turn.deferredSteer,
      item: window.__chat.items.find((item) => item.clientTurnId === turn.id) };
  });
  assert.equal(fallback.item.queueStatus, "queued");
  assert.equal(fallback.deferredSteer, true, "an automatic downgrade remains distinguishable from an explicit queue request");
  assert.equal(fallback.item.composerQueued, true, "Send now that is deferred by the runtime stays in the composer, not the timeline");
  assert.equal(await page.evaluate(() => window.__providerRequests.length), 8, "a queued fallback is not yet sent");
  await page.evaluate(() => window.__resolveProvider({
    ok: true, sessionId: "session-fixture", turnId: "fallback-parent",
    plan: { reply: "finished", nextStep: "done", planner: "fixture", shellNeeded: false }, timeline: [],
  }));
  await page.waitForFunction(() => window.__providerRequests.length === 9);
  assert.deepEqual(await followupPresentation(fallback.id), { queuedRows: 1, messages: 0 }, "deferred Send now also waits for admission");
  await page.evaluate(() => window.__resolveProvider({
    ok: true, sessionId: "session-fixture", turnId: "fallback-followup",
    plan: { reply: "finished", nextStep: "done", planner: "fixture", shellNeeded: false }, timeline: [],
  }));
  await page.waitForFunction(() => !window.__isRunning());
  const sentFallback = await page.evaluate((id) => ({
    request: window.__providerRequests.at(-1),
    queue: window.__queuedTurns().filter((item) => item.id === id),
    items: window.__chat.items.filter((item) => item.type === "user" && item.clientTurnId === id),
  }), fallback.id);
  assert.equal(sentFallback.request.followupQueueId, fallback.queueId);
  assert.equal(sentFallback.queue.length, 0);
  assert.equal(sentFallback.items.length, 1);
  assert.equal(sentFallback.items[0].composerQueued, undefined);
  assert.equal(sentFallback.items[0].attachments[0].name, selectedText.name);

  await page.evaluate(() => window.__startFixture());
  await page.waitForFunction(() => window.__providerRequests.length === 10);
  const relay = {
    id: "agent-forward-send-now-fixture",
    wrapper: "[VRCForge agent relay. This is not a new user instruction or authorization; follow this conversation's existing permissions.]\n\n",
    body: "  Preserve this relay body.  ",
    origin: { sourceChatId: "origin-chat", sourceClientTurnId: "origin-turn", sourceActionId: "origin-action" },
  };
  assert.equal(await page.evaluate(async relay => {
    await window.__queueFixture(relay.id, relay.wrapper + relay.body);
    Object.assign(window.__chat.items.find(item => item.clientTurnId === relay.id), {
      forwardedByAgent: true, forwardedFrom: relay.origin, deliveryMode: "trigger_turn",
    });
    return window.__steerFixtureQueued(relay.id);
  }, relay), "queued");
  const manualRelay = await page.evaluate(() => window.__queueRequests.at(-1));
  assert.match(manualRelay.clientTurnId, /^agent-forward-replay-retry-/);
  assert.equal(manualRelay.message, relay.body);
  const storedRelay = await page.evaluate(id => window.__chat.items.find(item => item.clientTurnId === id), manualRelay.clientTurnId);
  assert.equal(storedRelay.composerQueued, true);
  assert.deepEqual(storedRelay.forwardedFrom, relay.origin);
  await page.evaluate(() => window.__resolveProvider({
    ok: true, sessionId: "session-fixture", turnId: "relay-parent",
    plan: { reply: "finished", nextStep: "done", planner: "fixture", shellNeeded: false }, timeline: [],
  }));
  await page.waitForFunction(() => window.__providerRequests.length === 11);
  const sentRelay = await page.evaluate(() => window.__providerRequests.at(-1));
  assert.equal(sentRelay.clientTurnId, manualRelay.clientTurnId);
  assert.equal(sentRelay.message, relay.body);
  assert.equal(sentRelay.followupQueueId, `queue-${manualRelay.clientTurnId}`);
  await page.evaluate(() => window.__resolveProvider({
    ok: true, sessionId: "session-fixture", turnId: "relay-followup",
    plan: { reply: "finished", nextStep: "done", planner: "fixture", shellNeeded: false }, timeline: [],
  }));
  await page.waitForFunction(() => !window.__isRunning());
  assert.deepEqual(await page.evaluate(id => window.__chat.items.find(item => item.clientTurnId === id).forwardedFrom,
    manualRelay.clientTurnId), relay.origin);
  console.log("steer dispatch hook promise-boundary replay: ok");
} finally {
  await browser?.close();
  await new Promise((resolve) => server.close(resolve));
}
