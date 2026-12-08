from __future__ import annotations

from backend.unity import write_contract
from backend.host import composition
from unity_write_input_schemas import EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS
from unity_tool_schema_projection import (
    canonical_unity_read_tool_input_schema,
    canonical_unity_write_tool_input_schema,
)
from avatar_composition_workflow_skills import (
    AVATAR_COMPOSITION_RUNTIME_CONTRACT_FIELDS,
    AVATAR_COMPOSITION_WORKFLOW_SKILL_NAMES,
    AVATAR_COMPOSITION_WORKFLOW_SKILLS,
)
from profiled_tool_registry import CapabilityProfile, ToolSet
from backend.tools.schemas import bounded_planner_tool_schema
from tests.planner_schema_assertions import assert_internal_write_schema
from tests.test_external_installed_skill_registry import isolated_installed_skill_gateway


EXPECTED_NAMES = (
    "face-tracking-installation",
    "avatar-head-swap",
    "face-tracking-four-piece-merge",
    "original-avatar-part-extraction",
    "avatar-head-swap-face-tracked",
    "avatar-head-swap-gesture-only",
    "source-avatar-part-transplant",
)


def test_composition_workflows_are_compact_vrcforge_skills() -> None:
    assert AVATAR_COMPOSITION_WORKFLOW_SKILL_NAMES == EXPECTED_NAMES
    for skill in AVATAR_COMPOSITION_WORKFLOW_SKILLS:
        assert skill["category"] == "avatar-composition"
        assert skill["permissionMode"] == "approval_required"
        assert skill["problemBreakdown"]
        assert skill["steps"]
        assert skill["acceptance"]
        assert skill["pitfalls"]
        assert "checkpoint" in skill["backupRestore"].lower()
        assert "separately approved" in skill["backupRestore"].lower()
        assert skill["allowedTools"] == list(dict.fromkeys(skill["allowedTools"]))
        assert all(name.startswith("vrcforge_") for name in skill["allowedTools"])
        assert not {
            "vrcforge_agent_message",
            "vrcforge_apply_approved",
            "vrcforge_ask_user",
            "vrcforge_request_apply",
        }.intersection(skill["allowedTools"])


def test_ordinary_face_tracking_installation_is_separate_from_head_transplant() -> None:
    by_name = {skill["name"]: skill for skill in AVATAR_COMPOSITION_WORKFLOW_SKILLS}
    ordinary = by_name["face-tracking-installation"]
    head = by_name["avatar-head-swap"]
    assert ordinary["entrypointTool"] == "vrcforge_list_directory"
    assert "vrcforge_read_text_file" in ordinary["allowedTools"]
    assert "vrcforge_find_files" in ordinary["allowedTools"]
    assert {"vrcforge_preview_unpack_prefab", "vrcforge_unpack_prefab"} <= set(ordinary["allowedTools"])
    assert "full head replacement" in ordinary["whenNotToUse"]
    assert "face-tracking-four-piece-merge" in ordinary["whenNotToUse"]
    assert "ordinary face-tracking installation" in head["whenNotToUse"]
    assert "vrcforge_gesture_manager_enter_play_mode" not in ordinary["allowedTools"]


def test_composition_workflows_are_valid_internal_skills_and_share_only_external_unity_tools() -> None:
    internal_manifest = composition.AGENT_GATEWAY.build_manifest("execution")
    internal_skills = {
        skill["name"]: skill for skill in internal_manifest["skills"]
        if skill["name"] in EXPECTED_NAMES
    }
    assert set(internal_skills) == set(EXPECTED_NAMES)
    assert all(skill["available"] for skill in internal_skills.values())
    assert all(skill["validation"] == {"status": "ok", "reasons": []} for skill in internal_skills.values())

    external_names = {
        tool["name"]
        for tool in composition.AGENT_GATEWAY.build_external_mcp_tools(
            "execution", tool_blocks=["*"]
        )
    }
    for skill in AVATAR_COMPOSITION_WORKFLOW_SKILLS:
        assert set(skill["allowedTools"]).issubset(external_names)


def test_composition_workflow_definitions_project_unchanged_into_internal_agent_skills() -> None:
    internal_manifest = composition.AGENT_GATEWAY.build_manifest("execution")
    internal_by_name = {
        skill["name"]: skill for skill in internal_manifest["skills"]
        if skill["name"] in EXPECTED_NAMES
    }
    projected_fields = (
        "name",
        "title",
        "description",
        "category",
        "permissionMode",
        "whenToUse",
        "inputs",
        "outputs",
        "sideEffects",
        "backupRestore",
        "allowedTools",
        "entrypointTool",
        "instructions",
    )

    assert set(internal_by_name) == set(EXPECTED_NAMES)
    for source in AVATAR_COMPOSITION_WORKFLOW_SKILLS:
        internal = internal_by_name[source["name"]]
        assert {
            field: internal[field] for field in projected_fields
        } == {
            field: source[field] for field in projected_fields
        }

        for field in AVATAR_COMPOSITION_RUNTIME_CONTRACT_FIELDS:
            if field in source:
                assert internal[field] == source[field]


def test_builtin_composition_runtime_payload_keeps_structured_contracts(tmp_path, monkeypatch) -> None:
    by_name = {
        skill["name"]: skill for skill in AVATAR_COMPOSITION_WORKFLOW_SKILLS
    }

    executor = composition.AGENT_GATEWAY.runtime_skills
    with isolated_installed_skill_gateway(tmp_path):
        monkeypatch.setattr(
            type(executor), "_execute_skill_entrypoint",
            lambda *args, **kwargs: {"status": "executed"},
        )
        payloads = {name: executor.execute(name, {}, "test")["result"] for name in EXPECTED_NAMES}

    for name, payload in payloads.items():
        source = by_name[name]
        for condition in source["acceptance"]:
            assert condition in payload["instructions"], name
        assert source["pitfalls"][-1] in payload["instructions"], name
        if name in {"face-tracking-installation", "face-tracking-four-piece-merge", "original-avatar-part-extraction"}:
            assert {"transplantModes", "skinningContract", "dynamicAcceptance", "communityAvatarModificationContract"}.isdisjoint(payload), name
        for field in AVATAR_COMPOSITION_RUNTIME_CONTRACT_FIELDS:
            if field in source:
                assert payload[field] == source[field]

    part_payload = payloads["source-avatar-part-transplant"]
    assert part_payload["partRoutingContract"]
    assert part_payload["transplantModes"]
    assert part_payload["catEarDeformationDiagnosticsContract"]
    assert {"dynamicAcceptance", "geometryAlignmentContract", "rigAndShapeContract", "poseSweep"}.isdisjoint(part_payload)
    assert "headSwap" not in part_payload["communityAvatarModificationContract"]
    assert "sweep Rest/AFK/Upright" not in part_payload["instructions"]
    assert "neckRingCenter" not in str(part_payload)
    assert part_payload["skinningContract"]["requiredRoutes"] == ["same_skeleton_smr", "foreign_skeleton_smr"]
    assert "partRoutingContract" not in payloads["avatar-head-swap"]


def test_composition_workflow_atoms_have_internal_external_contract_parity() -> None:
    gateway = composition.AGENT_GATEWAY
    workflow_names = {
        tool_name
        for skill in AVATAR_COMPOSITION_WORKFLOW_SKILLS
        for tool_name in skill["allowedTools"]
    }
    external_by_name = {
        tool["name"]: tool
        for tool in gateway.build_external_mcp_tools("execution", tool_blocks=["*"])
    }
    internal_by_name = {
        tool.runtime_name: tool
        for tool in composition.create_runtime_planner_catalog().read(
            "execution", project_context_active=True
        ).routable_tools
    }
    projections = {
        projection.internal_name: projection
        for projection in composition._RUNTIME_PROFILED_TOOL_REGISTRY.project(
            CapabilityProfile.UNITY_PROJECT
        )
    }

    assert workflow_names <= set(external_by_name)
    assert workflow_names <= set(internal_by_name)
    assert workflow_names <= set(projections)

    schema_mismatches: list[str] = []
    for name in sorted(workflow_names):
        external = external_by_name[name]
        internal = internal_by_name[name]
        projection = projections[name]
        is_write = bool(external.get("write"))

        assert internal.runtime_name == name
        assert internal.write is is_write
        if projection.tool_set is ToolSet.UNITY:
            from internal_tool_blocks import canonical_tool_owner
            assert internal.block == canonical_tool_owner(f"unity/{external['_meta']['toolBlock']}", projection.model_name)

        if is_write:
            handler = gateway._write_handlers[name]
            canonical_schema = canonical_unity_write_tool_input_schema(name)
            assert name in write_contract.VRCFORGE_UNITY_MCP_BACKED_WRITE_TARGETS
            assert projection.handler is handler.handler
        else:
            tool = gateway._tools[name]
            canonical_schema = canonical_unity_read_tool_input_schema(name)
            assert projection.handler is tool.handler

        # Both model surfaces must be projections of one schema and one exact
        # handler. Handler identity also fixes the downstream Core atom and raw
        # result-normalization route instead of maintaining a second MCP path.
        shared = gateway.external_catalog.shared_agent_tool_descriptor(
            name, write=is_write, exposure_layer="execution"
        )
        external_schema = external["inputSchema"]
        shared_schema = shared["inputSchema"]
        project = shared_schema["properties"]["projectPath"]
        external_project = {
            **project, "type": "string", "minLength": 1,
            "description": " ".join(filter(None, (
                project.get("description"),
                "Supply the absolute project root on each external call. App project selection is unnecessary.",
            ))),
        }
        scoped_schema = {
            **shared_schema, "properties": {**shared_schema["properties"], "projectPath": external_project},
        }
        if "project_path" in shared_schema["properties"]:
            scoped_schema["allOf"] = [*shared_schema.get("allOf", []),
                {"anyOf": [{"required": ["projectPath"]}, {"required": ["project_path"]}]}]
        else:
            scoped_schema["required"] = list(dict.fromkeys([*shared_schema.get("required", []), "projectPath"]))
        assert external_schema == scoped_schema, name
        # The shared descriptor adds Prompt provenance to the atomic schema;
        # neither model surface may omit that envelope or alter atom fields.
        for field, field_schema in canonical_schema.get("properties", {}).items():
            assert shared_schema["properties"][field] == field_schema, (name, field)
        assert shared_schema.get("required", []) == canonical_schema.get("required", []), name
        assert external_schema["additionalProperties"] == canonical_schema["additionalProperties"], name
        assert "promptSkillProvenance" not in external_schema["properties"], name
        if is_write:
            assert_internal_write_schema(internal.input_schema, shared_schema, approved_execution=handler.requires_approved_execution_context)
        elif internal.input_schema != bounded_planner_tool_schema(shared_schema):
            schema_mismatches.append(name)

    assert schema_mismatches == []


def test_head_swap_branches_before_face_tracking_merge_and_removal_closes_references() -> None:
    by_name = {skill["name"]: skill for skill in AVATAR_COMPOSITION_WORKFLOW_SKILLS}
    head = by_name["avatar-head-swap"]
    assert "Detect face tracking first" in head["problemBreakdown"][0]
    assert any("face-tracking-four-piece-merge" in step["goal"] for step in head["steps"])
    neck_step = next(step["goal"] for step in head["steps"] if "cameraEvidence" in step["goal"])
    assert "GM Play Mode" in neck_step
    assert "Front (0,0,0)" in neck_step
    assert "hide hair/collar" in neck_step
    assert "Side Left (0,+90,0)" in neck_step
    assert "Side Right (0,-90,0)" in neck_step
    assert "Back (0,180,0)" in neck_step
    assert "true Bottom (-90,0,0)" in neck_step
    assert "full shoulder-neck visible" in neck_step
    neck_acceptance = " ".join(head["acceptance"])
    assert "open rim" in neck_acceptance
    assert "hollow/internal geometry" in neck_acceptance
    assert "backface" in neck_acceptance
    assert "overlap" in neck_acceptance
    assert "Back or Bottom is a hard failure" in neck_acceptance
    assert "Build & Test cannot override visible geometry" in neck_acceptance
    neck_pitfalls = " ".join(head["pitfalls"])
    assert "receipts prove requests, pixels prove geometry" in neck_pitfalls
    assert "unnamed capture can echo 0/0/0 without setting the view" in neck_pitfalls

    capture_angle_enum = EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS[
        "vrcforge_capture_screenshot"
    ]["properties"]["angle"]["enum"]
    assert "back" in capture_angle_enum
    assert "bottom" in capture_angle_enum

    face = by_name["face-tracking-four-piece-merge"]
    assert "Mesh, FX, Parameters, and Menu" in face["problemBreakdown"][0]
    assert "gesture" in face["acceptance"][1].lower()
    assert "body" in face["acceptance"][2].lower()

    removal = by_name["original-avatar-part-extraction"]
    assert removal["entrypointTool"] == "vrcforge_scan_inbound_reference_closure"
    assert "vrcforge_inspect_skinned_mesh_bone_usage" in removal["allowedTools"]
    assert "PB root" in removal["acceptance"][1]


def test_head_swap_has_two_executable_branches_and_generic_part_transplant() -> None:
    by_name = {skill["name"]: skill for skill in AVATAR_COMPOSITION_WORKFLOW_SKILLS}

    dispatcher = by_name["avatar-head-swap"]
    dispatcher_text = " ".join(dispatcher["problemBreakdown"] + [
        step["goal"] for step in dispatcher["steps"]
    ])
    assert "avatar-head-swap-face-tracked" in dispatcher_text
    assert "avatar-head-swap-gesture-only" in dispatcher_text

    face_tracked = by_name["avatar-head-swap-face-tracked"]
    assert "face tracking" in face_tracked["whenToUse"].lower()
    assert "Mesh, FX, Parameters, and Menu" in " ".join(face_tracked["problemBreakdown"])
    assert {
        "vrcforge_manage_expression_parameters",
        "vrcforge_manage_expression_menu",
        "vrcforge_manage_fx_animator",
        "vrcforge_write_avatar_descriptor",
    }.issubset(face_tracked["allowedTools"])
    assert "gesture fallback" in " ".join(face_tracked["acceptance"]).lower()

    gesture_only = by_name["avatar-head-swap-gesture-only"]
    assert "without face tracking" in gesture_only["whenToUse"].lower()
    assert "vrcforge_manage_fx_animator" in gesture_only["allowedTools"]
    assert "vrcforge_manage_expression_parameters" not in gesture_only["allowedTools"]
    gesture_acceptance = " ".join(gesture_only["acceptance"]).lower()
    assert "left/right hand gestures" in gesture_acceptance
    assert "no face-tracking asset" in gesture_acceptance

    transplant = by_name["source-avatar-part-transplant"]
    assert transplant["entrypointTool"] == "vrcforge_scan_inbound_reference_closure"
    assert {
        "vrcforge_scan_inbound_reference_closure",
        "vrcforge_inspect_skinned_mesh_bone_usage",
        "vrcforge_preview_scene_object_duplicate",
        "vrcforge_duplicate_scene_object",
        "vrcforge_reparent_gameobject",
        "vrcforge_set_property",
        "vrcforge_preview_atomic_reference_rename",
        "vrcforge_atomic_reference_rename",
    }.issubset(transplant["allowedTools"])
    transplant_acceptance = " ".join(transplant["acceptance"]).lower()
    assert "source avatar remains unchanged" in transplant_acceptance
    assert "one target hierarchy" in transplant_acceptance
    assert "physbone" in transplant_acceptance
    assert "actual attachment" in transplant_acceptance and "motion or controls the part consumes" in transplant_acceptance


def test_face_installation_and_head_swap_runtime_acceptance_are_task_scoped() -> None:
    by_name = {skill["name"]: skill for skill in AVATAR_COMPOSITION_WORKFLOW_SKILLS}

    face = by_name["face-tracking-four-piece-merge"]
    assert face["taskScope"] == "face_tracking_installation_and_serialized_configuration"
    assert face["runtimeAcceptance"] == {
        "separateFromInstallation": True,
        "selection": "user_task",
        "requiredForThisSkill": False,
        "entry": "face_tracking_play_runtime_acceptance",
    }
    assert any(
        step.get("phase") == "serialized_install_configuration_readback"
        and step.get("runtimeRequired") is False
        for step in face["steps"]
    )
    face_runtime = next(
        step for step in face["steps"] if step.get("phase") == "face_tracking_play_runtime_acceptance"
    )
    assert face_runtime["runtimeRequired"] is False
    assert "Optionally" in face_runtime["goal"]

    head = by_name["avatar-head-swap-face-tracked"]
    assert head["taskScope"] == "complete_head_transplant_with_face_tracking"
    assert head["runtimeAcceptance"]["requiredForThisSkill"] is True
    assert any(
        step.get("phase") == "serialized_install_configuration_readback"
        for step in head["steps"]
    )
    head_runtime = next(
        step
        for step in head["steps"]
        if step.get("phase") == "head_swap_play_runtime_and_visual_acceptance"
    )
    assert head_runtime["runtimeRequired"] is True
    assert "Bottom" in head_runtime["goal"]


def test_head_workflows_require_active_renderer_consumer_and_face_contract_closure() -> None:
    by_name = {skill["name"]: skill for skill in AVATAR_COMPOSITION_WORKFLOW_SKILLS}
    for name in (
        "avatar-head-swap",
        "avatar-head-swap-face-tracked",
        "avatar-head-swap-gesture-only",
    ):
        contract = by_name[name]["headRendererConsumerClosureContract"]
        assert contract["requiredBeforeOldHeadRemoval"] is True
        assert {
            "descriptorVisemeSkinnedMesh",
            "descriptorLipSync",
            "allExpectedVisemeBindings",
            "allExpectedExpressionBindings",
            "allExpectedGestureBindings",
        } <= set(contract["activeRenderer"]["requiredTargets"])
        assert contract["inactiveOrDonorRenderer"] == {
            "mayRemainDescriptorTarget": False,
            "mayRemainSoleAnimatorTarget": False,
            "maySatisfyExpectedBindingOnlyOnInactivePath": False,
        }
        assert contract["failure"]["ready"] is False

    face = by_name["avatar-head-swap-face-tracked"]
    closure = face["headRendererConsumerClosureContract"]["faceTrackedBranch"]
    assert {
        "activeRendererBlendShapes",
        "fxControllerBindings",
        "expressionParameters",
        "expressionsMenu",
        "descriptorReferences",
    } == set(closure["requiredClosure"])
    assert closure["everyParameterAndMenuControlMustReachControllerAndActiveRendererConsumer"] is True
    assert closure["everyExpectedControllerBlendShapeMustExistOnActiveRenderer"] is True
    assert closure["inactiveOrDonorOnlyConsumerCount"] == 0
    face_text = " ".join(
        [*face["problemBreakdown"], *(step["goal"] for step in face["steps"]), *face["acceptance"]]
    )
    assert "Descriptor.VisemeSkinnedMesh" in face_text
    assert "inactive/donor" in face_text
    assert "Parameters, and Menu" in face_text


def test_community_avatar_rules_are_explicit_without_weakening_install_sway_contract() -> None:
    by_name = {skill["name"]: skill for skill in AVATAR_COMPOSITION_WORKFLOW_SKILLS}
    head = by_name["avatar-head-swap"]["communityAvatarModificationContract"]
    part = by_name["source-avatar-part-transplant"]["communityAvatarModificationContract"]

    for contract in (head, part):
        if contract is head:
            assert "overrides generic matrix/bindpose/neck-ring diagnostic gates" in contract["precedence"]
        assert contract["matrixPolicy"]["default"] == "prohibited"
        assert contract["matrixPolicy"]["requiresSeparateExplicitUserAuthorization"] is True
        assert contract["matrixPolicy"]["neverCountsTowardVisualAcceptance"] is True
        assert contract["visibleCandidateTimebox"] == {
            "minutesPerStep": 20,
            "onNoVisibleCandidate": "stop_report_current_state_with_screenshot_and_ask_for_direction",
            "mustNot": "continue_exploring_after_timebox",
        }
        assert contract["visualAcceptance"]["normalViewingDistanceMeters"] == [1.0, 2.0]

    head_route = head["headSwap"]
    assert head_route["classification"] == "full_head_transplant_not_rigid_or_independent_accessory_or_clothing_part_route"
    assert "does_not_authorize_setup_outfit_for_rigid_or_independent_accessories" in head_route["mergeArmatureScope"]
    assert head_route["method"] == "unity_first_modular_avatar_merge_armature_replace_object_and_layered_neck_seam_resolution"
    assert {
        "ma_setup_outfit_then_merge_armature",
        "ma_replace_object_head_body_reference_to_target_body_path",
        "preserve_user_selected_body_material_and_texture",
        "match_shader_probe_anchor_and_shadow_lighting",
        "identify_exact_visible_head_renderer_material_slot_and_neck_uv_region",
        "reconfigure_eye_bone_lipsync_visemes_eyelids_and_viewpoint",
    } <= set(head_route["steps"])
    assert head_route["visualAcceptance"]["poses"] == ["Rest", "AFK"]
    assert head_route["capabilityBoundary"]["maReplaceObject"] == "manual_or_capability_gap_when_no_exact_atom"
    assert "verified_head_mesh_overlap" in head_route["legacyConcealmentRequiresExplicitUserChoice"]
    assert head_route["capabilityBoundary"]["localTextureAuthoring"] == "external_manual_or_capability_gap_when_no_exact_atom"

    assert part["rigidAccessory"]["visualAcceptanceMinimumViews"] == 2
    assert part["independentPhysBoneAccessory"]["classification"] == "accessory_not_head_swap"
    assert "uniform_size_fit_on_installContainer_only" in part["independentPhysBoneAccessory"]["steps"]
    assert "keep_swayChainRoot_and_descendant_bones_rest_scale_one" in part["independentPhysBoneAccessory"]["steps"]
    assert "ma_setup_outfit" in part["clothing"]["compatible"]
    assert "external_mochi_fitter" in part["clothing"]["nonCompatiblePreferred"]
    for skill in (by_name["avatar-head-swap"], by_name["source-avatar-part-transplant"]):
        assert "separate explicit user authorization" in skill["skinningContract"]["communityRouteOverride"]
        if skill is by_name["source-avatar-part-transplant"]:
            assert "geometryAlignmentContract" not in skill
            continue
        assert "direct Unity head fitting" in skill["geometryAlignmentContract"]["communityHeadRouteOverride"]
        assert "explicit user acceptance" in skill["geometryAlignmentContract"]["communityHeadRouteOverride"]
        assert "separately explicitly authorized" in skill["rigAndShapeContract"]["communityRouteOverride"]
        assert "requires separate explicit authorization" in skill["singleSlotRemapContract"]["communityRouteOverride"]


def test_unity_first_head_seam_preserves_current_body_and_fails_closed_for_uv_authoring() -> None:
    skills = {skill["name"]: skill for skill in AVATAR_COMPOSITION_WORKFLOW_SKILLS}
    for name in ("avatar-head-swap", "avatar-head-swap-face-tracked", "avatar-head-swap-gesture-only"):
        contract = skills[name]["neckSeamResolutionContract"]
        assert contract["defaultRoute"] == "unity_first_modular_avatar_head_swap"
        assert contract["classifyInOrder"] == [
            "visible_geometry", "pose_dependent_weights", "lighting_and_shader",
            "renderer_slot_ownership", "localized_head_texture",
        ]
        assert "the user's actual currently assigned" in contract["bodyBaseline"]["source"]
        assert {"material_asset", "main_texture", "masks", "body_details"} <= set(
            contract["bodyBaseline"]["mustPreserve"]
        )
        assert contract["localizedTexture"]["authoringAtomAvailable"] is False
        assert contract["localizedTexture"]["onMissingAuthoringAtom"] == {
            "capabilityGap": True,
            "ready": False,
            "failureCause": "seam_authoring_atom_unavailable",
            "nextAction": "user_owned_external_texture_authoring_then_approved_unity_texture_assignment",
        }
        assert {"mouth", "nose", "eyes", "heterochromia", "alpha"} <= set(
            contract["localizedTexture"]["protect"]
        )

    assert "materials" in skills["avatar-head-swap"]["toolBlocks"]
    assert {
        "vrcforge_scan_materials", "vrcforge_plan_shader_tuning",
        "vrcforge_preview_material_texture_assignment", "vrcforge_set_material_texture",
    } <= set(skills["avatar-head-swap"]["allowedTools"])


def test_workflow_evidence_language_distinguishes_proof_plans_and_commits() -> None:
    by_name = {skill["name"]: skill for skill in AVATAR_COMPOSITION_WORKFLOW_SKILLS}
    for skill in AVATAR_COMPOSITION_WORKFLOW_SKILLS:
        workflow_text = " ".join(
            [*skill["problemBreakdown"], *skill["acceptance"], *skill["pitfalls"]]
        )
        assert "proposal/timeout is not commit proof" in workflow_text
        assert "mutationStarted" in workflow_text
        assert "committed" in workflow_text
        assert "sceneSaved" in workflow_text
        assert "persistedReadback" in workflow_text
        assert "per-target readback" in workflow_text
        assert "success=true/status=ok does not imply domain ready=true" in workflow_text
        assert "blockingReasons" in workflow_text
        assert "failureLayer/failurePhase/failureCause" in workflow_text
        assert "rootCause/causeChain" in workflow_text
        assert "observed/expected/delta" in workflow_text
        assert "commitState" in workflow_text
        assert "unknown commit blocks retry" in workflow_text
        assert "missing cause blocks diagnosis" in workflow_text

    face_tracked = by_name["avatar-head-swap-face-tracked"]
    face_text = " ".join(
        [*face_tracked["problemBreakdown"], *face_tracked["acceptance"], *face_tracked["pitfalls"]]
    )
    assert "Unity/GM proven" in face_text
    assert "earlier neck acceptance was a false positive" in face_text
    assert "merged GM/Build state" in face_text
    assert "gesture fallback" in face_text.lower()

    gesture_only = by_name["avatar-head-swap-gesture-only"]
    gesture_text = " ".join(
        [*gesture_only["problemBreakdown"], *gesture_only["acceptance"], *gesture_only["pitfalls"]]
    )
    assert "plan-derived/not yet E2E proven" in gesture_text
    assert "do not claim it is verified" in gesture_text


def test_part_transplant_copies_only_live_dependencies_and_requires_readback() -> None:
    transplant = next(
        skill
        for skill in AVATAR_COMPOSITION_WORKFLOW_SKILLS
        if skill["name"] == "source-avatar-part-transplant"
    )
    text = " ".join(
        [
            *transplant["problemBreakdown"],
            *(step["goal"] for step in transplant["steps"]),
            *transplant["acceptance"],
            *transplant["pitfalls"],
        ]
    )
    assert "non-zero bone usage" in text
    assert "minimal chain" in text
    assert "all bones slots" in text
    assert "world/local transform" in text
    assert "preserveWorldTransform receipt" in text
    assert "SMR bones/rootBone" in text
    assert "PB root/collider/probe" in text
    assert "closure complete" in text
    assert "non-truncated" in text
    assert "donor" in text
    assert "angles that show the fit" in text and "affected weighted area" in text


def test_head_workflows_reject_static_only_neck_bone_proof() -> None:
    by_name = {skill["name"]: skill for skill in AVATAR_COMPOSITION_WORKFLOW_SKILLS}
    for name in (
        "avatar-head-swap",
        "avatar-head-swap-face-tracked",
        "avatar-head-swap-gesture-only",
    ):
        text = " ".join(
            [
                *(step["goal"] for step in by_name[name]["steps"]),
                *by_name[name]["acceptance"],
                *by_name[name]["pitfalls"],
            ]
        )
        assert "Neck/Head inheritance" in text
        assert "neck-weighted bone target" in text
        assert "GM motion" in text
        assert "Side Left (0,+90,0)" in text
        assert "Side Right (0,-90,0)" in text
        assert "Bottom (-90,0,0)" in text


def test_56_sol_contract_preserves_routes_skinning_sweep_and_capability_gap() -> None:
    from avatar_composition_workflow_skills import (
        FAILURE_ETIOLOGY_FIELDS,
        POSE_SWEEP,
        TRANSPLANT_MODES,
    )

    assert {mode["id"] for mode in TRANSPLANT_MODES} == {
        "rigid", "same_skeleton_smr", "foreign_skeleton_smr",
        "independent_skeleton_physbone", "animator_menu",
    }
    assert set(POSE_SWEEP) >= {
        "Rest", "AFK", "Upright", "VelocityZ", "AngularY",
        "body-size-min", "body-size-max", "face-tracking-min", "face-tracking-max",
    }
    required = {"renderer.bones", "renderer.rootBone", "renderer.bindposes", "allUsedBonesResolved", "allUsedBindposesResolved", "noOutOfRangeWeights", "mixedChainClosure", "safeForWeightedRemap"}
    for skill in AVATAR_COMPOSITION_WORKFLOW_SKILLS:
        if skill["name"] not in {"avatar-head-swap", "avatar-head-swap-face-tracked", "avatar-head-swap-gesture-only", "source-avatar-part-transplant"}:
            continue
        assert required <= set(skill["skinningContract"]["required"])
        assert {"success", "status", "error", "failedStep", "diagnostics", "capabilityGap", "needsDccRerig"} <= set(skill["failureEtiologyFields"])
        assert set(FAILURE_ETIOLOGY_FIELDS) <= set(skill["failureEtiologyFields"])
        assert skill["capabilityGapContract"]["onMissing"] == "blocked_not_ready"
        if skill["name"] == "source-avatar-part-transplant":
            assert "rigAndShapeContract" not in skill
            continue
        assert len(skill["pitfallMatrix"]) >= 5
        assert set(skill["geometryAlignmentContract"]["required"]) >= {"neckRingCenter", "neckRingNormal", "neckRingRadius", "pivot", "boneRoll"}
        assert skill["geometryAlignmentContract"]["onUnreconciled"]["needsDccRerig"] is True
        assert set(skill["rigAndShapeContract"]["required"]) >= {"targetRestPose", "boneRollReadback", "localWeightTransfer", "blendShapeOrder", "arkitNames"}
        assert skill["physboneAbContract"]["isolation"][-1] == "readback_restoration"


def test_transplants_gate_rest_delta_single_slot_remap_and_cat_ear_physbone_isolation() -> None:
    for skill in AVATAR_COMPOSITION_WORKFLOW_SKILLS:
        if skill["name"] not in {"avatar-head-swap", "source-avatar-part-transplant"}:
            continue
        assert skill["singleSlotRemapContract"]["capability"] == "vrcforge_remap_skinned_mesh_bone"
        assert skill["singleSlotRemapContract"]["bulkRemap"] == "forbidden"
        assert skill["singleSlotRemapContract"]["onMissing"]["capabilityGap"] is True
        assert skill["singleSlotRemapContract"]["onMissing"]["ready"] is False
        gate = skill["singleSlotRemapContract"]["predictedMetricGate"]
        assert set(gate["required"]) == {"current", "target", "donorChainBaseline"}
        assert "materially closer" in gate["executeOnlyWhen"]
        text = skill["instructions"]
        assert "single-slot" in text
        assert "PhysBone A/B" not in text
        assert skill["physboneAbContract"]["isolation"][-1] == "readback_restoration"
        if skill["name"] == "avatar-head-swap":
            assert "Rest skinning delta" in text
            assert skill["dynamicAcceptance"]["unobstructed"] is True
            assert skill["dynamicAcceptance"]["orthogonalBasis"] is True
            assert skill["dynamicAcceptance"]["obliqueAuxiliaryViewsCountTowardsAcceptance"] is False
            assert skill["dynamicAcceptance"]["cameraEvidence"]
            assert skill["dynamicAcceptance"]["baselineContract"] == {
                "recordBeforePoseSweep": True,
                "readBackAfterEachPose": True,
                "restoreAfterSweep": True,
                "blockIfRestoreReadbackFails": True,
            }
        diagnostics = skill["catEarDeformationDiagnosticsContract"]
        assert diagnostics["tool"] == "vrcforge_inspect_skinned_mesh_deformation"
        assert diagnostics["diagnosticOnly"] is True
        assert diagnostics["requiresSeparateExplicitUserAuthorization"] is True
        assert diagnostics["countsTowardVisualAcceptance"] is False
        assert diagnostics["perPose"] == ["Rest", "AFK", "HeadDown", "HeadTurnLeft", "HeadTurnRight"]
        assert diagnostics["sameCameraRestMotionPairs"] is True
        assert diagnostics["sameFramingRestAfkMultiViewPairs"] is True
        assert diagnostics["attachment"]["swayChainRoot"]["requireEveryDescendantBoneRestScaleOne"] is True
        assert {"ear_root_shifts_from_head", "ear_root_gap_or_seam_changes_size_between_poses"} <= set(diagnostics["failIf"])
        if skill["name"] == "source-avatar-part-transplant":
            cat_ear_text = " ".join(step["goal"] for step in skill["steps"])
            assert "PhysBone A/B isolation" not in cat_ear_text
        acceptance_text = " ".join(skill["acceptance"])
        assert "skin-matrix metrics" not in acceptance_text
        if skill["name"] == "source-avatar-part-transplant":
            assert "diagnostic-only" in acceptance_text


def test_part_transplant_routes_rigid_physbone_and_weighted_smr_without_cross_wiring() -> None:
    from avatar_composition_workflow_skills import TRANSPLANT_MODES

    part = next(
        skill for skill in AVATAR_COMPOSITION_WORKFLOW_SKILLS
        if skill["name"] == "source-avatar-part-transplant"
    )
    modes = {mode["id"]: mode for mode in TRANSPLANT_MODES}

    assert set(modes) == {
        "rigid", "same_skeleton_smr", "foreign_skeleton_smr",
        "independent_skeleton_physbone", "animator_menu",
    }
    assert {"setup_outfit", "merge_armature"} <= set(modes["rigid"]["forbidden"])
    assert "MA Bone Proxy" in " ".join(modes["rigid"]["steps"])
    assert "local TRS" in " ".join(modes["rigid"]["steps"])
    assert "clothing or close-fitting weighted accessory" in modes["same_skeleton_smr"]["when"]
    assert "clothing or close-fitting weighted accessory" in modes["foreign_skeleton_smr"]["when"]
    assert "armature merge" in " ".join(modes["same_skeleton_smr"]["steps"])
    assert "armature merge" in " ".join(modes["foreign_skeleton_smr"]["steps"])

    physbone = part["partRoutingContract"]["independentPhysBoneAccessory"]
    assert physbone["defaultRootScale"] == [1.0, 1.0, 1.0]
    assert physbone["skinningPolicy"].startswith("preserve_internal_mesh_to_sway_chain_binding")
    assert {"completeBoundedBoneChain", "physBoneRootTransform", "consumedColliderReferences", "rendererUsedBoneClosure", "visibleRestAndPerPoseMotionReadback"} <= set(physbone["required"])
    assert "uniform whole-prefab/installContainer scale" in physbone["unitySizeFit"]
    assert "deformationReadbackTool" not in physbone
    assert "stable_aabb_and_skin_matrix_metrics" not in physbone["acceptance"]
    assert {"setup_outfit", "merge_armature", "partial_chain_copy"} <= set(physbone["forbidden"])
    assert "armature merge" in part["partRoutingContract"]["weightedSmr"]["requiredOperation"]

    nodes = physbone["nodeContract"]
    assert set(nodes) == {"installContainer", "swayChainRoot"}
    assert nodes["installContainer"]["uniformLocalScaleAllowed"] is True
    assert nodes["swayChainRoot"]["mustBeDistinctFromInstallContainer"] is True
    assert nodes["swayChainRoot"]["localScale"] == [1.0, 1.0, 1.0]
    assert nodes["swayChainRoot"]["descendantBoneRestLocalScale"] == [1.0, 1.0, 1.0]
    assert nodes["swayChainRoot"]["requireEveryDescendantBoneRestScaleOne"] is True
    cat_attachment = physbone["attachmentTargetByClass"]["cat_ears"]
    assert cat_attachment == {
        "maBoneProxyTarget": "Head",
        "directMountEquivalent": "installContainer_parent_is_target_avatar_Head",
        "targetIsFixed": True,
    }
    closure = physbone["externalReferenceClosure"]
    assert {
        "physBoneRootTransform",
        "physBoneColliderReferences",
        "probeAnchorReferences",
        "constraintSourceReferences",
        "contactReferences",
        "allExternalObjectReferences",
    } <= set(closure["required"])
    assert closure["allowedRoots"] == ["copiedAccessoryBranch", "targetAvatarHierarchy"]
    assert closure["sourceAvatarReferencesRemaining"] == 0
    assert closure["unresolvedReferences"] == 0
    assert closure["scanMustBeCompleteAndNonTruncated"] is True

    diagnostics = part["catEarDeformationDiagnosticsContract"]
    attachment = diagnostics["attachment"]
    assert attachment["targetBone"] == "Head"
    assert attachment["maBoneProxyTarget"] == "Head"
    assert attachment["directMountEquivalent"] == "installContainer_parent_is_target_avatar_Head"
    assert attachment["installContainer"]["uniformLocalScaleAllowed"] is True
    assert attachment["rootLocalScaleMeaning"] == "swayChainRoot_rest_scale_not_installContainer_scale"
    assert attachment["swayChainRoot"] == {
        "mustBeDistinctFromInstallContainer": True,
        "localScale": [1.0, 1.0, 1.0],
        "descendantBoneRestLocalScale": [1.0, 1.0, 1.0],
        "requireEveryDescendantBoneRestScaleOne": True,
        "preserveInternalLocalTrs": True,
    }
    assert "descendantBoneRestLocalScales" in attachment["requiredReadback"]
    assert diagnostics["sameFramingRestAfkMultiViewPairs"] is True

    rigid = part["partRoutingContract"]["rigidAccessory"]
    assert "nodeContract" not in rigid
    assert "attachmentTargetByClass" not in part["partRoutingContract"]["weightedSmr"]
    assert rigid["attachment"] == ["direct_reparent", "ma_bone_proxy"]
    assert set(rigid["requiredReadback"]) == {
        "targetBoneOrProxyTarget", "localPosition", "localRotation", "localScale",
    }
    assert {"vrcforge_preview_add_modular_avatar_component", "vrcforge_add_modular_avatar_component"} <= set(part["allowedTools"])
    assert "vrcforge_inspect_skinned_mesh_deformation" in part["allowedTools"]
    assert "vrcforge_setup_outfit" in part["allowedTools"]
    remap_gate = next(step for step in part["steps"] if "Preview a single-slot remap" in step["goal"])
    assert remap_gate["conditionalRoutes"] == ["same_skeleton_smr", "foreign_skeleton_smr"]


def test_part_transplant_reports_external_preprocessing_and_atomic_step_causes() -> None:
    part = next(
        skill for skill in AVATAR_COMPOSITION_WORKFLOW_SKILLS
        if skill["name"] == "source-avatar-part-transplant"
    )

    preprocessing = part["externalPreprocessingContract"]
    assert preprocessing["moduleCreator"]["internalAtomicCapability"] is None
    assert preprocessing["moduleCreator"]["whenRequired"] == {
        "capabilityGap": True,
        "ready": False,
        "failureCause": "module_creator_export_atom_unavailable",
    }
    assert set(preprocessing["dccEscalationOnlyWhen"]) == {
        "mesh_shape_or_mesh_level_size_requires_editing",
        "close_fitting_part_retains_donor_body_specific_weights",
    }
    assert "physbone_root_or_collider_reference_rebind" in preprocessing["notDccReasons"]

    result_contract = part["atomicCompositionResultContract"]
    assert result_contract["stopOnFailedStep"] is True
    assert result_contract["failedStepRequiredOnFailure"] is True
    assert result_contract["surfaces"] == ["internal_agent_loop", "external_mcp_agent"]
    assert result_contract["surfaceParityRequired"] is True
    assert {"step", "tool", "result", "success", "status", "error", "failureCause", "rootCause", "causeChain", "failedStep", "diagnostics"} <= set(result_contract["preserveEachStep"])
    assert result_contract["preserveNestedResultUnchanged"] is True
    assert set(result_contract["failureDiagnosisRequired"]["required"]) == {"success", "status", "failedStep"}


def test_head_branches_and_part_share_diagnostic_result_parity_contract() -> None:
    names = {
        "avatar-head-swap", "avatar-head-swap-face-tracked",
        "avatar-head-swap-gesture-only", "source-avatar-part-transplant",
    }
    for skill in AVATAR_COMPOSITION_WORKFLOW_SKILLS:
        if skill["name"] not in names:
            continue
        result_contract = skill["atomicCompositionResultContract"]
        assert result_contract["surfaceParityRequired"] is True
        assert set(result_contract["surfaces"]) == {"internal_agent_loop", "external_mcp_agent"}
        assert {"success", "status", "error", "failureCause", "rootCause", "causeChain", "failedStep", "diagnostics"} <= set(result_contract["preserveEachStep"])
        assert "vrcforge_inspect_skinned_mesh_deformation" in skill["allowedTools"]
