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


@pytest.mark.parametrize("mode", ["approval", "roslyn_full_auto"])
@pytest.mark.parametrize("tool,args", [
    (CURVE, HIDE),
    ("vrcforge_set_property", {"gameObjectPath": "Look/Layer", "componentType": "MeshRenderer",
                              "serializedPropertyPath": "m_Enabled", "value": False}),
    ("vrcforge_toggle_scene_object", {"objectPath": "Look/Layer", "active": False}),
    ("vrcforge_set_gameobject_active", {"gameObjectPath": "Look/Layer", "active": False}),
])
def test_visibility_write_follows_normal_internal_and_external_approval(tmp_path, mode, tool, args):
    from tests.test_native_permission_modes import _set_mode, _write_gateway_for_mode

    gateway, _, _ = _write_gateway_for_mode(tmp_path, [])
    _set_mode(gateway, mode)
    service = gateway.approval_transactions
    calls = []
    service.register_write_handler(tool, "Write a fixture value.", "medium",
                                   lambda values: calls.append(values) or {"ok": True, "committed": True})
    arguments = {**args, "projectPath": str(tmp_path / "UnityProject")}
    external = service.prepare_external_mcp_write(tool, arguments)
    assert external["requiresUserConfirmation"] is (mode == "approval")
    assert "hide or disable" not in external["confirmationReason"]
    requested = service.create_apply_request({"target_tool": tool, "arguments": arguments})
    if mode == "approval":
        assert requested["status"] == "pending" and not calls
        approval = requested["approval"]
        assert "hide or disable" not in approval.get("explicitApprovalReason", "")
        service.approve(approval["id"])
        applied = service.apply_approved({"approval_id": approval["id"]})
    else:
        applied = requested
    assert len(calls) == 1 and applied["result"]["committed"] is True
    assert applied.get("checkpointId") or applied["outcome"].get("checkpointId") or applied.get("checkpoint")


@pytest.mark.parametrize("full", [False, True])
def test_undeclared_visibility_write_uses_the_current_confirmation_mode(full):
    reason, auto = mandatory_write_confirmation(CURVE, full, "", effect_declared=False)
    assert not auto  # No owned-rollback shortcut.
    if full:
        assert not reason
    else:
        assert "has not declared its effects" in reason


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


def _pending(domain):
    return domain.find("fit", SCOPE).get("pendingTrial")


@pytest.mark.parametrize("tool", [MATERIAL, CURVE, SHAPES])
def test_failed_probe_remains_visible_without_a_pre_write_veto(tmp_path, tool):
    domain = _fit(_domain(tmp_path))
    _record(domain, _write("trial", tool), _photo("photo"))
    domain.update("fit", {**SCOPE, "summary": "Next possibility", "investigation": None}, ProgressEvidence())
    assert not _blocked(_domain(tmp_path))
    assert _pending(domain)["checkpointId"] == "cp1" and _pending(domain)["failed"]
    for checkpoint, ok in (("cp2", True), ("cp1", False), ("cp1", True)):
        domain.settle_trial(SCOPE["sessionId"], SCOPE["projectRoot"], {
            "tool": "vrcforge_restore_checkpoint", "kind": "write", "outcome": {"status": "done"},
            "result": {"ok": ok, "checkpointId": checkpoint, "restored": True}})
        assert bool(_pending(domain)) == (not ok or checkpoint != "cp1")


def test_only_verified_original_values_settle_queue(tmp_path):
    domain = _experiment(tmp_path, "review another hypothesis")
    assert not _blocked(domain, MATERIAL, {**QUEUE, "renderQueue": 2000})
    for observed, scalar in ((1999, 0.5), (2465, 0.2), (2465, 0.5)):
        facts = domain.settle_trial(SCOPE["sessionId"], SCOPE["projectRoot"], {
            "tool": MATERIAL, "actionId": "read-back-queue", "kind": "write", "arguments": QUEUE,
            "outcome": {"status": "done", "committed": True}, "result": {
                "ok": True, "materialAssetPath": QUEUE["materialAssetPath"],
                "verified": True, "after": {"rawRenderQueue": observed,
                                             "properties": [{"name": "_Threshold", "value": scalar}]}}})
        assert bool(_pending(domain)) == (observed != 2465 or scalar != 0.5)
    assert facts[0]["restoredWrites"][0]["recoveryReceipt"] == "read-back-queue"


@pytest.mark.parametrize("terminal", ["completed", "cancelled", "deleted", "omitted"])
def test_closed_trial_stays_bound_to_its_own_instance(tmp_path, terminal):
    from backend.tools.contracts import AgentGatewayError

    domain = _experiment(tmp_path)
    with pytest.raises(AgentGatewayError, match="system-owned"):
        domain.update("fit", {**SCOPE, "pendingTrial": None}, ProgressEvidence())
    old = domain.find("fit", SCOPE)["instanceId"]
    path = domain.log_path
    path.rename(path.with_name(path.name + ".2"))
    domain = _domain(tmp_path)
    if terminal != "omitted":
        domain.update("fit", {**SCOPE, "status": terminal}, ProgressEvidence())
    dropped = domain.replace({**SCOPE, "items": []}, ProgressEvidence())
    assert dropped["items"] == [] and dropped["trialFacts"][0]["instanceId"] == old
    path.rename(path.with_name(path.name + ".1"))
    domain = _domain(tmp_path)
    assert domain.model_context(SCOPE["sessionId"], SCOPE["projectRoot"])["trialFacts"][0]["instanceId"] == old
    _fit(domain)
    assert domain.find("fit", SCOPE)["instanceId"] != old and not _pending(domain)
    _record(domain, _write("new-write", checkpoint="new-cp"), verdict="ineffective")
    _restore(domain, "cp1")
    context = _domain(tmp_path).model_context(SCOPE["sessionId"], SCOPE["projectRoot"])
    assert "trialFacts" not in context and _pending(domain)["checkpointId"] == "new-cp"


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


def _record(domain, *steps, verdict="ineffective", question="Check the heel fit", todo="fit", action_ref=None):
    token = domain.turn.set(ProgressTurn(SCOPE["sessionId"], SCOPE["projectRoot"], "", None, steps))
    try:
        return domain.update(todo, {**SCOPE, "investigation": {"currentQuestion": question,
            "lastAttempt": {"actionRef": action_ref or steps[-1]["actionId"], "disposition": verdict}}}, ProgressEvidence())["progress"]
    finally:
        domain.turn.reset(token)


def _fit(domain):
    _seed(domain, [{"id": "fit", "title": "Inspect fit", "status": "in_progress"}])
    return domain


@pytest.mark.parametrize("before,after", [(False, False), (True, False), (False, True), (True, True)])
def test_progress_reads_do_not_change_trial_ownership(tmp_path, before, after):
    domain = _fit(_domain(tmp_path))
    listing = {"tool": "vrcforge_progress_list", "actionId": "list", "kind": "skill",
               "result": domain.list(session_id=SCOPE["sessionId"], project_root=SCOPE["projectRoot"]),
               "outcome": {"status": "ok"}}
    read = {"tool": "vrcforge_inspect_material_properties", "actionId": "inspect", "kind": "skill",
            "harnessObservedAt": "2026-01-01T10:00:05Z", "outcome": {"status": "ok"},
            "result": {"ok": True, "materialAssetPath": QUEUE["materialAssetPath"]}}
    steps = [_write("trial"), *([listing] if before else []), read, *([listing] if after else [])]
    _record(domain, *steps, action_ref="inspect")
    trial = _pending(_domain(tmp_path))
    assert (trial["actionId"], trial["observationRef"], trial["checkpointId"]) == ("trial", "inspect", "cp1")
    assert trial["failed"] and not trial["earlierWrites"]


@pytest.mark.parametrize("changed", ["material", "restore", "later_write"])
def test_observation_cannot_claim_another_material_or_a_superseded_attempt(tmp_path, changed):
    domain = _fit(_domain(tmp_path))
    read = {"tool": "vrcforge_inspect_material_properties", "actionId": "inspect", "kind": "skill",
            "harnessObservedAt": "2026-01-01T10:00:05Z", "outcome": {"status": "ok"},
            "result": {"ok": True, "materialAssetPath": QUEUE["materialAssetPath"]}}
    steps = [_write("trial"), read]
    if changed == "material":
        read["result"]["materialAssetPath"] = "Assets/Other.mat"
        read["result"]["rendererPath"] = LAYER
    elif changed == "restore":
        steps.append({"tool": "vrcforge_restore_checkpoint", "actionId": "restore", "kind": "write",
                      "outcome": {"status": "done"}, "result": {"ok": True, "checkpointId": "cp1", "restored": True}})
    else:
        steps.append(_write("newer", checkpoint="cp2"))
    _record(domain, *steps, action_ref="inspect")
    assert not _pending(domain)


@pytest.mark.parametrize("verdict", ["failed", "ineffective", "rejected"])
def test_new_observation_must_recheck_the_failed_trial_target(tmp_path, verdict):
    domain = _fit(_domain(tmp_path))
    _record(domain, _write("material"), _photo("before", "Avatar"), verdict=verdict)
    domain = _domain(tmp_path)
    for unrelated in (_photo("old", second=1), _photo("other", "Avatar/Outfit/Hat", 3),
                      _photo("elsewhere", "AnotherAvatar", 4), _photo("wrong-region", "Avatar", 5, "chest")):
        _record(domain, unrelated, verdict="effective")
        assert _pending(domain)["effectStatus"] == verdict
    # Identical camera arguments may reuse an action ID. The receipt identifies this occurrence.
    _record(domain, _photo("before", "Avatar", 6), verdict="effective")
    assert _pending(_domain(tmp_path))["effectStatus"] == "observed_effective"


def test_unverified_or_unrelated_first_photo_cannot_adopt_or_reopen_a_failed_group(tmp_path):
    domain = _fit(_domain(tmp_path))
    material = _write("material")
    photo = _photo("wrong", "Avatar/Other")
    _record(domain, material, verdict="failed")
    _record(domain, photo, verdict="effective")
    assert _pending(domain)["failed"]
    forged = _photo("not-verified", second=4)
    forged["result"]["readbackVerified"] = False
    _record(domain, forged, verdict="effective")
    assert _pending(domain)["effectStatus"] == "failed"
    read = {"tool": "vrcforge_inspect_material_properties", "actionId": "read", "outcome": {"status": "done"},
            "harnessObservedAt": "2026-01-01T10:00:05Z", "result": {"ok": True, "materialAssetPath": "Assets/Other.mat"}}
    _record(domain, read, verdict="effective")
    assert _pending(domain)["failed"]
    read["result"]["materialAssetPath"] = QUEUE["materialAssetPath"]
    _record(domain, read, verdict="effective")
    assert _pending(domain)["effectStatus"] == "observed_effective"


def test_only_an_authenticated_approval_of_the_actual_trial_adopts_it(tmp_path):
    gateway = _full_auto_gateway(tmp_path)
    domain = _fit(gateway.progress)
    write = _write("material")
    _record(domain, write, _photo("before"))
    gateway.progress_writes.update("fit", {**SCOPE, "summary": "The user said to keep this.",
        "investigation": {"feedbackRefs": ["invented"], "lastAttempt": {
            "actionRef": "material", "disposition": "user_confirmed"}}})
    assert not _pending(domain).get("acceptanceReceipt")
    for step in (_write("unrelated"), write):
        args = {"kind": "visual_checkpoint", "question": f"Keep the change from {step['actionId']}?",
                "reviewedTodoIds": ["fit"], "reviewedActionIds": [step["actionId"]]}
        gateway.turns._prepare_runtime_visual_checkpoint(args, SCOPE["sessionId"], SCOPE["projectRoot"],
                                                         [step], [], client_turn_id="client")
        q = gateway.questions.create({**SCOPE, **args, "_runtimeTaskSeed": {
            "requestedTool": "vrcforge_ask_user", "requestedArguments": args}})["question"]
        assert not _pending(domain).get("acceptanceReceipt")
        gateway.questions.answer(q["questionId"], {**SCOPE, "answer": "Keep", "resolution": "pass", "settleOnly": True})
        assert _pending(domain).get("acceptanceReceipt") == (q["questionId"] if step is write else None)


def test_scalar_only_and_no_checkpoint_allow_only_verified_original_values(tmp_path):
    domain = _fit(_domain(tmp_path))
    _record(domain, _write("scalar", checkpoint="", scalar_only=True), _photo("check"))
    restore = {"materialAssetPath": QUEUE["materialAssetPath"], "propertyChanges": QUEUE["propertyChanges"]}
    assert not _blocked(domain)
    assert not _blocked(domain, MATERIAL, restore)
    assert not _blocked(domain, MATERIAL, {**restore, "renderQueue": 2300})
    domain.settle_trial(SCOPE["sessionId"], SCOPE["projectRoot"], {
        "tool": MATERIAL, "kind": "write", "outcome": {"status": "done", "committed": True},
        "result": {"ok": True, **restore, "verified": True, "after": {"rawRenderQueue": 2465,
            "properties": [{"name": "_Threshold", "value": 0.5}]}}})
    assert not _pending(domain)


def _restore(domain, cp):
    domain.settle_trial(SCOPE["sessionId"], SCOPE["projectRoot"], {
        "tool": "vrcforge_restore_checkpoint", "kind": "write", "outcome": {"status": "done"},
        "result": {"ok": True, "checkpointId": cp, "restored": True}})


def test_later_trial_cannot_claim_another_target_or_its_recovery(tmp_path):
    domain = _fit(_domain(tmp_path))
    _record(domain, _write("material"), _photo("first"), verdict="failed")
    second = _write("shape", SHAPES, checkpoint="cp2")
    second["result"]["editReceipt"]["applied"][0]["rendererPath"] = "Avatar/Hat"
    second["result"]["appliedAdjustments"][0]["rendererPath"] = "Avatar/Hat"
    assert not _blocked(domain, SHAPES, {"avatarPath": "Avatar"})
    _record(domain, second, _photo("hat", "Avatar/Hat", second=5))
    _record(domain, _photo("verify-heel", second=7), verdict="effective")
    trial = _pending(domain)
    assert trial["failed"] and trial["observationRef"] == "hat"
    assert trial["earlierWrites"][0]["effectStatus"] == "observed_effective"
    _restore(domain, "cp1")
    assert _pending(domain)["checkpointId"] == "cp2"
    _restore(domain, "cp2")
    assert not _pending(domain)


def test_two_writes_preserve_verified_original_weight_and_independent_recovery(tmp_path):
    domain = _fit(_domain(tmp_path))
    _record(domain, _write("material"), _write("shape", SHAPES, checkpoint=""), _photo("verify"))
    assert _pending(domain)["originalAdjustments"] == [
        {"renderer_path": LAYER, "blendshape_name": "Heel", "target_weight": 12}]
    # The first request asked for 12; its readback stayed at 100. The later receipt verifies 100 -> 12.
    for action, current, verified, second in (("restore-missed", 100, False, 3), ("restore-confirmed", 12, True, 4)):
        reverted = _wrapped_shapes(action, f"cp-{action}", [("Heel", 100, current)])
        reverted["harnessObservedAt"] = f"2026-01-01T10:00:0{second}+00:00"
        core = reverted["result"]["result"]["payload"]["structuredContent"]["data"]
        reverted["result"]["appliedAdjustments"][0]["targetWeight"] = 12
        core["applied"][0]["targetWeight"] = 12
        core["readbackVerified"] = verified
        reverted["result"]["verifiedChanges"][0].update(targetWeight=12, verified=verified)
        if not verified:
            reverted["outcome"]["status"] = "failed"
        domain.settle_trial(SCOPE["sessionId"], SCOPE["projectRoot"], reverted)
        assert _pending(domain)["actionId"] == ("material" if verified else "shape")
    _restore(domain, "cp1")
    assert not _pending(domain)


def test_missing_curve_checkpoint_cannot_fabricate_a_restore(tmp_path):
    domain = _fit(_domain(tmp_path))
    _record(domain, _write("curve", CURVE, checkpoint=""), _photo("verify"))
    _restore(domain, "")
    _record(domain, _photo("confirm", second=3), verdict="effective")
    trial = _pending(domain)
    assert trial["effectStatus"] == "observed_effective" and not trial["checkpointId"]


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

def test_registered_completion_can_close_a_trial_after_its_receipt(tmp_path):
    domain = _experiment(tmp_path)
    check = {"tool": "vrcforge_read_text_file", "arguments": {"path": "result.md"}, "result": {"text": "seen"}}
    domain.update("fit", {**SCOPE, "completionChecks": [check]}, ProgressEvidence())
    from backend.tools.contracts import AgentGatewayError

    with pytest.raises(AgentGatewayError, match="unverified completionChecks"):
        domain.update("fit", {**SCOPE, "status": "completed"}, ProgressEvidence())
    domain.advance(SCOPE["sessionId"], SCOPE["projectRoot"], [{**check, "id": "observed-read"}])
    item = domain.find("fit", SCOPE)
    assert item["status"] == "completed" and item["pendingTrial"]["checkpointId"] == "cp1"


def test_explicit_replacement_deletion_preserves_readback_and_bounded_trial_owners(tmp_path):
    domain = _fit(_domain(tmp_path))
    instances = []
    for index in range(10):
        item = _record(domain, _write(f"write-{index}", checkpoint=f"cp-{index}"), verdict="ineffective")
        instances.append(item["instanceId"])
        page = domain.replace({**SCOPE, "items": [{"id": "fit", "title": "Fit heel", "status": "deleted"}]},
                              ProgressEvidence())
        assert page["readbackVerified"] and page["items"] == []
        if index < 9:
            _fit(domain)
    assert page["trialFactsOmittedCount"] == 2
    assert [f["instanceId"] for f in page["trialFacts"]] == instances[-8:]


def test_same_card_name_cannot_accept_or_restore_an_ambiguous_write(tmp_path):
    domain = _experiment(tmp_path)
    domain.replace({**SCOPE, "items": []}, ProgressEvidence())
    _fit(domain)
    _record(domain, _write("trial", checkpoint="new-checkpoint"), verdict="ineffective")
    question = {"kind": "visual_checkpoint", "status": "answered", "questionId": "decision",
                "createdAt": "2026-02-01T10:00:00Z", "resolution": "pass", "reviewedTodoIds": ["fit"],
                "reviewedActionIds": ["trial"]}
    facts = domain.settle_trial(SCOPE["sessionId"], SCOPE["projectRoot"], question=question)
    assert len(facts) == 2 and all("acceptanceReceipt" not in f["pendingTrial"] for f in facts)
    readback = {"tool": MATERIAL, "actionId": "original-values", "outcome": {"status": "done", "committed": True},
                "arguments": QUEUE, "result": {"ok": True, "materialAssetPath": QUEUE["materialAssetPath"],
                "verified": True, "after": {"rawRenderQueue": 2465, "properties": [{"name": "_Threshold", "value": 0.5}]}}}
    facts = domain.settle_trial(SCOPE["sessionId"], SCOPE["projectRoot"], readback)
    assert {fact["pendingTrial"]["checkpointId"] for fact in facts} == {"cp1", "new-checkpoint"}
    _restore(domain, "cp1")
    assert _pending(domain)["checkpointId"] == "new-checkpoint"

def test_warning_counts_writes_outside_both_projection_limits(tmp_path):
    from backend.tasks.asset_trials import owner_facts, receipt_warning

    domain = _fit(_domain(tmp_path))
    writes = [_write(f"probe-{i}", checkpoint=f"cp-{i}") for i in range(6)]
    item = _record(domain, *writes, _photo("last"))
    warning = receipt_warning([owner_facts(item, item["pendingTrial"])])
    assert [w["actionId"] for w in writes if w["actionId"] in warning] == ["probe-3", "probe-4", "probe-5"]
    assert "3 earlier records omitted" in warning

def test_verified_new_weight_is_another_write_even_without_request_arguments(tmp_path):
    domain = _fit(_domain(tmp_path))
    _record(domain, _wrapped_shapes("initial", "cp-initial", [("Heel", 12, 100)]), verdict="failed")
    follow_up = _wrapped_shapes("different-weight", "cp-second", [("Heel", 100, 10)])
    follow_up["harnessObservedAt"] = "2026-01-01T10:00:03+00:00"
    domain.settle_trial(SCOPE["sessionId"], SCOPE["projectRoot"], follow_up)
    pending = _pending(domain)
    assert pending["actionId"] == "different-weight" and pending["checkpointId"] == "cp-second"
    assert [(w["actionId"], w["checkpointId"], w["failed"]) for w in pending["earlierWrites"]] == [
        ("initial", "cp-initial", True)]


def test_parallel_trials_on_same_key_do_not_both_claim_the_next_write(tmp_path):
    domain = _domain(tmp_path)
    _seed(domain, [{"id": key, "title": key, "status": "in_progress"} for key in ("a", "b")])

    for key in ("a", "b"):
        _record(domain, _wrapped_shapes("write-" + key, "cp-" + key, [("Heel", 12, 100)]), todo=key)
    follow_up = _wrapped_shapes("adjust", "cp-adjust", [("Heel", 100, 10)])
    follow_up["harnessObservedAt"] = "2026-01-01T10:00:03+00:00"
    domain.settle_trial(*SCOPE.values(), follow_up)
    assert [domain.find(key, SCOPE)["pendingTrial"]["checkpointId"] for key in ("a", "b")] == ["cp-a", "cp-b"]
    _record(domain, follow_up, todo="b")
    assert domain.find("a", SCOPE)["pendingTrial"]["checkpointId"] == "cp-a"
    assert domain.find("b", SCOPE)["pendingTrial"]["checkpointId"] == "cp-adjust"
