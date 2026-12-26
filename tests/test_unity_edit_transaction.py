"""Exercise the projected model contract and the centralized approval owner."""
from uuid import UUID

import pytest

from agent_approval_policy import mandatory_write_confirmation
from backend.context.selection import model_tool_payload
from backend.host import composition
from backend.tools.contracts import AgentGatewayError
from backend.unity import editor, transaction, udon
from backend.unity.transaction_contract import CORE, NAME, OPERATIONS, PREVIEW
from tests.test_native_operation_projection import projected
from unity_mcp_tool_contract import required_tool_names

MATERIAL = {"id": "mat", "op": "material", "args": {"path": "Assets/Room/Floor.mat", "shader": "Standard"}}


def dispatch(tools, name, **args):
    return model_tool_payload("call_tool", {"tool": name, "arguments": args}, tools)


def test_transaction_discovery_and_execution_scope():
    gateway = composition.AGENT_GATEWAY
    for module in ("avatar", "world"):
        assert CORE in required_tool_names(["core", module])
    for layer in ("planning", "execution"):
        public = {t["name"] for t in gateway.build_external_mcp_tools(layer, tool_blocks=["*"])}
        assert (NAME in public) == (layer == "execution")
        _, tools = projected(layer)
        op = "unity_execute_transaction"
        assert dispatch(tools, op, mode="preview", steps=[MATERIAL])[0]["action"] == "skill"
        apply, _ = dispatch(tools, op, mode="apply", steps=[MATERIAL])
        assert bool(apply) == (layer == "execution")
    assert mandatory_write_confirmation(NAME, True, "review") == ("review", False)
    for steps in ([], [MATERIAL] * 33, [{**MATERIAL, "op": "delete"}]):
        assert dispatch(tools, op, mode="apply", steps=steps)[0] is None
    assert dispatch(tools, op, mode="apply", steps=[{**MATERIAL, "id": str(i)} for i in range(32)])[0]
    assert gateway._tools[PREVIEW].handler
    assert all(gateway.approval_transactions.registered_write_handler(name) for name, _ in OPERATIONS.values())


def test_material_scope_cannot_be_expanded_by_container():
    inner = OPERATIONS["material"][0]
    _, tools = projected("execution", skillPolicy={"disallowedTools": [inner]})
    for scope in (tools, projected("execution", unloadedToolBlocks=["appearance/materials_shaders"])[1]):
        plan, error = dispatch(scope, "unity_execute_transaction", mode="apply", steps=[MATERIAL])
        assert plan is None and error["issues"][0]["code"] == "tool_not_visible"
    planner = composition.RUNTIME_PLANNER
    service = composition.AGENT_GATEWAY.approval_transactions
    config = service._ports.ensure_config()
    args = {"steps": [MATERIAL]}
    service._authorize_steps(args, config)
    with planner.bind_role_instructions("", allowed_tools=[PREVIEW, NAME]):
        with pytest.raises(AgentGatewayError, match="outside active tool scope"):
            service._authorize_steps(args, config)
    with pytest.raises(AgentGatewayError, match="outside active tool scope"):
        service._authorize_steps(args, config, context={"skillPolicy": {"disallowedTools": [inner]}})


def test_one_approved_plan_uses_only_the_authoritative_preview(monkeypatch):
    scope = {"diff": [{"id": "mat"}], "absent": ["Assets/Room/Floor.mat", "Assets/Room/Floor.mat.meta"]}
    def inspect(params, name, args):
        assert name == CORE and args == {"steps": [MATERIAL], "preview": True}
        return {"ok": True, "scope": scope}
    monkeypatch.setattr(transaction.asset_previews, "_invoke_authoritative_unity_preview", inspect)
    handler = composition.AGENT_GATEWAY.approval_transactions.registered_write_handler(NAME)
    prepared, shown = handler.request_preparer({"steps": [MATERIAL]}, {"scope": "untrusted"})
    assert shown["scope"] == scope
    assert handler.approved_execution_plan_builder(prepared) == [
        (CORE, {"steps": [MATERIAL], "preview": False, "scope": scope})]


def test_scan_never_swallows_a_target(monkeypatch):
    _, tools = projected("planning")
    target = {"scenePath": "Assets/Other.unity", "gameObjectPath": "Room", "componentType": "Light",
              "serializedPropertyPath": "m_Intensity"}
    name = "unity_get_property"
    assert dispatch(tools, name, **target)[0]
    scan = {"paths": ["Room"], "fields": ["m_Intensity"], "limit": 3}
    assert dispatch(tools, name, scan=scan)[0]
    monkeypatch.setattr(editor, "invoke_unity_mcp", lambda *a: pytest.fail("invalid request reached Unity"))
    for args in ({**target, "scan": {}}, {"scenePath": target["scenePath"], "scan": scan}):
        assert dispatch(tools, name, **args)[0] is None
        assert not editor.read_component_property_sync(args)["ok"]


def test_batch_variable_approval_binds_previous_values(monkeypatch):
    name = "vrcforge_set_udonsharp_variable"
    args = {"behaviourId": "component", "variables": [
        {"variable": "levels", "declaredType": "System.Single[]", "value": 0.5, "index": 0}]}
    monkeypatch.setattr(udon, "uuid4", lambda: UUID(int=1))
    def capture(value):
        card = {"ok": True, "scope": {"scenePath": "Assets/Room.unity"}, "before": {"levels": [value]}}
        monkeypatch.setattr(udon.asset_previews, "_invoke_authoritative_unity_preview", lambda *a: card)
        prepared, shown = udon.prepare(name, args, None)
        wire = udon.plan(name, prepared)[0][1]
        assert wire["scope"]["before"] == shown["before"]
        return wire
    assert capture(0) != capture(7)
