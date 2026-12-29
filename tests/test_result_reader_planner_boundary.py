from backend.agent import responses as planner_responses
from backend.context import assembly as context_assembly
from backend.context import native as native_context
from backend.context import observations
from copy import deepcopy
import json
import pytest

from agent_tool_result_reader import PAGE_SCHEMA, TOOL_NAME, result_continuation
from backend.agent.planner import RuntimePlannerService


def test_result_read_continuation_uses_catalog_planner_name_without_changing_runtime_name():
    step = {
        "index": 0,
        "actionId": "action-read",
        "tool": "fixture_read_tool",
        "result": {"items": [{"name": "fixture"}]},
    }

    continuation = result_continuation(
        "session",
        "turn",
        "project",
        step,
        lambda value, *_args: str(value),
    )

    assert continuation["nextRequest"]["tool"] == TOOL_NAME
    assert continuation["nextRequest"]["arguments"]["resultRef"].startswith("result_")
    assert TOOL_NAME == "vrcforge_read_tool_result"


@pytest.mark.parametrize("page", [False, True])
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("project_active", [False, True])
def test_observation_projects_catalog_name_without_mutating_retained_result(page, native, project_active):
    from backend.host.composition import create_runtime_planner_catalog

    service = RuntimePlannerService(catalog=create_runtime_planner_catalog(), desktop=None)
    step = {
        "tool": "fixture_read_tool",
        "result": {"items": [{"name": "fixture"}]},
        "resultRead": {
            "resultRef": "result_" + "a" * 32,
            "nextRequest": {"tool": TOOL_NAME, "arguments": {"resultRef": "result_" + "a" * 32}},
        },
    }
    if page:
        step["tool"] = TOOL_NAME
        step["result"] = {"schema": PAGE_SCHEMA, "items": [{"name": "fixture"}],
                          "hasMore": True, **step.pop("resultRead")}
    original = deepcopy(step)
    observation = (service.projection.observe_result(step)["observation"] if native
                   else observations.llm_loop_step_observation(context_assembly.complete_model_information, service.projection, step))
    assert '"tool":"read_tool_result"' in observation
    request, selected = native_context.build_native_plan_request(service.projection,
        [{"role": "tool", "tool_call_id": "read", "content": observation}],
        observe={}, exposure_layer="planning", project_context_active=project_active,
        project_path="", internal_tool_blocks=["core"], global_instructions="", project_instructions="",
    )
    names = {item["function"]["name"] for item in request["tools"]}
    marker = "; retainedResultPage=" if page else "; resultContinuation="
    next_call = json.loads(request["messages"][0]["content"].split(marker)[1])["nextRequest"]
    assert names == {"call_tool", "call_batch", "load_internal_tool_block", "unload_internal_tool_block", "vrcforge_runtime_action"}
    assert next_call["tool"] not in names
    receipt = {"role": "assistant", "tool_calls": [{"id": "read-next", "type": "function",
        "function": {"name": "call_tool", "arguments": json.dumps(next_call)}}]}
    payload, rejection = planner_responses.native_action_payload(receipt, selected)
    assert rejection is None
    assert payload["skill_tool"] == next_call["tool"]
    assert payload["skill_params"] == next_call["arguments"]
    direct = deepcopy(receipt)
    direct["tool_calls"][0]["function"] = {"name": next_call["tool"], "arguments": json.dumps(next_call["arguments"])}
    direct_payload, direct_rejection = planner_responses.native_action_payload(direct, selected)
    assert direct_rejection is None
    assert direct_payload == payload
    unselected = [tool for tool in selected if tool.name != next_call["tool"]]
    hidden_payload, hidden_rejection = planner_responses.native_action_payload(direct, unselected)
    assert hidden_payload is None
    assert hidden_rejection["issues"] == [{"path": "arguments", "code": "tool_not_visible"}]
    assert next_call["arguments"] == original["result" if page else "resultRead"]["nextRequest"]["arguments"]
    assert step == original
