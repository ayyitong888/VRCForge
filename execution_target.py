"""Stage 1 execution namespace and identity lock for Unity-facing MCP tools.

This module is deliberately transport-neutral.  It describes the identity
envelope that a future Resources or Prompts stage may reference, but it does
not expose either of those MCP surfaces.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
from copy import deepcopy
from pathlib import Path
from typing import Any, Mapping

try:
    import psutil
except ImportError:  # pragma: no cover - the packaged desktop runtime includes psutil.
    psutil = None


EXECUTION_TARGET_SCHEMA = "vrcforge.execution_target.v1"
EXECUTION_TARGET_REF_SCHEMA = "vrcforge.execution_target_ref.v1"
EXECUTION_NAMESPACE_PREFIX = "vrcforge://"
RESOURCE_PROVENANCE_SCHEMA = "vrcforge.resource_provenance.v1"
PROMPT_PROVENANCE_SCHEMA = "vrcforge.prompt_skill_provenance.v1"
_UNKNOWN_EXECUTION_TARGET_REFERENCE_MESSAGE = (
    "ExecutionTarget reference is unknown or expired in this Gateway process; "
    "conversation history alone does not establish a current runtime binding. This call "
    "was rejected before Unity. Rebind the same exact current target with "
    "vrcforge_bind_execution_target and use the new reference. If its exact identity is "
    "unavailable or ambiguous, call vrcforge_list_execution_targets to select it first. "
    "Do not reuse this reference, substitute a hierarchy path, or automatically replay "
    "an earlier write."
)


class ExecutionTargetError(ValueError):
    """A fail-closed identity mismatch that must not reach a Unity handler."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def is_execution_target_reference(value: Any) -> bool:
    return (
        isinstance(value, Mapping)
        and value.get("schema") == EXECUTION_TARGET_REF_SCHEMA
        and isinstance(value.get("ref"), str)
        and bool(value.get("ref").strip())
        and set(value) == {"schema", "ref"}
    )


def normalize_project_root(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        raise ExecutionTargetError("project_root_missing", "ExecutionTarget requires project.root.")
    try:
        path = Path(os.path.abspath(os.path.expanduser(raw)))
    except (OSError, RuntimeError, ValueError) as exc:
        raise ExecutionTargetError("project_root_invalid", "ExecutionTarget project root is invalid.") from exc
    if not path.is_absolute():
        raise ExecutionTargetError("project_root_not_absolute", "ExecutionTarget project root must be absolute.")
    # Preserve the lexical absolute spelling because Unity Core derives its
    # project id from that exact UTF-8 path (and OneDrive/UPM junctions must not
    # be resolved away). Path comparisons below remain case-insensitive on Windows.
    return str(path)


def project_identity(project_root: str) -> str:
    return hashlib.sha256(normalize_project_root(project_root).encode("utf-8")).hexdigest()


def process_start_time(pid: int) -> str:
    """Return the host-observed process start time, or fail closed."""

    if psutil is None:
        raise ExecutionTargetError("process_start_time_unavailable", "Cannot verify Unity process start time.")
    try:
        return f"{float(psutil.Process(pid).create_time()):.6f}"
    except (OSError, psutil.Error, TypeError, ValueError) as exc:
        raise ExecutionTargetError("unity_process_unavailable", "The bound Unity process is not running.") from exc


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
    """Validate every identity component needed by a Unity operation.

    The function intentionally rejects missing process, scene, Avatar, object,
    or component identity instead of falling back to a hierarchy path.
    """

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
    if project_root is not None and os.path.normcase(root) != os.path.normcase(normalize_project_root(project_root)):
        raise ExecutionTargetError("project_root_drifted", "ExecutionTarget project root does not match the selected runtime project.")
    expected_project_id = project_identity(root)
    if project.get("projectId") != expected_project_id:
        raise ExecutionTargetError("project_identity_mismatch", "ExecutionTarget project identity does not match its normalized root.")
    if target.get("ambiguous") is True or target.get("resolutionCandidateCount") not in (None, 1):
        raise ExecutionTargetError("identity_ambiguous", "ExecutionTarget resolved to zero or multiple identities.")

    editor = dict(_mapping(target.get("editor"), "editor"))
    pid = editor.get("unityPid")
    if type(pid) is not int or pid <= 0:
        raise ExecutionTargetError("unity_pid_invalid", "ExecutionTarget requires a positive Unity PID.")
    _required_string(editor.get("processStartTime"), "editor.processStartTime")
    _required_string(editor.get("coreInstanceId"), "editor.coreInstanceId")
    if core_identity is not None:
        for target_key, core_key in (("unityPid", "processId"), ("coreInstanceId", "instanceId")):
            if str(editor.get(target_key)) != str(core_identity.get(core_key) or ""):
                raise ExecutionTargetError("editor_identity_mismatch", f"ExecutionTarget {target_key} does not match the active Unity Core.")
        expected_start = str(core_identity.get("processStartTime") or "").strip()
        if expected_start and str(editor.get("processStartTime")) != expected_start:
            raise ExecutionTargetError("process_identity_mismatch", "Unity process start time changed.")

    if scope in {"scene", "avatar", "object", "component"}:
        scene = dict(_mapping(target.get("scene"), "scene"))
        if is_untitled_scene_identity(scene):
            _required_string(scene.get("guid"), "scene.guid")
            if core_identity is not None:
                expected_scene_value = str(core_identity.get("sceneGuid") or "").strip()
                if expected_scene_value and str(scene.get("guid")) != expected_scene_value:
                    raise ExecutionTargetError("scene_identity_mismatch", "ExecutionTarget scene guid changed.")
            scene["assetPath"] = ""
            scene["absolutePath"] = ""
            scene["untitled"] = True
            target["scene"] = scene
        else:
            scene_path = _scene_absolute_path(scene, root)
            if not scene_path.casefold().endswith(".unity"):
                raise ExecutionTargetError("scene_path_invalid", "ExecutionTarget scene must be a Unity scene asset.")
            _required_string(scene.get("guid"), "scene.guid")
            if core_identity is not None:
                # Revision and digest describe current scene state, not stable
                # identity. Saves and writes can change them while the loaded scene
                # remains the same.
                for target_key, core_key in (("guid", "sceneGuid"),):
                    expected_scene_value = str(core_identity.get(core_key) or "").strip()
                    if expected_scene_value and str(scene.get(target_key)) != expected_scene_value:
                        raise ExecutionTargetError("scene_identity_mismatch", f"ExecutionTarget scene {target_key} changed.")
                expected_scene_path = str(core_identity.get("scenePath") or "").strip()
                if expected_scene_path:
                    expected_scene_path = _under_root(expected_scene_path, root, "scene.absolutePath")
                    if os.path.normcase(scene_path) != os.path.normcase(expected_scene_path):
                        raise ExecutionTargetError("scene_identity_mismatch", "ExecutionTarget scene path changed.")
            scene["absolutePath"] = scene_path
            target["scene"] = scene
    if scope == "avatar":
        avatar = dict(_mapping(target.get("avatar"), "avatar"))
        _required_string(avatar.get("globalObjectId"), "avatar.globalObjectId")
        _required_string(avatar.get("exactHierarchyPath"), "avatar.exactHierarchyPath")
        target["avatar"] = avatar
    elif scope in {"object", "component"} and target.get("avatar") is not None:
        avatar = dict(_mapping(target.get("avatar"), "avatar"))
        _required_string(avatar.get("globalObjectId"), "avatar.globalObjectId")
        _required_string(avatar.get("exactHierarchyPath"), "avatar.exactHierarchyPath")
        target["avatar"] = avatar
    if core_identity is not None and core_identity.get("avatarGlobalObjectId") and target.get("avatar") is not None:
        if target["avatar"].get("globalObjectId") != core_identity.get("avatarGlobalObjectId"):
            raise ExecutionTargetError("avatar_identity_mismatch", "The bound Avatar was replaced or changed.")
    if scope in {"object", "component"}:
        obj = dict(_mapping(target.get("object"), "object"))
        _required_string(obj.get("globalObjectId"), "object.globalObjectId")
        _required_string(obj.get("exactHierarchyPath"), "object.exactHierarchyPath")
        target["object"] = obj
        if core_identity is not None and core_identity.get("objectGlobalObjectId"):
            if obj.get("globalObjectId") != core_identity.get("objectGlobalObjectId"):
                raise ExecutionTargetError("object_identity_mismatch", "The bound Unity object was recreated or changed.")
    if scope == "component":
        component = dict(_mapping(target.get("component"), "component"))
        _required_string(component.get("globalObjectId"), "component.globalObjectId")
        _required_string(component.get("type"), "component.type")
        target["component"] = component
        if core_identity is not None and core_identity.get("componentGlobalObjectId"):
            if component.get("globalObjectId") != core_identity.get("componentGlobalObjectId"):
                raise ExecutionTargetError("component_identity_mismatch", "The bound Unity component was recreated or changed.")

    expected_namespace = canonical_namespace({**target, "project": project})
    if target.get("namespace") != expected_namespace:
        raise ExecutionTargetError("namespace_mismatch", "ExecutionTarget namespace does not match bound identities.")
    target["project"] = {**project, "root": root}
    target["scope"] = scope
    target["namespace"] = expected_namespace
    return target


def validate_runtime_execution_target(
    value: Any,
    *,
    project_root: str,
    required_scope: str,
) -> dict[str, Any]:
    """Validate live identity without reading scene contents; retain Core state."""

    root = normalize_project_root(project_root)
    descriptor_path = Path(root) / "Library" / "VRCForge" / "mcp-core.json"
    try:
        descriptor = json.loads(descriptor_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ExecutionTargetError("execution_target_authority_unavailable", "Unity MCP identity authority is unavailable.") from exc
    if not isinstance(descriptor, Mapping):
        raise ExecutionTargetError("execution_target_authority_unavailable", "Unity Core descriptor is not an object.")
    descriptor_root = normalize_project_root(descriptor.get("projectPath"))
    if os.path.normcase(descriptor_root) != os.path.normcase(root):
        raise ExecutionTargetError(
            "project_root_drifted",
            "Unity Core descriptor belongs to another project root.",
        )
    if str(descriptor.get("projectId") or "") != project_identity(root):
        raise ExecutionTargetError(
            "project_identity_mismatch",
            "Unity Core descriptor project identity does not match its normalized root.",
        )
    try:
        pid = int(descriptor.get("processId") or 0)
    except (TypeError, ValueError) as exc:
        raise ExecutionTargetError("unity_pid_invalid", "Unity Core descriptor has an invalid PID.") from exc
    observed_process_start = process_start_time(pid)
    descriptor_process_start = str(descriptor.get("processStartTime") or "").strip()
    if descriptor_process_start:
        try:
            process_start_delta = abs(
                float(descriptor_process_start) - float(observed_process_start)
            )
        except ValueError as exc:
            raise ExecutionTargetError(
                "process_identity_mismatch",
                "Unity Core descriptor process start time is invalid.",
            ) from exc
        # Windows Process.StartTime and psutil read the same OS-owned process
        # creation timestamp through different APIs whose conversions can vary
        # by a few microseconds.  The Core remains authoritative and later
        # requires an exact string match; this local cross-check only rejects a
        # descriptor that no longer identifies the observed PID lifetime.
        if process_start_delta > 0.01:
            raise ExecutionTargetError(
                "process_identity_mismatch",
                "Unity Core descriptor process start time does not match the running process.",
            )
    core = {
        "processId": pid,
        "processStartTime": descriptor_process_start or observed_process_start,
        "instanceId": descriptor.get("instanceId"),
    }
    target_mapping = _mapping(value, "target")
    target_scope = _identity_scope_for_target(target_mapping)
    if target_scope != "project":
        scene = _mapping(target_mapping.get("scene"), "scene")
        if is_untitled_scene_identity(scene):
            core["sceneGuid"] = str(scene.get("guid") or "").strip()
        else:
            scene_path = _scene_absolute_path(scene, root)
            try:
                Path(scene_path).stat()
                meta_lines = Path(scene_path + ".meta").read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeError) as exc:
                raise ExecutionTargetError(
                    "scene_identity_unavailable",
                    "The bound Unity scene identity cannot be read from disk.",
                ) from exc
            guid = next(
                (line.partition(":")[2].strip() for line in meta_lines if line.startswith("guid:")),
                "",
            )
            if not guid:
                raise ExecutionTargetError("scene_identity_unavailable", "The bound Unity scene GUID is unavailable.")
            core["sceneGuid"] = guid
    return validate_execution_target(
        value,
        project_root=root,
        core_identity=core,
        required_scope=required_scope,
    )


def execution_target_identity(value: Mapping[str, Any]) -> dict[str, Any]:
    """Project the stable fields already used by bound target references."""
    target = dict(value)
    identity: dict[str, Any] = {
        "schema": target.get("schema"),
        "scope": target.get("scope"),
        "namespace": target.get("namespace"),
    }
    for section, fields in (
        ("project", ("root", "projectId")),
        ("editor", ("unityPid", "processStartTime", "coreInstanceId")),
        ("scene", ("assetPath", "absolutePath", "guid")),
        ("avatar", ("globalObjectId",)),
        ("object", ("globalObjectId",)),
        ("component", ("globalObjectId", "type")),
    ):
        source = target.get(section)
        if isinstance(source, Mapping):
            identity[section] = {field: source.get(field) for field in fields if field in source}
    return identity


def execution_target_digest(value: Mapping[str, Any]) -> str:
    encoded = json.dumps(execution_target_identity(value), ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class ExecutionTargetBindingRegistry:
    """Bounded process-owned public references to exact, verified targets."""

    def __init__(self, *, max_bindings: int = 64, lock: threading.RLock | None = None) -> None:
        self._max_bindings = max(1, int(max_bindings))
        self._lock = lock or threading.RLock()
        self._bindings: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _reference(handle: str) -> dict[str, str]:
        return {"schema": EXECUTION_TARGET_REF_SCHEMA, "ref": handle}

    @staticmethod
    def _normalized_session(value: Any) -> str:
        session = str(value or "").strip()
        if not session:
            raise ExecutionTargetError(
                "execution_target_session_missing",
                "ExecutionTarget references require the current trusted session.",
            )
        return session

    def bind(
        self,
        target: Mapping[str, Any],
        *,
        project_root: str,
        session_context: str,
    ) -> dict[str, Any]:
        normalized_root = normalize_project_root(project_root)
        normalized_session = self._normalized_session(session_context)
        verified = validate_runtime_execution_target(
            target,
            project_root=normalized_root,
            required_scope=str(target.get("scope") or "project"),
        )
        digest = execution_target_digest(verified)
        with self._lock:
            for handle, current in self._bindings.items():
                if (
                    current.get("digest") == digest
                    and current.get("sessionContext") == normalized_session
                    and os.path.normcase(str(current.get("projectRoot") or ""))
                    == os.path.normcase(normalized_root)
                ):
                    return {
                        "executionTarget": self._reference(handle),
                        "executionTargetDigest": digest,
                        "scope": verified.get("scope"),
                        "lifetime": "gateway_process_or_explicit_refresh",
                    }
            handle = "vrcforge-target-" + secrets.token_urlsafe(24)
            self._bindings[handle] = {
                "target": verified,
                "digest": digest,
                "projectRoot": normalized_root,
                "sessionContext": normalized_session,
            }
            while len(self._bindings) > self._max_bindings:
                self._bindings.pop(next(iter(self._bindings)))
        return {
            "executionTarget": self._reference(handle),
            "executionTargetDigest": digest,
            "scope": verified.get("scope"),
            "lifetime": "gateway_process_or_explicit_refresh",
        }

    def _owned_binding(
        self,
        reference: Mapping[str, Any],
        *,
        session_context: str,
        project_root: str | None = None,
    ) -> dict[str, Any]:
        if not is_execution_target_reference(reference):
            raise ExecutionTargetError(
                "execution_target_reference_invalid",
                "ExecutionTarget reference is invalid.",
            )
        handle = str(reference["ref"])
        normalized_root = normalize_project_root(project_root) if project_root is not None else None
        normalized_session = self._normalized_session(session_context)
        with self._lock:
            prior = dict(self._bindings.get(handle) or {})
        if not prior:
            raise ExecutionTargetError(
                "execution_target_handle_invalid",
                _UNKNOWN_EXECUTION_TARGET_REFERENCE_MESSAGE,
            )
        if prior.get("sessionContext") != normalized_session:
            raise ExecutionTargetError(
                "execution_target_session_mismatch",
                "ExecutionTarget reference belongs to another session.",
            )
        if normalized_root is not None and (
            os.path.normcase(str(prior.get("projectRoot") or "")) != os.path.normcase(normalized_root)
        ):
            raise ExecutionTargetError(
                "project_root_drifted",
                "ExecutionTarget reference belongs to another project.",
            )
        target = prior.get("target")
        if not isinstance(target, Mapping):
            raise ExecutionTargetError(
                "execution_target_handle_invalid",
                "ExecutionTarget reference has no verified identity.",
            )
        return prior

    def bound_scope(
        self,
        reference: Mapping[str, Any],
        *,
        session_context: str,
        project_root: str | None = None,
    ) -> str:
        """Read owner-bound snapshot metadata, not current operation authority.

        Publishing an immutable receipt must not revalidate a pre-write scene
        after that write changed it. Tool dispatch and current-identity reads
        still use resolve() and its complete live identity checks.
        """
        prior = self._owned_binding(
            reference, session_context=session_context, project_root=project_root,
        )
        target = prior["target"]
        if execution_target_digest(target) != prior.get("digest"):
            raise ExecutionTargetError(
                "execution_target_identity_drifted",
                "ExecutionTarget reference identity changed; bind a new target explicitly.",
            )
        return _identity_scope_for_target(target)

    def bound_target_snapshot(
        self,
        reference: Mapping[str, Any],
        *,
        session_context: str,
        project_root: str,
    ) -> dict[str, Any]:
        """Return the immutable host-verified binding snapshot without live revalidation.

        This is for comparing a failed action's original identity with a newly
        resolved target. It does not authorize dispatch; writes must still use
        ``resolve`` with their current required scope.
        """
        prior = self._owned_binding(
            reference, session_context=session_context, project_root=project_root,
        )
        target = prior.get("target")
        if not isinstance(target, Mapping) or execution_target_digest(target) != prior.get("digest"):
            raise ExecutionTargetError(
                "execution_target_identity_drifted",
                "ExecutionTarget reference identity changed; bind a new target explicitly.",
            )
        return deepcopy(dict(target))

    def resolve(
        self,
        reference: Mapping[str, Any],
        *,
        project_root: str,
        session_context: str,
        required_scope: str | None = None,
    ) -> dict[str, Any]:
        """Restore a bound identity; an explicit operation scope stays strict."""
        normalized_root = normalize_project_root(project_root)
        prior = self._owned_binding(
            reference, session_context=session_context, project_root=normalized_root,
        )
        target = prior["target"]
        verified = validate_runtime_execution_target(
            target,
            project_root=normalized_root,
            required_scope=_identity_scope_for_target(target) if required_scope is None else required_scope,
        )
        if execution_target_digest(verified) != prior.get("digest"):
            raise ExecutionTargetError(
                "execution_target_identity_drifted",
                "ExecutionTarget reference identity changed; bind a new target explicitly.",
            )
        return verified

    def resolve_in_current_session(
        self,
        reference: Mapping[str, Any],
        *,
        session_context: str,
    ) -> dict[str, Any]:
        """Resolve a ref for its owning session without exposing its project root."""

        prior = self._owned_binding(reference, session_context=session_context)
        return self.resolve(
            reference,
            project_root=str(prior.get("projectRoot") or ""),
            session_context=session_context,
        )

    def record_outfit_import_preflight(
        self, reference: Mapping[str, Any], *, target_digest: str,
        session_context: str, project_root: str, preflight_key: tuple,
    ) -> None:
        """Keep the matching plan on the same process-owned target binding."""
        with self._lock:
            try:
                prior = self._owned_binding(reference, session_context=session_context, project_root=project_root)
            except ExecutionTargetError:
                return  # The read completed after its binding was released.
            if prior.get("digest") == target_digest:
                self._bindings[reference["ref"]].setdefault("outfit_import_preflights", set()).add(preflight_key)

    def outfit_import_candidates(
        self, *, project_root: str, session_context: str, required_scope: str, preflight_key: tuple,
    ) -> list[tuple[dict[str, str], dict[str, Any]]]:
        root = os.path.normcase(normalize_project_root(project_root))
        owner = self._normalized_session(session_context)
        with self._lock:
            owned = [
                (self._reference(handle), preflight_key in record.get("outfit_import_preflights", ()))
                for handle, record in self._bindings.items()
                if record.get("sessionContext") == owner and os.path.normcase(record["projectRoot"]) == root
            ]
        # An exact preflight retains its target preference if that binding is
        # no longer live. A different live binding does not revive its intent.
        preferred = [reference for reference, matches in owned if matches]
        candidates = []
        for reference in preferred or [reference for reference, _ in owned]:
            try:
                target = self.resolve(reference, project_root=project_root,
                                      session_context=owner, required_scope=required_scope)
            except ExecutionTargetError:
                continue
            candidates.append((reference, target))
        return candidates

    def refresh(
        self,
        reference: Mapping[str, Any],
        observed_target: Mapping[str, Any],
        *,
        project_root: str,
        session_context: str,
    ) -> dict[str, Any]:
        if not is_execution_target_reference(reference):
            raise ExecutionTargetError(
                "execution_target_reference_invalid",
                "ExecutionTarget reference is invalid.",
            )
        normalized_handle = str(reference["ref"])
        normalized_session = self._normalized_session(session_context)
        normalized_root = normalize_project_root(project_root)
        with self._lock:
            prior = dict(self._bindings.get(normalized_handle) or {})
        if not prior:
            raise ExecutionTargetError(
                "execution_target_handle_invalid",
                _UNKNOWN_EXECUTION_TARGET_REFERENCE_MESSAGE,
            )
        if prior.get("sessionContext") != normalized_session:
            raise ExecutionTargetError(
                "execution_target_session_mismatch",
                "ExecutionTarget reference belongs to another session.",
            )
        if os.path.normcase(str(prior.get("projectRoot") or "")) != os.path.normcase(normalized_root):
            raise ExecutionTargetError(
                "project_root_drifted",
                "ExecutionTarget reference belongs to another project.",
            )
        verified = validate_runtime_execution_target(
            observed_target,
            project_root=normalized_root,
            required_scope=str(observed_target.get("scope") or "project"),
        )
        prior_target = prior.get("target") if isinstance(prior.get("target"), Mapping) else {}
        if str(prior_target.get("scope") or "project") != str(verified.get("scope") or "project"):
            raise ExecutionTargetError(
                "execution_target_identity_drifted",
                "ExecutionTarget scope changed; bind a new target explicitly.",
            )
        for section, field in (
            ("project", "projectId"),
            ("editor", "unityPid"),
            ("editor", "processStartTime"),
            ("editor", "coreInstanceId"),
            ("scene", "assetPath"),
            ("scene", "absolutePath"),
            ("scene", "guid"),
            ("avatar", "globalObjectId"),
            ("object", "globalObjectId"),
            ("component", "globalObjectId"),
            ("component", "type"),
        ):
            prior_section = prior_target.get(section) if isinstance(prior_target.get(section), Mapping) else {}
            current_section = verified.get(section) if isinstance(verified.get(section), Mapping) else {}
            if prior_section.get(field) != current_section.get(field):
                raise ExecutionTargetError(
                    "execution_target_identity_drifted",
                    f"ExecutionTarget {section}.{field} changed; bind a new target explicitly.",
                )
        digest = execution_target_digest(verified)
        with self._lock:
            self._bindings[normalized_handle] = {
                "target": verified,
                "digest": digest,
                "projectRoot": normalized_root,
                "sessionContext": normalized_session,
            }
        return {
            "executionTarget": self._reference(normalized_handle),
            "executionTargetDigest": digest,
            "previousExecutionTargetDigest": prior.get("digest"),
            "changed": digest != prior.get("digest"),
            "lifetime": "gateway_process_or_explicit_refresh",
        }

    def discard_session(self, session_context: str) -> None:
        normalized_session = self._normalized_session(session_context)
        with self._lock:
            for handle in [
                handle
                for handle, record in self._bindings.items()
                if record.get("sessionContext") == normalized_session
            ]:
                self._bindings.pop(handle, None)


def standard_identity_metadata(*, scope: str, write: bool) -> dict[str, Any]:
    required = ["project.root", "project.projectId", "editor.unityPid", "editor.processStartTime", "editor.coreInstanceId"]
    if scope in {"scene", "avatar", "object", "component"}:
        required.extend(["scene.absolutePath", "scene.guid"])
    if scope == "avatar":
        required.extend(["avatar.globalObjectId", "avatar.exactHierarchyPath"])
    if scope in {"object", "component"}:
        required.extend(["object.globalObjectId", "object.exactHierarchyPath"])
    if scope == "component":
        required.extend(["component.globalObjectId", "component.type"])
    return {
        "schema": EXECUTION_TARGET_SCHEMA,
        "scope": scope,
        "required": required,
        "failClosedOn": [
            "project_or_editor_drift",
            "scene_path_or_guid_change",
            "avatar_replacement",
            "object_recreation",
            "duplicate_identity",
        ],
        "hierarchyPathRole": "display_and_navigation_only",
        "hierarchyPathFallback": False,
        "writeBinding": "required" if write else "required_for_unity_readback_context",
    }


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
