from backend.agent import responses as planner_responses
from backend.context import selection as tool_selection
import json

import pytest

from backend.tools.contracts import PlannerCatalogSnapshot, PlannerTool
from tests.test_native_runtime_gateway import budgeted_request_history, call, finish, run, setup_gateway
from tests.test_runtime_planner_service import FakeCatalog, native_call


def catalog_tools():
    return (
        PlannerTool("list_internal_tool_blocks", "Discover.", "read", runtime_name="vrcforge_list_internal_tool_blocks", write=False),
        PlannerTool("load_internal_tool_block", "Load.", "read", runtime_name="vrcforge_load_internal_tool_block",
                    input_schema={"type": "object", "properties": {"block": {"type": "string"}, "tools": {"type": "array", "items": {"type": "string"}}}}, effect="session"),
        PlannerTool("read_text_file", "Read.", "read", runtime_name="vrcforge_read_text_file", block="files", write=False),
    )


@pytest.mark.parametrize("attempted", ["read_text_file", "vrcforge_read_text_file", "vrc_not_a_registered_alias"])
def test_rejected_native_call_gets_current_recipe_then_loads_and_runs(tmp_path, attempted):
    tools = catalog_tools()
    gateway, model, invoked = setup_gateway(tmp_path, [])
    load_calls = []

    def load(args):
        if not args.get("block"):
            return {"ok": True, "blocks": [{"name": "files", "toolNames": ["read_text_file"]}]}
        assert args["block"] == "files" and args["tools"] == ["read_text_file"]
        load_calls.append(args)
        blocks = gateway.runtime_sessions.load_internal_tool_block_selected(args["sessionId"], args["block"], args["tools"])
        return {"ok": True, "status": "loaded", "loadedBlocks": sorted(blocks), "selectedTools": args["tools"]}

    gateway.register_tool("vrcforge_load_internal_tool_block", "When to use: load. When NOT to use: writes.", "read/debug", load, effect="session")
    gateway.register_tool("vrcforge_list_internal_tool_blocks", "When to use: discover. When NOT to use: writes.", "read/debug",
                          lambda _args: {"ok": True, "blocks": [{"name": "files", "toolNames": ["read_text_file"]}]}, write=False)
    gateway.turns._runtime_planner._catalog = FakeCatalog(planning=PlannerCatalogSnapshot(visible_tools=tools, routable_tools=tools))

    def recover(request):
        assert not invoked and not load_calls
        paired = budgeted_request_history(request)[-1]
        assert paired["role"] == "tool" and paired["tool_call_id"] == "rejected"
        data = json.loads(paired["content"])["observations"][0]
        recipe = json.loads(data["admissionError"].split("Next call: ", 1)[1])
        advertised = {entry["function"]["name"] for entry in request["tools"]}
        assert recipe["name"] in advertised
        assert "list_internal_tool_blocks" not in advertised
        if attempted == "vrc_not_a_registered_alias":
            assert recipe == {"name": "load_internal_tool_block", "arguments": {"tools": []}}
        else:
            assert recipe == {"name": "load_internal_tool_block", "arguments": {"block": "files", "tools": ["read_text_file"]}}
        return call("recovery", recipe["name"], recipe["arguments"])

    responses = [call("rejected", attempted, {"path": "a.txt"}), recover]
    if attempted == "vrc_not_a_registered_alias":
        responses.append(call("load", "load_internal_tool_block", {"block": "files", "tools": ["read_text_file"]}))
    responses.extend([call("read", "read_text_file", {"path": "a.txt"}), finish])
    model.replies = iter(responses)
    result = run(gateway, tmp_path, maxAgenticTurns=6)
    assert result["plan"]["nextStep"] == "done", result["plan"]
    assert len(invoked) == len(load_calls) == 1
    assert not gateway.runtime_sessions._native_pending(next(iter(gateway.runtime_sessions._native_conversations.values())))


@pytest.mark.parametrize("restricted", [False, True])
@pytest.mark.parametrize("external", [False, True])
def test_recovery_distinguishes_unloaded_tools_from_skill_restrictions(restricted, external):
    from dataclasses import replace
    from internal_tool_blocks import MCP_SERVER_BLOCK
    from tests.test_native_call_batch import batch, read as read_step
    from tests.test_native_context_compaction import fixture
    from tests.test_native_runtime_gateway import NativeModel

    directory, loader, read = catalog_tools()
    if external:
        read = replace(read, name="mcp__files__read", runtime_name="mcp__files__read",
                       server_id="files", block=MCP_SERVER_BLOCK)
    else:
        read = replace(read, block="project_environment/files")
    tools = (directory, loader, read)
    catalog = FakeCatalog(planning=PlannerCatalogSnapshot(visible_tools=tools, routable_tools=tools))
    state, planner, model, turn = fixture(prior=False, limit=64_000, catalog=catalog)
    state.load_internal_tool_block_selected("s", read.block, [read.name])
    state.unload_internal_tool_block("s", read.block)
    assert read.block in turn.unloaded_blocks()
    request = batch(read_step("a.txt", tool=read.name), read_step("b.txt", tool=read.name))
    model.plan_native = NativeModel([request]).plan_native
    policy = {"disallowedTools": [read.runtime_name]} if restricted else {}
    with planner.turn_scope.bind({}):
        decision = planner.plan_agent_turn("Read the file.", {"_internalToolBlocks": ["core"]},
                                           {"skillPolicy": policy}, native_turn=turn)
    failure = decision["argumentValidation"]
    assert failure["issues"][0]["code"] == "tool_not_visible"
    if restricted:
        assert "load_internal_tool_block" not in failure["summary"]
    else:
        recipe = json.loads(failure["summary"].split("Next call: ", 1)[1])
        assert recipe == {"name": loader.name, "arguments": {"block": read.block, "tools": [read.name]}}


def test_recovery_does_not_reveal_planning_hidden_or_user_disabled_tools():
    directory, loader, read = catalog_tools()
    hidden = PlannerTool("hidden_write", "Write.", "write", write=True, block="private")
    activation = PlannerTool("desktop_action", "Act.", "read", requires_user_activation=True, block="desktop", write=False)
    catalog = PlannerCatalogSnapshot(visible_tools=(directory, loader, activation), routable_tools=(directory, loader, read, hidden, activation))
    for name in ("hidden_write", "desktop_action", "vrc_read_text_file"):
        payload, rejection = planner_responses.native_action_payload(native_call(name), [directory, loader], catalog=catalog)
        assert payload is None
        recipe = json.loads(rejection["summary"].split("Next call: ", 1)[1])
        assert recipe == {"name": loader.name, "arguments": {"tools": []}}


def test_recovery_never_invents_a_missing_loader():
    _, _, read = catalog_tools()
    payload, rejection = planner_responses.native_action_payload(native_call(read.name), [], catalog=PlannerCatalogSnapshot(visible_tools=(read,)))
    assert payload is None and "Next call:" not in rejection["summary"]


def test_custom_list_only_catalog_retains_directory_recovery():
    directory, _, read = catalog_tools()
    catalog = PlannerCatalogSnapshot(visible_tools=(directory, read), routable_tools=(directory, read))
    _, selected = tool_selection.select_plan_tools(catalog, ["core"], {})
    assert selected == [directory]
    payload, rejection = planner_responses.native_action_payload(native_call("unknown"), selected, catalog=catalog)
    assert payload is None
    recipe = json.loads(rejection["summary"].split("Next call: ", 1)[1])
    assert recipe == {"name": "call_tool", "arguments": {"tool": directory.name, "arguments": {}}}


def test_registered_preview_corrects_to_advertised_operation_without_executing_alias():
    from backend.tools.modes import model_operations

    _, loader, _ = catalog_tools()
    preview = PlannerTool("preview_clip", "Inspect.", "read", "registered_preview",
                          block="clips", write=False, preview_for="edit_clip")
    writer = PlannerTool("edit_clip", "Edit.", "write", "registered_write", block="clips", write=True)
    catalog = PlannerCatalogSnapshot(visible_tools=(loader, preview, writer))
    models = list(model_operations(catalog.visible_tools))
    for alias in ("registered_preview", "preview_clip", "registered_write"):
        payload, rejection = planner_responses.native_action_payload(native_call(alias), models, catalog=catalog)
        assert payload is None
        assert "tool=edit_clip" in rejection["summary"]
        assert "Next call:" not in rejection["summary"]
    one = PlannerTool("one", "Read.", "read", "shared", write=False)
    two = PlannerTool("two", "Read.", "read", "shared", write=False)
    payload, rejection = planner_responses.native_action_payload(native_call("shared"), [loader, one, two])
    assert payload is None and "ambiguous" in rejection["summary"]


def test_disabled_preview_alias_cannot_be_corrected_to_its_enabled_writer():
    from tests.test_native_context_compaction import fixture
    from tests.test_native_runtime_gateway import NativeModel

    _, loader, _ = catalog_tools()
    preview = PlannerTool("preview", "Preview.", "read", "registered_preview", write=False,
                          block="project_environment/files", preview_for="edit")
    writer = PlannerTool("edit", "Edit.", "write", "registered_write", write=True, block=preview.block)
    catalog = FakeCatalog(planning=PlannerCatalogSnapshot(visible_tools=(loader, preview, writer)))
    _, planner, model, turn = fixture(prior=False, limit=64_000, catalog=catalog)
    model.plan_native = NativeModel([call("inspect", preview.runtime_name, {"mode": "preview"})]).plan_native
    with planner.turn_scope.bind({}):
        decision = planner.plan_agent_turn("Inspect.", {}, {"skillPolicy": {"disallowedTools": [preview.runtime_name]}},
                                           exposure_layer="execution", native_turn=turn)
    assert not decision["writeNeeded"] and not decision["skillNeeded"]
    assert decision["argumentValidation"]["issues"][0]["code"] == "tool_not_visible"
    assert writer.name not in decision["argumentValidation"]["summary"]
