"""Model contracts exercised through the native planner and scoped runtime."""
import json

import pytest

from backend.context.native import build_native_plan_request
from backend.context.selection import model_tool_payload
from backend.host import composition
from backend.unity import udon
from tests.test_native_permission_modes import _set_mode, _write_gateway_for_mode
from tests.test_native_runtime_gateway import call, finish, run, setup_gateway


def projected(layer, **context):
    return build_native_plan_request(composition.RUNTIME_PLANNER.projection, [], observe=context,
        exposure_layer=layer, project_context_active=True, project_path="", internal_tool_blocks=["core"],
        global_instructions="", project_instructions="")


def test_directory_dispatch_requires_exact_current_endpoint_before_loading(tmp_path):
    request, tools = projected("planning")
    name = "unity_get_gameobject"
    target = next(t for t in tools if t.name == name)
    assert "[" + target.block + "]" in request["instructions"] and "R " + name + "(" in request["instructions"]
    args = {"gameObjectPath": "Avatar", "projectPath": str(tmp_path)}
    def decode(name, arguments, scope=tools):
        return model_tool_payload("call_tool", {"tool": name, "arguments": arguments}, scope)
    assert decode(name, args)[0]["skill_params"] == args
    assert decode(target.runtime_name, args)[0] is None
    assert decode(name, {})[1]["inputSchema"] == target.input_schema
    blocked, current = projected("planning", unloadedToolBlocks=[target.block])
    assert "R " + name + "(" not in blocked["instructions"]
    assert decode(name, args, current)[0] is None


def test_asymmetric_mode_requires_identity_only_on_apply(tmp_path):
    _, tools = projected("execution")
    operation = next(t for t in tools if t.name == "unity_convert_unity_constraint")
    args = {"projectPath": str(tmp_path), "scenePath": "Assets/Main.unity", "avatarPath": "Avatar",
            "gameObjectPath": "Avatar/Part", "componentType": "UnityEngine.Animations.PositionConstraint",
            "componentIndex": 0}
    identity = {"expectedSceneGuid": "a" * 32, "expectedAvatarGlobalObjectId": "owner",
                "expectedComponentGlobalObjectId": "component"}
    def decode(mode, **extra):
        return model_tool_payload(operation.name, {"mode": mode, **args, **extra}, tools)
    assert decode("preview")[0]["skill_params"] == args
    error = decode("apply")[1]
    assert set(identity) <= set(error["inputSchema"]["required"])
    assert error["inputSchema"]["properties"]["mode"] == {"const": "apply"}
    assert decode("apply", **identity)[0]["write_params"] == {**args, **identity}
    assert decode("preview", **identity)[0] is None


def test_responses_stream_credits_preview_to_the_read_endpoint():
    from types import SimpleNamespace
    from provider_request_ledger import ledger_scope
    from responses_native_protocol import stream_response

    request, tools = projected("execution")
    operation = next(t for t in tools if t.name == "unity_compile_udonsharp")
    item = {"type": "function_call", "name": "call_tool", "call_id": "p",
            "arguments": json.dumps({"tool": operation.name, "arguments": {"mode": "preview"}})}
    event = {"type": "response.completed", "response": {"status": "completed", "output": [item]}}
    client = SimpleNamespace(responses=SimpleNamespace(create=lambda **kwargs: iter([event])), close=lambda: None)
    events = []
    with ledger_scope(None, request["_requestMetadata"]):
        stream_response(client, {}, None, None, None, error_factory=lambda text, e: RuntimeError(text),
                        request_observer=events.append)
    terminal, = [entry for entry in events if entry["requestPhase"] == "terminal"]
    assert terminal["toolCalls"] == [{"id": "p", "name": operation.mode_targets[0].name,
                                      "permission": "ReadOnly", "effect": "read"}]


def test_world_modes_have_distinct_dispatch_and_real_read_only_previews(monkeypatch):
    calls = []
    def preview(params, command, args):
        calls.append((command, args))
        return {"ok": True, "scope": {"scene": "test"}, "before": 1}
    monkeypatch.setattr(udon.asset_previews, "_invoke_authoritative_unity_preview", preview)
    for layer in ("planning", "execution"):
        _, tools = projected(layer)
        for reader, writer in udon.PREVIEWS.items():
            operation, = [t for t in tools if any(m.runtime_name == reader for m in t.mode_targets)]
            target = operation.mode_targets[0]
            assert target.runtime_name == reader and not target.write
            assert operation.input_schema["properties"]["mode"]["enum"] == (
                ["preview"] if layer == "planning" else ["preview", "apply"])
            if layer == "planning":
                _, error = model_tool_payload(operation.name, {"mode": "apply"}, tools)
                assert error["inputSchema"]["properties"]["mode"]["enum"] == ["preview"]
            else:
                assert operation.mode_targets[1].write and operation.mode_targets[1].runtime_name == writer
                assert udon.preview(writer, {})["ok"]
                assert calls[-1][0] == udon.CORE[writer] and calls[-1][1]["preview"] is True
                assert "_udon" not in calls[-1][1]


def create_todo(gateway, root):
    gateway.register_tool("vrcforge_progress_update", "Update a TODO.", "plan/preview",
                          lambda _: pytest.fail("unexpected explicit update"), effect="session")
    gateway.progress_writes.replace({"items": [{"id": "inspect", "title": "Inspect file", "status": "pending"}],
                                     "sessionId": "native-session", "projectRoot": str(root)})
    return lambda: gateway.progress.list(session_id="native-session", project_root=str(root))["items"][0]["status"]


DELTA = {"progressId": "inspect", "status": "completed"}


@pytest.mark.parametrize("wrapped", [False, True])
def test_progress_delta_only_after_success_and_never_in_business_arguments(tmp_path, wrapped):
    name = "vrcforge_read_text_file"
    def read(index):
        args = {"path": f"doc-{index}.txt"}
        reply = call(str(index), "call_tool", {"tool": name, "arguments": args, "progressDelta": DELTA})
        if not wrapped:
            reply["tool_calls"][0]["function"] = {
                "name": name, "arguments": json.dumps({**args, "progressDelta": DELTA})}
        return reply
    gateway, model, _ = setup_gateway(tmp_path, [read(0), read(1), read(2), finish])
    status = create_todo(gateway, tmp_path)
    observed = []
    def inspect(arguments):
        assert "progressDelta" not in arguments
        observed.append(status())
        if len(observed) == 1:
            raise LookupError("missing")
        return {"ok": True, "text": "example"}
    gateway._tools[name].handler = inspect
    result = run(gateway, tmp_path)
    assert observed == ["pending", "pending", "completed"], result["steps"]
    assert sum(step.get("progressDelta", {}).get("applied") is True for step in result["steps"]) == 1


def test_preview_registration_prevents_delta_even_without_preview_result_flag(tmp_path, monkeypatch):
    from dataclasses import replace
    from backend.agent.planner import RuntimePlannerService
    from backend.host.gateway import AgentGateway
    from backend.unity.transaction_contract import PREVIEW
    from tests.test_dashboard_server import _TestRuntimePlannerDesktop
    from tests.test_native_runtime_gateway import NativeModel, NativeTurn

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    status = create_todo(gateway, tmp_path)
    seen = []
    gateway._tools[PREVIEW] = replace(composition.AGENT_GATEWAY._tools[PREVIEW],
        handler=lambda args: seen.append(args) or {"ok": True, "diff": [1]})
    monkeypatch.setattr(composition, "AGENT_GATEWAY", gateway)
    args = {"projectPath": str(tmp_path), "steps": [{"id": "p", "op": "create", "args": {"name": "New"}}]}
    model = NativeModel([call("preview", "call_tool", {"tool": "unity_execute_transaction",
        "arguments": {**args, "mode": "preview"}, "progressDelta": DELTA}), finish])
    _set_mode(gateway, "roslyn_full_auto")
    gateway.bind_runtime_planner(RuntimePlannerService(catalog=composition.create_runtime_planner_catalog(),
        desktop=_TestRuntimePlannerDesktop(gateway), model=model, turn=NativeTurn()))
    response = run(gateway, tmp_path, maxAgenticTurns=2)
    assert len(seen) == 1 and "mode" not in seen[0] and "progressDelta" not in seen[0]
    assert response["steps"][0]["outcome"]["status"] == "ok"
    assert response["steps"][0]["progressDelta"] == {"applied": False, "reason": "unconfirmed"}
    assert status() == "pending"


def test_write_delta_waits_for_approval_and_verified_result(tmp_path):
    project = tmp_path / "UnityProject"
    gateway, _, invoked = _write_gateway_for_mode(tmp_path, [
        call("enter", "vrcforge_runtime_action", {"action": "enter_execution"}),
        call("write", "call_tool", {"tool": "fixture_write", "arguments": {
            "projectRoot": str(project), "value": "approved"}, "progressDelta": DELTA}), finish])
    _set_mode(gateway, "approval")
    status = create_todo(gateway, project)
    initial = run(gateway, project, message="Write approved to the fixture.")
    identity = initial["approval_id"]
    approval = gateway._approvals[identity]
    assert not invoked and status() == "pending"
    gateway.approval_transactions.approve(identity)
    applied = gateway.approval_transactions.apply_approved({"approval_id": identity})
    gateway.continuations.resume_runtime_task_after_approval(approval, applied)
    assert len(invoked) == 1 and "progressDelta" not in invoked[0]
    assert status() == "completed"


def test_frozen_directory_is_not_authority_and_history_stays_intact(tmp_path):
    from chatgpt_integration.adapter import build_responses_input

    cache = {}
    def request(messages, observe):
        return build_native_plan_request(composition.RUNTIME_PLANNER.projection, messages, observe=observe,
            exposure_layer="execution", project_context_active=True, project_path=str(tmp_path),
            internal_tool_blocks=["core"], global_instructions="", project_instructions="", directory_cache=cache)
    initial, tools = request([{"role": "user", "content": "Inspect."}], {})
    target = next(t for t in tools if t.name == "unity_get_gameobject")
    args = {"tool": target.name, "arguments": {"gameObjectPath": "Avatar", "projectPath": str(tmp_path)}}
    def wire(req):
        return build_responses_input([{"role": "system", "content": req["instructions"]}, *req["messages"]])
    first = wire(initial)
    assert first[0]["role"] == "developer"
    for observe in ({"skillPolicy": {"disallowedTools": [target.runtime_name]}},
                    {"unloadedToolBlocks": [target.block]}):
        current, tools = request(initial["messages"], observe)
        # C3b advertises currently eligible group writers in the batch description.
        # Unloading a leaf removes those writers without changing the dispatch schema.
        for original, live in zip(initial["tools"], current["tools"], strict=True):
            if "unloadedToolBlocks" in observe and live["function"]["name"] == "call_batch":
                assert live["function"]["parameters"] == original["function"]["parameters"]
                assert "unity_scene_save" in original["function"]["description"]
                assert "unity_scene_save" not in live["function"]["description"]
            else:
                assert live == original
        assert wire(current)[:len(first)] == first
        assert "directoryChanges" in str(current["messages"][len(initial["messages"]):])
        assert model_tool_payload("call_tool", args, tools)[0] is None
        resumed, tools = request(current["messages"], {})
        assert resumed["instructions"] == initial["instructions"]
        assert model_tool_payload("call_tool", args, tools)[0]["action"] == "skill"


@pytest.mark.parametrize("kind", ["write", "call_tool", "Skill"])
def test_legacy_dispatch_respects_selection_and_validates_delta_before_planning(kind):
    from tests.test_native_context_compaction import Compactor, fixture
    from backend.agent.contracts import PlannerModelResult
    from backend.tools.contracts import PlannerCatalogSnapshot

    class Catalog:
        def read(self, layer, **kwargs):
            live = composition.RUNTIME_CATALOG.read_tools(layer)
            tools = tuple(t for t in live.visible_tools if t.name in {
                "unity_compile_udonsharp", "unity_preview_compile_udonsharp", "unity_get_gameobject", "progress_update"})
            return PlannerCatalogSnapshot(visible_tools=tools, routable_tools=tools)
    state, planner, model, _ = fixture(Compactor(), prior=False, catalog=Catalog(), limit=200000)
    name = "unity_compile_udonsharp"
    args = {"mode": "apply", "scriptGuid": "a" * 32, "scriptPath": "Assets/Example.cs"}
    if kind == "Skill":
        payload = {"action": kind, "skill_tool": "unity_get_gameobject", "skill_params": {
            "gameObjectPath": "Avatar", "projectPath": "fixture"}, "progressDelta": {"status": "completed"}}
    elif kind == "write":
        payload = {"action": kind, "write_tool": name, "write_params": args}
    else:
        payload = {"action": kind, "tool": name, "arguments": args}
    model.plan = lambda _: PlannerModelResult(json.dumps(payload))
    with planner.turn_scope.bind({}):
        result = planner.plan_agent_turn("Inspect.", {"_internalToolBlocks": ["core"],
             "_internalToolSelections": {}}, {}, exposure_layer="execution")
    assert result["nextStep"] == "planner_invalid_response" and "progressDelta" not in result
    if kind == "Skill":
        assert any("progressDelta" in issue["path"] for issue in result["argumentValidation"]["issues"])


def test_invalid_directory_arguments_return_only_current_schema_then_recover(tmp_path):
    name = "unity_get_gameobject"
    tool = next(t for t in composition.RUNTIME_CATALOG.read_tools("planning").visible_tools if t.name == name)
    valid = {"projectPath": str(tmp_path), "gameObjectPath": "Avatar"}
    seen = []
    def corrected(request):
        assert not seen
        receipt = next(m for m in request["messages"] if m.get("tool_call_id") == "bad")
        observation, = json.loads(receipt["content"])["observations"]
        assert observation["isError"] is True and observation["toolRoutingStarted"] is False
        assert observation["inputSchema"] == tool.input_schema
        return call("fixed", name, valid)
    gateway, model, _ = setup_gateway(tmp_path, [call("bad", name, {}), corrected, finish])
    catalog = gateway.turns.runtime_planner._catalog
    original = catalog._tool
    catalog._tool = lambda t: tool if t.name == tool.runtime_name else original(t)
    gateway.register_tool(tool.runtime_name, tool.description, tool.category,
                          lambda p: seen.append(p["gameObjectPath"]) or {"ok": True}, effect=tool.effect)
    run(gateway, tmp_path)
    assert seen == ["Avatar"] and len(model.requests) == 3


@pytest.mark.parametrize("preview_flag", [False, True])
@pytest.mark.parametrize("preview_first", [True, False])
@pytest.mark.parametrize("purpose", ["create", "preview", "read"])
def test_preview_and_read_only_advance_their_own_todo(tmp_path, monkeypatch, preview_flag, preview_first, purpose):
    from dataclasses import replace
    from backend.agent.planner import RuntimePlannerService
    from backend.unity.transaction_contract import PREVIEW
    from tests.test_dashboard_server import _TestRuntimePlannerDesktop
    from tests.test_native_call_batch import batch, batch_result, read
    from backend.host.gateway import AgentGateway
    from tests.test_native_runtime_gateway import NativeModel, NativeTurn

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    status = create_todo(gateway, tmp_path)
    item = {"id": "inspect", "title": "Create the object New in the scene", "status": "pending"}
    args = {"projectPath": str(tmp_path), "steps": [{"id": "p", "op": "create", "args": {"name": "New"}}]}
    delta = dict(DELTA)
    if purpose == "preview":
        item.update(title="Preview the proposed change", completionChecks=[{"tool": PREVIEW, "arguments": args}])
    if purpose == "read":
        item.update(title="Inspect file")
        delta["stepId"] = "read"
    gateway.progress_writes.replace({"sessionId": "native-session", "projectRoot": str(tmp_path), "items": [item]})
    seen = []
    def preview(params):
        seen.append("preview")
        return {"ok": True, "diff": [1], **({"preview": True} if preview_flag else {})}
    gateway._tools[PREVIEW] = replace(composition.AGENT_GATEWAY._tools[PREVIEW], handler=preview)
    gateway.register_tool("vrcforge_read_text_file", "Read fixture.", "read/debug", lambda _: seen.append("read") or {
        "ok": True, "text": "A file unrelated to the scene."}, write=False)
    monkeypatch.setattr(composition, "AGENT_GATEWAY", gateway)
    _set_mode(gateway, "roslyn_full_auto")
    steps = [{"id": "preview", "tool": "unity_execute_transaction", "arguments": {"mode": "preview", **args}},
             read("doc.txt", "read")]
    if not preview_first:
        steps.reverse()
    model = NativeModel([batch(*steps, progressDelta=delta), finish])
    gateway.bind_runtime_planner(RuntimePlannerService(catalog=composition.create_runtime_planner_catalog(),
        desktop=_TestRuntimePlannerDesktop(gateway), model=model, turn=NativeTurn()))
    run(gateway, tmp_path, maxAgenticTurns=2)
    assert seen == [s["id"] for s in steps], batch_result(model)
    assert status() == ("pending" if purpose == "create" else "completed")
    receipt = batch_result(model)
    assert not receipt["batch"].get("committedStepIds")
    if purpose == "read":
        assert [row["stepId"] for row in receipt["observations"] if row.get("progressDelta", {}).get("applied")] == ["read"]
