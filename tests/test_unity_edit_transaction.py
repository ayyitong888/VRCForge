"""Exercise the projected model contract and the centralized approval owner."""
from uuid import UUID

import pytest

from approved_unity_execution import current_approved_unity_execution
from backend.context.selection import model_tool_payload
from backend.host import composition
from backend.tools.contracts import AgentGatewayError
from backend.unity import editor, scene_authoring, transaction, udon
from backend.unity.transaction_contract import CORE, NAME, OPERATIONS, PREVIEW
from tests.test_native_operation_projection import projected
from tests.test_checkpoint_user_policy import _bound_context
from tests.test_mcp_write_transaction_contract import _gateway, _unity_project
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
    for steps in ([], [MATERIAL] * 33, [{**MATERIAL, "op": "delete"}]):
        assert dispatch(tools, op, mode="apply", steps=steps)[0] is None
    assert dispatch(tools, op, mode="apply", steps=[{**MATERIAL, "id": str(i)} for i in range(32)])[0]
    assert gateway._tools[PREVIEW].handler
    assert all(gateway.approval_transactions.registered_write_handler(name) for name, _ in OPERATIONS.values())


@pytest.fixture
def transaction_service(tmp_path, monkeypatch):
    gateway = _gateway(tmp_path)
    service = gateway.approval_transactions
    registered = composition.AGENT_GATEWAY.approval_transactions
    for name in (NAME, *(tool for tool, _ in OPERATIONS.values())):
        service._ports.state.write_handlers[name] = registered.registered_write_handler(name)
    project = _unity_project(tmp_path)
    scope = {"existing": [], "absent": ["Assets/Room/Floor.mat", "Assets/Room/Floor.mat.meta"], "directories": []}
    monkeypatch.setattr(transaction.asset_previews, "_invoke_authoritative_unity_preview",
                        lambda *_: {"ok": True, "scope": scope})
    return gateway, project


@pytest.mark.parametrize("skip", [False, True])
def test_full_permission_dispatches_with_user_checkpoint_choice(transaction_service, monkeypatch, skip):
    gateway, project = transaction_service
    service = gateway.approval_transactions
    config = gateway.external_config.ensure_config()
    config.execution_mode = "roslyn_full_auto"
    config.auto_checkpoints_enabled = skip  # Otherwise disabled in settings.
    gateway.external_config.save_config(config)
    calls = []

    def invoke(name, params, args):
        current_approved_unity_execution().claim(CORE, args, project).complete()
        calls.append(name)
        return {"ok": True, "verified": True, "changed": True, "mutationStarted": True, "readback": {"changed": True}}

    monkeypatch.setattr(scene_authoring, "_invoke", invoke)
    monkeypatch.setattr(transaction.checkpoint_io, "prepare_unity_checkpoint_sync",
                        lambda *a, **kw: pytest.fail("User opted out of checkpoints"))
    args = {"projectPath": str(project), "steps": [MATERIAL]}
    result = service.create_apply_request(
        {"target_tool": NAME, "arguments": args}, internal_runtime=True, internal_wrapper=True,
        task_context=_bound_context(project, NAME, args) if skip else None,
    )
    assert result["status"] == "done" and result["autoApproved"]
    if skip:
        args["checkpointChoice"] = {"mode": "skip", "quote": "skip checkpoint"}
    prepared = service.prepare_external_mcp_write(NAME, args, external_session_id="external:test")
    assert not prepared["requiresUserConfirmation"]
    external = service.execute_prepared_external_mcp_write(prepared, external_session_id="external:test")
    assert external["status"] == "done" and external["checkpointSkipped"]
    assert calls == [NAME, NAME]


def test_transaction_uses_strictest_step_policy(transaction_service, monkeypatch):
    gateway, project = transaction_service
    service = gateway.approval_transactions
    config = gateway.external_config.ensure_config()
    config.execution_mode = "auto"
    gateway.external_config.save_config(config)
    service.auto_approval_reviewer = lambda _: "allow_auto"
    args = {"projectPath": str(project), "steps": [MATERIAL]}
    prepared = service.prepare_external_mcp_write(NAME, args)
    assert prepared["riskLevel"] == "medium" and not prepared["requiresUserConfirmation"]
    surface = {"id": "other", "op": "surface", "args": {"path": "Assets/Other.mat", "values": {"RenderQueue": 2000}}}
    args["steps"] = [surface, MATERIAL]
    prepared = service.prepare_external_mcp_write(NAME, args)
    assert prepared["riskLevel"] == "high" and prepared["requiresUserConfirmation"]
    handler = service.registered_write_handler(OPERATIONS["material"][0])
    monkeypatch.setattr(handler, "manual_approval_resolver", lambda args, _: "Review material" if args.get("path") else "")
    request = service.create_apply_request({"target_tool": NAME, "arguments": args}, internal_wrapper=True)
    assert request["approval"]["explicitApprovalReason"] == "Review material"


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
