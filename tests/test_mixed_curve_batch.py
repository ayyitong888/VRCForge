"""Native saved-preview → curve group → explicit scene save, with a simulated Core."""
from copy import deepcopy
from dataclasses import replace
import json
from types import SimpleNamespace

import pytest

from approved_unity_execution import current_approved_unity_execution
from backend.host import composition
from backend.unity import animation, approved_writes, asset_previews
from backend.unity.footprint import created_asset_hashes
from tests.test_batch_writes import group, materials
from tests.test_native_batch_approval import setup_group
from tests.test_native_call_batch import batch, batch_result
from tests.test_native_runtime_gateway import call, finish, run
from tests.test_prepared_add_outfit_workflow import _mcp
from tests.test_supervised_batch import asset, CURVES, SAVE, SCENE, set_members, supervised
from tests.test_unity_edit_transaction import transaction_service


PREVIEW = "vrcforge_preview_write_animation_curve"


def curve_request(root, count=2):
    return {"projectPath": str(root), "animatorRootPath": "Root",
            "clips": [{"clipPath": f"Assets/{i}.anim", "curveSet": 0} for i in range(count)],
            "curveSets": [[{"propertyName": "m_IsActive", "bindingPath": "Child",
                            "componentType": "GameObject", "constantFloat": 1}]]}


def scene_request(root):
    return {"projectPath": str(root), "scenePath": SCENE, "action": "save", "saveProjectAssets": False}


def curve_editor(state, monkeypatch, request, save, *, preview=None, guid="a" * 32):
    project = state["project"]
    clips = request["clips"]
    baseline = [] if preview is None else deepcopy(preview["clipFiles"])
    for i, item in enumerate(clips):
        path = item["clipPath"]
        if preview is None:
            baseline.append({"clipPath": path, "assetGuid": str(i + 1) * 32, "exists": True, "previewCurves": [None]})
        asset(project, path, baseline[i]["assetGuid"])
    asset(project, save["scenePath"], guid)
    other = {"path": "Assets/Other.mat", "guid": "b" * 32}
    state["calls"], state["clipFiles"] = [], baseline
    gateway = state["gateway"]
    gateway._tools[PREVIEW] = composition.AGENT_GATEWAY._tools[PREVIEW]

    def save_plan(params, name, values):
        assert name == "vrc_scene_save" and values["preview"]
        return {"ok": True, "schema": "vrcforge.scene_save.v1", "operation": "save",
                "projectPath": str(project), "preview": True, "verified": True, "mutationStarted": False,
                "commitState": "not_started", "dirtyAssets": [other],
                "applyBinding": {"expectedSceneGuid": guid, "expectedSceneClean": True}}

    def invoke(settings, name, args, **kwargs):
        if args.get("preview"):
            assert name == "vrc_write_animation_curve"
            result = deepcopy(preview) if preview is not None else {
                "ok": True, "preview": True, "batch": True, "clipFiles": deepcopy(baseline),
                "clips": [{"clipPath": item["clipPath"], "assetGuid": item["assetGuid"],
                           "curveCount": 1, "fileDigest": value} for item, value in zip(
                               baseline, created_asset_hashes(project, [row["clipPath"] for row in baseline]).values())]}
            if state.get("drift"):
                result["clips"][0]["fileDigest"] = "changed"
            return _mcp(result)
        current_approved_unity_execution().claim(name, args, project).complete()
        state["calls"].append((name, args))
        if name == "vrc_write_animation_curve":
            rows = []
            for item in baseline:
                path = item["clipPath"]
                with (project / path).open("a", encoding="utf-8") as handle:
                    handle.write("\n" + json.dumps(args["clips"][len(rows)]["curves"]))
                digest = created_asset_hashes(project, [path])[path]
                rows.append({"clipPath": path, "assetGuid": item["assetGuid"],
                             "fileDigest": digest, "curves": [{"verified": True}]})
            if state.get("fault") == "incomplete":
                rows.pop()
            if state.get("fault") == "meta":
                (project / (rows[0]["clipPath"] + ".meta")).write_text("guid: replaced", encoding="utf-8")
            if state.get("fault") == "disk_drift":
                (project / rows[0]["clipPath"]).write_text("unrelated", encoding="utf-8")
            return _mcp({"ok": True, "verified": True, "committed": True, "mutationStarted": True,
                         "persistedReadback": True, "readback": {"persisted": True, "clips": rows}})
        assert name == "vrc_scene_save" and args.get("saveProjectAssets", False) is False and args["targetAssetGuids"] == []
        assert args["scenePath"] == save["scenePath"] and args["expectedSceneGuid"] == guid
        return _mcp({"schema": "vrcforge.scene_save.v1", "preview": False, "verified": True, "ok": True,
                     "cleanNoChange": True, "sceneSaved": False, "sceneVerified": True, "changed": False,
                     "commitState": "no_change", "mutationStarted": False, "savedAssets": [],
                     "remainingDirtyAssets": [other], "readback": {"scene": {"dirty": False},
                                                                  "path": save["scenePath"], "guid": guid}})

    for module in (animation, approved_writes):
        monkeypatch.setattr(module, "invoke_unity_mcp", invoke)
        monkeypatch.setattr(module, "load_dashboard_settings", lambda _: SimpleNamespace(unity_mcp_timeout_seconds=30))
    monkeypatch.setattr(asset_previews, "_invoke_authoritative_unity_preview", save_plan)
    set_members(state, [{"id": "curves", "tool": CURVES, "arguments": request},
                        {"id": "save", "tool": SAVE, "arguments": save}])


def check_curves(state, result):
    assert result["status"] == "done", str(result.get("error") or result.get("reason") or result)[:650]
    rows = result["result"]["readback"]["members"]
    assert [name for name, _ in state["calls"]] == ["vrc_write_animation_curve", "vrc_scene_save"]
    assert rows[1]["readback"]["remainingDirtyAssetCount"] == 1 and not rows[1]["readback"]["savedAssets"]
    assert not result["result"]["sceneSaved"] and result["result"]["persistedReadback"]
    assert len(rows[0]["readback"]["clips"]) == len(state["clipFiles"])
    approval, = state["owner"]._ports.state.approvals.values()
    assert not state["owner"]._ports.checkpoint.active_apply_recoveries()
    assert approval["checkpoint"]["transactionOperation"]["terminal"]


def test_curve_save_exact_permission_and_no_unrelated_saves(supervised, monkeypatch):
    root = supervised["project"]
    curve_editor(supervised, monkeypatch, curve_request(root), scene_request(root))
    check_curves(supervised, supervised["run"]())


@pytest.mark.parametrize("fault", [None, "disk_drift", "meta"])
def test_shared_clips_repreview_against_the_predecessor_readback(supervised, monkeypatch, fault):
    root = supervised["project"]
    request = curve_request(root)
    curve_editor(supervised, monkeypatch, request, scene_request(root))
    supervised["fault"] = fault
    second = deepcopy(request)
    second["curveSets"][0][0]["bindingPath"] = "Another"
    set_members(supervised, [{"id": "first", "tool": CURVES, "arguments": request},
                             {"id": "second", "tool": CURVES, "arguments": second}])
    invoke = animation.invoke_unity_mcp
    previews = []

    def record(settings, name, args, **kwargs):
        if args.get("preview"):
            previews.append(len(supervised["calls"]))
        return invoke(settings, name, args, **kwargs)

    monkeypatch.setattr(animation, "invoke_unity_mcp", record)
    result = supervised["run"]("auto")
    assert len(supervised["review"]) == 1
    if fault:
        assert len(supervised["calls"]) == 1 and result["result"]["recoveryRequired"]
        assert "changed" in result["result"]["error"]
        return
    assert result["status"] == "done", str(result)[:500]
    assert previews[-1] == 1
    assert len(supervised["calls"]) == 2
    assert result["result"]["verifiedSteps"] == ["first", "second"]
    for clip in request["clips"]:
        data = (root / clip["clipPath"]).read_text(encoding="utf-8").splitlines()
        assert [json.loads(entry)[0]["bindingPath"] for entry in data[1:]] == ["Child", "Another"]
    assert supervised["review"][0]["preview"]["scope"]["diff"][1]["dependsOn"] == ["first"]


@pytest.mark.parametrize("fault", ["incomplete", "disk_drift"])
def test_persistence_proof_is_part_of_the_commit(supervised, monkeypatch, fault):
    root = supervised["project"]
    curve_editor(supervised, monkeypatch, curve_request(root), scene_request(root))
    supervised["fault"] = fault
    result = supervised["run"]()
    assert result["status"] != "done" and result["result"]["recoveryRequired"], str(result)[:480]
    assert len(supervised["calls"]) == (1 if fault == "incomplete" else 2)
    active, = supervised["owner"]._ports.checkpoint.active_apply_recoveries()
    assert active["transactionOperation"]["failure"]
    rows = result["result"]["stepResults"]
    if fault == "incomplete":
        assert rows[0]["status"] == "failed" and not rows[0]["readbackVerified"]
        assert rows[0]["mutationStarted"] and rows[0]["recoveryRequired"]
        assert rows[0]["readback"]["clips"][0]["clipPath"] == "Assets/0.anim"
        assert rows[1]["status"] == "not_executed"
    else:
        assert rows[0]["persistenceState"] == "unknown" and not rows[0]["safeToRetry"]
        assert rows[1]["status"] == "verified" and not rows[1]["changed"]
        assert result["result"]["verifiedSteps"] == ["save"]


def preview_then_group(state, monkeypatch, preview_args, save, *, fault=None, preview_call_id="preview",
                       project_root=None):
    state["source"] = []
    gateway, model = setup_group(state, monkeypatch, "auto")

    def apply(request):
        message = next(m for m in request["messages"] if m.get("tool_call_id") == preview_call_id)
        first = json.loads(message["content"])["observations"][0]
        assert "planRef" in first, str(first)[:550]
        state["ref"] = first["planRef"]
        state["drift"] = fault == "drift"
        member = {"id": "edit", "planRef": state["ref"]}
        if fault == "override":
            member["arguments"] = {}
        if fault == "revoked":
            owner = state["owner"]
            monkeypatch.setattr(owner, "_ports", replace(
                owner._ports, transaction_step_allowed=lambda name, session: name != CURVES))
        return batch(member, {"id": "save", "tool": SAVE, "arguments": save})

    model.replies = iter([call(preview_call_id, "unity_write_animation_curve", {"mode": "preview", **preview_args}),
                          apply, finish])
    run(gateway, project_root or state["project"], message="Write selected curves and explicitly save only this scene.",
        maxAgenticTurns=3)
    return batch_result(model)


@pytest.mark.parametrize("fault", [None, "drift", "override", "revoked"])
def test_saved_curve_plan_native_round_trip(supervised, monkeypatch, fault):
    root = supervised["project"]
    args, save = curve_request(root), scene_request(root)
    curve_editor(supervised, monkeypatch, args, save)
    content = preview_then_group(supervised, monkeypatch, args, save, fault=fault)
    if fault:
        assert not supervised["calls"] and not supervised["review"], str(content)[:680]
        if fault == "override":
            assert "steps[0].arguments (plan_override)" in content["observations"][0]["admissionError"]
        elif fault == "revoked":
            assert "outside active tool scope" in str(content)
        else:
            assert "not_executed" in str(content) and "planRef" in str(content)
    else:
        assert len(supervised["calls"]) == 2, str(content)[:960]
        assert content["batch"]["committedStepIds"] == ["edit", "save"]
        assert len(supervised["review"]) <= 1


@pytest.mark.parametrize("alias_binding", [False, True])
def test_saved_curve_plan_accepts_equivalent_project_spelling(supervised, monkeypatch, alias_binding):
    root = supervised["project"]
    args, save = curve_request(root), scene_request(root)
    curve_editor(supervised, monkeypatch, args, save)
    alias = root.as_posix().replace(root.drive, root.drive.swapcase(), 1) + "/"
    content = preview_then_group(supervised, monkeypatch, args if alias_binding else {**args, "projectPath": alias},
                                 save, project_root=alias if alias_binding else root)
    assert content["batch"].get("committedStepIds") == ["edit", "save"], content
    assert [name for name, _ in supervised["calls"]] == ["vrc_write_animation_curve", "vrc_scene_save"]


@pytest.mark.parametrize("replace_input", [False, True])
def test_saved_curve_plan_across_manual_groups(supervised, monkeypatch, replace_input):
    root, owner = supervised["project"], supervised["owner"]
    args = curve_request(root)
    core_preview = asset_previews._invoke_authoritative_unity_preview
    curve_editor(supervised, monkeypatch, args, scene_request(root))
    # The first group creates a separate asset. It cannot change the previewed clips.
    monkeypatch.setattr(asset_previews, "_invoke_authoritative_unity_preview", core_preview)
    supervised["source"] = []
    gateway, model = setup_group(supervised, monkeypatch, "approval")

    def propose(_):
        ref = batch_result(model, "preview")["observations"][0]["planRef"]
        return batch(
            {"id": "x", "atomicityGroup": "one", "tool": "unity_execute_transaction",
             "arguments": {"mode": "apply", "projectPath": str(root), **materials()[0]["arguments"]}},
            {"id": "edit", "atomicityGroup": "two", "planRef": ref},
        )

    model.replies = iter([call("preview", "unity_write_animation_curve", {"mode": "preview", **args}), propose, finish])
    result = run(gateway, root, message="Create the material, then write the previewed curves.")
    first = gateway._approvals[result["approval_id"]]
    assert not supervised["apply"] and not supervised["calls"]
    owner.approve(first["id"])
    applied = owner.apply_approved({"approval_id": first["id"]})
    gateway.continuations.resume_runtime_task_after_approval(first, applied)
    assert len(supervised["apply"]) == 1 and not supervised["calls"]
    second, = [row for key, row in gateway._approvals.items() if key != first["id"]]
    task = second["taskContext"]
    step, = task["_batchWrites"]
    assert step["id"] == "edit" and step["planWitness"]["inputVersion"] == first["taskContext"]["clientTurnId"]
    if replace_input:
        native = task.get("_nativeConversation") or task["_nativeConversationRef"]
        gateway.runtime_sessions.begin_native_turn(task["sessionId"], binding=native["binding"],
                                                   turn_id="replacement", message="Cancel the remaining edits.")
    owner.approve(second["id"])
    applied = owner.apply_approved({"approval_id": second["id"]})
    if replace_input:
        assert "replaced" in str(applied) and not supervised["calls"]
    else:
        gateway.continuations.resume_runtime_task_after_approval(second, applied)
        assert [name for name, _ in supervised["calls"]] == ["vrc_write_animation_curve"]
        assert batch_result(model)["batch"]["committedStepIds"] == ["x", "edit"]


def test_scene_save_cannot_prove_an_edit_that_follows_it(supervised, monkeypatch):
    state = supervised
    before, after = deepcopy(state["source"][:2])
    root = state["project"]
    curve_editor(state, monkeypatch, curve_request(root), scene_request(root))
    set_members(state, [before, state["source"][-1], after])
    result = state["run"]()
    assert "last scene" in str(result) and not state["review"] and not state["apply"] and not state["calls"]


def test_a_save_noop_cannot_prove_an_earlier_memory_edit(supervised, monkeypatch):
    state = supervised
    first = deepcopy(state["source"][0])
    root = state["project"]
    curve_editor(state, monkeypatch, curve_request(root), scene_request(root))
    set_members(state, [first, state["source"][-1]])
    result = state["run"]()
    assert result["status"] != "done" and result["result"]["recoveryRequired"]
    assert state["apply"] and state["calls"][0][1]["expectedSceneClean"] is False


def test_curve_write_cannot_change_existing_asset_identity(supervised, monkeypatch):
    root = supervised["project"]
    curve_editor(supervised, monkeypatch, curve_request(root), scene_request(root))
    supervised["fault"] = "meta"
    result = supervised["run"]()
    assert result["status"] != "done" and result["result"]["recoveryRequired"]
    assert "Assets/0.anim.meta" in str(result["result"]["error"])


def test_clean_save_alone_does_not_claim_a_disk_mutation(supervised, monkeypatch):
    state = supervised
    root = state["project"]
    curve_editor(state, monkeypatch, curve_request(root), scene_request(root))
    set_members(state, [state["source"][-1]])
    result = state["run"]()
    assert result["status"] == "done", str(result.get("error") or result)[:480]
    assert not result["result"]["mutationStarted"] and result["result"]["commitState"] == "no_change"
    assert not result["result"]["sceneSaved"] and not state["owner"]._ports.checkpoint.active_apply_recoveries()
