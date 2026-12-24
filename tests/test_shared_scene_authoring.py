"""Exercise the shared Unity gateway, including the asynchronous lighting checkpoint."""
from threading import RLock
from types import SimpleNamespace

import pytest

from backend.approval.recovery import RecoveryReadback
from backend.approval.write_jobs import WriteJobCheckpoints
from backend.host import composition as host
from backend.tools.project_visibility import project_visibility
from backend.unity import scene_authoring as scene
from backend.unity.core_inventory import required_tool_names


@pytest.mark.parametrize("modules", [["core"], ["core", "world"], ["core", "avatar"]])
def test_scene_tools_are_shared_and_writes_stay_in_execution(monkeypatch, modules):
    status = {"connected": True, "enabledModules": modules,
              "tools": {"vrcForgeToolNames": sorted(required_tool_names(modules))}}
    catalog = host.AGENT_GATEWAY.external_catalog
    monkeypatch.setattr(catalog, "unity_status", lambda: status)
    reads = {"vrcforge_get_render_settings", scene.BAKE_STATUS, "vrcforge_optimization_mesh_triangle_audit",
             "vrcforge_scan_avatar_reference_diagnostics", "vrcforge_scan_fx_animator"}
    writes = {*scene.NEW_ASSET_PATHS, "vrcforge_set_static_editor_flags", "vrcforge_set_render_settings",
              scene.BAKE_START, scene.BAKE_CANCEL, "vrcforge_ensure_animator_state", "vrcforge_manage_fx_animator"}
    for phase in ("planning", "execution"):
        internal = host.create_runtime_planner_catalog().read(phase, project_context_active=True).visible_tools
        public = host.AGENT_GATEWAY.build_external_mcp_tools(phase, ["*"])
        for names in ({t.runtime_name for t in internal}, {t["name"] for t in public}):
            assert reads <= names
            assert names & writes == (writes if phase == "execution" else set())
    assert project_visibility(status)("vrcforge_atomic_reference_rename") == ("avatar" in modules)


@pytest.mark.parametrize("name,props", [
    ("vrcforge_create_material", {"materialPath": "Assets/Furniture/New.mat", "shaderName": "Standard",
                                    "floats": {"_Glossiness": .7}, "textures": {"_MainTex": "Assets/A.png"}}),
    ("vrcforge_create_animator_controller", {"controllerPath": "Assets/Furniture/New.controller"}),
])
def test_new_asset_checkpoint_only_includes_the_new_asset_and_missing_folders(tmp_path, monkeypatch, name, props):
    root = tmp_path / "Project"
    assets = root / "Assets"
    assets.mkdir(parents=True)
    (assets / "Unrelated.txt").write_text("unchanged")
    path = props[scene.NEW_ASSET_PATHS[name]]
    monkeypatch.setattr(scene.asset_previews, "_invoke_authoritative_unity_preview",
                        lambda params, core, args: {"ok": True, **args})
    monkeypatch.setattr(scene.checkpoint_io, "prepare_unity_checkpoint_sync",
                        lambda project, *, checkpoint_files: {"ok": True, "files": checkpoint_files})
    prepared, _ = scene.prepare(name, {"projectPath": str(root), **props}, None)
    assert scene.plan(name, prepared) == [(scene.core_name(name), {**props, "preview": False})]
    cp = scene.prepare_new_asset_checkpoint(root, name, prepared)
    assert set(cp["files"]) == {path, path + ".meta", "Assets/Furniture.meta"}
    assert cp["assetFootprint"]["archiveAbsentDirectories"] == ["Assets/Furniture"]


def test_bake_status_defers_checkpoint_until_actual_terminal_readback(monkeypatch, tmp_path):
    project = str(tmp_path)
    writer = host.AGENT_GATEWAY._write_handlers[scene.BAKE_START]
    checkpoints = SimpleNamespace(settle_archive_checkpoint=lambda entry: settled.append(entry))
    jobs = WriteJobCheckpoints(RLock(), checkpoints)
    settled = []
    cp = {"id": "before-bake", "projectRoot": project}
    monkeypatch.setattr(scene.asset_previews, "_invoke_authoritative_unity_preview",
                        lambda params, core, args: {"ok": True, "scenePath": "Assets/Room.unity"})
    prepared, _ = scene.prepare(scene.BAKE_START, {"projectPath": project}, None)
    [(core, args)] = scene.plan(scene.BAKE_START, prepared)
    assert core == "vrc_start_lightmap_bake" and args["scenePath"] == "Assets/Room.unity"
    job = {"ok": True, "jobId": args["jobId"], "pending": True, "verified": False, "status": "running"}
    monkeypatch.setattr(scene, "_invoke", lambda name, params, sent: dict(job))
    dispatched = writer.handler(prepared)
    assert dispatched["nextAction"] == {"tool": scene.BAKE_STATUS,
                                         "arguments": {"jobId": job["jobId"], "projectPath": project}}
    assert jobs.defer(cp, dispatched, writer)
    job["progress"] = 1.0
    jobs.poll(jobs.next_job(), None)
    assert not settled and jobs.is_pending(cp)
    job.update(status="completed", pending=False, verified=True, lightmapPaths=["Assets/Room/Baked.exr"])
    jobs.poll(jobs.next_job(), None)
    assert settled == [cp] and not jobs.is_pending(cp)
    status = SimpleNamespace(build_unity_status_snapshot=lambda **kw: {"connected": True})
    recovery = RecoveryReadback(None, status, None)
    result = recovery.probe_interrupted_apply_recovery_readback(
        {"projectRoot": project, "targetTool": scene.BAKE_START, "jobId": job["jobId"]})
    assert result["status"] == "done" and result["readback"]["lightmapPaths"] == job["lightmapPaths"]


def test_cancel_uses_the_original_bake_without_taking_another_checkpoint():
    gateway = host.AGENT_GATEWAY
    policy = gateway.approval_transactions._write_handler_rollback_policy(
        gateway._write_handlers[scene.BAKE_CANCEL])
    assert policy["approvalRequired"] and not policy["preWriteCheckpointRequired"]
