import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { createServer } from "node:http";
import { build } from "esbuild";
import { readFile } from "node:fs/promises";
import { basename, dirname, join } from "node:path";

const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
import { useDesktopEvents } from "./src/app/desktop-events";
import { deliver } from "./tests/fixtures/desktop-events.mjs";
import React, { useCallback, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { applyRuntimeSteerConsumptionDelta, responseFromRuntimeTurnEvent, useQuestionContinuationActivity, useRuntimeTurnContinuationDelivery } from './src/hooks/use-runtime-turn-continuation';
import { stripSupersededStreamingItems } from './src/lib/chat-thread';
import { ConversationCard } from './src/components/chat/conversation-card';
import { projectConversationSteeringMessages } from './src/lib/chat-steering-projection';
import { initializeI18n } from './src/i18n';
const initial = { id: 'chat', sessionId: 'session', items: [
  { id: 'user-active-turn', type: 'user', text: 'Initial user', clientTurnId: 'active-turn', createdAt: '2026-10-19T12:00:00Z' },
  { id: 'stream', type: 'streaming', clientTurnId: 'active-turn', text: 'Current model commentary', phase: 'running_tool', createdAt: '2026-10-19T12:00:00Z' },
  { id: 'confirmed', type: 'user', text: 'same text', clientTurnId: 'confirmed-input', queuedFrom: true, queueStatus: 'steering', createdAt: '2026-10-19T12:00:01Z' },
  { id: 'pending', type: 'user', text: 'same text', clientTurnId: 'pending-input', queuedFrom: true, queueStatus: 'steering', createdAt: '2026-10-19T12:00:02Z' },
] };
const receiptOrder = new URLSearchParams(location.search).get('receipt-order');
if (receiptOrder === 'live') {
  initial.items[1] = { ...initial.items[1], id: 'runtime-activity:active-turn', sessionId: 'session', turnId: 'server-turn' };
} else if (receiptOrder === 'stored') {
  initial.items[1] = { id: 'stored-receipt', type: 'agent', response: { ok: true, sessionId: 'session',
    clientTurnId: 'active-turn', turnId: 'server-turn', plan: { nextStep: 'done', reply: 'Already stored' } } };
}
const questionId = 'question_visual_checkpoint';
const continuationId = 'origin:question:' + questionId + ':feedback:1';
const questionItems = [
  { id: 'question-answer-' + questionId + '-1', type: 'question_answer', questionId, revision: 1, text: 'Continue with the outfit', updatedAt: '2026-11-08T16:01:36Z' },
  { id: 'question-continuation:' + continuationId, type: 'streaming', clientTurnId: continuationId, text: '', createdAt: '2026-11-08T16:01:37Z', timeline: [
    { id: 'before-steer', kind: 'assistant', sequence: 0, timestamp: '2026-11-08T16:09:04Z', payload: { phase: 'commentary', summary: 'Reviewing the outfit.' } },
    { id: 'after-steer', kind: 'assistant', sequence: 1, timestamp: '2026-11-08T16:09:52Z', payload: { phase: 'commentary', summary: 'I will fix the body texture first.' } },
  ] },
  { id: 'question-confirmed-steer', type: 'user', clientTurnId: 'question-consumed-input', text: 'Please fix the body texture.', queuedFrom: true, createdAt: '2026-11-08T16:09:10Z' },
  { id: 'question-pending-steer', type: 'user', clientTurnId: 'question-pending-input', text: 'Another pending steer.', queuedFrom: true, queueStatus: 'steering', createdAt: '2026-11-08T16:09:13Z' },
];
const questionProjection = projectConversationSteeringMessages(questionItems);
function QuestionReplay() {
  return <section data-question-steer-replay>{questionProjection.items.map(item => <ConversationCard key={item.id} item={item}
    runtimeActive={item.type === 'streaming'} interleavedUserMessages={questionProjection.messagesByTurn.get(item)} />)}</section>;
}
const questions = []; const runs = []; const settled = new Set();
function Harness() {
 const [chats, setChats] = useState(() => [JSON.parse(sessionStorage.getItem("savedChat")) || initial]);
 const latest = useRef(chats[0]);
 const update = useCallback((id, updater) => {
  const updated = updater(latest.current); if (updated === latest.current) return false;
  const next = {...updated, items: stripSupersededStreamingItems(updated.items)};
  latest.current = next; setChats([next]); window.chat = next; return true;
 }, []);
 const append = useCallback((id, item) => update(id, current => ({...current, items: [...current.items, item]})), [update]);
 const delta = useQuestionContinuationActivity({chats, questions, runs, updateChat: update, settledContinuationKeys: settled});
 const terminal = useRuntimeTurnContinuationDelivery({chats, updateChat: update, appendToChat: append, onContinuation: () => { window.terminalCalls++; }});
 window.terminalCalls ??= 0;
 window.receiptLog ??= [];
 useDesktopEvents(location.origin, {
   applyRuntimeDelta: () => true,
   applyQuestionRuntimeDelta: delta,
   applyExternalRuntimeDelta: () => {},
   applyFollowupReceipt: receipt => window.receiptLog.push(["followup", receipt.turnId]),
   patchRuntimeRun: patch => window.receiptLog.push(["patch", patch.turnId, patch.status]),
   deliverRuntimeTurnContinuation: (receipt, live) => {
     window.receiptLog.push(["deliver", receipt.turnId, live]);
     terminal(receipt, live);
   },
   notifyPendingAgentQuestions: questions => window.receiptLog.push(["notify", ...questions.map(q => q.questionId)]),
   upsertAgentQuestion: (q, live) => window.receiptLog.push(["question", q.questionId, live]),
   refreshBootstrap: () => {}, refreshRuntimeRuns: () => {}, refreshRuntimeNotifications: () => {},
 });
 window.receipt = () => deliver({type: 'agentRuntimeDelta', sessionId: 'session', clientTurnId: 'active-turn', consumedSteerInputIds: ['confirmed-input']});
 window.wrongSession = () => deliver({type: 'agentRuntimeDelta', sessionId: 'other-session', clientTurnId: 'active-turn', consumedSteerInputIds: ['pending-input']});
 window.dispatchCancel = () => {
   deliver({type:"agentRuntimeCancel", payload:{event:{sessionId:"other",turnId:"other-turn"}}});
   deliver({type:"agentQuestions", question:{questionId:"first"}});
   deliver({type:"agentQuestions", questions:[{questionId:"second"}, {questionId:"third"}]});
 };
 window.finish = () => { update('chat', current => ({...current, items: current.items.filter(item => item.type !== 'streaming')})); };
 window.terminal = () => deliver({type:'agentRuntimeTurn', payload:{schema: 'vrcforge.runtime_turn_event.v1', continuationSource: 'foreground_completed', sessionId: 'session', turnId: 'server-turn', clientTurnId: 'active-turn', consumedSteerInputIds: ['confirmed-input'], plan: {reply: 'Final response', nextStep: 'done'}}});
 const projection = projectConversationSteeringMessages(chats[0].items);
 const owner = chats[0].items.find(item => item.type === 'streaming' && item.clientTurnId === 'active-turn');
 window.projectedSteers = projection.messagesByTurn.get(owner)?.map(item => item.id) || [];
 return <div><section data-real-cards>{chats[0].items.filter(item => item.type === 'user' || item.type === 'streaming').map(item => <div key={item.id} data-real-id={item.id}><ConversationCard item={item} /></div>)}</section>{chats[0].items.map(item => <div key={item.id} data-kind={item.type} data-id={item.id} data-provenance={String(item.queuedFrom === true)} data-status={item.queueStatus || 'ordinary'}>{item.type === 'agent' ? item.response.plan.reply : item.text}</div>)}{chats[0].items.some(item => item.type === 'streaming') && <button data-stop>Stop</button>}</div>;
}
const at = second => new Date(Date.UTC(2026, 10, 8, 16, 30, second)).toISOString();
function ContinuationSteeringReplay() {
  return ['approval_finished', 'shell_process_finished', 'sub_agent_finished'].map((source, index) => {
    const rootUser = { id: 'user-root', type: 'user', clientTurnId: 'root', text: 'Root input', createdAt: at(0) };
    const root = { id: 'root-reply', type: 'agent', response: { ok: true, sessionId: 'session', turnId: 'root-turn', clientTurnId: 'root',
      startedAt: at(0), completedAt: at(5), plan: { nextStep: 'done', reply: 'Root done' } } };
    const lineage = { sessionId: 'session', clientTurnId: 'opaque-' + index, turnId: 'run-' + index,
      ...(index === 0 ? { parentClientTurnId: 'root' } : index === 1 ? { parentTurnId: 'root-turn' } : { parentClientTurnId: 'root', parentTurnId: 'root-turn' }),
      continuationSource: source };
    const event = (id, second) => ({ ...lineage, id, sequence: second, kind: 'assistant', timestamp: at(second),
      payload: { phase: 'commentary', summary: id } });
    const timeline = [event('First continuation reply', 7), event('Second continuation reply', 11)];
    const stream = { ...lineage, id: 'live-' + index, type: 'streaming', text: '', createdAt: at(6), timeline };
    const user = { id: 'steer-' + index, type: 'user', clientTurnId: 'input-' + index, text: 'User steering',
      queuedFrom: true, queueStatus: 'steering', createdAt: at(10) };
    let chat = { id: 'chat', sessionId: 'session', items: [rootUser, root, stream, user] };
    applyRuntimeSteerConsumptionDelta([chat], (_id, update) => { chat = update(chat); return true; },
      { ...lineage, type: 'agentRuntimeDelta', consumedSteerInputIds: [user.clientTurnId] });
    const accepted = chat.items[3];
    const response = responseFromRuntimeTurnEvent({ ...lineage, schema: 'vrcforge.runtime_turn_event.v1', startedAt: at(6),
      completedAt: at(12), consumedSteerInputIds: [user.clientTurnId], plan: { nextStep: 'done' }, timeline });
    const settled = { id: 'settled-' + index, type: 'agent', response, timeline };
    const storedUser = { ...JSON.parse(JSON.stringify(accepted)), queuedFrom: false };
    const reopenedUser = JSON.parse(JSON.stringify(accepted));
    const other = { ...stream, id: 'other-' + index, turnId: 'another-runtime-turn' };
    return <div key={source} data-continued-steer-source={source}>{[
      ['live', chat.items], ['settled', [rootUser, root, settled, storedUser]],
      ['reopened', [reopenedUser, stream]], ['ledger-receipt', [storedUser, settled]],
      ['owner-absent', [rootUser, root, other, accepted]],
    ].map(([label, items]) => {
      const projection = projectConversationSteeringMessages(items, [], 'session');
      return <section key={label} data-continued-steer-case={label}>{projection.items.map(item =>
        <div key={item.id} data-continued-steer-item={item.id}><ConversationCard item={item} historyOpen
          runtimeActive={item.type === 'streaming'} interleavedUserMessages={projection.messagesByTurn.get(item)} /></div>)}</section>;
    })}</div>;
  });
}
void initializeI18n().then(() => createRoot(document.getElementById('root')).render(<React.StrictMode><Harness /><QuestionReplay /><ContinuationSteeringReplay /></React.StrictMode>));
` }, alias: { "@tauri-apps/api/event": "./tests/fixtures/desktop-events.mjs" }, bundle: true, write: false, format: "iife", platform: "browser", jsx: "automatic",
 plugins: process.env.VRCFORGE_STEER_CALLER_BASELINE ? [{name:'original-callers',setup(build) {
   build.onLoad({filter: /(?:conversation-card\.tsx|chat-steering-projection\.ts)$/}, async args => ({
     contents: await readFile(join(process.env.VRCFORGE_STEER_CALLER_BASELINE,basename(args.path)),'utf8'),
     loader: args.path.endsWith('.tsx') ? 'tsx' : 'ts', resolveDir: dirname(args.path),
   }));
 }}] : [],
});
const server = createServer((_req, response) => {
  response.setHeader("Content-Type", "text/html");
  response.end(`<div id="root"></div><script>${bundle.outputFiles[0].text.replaceAll("</script", "<\\/script")}</script>`);
});
const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");

async function replayContinuationSteering(page) {
  const sources = page.locator('[data-continued-steer-source]');
  assert.equal(await sources.count(), 3);
  for (const source of await sources.all()) {
    for (const label of ['live', 'settled', 'reopened', 'ledger-receipt']) {
      const view = source.locator(`[data-continued-steer-case="${label}"]`);
      const owner = view.locator('[data-continued-steer-item^="live-"], [data-continued-steer-item^="settled-"]');
      assert.deepEqual(await owner.locator('[data-chat-quote-content]').allTextContents(),
        ['First continuation reply', 'User steering', 'Second continuation reply'], label);
      assert.equal(await view.locator('[data-continued-steer-item^="steer-"]').count(), 0, label);
    }
    const absent = source.locator('[data-continued-steer-case="owner-absent"]');
    assert.equal(await absent.locator('[data-chat-steering-message]').count(), 0);
    assert.equal(await absent.locator('[data-continued-steer-item^="steer-"] [data-user-message-bubble]').textContent(), 'User steering');
  }
}

async function replayContinuationReceiptReplacement(browser, url) {
  for (const order of ['live', 'stored']) {
    const page = await browser.newPage();
    try {
      await page.goto(`${url}?receipt-order=${order}`);
      await page.waitForFunction(() => typeof window.terminal === 'function');
      await page.evaluate(() => window.terminal());
      await page.waitForFunction(() => window.terminalCalls === 1 && window.chat?.items[1]?.type === 'agent');
      const items = await page.evaluate(() => window.chat.items);
      assert.equal(items.filter(item => item.type === 'agent').length, 1, order);
      assert.deepEqual(items[1].response.consumedSteerInputIds, ['confirmed-input'], order);
      assert.equal(items[2].id, 'confirmed', order);
      assert.equal(items[2].queueStatus, undefined, order);
      if (order === 'stored') assert.equal(items[1].response.plan.reply, 'Already stored');
    } finally {
      await page.close();
    }
  }
}

let browser;
try {
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  browser = await chromium.launch({channel: "msedge", headless: true});
  const page = await browser.newPage();
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.waitForFunction(() => typeof window.receipt === "function");
  await page.evaluate(() => window.receipt());
  await page.waitForFunction(() => document.querySelector('[data-id="confirmed"]')?.getAttribute('data-status') === 'ordinary');
  assert.equal(await page.locator('[data-id="pending"]').getAttribute('data-status'), 'steering');
  assert.equal(await page.locator('[data-kind="streaming"]').count(), 1);
  assert.equal(await page.locator('[data-kind="streaming"]').textContent(), 'Current model commentary');
  assert.equal(await page.locator('[data-stop]').count(), 1);
  assert.equal(await page.locator('[data-id="confirmed"]').getAttribute('data-provenance'), 'true');
  assert.equal(await page.locator('[data-real-id="confirmed"] [data-user-message-status]').count(), 0, 'real ConversationCard shows no pending metadata after consumption');
  assert.equal(await page.locator('[data-real-id="pending"] [data-user-message-status="steering"]').count(), 1, 'unconfirmed input retains its visible pending metadata');
  const pendingMetadata=page.locator('[data-real-id="pending"] [data-user-message-status]');
  assert.equal(await pendingMetadata.evaluate(element=>Boolean(element.closest('[data-real-id]').querySelector('[data-user-message-bubble]').compareDocumentPosition(element)&Node.DOCUMENT_POSITION_FOLLOWING)),true,'pending metadata follows the actual message bubble');
  assert.doesNotMatch(await pendingMetadata.getAttribute('class'),/rounded|bg-|border/,'pending metadata has no capsule decoration');
  assert.deepEqual(await page.evaluate(() => window.projectedSteers), ['confirmed'], 'delivered same-turn provenance joins the turn; unconfirmed input stays pending');
  assert.equal(await page.locator('[data-real-cards] [data-conversation-streaming-turn]').count(), 1, 'real streaming Card remains visible');
  assert.equal(await page.evaluate(() => window.terminalCalls), 0);
  await page.evaluate(() => { window.wrongSession(); window.receipt(); });
  assert.equal(await page.locator('[data-id="pending"]').getAttribute('data-status'), 'steering');
  await page.evaluate(() => sessionStorage.setItem("savedChat", JSON.stringify(window.chat)));
  await page.reload();
  await page.waitForFunction(() => typeof window.receipt === "function");
  assert.deepEqual(await page.evaluate(() => window.projectedSteers), ["confirmed"]);
  assert.equal(await page.locator('[data-id="confirmed"][data-status="ordinary"]').count(), 1);
  assert.equal(await page.locator('[data-id="pending"][data-status="steering"]').count(), 1);
  await page.evaluate(() => window.finish());
  await page.waitForFunction(() => !document.querySelector('[data-stop]'));
  await page.evaluate(() => window.terminal());
  await page.waitForFunction(() => document.querySelector('[data-kind="agent"]')?.textContent === 'Final response');
  assert.equal(await page.locator('[data-kind="agent"]').count(), 1);
  assert.equal(await page.locator('[data-id="confirmed"]').getAttribute('data-provenance'), 'false');
  const questionReplay = page.locator('[data-question-steer-replay]');
  const continuation = questionReplay.locator('[data-conversation-streaming-turn]');
  assert.deepEqual(await continuation.locator('[data-chat-quote-content]').allTextContents(), [
    'Reviewing the outfit.', 'Please fix the body texture.', 'I will fix the body texture first.',
  ], 'consumed input belongs between the earlier commentary and its visible response');
  assert.equal(await questionReplay.locator('[data-chat-steering-message]').count(), 1, 'consumed input appears once inside the continuation');
  assert.equal(await questionReplay.locator('[data-user-message-status="steering"]').count(), 1, 'pending input stays pending outside the continuation');
  const replyId = await page.locator('[data-kind="agent"]').getAttribute('data-id');
  assert.equal(replyId, "runtime-reply-active-turn", "live continuation uses the app-owned ID without a secret prefix");
  await page.evaluate(() => window.dispatchCancel());
  assert.deepEqual(await page.evaluate(() => window.receiptLog), [
    ["followup", "server-turn"], ["patch", "server-turn", undefined], ["deliver", "server-turn", true],
    ["patch", "other-turn", "cancel_requested"],
    ["notify", "first"], ["question", "first", true],
    ["notify", "second", "third"], ["question", "second", true], ["question", "third", true],
  ]);
  await replayContinuationSteering(page);
  await replayContinuationReceiptReplacement(browser, `http://127.0.0.1:${server.address().port}`);
  console.log('live consumed-ID delta: pending becomes ordinary; active stream/Stop remain; unconfirmed retained; final still delivered');
} finally {
  await browser?.close(); await new Promise(resolve => server.close(resolve));
}
