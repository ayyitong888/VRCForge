"""Read scene mesh triangle counts from Unity Core and format the audit."""
from __future__ import annotations

from typing import Any

from backend.common import values as backend_values
from backend.common.values import ensure_dict_payload
from backend.unity import editor as unity_editor
from backend.workspace.connection import build_agent_connection_request
from vrchat_blendshape_agent import invoke_unity_mcp


def scan_mesh_triangles_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    request = {
        "gameObjectPath": params.get("gameObjectPath") or params.get("game_object_path") or params.get("avatarPath") or params.get("avatar_path") or "",
        "scenePath": params.get("scenePath") or params.get("scene_path") or "",
        "offset": params.get("offset", 0),
        "limit": params.get("limit", 200),
    }
    settings = unity_editor.load_dashboard_settings(build_agent_connection_request(params))
    return ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(settings, "vrc_scan_mesh_triangles", request)
        ),
        "mesh triangle scan",
    )


def build_scene_mesh_audit(validation: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
    scan = validation.get("meshTriangleScan")
    if not isinstance(scan, dict):
        return _scan_failure("Unity Core mesh scan result is missing.")
    if scan.get("ok") is False or str(scan.get("status") or "").lower() in {"failed", "error"}:
        return _scan_failure(scan.get("error") or scan.get("message") or "Unity Core mesh scan failed.")
    rows = [row for row in scan.get("rows", []) if isinstance(row, dict)]
    renderers = []
    for row in rows:
        renderer = str(row.get("gameObjectPath") or "renderer")
        renderers.append({
            "renderer": renderer,
            "rendererPath": renderer,
            "scenePath": row.get("scenePath") or "",
            "rendererComponentId": row.get("rendererComponentId") or "",
            "rendererType": row.get("rendererType") or "",
            "meshName": row.get("meshName") or "",
            "assetPath": row.get("assetPath") or "",
            "triangleCount": int(row.get("triangleCount") or 0),
            "vertexCount": int(row.get("vertexCount") or 0),
            "blendShapeCount": int(row.get("blendShapeCount") or 0),
            "riskClass": classify_mesh_risk(renderer, row),
            "hasBlendshapes": int(row.get("blendShapeCount") or 0) > 0,
        })
    renderers.sort(key=lambda item: (-item["triangleCount"], item["renderer"].casefold(), item["rendererComponentId"]))
    raw_summary = scan.get("summary") if isinstance(scan.get("summary"), dict) else {}
    raw_paging = scan.get("paging") if isinstance(scan.get("paging"), dict) else {}
    paging = dict(raw_paging)
    if paging.get("hasMore"):
        arguments = {
            key: params[key]
            for key in ("projectPath", "project_path", "gameObjectPath", "game_object_path", "avatarPath", "avatar_path", "scenePath", "scene_path")
            if params.get(key) not in (None, "")
        }
        arguments["offset"] = paging.get("nextOffset")
        arguments["limit"] = params.get("limit", 200)
        paging["nextRequest"] = {
            "tool": "vrcforge_optimization_mesh_triangle_audit",
            "arguments": arguments,
        }
    return {
        "readOnly": True,
        "summary": {
            "knownRendererCount": int(raw_summary.get("rendererCount", raw_paging.get("total", len(renderers))) or 0),
            "knownTriangleCount": int(raw_summary.get("triangleCount") or 0),
            "lowRiskCandidateCount": sum(item["riskClass"] == "low-risk accessory" for item in renderers),
            "highRiskCandidateCount": sum(item["riskClass"].startswith(("body", "face", "high")) for item in renderers),
        },
        "renderers": renderers,
        "paging": paging,
        "defaultExclusions": ["face mesh", "body mesh", "high-expression mesh", "eyes", "mouth", "hands"],
    }


def _scan_failure(error: Any) -> dict[str, Any]:
    message = str(error.get("message") or error.get("error") or error) if isinstance(error, dict) else str(error)
    return {
        "ok": False,
        "status": "failed",
        "readOnly": True,
        "available": False,
        "error": message,
        "summary": {"knownRendererCount": None, "knownTriangleCount": None},
        "renderers": [],
        "notes": ["Unity Core did not return a mesh scan; no zero-count conclusion is made."],
    }


def classify_mesh_risk(label: str, entry: dict[str, Any]) -> str:
    object_name = label.replace("\\", "/").rsplit("/", 1)[-1]
    text = f"{object_name} {entry.get('meshName') or ''} {entry.get('assetPath') or ''}".lower()
    if any(token in text for token in ("face", "head", "eye", "mouth", "hand")):
        return "face"
    if any(token in text for token in ("body", "skin")):
        return "body"
    if any(token in text for token in ("blendshape", "blend shape", "expression")):
        return "high-blendshape mesh"
    if "hair" in text:
        return "hair"
    if any(token in text for token in ("cloth", "dress", "shirt", "pants", "skirt", "outfit")):
        return "clothing"
    if any(token in text for token in ("accessory", "hat", "ribbon", "glasses", "shoe", "acc")):
        return "low-risk accessory"
    return "unknown"
