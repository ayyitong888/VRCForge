"""Match a verified scene save to outstanding asset writes in the same task."""
from collections.abc import Mapping
from ntpath import normcase, normpath

from apply_recovery_recheck import scene_save_asset_guids, scene_save_receipt

TOOL = "vrcforge_scene_save"
PROFILES = dict.fromkeys(("persisted_scene_write", "persisted_scene_write_console"),
                         (("persistedReadback", True), ("sceneSaved", True)))


def memory_readback(views, project):
    for receipt in views:
        if (receipt.get("sceneSaved") is False and receipt.get("inMemoryReadback") is True
                and receipt.get("readbackVerified") is True):
            scene = {key: receipt[key] for key in ("sceneGuid", "scenePath", "projectPath") if receipt.get(key)}
            if project:
                scene.setdefault("projectPath", project)
            return {"persistenceState": "in_memory", "editedScene": scene, "verification": {"state": "passed", "checks": [
                {"kind": "inMemoryReadback", "state": "passed"},
                {"kind": "sceneSaved", "state": "not_saved"},
                {"kind": "persistedReadback", "state": "not_persisted"},
            ]}}
    return None


def awaiting_persistence(action, requirement):
    return (requirement.get("verificationProfile") in PROFILES
            and action.get("kind") == "write" and action.get("status") == "completed"
            and action["outcome"].get("persistenceState") == "in_memory" and not action.get("completionReadActionId")
            and requirement.get("tool") == action["tool"]
            and (not requirement.get("actionId") or requirement["actionId"] == action["actionId"])
            and (not requirement.get("target") or requirement["target"] == action.get("target")))


def _project(path: object) -> str:
    return normcase(normpath(path)) if isinstance(path, str) and path.strip() else ""


def _verified_save_receipt(current, views):
    target = current.get("target") or {}
    outcome = current["outcome"]
    receipt = next((v for v in views if v.get("operation") == "scene_save_save"), {})
    scene = scene_save_receipt(receipt)
    project = _project(target.get("projectPath"))
    if (current["kind"] != "write" or not scene or receipt.get("sceneVerified") is not True
            or not project or project != _project(receipt.get("projectPath"))
            or target.get("scenePath") != scene["path"] or outcome.get("checkpointRecoveryRequired")):
        return None
    return target, outcome, receipt, scene, project


def observe(actions, current, views):
    parsed = _verified_save_receipt(current, views)
    if not parsed:
        return []
    target, outcome, receipt, scene, project = parsed
    errors, skipped = receipt.get("assetSaveErrors"), receipt.get("unattemptedAssets")
    if not isinstance(errors, list) or not isinstance(skipped, list):
        return []
    if current["status"] == "partial" and outcome.get("errorCode") == "asset_save_unverified" and errors:
        # The scene itself passed. Keep the full outstanding set before the
        # display readback is shortened, including assets after the first error.
        rows = errors + skipped
        guids = [row.get("guid") if isinstance(row, Mapping) else None for row in rows]
        if assets := scene_save_asset_guids(TOOL, {"targetAssetGuids": guids}):
            current["pendingSceneSave"] = {"guid": scene["guid"], "assets": assets}
        return []

    saved, dirty = receipt.get("savedAssets"), receipt.get("remainingDirtyAssets")
    if (current["status"] != "completed" or outcome.get("status") not in {"done", "ok"}
            or outcome.get("persistenceState") != "persisted" or outcome.get("committed") is not True
            or receipt.get("readbackVerified") is not True or errors or skipped
            or not isinstance(saved, list) or not isinstance(dirty, list)):
        return []
    verified = {row["guid"] for row in saved if isinstance(row, Mapping)
                and isinstance(row.get("guid"), str) and row.get("dirty") is False}
    verified.difference_update(row["guid"] for row in dirty if isinstance(row, Mapping)
                               and isinstance(row.get("guid"), str))
    corrected = []
    for prior in actions:
        edit = prior["outcome"].get("editedScene") or {}
        if (edit and prior["status"] == "completed" and prior["actionId"] != current["actionId"]
                and _project(edit.get("projectPath")) == project
                and edit.get("scenePath") == scene["path"] and edit.get("sceneGuid") == scene["guid"]):
            prior.setdefault("completionReadActionId", current["actionId"])
        pending = prior.get("pendingSceneSave") or {}
        if (prior["kind"] == "write" and prior["tool"] == TOOL and prior["status"] == "partial"
                and prior["actionId"] != current["actionId"] and prior.get("target") == target
                and pending.get("guid") == scene["guid"] and pending.get("assets")
                and verified.issuperset(pending["assets"])):
            corrected.append(prior["actionId"])
    return corrected
