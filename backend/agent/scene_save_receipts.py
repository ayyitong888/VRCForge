"""Match a verified scene save to outstanding asset writes in the same task."""
from collections.abc import Mapping
from ntpath import normcase, normpath

from apply_recovery_recheck import scene_save_asset_guids, scene_save_receipt
from backend.common.values import ensure_dict

TOOL = "vrcforge_scene_save"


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


def is_verified_save(current, views):
    parsed = _verified_save_receipt(current, views)
    if not parsed:
        return False, ""
    _, outcome, receipt, _, project = parsed
    errors, skipped = receipt.get("assetSaveErrors"), receipt.get("unattemptedAssets")
    saved, dirty = receipt.get("savedAssets"), receipt.get("remainingDirtyAssets")
    if (current["status"] != "completed" or outcome.get("status") not in {"done", "ok"}
            or outcome.get("persistenceState") != "persisted" or outcome.get("committed") is not True
            or receipt.get("readbackVerified") is not True or errors or skipped
            or not isinstance(errors, list) or not isinstance(skipped, list)
            or not isinstance(saved, list) or not isinstance(dirty, list)):
        return False, ""
    return True, project


def observe(actions, current, views, arguments):
    arguments = ensure_dict(arguments)
    project_wide = arguments.get("saveProjectAssets") is True
    if current["status"] == "completed" and not project_wide and not arguments.get("targetAssetGuids"):
        current["sceneOnly"] = True
    parsed = _verified_save_receipt(current, views)
    if not parsed:
        return []
    target, outcome, receipt, scene, _ = parsed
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
            if project_wide:
                current["pendingSceneSave"]["projectWide"] = True
        return []

    verified_ok, _ = is_verified_save(current, views)
    if not verified_ok:
        return []
    saved, dirty = receipt.get("savedAssets"), receipt.get("remainingDirtyAssets")
    verified = {row["guid"] for row in saved if isinstance(row, Mapping)
                and isinstance(row.get("guid"), str) and row.get("dirty") is False}
    verified.difference_update(row["guid"] for row in dirty if isinstance(row, Mapping)
                               and isinstance(row.get("guid"), str))
    corrected = []
    for prior in actions:
        pending = prior.get("pendingSceneSave") or {}
        if (prior["kind"] == "write" and prior["tool"] == TOOL and prior["status"] == "partial"
                and prior["actionId"] != current["actionId"] and prior.get("target") == target
                and pending.get("guid") == scene["guid"] and pending.get("assets")
                and verified.issuperset(pending["assets"])):
            corrected.append(prior["actionId"])
    return corrected


def settle_review(assessment, *, question_id, active_todo, steps):
    """Finish the accepted review while leaving prior asset receipts outstanding."""
    gate = ensure_dict(assessment.get("completionGate"))
    if gate.get("reason") != "unresolved_write" or gate.get("status") != "partial":
        return assessment
    if any(item.get("status") not in {"completed", "cancelled"} or item.get("pendingVisualReviewIds")
           for item in active_todo):
        return assessment
    if not any(fact.get("receiptId") == question_id and fact.get("source") == "authenticated_question_answer"
               and fact.get("status") == "completed" and fact.get("capability") == f"visual_review:{item['progressId']}"
               for item in active_todo if item.get("status") == "completed" for fact in item.get("milestones", ())):
        return assessment

    claim = ensure_dict(assessment.get("completionClaim") or assessment.get("completion_claim"))
    cited = claim.get("evidenceActionIds") or claim.get("evidence_action_ids") or ()
    actions = assessment["task"]["actions"]
    current = {step.get("actionId") for step in steps if not step.get("historical")}
    # A later edit invalidates an earlier clean readback, even if only the readback is cited.
    check = next((a for a in reversed(actions) if a["kind"] == "write" and a["actionId"] in current), None)
    if not check or not check.get("sceneOnly") or check["actionId"] not in cited:
        return assessment
    readback = ensure_dict(check["outcome"].get("readback"))
    if (ensure_dict(check["outcome"].get("verification")).get("state") != "passed"
            or readback.get("sceneVerified") is not True or ensure_dict(readback.get("scene")).get("dirty") is not False):
        return assessment
    recoveries = {
        r["executionId"] for a in actions if a["status"] == "completed" and a["actionId"] in current
        and a["actionId"] in cited and (r := ensure_dict(a["outcome"].get("recovery"))) and r.get("executionId")
        and r.get("blockingWrites") is False and r.get("needsUserAttention") is False
    }
    outstanding = [a for a in actions if a["kind"] == "write" and a["status"] not in {"completed", "superseded"}]
    for old in outstanding:
        pending = old.get("pendingSceneSave") or {}
        if (old["status"] != "partial" or not pending.get("projectWide") or old["actionId"] in current
                or check.get("target") != old.get("target") or readback.get("guid") != pending.get("guid")
                or old["actionId"] in cited or old["outcome"].get("checkpointRecoveryRequired")
                or old["outcome"].get("executionId") not in recoveries):
            return assessment
    if not outstanding:
        return assessment
    return {**assessment, "nextStep": "done", "task": {**assessment["task"], "status": "completed"},
            "completionGate": {"status": "reported", "reason": "accepted_with_save_warning",
                               "questionId": question_id, "actionIds": [a["actionId"] for a in outstanding]}}
