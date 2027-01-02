"""The batch transport carries no extra tool authority."""
from dataclasses import replace
import hashlib
import threading
import json

import pytest

from backend.agent.planner import RuntimePlannerService
from agent_runtime_session_state import AgentRuntimeSessionState, AgentRuntimeSessionStatePorts, NATIVE_RUNTIME_CONTEXT_PREFIX
from backend.context.native import build_native_plan_request, loaded_native_tool_definitions
from backend.context.selection import current_authority, model_tool_payload
from backend.tools.contracts import PlannerCatalogSnapshot, PlannerTool
from backend.tools.schemas import validate_planner_tool_arguments
from tests.test_runtime_planner_service import FakeCatalog
from tool_effect import ToolEffect


LEAF = "behavior/animator_clips_bindings"
READ = PlannerTool("inspect", "Inspect.", "read", "registered_read", write=False, block=LEAF,
                   input_schema={"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]})
PREVIEW = PlannerTool("preview_edit", "Preview.", "read", "registered_preview", write=False, block=LEAF,
                      preview_for="edit")
WRITE = PlannerTool("edit", "Edit.", "write", "registered_edit", write=True, block=LEAF)
CONTROL = PlannerTool("control", "Control.", "runtime/control", "vrcforge_control", effect=ToolEffect.SESSION)
LIVE = PlannerCatalogSnapshot(visible_tools=(READ, PREVIEW, WRITE))


def project(catalog=LIVE, *, queued=False, **observe):
    planner = RuntimePlannerService(catalog=FakeCatalog(planning=catalog), desktop=None)
    return build_native_plan_request(planner.projection, [], observe=observe, exposure_layer="execution",
        project_context_active=True, project_path="", internal_tool_blocks=["core"], global_instructions="",
        project_instructions="", dispatch_only=queued)


def decode(tools, name, args, catalog=LIVE):
    return model_tool_payload("call_tool", {"tool": name, "arguments": args}, tools, catalog=catalog)


def test_batch_is_a_fixed_native_dispatcher_with_a_flat_step_contract():
    progress = PlannerTool("progress_update", "Update.", "session", "vrcforge_progress_update", effect="session")
    live = replace(LIVE, visible_tools=(*LIVE.visible_tools, progress))
    request, tools = project(live)
    definition, = [t["function"] for t in request["tools"] if t["function"]["name"] == "call_batch"]
    assert "When to use:" in definition["description"] and "When NOT to use:" in definition["description"]
    assert '"$from"' in definition["description"] and "call_batch" in request["instructions"]
    schema = definition["parameters"]
    for available in (tools, project(live, queued=True)[1], current_authority(tools, live, [LEAF])):
        batch, = [t for t in available if t.name == "call_batch"]
        assert batch.category == "runtime/dispatch" and batch.input_schema == schema
    step = {"id": "s", "tool": "inspect", "arguments": {"key": "a"}}
    args = {"steps": [step, {"tool": "inspect", "arguments": {"key": {"$from": "s", "pointer": "/x"}}}],
            "progressDelta": {"progressId": "current", "status": "in_progress"}}
    assert validate_planner_tool_arguments(schema, args)["ok"]
    for invalid in ({"steps": []}, {"steps": [{"tool": "inspect"}]}, {"steps": [{**step, "code": ""}]},
                    {**args, "checkpoint_choice": {"mode": "skip", "quote": "skip"}}):
        assert not validate_planner_tool_arguments(schema, invalid)["ok"]
    assert decode(tools, "call_batch", args, live)[0] is None
    correction = {"action": "correct", "tool": "call_batch", "arguments": args, "correction_for_action_id": "x"}
    assert model_tool_payload("vrcforge_runtime_action", correction, tools, catalog=live)[0] is None
    assert model_tool_payload("call_batch", args, tools, catalog=live)[0] is None


@pytest.mark.parametrize("queued", [False, True])
def test_delta_is_discoverable_only_with_current_progress_authority(queued):
    progress = replace(CONTROL, name="update_item", runtime_name="vrcforge_progress_update")
    live = replace(LIVE, visible_tools=(*LIVE.visible_tools, progress))
    for scope in ({}, {"skillPolicy": {"disallowedTools": [progress.runtime_name]}}, {"childReadOnly": True}):
        _, tools = project(live, queued=queued, **scope)
        for name in ("call_batch", "call_tool"):
            dispatcher = next(tool for tool in tools if tool.name == name)
            fields = dispatcher.input_schema["properties"]
            assert ("progressDelta" in fields) == (not scope)
            if not scope:
                assert "top-level" in fields["progressDelta"]["description"]
                assert fields["progressDelta"]["additionalProperties"] is False


@pytest.mark.parametrize("queued", [False, True])
def test_registered_alias_needs_unique_current_route_and_uses_the_same_schema(queued):
    _, tools = project(queued=queued)
    for arguments in ({"key": "x"}, {"key": 1}):
        assert decode(tools, READ.runtime_name, arguments) == decode(tools, READ.name, arguments)
    assert decode(tools, PREVIEW.runtime_name, {"mode": "preview"})[0]["action"] == "skill"
    assert decode(tools, PREVIEW.runtime_name, {"mode": "apply"})[0] is None
    assert decode(tools, WRITE.runtime_name, {"mode": "apply"})[0]["action"] == "write"
    assert decode(tools, "read", {"key": "x"})[0] is None
    limited = project(queued=queued, unloadedToolBlocks=[LEAF])[1]
    for name in (READ.name, READ.runtime_name):
        assert decode(limited, name, {"key": "x"})[0] is None
    assert decode(limited, WRITE.runtime_name, {"mode": "apply"})[0] is None
    unlocked = project(queued=queued, skillPolicy={"allowedTools": [PREVIEW.runtime_name]})[1]
    assert decode(unlocked, READ.runtime_name, {"key": "x"})[0]["action"] == "skill"
    assert decode(unlocked, WRITE.runtime_name, {"mode": "apply"})[0]["action"] == "write"
    revoked = replace(LIVE, visible_tools=(PREVIEW,))
    restricted = list(current_authority(tools, revoked, ()))
    assert decode(restricted, WRITE.runtime_name, {"mode": "apply"}, revoked)[0] is None
    shared = replace(LIVE, visible_tools=(READ, replace(READ, name="other")))
    assert decode(project(shared)[1], READ.runtime_name, {"key": "x"}, shared)[0] is None


def test_skill_restrictions_exclude_even_resident_operations_from_dispatch():
    live = replace(LIVE, visible_tools=(replace(READ, block="core"),))
    _, tools = project(live, skillPolicy={"disallowedTools": [READ.runtime_name]})
    for name in (READ.name, READ.runtime_name):
        assert decode(tools, name, {"key": "x"}, live)[0] is None


def test_batch_rejects_an_unregistered_writer_before_scheduling_reads():
    from backend.agent.batch_arguments import BatchError, parse_batch
    from backend.unity.transaction_contract import NAME, SCHEMA

    transaction = PlannerTool("unity_execute_transaction", "Execute an explicit transaction.", "write", NAME,
                              write=True, input_schema=SCHEMA)
    catalog = replace(LIVE, visible_tools=(*LIVE.visible_tools, transaction))
    _, tools = project(catalog)
    raw = json.dumps({"steps": [{"id": "write", "tool": WRITE.name,
                                  "arguments": {"mode": "apply"}}]})
    with pytest.raises(BatchError, match="shared recovery contract") as error:
        parse_batch(raw, tools, catalog)
    assert error.value.issues[0] == {"path": "steps[0].tool", "code": "separate_action"}


def test_read_ends_a_write_run_but_cannot_split_one_explicit_group():
    from backend.agent.batch_arguments import BatchError, parse_batch

    from backend.unity.transaction_contract import NAME, SCHEMA

    transaction = PlannerTool("unity_execute_transaction", "Execute an explicit transaction.", "write", NAME,
                              write=True, input_schema=SCHEMA)
    catalog = replace(LIVE, visible_tools=(READ, PREVIEW, replace(WRITE, batch_boundary=""), transaction))
    _, tools = project(catalog)
    raw = json.dumps({"steps": [
        {"id": "write", "tool": WRITE.name, "arguments": {"mode": "apply"}},
        {"id": "read", "tool": READ.name, "arguments": {"key": "after"}},
    ]})
    with pytest.raises(BatchError, match="transaction_unavailable"):
        parse_batch(raw, [t for t in tools if t.runtime_name != NAME], catalog)
    steps, _ = parse_batch(raw, tools, catalog)
    assert [step.target.write for step in steps] == [True, False]
    data = json.loads(raw)
    data["steps"].append({**data["steps"][0], "id": "other"})
    resumed, _ = parse_batch(json.dumps(data), tools, catalog)
    assert [step.target.write for step in resumed] == [True, False, True]
    for index in (0, 2):
        data["steps"][index]["atomicityGroup"] = "same"
    with pytest.raises(BatchError) as error:
        parse_batch(json.dumps(data), tools, catalog)
    assert error.value.issues[0] == {"path": "steps[2].atomicityGroup", "code": "invalid_group"}


def test_an_observation_reader_needs_no_write_or_parallel_authority():
    from backend.agent.batch_arguments import parse_batch
    reader = replace(READ, category="runtime/observation")
    catalog = replace(LIVE, visible_tools=(reader,))
    _, tools = project(catalog)
    parsed, _ = parse_batch(json.dumps({"steps": [
        {"tool": "inspect", "arguments": {"key": "a"}},
        {"tool": "inspect", "arguments": {"key": "b"}},
    ]}), tools, catalog)
    assert [step.target for step in parsed] == [reader, reader]


@pytest.mark.parametrize("shared", [False, True])
def test_live_writer_owns_independent_and_shared_execution_separately(shared):
    from backend.agent.batch_arguments import BatchError, parse_batch
    from backend.unity.transaction_contract import NAME, SCHEMA

    writer = replace(WRITE, batch_independent=True, batch_boundary="" if shared else "Separate recovery.")
    catalog = replace(LIVE, visible_tools=(READ, PREVIEW, writer))
    request, tools = project(catalog)
    text = next(row["function"]["description"] for row in request["tools"] if row["function"]["name"] == "call_batch")
    assert "vrcforge_execute_transaction" not in text and "mode=preview" in text
    assert "batchMode" in text and writer.name not in text
    definition, = loaded_native_tool_definitions([writer])
    assert definition["batchMode"] == ("group" if shared else "independent")
    first = {"id": "a", "tool": WRITE.name, "arguments": {"mode": "apply"}}
    second = {**first, "id": "b"}
    independent = json.dumps({"steps": [{**first, "atomicityGroup": "x"}, {**second, "atomicityGroup": "y"}]})
    steps, _ = parse_batch(independent, tools, catalog)
    assert all(step.independent for step in steps)
    implicit = json.dumps({"steps": [first, second]})
    same = json.dumps({"steps": [{**first, "atomicityGroup": "x"}, {**second, "atomicityGroup": "x"}]})
    if shared:
        with pytest.raises(BatchError, match="transaction_unavailable"):
            parse_batch(same, tools, catalog)
        transaction = PlannerTool("public_transaction", "Apply.", "write", NAME, write=True, input_schema=SCHEMA)
        catalog = replace(catalog, visible_tools=(*catalog.visible_tools, transaction))
        request, tools = project(catalog)
        assert text == next(row["function"]["description"] for row in request["tools"] if row["function"]["name"] == "call_batch")
        assert not any(step.independent for step in parse_batch(same, tools, catalog)[0])
    else:
        with pytest.raises(BatchError, match="invalid_group"):
            parse_batch(same, tools, catalog)
    assert all(step.independent != shared for step in parse_batch(implicit, tools, catalog)[0])


def test_loading_writers_appends_batch_modes_without_changing_native_tools():
    from backend.unity.transaction_contract import NAME
    from responses_native_protocol import flat_function_tools

    writers = (
        replace(WRITE, batch_independent=True),
        replace(WRITE, name="txn", runtime_name=NAME),
        replace(WRITE, name="grouped", runtime_name="shared", batch_boundary=""),
        replace(WRITE, name="solo", runtime_name="solo"),
        replace(WRITE, name="dual", runtime_name="dual", batch_boundary="", batch_independent=True),
        replace(WRITE, name="other", runtime_name="other", batch_independent=True),
    )
    # A leaf outside the always-callable directory exposes only explicitly loaded names.
    catalog = PlannerCatalogSnapshot(visible_tools=tuple(replace(w, block="custom/tools") for w in writers))
    planner = RuntimePlannerService(catalog=FakeCatalog(planning=catalog), desktop=None)
    state = AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(threading.RLock()))
    history, modes, tools_bytes = [], {}, []
    for count in (0, 1, 3, 6):
        if count:
            state.load_internal_tool_block_selected("s", "custom/tools", [w.name for w in writers[:count]])
        request, _ = build_native_plan_request(planner.projection, history, exposure_layer="execution",
            observe={"internalToolSelections": state.internal_tool_selections("s")},
            internal_tool_blocks=state.internal_tool_blocks("s"), project_context_active=True,
            project_path="", global_instructions="", project_instructions="")
        tools_bytes.append(json.dumps(flat_function_tools(request["tools"]), ensure_ascii=False, separators=(",", ":")).encode())
        assert request["messages"][:len(history)] == history
        for message in request["messages"][len(history):]:
            if "loadedToolDefinitions" in message.get("content", ""):
                payload = json.loads(message["content"][len(NATIVE_RUNTIME_CONTEXT_PREFIX):])
                for definition in payload["loadedToolDefinitions"]:
                    assert definition["name"] not in modes
                    modes[definition["name"]] = definition["batchMode"]
        assert len(modes) == count
        history = request["messages"]
    assert len({hashlib.sha256(data).digest() for data in tools_bytes}) == 1
    assert modes == {"edit": "independent", "txn": "transaction_only", "grouped": "group",
                     "solo": "separate_only", "dual": "group", "other": "independent"}


def test_project_binding_applies_before_dispatch_and_after_resolving_fields(tmp_path):
    from backend.agent.batch_arguments import BatchError, parse_batch

    reader = replace(READ, input_schema={"type": "object"})
    catalog = replace(LIVE, visible_tools=(reader,))
    _, tools = project(catalog)
    args = {"key": {"$from": "a", "pointer": "/name"}, "projectPath": str(tmp_path / "other")}
    raw = {"steps": [{"id": "a", "tool": READ.name, "arguments": {}}, {"tool": READ.name, "arguments": args}]}
    with pytest.raises(BatchError, match="project_changed"):
        parse_batch(json.dumps(raw), tools, catalog, project_root=tmp_path)
    args["projectPath"] = {"$from": "a", "pointer": "/path"}
    step = parse_batch(json.dumps(raw), tools, catalog, project_root=tmp_path)[0][-1]
    with pytest.raises(BatchError, match="project_changed"):
        step.payload(tools, catalog, {"a": {"name": "k", "path": str(tmp_path / "other")}}, project_root=tmp_path)


def test_batch_reports_session_control_as_a_separate_top_level_action():
    from backend.agent.batch_arguments import BatchError, parse_batch

    catalog = replace(LIVE, visible_tools=(*LIVE.visible_tools, CONTROL))
    _, tools = project(catalog)
    raw = json.dumps({"steps": [{"id": "control", "tool": CONTROL.name, "arguments": {}}]})
    with pytest.raises(BatchError, match="Session and control operations are top-level calls") as error:
        parse_batch(raw, tools, catalog)
    assert error.value.issues[0]["code"] == "separate_action"
    assert "call_tool" in str(error.value) and CONTROL.name in str(error.value)
    assert decode(tools, CONTROL.name, {}, catalog)[0] is not None


def test_unstageable_dependency_is_explained_before_the_first_read():
    from backend.agent.batch_arguments import BatchError, parse_batch

    catalog = replace(LIVE, visible_tools=(READ, PREVIEW, replace(WRITE, batch_boundary="")))
    _, tools = project(catalog)
    raw = json.dumps({"steps": [
        {"tool": READ.name, "arguments": {"key": "before"}},
        {"id": "edit", "tool": WRITE.name, "arguments": {"mode": "apply"}},
        {"tool": WRITE.name, "arguments": {"mode": "apply", "key": {"$from": "edit", "pointer": "/id"}}},
    ]})
    with pytest.raises(BatchError, match="steps\\[2\\].arguments.key .*staged") as failure:
        parse_batch(raw, tools, catalog)
    assert failure.value.issues[0]["code"] == "unstaged_dependency"
