"""Exercise registered World plans and the real exact-file archive without a running Editor."""
import pytest

from agent_task_loop import AgentTaskLoop
from agent_tool_result_contract import normalize_agent_tool_result
from backend.host import composition
from backend.unity import udon, udon_contract as contract
from unity_mcp_tool_contract import PLANNING_TOOL_NAMES, required_tool_names
from test_checkpoint_created_asset_scope import case, capture, create


def test_world_approval_and_discovery():
    gateway = composition.AGENT_GATEWAY
    public = {t["name"] for t in gateway.build_external_mcp_tools("execution", tool_blocks=["*"])}
    assert set(contract.CORE) <= public
    commands = set(contract.CORE.values())
    assert commands <= required_tool_names(["core", "world"])
    assert commands.isdisjoint(required_tool_names(["core", "avatar"]))
    assert {contract.CORE[name] for name in contract.READS} <= PLANNING_TOOL_NAMES
    assert {contract.CORE[name] for name in contract.WRITES}.isdisjoint(PLANNING_TOOL_NAMES)
    for name in contract.WRITES:
        handler = gateway._write_handlers[name]
        assert handler.requires_approved_execution_context
        assert handler.checkpoint_prepare_handler
        assert name not in gateway._tools


@pytest.mark.parametrize("kind", ["source", "program", "compile"])
def test_exact_world_rollback(tmp_path, monkeypatch, kind):
    generated = "Assets/SerializedUdonPrograms"
    existing, absent, directories, tool = {
        "source": ([], ["Assets/Lamp.cs", "Assets/Lamp.cs.meta"], [], "write_udonsharp_source"),
        "program": ([], ["Assets/Lamp.asset", "Assets/Lamp.asset.meta"], [], "ensure_udonsharp_program"),
        "compile": (["Assets/Lamp.asset", "Assets/Lamp.asset.meta"],
                    [generated + ".meta", generated + "/lamp.asset", generated + "/lamp.asset.meta"],
                    [generated], "compile_udonsharp"),
    }[kind]
    service, project, record = case(tmp_path, existing)
    name = "vrcforge_" + tool
    handler = composition.AGENT_GATEWAY._write_handlers[name]
    assert handler.pre_write_checkpoint_required
    scope = {"existing": existing, "absent": absent, "directories": directories}
    def prepare(root, *, checkpoint_files):
        assert root == project and checkpoint_files == existing + absent
        return {"ok": True}
    monkeypatch.setattr(udon.checkpoint_io, "prepare_unity_checkpoint_sync", prepare)
    result = handler.checkpoint_prepare_handler(project, {"_checkpointTargetTool": name, "_udon": {"scope": scope}})
    footprint = result["assetFootprint"]
    checkpoint = create(service, project, {**record, **footprint, "assetFootprint": footprint, "targetTool": name,
                                           "schema": "vrcforge.checkpoint.v1"})
    for filename in existing + absent:
        dest = project / filename
        dest.parent.mkdir(exist_ok=True)
        dest.write_bytes(b"after")
    assert service._restore_archive_checkpoint(capture(project, checkpoint))["ok"]
    assert all((project / path).read_bytes() == b"before" for path in existing)
    assert all(not (project / path).exists() for path in absent + directories)
    assert (project / "Assets/Unrelated.txt").read_bytes() == b"keep"


def test_source_preview_and_compile_failure_are_separate(monkeypatch, tmp_path):
    name = "vrcforge_write_udonsharp_source"
    params = {"operation": "create", "scriptPath": "Assets/Lamp.cs", "source": "bad identifier",
              "_udon": {"scope": {"existing": ["Assets/Unrelated.txt"]}}}
    scope = {"existing": [], "absent": ["Assets/Lamp.cs", "Assets/Lamp.cs.meta"], "directories": []}
    def preview(_, command, args):
        assert args["preview"] and "_udon" not in args and command == "vrc_write_udonsharp_source"
        return {"ok": True, "scope": scope, "beforeSource": ""}
    monkeypatch.setattr(udon.asset_previews, "_invoke_authoritative_unity_preview", preview)
    handler = composition.AGENT_GATEWAY._write_handlers[name]
    prepared, card = handler.request_preparer(params, {})
    command, args = handler.approved_execution_plan_builder(prepared)[0]
    assert args["scope"] == scope and args["preview"] is False and "+bad identifier" in card["diff"]
    (tmp_path / "Assets").mkdir()
    monkeypatch.setattr(udon.checkpoint_io, "prepare_unity_checkpoint_sync", lambda *a, **kw: {"ok": False})
    assert udon.checkpoint(tmp_path, prepared) == {"ok": False}
    assert not (tmp_path / "Assets/Lamp.cs").exists()
    calls = []
    def invoke(tool, _, payload):
        calls.append(tool)
        if tool == name:
            assert payload == args and command == contract.CORE[tool]
            return {"ok": True, "executed": True, "changed": True, "source": params["source"], "compilation": "unconfirmed"}
        return {"ok": True, "state": "error", "compilation": "error", "operationId": payload["operationId"],
                "jobId": payload["operationId"], "status": "completed", "scriptGuid": "lamp-guid",
                "sourceWriteConfirmed": True, "csharp": [{"file": "Assets/Lamp.cs", "severity": "error",
                "line": 1, "column": 5, "message": "CS1002: ; expected"}]}
    monkeypatch.setattr(udon, "invoke", invoke)
    receipt = handler.handler(prepared)
    assert receipt["writeOccurred"] and not receipt["verified"]
    outcome = normalize_agent_tool_result(receipt, tool_name=name, write=True)
    assert outcome["status"] == outcome["verification"]["state"] == "pending"
    assert outcome["mutationApplied"] is True
    diagnostics = "vrcforge_get_udonsharp_diagnostics"
    route = {"tool": diagnostics, "arguments": {"operationId": args["operationId"], "scriptPath": params["scriptPath"]}}
    assert outcome["nextAction"] == route
    result = udon.read(route["tool"], route["arguments"])
    assert result["state"] == "error" and result["sourceWriteConfirmed"]
    projected = normalize_agent_tool_result(result, tool_name=diagnostics, write=False)
    assert projected["diagnostics"]["csharp"] == [{"file": "Assets/Lamp.cs", "severity": "error",
                                                  "line": 1, "column": 5, "message": "CS1002: ; expected"}]
    assert calls == [name, diagnostics]

@pytest.mark.parametrize("command", ["compile_udonsharp", "ensure_udonsharp_program"])
def test_delayed_sdk_completion_never_replays_write(monkeypatch, command):
    name = "vrcforge_" + command
    args = {"operationId": "op", "scriptPath": "Assets/Lamp.cs", "programGuid": "p", "objectId": "o"}
    calls = []

    def invoke(tool, params, payload):
        calls.append(tool)
        if tool == name:
            return {"ok": True, "executed": True, "changed": True, "settling": True}
        if tool == "vrcforge_get_udonsharp_diagnostics":
            assert payload["operationId"] == "op"
            return {"ok": True, "state": "error" if command == "compile_udonsharp" else "completed",
                    "settlement": "" if len(calls) == 2 else "done"}
        return {"ok": True, "programs": [{"guid": "op", "compiled": True}]}

    monkeypatch.setattr(udon, "invoke", invoke)
    monkeypatch.setattr(udon.time, "sleep", lambda seconds: None)
    receipt = udon.execute(name, {"_udon": args})
    assert calls.count(name) == 1 and calls.count("vrcforge_get_udonsharp_diagnostics") == 2
    if command == "compile_udonsharp":
        assert receipt["compilation"] == "error" and receipt["verified"] and receipt["ok"]
    else:
        assert receipt["verified"] and receipt["program"]["compiled"]


def test_stop_after_dispatch_preserves_pending_sdk_identity(monkeypatch):
    from unity_mcp_core_client import bind_runtime_core_dispatch
    from agent_tool_result_contract import pending_execution_receipt

    calls = []
    def invoke(tool, params, args):
        calls.append(tool)
        return {"ok": True, "settling": True, "executed": True, "changed": True}

    monkeypatch.setattr(udon, "invoke", invoke)
    args = {"operationId": "sdk", "scriptPath": "Assets/Lamp.cs"}
    with bind_runtime_core_dispatch(lambda **kw: not calls):
        receipt = udon.execute("vrcforge_ensure_udonsharp_program", {"_udon": args})
    assert calls == ["vrcforge_ensure_udonsharp_program"]
    assert receipt["waitEnded"] == "stopped" and receipt["writeOccurred"] and not receipt["verified"]
    assert pending_execution_receipt(receipt)["jobId"] == "sdk"
    checkpoint = composition.AGENT_GATEWAY.approval_transactions._finish_created_asset_checkpoint(
        {"assetFootprint": {"archiveAbsentFiles": ["Assets/Lamp.asset"]}}, receipt, pending=True)
    assert checkpoint["postStatePending"] and "createdAssetPostState" not in checkpoint


@pytest.mark.parametrize("keep_child", [False, True])
def test_nested_source_rollback_preserves_surviving_folder_identity(tmp_path, keep_child):
    service, project, record = case(tmp_path)
    parent = "Assets/Scripts"
    nested = parent + "/Lights"
    script = nested + "/Lamp.cs"
    record.update(targetTool="vrcforge_write_udonsharp_source",
                  archiveAbsentDirectories=[parent, nested],
                  archiveAbsentFiles=[parent + ".meta", nested + ".meta", script, script + ".meta"])
    checkpoint = create(service, project, record)
    (project / nested).mkdir(parents=True)
    for name in record["archiveAbsentFiles"]:
        (project / name).write_bytes(b"created")
    from backend.host.gateway import AgentGateway
    tx = AgentGateway(tmp_path / "config.json", tmp_path / "audit").approval_transactions
    receipt = {"schema": "vrcforge.udonsharp.v1", "sourceWriteConfirmed": True,
               "verified": False, "writeOccurred": True, "operationId": "sdk"}
    if keep_child:
        receipt.update(status="pending", waitEnded="stopped")
    else:
        receipt.update(ok=True, verified=True, compilation="error")
    checkpoint = tx._finish_created_asset_checkpoint(checkpoint, receipt, pending=keep_child)
    if keep_child:
        (project / parent / "User.cs").write_bytes(b"user")
    assert service._restore_archive_checkpoint(checkpoint)["ok"]
    assert not (project / nested).exists()
    assert not (project / (nested + ".meta")).exists()
    assert (project / parent).exists() == keep_child
    assert (project / (parent + ".meta")).exists() == keep_child
    if keep_child:
        assert (project / parent / "User.cs").read_bytes() == b"user"
        assert (project / (parent + ".meta")).read_bytes() == b"created"


@pytest.mark.parametrize("state", ["completed", "error", "unknown", "queued"])
def test_source_compilation_receipt(monkeypatch, state):
    name = "vrcforge_write_udonsharp_source"
    args = {"operationId": "op", "scriptPath": "Assets/Lamp.cs"}
    error = {"file": args["scriptPath"], "line": 7, "message": "Undefined identifier", "severity": "Error"}
    calls = []
    def invoke(tool, params, payload):
        calls.append(tool)
        if len(calls) == 2:
            raise udon.UnityMcpError("Core reloading")
        if tool == name:
            return {"ok": True, "changed": True, "executed": True, "settling": True,
                    "status": "pending", "verified": False, "jobId": "op", "sourceWriteConfirmed": True,
                    "nextAction": {"tool": "vrcforge_get_udonsharp_diagnostics"}, "compilation": "pending"}
        return {"ok": True, "settlement": "done", "state": state,
                "lastSdkDiagnostics": [error] if state == "error" else []}
    monkeypatch.setattr(udon, "invoke", invoke)
    monkeypatch.setattr(udon.time, "sleep", lambda _: None)
    receipt = udon.execute(name, {"_udon": args})
    assert calls == [name, "vrcforge_get_udonsharp_diagnostics", "vrcforge_get_udonsharp_diagnostics"]
    assert receipt["writeOccurred"] and receipt["verified"] == (state in {"completed", "error"})
    outcome = normalize_agent_tool_result(receipt, tool_name=name, write=True)
    if state in {"completed", "error"}:
        assert "jobId" not in receipt and "nextAction" not in receipt and receipt.get("status") != "pending"
    if state == "error":
        assert receipt["ok"] and outcome["status"] == "done" and not outcome["error"]
        assert "Assets/Lamp.cs:7" in outcome["summary"] and "Undefined identifier" in outcome["summary"]
        assert outcome["diagnostics"]["lastSdkDiagnostics"] == [error]
    elif state == "completed":
        assert outcome["status"] == "done"
    else:
        assert outcome["status"] == "pending" and outcome["nextAction"]["arguments"] == args


@pytest.mark.parametrize("route", ["write", "compile", "pending"])
def test_compiler_error_then_corrected_source_can_finish_task(monkeypatch, route):
    write = "vrcforge_write_udonsharp_source"
    compile_tool = "vrcforge_compile_udonsharp"
    poll = "vrcforge_get_udonsharp_diagnostics"
    loop = AgentTaskLoop("Correct the script and compile it")
    script = {"scriptPath": "Assets/Lamp.cs", "scriptGuid": "lamp-guid"}
    error = {"file": script["scriptPath"], "line": 7, "message": "Unknown symbol 'wrong'", "severity": "Error"}
    errors = "lastSdkDiagnostics" if route == "compile" else "csharp"
    source = ""

    def invoke(tool, _, args):
        nonlocal source
        if tool == write:
            source = args["source"]
        op = args["operationId"]
        state = "error" if "wrong" in source else "completed"
        diagnostic = {**script, "ok": True, "operationId": op, "state": state, "settlement": "done",
                      "jobId": op, "status": "completed", "compilation": state,
                      errors: [error] if state == "error" else []}
        if tool == poll:
            return diagnostic
        if tool == compile_tool:
            return {**script, "ok": True, "executed": True, "changed": state == "completed",
                    "compilation": state, "diagnostics": diagnostic}
        return {**script, "ok": True, "executed": True, "changed": True, "sourceWriteConfirmed": True,
                "settling": True, "compilation": "pending"}

    monkeypatch.setattr(udon, "invoke", invoke)

    def record(tool, **args):
        writing = tool != poll
        result = udon.execute(tool, {"_udon": args}) if writing else udon.read(tool, args)
        outcome = normalize_agent_tool_result(result, tool_name=tool, write=writing)
        loop.record_action(kind="write" if writing else "skill", tool=tool, arguments=args,
                           raw_result=result, outcome=outcome)
        return result, outcome

    with monkeypatch.context() as dispatch:
        dispatch.setattr(udon, "runtime_core_stop_requested", lambda: route == "pending")
        result, outcome = record(write, **script, operationId="bad", source="public int lamp = wrong;")
    if route == "compile":
        result, outcome = record(compile_tool, **script, operationId="bad-compile")
    if route == "pending":
        assert outcome["status"] == "pending" and loop.gate_terminal({"nextStep": "done"})["nextStep"] == "paused"
        result, outcome = record(poll, **outcome["nextAction"]["arguments"])
        assert result["jobId"] == "bad" and result["status"] == "completed"
        assert loop.snapshot()["actions"][0]["status"] == "completed"
    assert result["compilation"] == "error" and result["ok"]
    assert outcome["status"] == ("ok" if route == "pending" else "done")
    assert outcome["summary"].startswith("没编译过") and "Assets/Lamp.cs:7" in outcome["summary"]
    assert outcome["diagnostics"][errors] == [error]
    assert outcome["diagnostics"]["scriptGuid"] == script["scriptGuid"]
    fixed, _ = record(write, **script, operationId="fixed", source="public int lamp = 1;")
    assert fixed["compilation"] == "completed"
    if route == "compile":
        assert record(compile_tool, **script, operationId="again")[0]["compilation"] == "completed"
    assert loop.gate_terminal({"nextStep": "done"})["nextStep"] == "done"


def test_rejected_prefab_binding_then_successful_binding_can_finish_task(tmp_path, monkeypatch):
    from approved_unity_execution import current_approved_unity_execution
    from test_runtime_checkpoint_policy import _project, _service

    tool = "vrcforge_bind_udonsharp"
    project = _project(tmp_path)
    service = _service(tmp_path)
    service._ports.state.write_handlers[tool] = composition.AGENT_GATEWAY._write_handlers[tool]
    monkeypatch.setattr(udon.asset_previews, "_invoke_authoritative_unity_preview",
                        lambda *_: {"ok": True, "scope": {"scenePath": "Assets/Room.unity"}})

    def invoke(name, params, payload):
        current_approved_unity_execution().claim(contract.CORE[name], payload, project).complete()
        if payload["objectId"] == "prefab":
            return {"ok": False, "executed": True, "changed": False, "sceneSaved": False,
                    "mutationStarted": False, "rolledBack": True,
                    "error": "Cannot setup behaviour on prefab instance, original prefab asset needs setup"}
        return {"ok": True, "executed": True, "changed": True, "sceneSaved": False,
                "mutationStarted": True, "binding": {"backingId": "lamp"}}

    monkeypatch.setattr(udon, "invoke", invoke)
    loop = AgentTaskLoop("Bind the lamp script to an available scene object")
    for target in ("prefab", "plain"):
        args = dict(projectPath=str(project), scriptPath="Assets/Lamp.cs", scriptGuid="s",
                    programGuid="p", operation="create", objectId=target)
        request = service.create_apply_request({"target_tool": tool, "arguments": args})
        approval_id = request["approval"]["id"]
        service.approve(approval_id)
        result = service.apply_approved({"approval_id": approval_id})
        assert result["status"] == ("not_executed" if target == "prefab" else "done")
        outcome = result.get("outcome") or normalize_agent_tool_result(result, tool_name=tool, write=True)
        loop.record_action(kind="write", tool=tool, arguments=args, raw_result=result, outcome=outcome)
    assert loop.gate_terminal({"nextStep": "done"})["nextStep"] == "done"


@pytest.mark.parametrize("name, arguments", [
    ("vrcforge_bind_udonsharp", dict(scriptPath="Assets/Lamp.cs", scriptGuid="s", programGuid="p",
                                     objectId="o", operation="create")),
    ("vrcforge_set_udonsharp_variable", dict(behaviourId="b", variable="power", declaredType="System.Int32", value=2)),
])
def test_scene_approval_uses_unity_undo(tmp_path, monkeypatch, name, arguments):
    from approved_unity_execution import current_approved_unity_execution
    from test_runtime_checkpoint_policy import _project, _service

    project = _project(tmp_path)
    service = _service(tmp_path)
    handler = composition.AGENT_GATEWAY._write_handlers[name]
    service._ports.state.write_handlers[name] = handler
    assert service._write_handler_rollback_policy(handler)["kind"] == "unity_undo"
    scope = {"scenePath": "Assets/Room.unity"}
    if name == "vrcforge_set_udonsharp_variable":
        scope["before"] = 1
    monkeypatch.setattr(udon.asset_previews, "_invoke_authoritative_unity_preview",
                        lambda *_: {"ok": True, "scope": {"scenePath": "Assets/Room.unity"}, "before": 1})
    calls = []

    def invoke(tool, params, payload):
        assert tool == name and payload["scope"] == scope and payload["preview"] is False
        current_approved_unity_execution().claim(contract.CORE[name], payload, project).complete()
        calls.append(tool)
        return {"ok": True, "executed": True, "changed": True, "sceneSaved": False,
                "binding": {"backingId": "b"}}

    monkeypatch.setattr(udon, "invoke", invoke)
    request = service.create_apply_request({"target_tool": name, "arguments": dict(arguments, projectPath=str(project))})
    approval_id = request["approval"]["id"]
    assert service.apply_approved({"approval_id": approval_id})["status"] == "awaiting_approval"
    service.approve(approval_id)
    result = service.apply_approved({"approval_id": approval_id})
    assert result["status"] == "done", result
    assert result["approval"]["checkpointSkipReason"] == "unity_undo"
    assert not result["approval"].get("checkpointId") and calls == [name]
