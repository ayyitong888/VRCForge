"""Replay an invoked plugin menu through the real approval/recovery boundaries."""
from copy import copy, deepcopy

import pytest

from backend.host import composition
from backend.host.gateway import AgentGateway
from agent_task_loop import AgentTaskLoop


MENU = "vrcforge_execute_unity_editor_menu"


def _invoked_menu():
    # Portable shape of the real menu receipt that previously created a
    # success-without-verified failure and blocked the next unrelated write.
    return {
        "menuItemPath": "GameObject/Plugin/Setup",
        "selectionGlobalObjectIds": ["GlobalObjectId_V1-2-avatar-1-0"],
        "triggered": True,
        "state": "invoked",
        "resultVerification": "pending",
        "mutationMayHaveStarted": True,
        "checkpointRecoveryRequired": False,
        "selectionRestored": False,
    }


@pytest.fixture
def dispatch_case(tmp_path, monkeypatch):
    project = tmp_path / "Project"
    for folder in ("Assets", "Packages", "ProjectSettings"):
        (project / folder).mkdir(parents=True)
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "auto"
    gateway.external_config.save_config(config)
    gateway._write_handlers[MENU] = copy(composition.AGENT_GATEWAY._write_handlers[MENU])
    service = gateway.approval_transactions
    receipts = {MENU: _invoked_menu()}
    calls = []
    checkpoints = []

    def checkpoint(_service, approval, _arguments):
        value = {"ok": True, "status": "ready", "id": "ckpt_" + approval["id"],
                 "projectRoot": str(project)}
        checkpoints.append(value)
        return value

    def invoke(_service, handler, *_args, **_kwargs):
        calls.append(handler.name)
        return deepcopy(receipts[handler.name])

    monkeypatch.setattr(type(service), "_create_pre_write_checkpoint", checkpoint)
    monkeypatch.setattr(type(service), "_call_external_mcp_write_handler", invoke)
    monkeypatch.setattr(type(service), "_call_write_handler", invoke)
    arguments = {"projectPath": str(project), "menuItemPath": "GameObject/Plugin/Setup",
                 "selectionGlobalObjectIds": ["GlobalObjectId_V1-2-avatar-1-0"]}
    return gateway, service, arguments, receipts, calls, checkpoints


def _execute(case, lane, name=MENU, arguments=None):
    gateway, service, menu_arguments, *_ = case
    args = menu_arguments if arguments is None else arguments
    if lane == "external":
        prepared = service.prepare_external_mcp_write(name, args)
        return service.execute_prepared_external_mcp_write(prepared)
    config = gateway.external_config.ensure_config()
    config.execution_mode = "approval"
    gateway.external_config.save_config(config)
    loop = AgentTaskLoop("Invoke setup then inspect the generated objects.", session_id="menu-replay")
    requested = service.create_apply_request(
        {"target_tool": name, "arguments": args},
        task_context=loop.approval_seed(requested_kind="write", requested_tool=name, requested_arguments=args),
    )
    approval_id = requested["approval"]["id"]
    service.approve(approval_id)
    return service.apply_approved({"approval_id": approval_id})


@pytest.mark.parametrize("lane", ["external", "internal"])
def test_invoked_menu_is_pending_business_readback_and_does_not_block_next_write(dispatch_case, lane):
    gateway, service, args, receipts, calls, checkpoints = dispatch_case
    result = _execute(dispatch_case, lane)
    assert result["status"] == "pending", result
    assert result["result"]["state"] == "invoked"
    assert result["result"] == _invoked_menu()
    assert result["outcome"]["status"] == "pending"
    assert result["outcome"]["mutationMayHaveStarted"] is True
    assert not result["outcome"].get("readbackEvidence")
    assert result["outcome"]["persistenceState"] == "pending"
    assert result["outcome"].get("verified") is not True
    assert result["checkpoint"]["id"] == checkpoints[0]["id"]
    assert service._ports.checkpoint.active_apply_recoveries() == []
    assert calls == [MENU]
    if lane == "external":
        public = gateway._external_mcp_write_result(MENU, result)
        assert public["operationId"] == result["operationId"]
        assert public["status"] == "pending"
        assert public["outcome"]["status"] == "pending"
        assert public["outcome"]["mutationMayHaveStarted"] is True
        assert not public["outcome"].get("readbackEvidence")
        assert public["persistenceState"] == "pending"
    else:
        assert result["taskCompletion"]["status"] == "running"
        assert result["taskCompletion"]["outcome"]["status"] == "pending"
        resumed = AgentTaskLoop.from_approval_context(result["approval"]["taskContext"], result["taskCompletion"])
        inspected = resumed.record_action(
            kind="read", tool="vrcforge_get_gameobject", arguments={"gameObjectPath": "Avatar/Setup"},
            raw_result={"ok": True, "componentTypes": ["Plugin.Setup"]},
            outcome={"status": "ok", "summary": "The generated setup component exists.",
                     "verification": {"state": "not_required", "checks": []}},
        )
        assert inspected["status"] == "completed"
        assert resumed.planner_projection()["actions"][0]["status"] != "needs_user_action"

    # A real subsequent transaction must run, not merely acquire a stub lock.
    following = "vrcforge_fixture_following_save"
    receipts[following] = {"ok": True, "verified": True, "commitState": "committed",
                           "mutationStarted": True, "mutationApplied": True, "readback": {"saved": True}}
    service.register_write_handler(
        following, "Save the exact fixture asset.", "low", lambda _: receipts[following],
        requires_approved_execution_context=True,
        approved_execution_plan_builder=lambda _: [("vrc_save_asset", {"assetPath": "Assets/Fixture.asset"})],
    )
    next_result = _execute(dispatch_case, lane, following, {"projectPath": args["projectPath"]})
    assert next_result["status"] == "done", next_result
    assert calls == [MENU, following]
    assert len(checkpoints) == 2


@pytest.mark.parametrize("lane", ["external", "internal"])
@pytest.mark.parametrize("exception", [False, True])
def test_real_menu_failure_is_not_reclassified_as_invoked(dispatch_case, lane, exception):
    _, service, _, receipts, _, _ = dispatch_case
    receipt = _invoked_menu()
    receipt.update(ok=False, error="Plugin invocation failed.",
                   triggered=None if exception else False,
                   state="invocation_exception" if exception else "not_invoked",
                   mutationMayHaveStarted=exception,
                   checkpointRecoveryRequired=exception)
    receipts[MENU] = receipt
    result = _execute(dispatch_case, lane)
    assert result["status"] == ("unknown" if exception else "not_executed"), result
    assert result["outcome"]["status"] == result["status"]
    assert result["result"]["triggered"] is receipt["triggered"]
    assert "Plugin invocation failed." in str(result)
    if exception:
        assert service._ports.checkpoint.active_apply_recoveries()


def test_dispatch_shape_cannot_bypass_an_asset_tools_required_fresh_readback(dispatch_case):
    _, service, args, receipts, _, _ = dispatch_case
    name = "vrcforge_fixture_readback_required_save"
    receipts[name] = _invoked_menu()
    service.register_write_handler(
        name, "Save and read back the exact fixture asset.", "low", lambda _: receipts[name],
        fresh_readback_required=True, requires_approved_execution_context=True,
        approved_execution_plan_builder=lambda _: [("vrc_save_asset", {"assetPath": "Assets/Fixture.asset"})],
    )
    result = _execute(dispatch_case, "external", name, {"projectPath": args["projectPath"]})
    assert result["status"] == "partial", result
    assert result["writeFailure"]["failureLayer"] == "fresh_readback", result
    assert "readback" in result["error"].lower()
    assert service._ports.checkpoint.active_apply_recoveries()


def test_captured_dispatch_closes_only_the_window_action(dispatch_case):
    _, _, args, receipts, *_ = dispatch_case
    receipts[MENU].update(newUnityWindows={"processId": 42, "windows": [
        {"windowHandle": 17, "captureStatus": "captured"}]},
        content=[{"type": "image", "data": "YWJj", "windowCapture": {"windowHandle": 17}}])
    result = _execute(dispatch_case, "internal")
    assert result["status"] == result["outcome"]["status"] == "pending"
    resumed = AgentTaskLoop.from_approval_context(result["approval"]["taskContext"], result["taskCompletion"])
    assert not resumed.pending_receipts()
    assert not resumed.completed_action_ids()  # no plugin business postcondition
    resumed.require_action(kind="write", tool=MENU, arguments=args)
    assert resumed.has_unmet_requirements()
    for handle, process in ((17, 42), (18, 42), (17, 43)):
        raw = deepcopy(receipts[MENU])
        raw["content"][0]["windowCapture"].update(windowHandle=handle, processId=process)
        loop = AgentTaskLoop("Inspect plugin")
        row = loop.record_action(kind="write", tool=MENU, arguments=args, raw_result=raw,
                                 outcome=result["outcome"])
        assert loop.action_blocks_completion(row["actionId"]) == (handle != 17 or process != 42)
        assert row["outcome"]["resultVerification"] == "pending"


def test_windowless_menu_reports_invocation_without_verifying_its_effect(dispatch_case):
    _, _, args, *_ = dispatch_case
    result = _execute(dispatch_case, "internal")
    assert result["status"] == result["outcome"]["status"] == "pending"

    resumed = AgentTaskLoop("Invoke silent menu then inspect.", session_id="menu-readback")
    resumed.record_action(kind="write", tool=MENU, arguments=args, raw_result=_invoked_menu(), outcome=result["outcome"])
    assert not resumed.pending_receipts()
    assert not resumed.completed_action_ids()
    assert resumed.gate_terminal({"nextStep": "done"})["nextStep"] == "done"

    project_alt = args["projectPath"].replace("\\", "/").upper()
    inspected = resumed.record_action(
        kind="read", tool="vrcforge_get_gameobject",
        arguments={"projectPath": project_alt, "gameObjectPath": "Avatar/Setup"},
        raw_result={"ok": True, "componentTypes": ["Plugin.Setup"]},
        outcome={"status": "ok", "summary": "Setup inspected."},
    )
    assert inspected["status"] == "completed"
    assert not resumed.pending_receipts()
    menu_action = next(a for a in resumed.snapshot()["actions"] if a["tool"] == MENU)
    assert menu_action["status"] == "completed"
    assert "completionReadActionId" not in menu_action
    assert menu_action["outcome"]["resultVerification"] == "pending"
    assert menu_action["actionId"] not in resumed.completed_action_ids()
    assert not resumed.action_blocks_completion(menu_action["actionId"])
    assert not resumed._action_completion_confirmed({
        **menu_action, "outcome": {**menu_action["outcome"], "status": "ok"},
    })
    from backend.agent.settlement import settle_public_reply
    from types import SimpleNamespace
    messages = {"reply": {"id": "reply", "phase": "final_answer", "text": "Inspected."}}
    notices = []
    delivered, _, _ = settle_public_reply(
        {"nextStep": "done"}, handoff_terminal=None, task_loop=resumed, assess_task_terminal=lambda plan: plan,
        native_binding=False, last_plan={}, params={}, native_turn=SimpleNamespace(settle=lambda plan: None),
        turn_id="turn", model_messages=messages, iterations=1, budget_pause=None, vision_payload=None,
        publish_model_messages=lambda *args, **kwargs: None,
        append_timeline_event=lambda kind, **payload: notices.append((kind, payload)),
    )
    assert delivered["reply"] == "Inspected."
    assert delivered["publicMessages"] == [messages["reply"]]
    (kind, notice), = notices
    assert kind == "assistant" and notice["author_role"] == "runtime" and notice["status"] == "notice"
    assert "结果未验证" in notice["summary"] and args["menuItemPath"] in notice["summary"]
    assert resumed.gate_terminal({"nextStep": "done", "completionClaim": {"satisfied": True}})["nextStep"] == "done"
    resumed.require_action(kind="write", tool=MENU, arguments=args)
    assert resumed.has_unmet_requirements()

    # Resuming an approval must preserve the same invocation and verification boundary.
    approval_resumed = AgentTaskLoop.from_approval_context(result["approval"]["taskContext"], result["taskCompletion"])
    assert not approval_resumed.pending_receipts()
    assert not approval_resumed.completed_action_ids()
    approval_resumed.record_action(
        kind="read", tool="vrcforge_get_gameobject",
        arguments={"projectPath": project_alt, "gameObjectPath": "Avatar/Setup"},
        raw_result={"ok": True, "componentTypes": ["Plugin.Setup"]},
        outcome={"status": "ok", "summary": "Setup inspected."},
    )
    assert not approval_resumed.pending_receipts()
    assert approval_resumed.gate_terminal({"nextStep": "done", "completionClaim": {"satisfied": True}})["nextStep"] == "done"

    # A scene save confirms only the save, even in the same project.
    save_loop = AgentTaskLoop("Invoke silent menu then save scene.", session_id="menu-save")
    save_loop.record_action(kind="write", tool=MENU, arguments=args, raw_result=_invoked_menu(), outcome=result["outcome"])
    save_args = {"projectPath": args["projectPath"], "scenePath": "Assets/Main.unity"}
    save_raw = {
        "operation": "scene_save_save", "schema": "vrcforge.scene_save.v1",
        "projectPath": args["projectPath"], "scenePath": "Assets/Main.unity",
        "sceneGuid": "a" * 32, "sceneSaved": True, "sceneVerified": True, "readbackVerified": True,
        "assetSaveErrors": [], "unattemptedAssets": [], "savedAssets": [], "remainingDirtyAssets": [],
    }
    save_loop.record_action(
        kind="write", tool="vrcforge_scene_save", arguments=save_args, raw_result=save_raw,
        outcome={"status": "done", "persistenceState": "persisted", "committed": True},
    )
    assert not save_loop.pending_receipts()
    assert all(row["tool"] != MENU or "completionReadActionId" not in row for row in save_loop.snapshot()["actions"])
    assert save_loop.gate_terminal({"nextStep": "done", "completionClaim": {"satisfied": True}})["nextStep"] == "done"


def test_unmatched_menu_receipt_cannot_be_resolved_by_an_unrelated_read_or_save(dispatch_case):
    _, _, args, *_ = dispatch_case
    result = _execute(dispatch_case, "internal")
    cases = [
        ("skill", "vrcforge_list_avatars", {"projectPath": args["projectPath"]},
         {"ok": True}, {"status": "ok"}),
        ("skill", "vrcforge_capture_screenshot", {"projectPath": args["projectPath"]},
         {"ok": True, "readbackVerified": True}, {"status": "ok"}),
        ("read", "vrcforge_get_gameobject", {"projectPath": args["projectPath"] + "_other", "gameObjectPath": "Avatar"},
         {"ok": True}, {"status": "ok"}),
        ("read", "vrcforge_get_gameobject", {"projectPath": args["projectPath"], "gameObjectPath": "Avatar"},
         {"ok": False}, {"status": "failed"}),
        ("skill", "vrcforge_delegate_subagent", {"projectPath": args["projectPath"], "task": "check"},
         {"ok": True}, {"status": "ok"}),
        ("write", "vrcforge_scene_save", {"projectPath": args["projectPath"], "scenePath": "Assets/Main.unity"},
         {"operation": "scene_save_save", "schema": "vrcforge.scene_save.v1",
          "projectPath": args["projectPath"], "scenePath": "Assets/Main.unity",
          "sceneGuid": "a" * 32, "sceneSaved": True, "sceneVerified": True, "readbackVerified": False,
          "assetSaveErrors": [{"guid": "b" * 32}], "unattemptedAssets": [], "savedAssets": [], "remainingDirtyAssets": []},
         {"status": "partial", "errorCode": "asset_save_unverified"}),
    ]
    for kind, tool, call_args, raw, outcome in cases:
        loop = AgentTaskLoop("Check negative boundaries.", session_id="neg")
        receipt = {**_invoked_menu(), "menuItemPath": "GameObject/Plugin/Other"}
        loop.record_action(kind="write", tool=MENU, arguments=args, raw_result=receipt, outcome=result["outcome"])
        loop.record_action(kind=kind, tool=tool, arguments=call_args, raw_result=raw, outcome=outcome)
        assert loop.gate_terminal({"nextStep": "done", "completionClaim": {"satisfied": True}})["completionGate"]["reason"] == "write_readback_pending"

    recovery_loop = AgentTaskLoop("Recovery required stays pending.", session_id="rec")
    recovery_loop.record_action(
        kind="write", tool=MENU, arguments=args, raw_result=_invoked_menu(),
        outcome={**result["outcome"], "checkpointRecoveryRequired": True},
    )
    recovery_loop.record_action(
        kind="read", tool="vrcforge_get_gameobject",
        arguments={"projectPath": args["projectPath"], "gameObjectPath": "Avatar"},
        raw_result={"ok": True}, outcome={"status": "ok"},
    )
    assert recovery_loop.pending_receipts()
