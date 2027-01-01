"""Registered writer declarations and predecessor evidence before any writes."""
from copy import deepcopy

import pytest

from backend.host import composition
from backend.unity import batch_scope, staged_writes
from tests.test_batch_scene_operations import DELETE, editor
from tests.test_batch_writes import group
from tests.test_supervised_batch import SCENE, asset, supervised
from tests.test_unity_edit_transaction import transaction_service


def _plan(identity, *, scene=True):
    return {"avatarPath": "Root", "objectGlobalObjectIds": [identity], "onObjects": ["Part"],
            "addMenuToggle": True, "menuPath": "Assets/Menu.asset", "menuPathDisplay": "(root menu)",
            "value": 1, "clipPath": "Assets/New.anim", "fxControllerPath": "Assets/FX.controller",
            "checkpointAssetPaths": ["Assets/Menu.asset", "Assets/FX.controller", "Assets/New.anim"]
                                    + ([SCENE] if scene else [])}


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("scene", [False, True])
@pytest.mark.parametrize("binding", ["same_id", "descendant", "off_curve"])
def test_removal_overlaps_persisted_references_even_for_disk_only_bindings(supervised, monkeypatch, reverse, scene, binding):
    editor(supervised, monkeypatch)
    owner = composition.AGENT_GATEWAY.approval_transactions
    root = supervised["project"]
    identity = "GlobalObjectId_V1-2-" + "a" * 32 + "-10-0"
    handler = owner.registered_write_handler(DELETE)
    from backend.unity import asset_previews
    monkeypatch.setattr(asset_previews, "_invoke_authoritative_unity_preview",
                        lambda *_: {"preview": True, "gameObjectPath": "Root/Part", "globalObjectId": identity})
    args = {"projectPath": str(root), "gameObjectPath": "Root/Part", "scenePath": SCENE}
    delete = handler.batch_member(handler, args, None, [])
    delete.update(id="remove", dependsOn=[], tool=DELETE)
    plan = _plan(identity, scene=scene)
    if binding != "same_id":
        args["executionTarget"] = {"scene": {"assetPath": SCENE}}
        plan["objectGlobalObjectIds"] = [identity.replace("-10-0", "-11-0")]
        plan["onObjects"] = ["Part/Child" if binding == "descendant" else "Other"]
        if binding == "off_curve":
            plan["offObjects"] = ["Part"]
    asset(root, "Assets/FX.controller", "b" * 32)
    asset(root, "Assets/Menu.asset", "c" * 32)
    linked = staged_writes.wardrobe(None, args, lambda *_: (args, {"plans": [plan]}), [])
    linked.update(id="bind", dependsOn=[], tool="producer")
    with pytest.raises(ValueError, match="remove.*bind|bind.*remove"):
        batch_scope.build_scope(root, [linked, delete] if reverse else [delete, linked])
    assert not supervised["calls"]


def test_menu_description_can_change_but_project_identity_and_effects_remain_sealed(tmp_path):
    handler = composition.AGENT_GATEWAY.approval_transactions.registered_write_handler("vrcforge_add_wardrobe_outfit")
    args = {"projectPath": str(tmp_path)}
    plan = _plan("GlobalObjectId_V1-2-" + "a" * 32 + "-10-0")
    plan.update(offObjects=["Original", "Other"], missingSceneBaselinePaths=["Original"],
                warnings=["No scene baseline for existing binding: Original"])
    def prepare(*_):
        return args, {"ok": True, "preview": True, "plans": [deepcopy(plan)]}
    proposal = handler.batch_member(handler, args, prepare, [])
    proposal["id"] = "next"
    plan["menuPathDisplay"] = "(existing wardrobe menu)"
    plan["warnings"] = ["Scene baseline unavailable for Original"]
    current = handler.batch_rebind(proposal, handler, prepare, [], [])
    assert current["preview"]["plans"][0]["warnings"] == plan["warnings"]
    assert current["preview"]["plans"][0]["menuPathDisplay"] == "(existing wardrobe menu)"
    assert proposal["preview"]["plans"][0]["menuPathDisplay"] == "(root menu)"
    for key, value in (("objectGlobalObjectIds", ["GlobalObjectId_V1-2-" + "b" * 32 + "-10-0"]),
                       ("value", 2), ("unexpectedEffect", True), ("menuPath", "Assets/FX.controller"),
                       ("missingSceneBaselinePaths", ["Other"]), ("writeDefaultsConsistent", False),
                       ("uneditableExistingStates", [{"stateName": "Original", "reason": "empty_state"}]),
                       ("skippedExistingClips", [{"clipPath": "Assets/Locked.anim"}])):
        original = deepcopy(plan)
        plan[key] = value
        with pytest.raises(ValueError, match="reviewed"):
            handler.batch_rebind(proposal, handler, prepare, [], [])
        plan = original

@pytest.mark.parametrize("mode", ["approval", "roslyn_full_auto"])
def test_independent_installations_keep_their_own_undo_when_the_first_leaves_the_scene_dirty(
        supervised, monkeypatch, mode):
    from approved_unity_execution import current_approved_unity_execution
    from backend.unity import editor as unity_editor
    from tests.test_native_batch_approval import setup_group
    from tests.test_native_call_batch import batch_result
    from tests.test_native_runtime_gateway import run
    from tests.test_prepared_add_outfit_workflow import _mcp, _patch_outfit_core, outfits
    from tests.test_scene_workflow_checkpoint_scope import _target

    state = supervised
    root = state["project"]
    target = _target(root)
    target["scene"].update(assetPath=SCENE, absolutePath=str(root / SCENE), guid="a" * 32)
    target["avatar"].update(globalObjectId=state["parent"], exactHierarchyPath="Root")
    target["editor"]["coreInstanceId"] = "first"
    monkeypatch.setattr(unity_editor, "list_execution_targets_sync", lambda _: {"ok": True, "targets": [deepcopy(target)]})
    original = outfits.invoke_unity_mcp
    def invoke(settings, tool, args, **kwargs):
        if tool != "vrc_instantiate_prefab":
            return original(settings, tool, args, **kwargs)
        current_approved_unity_execution().claim(tool, args, root).complete()
        path = args["expectedResultPath"]
        identity = state["created"][path] = "created-" + path
        state["dirty"] = True
        return _mcp({"ok": True, "gameObjectPath": path, "globalObjectId": identity,
                     "assetPath": args["assetPath"], "prefabGuid": args["expectedPrefabGuid"],
                     "scenePath": SCENE, "parentGlobalObjectId": state["parent"], "verified": True,
                     "readbackVerified": True, "persistedReadback": False, "inMemoryReadback": True,
                     "sceneMutationJournalId": path, "coreInstanceId": "first",
                     "sceneSaved": False, "committed": True, "commitState": "committed"})
    _patch_outfit_core(monkeypatch, invoke)
    steps = [{**row, "atomicityGroup": row["id"]} for row in state["source"]]
    state["source"] = []
    gateway, model = setup_group(state, monkeypatch, mode, propose=lambda current: current.__setitem__(slice(None), steps))
    result = run(gateway, root, message="Install each component independently.", maxAgenticTurns=2)
    if mode == "approval":
        for index in range(3):
            pending = [row for row in gateway._approvals.values() if row["status"] == "pending"]
            assert len(pending) == 1 and len(state["created"]) == index, str(result)[:650]
            approval, = pending
            state["owner"].approve(approval["id"])
            applied = state["owner"].apply_approved({"approval_id": approval["id"]})
            assert applied["status"] == "done", str(applied.get("error") or applied)[:650]
            result = gateway.continuations.resume_runtime_task_after_approval(approval, applied)
    content = batch_result(model)
    assert content.get("batch", {}).get("committedStepIds") == ["part0", "part1", "part2"], str(content)[:850]
    checkpoints = [item["checkpoint"] for item in gateway._approvals.values()]
    assert len({c["id"] for c in checkpoints}) == 3
    assert [c["sceneMutationJournalIds"] for c in checkpoints] == [[f"Root/part{i}"] for i in range(3)]
    assert state["dirty"] and (root / SCENE).read_text() == "a" * 32
    def undo(project, checkpoint):
        state["created"].pop(checkpoint["sceneMutationJournalIds"][0])
        return {"ok": True, "revertedCount": 1, "skippedCount": 0}
    gateway.checkpoint_recovery.scene_precision_rollback_handler = undo
    restored = gateway.checkpoint_recovery.restore_checkpoint({"checkpointId": checkpoints[1]["id"]})
    assert restored["ok"] and list(state["created"]) == ["Root/part0", "Root/part2"]

@pytest.mark.parametrize("tool,arguments", [
    ("vrcforge_setup_outfit", {"avatarPath": "Avatar", "outfitPath": "Avatar/Part", "targetGlobalObjectId": "part-id"}),
    ("vrcforge_create_wardrobe", {"avatarPath": "Avatar", "parameterName": "Look"}),
    ("vrcforge_write_avatar_descriptor", {"avatarPath": "Avatar", "expressionsMenuPath": "Assets/Menu.asset"}),
    ("vrcforge_save_new_scene", {"scenePath": "Assets/AvatarAssembly.unity"}),
])
def test_independent_compound_steps_use_the_existing_approval_and_honor_refusal(supervised, monkeypatch, tool, arguments):
    from backend.unity import animation, asset_previews
    from tests.test_mixed_scene_writers import register
    from tests.test_native_batch_approval import setup_group
    from tests.test_native_runtime_gateway import run
    from tests.test_scene_asset_save import preview_payload

    register(supervised, tool)
    project = supervised["project"]
    acted = []
    def preview(name):
        def read(params, *, preview):
            assert preview
            return {"ok": True, "preview": True, "plan": {
                "action": name, "avatarPath": "Avatar", "checkpointAssetPaths": [f"Assets/{name}.asset"]}}
        return read
    for name in ("ensure_expression_parameter", "ensure_animator_state", "ensure_expression_menu_control"):
        monkeypatch.setattr(animation, name + "_sync", preview(name))
    monkeypatch.setattr(asset_previews, "_invoke_authoritative_unity_preview", lambda *_: preview_payload(project))
    steps = [{"id": "before", "tool": "vrcforge_read_text_file", "arguments": {"path": "before"}},
             {"id": "write", "tool": tool, "arguments": {"projectPath": str(project), **arguments}},
             {"id": "after", "tool": "vrcforge_read_text_file", "arguments": {"path": "after"}}]
    supervised["source"] = []
    gateway, model = setup_group(supervised, monkeypatch, "approval", propose=lambda rows: rows.__setitem__(slice(None), steps))
    gateway._tools["vrcforge_read_text_file"].handler = lambda args: acted.append(args["path"]) or {"ok": True}
    result = run(gateway, project, message="Review the requested edit, then inspect its result.", maxAgenticTurns=2)
    assert result.get("approval_id"), str(model.requests[-1]["messages"][-1])[:1500]
    pending = gateway._approvals[result["approval_id"]]
    assert pending["targetTool"] == tool and acted == ["before"]
    if tool == "vrcforge_create_wardrobe":
        assert len(pending["preview"]["plans"]) == 3
    if tool == "vrcforge_save_new_scene":
        assert pending["arguments"]["arguments"]["previewSceneHandle"] == 7
    supervised["owner"].reject(pending["id"])
    gateway.continuations.resume_runtime_task_after_approval(pending, {"status": "rejected"}, rejected=True)
    assert acted == ["before"] and not pending.get("checkpoint")

@pytest.mark.parametrize("fault", [None, "replaced", "curves", "external", "separators"])
def test_copy_then_edit_curves_consumes_the_new_guid_and_retains_first_baseline(tmp_path, fault):
    from backend.unity import batch_members
    from backend.unity.footprint import created_asset_hashes
    from tests.test_staged_writes import _copy_row, _prepared_copy
    from tests.test_supervised_batch import CURVES

    source = "Assets/Original.anim"
    target = "Assets/VRCForgeGenerated/Parts/Copy.anim"
    asset(tmp_path, source, "c" * 32)
    preview = _copy_row(source, target, create=False)
    preview["source"]["mainAssetType"] = "UnityEngine.AnimationClip"
    first = staged_writes.asset_copies(None, {"projectPath": str(tmp_path)},
                                      lambda *_: _prepared_copy(source, target, preview), [])
    first["id"] = "duplicate"
    requested = target.replace("/", "\\") if fault == "separators" else target
    request = {"projectPath": str(tmp_path), "assetOnly": True, "clipPath": requested,
               "curves": [{"bindingPath": "Lamp", "componentType": "GameObject",
                            "propertyName": "m_IsActive", "constantFloat": 1}]}
    handler = composition.AGENT_GATEWAY.approval_transactions.registered_write_handler(CURVES)
    previews = []
    def prepare(_, args, __):
        path = args["clipPath"].replace("\\", "/")
        previews.append(path)
        exists = (tmp_path / path).is_file()
        row = {"clipPath": path, "exists": exists, "assetGuid": "c" * 32 if path == source else "d" * 32,
               "previewCurves": [None]}
        if path == target and fault == "replaced":
            row["assetGuid"] = "e" * 32
        if path == target and fault == "curves":
            row["previewCurves"] = [[0, 1]]
        return {**args, "previewClips": [row]}, {"preview": True, "clipFiles": [row]}
    member = batch_members.curves(handler, deepcopy(request), prepare, [first])
    member.update(id="edit", request=request, sharedAssets={target: "duplicate"})
    assert member["writes"] == [target] and previews == [source]
    asset(tmp_path, target, "d" * 32)
    files = created_asset_hashes(tmp_path, [target, target + ".meta"])
    copy = {"ok": True, "saved": True, "verified": True, "source": {**preview["source"], "unchanged": True},
            "target": {"assetPath": target, "guid": "d" * 32, "fileDigest": files[target],
                       "metaDigest": files[target + ".meta"], "readbackVerified": True}}
    proof = staged_writes.verify_asset_copies(first, copy)
    receipts = [{"id": "duplicate", "outputs": proof.pop("outputs"), "readback": proof}]
    scope = {"project": str(tmp_path), "versions": created_asset_hashes(tmp_path, [source, source + ".meta"])}
    if fault == "external":
        (tmp_path / target).write_text("other edit")
    def rebind():
        current = handler.batch_rebind(member, handler, prepare, receipts, [first])
        batch_scope.check_shared_versions(member, receipts, scope)
        return current
    if fault not in (None, "separators"):
        with pytest.raises(ValueError):
            rebind()
    else:
        current = rebind()
        assert current["arguments"]["previewClips"][0]["assetGuid"] == "d" * 32
        assert current["arguments"]["clipPath"] == requested and previews == [source, target]
    assert target not in scope["versions"] and (tmp_path / source).read_text() == "c" * 32

def test_saved_plan_and_live_preflight_retain_non_display_evidence(tmp_path, monkeypatch):
    from backend.approval import group_plan
    from backend.tools.contracts import AgentGatewayError
    from unity_wardrobe_checkpoint import prepare_wardrobe_request

    handler = composition.AGENT_GATEWAY.approval_transactions.registered_write_handler("vrcforge_add_wardrobe_outfit")
    plan = _plan("GlobalObjectId_V1-2-" + "a" * 32 + "-10-0")
    plan.update(action="add_wardrobe_outfit", offObjects=["Original"], missingSceneBaselinePaths=["Original"],
                warnings=["No scene baseline for existing binding: Original"])
    args = {"projectPath": str(tmp_path), "avatarPath": "Root", "value": 1,
            "parameterName": "Look", "outfitName": "Part", "objectPaths": ["Part"]}
    def prepare(*_):
        return prepare_wardrobe_request(
            args, None, operation="add_wardrobe_outfit",
            preview=lambda *_: {"ok": True, "preview": True, "plan": deepcopy(plan)},
        )
    proposal = handler.batch_member(handler, args, prepare, [])
    task = {"sessionId": "session", "turnId": "turn", "projectRoot": str(tmp_path)}
    witness = {"sessionId": "session", "inputVersion": "turn", "projectRoot": str(tmp_path),
               "writerRuntime": handler.name, "arguments": deepcopy(args),
               "preview": {"ok": True, "preview": True, "plan": deepcopy(plan)}}
    row = {"id": "edit", "tool": handler.name, "planWitness": witness}
    plan["menuPathDisplay"] = "(existing wardrobe menu)"
    plan["warnings"] = ["Scene baseline unavailable for Original"]
    live = handler.batch_member(handler, args, prepare, [])
    group_plan._check_preview(row, live, task, handler.batch_effects)
    approval = {"taskContext": task, "arguments": {"_authoring": {"members": [proposal]}}}
    monkeypatch.setattr(group_plan, "check_live", lambda *_: [(handler, None, None)])
    monkeypatch.setattr(group_plan, "_members", lambda *_: ([live], []))
    group_plan.revalidate(None, approval, None)
    for field, change in (("value", 2), ("missingSceneBaselinePaths", [])):
        old = live["preview"]["plans"][0][field]
        live["preview"]["plans"][0][field] = change
        with pytest.raises(AgentGatewayError, match="planRef"):
            group_plan._check_preview(row, live, task, handler.batch_effects)
        with pytest.raises(AgentGatewayError, match="drifted"):
            group_plan.revalidate(None, approval, None)
        live["preview"]["plans"][0][field] = old


def test_unstructured_wardrobe_warning_is_preserved_without_scene_baseline_evidence():
    from unity_wardrobe_checkpoint import binding_effects

    original = {"preview": {"plans": [{"warnings": ["No baseline for Original"]}]}}
    changed = {"preview": {"plans": [{"warnings": ["No baseline for Other"]}]}}
    assert binding_effects(original) != binding_effects(changed)


def test_new_identity_passes_to_independently_approved_setup(supervised, monkeypatch):
    from tests.test_mixed_scene_writers import register
    from tests.test_native_batch_approval import setup_group
    from tests.test_native_runtime_gateway import run

    tool = "vrcforge_setup_outfit"
    register(supervised, tool)
    root = supervised["project"]
    steps = [{**row, "atomicityGroup": "make"} for row in supervised["source"]]
    steps.append({"id": "setup", "tool": tool, "atomicityGroup": "fit",
                  "arguments": {"projectPath": str(root), "avatarPath": "Root",
                                "outfitPath": {"$from": "part1", "pointer": "/gameObjectPath"},
                                "targetGlobalObjectId": {"$from": "part1", "pointer": "/globalObjectId"}}})
    supervised["source"] = []
    gateway, model = setup_group(supervised, monkeypatch, "approval",
                                 propose=lambda rows: rows.__setitem__(slice(None), steps))
    result = run(gateway, root, message="Install, then set up the middle instance.", maxAgenticTurns=2)
    assert result.get("approval_id"), str(model.requests[-1]["messages"][-1])[:800]
    first = gateway._approvals[result["approval_id"]]
    supervised["owner"].approve(first["id"])
    applied = supervised["owner"].apply_approved({"approval_id": first["id"]})
    assert applied["status"] == "done", str(applied.get("error"))[:700]
    result = gateway.continuations.resume_runtime_task_after_approval(first, applied)
    requests = [a for a in gateway._approvals.values() if a["status"] == "pending"]
    assert len(requests) == 1, str(model.requests[-1]["messages"][-1])[-1600:]
    second, = requests
    assert second["targetTool"] == tool
    args = second["arguments"]
    assert args["outfitPath"] == "Root/part1"
    assert args["targetGlobalObjectId"] == supervised["created"]["Root/part1"]
