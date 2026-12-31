import assert from "node:assert/strict";
import { createServer } from "node:http";
import { build } from "esbuild";
import { createRequire } from "node:module";

const { chromium } = createRequire(import.meta.url)(
  process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright",
);
const apiStub = `
export const cancelAgentRunFollowup = async (_endpoint, queueId) => { window.__cancelCalls.push(queueId); if(window.__cancelFailure === "timed_out") throw window.__makeTimeoutError(); if(window.__cancelFailure) throw new Error("cancel transport failed"); return {ok:true,queueId,status:window.__cancelStatus||"cancelled"}; };
export const listAgentRunFollowups = async () => ({ ok: true, items: window.__recoveryQueue || window.__durableQueue || [] });
export const fetchAgentQuestions = async (_endpoint, params = {}) => ({
  ok: true,
  questions: window.__agentQuestions.filter((question) => !params.sessionId || question.sessionId === params.sessionId),
});

export const requestAgentRunCancel = (_endpoint, target) => new Promise((resolve) => {
  window.__stopCalls.push(target);
  window.__resolveStop = resolve;
});
export const requestChatTitle = async () => ({ title: "Fixture" });
export const sendAgentMessage = (_endpoint, message, _session, history, _agent, options) => new Promise((resolve, reject) => {
  window.__providerRequests.push({ message, history, followupQueueId: options?.followupQueueId, clientTurnId: options?.clientTurnId });
  if (window.__agentQuestions.some((question) => question.sessionId === _session && question.status === "pending")) {
    window.__questionBlockedDispatches.push(options?.followupQueueId || "direct");
    reject(new Error("409 native conversation has pending tool calls"));
    return;
  }
  window.__providerSignal = options?.signal;
  window.__resolveProvider = resolve;
  window.__providerStarted = true;
});
export const recordAgentRunQueued = async (endpoint, payload) => {
  window.__queueRequests.push(payload);
  if (window.__loseAdmission) throw window.__makeTimeoutError();
  if (window.__alreadyDelivered) return { ok: true, accepted: true, mode: "followup", status: "acked",
    queueId: "queue-" + payload.clientTurnId, sequence: 1 };
  if (window.__rejectSteer && payload.targetClientTurnId) return { ok: false, accepted: false, reason: "chat_mismatch" };
  if (window.__holdAdmission) await new Promise(resolve => { window.__admit = resolve; });
  window.__queueObserved = { sessionId: payload.sessionId, clientTurnId: payload.clientTurnId, targetClientTurnId: payload.targetClientTurnId };
  const result = payload.targetClientTurnId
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
import { ApiError } from "./src/lib/api/http";
import { useChatRunController } from "./src/features/chat/turns/use-chat-run-controller";
import { materializeLiveTurns } from "./src/lib/live-chat-turn";
import { useComposerDraft } from "./src/hooks/use-composer-draft";
import { submitComposerTurn } from "./src/features/chat/turns/submit-composer-turn";
import { useWithdrawnInputs } from "./src/features/chat/turns/use-withdrawn-inputs";
import { buildChatHistory } from "./src/lib/conversation-utils";

const chat = { id: "chat-fixture", sessionId: "session-fixture", items: [], title: "Existing chat" };
window.__makeTimeoutError = () => new ApiError("timed out",0,undefined,"runtime_transport_timeout","hardError");
let releasePersist;
let persistCalls = 0;
let failNextPersist = false;
const persist = () => {
  persistCalls += 1;
  if (failNextPersist) {
    failNextPersist = false;
    return Promise.reject(new Error("fixture chat snapshot save failed"));
  }
  if (persistCalls === 1) return new Promise((resolve) => { releasePersist = resolve; });
  return Promise.resolve();
};
function Harness({ initialItems = [] }) {
  const [chatState, setChatState] = useState([{ ...chat, items: initialItems }]);
  const draft = useComposerDraft(chat.id, "", true);
  const updateChat = (id, update) => {
    if (id !== chat.id) return;
    Object.assign(chat, update(materializeLiveTurns(chat)));
    setChatState([{ ...chat }]);
  };
  useWithdrawnInputs(chatState, "fixture", draft.returnQueuedDraft, updateChat, error => { throw error; });
  window.__draft = draft.read;
  window.__history = () => buildChatHistory(chat.items, key => key);
  const controller = useChatRunController({
    endpoint: "http://127.0.0.1:8757", runtimeConnected: true, sessionId: "session-fixture",
    activeRuntimeProjectPath: "", getChatById: (id) => id === chat.id ? chat : undefined,
    ensureActiveChat: () => chat.id,
    updateChat,
    appendToChat: (id, item) => { if (id === chat.id) chat.items = [...chat.items, item]; },
    touchChat: (value) => value,
    startRuntime: async () => "http://127.0.0.1:8757", refresh: async () => {},
    refreshRuntimeRuns: async () => {}, refreshBackgroundGoals: () => {},
    handleRuntimeSessionFailure: () => {}, setError: () => {},
    persistChatsNow: persist,
    reportChatSaveError: () => {},
    traceSteerDelivery: (event) => window.__traceEvents.push(event),
    chats: chatState,
  });
  window.__controller = controller;
  window.__submitQueueFromComposer = message => {
    draft.setInput(message);
    return submitComposerTurn({
      ownerChatId: chat.id, owner: chat, message, attachments: [], deliveryMode: "queue", provider: "fixture", model: "fixture",
    }, { submitTurn: controller.submitTurn, getChatById: () => chat,
      finishSubmission: draft.beginSubmission(), reportFailure: cause => { throw cause; } });
  };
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
window.__traceEvents = []; window.__cancelCalls=[]; window.__cancelFailure=false;
window.__providerStarted = false;
window.__providerRequests = [];
window.__stopCalls = [];
window.__agentQuestions = [];
window.__questionBlockedDispatches = [];
window.__queueObserved = null;
window.__queueRequests = [];
window.__durableQueue = [];
window.__activeRunPromise = null;
window.__steerPromise = null;
window.__startFixture = () => {
  window.__providerStarted = false;
  window.__activeRunPromise = window.__controller.submitTurn({
    id: "active-turn-fixture", text: "read-only active turn", attachments: [], provider: "fixture",
    providerLabel: "Fixture", model: "fixture", sessionId: "session-fixture", planMode: false,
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
window.__queueFixture = (id, text) => window.__controller.submitTurn({
  id, text, attachments: [], provider: "fixture", providerLabel: "Fixture", model: "fixture",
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
  await new Promise(r=>server.listen(0,"127.0.0.1",r));
  browser=await chromium.launch({headless:true,channel:"msedge"});const page=await browser.newPage();
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.waitForFunction(() => window.__controller);
  await page.evaluate(() => window.__startFixture());
  await page.waitForFunction(() => window.__providerStarted);
  await page.evaluate(() => {
    window.__loseAdmission = true;
    return window.__submitQueueFromComposer("Keep this one input.");
  });
  await page.waitForFunction(() => window.__controller.queued[0]?.queueStatus === "delivery_unverified");
  assert.equal(await page.evaluate(() => window.__draft().input), "", "an unconfirmed queued input must not create a second draft");
  const original = await page.evaluate(() => {
    const pending = window.__chat.items.filter(i => i.composerQueued);
    window.__mountRestoredController(pending);
    return pending[0].clientTurnId;
  });
  await page.waitForFunction(id => window.__controller.queued[0]?.id === id && !window.__controller.sending, original);
  await page.evaluate(() => window.__controller.resumeQueuedTurns());
  assert.equal(await page.evaluate(() => window.__queueRequests.length), 1, "restoring an unconfirmed message is not consent to resend");
  await page.evaluate(() => window.__controller.resumeQueuedTurns(true));
  assert.deepEqual(await page.evaluate(() => window.__queueRequests.map(entry => entry.clientTurnId)), [original, original]);
  assert.equal(await page.evaluate(() => window.__chat.items.filter(i => i.composerQueued).length), 1,
    "a second timeout retains one pending row outside sent history");
  await page.evaluate(async id => {
    window.__loseAdmission = false;
    window.__alreadyDelivered = true;
    await window.__controller.resumeQueuedTurns(true);
    window.__controller.applyFollowupReceipt({
      sessionId: "session-fixture", clientTurnId: id, startedAt: new Date().toISOString(), turnId: "done-after-timeout",
    });
  }, original);
  assert.deepEqual(await page.evaluate(id => ({
    history: window.__chat.items.filter(i => i.clientTurnId === id && !i.composerQueued).length,
    queue: window.__controller.queued.length, sends: window.__providerRequests.length,
  }), original), { history: 1, queue: 0, sends: 1 }, "a recovered receipt clears the uncertain row without a new run");
  await page.evaluate(() => localStorage.clear());
  await page.goto(`http://127.0.0.1:${server.address().port}`);await page.locator('#hook-mounted').waitFor({state:'attached'});
  await page.evaluate(()=>window.__startFixture());await page.waitForTimeout(40);await page.evaluate(()=>window.__releasePersist());
  await page.waitForFunction(()=>window.__providerRequests.length===1);
  await page.evaluate(()=>window.__queueFixture('cancel-failed','retain this message'));
  await page.evaluate(async()=>{window.__cancelFailure=true;await window.__controller.cancelQueuedTurns();});
  let queue=await page.evaluate(()=>window.__controller.queued);
  assert.equal(queue.length,1,'failed cancellation must retain visible pending message');
  assert.notEqual(queue[0].queueStatus,'cancelled');
  assert.equal(await page.evaluate(()=>window.__durableQueue.find(x=>x.clientTurnId==='cancel-failed').status),'pending');
  await page.evaluate(async()=>{window.__cancelFailure=false;window.__cancelStatus='claimed';await window.__controller.cancelQueuedTurns();});
  assert.equal(await page.evaluate(()=>window.__controller.queued.length),1,'claimed is not cancellation acknowledgement');
  await page.evaluate(async()=>{window.__cancelStatus='cancelled';await window.__controller.cancelQueuedTurns();});
  assert.equal(await page.evaluate(()=>window.__controller.queued.length),0,'confirmed cancellation removes only acknowledged message');
  assert.equal(await page.evaluate(()=>window.__providerRequests.length),1,'cancellation never dispatches another writer');
  await page.evaluate(()=>window.__queueFixture('remove-failed','retain remove message'));
  await page.evaluate(async()=>{window.__cancelFailure=true;await window.__removeFixtureQueued("remove-failed");});
  assert.deepEqual(await page.evaluate(()=>window.__controller.queued[0].queueActionError), {action:"remove",failure:"failed"}, 'remove failure is exposed on the retained pending row');
  await page.evaluate(async()=>{window.__cancelFailure="timed_out";await window.__removeFixtureQueued("remove-failed");});
  assert.deepEqual(await page.evaluate(()=>window.__controller.queued[0].queueActionError), {action:"remove",failure:"timed_out"}, 'remove timeout is distinguished from other failures');
  await page.evaluate(()=>{window.__cancelFailure=false;window.__cancelStatus='cancelled';});
  await page.evaluate(async()=>{await window.__controller.editQueuedTurn("remove-failed");});
  assert.equal(await page.evaluate(()=>window.__controller.queued.length),0,'confirmed edit cancellation removes the queued row for editing');
  await page.evaluate(()=>window.__queueFixture('edit-failed','retain edit message'));
  await page.evaluate(async()=>{window.__cancelFailure=true;await window.__controller.editQueuedTurn("edit-failed");});
  assert.deepEqual(await page.evaluate(()=>window.__controller.queued[0].queueActionError), {action:"edit",failure:"failed"}, 'edit failure retains the row and identifies the failed action');
  await page.evaluate(()=>window.__queueFixture('steer-failed','retain steer message'));
  await page.evaluate(async()=>{window.__rejectSteer=true;await window.__steerFixtureQueued("steer-failed");});
  assert.deepEqual(await page.evaluate(()=>window.__controller.queued.find(turn=>turn.id==='steer-failed').queueActionError), {action:"steer",failure:"failed"}, 'steer failure retains the row and identifies the failed action');
  const stoppedStream = await page.evaluate(() => {
    const runtime = window.__controller;
    const target = { sessionId: 'session-fixture', clientTurnId: 'active-turn-fixture' };
    runtime.applyRuntimeDelta({ ...target, textDelta: 'already visible' });
    runtime.stopCurrentRun();
    runtime.applyRuntimeDelta({ ...target, textDelta: 'late provider output', phase: 'running_tool' });
    runtime.stopCurrentRun();
    return {
      stream: window.__chat.items.find(item => item.type === 'streaming'),
      stopCalls: window.__stopCalls,
      responseChannelAborted: window.__providerSignal.aborted,
    };
  });
  assert.equal(stoppedStream.stream.text, 'already visible', 'Stop freezes the stream before the cancel endpoint replies');
  assert.equal(stoppedStream.stream.stopRequested, true, 'Stop replaces live model activity immediately');
  assert.deepEqual(stoppedStream.stopCalls, [{sessionId:'session-fixture',clientTurnId:'active-turn-fixture',reason:'user_stop'}]);
  assert.equal(stoppedStream.responseChannelAborted, false, 'authoritative terminal receipt can still settle the run');
  await page.evaluate(() => {
    window.__resolveStop({ok:true});
    window.__resolveProvider({ok:true,sessionId:'session-fixture',turnId:'fixture-stopped',clientTurnId:'active-turn-fixture',plan:{nextStep:'cancelled'}});
  });
  await page.waitForFunction(() => !window.__chat.items.some(item => item.type === 'streaming'));
  console.log('PASS failed and claimed cancel receipts preserve queue; confirmed cancel removes; no extra dispatch');
  await page.evaluate(() => localStorage.clear());
  await page.reload();
  await page.waitForFunction(() => window.__controller);
  await page.evaluate(() => window.__startFixture());
  await page.waitForFunction(() => window.__persistCalls() === 1);
  await page.evaluate(() => window.__releasePersist());
  await page.waitForFunction(() => window.__providerStarted);
  await page.evaluate(() => window.__queueFixture("one", "first distinct message"));
  await page.evaluate(() => {
    window.__holdAdmission = true;
    window.__inflight = window.__queueFixture("two", "second distinct message");
  });
  await page.waitForFunction(() => window.__admit !== undefined);
  await page.evaluate(() => window.__controller.stopCurrentRun());
  await page.waitForFunction(() => window.__draft().input === "first distinct message");
  await page.evaluate(() => {
    window.__resolveStop({ ok: true });
    window.__resolveProvider({ ok: true, status: "cancelled", sessionId: "session-fixture", turnId: "stopped",
      clientTurnId: "active-turn-fixture", plan: { nextStep: "cancelled", reply: "discard" } });
  });
  await page.waitForFunction(() => !window.__controller.isRunning());
  await page.evaluate(async () => { window.__admit(); await window.__inflight; });
  await page.waitForFunction(() => window.__draft().waiting?.length === 1);
  assert.deepEqual(await page.evaluate(() => ({
    first: window.__draft().input,
    rest: window.__draft().waiting.map(item => item.input),
    cancellations: window.__cancelCalls, pending: window.__controller.queued.length, sent: window.__providerRequests.length,
    history: window.__history(), stored: window.__chat.items.length,
  })), {
    first: "first distinct message", rest: ["second distinct message"],
    cancellations: ["queue-one", "queue-two"], pending: 0, sent: 1, history: [], stored: 0,
  });
  console.log("PASS Stop withdraws both queued and late-admitted messages, retaining them only as separate editable drafts");
  await page.evaluate(() => {
    window.__holdAdmission = false;
    window.__postStop = window.__controller.submitTurn({
      id: "new-after-stop", text: "Resume only the new work", attachments: [],
      provider: "fixture", model: "fixture", sessionId: "session-fixture",
    });
  });
  await page.waitForFunction(() => window.__providerRequests.length === 2);
  assert.equal(await page.evaluate(() => window.__providerRequests.at(-1).clientTurnId), "new-after-stop");
  await page.evaluate(() => {
    window.__resolveProvider({ ok: true, sessionId: "session-fixture", turnId: "new-run",
      clientTurnId: "new-after-stop", plan: { nextStep: "done" } });
    return window.__postStop;
  });
  await page.evaluate(() => localStorage.clear());
  await page.reload();
  await page.waitForFunction(() => window.__controller);
  await page.evaluate(() => window.__startFixture());
  await page.waitForFunction(() => window.__persistCalls() === 1);
  await page.evaluate(() => window.__releasePersist());
  await page.waitForFunction(() => window.__providerStarted);
  await page.evaluate(async () => {
    window.__submitFixtureSteer();
    await window.__steerPromise;
    window.__controller.stopCurrentRun();
    window.__resolveStop({ ok: true });
    window.__resolveProvider({ ok: true, status: "cancelled", sessionId: "session-fixture", turnId: "late-steer",
      clientTurnId: "active-turn-fixture", plan: { nextStep: "cancelled" },
      deferredSteerFollowups: [{ inputId: "console-steer-fixture", queueId: "paused-steer", sequence: 3, status: "paused" }] });
  });
  await page.waitForFunction(() => window.__draft().draftId === "console-steer-fixture");
  assert.deepEqual(await page.evaluate(() => window.__cancelCalls), ["paused-steer"]);
  assert.equal(await page.evaluate(() => window.__providerRequests.length), 1);
  console.log("PASS Stop restores an unconsumed steer reported only by the terminal receipt");
  await page.evaluate(() => localStorage.clear());
  await page.reload();
  await page.waitForFunction(() => window.__controller);
  await page.evaluate(() => {
    window.__recoveryQueue = [{
      clientTurnId: "delivered", sessionId: "chat-fixture", runtimeSessionId: "session-fixture",
      targetClientTurnId: "old-owner", queueId: "stale-snapshot", sequence: 1, status: "paused", steerNeedsConfirmation: true, message: "already consumed",
    }, {
      clientTurnId: "recovered", sessionId: "chat-fixture", runtimeSessionId: "session-fixture",
      targetClientTurnId: "old-owner", queueId: "paused-after-reload", sequence: 2, status: "paused", steerNeedsConfirmation: true, message: "recover only",
    }];
    window.__chat.items = [
      { id: "user-delivered", type: "user", clientTurnId: "delivered", text: "already consumed", queuedFrom: false },
      { id: "receipt", type: "agent", response: { clientTurnId: "old-owner", sessionId: "session-fixture",
        consumedSteerInputIds: ["delivered"], plan: { nextStep: "done" } } },
    ];
    window.__mountRestoredController(window.__chat.items);
  });
  await page.waitForFunction(() => window.__cancelCalls.includes("paused-after-reload") && window.__draft().input);
  assert.deepEqual(await page.evaluate(() => window.__cancelCalls), ["paused-after-reload"]);
  assert.equal(await page.evaluate(() => window.__draft().input), "recover only");
  assert.deepEqual(await page.evaluate(() => window.__chat.items.map(item => item.id)), ["user-delivered", "receipt"]);
  assert.equal(await page.evaluate(() => window.__providerRequests.length), 0);
  console.log("PASS reload recovers only the unconsumed paused steer and keeps confirmed messages in history");
  await page.reload();
  await page.waitForFunction(() => window.__controller);
  await page.evaluate(() => window.__startFixture());
  await page.waitForFunction(() => window.__providerStarted);
  const order = ["turn-123-f3", "turn-123-a1", "turn-123-b5"];
  await page.evaluate(ids => {
    window.__loseAdmission = true;
    return Promise.all(ids.map(id => window.__queueFixture(id, id)));
  }, order);
  assert.deepEqual(await page.evaluate(() => window.__controller.queued.map(t => t.id)), order,
    "messages lacking a durable sequence retain submission order, regardless of random ID suffix");
  assert.deepEqual(await page.evaluate(() => window.__queueRequests.map(t => t.clientTurnId)), [order[0]],
    "later queue admissions cannot get ahead of a missing acknowledgement");
  await page.evaluate(() => window.__mountRestoredController(window.__chat.items.filter(i => i.composerQueued)));
  await page.waitForFunction(() => !window.__controller.sending && window.__controller.queued.length === 3);
  assert.deepEqual(await page.evaluate(() => window.__controller.queued.map(t => t.id)), order);
  await page.evaluate(() => { window.__loseAdmission = false; return window.__controller.resumeQueuedTurns(true); });
  for (const [index, id] of order.entries()) {
    await page.waitForFunction(n => window.__providerRequests.length === n + 2, index);
    assert.deepEqual(await page.evaluate(() => window.__providerRequests.at(-1)).then(r => [r.clientTurnId, r.followupQueueId]),
      [id, "queue-" + id], "a later message must acquire its own queue ID only after its predecessor");
    await page.evaluate(clientTurnId => window.__resolveProvider({
      ok: true, sessionId: "session-fixture", turnId: "run-" + clientTurnId,
      clientTurnId, startedAt: new Date().toISOString(), plan: { nextStep: "done" },
    }), id);
  }
  await page.waitForFunction(() => !window.__controller.sending && window.__controller.queued.length === 0);
  assert.deepEqual(await page.evaluate(() => window.__queueRequests.map(t => t.clientTurnId)), [order[0], ...order]);
} finally {await browser?.close();await new Promise(r=>server.close(r));}
