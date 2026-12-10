"""Read-only freshness check for actual compilation-pipeline evidence."""
from collections.abc import Mapping
from datetime import datetime
from os.path import normcase, normpath
from time import monotonic

from agent_tool_wait import await_tool_observation
from tool_failure_guidance import instruction


CORE_COMPILE_BLOCKER = "unity_compile_errors"
CORE_COMPILE_FAILURE_MESSAGE = "The Unity project has compilation errors. Core cannot load until they are resolved."
CORE_COMPILE_FAILURE_INSTRUCTION = (
    "Open the selected project's Unity Console and fix its first compiler error, then check Core again. "
    "To roll back an upgrade, request the approved Core restore with the original install receipt."
)


def core_compile_failure_guidance() -> dict:
    return {
        "recommendedAction": "fix_unity_compile_errors",
        "what": "Unity Core did not finish loading for this project.",
        "why": CORE_COMPILE_FAILURE_MESSAGE,
        "next": instruction(CORE_COMPILE_FAILURE_INSTRUCTION),
    }


def core_update_action(project_path: str) -> dict:
    """Point at the existing approval-backed overwrite install for this project."""
    return {"tool": "unity_install_unity_core", "arguments": {"projectPath": project_path}}


def await_core_upgrade_snapshot(read, wait, *, timeout=180.0, clock=monotonic):
    """Keep the owned runtime call open while its read receipt requests this same observation."""
    def is_pending(payload):
        receipt = payload.get("result") or {}
        return (
            isinstance(receipt, dict)
            and receipt.get("schema") == "vrcforge.core_upgrade_status.v1"
            and receipt.get("ok") is True
            and receipt.get("ready") is False
            and isinstance(receipt.get("nextAction"), Mapping)
            and receipt["nextAction"].get("tool") == "unity_core_upgrade_status"
        )

    return await_tool_observation(read, wait, is_pending=is_pending, timeout=timeout, interval=3.0, clock=clock)


def _aware_timestamp(value):
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        if parsed.utcoffset() is not None:
            return parsed
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def snapshot_captured_after(snapshot, boundary):
    if not isinstance(snapshot, dict):
        return None
    captured = _aware_timestamp(snapshot.get("capturedAt"))
    started = _aware_timestamp(boundary)
    return captured >= started if captured is not None and started is not None else None


def compile_snapshot_is_fresh(snapshot, boundary):
    if not isinstance(snapshot, dict) or snapshot.get("source") != "compilation_pipeline":
        return False
    if snapshot.get("captureComplete") is not True or snapshot.get("isCompiling") is not False:
        return False
    if type(snapshot.get("errorCount")) is not int or snapshot["errorCount"] < 0:
        return False
    if not boundary:
        return _aware_timestamp(snapshot.get("capturedAt")) is not None
    return snapshot_captured_after(snapshot, boundary) is True

def editor_process_receipt(result):
    """The OS confirmed this launch or discovery; Core connectivity is a separate read."""
    return {
        **result, "schema": "vrcforge.unity_editor_launch.v1", "persistent": False,
        "operationStatus": "no_change" if result["status"] == "already_open" else "success",
        "readbackVerified": True,
        "readback": {key: result[key] for key in ("projectPath", "processId", "status")},
    }


def installed_core_receipt(result):
    """Called only after the installer has copied and checked the managed Core files."""
    return {
        **result, "commitState": "complete", "persistenceState": "persisted", "readbackVerified": True,
        "readback": {"scope": "installed_core_files", "projectPath": result["projectPath"],
                     "installedSha256": result["installedSha256"]},
    }


def core_action_binding(tool, views):
    for receipt in views:
        schema = receipt.get("schema")
        if not receipt.get("projectPath") or receipt.get("ok") is not True:
            continue
        project = normcase(normpath(receipt["projectPath"]))
        if tool == "vrcforge_install_unity_core" and schema == "vrcforge.unity_core_install.v1" and receipt.get("installedAt"):
            return {"projectPath": project, "installedAt": receipt["installedAt"]}
        if tool == "vrcforge_open_unity_project" and schema == "vrcforge.unity_editor_launch.v1" and type(receipt.get("processId")) is int:
            return {"projectPath": project, "processId": receipt["processId"]}
    return None


def ready_process_binding(receipt):
    core = receipt.get("runtimeCoreInfo")
    installed_at = receipt.get("installedAt")
    if not (receipt.get("ready") is True and receipt.get("runtimeIdentityMatchesTarget") is True
            and isinstance(installed_at, str) and isinstance(core, Mapping)
            and type(core.get("processId")) is int and core["processId"] > 0):
        return None
    if installed_at and (receipt.get("compileSnapshotFresh") is not True or receipt.get("consoleErrorCount") != 0):
        return None
    return {"projectPath": normcase(normpath(receipt["projectPath"])), "installedAt": installed_at,
            "processId": core["processId"]}
