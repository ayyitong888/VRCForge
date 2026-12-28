"""Canonical supervised-write input schemas; execution remains in registered handlers."""
from __future__ import annotations

from typing import Any

from backend.unity.transaction_contract import NAME as TRANSACTION_TOOL, SCHEMA as TRANSACTION_SCHEMA
from backend.unity.udon_contract import SCHEMAS as UDON_SCHEMAS
from backend.unity.world_runtime_schemas import WORLD_RUNTIME_WRITE_SCHEMAS
from backend.unity.model_import_schemas import MODEL_IMPORT_SETTINGS_PUBLIC_INPUT_SCHEMA

from path_to_skill_controller import PATH_TO_SKILL_WRITE_INPUT_SCHEMA
from checkpoint_recovery_input_schemas import (
    INTERRUPTED_APPLY_RESOLVE_INPUT_SCHEMA,
    MANUAL_PROJECT_CHECKPOINT_INPUT_SCHEMA,
)
from unity_read_input_schemas import FACE_TUNING_PUBLIC_INPUT_SCHEMA, UNITY_READ_TOOL_INPUT_SCHEMAS
from unity_asset_move import MOVE_INPUT_SCHEMA
from unity_shared_input_schemas import (
    ANIMATION_CURVE_WRITE_PUBLIC_INPUT_SCHEMA,
    AVATAR_DESCRIPTOR_WRITE_PUBLIC_INPUT_SCHEMA,
    EXPRESSION_MENU_MANAGE_PUBLIC_INPUT_SCHEMA,
    EXPRESSION_PARAMETERS_MANAGE_PUBLIC_INPUT_SCHEMA,
    MANAGE_FX_ANIMATOR_PUBLIC_INPUT_SCHEMA,
    MATERIAL_VARIANT_FLATTEN_PUBLIC_INPUT_SCHEMA,
    MATERIAL_TEXTURE_ASSIGNMENT_PUBLIC_INPUT_SCHEMA,
    MATERIAL_SHADER_ASSIGNMENT_PUBLIC_INPUT_SCHEMA,
    RENDERER_MATERIAL_SLOT_PUBLIC_INPUT_SCHEMA,
    SKINNED_DEFORMATION_INPUT_SCHEMA,
    SCENE_ASSET_DUPLICATE_PUBLIC_INPUT_SCHEMA,
    SCENE_OBJECT_DUPLICATE_PUBLIC_INPUT_SCHEMA,
    SHADER_CATEGORY_OVERRIDES_SCHEMA,
    SHADER_CHANGE_INPUT_SCHEMA,
    TEXTURE_IMPORT_SETTINGS_PUBLIC_INPUT_SCHEMA,
    outfit_import_input_schema,
    _PROJECT_PATH_PROPERTY,
    _AVATAR_PATH_PROPERTY,
    _GAME_OBJECT_PATH_PROPERTY,
)
from package_input_schemas import PACKAGE_INSTALL_INPUT_SCHEMA
from backend.unity.scene_schemas import _SCENE_SCOPE_PATH_PROPERTY, SCENE_WRITE_SCHEMAS, _SCENE_OBJECT_REQUIRED, _SCENE_OBJECT_SELECTOR
from backend.unity.capture_visibility import HIDE_RENDERER_PATHS_SCHEMA
from backend.unity.visibility_batch import (
    EDIT_MODE_PREVIEW_PROPERTY,
    TOGGLE_SCENE_OBJECT_ITEMS_SCHEMA,
)

# Keep the FX write and preview projections aligned while retaining the shared
# schema owner used by the public read-tool alias.
MANAGE_FX_ANIMATOR_PUBLIC_INPUT_SCHEMA["properties"]["sourceStateName"] = {
    "type": "string",
    "description": "Optional exact source state for a directed transition; omit to target from Any State.",
}

EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS: dict[str, dict[str, Any]] = {
    TRANSACTION_TOOL: TRANSACTION_SCHEMA,
    **UDON_SCHEMAS,
    "vrcforge_create_project_checkpoint": MANUAL_PROJECT_CHECKPOINT_INPUT_SCHEMA,
    # Preserve existing handler aliases while publishing canonical arguments.
    # Required argument checks remain in the handlers for both naming styles.
    "vrcforge_add_component": {
        "type": "object", "additionalProperties": True,
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY,
            **_SCENE_OBJECT_SELECTOR,
            "componentType": {"type": "string", "description": "Exact Unity component type to add."},
            "preview": {"type": "boolean", "default": False},
        },
    },
    "vrcforge_rename_gameobject": {
        "type": "object", "additionalProperties": True,
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY,
            **_SCENE_OBJECT_SELECTOR,
            "newName": {"type": "string", "description": "New object name, not a hierarchy path."},
            "preview": {"type": "boolean", "default": False},
        },
    },
    "vrcforge_toggle_scene_object": {
        "type": "object", "additionalProperties": True,
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY,
            "objectPath": {"type": "string", "description": "Exact scene object hierarchy path."},
            "active": {"type": "boolean", "description": "Desired active state; send a JSON boolean."},
            "items": TOGGLE_SCENE_OBJECT_ITEMS_SCHEMA,
            "editModePreview": EDIT_MODE_PREVIEW_PROPERTY,
            "saveAssets": {"type": "boolean", "default": False, "description": "Retained for compatibility; toggles update the open Unity scene in memory without auto-saving."},
        },
    },
    "vrcforge_unpack_prefab": {
        "type": "object", "additionalProperties": True,
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY,
            "gameObjectPath": {"type": "string", "description": "Exact prefab instance hierarchy path."},
            "mode": {"type": "string", "default": "completely", "description": "Defaults to completely so nested prefab instances can be modified too. Explicit outermost remains available for a deliberately limited unpack."},
            "preview": {"type": "boolean", "default": False},
        },
    },
    "vrcforge_repair_project_chat_store": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath", "expectedDigest", "storeId"],
        "properties": {
            "projectPath": {"type": "string", "minLength": 1, "description": "Exact project root containing .vrcforge/chat-transcripts.json."},
            "projectRoot": {"type": "string", "minLength": 1, "description": "Optional duplicate project root; when supplied it must identify the same project as projectPath."},
            "expectedDigest": {"type": "string", "pattern": "^[0-9a-fA-F]{64}$", "description": "SHA-256 digest of the observed corrupt transcript store."},
            "storeId": {"type": "string", "pattern": "^session\\.chat\\.project\\.[0-9a-f]{16}$", "description": "Digest-bound project chat store identifier returned by the diagnostic result."},
        },
        "description": "when-to-use: after read-only chat-store diagnosis identifies one corrupt project transcript store. when-NOT-to-use: do not use for healthy stores, app-global chat, or guessed digests/store IDs; the external Agent must obtain explicit user approval before mutation.",
    },
    "vrcforge_doctor_safe_fix": {
        "type": "object",
        "additionalProperties": False,
        "required": ["checkId"],
        "properties": {
            "checkId": {
                "type": "string",
                "minLength": 1,
                "description": "Exact fixable Doctor check id returned by vrcforge_doctor_report.",
            },
            "projectPath": _PROJECT_PATH_PROPERTY,
        },
        "description": "When to use: run one bounded Doctor mode='safe' repair for a fixable checkId returned by vrcforge_doctor_report. When NOT to use: never pass mode='force' or modify Unity user assets.",
    },
    "vrcforge_apply_blendshapes": {
        "type": "object",
        "additionalProperties": True,
        "description": "when-to-use: request approval for live BlendShape weights after inspecting exact targets. when-NOT-to-use: do not use for read-only inspection or pass the preview's Core applyPayload directly.",
        "required": ["adjustments"],
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY,
            "avatarPath": {"type": ["string", "null"], "description": "Exact scanned Avatar hierarchy path for live edits."},
            "avatar": {"type": ["string", "null"], "description": "Legacy alias of avatarPath."},
            "avatar_path": {"type": ["string", "null"], "description": "Legacy alias of avatarPath."},
            "adjustments": {
                "type": "array", "minItems": 1,
                "description": "Pass one or more exact renderer_path and blendshape_name pairs in one approved batch. Check verifiedChanges and skippedAdjustments per key. On failure adjustmentResults separates actualWeight before recovery from currentWeight after recovery. previous_weight is optional metadata. Undo captures the actual current weight.",
                "items": {
                    "type": "object", "additionalProperties": True,
                    "required": ["renderer_path", "blendshape_name", "target_weight"],
                    "properties": {
                        "renderer_path": {"type": "string", "minLength": 1, "description": "Exact renderer hierarchy path from scan_blendshapes."},
                        "blendshape_name": {"type": "string", "minLength": 1, "description": "Exact case-sensitive BlendShape name from the renderer scan."},
                        "target_weight": {"type": "number", "minimum": 0, "maximum": 100},
                        "previous_weight": {"type": ["number", "null"], "minimum": 0, "maximum": 100},
                    },
                },
            },
            "source_mode": {"type": "string", "enum": ["unity_live_export", "configured_export", "custom_export", "mvp_sample"], "default": "unity_live_export", "description": "Defaults to unity_live_export for live Unity target validation before approval."},
            "mock_execute": {"type": "boolean", "default": False, "description": "Defaults to false for a live approval request. Mock execution is preview-only."},
            "verifyInPlayMode": {"type": "boolean", "default": False,
                "description": "Explicitly request one guarded Edit-mode write followed by a bounded Play readback and return to Edit. This does not change Gesture Manager parameters or save the scene."},
            "save_artifacts": {"type": "boolean", "default": True, "description": "Controls workflow artifacts, not whether the approved Unity write saves assets."},
            "scope": {"type": ["string", "null"], "description": "Use all for clothing or body shapes; face limits face-oriented workflows."},
        },
    },
    "vrcforge_install_vpm_package": PACKAGE_INSTALL_INPUT_SCHEMA,
    "vrcforge_import_outfit_package": outfit_import_input_schema(require_project_path=True),
    "vrcforge_refresh_asset_database": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "projectPath": {
                "type": "string",
                "minLength": 1,
                "description": "Exact Unity project root; omit only when the active selected project is the intended target.",
            },
            "resolvePackages": {
                "type": "boolean",
                "default": False,
                "description": "Request Package Manager resolution and compare its dependency graph with packages registered by Unity. An unverified receipt must not be treated as completion or replayed as a new write.",
            },
            "packageResolveTimeoutSeconds": {
                "type": "integer",
                "minimum": 5,
                "maximum": 300,
                "default": 120,
                "description": "Bounded Package Manager resolve timeout in seconds.",
            },
            "reimportAssets": {
                "type": "array", "minItems": 1, "additionalItems": False,
                "description": "Optional exact Assets files or embedded Packages/<packageId>/**/*.cs scripts to force-reimport by GUID and importer identity. PackageCache, .meta, Library, traversal, and non-embedded package paths are rejected.",
                "items": {
                    "type": "object", "additionalProperties": False,
                    "required": ["assetPath", "guid", "expectedImporterType"],
                    "properties": {
                        "assetPath": {
                            "type": "string",
                            "anyOf": [
                                {"pattern": "^Assets/[^.].*"},
                                {"pattern": "^Packages/(?!PackageCache(?:/|$))(?!.*(?:^|/)\\.\\.(?:/|$))[a-z0-9][a-z0-9._-]*/.+\\.cs$"},
                            ],
                            "description": "Exact project Assets file, or an embedded package C# source path under Packages/<packageId>; package manifest, package root, PackageCache, .meta, Library, and traversal paths are invalid.",
                        },
                        "guid": {"type": "string", "pattern": "^[0-9a-fA-F]{32}$"},
                        "expectedImporterType": {"type": "string", "minLength": 1, "maxLength": 512,
                            "description": "Exact effective registered importer type from get_asset_info: overrideImporterType when set, otherwise defaultImporterType."},
                        "restoreScriptedImporterReference": {
                            "type": "object", "additionalProperties": False,
                            "description": "Explicitly restore one null ScriptedImporter reference on an Assets file before reimport. Requires a missing importer instance, its bound default-importer MonoScript GUID, and the SHA256 of current metadata. Non-null references and importer overrides are rejected. Failure preserves unknown metadata changes and declares checkpoint recovery.",
                            "required": ["scriptGuid", "expectedMetadataSha256"],
                            "properties": {
                                "scriptGuid": {"type": "string", "pattern": "^[0-9a-f]{32}$", "description": "Exact MonoScript GUID; its loaded class must match the registered default ScriptedImporter."},
                                "expectedMetadataSha256": {"type": "string", "pattern": "^[0-9a-f]{64}$", "description": "SHA256 of current .meta bytes from independent readback."},
                            },
                        },
                    },
                    "allOf": [{
                        "if": {"required": ["restoreScriptedImporterReference"]},
                        "then": {"properties": {"assetPath": {"pattern": "^Assets/"}}},
                    }],
                },
            },
        },
    },
    # This handler is registered on the write/approval route. Keep its public
    # contract here as well as the read projection so tools/list cannot fall
    # back to the permissive empty schema.
    "vrcforge_resolve_interrupted_apply_recovery": INTERRUPTED_APPLY_RESOLVE_INPUT_SCHEMA,
    "vrcforge_restore_shader_tuning": {
        "type": "object", "additionalProperties": False,
        "required": ["projectPath"],
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY,
            "avatarPath": {"type": "string", "description": "Exact path of an Avatar or any scene object whose latest in-memory shader undo point is restored. Omit only for the current selection. Caller-supplied changes are not used."},
        },
    },
    "vrcforge_reapply_shader_tuning_history": {
        "type": "object", "additionalProperties": False,
        "required": ["projectPath", "historyId"],
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY,
            "historyId": {"type": "string", "minLength": 1, "description": "Exact existing saved shader history record ID; its stored changes are revalidated against current Unity facts."},
            "avatarPath": {"type": "string", "description": "Exact path of an Avatar or any scene object. Omit only when bound by the saved record or current selection."},
            "categoryOverrides": SHADER_CATEGORY_OVERRIDES_SCHEMA,
            "locked_materials": {"type": "array", "items": {"type": "string"}, "description": "Additional exact material IDs to lock during revalidation; existing saved/global locks remain effective."},
            "locked_properties": {"type": "array", "items": {"type": "string"}, "description": "Additional semantic property keys to lock during revalidation."},
        },
    },
    "vrcforge_apply_shader_tuning_preset": {
        "type": "object", "additionalProperties": False,
        "required": ["projectPath", "presetId"],
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY,
            "presetId": {"type": "string", "minLength": 1, "description": "Exact existing saved shader preset ID; its stored changes are revalidated against current Unity facts."},
            "avatarPath": {"type": "string", "description": "Exact path of an Avatar or any scene object. Omit only when bound by the saved record or current selection."},
            "categoryOverrides": SHADER_CATEGORY_OVERRIDES_SCHEMA,
            "locked_materials": {"type": "array", "items": {"type": "string"}, "description": "Additional exact material IDs to lock during revalidation; existing saved/global locks remain effective."},
            "locked_properties": {"type": "array", "items": {"type": "string"}, "description": "Additional semantic property keys to lock during revalidation."},
        },
    },

    "vrcforge_apply_shader_tuning": {
        "type": "object", "additionalProperties": False,
        "required": ["projectPath", "changes"],
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY,
            "avatarPath": _SCENE_SCOPE_PATH_PROPERTY,
            "instruction": {"type": "string", "minLength": 1, "description": "Requested shader change as natural language. Preserve real line breaks in longer instructions."},
            "inventory": {"type": "object", "additionalProperties": True},
            "categoryOverrides": SHADER_CATEGORY_OVERRIDES_SCHEMA,
            "lockedMaterials": {"type": "array", "items": {"type": "string"}, "maxItems": 2000},
            "lockedProperties": {"type": "array", "items": {"type": "string"}, "maxItems": 2000},
            "changes": {"type": "array", "minItems": 1, "maxItems": 2000, "items": SHADER_CHANGE_INPUT_SCHEMA},
            "historyId": {"type": "string"},
        },
    },
    "vrcforge_apply_clothing_fx": {
        "type": "object", "additionalProperties": False,
        "required": ["projectPath", "items"],
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY, "avatarPath": _AVATAR_PATH_PROPERTY,
            "dryRun": {"type": "boolean", "default": True},
            "items": {"type": "array", "minItems": 1, "maxItems": 256, "items": {"type": "object", "additionalProperties": False, "properties": {
                "displayName": {"type": "string"}, "name": {"type": "string"}, "parameterName": {"type": "string"},
                "animationClipName": {"type": "string"},
                "sampleObjectPath": {"type": "string", "description": "Exact clothing object hierarchy path used to author the sample clip. Use forward slashes."},
                "objectPath": {"type": "string", "description": "Alias for sampleObjectPath."},
                "writeDefaults": {"type": "boolean", "description": "Write Defaults for both states in a new clothing FX layer. Omit to use the FX controller convention, then the avatar's unanimous explicitly assigned non-FX convention. A mixed FX controller requires an explicit boolean. With no convention, defaults to On."},
            }}},
        },
    },
    "vrcforge_move_asset": MOVE_INPUT_SCHEMA,
    "vrcforge_duplicate_project_asset": {
        "type": "object", "additionalProperties": False,
        "description": "Choose single sourceAssetPath/destinationAssetPath or copies, never both. A single copy may create the classified parent folders listed in preview; copies batches require existing parents. Omit expected* evidence on a new request: VRCForge fills it from the authoritative preview, not agent-calculated identities or digests.",
        "required": ["projectPath"],
        "x-validation-hint": "Supply a non-empty copies array, or both sourceAssetPath and destinationAssetPath, never both modes.",
        "oneOf": [
            {"required": ["sourceAssetPath", "destinationAssetPath"], "not": {"required": ["copies"]}},
            {"required": ["copies"], "not": {"anyOf": [{"required": ["sourceAssetPath"]}, {"required": ["destinationAssetPath"]}]}},
        ],
        "properties": {
            "copies": {"type": "array", "minItems": 1, "maxItems": 128, "description": "Create-new copies with existing parents only; 512 KiB including sealed evidence. All-or-compensate, unknown changes preserved.",
                "items": {"type": "object", "additionalProperties": False, "required": ["sourceAssetPath", "destinationAssetPath"], "properties": {
                    "sourceAssetPath": {"type": "string", "pattern": "^Assets/.+", "description": "Existing project-relative Assets/... path with forward slashes."},
                    "destinationAssetPath": {"type": "string", "pattern": "^Assets/VRCForgeGenerated/.+", "description": "New project-relative Assets/VRCForgeGenerated/... path with forward slashes."}}}},
            "projectPath": _PROJECT_PATH_PROPERTY, "sourceAssetPath": {"type": "string", "pattern": "^Assets/.+", "description": "Existing project-relative authoring asset path copied from asset inspection; source remains unchanged."},
            "destinationAssetPath": {"type": "string", "pattern": "^Assets/VRCForgeGenerated/.+", "description": "Exact create-new asset path. Missing classified parent folders are listed in preview and created within the approved copy."},
            "preview": {"type": "boolean", "default": False}, "overwrite": {"type": "boolean", "const": False},
            "expectedProjectPath": {**_PROJECT_PATH_PROPERTY, "description": "Exact absolute project root copied from the authoritative preview."}, "expectedSourceGuid": {"type": "string", "pattern": "^[0-9a-fA-F]{32}$"},
            "expectedSourceMainAssetType": {"type": "string"},
            "expectedGeneratedRootExists": {"type": "boolean"}, "expectedGeneratedRootGuid": {"type": "string"},
            "expectedAnchorFolderGuid": {"type": "string"}, "expectedDestinationParentFolderGuid": {"type": "string"},
            "expectedDestinationAbsent": {"type": "boolean"},
        },
    },
    "vrcforge_relocate_generated_assets": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath", "entries"],
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY,
            "preview": {"type": "boolean", "default": True},
            "entries": {
                "type": "array", "minItems": 1, "maxItems": 500,
                "items": {
                    "type": "object", "additionalProperties": False,
                    "required": ["sourceAssetPath", "destinationAssetPath", "expectedGuid"],
                    "properties": {
                        "sourceAssetPath": {"type": "string", "pattern": "^Assets/VRCForge/Generated/.+", "description": "Existing project-relative Assets/VRCForge/Generated/... path with forward slashes."},
                        "destinationAssetPath": {"type": "string", "pattern": "^Assets/VRCForgeGenerated/.+", "description": "New project-relative Assets/VRCForgeGenerated/... path with forward slashes."},
                        "expectedGuid": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
                    },
                },
            },
        },
    },
    "vrcforge_scene_save": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath", "action", "scenePath"],
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY,
            "action": {"type": "string", "enum": ["save", "save_as"], "description": "Use save for the existing scene or save_as to write a new destinationScenePath."},
            "scenePath": {"type": "string", "pattern": "^Assets/.*\\.unity$", "description": "Exact active scene identity; never a hierarchy-path fallback."},
            "destinationScenePath": {"type": "string", "pattern": "^Assets/.*\\.unity$", "description": "Required only for save_as and must not exist."},
        },
    },
    "vrcforge_save_asset": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath", "assetPath"],
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY,
            "assetPath": {"type": "string", "pattern": "^Assets/.+", "description": "Exact path of one existing project asset. Only this asset is saved; unrelated dirty assets remain untouched."},
        },
        "description": "Explicitly save one existing dirty Unity project asset after preview and approval. Clean assets are a no-op. Does not save scenes or other dirty assets.",
    },
    "vrcforge_scene_transition": {
        "type": "object",
        "additionalProperties": False,
        "description": "Preview and approval are handled by VRCForge; transitions do not save dirty edits for you. Save first where a transition would discard them. Use scene_save for saving the current scene instead of reloading it.",
        "required": ["projectPath", "action"],
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY,
            "action": {"type": "string", "enum": ["open_single", "open_additive", "new_saved", "set_active", "unload", "reload_saved"], "description": "open_single replaces the loaded scene setup; open_additive loads an additional scene; new_saved creates and saves an empty scene; set_active selects an already loaded scene; unload closes a loaded scene; reload_saved reloads the saved target."},
            "scenePath": {"type": "string", "pattern": "^Assets/.*\\.unity$", "description": "Exact project-relative existing scene asset for every action except new_saved. set_active/unload require the target to be loaded; use an asset path, not a GameObject path."},
            "destinationScenePath": {"type": "string", "pattern": "^Assets/.*\\.unity$", "description": "Required only for new_saved: absent project-relative scene path under an existing parent folder. The scene and its .meta must not exist; no overwrite."},
        },
    },
    "vrcforge_add_modular_avatar_component": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath", "gameObjectPath", "componentType"],
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY,
            "action": {"type": "string", "enum": ["add", "update"], "default": "add", "description": "Use update to change an existing MA component without adding another one."},
            "componentIndex": {"type": "integer", "minimum": 0, "description": "Required for update: index among components of this type, from an actual read."},
            "expectedComponentGlobalObjectId": {"type": "string", "pattern": "^GlobalObjectId_V1-", "description": "Required for update: exact existing component identity from an actual read."},
            "gameObjectPath": {"type": "string", "minLength": 1, "description": "Hierarchy path of the component host, copied from a fresh read such as vrcforge_get_gameobject."},
            "avatarPath": {"type": "string", "description": "Optional avatar root hierarchy path; when supplied, object references can use paths relative to this root. Otherwise use the exact scene hierarchy path."},
            "componentType": {"type": "string", "minLength": 1, "description": "Supported short alias (for example MergeArmature, BoneProxy, MenuInstaller, MergeAnimator, Parameters, MenuItem) or fully qualified nadena.dev.modular_avatar.core type."},
            "references": {"type": "object", "additionalProperties": True, "description": "Map each existing reference member name from vrcforge_inspect_modular_avatar_component to a path string. AvatarObjectReference and scene-object members resolve to scene hierarchy paths; Unity asset members resolve to exact Assets/... paths. Do not invent member names."},
            "fields": {"type": "object", "additionalProperties": True, "description": "Map supported writable scalar, enum or structured/list member names to values. Nested AvatarObjectReference uses {\"referencePath\": \"path/to/object\"}; nested Unity asset references use exact Assets/... path strings. On Blendshape Sync update, Bindings merge by local destination (LocalBlendshape or Blendshape), retaining other mappings. Other arrays replace the entire field list: read current entries and include those to retain. Example MaterialSetter fields: {\"Objects\":[{\"Object\":{\"referencePath\":\"Body\"},\"MaterialIndex\":0,\"Material\":\"Assets/Materials/Body.mat\"}]}. Use inspected member names and types."},
            "saveScene": {"type": "boolean", "default": False, "description": "False leaves the approved edit dirty in the open scene and reports it as pending; true saves that target scene after the write."},
            "allowDuplicate": {"type": "boolean", "default": False, "description": "Only for action=add: permit another component when one already exists. Prefer action=update with inspected identity to modify an existing instance."},
        },
    },
    "vrcforge_texture_patch": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath", "sourceTexturePath", "targetTexturePath", "region", "red", "green", "blue", "alpha", "opacity", "featherPixels"],
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY,
            "sourceTexturePath": {"type": "string", "pattern": "^Assets/.*\\.png$", "description": "Exact project-relative Assets/... PNG source path with forward slashes."},
            "targetTexturePath": {"type": "string", "pattern": "^Assets/.*\\.png$", "description": "Create-new output; it and its .meta must be absent."},
            "maskTexturePath": {"type": "string", "pattern": "^Assets/.*\\.png$", "description": "Optional same-size grayscale PNG. Black/transparent protects, white applies; gray and alpha scale opacity. Bottom-left pixel origin; source alpha is preserved."},
            "region": {"type": "array", "minItems": 4, "maxItems": 4, "items": {"type": "integer", "minimum": 0}, "description": "Exact [x,y,width,height] rectangle in source-image pixels, origin at bottom-left, x increasing right and y up. Width and height must be positive and the rectangle must fit the source; these are not normalized UV coordinates."},
            "protectedRegions": {"type": "array", "maxItems": 128, "description": "Rectangles that must remain unchanged, using the same bottom-left pixel [x,y,width,height] coordinates as region. A protected pixel wins over the patch/mask.", "items": {"type": "array", "minItems": 4, "maxItems": 4, "items": {"type": "integer", "minimum": 0}}},
            "red": {"type": "integer", "minimum": 0, "maximum": 255},
            "green": {"type": "integer", "minimum": 0, "maximum": 255},
            "blue": {"type": "integer", "minimum": 0, "maximum": 255},
            "alpha": {"type": "integer", "minimum": 0, "maximum": 255},
            "opacity": {"type": "number", "minimum": 0, "maximum": 1, "default": 1},
            "featherPixels": {"type": "integer", "minimum": 0, "maximum": 256, "default": 0},
        },
    },
    "vrcforge_user_adjustment_handoff": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath", "action", "mode", "avatarGlobalObjectId", "targetGlobalObjectId"],
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY,
            "action": {"type": "string", "enum": ["prepare", "finalize", "abort"], "description": "Select the user adjustment stage. Copy the prepared handoffId when finalizing or aborting."},
            "mode": {"type": "string", "enum": ["transform", "skinned_bone_proxy", "constraint_bound", "physbone_chain"], "description": "Exact adjustment mechanism supported by the target. Keep it consistent with the prepared handoff."},
            "avatarGlobalObjectId": {"type": "string", "pattern": "^GlobalObjectId_V1-"},
            "targetGlobalObjectId": {"type": "string", "pattern": "^GlobalObjectId_V1-"},
            "handoffId": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
        },
    },
    "vrcforge_remap_skinned_mesh_bone": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath", "gameObjectPath", "componentIndex", "expectedMeshName", "preview"],
        "oneOf": [
            {"required": ["boneIndex", "expectedCurrentBonePath", "targetBonePath"], "not": {"required": ["items"]}},
            {"required": ["items"], "not": {"anyOf": [{"required": [key]} for key in ("boneIndex", "expectedCurrentBonePath", "targetBonePath")]}},
        ],
        "properties": {
            "items": {
                "type": "array", "minItems": 1,
                "description": "One renderer's complete chain of weighted slots. All slots are validated before one atomic replacement and Undo.",
                "items": {"type": "object", "additionalProperties": False,
                          "required": ["boneIndex", "expectedCurrentBonePath", "targetBonePath"],
                          "properties": {"boneIndex": {"type": "integer", "minimum": 0},
                                         "expectedCurrentBonePath": {"type": "string", "minLength": 1},
                                         "targetBonePath": {"type": "string", "minLength": 1}}},
            },
            "projectPath": {**_PROJECT_PATH_PROPERTY, "description": "Exact existing Unity project root."},
            "gameObjectPath": {"type": "string", "description": "Exact loaded-scene hierarchy path of the SkinnedMeshRenderer GameObject."},
            "componentIndex": {"type": "integer", "minimum": 0, "description": "Zero-based SkinnedMeshRenderer component index on that GameObject; take it from a fresh component read."},
            "boneIndex": {"type": "integer", "minimum": 0, "description": "Zero-based index in this renderer's bones[] array; the tool rejects unused slots and indices without a bindpose."},
            "expectedCurrentBonePath": {"type": "string", "description": "Exact full hierarchy path currently stored at boneIndex, copied from inspection; apply rejects a mismatch."},
            "targetBonePath": {"type": "string", "description": "Exact full loaded-scene hierarchy path of a different target Transform; leaf-name-only fallback is not accepted."},
            "expectedMeshName": {"type": "string", "description": "Exact current shared mesh name from inspection; apply rejects a changed renderer mesh."},
            "preview": {"type": "boolean", "description": "True to generate a non-mutating preview; false only for the approved apply using the preview-bound identity."},
        },
    },
    "vrcforge_duplicate_scene_object": SCENE_OBJECT_DUPLICATE_PUBLIC_INPUT_SCHEMA,
    "vrcforge_duplicate_scene_asset": SCENE_ASSET_DUPLICATE_PUBLIC_INPUT_SCHEMA,
    "vrcforge_write_avatar_descriptor": AVATAR_DESCRIPTOR_WRITE_PUBLIC_INPUT_SCHEMA,
    "vrcforge_write_animation_curve": ANIMATION_CURVE_WRITE_PUBLIC_INPUT_SCHEMA,
    "vrcforge_manage_expression_parameters": EXPRESSION_PARAMETERS_MANAGE_PUBLIC_INPUT_SCHEMA,
    "vrcforge_manage_expression_menu": EXPRESSION_MENU_MANAGE_PUBLIC_INPUT_SCHEMA,
    "vrcforge_remove_component": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath", "componentType"],
        "anyOf": _SCENE_OBJECT_REQUIRED,
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY,
            **_SCENE_OBJECT_SELECTOR,
            "componentType": {"type": "string"},
            "componentIndex": {"type": "integer", "minimum": 0, "default": 0},
        },
    },
    **SCENE_WRITE_SCHEMAS,
    "vrcforge_set_property": {
        "type": "object",
        "additionalProperties": False,
        "required": ["componentType"],
        "allOf": [
            {"anyOf": [{"required": ["gameObjectPath"]}, {"required": ["globalObjectId"]}]},
            {"oneOf": [
                {"required": ["propertyPath", "value"], "not": {"required": ["changes"]}},
                {"required": ["serializedPropertyPath", "value"], "not": {"required": ["changes"]}},
                {"required": ["changes"], "not": {"anyOf": [
                    {"required": ["propertyPath"]}, {"required": ["serializedPropertyPath"]}, {"required": ["value"]},
                ]}},
            ]},
        ],
        "properties": {
            "projectPath": {**_PROJECT_PATH_PROPERTY, "description": "Optional when exactly one Unity project is connected."},
            "scenePath": {"type": "string", "description": "Optional Unity scene asset path (e.g. Assets/Scenes/Main.unity) used when multiple objects share a hierarchy path."},
            "globalObjectId": {"type": "string", "description": "Optional Unity GlobalObjectId selector for unambiguous target resolution."},
            "gameObjectPath": _GAME_OBJECT_PATH_PROPERTY,
            "componentType": {"type": "string"},
            "propertyPath": {"type": "string", "description": "Direct public field/property name. Provide exactly one of this and serializedPropertyPath."},
            "serializedPropertyPath": {"type": "string", "minLength": 1, "description": "Serialized leaf path, including nested fields and Array.data[index] elements; mutually exclusive with propertyPath."},
            "value": {"description": "Exact JSON value to assign to the field or property."},
            "changes": {
                "type": "array", "minItems": 1,
                "description": "One atomic edit of distinct direct serialized fields on the same MonoBehaviour. Omit scalar paths and value.",
                "items": {"type": "object", "additionalProperties": False, "required": ["propertyPath", "value"],
                          "properties": {"propertyPath": {"type": "string", "pattern": r"^[^.\s]+$"}, "value": {}}},
            },
            "componentIndex": {"type": "integer", "minimum": 0, "default": 0},
        },
    },
    "vrcforge_save_current_scene": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath", "scenePath"],
        "properties": {
            "projectPath": {
                "type": "string",
                "description": "Exact existing Unity project root whose current saved scene must be dirty.",
            },
            "scenePath": {
                "type": "string",
                "pattern": "^Assets/.*\\.unity$",
                "description": "Exact current Assets/... .unity path used as an identity check.",
            },
        },
    },
    "vrcforge_create_installed_skill": {
        "type": "object",
        "additionalProperties": False,
        "required": ["name", "description", "instructions"],
        "properties": {
            "name": {"type": "string", "pattern": "^[a-z][a-z0-9_.-]{1,80}$"},
            "title": {"type": "string", "maxLength": 120},
            "description": {"type": "string", "minLength": 1, "maxLength": 500, "description": "Short plain-text summary of what the Skill does."},
            "instructions": {"type": "string", "minLength": 1, "maxLength": 262144, "description": "Skill instructions as Markdown. Preserve actual line breaks, indentation and intentional escapes inside code."},
            "allowedTools": {
                "type": "array", "items": {"type": "string"}, "maxItems": 64
            },
            "entrypointTool": {"type": "string"},
            "permissionMode": {
                "type": "string",
                "enum": ["instruction_only", "read_only", "preview", "approval_required"],
                "description": "Declare the Skill's exact permission mode. approval_required retains the existing approval policy.",
            },
            "riskLevel": {"type": "string", "enum": ["low", "medium", "high"], "description": "Declare the Skill's risk classification using one of the listed values."},
            "whenToUse": {"type": "string", "maxLength": 1000},
            "tags": {"type": "array", "items": {"type": "string"}, "maxItems": 32},
        },
    },
    "vrcforge_write_path_to_skill": PATH_TO_SKILL_WRITE_INPUT_SCHEMA,
    "vrcforge_set_skill_package_enabled": {
        "type": "object",
        "additionalProperties": False,
        "required": ["skillPackageId", "enabled"],
        "properties": {
            "skillPackageId": {"type": "string", "minLength": 1},
            "enabled": {"type": "boolean"},
        },
    },
    "vrcforge_import_skill_package": {
        "type": "object",
        "additionalProperties": False,
        "required": ["packagePath"],
        "properties": {
            "packagePath": {"type": "string", "description": "Exact local path to the existing .vsk package."},
            "source": {"type": "string", "maxLength": 160, "description": "Optional audit label for this local import."},
            "projectToUserSkills": {"type": "boolean", "default": True, "description": "Project the installed package into the user Skill directory."},
        },
    },
    "vrcforge_export_skill_package": {
        "type": "object",
        "additionalProperties": False,
        "required": ["skillName", "outputPath"],
        "properties": {
            "skillName": {"type": "string", "description": "Exact installed user Skill name to export."},
            "outputPath": {"type": "string", "description": "Exact new local .vsk destination; it must not already exist."},
            "release": {"type": "boolean", "default": False, "description": "Sign a release package instead of creating a development package."},
            "privateKeyPath": {"type": "string", "description": "Local Ed25519 private-key file path required only for release export. Key material is never accepted inline."},
        },
    },
    "vrcforge_set_texture_import_settings": TEXTURE_IMPORT_SETTINGS_PUBLIC_INPUT_SCHEMA,
    "vrcforge_set_model_import_settings": MODEL_IMPORT_SETTINGS_PUBLIC_INPUT_SCHEMA,
    "vrcforge_manage_fx_animator": MANAGE_FX_ANIMATOR_PUBLIC_INPUT_SCHEMA,
    "vrcforge_flatten_material_variant": MATERIAL_VARIANT_FLATTEN_PUBLIC_INPUT_SCHEMA,
    "vrcforge_set_material_shader": MATERIAL_SHADER_ASSIGNMENT_PUBLIC_INPUT_SCHEMA,
    "vrcforge_set_material_texture": MATERIAL_TEXTURE_ASSIGNMENT_PUBLIC_INPUT_SCHEMA,
    "vrcforge_set_renderer_material_slot": RENDERER_MATERIAL_SLOT_PUBLIC_INPUT_SCHEMA,
    "vrcforge_set_constraint_sources": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath", "scenePath", "gameObjectPath", "constraintKind", "componentIndex", "sources"],
        "properties": {
            "projectPath": {"type": "string", "description": "Exact existing Unity project root bound to this scene write."},
            "scenePath": {"type": "string", "description": "Exact Assets/... .unity scene containing the constraint."},
            "gameObjectPath": {"type": "string", "description": "Exact hierarchy path of the GameObject carrying the constraint."},
            "constraintKind": {"type": "string", "enum": ["position", "rotation", "scale", "parent", "aim", "look_at"], "description": "Exact kind of the inspected Unity constraint component."},
            "componentIndex": {"type": "integer", "minimum": 0},
            "sources": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["sourcePath", "weight"],
                    "properties": {
                        "sourcePath": {"type": "string", "description": "Exact source Transform hierarchy path."},
                        "weight": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                    },
                },
            },
        },
    },
    "vrcforge_save_scene_object_as_prefab": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath", "sourceScenePath", "sourceObjectPath", "prefabAssetPath"],
        "properties": {
            "projectPath": {"type": "string", "description": "Exact existing Unity project root bound to this create-new asset write."},
            "sourceScenePath": {"type": "string", "description": "Exact Assets/... .unity scene containing the source object."},
            "sourceObjectPath": {"type": "string", "description": "Exact hierarchy path of the source scene object."},
            "prefabAssetPath": {"type": "string", "description": "Exact absent .prefab destination in an existing classified folder under Assets/VRCForgeGenerated/Prefabs/."},
        },
    },
    "vrcforge_build_parameter_bit_packed_clone": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath", "sourceScenePath", "sourceAvatarPath", "outputCloneName"],
        "properties": {
            "projectPath": {"type": "string", "description": "Exact existing Unity project root bound to this source-preserving optimization."},
            "sourceScenePath": {"type": "string", "description": "Exact Assets/... .unity scene containing the source Avatar."},
            "sourceAvatarPath": {"type": "string", "description": "Exact source Avatar hierarchy path; the source is preserved."},
            "outputCloneName": {"type": "string", "description": "Exact new sibling clone name for the packed result."},
        },
    },
    "vrcforge_atomic_reference_rename": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath", "operationKind", "scenePath", "avatarPath"],
        "oneOf": [
            {"properties": {"operationKind": {"const": "game_object"}}, "required": ["targetObjectPath", "newName"]},
            {"properties": {"operationKind": {"const": "parameter"}}, "required": ["oldParameterName", "newParameterName"]},
        ],
        "properties": {
            "projectPath": {"type": "string", "description": "Exact existing Unity project root bound to this complete reference migration."},
            "operationKind": {"type": "string", "enum": ["game_object", "parameter"], "description": "Use game_object with targetObjectPath and newName, or parameter with the old and new parameter names."},
            "scenePath": {"type": "string", "description": "Exact Assets/... .unity scene containing the Avatar."},
            "avatarPath": {"type": "string", "description": "Exact Avatar root hierarchy path that bounds the migration."},
            "targetObjectPath": {"type": "string", "description": "Exact descendant hierarchy path for a game_object migration."},
            "newName": {"type": "string", "description": "New leaf GameObject name for a game_object migration."},
            "oldParameterName": {"type": "string", "description": "Exact existing expression/Animator parameter name."},
            "newParameterName": {"type": "string", "description": "Exact replacement parameter name."},
        },
    },
    "vrcforge_delete_gameobject": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath"],
        "anyOf": [
            {"required": ["gameObjectPath"]},
            {"required": ["globalObjectId"]},
        ],
        "properties": {
            "projectPath": {"type": "string", "description": "Exact existing Unity project root bound to this external write call."},
            **_SCENE_OBJECT_SELECTOR,
            "preview": {"type": "boolean", "default": False},
        },
    },
    "vrcforge_instantiate_prefab": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath"],
        "anyOf": [
            {"required": ["assetPath"]},
            {"required": ["guid"]},
        ],
        "properties": {
            "projectPath": {"type": "string", "description": "Exact existing Unity project root bound to this external write call."},
            "assetPath": {"type": "string", "description": "Exact project-relative prefab asset path, including Packages/... prefabs."},
            "guid": {"type": "string", "description": "Exact prefab asset GUID when assetPath is omitted."},
            "parentPath": {"type": "string", "description": "Optional exact hierarchy path of the parent. Omit or pass an empty string for the scene root."},
            "name": {"type": "string", "description": "Optional exact instance name override."},
            "worldPositionStays": {"type": "boolean", "default": True},
            "preview": {"type": "boolean", "default": False},
        },
    },
    **WORLD_RUNTIME_WRITE_SCHEMAS,
    "vrcforge_build_test_avatar": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath", "avatarPath"],
        "properties": {
            "projectPath": {"type": "string", "description": "Exact existing Unity project root bound to this local build."},
            "avatarPath": {"type": "string", "description": "Exact loaded-scene hierarchy path of the avatar to Build & Test locally."},
        },
    },
    "vrcforge_build_and_upload_avatar": {
        **UNITY_READ_TOOL_INPUT_SCHEMAS.get("vrcforge_avatar_upload_readiness", {}),
        "required": [
            "projectPath", "avatarPath", "uploadMode", "buildType", "platforms", "metadata", "thumbnail",
            "expectedAvatarGlobalObjectId", "expectedCurrentPipelineId", "expectedSdkUserId", "expectedPlatform",
        ],
        "properties": {
            **UNITY_READ_TOOL_INPUT_SCHEMAS.get("vrcforge_avatar_upload_readiness", {}).get("properties", {}),
            "expectedAvatarGlobalObjectId": {"type": "string"},
            "expectedCurrentPipelineId": {"type": "string"},
            "expectedSdkUserId": {"type": "string"},
            "expectedPlatform": {"type": "string"},
        },
    },
    "vrcforge_convert_unity_constraint": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath", "scenePath", "avatarPath", "gameObjectPath", "componentType", "componentIndex", "expectedSceneGuid", "expectedAvatarGlobalObjectId", "expectedComponentGlobalObjectId"],
        "properties": {
            **UNITY_READ_TOOL_INPUT_SCHEMAS.get("vrcforge_preview_unity_constraint_conversion", {}).get("properties", {}),
            "expectedSceneGuid": {"type": "string"},
            "expectedAvatarGlobalObjectId": {"type": "string"},
            "expectedComponentGlobalObjectId": {"type": "string"},
        },
    },
    "vrcforge_install_unity_core": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath"],
        "properties": {
            "projectPath": {
                "type": "string",
                "description": "Exact existing Unity project root that will receive the Core bundled with this running VRCForge build.",
            },
        },
    },
    "vrcforge_gesture_manager_set_parameter": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath", "parameterName", "value"],
        "properties": {
            "projectPath": {"type": "string", "description": "Exact existing Unity project root bound to this external write call."},
            "avatarPath": {"type": "string", "description": "Optional exact avatar hierarchy path; required only when multiple managers are connected."},
            "parameterName": {"type": "string", "description": "Exact existing Gesture Manager runtime parameter, for example VelocityZ or Grounded."},
            "value": {"type": "number", "description": "Runtime value; the tool reads back the applied value."},
        },
    },
    "vrcforge_gesture_manager_enter_play_mode": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath"],
        "properties": {
            "projectPath": {"type": "string", "description": "Exact existing Unity project root bound to this external editor-state call."},
            "avatarPath": {"type": "string", "description": "Optional exact active avatar hierarchy path; required when multiple active avatars exist."},
        },
    },
    "vrcforge_capture_screenshot": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath"],
        "properties": {
            "projectPath": {"type": "string", "description": "Exact existing Unity project root bound to this capture."},
            "avatarPath": _SCENE_SCOPE_PATH_PROPERTY,
            "focusRegion": {"type": "string", "minLength": 1, "description": "Automatically frame this exact bone hierarchy path with cameraMode=framed. Use angle to choose the viewpoint."},
            "focusRendererPath": {"type": "string", "minLength": 1, "description": "Exact Renderer hierarchy path on the selected Avatar for automatic close-up framing."},
            "cameraMode": {"type": "string", "enum": ["framed", "free"], "default": "framed", "description": "Use framed for angle or framing presets, or free for an explicit position, target and projection."},
            "cameraPosition": {"$ref": "#/$defs/vector3"},
            "targetPosition": {"$ref": "#/$defs/vector3"},
            "upVector": {"$ref": "#/$defs/vector3"},
            "projection": {"type": "string", "enum": ["perspective", "orthographic"], "description": "Free camera projection. perspective requires fieldOfView and orthographic requires orthographicSize."},
            "orthographicSize": {"type": "number", "exclusiveMinimum": 0},
            "fieldOfView": {"type": "number", "exclusiveMinimum": 0, "maximum": 179},
            "angle": {
                "type": "string",
                "enum": ["front", "side_left", "side_right", "back", "bottom"],
                "description": "One fixed view angle. bottom is a true underneath view. Do not combine a named angle with pitch, yaw, or roll.",
            },
            "framing": {
                "type": "string",
                "enum": ["face", "avatar"],
                "description": "face frames the head; avatar frames the complete avatar including feet and tail. Named angles default to face for compatibility.",
            },
            "captureScope": {
                "type": "string",
                "enum": ["face", "avatar", "scene"],
                "description": "Use scene with cameraMode=free without an avatar. It is an alias of framing and must match framing when both are supplied.",
            },
            "pitch": {
                "type": "number",
                "minimum": -180.0,
                "maximum": 180.0,
                "description": "Explicit camera pitch in degrees. Do not combine with angle.",
            },
            "yaw": {
                "type": "number",
                "minimum": -180.0,
                "maximum": 180.0,
                "description": "Explicit camera yaw in degrees. Do not combine with angle.",
            },
            "roll": {
                "type": "number",
                "minimum": -180.0,
                "maximum": 180.0,
                "description": "Explicit camera roll in degrees. Do not combine with angle.",
            },
            "width": {"type": "integer", "minimum": 256, "maximum": 2048, "default": 960},
            "height": {"type": "integer", "minimum": 256, "maximum": 2048, "default": 960},
            "requirePlayMode": {"type": "boolean", "default": False},
            "captureMode": {
                "type": "string",
                "enum": ["auto", "scene_view", "game_view"],
                "default": "auto",
                "description": "scene_view captures the Unity Scene view even during Gesture Manager Play Mode.",
            },
            "hideRendererPaths": HIDE_RENDERER_PATHS_SCHEMA,
        },
        "$defs": {"vector3": {"type": "object", "additionalProperties": False, "required": ["x", "y", "z"], "properties": {"x": {"type": "number"}, "y": {"type": "number"}, "z": {"type": "number"}}}},
        "allOf": [
            {"if": {"properties": {"cameraMode": {"const": "free"}}, "required": ["cameraMode"]}, "then": {"required": ["cameraPosition", "targetPosition", "upVector", "projection"], "oneOf": [{"properties": {"projection": {"const": "perspective"}}, "required": ["fieldOfView"], "not": {"required": ["orthographicSize"]}}, {"properties": {"projection": {"const": "orthographic"}}, "required": ["orthographicSize"], "not": {"required": ["fieldOfView"]}}]}},
            {"if": {"properties": {"cameraMode": {"const": "framed"}}}, "then": {"not": {"anyOf": [{"required": ["cameraPosition"]}, {"required": ["targetPosition"]}, {"required": ["upVector"]}, {"required": ["projection"]}, {"required": ["orthographicSize"]}, {"required": ["fieldOfView"]}]}}}
        ],
    },
    "vrcforge_capture_multi_screenshot": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath"],
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY,
            "avatarPath": _SCENE_SCOPE_PATH_PROPERTY,
            "angles": {
                "type": "array",
                "items": {"type": "string", "enum": ["front", "side_left", "side_right", "back", "bottom"]},
                "default": ["front", "side_left", "side_right", "back", "bottom"],
                "minItems": 1,
                "maxItems": 5,
                "uniqueItems": True,
            },
            "framing": {"type": "string", "enum": ["face", "avatar"], "description": "face frames the head and avatar frames the entire avatar."},
            "width": {"type": "integer", "minimum": 256, "maximum": 2048, "default": 960},
            "height": {"type": "integer", "minimum": 256, "maximum": 2048, "default": 960},
            "requirePlayMode": {"type": "boolean", "default": False},
            "captureMode": {"type": "string", "enum": ["auto", "scene_view", "game_view"], "default": "auto", "description": "Requested Unity capture view. auto lets the runtime choose the view."},
            "hideRendererPaths": HIDE_RENDERER_PATHS_SCHEMA,
        },
    },
    "vrcforge_restore_scene_view_shaded": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath"],
        "properties": {"projectPath": {"type": "string"}},
    },
    "vrcforge_select_scene_object": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath", "gameObjectPath"],
        "properties": {
            "projectPath": {"type": "string", "description": "Exact existing Unity project root bound to this external write call."},
            "gameObjectPath": {"type": "string", "description": "Exact loaded-scene hierarchy path to select and show in Inspector."},
        },
    },
    "vrcforge_set_play_mode": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath", "isPlaying"],
        "properties": {
            "projectPath": {"type": "string", "description": "Exact existing Unity project root bound to this external write call."},
            "isPlaying": {"type": "boolean", "description": "True to enter Play Mode; false to exit Play Mode."},
        },
    },
    "vrcforge_handle_unity_editor_dialog": {
        "type": "object", "additionalProperties": False,
        "required": ["projectPath", "dialogId"],
        "allOf": [{"if": {"properties": {"action": {"const": "dismiss"}}, "required": ["action"]},
                   "else": {"required": ["buttonHandle", "buttonText"]}}],
        "properties": {
            "action": {"type": "string", "enum": ["press", "dismiss"], "default": "press", "description": "dismiss requests native close/cancel without clicking a button; press continues an approved source operation."},
            "projectPath": _PROJECT_PATH_PROPERTY,
            "dialogId": {"type": "string", "description": "Exact current ID returned by inspect_unity_editor_dialogs."},
            "buttonHandle": {"type": "integer", "minimum": 1},
            "buttonText": {"type": "string", "minLength": 1, "description": "Exact observed button text, including any accelerator marker."},
            "sourceApprovalId": {"type": "string", "description": "Optional ID of the active approved operation to continue; its approved asset write and ready checkpoint remain the only write scope. Omit for an independent native UI action handled through the existing approval flow; this UI click itself has no checkpoint or rollback. The preview does not claim an asset backup."},
        },
    },
}

_OBSERVATION_VIEW = {
    "fieldOfView": {"type": "number", "minimum": 1, "maximum": 179},
    **{key: {"type": "object", "properties": {axis: {"type": "number"} for axis in ("x", "y", "z")},
             "required": ["x", "y", "z"], "additionalProperties": False}
       for key in ("cameraPosition", "targetPosition", "upVector")},
}

EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_start_runtime_observation"] = {
    "type": "object", "properties": {
        "stateDetail": {"type": "string", "enum": ["resource", "inline"], "default": "resource", "description": "Resource returns state counts and bounded resources/read page URIs; inline preserves full states arrays."},
        "projectPath": _PROJECT_PATH_PROPERTY, "avatarPath": {**_AVATAR_PATH_PROPERTY, "minLength": 1},
        "parameterName": {"type": "string", "minLength": 1}, "value": {"type": "number"},
        "durationSeconds": {"type": "number", "minimum": 0.1, "maximum": 10},
        "frameCount": {"type": "integer", "description": "Required for timed sampling (2–32). Omit with stateBatch. The initial write and each parameter step are sampled once regardless of this value."},
        "width": {"type": "integer", "minimum": 128, "maximum": 2048}, "height": {"type": "integer", "minimum": 128, "maximum": 2048},
        **_OBSERVATION_VIEW,
        "stateBatch": {
            "type": "object", "additionalProperties": False,
            "description": "Opt in to an initial baseline and one evaluated sample per trigger, including each parameterStep in order. Step times are earliest offsets, not a fixed cadence. Each sample includes the primary view and every additional view at the same resolution. Budget including baseline: 33 PNGs and 24 MiB raw. Restores touched GM parameters on finish or cancellation while still bound. Check stability, omissions, actual values and restoration separately.",
            "properties": {
                "additionalViews": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                    "required": list(_OBSERVATION_VIEW), "properties": _OBSERVATION_VIEW}},
                "regions": {"type": "array", "description": "Per-state skinned deformation and layer fit on exact Avatar paths.",
                    "items": {**SKINNED_DEFORMATION_INPUT_SCHEMA, "required": ["gameObjectPath", "componentIndex", "boneRegion"],
                              "properties": {k: v for k, v in SKINNED_DEFORMATION_INPUT_SCHEMA["properties"].items() if k != "projectPath"}}},
            },
        },
        "parameterSteps": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["timeSeconds", "parameterName", "value"], "properties": {"timeSeconds": {"type": "number", "minimum": 0}, "parameterName": {"type": "string", "minLength": 1}, "value": {"type": "number"}}}},
        "rendererProbes": {"type": "array", "description": "Optional exact Avatar descendant renderer/material probes captured with each frame; read-only shared material and effective property block values. A SkinnedMeshRenderer may also request exact blendShapeNames for per-frame weights. *_ST may refer to a declared texture's scale/offset.", "items": {
            "type": "object", "additionalProperties": False, "required": ["rendererPath", "materialIndex", "propertyNames"], "properties": {
                "rendererPath": {**_GAME_OBJECT_PATH_PROPERTY, "minLength": 1, "maxLength": 2048},
                "materialIndex": {"type": "integer", "minimum": 0},
                "rendererComponentIndex": {"type": "integer", "minimum": 0, "description": "Required if multiple Renderer components exist on the exact object."},
                "propertyNames": {"type": "array", "minItems": 1, "uniqueItems": True, "items": {"type": "string", "pattern": "^[A-Za-z_][A-Za-z0-9_]{0,127}$"}},
                "blendShapeNames": {"type": "array", "minItems": 1, "uniqueItems": True, "items": {"type": "string", "minLength": 1, "maxLength": 128}}
            }}},
    },
    "required": ["projectPath", "avatarPath", "parameterName", "value", "durationSeconds", "width", "height", "cameraPosition", "targetPosition", "upVector", "fieldOfView"],
    "if": {"required": ["stateBatch"]},
    "else": {"required": ["frameCount"], "properties": {"frameCount": {"minimum": 2, "maximum": 32}}},
}

_SAFE_BACKUP_WHEN_TO_USE = "when-to-use: create or restore a project-owned safe backup for an explicit approved file protection or recovery operation."
_SAFE_BACKUP_WHEN_NOT_TO_USE = "when-NOT-to-use: do not call for a general explanation, hypothetical request, unapproved write, or as a substitute for reading current project state."

EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_create_safe_backup"] = {
    "type": "object",
    "additionalProperties": False,
    "description": _SAFE_BACKUP_WHEN_TO_USE + " " + _SAFE_BACKUP_WHEN_NOT_TO_USE,
    "required": ["projectPath"],
    "properties": {
        "projectPath": {"type": "string", "minLength": 1, "description": "Exact existing Unity project root bound to the backup."},
        "avatarPath": {"type": "string", "description": "Optional exact avatar hierarchy path recorded with the backup."},
        "assetPaths": {"type": "array", "maxItems": 256, "items": {"type": "string", "minLength": 1}, "description": "Optional exact project-relative asset paths to protect; omit or use an empty array for the approved default scope."},
        "includeOpenScenes": {"type": "boolean", "default": True, "description": "Include currently open scenes in the backup manifest."},
    },
}

_SAFE_BACKUP_RESTORE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "description": _SAFE_BACKUP_WHEN_TO_USE + " " + _SAFE_BACKUP_WHEN_NOT_TO_USE,
    "required": ["projectPath"],
    "properties": {
        "projectPath": {"type": "string", "minLength": 1, "description": "Exact existing Unity project root bound to the backup operation."},
        "backupPath": {"type": "string", "description": "Exact backup path returned by create_safe_backup; use this or backupId."},
        "backupId": {"type": "string", "description": "Exact backup id returned by create_safe_backup; use this or backupPath."},
        "assetPaths": {"type": "array", "maxItems": 256, "items": {"type": "string", "minLength": 1}, "description": "Optional exact subset of paths from the backup to preview or restore."},
        "allowProjectMismatch": {"type": "boolean", "default": False, "description": "Allow a project identity mismatch only when explicitly approved."},
        "allowOverwriteChanged": {"type": "boolean", "default": False, "description": "Allow overwriting files changed after the backup only when explicitly approved."},
    },
    "anyOf": [{"required": ["backupPath"]}, {"required": ["backupId"]}],
}

EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_restore_safe_backup"] = _SAFE_BACKUP_RESTORE_SCHEMA


EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_apply_parameter_optimization"] = {
    "type": "object", "additionalProperties": True, "required": ["suggestions"],
    "properties": {
        "projectPath": {**_PROJECT_PATH_PROPERTY, "type": ["string", "null"], "description": "Unity project root. Alias: project_path."},
        "avatarPath": {**_AVATAR_PATH_PROPERTY, "type": ["string", "null"], "description": "Avatar containing the existing expression-parameters asset. Alias: avatar_path."},
        "suggestions": {
            "type": "array", "minItems": 1,
            "description": "Selected parameter optimization suggestions. Mutation requires each existing exact parameter name; dry-run previews the payload.",
            "items": {"type": "object", "additionalProperties": True, "properties": {
                "name": {"type": "string", "description": "Exact existing parameter name; required when applying in Unity."},
                "currentType": {"type": "string", "default": "Int", "description": "Reported original type for the preview diff."},
                "suggestedType": {"type": "string", "default": "Bool", "description": "Reported target type for the preview diff; the predefined apply operation converts to Bool."},
            }},
        },
        "dry_run": {"type": "boolean", "default": True, "description": "Return the proposed payload without applying. Set false only for the approved parameter optimization write."},
    },
}

EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_restore_checkpoint"] = {
    **UNITY_READ_TOOL_INPUT_SCHEMAS["vrcforge_preview_restore_checkpoint"],
    "additionalProperties": False,
    "properties": {
        **UNITY_READ_TOOL_INPUT_SCHEMAS["vrcforge_preview_restore_checkpoint"]["properties"],
        "recoveryId": {"type": "string", "minLength": 1, "description": "Optional active interrupted-apply recovery id. In full-permission mode it must identify the selected checkpoint's active incident for autonomous recovery."},
        "recovery_id": {"type": "string", "minLength": 1, "description": "Existing alias of recoveryId."},
        "preview": {"type": "boolean"},
    },
}


# These public tools normalize their own payload before the approved Core call.
# Keep their accepted aliases and scalar list forms visible; previews reuse these
# exact schemas through canonical_unity_read_tool_input_schema.
_WARDROBE_TARGET_PROPERTIES = {
    "projectPath": {**_PROJECT_PATH_PROPERTY, "type": ["string", "null"], "description": "Unity project root; omit to use the configured project."},
    "avatarPath": {**_AVATAR_PATH_PROPERTY, "type": ["string", "null"], "description": "Containing avatar root; omission follows the existing unambiguous selection/default behavior."},
}
_WARDROBE_BOOLEAN_INPUT = {"type": ["boolean", "number", "string", "null"]}
_WARDROBE_NUMBER_INPUT = {"type": ["number", "string", "null"]}
_WARDROBE_OBJECT_PATHS = {
    "type": ["array", "string", "null"], "items": {"type": "string"},
    "description": "Avatar-relative scene object paths. An array is preferred; the existing single-path string form is also accepted.",
}
_WARDROBE_VALUE_LIST = {
    "type": ["array", "string", "number", "null"], "items": {"type": ["number", "string"]},
    "description": "Wardrobe Int values. Prefer an array; existing comma/semicolon/space-separated string and single-number forms are accepted.",
}
_WARDROBE_PARAMETER_NAME = {"type": ["string", "null"], "description": "Existing Int expression parameter identifying the wardrobe."}
_WARDROBE_CLIP_DIRECTORY = {"type": ["string", "null"], "description": "Optional Assets-relative generated clip directory; omission uses the existing generated Wardrobe directory."}
_WARDROBE_WRITE_DEFAULTS = {**_WARDROBE_BOOLEAN_INPUT, "description": "Optional Write Defaults override. Omit to use the wardrobe layer, then the FX controller, then the avatar's unanimous explicitly assigned non-FX convention. A mixed FX convention requires an explicit boolean. With no convention, new states default to On."}
_ENSURE_STATE_WRITE_DEFAULTS = {**_WARDROBE_BOOLEAN_INPUT, "description": "Optional Write Defaults override. Omit to preserve an existing state. New states use the target layer, then the FX controller, then the bound avatar's unanimous explicitly assigned non-FX convention. A mixed FX convention requires an explicit boolean. With no convention, new states default to On. Generated Off-state motions contain a placeholder timing curve."}
_WARDROBE_MENU_TOGGLE = {**_WARDROBE_BOOLEAN_INPUT, "default": True, "description": "Create a matching menu toggle. Prefer a JSON boolean; legacy scalar coercion is unchanged."}
_WARDROBE_DEFAULT_OFF = {**_WARDROBE_BOOLEAN_INPUT, "default": True, "description": "Set added objects inactive as part of authoring, subject to the part defaultOn setting. Prefer a JSON boolean."}
_WARDROBE_PUBLIC_PROPERTIES = {
    "create_wardrobe": {
        **_WARDROBE_TARGET_PROPERTIES,
        "parameterName": {**_WARDROBE_PARAMETER_NAME, "default": "Clothes", "description": "New wardrobe Int parameter name; defaults to Clothes."},
        "menuName": {"type": ["string", "null"], "default": "Wardrobe", "description": "Wardrobe submenu name."},
        "defaultControlName": {"type": ["string", "null"], "default": "Default", "description": "Default outfit menu control and FX state name."},
        "layerName": {"type": ["string", "null"], "description": "FX layer name; defaults to the wardrobe parameter name."},
        "assetDir": {"type": ["string", "null"], "description": "Optional Assets-relative output directory for generated wardrobe assets."},
        "writeDefaults": _ENSURE_STATE_WRITE_DEFAULTS,
        "saved": {**_WARDROBE_BOOLEAN_INPUT, "default": True, "description": "Persist the wardrobe expression parameter; prefer a JSON boolean."},
        "networkSynced": {**_WARDROBE_BOOLEAN_INPUT, "default": True, "description": "Synchronize the wardrobe parameter; prefer a JSON boolean."},
    },
    "add_wardrobe_outfit": {
        **_WARDROBE_TARGET_PROPERTIES,
        "parameterName": _WARDROBE_PARAMETER_NAME,
        "outfitName": {"type": ["string", "null"], "description": "Required display name for the new outfit."},
        "objectPaths": _WARDROBE_OBJECT_PATHS,
        "offObjectPaths": {**_WARDROBE_OBJECT_PATHS, "description": "Optional paths explicitly turned off by this outfit clip; array or single path."},
        "addMenuToggle": _WARDROBE_MENU_TOGGLE,
        "setObjectsDefaultOff": {**_WARDROBE_BOOLEAN_INPUT, "default": True, "description": "Set only objectPaths active if the new outfit is the wardrobe Int default, otherwise inactive. False preserves all scene active states. Existing objects are unchanged; offObjectPaths affect only the new animation clip. Prefer a JSON boolean."},
        "subMenuOverflow": {**_WARDROBE_BOOLEAN_INPUT, "default": True, "description": "Permit creating an overflow submenu when capacity is exhausted; prefer a JSON boolean."},
        "subMenuName": {"type": ["string", "null"], "default": "Wardrobe", "description": "Overflow submenu name."},
        "clipOutputDir": _WARDROBE_CLIP_DIRECTORY,
        "value": {**_WARDROBE_NUMBER_INPUT, "description": "Optional unused wardrobe Int value; omission lets the existing planner choose. Numeric strings retain integer conversion."},
        "writeDefaults": _WARDROBE_WRITE_DEFAULTS,
    },
    "add_outfit_part": {
        **_WARDROBE_TARGET_PROPERTIES,
        "parameterName": _WARDROBE_PARAMETER_NAME,
        "partName": {"type": ["string", "null"], "description": "Required display name for the new part toggle."},
        "objectPaths": _WARDROBE_OBJECT_PATHS,
        "value": {**_WARDROBE_NUMBER_INPUT, "description": "Required existing wardrobe Int value gating this part. Numeric strings retain integer conversion."},
        "partParameterName": {"type": ["string", "null"], "description": "Optional Bool parameter name for this part; defaults from partName."},
        "addMenuToggle": _WARDROBE_MENU_TOGGLE,
        "setObjectsDefaultOff": _WARDROBE_DEFAULT_OFF,
        "defaultOn": {**_WARDROBE_BOOLEAN_INPUT, "default": False, "description": "Initial state of the part toggle; prefer a JSON boolean."},
        "subMenuName": {"type": ["string", "null"], "description": "Optional menu name used to place the part toggle."},
        "clipOutputDir": _WARDROBE_CLIP_DIRECTORY,
        "writeDefaults": _WARDROBE_WRITE_DEFAULTS,
    },
    "manage_wardrobe": {
        **_WARDROBE_TARGET_PROPERTIES,
        "action": {"type": "string", "description": "Required action: remove_outfit, rename_outfit, reorder_outfits, set_default, or delete_wardrobe. Existing aliases remove/delete_outfit, rename, reorder/sort, default, and remove_wardrobe are accepted."},
        "parameterName": _WARDROBE_PARAMETER_NAME,
        **{name: {"type": ["string", "null"], "description": "Existing outfit/control/state name used to select the target; may instead select by Int value."} for name in ("outfitName", "targetName", "stateName", "controlName")},
        **{name: {"type": ["string", "null"], "description": "Replacement outfit name; rename_outfit requires newName or newOutfitName."} for name in ("newName", "newOutfitName")},
        "assetDir": {"type": ["string", "null"], "description": "Optional output directory for generated wardrobe menu assets."},
        "clipOutputDir": _WARDROBE_CLIP_DIRECTORY,
        **{name: {**_WARDROBE_NUMBER_INPUT, "description": "Target wardrobe Int value. The handler checks targetValue, outfitValue, then value and their aliases."} for name in ("targetValue", "outfitValue", "value")},
        "orderValues": {**_WARDROBE_VALUE_LIST, "description": "Requested Int-value ordering for reorder_outfits; array or delimited string."},
        "targetValues": {**_WARDROBE_VALUE_LIST, "description": "Selected wardrobe Int values for the requested operation; array or delimited string."},
        "deleteObjects": {**_WARDROBE_BOOLEAN_INPUT, "default": False, "description": "Also delete associated scene objects; prefer a JSON boolean. Ordinary approval still applies."},
        "deactivateObjects": {**_WARDROBE_BOOLEAN_INPUT, "description": "Deactivate associated objects. Omission defaults true for remove_outfit and false for other actions."},
        "deleteGeneratedAssets": {**_WARDROBE_BOOLEAN_INPUT, "default": False, "description": "Also delete generated assets in the approved wardrobe plan; prefer a JSON boolean."},
    },
    "ensure_expression_parameter": {
        **_WARDROBE_TARGET_PROPERTIES,
        "parameterName": {"type": ["string", "null"], "description": "Required exact expression parameter name to create or update."},
        "valueType": {"type": ["string", "null"], "default": "Int", "description": "Expression parameter type (Bool, Int, or Float)."},
        "defaultValue": {**_WARDROBE_NUMBER_INPUT, "default": 0, "description": "Parameter default value; existing numeric-string conversion is preserved."},
        "saved": {**_WARDROBE_BOOLEAN_INPUT, "default": True, "description": "Persist the parameter value; prefer a JSON boolean."},
        "networkSynced": {**_WARDROBE_BOOLEAN_INPUT, "default": True, "description": "Synchronize the parameter; prefer a JSON boolean."},
        "assetDir": {"type": ["string", "null"], "description": "Optional output directory when an expression parameter asset must be created."},
    },
    "ensure_expression_menu_control": {
        **_WARDROBE_TARGET_PROPERTIES,
        "menuPath": {"type": ["string", "null"], "description": "Submenu control-name hierarchy relative to the Avatar root expression menu, e.g. Clothing/Casual. Empty or omitted means root; this is not an Assets/... asset path."},
        "controlName": {"type": ["string", "null"], "description": "Required exact menu control name to create or update."},
        "controlType": {"type": ["string", "null"], "default": "Toggle", "description": "Expression menu control type, validated by the existing Core handler."},
        "parameterName": {"type": ["string", "null"], "description": "Optional main expression parameter used by the control."},
        "controlValue": {**_WARDROBE_NUMBER_INPUT, "default": 0, "description": "Value assigned by the control; existing numeric-string conversion is preserved."},
        "assetDir": {"type": ["string", "null"], "description": "Optional output directory when menu assets must be created."},
    },
    "ensure_animator_state": {
        **_WARDROBE_TARGET_PROPERTIES,
        "controllerPath": {"type": ["string", "null"], "pattern": "^Assets/.+\\.controller$", "description": "Optional exact existing AnimatorController. When supplied, ensure the state directly on that controller without resolving an Avatar."},
        **{name: {"type": ["string", "null"], "description": description} for name, description in {
            "layerName": "Required Animator layer name.", "stateName": "Required state name.", "parameterName": "Required Animator condition parameter name.",
        }.items()},
        "parameterType": {"type": ["string", "null"], "default": "Int", "description": "Animator parameter type."},
        "conditionMode": {"type": ["string", "null"], "default": "Equals", "description": "Animator condition mode."},
        "threshold": {**_WARDROBE_NUMBER_INPUT, "default": 0, "description": "Condition threshold; existing numeric-string conversion is preserved."},
        "writeDefaults": _ENSURE_STATE_WRITE_DEFAULTS,
        "assetDir": {"type": ["string", "null"], "description": "Optional output directory when Animator assets must be created."},
    },
}
_WARDROBE_COMMON_ALIASES = {"projectPath": ("project_path",), "avatarPath": ("avatar_path",), "parameterName": ("parameter_name",)}
_WARDROBE_PUBLIC_ALIASES = {
    "create_wardrobe": {
        "parameterName": ("parameter_name", "wardrobe_parameter", "wardrobeParameter"),
        "menuName": ("menu_name", "sub_menu_name", "subMenuName"),
        "defaultControlName": ("default_control_name",), "layerName": ("layer_name",),
        "assetDir": ("asset_dir", "clip_output_dir", "clipOutputDir"),
        "writeDefaults": ("write_defaults",), "networkSynced": ("network_synced",),
    },
    "add_wardrobe_outfit": {
        "outfitName": ("outfit_name", "display_name", "displayName"),
        "objectPaths": ("object_paths", "on_object_paths", "onObjectPaths"), "offObjectPaths": ("off_object_paths",),
        "addMenuToggle": ("add_menu_toggle",), "setObjectsDefaultOff": ("set_objects_default_off",),
        "subMenuOverflow": ("sub_menu_overflow",), "subMenuName": ("sub_menu_name",),
        "clipOutputDir": ("clip_output_dir",), "writeDefaults": ("write_defaults",),
    },
    "add_outfit_part": {
        "partName": ("part_name", "display_name", "displayName"),
        "objectPaths": ("object_paths", "on_object_paths", "onObjectPaths"), "value": ("outfit_value", "outfitValue"),
        "partParameterName": ("part_parameter_name", "bool_parameter_name", "boolParameterName"),
        "addMenuToggle": ("add_menu_toggle",), "setObjectsDefaultOff": ("set_objects_default_off",),
        "defaultOn": ("default_on",), "subMenuName": ("sub_menu_name",), "clipOutputDir": ("clip_output_dir",), "writeDefaults": ("write_defaults",),
    },
    "manage_wardrobe": {
        "parameterName": ("parameter_name", "wardrobe_parameter", "wardrobeParameter"),
        **{camel: (snake,) for camel, snake in (
            ("outfitName", "outfit_name"), ("targetName", "target_name"), ("stateName", "state_name"), ("controlName", "control_name"),
            ("newName", "new_name"), ("newOutfitName", "new_outfit_name"), ("assetDir", "asset_dir"), ("clipOutputDir", "clip_output_dir"),
            ("targetValue", "target_value"), ("outfitValue", "outfit_value"), ("orderValues", "order_values"),
            ("deleteObjects", "delete_objects"), ("deactivateObjects", "deactivate_objects"), ("deleteGeneratedAssets", "delete_generated_assets"),
        )},
        "targetValues": ("target_values", "values"),
    },
    "ensure_expression_parameter": {"valueType": ("value_type",), "defaultValue": ("default_value",), "networkSynced": ("network_synced",), "assetDir": ("asset_dir",)},
    "ensure_expression_menu_control": {"menuPath": ("menu_path",), "controlName": ("control_name",), "controlType": ("control_type",), "controlValue": ("control_value",), "assetDir": ("asset_dir",)},
    "ensure_animator_state": {"controllerPath": ("controller_path",), "layerName": ("layer_name",), "stateName": ("state_name",), "parameterType": ("parameter_type",), "conditionMode": ("condition_mode",), "writeDefaults": ("write_defaults",), "assetDir": ("asset_dir",)},
}
_WARDROBE_REQUIRED_PUBLIC_FIELDS = {
    "create_wardrobe": (),
    "add_wardrobe_outfit": ("parameterName", "outfitName", "objectPaths"),
    "add_outfit_part": ("parameterName", "partName", "objectPaths", "value"),
    "manage_wardrobe": ("action", "parameterName"),
    "ensure_expression_parameter": ("parameterName",),
    "ensure_expression_menu_control": ("controlName",),
    "ensure_animator_state": ("layerName", "stateName"),
}
for _wardrobe_tool, _wardrobe_properties in _WARDROBE_PUBLIC_PROPERTIES.items():
    _wardrobe_aliases = {**_WARDROBE_COMMON_ALIASES, **_WARDROBE_PUBLIC_ALIASES[_wardrobe_tool]}
    _wardrobe_schema = {
        "type": "object", "additionalProperties": True, "required": [],
        "properties": {
            **_wardrobe_properties,
            **{alias: {**_wardrobe_properties[canonical], "description": "Existing alias of " + canonical + ". " + _wardrobe_properties[canonical].get("description", "")}
               for canonical, aliases in _wardrobe_aliases.items() for alias in aliases},
        },
    }
    if _WARDROBE_REQUIRED_PUBLIC_FIELDS[_wardrobe_tool]:
        _wardrobe_schema["allOf"] = [
            {"anyOf": [{"required": [name]} for name in (canonical, *_wardrobe_aliases.get(canonical, ()))]}
            for canonical in _WARDROBE_REQUIRED_PUBLIC_FIELDS[_wardrobe_tool]
        ]
    if _wardrobe_tool == "ensure_animator_state":
        _wardrobe_schema["allOf"].append({
            "if": {"not": {"anyOf": [{"required": ["controllerPath"]}, {"required": ["controller_path"]}]}},
            "then": {"anyOf": [{"required": ["parameterName"]}, {"required": ["parameter_name"]}]},
        })
    EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_" + _wardrobe_tool] = _wardrobe_schema


# Saved tuning requests identify an existing record; sealed execution evidence is
# supplied by the registered preparer, never by the public caller.
for _saved_tool, _saved_id, _saved_alias in (
    ("vrcforge_apply_tuning_preset", "presetId", "preset_id"),
    ("vrcforge_reapply_tuning_history", "historyId", "history_id"),
):
    EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS[_saved_tool] = {
        "type": "object", "additionalProperties": True,
        "anyOf": [{"required": [_saved_id]}, {"required": [_saved_alias]}],
        "properties": {
            _saved_id: {"type": "string", "description": "Required saved tuning record id."},
            _saved_alias: {"type": "string", "description": "Existing alias of " + _saved_id + "."},
            "projectPath": _PROJECT_PATH_PROPERTY,
            "avatarPath": {"type": ["string", "null"], "description": "Exact Avatar override; omission uses the saved Avatar path/name."},
            "avatar": {"type": ["string", "null"], "description": "Legacy alias of avatarPath."},
            "avatar_path": {"type": ["string", "null"], "description": "Existing context field; it is not a replacement for the saved-record Avatar override."},
        },
    }
EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_run_face_tuning"] = FACE_TUNING_PUBLIC_INPUT_SCHEMA
EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_undo_blendshapes"] = {
    "type": "object", "additionalProperties": True,
    "anyOf": [{"required": ["avatarPath"]}, {"required": ["avatar_path"]}, {"required": ["avatar"]}],
    "properties": {
        "projectPath": _PROJECT_PATH_PROPERTY,
        "avatarPath": {"type": "string", "minLength": 1, "description": "Exact Avatar path for stored Blendshape undo."},
        "avatar_path": {"type": "string", "minLength": 1, "description": "Legacy alias of avatarPath."},
        "avatar": {"type": "string", "minLength": 1, "description": "Legacy alias of avatarPath."},
    },
}
EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_rollback_parameters"] = {
    "type": "object", "additionalProperties": True, "required": [],
    "properties": {
        "projectPath": {**_PROJECT_PATH_PROPERTY, "type": ["string", "null"], "description": "Optional project root; alias project_path."},
        "avatarPath": {**_AVATAR_PATH_PROPERTY, "type": ["string", "null"], "description": "Optional avatar; alias avatar_path. Otherwise the snapshot/current avatar is used."},
        "snapshot_path": {"type": ["string", "null"], "description": "Retained parameter snapshot JSON. Omit for the latest runtime snapshot or latest saved snapshot; fails if none exists."},
    },
}
_COMPONENT_FEATURE_PROPERTIES = {
    "scenePath": {"type": "string", "description": "Exact saved project-relative Assets/... .unity path containing the component host."},
    "gameObjectPath": {"type": "string", "description": "Slash-delimited, scene-root-inclusive hierarchy path copied from a read. Do not prefix the project or scene path; leading/trailing slash and . or .. segments are invalid."},
    "featureKind": {"type": "string", "enum": ["toggle", "armature_link"], "description": "Use toggle for a menu-controlled feature or armature_link for linking transforms."},
    "menuPath": {"type": "string", "description": "VRCFury menu path for a Toggle; required for featureKind=toggle."},
    "targetObjectPaths": {"type": "array", "minItems": 1, "maxItems": 32, "items": {"type": "string", "description": "Exact scene-root-inclusive hierarchy path; each target must be unique."}, "description": "One or more unique target objects controlled by this new Toggle."},
    "slider": {"type": "boolean"}, "defaultOn": {"type": "boolean"}, "saved": {"type": "boolean"},
    "globalParameter": {"type": "string", "description": "Toggle parameter override; key required, empty string allowed."},
    "linkFromPath": {"type": "string", "description": "Exact scene-root-inclusive hierarchy path of the source object for featureKind=armature_link."},
    "linkTargets": {"type": "array", "minItems": 1, "items": {
        "type": "object", "required": ["targetKind", "target", "offset"], "additionalProperties": True,
        "properties": {
            "targetKind": {"type": "string", "enum": ["humanoid_bone", "game_object", "relative_path"], "description": "Choose the exact identifier kind for the armature link target."},
            "target": {"type": "string", "description": "Bone name, GameObject path, or relative path selected by targetKind."},
            "offset": {"type": "string", "description": "Target offset; pass an empty string for targetKind=relative_path."},
        },
    }},
    "recursive": {"type": "boolean"}, "align": {"type": "boolean"},
}
_COMPONENT_FEATURE_LEAF_SCHEMA = {
    "type": "object", "additionalProperties": True,
    "properties": _COMPONENT_FEATURE_PROPERTIES,
    "required": ["scenePath", "gameObjectPath", "featureKind"],
    "anyOf": [
        {"properties": {"featureKind": {"const": "toggle"}}, "required": ["menuPath", "targetObjectPaths", "slider", "defaultOn", "saved", "globalParameter"]},
        {"properties": {"featureKind": {"const": "armature_link"}}, "required": ["linkFromPath", "linkTargets", "recursive", "align"]},
    ],
}
EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_create_component_feature"] = {
    "type": "object", "additionalProperties": True,
    "description": "NEW VRCFury feature creation only. Use either flat feature fields or one nested arguments object (params is a compatibility alias); do not provide multiple shapes. If arguments and params are both objects, arguments takes precedence.",
    "properties": {"projectPath": _PROJECT_PATH_PROPERTY, **_COMPONENT_FEATURE_PROPERTIES,
                   "arguments": _COMPONENT_FEATURE_LEAF_SCHEMA, "params": _COMPONENT_FEATURE_LEAF_SCHEMA},
    "anyOf": [_COMPONENT_FEATURE_LEAF_SCHEMA, {"required": ["arguments"]}, {"required": ["params"]}],
}
# Preserve the already supported nested wrapper shapes when this write schema is
# reused by preview_constraint_sources; the project remains a wrapper field.
_CONSTRAINT_FLAT_SCHEMA = EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_set_constraint_sources"]
_CONSTRAINT_LEAF_SCHEMA = {
    "type": "object", "additionalProperties": True,
    "properties": {k: v for k, v in _CONSTRAINT_FLAT_SCHEMA["properties"].items() if k != "projectPath"},
    "required": [k for k in _CONSTRAINT_FLAT_SCHEMA["required"] if k != "projectPath"],
}
EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_set_constraint_sources"] = {
    **_CONSTRAINT_FLAT_SCHEMA, "additionalProperties": True, "required": ["projectPath"],
    "properties": {**_CONSTRAINT_FLAT_SCHEMA["properties"], "arguments": _CONSTRAINT_LEAF_SCHEMA, "params": _CONSTRAINT_LEAF_SCHEMA},
    "anyOf": [{"required": _CONSTRAINT_LEAF_SCHEMA["required"]}, {"required": ["arguments"]}, {"required": ["params"]}],
}
EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_export_vrm"] = {
    "type": "object", "additionalProperties": True, "required": ["author", "confirmRights"],
    "properties": {
        "projectPath": _PROJECT_PATH_PROPERTY, "avatarPath": _AVATAR_PATH_PROPERTY,
        "author": {"type": "string", "description": "Required VRM author/creator name; nonempty, at most256 characters."},
        "confirmRights": {"type": "boolean", "const": True, "description": "Confirm rights to export and distribute this avatar; ordinary approval remains required."},
        "title": {"type": "string", "description": "Defaults to the resolved avatar name."},
        "version": {"type": "string", "default": "1.0"},
        "outputPath": {"type": "string", "default": "Assets/VRCForge/Exports/avatar.vrm", "description": "Managed .vrm output path; existing files require overwrite=true."},
        "overwrite": {"type": "boolean", "default": False}, "refreshAssets": {"type": "boolean", "default": True},
    },
}
_SCENE_SAVE_ASSETS = {
    "saveProjectAssets": {"type": "boolean", "default": False, "description": "Include all dirty assets except VPM package assets in the approval."},
    "targetAssetGuids": {"type": "array", "items": {"type": "string"}, "description": "Include these dirty assets in the approval when saveProjectAssets is false."},
}
for _scene_tool in ("vrcforge_scene_save", "vrcforge_save_current_scene"):
    EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS[_scene_tool]["properties"].update(_SCENE_SAVE_ASSETS)
_NEW_SCENE_LEAF_SCHEMA = {
    "type": "object", "additionalProperties": True, "required": ["scenePath"],
    "properties": {**_SCENE_SAVE_ASSETS, "scenePath": {"type": "string", "description": "Exact new Assets/... .unity path; scene and metadata must both be absent."}},
}
EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_save_new_scene"] = {
    "type": "object", "additionalProperties": True, "required": ["projectPath"],
    "properties": {"projectPath": _PROJECT_PATH_PROPERTY, **_NEW_SCENE_LEAF_SCHEMA["properties"], "arguments": _NEW_SCENE_LEAF_SCHEMA, "params": _NEW_SCENE_LEAF_SCHEMA},
    "anyOf": [{"required": ["scenePath"]}, {"required": ["arguments"]}, {"required": ["params"]}],
}

# These application-owned writes do not require a Unity Editor namespace lock.
# The canonical projection preserves that existing registered-handler policy.
EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS['vrcforge_create_project'] = UNITY_READ_TOOL_INPUT_SCHEMAS['vrcforge_project_create_plan']
EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS['vrcforge_register_project'] = {
    'type': 'object', 'additionalProperties': True,
    'properties': {key: {'type': 'string', 'description': 'Exact existing Unity project root. projectRoot is the existing alias of projectPath.'} for key in ('projectPath', 'projectRoot')},
    'anyOf': [{'required': ['projectPath']}, {'required': ['projectRoot']}],
}
EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS['vrcforge_register_project_catalog'] = {
    **EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS['vrcforge_register_project'],
    'required': ['catalog'],
    'properties': {
        **EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS['vrcforge_register_project']['properties'],
        'catalog': {'type': 'string', 'description': 'Target catalog: vcc, alcom, or unityHub. Existing case-insensitive aliases unityhub, unity_hub and hub are accepted.'},
    },
}
EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_install_user_unity_tools"] = {"type": "object", "additionalProperties": False, "required": ["packageId", "projectPath"], "properties": {"packageId": {"type": "string"}, "projectPath": _PROJECT_PATH_PROPERTY, "operation": {"type": "string", "enum": ["install", "update"], "default": "install", "description": "Install creates a new projection. Update replaces the same managed tool in place and preserves its metadata."}}}
EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_invoke_user_unity_tool"] = {"type": "object", "additionalProperties": False, "required": ["projectPath", "packageId", "packageDigest", "toolId", "arguments"], "properties": {"projectPath": _PROJECT_PATH_PROPERTY, "packageId": {"type": "string"}, "packageDigest": {"type": "string", "pattern": "^[0-9a-fA-F]{64}$"}, "toolId": {"type": "string"}, "arguments": {"type": "object", "additionalProperties": True, "description": "Exact arguments object required by the selected installed tool. Preserve line breaks in multiline strings and follow its path and enum descriptions."}}}
for _rollback_tool in ('rollback_project_catalog_registration', 'rollback_project_lifecycle'):
    EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS['vrcforge_' + _rollback_tool] = {
        'type': 'object', 'additionalProperties': True,
        'properties': {key: {'type': 'string', 'description': 'Exact retained receipt id returned by the corresponding project/catalog operation; receipt_id is the existing alias.'} for key in ('receiptId', 'receipt_id')},
        'anyOf': [{'required': ['receiptId']}, {'required': ['receipt_id']}],
    }
EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS['vrcforge_restore_unity_core'] = {
    'type': 'object', 'additionalProperties': True,
    'required': ['projectPath', 'backupPath', 'backupSha256', 'installedSha256'],
    'properties': {
        'projectPath': {'type': 'string', 'description': 'Exact existing Unity project root from the Core installation receipt.'},
        'backupPath': {'type': 'string', 'description': 'Retained prior Core backup path from the installation receipt.'},
        'backupSha256': {'type': 'string', 'description': 'Exact backup SHA256 from the same receipt.'},
        'installedSha256': {'type': 'string', 'description': 'Expected currently installed Core SHA256 from the same receipt. Do not guess either hash.'},
    },
}
EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_open_unity_project"] = {
    "type": "object", "additionalProperties": False,
    "properties": {"projectPath": {"type": "string", "description": "Exact existing Unity project root to open."}},
    "required": ["projectPath"],
}
EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS['vrcforge_select_project'] = {
    'type': 'object', 'additionalProperties': True,
    'properties': {key: {'type': 'string', 'description': 'Exact existing Unity project root to select. Existing precedence: projectPath, project_path, projectRoot, project_root.'} for key in ('projectPath', 'project_path', 'projectRoot', 'project_root')},
    'anyOf': [{'required': [key]} for key in ('projectPath', 'project_path', 'projectRoot', 'project_root')],
}

# Setup Outfit operates on an existing scene object; avatar omission preserves
# the underlying scanner default. Confirmation is supplied by approved execution.
_SETUP_OUTFIT_PROPERTIES = {
    'targetGlobalObjectId': {'type': 'string', 'description': 'Exact outfit instance identity from a preceding object readback or completed instantiate step.'},
    'projectPath': {'type': ['string', 'null'], 'description': 'Optional selected/configured project root; execution still uses its exact bound target.'},
    'project_path': {'type': ['string', 'null'], 'description': 'Existing alias of projectPath.'},
    'avatarPath': {'type': ['string', 'null'], 'description': 'Optional avatar hierarchy path; omission preserves the setup tool default.'},
    'avatar_path': {'type': ['string', 'null'], 'description': 'Existing alias of avatarPath, taking precedence when both are supplied.'},
    'outfitPath': {'type': 'string', 'description': 'Exact existing outfit hierarchy path to set up.'},
    'outfit_path': {'type': 'string', 'description': 'Existing alias of outfitPath, taking precedence when both are supplied.'},
    'saveScene': {'default': False, 'description': 'Retained for schema compatibility; Setup Outfit modifies the open scene in memory without auto-saving.'},
    'save_scene': {'description': 'Existing alias of saveScene, taking precedence when present.'},
}
for _poll_name, _poll_default, _poll_description in (
    ('timeout', 180.0, 'Overall pending-job polling timeout, clamped to 0..3600 seconds; zero returns a pending timeout without further polling.'),
    ('interval', 1.0, 'Pending-job polling interval, clamped to 0..30 seconds.'),
    ('request_timeout', None, 'Per-poll request timeout, clamped to 1..60 seconds and converted to an integer. Default is min(configured Unity timeout, 8 seconds).'),
):
    _snake_poll = 'setup_outfit_poll_' + _poll_name + '_seconds'
    _camel_poll = 'setupOutfitPoll' + ''.join(part.title() for part in _poll_name.split('_')) + 'Seconds'
    _poll_property = {'description': _poll_description + ' Existing float conversion accepts numeric strings; invalid/null values fall back to the default. Used only when the write has a pending job.'}
    if _poll_default is not None:
        _poll_property['default'] = _poll_default
    _SETUP_OUTFIT_PROPERTIES[_camel_poll] = _poll_property
    _SETUP_OUTFIT_PROPERTIES[_snake_poll] = {**_poll_property, 'description': 'Existing alias of ' + _camel_poll + '. ' + _poll_property['description']}
EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS['vrcforge_setup_outfit'] = {
    'type': 'object', 'additionalProperties': True, 'properties': _SETUP_OUTFIT_PROPERTIES,
    'anyOf': [{'required': ['outfitPath']}, {'required': ['outfit_path']}],
}
_ADD_OUTFIT_PROPERTIES = {
    'projectPath': _SETUP_OUTFIT_PROPERTIES['projectPath'],
    'project_path': _SETUP_OUTFIT_PROPERTIES['project_path'],
    'avatarPath': {'type': 'string', 'description': 'Exact existing target avatar hierarchy path.'},
    'assetPath': {'type': ['string', 'null'], 'description': 'Exact prefab asset path. Supply assetPath or guid or an assetQuery/query.'},
    'guid': {'type': ['string', 'null'], 'description': 'Exact prefab GUID; used with assetPath when both are supplied.'},
    'assetQuery': {'type': ['string', 'null'], 'description': 'Prefab search query used only when assetPath and guid are absent. The existing resolver selects the first result; prefer an exact asset identity.'},
    'typeName': {'type': ['string', 'null'], 'default': 'Prefab', 'description': 'Asset-search type filter used only for query resolution.'},
    'folder': {'type': ['string', 'null'], 'default': '', 'description': 'Optional asset-search folder used only for query resolution.'},
    'parentPath': {'type': ['string', 'null'], 'description': 'Existing parent hierarchy path; defaults to avatarPath.'},
    'outfitName': {'type': ['string', 'null'], 'description': 'New single-segment object name; defaults to prefab name, then Outfit. Existing target objects are rejected.'},
    'parameterName': {'type': ['string', 'null'], 'description': 'Selector for an existing strict verified wardrobe when manageWardrobe=true. A newly created one-value skeleton is insufficient; first install without binding, then add via preview_add_wardrobe_outfit/add_wardrobe_outfit. Omission uses the existing wardrobe-selection policy.'},
    'unpackMode': {'type': ['string', 'null'], 'default': 'completely', 'description': 'Used only when unpackPrefab is enabled. Defaults to completely, including nested instances; explicit outermost remains available, compared case-insensitively.'},
    'offObjectPaths': {'description': 'Optional array of paths, or one scalar path, switched off by the wardrobe entry. Existing values are converted to text and de-duplicated; both spellings are combined.'},
    'subMenuName': {'type': ['string', 'null'], 'default': 'Wardrobe', 'description': 'Menu group used when manageWardrobe is enabled.'},
    'clipOutputDir': {'type': ['string', 'null'], 'description': 'Optional wardrobe animation output directory; omission preserves the wardrobe tool default.'},
}
for _outfit_flag, _outfit_default in (
    ('manageWardrobe', True), ('setupOutfit', True), ('unpackPrefab', False),
    ('worldPositionStays', True), ('saveScene', False), ('addMenuToggle', True),
    ('setObjectsDefaultOff', True), ('subMenuOverflow', True),
):
    _ADD_OUTFIT_PROPERTIES[_outfit_flag] = {
        'default': _outfit_default,
        'description': 'Optional boolean. Existing conversion accepts numbers and strings true/false, 1/0, yes/no, y/n, on/off; null or unrecognized values use the default.',
    }
_ADD_OUTFIT_PROPERTIES['writeDefaults'] = _WARDROBE_WRITE_DEFAULTS
_ADD_OUTFIT_PROPERTIES['manageWardrobe']['description'] += ' True requires an existing strict scan. False installs/setup only, without wardrobe scanning, creation or binding; use for the first outfit before the separate approved add_wardrobe_outfit primitive.'
for _outfit_alias, _outfit_canonical in {
    'avatar_path': 'avatarPath', 'asset_path': 'assetPath', 'query': 'assetQuery', 'asset_query': 'assetQuery',
    'type_name': 'typeName', 'parent_path': 'parentPath', 'outfit_name': 'outfitName', 'name': 'outfitName',
    'parameter_name': 'parameterName', 'wardrobe_parameter': 'parameterName', 'wardrobeParameter': 'parameterName',
    'unpack_mode': 'unpackMode', 'off_object_paths': 'offObjectPaths', 'sub_menu_name': 'subMenuName', 'clip_output_dir': 'clipOutputDir',
    'manage_wardrobe': 'manageWardrobe', 'setup_outfit': 'setupOutfit', 'unpack_prefab': 'unpackPrefab',
    'world_position_stays': 'worldPositionStays', 'save_scene': 'saveScene', 'add_menu_toggle': 'addMenuToggle',
    'set_objects_default_off': 'setObjectsDefaultOff', 'sub_menu_overflow': 'subMenuOverflow', 'write_defaults': 'writeDefaults',
}.items():
    _ADD_OUTFIT_PROPERTIES[_outfit_alias] = {**_ADD_OUTFIT_PROPERTIES[_outfit_canonical], 'description': 'Existing alias of ' + _outfit_canonical + '. ' + _ADD_OUTFIT_PROPERTIES[_outfit_canonical].get('description', '')}
EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS['vrcforge_add_outfit'] = {
    'type': 'object', 'additionalProperties': True, 'properties': _ADD_OUTFIT_PROPERTIES,
    'allOf': [
        {'anyOf': [{'required': ['avatarPath']}, {'required': ['avatar_path']}]},
        {'anyOf': [{'required': [key]} for key in ('assetPath', 'asset_path', 'guid', 'assetQuery', 'asset_query', 'query')]},
    ],
}

from unity_editor_extension_tools import EDITOR_MENU_SCHEMA
EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_execute_unity_editor_menu"] = EDITOR_MENU_SCHEMA

from unity_editor_extension_tools import DIAGNOSTIC_FIX_SCHEMA
EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_apply_diagnostic_fix"] = DIAGNOSTIC_FIX_SCHEMA
