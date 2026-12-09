"""Wardrobe review selectors and scoped Unity reads for an approved close-up."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.common.values import ensure_dict_payload, extract_tool_result_payload
from backend.tasks.todo_wardrobe_evidence import ANIMATION_BINDINGS, FX_SCAN
from backend.tasks.wardrobe_chest_evidence import (
    LAYERS, WEIGHTS, chest_review_enabled, collect_chest_evidence, source_chest_size_enabled, summarize_layer_fit,
)
from backend.unity import inspection, skinning
from dashboard_api_models import VisionCaptureRequest
from unity_shared_input_schemas import FocusRegion
from vrchat_blendshape_agent import Settings, invoke_unity_mcp


class _WardrobeChestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    layer_paths: list[str] = Field(alias="orderedLayerRendererPaths", min_length=1, max_length=12)
    names: list[str] = Field(default_factory=list, alias="blendshapeNames", max_length=32)


class ToolCaptureRequest(VisionCaptureRequest):
    focus_region: FocusRegion | None = Field(default=None, alias="focusRegion")
    focus_renderer_path: str | None = Field(default=None, alias="focusRendererPath", min_length=1)
    wardrobe_chest: _WardrobeChestRequest | None = Field(default=None, alias="wardrobeChest")

    @model_validator(mode="after")
    def validate_focus(self) -> ToolCaptureRequest:
        if (self.focus_region or self.focus_renderer_path) and (
            self.camera_mode != "framed" or self.framing == "face" or self.capture_scope == "face"
        ):
            raise ValueError("Automatic focus requires framed cameraMode and avatar captureScope.")
        if self.focus_renderer_path is not None and not self.focus_renderer_path.strip().strip("/\\"):
            raise ValueError("focusRendererPath must identify a Renderer.")
        if self.wardrobe_chest and chest_review_enabled():
            avatar = (self.avatar_path or "").strip("/")
            if (not avatar or self.focus_region != "chest" or self.focus_renderer_path
                    or self.capture_scope != "avatar" or self.camera_mode != "framed"
                    or any(not path.startswith(avatar + "/") for path in self.wardrobe_chest.layer_paths)
                    or len(set(self.wardrobe_chest.layer_paths)) != len(self.wardrobe_chest.layer_paths)
                    or (not self.wardrobe_chest.names and not source_chest_size_enabled())
                    or len(set(self.wardrobe_chest.names)) != len(self.wardrobe_chest.names)
                    or any(not name.strip() for name in self.wardrobe_chest.names)):
                raise ValueError("wardrobeChest requires a framed chest close-up, exact Avatar paths with the body first, and distinct exact keys.")
        return self

    def focus_arguments(self) -> dict[str, str]:
        return self.model_dump(include={"focus_region", "focus_renderer_path"}, by_alias=True, exclude_none=True)


def read_wardrobe_chest(request: ToolCaptureRequest, settings: Settings) -> dict[str, Any]:
    connection = request.model_dump(exclude_none=True, include={"settings_path", "unity_host", "unity_port",
                                                                 "unity_instance", "project_path"})
    readers = {FX_SCAN: inspection.scan_fx_animator_sync, ANIMATION_BINDINGS: inspection.scan_animation_bindings_sync,
               LAYERS: skinning.inspect_skinned_mesh_deformation_sync}

    def read(tool, args):
        try:
            if tool in readers:
                return readers[tool]({**connection, **args})
            if tool != WEIGHTS:
                raise ValueError(f"Unknown wardrobe evidence read: {tool}")
            command = settings.export_tool_name
            selectors = {"outputPath": "", "refreshAssets": False, "returnPayloadOnly": True}
            result = invoke_unity_mcp(settings, command, selectors, preserve_tool_error=True)
            return ensure_dict_payload(extract_tool_result_payload(result), command)
        except RuntimeError as exc:
            return {"ok": False, "error": str(exc)}

    selection = request.wardrobe_chest
    evidence = collect_chest_evidence(read, str(settings.unity_project_path),
                                     request.avatar_path.strip("/"), selection.layer_paths, selection.names)
    return {"wardrobeChestEvidence": evidence, "readback": {
        "outfitFindingCode": evidence["outfitFinding"]["status"],
        **({"outfitMessage": evidence["outfitFinding"]["message"]} if "message" in evidence["outfitFinding"] else {}),
        "measuredLayerFinding": evidence["layerFinding"],
        "layerCounts": summarize_layer_fit(evidence["layerFit"])["activeLayerPairs"],
    }}
