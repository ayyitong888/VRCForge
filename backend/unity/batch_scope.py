"""First-touch disk and editor evidence for a supervised write group."""
import re
from pathlib import Path

from backend.unity import checkpoint_io
from backend.unity.footprint import created_asset_hashes, validate_asset_footprint
from backend.unity.package_inventory import UNITY_IMPORT_CODE_PAYLOAD_SUFFIXES


def _files(assets):
    return sorted({p + suffix for p in assets for suffix in ("", ".meta")})


def check_shared_versions(member, receipts, scope):
    """The latest verified writer owns each new version. Keep the original rollback baseline intact."""
    witnessed = {r["id"]: r["readback"].get("persistedFiles", {}) for r in receipts}
    paths = _files((set(member["reads"]) | set(member["writes"])) - {member.get("scene")})
    expected = {path: scope["versions"].get(path) for path in paths}
    for path, source in member["sharedAssets"].items():
        version = witnessed.get(source, {}).get(path)
        if not version:
            raise ValueError(f"{source}: no verified version of shared asset {path}.")
        expected[path] = version
        meta = path + ".meta"
        # Content-only writes may leave a previously verified importer version intact.
        expected[meta] = next((files[meta] for files in reversed(witnessed.values()) if files.get(meta)), expected[meta])
        if not expected[meta]:
            raise ValueError(f"{source}: no verified identity for shared asset {path}.")
    actual = created_asset_hashes(Path(scope["project"]), paths)
    for path in paths:
        if actual[path] != expected[path]:
            raise ValueError(f"{member['id']}: asset changed outside the reviewed steps: {path}.")


def _footprint(root, paths, directories):
    existing, absent = [], []
    for path in paths:
        (existing if (root / path).is_file() else absent).append(path)
    scope = {"schema": "vrcforge.asset_checkpoint_footprint.v1", "archiveFiles": existing,
             "archiveAbsentFiles": absent, "archiveAbsentDirectories": directories}
    validate_asset_footprint(root, {**scope, "assetFootprint": scope}, preparing=True)
    return scope


def editor_baseline(root, paths, scene):
    """Ask the existing non-saving checkpoint probe. Never invoke scene persistence."""
    report = checkpoint_io.prepare_unity_checkpoint_sync(root, checkpoint_files=paths)
    if (report.get("ok") is not True or report.get("saved") is not False
            or report.get("mutationStarted") is not False or report.get("blockingDirtyAssetPaths")):
        raise ValueError(report.get("error") or "No non-saving, clean checkpoint baseline for these assets.")
    if scene and (report.get("activeScenePath") != scene or scene not in report.get("scenes", [])
                  or not isinstance(report.get("dirtyScenePaths"), list) or scene in report["dirtyScenePaths"]
                  or report.get("unsavedScenes") != []):
        raise ValueError("The active scene is unsaved, dirty or changed. No durable rollback baseline. "
                         "Leave it untouched and decide on a separate explicit save before proposing the group.")
    if not report.get("coreInstanceId"):
        raise ValueError("The editor session could not be observed.")
    return report


def _scene_objects(member, field):
    """One member's relative bindings share the scene of its previewed objects, even on disk."""
    items = member.get(field)
    if not items:
        return
    target = member["arguments"].get("executionTarget") or {}
    selected = target.get("scene") or {}
    editor = (target.get("editor") or {}).get("coreInstanceId")
    guids = set()
    for item in items:
        match = re.fullmatch(r"GlobalObjectId_V1-2-([0-9a-fA-F]{32})-[0-9]+-[0-9]+", item.get("globalObjectId") or "")
        if match:
            guids.add(match[1].lower())
    if re.fullmatch(r"[0-9a-fA-F]{32}", selected.get("guid") or ""):
        guids.add(selected["guid"].lower())
    guids.discard("0" * 32)
    for item in items:
        yield {**item, "sceneGuids": guids, "editor": editor, "source": member["id"]}


def _overlaps_removal(removed, reference):
    same_id = removed["globalObjectId"] and removed["globalObjectId"] == reference["globalObjectId"]
    path = removed["path"]
    if not same_id and reference["path"] != path and not reference["path"].startswith(path + "/"):
        return False
    # A path can be reused, and animation bindings still depend on that path.
    # Conflicting identities do not prove either a shared object or independent edits.
    scene_matches = {removed[key] == reference[key] for key in ("scene", "sceneGuids")
                     if removed[key] and reference[key]}
    other_editor = removed["editor"] and reference["editor"] and removed["editor"] != reference["editor"]
    if not other_editor and len(removed["sceneGuids"]) <= 1 and len(reference["sceneGuids"]) <= 1:
        if scene_matches == {False} and not same_id:
            return False
        if scene_matches == {True} and (same_id or not reference["globalObjectId"] or reference["path"] != path):
            return True
    raise ValueError(f"{removed['source']} and {reference['source']}: ambiguous object identity at {path}. "
                     "Check the scene, editor and current binding.")


def build_scope(root, members):
    """Merge the reviewed effects once. Reads bind versions, never grant write access."""
    root = Path(root)
    writes, reads, dirs, scenes = set(), set(), set(), set()
    locations = set()
    removed, retained = [], []
    saved = False
    for row in members:
        for item in _scene_objects(row, "removedObjects"):
            for reference in retained:
                if _overlaps_removal(item, reference):
                    raise ValueError(f"{row['id']} removes {item['path']} still referenced by {reference['source']}.")
            removed.append(item)
        for item in _scene_objects(row, "retainedObjects"):
            for target in removed:
                if _overlaps_removal(target, item):
                    raise ValueError(f"{row['id']} needs {target['path']} already removed by {target['source']}.")
            retained.append(item)
        scene = row.get("scene")
        if row.get("persistence") == "memory" and not scene:
            raise ValueError(f"{row['id']}: no saved scene for durable recovery. Submit separately.")
        if scene:
            if saved:
                raise ValueError(f"{row['id']}: an explicit save must be the last scene write. "
                                 "Place it after all scene edits or submit a separate proposal.")
            saved = bool(row.get("saveScene"))
            scenes.add(scene)
            writes.add(scene)
        reads.update(row["reads"])
        dirs.update(row["directories"])
        assets = set(row["writes"]) - {scene}
        if any(Path(path).suffix.casefold() in UNITY_IMPORT_CODE_PAYLOAD_SUFFIXES for path in assets):
            raise ValueError(f"{row['id']}: this write may reload code. Use a separate recovery boundary.")
        overlap = (assets | set(row["reads"])) & (writes - scenes)
        if overlap and not row.get("deferred"):
            raise ValueError(f"{row['id']}: prior changes invalidate {sorted(overlap)}. "
                             "Preview the dependent operation separately.")
        writes.update(assets)
        if row.get("scene") and not row.get("saveScene"):
            targets = set(row["targets"])
            if not targets or any(new == old or new.startswith(old + "/") or old.startswith(new + "/")
                                  for new in targets for old in locations):
                raise ValueError(f"{row['id']}: the scene edits overlap or lack stable target identities. "
                                 "Preview the dependent operation separately.")
            locations.update(targets)
    if len(scenes) > 1:
        raise ValueError("The group spans different scenes. Submit separate scene groups.")
    scene = next(iter(scenes), "")
    paths = sorted(set(_files(writes)) | {p + ".meta" for p in dirs})
    footprint = _footprint(root, paths, sorted(dirs))
    existing, absent = footprint["archiveFiles"], footprint["archiveAbsentFiles"]
    if scene and {scene, scene + ".meta"} - set(existing):
        raise ValueError("The scene has no persisted asset and metadata. No hard rollback is possible.")
    read_files = _files(reads - writes)
    if read_files and _footprint(root, read_files, [])["archiveAbsentFiles"]:
        raise ValueError("A required source asset or its metadata is missing. Preview again.")
    probe = editor_baseline(root, paths + read_files, scene)
    versions = created_asset_hashes(root, existing + read_files)
    if not all(versions.values()):
        raise ValueError("A required version could not be read. Preview again.")
    return {
        "project": str(root), "existing": existing, "absent": absent, "directories": sorted(dirs),
        "scene": scene, "saveScene": saved,
        "saveCallbacksMayAffectOtherAssets": any(m.get("fullProtection") for m in members),
        "versions": versions, "readFiles": read_files, "editor": probe.get("coreInstanceId"),
        "diff": [{"id": row["id"], "tool": row["tool"], "preview": row["preview"],
                  "reads": row["reads"], "writes": row["writes"], "scene": row["scene"],
                  "targets": row.get("targets", []), "dependsOn": row["dependsOn"],
                  "outputs": row["outputs"], "directories": row["directories"],
                  "persistence": row.get("persistence", "disk")} for row in members],
    }


def checkpoint(root, scope, footprint):
    """Full protection for callbacks does not expand the selected save set."""
    paths = scope["existing"] + scope["absent"] + scope["readFiles"]
    report = editor_baseline(root, paths, scope["scene"])
    if report.get("coreInstanceId") != scope["editor"]:
        raise ValueError("The editor changed after preview. Preview again.")
    if scope["saveCallbacksMayAffectOtherAssets"]:
        report["archiveScopeReason"] = "full_project_transaction_scene_callbacks"
    else:
        report.update(assetFootprint=footprint, archiveScopeReason="transaction_exact_files")
    return report
