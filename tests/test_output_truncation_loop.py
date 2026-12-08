import json
from copy import deepcopy

import pytest

from agent_output_truncation import CONTINUE_MESSAGE, OUTPUT_FEEDBACK_PREFIX, OutputTruncation
from responses_native_protocol import build_responses_input
from backend.agent.contracts import PlannerModelResult
from tests.test_native_runtime_gateway import setup_gateway, run, call


def scripted(tmp_path, responses):
    gateway, model, invoked = setup_gateway(tmp_path, [])
    iterator = iter(responses)
    def plan(request):
        model.requests.append(deepcopy(request))
        return next(iterator)
    model.plan_native = plan
    return gateway, model, invoked


def response(text='', *, length=False, calls=None, metadata=None, message_id=None):
    receipt = {
        'role': 'assistant', 'content': text or None, 'tool_calls': calls or [],
    }
    if message_id is not None:
        receipt['responses_output'] = [{
            'type': 'message', 'role': 'assistant', 'id': message_id, 'phase': 'final_answer',
            'content': [{'type': 'output_text', 'text': text}],
        }]
    return PlannerModelResult('', assistant_message=receipt,
        finish_reason='length' if length else 'tool_calls' if calls else 'stop',
        truncation=metadata or {})


def test_text_continuation_is_hidden_durable_and_one_final(tmp_path):
    gateway, model, _ = scripted(tmp_path, [response('第一段', length=True), response('第二段')])
    result = run(gateway, tmp_path)
    assert result['plan']['reply'] == '第一段第二段'
    assert len(model.requests) == 2
    followup = model.requests[1]['messages']
    assert [m for m in followup if m.get('content') == CONTINUE_MESSAGE] == [
        {'role': 'system', 'content': CONTINUE_MESSAGE},
    ]
    wire = build_responses_input(followup)
    assert [m for m in wire if m.get('content') == CONTINUE_MESSAGE] == [
        {'role': 'developer', 'content': CONTINUE_MESSAGE},
    ]
    assert not any('上条回复因' in str(e) for e in result['timeline'])
    snapshot = next(iter(gateway.runtime_sessions._native_conversations.values()))
    from tests.test_native_history_storage import owner
    restored = owner(gateway.audit_dir / 'native-history').native_conversation('native-session', binding=snapshot['binding'])
    assert restored and {'role': 'system', 'content': CONTINUE_MESSAGE} in restored['messages']


@pytest.mark.parametrize('phase_aware', [False, True])
def test_fourth_truncation_keeps_exact_fragments_and_emits_one_final(tmp_path, phase_aware):
    fragments = ['    first', ' second', '\n\nthird', ' fourth ']
    gateway, model, _ = scripted(tmp_path, [
        response(fragment, length=True, message_id=f'provider-{i}' if phase_aware else None)
        for i, fragment in enumerate(fragments)
    ])
    live = []
    gateway.turns._runtime_timeline_changed = live.append
    result = run(gateway, tmp_path)
    assert len(model.requests) == 4
    plan = result['plan']
    assert plan['reason'] == 'output_length_limit'
    assert plan['outputTruncation'] == {'reason': 'output_limit_exhausted', 'extensions': 3}
    original = ''.join(fragments)
    assert plan['reply'] == plan['summary'] == original
    message_id = 'provider-3' if phase_aware else f"output-continuation-final:{result['turnId']}"
    assert plan['publicMessages'] == [{'id': message_id, 'text': original, 'phase': 'final_answer'}]
    finals = [event for event in result['timeline'] if event['kind'] == 'assistant']
    assert len(finals) == 1
    assert finals[0]['payload']['messageId'] == message_id
    assert finals[0]['payload']['summary'] == original
    assert [item['timelineEvent'] for item in live if item['timelineEvent']['kind'] == 'assistant'] == finals
    assert not plan.get('plannerFailed')


def test_retained_truncation_survives_an_existing_invalid_argument_terminal(tmp_path):
    invalid = call('bad-read', 'vrcforge_read_text_file', {'path': 'test.txt'})['tool_calls'][0]
    invalid['function']['arguments'] = json.dumps({
        'tool': 'vrcforge_read_text_file', 'parameters': {'path': ['test.txt']},
    })
    gateway, _, invoked = scripted(tmp_path, [
        response(calls=[invalid]), *[response(str(i), length=True) for i in range(4)],
    ])
    gateway._tools['vrcforge_read_text_file'].category = 'read/debug'
    result = run(gateway, tmp_path, maxAgenticTurns=8)
    plan = result['plan']
    assert not invoked
    assert plan['nextStep'] == 'planner_failed'
    assert plan['plannerFailure']['code'] == 'planner_invalid_response'
    assert plan['reply'] == plan['summary'] == '0123'
    assert plan['publicMessages'][0]['text'] == '0123'
    assert plan['outputTruncation'] == {'reason': 'output_limit_exhausted', 'extensions': 3}


def test_empty_truncation_increases_limit_without_continue_message(tmp_path):
    gateway, model, _ = scripted(tmp_path, [
        response(length=True, metadata={'maxOutputTokens': 8, 'modelMaxOutputTokens': 32}), response('done')])
    result = run(gateway, tmp_path)
    assert result['plan']['reply'] == 'done'
    assert model.requests[1]['_maxOutputTokens'] == 16
    assert not any(m.get('hidden') for m in model.requests[1]['messages'])


def test_empty_fourth_truncation_keeps_text_from_previous_extensions(tmp_path):
    gateway, model, _ = scripted(tmp_path, [
        response('First ', length=True), response('second ', length=True),
        response('third', length=True), response(length=True),
    ])
    result = run(gateway, tmp_path)
    assert len(model.requests) == 4
    plan = result['plan']
    assert plan['reply'] == plan['summary'] == 'First second third'
    assert plan['outputTruncation'] == {'reason': 'output_limit_exhausted', 'extensions': 3}
    assert [message['text'] for message in plan['publicMessages']] == ['First second third']


def test_empty_truncation_at_model_limit_stops(tmp_path):
    gateway, model, _ = scripted(tmp_path, [response(length=True, metadata={'maxOutputTokens': 32, 'modelMaxOutputTokens': 32})])
    result = run(gateway, tmp_path)
    assert len(model.requests) == 1
    assert result['plan']['reason'] == 'output_length_limit'
    assert result['plan']['reply'] == ''
    assert result['plan']['businessStatus']['code'] == 'output_length_limit'
    assert not any(event['kind'] == 'assistant' for event in result.get('timeline', []))


def test_provider_disconnect_after_truncation_preserves_model_text(tmp_path):
    gateway, model, _ = scripted(tmp_path, [response('  已经取得的结果。\n', length=True)])
    next_response = model.plan_native

    def plan(request):
        if model.requests:
            raise ConnectionError('fixture stream disconnected')
        return next_response(request)

    model.plan_native = plan
    result = run(gateway, tmp_path)
    assert result['plan']['reply'] == '  已经取得的结果。\n'
    assert result['plan']['hardError']['code'] == 'provider_connection_failed'
    finals = [event['payload']['summary'] for event in result['timeline'] if event['kind'] == 'assistant']
    assert finals == ['  已经取得的结果。\n']


def test_truncation_never_treats_a_host_reply_as_a_model_fragment():
    result = OutputTruncation(parts=[' first']).finish({
        'reply': 'host notice',
        'summary': 'host summary',
        'hardError': {'code': 'provider_timeout', 'message': 'host notice'},
    }, turn_id='fixture')
    assert result['reply'] == ' first'
    assert result['publicMessages'] == [{
        'id': 'output-continuation-final:fixture', 'phase': 'final_answer', 'text': ' first',
    }]
    assert result['hardError']['message'] == 'host notice'


def test_complete_tools_execute_discarded_call_never_enters_history(tmp_path):
    calls = [call(str(i), 'vrcforge_read_text_file', {'path': f'{i}.txt'})['tool_calls'][0] for i in range(2)]
    dropped = {'id': 'third', 'name': 'call_tool', 'arguments': '{"tool":',
               'reason': '输出长度上限，调用块未结束', 'suggestion': '拆成更小的调用重发'}
    gateway, model, invoked = scripted(tmp_path, [response(length=True, calls=calls, metadata={'discardedToolCalls': [dropped]}), response('已读两个文件')])
    result = run(gateway, tmp_path)
    assert len(invoked) == 2
    assert len(model.requests) == 2
    messages = model.requests[-1]['messages']
    ids = [c['id'] for m in messages for c in m.get('tool_calls', [])]
    results = [m['tool_call_id'] for m in messages if m['role'] == 'tool']
    assert set(ids) == set(results) == {'0', '1'}
    feedback_message = next(m for m in messages if str(m.get('content')).startswith(OUTPUT_FEEDBACK_PREFIX))
    assert feedback_message['role'] == 'system' and feedback_message['runtimeObservation'] is True
    feedback = feedback_message['content']
    assert feedback.startswith(OUTPUT_FEEDBACK_PREFIX)
    assert 'third' in feedback and '未执行' in feedback and 'fixture-body' in feedback
    assert result['plan']['reply'] == '已读两个文件'


def test_final_continuation_preserves_boundary_whitespace(tmp_path):
    gateway, model, _ = scripted(tmp_path, [response('hello', length=True), response(' world')])
    assert run(gateway, tmp_path)['plan']['reply'] == 'hello world'


def test_three_truncations_then_final_completes(tmp_path):
    gateway, model, _ = scripted(tmp_path, [response(str(i), length=True) for i in range(3)] + [response('done')])
    result = run(gateway, tmp_path)
    assert result['plan']['reply'] == '012done'
    assert result['plan']['nextStep'] == 'done'
    assert len(model.requests) == 4


def test_output_limit_is_normal_waiting_terminal():
    from backend.agent.settlement import terminal_turn_status
    status = terminal_turn_status({'nextStep': 'output_length_limit'})
    assert status['status'] == 'waiting_user'
    assert not status.get('error')


def test_empty_completed_continuation_keeps_prior_text_and_skips_empty_history(tmp_path):
    gateway, model, _ = scripted(tmp_path, [response('already complete', length=True), response()])
    result = run(gateway, tmp_path)
    assert result['plan']['nextStep'] == 'done'
    assert result['plan']['reply'] == 'already complete'
    snapshot = next(iter(gateway.runtime_sessions._native_conversations.values()))
    assert all(m.get('content') or m.get('tool_calls') for m in snapshot['messages'] if m['role'] == 'assistant')


def test_long_truncated_arguments_do_not_hide_frontend_reason_or_suggestion(tmp_path):
    dropped = {'id': 'partial', 'name': 'call_tool', 'arguments': '{"large":"' + 'x' * 4000}
    gateway, _, invoked = scripted(tmp_path, [response(length=True, metadata={'discardedToolCalls': [dropped]}), response('Please retry smaller')])
    result = run(gateway, tmp_path)
    notice = next(e['payload']['summary'] for e in result['timeline'] if e['kind'] == 'tool_result')
    assert 'call_tool' in notice and 'large' in notice
    assert '输出长度上限' in notice and '建议' in notice and '更小' in notice
    assert invoked == []
