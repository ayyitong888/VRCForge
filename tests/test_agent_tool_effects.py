from __future__ import annotations

import ast
from pathlib import Path

import pytest

from backend.host import composition
from backend.host.gateway import AgentGateway
from agent_mcp_2026 import PROTOCOL_VERSION, Mcp2026Router
from agent_mcp_standard import LATEST_PROTOCOL_VERSION, McpStandardRouter
from tool_effect import ToolEffect


def test_all_first_party_registration_sites_declare_an_effect() -> None:
    missing = []
    for module in Path(__file__).resolve().parents[1].glob("*.py"):
        source = module.read_bytes()
        if b"register_tool" not in source:
            continue
        for call in ast.walk(ast.parse(source, filename=str(module))):
            if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                continue
            if call.func.attr != "register_tool":
                continue
            if not any(keyword.arg in {"write", "effect"} for keyword in call.keywords):
                missing.append(f"{module.name}:{call.lineno}")
    assert not missing


def test_all_first_party_runtime_tools_and_projections_share_the_declared_effect() -> None:
    gateway = composition.AGENT_GATEWAY
    config = gateway.external_config.ensure_config()
    assert gateway._tools and gateway._write_handlers
    assert all(tool.effect is not None for tool in gateway._tools.values())
    for tool in gateway._tools.values():
        descriptor = gateway.external_catalog.shared_agent_tool_descriptor(tool.name, write=False, config=config)
        assert descriptor["effect"] == descriptor["_meta"]["effect"] == tool.effect.value, tool.name
    for handler in gateway._write_handlers.values():
        descriptor = gateway.external_catalog.shared_agent_tool_descriptor(handler.name, write=True, config=config)
        assert descriptor["effect"] == descriptor["_meta"]["effect"] == "write", handler.name
    for project_context in (True, False):
        catalog = composition.create_runtime_planner_catalog().read(
            "execution", project_context_active=project_context,
        )
        for tool in catalog.routable_tools:
            registered = gateway._tools.get(tool.runtime_name)
            expected = registered.effect if registered else ToolEffect.WRITE
            assert tool.effect is expected, tool.name


def test_session_changes_have_a_separate_effect_from_reads_and_approved_writes() -> None:
    tools = composition.AGENT_GATEWAY._tools
    for name in (
        "vrcforge_progress_replace",
        "vrcforge_progress_create",
        "vrcforge_progress_update",
        "vrcforge_progress_delete",
        "vrcforge_load_internal_tool_block",
        "vrcforge_unload_internal_tool_block",
        "vrcforge_delegate_subagent",
    ):
        assert tools[name].effect is ToolEffect.SESSION
        assert tools[name].write is False
    assert tools["vrcforge_progress_list"].effect is ToolEffect.READ
    assert tools["vrcforge_execute_shell"].effect is ToolEffect.WRITE


@pytest.mark.parametrize("mode", ["approval", "auto", "roslyn_full_auto"])
def test_missing_effect_uses_the_existing_write_approval(mode: str, tmp_path: Path) -> None:
    from tests.test_native_permission_modes import _set_mode
    from tests.test_native_runtime_gateway import call, run, setup_gateway

    name = "vrcforge_unclassified_fixture"
    project = tmp_path / "UnityProject"
    for folder in ("Assets", "Packages", "ProjectSettings"):
        (project / folder).mkdir(parents=True)
    gateway, _, _ = setup_gateway(
        tmp_path, [call("unclassified", name, {"value": "exact"})],
    )
    _set_mode(gateway, mode)
    handled = []
    gateway.register_tool(name, "Fixture", "read/debug", lambda args: handled.append(args) or {
        "ok": True, "status": "written", "committed": True, "persistedReadback": True,
    })
    tool = gateway._tools[name]
    config = gateway.external_config.ensure_config()
    assert tool.effect is None
    assert tool.write is True
    assert tool.effective_effect is ToolEffect.WRITE
    assert not gateway.external_catalog.tool_available(tool, config, "planning", external=False)
    assert gateway.external_catalog.tool_available(tool, config, "execution", external=False)
    assert not gateway.external_catalog.read_tool_block(tool, config)
    assert gateway.runtime_skills.execute(name, {}, "fixture")["status"] == "blocked"

    result = run(gateway, project, message="Use the fixture write", maxAgenticTurns=1)
    [approval] = gateway.approval_transactions.list_approvals()
    assert approval["targetTool"] == name
    assert approval["arguments"]["projectPath"] == str(project)
    if mode == "roslyn_full_auto":
        assert result["write"]["status"] == "done"
        assert approval["status"] == "applied" and not approval.get("requiresExplicitApproval")
    else:
        assert result["write"]["status"] == "awaiting_approval" and not handled
        assert approval["requiresExplicitApproval"] and approval["id"] == result["approval_id"]
        gateway.approval_transactions.approve(approval["id"])
    applied = gateway.approval_transactions.apply_approved({"approval_id": approval["id"]})
    assert applied["status"] == "done"
    assert applied["checkpoint"]["ok"] is True
    assert len(handled) == 1 and handled[0]["value"] == "exact"


@pytest.mark.parametrize("mode", ["approval", "auto", "roslyn_full_auto"])
def test_missing_effect_uses_the_current_write_mode_for_external_mcp(mode: str, tmp_path: Path) -> None:
    from tests.external_mcp_approval_support import review_external_proposal
    from tests.test_native_permission_modes import _set_mode

    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit")
    _set_mode(gateway, mode)
    project = tmp_path / "UnityProject"
    for folder in ("Assets", "Packages", "ProjectSettings"):
        (project / folder).mkdir(parents=True)
    handled = []
    name = "vrcforge_unclassified_fixture"
    gateway.register_tool(name, "Fixture", "read/debug", lambda args: handled.append(args) or {
        "ok": True, "status": "written", "committed": True, "persistedReadback": True,
    })
    gateway.external_catalog.register_external_mcp_unity_tool(name, "avatar")
    descriptor = next(tool for tool in gateway.build_external_mcp_tools(
        "execution", tool_blocks=["avatar"],
    ) if tool["name"] == name)
    assert descriptor["effect"] == "write"
    assert descriptor["effectDeclared"] is False
    assert descriptor["requiresApproval"] is True
    assert name not in {tool["name"] for tool in gateway.build_external_mcp_tools(
        "planning", tool_blocks=["avatar"],
    )}

    # An unclassified tool cannot turn its write into a trusted preview.
    args = {"projectPath": str(project), "value": "exact", "preview": True}
    direct = gateway.tool_calls.call_tool(name, args, agent_name="fixture")
    if mode == "roslyn_full_auto":
        assert direct["status"] == "done" and direct["approval"]["checkpoint"]["ok"]
        assert len(handled) == 1
        handled.clear()
        applied = gateway.external_tools.call_external_mcp_tool(name, args)
    else:
        assert direct["status"] == "pending"
        assert direct["approval"]["requiresExplicitApproval"] is True
        assert not handled
        proposal = gateway.external_tools.call_external_mcp_tool(name, args)
        assert proposal["status"] == "awaiting_approval"
        assert not handled
        rejected = gateway.external_tools.call_external_mcp_tool(
            name, {**args, "confirmation": {**proposal["confirmation"], "decision": "approve"}},
        )
        assert rejected["status"] == "awaiting_approval" and not handled
        confirmation = review_external_proposal(gateway, proposal)
        applied = gateway.external_tools.call_external_mcp_tool(name, {**args, "confirmation": confirmation})
    assert applied["status"] == "done"
    assert applied["checkpointId"] == applied["checkpoint"]["id"]
    assert applied["checkpoint"]["status"] in {"created", "ready"}
    assert len(handled) == 1 and handled[0]["value"] == "exact"


@pytest.mark.parametrize("surface", ["2026", "stdio"])
def test_external_mcp_hints_require_an_explicit_read_declaration(surface: str) -> None:
    descriptors = [
        {"name": "observe", "effect": "read"},
        {"name": "progress", "effect": "session"},
        {"name": "change", "effect": "write"},
        {"name": "unclassified", "annotations": {"readOnlyHint": True}},
    ]
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {
        "_meta": {
            "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
            "io.modelcontextprotocol/clientCapabilities": {},
            "io.modelcontextprotocol/clientInfo": {"name": "effects-test", "version": "1"},
        }
    }}
    if surface == "2026":
        router = Mcp2026Router(lambda _params: descriptors, lambda _name, _params: {})
        response, _ = router.handle(request)
    else:
        router = McpStandardRouter(lambda: descriptors, lambda _name, _params: {})
        router.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": LATEST_PROTOCOL_VERSION, "capabilities": {},
            "clientInfo": {"name": "effects-test", "version": "1"},
        }})
        response = router.handle({**request, "params": {}})
    listed = {tool["name"]: tool for tool in response["result"]["tools"]}
    assert {name: tool["annotations"]["readOnlyHint"] for name, tool in listed.items()} == {
        "observe": True, "progress": False, "change": False, "unclassified": False,
    }


@pytest.mark.parametrize("name,block", [
    ("vrcforge_scan_project_index", "project"),
    ("vrcforge_export_interrupted_apply_incident_bundle", "checkpoint"),
])
def test_external_app_artifact_tools_keep_their_existing_direct_lane(name: str, block: str, tmp_path: Path) -> None:
    from tests.test_native_permission_modes import _set_mode

    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit")
    _set_mode(gateway, "approval")
    registered = composition.AGENT_GATEWAY._tools[name]
    calls = []
    gateway.register_tool(name, registered.description, registered.category, lambda args: calls.append(args) or {
        "ok": True, "message": "The App artifact was written.",
        "commitState": "complete", "committed": True, "persistedReadback": True,
    }, write=registered.write, effect=registered.effect)

    descriptor = next(tool for tool in gateway.build_external_mcp_tools(
        "execution", tool_blocks=[block],
    ) if tool["name"] == name)
    assert descriptor["effect"] == "write"
    assert descriptor["_meta"]["permission"] == "Write"
    assert name not in {tool["name"] for tool in gateway.build_external_mcp_tools(
        "planning", tool_blocks=[block],
    )}

    arguments = {"projectPath": str(tmp_path)} if block == "project" else {"recoveryId": "fixture"}
    result = gateway.external_tools.call_external_mcp_tool(name, arguments)
    assert result["status"] == "done"
    assert result["result"]["persistedReadback"] is True
    assert calls == [arguments]
    assert not gateway.approval_transactions.list_approvals()
    assert not gateway.list_external_mcp_pending_confirmations()
