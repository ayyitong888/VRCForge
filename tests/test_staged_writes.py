from copy import deepcopy
from types import SimpleNamespace
from pathlib import PurePosixPath

import pytest

from tests.test_batch_writes import group
from tests.test_supervised_batch import asset, set_members, supervised
from tests.test_unity_edit_transaction import transaction_service

from backend.unity.staged_writes import (
    asset_copies,
    rebind_copies,
    verify_asset_copies,
    verify_wardrobe,
    wardrobe,
)


def _copy_row(source, destination, *, create=True):
    parent = str(PurePosixPath(destination).parent)
    parts = parent.split("/")
    created = ["/".join(parts[:index]) for index in range(2, len(parts) + 1)] if create else []
    target = {
        "assetPath": destination,
        "parentFolderPath": parent,
        "parentFolderGuid": "" if create else "b" * 32,
        "generatedRootPath": "Assets/VRCForgeGenerated",
        "generatedRootExists": not create,
        "assetExists": False,
        "metaExists": False,
        "createNew": True,
    }
    if create:
        target["folderCreation"] = {
            "ancestorPath": "Assets",
            "ancestorGuid": "a" * 32,
            "paths": created,
        }
    return {
        "source": {"assetPath": source, "guid": "c" * 32, "mainAssetType": "UnityEditor.AnimatorController"},
        "target": target,
    }


def _prepared_copy(source, destination, preview):
    arguments = {
        "sourceAssetPath": source,
        "destinationAssetPath": destination,
        "preview": False,
        "overwrite": False,
        "expectedSourceGuid": "c" * 32,
        "expectedSourceMainAssetType": "UnityEditor.AnimatorController",
        "expectedDestinationAbsent": True,
        "expectedGeneratedRootExists": preview["target"]["generatedRootExists"],
        "expectedDestinationParentFolderGuid": preview["target"]["parentFolderGuid"],
    }
    if preview["target"].get("folderCreation"):
        arguments["expectedCreatedFolders"] = preview["target"]["folderCreation"]["paths"]
    return {"arguments": arguments}, {"source": preview["source"], "target": preview["target"]}


def test_asset_copy_plan_reports_exact_first_folder_and_file_writes():
    source = "Assets/Controllers/Source.controller"
    destination = "Assets/VRCForgeGenerated/Avatar/Materials/Copy.controller"
    preview = _copy_row(source, destination)
    handler = SimpleNamespace(name="registered-copy-handler")

    member = asset_copies(handler, {}, lambda _handler, _args, _preview: _prepared_copy(source, destination, preview), [])

    assert member["reads"] == [source]
    assert member["writes"] == [destination]
    assert member["directories"] == preview["target"]["folderCreation"]["paths"]
    assert member["outputs"]["assetCopy"][0]["target"]["assetPath"] == destination
    assert member["deferred"] is False


def test_child_copy_under_earlier_folder_is_explicitly_marked_for_reprepare():
    folders = [
        "Assets/VRCForgeGenerated",
        "Assets/VRCForgeGenerated/Avatar",
        "Assets/VRCForgeGenerated/Avatar/Materials",
    ]
    first = {"directories": folders, "writes": ["Assets/VRCForgeGenerated/Avatar/Materials/One.controller"]}
    source = "Assets/Controllers/Second.controller"
    destination = "Assets/VRCForgeGenerated/Avatar/Materials/Second.controller"
    preview = _copy_row(source, destination)
    handler = SimpleNamespace(name="registered-copy-handler")

    member = asset_copies(handler, {}, lambda _handler, _args, _preview: _prepared_copy(source, destination, preview), [first])

    assert member["directories"] == []
    assert member["deferred"] is True
    assert member["preview"]["target"]["folderCreation"]["paths"] == folders


def _create_folder_meta(root, folders, guid="b" * 32):
    for path in folders:
        folder = root.joinpath(*path.split("/"))
        folder.mkdir(parents=True, exist_ok=True)
        (folder.parent / (folder.name + ".meta")).write_text(f"fileFormatVersion: 2\nguid: {guid}\n", encoding="utf-8")


def test_copy_rebind_requires_prior_created_parent_and_preserves_approved_projection(tmp_path):
    source = "Assets/Controllers/Source.controller"
    destination = "Assets/VRCForgeGenerated/Avatar/Materials/Copy.controller"
    initial = _copy_row(source, destination)
    handler = SimpleNamespace(name="registered-copy-handler")
    request = {"projectPath": str(tmp_path), "sourceAssetPath": source, "destinationAssetPath": destination}
    first_member = {"directories": initial["target"]["folderCreation"]["paths"], "writes": []}
    member = asset_copies(
        handler, request,
        lambda _handler, _args, _preview: _prepared_copy(source, destination, initial), [first_member],
    )
    folders = initial["target"]["folderCreation"]["paths"]
    _create_folder_meta(tmp_path, folders)
    receipt = {"id": "first", "outputs": {"copies": [{"createdFolders": folders}]}}
    current = _copy_row(source, destination, create=False)

    with pytest.raises(ValueError, match="verified created-directory predecessor"):
        rebind_copies(member, handler,
                      lambda _handler, _args, _preview: _prepared_copy(source, destination, current),
                      [{"id": "first", "outputs": {"copies": [{"createdFolders": []}]}}], [])
    rebound = rebind_copies(
        member, handler,
        lambda _handler, _args, _preview: _prepared_copy(source, destination, current),
        [receipt], [],
    )
    assert rebound["deferred"] is False
    assert rebound["outputs"]["assetCopy"][0]["target"]["parentFolderGuid"] == "b" * 32


def test_a2_103_folder_output_can_rebind_a2_105_two_copy_batch_without_expanding_targets(tmp_path):
    parent = "Assets/VRCForgeGenerated/Avatar/Expressions"
    first_destination = parent + "/FX.controller"
    created = ["Assets/VRCForgeGenerated", "Assets/VRCForgeGenerated/Avatar", parent]
    _create_folder_meta(tmp_path, created)
    first_source = "Assets/Controllers/FX.controller"
    first_preview = _copy_row(first_source, first_destination)
    handler = SimpleNamespace(name="registered-copy-handler")
    first = asset_copies(
        handler, {"sourceAssetPath": first_source, "destinationAssetPath": first_destination},
        lambda _handler, _args, _preview: _prepared_copy(first_source, first_destination, first_preview), [],
    )
    raw_batch = {"projectPath": str(tmp_path), "copies": [
        {"sourceAssetPath": "Assets/Controllers/Parameters.asset",
         "destinationAssetPath": parent + "/Parameters.asset"},
        {"sourceAssetPath": "Assets/Menus/Menu.asset",
         "destinationAssetPath": parent + "/Menu.asset"},
    ]}
    initial_previews = [
        _copy_row(row["sourceAssetPath"], row["destinationAssetPath"])
        for row in raw_batch["copies"]
    ]
    member = asset_copies(
        handler, raw_batch,
        lambda _handler, request, _preview: (
            lambda row, preview: _prepared_copy(
                row["sourceAssetPath"], row["destinationAssetPath"], preview,
            )
        )(
            request.get("arguments", request),
            next(item for item in initial_previews
                 if item["target"]["assetPath"] == request.get(
                     "destinationAssetPath", request.get("arguments", {}).get("destinationAssetPath")
                 )),
        ),
        [first],
    )
    assert member["deferred"] is True
    assert [row["target"]["assetPath"] for row in member["outputs"]["assetCopy"]] == [
        row["destinationAssetPath"] for row in raw_batch["copies"]
    ]

    current_previews = [
        _copy_row(row["sourceAssetPath"], row["destinationAssetPath"], create=False)
        for row in raw_batch["copies"]
    ]
    def reprepare(_handler, request, _preview):
        assert request == raw_batch
        rows = []
        for raw, preview in zip(raw_batch["copies"], current_previews, strict=True):
            rows.append({
                "sourceAssetPath": raw["sourceAssetPath"],
                "destinationAssetPath": raw["destinationAssetPath"],
                "expectedSourceGuid": preview["source"]["guid"],
            })
        return ({"arguments": {"copies": rows}},
                {"copies": current_previews})

    rebound = rebind_copies(
        member, handler, reprepare,
        [{"id": "103", "outputs": {"copies": [{"createdFolders": created}]}}],
        [first],
    )
    assert rebound["deferred"] is False
    assert [row["target"]["parentFolderGuid"] for row in rebound["outputs"]["assetCopy"]] == ["b" * 32] * 2
    assert [row["target"]["assetPath"] for row in rebound["outputs"]["assetCopy"]] == [
        row["destinationAssetPath"] for row in raw_batch["copies"]
    ]


def test_copy_verifier_requires_handler_bound_persisted_readback():
    source = "Assets/Controllers/Source.controller"
    destination = "Assets/VRCForgeGenerated/Avatar/Materials/Copy.controller"
    preview = _copy_row(source, destination, create=False)
    member = {"outputs": {"assetCopy": [{"source": preview["source"],
                                          "target": {"assetPath": destination}}]}}
    result = {
        "ok": True, "verified": True, "saved": True,
        "source": {**preview["source"], "unchanged": True},
        "target": {"assetPath": destination, "guid": "d" * 32,
                   "readbackVerified": True, "fileDigest": "e" * 64,
                   "fileIdentity": "1" * 64, "metaDigest": "f" * 64,
                   "metaIdentity": "2" * 64, "mainAssetType": preview["source"]["mainAssetType"],
                   "createNew": True, "createdFolders": []},
    }

    readback = verify_asset_copies(member, result)

    assert readback["verified"] is True
    assert readback["outputs"]["copies"][0]["persistedFiles"][destination] == "e" * 64
    assert readback["persistedFiles"][destination + ".meta"] == "f" * 64
    result["target"]["guid"] = "c" * 32
    with pytest.raises(ValueError, match="differs from the approved member"):
        verify_asset_copies(member, result)


def test_copy_verifier_reads_registered_public_wrapper_and_legacy_single_copy_shape():
    source = "Assets/Controllers/Source.controller"
    destination = "Assets/VRCForgeGenerated/Avatar/Materials/Copy.controller"
    planned = _copy_row(source, destination, create=False)
    member = {"outputs": {"assetCopy": [{"source": planned["source"],
                                          "target": {"assetPath": destination}}]}}
    core = {
        "ok": True, "verified": True, "saved": True,
        "before": {"source": {**planned["source"], "unchanged": True}},
        "after": {"assetPath": destination, "guid": "d" * 32,
                  "fileDigest": "e" * 64, "metaDigest": "f" * 64,
                  "fileIdentity": "1" * 64, "metaIdentity": "2" * 64,
                  "mainAssetType": planned["source"]["mainAssetType"], "createNew": True,
                  "readbackVerified": True, "createdFolders": []},
    }
    public = {"ok": True, "verified": True,
              "readback": {"persisted": True, "data": core},
              "result": {"payload": {"data": core}}}

    readback = verify_asset_copies(member, public)

    assert readback["outputs"]["copies"][0]["guid"] == "d" * 32
    assert readback["outputs"]["copies"][0]["persistedFiles"] == {
        destination: "e" * 64, destination + ".meta": "f" * 64,
    }


@pytest.mark.parametrize("missing", ["fileDigest", "metaDigest"])
def test_copy_verifier_rejects_missing_persisted_asset_or_meta_fact(missing):
    source = "Assets/Controllers/Source.controller"
    destination = "Assets/VRCForgeGenerated/Avatar/Materials/Copy.controller"
    preview = _copy_row(source, destination, create=False)
    member = {"outputs": {"assetCopy": [{"source": preview["source"],
                                          "target": {"assetPath": destination}}]}}
    target = {"assetPath": destination, "guid": "d" * 32, "fileDigest": "e" * 64,
              "fileIdentity": "1" * 64, "metaDigest": "f" * 64, "metaIdentity": "2" * 64,
              "readbackVerified": True, "mainAssetType": preview["source"]["mainAssetType"],
              "createNew": True, "createdFolders": []}
    target.pop(missing)
    result = {"ok": True, "verified": True, "saved": True,
              "source": {**preview["source"], "unchanged": True}, "target": target}

    with pytest.raises(ValueError, match="differs from the approved member"):
        verify_asset_copies(member, result)


def test_copy_verifier_includes_created_folder_meta_in_parent_commit_receipt(tmp_path):
    source = "Assets/Controllers/Source.controller"
    destination = "Assets/VRCForgeGenerated/Avatar/Materials/Copy.controller"
    folders = ["Assets/VRCForgeGenerated", "Assets/VRCForgeGenerated/Avatar",
               "Assets/VRCForgeGenerated/Avatar/Materials"]
    _create_folder_meta(tmp_path, folders)
    preview = _copy_row(source, destination)
    member = {"request": {"projectPath": str(tmp_path)}, "directories": folders,
              "outputs": {"assetCopy": [{"source": preview["source"],
                                          "target": {"assetPath": destination,
                                                     "folderCreation": preview["target"]["folderCreation"]}}]}}
    result = {
        "ok": True, "verified": True, "saved": True,
        "source": {**preview["source"], "unchanged": True},
        "target": {"assetPath": destination, "guid": "d" * 32,
                   "readbackVerified": True, "fileDigest": "e" * 64,
                   "fileIdentity": "1" * 64, "metaDigest": "f" * 64,
                   "metaIdentity": "2" * 64, "mainAssetType": preview["source"]["mainAssetType"],
                   "createNew": True, "createdFolders": folders},
    }

    receipt = verify_asset_copies(member, result)

    assert set(receipt["persistedFiles"]) == {
        destination, destination + ".meta", *(path + ".meta" for path in folders),
    }
    assert receipt["outputs"]["copies"][0]["createdFolders"] == folders

    (tmp_path / (folders[-1] + ".meta")).unlink()
    with pytest.raises(ValueError, match="folder .meta file lacks"):
        verify_asset_copies(member, result)


def test_single_preview_matches_one_prepared_plan_without_discarding_its_other_fields(tmp_path):
    from backend.approval.group_plan import _check_preview
    from backend.tools.contracts import AgentGatewayError

    task = {"sessionId": "s", "turnId": "t", "projectRoot": str(tmp_path)}
    plan = {"clipPath": "Assets/New.anim", "objectGlobalObjectIds": ["first"]}
    witness = {"sessionId": "s", "inputVersion": "t", "projectRoot": str(tmp_path),
               "writerRuntime": "writer", "arguments": {},
               "preview": {"ok": True, "preview": True, "plan": plan}}
    row = {"id": "edit", "planWitness": witness, "tool": "writer"}
    prepared = {"ok": True, "preview": True, "plans": [deepcopy(plan)]}
    member = {"request": {"projectPath": str(tmp_path)}, "preview": prepared}
    _check_preview(row, member, task)
    for changed in ({"plans": [plan, plan]}, {"plans": [{**plan, "objectGlobalObjectIds": ["other"]}]},
                    {"version": 2}, {"plan": plan}):
        with pytest.raises(AgentGatewayError, match="planRef"):
            _check_preview(row, {**member, "preview": {**prepared, **changed}}, task)


def test_wardrobe_reports_exact_clip_paths_and_refuses_unstaged_shared_effects(tmp_path):
    from backend.unity.batch_scope import build_scope

    path = "Assets/VRCForgeGenerated/Avatar/FX.controller"
    first = {"id": "first", "writes": [path], "reads": [], "directories": []}
    prepared = {"arguments": {"executionTarget": {"scene": {"assetPath": "Assets/Avatar.unity"}}}}
    preview = {"plans": [{
        "checkpointAssetPaths": [path, "Assets/A.anim", "Assets/New.anim", "Assets/Avatar.unity"],
        "clipPath": "Assets/New.anim",
        "fxControllerPath": path,
        "existingClipChanges": {"Assets/A.anim": {"Outfit": False}},
        "objectGlobalObjectIds": ["GlobalObjectId_V1-2-" + "a" * 32 + "-1-0"],
    }]}
    handler = SimpleNamespace(name="registered-wardrobe-handler")

    request = {"executionTarget": {"scene": {"assetPath": "Assets/Avatar.unity"}}}
    def prepare(*_):
        return deepcopy(prepared), deepcopy(preview)

    member = wardrobe(handler, request, prepare, [])

    assert member["reads"] == []
    assert member["writes"] == ["Assets/New.anim", path, "Assets/A.anim", "Assets/Avatar.unity"]
    assert member["scene"] == "Assets/Avatar.unity"
    with pytest.raises(ValueError, match="prior changes invalidate"):
        build_scope(tmp_path, [first, {**member, "id": "next"}])


def test_wardrobe_verifier_unwraps_registered_public_readback_and_binds_clip():
    clip_path = "Assets/VRCForgeGenerated/Avatar/Wardrobe/Outfit.anim"
    member = {"preview": {"plans": [{"clipPath": clip_path}]},
              "outputs": {"wardrobe": [{"clipPath": clip_path}]}}
    core = {"preview": False, "verified": True, "readbackVerified": True,
            "inMemoryReadback": True, "saved": False,
            "readback": {"clip": {"path": clip_path, "verified": True},
                         "scene": {"sceneSaved": False}}}
    public = {"ok": True, "readback": {"persisted": False, "inMemory": True, "data": core}}

    receipt = verify_wardrobe(member, public)

    assert receipt["verified"] is True
    assert receipt["readback"]["clip"]["path"] == clip_path
    core["readback"]["clip"]["path"] = "Assets/Other.anim"
    with pytest.raises(ValueError, match="differs from the approved plan"):
        verify_wardrobe(member, public)


def test_wardrobe_batch_rejects_unidentified_existing_menu_target_before_execution():
    request = {"projectPath": "<isolated-project>"}
    plan = {
        "checkpointAssetPaths": ["Assets/Avatar.unity", "Assets/FX.controller",
                                 "Assets/Menu.asset", "Assets/New.anim"],
        "clipPath": "Assets/New.anim", "fxControllerPath": "Assets/FX.controller",
        "menuAssetPath": "", "menuPath": "(existing wardrobe menu)", "addMenuToggle": True,
        "objectGlobalObjectIds": ["GlobalObjectId_V1-2-" + "a" * 32 + "-1-0"],
        "existingClipChanges": {},
    }
    handler = SimpleNamespace(name="registered-wardrobe-handler")

    with pytest.raises(ValueError, match="does not identify the exact menu asset"):
        wardrobe(handler, request, lambda *_: ({"arguments": request}, {"plans": [plan]}), [])


@pytest.mark.parametrize("other_producer", [False, True])
def test_shared_activation_bindings_match_only_the_reviewed_fresh_preview(other_producer):
    from backend.host import composition

    handler = composition.AGENT_GATEWAY.approval_transactions.registered_write_handler("vrcforge_add_wardrobe_outfit")
    base = {"fxControllerPath": "Assets/FX.controller", "fxLayerName": "Looks", "parameterName": "Look",
            "menuPath": "Assets/Owner.asset", "menuAssetPath": "", "addMenuToggle": True,
            "existingOutfitCount": 1, "offObjects": ["Original"]}

    def plan(name, value):
        clip = f"Assets/{name}.anim"
        return {**base, "value": value, "clipPath": clip, "onObjects": [name],
                "existingClipChanges": {"Assets/Original.anim": {name: False}},
                "checkpointAssetPaths": sorted([base["fxControllerPath"], base["menuPath"],
                                                "Assets/Original.anim", clip])}

    def prepare(_, args, __):
        return args, {"plans": [deepcopy(live)]}

    live = plan("First", 1)
    first = wardrobe(handler, {"value": 1}, prepare, [])
    if other_producer:
        # Another writer declared the same change to this controller under its own output name.
        first = {"tool": "state_author", "writes": first["writes"], "directories": [],
                 "assetEffects": {base["fxControllerPath"]: "addedStates"},
                 "outputs": {"addedStates": first["outputs"]["wardrobe"]}}
    live = plan("Next", 2)
    second = wardrobe(handler, {"value": 2}, prepare, [first])
    second["id"] = "second"
    assert second["persistence"] == "disk"
    assert "Assets/First.anim" in second["writes"]
    assert second["outputs"]["wardrobe"][0]["offObjects"] == ["First", "Original"]
    with pytest.raises(ValueError, match="reviewed effects"):
        handler.batch_rebind(second, handler, prepare, [], [first])
    live.update(existingOutfitCount=2, offObjects=["First", "Original"])
    live["checkpointAssetPaths"] = sorted([*live["checkpointAssetPaths"], "Assets/First.anim"])
    live["existingClipChanges"]["Assets/First.anim"] = {"Next": False}
    fresh = handler.batch_rebind(second, handler, prepare, [], [first])
    assert fresh["preview"]["plans"] == [live]
    live["existingClipChanges"]["Assets/First.anim"]["Next"] = True
    with pytest.raises(ValueError, match="reviewed effects"):
        handler.batch_rebind(second, handler, prepare, [], [first])


def test_latest_verified_metadata_is_used_without_replacing_the_rollback_baseline(tmp_path):
    from backend.unity.batch_scope import check_shared_versions
    from backend.unity.footprint import created_asset_hashes

    path = "Assets/Original.anim"
    meta = path + ".meta"
    (tmp_path / "Assets").mkdir()
    (tmp_path / path).write_text("before")
    (tmp_path / meta).write_text("original importer")
    original = created_asset_hashes(tmp_path, [path, meta])
    scope = {"project": str(tmp_path), "versions": dict(original)}
    receipts = []
    for name in ("first", "second"):
        (tmp_path / path).write_text(name)
        (tmp_path / meta).write_text("import settings from " + name)
        receipts.append({"id": name, "readback": {"persistedFiles": created_asset_hashes(tmp_path, [path, meta])}})
    member = {"id": "next", "reads": [path], "writes": [], "sharedAssets": {path: "second"}}
    check_shared_versions(member, receipts, scope)
    assert scope["versions"] == original
    (tmp_path / meta).write_text("external")
    with pytest.raises(ValueError, match="outside the reviewed steps"):
        check_shared_versions(member, receipts, scope)


def test_menu_owner_and_new_submenu_both_belong_to_the_checkpoint(tmp_path):
    owner, created = "Assets/Parent.asset", "Assets/New/Menu.asset"
    clip, controller = "Assets/New.anim", "Assets/FX.controller"
    (tmp_path / "Assets").mkdir()
    plan = {"menuPath": owner, "menuAssetPath": created, "addMenuToggle": True,
            "clipPath": clip, "fxControllerPath": controller,
            "checkpointAssetPaths": [owner, created, clip, controller]}
    member = wardrobe(None, {"projectPath": str(tmp_path)}, lambda *_: ({}, {"plans": [plan]}), [])
    assert set(member["writes"]) == {owner, created, clip, controller}
    assert member["directories"] == ["Assets/New"]
    receipt = {"ok": True, "preview": False, "verified": True, "readbackVerified": True,
               "saved": True, "inMemoryReadback": False, "persistedReadback": True,
               "readback": {"clip": {"path": clip, "verified": True, "fileDigest": "new", "metaDigest": "meta"},
                            "menu": {"assets": [{"path": owner, "fileDigest": "a"}]}}}
    with pytest.raises(ValueError, match="approved menu"):
        verify_wardrobe(member, receipt)
    receipt["readback"]["menu"]["assets"].append({"path": created, "fileDigest": "b"})
    assert verify_wardrobe(member, receipt)["persistedFiles"] == {
        clip: "new", clip + ".meta": "meta", owner: "a", created: "b"}


@pytest.mark.parametrize("fault", [None, "missing_digest", "missing_folder_meta"])
def test_registered_project_copy_group_creates_folder_then_copies_with_parent_checkpoint(
        supervised, monkeypatch, fault):
    import hashlib
    from dataclasses import replace
    from pathlib import Path

    from approved_unity_execution import current_approved_unity_execution
    from backend.host import composition
    from backend.unity import approved_writes, asset_previews
    from project_asset_copy import OPERATION, RESULT_SCHEMA, TOOL_NAME
    from tests.test_prepared_add_outfit_workflow import _mcp

    state = supervised
    owner, project = state["owner"], state["project"]
    copy_tool = "vrcforge_duplicate_project_asset"
    registered_copy = composition.AGENT_GATEWAY.approval_transactions.registered_write_handler(copy_tool)
    owner._ports.state.write_handlers[copy_tool] = replace(registered_copy)
    source_one, source_two = "Assets/Source/One.mat", "Assets/Source/Two.mat"
    destination_one = "Assets/VRCForgeGenerated/Batch/Nested/One.mat"
    destination_two = "Assets/VRCForgeGenerated/Batch/Nested/Two.mat"
    for path, guid, content in ((source_one, "a" * 32, "one"), (source_two, "b" * 32, "two")):
        asset(project, path, content)
        (project / (path + ".meta")).write_text(f"fileFormatVersion: 2\nguid: {guid}\n", encoding="utf-8")
    steps = [
        {"id": "folder_owner", "tool": copy_tool, "arguments": {
            "projectPath": str(project), "sourceAssetPath": source_one,
            "destinationAssetPath": destination_one,
        }},
        {"id": "folder_members", "tool": copy_tool, "arguments": {
            "projectPath": str(project), "copies": [
                {"sourceAssetPath": source_two, "destinationAssetPath": destination_two},
            ],
        }},
    ]
    set_members(state, steps)
    state["previewCalls"], state["copyCalls"] = [], []
    source_guids = {source_one: "a" * 32, source_two: "b" * 32}
    folder_guids = {}
    copy_guids = {destination_one: "c" * 32, destination_two: "d" * 32}

    def folder_chain(parent):
        paths, cursor = [], parent
        while cursor != "Assets":
            absolute = project.joinpath(*cursor.split("/"))
            if absolute.is_dir():
                break
            paths.insert(0, cursor)
            cursor = str(PurePosixPath(cursor).parent)
        return paths, cursor

    def one_preview(row):
        source, destination = row["sourceAssetPath"], row["destinationAssetPath"]
        parent = str(PurePosixPath(destination).parent)
        missing, ancestor = folder_chain(parent)
        generated_root = project / "Assets/VRCForgeGenerated"
        root_exists = generated_root.is_dir()
        root_guid = folder_guids.get("Assets/VRCForgeGenerated", "") if root_exists else ""
        target = {
            "assetPath": destination, "generatedRootPath": "Assets/VRCForgeGenerated",
            "generatedRootExists": root_exists, "generatedRootGuid": root_guid,
            "anchorFolderPath": "Assets", "anchorFolderGuid": "9" * 32,
            "parentFolderPath": parent,
            "parentFolderGuid": folder_guids.get(parent, "") if not missing else "",
            "assetExists": False, "metaExists": False, "createNew": True,
        }
        if missing:
            target["folderCreation"] = {
                "ancestorPath": ancestor,
                "ancestorGuid": ("9" * 32 if ancestor == "Assets" else folder_guids[ancestor]),
                "paths": missing,
            }
        return {
            "schema": RESULT_SCHEMA, "operation": OPERATION, "ok": True, "preview": True,
            "verified": True, "changed": False, "saved": False, "cleanupRequired": False,
            "mutationCount": 0,
            "source": {"assetPath": source, "guid": source_guids[source],
                       "mainAssetType": "UnityEngine.Material", "unchanged": True},
            "target": target,
        }

    def core_preview(_params, tool_name, arguments):
        assert tool_name == TOOL_NAME
        state["previewCalls"].append(deepcopy(arguments))
        if isinstance(arguments.get("copies"), list):
            rows = [one_preview(row) for row in arguments["copies"]]
            assert all(not row["target"].get("folderCreation") for row in rows)
            return {"schema": RESULT_SCHEMA, "operation": OPERATION, "batch": True, "ok": True,
                    "preview": True, "verified": True, "changed": False, "saved": False,
                    "cleanupRequired": False, "mutationCount": 0, "copies": rows}
        return one_preview(arguments)

    def persist_one(row, preview):
        destination = row["destinationAssetPath"]
        expected = preview["target"]
        created_folders = list((expected.get("folderCreation") or {}).get("paths") or [])
        for folder in created_folders:
            path = project.joinpath(*folder.split("/"))
            path.mkdir(parents=True, exist_ok=True)
            guid = format(len(folder_guids) + 10, "x").zfill(32)
            folder_guids[folder] = guid
            (project / (folder + ".meta")).write_text(f"fileFormatVersion: 2\nguid: {guid}\n", encoding="utf-8")
        destination_path = project.joinpath(*destination.split("/"))
        destination_path.parent.mkdir(parents=True, exist_ok=True)
        source_path = project.joinpath(*row["sourceAssetPath"].split("/"))
        destination_path.write_bytes(source_path.read_bytes())
        asset_guid = copy_guids[destination]
        meta_path = Path(str(destination_path) + ".meta")
        meta_path.write_text(f"fileFormatVersion: 2\nguid: {asset_guid}\n", encoding="utf-8")
        return {
            "ok": True, "schema": RESULT_SCHEMA, "operation": OPERATION, "preview": False,
            "verified": True, "changed": True, "saved": True, "cleanupRequired": False,
            "mutationCount": 1 + len(created_folders),
            "source": {"assetPath": row["sourceAssetPath"], "guid": source_guids[row["sourceAssetPath"]],
                       "mainAssetType": "UnityEngine.Material", "unchanged": True},
            "target": {
                "assetPath": destination, "guid": asset_guid, "fileDigest": hashlib.sha256(destination_path.read_bytes()).hexdigest(),
                "fileIdentity": hashlib.sha256((destination + asset_guid).encode()).hexdigest(),
                "metaDigest": hashlib.sha256(meta_path.read_bytes()).hexdigest(),
                "metaIdentity": hashlib.sha256((destination + ".meta" + asset_guid).encode()).hexdigest(),
                "generatedRootPath": "Assets/VRCForgeGenerated", "generatedRootCreated": not expected["generatedRootExists"],
                "mainAssetType": "UnityEngine.Material", "createNew": True, "readbackVerified": True,
                "createdFolders": created_folders,
            },
        }

    def invoke(settings, tool_name, arguments, **kwargs):
        assert tool_name == TOOL_NAME
        current_approved_unity_execution().claim(tool_name, arguments, project).complete()
        state["copyCalls"].append(deepcopy(arguments))
        if isinstance(arguments.get("copies"), list):
            previews = arguments["expectedCopies"]
            rows = [persist_one(row, {"target": preview["target"]})
                    for row, preview in zip(arguments["copies"], previews, strict=True)]
            return _mcp({"schema": RESULT_SCHEMA, "operation": OPERATION, "batch": True, "ok": True,
                         "preview": False, "verified": True, "changed": True, "saved": True,
                         "cleanupRequired": False, "mutationCount": len(rows), "copies": rows})
        row = {key: arguments[key] for key in ("sourceAssetPath", "destinationAssetPath")}
        preview = {"target": {"generatedRootExists": arguments["expectedGeneratedRootExists"],
                              "folderCreation": {"paths": arguments.get("expectedCreatedFolders", [])}
                              if arguments.get("expectedCreatedFolders") else None}}
        applied = persist_one(row, preview)
        if fault == "missing_digest":
            applied["target"].pop("metaDigest")
        elif fault == "missing_folder_meta":
            (project / "Assets/VRCForgeGenerated/Batch.meta").unlink()
        return _mcp(applied)

    monkeypatch.setattr(asset_previews, "_invoke_authoritative_unity_preview", core_preview)
    monkeypatch.setattr(approved_writes, "invoke_unity_mcp", invoke)
    monkeypatch.setattr(approved_writes, "load_dashboard_settings", lambda _: SimpleNamespace(unity_mcp_timeout_seconds=30))

    result = state["run"]()

    if fault:
        assert result["status"] == "unknown" and result["result"]["recoveryRequired"]
        assert len(state["copyCalls"]) == 1
        active, = owner._ports.checkpoint.active_apply_recoveries()
        assert active["transactionOperation"]["failure"]["failedStep"] == "folder_owner"
        assert (project / destination_one).is_file()
        assert not (project / destination_two).exists()
        return

    assert result["status"] == "done", str(result.get("error") or result)[:900]
    assert [call.get("destinationAssetPath") for call in state["copyCalls"][:1]] == [destination_one]
    assert [row["destinationAssetPath"] for row in state["copyCalls"][1]["copies"]] == [destination_two]
    assert state["copyCalls"][1]["expectedCopies"][0]["target"]["parentFolderGuid"] == folder_guids[
        "Assets/VRCForgeGenerated/Batch/Nested"]
    assert len(state["probes"]) >= 1
    assert not owner._ports.checkpoint.active_apply_recoveries()
    approval, = owner._ports.state.approvals.values()
    assert approval["checkpoint"]["transactionOperation"]["terminal"]
    assert result["result"]["persistedReadback"] is True
    assert result["result"]["readback"]["persisted"] is True
    rows = result["result"]["readback"]["members"]
    assert [row["id"] for row in rows] == ["folder_owner", "folder_members"]
    assert rows[0]["readback"]["persistedFiles"][destination_one + ".meta"]
    assert rows[1]["readback"]["persistedFiles"][destination_two + ".meta"]
    assert rows[0]["readback"]["persistedFiles"]["Assets/VRCForgeGenerated/Batch/Nested.meta"]
    assert rows[0]["readback"]["persistedFiles"]["Assets/VRCForgeGenerated/Batch.meta"]


def test_existing_parent_preserves_the_registered_batch_preview_and_sealed_request():
    source, target = "Assets/Source.mat", "Assets/VRCForgeGenerated/Existing/Output.mat"
    request = {"copies": [{"sourceAssetPath": source, "destinationAssetPath": target}]}
    prepared = {"arguments": {**request, "expectedCopies": [_copy_row(source, target, create=False)]}}
    calls = []

    def prepare(handler, args, _):
        calls.append(args)
        return prepared, {"copies": prepared["arguments"]["expectedCopies"]}

    member = asset_copies(None, request, prepare, [])
    assert calls == [request] and member["arguments"] == prepared and not member["deferred"]
