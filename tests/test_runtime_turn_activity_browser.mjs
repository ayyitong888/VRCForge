import assert from "node:assert/strict";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { readFile } from "node:fs/promises";
import { build } from "esbuild";

const replay = process.env.VRCFORGE_RUNTIME_ACTIVITY_REPLAY
  ? JSON.parse(await readFile(process.env.VRCFORGE_RUNTIME_ACTIVITY_REPLAY, "utf8")) : undefined;
const questionReplay = process.env.VRCFORGE_QUESTION_CONTINUATION_REPLAY
  ? JSON.parse(await readFile(process.env.VRCFORGE_QUESTION_CONTINUATION_REPLAY, "utf8")) : undefined;
const run = replay?.run || { sessionId: "external-session", clientTurnId: "external-cid", turnId: "backend-turn", status: "running", startedAt: "2026-10-23T12:00:00Z" };
const events = replay?.events || Array.from({ length: 450 }, (_, sequence) => ({ id: `accepted-${sequence}`, sequence,
  timestamp: new Date(Date.parse("2026-10-23T12:00:00Z") + sequence * 1000).toISOString(), kind: "assistant",
  payload: { phase: "commentary", summary: `Accepted public dialogue ${sequence}` } }));
const captureIds = ["11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"];
const questionRun = { sessionId: "question-session", clientTurnId: "turn:question:first", turnId: "question-turn", status: "blocked" };
const questionEvents = Array.from({ length: 410 }, (_, sequence) => {
  const event = { id: `question-event-${sequence}`, sequence, timestamp: new Date(1792972800000 + sequence * 1000).toISOString() };
  if (sequence === 402 || sequence === 404) {
    const captureId = captureIds[sequence === 402 ? 0 : 1];
    return { ...event, kind: "tool_result", payload: { actionId: `view-${captureId}`, captures: [{ preview: {
      schema: "vrcforge.scene_capture_preview.v1", mimeType: "image/png", captureId,
      resourceUri: `vrcforge://scene-capture-preview/${captureId}?context=runtime%3Aquestion-session&revision=1&store=11111111111111111111111111111111`,
    } }] } };
  }
  return { ...event, kind: "assistant", payload: { phase: sequence === 409 ? "final_answer" : "commentary" } };
});
const questionCase = questionReplay || {
  run: questionRun, events: questionEvents,
  terminal: { ...questionRun, continuationSource: "question_answered", plan: { nextStep: "needs_user_action" }, timeline: questionEvents.slice(0, 256) },
  question: { sessionId: questionRun.sessionId, originClientTurnId: questionRun.clientTurnId,
    reviewedVisualActionIds: captureIds.map(id => `view-${id}`) },
  lastCaptureIds: captureIds,
};
assert.ok(events.length > 2, "a history/live overlap needs multiple original events");
const pageSize = Math.min(200, Math.ceil(events.length / 2));
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
import React, { useCallback, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { useRuntimeTurnActivity } from './src/hooks/use-runtime-turn-activity';
import { useRendererRecovery } from './src/hooks/use-renderer-recovery';
import { filterPersistableChats } from './src/lib/chat-thread';
import { useRuntimeTurnContinuationDelivery } from './src/hooks/use-runtime-turn-continuation';
import { buildTimelinePresentation, mergeConversationTimelineItems } from './src/lib/chat-timeline-presentation';
import { capturePreviewsForQuestion } from './src/features/chat/questions/capture-previews';
window.questionCaptures = question => capturePreviewsForQuestion(question, window.visibleChats[0].items);
window.projectedTimeline = item => buildTimelinePresentation(mergeConversationTimelineItems([item])[0].response.timeline).entries;
window.projectedActions = item => window.projectedTimeline(item)
  .flatMap(entry => entry.type === 'batch' ? entry.invocations.map(invocation => invocation.actionId).filter(Boolean) : []);
const identity = location.search ? {
  sessionId: "restored-session", clientTurnId: "origin:subagent:resume", turnId: "resume",
  parentTurnId: "parked", parentClientTurnId: "origin", continuationSource: "sub_agent_finished",
  status: "running", projectRoot: "A",
} : ${JSON.stringify(run)};
window.isTauri = true;
window.markers = 0;
window.__TAURI_INTERNALS__ = { invoke: async command => {
  if (command !== 'take_renderer_recovery') throw new Error(command);
  window.markers++;
  return location.search === '?crashed' && window.markers === 1;
} };
window.scans = 0;
window.snapshot = () => filterPersistableChats(window.visibleChats);
const initial = { id: 'owner', sessionId: identity.sessionId, projectPath: identity.projectRoot || '', title: 'Visible chat',
  items: location.search ? [
    { id: 'user', type: 'user', text: 'Continue', clientTurnId: identity.parentClientTurnId },
    { id: 'parent', type: 'agent', response: { sessionId: identity.sessionId, turnId: identity.parentTurnId,
      clientTurnId: identity.parentClientTurnId, status: 'parked', plan: { nextStep: 'waiting_for_tool' } } },
  ] : [{ id: 'user', type: 'user', text: 'Continue', clientTurnId: identity.clientTurnId }] };
function Harness() {
  const [chats, setChats] = useState([initial]);
  const current = useRef(chats);
  const [runs, setRuns] = useState(location.search ? [] : [{ ...identity, status: 'running' }]);
  const [endpoint, setEndpoint] = useState('http://fixture-a');
  const updateChat = useCallback((id, updater) => {
    let changed = false;
    current.current = current.current.map(chat => { if (chat.id !== id) return chat; const next = updater(chat); changed ||= next !== chat; return next; });
    if (changed) setChats(current.current);
    window.visibleChats = current.current;
    return changed;
  }, []);
  current.current = chats;
  const appendToChat = useCallback((id, item) => updateChat(id, chat => ({ ...chat, items: [...chat.items, item] })), [updateChat]);
  const deliver = useRuntimeTurnContinuationDelivery({ chats, appendToChat, updateChat });
  const recovery = useRendererRecovery({ endpoint, ready: true, catalog: chats, runs,
    loadChat: async id => current.current.find(chat => chat.id === id) });
  const delta = useRuntimeTurnActivity({ endpoint, runtimeConnected: true, chats, runs: recovery.runs, updateChat, deliver,
    recovery: recovery.recovery, historyOwnsBackfill: Boolean(location.search) });
  window.delta = delta;
  window.deliver = deliver;
  window.replaceRuns = setRuns;
  window.setEndpoint = setEndpoint;
  window.resetChats = next => { current.current = next; window.visibleChats = next; setChats(next); };
  window.visibleChats = chats;
  return <div id='mounted' data-session={chats.at(-1)?.sessionId}>{recovery.notice}</div>;
}
window.requests = [];
window.pendingPages = [];
window.receiptReads = 0;
window.finalState = { ok: true, sessionId: identity.sessionId, clientTurnId: identity.clientTurnId, status: 'running' };
window.identity = identity;
window.root = createRoot(document.getElementById('root'));
window.root.render(<Harness />);
` },
  bundle: true, write: false, platform: "browser", format: "iife", jsx: "automatic",
  plugins: [{ name: "timeline-transport-fixture", setup(builder) {
    builder.onResolve({ filter: /^\.\.\/lib\/api\/agent-runtime$/ }, args => /use-(runtime-turn-activity|renderer-recovery)\.tsx?$/.test(args.importer)
      ? { path: "timeline-api", namespace: "fixture" } : undefined);
    builder.onLoad({ filter: /.*/, namespace: "fixture" }, () => ({ loader: "js", contents: `
export const fetchAgentRuns = async () => {
  window.scans++;
  return { ok: true, runs: [{ ...window.identity, projectRoot: 'other', turnId: 'wrong-project' },
    { ...window.identity, status: 'running' }] };
};
export const fetchAgentRunTimeline = (endpoint, sessionId, clientTurnId, afterSequence, signal) => new Promise((resolve, reject) => {
  const request = { endpoint, sessionId, clientTurnId, afterSequence, aborted: signal.aborted };
  window.requests.push(request); window.pendingPages.push(resolve);
  signal.addEventListener('abort', () => { request.aborted = true; reject(new Error('aborted')); }, {once:true});
});
export const fetchAgentTurnResponse = async () => { window.receiptReads++; return window.finalState; };
` }));
  } }],
});
const server = createServer((_request, response) => {
  response.setHeader("Content-Type", "text/html");
  response.end(`<div id="root"></div><script>${bundle.outputFiles[0].text.replaceAll("</script", "<\\/script")}</script>`);
});
const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
let browser;
try {
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  browser = await chromium.launch({ headless: true, channel: "msedge" });
  const page = await browser.newPage();
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.waitForFunction(() => window.pendingPages.length === 1);
  assert.deepEqual(await page.evaluate(() => [window.markers, window.scans, document.querySelector('[role=status]')]), [1, 0, null]);
  assert.equal(await page.evaluate(() => window.visibleChats[0].items.filter(i => i.type === "streaming").length), 1,
    "an externally admitted turn is discovered without the local send map");
  const overlap = events[pageSize];
  await page.evaluate(event => window.delta({ type: "agentRuntimeDelta", ...window.identity, timelineEvent: event }), overlap);
  await page.evaluate(({ run, events, pageSize }) => window.pendingPages.shift()({ ok: true, run: { ...run, status: "running" },
    events: events.slice(0, pageSize), nextSequence: events[pageSize - 1].sequence + 1, hasMore: true }), { run, events, pageSize });
  await page.waitForFunction(() => window.requests.length >= 2);
  // A final receipt arrives while the next history page is in flight.
  const terminal = replay?.terminal || { schema: "vrcforge.runtime_turn_event.v1", continuationSource: "foreground_completed", ...run,
    plan: { reply: "Original terminal reply", summary: "Original terminal reply", planner: "fixture", nextStep: "needs_user_action" }, timeline: [events.at(-1)] };
  await page.evaluate(event => window.deliver(event), terminal);
  let consumed = pageSize;
  while (consumed < events.length) {
    const portion = events.slice(consumed, consumed + pageSize);
    consumed += portion.length;
    await page.evaluate(({ run, portion, hasMore }) => window.pendingPages.shift()({ ok: true, run: { ...run, status: "running" }, events: portion,
      nextSequence: portion.at(-1).sequence + 1, hasMore }), { run, portion, hasMore: consumed < events.length });
    if (consumed < events.length) await page.waitForFunction(() => window.pendingPages.length > 0);
  }
  await page.waitForFunction(count => window.visibleChats[0].items.find(i => i.type === "agent")?.timeline?.length === count, events.length);
  await page.evaluate(event => window.deliver(event), terminal);
  const restored = await page.evaluate(() => window.visibleChats[0]);
  const replies = restored.items.filter(i => i.type === "agent");
  assert.equal(replies.length, 1, "history/live/terminal replay must settle exactly once");
  assert.equal(restored.items.some(i => i.type === "streaming"), false);
  assert.deepEqual(new Set(replies[0].timeline.map(e => e.id)), new Set(events.map(e => e.id)), "all original public occurrences survive overlap and terminal race");
  assert.equal(replies[0].response.plan.nextStep, terminal.plan.nextStep, "settling transport does not invent task completion");
  assert.equal(replies[0].completedAt, terminal.completedAt, "no terminal timestamp is fabricated");
  assert.equal(replies[0].response.plan.reply, terminal.plan.reply);
  // A duplicate live occurrence on an already observed turn must not refetch
  // history for every delta (snapshot stamps remain owned by snapshots).
  assert.ok(await page.evaluate(() => window.requests.length) <= Math.ceil(events.length / pageSize) + 1);
  // Storage reconciliation can restore a stale stream after delivery was recorded.
  // A settled observer must still reconcile it without another terminal event.
  await page.evaluate(({ restored, run }) => {
    window.resetChats([{ ...restored, items: [...restored.items, {
      id: 'runtime-activity:' + run.clientTurnId, type: 'streaming', clientTurnId: run.clientTurnId,
      text: '', phase: 'verifying', timeline: [{ id: 'late-progress', kind: 'assistant',
        timestamp: '2026-10-23T12:10:00Z', payload: { phase: 'commentary', summary: 'Late accepted progress' } }],
    }] }]);
    window.replaceRuns([{ ...run, status: 'blocked' }]);
  }, { restored, run });
  await page.waitForTimeout(100);
  assert.equal(await page.evaluate(() => window.visibleChats[0].items.some(i => i.type === 'streaming')), false,
    'exact terminal receipt removes a restored stale activity even after observer marked the turn finished');
  assert.ok(await page.evaluate(() => window.visibleChats[0].items.find(i => i.type === 'agent').timeline.some(e => e.id === 'late-progress')),
    'settlement transfers accepted stream history into the existing receipt');
  {
    const { run: origin, events: originalEvents, terminal: oldTerminal, question, lastCaptureIds } = questionCase;
    await page.evaluate(({ origin, oldTerminal }) => {
      const timeline = oldTerminal.timeline.map(event => {
        const { captures, ...payload } = event.payload;
        return { ...event, payload };
      });
      window.resetChats([{ id: 'original-question-owner', sessionId: origin.sessionId, projectPath: origin.projectRoot,
        items: [{ id: 'saved-question-continuation', type: 'agent', response: { ...oldTerminal, timeline }, timeline }] }]);
      window.replaceRuns([origin]);
    }, { origin, oldTerminal });
    for (let cursor = 0; cursor < originalEvents.length; cursor += 200) {
      const portion = originalEvents.slice(cursor, cursor + 200);
      await page.waitForFunction(() => window.pendingPages.length === 1);
      await page.evaluate(({ origin, portion, hasMore }) => window.pendingPages.shift()({ ok: true, run: origin,
        events: portion, nextSequence: portion.at(-1).sequence + 1, hasMore }),
      { origin, portion, hasMore: cursor + 200 < originalEvents.length });
    }
    await page.waitForFunction(({ question, lastCaptureIds }) => lastCaptureIds.every(id =>
      window.questionCaptures(question).some(capture => capture.resourceUri.includes(id))), { question, lastCaptureIds });
    assert.equal(await page.evaluate(() => window.visibleChats[0].items.some(i => i.type === 'streaming')), false,
      'repairing saved question images never starts another turn');
  }
  {
    const origin = { ...run, clientTurnId: `${run.clientTurnId}-cold`, turnId: `${run.turnId}-cold`, status: "completed" };
    const message = { id: "captured-commentary", text: "Original accepted commentary", phase: "commentary" };
    const final = { id: "captured-final", text: "Can you confirm the final selection?", phase: "final_answer" };
    const last = events.at(-1);
    const lateTool = { id: "original-late-tool", sequence: last.sequence + 1, timestamp: last.timestamp,
      kind: "tool_result", payload: { tool: "late_tool", status: "ok", actionId: "late-tool" } };
    const commentary = { id: "original-commentary", sequence: lateTool.sequence + 1, timestamp: last.timestamp,
      kind: "assistant", payload: { messageId: message.id, summary: message.text, phase: message.phase } };
    const subsequentTool = { ...lateTool, id: "original-subsequent-tool", sequence: commentary.sequence + 1,
      payload: { tool: "subsequent_tool", status: "ok", actionId: "subsequent-tool" } };
    const finish = { ...commentary, id: "original-final", sequence: subsequentTool.sequence + 1,
      payload: { messageId: final.id, summary: final.text, phase: final.phase } };
    const originalEvents = [...events, lateTool, commentary, subsequentTool, finish];
    const visibleTool = { id: "visible-live-tool", sequence: 0, timestamp: events[0].timestamp,
      kind: "tool_result", payload: { tool: "visible_tool", status: "ok", actionId: "visible-tool" } };
    const terminal = { ...origin, schema: "vrcforge.runtime_turn_event.v1", continuationSource: "sub_agent_finished",
      timelineTruncated: true, timeline: [...(replay?.terminal.timeline || events.slice(0, 255)), finish],
      plan: { reply: final.text, nextStep: "done", publicMessages: [message, final] } };
    const before = await page.evaluate(({ origin, visibleTool }) => {
      window.replaceRuns([]);
      window.resetChats([{ id: 'cold-owner', sessionId: origin.sessionId, items: [{
        id: 'runtime-activity:' + origin.clientTurnId, type: 'streaming', clientTurnId: origin.clientTurnId,
        turnId: origin.turnId, text: '', timeline: [visibleTool],
      }] }]);
      return { requests: window.requests.length, receiptReads: window.receiptReads };
    }, { origin, visibleTool });
    await page.waitForFunction(() => window.visibleChats[0]?.id === 'cold-owner');
    await page.evaluate(terminal => window.deliver(terminal), terminal);
    await page.waitForFunction(() => window.visibleChats[0].items.find(i => i.type === 'agent')?.response.timelineTruncated === true);
    const previewActions = await page.evaluate(() => window.projectedActions(window.visibleChats[0].items[0]));
    assert.ok(previewActions.includes("visible-tool"));
    assert.ok(!previewActions.includes("late-tool"));
    for (let offset = 0; offset < originalEvents.length; offset += 200) {
      await page.waitForFunction(() => window.pendingPages.length === 1);
      const portion = originalEvents.slice(offset, offset + 200);
      await page.evaluate(({ origin, portion, hasMore }) => window.pendingPages.shift()({ ok: true, run: origin,
        events: portion, nextSequence: portion.at(-1).sequence + 1, hasMore }),
      { origin, portion, hasMore: offset + portion.length < originalEvents.length });
    }
    await page.waitForFunction(() => window.visibleChats[0].items.find(i => i.type === 'agent')?.response.timelineTruncated !== true);
    await page.evaluate(terminal => window.deliver(terminal), terminal);
    const backfill = await page.evaluate(() => ({ ...window.visibleChats[0], requests: window.requests, receiptReads: window.receiptReads }));
    assert.equal(backfill.receiptReads, before.receiptReads, "history recovery does not redeliver an accepted terminal reply");
    assert.equal(backfill.requests.length - before.requests, Math.ceil(originalEvents.length / 200));
    assert.ok(backfill.requests.slice(before.requests).every(request => request.sessionId === origin.sessionId
      && request.clientTurnId === origin.clientTurnId));
    assert.equal(backfill.items.length, 1);
    assert.equal(backfill.items[0].response.plan.reply, final.text);
    assert.deepEqual(new Set(backfill.items[0].timeline.map(event => event.id)), new Set([...originalEvents, visibleTool].map(event => event.id)));
    assert.equal(backfill.items[0].timeline.filter(event => event.payload.messageId === message.id).length, 1);
    assert.equal(backfill.items[0].timeline.filter(event => event.payload.messageId === final.id).length, 1);
    const recoveredActions = await page.evaluate(() => window.projectedActions(window.visibleChats[0].items[0]));
    assert.ok(recoveredActions.includes("late-tool"));
    assert.ok(previewActions.every(action => recoveredActions.includes(action)), "owned readback keeps every already-visible tool card");
    const recoveredOrder = await page.evaluate(() => window.projectedTimeline(window.visibleChats[0].items[0]).flatMap(entry =>
      entry.type === "batch" ? entry.invocations.map(invocation => invocation.id) : [entry.id]));
    const affectedRows = [lateTool.id, commentary.id, subsequentTool.id, finish.id];
    assert.deepEqual(recoveredOrder.filter(id => affectedRows.includes(id)), affectedRows,
      "tool cards recover their original positions around the commentary and final reply");
    console.log(`Truncated terminal readback: ${previewActions.length} visible tool actions before paging, ${recoveredActions.length} after paging`);

    // The archived response contained a bounded inner timeline and a full
    // top-level one. The same message was present as both a public fallback and
    // its exact event; distinct messages with the same wording are still real.
    const distinct = { ...message, id: "distinct-commentary" };
    const distinctEvent = { ...commentary, id: "original-distinct-commentary", sequence: commentary.sequence + 1,
      payload: { ...commentary.payload, messageId: distinct.id } };
    const archived = { ...backfill.items[0],
      timeline: [lateTool, commentary, distinctEvent, finish],
      response: { ...backfill.items[0].response,
        plan: { ...terminal.plan, publicMessages: [message, distinct, final] }, timeline: [finish] },
    };
    const dialogue = await page.evaluate(item => window.projectedTimeline(item).filter(entry => entry.type === "assistant"), archived);
    assert.deepEqual(dialogue.map(entry => [entry.id, entry.text]),
      [[commentary.id, message.text], [distinctEvent.id, distinct.text], [finish.id, final.text]]);
  }
  {
    const oldRun = { sessionId: "retry-session", clientTurnId: "retry-cid", turnId: "old-turn",
      status: "running", startedAt: "2026-10-23T13:00:00Z", updatedAt: "2026-10-23T13:03:00Z" };
    const newRun = { ...oldRun, turnId: "new-turn", startedAt: "2026-10-23T13:01:00Z", updatedAt: "2026-10-23T13:02:00Z" };
    await page.evaluate(run => {
      window.resetChats([{ id: 'retry-owner', sessionId: run.sessionId, items: [
        { type: 'user', id: 'retry-user', clientTurnId: run.clientTurnId, text: 'Retry' },
      ] }]);
      window.replaceRuns([run]);
    }, oldRun);
    await page.waitForFunction(() => window.pendingPages.length === 1);
    const oldEvent = { ...events[0], id: "old-event" };
    await page.evaluate(({ run, event }) => window.pendingPages.shift()({ ok: true, run, events: [event], nextSequence: 1, hasMore: true }),
      { run: oldRun, event: oldEvent });
    await page.waitForFunction(() => window.requests.at(-1).afterSequence === 1);
    await page.evaluate(run => window.deliver({ ...run, schema: 'vrcforge.runtime_turn_event.v1',
      continuationSource: 'foreground_completed', status: 'cancelled', plan: { reply: 'Older stopped' } }), oldRun);
    await page.evaluate(({ oldRun, newRun }) => window.replaceRuns([oldRun, newRun]), { oldRun, newRun });
    await page.waitForFunction(() => window.requests.slice(-2).every(r => r.clientTurnId === 'retry-cid')
      && window.requests.at(-2).aborted && window.requests.at(-1).afterSequence === 0);
    const newEvent = { ...events[0], id: "new-event" };
    await page.evaluate(({ run, event }) => {
      window.pendingPages.shift(); // Aborted request for the superseded generation.
      window.pendingPages.shift()({ ok: true, run, events: [event], nextSequence: 1, hasMore: false });
    }, { run: newRun, event: newEvent });
    await page.waitForFunction(() => window.visibleChats[0].items.some(i => i.type === 'streaming' && i.timeline?.some(e => e.id === 'new-event')));
    await page.evaluate(run => window.deliver({ ...run, schema: 'vrcforge.runtime_turn_event.v1',
      continuationSource: 'foreground_completed', status: 'completed', plan: { reply: 'Retry completed' } }), newRun);
    const retryItems = await page.evaluate(() => window.visibleChats[0].items);
    const receipts = retryItems.filter(i => i.type === "agent");
    assert.equal(receipts.length, 1);
    assert.equal(receipts[0].response.turnId, newRun.turnId, "the old generation's delivered terminal cannot suppress the retry");
    assert.ok(receipts[0].timeline.some(e => e.id === newEvent.id));
    assert.ok(!receipts[0].timeline.some(e => e.id === oldEvent.id), "the replacement receipt only owns the latest generation's history");
  }
  // The renderer disappeared after 72 events. Only the user row survived on disk.
  for (const status of ["completed", "failed"]) {
    const origin = { sessionId: "restored-" + status, clientTurnId: "input-" + status, turnId: "turn-" + status, status };
    const history = Array.from({ length: 73 }, (_, sequence) => ({
      id: "tool-" + sequence, sequence, timestamp: new Date(1792972800000 + sequence * 1000).toISOString(),
      kind: "tool_result", payload: { actionId: "action-" + sequence, summary: "Read" },
    }));
    await page.evaluate(run => {
      window.resetChats([{ id: "restored", sessionId: run.sessionId, items: [
        { type: "user", id: "origin", clientTurnId: run.clientTurnId, text: "Continue" },
        { type: "user", id: "later", clientTurnId: "later", text: "Later message" },
      ] }]);
      window.finalState = { ...run, ok: true, response: { ...run, ok: run.status === "completed",
        plan: { reply: "Recovered " + run.status, nextStep: "needs_user_action" }, timeline: [] } };
      window.replaceRuns([run]);
    }, origin);
    await page.waitForFunction(() => window.pendingPages.length === 1);
    await page.evaluate(({ run, events }) => window.pendingPages.shift()({ ok: true, run, events,
      nextSequence: events.length, hasMore: false }), { run: origin, events: history });
    await page.waitForFunction(() => window.visibleChats[0].items.some(item => item.type === "agent"));
    const rows = await page.evaluate(() => window.visibleChats[0].items);
    const receipt = rows.find(item => item.type === "agent");
    assert.deepEqual(receipt.timeline.map(event => event.id), history.map(event => event.id));
    assert.equal(receipt.response.plan.reply, "Recovered " + status);
    assert.deepEqual(rows.map(item => item.id), ["origin", receipt.id, "later"]);
  }
  // A reused session with two chats cannot be guessed; an exact CID owns one.
  await page.evaluate(() => {
    window.resetChats([{ id: 'wrong', sessionId: 'other-session', items: [] }, { id: 'owner', sessionId: window.identity.sessionId, items: [] }]);
  });
  await page.waitForFunction(() => document.querySelector('#mounted')?.dataset.session === window.identity.sessionId);
  await page.evaluate(() => {
    window.delta({ type: 'agentRuntimeDelta', ...window.identity, clientTurnId: 'second-cid', turnId: 'second-turn', activity: true });
  });
  await page.waitForFunction(() => window.requests.some(r => r.clientTurnId === 'second-cid'));
  const before = await page.evaluate(() => window.visibleChats[0]);
  assert.deepEqual(before.items, [], "external deltas never reach another session");
  await page.evaluate(() => window.setEndpoint('http://fixture-b'));
  await page.waitForFunction(() => window.requests.find(r => r.clientTurnId === 'second-cid').aborted);
  await page.evaluate(() => window.root.unmount());
  await page.goto(`http://127.0.0.1:${server.address().port}/?stopped`);
  await page.waitForFunction(() => window.resetChats);
  for (const size of [24, 32]) {
    const origin = { sessionId: "stopped", clientTurnId: "input-" + size, turnId: "turn-" + size,
      status: "interrupted", dispatchStopped: true };
    const history = Array.from({ length: size }, (_, sequence) => ({
      id: "result-" + sequence, sequence, timestamp: new Date(1792972800000 + sequence * 1000).toISOString(),
      kind: "tool_result", payload: { actionId: "action-" + sequence, summary: "Read" },
    }));
    const preview = { id: "owner", sessionId: origin.sessionId, items: [
      { id: "input", type: "user", clientTurnId: origin.clientTurnId, text: "Inspect" },
      { id: "stop", type: "agent", timeline: history.slice(-24), response: { ...origin,
        continuationSource: "foreground_interrupted", plan: { nextStep: "interrupted", reply: "" },
        timelineTruncated: size > 24, ...(size > 24 && { timelineSource: { chatId: "owner", itemId: "stop" } }) } },
    ] };
    await page.evaluate(({ origin, preview }) => {
      window.finalState = { ...origin, ok: true };
      window.resetChats([preview]);
      window.replaceRuns([origin]);
    }, { origin, preview });
    await page.waitForFunction(() => window.pendingPages.length === 1);
    await page.evaluate(({ origin, history }) => window.pendingPages.shift()({
      ok: true, run: origin, events: history, nextSequence: history.length, hasMore: false,
    }), { origin, history });
    await page.waitForFunction(size => window.visibleChats[0].items[1].timeline.length === size, size);
    // Saving the merged history returns a bounded display row. The cursor is already at the end.
    await page.evaluate(preview => window.resetChats([preview]), preview);
    await page.waitForFunction(() => window.pendingPages.length === 1 && window.visibleChats[0].items[1].timeline.length === 24);
    assert.equal(await page.evaluate(() => window.requests.at(-1).afterSequence), size);
    const finishEmptyPage = () => page.evaluate(async origin => {
      const before = window.visibleChats[0];
      const reads = window.receiptReads;
      window.pendingPages.shift()({ ok: true, run: origin, events: [], nextSequence: window.requests.at(-1).afterSequence, hasMore: false });
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      return { same: before === window.visibleChats[0], reads: window.receiptReads - reads };
    }, origin);
    assert.deepEqual(await finishEmptyPage(), { same: true, reads: 1 }, "an empty tail may check the receipt but must not dirty the saved preview");
    // The authority can also arrive while a second read at that same cursor is in flight.
    await page.evaluate(run => window.replaceRuns([run]), origin);
    await page.waitForFunction(() => window.pendingPages.length === 1);
    preview.items[1].response.plan.taskCompletion = { status: "interrupted" };
    await page.evaluate(chat => window.resetChats([chat]), preview);
    await page.waitForFunction(() => window.visibleChats[0].items[1].response.plan.taskCompletion?.status === "interrupted");
    assert.deepEqual(await finishEmptyPage(), { same: true, reads: 0 }, "settlement must preserve the authoritative receipt and its history preview");
  }
  await page.goto(`http://127.0.0.1:${server.address().port}/?crashed`);
  await page.waitForFunction(() => window.pendingPages.length === 1 && document.body.textContent.includes("rendererRecovery.crash"), null, { timeout: 4000 });
  assert.deepEqual(await page.evaluate(() => [window.markers, window.scans, window.requests.length]), [1, 1, 1]);
  const crashEvents = Array.from({ length: 73 }, (_, sequence) => ({
    id: "ledger-" + sequence, sequence, timestamp: new Date(1792972800000 + sequence * 1000).toISOString(),
    kind: sequence === 26 ? "assistant" : (sequence - Number(sequence > 26)) % 2 ? "tool_result" : "tool_call",
    payload: sequence === 26 ? { phase: "commentary", summary: "Working" } : { actionId: "action-" + sequence, summary: "Read" },
  }));
  await page.evaluate(events => window.pendingPages.shift()({ ok: true, run: { ...window.identity, status: "running" },
    events, nextSequence: 72, hasMore: false }), crashEvents.slice(0, 72));
  await page.waitForFunction(() => document.querySelector('[role=status]')?.textContent.includes('rendererRecovery.live'), null, { timeout: 4000 });
  // The last call is still in flight. Replaying that fact may drive the live indicator,
  // but the restored transcript below must consist only of the original events.
  const live = await page.evaluate(() => {
    const { phase, phaseStartedAt } = window.visibleChats[0].items.at(-1);
    return { phase, phaseStartedAt };
  });
  assert.deepEqual(live, { phase: "running_tool", phaseStartedAt: crashEvents.at(-2).timestamp });
  await page.evaluate(() => window.replaceRuns([{ ...window.identity, status: "completed" }]));
  await page.waitForFunction(() => window.pendingPages.length === 1);
  await page.evaluate(() => window.pendingPages.shift()({ ok: false }));
  await page.waitForFunction(() => document.querySelector('[role=status]')?.textContent.includes('rendererRecovery.partial'), null, { timeout: 4000 });
  await page.evaluate(() => {
    window.finalState = { ...window.identity, ok: true, status: "completed", response: {
      ...window.identity, status: "completed", plan: { reply: "Recovered", nextStep: "done" },
    } };
    window.replaceRuns([{ ...window.identity, status: "completed", updatedAt: "2026-10-23T12:02:00Z" }]);
  });
  await page.waitForFunction(() => window.pendingPages.length === 1);
  await page.evaluate(events => window.pendingPages.shift()({ ok: true, run: { ...window.identity, status: "completed" },
    events, nextSequence: 73, hasMore: false }), crashEvents.slice(72));
  await page.waitForFunction(() => document.querySelector('[role=status]')?.textContent.includes('rendererRecovery.restored'), null, { timeout: 4000 });
  const saved = await page.evaluate(() => window.snapshot()[0].items);
  assert.deepEqual(saved.map(item => item.type), ["user", "agent", "agent"]);
  assert.equal(saved[1].response.status, "parked");
  assert.equal(saved[2].response.plan.reply, "Recovered");
  assert.equal(saved[2].response.parentTurnId, "parked");
  assert.deepEqual(saved[2].timeline.map(event => event.id), crashEvents.map(event => event.id));
  await page.locator('[role=status] button').click();
  assert.equal(await page.locator('[role=status]').count(), 0);
  console.log("Renderer recovery: ordinary boot silent, crash marker consumed once, live/partial/restored notice, 73 persisted events");
  assert.deepEqual(errors, []);
  console.log(`runtime activity browser replay: passed (${events.length} ${replay ? "original ledger" : "fixture"} events; pagination/live/terminal overlap, no duplicate stream, exact ownership, abort)`);
  console.log(`question continuation: restored both late screenshots from ${questionCase.events.length} ${questionReplay ? "original ledger" : "fixture"} events`);
} finally {
  await browser?.close();
  await new Promise(resolve => server.close(resolve));
}
