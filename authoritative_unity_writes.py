from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from external_tool_result_contract import no_change_observation
from animation_curve_input import (
    CORE_TOOL_NAME as ANIMATION_CURVE_TOOL,
    bind_authoritative_preview as bind_animation_curve_preview,
    build_preview_arguments as build_animation_curve_preview_arguments,
)
from material_shader_assignment import (
    MaterialShaderAssignmentError,
    TOOL_NAME as MATERIAL_SHADER_ASSIGNMENT_TOOL,
    bind_authoritative_preview as bind_material_shader_preview,
    build_preview_arguments as build_material_shader_preview_arguments,
    validate_apply_result as validate_material_shader_apply_result,
)
from material_texture_assignment import (
    TOOL_NAME as MATERIAL_TEXTURE_ASSIGNMENT_TOOL,
    MaterialTextureAssignmentError,
    bind_authoritative_preview as bind_material_texture_preview,
    build_preview_arguments as build_material_texture_preview_arguments,
    validate_apply_result as validate_material_texture_apply_result,
)
from material_variant_flatten import (
    TOOL_NAME as MATERIAL_VARIANT_FLATTEN_TOOL,
    MaterialVariantFlattenError,
    bind_authoritative_preview as bind_material_variant_flatten_preview,
    build_preview_arguments as build_material_variant_flatten_preview_arguments,
    validate_apply_result as validate_material_variant_flatten_apply_result,
)
from renderer_material_slot_assignment import (
    TOOL_NAME as RENDERER_MATERIAL_SLOT_TOOL,
    RendererMaterialSlotError,
    bind_authoritative_preview as bind_renderer_material_slot_preview,
    build_preview_arguments as build_renderer_material_slot_preview_arguments,
    validate_apply_result as validate_renderer_material_slot_apply_result,
)
from atomic_reference_rename import (
    TOOL_NAME as ATOMIC_REFERENCE_RENAME_TOOL,
    AtomicReferenceRenameError,
    bind_authoritative_preview as bind_atomic_reference_rename_preview,
    build_preview_arguments as build_atomic_reference_rename_preview_arguments,
    validate_authoritative_apply_result as validate_atomic_reference_rename_apply_result,
)
from parameter_bit_packing import (
    TOOL_NAME as PARAMETER_BIT_PACKING_TOOL,
    ParameterBitPackingError,
    bind_authoritative_preview as bind_parameter_bit_packing_preview,
    build_preview_arguments as build_parameter_bit_packing_preview_arguments,
    validate_apply_result as validate_parameter_bit_packing_apply_result,
)
from component_feature_write import (
    TOOL_NAME as COMPONENT_FEATURE_TOOL,
    ComponentFeatureWriteError,
    bind_authoritative_preview as bind_component_feature_preview,
    build_preview_arguments as build_component_feature_preview_arguments,
)
from constraint_source_write import (
    TOOL_NAME as CONSTRAINT_SOURCE_TOOL,
    ConstraintSourceWriteError,
    bind_authoritative_preview as bind_constraint_source_preview,
    build_preview_arguments as build_constraint_source_preview_arguments,
)
from scene_object_copy import (
    DUPLICATE_TOOL_NAME,
    PREFAB_TOOL_NAME,
    SceneObjectCopyError,
    bind_authoritative_preview as bind_scene_object_copy_preview,
    build_preview_arguments as build_scene_object_copy_preview_arguments,
)
from texture_import_settings import (
    TOOL_NAME as TEXTURE_IMPORT_SETTINGS_TOOL,
    TextureImportSettingsError,
    bind_authoritative_preview as bind_texture_import_settings_preview,
    build_preview_arguments as build_texture_import_settings_preview_arguments,
)
from model_import_settings import (
    TOOL_NAME as MODEL_IMPORT_SETTINGS_TOOL,
    ModelImportSettingsError,
    bind_authoritative_preview as bind_model_import_settings_preview,
    build_preview_arguments as build_model_import_settings_preview_arguments,
)
from scene_asset_save import (
    TOOL_NAME as SAVE_NEW_SCENE_TOOL,
    SceneAssetSaveError,
    bind_authoritative_preview as bind_scene_asset_save_preview,
    build_preview_arguments as build_scene_asset_save_preview_arguments,
    validate_apply_result as validate_scene_asset_save_apply_result,
)
from scene_asset_save_current import (
    TOOL_NAME as SAVE_CURRENT_SCENE_TOOL,
    CurrentSceneSaveError,
    bind_authoritative_preview as bind_current_scene_save_preview,
    build_preview_arguments as build_current_scene_save_preview_arguments,
    validate_apply_result as validate_current_scene_save_apply_result,
)
from project_asset_copy import (
    TOOL_NAME as PROJECT_ASSET_COPY_TOOL,
    ProjectAssetCopyError,
    bind_authoritative_preview as bind_project_asset_copy_preview,
    build_preview_arguments as build_project_asset_copy_preview_arguments,
    validate_apply_result as validate_project_asset_copy_apply_result,
)
from generated_asset_relocation import (
    TOOL_NAME as GENERATED_ASSET_RELOCATION_TOOL,
    GeneratedAssetRelocationError,
    bind_authoritative_preview as bind_generated_asset_relocation_preview,
    build_preview_arguments as build_generated_asset_relocation_preview_arguments,
    validate_apply_result as validate_generated_asset_relocation_apply_result,
)
from unity_asset_move import (
    TOOL_NAME as ASSET_MOVE_TOOL, AssetMoveError,
    bind_preview as bind_asset_move_preview,
    build_preview_arguments as build_asset_move_preview_arguments,
    validate_apply as validate_asset_move_apply_result,
)
from scene_asset_duplicate import (
    TOOL_NAME as SCENE_ASSET_DUPLICATE_TOOL,
    SceneAssetDuplicateError,
    bind_authoritative_preview as bind_scene_asset_duplicate_preview,
    build_preview_arguments as build_scene_asset_duplicate_preview_arguments,
    validate_apply_result as validate_scene_asset_duplicate_apply_result,
)
from stage1_atomic_writes import (
    SCENE_SAVE_TOOL,
    SCENE_TRANSITION_TOOL,
    TEXTURE_PATCH_TOOL,
    USER_ADJUSTMENT_HANDOFF_TOOL,
    Stage1AtomicWriteError,
    bind_authoritative_preview as bind_stage1_preview,
    build_preview_arguments as build_stage1_preview_arguments,
    validate_apply_result as validate_stage1_apply_result,
)


PreviewInvoker = Callable[[str, dict[str, Any]], Any]
PreviewBuilder = Callable[[dict[str, Any]], dict[str, Any]]
PreviewBinder = Callable[[dict[str, Any], Any], tuple[dict[str, Any], dict[str, Any]]]
ApplyValidator = Callable[[dict[str, Any], Any], dict[str, Any]]


@dataclass(frozen=True)
class AuthoritativeUnityWriteSpec:
    tool_name: str
    request_error: str
    bridge_error: str
    receipt_error: str
    domain_error: type[ValueError]
    build_preview: PreviewBuilder
    bind_preview: PreviewBinder
    include_project_path_in_preview: bool = False
    validate_apply: ApplyValidator | None = None
    result_error: str = ""


class AuthoritativeUnityWriteError(ValueError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        details: dict[str, Any] | None = None,
        raw_result: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.details = dict(details or {})
        self.raw_result = dict(raw_result or {})

    @classmethod
    def before_apply(
        cls, message: str, status_code: int, *, code: str, layer: str,
    ) -> AuthoritativeUnityWriteError:
        rejection = {
            "ok": False,
            "errorCode": code,
            "error": message,
            "failureLayer": layer,
            "failurePhase": "preview_rejected",
            "toolRoutingStarted": False,
            "mutationStarted": False,
            "committed": False,
            "commitState": "not_started",
            "requestMayHaveCommitted": False,
            "checkpointRecoveryRequired": False,
        }
        return cls(message, status_code=status_code, details=rejection, raw_result=rejection)


def _scene_preview_builder(tool_name: str) -> PreviewBuilder:
    return lambda arguments: build_scene_object_copy_preview_arguments(tool_name, arguments)


_SPECS = {
    ANIMATION_CURVE_TOOL: AuthoritativeUnityWriteSpec(
        tool_name=ANIMATION_CURVE_TOOL,
        request_error="Animation curve arguments are required.",
        bridge_error="Animation curve preview could not be verified against the current project.",
        receipt_error="Animation curve preview returned invalid clip file evidence.",
        domain_error=ValueError,
        build_preview=build_animation_curve_preview_arguments,
        bind_preview=bind_animation_curve_preview,
    ),
    MATERIAL_SHADER_ASSIGNMENT_TOOL: AuthoritativeUnityWriteSpec(
        tool_name=MATERIAL_SHADER_ASSIGNMENT_TOOL,
        request_error="Material shader arguments are required.",
        bridge_error="Material shader preview could not be verified against the current project.",
        receipt_error="Material shader preview returned an invalid verification receipt.",
        domain_error=MaterialShaderAssignmentError,
        build_preview=build_material_shader_preview_arguments,
        bind_preview=bind_material_shader_preview,
        validate_apply=validate_material_shader_apply_result,
        include_project_path_in_preview=True,
    ),
    MATERIAL_TEXTURE_ASSIGNMENT_TOOL: AuthoritativeUnityWriteSpec(
        tool_name=MATERIAL_TEXTURE_ASSIGNMENT_TOOL,
        request_error="Material texture arguments are required.",
        bridge_error="Material texture preview could not be verified against the current project.",
        receipt_error="Material texture preview returned an invalid verification receipt.",
        domain_error=MaterialTextureAssignmentError,
        build_preview=build_material_texture_preview_arguments,
        bind_preview=bind_material_texture_preview,
        include_project_path_in_preview=True,
        validate_apply=validate_material_texture_apply_result,
        result_error="Material texture apply returned an invalid persisted verification receipt.",
    ),
    MATERIAL_VARIANT_FLATTEN_TOOL: AuthoritativeUnityWriteSpec(
        tool_name=MATERIAL_VARIANT_FLATTEN_TOOL,
        request_error="Material Variant flatten arguments are required.",
        bridge_error="Material Variant flatten preview could not be verified against the current project.",
        receipt_error="Material Variant flatten preview returned an invalid verification receipt.",
        domain_error=MaterialVariantFlattenError,
        build_preview=build_material_variant_flatten_preview_arguments,
        bind_preview=bind_material_variant_flatten_preview,
        include_project_path_in_preview=True,
        validate_apply=validate_material_variant_flatten_apply_result,
        result_error="Material Variant flatten apply returned an invalid persisted verification receipt.",
    ),
    RENDERER_MATERIAL_SLOT_TOOL: AuthoritativeUnityWriteSpec(
        tool_name=RENDERER_MATERIAL_SLOT_TOOL,
        request_error="Renderer material-slot arguments are required.",
        bridge_error="Renderer material-slot preview could not be verified against the current project.",
        receipt_error="Renderer material-slot preview returned an invalid identity receipt.",
        domain_error=RendererMaterialSlotError,
        build_preview=build_renderer_material_slot_preview_arguments,
        bind_preview=bind_renderer_material_slot_preview,
        include_project_path_in_preview=True,
        validate_apply=validate_renderer_material_slot_apply_result,
        result_error="Renderer material-slot apply returned an invalid saved-scene receipt.",
    ),
    DUPLICATE_TOOL_NAME: AuthoritativeUnityWriteSpec(
        tool_name=DUPLICATE_TOOL_NAME,
        request_error="Scene object copy arguments are required.",
        bridge_error="Scene object copy preview could not be verified against the current project.",
        receipt_error="Scene object copy preview returned an invalid verification receipt.",
        domain_error=SceneObjectCopyError,
        build_preview=_scene_preview_builder(DUPLICATE_TOOL_NAME),
        bind_preview=bind_scene_object_copy_preview,
        include_project_path_in_preview=True,
    ),
    PREFAB_TOOL_NAME: AuthoritativeUnityWriteSpec(
        tool_name=PREFAB_TOOL_NAME,
        request_error="Scene object copy arguments are required.",
        bridge_error="Scene object copy preview could not be verified against the current project.",
        receipt_error="Scene object copy preview returned an invalid verification receipt.",
        domain_error=SceneObjectCopyError,
        build_preview=_scene_preview_builder(PREFAB_TOOL_NAME),
        bind_preview=bind_scene_object_copy_preview,
        include_project_path_in_preview=True,
    ),
    TEXTURE_IMPORT_SETTINGS_TOOL: AuthoritativeUnityWriteSpec(
        tool_name=TEXTURE_IMPORT_SETTINGS_TOOL,
        request_error="Texture import settings arguments are required.",
        bridge_error="Texture import settings preview could not be verified against the current project.",
        receipt_error="Texture import settings preview returned an invalid verification receipt.",
        domain_error=TextureImportSettingsError,
        build_preview=build_texture_import_settings_preview_arguments,
        bind_preview=bind_texture_import_settings_preview,
        include_project_path_in_preview=True,
    ),
    MODEL_IMPORT_SETTINGS_TOOL: AuthoritativeUnityWriteSpec(
        tool_name=MODEL_IMPORT_SETTINGS_TOOL,
        request_error="Model import settings arguments are required.",
        bridge_error="Model import settings preview could not be verified against the current project.",
        receipt_error="Model import settings preview returned an invalid verification receipt.",
        domain_error=ModelImportSettingsError,
        build_preview=build_model_import_settings_preview_arguments,
        bind_preview=bind_model_import_settings_preview,
        include_project_path_in_preview=True,
    ),
    CONSTRAINT_SOURCE_TOOL: AuthoritativeUnityWriteSpec(
        tool_name=CONSTRAINT_SOURCE_TOOL,
        request_error="Constraint source arguments are required.",
        bridge_error="Constraint source preview could not be verified against the current project.",
        receipt_error="Constraint source preview returned an invalid verification receipt.",
        domain_error=ConstraintSourceWriteError,
        build_preview=build_constraint_source_preview_arguments,
        bind_preview=bind_constraint_source_preview,
        include_project_path_in_preview=True,
    ),
    COMPONENT_FEATURE_TOOL: AuthoritativeUnityWriteSpec(
        tool_name=COMPONENT_FEATURE_TOOL,
        request_error="Component feature arguments are required.",
        bridge_error="Component feature preview could not be verified against the current project.",
        receipt_error="Component feature preview returned an invalid verification receipt.",
        domain_error=ComponentFeatureWriteError,
        build_preview=build_component_feature_preview_arguments,
        bind_preview=bind_component_feature_preview,
        include_project_path_in_preview=True,
    ),
    PARAMETER_BIT_PACKING_TOOL: AuthoritativeUnityWriteSpec(
        tool_name=PARAMETER_BIT_PACKING_TOOL,
        request_error="Parameter bit-packing arguments are required.",
        bridge_error="Parameter bit-packing preview could not be verified against the current project.",
        receipt_error="Parameter bit-packing preview returned an invalid verification receipt.",
        domain_error=ParameterBitPackingError,
        build_preview=build_parameter_bit_packing_preview_arguments,
        bind_preview=bind_parameter_bit_packing_preview,
        validate_apply=validate_parameter_bit_packing_apply_result,
        result_error="Parameter bit-packing apply returned an invalid verification receipt.",
    ),
    ATOMIC_REFERENCE_RENAME_TOOL: AuthoritativeUnityWriteSpec(
        tool_name=ATOMIC_REFERENCE_RENAME_TOOL,
        request_error="Atomic reference rename arguments are required.",
        bridge_error="Atomic reference rename preview could not be verified against the current project.",
        receipt_error="Atomic reference rename preview returned an invalid verification receipt.",
        domain_error=AtomicReferenceRenameError,
        build_preview=build_atomic_reference_rename_preview_arguments,
        bind_preview=bind_atomic_reference_rename_preview,
        validate_apply=validate_atomic_reference_rename_apply_result,
        result_error="Atomic reference rename apply returned an invalid verification receipt.",
    ),
    SAVE_NEW_SCENE_TOOL: AuthoritativeUnityWriteSpec(
        tool_name=SAVE_NEW_SCENE_TOOL,
        request_error="New scene arguments are required.",
        bridge_error="New scene preview could not be verified against the current project.",
        receipt_error="New scene preview returned an invalid verification receipt.",
        domain_error=SceneAssetSaveError,
        build_preview=build_scene_asset_save_preview_arguments,
        bind_preview=bind_scene_asset_save_preview,
        include_project_path_in_preview=True,
        validate_apply=validate_scene_asset_save_apply_result,
        result_error="New scene apply returned an invalid verification receipt.",
    ),
    SAVE_CURRENT_SCENE_TOOL: AuthoritativeUnityWriteSpec(
        tool_name=SAVE_CURRENT_SCENE_TOOL,
        request_error="Current scene arguments are required.",
        bridge_error="Current scene preview could not be verified against the current project.",
        receipt_error="Current scene preview returned an invalid verification receipt.",
        domain_error=CurrentSceneSaveError,
        build_preview=build_current_scene_save_preview_arguments,
        bind_preview=bind_current_scene_save_preview,
        include_project_path_in_preview=True,
        validate_apply=validate_current_scene_save_apply_result,
        result_error="Current scene apply returned an invalid verification receipt.",
    ),
    PROJECT_ASSET_COPY_TOOL: AuthoritativeUnityWriteSpec(
        tool_name=PROJECT_ASSET_COPY_TOOL,
        request_error="Project asset copy arguments are required.",
        bridge_error="Project asset copy preview could not be verified against the current project.",
        receipt_error="Project asset copy preview returned an invalid verification receipt.",
        domain_error=ProjectAssetCopyError,
        build_preview=build_project_asset_copy_preview_arguments,
        bind_preview=bind_project_asset_copy_preview,
        include_project_path_in_preview=True,
        validate_apply=validate_project_asset_copy_apply_result,
        result_error="Project asset copy apply returned an invalid verification receipt.",
    ),
    GENERATED_ASSET_RELOCATION_TOOL: AuthoritativeUnityWriteSpec(
        tool_name=GENERATED_ASSET_RELOCATION_TOOL,
        request_error="Generated asset relocation arguments are required.",
        bridge_error="Generated asset relocation preview could not be verified against the current project.",
        receipt_error="Generated asset relocation preview returned an invalid verification receipt.",
        domain_error=GeneratedAssetRelocationError,
        build_preview=build_generated_asset_relocation_preview_arguments,
        bind_preview=bind_generated_asset_relocation_preview,
        include_project_path_in_preview=True,
        validate_apply=validate_generated_asset_relocation_apply_result,
        result_error="Generated asset relocation apply returned an invalid verification receipt.",
    ),
    ASSET_MOVE_TOOL: AuthoritativeUnityWriteSpec(
        tool_name=ASSET_MOVE_TOOL,
        request_error="Exact asset move arguments are required.",
        bridge_error="Unity could not validate the asset move in the selected project.",
        receipt_error="Unity did not return an exact asset move preview.",
        domain_error=AssetMoveError,
        build_preview=build_asset_move_preview_arguments,
        bind_preview=bind_asset_move_preview,
        include_project_path_in_preview=True,
        validate_apply=validate_asset_move_apply_result,
        result_error="Unity did not verify the committed asset move.",
    ),
    SCENE_ASSET_DUPLICATE_TOOL: AuthoritativeUnityWriteSpec(
        tool_name=SCENE_ASSET_DUPLICATE_TOOL,
        request_error="Scene duplicate arguments are required.",
        bridge_error="Scene duplicate preview could not be verified against the current project.",
        receipt_error="Scene duplicate preview returned an invalid verification receipt.",
        domain_error=SceneAssetDuplicateError,
        build_preview=build_scene_asset_duplicate_preview_arguments,
        bind_preview=bind_scene_asset_duplicate_preview,
        include_project_path_in_preview=True,
        validate_apply=validate_scene_asset_duplicate_apply_result,
        result_error="Scene duplicate apply returned an invalid verification receipt.",
    ),
    **{
        tool_name: AuthoritativeUnityWriteSpec(
            tool_name=tool_name,
            request_error="Stage 1 atomic Unity arguments are required.",
            bridge_error="Stage 1 atomic Unity preview could not be verified against the current project.",
            receipt_error="Stage 1 atomic Unity preview returned an invalid identity receipt.",
            domain_error=Stage1AtomicWriteError,
            build_preview=build_stage1_preview_arguments,
            bind_preview=bind_stage1_preview,
            include_project_path_in_preview=True,
            validate_apply=(lambda arguments, payload, exact_name=tool_name: validate_stage1_apply_result(arguments, payload, exact_name)),
            result_error="Stage 1 atomic Unity apply returned an invalid fresh-readback receipt.",
        )
        for tool_name in (
            SCENE_SAVE_TOOL,
            SCENE_TRANSITION_TOOL,
            TEXTURE_PATCH_TOOL,
            USER_ADJUSTMENT_HANDOFF_TOOL,
        )
    },
}


AUTHORITATIVE_UNITY_WRITE_TOOLS = frozenset(_SPECS)


def prepare_authoritative_unity_write(
    params: dict[str, Any],
    caller_preview: Any,
    invoke_preview: PreviewInvoker,
) -> tuple[dict[str, Any], Any]:
    request = params or {}
    tool_name = str(request.get("tool_name") or request.get("toolName") or "").strip()
    spec = _SPECS.get(tool_name)
    if spec is None:
        return params, caller_preview

    arguments = request.get("arguments") if isinstance(request.get("arguments"), dict) else request.get("params")
    if not isinstance(arguments, dict):
        raise AuthoritativeUnityWriteError.before_apply(
            spec.request_error, 400, code="invalid_write_arguments", layer="gateway_validation",
        )

    canonical_project_path = _canonical_unity_project(request.get("projectPath"))
    canonical_request = deepcopy(request)
    canonical_request["projectPath"] = str(canonical_project_path)
    canonical_arguments = deepcopy(arguments)
    canonical_arguments["expectedProjectPath"] = str(canonical_project_path)
    canonical_request.pop("params", None)
    canonical_request["arguments"] = canonical_arguments

    try:
        preview_arguments = spec.build_preview(arguments)
    except ValueError as exc:
        raise AuthoritativeUnityWriteError.before_apply(
            str(exc), 400, code="invalid_preview_arguments", layer="gateway_validation",
        ) from exc
    if spec.include_project_path_in_preview:
        preview_arguments["expectedProjectPath"] = str(canonical_project_path)
    try:
        payload = invoke_preview(spec.tool_name, preview_arguments)
    except Exception as exc:  # noqa: BLE001 - transport details must not cross this boundary.
        raise AuthoritativeUnityWriteError.before_apply(
            spec.bridge_error, 409, code="preview_connection_failed", layer="unity_core_preview",
        ) from exc

    if isinstance(payload, dict):
        structured = payload.get("structuredContent") if isinstance(payload.get("structuredContent"), dict) else payload
        if payload.get("isError") is True or structured.get("ok") is False or (
            "code" in structured and "schema" not in structured
        ):
            nested = structured.get("data") if isinstance(structured.get("data"), dict) else {}
            code = str(structured.get("code") or structured.get("errorCode") or "preview_failed").strip()
            reason = str(
                structured.get("message")
                or nested.get("message")
                or nested.get("error")
                or structured.get("error")
                or spec.bridge_error
            ).strip()
            raw_failure = {**nested, **structured, "message": reason, "error": reason}
            mutation_started = raw_failure.get("mutationStarted")
            if not isinstance(mutation_started, bool):
                mutation_started = False
            commit_state = str(raw_failure.get("commitState") or "").strip() or (
                "unknown" if mutation_started else "not_started"
            )
            committed = raw_failure.get("committed")
            if not isinstance(committed, bool):
                committed = (
                    True if commit_state in {"committed", "complete"}
                    else False if commit_state == "not_started"
                    else None
                )
            request_may_have_committed = raw_failure.get("requestMayHaveCommitted")
            if not isinstance(request_may_have_committed, bool):
                request_may_have_committed = mutation_started and commit_state != "not_started"
            recovery_required = raw_failure.get("checkpointRecoveryRequired")
            if not isinstance(recovery_required, bool):
                recovery_required = bool(
                    raw_failure.get("checkpointRestoreRequired")
                    or raw_failure.get("manualRecoveryRequired")
                )
            raw_failure.setdefault("failureLayer", "unity_core_preview")
            raw_failure.setdefault("failurePhase", "preview_rejected")
            raw_failure.setdefault("toolRoutingStarted", False)
            raw_failure["mutationStarted"] = mutation_started
            raw_failure["committed"] = committed
            raw_failure["commitState"] = commit_state
            raw_failure["requestMayHaveCommitted"] = request_may_have_committed
            raw_failure["checkpointRecoveryRequired"] = recovery_required
            raise AuthoritativeUnityWriteError(
                reason,
                status_code=409,
                details={
                    "failureLayer": "unity_core_preview",
                    "failurePhase": "preview_rejected",
                    "errorCode": code,
                    "error": reason,
                    "mutationStarted": mutation_started,
                    "committed": committed,
                    "commitState": commit_state,
                    "requestMayHaveCommitted": request_may_have_committed,
                    "checkpointRecoveryRequired": recovery_required,
                },
                raw_result=raw_failure,
            )

    try:
        return spec.bind_preview(canonical_request, payload)
    except Exception as exc:  # noqa: BLE001 - receipt parser details must not cross this boundary.
        reason = spec.receipt_error
        if isinstance(exc, spec.domain_error):
            reason = f"{reason} Reason: {exc}"
        raise AuthoritativeUnityWriteError.before_apply(
            reason, 409, code="preview_receipt_rejected", layer="gateway_validation",
        ) from exc


def validate_authoritative_unity_write_result(
    params: dict[str, Any],
    payload: Any,
) -> Any:
    request = params or {}
    tool_name = str(request.get("tool_name") or request.get("toolName") or "").strip()
    spec = _SPECS.get(tool_name)
    if spec is None or spec.validate_apply is None:
        return payload

    arguments = request.get("arguments") if isinstance(request.get("arguments"), dict) else request.get("params")
    if not isinstance(arguments, dict):
        raise AuthoritativeUnityWriteError(spec.request_error, status_code=400)

    try:
        return spec.validate_apply(deepcopy(arguments), payload)
    except spec.domain_error as exc:
        raise AuthoritativeUnityWriteError(
            spec.result_error or spec.receipt_error,
            status_code=409,
        ) from exc
    except Exception as exc:  # noqa: BLE001 - result parser details must not cross this boundary.
        raise AuthoritativeUnityWriteError(
            spec.result_error or spec.receipt_error,
            status_code=409,
        ) from exc


def authoritative_unity_write_has_strict_result(params: dict[str, Any]) -> bool:
    request = params or {}
    tool_name = str(request.get("tool_name") or request.get("toolName") or "").strip()
    arguments = request.get("arguments") if isinstance(request.get("arguments"), dict) else request.get("params")
    if tool_name == MATERIAL_SHADER_ASSIGNMENT_TOOL and (not isinstance(arguments, dict) or "assignments" not in arguments):
        return False  # Existing single Shader assignment retains its prior receipt route.
    spec = _SPECS.get(tool_name)
    return spec is not None and spec.validate_apply is not None


def validated_unity_write_receipt_fields(payload: Any) -> dict[str, Any]:
    """Project legacy saved/verified facts only after the domain validator passed.

    Existing explicit transaction receipts remain authoritative. The original
    validated payload stays intact in both readback evidence and transport data.
    """
    if not isinstance(payload, dict) or not str(payload.get("schema") or "").startswith("vrcforge."):
        return {}
    if any(key in payload for key in ("commitState", "committed", "mutationStarted", "readback")):
        return {}
    saved = payload.get("saved")
    in_memory_verified = (
        saved is False
        and payload.get("sceneSaved") is False
        and payload.get("inMemoryReadback") is True
        and payload.get("readbackVerified") is True
    )
    if (
        payload.get("ok") is not True
        or payload.get("verified") is not True
        or (saved is not True and not (payload.get("changed") is False and saved is False) and not in_memory_verified)
        or payload.get("preview") is not False
        or not isinstance(payload.get("changed"), bool)
    ):
        return {}
    if not in_memory_verified and payload.get("persistedReadback") is False:
        return {}
    if in_memory_verified:
        return {
            "schema": payload["schema"],
            "verified": payload["verified"],
            "saved": False,
            "sceneSaved": False,
            "inMemoryReadback": True,
            "readbackVerified": True,
            "persistedReadback": False,
            "persistenceState": "in_memory",
            "sceneSaveNotice": str(payload.get("sceneSaveNotice") or "改动在内存里，场景还没保存"),
            "mutationStarted": payload["changed"],
            "mutationApplied": payload["changed"],
            "committed": True,
            "commitState": "committed" if payload["changed"] else "no_change",
            "commitStateKnown": True,
            "readback": {"persisted": False, "inMemory": True, "verified": True, "data": deepcopy(payload)},
        }
    projected = {
        "schema": payload["schema"],
        "verified": payload["verified"],
        "saved": payload["saved"],
        "mutationStarted": payload["changed"],
        "mutationApplied": payload["changed"],
        "committed": True,
        "commitState": "committed" if payload["changed"] else "no_change",
        "commitStateKnown": True,
        "persistedReadback": False,
    }
    if payload["changed"] or no_change_observation(payload):
        projected["persistedReadback"] = saved
        projected["readback"] = {"persisted": saved, "data": deepcopy(payload)}
    return projected


def _canonical_unity_project(value: Any) -> Path:
    project_text = str(value or "").strip()
    project_path = Path(project_text)
    if not project_text or not project_path.is_absolute():
        raise AuthoritativeUnityWriteError.before_apply(
            "projectPath must be an absolute Unity project path.", 400,
            code="invalid_project_path", layer="gateway_validation",
        )
    try:
        canonical_project_path = project_path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise AuthoritativeUnityWriteError.before_apply(
            "projectPath is not an accessible Unity project.", 400,
            code="invalid_project_path", layer="gateway_validation",
        ) from exc
    if not canonical_project_path.is_dir() or not (canonical_project_path / "Assets").is_dir():
        raise AuthoritativeUnityWriteError.before_apply(
            "projectPath is not an accessible Unity project.", 400,
            code="invalid_project_path", layer="gateway_validation",
        )
    return canonical_project_path
