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
                        "before": {"state": {"rawRenderQueue": 2465,
                                             "properties": [{"name": "_Threshold", "value": 0.5}]}},
                        "after": {"rawRenderQueue": 1999}}}
    capture = {"actionId": "photo", "tool": "vrcforge_capture_screenshot", "kind": "read",
               "result": {"ok": True}, "outcome": {"status": "done"}}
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
