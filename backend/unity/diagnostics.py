"""Offscreen evidence and authenticated local ClientSim observations."""
import time
import uuid

from backend.common.values import ensure_dict_payload, extract_tool_result_payload
from backend.unity import observation, results, editor
from backend.workspace.connection import build_agent_connection_request
from editor_state_completion import bound_editor_readback, fresh_play_mode_readback_arguments
from runtime_frame_resources import publish_verified_frames, status_png_reader
from runtime_observation import core_artifact_root, publish_artifact_copies
from unity_mcp_core_client import runtime_stop_requested
from vrchat_blendshape_agent import UnityMcpError, invoke_unity_mcp

READS = {
    "capture_views": ("Capture full, upper and lower portraits from avatarPath, ordered offscreen views or measured crossings", "use to change visibility or establish geometry by eye."),
    "solve_mesh_fit": ("Evaluate shape weights with baked crossings on an exact inner and outer renderer", "use for changing source weights or proving all poses."),
    "inspect_ndmf_dry_run": ("Inspect preview availability or run passes in a dedicated isolated preview Editor", "execute build passes on a working project."),
    "inspect_world_lighting": ("Inspect static GI, UV, light, triangle, texture and collision facts before a bake", "repair layers or start baking."),
    "get_world_observation": ("Read a local ClientSim job by its exact scene and job ID", "start or repeat Play."),
}


def core_args(arguments):
    return {k: v for k, v in arguments.items() if k in {
        "scenePath", "innerPath", "outerPath", "poses", "views", "avatarPath", "width", "height", "full", "objects", "steps", "jobId", "budgets"
    }}


def prepare(arguments, _preview):
    if "jobId" in arguments:
        raise ValueError("Job identity is assigned by the application.")
    return {**arguments, "jobId": uuid.uuid4().hex}, {"ok": True, "localOnly": True, **core_args(arguments)}


def plan(arguments):
    return [("vrc_observe_world_batch", core_args(arguments))]


def invoke(name, arguments):
    settings = observation.load_dashboard_settings(build_agent_connection_request(arguments))
    call = invoke_unity_mcp(settings, "vrc_" + name, core_args(arguments), preserve_tool_error=True)
    result = ensure_dict_payload(extract_tool_result_payload(call), name)
    failed = result.get("ok") is False or call.exit_code
    visual = result.get("visualCoverage") or {}
    mixed = (name == "get_world_observation" and not call.exit_code and result.get("status") == "partial"
             and result.get("finalPlayMode") is False and result.get("finalScenePath") == arguments["scenePath"]
             and (result.get("fieldCoverage") or {}).get("verified") is False and visual.get("verified") is True
             and visual.get("requestedFrames") == len(result.get("frames") or []) > 0)
    if not mixed and (failed or (name in {"get_world_observation", "observe_world_batch"} and
                  (result.get("status") != "completed" or result.get("verified") is not True or result.get("finalPlayMode") is not False))):
        frames = result.get("frames")
        if isinstance(frames, list):
            result["capturedCount"] = len(frames)
            result["frames"] = [{key: frame[key] for key in ("sampleIndex", "viewIndex", "unityFrame") if key in frame}
                                for frame in frames if isinstance(frame, dict)]
        if failed:
            return {**result, "ok": False}
    result.setdefault("ok", True)
    if name not in {"capture_views", "get_world_observation"}:
        return result
    if (not result.get("jobId") or not result.get("scenePath")
            or arguments.get("scenePath") and result["scenePath"] != arguments["scenePath"]):
        raise ValueError("Scene observation identity mismatch.")
    if name == "get_world_observation":
        if result["jobId"] != arguments["jobId"]:
            raise ValueError("Wrong observation job.")
        if result.get("status") == "pending":
            return result
        if not mixed and (result.get("verified") is not True or result.get("finalPlayMode") is not False):
            return {**result, "ok": False}
        if visual.get("requestedFrames", 0) and len(result["frames"]) != visual["requestedFrames"]:
            return {**result, "ok": False, "verified": False, "status": "partial", "error": "Missing camera evidence."}
    frames = result["frames"]
    if name == "capture_views":
        requested = arguments.get("views", [])
        if any(result.get(key) != arguments[key] for key in ("avatarPath", "width", "height") if key in arguments):
            raise ValueError("Wrong avatar or capture dimensions.")
        triptych = arguments.get("avatarPath") and not requested
        if triptych and [frame.get("viewRegion") for frame in frames[:3]] != ["full", "upper", "lower"]:
            raise ValueError("Missing or reordered avatar triptych.")
        clusters = result.get("clusterCount") if arguments.get("innerPath") else 0
        count = 3 if triptych else len(requested)
        if (type(clusters) is not int or clusters < 0 or len(frames) != min(16, count + clusters)
                or result.get("omittedClusters", 0) != count + clusters - len(frames)
                or bool(result.get("truncated")) != (count + clusters > len(frames))
                or [frame.get("camera") for frame in frames[:len(requested)]] != requested):
            raise ValueError("Missing or mismatched requested cameras or cluster coverage.")
    if not frames:
        return {**result, "ok": True, "capturedCount": 0}
    samples = len(result["samples"]) if "samples" in result else 1
    if not samples or len(frames) % samples:
        raise ValueError("Incomplete observation samples.")
    views = len(frames) // samples
    if any((frame["sampleIndex"], frame["viewIndex"]) != divmod(index, views)
           for index, frame in enumerate(frames)):
        raise ValueError("Incomplete or reordered camera views.")
    source = core_artifact_root() / "runtime-observations"
    read_png = status_png_reader()
    # Only the image receipt is complete when another part of the observation lacks field evidence.
    result.update(schema="vrcforge.scene_observation.v1", ok=not mixed, verified=not mixed,
                  status="partial" if mixed else "completed", capturedCount=len(frames),
                  readback={"scenePath": result["scenePath"], "samples": samples})
    images = {**result, "ok": True, "verified": True, "status": "completed"} if mixed else result
    images["frames"] = publish_artifact_copies(images, source, results.DASHBOARD_ARTIFACTS_DIR / "latest" / "runtime-observations", read_png=read_png)
    result["frames"] = publish_verified_frames(observation.resource_registry, images, source, arguments.get("executionTarget"), read_png=read_png)
    for frame in result["frames"]:
        for field in ("sourceImagePath", "artifactImagePath", "imagePath"):
            frame.pop(field, None)
    return result


def _observed_request(arguments, status):
    """Bind evidence to the approved steps, objects, fields and cameras."""
    samples, steps, objects = status["samples"], arguments["steps"], arguments["objects"]
    if len(samples) != len(steps) or status["capturedCount"] != len(steps) * len(arguments["views"]):
        return False
    for index, (sample, step) in enumerate(zip(samples, steps)):
        states = sample.get("objects") or []
        if sample.get("sampleIndex") != index or sample.get("action") != step or len(states) != len(objects):
            return False
        for state, target in zip(states, objects):
            if state.get("objectPath") != target["objectPath"]:
                return False
            fields, components = target.get("fields"), state.get("behaviours")
            if fields and (not components or any(
                    "value" not in (component.get("fields") or {}).get(name, {})
                    for component in components for name in fields)):
                return False
    return True


def finalize(arguments, _baseline, initial):
    if initial.get("ok") is False or initial.get("jobId") != arguments["jobId"]:
        return {**initial, "ok": False}
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if runtime_stop_requested():
            return {"ok": False, "verified": False, "jobId": arguments["jobId"], "mutationStarted": True,
                    "status": "cancelled", "error": "Stopped waiting. Query this job to confirm the owned Play session has exited."}
        try:
            target = fresh_play_mode_readback_arguments(arguments, editor.list_execution_targets_sync)
            with bound_editor_readback(target):
                status = invoke("get_world_observation", {k: target[k] for k in ("scenePath", "jobId", "projectPath", "executionTarget") if k in target})
            if status.get("status") != "pending":
                if status.get("verified") and not _observed_request(arguments, status):
                    return {**status, "ok": False, "verified": False, "status": "partial",
                            "error": "Evidence does not cover the approved observation."}
                if status.get("status") == "cancelled" and status.get("finalPlayMode") is False:
                    status.update(mutationStarted=True, persistenceState="unknown",
                                  what="ClientSim observation cancelled. The editor returned to Edit mode.")
                return status
        except UnityMcpError:
            pass  # Assembly reload temporarily disconnects the same Editor.
        time.sleep(.25)
    return {"ok": False, "verified": False, "jobId": arguments["jobId"], "mutationStarted": True,
            "error": "Observation not confirmed after Play transition. Query the existing job; do not restart."}
