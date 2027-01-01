"""Composition facts supplied by the same registered Unity writers and previews."""
from backend.unity import scene


def _scene_edit(args, preview, scene_path, targets, outputs, reads=()):
    if not scene_path or not targets:
        raise ValueError("A uniquely identified object in a saved scene is required. Submit separately.")
    return {"arguments": args, "preview": preview, "scene": scene_path, "targets": targets,
            "reads": list(reads), "writes": [], "directories": [], "outputs": outputs, "persistence": "memory"}


def outfit(handler, arguments, prepare, staged):
    if not (arguments.get("assetPath") or arguments.get("asset_path") or arguments.get("guid")):
        raise ValueError("Select an exact prefab from search results before composing the installation.")
    args, preview = prepare(handler, arguments, None)
    plan = preview["plan"]
    calls = handler.approved_execution_plan_builder(args)
    if len(calls) != 1 or plan.get("setupOutfit") or plan.get("manageWardrobe"):
        raise ValueError("Additional setup or wardrobe work needs a separate preview and recovery boundary.")
    _, call = calls[0]
    path = call.get("expectedResultPath")
    asset = plan["asset"]
    if (not call.get("expectedParentGlobalObjectId") or not path or path != plan.get("outfitPath")
            or not asset.get("guid") or call.get("expectedPrefabGuid") != asset["guid"]
            or call.get("assetPath") != asset["assetPath"]):
        raise ValueError("The prefab, parent or destination identity was not verified.")
    return _scene_edit(args, preview, call["expectedScenePath"], [path],
                       {"gameObjectPath": path}, [asset["assetPath"]])


def verify_outfit(member, result):
    read = result.get("readback") or {}
    if (result.get("verified") is not True or result.get("readbackVerified") is not True
            or result.get("inMemoryReadback") is not True or result.get("sceneSaved") is not False
            or read.get("gameObjectPath") != member["outputs"]["gameObjectPath"]
            or read.get("scenePath") != member["scene"] or not read.get("globalObjectId")):
        raise ValueError("The created object was not independently read back under the approved parent.")
    return {**read, "outputs": {"globalObjectId": read["globalObjectId"]}}


def unpack(handler, arguments, prepare, staged):
    args, preview = prepare(handler, arguments, None)
    path = args["gameObjectPath"]
    return _scene_edit(args, preview, args["expectedScenePath"], [path], {"gameObjectPath": path},
                       [preview["prefabPath"]] if preview.get("prefabPath") else [])


def verify_unpack(member, result):
    args = member["arguments"]
    read = (result.get("readback") or {}).get("data") or {}
    if (result.get("verified") is not True or result.get("inMemoryReadback") is not True
            or result.get("previousGlobalObjectId") != args["expectedGlobalObjectId"]
            or result.get("prefabGuid") != args["expectedPrefabGuid"] or result.get("scenePath") != member["scene"]
            or read.get("gameObjectPath") != args["gameObjectPath"] or not read.get("globalObjectId")
            or read.get("unpacked") is not True or read.get("isPartOfAnyPrefab") is not False):
        raise ValueError("The unpacked object and prefab identity could not be verified.")
    return {**read, "outputs": {"globalObjectId": read["globalObjectId"]}}


def curves(handler, arguments, prepare, staged):
    args, preview = prepare(handler, arguments, None)
    if preview.get("checkpointBlockedByPlayMode") or preview.get("isPlayMode"):
        raise ValueError("Leave Play Mode separately before applying a persistent curve group.")
    files = args["previewClips"]
    paths = [item["clipPath"] for item in files]
    if not paths or any(not item.get("exists") or not item.get("assetGuid") for item in files):
        raise ValueError("Only existing, individually identified clips have a common recovery baseline.")
    return {"arguments": args, "preview": preview, "scene": "", "reads": paths, "writes": paths,
            "directories": [], "outputs": {"clipPaths": paths, "clipGuids": [item["assetGuid"] for item in files]}}


def verify_curves(member, result):
    read = result.get("readback") or {}
    rows = read.get("clips", [read])
    files = member["arguments"]["previewClips"]
    if (result.get("verified") is not True or result.get("persistedReadback") is not True
            or read.get("persisted") is not True or len(rows) != len(files)):
        raise ValueError("Not every clip has a verified persisted readback.")
    persisted = {}
    for row, planned in zip(rows, files, strict=True):
        if (row.get("assetGuid") != planned["assetGuid"] or row.get("clipPath") != planned["clipPath"]
                or not row.get("fileDigest") or not row.get("curves")):
            raise ValueError("The persisted clip path, identity, curves or file version is missing or different.")
        persisted[planned["clipPath"]] = row["fileDigest"]
    return {"persisted": True, "persistedFiles": persisted, "clips": rows}


def save_scene(handler, arguments, prepare, staged):
    args, preview = prepare(handler, arguments, None)
    call = args["arguments"]
    path = call["scenePath"]
    if (call["action"] != "save" or not path or not call.get("expectedSceneGuid") or call.get("saveProjectAssets")
            or call.get("targetAssetGuids") or preview.get("assetsToSave")):
        raise ValueError("Only an explicit save of this scene is composable. Save other assets separately.")
    edits = [row["id"] for row in staged if row.get("scene") == path]
    if edits:
        envelopes = (arguments, arguments.get("arguments"), arguments.get("params"))
        if any(isinstance(item, dict) and "expectedSceneClean" in item for item in envelopes):
            raise ValueError("The requested scene precondition cannot follow the earlier edit. Submit separately.")
        call["expectedSceneClean"] = False
        preview = {**preview, "afterGroupSceneEdits": True,
                   "applyBinding": {**preview.get("applyBinding", {}), "expectedSceneClean": False}}
    return {"arguments": args, "preview": preview, "scene": path, "reads": [], "writes": [path], "dependsOn": edits,
            "directories": [], "outputs": {"scenePath": path}, "saveScene": True, "fullProtection": True}


def verify_scene(member, result):
    read = result.get("readback") or {}
    call = member["arguments"]["arguments"]
    if (result.get("verified") is not True or read.get("sceneVerified") is not True
            or read.get("path") != member["scene"] or read.get("guid") != call["expectedSceneGuid"]
            or read.get("savedAssets") != [] or read.get("assetSaveErrors")
            or (read.get("scene") or {}).get("dirty") is not False
            or not (read.get("sceneSaved") is True or (
                call.get("expectedSceneClean") is True and result.get("cleanNoChange") is True))):
        raise ValueError("Scene persistence, selected identity or unchanged asset save scope was not verified.")
    return {"scenePath": member["scene"], "sceneGuid": read["guid"], "sceneSaved": read["sceneSaved"],
            "remainingDirtyAssetCount": read.get("remainingDirtyAssetCount"), "savedAssets": []}


def blendshapes(handler, arguments, prepare, staged):
    if arguments.get("verifyInPlayMode"):
        raise ValueError("A Play Mode trial needs a separate runtime operation and observation.")
    args, preview = prepare(handler, arguments, None)
    (_, call), = handler.approved_execution_plan_builder(args)
    adjustments = call["adjustments"]
    targets, scenes, identities = [], set(), {}
    for row in adjustments:
        path = row["rendererPath"]
        if path not in identities:
            owner = scene.get_gameobject_sync({"projectPath": args["projectPath"], "gameObjectPath": path})
            if (owner.get("ok") is not True or owner.get("hierarchyPathCount") != 1
                    or owner.get("gameObjectPath") != path or not owner.get("globalObjectId")):
                raise ValueError("No unique persistent renderer target. Preview the selection separately.")
            identities[path] = owner["globalObjectId"]
            scenes.add(owner["scenePath"])
        targets.append(path + "/" + row["blendshapeName"])
    if len(scenes) != 1 or preview.get("skippedAdjustments"):
        raise ValueError("A group requires one scene and every requested adjustment.")
    return _scene_edit(args, {**preview, "identities": identities, "adjustments": adjustments},
                       scenes.pop(), targets, {"avatarPath": call["avatarPath"]})


def verify_blendshapes(member, result):
    expected = member["preview"]["adjustments"]
    rows = result.get("verifiedChanges") or []
    if (result.get("ok") is not True or result.get("appliedAdjustments") != expected or len(rows) != len(expected)
            or any(row.get("verified") is not True or row.get("rendererPath") != source["rendererPath"]
                   or row.get("blendshapeName") != source["blendshapeName"]
                   for row, source in zip(rows, expected))):
        raise ValueError("Not all prepared renderer adjustments were read back.")
    return {"verifiedChanges": rows}


def material_slot(handler, arguments, prepare, staged):
    args, preview = prepare(handler, arguments, None)
    call = args["arguments"]
    if not call.get("rendererComponentId") or not preview.get("changed"):
        raise ValueError("Select one changed renderer material slot or use the dedicated slot operation.")
    return _scene_edit(args, preview, call["expectedScenePath"], [call["rendererPath"]],
                       {"rendererComponentId": call["rendererComponentId"]}, [call["newMaterialAssetPath"]])


def verify_slot(member, result):
    data = result.get("result", {}).get("payload", {}).get("data", result)
    call = member["arguments"]["arguments"]
    if (data.get("inMemoryReadback") is not True or data.get("readbackVerified") is not True
            or data.get("rendererComponentId") != call["rendererComponentId"]
            or data.get("newMaterialAssetPath") != call["newMaterialAssetPath"]
            or data.get("slotIndex") != call["slotIndex"]):
        raise ValueError("The renderer's selected material slot was not verified.")
    return {"rendererComponentId": data["rendererComponentId"], "slotIndex": data["slotIndex"],
            "materialAssetPath": data["newMaterialAssetPath"]}
