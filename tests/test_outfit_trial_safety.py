"""Direct visibility changes and experiments in a scoped avatar investigation."""
from __future__ import annotations

import pytest

from agent_approval_policy import mandatory_write_confirmation
from backend.agent.todo_gate_hooks import pre_write_pointer_decision
from backend.tasks.progress import ProgressEvidence, ProgressTurn
from tests.test_recovery_manual_approval_gate import _full_auto_gateway
from tests.test_todo_lean_and_readonly import SCOPE, _domain, _seed


CURVE = "vrcforge_write_animation_curve"
MATERIAL = "vrcforge_set_material_shader"
SHAPES = "vrcforge_apply_blendshapes"
HIDE = {"action": "set_curve", "animatorRootPath": "Avatar", "clipPath": "Assets/Look.anim",
        "bindingPath": "Look/Layer", "componentType": "GameObject", "propertyName": "m_IsActive",
        "constantFloat": 0}
QUEUE = {"materialAssetPath": "Assets/Layer.mat", "renderQueue": 2465,
         "propertyChanges": [{"propertyName": "_Threshold", "value": 0.5}]}


def test_direct_hide_needs_specific_confirmation_in_both_full_permission_paths(tmp_path):
    service = _full_auto_gateway(tmp_path).approval_transactions
    service.register_write_handler(CURVE, "Edit an existing clip.", "medium",
                                   lambda args: {"ok": True, "preview": True})
    request = service.create_apply_request({"target_tool": CURVE, "arguments": HIDE})
    assert request["status"] == "pending"
    approval = request["approval"]
    assert approval["requiresExplicitApproval"] and approval["autoApprovalBlocked"]
    assert "Look/Layer" in approval["explicitApprovalReason"]
    preview = service.prepare_external_mcp_write(CURVE, HIDE)
    assert preview["requiresUserConfirmation"] and "Look/Layer" in preview["confirmationReason"]


@pytest.mark.parametrize("tool,args", [
    (CURVE, {"projectPath": "D:/Project", "animatorRootPath": "Avatar", "curveSets": [[{
        "bindingPath": "Look/Layer", "componentType": "GameObject", "propertyName": "m_IsActive",
        "constantFloat": 0}]], "clips": [{"clipPath": "Assets/Look.anim", "curveSet": 0}]}),
    (CURVE, {"clips": [{"clipPath": HIDE["clipPath"], "curves": [
        {"componentType": "UnityEngine.SkinnedMeshRenderer", "bindingPath": "Look/Layer",
         "propertyName": "m_Enabled", "keys": [{"time": 0, "value": 1}, {"time": 1, "curveValue": 0}]}]}]}),
    ("vrcforge_set_property", {"componentType": "MeshRenderer", "serializedPropertyPath": "m_Enabled",
                              "gameObjectPath": "Look/Layer", "value": False}),
    ("vrcforge_toggle_scene_object", {"objectPath": "Look/Layer", "active": False}),
    ("vrcforge_set_gameobject_active", {"gameObjectPath": "Look/Layer", "isActive": False}),
])
def test_object_renderer_and_batch_disable_share_the_same_boundary(tool, args):
    for full in (False, True):
        reason, auto = mandatory_write_confirmation(tool, full, "", arguments=args)
        assert "Look/Layer" in reason and not auto


def test_enable_delete_or_shape_adjustment_does_not_hide_a_layer():
    for args in [{**HIDE, "constantFloat": 1}, {**HIDE, "action": "delete_curve"},
                 {**HIDE, "propertyName": "blendShape.Adjust", "componentType": "SkinnedMeshRenderer"}]:
        assert mandatory_write_confirmation(CURVE, True, "", arguments=args) == ("", False)
    assert mandatory_write_confirmation("vrcforge_set_property", True, "", arguments={
        "componentType": "Animator", "propertyPath": "enabled", "value": False}) == ("", False)


def _experiment(tmp_path, disposition="ineffective", tool=MATERIAL):
    domain = _domain(tmp_path)
    _seed(domain, [{"id": "fit", "title": "Inspect fit", "status": "in_progress"}])
    probe = {"tool": tool, "kind": "write", "actionId": "trial", "status": "done",
             "outcome": {"committed": True, "status": "done", "checkpointId": "cp1"},
             "result": {"ok": True, "verified": True, "committed": True, "materialAssetPath": QUEUE["materialAssetPath"],
                        "propertyChanges": QUEUE["propertyChanges"],
                        "before": {"sharedImpact": {"loadedRendererSlots": [{"rendererPath": LAYER}]},
                                   "state": {"rawRenderQueue": 2465,
                                             "properties": [{"name": "_Threshold", "value": 0.5}]}},
                        "after": {"rawRenderQueue": 1999}}}
    capture = _photo("photo")
    token = domain.turn.set(ProgressTurn(SCOPE["sessionId"], SCOPE["projectRoot"], "", None, (probe, capture)))
    try:
        domain.update("fit", {**SCOPE, "investigation": {"lastAttempt": {
            "change": "Check the current look", "actionRef": "photo", "effect": "Follow-up",
            "disposition": disposition}}}, ProgressEvidence())
    finally:
        domain.turn.reset(token)
    return domain


def _blocked(domain, tool=SHAPES, arguments=None, **scope):
    decision, _ = pre_write_pointer_decision(
        domain, None, scope.get("sessionId", SCOPE["sessionId"]), SCOPE["projectRoot"], "write", None,
        tool=tool, arguments=arguments or {}, full_permission=True)
    return decision


@pytest.mark.parametrize("tool", [MATERIAL, CURVE, SHAPES])
def test_failed_probe_is_bound_to_the_observed_write_even_after_notes_or_resume(tmp_path, tool):
    domain = _experiment(tmp_path, tool=tool)
    domain.update("fit", {**SCOPE, "summary": "Next possibility", "investigation": None}, ProgressEvidence())
    decision = _blocked(_domain(tmp_path))
    assert decision["result"]["code"] == "trial_rollback_required"
    assert decision["result"]["checkpointId"] == "cp1"
    assert not decision["outcome"]["mutationStarted"]
    assert not _blocked(domain, "vrcforge_restore_checkpoint", {"checkpointId": "cp1"})
    assert not _blocked(domain, "vrcforge_capture_screenshot")
    assert not _blocked(domain, sessionId="other")
    for checkpoint, ok in (("cp2", True), ("cp1", False), ("cp1", True)):
        domain.settle_trial(SCOPE["sessionId"], SCOPE["projectRoot"], {
            "tool": "vrcforge_restore_checkpoint", "kind": "write", "outcome": {"status": "done"},
            "result": {"ok": ok, "checkpointId": checkpoint, "restored": True}})
        assert bool(_blocked(domain)) == (not ok or checkpoint != "cp1")


def test_only_explicit_original_value_and_its_verified_readback_settle_queue(tmp_path):
    domain = _experiment(tmp_path, "review another hypothesis")
    assert _blocked(domain, MATERIAL, {**QUEUE, "renderQueue": 2000})
    assert _blocked(domain, MATERIAL, {**QUEUE, "materialAssetPath": "Assets/Other.mat"})
    assert _blocked(domain, MATERIAL, {**QUEUE, "projectPath": "another-project"})
    assert _blocked(domain, MATERIAL, {**QUEUE, "properties": [{"name": "_Color", "value": 0}]})
    assert _blocked(domain, MATERIAL, {**QUEUE, "propertyChanges": [{"propertyName": "_Threshold", "value": 0.2}]})
    assert not _blocked(domain, MATERIAL, QUEUE)
    for observed, scalar in ((1999, 0.5), (2465, 0.2), (2465, 0.5)):
        domain.settle_trial(SCOPE["sessionId"], SCOPE["projectRoot"], {
            "tool": MATERIAL, "kind": "write", "arguments": QUEUE,
            "outcome": {"status": "done", "committed": True}, "result": {
                "ok": True, "materialAssetPath": QUEUE["materialAssetPath"],
                "verified": True, "after": {"rawRenderQueue": observed,
                                             "properties": [{"name": "_Threshold", "value": scalar}]}}})
        assert bool(_blocked(domain)) == (observed != 2465 or scalar != 0.5)


def test_effective_observation_does_not_require_rollback(tmp_path):
    assert not _blocked(_experiment(tmp_path, "effective"))


def test_a_failed_trial_cannot_be_dropped_or_settled_by_a_note(tmp_path):
    from backend.tools.contracts import AgentGatewayError

    domain = _experiment(tmp_path)
    with pytest.raises(AgentGatewayError, match="system-owned"):
        domain.update("fit", {**SCOPE, "pendingTrial": None}, ProgressEvidence())
    with pytest.raises(AgentGatewayError, match="cp1"):
        domain.replace({**SCOPE, "items": []}, ProgressEvidence())
    with pytest.raises(AgentGatewayError, match="cp1"):
        domain.update("fit", {**SCOPE, "status": "completed"}, ProgressEvidence())
    domain.update("fit", {**SCOPE, "investigation": {"lastAttempt": {
        "actionRef": "invented", "disposition": "effective"}}}, ProgressEvidence())
    assert _blocked(domain)


LAYER = "Avatar/Outfit/Layer"


def _write(action, tool=MATERIAL, *, checkpoint="cp1", scalar_only=False):
    if tool == MATERIAL:
        before = {"rawRenderQueue": 2465, "properties": [{"name": "_Threshold", "value": 0.5}]}
        data = {"materialAssetPath": QUEUE["materialAssetPath"],
                "propertyChanges": [{"propertyName": "_Threshold", "value": 0.3}],
                "before": {"state": before, "sharedImpact": {"loadedRendererSlots": [{"rendererPath": LAYER}]}},
                "after": {"rawRenderQueue": 2465 if scalar_only else 1999,
                          "properties": [{"name": "_Threshold", "value": 0.3}]}}
    elif tool == SHAPES:
        key = {"rendererPath": LAYER, "blendshapeName": "Heel", "targetWeight": 100}
        data = {"avatarPath": "Avatar", "appliedAdjustments": [key], "readbackVerified": True,
                "editReceipt": {"applied": [{**key, "previousWeight": 12}]}}
    else:
        data = {"clipPath": "Assets/Look.anim", "bindingPath": "Outfit/Layer", "animatorRootPath": "Avatar"}
    return {"tool": tool, "actionId": action, "kind": "write", "status": "done",
            "harnessObservedAt": "2026-01-01T10:00:00+00:00",
            "outcome": {"committed": True, "status": "done", "checkpointId": checkpoint},
            "result": {"ok": True, "committed": True, "verified": True, **data}}


def _photo(ref, path=LAYER, second=2, region="foot"):
    return {"tool": "vrcforge_capture_screenshot", "actionId": ref, "kind": "read", "status": "done",
            "receiptId": f"turn:frame-{second}", "harnessObservedAt": f"2026-01-01T10:00:0{second}+00:00",
            "result": {"ok": True, "readbackVerified": True, "captureId": f"frame-{second}",
                       "cameraEvidence": {"targetPath": path}, "focusRegion": region},
            "outcome": {"status": "done"}}


def _record(domain, *steps, verdict="ineffective", question="Check the heel fit"):
    token = domain.turn.set(ProgressTurn(SCOPE["sessionId"], SCOPE["projectRoot"], "", None, steps))
    try:
        return domain.update("fit", {**SCOPE, "investigation": {"currentQuestion": question,
            "lastAttempt": {"actionRef": steps[-1]["actionId"], "disposition": verdict}}}, ProgressEvidence())["progress"]
    finally:
        domain.turn.reset(token)


def _fit(domain):
    _seed(domain, [{"id": "fit", "title": "Inspect fit", "status": "in_progress"}])
    return domain


@pytest.mark.parametrize("verdict", ["failed", "ineffective", "rejected"])
def test_new_observation_must_recheck_the_failed_trial_target(tmp_path, verdict):
    domain = _fit(_domain(tmp_path))
    _record(domain, _write("material"), _photo("before", "Avatar"), verdict=verdict)
    domain = _domain(tmp_path)
    for unrelated in (_photo("old", second=1), _photo("other", "Avatar/Outfit/Hat", 3),
                      _photo("elsewhere", "AnotherAvatar", 4), _photo("wrong-region", "Avatar", 5, "chest")):
        _record(domain, unrelated, verdict="effective")
        assert _blocked(domain)
    # Identical camera arguments may reuse an action ID. The receipt identifies this occurrence.
    _record(domain, _photo("before", "Avatar", 6), verdict="effective")
    assert not _blocked(_domain(tmp_path))


def test_unverified_or_unrelated_first_photo_cannot_adopt_or_reopen_a_failed_group(tmp_path):
    domain = _fit(_domain(tmp_path))
    material = _write("material")
    photo = _photo("wrong", "Avatar/Other")
    _record(domain, material, photo, verdict="effective")
    assert _blocked(domain)
    _record(domain, _photo("recheck", second=3), verdict="failed")
    _record(domain, material, verdict="combining")
    assert _blocked(domain, MATERIAL, QUEUE | {"renderQueue": 2200})
    forged = _photo("not-verified", second=4)
    forged["result"]["readbackVerified"] = False
    _record(domain, forged, verdict="effective")
    assert _blocked(domain)
    read = {"tool": "vrcforge_inspect_material_properties", "actionId": "read", "outcome": {"status": "done"},
            "harnessObservedAt": "2026-01-01T10:00:05Z", "result": {"ok": True, "materialAssetPath": "Assets/Other.mat"}}
    _record(domain, read, verdict="effective")
    assert _blocked(domain)
    read["result"]["materialAssetPath"] = QUEUE["materialAssetPath"]
    _record(domain, read, verdict="effective")
    assert not _blocked(domain)


def test_only_an_authenticated_approval_of_the_actual_trial_adopts_it(tmp_path):
    gateway = _full_auto_gateway(tmp_path)
    domain = _fit(gateway.progress)
    write = _write("material")
    _record(domain, write, _photo("before"))
    gateway.progress_writes.update("fit", {**SCOPE, "summary": "The user said to keep this.",
        "investigation": {"feedbackRefs": ["invented"], "lastAttempt": {
            "actionRef": "material", "disposition": "user_confirmed"}}})
    assert _blocked(domain)
    for step in (_write("unrelated"), write):
        args = {"kind": "visual_checkpoint", "question": f"Keep the change from {step['actionId']}?",
                "reviewedTodoIds": ["fit"], "reviewedActionIds": [step["actionId"]]}
        gateway.turns._prepare_runtime_visual_checkpoint(args, SCOPE["sessionId"], SCOPE["projectRoot"],
                                                         [step], [], client_turn_id="client")
        q = gateway.questions.create({**SCOPE, **args, "_runtimeTaskSeed": {
            "requestedTool": "vrcforge_ask_user", "requestedArguments": args}})["question"]
        assert _blocked(domain)
        gateway.questions.answer(q["questionId"], {**SCOPE, "answer": "Keep", "resolution": "pass", "settleOnly": True})
        assert bool(_blocked(domain)) == (step is not write)


def test_scalar_only_and_no_checkpoint_allow_only_verified_original_values(tmp_path):
    domain = _fit(_domain(tmp_path))
    _record(domain, _write("scalar", checkpoint="", scalar_only=True), _photo("check"))
    restore = {"materialAssetPath": QUEUE["materialAssetPath"], "propertyChanges": QUEUE["propertyChanges"]}
    assert _blocked(domain)
    assert not _blocked(domain, MATERIAL, restore)
    assert _blocked(domain, MATERIAL, {**restore, "renderQueue": 2300})
    domain.settle_trial(SCOPE["sessionId"], SCOPE["projectRoot"], {
        "tool": MATERIAL, "kind": "write", "outcome": {"status": "done", "committed": True},
        "result": {"ok": True, **restore, "verified": True, "after": {"rawRenderQueue": 2465,
            "properties": [{"name": "_Threshold", "value": 0.5}]}}})
    assert not _blocked(domain)


def _restore(domain, cp):
    domain.settle_trial(SCOPE["sessionId"], SCOPE["projectRoot"], {
        "tool": "vrcforge_restore_checkpoint", "kind": "write", "outcome": {"status": "done"},
        "result": {"ok": True, "checkpointId": cp, "restored": True}})


@pytest.mark.parametrize("adopt", [True, False])
def test_composite_trial_is_bound_to_one_hypothesis_and_settles_as_a_group(tmp_path, adopt):
    domain = _fit(_domain(tmp_path))
    first = _write("material")
    _record(domain, first, verdict="combining")
    args = {"avatarPath": "Avatar", "adjustments": [
        {"renderer_path": LAYER, "blendshape_name": "Heel", "target_weight": 100}]}
    assert _blocked(domain, SHAPES, {**args, "adjustments": [
        {**args["adjustments"][0], "renderer_path": "Avatar/Other"}]})
    assert not _blocked(domain, SHAPES, args)
    second = _write("shape", SHAPES, checkpoint="cp2")
    domain.settle_trial(SCOPE["sessionId"], SCOPE["projectRoot"], {**second, "arguments": args})
    domain = _domain(tmp_path)
    assert _blocked(domain)["result"]["checkpointId"] == "cp2"
    _record(domain, _photo("verify"), verdict="effective" if adopt else "failed")
    if not adopt:
        _restore(domain, "cp2")
        assert _blocked(domain)["result"]["checkpointId"] == "cp1"
        _restore(domain, "cp1")
    assert not _blocked(_domain(tmp_path))


def test_two_writes_before_one_observation_preserve_each_rollback_and_original_weight(tmp_path):
    domain = _fit(_domain(tmp_path))
    _record(domain, _write("material"), _write("shape", SHAPES, checkpoint=""), _photo("verify"))
    blocked = _blocked(domain)["result"]
    original = blocked["originalValues"]
    assert original["adjustments"] == [{"renderer_path": LAYER, "blendshape_name": "Heel", "target_weight": 12}]
    assert not _blocked(domain, SHAPES, original)
    assert _blocked(domain, SHAPES, {**original, "adjustments": [{**original["adjustments"][0], "target_weight": 10}]})
    for weight in (10, 12):
        reverted = _write("revert", SHAPES)
        reverted["result"]["appliedAdjustments"][0]["targetWeight"] = weight
        reverted["result"]["editReceipt"]["after"] = [{"rendererPath": LAYER, "blendshapeName": "Heel", "weight": weight}]
        domain.settle_trial(SCOPE["sessionId"], SCOPE["projectRoot"], reverted)
        assert _blocked(domain)["result"]["trialActionId"] == ("shape" if weight == 10 else "material")
    _restore(domain, "cp1")
    assert not _blocked(domain)


def test_missing_curve_checkpoint_exposes_a_real_exit_without_fabricating_a_restore(tmp_path):
    domain = _fit(_domain(tmp_path))
    _record(domain, _write("curve", CURVE, checkpoint=""), _photo("verify"))
    blocked = _blocked(domain)["result"]
    assert "originalValues" not in blocked and "checkpoint " not in blocked["summary"].lower()
    assert "effective" in blocked["summary"] and "reviewedActionIds" in blocked["summary"]
    _record(domain, _photo("confirm", second=3), verdict="effective")
    assert not _blocked(domain)


def _wrapped_shapes(action, checkpoint, changes):
    applied = [{"rendererPath": LAYER, "blendshapeName": name, "previousWeight": old,
                "currentWeight": new, "targetWeight": new} for name, old, new in changes]
    core = {"avatarPath": "Avatar", "readbackVerified": True, "pending": False,
            "appliedCount": len(applied), "applied": applied, "sceneSaved": False,
            "before": [{"rendererPath": LAYER, "blendshapeName": name, "weight": old} for name, old, _ in changes],
            "after": [{"rendererPath": LAYER, "blendshapeName": name, "weight": new} for name, _, new in changes]}
    bridge = {"exitCode": 0, "payload": {"isError": False, "resultType": "complete",
                                         "structuredContent": {"success": True, "data": core}}}
    return {**_write(action, SHAPES, checkpoint=checkpoint),
            "result": {"ok": True, "executionMode": "live-unity", "result": bridge, "skippedAdjustments": [],
                       "appliedAdjustments": [{"rendererPath": LAYER, "blendshapeName": name, "targetWeight": new}
                                              for name, _, new in changes],
                       "verifiedChanges": [{"rendererPath": LAYER, "blendshapeName": name, "verified": True,
                                            "actualWeight": new, "targetWeight": new, "previousWeight": old}
                                           for name, old, new in changes]}}


@pytest.mark.parametrize("change", [
    "error", "failed", "partial", "partial_payload", "skipped", "preview", "unverified", "no_effect",
])
def test_unconfirmed_wrapped_shape_write_does_not_create_a_trial(change):
    from backend.tasks.asset_trials import _probe

    write = _wrapped_shapes("adjust", "cp", [("Shape", 12, 12 if change == "no_effect" else 42)])
    payload = write["result"]["result"]["payload"]
    core = payload["structuredContent"]["data"]
    if change == "error":
        payload["isError"] = True
    elif change == "failed":
        payload["structuredContent"]["success"] = False
    elif change == "partial":
        core["status"] = "partial"
    elif change == "partial_payload":
        payload["resultType"] = "partial"
    elif change == "skipped":
        write["result"]["skippedAdjustments"] = [{"rendererPath": LAYER, "blendshapeName": "Other"}]
    elif change == "preview":
        core["preview"] = True
    elif change == "unverified":
        core["readbackVerified"] = False
    assert _probe(write) is None


def test_missing_original_shape_weight_preserves_committed_write_and_checkpoint():
    from backend.tasks.asset_trials import _probe

    write = _wrapped_shapes("adjust", "cp", [("Shape", 12, 42)])
    core = write["result"]["result"]["payload"]["structuredContent"]["data"]
    del core["applied"][0]["previousWeight"]
    core["before"][0]["rendererPath"] = "Avatar/AnotherRenderer"
    trial = _probe(write)
    assert (trial["actionId"], trial["checkpointId"], trial["avatarPath"], trial["targets"]) == (
        "adjust", "cp", "Avatar", [LAYER])
    assert "originalAdjustments" not in trial
