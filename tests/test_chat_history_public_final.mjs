import assert from 'node:assert/strict';
import test from 'node:test';
import { readFile } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { build } from 'esbuild';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const bundled = await build({
  stdin: { contents: 'export { buildChatHistory, visibleAgentDialogueText } from "./src/lib/conversation-utils.ts";', resolveDir: root, loader: 'ts' },
  bundle: true, write: false, platform: 'node', format: 'esm',
});
const { buildChatHistory, visibleAgentDialogueText } = await import(`data:text/javascript;base64,${Buffer.from(bundled.outputFiles[0].contents).toString('base64')}`);
const event = (id, sequence, phase, text) => ({ id, sequence, timestamp: '2026-01-01T00:00:00Z', kind: 'assistant', payload: { phase, summary: text, status: 'done' } });
const history = response => buildChatHistory([{ id: 'turn', type: 'agent', response }], key => key);

test('history preserves the visible explicit blocked final after completion guard changes reply', () => {
  const response = { plan: { reply: 'Completion unverified.', summary: 'Generic guard.', completionClaim: { satisfied: false } }, timeline: [event('progress', 0, 'commentary', 'Inspecting controls.'), event('final', 1, 'final_answer', 'Blocked by stale scan evidence. No project writes were made.')] };
  const original = structuredClone(response);
  assert.deepEqual(history(response), [{ role: 'agent', text: 'Blocked by stale scan evidence. No project writes were made.' }]);
  assert.deepEqual(response, original, 'history projection must not change the completion gate or stored evidence');
});

test('uses timeline sequence and explicit final phase, never a later commentary paragraph', () => {
  const response = { plan: { reply: 'fallback' }, timeline: [event('comment', 3, 'commentary', 'Later progress.'), event('final2', 2, 'final_answer', 'Second final.'), event('final1', 1, 'final_answer', 'First final.')] };
  assert.equal(visibleAgentDialogueText(response), 'Second final.');
});

test('public messages supply the explicit final when no timeline final exists', () => {
  const response = { plan: { reply: 'guard', publicMessages: [{ id: 'a', phase: 'commentary', text: 'Working.' }, { id: 'b', phase: 'final_answer', text: 'Exact public final.' }] } };
  assert.equal(visibleAgentDialogueText(response), 'Exact public final.');
});

test('timeline final follows the visible projection before an unprojected public message', () => {
  const response = { plan: { reply: 'guard', publicMessages: [{ phase: 'final_answer', text: 'Unprojected final.' }] }, timeline: [event('final', 0, 'final_answer', 'Visible final.')] };
  assert.equal(visibleAgentDialogueText(response), 'Visible final.');
});

test('phase-tagged commentary alone is not promoted into history', () => {
  assert.deepEqual(history({ plan: { reply: 'Duplicated progress.' }, timeline: [event('comment', 0, 'commentary', 'Duplicated progress.')] }), []);
  assert.deepEqual(history({ plan: { reply: 'Duplicated progress.', publicMessages: [{ phase: 'commentary', text: 'Duplicated progress.' }] } }), []);
});

test('structured commentary followed by unphased status-done final is retained', () => {
  const response = {
    plan: { reply: 'fallback should not win' },
    timeline: [
      event('comment', 0, 'commentary', 'Inspecting the current state.'),
      { id: 'final-done', sequence: 1, timestamp: '2026-01-01T00:00:01Z', kind: 'assistant', payload: { summary: 'Actual terminal answer.', status: 'done' } },
    ],
  };
  assert.deepEqual(history(response), [{ role: 'agent', text: 'Actual terminal answer.' }]);
});

test('legacy protocols without recognized phases keep reply then summary fallback', () => {
  assert.equal(visibleAgentDialogueText({ plan: { reply: 'Legacy reply.', summary: 'Legacy summary.' }, timeline: [event('old', 0, undefined, 'Old timeline.')] }), 'Legacy reply.');
  assert.equal(visibleAgentDialogueText({ plan: { summary: 'Legacy summary.' } }), 'Legacy summary.');
});

for (const status of ['tool_failed', 'needs_user_action', 'planner_failed', 'loop_suppressed']) {
  test(`runtime terminal ${status} preserves the actual reply after commentary`, () => {
    const response = {plan: {reply: 'The tool failed; the outfit remains unfinished.', nextStep: status}, timeline: [
      event('comment', 0, 'commentary', 'Checking the outfit.'),
      {id:'terminal',sequence:1,timestamp:'2026-01-01T00:00:01Z',kind:'assistant',payload:{summary:'The tool failed; the outfit remains unfinished.',status}},
    ]};
    assert.equal(visibleAgentDialogueText(response), response.plan.reply);
  });
}

const runtimeEvent = (id, sequence, kind, payload) => ({ id, sequence, timestamp: '2026-01-01T00:00:00Z', kind, payload });
const cancelledWorkTimeline = [
  event('comment', 0, 'commentary', '已读取 fixture，正在核对调参块。'),
  runtimeEvent('call-1', 1, 'tool_call', { actionId: 'action-1', tool: 'vrcforge_read_text_file', status: 'dispatched' }),
  runtimeEvent('result-1', 2, 'tool_result', { actionId: 'action-1', tool: 'vrcforge_read_text_file', status: 'ok', summary: 'read fixture' }),
];
const cancelledResponse = {
  plan: { summary: 'Runtime turn was cancelled by the user.', reply: 'Request cancelled.', nextStep: 'cancelled' },
  timeline: cancelledWorkTimeline,
};

test('cancelled turn history keeps the marker, model words, and completed work instead of the placeholder', () => {
  const entries = history(cancelledResponse);
  assert.equal(entries.length, 1);
  assert.equal(entries[0].role, 'agent');
  assert.match(entries[0].text, /Runtime turn was cancelled by the user\./);
  assert.match(entries[0].text, /已读取 fixture，正在核对调参块。/);
  assert.match(entries[0].text, /read_text_file \(ok\)/);
  assert.ok(!entries[0].text.includes('Request cancelled.'), 'the content-free placeholder must not reach the next model turn');
});

test('cancelled turn keeps intermediate commentary and completed work without promoting placeholder text', () => {
  const commentary = event('comment-only', 0, 'commentary', 'Intermediate check.');
  const response = { ...cancelledResponse, timeline: [
    commentary,
    runtimeEvent('call-1', 1, 'tool_call', { actionId: 'action-1', tool: 'vrcforge_read_text_file', status: 'dispatched' }),
    runtimeEvent('result-1', 2, 'tool_result', { actionId: 'action-1', tool: 'vrcforge_read_text_file', status: 'ok', summary: 'read fixture' }),
  ] };
  const text = visibleAgentDialogueText(response);
  assert.match(text, /Intermediate check\./);
  assert.match(text, /Runtime turn was cancelled by the user\./);
  assert.match(text, /read_text_file \(ok\)/);
});

test('a turn that finished its accepted final before cancellation keeps that final answer', () => {
  const response = { ...cancelledResponse, timeline: [
    ...cancelledWorkTimeline,
    event('final', 3, 'final_answer', '检查完成，调参块保持原样。'),
  ] };
  assert.equal(visibleAgentDialogueText(response), '检查完成，调参块保持原样。');
});

test('frontend-aborted cancelled turns keep partial dialogue as the reply', () => {
  const response = { plan: { summary: '已取消', reply: '已定位到调参块，准备写入。', nextStep: 'cancelled' }, timeline: [] };
  const text = visibleAgentDialogueText(response);
  assert.match(text, /已取消/);
  assert.match(text, /已定位到调参块，准备写入。/);
});

test('cancelled legacy turn keeps unphased progress narration in history', () => {
  const response = {
    plan: { summary: 'Runtime turn was cancelled by the user.', reply: 'Request cancelled.', nextStep: 'cancelled' },
    timeline: [
      runtimeEvent('update-1', 0, 'assistant', { label: 'Assistant update', summary: '正在检查材质配置。', status: 'progress' }),
      runtimeEvent('call-1', 1, 'tool_call', { actionId: 'action-1', tool: 'vrcforge_search_text', status: 'dispatched' }),
      runtimeEvent('result-1', 2, 'tool_result', { actionId: 'action-1', tool: 'vrcforge_search_text', status: 'ok', summary: 'found' }),
    ],
  };
  const entries = history(response);
  assert.equal(entries.length, 1);
  assert.match(entries[0].text, /Runtime turn was cancelled by the user\./);
  assert.match(entries[0].text, /正在检查材质配置。/);
  assert.match(entries[0].text, /search_text \(ok\)/);
  assert.ok(!entries[0].text.includes('Request cancelled.'));
});

// The gateway projects its cancellation placeholder as an assistant timeline
// event — unphased in older builds, phase="final_answer" in current builds.
// Neither shape may win the final-answer path or leak into history.
for (const [id, placeholderPayload] of [
  ['unphased', { label: 'Assistant', summary: 'Request cancelled.', status: 'cancelled' }],
  ['phased', { label: 'Assistant', summary: 'Request cancelled.', status: 'cancelled', phase: 'final_answer' }],
]) {
  test(`cancelled turn ignores the ${id} gateway placeholder final event`, () => {
    const response = {
      plan: { summary: 'Runtime turn was cancelled by the user.', reply: 'Request cancelled.', nextStep: 'cancelled' },
      timeline: [
        runtimeEvent('marker', 0, 'assistant', placeholderPayload),
        runtimeEvent('call-1', 1, 'tool_call', { actionId: 'action-1', tool: 'vrcforge_read_text_file', status: 'dispatched' }),
        runtimeEvent('result-1', 2, 'tool_result', { actionId: 'action-1', tool: 'vrcforge_read_text_file', status: 'ok', summary: 'read fixture' }),
      ],
    };
    const entries = history(response);
    assert.equal(entries.length, 1);
    assert.match(entries[0].text, /Runtime turn was cancelled by the user\./);
    assert.match(entries[0].text, /read_text_file \(ok\)/);
    assert.ok(!entries[0].text.includes('Request cancelled.'), 'the placeholder event must not reappear as model words');
  });
}
