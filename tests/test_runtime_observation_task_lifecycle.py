import pytest
from backend.agent import retry as agent_retry
from agent_tool_result_contract import normalize_agent_tool_result
from agent_task_loop import AgentTaskLoop


def receipt(status='pending', **patch):
    return {'schema':'vrcforge.runtime_observation.v1','jobId':'a'*32,'avatarPath':'Avatar','coreIdentity':'project|instance',
        'status':status,'ok':True,'verified':status=='completed','mutationStarted':True,'commitState': 'pending' if status=='pending' else 'runtime_observed',
        **({'readback':{'jobId':'a'*32}} if status=='completed' else {}), **patch}


def record(loop, tool, raw):
    return loop.record_action(kind='write' if tool.endswith('start_runtime_observation') else 'skill',tool=tool,arguments={'jobId':raw['jobId']},raw_result=raw,
        outcome=normalize_agent_tool_result(raw,fallback_summary='observation',write=tool.endswith('start_runtime_observation')))


def test_early_final_waits_for_the_original_job_until_verified_read():
    loop = AgentTaskLoop("observe")
    job = "a" * 32
    start = record(loop, "vrcforge_start_runtime_observation", receipt())
    waiting = loop.gate_terminal({"nextStep": "done", "reply": "Finished"})
    assert waiting["nextStep"] != "done"
    assert waiting["completionGate"]["pollTarget"] == job
    record(loop, "vrcforge_get_runtime_observation", receipt("completed"))
    assert start["actionId"] in loop.completed_action_ids()
    assert loop.gate_terminal({"nextStep": "done"})["nextStep"] == "done"


def test_pending_is_pollable_and_same_job_verified_poll_closes_start_obligation():
    loop=AgentTaskLoop('observe')
    start=record(loop,'vrcforge_start_runtime_observation',receipt())
    assert start['outcome']['status']=='pending'
    assert start['status']=='running' and start['runtimeStatus']=='polling'
    assert start['actionId'] not in loop.completed_action_ids()
    record(loop,'vrcforge_get_runtime_observation',receipt('completed'))
    assert start['actionId'] in loop.completed_action_ids()


@pytest.mark.parametrize('patch',[{'jobId':'b'*32},{'avatarPath':'Other'},{'coreIdentity':'other-instance'},{'verified':False},{'readback':None}])
def test_unrelated_or_unverified_poll_cannot_close_start(patch):
    loop=AgentTaskLoop('observe')
    start=record(loop,'vrcforge_start_runtime_observation',receipt())
    record(loop,'vrcforge_get_runtime_observation',receipt('completed',**patch))
    assert start['actionId'] not in loop.completed_action_ids()


def test_pending_approval_still_requires_user():
    value={'status':'pending','ok':True,'approval':{'id':'approval'}}
    assert normalize_agent_tool_result(value,fallback_summary='approval',write=True)['status']=='awaiting_approval'


@pytest.mark.parametrize("ending", ["completed", "failed", "unavailable", "timeout"])
def test_harness_reads_same_job_after_early_model_final(tmp_path, monkeypatch, ending):
    import json
    import agent_tool_wait
    from agent_tool_wait import await_tool_observation
    from tests.test_native_runtime_gateway import call, setup_gateway
    from tests.test_native_permission_modes import _set_mode
    from tests.test_native_approval_success import _project

    project = _project(tmp_path)
    start, poll = "vrcforge_start_runtime_observation", "vrcforge_get_runtime_observation"
    arguments = {"projectPath": str(project), "jobId": "a" * 32, "avatarPath": "Avatar"}
    target = {"tool": poll, "arguments": arguments}

    def review_poll_result(request):
        if ending == "timeout":
            history = json.dumps(request["messages"])
            assert "tool_poll_timeout" in history and arguments["jobId"] in history
        return {"role": "assistant", "content": "Checked the job result."}

    gateway, model, _ = setup_gateway(tmp_path, [
        call("start", start, {"projectPath": str(project), "avatarPath": "Avatar"}),
        {"role": "assistant", "content": "The job is complete."},
        review_poll_result,
    ])
    _set_mode(gateway, "roslyn_full_auto")
    calls = []

    def begin(_):
        calls.append("start")
        return receipt(nextAction=target)

    events = []
    gateway.turns._runtime_status_changed = events.append

    def read(actual):
        assert events[-1]["phase"] == "running_tool" and events[-1]["runningTool"] == poll
        calls.append("poll")
        assert all(actual.get(key) == value for key, value in arguments.items())
        if calls.count("poll") == 1 or ending == "timeout":
            return receipt()
        if ending == "unavailable":
            return receipt("completed", jobId="b" * 32)
        return receipt(ending, ok=ending == "completed")

    gateway.register_tool(start, "When to use: start once. When NOT to use: poll.", "write", begin, write=True)
    gateway.approval_transactions.register_write_handler(start, "Start observation", "medium", begin,
                                                         pre_write_checkpoint_required=False)
    gateway.register_tool(poll, "When to use: poll. When NOT to use: start.", "plan/preview", read, polling=True, write=False)
    clock = [0.0]

    def wait(seconds, **_):
        clock[0] += seconds
        return True

    monkeypatch.setattr(agent_retry, "wait_for_provider_retry", wait)
    monkeypatch.setattr(agent_tool_wait, "await_tool_observation",
                        lambda read, wait, **kwargs: await_tool_observation(
                            read, wait, **{**kwargs, "timeout": 2, "clock": lambda: clock[0]},
                        ))
    result = gateway.turns.run_turn({
        "message": "Observe once and inspect the result", "sessionId": "auto-observation",
        "clientTurnId": "auto-observation-turn", "projectRoot": str(project), "maxAgenticTurns": 5,
    })
    assert calls == ["start", "poll", "poll"]
    assert result["plan"]["nextStep"] == {
        "completed": "done", "failed": "tool_failed", "timeout": "waiting_for_tool",
        "unavailable": "waiting_for_tool",
    }[ending]
    if ending in {"timeout", "unavailable"}:
        gate = result["plan"]["completionGate"]
        assert gate["status"] == "unknown" and gate["pollTarget"] == target
        assert gate["why"] and gate["next"]["instruction"]
        assert gate["reason"] == ("tool_poll_timeout" if ending == "timeout" else "tool_observation_unavailable")
        assert len(model.requests) == (3 if ending == "timeout" else 2)
    else:
        assert len(model.requests) == 3
        launched = next(action for action in result["task"]["actions"] if action["tool"] == start)
        verified = next(action for action in result["task"]["actions"] if action["tool"] == poll)
        assert launched["completionReadActionId"] == verified["actionId"]
        assert launched["status"] == ("completed" if ending == "completed" else "failed")

@pytest.mark.parametrize("premature_replies", [0, 1, 2])
def test_native_pending_start_without_route_can_use_registered_status_read(tmp_path, monkeypatch, premature_replies):
    from tests.test_native_runtime_gateway import setup_gateway, call, finish
    from tests.test_native_permission_modes import _set_mode
    from tests.test_native_approval_success import _project
    project = _project(tmp_path)
    start, poll = 'vrcforge_start_runtime_observation', 'vrcforge_get_runtime_observation'
    gateway, model, _ = setup_gateway(tmp_path, [
        call('start', start, {'projectPath':str(project), 'avatarPath':'Avatar'}),
        *([{"role": "assistant", "content": "The job is complete."}] * premature_replies),
        call('poll', poll, {'jobId':'a'*32}),
        call('verify', poll, {'jobId':'a'*32}), finish])
    _set_mode(gateway, 'roslyn_full_auto')
    calls=[]
    def begin(args): calls.append('start'); return receipt()
    def read(args):
        calls.append('poll')
        assert args["jobId"] == "a"*32
        return receipt('completed' if calls.count('poll') == 2 else 'pending')
    gateway.register_tool(start,'When to use: start observation. When NOT to use: poll.','write',begin,write=True)
    gateway.approval_transactions.register_write_handler(start,'Start observation','medium',begin,pre_write_checkpoint_required=False)
    gateway.register_tool(poll,'When to use: poll observation. When NOT to use: start.','plan/preview',read,polling=True, write=False)
    monkeypatch.setattr(agent_retry, "wait_for_provider_retry", lambda *_args, **_kwargs: True)
    result=gateway.turns.run_turn({'message':'Observe once and inspect the result','sessionId':'observation-session','clientTurnId':'observation-turn',
        'projectRoot':str(project),'maxAgenticTurns':5})
    if premature_replies == 2:
        assert calls == ['start'] and len(model.requests) == 3
        assert result['plan']['nextStep'] == 'paused'
        assert result['plan']['reason'] == 'tool_poll_required'
        assert result['plan']['completionGate']['pollTarget'] == 'a'*32
        return
    assert calls==['start','poll','poll'], str({k: result['plan'].get(k) for k in ('summary','reply','plannerFailure')})
    assert result['plan']['nextStep']=='done', str((result['plan'].get('completionGate'), result['task']['actions'], result['task']['requirements']))
    assert len(model.requests)==4 + premature_replies





@pytest.mark.parametrize('state', ['partial','failed'])
def test_failed_terminal_poll_closes_running_job_as_failed(state):
    loop=AgentTaskLoop('observe')
    start=record(loop,'vrcforge_start_runtime_observation',receipt())
    record(loop,'vrcforge_get_runtime_observation',receipt(state,ok=False,verified=False))
    action=next(a for a in loop.planner_projection()['actions'] if a['actionId']==start['actionId'])
    assert action['status']=='failed'
    assert start['actionId'] not in loop.completed_action_ids()


def test_user_cancelled_observation_poll_distinguishes_cancelled_from_failed(monkeypatch):
    import contextlib
    from agent_tool_result_contract import normalize_agent_tool_result
    from backend.common import values as backend_values
    from backend.unity import observation

    def run_poll(core_payload):
        monkeypatch.setattr(observation, 'load_dashboard_settings', lambda _r: {})
        monkeypatch.setattr(observation, 'build_agent_connection_request', lambda _a: {})
        monkeypatch.setattr(observation, 'invoke_unity_mcp', lambda *_a, **_k: dict(core_payload))
        monkeypatch.setattr(backend_values, 'extract_tool_result_payload', lambda value: value)
        monkeypatch.setattr(observation, 'bound_editor_readback', lambda _a: contextlib.nullcontext())
        raw = observation.runtime_observation_status_raw({'jobId': 'a'*32, 'avatarPath': 'PipelineRobot'})
        return raw, normalize_agent_tool_result(raw, tool_name='vrcforge_get_runtime_observation', write=False)

    base = {
        'schema': 'vrcforge.runtime_observation.v1', 'jobId': 'a'*32, 'avatarPath': 'PipelineRobot',
        'coreIdentity': 'project|instance', 'status': 'partial', 'requestedFrameCount': 4, 'sampledFrameCount': 1,
        'coverageComplete': False, 'restoration': [{'parameterName': 'PipelineMA', 'restored': True}],
    }
    cancelled_raw, cancelled_out = run_poll({**base, 'taskReceipts': [{'status': 'partial', 'error': 'cancelled_by_user'}]})
    failed_raw, failed_out = run_poll({**base, 'error': 'play_mode_ended', 'taskReceipts': [{'status': 'partial', 'error': 'play_mode_ended'}]})

    assert cancelled_raw['ok'] is False and cancelled_raw['verified'] is False and cancelled_raw['readbackState'] == 'cancelled'
    assert cancelled_out['status'] == 'cancelled' and cancelled_out['jobStatus'] == 'partial'
    assert cancelled_out['reason'] == 'cancelled_by_user' and not cancelled_out.get('committed')
    assert cancelled_out['next']['action'] == 'follow_instruction'
    assert failed_out['status'] == 'failed' and failed_raw['readbackState'] == 'failed'

    loop = AgentTaskLoop('observe')
    start = record(loop, 'vrcforge_start_runtime_observation', receipt(avatarPath='PipelineRobot'))
    loop.record_action(kind='read', tool='vrcforge_get_runtime_observation', arguments={'jobId': 'a'*32},
                       raw_result=cancelled_raw, outcome=cancelled_out)
    action = next(a for a in loop.planner_projection()['actions'] if a['actionId'] == start['actionId'])
    assert action['status'] == 'cancelled' and start['actionId'] not in loop.completed_action_ids()


def test_completed_observation_does_not_clear_earlier_unknown_write_failure():
    loop=AgentTaskLoop('observe')
    old=loop.record_action(kind='write',tool='vrcforge_instantiate_prefab',arguments={},raw_result={'ok':False},
        outcome={'status':'failed','summary':'unknown write'})
    record(loop,'vrcforge_start_runtime_observation',receipt())
    record(loop,'vrcforge_get_runtime_observation',receipt('completed'))
    assert next(a for a in loop.planner_projection()['actions'] if a['actionId']==old['actionId'])['status']=='failed'
    assert loop.gate_terminal({'nextStep':'done'})['nextStep']!='done'
