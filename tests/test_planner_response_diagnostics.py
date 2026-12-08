import json

import pytest

from backend.agent.contracts import PlannerModelResult
from backend.agent.responses import parse_llm_plan_response
from test_runtime_planner_service import FakeModel, service


@pytest.mark.parametrize("raw", [
    '{"action":"reply","reply":"first\nsecond","completion_claim":{"satisfied":true}}',
    '{"broken":, "nested":{"action":"reply","reply":"must not run"}}',
    '[{"action":"reply","reply":"must not run"}]',
])
def test_malformed_or_nonobject_outer_response_cannot_select_nested_object(raw):
    assert parse_llm_plan_response(raw) is None


@pytest.mark.parametrize("wrapper", ["{}", "Here is the plan:\n{}\nDone.", "```json\n{}\n```"])
def test_valid_outer_envelope_remains_supported(wrapper):
    payload = {"action": "reply", "reply": "line one\nline two", "completion_claim": {"satisfied": True}}
    assert parse_llm_plan_response(wrapper.format(json.dumps(payload))) == payload


def failure(raw):
    return service(model=FakeModel(PlannerModelResult(raw)))._llm_plan_agent_turn("continue", {}, [])["plannerFailure"]["invalidResponse"]


def test_invalid_response_preserves_whitespace_and_exact_json_error_location():
    raw = ' \n```json\n{"action":"reply","reply":"first\n\tsecond","completion_claim":{"satisfied":true}}\n```'
    result = failure(raw)
    assert result["stage"] == "json_object_parse"
    assert result["preview"] == raw
    try:
        json.JSONDecoder().raw_decode(raw, raw.index("{"))
    except json.JSONDecodeError as error:
        assert result["jsonError"] == {"reason": error.msg, "position": error.pos, "line": error.lineno, "column": error.colno}
    assert result["selectedKeys"] == []


def test_diagnostics_redact_secrets_and_bound_preview_and_selected_keys():
    secret = "sk-" + "a" * 40
    raw = json.dumps({"action": "unknown", secret: "private", "reply": "api_key=" + secret + "\n" + "x" * 2000})
    result = failure(raw)
    assert result["stage"] == "action_validation"
    assert len(result["preview"]) <= 1200
    assert result["selectedKeys"] == ["action", secret, "reply"]
    from backend.host.composition import DIAGNOSTICS
    exported = DIAGNOSTICS.archive.redact_support_payload(result)
    assert secret not in json.dumps(exported)
    assert exported["selectedKeys"] == ["action", "[REDACTED]", "reply"]
    assert exported["stage"] == result["stage"]
    assert "jsonError" not in result


def test_fenced_native_call_with_json_arguments_remains_supported():
    raw = ('```xml\n<tool_call><function=skill_tool_selector>'
           '<parameter=skill_tool>load_internal_tool_block</parameter>'
           '<parameter=skill_params>{"block":"unity/diagnostics"}</parameter>'
           '</function></tool_call>\n```')
    parsed = parse_llm_plan_response(raw)
    assert parsed["action"] == "skill"
    assert parsed["skill_params"] == {"block": "unity/diagnostics"}


class SequenceModel:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.prompts = []

    def plan(self, prompt):
        self.prompts.append(prompt)
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response


def response(text, tokens=11):
    return PlannerModelResult(text, usage={"exact": True, "inputTokens": tokens, "outputTokens": 2, "totalTokens": tokens + 2})


BAD_JSON = '{"action":"reply","reply":"private_marker\nbroken","completion_claim":{"satisfied":true}}'


def test_one_format_correction_reuses_prompt_and_accumulates_usage():
    model = SequenceModel(response(BAD_JSON), response('{"action":"reply","reply":"verified"}', 22))
    usage = {}
    plan = service(model=model)._llm_plan_agent_turn("continue", {}, [], context_usage=usage)
    assert plan["nextStep"] == "done"
    assert plan["reply"] == "verified"
    assert len(model.prompts) == 2
    assert model.prompts[1].startswith(model.prompts[0] + "\n\n")
    assert "private_marker" not in model.prompts[1]
    assert "Invalid control character" in model.prompts[1]
    assert usage["requestCount"] == 2
    assert usage["cumulativeTotalTokens"] == 37
    assert plan["formatCorrection"]["attemptCount"] == 1
    assert plan["formatCorrection"]["parseRecovered"] is True


def test_missing_planner_action_retries_without_inventing_a_tool_call():
    raw = json.dumps({"resultRef": "opaque", "jsonPointer": "/items", "offset": 0, "limit": 6})
    model = SequenceModel(response(raw), response('{"action":"reply","reply":"verified"}', 22))
    plan = service(model=model)._llm_plan_agent_turn("continue", {}, [])
    assert len(model.prompts) == 2
    assert plan["nextStep"] == "done"
    assert plan["reply"] == "verified"
    assert "valid planner envelope" in model.prompts[1]
    assert "missing_planner_action" in model.prompts[1]
    assert "tool" not in plan.get("writeTool", "")
    assert plan["formatCorrection"]["attemptCount"] == 1
    assert plan["formatCorrection"]["parseRecovered"] is True


def test_missing_planner_action_twice_stops_at_two_requests_and_marks_unrecovered():
    raw = json.dumps({"resultRef": "opaque", "jsonPointer": "/items", "offset": 0, "limit": 6})
    model = SequenceModel(response(raw), response(raw, 22))
    plan = service(model=model)._llm_plan_agent_turn("continue", {}, [])
    assert len(model.prompts) == 2
    assert plan["nextStep"] == "planner_failed"
    assert plan["formatCorrection"]["attemptCount"] == 1
    assert plan["formatCorrection"]["parseRecovered"] is False
    assert plan["plannerFailure"]["invalidResponse"]["stage"] == "action_validation"


def test_missing_action_then_truncated_native_call_stops_without_third_request():
    missing_action = json.dumps({"resultRef": "opaque", "jsonPointer": "/items", "offset": 0, "limit": 6})
    truncated_native = (
        "<tool_call><function=skill_tool_selector>"
        "<parameter=skill_tool>vrcforge_health</parameter>"
    )
    model = SequenceModel(response(missing_action), response(truncated_native, 22))
    plan = service(model=model)._llm_plan_agent_turn("continue", {}, [])
    assert len(model.prompts) == 2
    assert plan["nextStep"] == "planner_failed"
    assert plan["formatCorrection"]["parseRecovered"] is False
    assert plan["plannerFailure"]["invalidResponse"]["stage"] == "json_object_parse"


def test_missing_action_with_legacy_tool_hint_keeps_suffix_correction_path():
    model = SequenceModel(response(json.dumps({
        "skill_tool": "vrcforge_health", "skill_params": {},
    })))
    plan = service(model=model)._llm_plan_agent_turn("continue", {}, [])
    assert len(model.prompts) == 1
    assert "formatCorrection" not in plan


def test_second_bad_json_remains_terminal_without_a_third_request():
    model = SequenceModel(response(BAD_JSON), response(BAD_JSON))
    plan = service(model=model)._llm_plan_agent_turn("continue", {}, [])
    assert len(model.prompts) == 2
    assert plan["nextStep"] == "planner_failed"
    assert plan["formatCorrection"]["attemptCount"] == 1
    assert plan["formatCorrection"]["parseRecovered"] is False
    assert plan["plannerFailure"]["invalidResponse"]["stage"] == "json_object_parse"


@pytest.mark.parametrize("raw", ["not json", "[]", '{"action":"unknown"}', '{"action":"skill","skill_params":[]}'])
def test_other_invalid_responses_do_not_trigger_format_retry(raw):
    model = SequenceModel(response(raw))
    plan = service(model=model)._llm_plan_agent_turn("continue", {}, [])
    assert len(model.prompts) == 1
    assert "formatCorrection" not in plan


def test_empty_post_tool_response_retries_planning_once_with_existing_evidence():
    model = SequenceModel(response(""), response('{"action":"reply","reply":"Saved"}'))
    loop = [{"tool": "shell", "status": "executed", "result": {"exitCode": 0, "stdoutSummary": "hello"}}]
    plan = service(model=model)._llm_plan_agent_turn("save hello", {}, [], loop_state=loop)
    assert len(model.prompts) == 2
    assert "exitCode=0" in model.prompts[1]
    assert plan["reply"] == "Saved"


def test_repeated_empty_response_retains_diagnostics_and_stops_after_one_retry():
    model = SequenceModel(response(""), response(""))
    plan = service(model=model)._llm_plan_agent_turn("continue", {}, [])
    assert len(model.prompts) == 2
    assert plan["nextStep"] == "planner_failed"
    assert plan["plannerFailure"]["invalidResponse"]["responseCharacters"] == 0


def test_cancellation_in_correction_uses_original_error_propagation_and_keeps_usage():
    from backend.providers.errors import RuntimePlannerProviderCancelledError
    model = SequenceModel(response(BAD_JSON), RuntimePlannerProviderCancelledError("cancelled"))
    usage = {}
    with pytest.raises(RuntimePlannerProviderCancelledError):
        service(model=model)._llm_plan_agent_turn("continue", {}, [], context_usage=usage, propagate_provider_errors=True)
    assert len(model.prompts) == 2
    assert usage["requestCount"] == 2
    assert usage["cumulativeTotalTokens"] == 13
    assert usage["exact"] is False
    assert usage["lastUsageExact"] is False
    assert usage["unavailableReason"] == "provider_usage_missing"


def test_provider_error_is_not_automatically_retried():
    model = SequenceModel(TimeoutError("timeout"))
    plan = service(model=model)._llm_plan_agent_turn("continue", {}, [])
    assert len(model.prompts) == 1
    assert plan["plannerFailure"]["code"] == "provider_timeout"


def test_timeout_during_correction_is_terminal_and_retains_first_usage():
    model = SequenceModel(response(BAD_JSON), TimeoutError("timeout"))
    usage = {}
    plan = service(model=model)._llm_plan_agent_turn("continue", {}, [], context_usage=usage)
    assert len(model.prompts) == 2
    assert plan["nextStep"] == "planner_failed"
    assert plan["plannerFailure"]["code"] == "provider_timeout"
    assert plan["formatCorrection"]["attemptCount"] == 1
    assert usage["requestCount"] == 2
    assert usage["cumulativeTotalTokens"] == 13
    assert usage["exact"] is False
    assert usage["lastUsageExact"] is False
    assert usage["unavailableReason"] == "provider_usage_missing"
