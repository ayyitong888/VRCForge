from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol


class WardrobeOutfitWorkflowError(RuntimeError):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


class ClothingFxLogPort(Protocol):
    def __call__(
        self,
        level: str,
        scope: str,
        message: str,
        data: dict[str, Any] | None = None,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class ClothingFxReadPorts:
    """Read-only capabilities for clothing discovery and FX blueprint shaping."""

    load_settings: Callable[[Any], Any]
    current_avatar_path: Callable[[], str]
    scan_controls: Callable[[Any, str | None], dict[str, Any]]
    build_blueprint: Callable[[Any, str | None], dict[str, Any]]
    build_apply_preview: Callable[[str | None, list[dict[str, Any]]], str]
    ensure_list: Callable[[Any, str], list[Any]]
    log: ClothingFxLogPort


class ClothingFxReadService:
    """Own clothing scan and FX blueprint reads without project-write authority."""

    def __init__(self, ports: ClothingFxReadPorts) -> None:
        self._ports = ports

    def scan_clothes(self, request: Any) -> dict[str, Any]:
        try:
            settings = self._ports.load_settings(request)
            avatar_path = request.avatar_path or self._ports.current_avatar_path()
            payload = self._ports.scan_controls(settings, avatar_path)
            clothes = self._ports.ensure_list(
                payload.get("items") or payload.get("clothes") or [],
                "avatar menu/parameter scan",
            )
            self._ports.log(
                "info",
                "fx",
                "Avatar menu/parameter scan completed.",
                {"avatarPath": avatar_path, "count": len(clothes)},
            )
            return {
                "ok": True,
                "avatarPath": avatar_path,
                "clothes": clothes,
                "count": len(clothes),
                "jsonPath": payload.get("jsonPath"),
            }
        except RuntimeError as exc:
            self._ports.log(
                "error",
                "fx",
                "Failed to scan clothing objects.",
                {"error": str(exc)},
            )
            raise

    def generate_clothing_fx(self, request: Any) -> dict[str, Any]:
        try:
            settings = self._ports.load_settings(request)
            avatar_path = request.avatar_path or self._ports.current_avatar_path()
            payload = self._ports.build_blueprint(settings, avatar_path)
            self._ports.log(
                "success",
                "fx",
                "Clothing FX blueprint generated.",
                {
                    "avatarPath": avatar_path,
                    "itemCount": len(payload.get("items") or []),
                },
            )
            return {"ok": True, "avatarPath": avatar_path, "fxBlueprint": payload}
        except RuntimeError as exc:
            self._ports.log(
                "error",
                "fx",
                "Failed to generate clothing FX blueprint.",
                {"error": str(exc)},
            )
            raise

    def preview_apply_clothing_fx(self, request: Any) -> dict[str, Any]:
        try:
            self._ports.load_settings(request)
            avatar_path = request.avatar_path or self._ports.current_avatar_path()
            items = request.items
            if not items:
                raise RuntimeError(
                    "No clothing items provided. Run /api/clothes/scan or "
                    "/api/clothes/generate-fx first."
                )
            apply_payload = self._ports.build_apply_preview(avatar_path, items)
            self._ports.log(
                "info",
                "fx",
                "Clothing FX apply payload generated (dry-run).",
                {"avatarPath": avatar_path, "itemCount": len(items)},
            )
            return {
                "ok": True,
                "avatarPath": avatar_path,
                "dryRun": True,
                "applyPayload": apply_payload,
                "itemCount": len(items),
            }
        except RuntimeError as exc:
            self._ports.log(
                "error",
                "fx",
                "Failed to apply clothing FX.",
                {"error": str(exc)},
            )
            raise


@dataclass(frozen=True, slots=True)
class ClothingFxApprovedWritePorts:
    """Fixed Clothing FX capabilities available only to the write registry."""

    parse_request: Callable[[dict[str, Any]], Any]
    preview: Callable[[Any], dict[str, Any]]
    load_settings: Callable[[Any], Any]
    current_avatar_path: Callable[[], str]
    build_apply_preview: Callable[[str | None, list[dict[str, Any]]], str]
    apply_approved: Callable[[Any, str | None, list[dict[str, Any]]], dict[str, Any]]
    log: ClothingFxLogPort
    map_error: Callable[[Exception], Exception]
    handled_errors: tuple[type[Exception], ...]


class ClothingFxApprovedWriteService:
    """Execute the sealed Clothing FX write only after registry approval."""

    def __init__(self, ports: ClothingFxApprovedWritePorts) -> None:
        self._ports = ports

    def execute(self, arguments: dict[str, Any]) -> dict[str, Any]:
        normalized_arguments = dict(arguments)
        if "dry_run" not in normalized_arguments and "dryRun" in normalized_arguments:
            normalized_arguments["dry_run"] = normalized_arguments["dryRun"]
        request = self._ports.parse_request(normalized_arguments)
        if request.dry_run:
            try:
                return self._ports.preview(request)
            except self._ports.handled_errors as exc:
                raise self._ports.map_error(exc) from exc

        try:
            settings = self._ports.load_settings(request)
            avatar_path = request.avatar_path or self._ports.current_avatar_path()
            items = request.items
            if not items:
                raise RuntimeError(
                    "No clothing items provided. Run /api/clothes/scan or "
                    "/api/clothes/generate-fx first."
                )
            apply_payload = self._ports.build_apply_preview(avatar_path, items)
            payload = self._ports.apply_approved(settings, avatar_path, items)
            self._ports.log(
                "success",
                "fx",
                "Clothing FX assets authored in Unity.",
                {"avatarPath": avatar_path, "itemCount": len(items)},
            )
            return {
                "ok": True,
                "avatarPath": avatar_path,
                "dryRun": False,
                "applyPayload": apply_payload,
                "result": payload,
                "itemCount": len(items),
            }
        except self._ports.handled_errors as exc:
            self._ports.log(
                "error",
                "fx",
                "Failed to apply clothing FX.",
                {"error": str(exc)},
            )
            raise self._ports.map_error(exc) from exc


@dataclass(frozen=True, slots=True)
class WardrobeArtifactReadPorts:
    """Three fixed Wardrobe reads supplied at composition time.

    Each port seals its Unity read tool and artifact scope. The owner receives no
    generic Unity tool, settings, filesystem, write, approval, or checkpoint
    capability.
    """

    scan_avatar_items: Callable[[dict[str, Any]], dict[str, Any]]
    scan_avatar_controls: Callable[[dict[str, Any]], dict[str, Any]]
    scan_wardrobe: Callable[[dict[str, Any]], dict[str, Any]]


def build_avatar_item_scan_arguments(params: dict[str, Any]) -> dict[str, Any]:
    result = {"maxItems": int(params.get("max_items") or params.get("maxItems") or 2000),
              "refreshAssets": False}
    if "offset" in params:
        result["offset"] = params["offset"]
    return result


_UNPROVEN_WARDROBE_STATE_FIELDS = (
    "writeDefaults",
    "isStripOrDefaultCandidate",
    "onObjects",
    "offObjects",
    "clipPath",
    "fxStateName",
    "fxStatePath",
    "fxTransitionType",
    "fxSourceStateName",
)


def _decorate_wardrobe_controls(item: dict[str, Any]) -> dict[str, Any]:
    """Add resolution metadata and null only unproven copied state aggregates."""
    evidence = item.get("animatorEvidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    ambiguous_values = set(evidence.get("ambiguousDestinationValues") or [])
    controls = item.get("controls")
    if not isinstance(controls, list):
        return dict(item)

    decorated: list[Any] = []
    for raw_control in controls:
        if not isinstance(raw_control, dict):
            decorated.append(raw_control)
            continue
        control = dict(raw_control)
        candidates = raw_control.get("fxCandidates")
        control["candidateCount"] = len(candidates) if isinstance(candidates, list) else 0
        value = raw_control.get("value")
        has_single_resolution = any(
            raw_control.get(field) not in (None, "")
            for field in ("fxStateName", "fxStatePath", "clipPath")
        )
        if value in ambiguous_values:
            status = "ambiguous"
        elif has_single_resolution:
            status = "resolved"
        else:
            status = "unresolved"
        if status in {"ambiguous", "unresolved"}:
            for field in _UNPROVEN_WARDROBE_STATE_FIELDS:
                if field in control:
                    control[field] = None
        control["resolutionStatus"] = status
        decorated.append(control)
    result = dict(item)
    result["controls"] = decorated
    return result


def _decorate_wardrobe_groups(payload: dict[str, Any]) -> dict[str, Any]:
    result = dict(payload)
    for group in ("wardrobes", "wardrobeCandidates", "looseControls"):
        rows = payload.get(group)
        if isinstance(rows, list):
            result[group] = [
                _decorate_wardrobe_controls(row) if isinstance(row, dict) else row
                for row in rows
            ]
    return result


class WardrobeArtifactReadService:
    """Own Wardrobe avatar-item, control, and wardrobe artifact reads."""

    def __init__(self, ports: WardrobeArtifactReadPorts) -> None:
        self._ports = ports

    def scan_avatar_items(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        normalized = params or {}
        return self._ports.scan_avatar_items(normalized)

    def scan_avatar_controls(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        normalized = params or {}
        payload = self._ports.scan_avatar_controls(normalized)
        payload.setdefault("ok", True)
        return payload

    def scan_wardrobe(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        normalized = params or {}
        payload = self._ports.scan_wardrobe(normalized)
        if payload.get("ok") is False or not isinstance(payload.get("wardrobes"), list):
            return payload
        # The Core scanner proves one pattern; its misses do not classify other topologies.
        result = _decorate_wardrobe_groups(payload)
        result.setdefault("recognitionCoverage", {
            "automaticPattern": "int_menu_equals_transition_object_activation",
            "generalTopologyComplete": False,
            "missingMatchProvesAbsence": False,
            "analysisRequired": True,
            "candidateEnumerationComplete": False,
            "candidateSemantics": {
                "grouping": "parent_control_value_equals_parameter",
                "ordering": "unordered_matches_not_playback_sequence",
                "completeTransitionConditionsIncluded": False,
                "clipAssociation": "destination_state_motion_not_transition_duration",
                "animatorEvidenceScope": {
                    "fxTransitionCount": "equals_matches_for_this_parameter_in_first_matching_layer",
                    "fxStateCount": "distinct_resolved_destination_states_of_those_matches",
                    "isWholeLayerInventory": False,
                },
            },
            "candidateParameters": list(dict.fromkeys(
                item["parameterName"]
                for group in ("wardrobes", "wardrobeCandidates", "looseControls")
                for item in (payload.get(group) or [])
                if isinstance(item, dict) and isinstance(item.get("parameterName"), str)
                and item["parameterName"]
            )),
            "nextReadTools": ["vrcforge_read_avatar_descriptor", "vrcforge_scan_avatar_controls",
                              "vrcforge_scan_parameters", "vrcforge_scan_fx_animator",
                              "vrcforge_scan_animation_bindings"],
            "nextAction": "Use the wardrobe Prompt recognition loop: inspect each actual controller/layer/state-machine scope, correlate menu conditions and clip effects, record confirmed/rejected/undetermined evidence, leave that scope, then inspect the next. Preserve identity, resource freshness, pagination and the task budget; a local miss is not global absence.",
        })
        return result


@dataclass(frozen=True, slots=True)
class SetupOutfitPreviewPorts:
    """Fixed app-preview capability with no approved/live Unity port."""

    load_settings: Callable[[dict[str, Any]], Any]
    invoke_preview: Callable[[Any, dict[str, Any]], dict[str, Any]]


class SetupOutfitPreviewService:
    """Own only the read/preview Setup Outfit path."""

    def __init__(self, ports: SetupOutfitPreviewPorts) -> None:
        self._ports = ports

    def preview(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        normalized = params or {}
        request = build_setup_outfit_request(normalized, False)
        if not request["outfitPath"]:
            return {"ok": False, "error": "outfitPath is required."}
        settings = self._ports.load_settings(normalized)
        payload = self._ports.invoke_preview(settings, request)
        payload.setdefault("ok", True)
        return payload


@dataclass(frozen=True, slots=True)
class SetupOutfitApprovedWritePorts:
    """Registry-only Setup Outfit start and polling capabilities.

    ``start_approved`` is one fixed live invocation and ``poll_existing_job`` is
    one fixed peer-lane poll accepting only a job id. The service owns no generic
    Unity tool, checkpoint, approval store, process, transport, or credential.
    """

    load_settings: Callable[[dict[str, Any]], Any]
    start_approved: Callable[[Any, dict[str, Any]], dict[str, Any]]
    poll_existing_job: Callable[[Any, str], dict[str, Any]]
    retryable_poll_error: type[Exception]
    monotonic: Callable[[], float]
    sleep: Callable[[float], None]
    log: ClothingFxLogPort


class SetupOutfitApprovedWriteService:
    """Own the single approved start and authoritative existing-job poll."""

    def __init__(self, ports: SetupOutfitApprovedWritePorts) -> None:
        self._ports = ports

    def execute(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        normalized = params or {}
        request = build_setup_outfit_request(normalized, True)
        if not request["outfitPath"]:
            return {"ok": False, "error": "outfitPath is required."}
        settings = self._ports.load_settings(normalized)
        payload = self._ports.start_approved(settings, request)
        payload = self.wait_for_existing_job(settings, normalized, payload)
        if str(payload.get("status") or "").lower() in {"error", "timeout"}:
            payload["ok"] = False
        else:
            payload.setdefault("ok", True)
        self._ports.log(
            "info" if payload.get("ok") else "error",
            "wardrobe",
            (
                "Modular Avatar Setup Outfit completed."
                if payload.get("ok")
                else "Modular Avatar Setup Outfit failed."
            ),
            {
                "outfitPath": request["outfitPath"],
                "jobId": payload.get("jobId"),
                "status": payload.get("status"),
            },
        )
        return payload

    def wait_for_existing_job(
        self,
        settings: Any,
        params: dict[str, Any],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        job_id = str(payload.get("jobId") or payload.get("job_id") or "").strip()
        if not job_id or not is_setup_outfit_job_pending(payload):
            return normalize_setup_outfit_terminal_payload(payload)
        timeout_seconds = coerce_setup_outfit_float_param(
            params,
            ("setup_outfit_poll_timeout_seconds", "setupOutfitPollTimeoutSeconds"),
            180.0,
            0.0,
            3600.0,
        )
        if timeout_seconds <= 0:
            return setup_outfit_timeout_payload(job_id, payload, None)
        interval_seconds = coerce_setup_outfit_float_param(
            params,
            ("setup_outfit_poll_interval_seconds", "setupOutfitPollIntervalSeconds"),
            1.0,
            0.0,
            30.0,
        )
        request_timeout_seconds = int(
            coerce_setup_outfit_float_param(
                params,
                (
                    "setup_outfit_poll_request_timeout_seconds",
                    "setupOutfitPollRequestTimeoutSeconds",
                ),
                min(float(getattr(settings, "unity_mcp_timeout_seconds", 30) or 30), 8.0),
                1.0,
                60.0,
            )
        )
        poll_settings = copy.copy(settings)
        try:
            poll_settings.unity_mcp_timeout_seconds = request_timeout_seconds
        except Exception:
            pass
        deadline = self._ports.monotonic() + timeout_seconds
        last_payload = payload
        last_error: str | None = None
        while self._ports.monotonic() < deadline:
            if interval_seconds > 0:
                self._ports.sleep(
                    min(
                        interval_seconds,
                        max(0.0, deadline - self._ports.monotonic()),
                    )
                )
                if self._ports.monotonic() >= deadline:
                    break
            try:
                polled = self._ports.poll_existing_job(poll_settings, job_id)
                last_error = None
            except self._ports.retryable_poll_error as exc:
                last_error = str(exc)
                continue
            if not is_setup_outfit_job_pending(polled):
                return normalize_setup_outfit_terminal_payload(
                    preserve_setup_outfit_terminal_authority(last_payload, polled)
                )
            last_payload = polled
        return setup_outfit_timeout_payload(job_id, last_payload, last_error)


def _coerce_wardrobe_path_list(
    params: dict[str, Any],
    *keys: str,
) -> list[str]:
    result: list[str] = []
    for key in keys:
        raw = params.get(key)
        if raw is None:
            continue
        items = raw if isinstance(raw, (list, tuple)) else [raw]
        for item in items:
            text = str(item).strip()
            if text and text not in result:
                result.append(text)
    return result


def build_add_wardrobe_outfit_request(
    params: dict[str, Any],
    preview: bool,
) -> dict[str, Any]:
    if not preview and "_vrcforge_prepared_unity_execution" in params:
        from prepared_unity_execution import build_prepared_execution_plan, prepared_evidence
        if prepared_evidence(params).get("schema") == "vrcforge.prepared-add-wardrobe-outfit.v1":
            calls = build_prepared_execution_plan(params)
            if len(calls) != 1 or calls[0][0] != "vrc_add_wardrobe_outfit":
                raise ValueError("The prepared outfit binding has an invalid Core call.")
            return calls[0][1]
    request: dict[str, Any] = {
        "avatarPath": str(
            params.get("avatar_path") or params.get("avatarPath") or ""
        ).strip(),
        "parameterName": str(
            params.get("parameter_name") or params.get("parameterName") or ""
        ).strip(),
        "outfitName": str(
            params.get("outfit_name")
            or params.get("outfitName")
            or params.get("display_name")
            or params.get("displayName")
            or ""
        ).strip(),
        "objectPaths": _coerce_wardrobe_path_list(
            params,
            "object_paths",
            "objectPaths",
            "on_object_paths",
            "onObjectPaths",
        ),
        "preview": preview,
    }
    off_objects = _coerce_wardrobe_path_list(
        params,
        "off_object_paths",
        "offObjectPaths",
    )
    if off_objects:
        request["offObjectPaths"] = off_objects
    if (
        params.get("add_menu_toggle") is not None
        or params.get("addMenuToggle") is not None
    ):
        request["addMenuToggle"] = bool(
            params.get("add_menu_toggle", params.get("addMenuToggle"))
        )
    if (
        params.get("set_objects_default_off") is not None
        or params.get("setObjectsDefaultOff") is not None
    ):
        request["setObjectsDefaultOff"] = bool(
            params.get("set_objects_default_off", params.get("setObjectsDefaultOff"))
        )
    if (
        params.get("sub_menu_overflow") is not None
        or params.get("subMenuOverflow") is not None
    ):
        request["subMenuOverflow"] = bool(
            params.get("sub_menu_overflow", params.get("subMenuOverflow"))
        )
    sub_menu_name = str(
        params.get("sub_menu_name") or params.get("subMenuName") or ""
    ).strip()
    if sub_menu_name:
        request["subMenuName"] = sub_menu_name
    clip_dir = str(
        params.get("clip_output_dir") or params.get("clipOutputDir") or ""
    ).strip()
    if clip_dir:
        request["clipOutputDir"] = clip_dir
    if params.get("value") is not None:
        request["value"] = int(params.get("value"))
    if (
        params.get("write_defaults") is not None
        or params.get("writeDefaults") is not None
    ):
        request["writeDefaults"] = bool(
            params.get("write_defaults", params.get("writeDefaults"))
        )
    return request


def build_add_outfit_part_request(
    params: dict[str, Any],
    preview: bool,
) -> dict[str, Any]:
    request: dict[str, Any] = {
        "avatarPath": str(
            params.get("avatar_path") or params.get("avatarPath") or ""
        ).strip(),
        "parameterName": str(
            params.get("parameter_name") or params.get("parameterName") or ""
        ).strip(),
        "partName": str(
            params.get("part_name")
            or params.get("partName")
            or params.get("display_name")
            or params.get("displayName")
            or ""
        ).strip(),
        "objectPaths": _coerce_wardrobe_path_list(
            params,
            "object_paths",
            "objectPaths",
            "on_object_paths",
            "onObjectPaths",
        ),
        "preview": preview,
    }
    value_raw = params.get("value")
    if value_raw is None:
        value_raw = params.get("outfit_value", params.get("outfitValue"))
    if value_raw is not None:
        request["value"] = int(value_raw)
    part_param = str(
        params.get("part_parameter_name")
        or params.get("partParameterName")
        or params.get("bool_parameter_name")
        or params.get("boolParameterName")
        or ""
    ).strip()
    if part_param:
        request["partParameterName"] = part_param
    if (
        params.get("add_menu_toggle") is not None
        or params.get("addMenuToggle") is not None
    ):
        request["addMenuToggle"] = bool(
            params.get("add_menu_toggle", params.get("addMenuToggle"))
        )
    if (
        params.get("set_objects_default_off") is not None
        or params.get("setObjectsDefaultOff") is not None
    ):
        request["setObjectsDefaultOff"] = bool(
            params.get("set_objects_default_off", params.get("setObjectsDefaultOff"))
        )
    if (
        params.get("default_on") is not None
        or params.get("defaultOn") is not None
    ):
        request["defaultOn"] = bool(
            params.get("default_on", params.get("defaultOn"))
        )
    sub_menu_name = str(
        params.get("sub_menu_name") or params.get("subMenuName") or ""
    ).strip()
    if sub_menu_name:
        request["subMenuName"] = sub_menu_name
    clip_dir = str(
        params.get("clip_output_dir") or params.get("clipOutputDir") or ""
    ).strip()
    if clip_dir:
        request["clipOutputDir"] = clip_dir
    if (
        params.get("write_defaults") is not None
        or params.get("writeDefaults") is not None
    ):
        request["writeDefaults"] = bool(
            params.get("write_defaults", params.get("writeDefaults"))
        )
    return request


def _normalize_wardrobe_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on"}:
        return True
    if text in {"0", "false", "no", "n", "off"}:
        return False
    return default


def build_add_modular_avatar_component_request(
    params: dict[str, Any],
    preview: bool,
) -> dict[str, Any]:
    request: dict[str, Any] = {
        "gameObjectPath": str(
            params.get("game_object_path")
            or params.get("gameObjectPath")
            or params.get("target_path")
            or params.get("targetPath")
            or ""
        ),
        "componentType": str(
            params.get("component_type") or params.get("componentType") or ""
        ).strip(),
        "preview": preview,
        "saveScene": _normalize_wardrobe_bool(
            params.get("save_scene", params.get("saveScene")),
            False,
        ),
    }
    avatar_path = str(
        params.get("avatar_path") or params.get("avatarPath") or ""
    )
    if avatar_path:
        request["avatarPath"] = avatar_path
    if params.get("action") is not None:
        request["action"] = str(params["action"]).strip()
    for key in ("componentIndex", "expectedComponentGlobalObjectId"):
        if params.get(key) is not None:
            request[key] = params[key]
    if (
        params.get("allow_duplicate") is not None
        or params.get("allowDuplicate") is not None
    ):
        request["allowDuplicate"] = bool(
            params.get("allow_duplicate", params.get("allowDuplicate"))
        )
    references = params.get("references")
    if isinstance(references, dict) and references:
        request["references"] = references
    fields = params.get("fields")
    if isinstance(fields, dict) and fields:
        request["fields"] = fields
    return request


def _coerce_wardrobe_gateway_bool(value: Any, default: bool) -> bool:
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


def _coerce_wardrobe_int_list(
    params: dict[str, Any],
    *keys: str,
) -> list[int]:
    result: list[int] = []
    for key in keys:
        raw = params.get(key)
        if raw is None:
            continue
        if isinstance(raw, (list, tuple)):
            for item in raw:
                try:
                    value = int(item)
                except (TypeError, ValueError):
                    continue
                if value not in result:
                    result.append(value)
            continue
        for part in str(raw).replace(";", ",").replace(" ", ",").split(","):
            if not part.strip():
                continue
            try:
                value = int(part.strip())
            except ValueError:
                continue
            if value not in result:
                result.append(value)
    return result


def build_manage_wardrobe_request(
    params: dict[str, Any],
    preview: bool,
) -> dict[str, Any]:
    request: dict[str, Any] = {
        "action": str(params.get("action") or "").strip(),
        "avatarPath": str(
            params.get("avatar_path") or params.get("avatarPath") or ""
        ).strip(),
        "parameterName": str(
            params.get("parameter_name")
            or params.get("parameterName")
            or params.get("wardrobe_parameter")
            or params.get("wardrobeParameter")
            or ""
        ).strip(),
        "preview": preview,
    }
    for source_key, target_key in (
        ("outfit_name", "outfitName"),
        ("outfitName", "outfitName"),
        ("target_name", "targetName"),
        ("targetName", "targetName"),
        ("state_name", "stateName"),
        ("stateName", "stateName"),
        ("control_name", "controlName"),
        ("controlName", "controlName"),
        ("new_name", "newName"),
        ("newName", "newName"),
        ("new_outfit_name", "newOutfitName"),
        ("newOutfitName", "newOutfitName"),
        ("asset_dir", "assetDir"),
        ("assetDir", "assetDir"),
        ("clip_output_dir", "clipOutputDir"),
        ("clipOutputDir", "clipOutputDir"),
    ):
        value = str(params.get(source_key) or "").strip()
        if value:
            request[target_key] = value
    for source_key, target_key in (
        ("target_value", "targetValue"),
        ("targetValue", "targetValue"),
        ("outfit_value", "outfitValue"),
        ("outfitValue", "outfitValue"),
        ("value", "value"),
    ):
        if params.get(source_key) is not None:
            request[target_key] = int(params.get(source_key))
            break
    order_values = _coerce_wardrobe_int_list(
        params,
        "order_values",
        "orderValues",
    )
    if order_values:
        request["orderValues"] = order_values
    target_values = _coerce_wardrobe_int_list(
        params,
        "target_values",
        "targetValues",
        "values",
    )
    if target_values:
        request["targetValues"] = target_values
    for source_key, target_key, default in (
        ("delete_objects", "deleteObjects", False),
        ("deleteObjects", "deleteObjects", False),
        ("deactivate_objects", "deactivateObjects", True),
        ("deactivateObjects", "deactivateObjects", True),
        ("delete_generated_assets", "deleteGeneratedAssets", False),
        ("deleteGeneratedAssets", "deleteGeneratedAssets", False),
    ):
        if params.get(source_key) is not None:
            request[target_key] = _coerce_wardrobe_gateway_bool(
                params.get(source_key),
                default,
            )
    return request


def build_create_wardrobe_request(
    params: dict[str, Any],
    preview: bool,
) -> dict[str, Any]:
    request: dict[str, Any] = {
        "avatarPath": str(
            params.get("avatar_path") or params.get("avatarPath") or ""
        ).strip(),
        "parameterName": str(
            params.get("parameter_name")
            or params.get("parameterName")
            or params.get("wardrobe_parameter")
            or params.get("wardrobeParameter")
            or "Clothes"
        ).strip(),
        "preview": preview,
    }
    menu_name = str(
        params.get("menu_name")
        or params.get("menuName")
        or params.get("sub_menu_name")
        or params.get("subMenuName")
        or ""
    ).strip()
    if menu_name:
        request["menuName"] = menu_name
    default_control_name = str(
        params.get("default_control_name")
        or params.get("defaultControlName")
        or ""
    ).strip()
    if default_control_name:
        request["defaultControlName"] = default_control_name
    layer_name = str(
        params.get("layer_name") or params.get("layerName") or ""
    ).strip()
    if layer_name:
        request["layerName"] = layer_name
    asset_dir = str(
        params.get("asset_dir")
        or params.get("assetDir")
        or params.get("clip_output_dir")
        or params.get("clipOutputDir")
        or ""
    ).strip()
    if asset_dir:
        request["assetDir"] = asset_dir
    if (
        params.get("write_defaults") is not None
        or params.get("writeDefaults") is not None
    ):
        request["writeDefaults"] = _coerce_wardrobe_gateway_bool(
            params.get("write_defaults", params.get("writeDefaults")),
            True,
        )
    if params.get("saved") is not None:
        request["saved"] = _coerce_wardrobe_gateway_bool(
            params.get("saved"),
            True,
        )
    if (
        params.get("network_synced") is not None
        or params.get("networkSynced") is not None
    ):
        request["networkSynced"] = _coerce_wardrobe_gateway_bool(
            params.get("network_synced", params.get("networkSynced")),
            True,
        )
    return request


def _build_create_wardrobe_core_calls_from_request(
    request: dict[str, Any],
    preview: bool,
) -> list[tuple[str, dict[str, Any]]]:
    avatar_path = request["avatarPath"]
    parameter_name = request["parameterName"]
    asset_dir = str(request.get("assetDir") or "").strip()
    menu_name = (
        str(request.get("menuName") or request.get("subMenuName") or "Wardrobe").strip()
        or "Wardrobe"
    )
    default_control_name = (
        str(request.get("defaultControlName") or "Default").strip() or "Default"
    )
    layer_name = (
        str(request.get("layerName") or parameter_name).strip() or parameter_name
    )
    common = {"avatarPath": avatar_path}
    if asset_dir:
        common["assetDir"] = asset_dir
    return [
        (
            "vrc_ensure_expression_parameter",
            {
                **common,
                "parameterName": parameter_name,
                "valueType": "Int",
                "defaultValue": 0.0,
                "saved": bool(request.get("saved", True)),
                "networkSynced": bool(request.get("networkSynced", True)),
                "preview": preview,
            },
        ),
        (
            "vrc_ensure_animator_state",
            {
                **common,
                "layerName": layer_name,
                "stateName": default_control_name,
                "parameterName": parameter_name,
                "parameterType": "Int",
                "conditionMode": "Equals",
                "threshold": 0.0,
                **({"writeDefaults": request["writeDefaults"]} if "writeDefaults" in request else {}),
                "preview": preview,
            },
        ),
        (
            "vrc_ensure_expression_menu_control",
            {
                **common,
                "menuPath": menu_name,
                "controlName": default_control_name,
                "controlType": "Toggle",
                "parameterName": parameter_name,
                "controlValue": 0.0,
                "preview": preview,
            },
        ),
    ]


def build_create_wardrobe_core_calls(
    params: dict[str, Any],
    preview: bool,
) -> list[tuple[str, dict[str, Any]]]:
    if not preview and "_vrcforge_prepared_unity_execution" in params:
        from prepared_unity_execution import build_prepared_execution_plan, prepared_evidence
        if prepared_evidence(params).get("schema") == "vrcforge.prepared-create-wardrobe.v1":
            return build_prepared_execution_plan(params)
    request = build_create_wardrobe_request(params, preview)
    invalid = validate_create_wardrobe_request(request)
    if invalid is not None:
        raise ValueError(str(invalid["error"]))
    return _build_create_wardrobe_core_calls_from_request(request, preview)


def validate_create_wardrobe_request(
    request: dict[str, Any],
) -> dict[str, Any] | None:
    if not request["parameterName"]:
        return {
            "ok": False,
            "error": "parameterName is required for wardrobe creation.",
        }
    return None


AddWardrobeOutfitRequestBuilder = Callable[
    [dict[str, Any], bool],
    dict[str, Any],
]


@dataclass(frozen=True, slots=True)
class AddWardrobeOutfitPreviewPorts:
    """Fixed preview capability with no approved/live Unity port."""

    build_request: AddWardrobeOutfitRequestBuilder
    load_settings: Callable[[dict[str, Any]], Any]
    invoke_preview: Callable[[Any, dict[str, Any]], dict[str, Any]]


class AddWardrobeOutfitPreviewService:
    """Own only the read/preview Add Wardrobe Outfit path."""

    def __init__(self, ports: AddWardrobeOutfitPreviewPorts) -> None:
        self._ports = ports

    def preview(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        normalized = params or {}
        request = self._ports.build_request(normalized, True)
        invalid = validate_add_wardrobe_outfit_request(request)
        if invalid is not None:
            return invalid
        settings = self._ports.load_settings(normalized)
        payload = self._ports.invoke_preview(settings, request)
        payload.setdefault("ok", True)
        return payload


@dataclass(frozen=True, slots=True)
class AddWardrobeOutfitApprovedWritePorts:
    """Registry-only fixed live Add Wardrobe Outfit capability."""

    build_request: AddWardrobeOutfitRequestBuilder
    load_settings: Callable[[dict[str, Any]], Any]
    invoke_approved: Callable[[Any, dict[str, Any]], dict[str, Any]]
    log: ClothingFxLogPort


class AddWardrobeOutfitApprovedWriteService:
    """Own the approved Add Wardrobe Outfit execution endpoint."""

    def __init__(self, ports: AddWardrobeOutfitApprovedWritePorts) -> None:
        self._ports = ports

    def execute(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        normalized = params or {}
        request = self._ports.build_request(normalized, False)
        invalid = validate_add_wardrobe_outfit_request(request)
        if invalid is not None:
            return invalid
        settings = self._ports.load_settings(normalized)
        payload = self._ports.invoke_approved(settings, request)
        payload.setdefault("ok", True)
        self._ports.log(
            "info",
            "wardrobe",
            "Wardrobe outfit added.",
            {
                "parameterName": request["parameterName"],
                "outfitName": request["outfitName"],
            },
        )
        return payload


def validate_add_wardrobe_outfit_request(
    request: dict[str, Any],
) -> dict[str, Any] | None:
    if not request["parameterName"]:
        return {
            "ok": False,
            "error": "parameterName is required (the existing int wardrobe parameter).",
        }
    if not request["outfitName"]:
        return {
            "ok": False,
            "error": "outfitName is required (display name for the new outfit).",
        }
    if not request["objectPaths"]:
        return {
            "ok": False,
            "error": "objectPaths is required (the new outfit's scene objects to turn on).",
        }
    return None


AddOutfitPartRequestBuilder = Callable[
    [dict[str, Any], bool],
    dict[str, Any],
]


@dataclass(frozen=True, slots=True)
class AddOutfitPartPreviewPorts:
    """Fixed preview capability with no approved/live Unity port."""

    build_request: AddOutfitPartRequestBuilder
    load_settings: Callable[[dict[str, Any]], Any]
    invoke_preview: Callable[[Any, dict[str, Any]], dict[str, Any]]


class AddOutfitPartPreviewService:
    """Own only the read/preview Add Outfit Part path."""

    def __init__(self, ports: AddOutfitPartPreviewPorts) -> None:
        self._ports = ports

    def preview(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        normalized = params or {}
        request = self._ports.build_request(normalized, True)
        invalid = validate_add_outfit_part_request(request)
        if invalid is not None:
            return invalid
        settings = self._ports.load_settings(normalized)
        payload = self._ports.invoke_preview(settings, request)
        payload.setdefault("ok", True)
        return payload


@dataclass(frozen=True, slots=True)
class AddOutfitPartApprovedWritePorts:
    """Registry-only fixed live Add Outfit Part capability."""

    build_request: AddOutfitPartRequestBuilder
    load_settings: Callable[[dict[str, Any]], Any]
    invoke_approved: Callable[[Any, dict[str, Any]], dict[str, Any]]
    log: ClothingFxLogPort


class AddOutfitPartApprovedWriteService:
    """Own the approved Add Outfit Part execution endpoint."""

    def __init__(self, ports: AddOutfitPartApprovedWritePorts) -> None:
        self._ports = ports

    def execute(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        normalized = params or {}
        request = self._ports.build_request(normalized, False)
        invalid = validate_add_outfit_part_request(request)
        if invalid is not None:
            return invalid
        settings = self._ports.load_settings(normalized)
        payload = self._ports.invoke_approved(settings, request)
        payload.setdefault("ok", True)
        self._ports.log(
            "info",
            "wardrobe",
            "Outfit part added.",
            {
                "parameterName": request["parameterName"],
                "partName": request["partName"],
                "value": request.get("value"),
            },
        )
        return payload


def validate_add_outfit_part_request(
    request: dict[str, Any],
) -> dict[str, Any] | None:
    if not request["parameterName"]:
        return {
            "ok": False,
            "error": (
                "parameterName is required (the existing int wardrobe parameter "
                "the part is gated on)."
            ),
        }
    if not request["partName"]:
        return {
            "ok": False,
            "error": "partName is required (display name for the new part toggle).",
        }
    if "value" not in request:
        return {
            "ok": False,
            "error": (
                "value is required (the wardrobe int value N this part belongs to)."
            ),
        }
    if not request["objectPaths"]:
        return {
            "ok": False,
            "error": "objectPaths is required (the part's scene objects to toggle on/off).",
        }
    return None


AddModularAvatarComponentRequestBuilder = Callable[
    [dict[str, Any], bool],
    dict[str, Any],
]


@dataclass(frozen=True, slots=True)
class AddModularAvatarComponentPreviewPorts:
    """Fixed preview capability with no approved/live Unity port."""

    build_request: AddModularAvatarComponentRequestBuilder
    load_settings: Callable[[dict[str, Any]], Any]
    invoke_preview: Callable[[Any, dict[str, Any]], dict[str, Any]]


class AddModularAvatarComponentPreviewService:
    """Own only the read/preview Modular Avatar component path."""

    def __init__(self, ports: AddModularAvatarComponentPreviewPorts) -> None:
        self._ports = ports

    def preview(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        normalized = params or {}
        request = self._ports.build_request(normalized, True)
        invalid = validate_add_modular_avatar_component_request(request)
        if invalid is not None:
            return invalid
        settings = self._ports.load_settings(normalized)
        payload = self._ports.invoke_preview(settings, request)
        payload.setdefault("ok", True)
        return payload


@dataclass(frozen=True, slots=True)
class AddModularAvatarComponentApprovedWritePorts:
    """Registry-only Modular Avatar component approved-write capabilities."""

    build_request: AddModularAvatarComponentRequestBuilder
    load_settings: Callable[[dict[str, Any]], Any]
    invoke_approved: Callable[[Any, dict[str, Any]], dict[str, Any]]
    log: ClothingFxLogPort


class AddModularAvatarComponentApprovedWriteService:
    """Own the approved Modular Avatar component execution endpoint."""

    def __init__(self, ports: AddModularAvatarComponentApprovedWritePorts) -> None:
        self._ports = ports

    def execute(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        normalized = params or {}
        request = self._ports.build_request(normalized, False)
        invalid = validate_add_modular_avatar_component_request(request)
        if invalid is not None:
            return invalid
        settings = self._ports.load_settings(normalized)
        payload = self._ports.invoke_approved(settings, request)
        payload.setdefault("ok", True)
        self._ports.log(
            "info",
            "modular_avatar",
            "Modular Avatar component added.",
            {
                "gameObjectPath": request["gameObjectPath"],
                "componentType": request["componentType"],
            },
        )
        return payload


def validate_add_modular_avatar_component_request(
    request: dict[str, Any],
) -> dict[str, Any] | None:
    if not request["gameObjectPath"]:
        return {
            "ok": False,
            "error": (
                "gameObjectPath is required (the scene object to add the Modular "
                "Avatar component to)."
            ),
        }
    if not request["componentType"]:
        return {
            "ok": False,
            "error": (
                "componentType is required (e.g. MergeArmature, BoneProxy, "
                "MenuInstaller, MergeAnimator, Parameters)."
            ),
        }
    action = request.get("action", "add")
    if action not in {"add", "update"}:
        return {"ok": False, "error": "action must be add or update."}
    if action == "update":
        if type(request.get("componentIndex")) is not int or request["componentIndex"] < 0:
            return {"ok": False, "error": "update requires the existing componentIndex."}
        identity = request.get("expectedComponentGlobalObjectId")
        if not isinstance(identity, str) or not identity.startswith("GlobalObjectId_V1-"):
            return {"ok": False, "error": "update requires the existing component GlobalObjectId."}
        if request.get("allowDuplicate"):
            return {"ok": False, "error": "update cannot add a duplicate component."}
        if not request.get("fields") and not request.get("references"):
            return {"ok": False, "error": "update requires fields or references to change."}
    return None


def finalize_add_modular_avatar_component_verification(
    arguments: dict[str, Any],
    result: Any,
    inspect_component: Callable[[dict[str, Any]], dict[str, Any]],
    read_property: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Attach an independent component readback to an approved MA write.

    The Core write receipt is intentionally not treated as verification.  The
    inspector and property reader are independent read paths for the target
    component, references, scene state, and requested scalar and structured fields.
    """
    source = dict(result) if isinstance(result, dict) else {"result": result}
    if source.get("ok") is not False and (
        source.get("addedComponent") is True or source.get("updatedComponent") is True
    ):
        # The write receipt proves mutation independently of the later readback.
        source.update(mutationStarted=True, mutationApplied=True, changed=True)
        if source.get("sceneSaved") is True:
            source["persistenceState"] = "persisted"
        elif source.get("inMemoryReadback") is True and source.get("readbackVerified") is True:
            source["persistenceState"] = "in_memory"

    def failed(message: str, *, expected: Any = None, observed: Any = None,
               delta: dict[str, Any] | None = None) -> dict[str, Any]:
        failure = {**source, "ok": False, "readbackState": "failed",
                "error": message, "retryable": False,
                "nextAction": "Do not repeat the write. Read the reported property with vrcforge_get_property and compare the reported expected/observed values. For an empty or unresolved MA reference, use vrcforge_read_avatar_descriptor on the intended avatar root, then vrcforge_get_gameobject to check the target's ancestry. Reuse existing project/package/compile evidence; do not infer that a missing Descriptor means the SDK is missing. If the applied state is unwanted, request restoration using this operation's existing checkpoint.",
                **({"expected": expected, "observed": observed, "delta": delta} if delta is not None else {})}
        failure.pop("verified", None)
        return failure

    def read_field(request: dict[str, Any]) -> Any:
        try:
            return read_property(request)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def field_failure(message: str, path: str, expected: Any, read_result: Any) -> dict[str, Any]:
        observed = read_result.get("propertyValue") if isinstance(read_result, dict) else None
        incomplete = isinstance(read_result, dict) and (
            read_result.get("valueIncomplete") is True or read_result.get("valueTruncated") is True)
        return failed(message, expected=expected, observed=observed,
                      delta={"path": "/" + path.replace("~", "~0").replace("/", "~1"),
                             "reason": "readback_incomplete" if incomplete else "readback_failed",
                             "readResult": read_result})
    fields = arguments.get("fields")
    if not isinstance(fields, dict):
        fields = {}
    request = {
        key: arguments[key]
        for key in ("projectPath", "executionTarget", "gameObjectPath", "componentType", "avatarPath")
        if arguments.get(key) is not None
    }
    try:
        inspected = inspect_component(request)
    except Exception as exc:  # pragma: no cover - defensive boundary for live Unity
        return failed(f"Independent Modular Avatar readback failed: {exc}")
    if not isinstance(inspected, dict) or inspected.get("ok") is False:
        error = inspected.get("error") if isinstance(inspected, dict) else None
        return failed(str(error or "Independent Modular Avatar readback failed."))
    references = inspected.get("references")
    if not isinstance(references, list) or any(
        not isinstance(reference, dict) for reference in references
    ):
        return failed("Independent Modular Avatar readback returned malformed reference evidence.")
    requested_references = arguments.get("references")
    inspected_count = int(inspected.get("count") or 0)
    after = source.get("after")
    before = source.get("before")
    expected_component_index = inspected_count - 1 if source.get("addedComponent") is True else 0
    updating = arguments.get("action") == "update"
    if updating:
        expected_component_index = arguments.get("componentIndex")
        if (
            type(expected_component_index) is not int
            or expected_component_index < 0
            or source.get("updatedComponent") is not True
            or source.get("addedComponent") is True
            or source.get("componentIndex") != expected_component_index
            or source.get("componentGlobalObjectId") != arguments.get("expectedComponentGlobalObjectId")
        ):
            return failed("Modular Avatar update did not confirm the exact existing component identity.")
        if not isinstance(before, dict) or before.get("count") != inspected_count:
            return failed("Modular Avatar update changed the component count.")
    if isinstance(after, dict) and isinstance(after.get("count"), int) and inspected_count != after["count"]:
        return failed("Independent Modular Avatar readback count differs from the write receipt.")
    if source.get("addedComponent") is True and isinstance(before, dict) and isinstance(before.get("count"), int) and inspected_count < before["count"] + 1:
        return failed("Independent Modular Avatar readback did not confirm the added component count.")
    reference_readback: dict[str, Any] = {}
    if isinstance(requested_references, dict):
        component_references = [
            item for item in references
            if item.get("componentIndex") == expected_component_index
        ]
        for member, expected in requested_references.items():
            member_name = str(member)
            observed_items = [
                item for item in component_references
                if str(item.get("member")) == member_name
            ]
            # The public request contract uses a string for both reference kinds.
            # An inspector row identifies AvatarObjectReference; an absent requested
            # member is verified as a direct Unity Object through get_property.
            if not observed_items:
                if read_property is None:
                    return field_failure(f"Independent direct Unity Object readback cannot verify reference '{member_name}'.", member_name, expected, None)
                field_result = read_field({
                    **request,
                    "componentType": inspected.get("type") or request.get("componentType"),
                    "propertyPath": member_name,
                    "componentIndex": expected_component_index,
                    "maxItems": 50,
                })
                observed_value = field_result.get("propertyValue") if isinstance(field_result, dict) else None
                if (
                    not isinstance(field_result, dict)
                    or field_result.get("ok") is False
                    or field_result.get("valueTruncated") is True
                    or field_result.get("valueIncomplete") is True
                    or not _direct_unity_object_matches(observed_value, expected)
                ):
                    return field_failure(f"Independent direct Unity Object readback did not confirm reference '{member_name}'.", member_name, expected, field_result)
                reference_readback[member_name] = observed_value
                continue
            if len(observed_items) != 1:
                return failed(f"Independent Modular Avatar readback did not confirm reference '{member_name}'.",
                              expected=expected, observed=observed_items,
                              delta={"path": "/" + member_name, "reason": "reference_count_mismatch"})
            observed = observed_items[0]
            if observed.get("resolved") is not True or not any(
                _normalize_reference_path(observed.get(key)) == _normalize_reference_path(expected)
                for key in ("referencePath", "resolvedPath")
            ):
                return failed(f"Independent Modular Avatar readback did not confirm reference '{member_name}'.",
                              expected=expected, observed=observed,
                              delta={"path": "/" + member_name, "reason": "reference_mismatch"})
            reference_readback[member_name] = observed
    if inspected.get("present") is not True or int(inspected.get("count") or 0) < 1:
        return failed("Independent Modular Avatar readback found no added component.")
    save_scene = arguments.get("saveScene") is True
    if save_scene and type(inspected.get("sceneDirty")) is not bool:
        return failed("Independent Modular Avatar readback could not determine the scene save state.")
    field_readback = {}
    field_enum_readback = {}
    if fields:
        if read_property is None:
            return failed("Independent Modular Avatar readback cannot verify fields.")
        for property_path, expected in fields.items():
            if (updating and property_path == "Bindings"
                    and inspected.get("type") == "nadena.dev.modular_avatar.core.ModularAvatarBlendshapeSync"):
                retained = source.get("retainedBindings")
                if not isinstance(retained, list) or not isinstance(expected, list):
                    return failed("Missing pre-write Blendshape Sync bindings for independent verification.")
                expected = retained + expected
            max_items = max(50, len(expected)) if isinstance(expected, list) else 50
            field_result = read_field({
                **request,
                "componentType": inspected.get("type") or request.get("componentType"),
                "propertyPath": str(property_path),
                "componentIndex": expected_component_index,
                "maxItems": max_items,
            })
            if (
                not isinstance(field_result, dict)
                or field_result.get("ok") is False
                or "propertyValue" not in field_result
                or field_result.get("valueTruncated") is True
                or field_result.get("valueIncomplete") is True
            ):
                return field_failure(f"Independent field readback failed for field '{property_path}'.", str(property_path), expected, field_result)
            observed = field_result["propertyValue"]
            difference = _requested_value_difference(observed, expected, field_result.get("enumValues"))
            if difference is not None:
                return failed(f"Independent field readback mismatched field '{property_path}'.",
                              expected=difference["expected"], observed=difference["observed"],
                              delta={"path": "/" + str(property_path).replace("~", "~0").replace("/", "~1") + difference["path"],
                                     "reason": difference["reason"]})
            field_readback[str(property_path)] = observed
            if isinstance(field_result.get("enumValues"), dict) and field_result["enumValues"]:
                field_enum_readback[str(property_path)] = field_result["enumValues"]
    readback = {
        "gameObjectPath": inspected.get("gameObjectPath"),
        "componentType": inspected.get("type"),
        "present": True,
        "count": inspected.get("count"),
        "references": references,
        "referenceReadback": reference_readback,
        "sceneDirty": inspected.get("sceneDirty"),
        "fields": field_readback,
        "enumValues": field_enum_readback,
    }
    # Ordinary scene writes modify the open Unity scene in memory without auto-saving.
    # Exact configuration readback is still verified in memory and reported cleanly.
    in_memory = source.get("sceneSaved") is not True or inspected.get("sceneDirty") is True
    return {
        **source,
        "verified": True,
        "readback": readback,
        "mutationStarted": source.get("addedComponent") is True or source.get("updatedComponent") is True,
        "mutationApplied": source.get("addedComponent") is True or source.get("updatedComponent") is True,
        "changed": source.get("addedComponent") is True or source.get("updatedComponent") is True,
        "sceneSaved": False if in_memory else True,
        "inMemoryReadback": True if in_memory else source.get("inMemoryReadback", False),
        "readbackVerified": True,
        "persistedReadback": not in_memory,
        "persistenceState": "in_memory" if in_memory else "persisted",
        "commitState": "committed",
        "pending": False,
        "sceneDirty": inspected.get("sceneDirty"),
        **({"sceneSaveNotice": "改动在内存里，场景还没保存", "note": "Component configuration verified in memory (改动在内存里，场景还没保存); save the target scene when ready. Do not add the component again."} if in_memory else {}),
    }


def _normalize_reference_path(value: Any) -> str:
    return str(value or "").replace("\\", "/").strip("/")


def _object_reference_intent_matches(observed: Any, expected: Mapping[str, Any]) -> bool:
    """True when expected states only Unity-object identity the observed description carries.

    The request may name the target by referencePath (scene hierarchy or asset
    path) or by exact globalObjectId.  The readback describes the stored object
    with assetPath/hierarchyPath/globalObjectId.  An identity channel must match
    exactly; an observed object without identity never matches.
    """
    if not isinstance(observed, dict) or not isinstance(expected, Mapping):
        return False
    keys = {str(key) for key in expected}
    if not keys or not keys <= {"referencePath", "globalObjectId"}:
        return False
    expected_oid = str(expected.get("globalObjectId") or "").strip()
    if expected_oid:
        return str(observed.get("globalObjectId") or "").strip() == expected_oid
    expected_path = _normalize_reference_path(expected.get("referencePath"))
    if not expected_path:
        return False
    return (
        _normalize_reference_path(observed.get("hierarchyPath")) == expected_path
        or _normalize_reference_path(observed.get("assetPath")) == expected_path
    )


def _direct_unity_object_matches(observed: Any, expected: Any) -> bool:
    if not isinstance(observed, dict) or not isinstance(expected, str):
        return False
    if any(observed.get(marker) is True for marker in ("__incomplete", "__truncated", "__cycle")):
        return False
    expected_path = _normalize_reference_path(expected)
    return bool(expected_path) and (
        _normalize_reference_path(observed.get("assetPath")) == expected_path
        or _normalize_reference_path(observed.get("hierarchyPath")) == expected_path
    )


def _requested_value_matches(
    observed: Any, expected: Any, enum_values: Any = None, pointer: str = "",
) -> bool:
    return _requested_value_difference(observed, expected, enum_values, pointer) is None


def _requested_value_difference(
    observed: Any, expected: Any, enum_values: Any = None, pointer: str = "",
) -> dict[str, Any] | None:
    """Compare requested field content while allowing typed default members.

    Component property reads describe the complete CLR value.  A write request
    may intentionally provide only selected members of a structured element;
    those requested members must match exactly, while Unity-filled defaults may
    remain in the observed object.
    """
    difference = {"path": pointer, "expected": expected, "observed": observed, "reason": "value_mismatch"}
    if isinstance(expected, dict):
        if not isinstance(observed, dict):
            return {**difference, "reason": "type_mismatch"}
        # A structured member holding a Unity object reference is written by
        # referencePath/globalObjectId but read back as the object description
        # (assetPath/hierarchyPath/globalObjectId).  Match through those exact
        # identity channels instead of requiring the write vocabulary to equal
        # the read vocabulary key-for-key.
        if _object_reference_intent_matches(observed, expected):
            if not any(observed.get(marker) is True for marker in ("__incomplete", "__truncated", "__cycle")):
                return None
        for key, value in expected.items():
            child_path = pointer + "/" + str(key).replace("~", "~0").replace("/", "~1")
            if key not in observed:
                return {"path": child_path, "expected": value, "observed": None, "reason": "missing_member"}
            child = _requested_value_difference(observed[key], value, enum_values, child_path)
            if child is not None:
                return child
        if any(observed.get(marker) is True for marker in ("__incomplete", "__truncated", "__cycle")):
            return {**difference, "reason": "readback_incomplete"}
        return None
    if isinstance(expected, list):
        if not isinstance(observed, list):
            return {**difference, "reason": "type_mismatch"}
        if len(observed) != len(expected):
            return {**difference, "reason": "array_length_mismatch"}
        for index, (actual, wanted) in enumerate(zip(observed, expected)):
            child = _requested_value_difference(actual, wanted, enum_values, pointer + "/" + str(index))
            if child is not None:
                return child
        return None
    if isinstance(expected, str) and isinstance(observed, dict):
        return None if _direct_unity_object_matches(observed, expected) else difference
    if isinstance(expected, bool):
        return None if isinstance(observed, bool) and observed is expected else difference
    # Enum names remain the public display value. Numeric equivalence requires
    # independent CLR metadata from this exact property read, never a name map
    # inferred from the write receipt or from a particular component package.
    if type(expected) is int and isinstance(observed, str):
        enum = enum_values.get(pointer) if isinstance(enum_values, dict) else None
        matches = (isinstance(enum, dict) and isinstance(enum.get("type"), str)
                and bool(enum["type"]) and enum.get("name") == observed
                and type(enum.get("value")) is int and enum["value"] == expected)
        return None if matches else difference
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        return None if isinstance(observed, (int, float)) and not isinstance(observed, bool) and observed == expected else difference
    return None if observed == expected else difference


ManageWardrobeRequestBuilder = Callable[
    [dict[str, Any], bool],
    dict[str, Any],
]


@dataclass(frozen=True, slots=True)
class ManageWardrobePreviewPorts:
    """Fixed preview capability with no approved/live Unity port."""

    build_request: ManageWardrobeRequestBuilder
    load_settings: Callable[[dict[str, Any]], Any]
    invoke_preview: Callable[[Any, dict[str, Any]], dict[str, Any]]


class ManageWardrobePreviewService:
    """Own only the read/preview Manage Wardrobe path."""

    def __init__(self, ports: ManageWardrobePreviewPorts) -> None:
        self._ports = ports

    def preview(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        normalized = params or {}
        request = self._ports.build_request(normalized, True)
        invalid = validate_manage_wardrobe_request(request)
        if invalid is not None:
            return invalid
        settings = self._ports.load_settings(normalized)
        payload = self._ports.invoke_preview(settings, request)
        payload.setdefault("ok", True)
        return payload


@dataclass(frozen=True, slots=True)
class ManageWardrobeApprovedWritePorts:
    """Registry-only fixed live Manage Wardrobe capability."""

    build_request: ManageWardrobeRequestBuilder
    load_settings: Callable[[dict[str, Any]], Any]
    invoke_approved: Callable[[Any, dict[str, Any]], dict[str, Any]]
    log: ClothingFxLogPort


class ManageWardrobeApprovedWriteService:
    """Own the approved Manage Wardrobe execution endpoint."""

    def __init__(self, ports: ManageWardrobeApprovedWritePorts) -> None:
        self._ports = ports

    def execute(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        normalized = params or {}
        request = self._ports.build_request(normalized, False)
        invalid = validate_manage_wardrobe_request(request)
        if invalid is not None:
            return invalid
        settings = self._ports.load_settings(normalized)
        payload = self._ports.invoke_approved(settings, request)
        payload.setdefault("ok", True)
        self._ports.log(
            "info",
            "wardrobe",
            "Wardrobe management action executed.",
            {
                "parameterName": request["parameterName"],
                "action": request["action"],
            },
        )
        return payload


def validate_manage_wardrobe_request(
    request: dict[str, Any],
) -> dict[str, Any] | None:
    if not request["action"]:
        return {
            "ok": False,
            "error": "action is required for wardrobe management.",
        }
    if not request["parameterName"]:
        return {
            "ok": False,
            "error": "parameterName is required for wardrobe management.",
        }
    return None


CreateWardrobeRequestBuilder = Callable[
    [dict[str, Any], bool],
    dict[str, Any],
]
CreateWardrobeCallsBuilder = Callable[
    [dict[str, Any], bool],
    list[tuple[str, dict[str, Any]]],
]
CreateWardrobeStepPort = Callable[[dict[str, Any]], dict[str, Any]]


@dataclass(frozen=True, slots=True)
class CreateWardrobePreviewPorts:
    """Three fixed preview steps with no approved/live capability."""

    build_request: CreateWardrobeRequestBuilder
    build_calls: CreateWardrobeCallsBuilder
    ensure_parameter: CreateWardrobeStepPort
    ensure_animator: CreateWardrobeStepPort
    ensure_menu: CreateWardrobeStepPort


def _create_wardrobe_step_arguments(
    params: dict[str, Any], arguments: dict[str, Any],
) -> dict[str, Any]:
    # These selectors belong to the primitive handler, not its frozen Core
    # arguments. Keep an explicit target from falling back to dashboard state.
    connection = {
        key: params[key]
        for key in (
            "projectPath", "project_path", "projectRoot", "project_root",
            "settings_path", "unity_host", "unity_port", "unity_instance",
            "executionTarget",
        )
        if key in params
    }
    return {**arguments, **connection}


class CreateWardrobePreviewService:
    """Own the complete read/preview Wardrobe creation sequence."""

    def __init__(self, ports: CreateWardrobePreviewPorts) -> None:
        self._ports = ports

    def preview(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        normalized = params or {}
        request = self._ports.build_request(normalized, True)
        invalid = validate_create_wardrobe_request(request)
        if invalid is not None:
            return invalid
        calls = self._ports.build_calls(normalized, True)
        results = (
            self._ports.ensure_parameter(_create_wardrobe_step_arguments(normalized, calls[0][1])),
            self._ports.ensure_animator(_create_wardrobe_step_arguments(normalized, calls[1][1])),
            self._ports.ensure_menu(_create_wardrobe_step_arguments(normalized, calls[2][1])),
        )
        steps = [
            {"tool": calls[index][0], "result": result}
            for index, result in enumerate(results)
        ]
        ok = all(bool(step["result"].get("ok")) for step in steps)
        return {
            "ok": ok,
            "preview": True,
            "action": "create_wardrobe",
            "parameterName": request["parameterName"],
            "steps": steps,
            "error": next(
                (
                    step["result"].get("error")
                    for step in steps
                    if not step["result"].get("ok")
                ),
                None,
            ),
        }


@dataclass(frozen=True, slots=True)
class CreateWardrobeApprovedWritePorts:
    """Registry-only fixed Wardrobe creation sequence."""

    build_request: CreateWardrobeRequestBuilder
    build_calls: CreateWardrobeCallsBuilder
    ensure_parameter: CreateWardrobeStepPort
    ensure_animator: CreateWardrobeStepPort
    ensure_menu: CreateWardrobeStepPort
    log: ClothingFxLogPort


class CreateWardrobeApprovedWriteService:
    """Own the approved fail-fast Wardrobe creation endpoint."""

    def __init__(self, ports: CreateWardrobeApprovedWritePorts) -> None:
        self._ports = ports

    def execute(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        normalized = params or {}
        request = self._ports.build_request(normalized, False)
        invalid = validate_create_wardrobe_request(request)
        if invalid is not None:
            return invalid
        calls = self._ports.build_calls(normalized, False)
        step_ports = (
            self._ports.ensure_parameter,
            self._ports.ensure_animator,
            self._ports.ensure_menu,
        )
        steps: list[dict[str, Any]] = []
        for index, invoke in enumerate(step_ports):
            try:
                result = invoke(_create_wardrobe_step_arguments(normalized, calls[index][1]))
            except Exception as exc:
                result = {"ok": False, "error": str(exc), "commitState": "unknown"}
            steps.append({"tool": calls[index][0], "result": result})
            verified = (
                result.get("ok") is True
                and result.get("verified") is True
                and (
                    result.get("persistedReadback") is True
                    or (result.get("inMemoryReadback") is True and result.get("readbackVerified") is True)
                )
                and result.get("committed") is True
                and result.get("commitState") == "committed"
                and isinstance(result.get("readback"), dict)
                and bool(result["readback"])
                and result.get("preview") is not True
                and result.get("checkpointRecoveryRequired") is not True
                and str(result.get("status") or "").casefold() in {"", "completed", "applied", "ok"}
            )
            if not verified:
                prior_committed = index > 0
                reported_write = any(
                    result.get(field) is True
                    for field in ("mutationStarted", "mutationApplied", "committed")
                ) or result.get("commitState") in {"committed", "partial"}
                started = True if prior_committed or reported_write else result.get("mutationStarted")
                state = (
                    "partial" if prior_committed else
                    "rolled_back" if result.get("commitState") == "rolled_back" else
                    "not_started" if started is False else "unknown"
                )
                return {
                    "schema": "vrcforge.create_wardrobe.receipt.v1",
                    "ok": False,
                    "status": "failed",
                    "verified": False,
                    "committed": False,
                    "mutationStarted": started,
                    "mutationApplied": (
                        True if prior_committed else False
                        if state in {"not_started", "rolled_back"} else result.get("mutationApplied")
                    ),
                    "commitState": state,
                    "checkpointRecoveryRequired": prior_committed or state == "unknown" or result.get("checkpointRecoveryRequired") is True,
                    "action": "create_wardrobe",
                    "parameterName": request["parameterName"],
                    "steps": steps,
                    "error": result.get("error") or result.get("message") or "Wardrobe step did not return verified persisted completion.",
                }
        self._ports.log(
            "info",
            "wardrobe",
            "Wardrobe skeleton created.",
            {"parameterName": request["parameterName"]},
        )
        all_persisted = all(step["result"].get("persistedReadback") is True for step in steps)
        return {
            "schema": "vrcforge.create_wardrobe.receipt.v1",
            "ok": True,
            "status": "completed",
            "verified": True,
            "saved": all_persisted,
            "sceneSaved": False,
            "inMemoryReadback": not all_persisted,
            "readbackVerified": True,
            "persistedReadback": all_persisted,
            "persistenceState": "persisted" if all_persisted else "in_memory",
            **({} if all_persisted else {"sceneSaveNotice": "改动在内存里，场景还没保存"}),
            "committed": True,
            "commitState": "committed",
            "mutationStarted": True,
            "mutationApplied": True,
            "checkpointRecoveryRequired": False,
            "readback": {
                "wardrobeStage": "skeleton",
                "selectorDefault": {"value": calls[0][1]["defaultValue"], "source": "skeleton_seed"},
                "authorOutfitBindingsAdded": False,
                "defaultOutfitChosenByThisOperation": False,
                "steps": [
                    {"tool": step["tool"], "readback": step["result"]["readback"]}
                    for step in steps
                ]
            },
            "preview": False,
            "action": "create_wardrobe",
            "parameterName": request["parameterName"],
            "wardrobeStage": "skeleton",
            "strictWardrobeVerified": False,
            "nextSteps": [
                "The verified receipt covers the parameter, default FX state and menu only; "
                "a one-value skeleton is not a verified wardrobe. Do not repeat create_wardrobe.",
                "Before writes that depend on the default outfit, inspect the author asset and current "
                "instance read-only, then ask only if the user has not already chosen a default.",
                "Install the first outfit separately using preview/add_outfit with manageWardrobe=false "
                "or the exposed instantiate/setup tools; read back its exact object paths and setup result.",
                "Use vrcforge_preview_add_wardrobe_outfit and approved vrcforge_add_wardrobe_outfit "
                "with the existing Int parameter, verified object paths and explicit approved value.",
                "Review existingClipChanges for missing mutual-exclusion and restoration curves. "
                "Existing bindings are preserved. Check all affected states, including default, with a fresh vrcforge_scan_wardrobe. "
                "Only a strict scan match permits the full add_outfit workflow for later outfits; "
                "configuration recognition does not prove runtime or visual acceptance.",
            ],
            "steps": steps,
        }


def _carry_setup_progress(result: dict[str, Any], progress: dict[str, Any]) -> None:
    steps = progress.get("steps") or []
    written = any(isinstance(step, dict) and isinstance(step.get("result"), dict)
                  and (step["result"].get("committed") is True or step["result"].get("changed") is True)
                  for step in steps)
    for field in ("steps", "mutationStarted", "committed"):
        if field in progress:
            result.setdefault(field, progress[field])
    if written or progress.get("committed") is True:
        result.update(committed=True, commitState="partial", checkpointRecoveryRequired=True)
    elif progress.get("mutationStarted") is True:
        result.setdefault("committed", None)
        result.update(commitState="unknown", checkpointRecoveryRequired=True)


def normalize_setup_outfit_terminal_payload(payload: dict[str, Any]) -> dict[str, Any]:
    status = str(payload.get("status") or "").lower()
    if status in {"error", "timeout", "unavailable"}:
        payload["ok"] = False
        _carry_setup_progress(payload, payload)
    elif status in {"completed", ""}:
        payload.setdefault("ok", True)
    return payload


def preserve_setup_outfit_terminal_authority(
    previous: dict[str, Any], terminal: dict[str, Any]
) -> dict[str, Any]:
    result = dict(terminal)
    status = str(result.get("status") or "").lower()
    if status == "completed":
        complete_receipt = (
            result.get("committed") is True
            and result.get("commitState") == "complete"
            and result.get("checkpointRecoveryRequired") is False
            and bool(str(result.get("outfitGlobalObjectId") or "").strip())
        )
        if complete_receipt:
            return result
        result["ok"] = False
        result["status"] = "error"
        result["error"] = (
            "Setup Outfit completed without its exact committed readback receipt."
        )
        status = "error"
    if status not in {"error", "timeout", "unavailable"}:
        return result
    for field in ("avatarPath", "outfitPath", "outfitGlobalObjectId"):
        if not result.get(field) and previous.get(field):
            result[field] = previous[field]
    _carry_setup_progress(result, previous)
    return result


def is_setup_outfit_job_pending(payload: dict[str, Any]) -> bool:
    status = str(payload.get("status") or "").lower()
    return bool(payload.get("jobId") or payload.get("job_id")) and (
        payload.get("pending") is True or status in {"pending", "running"}
    )


def setup_outfit_timeout_payload(
    job_id: str,
    last_payload: dict[str, Any],
    last_error: str | None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "ok": False,
        "pending": False,
        "status": "timeout",
        "jobId": job_id,
        "lastStatus": last_payload.get("status"),
        "error": f"Setup Outfit job {job_id} did not finish before the poll timeout.",
        "lastPayload": last_payload,
    }
    if last_error:
        result["lastPollError"] = last_error
    for field in (
        "avatarPath",
        "outfitPath",
        "outfitGlobalObjectId",
        "mutationStarted",
    ):
        if field in last_payload:
            result[field] = last_payload[field]
    _carry_setup_progress(result, last_payload)
    return result


def coerce_setup_outfit_float_param(
    params: dict[str, Any],
    names: tuple[str, ...],
    default: float,
    minimum: float,
    maximum: float,
) -> float:
    raw: Any = None
    for name in names:
        if name in params:
            raw = params.get(name)
            break
    if raw is None:
        value = default
    else:
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = default
    return max(minimum, min(value, maximum))


def build_setup_outfit_request(
    params: dict[str, Any],
    confirm: bool,
) -> dict[str, Any]:
    target_id = str(params.get("targetGlobalObjectId") or "").strip()
    return {
        **({"targetGlobalObjectId": target_id} if target_id else {}),
        "avatarPath": str(
            params.get("avatar_path") or params.get("avatarPath") or ""
        ).strip(),
        "outfitPath": str(
            params.get("outfit_path") or params.get("outfitPath") or ""
        ).strip(),
        "preview": not confirm,
        "saveScene": bool(params.get("save_scene", params.get("saveScene", False))),
    }


class InspectOutfitPackagePort(Protocol):
    def __call__(self, package_path: str | None, *, max_entries: int = 5000, archive_cursor: str | None = None) -> dict[str, Any]: ...


class BuildOutfitImportPlanPort(Protocol):
    def __call__(
        self,
        *,
        package_path: str,
        project_path: str | None = None,
        target_folder: str | None = None,
        selected_unitypackage: str | None = None,
        dependency_mode: str = "auto",
        selected_prefab: str | None = None,
        base_avatar_name: str | None = None,
        max_entries: int = 5000,
    ) -> dict[str, Any]: ...


class CreateApplyRequestPort(Protocol):
    def __call__(
        self,
        params: dict[str, Any],
        *,
        internal_wrapper: bool = False,
    ) -> dict[str, Any]: ...


class PreparedWritePort(Protocol):
    def __call__(
        self,
        arguments: dict[str, Any],
        preview: Any,
    ) -> tuple[dict[str, Any], Any]: ...


class RequestSupervisedUnityWritePort(Protocol):
    def __call__(
        self,
        target_tool: str,
        request: Any,
        *,
        reason: str,
        preview_callback: Callable[[], dict[str, Any]] | None = None,
        allow_mock_execute: bool = False,
        extra_arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class WardrobeOutfitWorkflowPorts:
    """Capabilities supplied to the wardrobe/outfit owner at composition time.

    Read and preview ports may inspect the selected Unity project. This owner has no
    project-write, checkpoint, approval-store, process, transport, or auth-token
    authority of its own.
    """

    selected_project_path: Callable[[], str]
    inspect_package: InspectOutfitPackagePort
    build_import_plan: BuildOutfitImportPlanPort
    create_apply_request: CreateApplyRequestPort
    request_supervised_write: RequestSupervisedUnityWritePort

    scan_avatar_items: Callable[[dict[str, Any]], dict[str, Any]]
    scan_avatar_controls: Callable[[dict[str, Any]], dict[str, Any]]
    scan_wardrobe: Callable[[dict[str, Any]], dict[str, Any]]
    scan_clothes: Callable[[Any], dict[str, Any]]
    generate_clothing_fx: Callable[[Any], dict[str, Any]]
    preview_apply_clothing_fx: Callable[[Any], dict[str, Any]]

    preview_setup_outfit: Callable[[dict[str, Any]], dict[str, Any]]
    preview_add_wardrobe_outfit: Callable[[dict[str, Any]], dict[str, Any]]
    preview_add_outfit_part: Callable[[dict[str, Any]], dict[str, Any]]
    preview_add_modular_avatar_component: Callable[[dict[str, Any]], dict[str, Any]]
    preview_manage_wardrobe: Callable[[dict[str, Any]], dict[str, Any]]
    preview_create_wardrobe: Callable[[dict[str, Any]], dict[str, Any]]

    preview_add_outfit: Callable[[dict[str, Any]], dict[str, Any]]


@dataclass(frozen=True, slots=True)
class WardrobeOutfitApprovedWriteHandlers:
    """Write capabilities handed only to the supervised approval registry."""

    apply_clothing_fx: Callable[[dict[str, Any]], dict[str, Any]]
    setup_outfit: Callable[[dict[str, Any]], dict[str, Any]]
    add_wardrobe_outfit: Callable[[dict[str, Any]], dict[str, Any]]
    add_outfit_part: Callable[[dict[str, Any]], dict[str, Any]]
    add_modular_avatar_component: Callable[[dict[str, Any]], dict[str, Any]]
    manage_wardrobe: Callable[[dict[str, Any]], dict[str, Any]]
    create_wardrobe: Callable[[dict[str, Any]], dict[str, Any]]
    prepare_add_outfit: PreparedWritePort
    add_outfit: Callable[[dict[str, Any]], dict[str, Any]]
    prepare_import_package: PreparedWritePort
    import_package: Callable[[dict[str, Any]], dict[str, Any]]


class WardrobeOutfitWorkflowService:
    """Own wardrobe/outfit read, preview and approval-request orchestration."""

    def __init__(self, ports: WardrobeOutfitWorkflowPorts) -> None:
        self._ports = ports

    @staticmethod
    def _params(params: dict[str, Any] | None) -> dict[str, Any]:
        return params or {}

    @staticmethod
    def _text(params: dict[str, Any], camel: str, snake: str) -> str:
        return str(params.get(camel) or params.get(snake) or "").strip()

    def inspect_outfit_package(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        normalized = self._params(params)
        package_path = self._text(normalized, "packagePath", "package_path")
        cursor = self._text(normalized, "archiveCursor", "archive_cursor")
        if not package_path and not cursor:
            raise WardrobeOutfitWorkflowError("packagePath or archiveCursor is required.")
        max_entries = int(normalized.get("maxEntries") or normalized.get("max_entries") or 5000)
        if cursor:
            return self._ports.inspect_package(package_path or None, max_entries=max_entries, archive_cursor=cursor)
        return self._ports.inspect_package(package_path, max_entries=max_entries)

    def plan_outfit_import(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        normalized = self._params(params)
        package_path = self._text(normalized, "packagePath", "package_path")
        if not package_path:
            raise WardrobeOutfitWorkflowError("packagePath is required.")
        project_path = self._text(normalized, "projectPath", "project_path")
        if not project_path:
            project_path = str(self._ports.selected_project_path() or "").strip()
        build_kwargs = dict(
            package_path=package_path,
            project_path=project_path or None,
            target_folder=self._text(normalized, "targetFolder", "target_folder") or None,
            selected_unitypackage=self._text(
                normalized,
                "selectedUnityPackage",
                "selected_unitypackage",
            )
            or None,
            selected_prefab=self._text(normalized, "selectedPrefab", "selected_prefab") or None,
            base_avatar_name=self._text(normalized, "baseAvatarName", "base_avatar_name") or None,
            max_entries=int(normalized.get("maxEntries") or normalized.get("max_entries") or 5000),
        )
        dependency_mode = self._text(normalized, "dependencyMode", "dependency_mode")
        if dependency_mode:
            build_kwargs["dependency_mode"] = dependency_mode
        if "avatarTexturePaths" not in normalized:
            return self._ports.build_import_plan(**build_kwargs)
        paths = normalized["avatarTexturePaths"]
        if paths is None:
            raise WardrobeOutfitWorkflowError("avatarTexturePaths must be an array of exact loose texture paths.")
        try:
            return self._ports.build_import_plan(**build_kwargs, avatar_texture_paths=paths)
        except ValueError as exc:
            raise WardrobeOutfitWorkflowError(str(exc)) from exc

    def request_outfit_import(
        self,
        params: dict[str, Any] | None = None,
        *,
        agent_name: str = "desktop-agent",
    ) -> dict[str, Any]:
        normalized = dict(self._params(params))
        preview = self.plan_outfit_import(normalized)
        plan_payload = preview.get("plan") if isinstance(preview.get("plan"), dict) else {}
        if not preview.get("ok") or not plan_payload.get("readyToApply"):
            raise WardrobeOutfitWorkflowError(
                str(preview.get("error") or "Outfit import plan is not ready to apply.")
            )
        return self._ports.create_apply_request(
            {
                "target_tool": "vrcforge_import_outfit_package",
                "arguments": normalized,
                "reason": "Import outfit package through VRCForge supervised Golden Path.",
                "preview": preview,
                "agent_name": agent_name,
            }
        )

    def scan_avatar_items(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._ports.scan_avatar_items(self._params(params))

    def scan_avatar_controls(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._ports.scan_avatar_controls(self._params(params))

    def scan_wardrobe(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._ports.scan_wardrobe(self._params(params))

    def scan_clothes(self, request: Any) -> dict[str, Any]:
        return self._ports.scan_clothes(request)

    def request_toggle_clothing(self, request: Any) -> dict[str, Any]:
        return self._ports.request_supervised_write(
            "vrcforge_toggle_scene_object",
            request,
            reason="Change the selected Unity clothing object's active state.",
        )

    def generate_clothing_fx(self, request: Any) -> dict[str, Any]:
        return self._ports.generate_clothing_fx(request)

    def request_apply_clothing_fx(self, request: Any) -> dict[str, Any]:
        return self._ports.request_supervised_write(
            "vrcforge_apply_clothing_fx",
            request,
            reason="Author the planned clothing FX assets in the selected Unity project.",
            preview_callback=lambda: self._ports.preview_apply_clothing_fx(request),
        )

    def preview_setup_outfit(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._ports.preview_setup_outfit(self._params(params))

    def preview_add_wardrobe_outfit(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._ports.preview_add_wardrobe_outfit(self._params(params))

    def preview_add_outfit_part(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._ports.preview_add_outfit_part(self._params(params))

    def preview_add_modular_avatar_component(
        self,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._ports.preview_add_modular_avatar_component(self._params(params))

    def preview_manage_wardrobe(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._ports.preview_manage_wardrobe(self._params(params))

    def preview_create_wardrobe(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._ports.preview_create_wardrobe(self._params(params))

    def preview_add_outfit(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._ports.preview_add_outfit(self._params(params))
