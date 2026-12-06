"""Stage 1 execution namespace and identity lock for Unity-facing MCP tools.

This module is deliberately transport-neutral.  It describes the identity
envelope that a future Resources or Prompts stage may reference, but it does
not expose either of those MCP surfaces.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Mapping

EXECUTION_TARGET_SCHEMA = "vrcforge.execution_target.v1"
EXECUTION_NAMESPACE_PREFIX = "vrcforge://"
RESOURCE_PROVENANCE_SCHEMA = "vrcforge.resource_provenance.v1"
PROMPT_PROVENANCE_SCHEMA = "vrcforge.prompt_skill_provenance.v1"


class ExecutionTargetError(ValueError):
    """A fail-closed identity mismatch that must not reach a Unity handler."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def is_execution_target_reference(value: Any) -> bool:
    del value
    return False


def normalize_project_root(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        raise ExecutionTargetError("project_root_missing", "ExecutionTarget requires project.root.")
    try:
        path = Path(raw).expanduser().resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ExecutionTargetError("project_root_invalid", "ExecutionTarget project root is invalid.") from exc
    return str(path)


def project_root_key(value: Path | str) -> str:
    return os.path.normcase(normalize_project_root(value))


def same_project_root(left: Path | str, right: Path | str) -> bool:
    return project_root_key(left) == project_root_key(right)


def _required_string(value: Any, field: str) -> str:
    result = str(value or "").strip()
    if not result:
        raise ExecutionTargetError("identity_field_missing", f"ExecutionTarget field {field} is required.")
    return result


def _mapping(value: Any, field: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ExecutionTargetError("identity_section_missing", f"ExecutionTarget section {field} is required.")
    return value


def lexical_abspath(value: Path | str) -> str:
    return os.path.normcase(os.path.abspath(os.path.expanduser(str(value or ""))))


def is_lexical_path_within(target: Path | str, root: Path | str) -> bool:
    try:
        root_norm = lexical_abspath(root)
        target_norm = lexical_abspath(target)
        return os.path.commonpath([target_norm, root_norm]) == root_norm
    except ValueError:
        return False


def same_lexical_path(left: Path | str | None, right: Path | str | None) -> bool:
    if not left or not right:
        return False
    return lexical_abspath(left) == lexical_abspath(right)


def _under_root(value: Any, root: str, field: str) -> str:
    path = normalize_project_root(value)
    if not is_lexical_path_within(path, root):
        raise ExecutionTargetError("identity_path_outside_project", f"ExecutionTarget {field} is outside the bound project.")
    return path


def is_untitled_scene_identity(scene: Mapping[str, Any] | None) -> bool:
    if not isinstance(scene, Mapping):
        return False
    guid = str(scene.get("guid") or "").strip()
    asset_path = str(scene.get("assetPath") or "").strip()
    abs_path = str(scene.get("absolutePath") or scene.get("path") or "").strip()
    return guid.startswith("untitled:") and not asset_path and not abs_path


def _scene_absolute_path(scene: Mapping[str, Any], root: str) -> str:
    """Resolve a Core scene identity that may expose only its assetPath."""

    if is_untitled_scene_identity(scene):
        return ""
    explicit = scene.get("absolutePath") or scene.get("path")
    if explicit:
        return _under_root(explicit, root, "scene.absolutePath")
    asset_path = scene.get("assetPath")
    if isinstance(asset_path, str) and asset_path.strip():
        # Keep containment and extension checks below authoritative; this only
        # supplies the filesystem candidate when Core omitted absolutePath.
        candidate = Path(root) / asset_path.replace("/", os.sep)
        return _under_root(str(candidate), root, "scene.assetPath")
    return _under_root(None, root, "scene.absolutePath")


def _identity_scope_for_target(target: Mapping[str, Any]) -> str:
    scope = str(target.get("scope") or "project").strip().casefold()
    if scope not in {"project", "scene", "avatar", "object", "component"}:
        raise ExecutionTargetError("identity_scope_invalid", "ExecutionTarget scope is invalid.")
    return scope


def canonical_namespace(target: Mapping[str, Any]) -> str:
    project = _mapping(target.get("project"), "project")
    project_id = _required_string(project.get("projectId"), "project.projectId")
    scene = target.get("scene") if isinstance(target.get("scene"), Mapping) else {}
    avatar = target.get("avatar") if isinstance(target.get("avatar"), Mapping) else {}
    obj = target.get("object") if isinstance(target.get("object"), Mapping) else {}
    component = target.get("component") if isinstance(target.get("component"), Mapping) else {}
    parts = [f"projects/{project_id}"]
    if scene.get("guid"):
        parts.append(f"scenes/{scene['guid']}")
    if avatar.get("globalObjectId"):
        parts.append(f"avatars/{avatar['globalObjectId']}")
    if obj.get("globalObjectId"):
        parts.append(f"objects/{obj['globalObjectId']}")
    if component.get("globalObjectId"):
        parts.append(f"components/{component['globalObjectId']}")
    return EXECUTION_NAMESPACE_PREFIX + "/".join(parts)


def scene_identity_matches(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """Compare scene identity independently of saved content and timestamps."""
    if not isinstance(left, Mapping) or not isinstance(right, Mapping):
        return False
    return bool(left.get("guid")) and left.get("guid") == right.get("guid") and (
        {key: value for key, value in left.items() if key not in {"revision", "digest", "dirty"}}
        == {key: value for key, value in right.items() if key not in {"revision", "digest", "dirty"}}
    )


def validate_execution_target(
    value: Any,
    *,
    project_root: str | None = None,
    core_identity: Mapping[str, Any] | None = None,
    required_scope: str = "project",
) -> dict[str, Any]:
    """Validate optional legacy ExecutionTarget envelope fields."""

    target = dict(_mapping(value, "target"))
    if target.get("schema") != EXECUTION_TARGET_SCHEMA:
        raise ExecutionTargetError("identity_schema_invalid", "ExecutionTarget schema is unsupported.")
    scope = _identity_scope_for_target(target)
    requested_scope = str(required_scope or "project").casefold()
    order = {"project": 0, "scene": 1, "avatar": 2, "object": 3, "component": 4}
    if requested_scope not in order or order[scope] < order[requested_scope]:
        raise ExecutionTargetError("identity_scope_insufficient", "ExecutionTarget does not cover the tool's identity scope.")
    project = dict(_mapping(target.get("project"), "project"))
    root = normalize_project_root(project.get("root"))
    root_key = os.path.normcase(root)
    if project_root is not None and root_key != project_root_key(project_root):
        raise ExecutionTargetError("project_root_drifted", "ExecutionTarget project root does not match the selected runtime project.")
    project_id = _required_string(project.get("projectId"), "project.projectId")
    if core_identity is not None:
        if core_identity.get("projectPath") and root_key != project_root_key(core_identity["projectPath"]):
            raise ExecutionTargetError("project_root_drifted", "ExecutionTarget project root does not match the paired Core.")
        if core_identity.get("projectId") and project_id != core_identity["projectId"]:
            raise ExecutionTargetError("project_identity_mismatch", "ExecutionTarget project ID does not match the paired Core.")
        if core_identity.get("instanceId") and (
            _mapping(target.get("editor"), "editor").get("coreInstanceId") != core_identity["instanceId"]
        ):
            raise ExecutionTargetError("core_instance_mismatch", "ExecutionTarget belongs to a different Core instance.")
    target["project"] = {**project, "root": root}
    target["scope"] = scope
    if isinstance(target.get("scene"), Mapping) and is_untitled_scene_identity(target["scene"]):
        target["scene"] = {**target["scene"], "untitled": True}
    return target


def standard_identity_metadata(*, scope: str, write: bool) -> dict[str, Any]:
    selectors = ["projectPath"]
    if scope in {"scene", "avatar", "object", "component"}:
        selectors.append("scenePath")
    if scope == "avatar":
        selectors.extend(["avatarPath", "globalObjectId"])
    if scope in {"object", "component"}:
        selectors.extend(["gameObjectPath", "globalObjectId"])
    if scope == "component":
        selectors.append("componentType")
    return {
        "schema": EXECUTION_TARGET_SCHEMA,
        "scope": scope,
        "directSelectors": selectors,
        "writeApproval": "required" if write else "read_only",
    }


def reported_prompt_provenance(value: Any) -> dict[str, Any] | None:
    """Record optional client attribution without using it as authority."""
    if not isinstance(value, Mapping):
        return None
    fields = {
        key: text.strip()[:200]
        for key in ("skillId", "version", "source", "packageId")
        if isinstance(text := value.get(key), str) and text.strip()
    }
    if not fields.get("skillId"):
        return None
    return {"status": "reported", "schema": PROMPT_PROVENANCE_SCHEMA, **fields}


def future_provenance_metadata() -> dict[str, Any]:
    return {
        "resources": {
            "schema": RESOURCE_PROVENANCE_SCHEMA,
            "status": "unavailable",
            "uri": None,
            "handle": None,
        },
        "promptSkillProvenance": {
            "schema": PROMPT_PROVENANCE_SCHEMA,
            "status": "unavailable",
            "promptId": None,
            "skillId": None,
            "skillVersion": None,
            "source": None,
        },
    }
