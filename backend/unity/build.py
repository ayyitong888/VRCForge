"""Local build, avatar upload and constraint conversion operations."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from agent_tool_result_contract import pending_execution_receipt
from backend.common import values as backend_values
from backend.common.values import ensure_dict_payload
from backend.diagnostics.dispatch_timing import job_wait, tool_interval
from backend.unity import job_status as unity_job_status
from backend.workspace.connection import build_agent_connection_request
from unity_mcp_core_client import APP_AVATAR_UPLOAD_POLL_LANE, UnityMcpCoreClient
from unity_mcp_core_auth import UnityMcpCoreConnectionError, UnityMcpCoreError
from vrchat_blendshape_agent import Settings, invoke_unity_mcp

load_dashboard_settings: Callable[[Any], Settings]
BUILD_TEST_STATUS_TOOL = "vrcforge_get_build_test_status"
AVATAR_UPLOAD_STATUS_TOOL = "vrcforge_get_avatar_upload_status"
_AVATAR_UPLOAD_ACTIVE_PHASES = ("pending", "initializing_sdk", "building", "uploading")


WORLD_BUILD = "vrc_build_test_world"
AVATAR_BUILD = "vrc_build_test_avatar"


def build_test_world_execution_plan(params):
    count = params.get("clientCount")
    if type(count) is not int or not 1 <= count <= 8:
        raise ValueError("clientCount must be an integer from 1 through 8.")
    request = {key: str(params.get(key) or "").strip() for key in ("projectPath", "scenePath")}
    if not all(request.values()):
        raise ValueError("projectPath and scenePath are required.")
    return [(WORLD_BUILD, {**request, "clientCount": count})]


def build_test_world_sync(params):
    tool, request = build_test_world_execution_plan(params)[0]
    settings = load_dashboard_settings(build_agent_connection_request(params))
    return ensure_dict_payload(backend_values.extract_tool_result_payload(
        invoke_unity_mcp(settings, tool, request)), "World Build & Test")


def world_readiness_sync(params):
    settings = load_dashboard_settings(build_agent_connection_request(params))
    request = {"scenePath": params["scenePath"], "maxErrors": params.get("maxErrors", 50)}
    return ensure_dict_payload(backend_values.extract_tool_result_payload(
        invoke_unity_mcp(settings, "vrc_world_build_readiness", request)), "World Builder diagnostics")


def build_test_avatar_execution_plan(
    params: dict[str, Any],
) -> list[tuple[str, dict[str, Any]]]:
    request = dict(params or {})
    return [
        (
            "vrc_build_test_avatar",
            {
                "projectPath": str(
                    request.get("projectPath") or request.get("project_path") or ""
                ).strip(),
                "avatarPath": str(
                    request.get("avatarPath") or request.get("avatar_path") or ""
                ).strip(),
            },
        )
    ]


def build_test_avatar_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    project_path = str(params.get("projectPath") or params.get("project_path") or "").strip()
    if not project_path:
        raise RuntimeError("projectPath is required to start local Build & Test.")
    avatar_path = str(params.get("avatarPath") or params.get("avatar_path") or "").strip()
    if not avatar_path:
        raise RuntimeError("avatarPath is required to start local Build & Test.")
    settings = load_dashboard_settings(build_agent_connection_request(params))
    return ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(
                settings,
                "vrc_build_test_avatar",
                {"projectPath": project_path, "avatarPath": avatar_path},
            )
        ),
        "local Build & Test start",
    )


def _build_test_status_context(params: dict[str, Any]) -> tuple[Settings, str]:
    params = params or {}
    job_id = str(params.get("jobId") or params.get("job_id") or "").strip().lower()
    if len(job_id) != 32 or any(character not in "0123456789abcdef" for character in job_id):
        raise RuntimeError("jobId must be exactly 32 hexadecimal characters.")
    return load_dashboard_settings(build_agent_connection_request(params)), job_id


def get_build_test_status_sync(params: dict[str, Any]) -> dict[str, Any]:
    return _read_build_test_status(*_build_test_status_context(params), _build_tool(params))


def _build_tool(params):
    tool = params.get("buildTool", AVATAR_BUILD)
    if tool not in (WORLD_BUILD, AVATAR_BUILD):
        raise ValueError("Unknown local build tool.")
    return tool


def _check_build_result(payload, settings, job_id, tool):
    unity_job_status._require_unity_job_identity(payload, job_id, tool)
    if payload.get("buildTool", AVATAR_BUILD) != tool or (
        tool == WORLD_BUILD and unity_job_status.job_project(payload) != unity_job_status.job_project(
            {"projectPath": str(settings.unity_project_path)})
    ):
        raise RuntimeError("Local build result belongs to another tool or project.")


def _read_build_test_status(settings: Settings, job_id: str, tool=AVATAR_BUILD) -> dict[str, Any]:
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(
                settings,
                tool,
                {"jobId": job_id},
                execution_context={"lane": "app_build_test_poll"},
            )
        ),
        "local Build & Test status",
    )
    _check_build_result(payload, settings, job_id, tool)
    return payload


def wait_build_test_status_sync(params: dict[str, Any]) -> dict[str, Any]:
    """Use the terminal event and read the retained job once after a disconnect or deadline."""
    tool = _build_tool(params)
    settings, job_id = _build_test_status_context(params)
    try:
        with job_wait("buildTest", job_id):
            signal = UnityMcpCoreClient(settings.unity_project_path, timeout_seconds=182)._request(
                "server/wait-build-test", {"jobId": job_id}, execution_context={"lane": "app_build_test_poll"},
            )
    except UnityMcpCoreConnectionError as error:
        signal = getattr(error, "details", {})
    signal = ensure_dict_payload(signal, "local Build & Test completion event")
    if signal.get("status") == "completed":
        payload = ensure_dict_payload(signal.get("result"), "local Build & Test result")
        _check_build_result(payload, settings, job_id, tool)
        return payload
    with tool_interval("retainedJobReadback"):
        retained = _read_build_test_status(settings, job_id, tool)
    if observation := signal.get("newUnityWindows"):
        if later := retained.get("newUnityWindows"):
            observation = {**observation, **later, "windows": [*observation.get("windows", ()), *later.get("windows", ())]}
        retained["newUnityWindows"] = observation
        if initial_images := signal.get("content"):
            retained["content"] = [*initial_images, *retained.get("content", ())]
    return retained


def stop_build_test(project_root: str, *, session_id: str, turn_id: str, client_turn_id: str) -> dict[str, bool]:
    # Core acknowledges a signal to its job owner. Only a later job receipt verifies restoration.
    try:
        acknowledged = UnityMcpCoreClient(project_root, timeout_seconds=5).stop_build_test(
            session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
        )
    except (UnityMcpCoreError, OSError):
        acknowledged = False
    return {"unityStopRequested": True, "unityStopAcknowledged": acknowledged}


def avatar_upload_readiness_sync(params: dict[str, Any]) -> dict[str, Any]:
    request = _avatar_upload_core_request(params)
    settings = load_dashboard_settings(build_agent_connection_request(params or {}))
    result = ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(settings, "vrc_avatar_upload_readiness", request)
        ),
        "VRChat avatar upload readiness",
    )
    return _with_avatar_upload_readiness_cause(result, request=request)


def _with_avatar_upload_readiness_cause(
    payload: dict[str, Any],
    *,
    request: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Expose exact domain readiness facts to both internal and external agents."""

    result = dict(payload or {})
    ready = result.get("ready") is True
    blockers = [
        str(item).strip()
        for item in result.get("blockingReasons", [])
        if str(item).strip()
    ] if isinstance(result.get("blockingReasons"), list) else []
    sdk_user_id = str(result.get("sdkUserId") or "").strip()
    platform = str(result.get("platform") or "").strip()
    request_platforms = (request or {}).get("platforms")
    requested_platforms = (
        list(request_platforms)
        if isinstance(request_platforms, (list, tuple))
        else []
    )
    play_mode_stopped = "Unity Play Mode must be stopped before upload." not in blockers
    platform_matches = (
        len(requested_platforms) == 1
        and isinstance(requested_platforms[0], str)
        and requested_platforms[0].strip() == platform
    )
    sdk_user_authenticated = bool(sdk_user_id)

    result["observed"] = {
        "ready": ready,
        "playModeStopped": play_mode_stopped,
        "sdkUserAuthenticated": sdk_user_authenticated,
        "sdkUserId": sdk_user_id,
        "canPublishAvatars": result.get("canPublishAvatars") is True,
        "activePlatform": platform,
        "requestedPlatforms": requested_platforms,
        "platformRequestMatchesActiveTarget": platform_matches,
        "builderAvailable": result.get("builderAvailable") is True,
        "builderBuildState": str(result.get("builderBuildState") or ""),
        "builderUploadState": str(result.get("builderUploadState") or ""),
    }
    result["expected"] = {
        "ready": True,
        "blockingReasons": [],
        "playModeStopped": True,
        "sdkUserAuthenticated": True,
        "canPublishAvatars": True,
        "requestedPlatforms": [platform] if platform else [],
        "platformRequestMatchesActiveTarget": True,
    }
    result["delta"] = {
        "blockingReasonCount": len(blockers),
        "blockingReasons": blockers,
        "playModeMustStop": not play_mode_stopped,
        "sdkUserAuthenticationMissing": not sdk_user_authenticated,
        "publishPermissionMissing": result.get("canPublishAvatars") is not True,
        "platformRequestMismatch": not platform_matches,
        "actualRequestedPlatforms": requested_platforms,
        "expectedRequestedPlatforms": [platform] if platform else [],
    }
    result["recovery"] = {
        "required": False,
        "reason": "Readiness inspection is read-only; no build or upload mutation started.",
    }

    if ready:
        result["nextAction"] = (
            "Bind the avatar identity, current pipeline ID, SDK user, and platform "
            "into the separately approved build-and-upload call."
        )
        return result

    next_actions: list[str] = []
    for blocker in blockers:
        if blocker == "Unity Play Mode must be stopped before upload.":
            action = "Stop Unity Play Mode, then rerun upload readiness."
        elif blocker == "The VRChat SDK has no authenticated current user.":
            action = "Authenticate the intended avatar owner in the VRChat SDK, then rerun upload readiness."
        elif blocker == "The requested platform must equal Unity's current active build target.":
            target = platform or "the reported active Unity build target"
            action = f"Set platforms to the active Unity build target ({target}), then rerun upload readiness."
        elif blocker == "The VRChat SDK builder or uploader is not idle.":
            action = "Wait for the VRChat SDK builder and uploader to become Idle, then rerun readiness."
        elif blocker == "Unity is compiling or updating the AssetDatabase.":
            action = "Wait for Unity compilation and AssetDatabase updates to finish, then rerun readiness."
        else:
            action = f"Resolve readiness blocker: {blocker}"
        if action not in next_actions:
            next_actions.append(action)

    result["failureLayer"] = "vrchat_sdk_upload_readiness"
    result["failurePhase"] = "inspect"
    result["failureCause"] = {
        "code": "avatar_upload_readiness_blocked",
        "message": (
            "; ".join(blocker.rstrip(".") for blocker in blockers) + "."
            if blockers
            else "Avatar upload readiness returned ready=false."
        ),
        "reasons": blockers,
    }
    result["rootCause"] = {
        "code": "avatar_upload_readiness_blocked",
        "blockingReasons": blockers,
    }
    result["causeChain"] = [
        {
            "order": index + 1,
            "cause": blocker,
            "effect": "Upload readiness remains false; build and upload mutation is not authorized.",
        }
        for index, blocker in enumerate(blockers)
    ]
    result["nextAction"] = next_actions
    return result


def read_vrchat_sdk_builder_alerts_sync(params: dict[str, Any]) -> dict[str, Any]:
    source = dict(params or {})
    if source.get("scenePath"):
        return world_readiness_sync(source)
    avatar_path = str(source.get("avatarPath") or source.get("avatar_path") or "").strip()
    if not avatar_path:
        raise RuntimeError("avatarPath is required.")
    settings = load_dashboard_settings(build_agent_connection_request(source))
    return ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(
                settings,
                "vrc_read_vrchat_sdk_builder_alerts",
                {"avatarPath": avatar_path},
            )
        ),
        "VRChat SDK Builder cached alerts",
    )


def build_and_upload_avatar_execution_plan(
    params: dict[str, Any],
) -> list[tuple[str, dict[str, Any]]]:
    return [("vrc_build_and_upload_avatar", _avatar_upload_core_request(params))]


def build_and_upload_avatar_sync(params: dict[str, Any]) -> dict[str, Any]:
    request = _avatar_upload_core_request(params)
    settings = load_dashboard_settings(build_agent_connection_request(params or {}))
    result = ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(settings, "vrc_build_and_upload_avatar", request)
        ),
        "VRChat avatar upload start",
    )
    project_path = request.get("projectPath")
    if (project_path and result.get("ok") is True and result.get("jobId")
            and result.get("status") in _AVATAR_UPLOAD_ACTIVE_PHASES and pending_execution_receipt(result) is result):
        result["nextAction"] = {
            "tool": AVATAR_UPLOAD_STATUS_TOOL,
            "arguments": {"projectPath": project_path, "jobId": result["jobId"]},
        }
    return result


def get_avatar_upload_status_sync(params: dict[str, Any]) -> dict[str, Any]:
    job_id = str((params or {}).get("jobId") or (params or {}).get("job_id") or "").strip().lower()
    if len(job_id) != 32 or any(character not in "0123456789abcdef" for character in job_id):
        raise RuntimeError("jobId must be exactly 32 lowercase hexadecimal characters.")
    settings = load_dashboard_settings(build_agent_connection_request(params or {}))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(
                settings,
                "vrc_build_and_upload_avatar",
                {"jobId": job_id},
                execution_context={"lane": APP_AVATAR_UPLOAD_POLL_LANE},
            )
        ),
        "VRChat avatar upload status",
    )
    unity_job_status._require_unity_job_identity(payload, job_id, "vrc_build_and_upload_avatar")
    if (payload.get("ok") is True and payload.get("status") in _AVATAR_UPLOAD_ACTIVE_PHASES
            and "operationStatus" not in payload and "toolExecutionStatus" not in payload):
        # The read succeeded while the upload is still in progress.
        payload["operationStatus"] = "ok"
    return payload


def _avatar_upload_core_request(params: dict[str, Any]) -> dict[str, Any]:
    source = dict(params or {})
    request: dict[str, Any] = {}
    aliases = {
        "project_path": "projectPath",
        "avatar_path": "avatarPath",
        "upload_mode": "uploadMode",
        "build_type": "buildType",
        "expected_avatar_global_object_id": "expectedAvatarGlobalObjectId",
        "expected_current_pipeline_id": "expectedCurrentPipelineId",
        "expected_sdk_user_id": "expectedSdkUserId",
        "expected_platform": "expectedPlatform",
    }
    for alias, canonical in aliases.items():
        if canonical not in source and alias in source:
            source[canonical] = source[alias]
    for key in (
        "projectPath",
        "avatarPath",
        "uploadMode",
        "buildType",
        "platforms",
        "metadata",
        "thumbnail",
        "expectedAvatarGlobalObjectId",
        "expectedCurrentPipelineId",
        "expectedSdkUserId",
        "expectedPlatform",
    ):
        if key in source:
            request[key] = source[key]
    return request


def preview_unity_constraint_conversion_sync(params: dict[str, Any]) -> dict[str, Any]:
    request = _constraint_conversion_core_request(params)
    request["preview"] = True
    request["saveScene"] = False
    settings = load_dashboard_settings(build_agent_connection_request(params or {}))
    return ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(
                settings,
                "vrc_convert_unity_constraint",
                request,
                execution_context={"lane": "app_preview"},
            )
        ),
        "Unity constraint conversion preview",
    )


def convert_unity_constraint_execution_plan(
    params: dict[str, Any],
) -> list[tuple[str, dict[str, Any]]]:
    request = _constraint_conversion_core_request(params)
    request["preview"] = False
    request["saveScene"] = False
    return [("vrc_convert_unity_constraint", request)]


def convert_unity_constraint_sync(params: dict[str, Any]) -> dict[str, Any]:
    request = convert_unity_constraint_execution_plan(params)[0][1]
    settings = load_dashboard_settings(build_agent_connection_request(params or {}))
    return ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(settings, "vrc_convert_unity_constraint", request)
        ),
        "Unity constraint conversion",
    )


def _constraint_conversion_core_request(params: dict[str, Any]) -> dict[str, Any]:
    source = dict(params or {})
    request: dict[str, Any] = {}
    for key in (
        "projectPath",
        "scenePath",
        "avatarPath",
        "gameObjectPath",
        "componentType",
        "componentIndex",
        "expectedSceneGuid",
        "expectedAvatarGlobalObjectId",
        "expectedComponentGlobalObjectId",
    ):
        if key in source:
            request[key] = source[key]
    return request
