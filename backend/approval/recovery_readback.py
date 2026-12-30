"""Read-only evidence for interrupted imports and other approved writes."""
from __future__ import annotations

import tarfile
from pathlib import Path
from typing import Any, Callable, Mapping

from backend.approval import restore_readback
from backend.common.values import ensure_dict
from backend.unity import (
    editor as unity_editor,
    job_status as unity_job_status,
    scene as unity_scene,
    scene_authoring as unity_authoring,
    skinning as unity_skinning,
)


def probe_import(
    recovery: dict[str, Any],
    *,
    get_audit_path: Callable[[], Path],
    import_job_binding: Callable[..., tuple],
    verify_interrupted_package_import: Callable[..., dict[str, Any]],
    unity_error: type[Exception],
) -> dict[str, Any]:
    from backend.approval.import_recovery_reconcile import match_readback, submitted_import

    hint = ensure_dict(recovery.get("readbackHint"))
    job_id = str(recovery.get("jobId") or hint.get("jobId") or hint.get("job_id")
                 or ensure_dict(recovery.get("resultSummary")).get("jobId") or "").strip().lower()
    journal = authority = None
    if submitted_import(recovery):
        try:
            journal, authority, source = import_job_binding(recovery, get_audit_path(), polling=True)
            job_id = journal["jobReceipt"]["jobId"]
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, AttributeError) as exc:
            return {"status": "unknown", "needsUserAttention": True, "reason": str(exc)}
    if not job_id:
        return {"status": "unknown", "reason": "The original import did not record a Unity job ID."}
    try:
        status = unity_job_status._read_unitypackage_import_status_sync({"projectPath": recovery["projectRoot"], "jobId": job_id})
    except unity_error as exc:
        if not journal:
            raise
        return {"status": "unavailable", "jobId": job_id, "reason": str(exc)}
    if journal:
        try:
            match_readback(journal, status, source)
        except (ValueError, TypeError, KeyError) as exc:
            return {"status": "unknown", "needsUserAttention": True, "reason": str(exc)}
    raw_state = str(status.get("status") or "").strip().casefold()
    if authority and authority[1] != "failed" and raw_state == "unavailable":
        return {"status": "unavailable", "readback": status, "jobId": job_id,
                "reason": "The submitted import is temporarily unavailable for verification."}
    if status.get("pending") is True or raw_state in {"pending", "queued", "running", "in_progress"}:
        return {"status": "pending", "jobId": job_id, "readback": status}
    if status.get("ok") is True and raw_state == "completed":
        audit_path = get_audit_path()
        try:
            proof = verify_interrupted_package_import(recovery, status, audit_path=audit_path,
                                                      runtime_path=audit_path.with_name("runtime-runs.jsonl"))
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, AttributeError, tarfile.TarError) as exc:
            return {"status": "unknown", "needsUserAttention": True,
                    "reason": f"Package import readback could not verify integrity: {exc}", "readback": status}
        return {
            "status": "partial",
            "resolution": "verified_partial_import",
            "readback": proof,
            "what": "Verified partial UnityPackage import after Unity reconnected.",
            "why": "The package commit is verified on disk and in Unity. Post-import steps are incomplete.",
            "next": "Run refresh or continue remaining workflow steps if needed.",
        }
    if raw_state in {"cancelled", "rejected", "not_started"} and status.get("mutationStarted") is False:
        return restore_readback.import_not_started(recovery, status, job_id, get_audit_path())
    is_partial_import_readback = (
        recovery.get("status") == "partial"
        and recovery.get("resolution") == "partial_step_stopped_resumable"
    )
    if raw_state == "unavailable" and str(status.get("reason") or "").strip().casefold() == "unitypackage_import_job_not_found":
        return {
            "status": "job_unavailable",
            "needsUserAttention": False,
            "importJobUnavailable": True,
            "readback": status,
            "reason": "unitypackage_import_job_not_found",
            "what": "The original UnityPackage import job is no longer available in this Unity Editor session.",
            "why": "Unity SessionState no longer holds this import job; the earlier import remains unverified without claiming success or failure.",
            "next": "Inspect the affected project assets directly if verification is still needed.",
        }
    return {"status": "unknown", "needsUserAttention": not is_partial_import_readback, "readback": status,
            **({"jobId": job_id} if journal else {}),
            "reason": str(status.get("readbackFailureReason") or status.get("error")
                          or status.get("reason") or "Package import state after interruption could not be confirmed.")}


def probe_apply(
    recovery: dict[str, Any],
    *,
    probe_import: Callable[[dict[str, Any]], dict[str, Any]],
    is_scene_save_recovery: Callable[[Mapping[str, Any]], bool],
    observe_scene_save_recovery: Callable[..., dict[str, Any]],
    read_status: Callable[[Path], dict[str, Any]],
    read_tool: Callable[[str, str, dict[str, Any], str], dict[str, Any]],
    probe_remap_recovery_readback: Callable[..., dict[str, Any]],
    unity_error: type[Exception],
) -> dict[str, Any] | None:
    project_root = str(recovery.get("projectRoot") or "").strip()
    target_tool = str(recovery.get("targetTool") or "").strip()
    hint = recovery.get("readbackHint") if isinstance(recovery.get("readbackHint"), Mapping) else {}
    job_id = str(recovery.get("jobId") or hint.get("jobId") or hint.get("job_id") or "").strip().lower()

    if recovery.get("importOperation") or target_tool == "vrcforge_import_outfit_package":
        try:
            return probe_import(recovery)
        except unity_error:
            return None

    if is_scene_save_recovery(recovery):
        if not project_root or not Path(project_root).is_dir():
            return {"status": "unavailable", "reason": "The recovery's Unity project could not be opened for observation."}

        def read_scene(path: str) -> dict[str, Any]:
            return read_tool(project_root, "vrc_get_asset_info", {"recoveryScenePath": path}, "recovery scene state")

        return observe_scene_save_recovery(recovery, read_scene=read_scene)

    if project_root and Path(project_root).is_dir():
        try:
            unity_status = read_status(Path(project_root))
        except Exception:  # noqa: BLE001
            return None
        if unity_status.get("connected") is not True:
            return None

    if target_tool == "vrcforge_remap_skinned_mesh_bone" and project_root:
        return probe_remap_recovery_readback(
            recovery,
            project_root=project_root,
            read_gameobject=unity_scene.get_gameobject_sync,
            inspect_usage=unity_skinning.inspect_skinned_mesh_bone_usage_sync,
        )

    if target_tool == "vrcforge_setup_outfit" and job_id and project_root:
        try:
            setup_status = unity_job_status.get_setup_outfit_status_sync({"projectPath": project_root, "jobId": job_id})
        except Exception:  # noqa: BLE001
            return None
        raw_state = str(setup_status.get("status") or "").strip().casefold()
        if setup_status.get("pending") is True or raw_state in {"pending", "queued", "running", "in_progress"}:
            return {"status": "pending", "jobId": job_id, "readback": setup_status}
        if setup_status.get("ok") is True and raw_state == "completed":
            return {"status": "done", "readback": setup_status}
        if setup_status.get("mutationStarted") is False and raw_state in {"cancelled", "rejected", "not_started", "failed"}:
            return {"status": "not_executed", "readback": setup_status}
        return {
            "status": "unknown",
            "needsUserAttention": True,
            "reason": str(setup_status.get("error") or "Setup Outfit job state could not be confirmed."),
            "readback": setup_status,
        }

    if target_tool == "vrcforge_gesture_manager_enter_play_mode" and project_root:
        # This transition has no automatic recovery reader in the current Core binding.
        return None

    if job_id and project_root:
        try:
            if target_tool == unity_authoring.BAKE_START:
                job_status = unity_authoring.read(unity_authoring.BAKE_STATUS, {"projectPath": project_root, "jobId": job_id})
            else:
                job_status = read_tool(project_root, "vrc_poll_job", {"job_id": job_id}, "poll job")
        except Exception:  # noqa: BLE001
            return None
        raw_state = str(job_status.get("status") or "").strip().casefold()
        if job_status.get("pending") is True or raw_state in {"pending", "queued", "running", "in_progress", "initializing_sdk"}:
            return {"status": "pending", "jobId": job_id, "readback": job_status}
        if job_status.get("ok") is True and raw_state in {"completed", "done"}:
            return {"status": "done", "readback": job_status}
        if job_status.get("mutationStarted") is False:
            return {"status": "not_executed", "readback": job_status}
        return {
            "status": "unknown",
            "needsUserAttention": True,
            "reason": str(job_status.get("error") or "Async job did not complete cleanly."),
            "readback": job_status,
        }

    go_path = str(hint.get("gameObjectPath") or hint.get("game_object_path") or hint.get("objectPath") or hint.get("object_path") or "").strip()
    if project_root and go_path:
        if target_tool == "vrcforge_set_gameobject_active" and isinstance(hint.get("active", hint.get("isActive")), bool):
            expected_active = bool(hint.get("active", hint.get("isActive")))
            try:
                go = unity_scene.get_gameobject_sync({"projectPath": project_root, "gameObjectPath": go_path})
            except Exception:  # noqa: BLE001
                return None
            if not go.get("ok"):
                return {
                    "status": "unknown",
                    "needsUserAttention": True,
                    "reason": f"Target GameObject '{go_path}' was not found during auto-readback.",
                    "readback": go,
                }
            if isinstance(go.get("activeSelf"), bool):
                return {
                    "status": "done" if go["activeSelf"] is expected_active else "not_executed",
                    "readback": go,
                }
        if target_tool == "vrcforge_delete_gameobject":
            try:
                go = unity_scene.get_gameobject_sync({"projectPath": project_root, "gameObjectPath": go_path})
            except Exception as exc:
                go = {"ok": False, "error": str(exc)}
            if go.get("ok") is True:
                return {"status": "not_executed", "readback": go}
            if go.get("code") == "gameobject_not_found":
                return {"status": "done", "readback": {"gameObjectPath": go_path, "exists": False, "code": go["code"]}}
            why = str(go.get("error") or "The object read could not confirm whether deletion completed.")
            return {"status": "unknown", "needsUserAttention": True, "reason": why, "why": why,
                    "what": "Could not verify the interrupted deletion.", "readback": go,
                    "next": {"action": "follow_instruction", "instruction": f"Read {go_path} before retrying any write."}}
        comp_type = str(hint.get("componentType") or "").strip()
        prop_path = str(hint.get("propertyPath") or hint.get("serializedPropertyPath") or "").strip()
        if comp_type and prop_path and "value" in hint:
            prop_params: dict[str, Any] = {
                "projectPath": project_root,
                "gameObjectPath": go_path,
                "componentType": comp_type,
                "componentIndex": int(hint.get("componentIndex") or 0),
                ("propertyPath" if "propertyPath" in hint else "serializedPropertyPath"): prop_path,
            }
            try:
                prop_read = unity_editor.read_component_property_sync(prop_params)
            except Exception:  # noqa: BLE001
                return None
            if not prop_read.get("ok"):
                return {
                    "status": "unknown",
                    "needsUserAttention": True,
                    "reason": str(prop_read.get("error") or f"Could not read back {comp_type}.{prop_path} on '{go_path}'."),
                    "readback": prop_read,
                }
            if "propertyValue" not in prop_read or prop_read.get("valueIncomplete") or prop_read.get("valueTruncated"):
                return {"status": "unknown", "needsUserAttention": True,
                        "reason": "Unity did not return a complete property value.", "readback": prop_read}
            actual_val = prop_read["propertyValue"]
            if actual_val == hint["value"] and isinstance(actual_val, bool) == isinstance(hint["value"], bool):
                return {"status": "done", "readback": prop_read}
            return {
                "status": "unknown",
                "needsUserAttention": True,
                "reason": f"Current property value on '{go_path}' ({actual_val!r}) does not match expected write.",
                "readback": prop_read,
            }

    return {
        "status": "unavailable",
        "reason": f"No automatic readback is available for {target_tool or 'this interrupted write'}.",
    }
