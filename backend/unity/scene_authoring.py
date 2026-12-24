"""Shared Unity asset creation, environment editing and asynchronous lightmap operations."""
from __future__ import annotations

from pathlib import PurePosixPath
from uuid import uuid4

from backend.common.values import extract_tool_result_payload
from backend.tools.contracts import AgentGatewayError
from backend.unity import asset_previews, checkpoint_io, editor
from backend.unity.footprint import validate_asset_footprint
from backend.unity.scene_schemas import SCENE_READ_SCHEMAS, SCENE_WRITE_SCHEMAS
from backend.workspace.connection import build_agent_connection_request
from vrchat_blendshape_agent import invoke_unity_mcp

NEW_ASSET_PATHS = {
    "vrcforge_create_animator_controller": "controllerPath",
    "vrcforge_create_material": "materialPath",
}
BAKE_START = "vrcforge_start_lightmap_bake"
BAKE_STATUS = "vrcforge_get_lightmap_bake_status"
BAKE_CANCEL = "vrcforge_cancel_lightmap_bake"


def core_name(name):
    return "vrc_" + name.removeprefix("vrcforge_")


def _arguments(schema, params):
    return {k: params[k] for k in schema["properties"] if k != "projectPath" and k in params}


def _invoke(name, params, arguments):
    settings = editor.load_dashboard_settings(build_agent_connection_request(params))
    result = invoke_unity_mcp(settings, core_name(name), arguments, preserve_tool_error=True)
    payload = extract_tool_result_payload(result)
    if not isinstance(payload, dict):
        return {"ok": False, "error": str(payload), "commitState": "unknown"}
    if result.exit_code:
        payload.update(ok=False, error=payload.get("error") or payload.get("message") or result.stderr)
    return payload


def read(name, params):
    return _invoke(name, params, _arguments(SCENE_READ_SCHEMAS[name], params))


def prepare(name, params, _preview):
    args = _arguments(SCENE_WRITE_SCHEMAS[name], params)
    if name == BAKE_START:
        args["jobId"] = uuid4().hex
    preview = asset_previews._invoke_authoritative_unity_preview(params, core_name(name), {**args, "preview": True})
    if not isinstance(preview, dict) or preview.get("ok") is not True:
        details = preview.get("structuredContent", preview) if isinstance(preview, dict) else preview
        reason = details.get("error", details) if isinstance(details, dict) else preview
        raise AgentGatewayError(f"Unity preview failed: {reason}", status_code=409)
    if preview.get("scenePath") and "scenePath" in SCENE_WRITE_SCHEMAS[name]["properties"]:
        args["scenePath"] = preview["scenePath"]
    if name in NEW_ASSET_PATHS:
        field = NEW_ASSET_PATHS[name]
        args[field] = preview[field]
    return {**params, "_authoring": {**args, "preview": False}}, preview


def plan(name, params):
    return [(core_name(name), params["_authoring"])]


def execute(name, params):
    result = _invoke(name, params, params["_authoring"])
    if result.get("ok") is not True:
        if result.get("mutationStarted") is False:
            result["checkpointRecoveryRequired"] = False
        return result
    if result.get("pending"):
        result["nextAction"] = {"tool": BAKE_STATUS, "arguments": {
            "projectPath": params["projectPath"], "jobId": result["jobId"],
        }}
        return result
    if result.get("verified") is True:
        changed = result.get("changed")
        return {**result, "readbackVerified": True,
                "mutationApplied": changed, "committed": changed, "writeOccurred": changed}
    return result


def prepare_new_asset_checkpoint(root, name, params):
    target = params["_authoring"][NEW_ASSET_PATHS[name]]
    directories = [d.as_posix() for d in PurePosixPath(target).parents if d.parts and not (root / d).exists()]
    absent = [target, target + ".meta", *(d + ".meta" for d in directories)]
    scope = {"schema": "vrcforge.asset_checkpoint_footprint.v1", "archiveFiles": [],
             "archiveAbsentFiles": absent, "archiveAbsentDirectories": directories}
    validate_asset_footprint(root, {**scope, "assetFootprint": scope}, preparing=True)
    result = checkpoint_io.prepare_unity_checkpoint_sync(root, checkpoint_files=absent)
    if result.get("ok") is True:
        result.update(assetFootprint=scope, archiveScopeReason="new_asset_and_metadata")
    return result
