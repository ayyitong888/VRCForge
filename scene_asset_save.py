from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from pathlib import Path, PurePosixPath
from typing import Any

from atomic_file_replace import iter_jsonl_generations


TOOL_NAME = "vrc_save_new_scene"
RESULT_SCHEMA = "vrcforge.scene_asset_save.v1"
APPROVAL_SCHEMA = "vrcforge.scene_asset_save_approval.v1"
OPERATION = "save_new_scene"

_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_GUID = re.compile(r"^[0-9a-f]{32}$")


class SceneAssetSaveError(ValueError):
    pass


def build_wrapper_arguments(params: dict[str, Any]) -> dict[str, Any]:
    wrapper = deepcopy(params or {})
    nested = wrapper.get("arguments")
    if not isinstance(nested, dict):
        nested = wrapper.get("params")
    if not isinstance(nested, dict):
        nested = {"scenePath": wrapper.get("scenePath")}
    wrapper.pop("scenePath", None)
    wrapper.pop("params", None)
    wrapper.pop("tool_name", None)
    wrapper["toolName"] = TOOL_NAME
    wrapper["arguments"] = deepcopy(nested)
    return wrapper


def build_preview_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    request = arguments if isinstance(arguments, dict) else {}
    return {
        "scenePath": deepcopy(request.get("scenePath")),
        "preview": True,
        **({"previewSceneHandle": request["previewSceneHandle"]} if "previewSceneHandle" in request else {}),
    }


def bind_authoritative_preview(
    wrapper_arguments: dict[str, Any],
    payload: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    nested = wrapper_arguments.get("arguments")
    if not isinstance(nested, dict):
        raise SceneAssetSaveError("New scene arguments are required.")
    requested_path = _scene_path(nested.get("scenePath"))
    project_path = _project_path(wrapper_arguments.get("projectPath"))
    result = _dict(payload, "preview result")
    _require_common_preview(result)
    if _project_path(result.get("projectPath")) != project_path:
        raise SceneAssetSaveError("New scene preview changed the Unity project.")
    if _scene_path(result.get("scenePath")) != requested_path:
        raise SceneAssetSaveError("New scene preview changed the requested destination.")
    if result.get("targetExists") is not False or result.get("targetMetaExists") is not False:
        raise SceneAssetSaveError("New scene preview did not prove CreateNew destination absence.")

    scene_handle = _integer(
        result.get("sceneHandle"),
        "sceneHandle",
        -2_147_483_648,
        2_147_483_647,
    )
    scene_name = _text(result.get("sceneName"), "sceneName", allow_empty=True, maximum=512)
    scene_was_dirty = result.get("sceneWasDirty")
    if not isinstance(scene_was_dirty, bool):
        raise SceneAssetSaveError("New scene preview sceneWasDirty is invalid.")
    root_count = _integer(result.get("rootObjectCount"), "rootObjectCount", 0, 1_000_000)
    hierarchy_digest = _hex(result.get("sceneHierarchyDigest"), "sceneHierarchyDigest", _DIGEST)
    dirty_asset_paths = _string_list(result.get("dirtyAssetPaths"), "dirtyAssetPaths")
    dirty_asset_count = _integer(result.get("dirtyAssetCount"), "dirtyAssetCount", 0, 1_000_000)
    if dirty_asset_count != len(dirty_asset_paths):
        raise SceneAssetSaveError("New scene preview dirtyAssetCount is invalid.")
    dirty_asset_digest = _hex(result.get("dirtyAssetDigest"), "dirtyAssetDigest", _DIGEST)
    preview_digest = str(result.get("previewDigest") or "")

    prepared = deepcopy(wrapper_arguments)
    prepared.pop("params", None)
    prepared["projectPath"] = str(project_path)
    prepared["toolName"] = TOOL_NAME
    prepared["arguments"] = {
        "scenePath": requested_path,
        "preview": False,
        "previewSceneHandle": scene_handle,
        "expectedProjectPath": str(project_path),
    }
    approval = {
        "schema": APPROVAL_SCHEMA,
        "operation": OPERATION,
        "projectPath": str(project_path),
        "scenePath": requested_path,
        "sceneHandle": scene_handle,
        "sceneName": scene_name,
        "sceneWasDirty": scene_was_dirty,
        "rootObjectCount": root_count,
        "sceneHierarchyDigest": hierarchy_digest,
        "dirtyAssetCount": dirty_asset_count,
        "dirtyAssetPaths": dirty_asset_paths,
        "dirtyAssetDigest": dirty_asset_digest,
        "saveScope": result.get("saveScope"),
        "dirtyAssets": result.get("dirtyAssets", []),
        "createNew": True,
        "overwrite": False,
        "previewDigest": preview_digest,
    }
    return prepared, approval


def validate_apply_result(arguments: dict[str, Any], payload: Any) -> dict[str, Any]:
    result = _dict(payload, "apply result")
    for key, expected in (
        ("schema", RESULT_SCHEMA),
        ("operation", OPERATION),
        ("ok", True),
        ("preview", False),
        ("verified", True),
        ("changed", True),
        ("saved", True),
        ("mutationStarted", True),
        ("commitState", "committed"),
        ("checkpointRestoreRequired", False),
    ):
        if result.get(key) != expected:
            raise SceneAssetSaveError(f"New scene apply {key} is invalid.")
    if _integer(result.get("mutationCount"), "mutationCount", 1, 1) != 1:
        raise SceneAssetSaveError("New scene apply mutationCount is invalid.")
    if _scene_path(result.get("scenePath")) != _scene_path(arguments.get("scenePath")):
        raise SceneAssetSaveError("New scene apply destination does not match approval.")
    _integer(
        result.get("sceneHandle"),
        "sceneHandle",
        -2_147_483_648,
        2_147_483_647,
    )
    if result.get("saveScope") != "scene_and_approved_assets":
        raise SceneAssetSaveError("New scene apply saveScope is invalid.")
    _string_list(result.get("dirtyAssetPaths"), "dirtyAssetPaths")
    _hex(result.get("sceneGuid"), "sceneGuid", _GUID)
    for name in (
        "sceneFileDigest",
        "sceneFileIdentity",
        "sceneMetaDigest",
        "sceneMetaIdentity",
    ):
        val = result.get(name)
        if val:
            _hex(val, name, _DIGEST)
    return result


def _applied_receipts(audit_path: Path):
    for generation in iter_jsonl_generations(audit_path):
        try:
            with generation.open("rb") as stream:
                for line in stream:
                    if b'"approval_applied"' not in line:
                        continue
                    try:
                        event = json.loads(line)
                    except (UnicodeError, ValueError):
                        continue
                    if isinstance(event, dict) and event.get("event") == "approval_applied":
                        record = event.get("approval")
                        if isinstance(record, dict) and record.get("status") == "applied":
                            yield record
        except OSError:
            continue


def _written_guids(outcome: dict):
    if outcome.get("status") != "done" or outcome.get("changed") is False:
        return
    observed = outcome.get("readback")
    if isinstance(observed, dict) and "data" in observed and "error" not in observed:
        observed = observed["data"]
    targets = observed if isinstance(observed, list) else [observed]
    for target in targets:
        if not isinstance(target, dict) or "error" in target or target.get("changed") is False:
            continue
        facts = target if isinstance(observed, list) else outcome
        if (facts.get("mutationApplied") is True or facts.get("changed") is True
                or facts.get("mutationStarted") is True and facts.get("committed") is True):
            guid = target.get("assetGuid") or target.get("materialAssetGuid")
            if isinstance(guid, str):
                yield guid


def attribute_remaining_assets(assets: list, project: Path, session_id: str, audit_path: Path) -> list:
    rows = [{"path": item["path"], "guid": item["guid"], "attribution": "未确认",
             **({"reason": item["reason"]} if item.get("reason") else {})} for item in assets]
    matched = {row["guid"]: set() for row in rows if row["guid"]}
    if not matched or not session_id:
        return rows
    for record in _applied_receipts(audit_path):
        context = record.get("taskContext")
        if not isinstance(context, dict) or context.get("sessionId") != session_id:
            continue
        root = record.get("projectRoot")
        if not isinstance(root, str) or not root or Path(root) != project:
            continue
        outcome = record.get("completionOutcome")
        if not isinstance(outcome, dict):
            continue
        receipt_id = outcome.get("executionId") or record.get("executionId")
        if isinstance(receipt_id, str) and receipt_id:
            for guid in _written_guids(outcome):
                if guid in matched:
                    matched[guid].add(receipt_id)
    for row in rows:
        receipts = matched.get(row["guid"])
        if receipts:
            row.update(attribution="本会话 agent 改过", receiptIds=sorted(receipts))
    return rows


def compute_preview_digest(payload: dict[str, Any]) -> str:
    value = payload if isinstance(payload, dict) else {}
    fields = (
        value.get("schema"),
        value.get("operation"),
        value.get("ok"),
        value.get("preview"),
        value.get("verified"),
        value.get("changed"),
        value.get("saved"),
        value.get("mutationCount"),
        value.get("projectPath"),
        value.get("scenePath"),
        value.get("sceneHandle"),
        value.get("sceneName"),
        value.get("sceneWasDirty"),
        value.get("rootObjectCount"),
        value.get("sceneHierarchyDigest"),
        value.get("dirtyAssetCount"),
        *(value.get("dirtyAssetPaths") or []),
        value.get("dirtyAssetDigest"),
        value.get("targetExists"),
        value.get("targetMetaExists"),
    )
    framed = "".join(_digest_field(field) for field in fields)
    return hashlib.sha256(framed.encode("utf-8")).hexdigest()


def _require_common_preview(result: dict[str, Any]) -> None:
    for key, expected in (
        ("schema", RESULT_SCHEMA),
        ("operation", OPERATION),
        ("ok", True),
        ("preview", True),
        ("verified", True),
        ("changed", False),
        ("saved", False),
        ("mutationStarted", False),
        ("commitState", "not_started"),
        ("checkpointRestoreRequired", False),
    ):
        if result.get(key) != expected:
            raise SceneAssetSaveError(f"New scene preview {key} is invalid.")
    if _integer(result.get("mutationCount"), "mutationCount", 0, 0) != 0:
        raise SceneAssetSaveError("New scene preview mutationCount is invalid.")
    if result.get("saveScope") != "scene_and_approved_assets":
        raise SceneAssetSaveError("New scene preview saveScope is invalid.")


def _scene_path(value: Any) -> str:
    text = _text(value, "scenePath", maximum=1024).replace("\\", "/")
    path = PurePosixPath(text)
    if (
        text != path.as_posix()
        or not text.startswith("Assets/")
        or not text.lower().endswith(".unity")
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise SceneAssetSaveError("scenePath must be a canonical new .unity path below Assets.")
    return text


def _project_path(value: Any) -> Path:
    text = str(value or "").strip()
    path = Path(text)
    if not text or not path.is_absolute():
        raise SceneAssetSaveError("projectPath must be an absolute Unity project path.")
    try:
        return path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise SceneAssetSaveError("projectPath is unavailable.") from exc


def _dict(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise SceneAssetSaveError(f"New scene {label} is invalid.")
    data = value.get("data") if isinstance(value.get("data"), dict) else value
    if not isinstance(data, dict):
        raise SceneAssetSaveError(f"New scene {label} is invalid.")
    return data


def _text(value: Any, label: str, *, allow_empty: bool = False, maximum: int) -> str:
    if not isinstance(value, str) or value != value.strip() or len(value) > maximum:
        raise SceneAssetSaveError(f"{label} is invalid.")
    if not allow_empty and not value:
        raise SceneAssetSaveError(f"{label} is required.")
    return value


def _integer(value: Any, label: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum or value > maximum:
        raise SceneAssetSaveError(f"{label} is invalid.")
    return value


def _string_list(value: Any, label: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise SceneAssetSaveError(f"{label} is invalid.")
    if value != sorted(set(value)):
        raise SceneAssetSaveError(f"{label} is invalid.")
    return list(value)


def _hex(value: Any, label: str, pattern: re.Pattern[str]) -> str:
    text = str(value or "")
    if pattern.fullmatch(text) is None:
        raise SceneAssetSaveError(f"{label} is invalid.")
    return text


def _digest_field(value: Any) -> str:
    if isinstance(value, bool):
        text = "true" if value else "false"
    elif value is None:
        text = ""
    else:
        text = str(value)
    return f"{len(text.encode('utf-8'))}:{text}"
