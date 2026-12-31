from __future__ import annotations
from backend.context import prompt as legacy_prompt
from backend.tools import scoped_catalog

from copy import deepcopy
from types import SimpleNamespace
from agent_tool_result_contract import normalize_agent_tool_result

from backend.host import composition
from backend.tools.catalog import EXTERNAL_AGENT_INTERNAL_TOOLS
from unity_tool_schema_projection import (
    canonical_unity_read_tool_input_schema,
    canonical_unity_write_tool_input_schema,
)
from backend.tools.schemas import bounded_planner_tool_schema, validate_planner_tool_arguments
from profiled_tool_registry import CapabilityProfile, ToolSet
from tests.planner_schema_assertions import assert_internal_write_schema

from internal_tool_blocks import (
    CANONICAL_TOOL_BLOCKS,
    CANONICAL_TOOL_LEAVES,
    CONVERSATION_TOOL_NAMES,
    INTERNAL_LOADABLE_TOOL_BLOCKS,
    build_internal_tool_block_tree,
    canonical_tool_owner,
    internal_tool_block_for_name,
    normalize_internal_tool_blocks,
    resolve_internal_tool_block_selector,
)


def test_canonical_parent_blocks_are_routing_only_and_never_loadable() -> None:
    for parent in CANONICAL_TOOL_BLOCKS:
        assert parent not in INTERNAL_LOADABLE_TOOL_BLOCKS
        assert resolve_internal_tool_block_selector(parent) == ""
        assert parent not in normalize_internal_tool_blocks([parent])


def test_canonical_leaf_core_and_legacy_aliases_remain_loadable() -> None:
    for leaf in CANONICAL_TOOL_LEAVES:
        assert leaf in INTERNAL_LOADABLE_TOOL_BLOCKS
        assert resolve_internal_tool_block_selector(leaf) == leaf
        assert leaf in normalize_internal_tool_blocks([leaf])
    assert resolve_internal_tool_block_selector("core") == "core"
    assert resolve_internal_tool_block_selector("avatar") == "avatar_structure/hierarchy_components"
    assert resolve_internal_tool_block_selector("materials") == "appearance/materials_shaders"


def test_dashboard_parent_load_browses_direct_children_without_touching_session_state(monkeypatch) -> None:
    calls = []

    def sentinel(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("routing-only parent reached runtime session state")

    monkeypatch.setattr(
        type(composition.AGENT_GATEWAY.runtime_sessions),
        "load_internal_tool_block_selected",
        sentinel,
    )
    for parent in CANONICAL_TOOL_BLOCKS:
        result = composition.INTERNAL_TOOL_BLOCKS.load(
            {"sessionId": "internal-block-regression", "block": parent, "tools": []}
        )
        assert result["ok"] is True
        assert result.get("status") != "loaded"
        normalized = normalize_agent_tool_result(
            result, fallback_summary="load_internal_tool_block", write=False
        )
        assert normalized["status"] == "ok"
        expected_children = [f"{parent}/{leaf}" for leaf in CANONICAL_TOOL_BLOCKS[parent]["children"]]
        assert [child["name"] for child in result["blocks"]] == expected_children
        for child in result["blocks"]:
            assert child["description"]
            assert not child.get("children")
            assert isinstance(child.get("toolNames"), list)
            assert all(isinstance(name, str) and name for name in child["toolNames"])
            assert child["expandArguments"] == {"block": child["name"], "tools": []}
    assert calls == []


def test_dashboard_empty_load_browses_roots_without_loading(monkeypatch) -> None:
    def forbidden(*args, **kwargs):
        raise AssertionError("root browsing must not change loaded tools")
    monkeypatch.setattr(type(composition.AGENT_GATEWAY.runtime_sessions),
                        "load_internal_tool_block_selected", forbidden)
    result = composition.INTERNAL_TOOL_BLOCKS.load({"tools": []})
    assert result["ok"] is True
    assert result.get("status") != "loaded"
    assert [entry["name"] for entry in result["blocks"]] == list(CANONICAL_TOOL_BLOCKS)
    for entry in result["blocks"]:
        assert entry["description"]
        assert entry["expandArguments"] == {"block": entry["name"], "tools": []}
        assert not entry.get("children")
        assert not entry.get("toolNames")


def test_dashboard_leaf_load_still_mutates_only_requested_session() -> None:
    state = composition.AGENT_GATEWAY.runtime_sessions
    session = "single-entry-leaf-regression"
    state.discard_session(session)
    try:
        result = composition.INTERNAL_TOOL_BLOCKS.load({
            "sessionId": session, "block": "research/web_research", "exposureLayer": "execution", "tools": ["web_fetch", "web_search"],
        })
        assert result["ok"] is True
        assert result["status"] == "loaded"
        assert state.internal_tool_blocks(session) == frozenset({"core", "research/web_research"})
        assert state.internal_tool_selections(session) == {"research/web_research": ["web_fetch", "web_search"]}
    finally:
        state.discard_session(session)


def test_dashboard_unknown_load_remains_rejected_without_state_mutation(monkeypatch) -> None:
    def forbidden(*args, **kwargs):
        raise AssertionError("invalid selection must not mutate load state")
    monkeypatch.setattr(type(composition.AGENT_GATEWAY.runtime_sessions),
                        "load_internal_tool_block_selected", forbidden)
    for selector in ("not-a-category", "research/not-a-leaf", "research/web_research/extra"):
        result = composition.INTERNAL_TOOL_BLOCKS.load({"sessionId": "invalid-load", "block": selector, "tools": []})
        assert result["ok"] is False
        assert result["status"] == "failed"
        assert result["errorCode"] == "internal_tool_block_selector_invalid"
        assert result["mutationStarted"] is False


def test_internal_index_tree_is_independent_and_unity_is_nested() -> None:
    leaves = [
        {"name": "vrcforge_read_text_file", "block": "files", "mode": "read"},
        {"name": "vrcforge_get_compile_errors", "block": "unity/diagnostics", "mode": "read"},
        *({"name": name, "block": "project_environment/conversations", "mode": "read"}
          for name in sorted(CONVERSATION_TOOL_NAMES)),
    ]
    root = build_internal_tool_block_tree(loaded_blocks={"core"}, leaves=leaves)

    assert root["schema"] == "vrcforge.internal_tool_blocks.v1"
    assert [node["name"] for node in root["tree"]["children"]] == [
        "avatar_structure", "appearance", "behavior", "project_environment",
        "diagnostics_build", "research",
    ]
    assert all("tools" not in node for node in root["tree"]["children"])
    directory = {item["name"]: item for item in root["blocks"]}
    files = next(child for child in directory["project_environment"]["children"] if child["name"] == "project_environment/files")
    assert files["toolNames"] == ["vrcforge_read_text_file"]
    assert files["loadCall"] == {
        "skill_tool": "load_internal_tool_block",
        "skill_params": {"block": "project_environment/files", "tools": ["vrcforge_read_text_file"]},
    }
    conversations = next(
        child for child in directory["project_environment"]["children"]
        if child["name"] == "project_environment/conversations"
    )
    assert set(conversations["toolNames"]) == CONVERSATION_TOOL_NAMES
    assert any("vrcforge_get_compile_errors" in child["toolNames"] for child in directory["diagnostics_build"]["children"])
    assert "inputSchema" not in str(root)

    assert resolve_internal_tool_block_selector("project_environment/files") == "project_environment/files"
    assert resolve_internal_tool_block_selector("files") == "project_environment/files"
    assert resolve_internal_tool_block_selector("research/web_research") == "research/web_research"


def test_legacy_unity_block_projection_keeps_the_external_owner() -> None:
    cases = (
        ("project", "unity/project", "project_environment/assets_packages"),
        ("diagnostics", "unity/diagnostics", "diagnostics_build/compile_logs"),
        ("checkpoint", "unity/checkpoint", "diagnostics_build/checkpoints_history"),
    )
    for canonical, legacy, expected in cases:
        name = "vrcforge_core_upgrade_status"
        assert canonical_tool_owner(canonical, name) == expected
        assert canonical_tool_owner(legacy, name) == expected

        projected = build_internal_tool_block_tree(
            loaded_blocks={expected},
            leaves=[{"name": name, "block": legacy, "mode": "read"}],
        )
        owner = next(
            child for branch in projected["blocks"] for child in branch["children"]
            if child["name"] == expected
        )
        assert owner["toolNames"] == [name]


def test_planning_exposes_core_status_but_not_core_installer() -> None:
    planning = composition.create_runtime_planner_catalog().read("planning")
    visible = {tool.runtime_name: tool for tool in planning.visible_tools}
    routable = {tool.runtime_name: tool for tool in planning.routable_tools}

    assert "vrcforge_core_upgrade_status" in visible
    assert visible["vrcforge_core_upgrade_status"].write is False
    assert visible["vrcforge_core_upgrade_status"].block == "project_environment/assets_packages"
    assert "vrcforge_install_unity_core" not in visible
    assert routable["vrcforge_install_unity_core"].write is True


def test_vpm_search_is_read_only_and_accepts_a_display_name_before_package_id_is_known() -> None:
    catalog = composition.create_runtime_planner_catalog()
    for layer in ("planning", "execution"):
        visible = {tool.name: tool for tool in catalog.read(layer).visible_tools}
        search = visible["unity_package_search"]
        assert search.block == "project_environment/assets_packages"
        assert search.write is False
        external = {
            tool["name"]: tool for tool in composition.AGENT_GATEWAY.build_external_mcp_tools(
                layer, tool_blocks=["project"]
            )
        }["vrcforge_package_search"]
        assert external["write"] is False
        for schema in (search.input_schema, external["inputSchema"]):
            assert validate_planner_tool_arguments(schema, {"query": "Gesture Manager"})["ok"]
            assert not validate_planner_tool_arguments(schema, {})["ok"]
            assert not validate_planner_tool_arguments(schema, {"query": "   "})["ok"]


def test_visual_artifact_routing_does_not_misclassify_expression_trigger_as_behavior() -> None:
    appearance = CANONICAL_TOOL_BLOCKS["appearance"]["routing"]
    behavior = CANONICAL_TOOL_BLOCKS["behavior"]["routing"]
    face = CANONICAL_TOOL_LEAVES["behavior/face_eye_lipsync"]["routing"]
    renderers = CANONICAL_TOOL_LEAVES["appearance/renderers"]["routing"]
    materials = CANONICAL_TOOL_LEAVES["appearance/materials_shaders"]["routing"]

    assert "expression triggers" in " ".join(appearance["useWhen"])
    assert "route those to Appearance" in " ".join(behavior["doNotUse"])
    assert "solid-red" in " ".join(face["doNotUse"])
    assert "wrong material assignment" in " ".join(renderers["useWhen"])
    assert "solid red" in " ".join(materials["useWhen"])


def test_root_routing_strings_are_serialized_as_single_entries() -> None:
    from internal_tool_blocks import canonical_tool_block_description

    for block_id, spec in CANONICAL_TOOL_BLOCKS.items():
        routing = spec["routing"]
        assert isinstance(routing["doNotUse"], tuple)
        assert len(routing["doNotUse"]) == 1
        description = canonical_tool_block_description(block_id)
        assert "m / a / t / e / r" not in description


def test_internal_blocks_classify_general_tools_without_exposing_them_externally() -> None:
    assert internal_tool_block_for_name("vrcforge_read_text_file", "general") == "core"
    assert internal_tool_block_for_name("vrcforge_web_search", "general") == "research/web_research"
    assert internal_tool_block_for_name("vrcforge_agent_desktop_action", "core") == "core"
    assert internal_tool_block_for_name("vrcforge_execute_shell", "core") == "project_environment/shell"
    assert internal_tool_block_for_name("vrcforge_health", "unity") == "diagnostics_build/compile_logs"
    assert internal_tool_block_for_name("vrcforge_capture_screenshot", "unity") == "diagnostics_build/validation_performance"
    assert internal_tool_block_for_name("vrcforge_request_apply", "unity") == "diagnostics_build/compile_logs"
    assert (
        internal_tool_block_for_name("vrcforge_scan_vrcfury", "unity")
        == "behavior/interaction_generated_systems"
    )
    assert (
        internal_tool_block_for_name("vrcforge_scan_modular_avatar", "unity")
        == "behavior/interaction_generated_systems"
    )
    assert (
        internal_tool_block_for_name("vrcforge_gesture_manager_status", "unity")
        == "behavior/interaction_generated_systems"
    )
    assert (
        internal_tool_block_for_name("vrcforge_gesture_manager_enter_play_mode", "unity")
        == "behavior/interaction_generated_systems"
    )
    assert (
        internal_tool_block_for_name("vrcforge_gesture_manager_set_parameter", "unity")
        == "behavior/interaction_generated_systems"
    )
    assert internal_tool_block_for_name("vrcforge_install_vpm_package", "unity") == "project_environment/assets_packages"
    assert all(
        internal_tool_block_for_name(name, "general") == "project_environment/conversations"
        for name in CONVERSATION_TOOL_NAMES
    )
    assert CONVERSATION_TOOL_NAMES <= EXTERNAL_AGENT_INTERNAL_TOOLS
    assert CONVERSATION_TOOL_NAMES <= set(composition.AGENT_GATEWAY._tools)


def test_path_to_skill_creator_is_lazy_shared_and_reuses_controller_owners() -> None:
    gateway = composition.AGENT_GATEWAY
    preview_name = "vrcforge_preview_path_to_skill"
    write_name = "vrcforge_write_path_to_skill"

    preview = gateway._tools[preview_name]
    writer = gateway._write_handlers[write_name]
    assert preview.handler.__self__ is composition.SKILL_PACKAGES.path_preview
    assert writer.handler.__self__ is composition.SKILL_PACKAGES.path_write
    assert writer.risk_level == "medium"
    assert writer.pre_write_checkpoint_required is True
    assert internal_tool_block_for_name(preview_name, "general") == "project_environment/files"
    assert internal_tool_block_for_name(write_name, "general") == "project_environment/files"
    assert "when to use:" in preview.description.casefold()
    assert "when not to use:" in preview.description.casefold()
    assert "when to use:" in writer.description.casefold()
    assert "when not to use:" in writer.description.casefold()
    preview_result = preview.handler(
        {
            "summary": {
                "status": "passed",
                "workflow": "internal_creator_probe",
                "steps": ["inspect", "verify"],
            },
            "packageId": "community.path-to-skill.internal-probe",
        }
    )
    assert preview_result["ok"] is True
    assert preview_result["dryRun"] is True
    assert preview_result["manifest"]["id"] == "community.path-to-skill.internal-probe"

    planning = composition.create_runtime_planner_catalog().read("planning")
    execution = composition.create_runtime_planner_catalog().read("execution")
    planning_by_runtime = {tool.runtime_name: tool for tool in planning.visible_tools}
    execution_by_runtime = {tool.runtime_name: tool for tool in execution.visible_tools}
    planning_routable = {tool.runtime_name: tool for tool in planning.routable_tools}
    assert planning_by_runtime[preview_name].block == "project_environment/files"
    preview_schema = gateway.external_catalog.shared_agent_tool_descriptor(
        preview_name,
        write=False,
    )["inputSchema"]
    assert planning_by_runtime[preview_name].input_schema == bounded_planner_tool_schema(preview_schema)
    assert write_name not in planning_by_runtime
    assert planning_routable[write_name].write is True
    assert execution_by_runtime[write_name].block == "project_environment/files"
    write_schema = gateway.external_catalog.shared_agent_tool_descriptor(
        write_name,
        write=True,
    )["inputSchema"]
    assert execution_by_runtime[write_name].input_schema == bounded_planner_tool_schema(write_schema)
    assert validate_planner_tool_arguments(
        execution_by_runtime[write_name].input_schema,
        {"summary": {"status": "passed", "steps": ["inspect"]}},
    )["ok"] is False
    assert validate_planner_tool_arguments(
        execution_by_runtime[write_name].input_schema,
        {
            "summary": {"status": "passed", "steps": ["inspect"]},
            "exportVsk": True,
            "confirmExport": False,
        },
    )["ok"] is False

    external_planning = {
        item["name"]
        for item in gateway.build_external_mcp_tools("planning", tool_blocks=["skills/vsk"])
    }
    external_execution = {
        item["name"]
        for item in gateway.build_external_mcp_tools("execution", tool_blocks=["skills/vsk"])
    }
    assert preview_name in external_planning
    assert write_name not in external_planning
    assert {preview_name, write_name} <= external_execution


def test_vsk_creator_and_package_tools_share_internal_files_route() -> None:
    catalog = composition.create_runtime_planner_catalog()
    planning = {tool.runtime_name: tool for tool in catalog.read("planning").visible_tools}
    execution = {tool.runtime_name: tool for tool in catalog.read("execution").visible_tools}

    assert planning["vrcforge_preview_path_to_skill"].block == "project_environment/files"
    assert execution["vrcforge_write_path_to_skill"].block == "project_environment/files"
    assert planning["vrcforge_preflight_skill_package"].block == "project_environment/files"
    assert planning["vrcforge_compare_skill_versions"].block == "project_environment/files"
    assert execution["vrcforge_create_installed_skill"].block == "project_environment/files"
    for name in (
        "vrcforge_import_skill_package",
        "vrcforge_save_personal_skill_fusion",
        "vrcforge_rollback_personal_skill_version",
        "vrcforge_export_skill_package",
        "vrcforge_set_skill_package_enabled",
    ):
        assert execution[name].block == "project_environment/files"
        assert "When to use:" in execution[name].description
        assert "When NOT to use:" in execution[name].description

    external = {
        item["name"]: item
        for item in composition.AGENT_GATEWAY.build_external_mcp_tools(
            "execution", tool_blocks=["skills/vsk"]
        )
    }
    assert {
        "vrcforge_import_skill_package", "vrcforge_save_personal_skill_fusion",
        "vrcforge_rollback_personal_skill_version", "vrcforge_export_skill_package",
    } <= set(external)
    assert all(external[name]["_meta"]["toolBlock"] == "skills/vsk" for name in (
        "vrcforge_import_skill_package", "vrcforge_save_personal_skill_fusion",
        "vrcforge_rollback_personal_skill_version", "vrcforge_export_skill_package",
    ))
    assert all(
        external[name]["description"] == execution[name].description
        for name in (
            "vrcforge_import_skill_package", "vrcforge_save_personal_skill_fusion",
            "vrcforge_rollback_personal_skill_version", "vrcforge_export_skill_package",
        )
    )
    external_creator = composition.AGENT_GATEWAY.build_external_mcp_tools(
        "execution", tool_blocks=["skills/installed"]
    )
    creator = next(item for item in external_creator if item["name"] == "vrcforge_create_installed_skill")
    assert creator["description"] == execution["vrcforge_create_installed_skill"].description


def test_shared_unity_facades_reuse_external_blocks_and_schemas_inside() -> None:
    projection = lambda name: SimpleNamespace(
        model_name=name,
        internal_name=name,
        capabilities=(),
        tool_set=SimpleNamespace(value="unity"),
    )

    for tool in composition.AGENT_GATEWAY._tools.values():
        external_block = composition.AGENT_GATEWAY.external_catalog.external_mcp_tool_block_for_name(
            tool.name,
            write=False,
        )
        if not external_block:
            continue
        internal = scoped_catalog.planner_tool(composition.AGENT_GATEWAY.external_catalog, tool, projection(tool.name))
        assert internal.block == canonical_tool_owner(f"unity/{external_block}", internal.name)
        canonical = composition.AGENT_GATEWAY.external_catalog.shared_agent_tool_descriptor(
            tool.name,
            write=False,
            block=external_block,
        )["inputSchema"]
        assert internal.input_schema == bounded_planner_tool_schema(canonical)

    for handler in composition.AGENT_GATEWAY._write_handlers.values():
        external_block = composition.AGENT_GATEWAY.external_catalog.external_mcp_tool_block_for_name(
            handler.name,
            write=True,
        )
        if not external_block:
            continue
        internal = scoped_catalog.planner_write_tool(composition.AGENT_GATEWAY.external_catalog,
            handler,
            projection(handler.name),
        )
        assert internal.block == canonical_tool_owner(f"unity/{external_block}", internal.name)
        canonical = composition.AGENT_GATEWAY.external_catalog.shared_agent_tool_descriptor(
            handler.name,
            write=True,
            block=external_block,
        )["inputSchema"]
        assert_internal_write_schema(internal.input_schema, canonical, approved_execution=handler.requires_approved_execution_context)


def test_external_block_projection_accepts_catalog_config_snapshot(monkeypatch) -> None:
    gateway = composition.AGENT_GATEWAY
    config = gateway.external_config.ensure_config()
    tool_name = next(iter(gateway._tools))

    monkeypatch.setattr(
        gateway.external_config,
        "ensure_config",
        lambda: (_ for _ in ()).throw(AssertionError("catalog snapshot should avoid another config read")),
    )
    gateway.external_catalog.external_mcp_tool_block_for_name(
        tool_name,
        write=False,
        config=config,
    )


def test_five_atomic_facades_are_registered_for_both_internal_and_external_execution() -> None:
    expected = {
        "vrcforge_atomic_reference_rename",
        "vrcforge_set_constraint_sources",
        "vrcforge_save_scene_object_as_prefab",
        "vrcforge_set_material_shader",
        "vrcforge_build_parameter_bit_packed_clone",
    }
    registered = composition.AGENT_GATEWAY.approval_transactions.registered_write_target_names()
    assert expected <= registered
    assert all(
        composition.AGENT_GATEWAY.external_catalog.external_mcp_tool_block_for_name(name, write=True)
        for name in expected
    )


def test_all_shared_unity_atoms_keep_internal_external_contract_parity() -> None:
    gateway = composition.AGENT_GATEWAY
    external_catalog = {
        item["name"]: item
        for item in gateway.build_external_mcp_tools("execution", tool_blocks=["*"])
    }
    fresh_registry = scoped_catalog.build_runtime_profiled_tool_registry(*composition.AGENT_GATEWAY.external_catalog.registered_definitions())
    projections = {
        item.internal_name: item
        for item in fresh_registry.project(
            CapabilityProfile.UNITY_PROJECT
        )
        if item.tool_set is ToolSet.UNITY
    }
    external_reads = {
        name: tool
        for name, tool in gateway._tools.items()
        if scoped_catalog.runtime_tool_set(name) is ToolSet.UNITY
        if gateway.external_catalog.external_mcp_tool_block_for_name(name, write=False)
    }
    external_writes = {
        name: handler
        for name, handler in gateway._write_handlers.items()
        if scoped_catalog.runtime_tool_set(name) is ToolSet.UNITY
        if name not in gateway._tools
        and gateway.external_catalog.external_mcp_tool_block_for_name(name, write=True)
    }

    # VPM installation is an external sealed backend wrapper, not a Unity Core
    # atom. Every actual shared Unity atom must exist in both model surfaces.
    external_only = {"vrcforge_install_vpm_package"}
    assert set(external_reads) <= set(projections)
    assert set(external_writes) - set(projections) == external_only
    shared_names = set(external_reads) | (set(external_writes) - external_only)
    assert shared_names <= set(projections)
    assert all(
        not gateway.external_catalog.external_mcp_tool_block_for_name(name, write=False)
        and not gateway.external_catalog.external_mcp_tool_block_for_name(name, write=True)
        for name in set(projections) - shared_names
    )

    for name, tool in external_reads.items():
        projection = projections[name]
        internal = scoped_catalog.planner_tool(composition.AGENT_GATEWAY.external_catalog, tool, projection)
        assert getattr(projection.handler, "__func__", projection.handler) is getattr(tool.handler, "__func__", tool.handler)
        assert getattr(projection.handler, "__self__", None) is getattr(tool.handler, "__self__", None)
        assert internal.name.startswith("unity_")
        assert internal.runtime_name == name
        assert internal.block == canonical_tool_owner(
            "unity/" + gateway.external_catalog.external_mcp_tool_block_for_name(name, write=False), internal.name
        )
        canonical = gateway.external_catalog.shared_agent_tool_descriptor(name, write=False)["inputSchema"]
        assert internal.input_schema == bounded_planner_tool_schema(canonical)
        assert "definitionDigest" not in external_catalog[name]
        assert internal.description == external_catalog[name]["description"]
        assert external_catalog[name]["canonicalName"]
        assert "When to use:" in internal.description
        assert "When NOT to use:" in internal.description
        assert "Negative example:" in internal.description

    for name, handler in external_writes.items():
        if name in external_only:
            continue
        projection = projections[name]
        internal = scoped_catalog.planner_write_tool(composition.AGENT_GATEWAY.external_catalog, handler, projection)
        assert projection.handler is handler.handler
        assert internal.name.startswith("unity_")
        assert internal.runtime_name == name
        assert internal.block == canonical_tool_owner(
            "unity/" + gateway.external_catalog.external_mcp_tool_block_for_name(name, write=True), internal.name
        )
        canonical = gateway.external_catalog.shared_agent_tool_descriptor(name, write=True)["inputSchema"]
        assert_internal_write_schema(internal.input_schema, canonical, approved_execution=handler.requires_approved_execution_context)
        assert "definitionDigest" not in external_catalog[name]
        assert internal.description == external_catalog[name]["description"]
        assert external_catalog[name]["canonicalName"]
        assert external_catalog[name]["_meta"]["permission"] == "Write"

    wrapper_schema = gateway.external_catalog.shared_agent_tool_descriptor(
        "vrcforge_install_vpm_package",
        write=True,
    )["inputSchema"]
    external_wrapper = external_catalog["vrcforge_install_vpm_package"]["inputSchema"]
    assert wrapper_schema["anyOf"] == external_wrapper["anyOf"] == [
        {"required": ["packageId"]}, {"required": ["package_id"]}
    ]
    assert set(wrapper_schema.get("required", [])) <= set(external_wrapper.get("required", []))
    assert "projectPath" in external_wrapper["properties"]
    assert "projectPath" not in external_wrapper.get("required", [])


def test_internal_shared_facades_reject_inputs_the_external_contract_rejects() -> None:
    projection = lambda name: SimpleNamespace(
        model_name=name,
        internal_name=name,
        capabilities=(),
        tool_set=SimpleNamespace(value="unity"),
    )
    handlers = composition.AGENT_GATEWAY._write_handlers
    constraint = scoped_catalog.planner_write_tool(composition.AGENT_GATEWAY.external_catalog,
        handlers["vrcforge_set_constraint_sources"],
        projection("vrcforge_set_constraint_sources"),
    )
    rename = scoped_catalog.planner_write_tool(composition.AGENT_GATEWAY.external_catalog,
        handlers["vrcforge_atomic_reference_rename"],
        projection("vrcforge_atomic_reference_rename"),
    )

    assert validate_planner_tool_arguments(
        constraint.input_schema,
        {
            "projectPath": "P",
            "scenePath": "Assets/A.unity",
            "gameObjectPath": "Avatar/Constraint",
            "constraintKind": "parent",
            "componentIndex": 0,
            "sources": [{"wrong": 1}],
        },
    )["ok"] is False
    assert validate_planner_tool_arguments(
        rename.input_schema,
        {
            "projectPath": "P",
            "operationKind": "game_object",
            "scenePath": "Assets/A.unity",
            "avatarPath": "Avatar",
        },
    )["ok"] is False


def test_internal_schema_preserves_patterns_and_fx_delete_parameter_branch() -> None:
    job_schema = bounded_planner_tool_schema(
        canonical_unity_read_tool_input_schema("vrcforge_get_build_test_status")
    )
    assert job_schema["properties"]["jobId"]["pattern"] == "^[0-9a-fA-F]{32}$"
    assert validate_planner_tool_arguments(
        job_schema,
        {"projectPath": "P", "jobId": "not-a-job-id"},
    )["ok"] is False

    canonical = canonical_unity_write_tool_input_schema("vrcforge_manage_fx_animator")
    internal = bounded_planner_tool_schema(canonical)
    assert "projectPath" in internal["properties"] and "executionTarget" not in internal["properties"]
    internal_without_checkpoint_choice = deepcopy(internal)
    checkpoint_choice = internal_without_checkpoint_choice["properties"].pop("checkpointChoice")
    preview = bounded_planner_tool_schema(
        canonical_unity_read_tool_input_schema("vrcforge_preview_manage_fx_animator")
    )
    assert internal_without_checkpoint_choice == preview
    assert checkpoint_choice["type"] == "object"
    assert checkpoint_choice["required"] == ["mode", "quote"]
    assert checkpoint_choice["properties"]["mode"]["enum"] == ["skip", "require"]
    assert checkpoint_choice["properties"]["quote"]["minLength"] == 1
    assert checkpoint_choice["additionalProperties"] is False
    assert validate_planner_tool_arguments(
        checkpoint_choice, {"mode": "skip", "quote": "User explicitly requested it"}
    )["ok"] is True
    assert validate_planner_tool_arguments(
        checkpoint_choice, {"mode": "skip"}
    )["ok"] is False
    assert validate_planner_tool_arguments(
        internal,
        {"projectPath": "P", "action": "delete_parameter"},
    )["ok"] is False
    assert validate_planner_tool_arguments(
        internal,
        {
            "projectPath": "P",
            "action": "delete_parameter",
            "parameterName": "Unused",
        },
    )["ok"] is True


def test_skill_evolution_schema_reaches_internal_planner_with_all_source_identity_fields() -> None:
    compare = bounded_planner_tool_schema(
        canonical_unity_read_tool_input_schema("vrcforge_compare_skill_versions")
    )
    assert set(compare["required"]) == {"userSkillName"}
    assert set(compare["properties"]) == {"packageId", "baseVersion", "userSkillName"}
    fusion = bounded_planner_tool_schema(
        canonical_unity_write_tool_input_schema("vrcforge_save_personal_skill_fusion")
    )
    assert {"userSkillName", "userModifiedDigest", "captureMode", "sourceSkillName"} <= set(fusion["properties"])
    assert fusion["properties"]["captureMode"]["enum"] == ["task"]
    rollback = bounded_planner_tool_schema(
        canonical_unity_write_tool_input_schema("vrcforge_rollback_personal_skill_version")
    )
    assert rollback["required"] == ["skillId", "packageVersion", "outputPath"]
    assert "allowDowngrade" not in rollback["properties"]


def test_registered_loaded_block_exposes_every_advertised_tool_schema():
    planner = composition.AGENT_GATEWAY.turns._runtime_planner
    catalog = planner._catalog.read("planning", project_context_active=True)
    leaves = scoped_catalog.internal_tool_block_leaves(composition.AGENT_GATEWAY.turns.runtime_planner.catalog_view.read("planning", project_context_active=True))
    tree = build_internal_tool_block_tree(loaded_blocks=["core"], leaves=leaves)
    for branch in tree["blocks"]:
        for leaf in branch["children"]:
            if not leaf["toolNames"]:
                continue
            prompt = legacy_prompt.build_llm_plan_prompt(planner.projection, "Inspect only", [], observe={"skillPolicy": {"name": "schema-coverage-fixture"}}, exposure_layer="planning", project_context_active=True, internal_tool_blocks=[leaf["name"]])
            for name in leaf["toolNames"]:
                tool = next(t for t in catalog.visible_tools if t.name == name)
                if not tool.requires_user_activation:
                    assert f"- {tool.preview_for or name} " in prompt, (leaf["name"], name, tool.block)
    status = next(t for t in catalog.visible_tools if t.name == "unity_status")
    prompt = legacy_prompt.build_llm_plan_prompt(planner.projection, "Inspect only", [], exposure_layer="planning", project_context_active=True, internal_tool_blocks=[status.block])
    status_line = next(line for line in prompt.splitlines() if line.startswith("- unity_status "))
    assert "schema=" in status_line


def test_cross_block_selection_loads_authoritative_owner() -> None:
    result = composition.INTERNAL_TOOL_BLOCKS.load({
        "sessionId": "cross-block-owner-regression",
        "block": "behavior/parameters_menus_layers",
        "tools": ["unity_scan_avatar_items"],
        "exposureLayer": "execution",
        "projectContextActive": True,
    })

    assert result["ok"] and result["block"] == "avatar_structure/hierarchy_components"
    assert result["selectedTools"] == ["unity_scan_avatar_items"]


def test_planning_selection_of_hidden_write_requires_execution_mode() -> None:
    result = composition.INTERNAL_TOOL_BLOCKS.load({
        "sessionId": "planning-hidden-write-regression",
        "block": "project_environment/files",
        "tools": ["set_skill_package_enabled"],
        "exposureLayer": "planning",
        "projectContextActive": True,
    })

    assert result["ok"] is False
    assert result["status"] == "failed"
    assert result["errorCode"] == "execution_mode_required"
    assert result["expectedBlock"] == "project_environment/files"
    assert result["requiredExposureLayer"] == "execution"
    assert result["mutationStarted"] is False
    assert result["commitState"] == "not_started"
    assert any("enter_execution" in action for action in result["nextActions"])

    inventory = composition.INTERNAL_TOOL_BLOCKS.load({
        "sessionId": "planning-package-inventory-regression",
        "block": "project_environment/assets_packages",
        "tools": ["list_skill_packages"],
        "exposureLayer": "planning",
        "projectContextActive": True,
    })
    assert inventory["ok"] is True
    assert inventory["status"] == "loaded"
    assert inventory["block"] == "project_environment/assets_packages"
    assert inventory["selectedTools"] == ["list_skill_packages"]


def test_diagnostic_description_does_not_route_to_hidden_discovery_entry():
    planner = composition.AGENT_GATEWAY.turns._runtime_planner
    catalog = planner._catalog.read("execution", project_context_active=True)
    tool = next(t for t in catalog.visible_tools if t.runtime_name == "vrcforge_unity_tools")
    assert "load_internal_tool_block" in tool.description
    assert "list_internal_tool_blocks" not in tool.description


def test_legacy_navigation_uses_same_loader_for_browsing_and_loading():
    planner = composition.AGENT_GATEWAY.turns._runtime_planner
    prompt = legacy_prompt.build_llm_plan_prompt(planner.projection, "Inspect only", [], exposure_layer="execution", project_context_active=True, internal_tool_blocks=["core"])
    assert "再用独立的工具块加载工具" not in prompt
    loader = next(line for line in prompt.splitlines() if line.startswith("- load_internal_tool_block "))
    assert "browse root" in loader and "allTools" in loader and "load" in loader
