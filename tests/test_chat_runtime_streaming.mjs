import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { createStartupBrowserFixture } from "./test_startup_splash_browser.mjs";
import { en, openWorkspace } from "./test_sidebar_project_navigation_ui.mjs";
import { resolve } from "node:path";
const {
  applyAgentRuntimeDeltaToStreamingItem,
  elapsedSecondsSince,
  elapsedSecondsFromTimeline,
  finalizeCancelledStreamingTurn,
  providerWaitingWindow,
  buildTimelinePresentation, materializeRuntimeTimeline, runtimeContinuationDeliveryState,
} = await loadStreaming();
import { build } from "esbuild";

async function loadStreaming() {
  const bundle = await build({
    stdin: {
      contents: 'export * from "./src/lib/chat-streaming"; export { buildTimelinePresentation, materializeRuntimeTimeline } from "./src/lib/chat-timeline-presentation"; export { runtimeContinuationDeliveryState } from "./src/hooks/use-runtime-turn-continuation";',
      resolveDir: resolve(import.meta.dirname, ".."),
    },
    format: "esm", platform: "node", bundle: true, write: false,
  });
  return import("data:text/javascript;base64," + Buffer.from(bundle.outputFiles[0].contents).toString("base64"));
}

const startedAt = "2026-08-14T00:00:00.000Z";
const startedMs = Date.parse(startedAt);
assert.equal(elapsedSecondsSince(startedAt, startedMs + 1_499), 1, "running elapsed time advances from the local turn start");
assert.equal(elapsedSecondsSince(startedAt, startedMs + 2_501), 3, "running elapsed time uses the real wall clock");
assert.equal(elapsedSecondsFromTimeline([{ timestamp: startedAt }]), undefined, "one runtime event cannot prove a duration");
assert.equal(elapsedSecondsFromTimeline([{ timestamp: startedAt }, { timestamp: startedAt }]), undefined, "same-time runtime events cannot prove a duration");
assert.equal(elapsedSecondsFromTimeline([{ timestamp: startedAt }, { timestamp: "2026-08-14T00:00:02.000Z" }]), 2, "runtime event timestamps provide the durable duration");

const foregroundReplay = {
  schema: "vrcforge.runtime_turn_event.v1",
  continuationSource: "foreground_completed",
  sessionId: "session-replay",
  turnId: "turn-replay",
  clientTurnId: "client-replay",
  plan: { reply: "recovered" },
};
assert.equal(runtimeContinuationDeliveryState(foregroundReplay, [
  { id: "live", type: "streaming", clientTurnId: "client-replay", text: "partial" },
]), "defer", "bootstrap replay must wait for an in-flight foreground HTTP turn");
assert.equal(runtimeContinuationDeliveryState(foregroundReplay, [
  { id: "cancelled", type: "agent", response: { clientTurnId: "client-replay", turnId: "turn-replay", status: "cancelled", plan: { reply: "cancelled" } } },
]), "replace-failed", "a cancelled durable placeholder must not block the recovered completion");
assert.equal(runtimeContinuationDeliveryState(foregroundReplay, [
  { id: "done", type: "agent", response: { clientTurnId: "client-replay", turnId: "turn-replay", status: "completed", plan: { reply: "done" } } },
]), "stored", "a durable successful completion must remain exactly once");

const base = {
  id: "stream-client-live",
  type: "streaming",
  clientTurnId: "client-live",
  text: "",
  phase: "preparing",
};
const waiting = applyAgentRuntimeDeltaToStreamingItem(base, {
  type: "agentRuntimeDelta",
  clientTurnId: "client-live",
  phase: "waiting_for_model",
}, startedAt);
assert.equal(waiting.providerLastActivityAt, startedAt);

const activityAt = "2026-08-14T00:01:30.000Z";
const activity = applyAgentRuntimeDeltaToStreamingItem(waiting, {
  type: "agentRuntimeDelta",
  clientTurnId: "client-live",
  phase: "waiting_for_model",
  activity: true,
}, activityAt);
assert.equal(activity.providerLastActivityAt, activityAt, "reasoning activity resets the idle watchdog");
const providerEventAt = "2026-08-14T00:01:30.500Z";
const providerEvent = applyAgentRuntimeDeltaToStreamingItem(activity, {
  type: "agentRuntimeDelta",
  clientTurnId: "client-live",
  activity: true,
}, providerEventAt);
assert.equal(providerEvent.providerLastActivityAt, providerEventAt, "an activity-only Provider event also clears reconnect progress");
const retrying = applyAgentRuntimeDeltaToStreamingItem(activity, {
  type: "agentRuntimeDelta", clientTurnId: "client-live", phase: "waiting_for_model",
  providerRetry: { attempt: 1, max: 5, reason: "connection" },
}, providerEventAt);
assert.deepEqual(retrying.providerRetry, { attempt: 1, max: 5, reason: "connection" }, "reconnect UI uses the real retry event");
const resumed = applyAgentRuntimeDeltaToStreamingItem(retrying, {
  type: "agentRuntimeDelta", clientTurnId: "client-live", phase: "waiting_for_model", activity: true,
}, providerEventAt);
assert.equal(resumed.providerRetry, undefined, "provider activity clears the retry banner and resets the wait clock");
const noFakeRetry = applyAgentRuntimeDeltaToStreamingItem(activity, {
  type: "agentRuntimeDelta", clientTurnId: "client-live", phase: "waiting_for_model",
}, providerEventAt);
assert.equal(noFakeRetry.providerRetry, undefined, "idle time alone never invents a retry attempt");
assert.equal(providerWaitingWindow(activityAt, Date.parse(activityAt) + 59_999), undefined);
assert.equal(providerWaitingWindow(activityAt, Date.parse(activityAt) + 60_000), 1);
assert.equal(providerWaitingWindow(activityAt, Date.parse(activityAt) + 300_000), 5);

const toolCall = {
  id: "timeline-turn-live-4",
  sequence: 4,
  timestamp: "2026-08-14T00:01:31.000Z",
  kind: "tool_call",
  payload: { actionId: "action-live", tool: "vrcforge_list_directory", status: "started" },
};
const batchCall = { ...toolCall, payload: { ...toolCall.payload, batchActionId: "group" } };
const inBatch = applyAgentRuntimeDeltaToStreamingItem(providerEvent, { turnSeq: 7, timelineEvent: batchCall }, toolCall.timestamp);
assert.equal(inBatch.runningTool, "call_batch");
assert.equal(inBatch.timeline.find(event => event.id === batchCall.id).payload.batchActionId, "group");
assert.equal(materializeRuntimeTimeline({ plan: {}, timeline: [batchCall] })[0].payload.batchActionId, "group");
for (const kind of ["tool_call", "command", "file_edit"]) {
  const started = applyAgentRuntimeDeltaToStreamingItem(providerEvent, {
    turnSeq: 7, timelineEvent: { ...toolCall, kind },
  }, toolCall.timestamp);
  assert.equal(started.phase, "running_tool");
  assert.equal(started.providerLastActivityAt, undefined);
  for (const late of [{ phase: "waiting_for_model", activity: true }, { turnSeq: 6, phase: "preparing" }]) {
    assert.equal(applyAgentRuntimeDeltaToStreamingItem(started, late, "2026-08-14T00:02:46.000Z"), started);
  }
}
const running = applyAgentRuntimeDeltaToStreamingItem(providerEvent, {
  type: "agentRuntimeDelta",
  clientTurnId: "client-live",
  phase: "running_tool",
  timelineEvent: toolCall,
}, "2026-08-14T00:01:31.000Z");
assert.equal(running.providerLastActivityAt, undefined, "tool execution clears the current Provider idle display");
assert.equal(running.timeline.length, 3);

const repeated = applyAgentRuntimeDeltaToStreamingItem(running, {
  type: "agentRuntimeDelta",
  clientTurnId: "client-live",
  timelineEvent: { ...toolCall, payload: { ...toolCall.payload, status: "dispatched" } },
}, "2026-08-14T00:01:31.500Z");
assert.equal(repeated.timeline.filter((event) => event.id === toolCall.id).length, 1, "one live event id owns one row");
assert.equal(repeated.timeline.find((event) => event.id === toolCall.id).payload.status, "dispatched");

const completed = applyAgentRuntimeDeltaToStreamingItem(repeated, {
  type: "agentRuntimeDelta",
  clientTurnId: "client-live",
  timelineEvent: {
    id: "timeline-turn-live-5",
    sequence: 5,
    timestamp: "2026-08-14T00:01:32.000Z",
    kind: "tool_result",
    payload: { actionId: "action-live", tool: "vrcforge_list_directory", status: "ok", summary: "listed" },
  },
}, "2026-08-14T00:01:32.000Z");
const archivedCall = { ...toolCall, payload: { ...toolCall.payload, startedAt: providerEventAt } };
assert.equal(materializeRuntimeTimeline({ plan: {}, timeline: [archivedCall] })[0].payload.startedAt, providerEventAt);
const newOccurrence = { ...toolCall, sequence: 6, id: "new-occurrence", timestamp: "2026-08-14T00:01:34.000Z" };
const sameTool = applyAgentRuntimeDeltaToStreamingItem(completed, { turnSeq: 8, timelineEvent: newOccurrence });
assert.equal(sameTool.phaseStartedAt, newOccurrence.timestamp);
const sameOccurrence = applyAgentRuntimeDeltaToStreamingItem(sameTool, { turnSeq: 9, timelineEvent: newOccurrence });
assert.equal(sameOccurrence.phaseStartedAt, newOccurrence.timestamp);
const secondCall = { ...toolCall, sequence: 6, id: "different", timestamp: "2026-08-14T00:01:33.000Z",
  payload: { tool: "other_tool", status: "prepared" } };
const secondTool = applyAgentRuntimeDeltaToStreamingItem(completed, { timelineEvent: secondCall });
assert.equal(secondTool.phaseStartedAt, secondCall.timestamp);
const samePoll = applyAgentRuntimeDeltaToStreamingItem(secondTool, { phase: "running_tool", runningTool: "other_tool" });
assert.equal(samePoll.phaseStartedAt, secondCall.timestamp);
assert.equal(completed.runningTool, undefined);
const livePresentation = buildTimelinePresentation(completed.timeline);
const liveToolBatch = livePresentation.entries.find((entry) => entry.type === "batch" && entry.kind === "tool");
assert.equal(liveToolBatch.invocations.length, 1, "live call/result pair must update one invocation row by actionId");
assert.equal(liveToolBatch.invocations[0].status, "ok");

const facts = [
  ["a", "tool_call", { actionId: "same", targetLabel: "A", projectLabel: "Workspace", status: "started" }],
  ["b", "tool_call", { actionId: "same", targetLabel: "B", status: "started" }],
  ["b1", "tool_result", { actionId: "same", callEventId: "b", status: "running" }],
  ["b2", "tool_result", { actionId: "same", callEventId: "b", status: "partial" }],
  ["a1", "tool_result", { actionId: "same", callEventId: "a", status: "ok" }],
  ["c", "tool_result", { actionId: "probe", status: "not_executed" }],
  ["d", "tool_result", { actionId: "fixed", status: "ok", correctionForActionId: "probe" }],
  ["e", "phase", { actionId: "retry", phase: "provider_retry", status: "retrying", summary: "1", label: "connection" }],
  ["f", "phase", { actionId: "retry", phase: "provider_retry", status: "recovered" }],
].map(([id, kind, payload], sequence) => ({ id, kind, payload, timestamp: startedAt, sequence }));
const liveFacts = facts.reduce((item, timelineEvent) => applyAgentRuntimeDeltaToStreamingItem(item, {
  type: "agentRuntimeDelta", clientTurnId: "client-live", timelineEvent,
}, startedAt), { ...running, timeline: [] });
const project = events => buildTimelinePresentation(events).entries.flatMap(entry => entry.invocations || []);
const projected = project(liveFacts.timeline);
assert.deepEqual(projected, project(materializeRuntimeTimeline({ timeline: JSON.parse(JSON.stringify(facts)), plan: {} })));
assert.deepEqual(projected.map(row => row.status), ["ok", "partial", "not_executed", "ok", "recovered"]);
assert.deepEqual(projected.slice(0, 2).map(row => row.targetLabel), ["A", "B"]);
assert.equal(projected[0].projectLabel, "Workspace");
assert.equal(projected[1].recoveredBy, undefined, "an unrelated success never resolves a partial operation");
assert.equal(projected[2].recoveredBy, "d");
assert.deepEqual(projected[4].attempts, ["1 · connection"]);

const received = applyAgentRuntimeDeltaToStreamingItem(completed, {
  reasoningDelta: { itemId: "p", regime: "raw", delta: "sensitive live fragment" },
});
const safePart = { id: "r", kind: "reasoning", sequence: 92, timestamp: startedAt,
  payload: { regime: "raw", itemId: "p", summary: "redacted fragment", durationMs: 2500, status: "cancelled" } };
const stopped = finalizeCancelledStreamingTurn(applyAgentRuntimeDeltaToStreamingItem(received, {
  timelineEvent: safePart,
}), { cancelledText: "Stopped", elapsedSeconds: 3 });
assert.doesNotMatch(JSON.stringify(stopped), /sensitive live fragment/);
assert.equal(stopped.response.reasoning, undefined);
assert.deepEqual(materializeRuntimeTimeline({timeline: stopped.timeline, plan:{}}).filter(e => e.kind === "reasoning"), [safePart]);

const cancelled = finalizeCancelledStreamingTurn(completed, {
  sessionId: "session-live",
  cancelledText: "Request cancelled.",
  elapsedSeconds: 367,
  completedAt: "2026-08-14T00:07:37.000Z",
});
assert.equal(cancelled.type, "agent", "Stop must settle the transient card into a durable Agent turn");
assert.equal(cancelled.response.status, "cancelled");
assert.equal(cancelled.response.plan.nextStep, "cancelled");
assert.equal(cancelled.elapsedSeconds, 367, "the stopped turn keeps one whole-turn elapsed duration");
assert.equal(cancelled.timeline.length, completed.timeline.length, "local abort does not invent a terminal runtime timeline timestamp");
assert.equal(cancelled.completedAt, "2026-08-14T00:07:37.000Z", "a supplied backend terminal timestamp is retained");
assert.equal(cancelled.response.steps, undefined, "Stop must not resurrect legacy duplicate steps");
assert.equal(cancelled.response.reasoning, undefined, "Stop must not persist partial CoT text");
const cancelledPresentation = buildTimelinePresentation(cancelled.timeline, cancelled.elapsedSeconds);
const cancelledToolBatch = cancelledPresentation.entries.find((entry) => entry.type === "batch" && entry.kind === "tool");
assert.equal(cancelledToolBatch.invocations.length, 1, "Stop must retain the live call/result as one invocation");
assert.equal(cancelledToolBatch.invocations[0].status, "ok");
assert.equal(cancelledPresentation.entries.filter((entry) => entry.type === "assistant").length, 0, "local abort is not inserted as a timestamped runtime event");
assert.equal(cancelled.response.plan.summary, "Request cancelled.");
assert.equal(cancelled.response.plan.reply, "", "Stop without public dialogue preserves only the status summary");

const partialStream = applyAgentRuntimeDeltaToStreamingItem(completed, {
  type: "agentRuntimeDelta",
  clientTurnId: "client-live",
  phase: "receiving_response",
  textDelta: '{"action":"reply","reply": "已定位到调参块，准备写入新的数值',
});
const cancelledWithPartial = finalizeCancelledStreamingTurn(partialStream, {
  sessionId: "session-live",
  cancelledText: "Request cancelled.",
  elapsedSeconds: 12,
});
assert.equal(cancelledWithPartial.response.plan.summary, "Request cancelled.", "the cancellation marker stays in summary");
assert.equal(cancelledWithPartial.response.plan.reply, "已定位到调参块，准备写入新的数值",
  "partial model dialogue already streamed must survive Stop instead of being discarded");
const partialFromPlainStream = finalizeCancelledStreamingTurn(
  applyAgentRuntimeDeltaToStreamingItem(completed, {
    type: "agentRuntimeDelta", clientTurnId: "client-live", phase: "receiving_response", textDelta: "纯文本协议的部分回复",
  }),
  { sessionId: "session-live", cancelledText: "Request cancelled.", elapsedSeconds: 5 },
);
assert.equal(partialFromPlainStream.response.plan.reply, "纯文本协议的部分回复");
const partialFromBrokenJson = finalizeCancelledStreamingTurn(
  applyAgentRuntimeDeltaToStreamingItem(completed, {
    type: "agentRuntimeDelta", clientTurnId: "client-live", phase: "receiving_response", textDelta: '{"summary": "wor',
  }),
  { sessionId: "session-live", cancelledText: "Request cancelled.", elapsedSeconds: 5 },
);
assert.equal(partialFromBrokenJson.response.plan.reply, "", "an internal planner summary is never partial public dialogue");

const nextCallAt = "2026-08-14T00:01:40.000Z";
const nextWaiting = applyAgentRuntimeDeltaToStreamingItem(completed, {
  type: "agentRuntimeDelta",
  clientTurnId: "client-live",
  phase: "waiting_for_model",
}, nextCallAt);
assert.equal(nextWaiting.providerLastActivityAt, nextCallAt, "the next Provider call owns a fresh idle clock");

// A format correction is another Provider call in the same runtime turn.
// Its done event does not finish the turn; the next call's waiting boundary
// discards the invalid draft before any pure-content deltas arrive.
let correctedStream = applyAgentRuntimeDeltaToStreamingItem(base, {
  type: "agentRuntimeDelta", clientTurnId: "client-live", phase: "receiving_response", textDelta: "invalid draft",
});
correctedStream = applyAgentRuntimeDeltaToStreamingItem(correctedStream, {
  type: "agentRuntimeDelta", clientTurnId: "client-live", done: true,
});
assert.equal(correctedStream.text, "invalid draft", "done keeps its existing nonterminal semantics");
correctedStream = applyAgentRuntimeDeltaToStreamingItem(correctedStream, {
  type: "agentRuntimeDelta", clientTurnId: "client-live", phase: "waiting_for_model",
});
assert.equal(correctedStream.text, "", "retry clears the previous draft even if it later fails or is cancelled");
correctedStream = applyAgentRuntimeDeltaToStreamingItem(correctedStream, {
  type: "agentRuntimeDelta", clientTurnId: "client-live", phase: "receiving_response", textDelta: "corrected\nreply",
});
assert.equal(correctedStream.text, "corrected\nreply", "a second pure-content response never appends the invalid draft");

const require = createRequire(import.meta.url);
for (const locale of ["en-US", "ja-JP", "zh-CN", "zh-TW"]) {
  const messages = require(`../src/locales/${locale}.json`);
  assert.equal(typeof messages.chat.runtimePhase.reconnecting, "string", `${locale} must localize the bounded reconnect status`);
  assert.match(messages.chat.runtimePhase.reconnecting, /\{\{attempt\}\}/);
  assert.match(messages.chat.runtimePhase.reconnecting, /\{\{max\}\}/);
  assert.equal(typeof messages.chat.runtimePhase.reconnectingDetail, "string", `${locale} must localize safe reconnect detail`);
  assert.equal(typeof messages.chat.runtimePhase.reconnectingRetry, "string", `${locale} must localize terminal reconnect next step`);
  assert.equal(typeof messages.chat.runtimePhase.waitingForModelProgress, "string", `${locale} must localize time-only waiting progress`);
  assert.equal(typeof messages.chat.runtimePhase.waitingForModelTimeout, "string", `${locale} must clarify time-only timeout is not a retry`);
  assert.equal(typeof messages.chat.providerResponseTimedOut, "string", `${locale} must explain that timeout needs a manual retry`);
}

assert.equal(cancelled.type, "agent");
assert.equal(cancelled.response.status, "cancelled");

// Run the production App and its turn controller. Tauri's event mock delivers
// the same native deltas as the desktop without connecting to a backend.
const native = await build({
  stdin: { resolveDir: resolve(import.meta.dirname, ".."), contents: `
    import { mockIPC, mockWindows, mockConvertFileSrc } from "@tauri-apps/api/mocks";
    import { emit } from "@tauri-apps/api/event";
    mockWindows("main");
    mockConvertFileSrc("windows");
    window.turns = [];
    window.saved = [];
    window.deliver = delta => {
      const { sessionId, clientTurnId } = window.turns.at(-1);
      return emit("vrcforge-backend-event", { type: "agentRuntimeDelta", sessionId, clientTurnId,
        turnId: "runtime-" + clientTurnId, ...delta });
    };
    mockIPC(async (command, args) => {
      const request = args?.request;
      if (command === "start_backend") return { started: true, mode: "attached", endpoint: "http://127.0.0.1:0" };
      if (command === "fetch_app_bootstrap") return {
        ok: true, app: { name: "VRCForge" }, health: { ok: true, components: {}, projects: { projects: [] } },
        permission: { pending: [] }, approvals: [], apiConfig: { provider: "custom", model: "fixture-model", configured: true },
      };
      if (command === "send_agent_message") {
        window.turns.push(request);
        return new Promise(resolve => { window.finish = response => resolve({
          sessionId: request.sessionId, clientTurnId: request.clientTurnId, turnId: "runtime-" + request.clientTurnId, ...response,
        }); });
      }
      if (command === "request_agent_run_cancel") {
        window.cancelledTurn = request;
        return { ok: true, status: "cancel_requested", dispatchStopped: true,
          sessionId: request.sessionId, turnId: request.turnId, clientTurnId: request.clientTurnId,
          unityWriteMayHaveExecuted: false, waitingForStep: false };
      }
      if (command === "save_chat_record") {
        const { chatId, chat, chatPatch } = request.body;
        window.saved.push(...(chat?.items ?? Object.values(chatPatch?.newItems || {})));
        return { ok: true, chatDigests: { [chatId]: "b".repeat(64) }, chatMetadataShapes: { [chatId]: { id: true } } };
      }
      if (command === "fetch_runtime_continuations" || command === "take_pending_vsk_paths" || command === "plugin:deep-link|get_current") return [];
      return { ok: true, chats: [], entries: [], chatDigests: {}, chatMetadataShapes: {}, pendingChatIds: [],
        items: [], sources: [], questions: [], runs: [], tasks: [], skills: [], actions: [], settings: {} };
    }, { shouldMockEvents: true });
  ` }, bundle: true, write: false, format: "iife", platform: "browser",
});
const fixture = await createStartupBrowserFixture();
try {
  const { page, composer, errors } = await openWorkspace(fixture.openStartup, {
    beforeNavigate: tab => tab.addInitScript({ content: native.outputFiles[0].text }),
  });
  await composer.waitFor();
  const pane = page.locator("[data-chat-history-scroll]");
  const activity = pane.locator("[data-chat-current-activity]");
  const phase = en.chat.runtimePhase;
  const start = Date.now();
  await page.clock.install({ time: new Date(start) });
  await page.evaluate(() => {
    const schedule = window.setInterval, cancel = window.clearInterval;
    window.tickHandles = new Set();
    window.setInterval = (callback, delay, ...args) => {
      const handle = schedule(callback, delay, ...args);
      if (delay === 1000) window.tickHandles.add(handle);
      return handle;
    };
    window.clearInterval = handle => { window.tickHandles.delete(handle); cancel(handle); };
  });
  await composer.fill("Check a quiet model request");
  await composer.press("Enter");
  await page.waitForFunction(() => window.turns.length === 1);
  await page.clock.pauseAt(new Date((await page.evaluate(() => Date.now())) + 2000));
  const deliver = async delta => {
    await page.evaluate(value => window.deliver(value), delta);
    await page.clock.runFor(100);
  };
  await deliver({ phase: "waiting_for_model", providerRequestStarted: true, providerRequestIndex: 1, activity: true });
  await activity.getByText(phase.thinking, { exact: true }).waitFor();
  await page.clock.fastForward(61000);
  await activity.getByText(phase.waitingForModelProgress, { exact: true }).waitFor();
  await deliver({ activity: true });
  await activity.getByText(phase.thinking, { exact: true }).waitFor();
  assert.equal(await activity.locator("details").count(), 0, "activity alone resets idle time without a fake retry");

  await deliver({ phase: "waiting_for_model", providerRetry: { attempt: 2, max: 5 } });
  const summary = activity.locator("summary");
  await summary.getByText(phase.reconnecting.replace("{{attempt}}", "2").replace("{{max}}", "5"), { exact: true }).waitFor();
  const elapsed = summary.locator("[data-chat-phase-elapsed]");
  const before = await elapsed.innerText();
  await page.clock.fastForward(2000);
  assert.notEqual(await elapsed.innerText(), before);
  const detail = activity.locator("details p");
  assert.equal(await detail.isVisible(), false);
  const arrow = summary.locator("svg");
  const orientation = await arrow.evaluate(icon => getComputedStyle(icon).transform);
  await summary.click();
  await page.clock.runFor(300);
  await activity.getByText(phase.reconnectingDetail, { exact: true }).waitFor();
  assert.notEqual(await arrow.evaluate(icon => getComputedStyle(icon).transform), orientation);
  await deliver({ phase: "waiting_for_model", providerRetry: { attempt: 5, max: 5, terminal: "NO_MORE_RETRY" } });
  await activity.getByText(phase.reconnectingRetry, { exact: true }).waitFor();

  const text = "A single public progress message";
  const event = { id: "update", kind: "assistant", sequence: 1, timestamp: new Date(start).toISOString(),
    payload: { messageId: "message", phase: "commentary", authorRole: "model", summary: text, status: "done" } };
  await deliver({ phase: "receiving_response", textDelta: text });
  await pane.locator("[data-chat-live-reply]").getByText(text, { exact: true }).waitFor();
  await deliver({ timelineEvent: event });
  await pane.locator("[data-chat-live-reply]").waitFor({ state: "detached" });
  assert.equal(await pane.getByText(text, { exact: true }).count(), 1);
  assert.ok(await page.evaluate(() => window.tickHandles.size > 0));
  await page.clock.resume();
  await page.evaluate(event => window.finish({ ok: false, status: "failed",
    plan: { nextStep: "failed", reply: "Original timeout reply", plannerFailure: { code: "provider_timeout", phase: "post_tool", retryable: true } },
    timeline: [event],
  }), event);
  await pane.getByText(en.chat.runtimeTerminal.providerTimeoutStatus, { exact: true }).waitFor();
  assert.ok((await pane.innerText()).includes(en.chat.providerResponseTimedOut));
  await page.waitForFunction(() => window.saved.some(item => item.type === "agent"));
  const durable = await page.evaluate(() => window.saved.find(item => item.type === "agent"));
  assert.equal(durable.response.plan.reply, "Original timeout reply");
  assert.equal(durable.timeline.find(item => item.id === event.id).payload.summary, text);
  assert.equal(JSON.stringify(durable).includes(en.chat.providerResponseTimedOut), false, "localized notices stay out of saved history");
  await page.waitForFunction(() => window.tickHandles.size === 0);

  await composer.fill("Stop this request");
  await composer.press("Enter");
  await page.waitForFunction(() => window.turns.length === 2);
  await page.evaluate(() => window.deliver({ phase: "waiting_for_model", providerRetry: { attempt: 1, max: 5 } }));
  await summary.waitFor();
  const withdrawn = pane.getByText("Stop this request", { exact: true });
  await withdrawn.waitFor();
  await page.locator("[data-composer-stop]").click();
  await page.waitForFunction(() => window.cancelledTurn?.clientTurnId === window.turns[1].clientTurnId);
  await summary.waitFor({ state: "detached" });
  const liveCards = pane.locator("[data-conversation-streaming-turn]");
  await liveCards.waitFor({ state: "detached" });
  await withdrawn.waitFor({ state: "detached" });
  await page.waitForFunction(() => window.tickHandles.size === 0);
  await page.evaluate(() => window.deliver({ textDelta: "Discarded after Stop", phase: "receiving_response" }));
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  assert.equal(await pane.getByText("Discarded after Stop").count(), 0, "a stopped request cannot be reclaimed as an external stream");
  assert.equal(await liveCards.count(), 0);

  await composer.fill("A new request after Stop");
  await composer.press("Enter");
  await page.waitForFunction(() => window.turns.length === 3);
  const [stoppedTurn, freshTurn] = await page.evaluate(() => window.turns.slice(1));
  assert.equal(freshTurn.sessionId, stoppedTurn.sessionId);
  assert.notEqual(freshTurn.clientTurnId, stoppedTurn.clientTurnId);
  assert.equal(freshTurn.message, "A new request after Stop");
  await page.evaluate(() => window.deliver({ phase: "receiving_response", textDelta: "Fresh stream" }));
  await pane.locator("[data-chat-live-reply]").getByText("Fresh stream", { exact: true }).waitFor();
  await page.evaluate(() => window.finish({ ok: true, status: "completed",
    plan: { nextStep: "done", reply: "Fresh answer" },
    timeline: [{ id: "answer", kind: "assistant", sequence: 1, timestamp: new Date().toISOString(),
      payload: { messageId: "fresh", phase: "final_answer", authorRole: "model", summary: "Fresh answer", status: "done" } }],
  }));
  await liveCards.waitFor({ state: "detached" });
  await pane.getByText("Fresh answer", { exact: true }).waitFor();
  assert.equal(await withdrawn.count(), 0);
  assert.equal(await pane.getByText("Discarded after Stop").count(), 0);
  assert.deepEqual(errors, []);
  console.log("PASS: real desktop event stream, quiet activity, reconnect clock, durable replies, timeout, Stop withdrawal and new input");
} finally {
  await fixture.close();
}
