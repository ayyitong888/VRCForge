"""Native receipt admission keeps independent calls and exact tool scope."""

import json

import pytest

from tests.test_native_runtime_gateway import call, run, run_planning_continuation, setup_gateway


def _response(*single_calls):
    return {"role": "assistant", "content": None,
            "tool_calls": [proposal["tool_calls"][0] for proposal in single_calls]}


def _read(call_id, path):
    return call(call_id, "vrcforge_read_text_file", {"path": path})


def _control(call_id, action, **arguments):
    return call(call_id, "vrcforge_runtime_action", {"action": action, **arguments})


def _direct(call_id, name, **parameters):
    return {"role": "assistant", "content": None, "tool_calls": [{
        "id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(parameters)},
    }]}


def _model_results(model):
    return {row["tool_call_id"]: json.loads(row["content"]) for row in model.requests[-1]["messages"]
            if row["role"] == "tool"}


def test_mixed_native_receipt_normalizes_exact_calls_and_keeps_shell_order(tmp_path, monkeypatch):
    invalid = call("ambiguous", "call_tool", {"tool": "vrcforge_read_text_file",
                   "arguments": {"path": "must-not-run.txt"}, "parameters": {"path": "ambiguous.txt"}})
    batch = _response(
        call("alias", "call_tool", {"tool": "vrcforge_read_text_file", "parameters": {"path": "first.txt"}}),
        invalid,
        _control("shell", "shell", shell_command="Write-Output fixture"),
        _direct("exact", "vrcforge_read_text_file", path="last.txt"),
    )
    gateway, model, _ = setup_gateway(tmp_path, [
        _control("phase", "enter_execution"),
        batch, {"role": "assistant", "content": "The independent checks finished."},
    ])
    execution = []
    gateway.register_tool("vrcforge_read_text_file", "Read fixture.", "plan/preview",
                          lambda params: execution.append(("read", params["path"])) or {"text": "Observed."}, write=False)

    def shell(params, *_args, **_kwargs):
        execution.append(("shell", "Write-Output fixture"))
        return {"ok": True, "status": "completed", "result": {"stdout": "fixture", "exitCode": 0}}

    monkeypatch.setattr(gateway.shell, "execute", shell)
    run_planning_continuation(gateway, tmp_path)
    assert execution == [("read", "first.txt"), ("shell", "Write-Output fixture"), ("read", "last.txt")]
    receipts = _model_results(model)
    assert list(receipts)[-4:] == ["alias", "ambiguous", "shell", "exact"]
    assert "ambiguous_arguments" in json.dumps(receipts["ambiguous"])
    assert "admissionError" not in json.dumps(receipts["alias"])
    assert "admissionError" not in json.dumps(receipts["exact"])


def test_mixed_native_correction_keeps_exact_failure_id_and_observation_order(tmp_path):
    name = "vrcforge_read_text_file"
    execution = []
    failed_action = []

    def read(arguments):
        execution.append(arguments["path"])
        if arguments["path"] == "first.txt" and arguments.get("startLine") == 500:
            return {"ok": False, "error": {"type": "validation", "code": "invalid_range",
                                           "summary": "The start line exceeds the end of the file."}}
        return {"text": "Observed."}

    def correction(request):
        prior = next(row for row in request["messages"] if row.get("tool_call_id") == "bad-range")
        original, = json.loads(prior["content"])["observations"]
        failed_action.append(original["actionId"])
        return _response(_read("unrelated", "other.txt"),
                         _control("corrected", "correct", tool=name, arguments={"path": "first.txt", "startLine": 1},
                                  correction_for_action_id=original["actionId"]))

    gateway, model, _ = setup_gateway(tmp_path, [
        call("bad-range", name, {"path": "first.txt", "startLine": 500}), correction,
        {"role": "assistant", "content": "Read both files."},
    ])
    gateway.register_tool(name, "Read a file.", "read/debug", read, write=False)
    result = run(gateway, tmp_path)
    assert execution == ["first.txt", "other.txt", "first.txt"]
    original = next(action for action in result["task"]["actions"] if action["actionId"] == failed_action[0])
    assert original["status"] == "superseded"
    assert original["supersededBy"] == result["steps"][-1]["actionId"]
    assert list(_model_results(model))[-2:] == ["unrelated", "corrected"]


@pytest.mark.parametrize("mode", ["reply", "enter_execution"])
@pytest.mark.parametrize("order", ["first", "last"])
def test_native_final_and_execution_control_have_individual_response_boundary(tmp_path, mode, order):
    control = _control("boundary", mode, **({"reply": "Premature final."} if mode == "reply" else {}))
    proposals = [control, _read("ordinary", "read-me.txt")]
    if order == "last":
        proposals.reverse()
    gateway, model, invoked = setup_gateway(tmp_path, [
        _response(*proposals), {"role": "assistant", "content": "Completed the read."},
    ])
    result = run_planning_continuation(gateway, tmp_path)
    receipts = _model_results(model)
    assert [args["path"] for args in invoked] == ["read-me.txt"]
    assert "native_control_requires_own_response" in json.dumps(receipts["boundary"])
    assert "admissionError" not in json.dumps(receipts["ordinary"])
    assert len(model.requests) == 2
    assert result["exposureLayer"] == "planning"
    assert result["plan"]["reply"] == "Completed the read."


def test_native_malformed_control_and_unavailable_exact_tool_leave_recent_read(tmp_path):
    duplicate = _direct("duplicates", "vrcforge_read_text_file", path="first")
    duplicate["tool_calls"][0]["function"]["arguments"] = '{"path":"first","path":"second"}'
    gateway, model, invoked = setup_gateway(tmp_path, [
        _response(_direct("unknown", "unavailable_read", path="hidden"), duplicate,
                  _control("bad-control", "shell", shell_command=[]), _read("safe", "a.txt")),
        {"role": "assistant", "content": "Read the available evidence."},
    ])
    run(gateway, tmp_path)
    assert [args["path"] for args in invoked] == ["a.txt"]
    receipts = _model_results(model)
    assert "tool_not_visible" in json.dumps(receipts["unknown"])
    assert "invalid_json" in json.dumps(receipts["duplicates"])
    assert "admissionError" in json.dumps(receipts["bad-control"])
    assert "admissionError" not in json.dumps(receipts["safe"])


def test_responses_transport_keeps_exact_admitted_sibling_when_name_is_unadvertised(tmp_path):
    from tests.test_deepseek_native_transport import CALL, make_adapter

    def mixed_response(request):
        output = [dict(CALL, id="fc_exact", call_id="exact", name="vrcforge_read_text_file",
                       arguments='{"path":"available.txt"}'),
                  dict(CALL, id="fc_unknown", call_id="unknown", name="unavailable_read", arguments="{}")]
        adapter, _, _ = make_adapter([output])
        return adapter.send_native_request(model="deepseek-flash", messages=request["messages"], tools=request["tools"])

    gateway, model, invoked = setup_gateway(tmp_path, [mixed_response,
        {"role": "assistant", "content": "Read the available evidence."}])
    run(gateway, tmp_path)
    assert [args["path"] for args in invoked] == ["available.txt"]
    receipts = _model_results(model)
    assert "admissionError" not in json.dumps(receipts["exact"])
    assert "tool_not_visible" in json.dumps(receipts["unknown"])


def test_unload_revokes_queued_read_before_local_read_prefetch(tmp_path):
    from backend.tools.contracts import PlannerCatalogSnapshot, PlannerTool

    block = "fixture/read"
    name = "fixture_read"
    unload = "vrcforge_unload_internal_tool_block"

    class Catalog:
        def read(self, layer, *, project_context_active=True):
            tools = (
                PlannerTool("unload_internal_tool_block", "Unload a block.", "read/debug",
                            runtime_name=unload, effect="session"),
                PlannerTool("vrcforge_read_text_file", "Read a file.", "read/debug", write=False),
                PlannerTool(name, "Read a fixture.", "read/debug", block=block, write=False),
            )
            return PlannerCatalogSnapshot(visible_tools=tools, routable_tools=tools)

    gateway, model, invoked = setup_gateway(tmp_path, [
        _response(call("unload", unload, {"block": block}),
                  _read("safe-first", "a.txt"), call("revoked", name, {}), _read("safe-last", "b.txt")),
        {"role": "assistant", "content": "Read the available files."},
    ])
    gateway.turns.runtime_planner._catalog = Catalog()
    gateway.runtime_sessions.load_internal_tool_block_selected("native-session", block, [name])

    def unload_block(args):
        gateway.runtime_sessions.unload_internal_tool_block(args["sessionId"], args["block"])
        return {"ok": True, "status": "unloaded", "block": block}

    gateway.register_tool(unload, "Unload a block.", "read/debug", unload_block, effect="session")
    gateway.register_tool(name, "Read a fixture.", "read/debug",
                          lambda _: pytest.fail("Unloaded tool ran"), write=False)
    run(gateway, tmp_path)
    assert [args["path"] for args in invoked] == ["a.txt", "b.txt"]
    receipts = _model_results(model)
    assert "admissionError" not in json.dumps(receipts["unload"])
    assert "tool_not_visible" in json.dumps(receipts["revoked"])


@pytest.mark.parametrize("text", [
    '{"action":"call_tool","tool":"read_one","parameters":{"path":"fixture.txt"}}',
    ('<tool_call><function=call_tool><parameter=tool>read_one</parameter>'
     '<parameter=parameters>{"path":"fixture.txt"}</parameter></function></tool_call>'),
    '<tool_call><function=read_one><parameter=path>fixture.txt</parameter></function></tool_call>',
])
def test_legacy_dispatch_uses_the_same_alias_schema_and_loaded_authority(text):
    from backend.tools.contracts import PlannerCatalogSnapshot, PlannerTool
    from backend.agent.contracts import PlannerModelResult
    from tests.test_runtime_planner_service import FakeCatalog, FakeModel, service

    tool = PlannerTool("read_one", "Read a file.", "read/debug", block="fixture/read", write=False,
        input_schema={"type": "object", "required": ["path"], "properties": {"path": {"type": "string"}}})
    catalog = FakeCatalog(planning=PlannerCatalogSnapshot(visible_tools=(tool,), routable_tools=(tool,)))
    planner = service(catalog=catalog, model=FakeModel(result=PlannerModelResult(text=text)))
    plan = planner.plan_agent_turn("Inspect the file.", {"_internalToolBlocks": ["fixture/read"]}, {})
    assert plan["skillNeeded"] and plan["skillTool"] == "read_one"
    assert plan["skillParams"] == {"path": "fixture.txt"}

    denied = planner.plan_agent_turn("Inspect the file.", {"_internalToolBlocks": ["core"]}, {})
    assert not denied["skillNeeded"]
    assert denied["argumentValidation"]["issues"][0]["code"] == "tool_not_visible"


def test_ambiguous_legacy_tool_envelope_is_never_parsed_as_its_inner_json_plan():
    from backend.agent.responses import parse_llm_plan_response

    response = ('<tool_call><function=call_tool><parameter=arguments>{"action":"reply","reply":"inner"}'
                '</parameter><parameter=arguments>{}</parameter></function></tool_call>')
    assert parse_llm_plan_response(response) is None
