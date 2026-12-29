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
