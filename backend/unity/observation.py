"""Runtime observation, Gesture Manager and Play Mode operations."""
from __future__ import annotations

import copy
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from backend.common import values as backend_values
from backend.common.values import ensure_dict_payload
from backend.unity import editor as unity_editor, results as unity_results, shaders as unity_shaders
from backend.unity.blendshape_repair import SCHEMA as BLENDSHAPE_REPAIR_SCHEMA
from backend.unity.observation_schema import gesture_manager_control_arguments
from backend.workspace.connection import build_agent_connection_request
from editor_state_completion import bound_editor_readback, fresh_play_mode_readback_arguments, verified_editor_receipt
from editor_state_completion import connected_manager_receipt, interrupted_editor_readback
from external_tool_result_contract import build_external_tool_error
from prepared_shader_tuning_writes import canonical_storage_value as shader_storage_value
from vrchat_blendshape_agent import Settings, UnityMcpError, invoke_unity_mcp

if TYPE_CHECKING:
    from mcp_resource_registry import McpResourceRegistry

load_dashboard_settings: Callable[[Any], Settings]
to_artifact_url: Callable[[str, Path], str]
resource_registry: McpResourceRegistry | None
reconcile_gesture_manager_pending_recovery: Callable[[dict[str, Any], dict[str, Any]], Any]

GESTURE_MANAGER_ENTER_PLAY_MODE_TIMEOUT_SECONDS = 45.0
GESTURE_MANAGER_ENTER_PLAY_MODE_POLL_SECONDS = 0.25


def world_observation_sync(params, command):
    settings = load_dashboard_settings(build_agent_connection_request(params))
    request = {key: params[key] for key in ("scenePath", "objectPath", "fields") if key in params}
    return ensure_dict_payload(backend_values.extract_tool_result_payload(
        invoke_unity_mcp(settings, command, request)), "World runtime observation")


def prepare_runtime_observation_request(arguments, _preview):
    from runtime_observation import core_artifact_root, prepare_request
    if "waitForResult" in arguments:
        raise ValueError("waitForResult requires native turn supervision. Poll the returned jobId on this interface.")
    request = prepare_request(arguments, core_artifact_root())
    prepared = {**arguments, **request}
    return prepared, {"ok": True, "request": request, "persistent": False}


def observation_core_arguments(arguments):
    from runtime_observation import PUBLIC_KEYS, OPTIONAL_KEYS
    return {key: arguments[key] for key in (*PUBLIC_KEYS, *OPTIONAL_KEYS, "jobId", "outputDirectory") if key in arguments}


def runtime_observation_start_sync(arguments):
    from runtime_observation import validate_start_result
    request = observation_core_arguments(arguments)
    settings = load_dashboard_settings(build_agent_connection_request(arguments))
    result = ensure_dict_payload(backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, "vrc_start_runtime_observation", request, preserve_tool_error=True)), "runtime observation")
    result = validate_start_result(result, request)
    if str(result.get("status") or "").casefold() == "pending":
        # The Core start call has verified the initial parameter readback and
        # registered the job; sampling completion belongs to the read-only
        # status path and must not be folded into this write transaction.
        result.update({"ok": True, "verified": False, "mutationStarted": True,
                       "commitState": "pending", "readbackState": "pending",
                       "retryable": False})
        project_path = str(getattr(settings, "unity_project_path", "") or "").strip()
        if project_path:
            result["nextAction"] = {
                "tool": "vrcforge_get_runtime_observation",
                "arguments": {"projectPath": project_path, "jobId": result["jobId"],
                              "avatarPath": result["avatarPath"],
                              **({"stateDetail": "inline"} if arguments.get("stateDetail") == "inline" else {}),
                              **({"executionTarget": arguments["executionTarget"]} if "executionTarget" in arguments else {})},
            }
    return result


def runtime_observation_status_sync(arguments):
    from runtime_observation import state_detail, state_selection
    from runtime_state_resources import project_receipt
    detail = state_detail(arguments)
    selection = state_selection(arguments)
    result = runtime_observation_status_raw(arguments)
    if result.get("schema") == BLENDSHAPE_REPAIR_SCHEMA or result.get("framesDeferred"):
        return result
    # The Core receipt is historical job evidence; enrich a returned copy so
    # paging hints and source payloads remain immutable across projections.
    result = dict(result)
    # Preserve a terminal Core read error before projection.  A selector cannot
    # be applied when the Editor no longer has the observation job's frames;
    # otherwise it masks the actionable Core error with state_selection_no_frames.
    # Partial/failed receipts that still contain frame evidence continue through
    # the existing projection path.
    frames = result.get("frames")
    if result.get("ok") is False and (not isinstance(frames, list) or not frames):
        return result
    if result.get("taskCount", 0) > 1:
        # A completed run lists sibling receipts, but only this task's frames were returned.
        result["coverageScope"] = "current_task_only"
    if result.get("runStatus") == "completed" and result["taskIndex"] + 1 < result["taskCount"]:
        following = result["taskReceipts"][result["taskIndex"] + 1]
        result["nextTaskRequest"] = {"tool": "vrcforge_get_runtime_observation", "arguments": {
            "jobId": following["jobId"], "avatarPath": result["avatarPath"]}}
    for key in ("nextRequest", "nextTaskRequest"):
        if isinstance(result.get(key), dict):
            continuation = dict(result[key]["arguments"])
            continuation.setdefault("stateDetail", detail)
            continuation.update({k: arguments[k] for k in ("projectPath", "executionTarget", "stateSelection") if k in arguments})
            result[key] = {**result[key], "arguments": continuation}
    return project_receipt(resource_registry, result, arguments.get("executionTarget"), state_detail=detail, state_selection=selection)


def runtime_observation_status_raw(arguments):
    from runtime_observation import core_artifact_root, publish_artifact_copies
    settings = load_dashboard_settings(build_agent_connection_request(arguments))
    with bound_editor_readback(arguments):
        result = ensure_dict_payload(backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, "vrc_get_runtime_observation", {key: arguments[key] for key in ("jobId", "avatarPath", "detailPage") if key in arguments}, preserve_tool_error=True)), "runtime observation status")
    if result.get("schema") == BLENDSHAPE_REPAIR_SCHEMA:
        return result
    if result.get("status") == "completed":
        from runtime_observation import validate_result
        from runtime_frame_resources import status_png_reader
        read_png = status_png_reader()
        result = validate_result(result, {"jobId": arguments["jobId"], "avatarPath": arguments["avatarPath"],
            "frameCount": result.get("requestedFrameCount"), "width": result.get("width"), "height": result.get("height"),
            "outputDirectory": str(core_artifact_root() / "runtime-observations" / arguments["jobId"]),
            "parameterSteps": result.get("parameterSteps", []), "rendererProbes": result.get("rendererProbes", []),
            "stateBatch": result.get("stateBatch")}, read_png=read_png)
    if result.get("ok") is True and result.get("verified") is True and result.get("status") == "completed":
        from runtime_frame_resources import publish_verified_frames
        from runtime_observation import frame_images
        source = core_artifact_root() / "runtime-observations"
        images = {**result, "frames": list(frame_images(result["frames"]))}
        images["frames"] = publish_artifact_copies(images, source,
            unity_results.DASHBOARD_ARTIFACTS_DIR / "latest" / "runtime-observations", read_png=read_png)
        published = iter(publish_verified_frames(resource_registry, images, source,
            arguments.get("executionTarget"), read_png=read_png))
        for frame in result["frames"]:
            frame.update(next(published))
            if "additionalViews" in frame:
                frame["additionalViews"] = [next(published) for _ in frame["additionalViews"]]
    elif (raw_status := str(result.get("status") or "").casefold()) in {"partial", "failed", "cancelled", "canceled"}:
        # Terminal incomplete/cancelled observations never prove full coverage.
        task_errors = [str(r.get("error") or "") for r in result.get("taskReceipts") or () if isinstance(r, dict) and r.get("error")]
        errors = ([str(result["error"])] if result.get("error") else []) + task_errors
        cancelled = raw_status in {"cancelled", "canceled"} or (bool(errors) and all(err == "cancelled_by_user" for err in errors))
        result["ok"] = False
        result["verified"] = False
        result.setdefault("mutationStarted", True)
        result.setdefault("commitState", "partial" if raw_status == "partial" else ("cancelled" if cancelled else "failed"))
        result.setdefault("readbackState", "cancelled" if cancelled else "failed")
        if cancelled:
            result.setdefault("cancelled", True)
            result.setdefault("reason", "cancelled_by_user")
    for frame in result.get("frames", []):
        if isinstance(frame, dict):
            for image in (frame, *frame.get("additionalViews", [])):
                if image.get("imagePath"):
                    image["imageUrl"] = to_artifact_url(image.get("artifactImagePath") or image["imagePath"], unity_results.DASHBOARD_ARTIFACTS_DIR)
    result.setdefault("ok", True)
    return result


def runtime_observation_finalize(arguments, _baseline, result):
    from runtime_observation import validate_result
    if result.get("ok") is False:
        return result
    deadline = time.monotonic() + float(arguments["durationSeconds"]) + 10
    while time.monotonic() <= deadline:
        if stopped := interrupted_editor_readback(result, {}):
            return stopped
        status = runtime_observation_status_raw(arguments)
        if status.get("status") != "pending":
            completed = validate_result(status, arguments)
            from runtime_observation import state_detail, state_selection
            from runtime_state_resources import project_receipt
            detail = state_detail(arguments)
            selection = state_selection(arguments)
            # Validate the complete raw receipt before exposing either projection.
            projected = project_receipt(resource_registry, completed, arguments.get("executionTarget"), state_detail=detail, state_selection=selection)
            initial = project_receipt(resource_registry, result, arguments.get("executionTarget"), state_detail=detail, state_selection=selection)
            result.clear()
            result.update(initial)
            result["completionVerification"] = projected
            return projected
        time.sleep(.1)
    from runtime_observation import state_detail, state_selection
    from runtime_state_resources import project_receipt
    initial = project_receipt(resource_registry, result, arguments.get("executionTarget"), state_detail=state_detail(arguments), state_selection=state_selection(arguments))
    result.clear()
    result.update(initial)
    return {"ok": False, "schema": "vrcforge.runtime_observation.v1", "jobId": arguments["jobId"], "status": "pending", "verified": False,
            "mutationStarted": True, "commitState": "unknown", "error": "Observation is not terminal; query the existing job with the same identity, do not repeat start.", "retryable": False}


def gesture_manager_set_parameter_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    request = gesture_manager_control_arguments(params)
    parameter_name = request.get("parameterName")
    if "menuPath" not in request and not parameter_name:
        return {
            "ok": False,
            "errorCode": "gesture_manager_parameter_name_required",
            "error": "parameterName is required.",
            "mutationStarted": False,
            "committed": False,
            "commitState": "not_started",
        }
    if "menuPath" not in request and "value" not in params:
        return {
            "ok": False,
            "errorCode": "gesture_manager_parameter_value_required",
            "error": "value is required.",
            "mutationStarted": False,
            "committed": False,
            "commitState": "not_started",
        }
    settings = load_dashboard_settings(build_agent_connection_request(params))
    response = invoke_unity_mcp(settings, "vrc_gesture_manager_set_parameter", request, preserve_tool_error=True)
    payload = ensure_dict_payload(backend_values.extract_tool_result_payload(response), "Gesture Manager parameter write")
    if response.exit_code != 0:
        return {**payload, "ok": False}
    payload.setdefault("ok", True)
    bound = (payload.get("ok") is True and payload.get("persistent") is False and payload.get("committed") is True
             and payload.get("managerPath") and payload.get("avatarPath")
             and (not request["avatarPath"] or payload["avatarPath"].strip("/") == request["avatarPath"].strip("/")))
    if "menuPath" in request:
        matches = bool(bound and payload.get("menuPath") == request["menuPath"] and payload.get("readbackVerified") is True)
        payload.update(readbackVerified=matches, operationStatus="success" if matches else "partial",
                       commitState="complete" if matches else "partial")
        payload["readback"] = {key: value for key, value in payload.items() if key not in {"ok", "readback"}}
    elif bound and payload.get("parameterName") == parameter_name:
        values = (request["value"], payload.get("requestedValue"), payload.get("afterValue"))
        if all(type(value) in (int, float) for value in values):
            try:
                requested, reported, observed = (shader_storage_value(value) for value in values)
            except (ValueError, OverflowError):
                pass
            else:
                matches = requested == reported == observed
                payload.update(
                    readbackVerified=matches, operationStatus="success" if matches else "partial",
                    commitState="complete" if matches else "partial",
                    readback={key: payload[key] for key in ("managerPath", "avatarPath", "parameterName", "requestedValue", "afterValue")},
                )
    return payload


def prepare_play_mode_transition_request(
    params: dict[str, Any], caller_preview: Any, *, required_scope: str,
) -> tuple[dict[str, Any], Any]:
    """Retain the pre-transition arguments."""
    del required_scope
    return copy.deepcopy(params or {}), caller_preview


def gesture_manager_enter_play_mode_sync(params: dict[str, Any]) -> dict[str, Any]:
    """Start GM through its Core atom; authoritative connection readback runs after plan scope."""

    params = params or {}
    request = {
        "avatarPath": str(params.get("avatar_path") or params.get("avatarPath") or ""),
    }
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(
                settings,
                "vrc_gesture_manager_enter_play_mode",
                request,
                preserve_tool_error=True,
            )
        ),
        "Gesture Manager Play Mode entry",
    )
    payload["projectPlayCallbacksMayPersistAssets"] = True
    payload["assetRollbackClaimed"] = False
    payload.setdefault("ok", True)
    return payload


def set_play_mode_finalize(arguments: dict[str, Any], _baseline: dict[str, Any], result: Any) -> dict[str, Any]:
    initial = dict(result) if isinstance(result, dict) else {"ok": False, "error": str(result)}
    if initial.get("ok") is False:
        return initial
    requested = arguments.get("isPlaying", arguments.get("is_playing"))
    if not isinstance(requested, bool):
        raise ValueError("isPlaying must be boolean for independent readback.")
    deadline = time.monotonic() + GESTURE_MANAGER_ENTER_PLAY_MODE_TIMEOUT_SECONDS
    expected = initial.get("before") if initial.get("playModePreserved") else requested
    last_status = {}
    while time.monotonic() <= deadline:
        if stopped := interrupted_editor_readback(initial, last_status):
            return stopped
        try:
            readback_arguments = fresh_play_mode_readback_arguments(arguments, unity_editor.list_execution_targets_sync)
            with bound_editor_readback(readback_arguments) as identity_verification:
                settings = load_dashboard_settings(build_agent_connection_request(readback_arguments))
                last_status = unity_shaders.capture_scene_view_status_direct(settings, require_play_mode=False)
        except UnityMcpError:
            last_status = {}
        if last_status.get("ok") is not False and last_status.get("isPlayMode") is expected:
            facts = {"isPlayMode": last_status["isPlayMode"], "requested": requested}
            if initial.get("playModePreserved"):
                facts.update(playModePreserved=True, pausedAtRequest=initial.get("isPaused"))
            # Play and Edit may have different active scenes. Preserve both
            # observations without attributing an edit to the transition.
            if isinstance(initial.get("sceneDirtyBefore"), bool):
                facts["sceneDirtyBefore"] = initial["sceneDirtyBefore"]
            if isinstance(last_status.get("sceneDirty"), bool):
                facts["sceneDirty"] = last_status["sceneDirty"]
            receipt = verified_editor_receipt(facts, initial, identity_verification)
            if not requested and facts.get("sceneDirty") is True:
                receipt["summary"] = "当前处于编辑模式，活动场景有未保存的修改。"
            return receipt
        time.sleep(GESTURE_MANAGER_ENTER_PLAY_MODE_POLL_SECONDS)
    return dict(ok=False, **build_external_tool_error(
        error="The requested Editor state was not independently observed before the bounded wait expired.",
        error_code="editor_state_readback_timeout", failure_layer="unity_editor_state",
        failure_phase="state_readback", operation_kind="write", tool="vrcforge_set_play_mode",
        tool_routing_started=True, mutation_started=True, committed=None, commit_state="unknown",
        retryable=False, checkpoint_recovery_required=False, temporary_cleanup_required=False,
        raw_result=last_status,
    ))


def _scene_view_display_sync(params: dict[str, Any], core_tool: str) -> dict[str, Any]:
    settings = load_dashboard_settings(build_agent_connection_request(params))
    response = invoke_unity_mcp(settings, core_tool, {}, preserve_tool_error=True)
    payload = ensure_dict_payload(backend_values.extract_tool_result_payload(response), "Scene View display")
    if response.exit_code != 0:
        return {**payload, "ok": False}
    payload.setdefault("ok", True)
    return payload


def select_scene_object_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    object_path = str(
        params.get("game_object_path")
        or params.get("gameObjectPath")
        or params.get("objectPath")
        or ""
    )
    if not object_path:
        return {
            "ok": False,
            "errorCode": "gameobject_path_required",
            "error": "gameObjectPath is required.",
            "mutationStarted": False,
            "committed": False,
            "commitState": "not_started",
        }
    settings = load_dashboard_settings(build_agent_connection_request(params))
    response = invoke_unity_mcp(settings, "vrc_select_scene_object", {"gameObjectPath": object_path}, preserve_tool_error=True)
    payload = ensure_dict_payload(backend_values.extract_tool_result_payload(response), "select scene object")
    if response.exit_code != 0:
        return {**payload, "ok": False}
    payload.setdefault("ok", True)
    if payload.get("ok") is True and payload.get("persistent") is False and payload.get("committed") is True:
        resolved = payload.get("gameObjectPath")
        requested = object_path.replace("\\", "/").strip("/")
        if isinstance(resolved, str) and resolved and isinstance(payload.get("selectedAfter"), str):
            # Core accepts a unique leaf as well as a full Unity hierarchy path.
            target_matches = resolved == requested or ("/" not in requested and resolved.rsplit("/", 1)[-1] == requested)
            matches = target_matches and payload["selectedAfter"] == resolved
            payload.update(
                readbackVerified=matches, operationStatus="success" if matches else "partial",
                commitState="complete" if matches else "partial",
                readback={"gameObjectPath": resolved, "selectedAfter": payload["selectedAfter"]},
            )
    return payload


def set_play_mode_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    if "isPlaying" in params:
        requested = params.get("isPlaying")
    else:
        requested = params.get("is_playing")
    if not isinstance(requested, bool):
        return {
            "ok": False,
            "errorCode": "play_mode_target_required",
            "error": "isPlaying must be a boolean.",
            "mutationStarted": False,
            "committed": False,
            "commitState": "not_started",
        }
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(
                settings,
                "vrc_set_play_mode",
                {"isPlaying": requested, **({"playModeTransitionId": params["playModeTransitionId"]}
                                         if "playModeTransitionId" in params else {})},
                preserve_tool_error=True,
            )
        ),
        "set Play Mode",
    )
    payload["projectPlayCallbacksMayPersistAssets"] = True
    payload["assetRollbackClaimed"] = False
    payload.setdefault("ok", True)
    return payload


def gesture_manager_status_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    include_parameters = bool(params.get("include_parameters", params.get("includeParameters", False)))
    parameter_names = params.get("parameter_names", params.get("parameterNames", []))
    if not isinstance(parameter_names, list):
        return {
            "ok": False,
            "errorCode": "gesture_manager_parameter_names_invalid",
            "error": "parameterNames must be an array of exact parameter names.",
            "failureLayer": "external_tool_arguments",
            "failurePhase": "argument_validation",
            "toolRoutingStarted": False,
            "mutationStarted": False,
            "committed": False,
            "commitState": "not_started",
            "commitStateKnown": True,
        }
    parameter_names = [str(item).strip() for item in parameter_names if str(item).strip()]
    if len(parameter_names) > 128:
        return {
            "ok": False,
            "errorCode": "gesture_manager_parameter_names_too_many",
            "error": "parameterNames accepts at most 128 exact names per call.",
            "failureLayer": "external_tool_arguments",
            "failurePhase": "argument_validation",
            "toolRoutingStarted": False,
            "mutationStarted": False,
            "committed": False,
            "commitState": "not_started",
            "commitStateKnown": True,
        }
    parameter_prefix = str(params.get("parameter_prefix", params.get("parameterPrefix", "")) or "").strip()
    if len(parameter_prefix) > 256:
        return {
            "ok": False,
            "errorCode": "gesture_manager_parameter_prefix_too_long",
            "error": "parameterPrefix accepts at most 256 characters.",
            "failureLayer": "external_tool_arguments",
            "failurePhase": "argument_validation",
            "toolRoutingStarted": False,
            "mutationStarted": False,
            "committed": False,
            "commitState": "not_started",
            "commitStateKnown": True,
        }
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(
                settings,
                "vrc_capture_scene_view",
                {
                    "statusOnly": True,
                    "requirePlayMode": False,
                    "avatarPath": str(params.get("avatar_path") or params.get("avatarPath") or ""),
                    "includeGestureManagerParameters": include_parameters,
                    "gestureManagerParameterNames": parameter_names,
                    "gestureManagerParameterPrefix": parameter_prefix,
                },
                preserve_tool_error=True,
            )
        ),
        "Gesture Manager runtime status",
    )
    status = payload.get("gestureManager")
    if not isinstance(status, dict):
        return {
            "ok": False,
            "errorCode": "gesture_manager_runtime_status_unavailable",
            "error": "The running Unity Core does not expose Gesture Manager runtime status.",
            "failureLayer": "unity_core_capability",
            "failurePhase": "runtime_status_read",
            "toolRoutingStarted": True,
            "mutationStarted": False,
            "committed": False,
            "commitState": "not_started",
            "commitStateKnown": True,
            "captureStatus": payload,
        }
    requested_avatar = str(params.get("avatar_path") or params.get("avatarPath") or "").strip("/")
    if requested_avatar:
        managers = [
            item for item in status.get("managers", [])
            if isinstance(item, dict)
            and str(item.get("avatarPath") or "").strip("/") == requested_avatar
        ]
        status = {**status, "managerCount": len(managers), "detected": bool(managers), "managers": managers}
    if parameter_names or parameter_prefix or include_parameters:
        names = set(parameter_names)

        def priority(row):
            name = row.get("name", "")
            return 0 if name in names else 1 if parameter_prefix and name.startswith(parameter_prefix) else 2

        for manager in status.get("managers", []):
            if isinstance(manager, dict) and isinstance(manager.get("runtimeParameters"), list):
                rows = manager.pop("runtimeParameters")
                # Keep the full list and menu available at their original JSON pointers.
                ordered = {"runtimeParameters": sorted(rows, key=priority), **manager}
                manager.clear()
                manager.update(ordered)
    result = {"ok": True, **status}
    reconcile_gesture_manager_pending_recovery(params, result)
    return result


def gesture_manager_enter_play_mode_finalize(
    arguments: dict[str, Any],
    _baseline: dict[str, Any],
    result: Any,
) -> dict[str, Any]:
    """Wait outside the one-use Core plan and return only GM connection identity."""

    initial = dict(result) if isinstance(result, dict) else {"ok": False, "error": str(result)}
    if initial.get("ok") is False:
        return initial

    avatar_path = str(
        arguments.get("avatar_path") or arguments.get("avatarPath") or initial.get("avatarPath") or ""
    ).strip("/")
    deadline = time.monotonic() + GESTURE_MANAGER_ENTER_PLAY_MODE_TIMEOUT_SECONDS
    last_status: dict[str, Any] = {}
    last_exception: UnityMcpError | None = None
    while time.monotonic() <= deadline:
        if stopped := interrupted_editor_readback(initial, last_status):
            return stopped
        try:
            # Entering Play Mode can domain-reload Unity and replace only the
            # Core instance identity.  Refresh the project-scoped target before
            # readback so the postcondition validates the live Core, while the
            # project/PID/process lifetime remains unchanged.
            readback_arguments = fresh_play_mode_readback_arguments(
                arguments, unity_editor.list_execution_targets_sync
            )
            with bound_editor_readback(readback_arguments) as identity_verification:
                status = gesture_manager_status_sync(
                    {**readback_arguments, "avatarPath": avatar_path, "includeParameters": False}
                )
            last_status = dict(status) if isinstance(status, dict) else {}
            last_exception = None
        except UnityMcpError as exc:
            last_exception = exc
            last_status = {}
        else:
            entry_error_code = str(last_status.get("enterPlayModeErrorCode") or "").strip()
            if entry_error_code:
                return dict(ok=False, **build_external_tool_error(
                    error=str(last_status.get("enterPlayModeError") or "Gesture Manager module connection failed."),
                    error_code=entry_error_code,
                    failure_layer="unity_core_gesture_manager",
                    failure_phase="module_connection_readback",
                    operation_kind="write",
                    tool="vrcforge_gesture_manager_enter_play_mode",
                    tool_routing_started=True,
                    mutation_started=True,
                    committed=False,
                    commit_state="partial",
                    retryable=False,
                    checkpoint_recovery_required=False,
                    temporary_cleanup_required=False,
                    raw_result=last_status,
                ))

            receipt = connected_manager_receipt(initial, last_status, avatar_path, identity_verification)
            if receipt:
                return receipt

        time.sleep(GESTURE_MANAGER_ENTER_PLAY_MODE_POLL_SECONDS)

    return dict(ok=False, **build_external_tool_error(
        error="Gesture Manager did not report one connected target avatar before the bounded wait expired.",
        error_code="gesture_manager_connection_readback_timeout",
        failure_layer="unity_core_gesture_manager",
        failure_phase="module_connection_readback",
        operation_kind="write",
        tool="vrcforge_gesture_manager_enter_play_mode",
        tool_routing_started=True,
        mutation_started=True,
        committed=None,
        commit_state="unknown",
        retryable=False,
        checkpoint_recovery_required=False,
        temporary_cleanup_required=False,
        raw_result=last_status or None,
        exception=last_exception,
    ))
