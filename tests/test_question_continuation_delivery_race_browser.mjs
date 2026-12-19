import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { createServer } from "node:http";
import { build } from "esbuild";

const fixture = process.env.VRCFORGE_QUESTION_CONTINUATION_REPLAY
  ? JSON.parse(await readFile(process.env.VRCFORGE_QUESTION_CONTINUATION_REPLAY, "utf8"))
  : {
    events: [{ schema: "vrcforge.runtime_turn_event.v1", continuationSource: "question_answered", sessionId: "session-replay", turnId: "answer-turn", clientTurnId: "first:question:choose-file", plan: { reply: "Read the selected file.", nextStep: "done" } }],
    chat: { id: "chat-replay", sessionId: "session-replay", items: [{ id: "first", type: "agent", response: { clientTurnId: "first", turnId: "initial-turn", plan: { reply: "Choose a file", nextStep: "needs_user_action" } } }, { id: "answer", type: "user", text: "Selected file" }] },
  };
assert.equal(fixture.events.length, 1);
const confirmedId = "runtime-confirmed-steer";
const unconfirmedId = "runtime-unconfirmed-steer";
const event = { ...fixture.events[0], consumedSteerInputIds: [confirmedId] };
const initialChat = {
  ...fixture.chat,
  items: [...fixture.chat.items,
    { id: "confirmed-steer", type: "user", text: "Additional read request", clientTurnId: confirmedId, queuedFrom: true, queueStatus: "steering" },
    { id: "unconfirmed-steer", type: "user", text: "Unconfirmed read request", clientTurnId: unconfirmedId, queuedFrom: true, queueStatus: "steering" },
    { id: `question-continuation:${event.clientTurnId}`, type: "streaming", clientTurnId: event.clientTurnId, text: "", phase: "waiting_for_model" }],
};
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { useQueueResumption } from './src/features/chat/turns/use-queue-resumption';
import { useQuestionContinuationSettlement } from './src/features/chat/turns/question-continuation-settlement';
import { useRuntimeTurnContinuationDelivery, useQuestionContinuationActivity } from './src/hooks/use-runtime-turn-continuation';
const event = ${JSON.stringify(event)};
const initial = ${JSON.stringify(initialChat)};
const questions = [{ questionId: 'replay-question', sessionId: event.sessionId, status: 'answered', runtimeContinuation: { sessionId: event.sessionId, clientTurnId: event.clientTurnId, status: 'completed' } }];
const runs = [];
function Harness() {
  const other = useRef({id:"chat-b",sessionId:"session-b",items:[]}).current;
  const [pending, setPending] = useState(true);
  window.clearPending = () => setPending(false);
  window.resumed ??= [];
  useQueueResumption({
    queued: [{chatId: initial.id, sessionId: initial.sessionId}, {chatId: initial.id},
      {chatId: other.id, sessionId: other.sessionId, queueStatus: "waiting_for_resources"}],
    chats: [initial, other], runtimeRuns: [],
    agentQuestions: [
      { questionId: "optional", sessionId: initial.sessionId, status: "pending", blocking: false, needsUserAction: true },
      ...(pending ? [{ questionId: "pending", sessionId: initial.sessionId, status: "pending" }] : []),
    ],
    resumeQueuedTurns: (manual, id) => { window.resumed.push([manual,id]); },
  });
  const latest = useRef(initial);
  const [chats, setChats] = useState([other,initial]);
  window.otherChat = other;
  const updateChat = useCallback((id, updater) => {
    if (latest.current.id !== id) throw new Error("write attempted outside source chat");
    const next = updater(latest.current);
    if (next === latest.current) return false;
    latest.current = next;
    window.visibleChat = next;
    setChats([other,next]);
    return true;
  }, []);
  const append = useCallback((id, item) => updateChat(id, current => ({...current, items: [...current.items, item]})), [updateChat]);
  const settlement = useQuestionContinuationSettlement(updateChat,
    (questionId, result) => {window.settledQuestion = {questionId, ...result};}, () => {});
  const deliver = useRuntimeTurnContinuationDelivery({ chats, appendToChat: append, updateChat, onContinuation: settlement.onContinuation });
  // Same ordering as App: bootstrap delivery effect precedes question activity projection.
  window.deliver = deliver;
  useEffect(() => { deliver(event); window.deliveryEffectRan = true; }, [deliver]);
  useQuestionContinuationActivity({ chats, questions, runs, updateChat, settledContinuationKeys: settlement.settledKeys });
  return <div data-mounted />;
}
createRoot(document.getElementById('root')).render(<Harness />);
` },
  bundle: true, write: false, format: "iife", platform: "browser", jsx: "automatic",
});
const server = createServer((_req, response) => {
  response.setHeader("Content-Type", "text/html");
  response.end(`<div id="root"></div><script>${bundle.outputFiles[0].text.replaceAll("</script", "<\\/script")}</script>`);
});
const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
let browser;
try {
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  browser = await chromium.launch({ channel: "msedge", headless: true });
  const page = await browser.newPage();
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.waitForFunction(() => window.deliveryEffectRan && window.visibleChat);
  await page.waitForTimeout(100);
  await page.evaluate(receipt => window.deliver(receipt, true), event);
  assert.deepEqual(await page.evaluate(() => window.otherChat.items), [], "a replay never enters the other chat");
  assert.equal(await page.evaluate(() => window.settledQuestion.clientTurnId), event.clientTurnId);
  const items = await page.evaluate(() => window.visibleChat.items);
  const replies = items.filter(item => item.type === "agent" && item.response.clientTurnId === event.clientTurnId);
  assert.equal(replies.length, 1, "question activity cleanup must preserve the final reply appended earlier in the same effect round");
  assert.equal(replies[0].response.plan.reply, event.plan.reply, "the original model final text survives unchanged");
  if (event.completedAt) {
    assert.equal(replies[0].completedAt, event.completedAt, "terminal display time follows the ledger completion timestamp");
  } else {
    assert.equal(replies[0].completedAt, undefined, "updatedAt or missing server completion time is never presented as completion");
  }
  assert.equal(items.some(item => item.type === "streaming"), false);
  assert.deepEqual(items.filter(item => item.type === "user" && ![confirmedId, unconfirmedId].includes(item.clientTurnId)), fixture.chat.items.filter(item => item.type === "user"));
  assert.equal(items.find(item => item.clientTurnId === confirmedId).queueStatus, undefined, "only the backend-confirmed consumed steer becomes ordinary history");
  assert.equal(items.find(item => item.clientTurnId === unconfirmedId).queueStatus, "steering", "an absent consumption receipt never claims delivery");
  const revision = { schema: event.schema, sessionId: event.sessionId, turnId: "revision-run", clientTurnId: "revision-client",
    parentTurnId: event.turnId, parentClientTurnId: event.clientTurnId };
  await page.evaluate(id => window.deliver({ ...id, continuationSource: "foreground_interrupted",
    plan: { nextStep: "needs_user_action", taskCompletion: { status: "interrupted" } } }), revision);
  await page.waitForFunction(() => window.visibleChat.items.some(i => i.response?.turnId === "revision-run"));
  await page.evaluate(id => {
    const receipt = { ...id, continuationSource: "approval_revision_requested", plan: { nextStep: "done", reply: "Revised" } };
    window.deliver(receipt);
    window.deliver(receipt);
  }, revision);
  await page.waitForFunction(() => window.visibleChat.items.some(i => i.response?.turnId === "revision-run" && i.response.plan.reply === "Revised"));
  const revisions = await page.evaluate(() => window.visibleChat.items.filter(i => i.response?.turnId === "revision-run"));
  assert.equal(revisions.length, 1);
  assert.equal(revisions[0].response.parentTurnId, event.turnId);
  await page.evaluate(() => window.clearPending());
  await page.waitForFunction(() => window.resumed.length > 0);
  assert.deepEqual(await page.evaluate(() => window.resumed), [[false, initialChat.id]],
    "settling A cannot resume an unrelated queue in B");
  console.log(`question continuation delivery race replay: passed (${process.env.VRCFORGE_QUESTION_CONTINUATION_REPLAY ? "original production final" : "fixture"}; confirmed-ID contract)`);
} finally {
  await browser?.close();
  await new Promise(resolve => server.close(resolve));
}
