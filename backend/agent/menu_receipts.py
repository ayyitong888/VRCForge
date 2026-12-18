"""Settle windowless Unity editor menu invocations upon scene/asset readback or verified save."""
from __future__ import annotations

from collections.abc import Mapping
from ntpath import normcase, normpath

from backend.agent import scene_save_receipts

TOOL = "vrcforge_execute_unity_editor_menu"

_SCENE_ASSET_READBACK_TOOLS = frozenset({
    "vrcforge_get_gameobject",
    "vrcforge_get_property",
    "vrcforge_get_asset_info",
    "vrcforge_read_avatar_descriptor",
    "vrcforge_inspect_modular_avatar_component",
    "vrcforge_inspect_material_properties",
    "vrcforge_inspect_unity_yaml",
    "vrcforge_inspect_blendshape_impact",
    "vrcforge_inspect_skinned_mesh_deformation",
    "vrcforge_inspect_skinned_mesh_bone_usage",
    "vrcforge_find_assets",
    "vrcforge_list_avatars",
    "vrcforge_gesture_manager_status",
    "vrcforge_get_runtime_observation",
    "vrcforge_capture_screenshot",
    "vrcforge_capture_multi_screenshot",
    "vrcforge_capture_multi_view",
    "vrcforge_run_validation_report",
})


def _project(path: object) -> str:
    return normcase(normpath(path)) if isinstance(path, str) and path.strip() else ""


def record_window(action: dict) -> None:
    if action["tool"] != TOOL or action["status"] not in {"pending", "running"}:
        return
    window = action["outcome"].get("invocationWindow")
    if window and window.get("menuItemPath") and window["menuItemPath"] == action.get("target", {}).get("menuItemPath"):
        action["status"] = "completed"


def _is_scene_asset_readback(current: Mapping, views: tuple[Mapping, ...]) -> str:
    tool = str(current.get("tool") or "")
    if current.get("kind") not in {"read", "skill"} or current.get("status") != "completed":
        return ""
    if tool not in _SCENE_ASSET_READBACK_TOOLS and not tool.startswith("vrcforge_scan_"):
        return ""
    outcome = current.get("outcome")
    if not isinstance(outcome, Mapping) or str(outcome.get("status") or "").strip().lower() not in {"ok", "done", ""}:
        return ""
    if any(view.get("ok") is False for view in views):
        return ""
    project = _project((current.get("target") or {}).get("projectPath"))
    if not project:
        for view in views:
            if project := _project(view.get("projectPath")):
                break
    return project


def observe(actions, current: Mapping, views: tuple[Mapping, ...]) -> list[str]:
    """Close pending windowless menu dispatches after a matching scene save or asset readback."""
    if current.get("tool") == scene_save_receipts.TOOL and current.get("kind") == "write":
        verified, save_project = scene_save_receipts.is_verified_save(current, views)
        settled_project = _project(save_project) if verified else ""
    else:
        settled_project = _is_scene_asset_readback(current, views)
    if not settled_project:
        return []
    settled: list[str] = []
    for prior in actions:
        outcome = prior.get("outcome") or {}
        awaiting_readback = (
            prior.get("status") == "pending"
            or (prior.get("status") == "running" and outcome.get("status") == "pending")
        )
        if (
            prior.get("tool") == TOOL
            and prior.get("kind") == "write"
            and prior.get("actionId") != current.get("actionId")
            and awaiting_readback
            and outcome.get("checkpointRecoveryRequired") is not True
            and _project((prior.get("target") or {}).get("projectPath")) == settled_project
        ):
            prior["status"] = "completed"
            prior["completionReadActionId"] = current["actionId"]
            settled.append(prior["actionId"])
    return settled


def unverified_notice(actions) -> str:
    paths = []
    for action in actions:
        if action.get("tool") != TOOL or action.get("status") != "completed":
            continue
        outcome = action.get("outcome") or {}
        if outcome.get("resultVerification") == "pending":
            paths.append((action.get("target") or {}).get("menuItemPath") or action["actionId"])
    if not paths:
        return ""
    return "以下 Unity 菜单操作已触发，结果未验证，不计入已验证项。\n" + "\n".join(f"- {path}" for path in paths)
