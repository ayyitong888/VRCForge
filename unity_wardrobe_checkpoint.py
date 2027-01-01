"""Preview-bound wardrobe creation calls and their exact asset rollback footprint."""
from copy import deepcopy
from pathlib import Path, PurePosixPath
from execution_target import same_lexical_path

from backend.unity.footprint import validate_asset_footprint
from backend.unity.staged_writes import binding_plan
from prepared_unity_execution import PREPARED_UNITY_EXECUTION_ARGUMENT_KEY, build_prepared_execution_plan, install_prepared_calls, prepared_evidence
from wardrobe_outfit_workflow_service import build_create_wardrobe_core_calls, build_add_wardrobe_outfit_request

def _base_calls(arguments, operation):
    if operation == "create_wardrobe":
        return build_create_wardrobe_core_calls(arguments, False)
    if operation == "add_wardrobe_outfit":
        return [("vrc_add_wardrobe_outfit", build_add_wardrobe_outfit_request(arguments, False))]
    raise ValueError("Unsupported wardrobe checkpoint operation.")


def _plans(arguments, calls, preview):
    plans = []
    for tool, request in calls:
        query = {**arguments, **request, "preview": True}
        query.pop("expectedCheckpointAssetPaths", None)
        result = preview(tool, query)
        plan = result.get("plan") if isinstance(result, dict) else None
        if (not isinstance(result, dict) or result.get("ok") is not True or result.get("preview") is not True
                or not isinstance(plan, dict) or plan.get("action") != tool.removeprefix("vrc_")
                or plan.get("avatarPath") != request.get("avatarPath")):
            detail = ""
            if isinstance(result, dict):
                detail = str(result.get("error") or result.get("code") or "")[:300]
                mismatch = (
                    f"; plan.action={plan.get('action')!r} plan.avatarPath={plan.get('avatarPath')!r}"
                    f" vs request.avatarPath={request.get('avatarPath')!r}"
                ) if isinstance(plan, dict) else "; plan missing"
                detail = (detail + mismatch)[:400]
            raise ValueError(
                "The wardrobe primitive preview did not prove its exact Avatar effect."
                + (f" Preview failure: {detail}" if detail else "")
            )
        paths = plan.get("checkpointAssetPaths")
        if not isinstance(paths, list) or not paths or len(paths) > 2048 or any(not isinstance(p, str) for p in paths):
            raise ValueError("The loaded Core has no complete wardrobe checkpoint paths; load the current Core.")
        plans.append(plan)
    return plans


def binding_effects(member):
    """Keep the approved request, sealed calls and all semantic evidence intact."""
    result = deepcopy(member)
    prepared = result.get("arguments", {}).get(PREPARED_UNITY_EXECUTION_ARGUMENT_KEY, {})
    for envelope in (result["preview"], prepared.get("evidence", {})):
        if isinstance(envelope.get("plans"), list):
            envelope["plans"] = [binding_plan(item) if isinstance(item, dict) else item for item in envelope["plans"]]
    return result


def prepare_wardrobe_request(arguments, caller_preview, *, preview, operation="create_wardrobe"):
    """Freeze Core-owned output paths before the ordinary approval digest is made."""
    calls = _base_calls(arguments, operation)
    plans = _plans(arguments, calls, preview)
    sealed_calls = []
    for (tool, request), plan in zip(calls, plans):
        sealed = {**request, "expectedCheckpointAssetPaths": plan["checkpointAssetPaths"]}
        if tool == "vrc_add_wardrobe_outfit" and "existingClipChanges" in plan:
            sealed["expectedExistingClipChanges"] = plan["existingClipChanges"]
        sealed_calls.append((tool, sealed))
    return install_prepared_calls(arguments, sealed_calls, {
        "schema": "vrcforge.prepared-" + operation.replace("_", "-") + ".v1", "plans": plans,
    }), {"ok": True, "preview": True, "plans": plans}


def prepare_wardrobe_checkpoint(project_root, arguments, *, prepare, operation="create_wardrobe"):
    """Revalidate the approved paths and snapshot existing and create-new outputs."""
    def reject(message):
        return {"ok": False, "blocking": True, "code": "checkpoint_scope_unresolved",
                "error": message, "mutationStarted": False, "saved": False}
    try:
        target = arguments.get("executionTarget")
        has_target = target is not None
        scene_path = ""
        avatar_path = ""
        if has_target:
            if not isinstance(target, dict):
                raise ValueError("Wardrobe creation requires a valid executionTarget or omitted target.")
            avatar, project, scene, editor = (target[key] for key in ("avatar", "project", "scene", "editor"))
            if (target.get("schema") != "vrcforge.execution_target.v1" or target.get("scope") != "avatar"
                    or target.get("ambiguous") is True or target.get("resolutionCandidateCount") != 1
                    or not Path(project["root"]).is_absolute() or not same_lexical_path(project["root"], project_root)
                    or not project.get("projectId") or not avatar.get("globalObjectId")
                    or not editor.get("unityPid") or not editor.get("processStartTime") or not editor.get("coreInstanceId")
                    or not scene.get("guid")):
                raise ValueError("Wardrobe creation requires one complete bound Avatar session.")
            scene_path = str(scene.get("assetPath") or "")
            avatar_path = str(avatar.get("exactHierarchyPath") or "")
            query = {"projectPath": str(project_root), "scope": "avatar", "avatarGlobalObjectId": avatar["globalObjectId"]}
        calls = build_prepared_execution_plan(arguments)
        evidence = prepared_evidence(arguments)
        if (evidence.get("schema") != "vrcforge.prepared-" + operation.replace("_", "-") + ".v1"
                or [tool for tool, _ in calls] != [tool for tool, _ in _base_calls(arguments, operation)]):
            raise ValueError("The wardrobe operation requires its approved Core calls.")
        if has_target and any(request.get("avatarPath") != avatar_path for _, request in calls):
            raise ValueError("A wardrobe call selects another Avatar.")
        paths = sorted({path for _, request in calls for path in request["expectedCheckpointAssetPaths"]})
        if any(PurePosixPath(path).suffix not in {".asset", ".controller", ".anim", ".unity"}
               or (path.endswith(".unity") and has_target and path != scene_path) for path in paths):
            raise ValueError("The Core wardrobe footprint includes an unsupported owner or scene.")
        marker = {"schema": "vrcforge.asset_checkpoint_footprint.v1"}
        # Reuse canonical-path, type, containment and reparse-point checks before filesystem inspection.
        validate_asset_footprint(project_root, {"assetFootprint": marker, "archiveFiles": paths,
                                              "archiveAbsentFiles": [], "archiveAbsentDirectories": []})
        files, directories = set(paths), set()
        for name in paths:
            if not name.endswith(".meta"):
                files.add(name + ".meta")
                if (project_root / name).is_file() and not (project_root / (name + ".meta")).is_file():
                    raise ValueError("An existing wardrobe output asset lacks its Unity metadata.")
            parent = PurePosixPath(name).parent
            while parent.as_posix() != "Assets":
                absolute = project_root / parent.as_posix()
                if not absolute.exists():
                    directories.add(parent.as_posix())
                    files.add(parent.as_posix() + ".meta")
                elif not absolute.is_dir() or not Path(str(absolute) + ".meta").is_file():
                    raise ValueError("An existing wardrobe output folder lacks its valid Unity metadata.")
                parent = parent.parent
        existing = sorted(name for name in files if (project_root / name).is_file())
        absent = sorted(files - set(existing))
        footprint = {**marker, "archiveFiles": existing, "archiveAbsentFiles": absent,
                     "archiveAbsentDirectories": sorted(directories)}
        validate_asset_footprint(project_root, {"assetFootprint": footprint, **{k: v for k, v in footprint.items() if k != "schema"}}, preparing=True)
        result = prepare(project_root, checkpoint_files=sorted(files))
        if result.get("ok") is not True:
            return result
        return {**result, "assetFootprint": footprint, "archiveScopeReason": "approved_wardrobe_asset_footprint"}
    except (KeyError, TypeError, ValueError, RuntimeError, OSError) as exc:
        return reject(str(exc))
