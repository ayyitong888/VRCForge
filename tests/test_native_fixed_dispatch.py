"""Fixed native transport must not become an authorization bypass."""
from backend.agent import responses as planner_responses
from backend.context import native as native_context
from copy import deepcopy
import json

import pytest

from backend.tools.contracts import PlannerCatalogSnapshot, PlannerTool
from backend.agent.planner import RuntimePlannerService
def call(call_id, name, arguments):
    return {"role": "assistant", "tool_calls": [{"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)}}]}


class Catalog:
    def read(self, layer, *, project_context_active=True):
        tools = [
            PlannerTool("load_internal_tool_block", "Load", "read", runtime_name="vrcforge_load_internal_tool_block", effect="session"),
            PlannerTool("unload_internal_tool_block", "Unload", "read", runtime_name="vrcforge_unload_internal_tool_block", effect="session"),
            PlannerTool("read_one", "When to use: read. When NOT to use: write.", "read", block="fixture/read",
                        input_schema={"type": "object", "required": ["path"], "properties": {
                            "path": {"type": "string"}, "avatarPath": {"type": "string"}, "text": {"type": "string"},
                        }}, write=False),
        ]
        if layer == "execution":
            tools.append(PlannerTool("write_one", "Write", "write", write=True, block="fixture/read"))
        return PlannerCatalogSnapshot(visible_tools=tuple(tools), routable_tools=tuple(tools))


def build(planner, *, layer="planning", blocks=("core",), plan=False, project=True):
    return native_context.build_native_plan_request(planner.projection, [], observe={"planMode": plan}, exposure_layer=layer,
        project_context_active=project, project_path="fixture", internal_tool_blocks=blocks,
        global_instructions="", project_instructions="")


def dispatch(name, arguments):
    return call("one", "call_tool", {"tool": name, "arguments": arguments})


def test_entire_tools_array_is_fixed_across_load_unload_mode_and_project():
    planner = RuntimePlannerService(catalog=Catalog(), desktop=None)
    cases = [build(planner), build(planner, blocks=("core", "fixture/read")),
             build(planner, layer="execution", blocks=("core", "fixture/read")),
             build(planner, plan=True), build(planner, project=False)]
    serialized = [json.dumps(req["tools"], ensure_ascii=False) for req, _ in cases]
    assert len(set(serialized)) == 1
    assert {t["function"]["name"] for t in cases[0][0]["tools"]} == {
        "load_internal_tool_block", "unload_internal_tool_block", "call_tool", "call_batch", "vrcforge_runtime_action"}


def test_successful_load_returns_full_schema_in_native_observation():
    planner = RuntimePlannerService(catalog=Catalog(), desktop=None)
    step = {"tool": "vrcforge_load_internal_tool_block", "status": "executed", "outcome": {"status": "ok"},
            "result": {"ok": True, "status": "loaded", "block": "fixture/read", "selectedTools": ["read_one"],
                       "exposureLayer": "planning"}}
    observed = planner.projection.observe_result(step)
    definitions = observed["loadedToolDefinitions"]
    assert [d["name"] for d in definitions] == ["read_one"]
    assert definitions[0]["parameters"] == dict(Catalog().read("planning").visible_tools[-1].input_schema)
    assert "When NOT to use" in definitions[0]["description"]
    assert all(name in observed["dispatchPolicy"] for name in ("call_tool", "call_batch"))
    assert "current runtime scope" in observed["dispatchPolicy"]
    denied = deepcopy(step)
    denied["result"]["ok"] = False
    assert "loadedToolDefinitions" not in planner.projection.observe_result(denied)


def test_dispatch_uses_current_loaded_scope_for_wrapped_and_exact_direct_calls():
    planner = RuntimePlannerService(catalog=Catalog(), desktop=None)
    _, unloaded = build(planner)
    _, loaded = build(planner, blocks=("core", "fixture/read"))
    payload, rejection = planner_responses.native_action_payload(dispatch("read_one", {"path": "x"}), loaded)
    assert rejection is None
    assert payload["skill_tool"] == "read_one" and payload["skill_params"] == {"path": "x"}
    assert planner_responses.native_action_payload(dispatch("read_one", {"path": "x"}), unloaded)[1]
    assert planner_responses.native_action_payload(call("raw", "read_one", {"path": "x"}), unloaded)[1]
    direct, rejection = planner_responses.native_action_payload(call("raw", "read_one", {"path": "x"}), loaded)
    assert rejection is None
    assert direct == payload


def test_dispatch_rejects_invalid_json_before_routing():
    planner = RuntimePlannerService(catalog=Catalog(), desktop=None)
    _, tools = build(planner, blocks=("core", "fixture/read"))
    receipt = dispatch("read_one", {})
    receipt["tool_calls"][0]["function"]["arguments"] = (
        r'{"tool":"read_one","arguments":{"path":"D:\scratch"}}'
    )
    payload, rejection = planner_responses.native_action_payload(receipt, tools)
    assert payload is None
    assert rejection["issues"][0]["code"] == "invalid_json"


@pytest.mark.parametrize("value", ["D:relative.txt", "D:line one\nline two\tindent"])
def test_dispatch_leaves_path_like_arguments_to_the_tool(value):
    planner = RuntimePlannerService(catalog=Catalog(), desktop=None)
    _, tools = build(planner, blocks=("core", "fixture/read"))
    fields = {"path": value, "text": "Keep D:literal as written"}
    payload, rejection = planner_responses.native_action_payload(dispatch("read_one", fields), tools)
    assert rejection is None
    assert payload["skill_params"] == fields


def test_shell_action_preserves_drive_relative_working_directory_and_command():
    planner = RuntimePlannerService(catalog=Catalog(), desktop=None)
    _, tools = build(planner, layer="execution")
    shell = {"action": "shell", "shell_command": "Write-Output 'D:relative';\nWrite-Output 'second line'",
             "shell_params": {"cwd": "D:relative"}}
    payload, rejection = planner_responses.native_action_payload(call("shell", "vrcforge_runtime_action", shell), tools)
    assert rejection is None
    assert payload == shell


@pytest.mark.parametrize("path", [r"E:\new_avatar", r"E:\trial", r"E:\rig",
                                 r"E:\fixture\projects\internal test", "E:/fixture/output"])
def test_dispatch_preserves_correct_windows_path(path):
    planner = RuntimePlannerService(catalog=Catalog(), desktop=None)
    _, tools = build(planner, blocks=("core", "fixture/read"))
    payload, rejection = planner_responses.native_action_payload(dispatch("read_one", {"path": path}), tools)
    assert rejection is None
    assert payload["skill_params"]["path"] == path


def test_dispatch_preserves_multiline_text_and_unity_hierarchy_selectors():
    planner = RuntimePlannerService(catalog=Catalog(), desktop=None)
    _, tools = build(planner, blocks=("core", "fixture/read"))
    text = 'Line one.\n\n- "quoted" item\n\n' + r'Path: E:\new_avatar. C# literal: @"\n".'
    fields = {"path": r"E:\trial", "text": text, "avatarPath": "E:Avatar/Body"}
    payload, rejection = planner_responses.native_action_payload(dispatch("read_one", fields), tools)
    assert rejection is None
    assert payload["skill_params"] == fields


def test_direct_reader_name_with_dispatch_envelope_is_not_an_alias():
    reader = PlannerTool("read_tool_result", "Read retained result", "read", write=False,
                         input_schema={"type": "object", "required": ["resultRef"],
                                       "properties": {"resultRef": {"type": "string"}}, "additionalProperties": False})
    _, loaded = build(RuntimePlannerService(catalog=Catalog(), desktop=None))
    loaded = [*loaded, reader]
    arguments = {"tool": "read_tool_result", "arguments": {"resultRef": "result_" + "a" * 32}}
    payload, rejection = planner_responses.native_action_payload(
        call("wrong", "read_tool_result", arguments), loaded)
    assert payload is None and rejection["issues"][0]["code"] == "missing_required"
    payload, rejection = planner_responses.native_action_payload(call("right", "call_tool", arguments), loaded)
    assert rejection is None and payload["skill_tool"] == "read_tool_result"


@pytest.mark.parametrize("name,args", [("call_tool", {}), ("vrcforge_runtime_action", {}), ("missing", {}),
                                      ("read_one", {"path": 7})])
def test_dispatch_rejects_recursive_unknown_and_invalid_targets(name, args):
    planner = RuntimePlannerService(catalog=Catalog(), desktop=None)
    _, loaded = build(planner, blocks=("core", "fixture/read"))
    assert planner_responses.native_action_payload(dispatch(name, args), loaded)[1]


def test_dispatch_preserves_write_classification_and_planning_denial():
    planner = RuntimePlannerService(catalog=Catalog(), desktop=None)
    _, read_only = build(planner, blocks=("core", "fixture/read"), plan=True)
    _, execution = build(planner, blocks=("core", "fixture/read"), layer="execution")
    assert planner_responses.native_action_payload(dispatch("write_one", {}), read_only)[1]
    payload, rejection = planner_responses.native_action_payload(dispatch("write_one", {}), execution)
    assert rejection is None and payload["action"] == "write" and payload["write_tool"] == "write_one"


def test_new_load_in_same_receipt_does_not_authorize_queued_dispatch(tmp_path):
    from tests.test_native_runtime_gateway import setup_gateway, run
    receipt = call("load", "load_internal_tool_block", {"block": "fixture/read", "tools": ["read_one"]})
    receipt["tool_calls"] += dispatch("read_one", {"path": "x"})["tool_calls"]
    gateway, model, _ = setup_gateway(tmp_path, [receipt, {"role": "assistant", "content": "Stopped"}])
    gateway.turns.runtime_planner._catalog = Catalog()
    invoked = []
    def load(args):
        gateway.runtime_sessions.load_internal_tool_block_selected(args["sessionId"], args["block"], args["tools"])
        return {"ok": True, "status": "loaded", "block": args["block"], "selectedTools": args["tools"], "exposureLayer": "planning"}
    gateway.register_tool("vrcforge_load_internal_tool_block", "When to use: load. When NOT to use: write.", "read/debug", load, effect="session")
    gateway.register_tool("read_one", "When to use: read. When NOT to use: write.", "read/debug", lambda args: invoked.append(args), write=False)
    run(gateway, tmp_path, maxAgenticTurns=2)
    assert not invoked
    assert model.requests[0]["tools"] == model.requests[1]["tools"]
    results = {m["tool_call_id"]: json.loads(m["content"]) for m in model.requests[1]["messages"] if m["role"] == "tool"}
    assert results["load"]["observations"][0]["loadedToolDefinitions"][0]["name"] == "read_one"
    assert "not advertised" in results["one"]["observations"][0]["admissionError"]


@pytest.mark.parametrize("action", ["shell", "enter_execution"])
def test_fixed_control_schema_cannot_leave_explicit_plan(tmp_path, action):
    from tests.test_native_runtime_gateway import setup_gateway, run
    gateway, model, _ = setup_gateway(tmp_path, [call("control", "vrcforge_runtime_action", {
        "action": action, "shell_command": "echo forbidden"}), {"role": "assistant", "content": "Stopped"}])
    gateway.shell.execute = lambda *a, **kw: pytest.fail("Plan must not execute shell")
    result = run(gateway, tmp_path, planMode=True, maxAgenticTurns=2)
    assert result["exposureLayer"] == "planning"
    assert model.requests[0]["tools"] == model.requests[1]["tools"]
    assert any("plan_mode_read_only" in m.get("content", "") for m in model.requests[1]["messages"] if m["role"] == "tool")


@pytest.mark.parametrize("explicit_plan", [True, False])
def test_create_conversation_runs_only_in_execute_and_plan_can_delegate(tmp_path, explicit_plan):
    from tests.test_cross_session_conversation_service import Harness
    from tests.test_native_runtime_gateway import call as runtime_call, run, runtime_state, setup_gateway

    create = "vrcforge_create_conversation"
    delegate = "vrcforge_delegate_subagent"
    gateway, model, _ = setup_gateway(tmp_path, [
        runtime_call("delegate", delegate, {"role": "fixture", "task": "Read the fixture."}),
        runtime_call("create", create, {"title": "Research follow-up"}),
        {"role": "assistant", "content": "Completed the read-only inspection."},
    ])
    # Use the gateway's internal visibility rule, as the dashboard planner
    # does. The test adapter normally shares the external MCP visibility rule.
    from functools import partial

    gateway.external_catalog.tool_available = partial(gateway.external_catalog.tool_available, external=False)
    harness = Harness()
    gateway.register_tool(create, "When to use: create a chat. When NOT to use: read a chat.",
                          "plan/preview", harness.service().create_conversation, write=False)
    delegated = []
    gateway.register_tool(delegate, "When to use: delegate a read. When NOT to use: write.",
                          "plan/preview", lambda params: delegated.append(params) or {"ok": True}, write=False)
    options = {"planMode": True} if explicit_plan else {}
    result = run(gateway, tmp_path, chatId="source", **options)
    available = runtime_state(model.requests[0])["availableToolNames"]
    assert delegate in available
    assert len(delegated) == 1
    assert (create in available) is not explicit_plan
    assert any(chat["title"] == "Research follow-up" for chat in harness.chats.values()) is not explicit_plan
    assert result["exposureLayer"] == ("planning" if explicit_plan else "execution")
