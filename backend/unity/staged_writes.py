"""Prepare exact facts for sequential supervised Unity write members."""
from __future__ import annotations

from copy import deepcopy
from itertools import zip_longest
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from backend.unity.footprint import created_asset_hashes
from backend.unity.import_readback import import_meta_guid


def _dict(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} is missing or malformed.")
    return value


def _path(value: Any, label: str) -> str:
    if (not isinstance(value, str) or not value.startswith("Assets/") or "\\" in value
            or value != PurePosixPath(value).as_posix()
            or any(part in {"", ".", ".."} for part in value.split("/"))):
        raise ValueError(f"{label} is not a canonical Assets path.")
    return value


def _prepare(handler: Any, arguments: dict[str, Any], prepare: Callable) -> tuple[dict[str, Any], dict[str, Any]]:
    prepared, preview = prepare(handler, arguments, None)
    if not isinstance(preview, dict):
        raise ValueError("The registered preparer did not return a complete preview.")
    return prepared, preview


def _prior_facts(staged_members: list[dict[str, Any]]) -> tuple[set[str], set[str]]:
    directories: set[str] = set()
    writes: set[str] = set()
    for member in staged_members:
        if not isinstance(member, dict):
            raise ValueError("A staged member is malformed.")
        directories.update(_path(path, "Staged directory") for path in member.get("directories", []))
        writes.update(_path(path, "Staged write") for path in member.get("writes", []))
    return directories, writes


def _raw_copy_rows(request: dict[str, Any]) -> list[dict[str, Any]] | None:
    nested = request.get("arguments")
    copies = nested.get("copies") if isinstance(nested, dict) else request.get("copies")
    return copies if isinstance(copies, list) else None


def _copy_request(request: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
    nested = request.get("arguments")
    if isinstance(nested, dict) and isinstance(nested.get("copies"), list):
        result = deepcopy(request)
        result["arguments"] = deepcopy(row)
        return result
    result = deepcopy(request)
    result.pop("copies", None)
    result.pop("sourceAssetPath", None)
    result.pop("destinationAssetPath", None)
    result.update(deepcopy(row))
    return result


def _copy_pairs(prepared: dict[str, Any], preview: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    canonical = _dict(prepared.get("arguments"), "Prepared copy arguments")
    if isinstance(canonical.get("copies"), list):
        rows, evidence = canonical["copies"], preview.get("copies")
        if not isinstance(evidence, list) or len(rows) != len(evidence):
            raise ValueError("Copy preview row count differs from the prepared batch.")
        return [(_dict(row, "Prepared copy row"), _dict(item, "Copy preview row"))
                for row, item in zip(rows, evidence, strict=True)]
    return [(canonical, preview)]


def _copy_member(handler: Any, request: dict[str, Any], prepared: dict[str, Any],
                 preview: dict[str, Any], pairs: list[tuple[dict[str, Any], dict[str, Any]]],
                 staged_members: list[dict[str, Any]], *, deferred: bool = False) -> dict[str, Any]:
    prior_directories, prior_writes = _prior_facts(staged_members)
    reads: list[str] = []
    writes: list[str] = []
    directories: list[str] = []
    facts: list[dict[str, Any]] = []
    depends = False
    for row, item in pairs:
        source = _path(row.get("sourceAssetPath"), "Copy source")
        destination = _path(row.get("destinationAssetPath"), "Copy destination")
        source_preview = _dict(item.get("source"), "Copy source identity")
        target = _dict(item.get("target"), "Copy target identity")
        if (source_preview.get("assetPath") != source or not source_preview.get("guid")
                or not source_preview.get("mainAssetType") or target.get("assetPath") != destination
                or target.get("assetExists") is not False or target.get("metaExists") is not False
                or target.get("createNew") is not True):
            raise ValueError("Copy preview lacks exact source identity or create-new destination evidence.")
        parent = _path(target.get("parentFolderPath"), "Copy destination parent")
        creation = target.get("folderCreation")
        missing: list[str] = []
        if creation is not None:
            paths = _dict(creation, "Folder creation preview").get("paths")
            if not isinstance(paths, list) or not paths:
                raise ValueError("Folder creation preview lacks exact paths.")
            missing = [_path(path, "Created folder") for path in paths]
        elif target.get("generatedRootExists") is False:
            missing = [_path(target.get("generatedRootPath"), "Created asset root")]
            creation = {"paths": missing}
        earlier = prior_directories.intersection(missing)
        if earlier and earlier != set(missing):
            raise ValueError("A copy depends on only part of an earlier folder creation.")
        if earlier:
            depends = True
        elif parent in prior_directories or deferred:
            raise ValueError("The copy preview does not match the planned parent creation. Preview separately.")
        else:
            directories.extend(missing)
        reads.append(source)
        writes.append(destination)
        facts.append({
            "source": {"assetPath": source, "guid": source_preview["guid"],
                       "mainAssetType": source_preview["mainAssetType"]},
            "target": {"assetPath": destination, "parentFolderPath": parent,
                       "parentFolderGuid": target.get("parentFolderGuid", ""),
                       "folderCreation": deepcopy(creation)},
        })
    if len(set(writes)) != len(writes) or set(writes) & prior_writes or set(reads) & prior_writes:
        raise ValueError("A staged copy source or destination overlaps an earlier write.")
    return {
        "request": request,
        "arguments": prepared,
        "preview": preview,
        "reads": list(dict.fromkeys(reads)),
        "writes": list(dict.fromkeys(writes)),
        "sideEffects": [],
        "directories": list(dict.fromkeys(directories)),
        "scene": "",
        "targets": list(dict.fromkeys(writes)),
        "outputs": {"assetCopy": facts},
        "assetEffects": {path: "assetCopy" for path in writes},
        "deferred": depends,
        "dependsOn": [m["id"] for m in staged_members if m.get("id") and
                      any(row["target"]["parentFolderPath"] in m["directories"] for row in facts)],
    }


def asset_copies(handler: Any, arguments: dict[str, Any], prepare: Callable,
                 staged_members: list[dict[str, Any]]) -> dict[str, Any]:
    """Preview each copy row independently so missing shared folders can be staged."""
    raw_rows = _raw_copy_rows(arguments)
    prior_dirs = {path for member in staged_members for path in member["directories"]}
    parents = {str(PurePosixPath(_path(row.get("destinationAssetPath"), "Copy destination")).parent)
               for row in raw_rows or []}
    if not prior_dirs.intersection(parents):
        prepared, preview = _prepare(handler, arguments, prepare)
        return _copy_member(handler, arguments, prepared, preview,
                            _copy_pairs(prepared, preview), staged_members)
    if not parents <= prior_dirs:
        raise ValueError("A staged copy batch needs one known parent scope. Preview the other destinations separately.")
    prepared_rows: list[dict[str, Any]] = []
    previews: list[dict[str, Any]] = []
    pairs = []
    for raw_row in raw_rows:
        row = _dict(raw_row, "Requested copy row")
        prepared, preview = _prepare(handler, _copy_request(arguments, row), prepare)
        row_pairs = _copy_pairs(prepared, preview)
        if len(row_pairs) != 1:
            raise ValueError("A row preview returned multiple copy effects.")
        prepared_rows.append(prepared)
        previews.append(preview)
        pairs.extend(row_pairs)
    return _copy_member(
        handler, arguments, {"preparedRows": prepared_rows},
        {"copies": previews, "deferredCopies": True}, pairs, staged_members, deferred=True,
    )


def rebind_assets(member, handler, prepare, prior_receipts, staged_members):
    """Refresh the original request, accepting only the effects shown in the group review."""
    fresh = handler.batch_member(handler, deepcopy(member["request"]), prepare, [])
    for key in ("scene", "targets", "persistence", "outputs", "fullProtection"):
        if fresh.get(key) != member.get(key):
            raise ValueError(f"{member['id']}: the refreshed {key} changed outside the reviewed effects.")
    for key in ("reads", "writes", "directories"):
        if not set(fresh[key]) <= set(member[key]):
            raise ValueError(f"{member['id']}: the refreshed {key} exceed the reviewed scope.")
    return fresh


def asset_effects(staged_members, path):
    """Read the declared effect output for this asset, independent of the producing writer."""
    for member in staged_members:
        output = member.get("assetEffects", {}).get(path)
        if output and path in member["writes"]:
            yield from member["outputs"][output]


def _binding_effects(plan, arguments, staged_members):
    """Describe the missing activation curves after previously declared clip additions."""
    additions = [change for change in asset_effects(staged_members, plan.get("fxControllerPath"))
                 if (change.get("fxLayerName"), change.get("parameterName")) == (plan["fxLayerName"], plan["parameterName"])]
    if not additions:
        return plan
    effects = deepcopy(plan)
    patches = effects.get("existingClipChanges") or {}
    paths = set(plan["checkpointAssetPaths"])
    for added in additions:
        if added["value"] == plan["value"] or added["clipPath"] == plan["clipPath"]:
            raise ValueError("An earlier step already selected the same value or output clip.")
        effects["existingOutfitCount"] += 1
        if not (arguments.get("offObjectPaths") or arguments.get("off_object_paths")):
            effects["offObjects"] = sorted((set(effects["offObjects"]) | set(added["onObjects"]))
                                           - set(plan["onObjects"]))
        for path, bindings in added["existingClipChanges"].items():
            if path in patches:
                for binding in bindings:
                    patches[path].pop(binding, None)
                if not patches[path]:
                    del patches[path]
                    paths.discard(path)
        missing = set(plan["onObjects"]) - set(added["onObjects"]) - set(added["offObjects"])
        if missing:
            patches[added["clipPath"]] = dict.fromkeys(sorted(missing), False)
            paths.add(added["clipPath"])
    effects["existingClipChanges"] = patches
    effects["checkpointAssetPaths"] = sorted(paths)
    return effects


def binding_plan(*, menuPathDisplay=None, warnings=None, **effects):
    """Project the wardrobe writer's public preview to its binding facts.

    Menu placement is in the asset paths, toggle and overflow decision. Write
    defaults, uneditable states and skipped clips already describe their risks.
    Without the missing baseline paths the warning text is still evidence.
    Keep all other fields, including new effects from the writer.
    """
    if warnings is not None and not isinstance(effects.get("missingSceneBaselinePaths"), list):
        effects["warnings"] = warnings
    return effects


def wardrobe(handler: Any, arguments: dict[str, Any], prepare: Callable,
             staged_members: list[dict[str, Any]]) -> dict[str, Any]:
    """Report exact wardrobe mutations, protected inputs and shared clip changes."""
    prepared, preview = _prepare(handler, arguments, prepare)
    plans = preview.get("plans")
    if not isinstance(plans, list) or len(plans) != 1:
        raise ValueError("Each member needs one exact wardrobe preview. Submit compound workflows separately.")
    prior_directories, _ = _prior_facts(staged_members)
    writes: list[str] = []
    checkpoint_files: list[str] = []
    plan_facts: list[dict[str, Any]] = []
    targets: list[str] = []
    scene_paths: set[str] = set()
    for plan_raw in plans:
        plan = _binding_effects(_dict(plan_raw, "Wardrobe Core plan"), arguments, staged_members)
        protected = plan.get("checkpointAssetPaths")
        if not isinstance(protected, list) or not protected:
            raise ValueError("Wardrobe plan lacks exact checkpointAssetPaths.")
        protected_paths = [_path(path, "Wardrobe checkpoint path") for path in protected]
        scene_paths.update(path for path in protected_paths if path.endswith(".unity"))
        actual_writes: list[str] = []
        for key in ("clipPath", "fxControllerPath", "menuAssetPath"):
            path = plan.get(key)
            if isinstance(path, str) and path.startswith("Assets/"):
                actual_writes.append(_path(path, "Wardrobe output path"))
        changes = plan.get("existingClipChanges") or {}
        if isinstance(changes, dict):
            actual_writes.extend(_path(path, "Wardrobe existing clip change") for path in changes)
        elif isinstance(changes, list):
            for row in changes:
                row = _dict(row, "Wardrobe clip change")
                path = row.get("assetPath") or row.get("clipPath")
                if path:
                    actual_writes.append(_path(path, "Wardrobe existing clip change"))
        else:
            raise ValueError("Wardrobe existingClipChanges is malformed.")
        if plan.get("addMenuToggle") is True:
            menu_path = plan.get("menuPath")
            if not isinstance(menu_path, str) or not menu_path.startswith("Assets/"):
                raise ValueError("Wardrobe preview does not identify the exact menu asset to mutate. Submit it separately.")
            actual_writes.append(_path(menu_path, "Wardrobe menu write"))
        if not set(actual_writes) <= set(protected_paths):
            raise ValueError("Wardrobe mutations exceed the Core checkpointAssetPaths.")
        writes.extend(actual_writes)
        checkpoint_files.extend(protected_paths)
        targets.extend(item for item in plan.get("objectGlobalObjectIds", [])
                       if isinstance(item, str) and item)
        plan_facts.append({**binding_plan(**plan), "writes": sorted(set(actual_writes))})
    if len(scene_paths) > 1:
        raise ValueError("Wardrobe preview spans multiple scenes. Submit it separately.")
    scene = next(iter(scene_paths), "")
    if scene and (not targets or any(not value.startswith("GlobalObjectId_V1-") for value in targets)):
        raise ValueError("Wardrobe scene writes lack stable object identities. Submit it separately.")
    selected_scene = None
    execution_target = arguments.get("executionTarget")
    if isinstance(execution_target, dict) and isinstance(execution_target.get("scene"), dict):
        selected_scene = execution_target["scene"].get("assetPath")
        if selected_scene and scene and _path(selected_scene, "Wardrobe selected scene") != scene:
            raise ValueError("Wardrobe preview and selected scene identities differ.")
    if scene:
        writes.append(scene)
    references = []
    reference_scene = scene or selected_scene
    for effect in plan_facts:
        paths = effect.get("onObjects") or []
        owner = effect.get("avatarPath")
        for relative, identity in zip_longest(paths, effect.get("objectGlobalObjectIds") or []):
            path = f"{owner}/{relative}" if owner and relative else ""
            references.append({"globalObjectId": identity, "path": path, "scene": reference_scene})
        if owner:
            references.extend({"globalObjectId": None, "path": f"{owner}/{path}", "scene": reference_scene}
                              for path in effect.get("offObjects") or [])
    if set(writes) & prior_directories:
        raise ValueError("Wardrobe output collides with an earlier created directory.")
    writes = list(dict.fromkeys(writes))
    checkpoint_files = list(dict.fromkeys(checkpoint_files))
    side_effects = [path for path in checkpoint_files if path.endswith(".meta")]
    reads = list(dict.fromkeys(path for path in checkpoint_files if path not in writes and not path.endswith(".meta")))
    directories = set()
    root = Path(arguments.get("projectPath") or "")
    if root.is_absolute():
        for path in writes:
            for parent in PurePosixPath(path).parents:
                if parent.as_posix() == "Assets" or (root / parent).exists():
                    break
                directories.add(parent.as_posix())
    return {
        "request": deepcopy(arguments),
        "arguments": prepared,
        "preview": deepcopy(preview),
        "reads": reads,
        "writes": writes,
        "sideEffects": side_effects,
        "directories": sorted(directories - prior_directories),
        "scene": scene,
        "targets": list(dict.fromkeys(targets)),
        "retainedObjects": references,
        "outputs": {"wardrobe": plan_facts},
        "assetEffects": {p["fxControllerPath"]: "wardrobe" for p in plan_facts if p.get("fxControllerPath")},
        "persistence": "memory" if scene else "disk",
        "fullProtection": any(plan.get("saveCallbacksMayAffectOtherAssets") is True for plan in plans),
    }


def verify_asset_copies(member: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """Verify persisted copy identities and return verified folder outputs."""
    receipt = _copy_result_payload(_dict(result, "Asset copy receipt"))
    rows = receipt.get("copies") if isinstance(receipt.get("copies"), list) else [receipt]
    expected = member.get("outputs", {}).get("assetCopy", [])
    if len(rows) != len(expected):
        raise ValueError("Asset copy receipt lacks complete persisted readback.")
    verified = []
    created_directories: set[str] = set()
    for actual, planned in zip(rows, expected, strict=True):
        actual = _dict(actual, "Asset copy result row")
        if not isinstance(actual.get("source"), dict) or not isinstance(actual.get("target"), dict):
            before = actual.get("before")
            after = actual.get("after")
            if isinstance(before, dict) and isinstance(before.get("source"), dict) and isinstance(after, dict):
                actual = {**actual, "source": before["source"], "target": after}
        target = _dict(actual.get("target"), "Asset copy target readback")
        source = _dict(actual.get("source"), "Asset copy source readback")
        if (actual.get("verified") is not True or target.get("readbackVerified") is not True
                or source.get("unchanged") is not True
                or target.get("assetPath") != planned["target"]["assetPath"]
                or source.get("assetPath") != planned["source"]["assetPath"]
                or source.get("guid") != planned["source"]["guid"]
                or target.get("guid") == source.get("guid")
                or not target.get("guid") or not target.get("fileDigest") or not target.get("metaDigest")):
            raise ValueError("Asset copy persisted identity differs from the approved member.")
        persisted = {target["assetPath"]: target["fileDigest"],
                     target["assetPath"] + ".meta": target["metaDigest"]}
        created_folders = actual.get("target", {}).get("createdFolders") or []
        planned_folders = (planned.get("target", {}).get("folderCreation") or {}).get("paths") or []
        if created_folders != planned_folders:
            raise ValueError("Created folder readback differs from the approved member.")
        created_directories.update(created_folders)
        verified.append({
            "assetPath": target["assetPath"], "guid": target["guid"],
            "createdFolders": list(created_folders),
            "persistedFiles": persisted,
        })
    if created_directories != set(member.get("directories", [])):
        raise ValueError("Created directory readback differs from the approved group footprint.")
    files = {path: digest for row in verified for path, digest in row["persistedFiles"].items()}
    if created_directories:
        request = member.get("request")
        project_root = Path(request.get("projectPath") or "") if isinstance(request, dict) else Path()
        folder_meta = created_asset_hashes(project_root, [path + ".meta" for path in sorted(created_directories)])
        if not all(folder_meta.values()):
            raise ValueError("A newly created folder .meta file lacks a persisted readback digest.")
        files.update(folder_meta)
    return {"verified": True, "persistedFiles": files, "outputs": {"copies": verified},
            "assetGuids": {row["assetPath"]: row["guid"] for row in verified}}


def _copy_result_payload(result: dict[str, Any]) -> dict[str, Any]:
    """Unwrap the public write receipt and its validated Core readback data."""
    candidates = [result]
    readback = result.get("readback")
    transport = result.get("result")
    payload = transport.get("payload") if isinstance(transport, dict) else None
    if isinstance(readback, dict):
        candidates.append(readback)
        if isinstance(readback.get("data"), dict):
            candidates.append(readback["data"])
    if isinstance(payload, dict):
        candidates.append(payload)
        if isinstance(payload.get("data"), dict):
            candidates.append(payload["data"])
    for item in candidates:
        if (isinstance(item.get("copies"), list) or ("before" in item and "after" in item)
                or (isinstance(item.get("source"), dict) and isinstance(item.get("target"), dict))):
            if item.get("ok") is not True or item.get("verified") is not True or item.get("saved") is not True:
                raise ValueError("Asset copy Core readback is not verified and persisted.")
            return item
    raise ValueError("Asset copy receipt has no validated Core readback payload.")


def verify_wardrobe(member: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """Require the registered handler's exact public receipt and Core readback."""
    public = _dict(result, "Wardrobe write receipt")
    receipt = public
    nested = public.get("readback")
    if isinstance(nested, dict) and isinstance(nested.get("data"), dict):
        receipt = nested["data"]
    readback = receipt.get("readback")
    in_memory = member.get("persistence", "memory") == "memory"
    if (public.get("ok") is False or receipt.get("preview") is not False
            or receipt.get("verified") is not True or receipt.get("readbackVerified") is not True
            or receipt.get("inMemoryReadback") is not in_memory or receipt.get("saved") is not (not in_memory)
            or (not in_memory and receipt.get("persistedReadback") is not True)
            or not isinstance(readback, dict)):
        raise ValueError("Wardrobe write lacks its independent readback.")
    plans = member.get("outputs", {}).get("wardrobe", [])
    if len(plans) != 1:
        raise ValueError("Wardrobe readback cannot be bound to one exact prepared plan.")
    plan = plans[0]
    clip = readback.get("clip")
    if not isinstance(clip, dict) or clip.get("path") != plan.get("clipPath") or clip.get("verified") is not True:
        raise ValueError("Wardrobe clip path or persisted readback differs from the approved plan.")
    persisted = {}
    assets = [clip, *readback.get("existingClips", [])]
    for field in ("controller", "menu"):
        assets.extend((readback.get(field) or {}).get("assets", []))
    for item in assets:
        if item.get("fileDigest"):
            persisted[item["path"]] = item["fileDigest"]
        if item.get("metaDigest"):
            persisted[item["path"] + ".meta"] = item["metaDigest"]
    if plan.get("addMenuToggle") and (plan.get("menuAssetPath") or plan["menuPath"]) not in persisted:
        raise ValueError("The approved menu was not verified on disk.")
    return {"verified": True, "readback": deepcopy(readback), "persistedFiles": persisted}


def rebind_copies(member: dict[str, Any], handler: Any, prepare: Callable,
                  prior_receipts: list[dict[str, Any]],
                  staged_members: list[dict[str, Any]]) -> dict[str, Any]:
    """Rebind a copy batch once its approved parent directories exist."""
    created = set()
    for receipt in prior_receipts:
        copies = (receipt.get("outputs") or {}).get("copies", [])
        for row in copies:
            if isinstance(row, dict):
                created.update(_path(path, "Verified created directory") for path in row.get("createdFolders", []))
    if not member.get("deferred") or not created:
        raise ValueError("The copy member lacks a verified created-directory predecessor.")
    folder_guids = _read_created_folder_guids(member, created)
    prepared, preview = _prepare(handler, member.get("request"), prepare)
    pairs = _copy_pairs(prepared, preview)
    fresh = _copy_member(handler, member["request"], prepared, preview, pairs, [])
    old_rows = member["outputs"]["assetCopy"]
    new_rows = fresh["outputs"]["assetCopy"]
    if len(old_rows) != len(new_rows):
        raise ValueError("Reprepared copy count differs from the approved batch.")
    for old, new in zip(old_rows, new_rows, strict=True):
        if (old["source"] != new["source"]
                or old["target"]["assetPath"] != new["target"]["assetPath"]
                or old["target"]["parentFolderPath"] != new["target"]["parentFolderPath"]
                or new["target"]["folderCreation"] is not None
                or old["target"]["folderCreation"] is None
                or not set(old["target"]["folderCreation"]["paths"]) <= created
                or new["target"]["parentFolderPath"] not in created
                or new["target"]["parentFolderGuid"] != folder_guids.get(new["target"]["parentFolderPath"])):
            raise ValueError("Reprepared copy changed identity or exceeded the approved directory plan.")
    return fresh


def _read_created_folder_guids(member: dict[str, Any], created: set[str]) -> dict[str, str]:
    request = member.get("request")
    root_text = request.get("projectPath") if isinstance(request, dict) else None
    if not isinstance(root_text, str) or not root_text.strip():
        raise ValueError("The created-folder project root is unavailable for exact .meta readback.")
    root = Path(root_text).resolve(strict=True)
    found = {}
    for path in created:
        folder = root / path
        meta = root / (path + ".meta")
        if (not folder.is_dir() or not meta.is_file()
                or not all(p.resolve().is_relative_to(root / "Assets") for p in (folder, meta))):
            raise ValueError(f"Created folder .meta readback is unavailable: {path}")
        guid = import_meta_guid(meta.read_bytes())
        if not guid:
            raise ValueError(f"Created folder .meta has no exact GUID: {path}")
        found[path] = guid
    return found
