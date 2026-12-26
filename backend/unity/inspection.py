"""Unity addon, animation and inbound-reference inspection."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from backend.common import values as backend_values
from backend.common.values import ensure_dict, ensure_dict_payload
from backend.tools.argument_validation import tool_argument_issues, tool_argument_validator
from backend.unity import results as unity_results
from backend.workspace.connection import build_agent_connection_request
from external_tool_result_contract import build_external_tool_error
from unity_read_input_schemas import UNITY_READ_TOOL_INPUT_SCHEMAS
from vrchat_blendshape_agent import Settings, UnityMcpError, invoke_unity_mcp


load_dashboard_settings: Callable[[Any], Settings]


ADDON_FRAMEWORKS: dict[str, dict[str, Any]] = {
    "modular_avatar": {
        "label": "Modular Avatar",
        "packageIds": ["nadena.dev.modular-avatar"],
        "componentPrefixes": ["ModularAvatar"],
        "hint": (
            "Modular Avatar merges armatures, animators, menus, and parameters non-destructively "
            "at avatar build time. Treat its components as the source of truth and avoid editing "
            "merged FX output directly."
        ),
    },
    "vrcfury": {
        "label": "VRCFury",
        "packageIds": ["com.vrcfury.vrcfury"],
        "componentPrefixes": ["VRCFury"],
        "hint": (
            "VRCFury features are stored as build-time components on the avatar and are applied "
            "non-destructively on upload or play. Plan edits against the components, not against "
            "generated controllers."
        ),
    },
}


@dataclass(frozen=True)
class AddonInspection:
    selected_project_path: Callable[[], str]
    detect_package: Callable[[Path | None, list[str]], dict[str, Any]]
    emit_log: Callable[[str, str, str, dict[str, Any]], Any]

    def scan_addon_framework_sync(self, framework: str, params: dict[str, Any]) -> dict[str, Any]:
        spec = ADDON_FRAMEWORKS[framework]
        prefixes = [str(prefix).lower() for prefix in spec["componentPrefixes"]]
        project_value = str(params.get("project_path") or params.get("projectPath") or self.selected_project_path() or "").strip()
        project_path = Path(project_value) if project_value else None
        package_info = self.detect_package(project_path, list(spec["packageIds"]))
        avatar_path = str(
            params.get("source_avatar_path")
            or params.get("sourceAvatarPath")
            or params.get("avatar_path")
            or params.get("avatarPath")
            or ""
        ).strip()

        unity_state: dict[str, Any] = {"scanned": False, "complete": False, "missingMatchProvesAbsence": False}
        matches: list[dict[str, Any]] = []
        if params.get("skip_unity") is not True and params.get("skipUnity") is not True:
            try:
                settings = load_dashboard_settings(build_agent_connection_request(params))
                payload = backend_values.extract_tool_result_payload(
                    invoke_unity_mcp(
                        settings,
                        "vrc_scan_avatar_items",
                        {"avatarPath": avatar_path, "outputPath": "", "maxItems": 2000, "refreshAssets": False},
                    )
                )
                items = payload.get("items") if isinstance(payload, dict) else None
                if not isinstance(payload, dict) or payload.get("ok") is False or not isinstance(items, list):
                    raise RuntimeError("Unity addon scan did not return a successful item inventory.")
                scan_summary = payload.get("summary")
                raw_truncated = scan_summary.get("truncated") if isinstance(scan_summary, dict) else None
                truncated = raw_truncated if isinstance(raw_truncated, bool) else None
                for item in items or []:
                    if not isinstance(item, dict):
                        continue
                    component_types = [str(value) for value in (item.get("component_types") or [])]
                    hits = sorted({ctype for ctype in component_types if any(ctype.lower().startswith(prefix) for prefix in prefixes)})
                    if hits:
                        matches.append(
                            {
                                "avatarPath": item.get("avatar_path") or "",
                                "objectPath": item.get("object_path") or "",
                                "components": hits,
                                "activeInHierarchy": item.get("active_in_hierarchy"),
                            }
                        )
                unity_state = {
                    "scanned": True, "itemCount": len(items), "matchCount": len(matches),
                    "truncated": truncated, "complete": truncated is False,
                    "missingMatchProvesAbsence": truncated is False,
                }
            except (RuntimeError, UnityMcpError) as exc:
                unity_state = {"scanned": False, "complete": False, "missingMatchProvesAbsence": False, "error": str(exc)[:240]}

        if package_info.get("installed"):
            package_text = "installed" + (f" {package_info['version']}" if package_info.get("version") else "")
        else:
            package_text = "not detected"
        if unity_state.get("scanned"):
            component_text = f"{len(matches)} component carrier(s) found on scanned avatars"
            if not unity_state.get("complete"):
                component_text += "; inventory incomplete or completeness unknown, so missing matches do not prove absence"
        else:
            component_text = "Unity component scan unavailable"
        summary = f"{spec['label']}: package {package_text}; {component_text}."
        self.emit_log(
            "info",
            "addon",
            f"{spec['label']} scan finished.",
            {"framework": framework, "installed": package_info.get("installed"), "matchCount": len(matches), "scanned": unity_state.get("scanned")},
        )
        return {
            "ok": True,
            "framework": framework,
            "label": spec["label"],
            "projectPath": project_value,
            "package": package_info,
            "components": matches,
            "componentCount": len(matches),
            "unity": unity_state,
            "summary": summary,
            "hint": spec["hint"],
        }


def run_unity_artifact_scan_sync(
    params: dict[str, Any],
    tool_name: str,
    prefix: str,
    unity_params: dict[str, Any],
    label: str,
    payload_transform: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    settings = load_dashboard_settings(build_agent_connection_request(params))
    avatar_path = str(
        params.get("source_avatar_path")
        or params.get("sourceAvatarPath")
        or params.get("avatar_path")
        or params.get("avatarPath")
        or ""
    )
    output_path = unity_results.build_dashboard_artifact_path(prefix, avatar_path, "json")
    # Never let a previous scan for the same avatar path masquerade as the
    # current Unity response when the tool fails to refresh its output file.
    output_path.unlink(missing_ok=True)
    merged: dict[str, Any] = {"avatarPath": avatar_path, "outputPath": ""}
    merged.update(unity_params)
    result = invoke_unity_mcp(settings, tool_name, merged)
    if output_path.exists():
        payload = json.loads(output_path.read_text(encoding="utf-8-sig"))
        payload.setdefault("jsonPath", str(output_path))
    else:
        payload = backend_values.extract_tool_result_payload(result)
    payload = ensure_dict_payload(payload, label)
    if payload_transform is not None:
        payload = payload_transform(payload)
    if not output_path.exists():
        unity_results.write_dashboard_json_artifact(output_path, payload)
    payload.setdefault("ok", True)
    return payload


def _sanitize_animation_binding_continuations(payload: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    """Keep Core-generated paging requests inside the public read schema."""
    continuation_keys = {"nextRequest", "nextKeyRequest"}

    def visit(value: Any) -> Any:
        if isinstance(value, list):
            for index, item in enumerate(value):
                value[index] = visit(item)
            return value
        if not isinstance(value, dict):
            return value
        for key, child in list(value.items()):
            if key in continuation_keys and isinstance(child, dict):
                value[key] = {
                    child_key: visit(child_value)
                    for child_key, child_value in child.items()
                    if child_key not in {"outputPath", "refreshAssets"}
                }
            else:
                value[key] = visit(child)
        return value

    visit(payload)
    paging = payload.get("paging")
    if not isinstance(paging, dict):
        return payload
    # Drain the earliest unfinished binding before advancing past it. Its
    # single-binding request will carry the next binding or clip on return.
    next_args = next((row["nextKeyRequest"] for row in payload.get("bindings", [])
                      if isinstance(row, dict) and isinstance(row.get("nextKeyRequest"), dict)),
                     paging.get("nextRequest"))
    if isinstance(next_args, dict):
        public_fields = UNITY_READ_TOOL_INPUT_SCHEMAS["vrcforge_scan_animation_bindings"]["properties"]
        arguments = {key: value for key, value in request.items() if key in public_fields}
        payload.update(hasMore=True, operationStatus="partial", readbackState="partial",
                       nextRequest={"tool": "vrcforge_scan_animation_bindings", "arguments": {**arguments, **next_args}})
    return payload


def _summarize_fx_write_defaults(payload: dict[str, Any], *, only: bool = False) -> dict[str, Any]:
    if payload.get("ok") is False:
        return payload
    on = off = 0
    on_example = off_example = ""
    layers = payload.get("layers")
    summary = ensure_dict(payload.get("summary"))
    expected = summary.get("stateCount")

    def partial(row):
        paging = ensure_dict(row.get("paging"))
        return (row.get("hasMore") or row.get("truncated") or row.get("nextRequest")
                or row.get("operationStatus") == "partial" or row.get("readbackState") == "partial"
                or paging.get("hasMore") or paging.get("nextRequest"))

    complete = (isinstance(layers, list) and type(expected) is int
                and summary.get("layerCount", len(layers)) == len(layers)
                and not summary.get("unresolvedStateEntries") and not partial(payload))
    for layer in layers if isinstance(layers, list) else []:
        layer = ensure_dict(layer)
        states = layer.get("states")
        if not isinstance(states, list):
            complete = False
            continue
        if partial(layer) or layer.get("state_count", len(states)) != len(states):
            complete = False
        for state in states:
            state = ensure_dict(state)
            label = f"{layer.get('name') or '?'} / {state.get('state_path') or state.get('name') or '?'}"
            value = state.get("write_default_values")
            if value is True:
                on += 1
                on_example = on_example or label
            elif value is False:
                off += 1
                off_example = off_example or label
            else:
                complete = False
    if not complete or expected != on + off:
        status = "incomplete"
    elif on and off:
        status = "mixed"
    else:
        status = "all_on" if on else "all_off" if off else "no_states"
    return {
        **({key: payload[key] for key in ("ok", "avatar_path", "controller_path") if key in payload} if only else payload),
        "writeDefaultsStatus": status,
        **({"writeDefaultsExpectedCount": expected} if status == "incomplete" and type(expected) is int else {}),
        **({"unresolvedStateEntries": summary["unresolvedStateEntries"]} if summary.get("unresolvedStateEntries") else {}),
        "writeDefaultsOnCount": on,
        "writeDefaultsOffCount": off,
        **({"writeDefaultsOnExample": on_example} if on else {}),
        **({"writeDefaultsOffExample": off_example} if off else {}),
    }


def scan_fx_animator_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    source_renderer = params.get("authorDefaultsRendererPath")
    source_shapes = params.get("authorDefaultsBlendshapeNames")
    measure_source = params.get("measureSourceChestSizeKeys") is True
    return run_unity_artifact_scan_sync(
        params,
        "vrc_scan_fx_animator",
        "fx_animator",
        {
            "controllerPath": str(params.get("controller_path") or params.get("controllerPath") or "").strip(),
            "refreshAssets": False,
            **({"authorDefaultsRendererPath": source_renderer, "authorDefaultsBlendshapeNames": source_shapes}
               if source_renderer and (source_shapes or measure_source) else {}),
            **({"measureSourceChestSizeKeys": True} if measure_source else {}),
        },
        "FX animator scan",
        payload_transform=lambda payload: _summarize_fx_write_defaults(payload, only=params.get("writeDefaultsOnly") is True),
    )


def scan_animation_bindings_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    selection_fields = (
        "bindingView", "bindingSelectors", "bindingOffset", "bindingLimit",
        "clipOffset", "keyOffset", "maxTotalKeys",
    )
    selection = {
        name: params[name] for name in selection_fields if name in params
    }
    if selection:
        validator = tool_argument_validator(UNITY_READ_TOOL_INPUT_SCHEMAS["vrcforge_scan_animation_bindings"])
        issues = tool_argument_issues(validator, selection)
        if issues:
            return {
                "ok": False,
                **build_external_tool_error(
                    error="Tool arguments do not match the registered input schema.",
                    error_code="animation_binding_selection_invalid",
                    failure_layer="external_tool_arguments",
                    failure_phase="tool_input_validation",
                    operation_kind="read",
                    tool="vrcforge_scan_animation_bindings",
                    tool_routing_started=False,
                    mutation_started=False,
                    committed=False,
                    commit_state="not_started",
                    details={"issues": issues},
                ),
            }
    clip_paths = params.get("clip_paths") or params.get("clipPaths") or []
    # External MCP callers receive bounded per-clip summaries by default. Full
    # binding arrays remain available for an explicit, narrow clipPaths request.
    include_binding_details = _coerce_gateway_bool(
        params.get("include_binding_details", params.get("includeBindingDetails")),
        False,
    )
    return run_unity_artifact_scan_sync(
        params,
        "vrc_scan_animation_bindings",
        "animation_bindings",
        {
            "controllerPath": str(params.get("controller_path") or params.get("controllerPath") or "").strip(),
            "clipPaths": [str(item) for item in clip_paths if str(item).strip()],
            "includeAllProjectClips": bool(params.get("include_all_project_clips") or params.get("includeAllProjectClips") or False),
            "maxClips": int(params.get("max_clips") or params.get("maxClips") or 300),
            "includeBindingDetails": include_binding_details,
            "maxKeysPerBinding": int(params.get("max_keys_per_binding", params.get("maxKeysPerBinding", 256))),
            "refreshAssets": False,
            **{name: params[name] for name in (
                "bindingView", "bindingSelectors", "bindingOffset", "bindingLimit", "clipOffset",
                "keyOffset", "maxTotalKeys",
            ) if name in params},
        },
        "animation binding scan",
        payload_transform=lambda payload: _sanitize_animation_binding_continuations(payload, params),
    )


def read_blendshape_facts_sync(command: str, params: dict[str, Any]) -> dict[str, Any]:
    tool = command.replace("vrc_", "vrcforge_", 1)
    request = {name: params[name] for name in UNITY_READ_TOOL_INPUT_SCHEMAS[tool]["properties"]
               if name != "projectPath" and name in params}
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(backend_values.extract_tool_result_payload(
        invoke_unity_mcp(settings, command, request, preserve_tool_error=True)
    ), command)
    if type(payload.get("ok")) is not bool:
        return {**payload, "ok": False, "errorCode": "blendshape_fact_receipt_incomplete",
                "error": "Core did not provide an explicit outcome for this BlendShape read."}
    return payload


def _coerce_gateway_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on"}:
        return True
    if text in {"0", "false", "no", "n", "off"}:
        return False
    return default


def _inbound_reference_read_failure(
    failure_layer: str,
    error_code: str,
    error: Any,
) -> dict[str, Any]:
    safe_error = str(error or "Inbound reference closure scan failed.").strip()
    if len(safe_error) > 512:
        safe_error = safe_error[:512]
    return {
        "schema": "vrcforge.inbound_reference_closure.v1",
        "ok": False,
        "failureLayer": failure_layer,
        "errorCode": error_code,
        "error": safe_error,
        "mutationStarted": False,
        "committed": False,
        "commitState": "not_started",
        "requestMayHaveCommitted": False,
        "checkpointRecoveryRequired": False,
    }


def scan_inbound_reference_closure_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    raw_targets = params.get("target_paths", params.get("targetPaths", [])) or []
    if isinstance(raw_targets, str):
        raw_targets = [raw_targets]
    raw_selectors = params.get(
        "target_component_selectors",
        params.get("targetComponentSelectors", []),
    ) or []
    if not isinstance(raw_selectors, list):
        return _inbound_reference_read_failure(
            "gateway_validation",
            "invalid_component_selectors",
            "targetComponentSelectors must be an array.",
        )
    selectors: list[dict[str, Any]] = []
    for raw in raw_selectors:
        if not isinstance(raw, dict):
            return _inbound_reference_read_failure(
                "gateway_validation",
                "invalid_component_selector",
                "Each targetComponentSelectors entry must be an object.",
            )
        try:
            component_index = int(raw.get("component_index", raw.get("componentIndex", 0)) or 0)
        except (TypeError, ValueError):
            return _inbound_reference_read_failure(
                "gateway_validation",
                "invalid_component_index",
                "componentIndex must be an integer that is zero or greater.",
            )
        if component_index < 0:
            return _inbound_reference_read_failure(
                "gateway_validation",
                "invalid_component_index",
                "componentIndex must be an integer that is zero or greater.",
            )
        selectors.append(
            {
                "objectPath": str(raw.get("object_path") or raw.get("objectPath") or ""),
                "componentType": str(raw.get("component_type") or raw.get("componentType") or "").strip(),
                "componentIndex": component_index,
            }
        )
    try:
        max_results = int(params.get("max_results", params.get("maxResults", 1000)) or 1000)
    except (TypeError, ValueError):
        return _inbound_reference_read_failure(
            "gateway_validation",
            "invalid_max_results",
            "maxResults must be an integer between 1 and 5000.",
        )
    if max_results < 1 or max_results > 5000:
        return _inbound_reference_read_failure(
            "gateway_validation",
            "invalid_max_results",
            "maxResults must be between 1 and 5000.",
        )
    request = {
        "avatarPath": str(params.get("avatar_path") or params.get("avatarPath") or ""),
        "targetPaths": [str(item) for item in raw_targets if str(item)],
        "targetComponentSelectors": selectors,
        "includeProjectAssets": _coerce_gateway_bool(
            params.get("include_project_assets", params.get("includeProjectAssets")), True
        ),
        "includeAnimationBindings": _coerce_gateway_bool(
            params.get("include_animation_bindings", params.get("includeAnimationBindings")), True
        ),
        "includeIndirectParameterEdges": _coerce_gateway_bool(
            params.get("include_indirect_parameter_edges", params.get("includeIndirectParameterEdges")), True
        ),
        "maxResults": max_results,
    }
    if not request["avatarPath"]:
        return _inbound_reference_read_failure(
            "gateway_validation",
            "missing_avatar_path",
            "avatarPath is required.",
        )
    if not request["targetPaths"] and not selectors:
        return _inbound_reference_read_failure(
            "gateway_validation",
            "missing_targets",
            "At least one targetPaths or targetComponentSelectors entry is required.",
        )
    try:
        settings = load_dashboard_settings(build_agent_connection_request(params))
    except Exception as exc:  # noqa: BLE001 - validation/configuration failure is confirmed no-write.
        return _inbound_reference_read_failure(
            "gateway_configuration",
            str(getattr(exc, "cause_code", None) or "invalid_connection_settings"),
            exc,
        )
    try:
        result = invoke_unity_mcp(
            settings,
            "vrc_scan_inbound_reference_closure",
            request,
            preserve_tool_error=True,
        )
    except Exception as exc:  # noqa: BLE001 - a read failure is confirmed no-write.
        return _inbound_reference_read_failure(
            "unity_core_transport",
            str(getattr(exc, "cause_code", None) or "unity_core_transport_failed"),
            exc,
        )
    envelope = result.payload if isinstance(result.payload, dict) else {}
    try:
        payload = ensure_dict_payload(
            backend_values.extract_tool_result_payload(result),
            "inbound reference closure scan",
        )
    except Exception as exc:  # noqa: BLE001 - malformed read result is confirmed no-write.
        return _inbound_reference_read_failure(
            "unity_core_result",
            "invalid_result",
            exc,
        )
    if (
        result.exit_code != 0
        or envelope.get("isError") is True
        or payload.get("success") is False
        or payload.get("ok") is False
        or ("code" in payload and "schema" not in payload)
    ):
        failure = _inbound_reference_read_failure(
            str(payload.get("failureLayer") or "unity_core_read"),
            str(
                payload.get("errorCode")
                or payload.get("code")
                or "unity_core_read_failed"
            ),
            str(
                payload.get("error")
                or payload.get("message")
                or "The Unity Core inbound-reference read failed."
            ),
        )
        failure["schema"] = str(payload.get("schema") or failure["schema"])
        if payload.get("failurePhase"):
            failure["failurePhase"] = str(payload["failurePhase"])
        return failure
    payload.setdefault("ok", True)
    return payload
