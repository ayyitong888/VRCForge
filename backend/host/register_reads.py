from __future__ import annotations

from backend.host.register_scene_authoring import register_authoring_reads
from backend.host.register_world import register_world_reads
from backend.sessions import attachments
from backend.unity import editor as unity_editor, observation as unity_observation
from backend.workspace import (
    processes as workspace_processes,
    projects as workspace_projects,
)
from backend.workspace.connection import build_agent_connection_request


def register_installed_skill_reads(
    *,
    registry,
    external_installed_skill_registry,
    external_knowledge,
) -> None:
    registry.register_tool(
        "vrcforge_list_installed_skills",
        "When to use: discover enabled user-installed Skills through their lightweight names, titles, and descriptions before selecting one. When NOT to use: do not request full instructions, support-file content, builtin tools, or package import/export from the compact index.",
        "read/debug",
        external_installed_skill_registry.list_installed_skills,
        write=False,
    )
    registry.register_tool(
        "vrcforge_get_knowledge_context",
        "When to use: request an avatar reference, find installed guidance for a question or observed avatar, "
        "read a passage, or continue the topic with its contextId. "
        "When NOT to use: do not supply another topic's handle or use guidance as Unity state or approval. "
        "Negative example: opening a new outfit investigation does not resume a previous outfit's context.",
        "read/debug", external_knowledge.query, write=False, effect="session",
    )
    registry.register_tool(
        "vrcforge_read_installed_skill",
        "When to use: read one enabled installed Skill's instructions and declared support-file index, or read one exact declared support file when needed. When NOT to use: do not list all Skills, read arbitrary host files, invoke a Skill, or bypass approval for its tools.",
        "read/debug",
        external_installed_skill_registry.read_installed_skill,
        write=False,
    )


def register_workspace_reads(
    *,
    registry,
    build_full_health_payload,
    dashboard_logs,
    doctor_report_for_agent_sync,
    external_connectors,
    know_yourself_readiness,
    load_dashboard_settings,
    publish_project_selection_state,
    skill_packages,
    unity_status,
    wardrobe_outfit_workflows,
) -> None:
    register_authoring_reads(registry)
    register_world_reads(registry)
    registry.register_tool("vrcforge_external_agent_connectors", "Generate loopback MCP connector templates for external coding agents without exposing plaintext tokens.", "read/debug", external_connectors.connector_bundle_sync, write=False)
    registry.register_tool("vrcforge_list_skill_packages", "Inspect .vsk packages installed in VRCForge and their App-level enabled state, independently of Unity Core's compiled catalog.", "read/debug", skill_packages.list_skill_packages_sync, write=False)
    registry.register_tool(
        "vrcforge_compare_skill_versions",
        "When to use: use userSkillName to read the previous official text, the user's current Skill and the upgraded official text. The installed Skill records identify the versions. Explain the differences and proposed changes. A request to compare or recommend changes ends with that explanation. A direct request to save a specified fusion needs no repeated confirmation. When NOT to use: do not infer a missing version from lineage metadata or claim a three-way merge when any source text is unavailable. Negative example: a recorded baseVersion alone is not the previous official Skill body.",
        "read/debug",
        skill_packages.compare_skill_versions_sync,
        write=False,
    )
    registry.register_tool("vrcforge_preflight_skill_package", "When to use: inspect and verify one existing local .vsk Skill package before import. When NOT to use: do not treat preflight as proof that the package was installed. Negative example: use import, not preflight, when the requested outcome is an installed Skill.", "plan/preview", skill_packages.preflight_skill_package_sync, write=False)
    registry.register_tool(
        "vrcforge_preview_path_to_skill",
        "When to use: turn structured evidence from a completed workflow into a sanitized, portable Skill source preview before creating files. When NOT to use: do not use it to install an existing .vsk, write source files, or claim an export exists. Negative example: preflight an existing package instead of rebuilding it from a summary.",
        "plan/preview",
        skill_packages.path_preview.preview,
        write=False,
    )
    registry.register_tool("vrcforge_scan_project_index", "Scan and update the local project index, returning only structural file deltas and scanner-family hints.", "read/debug", workspace_projects.scan_project_index_sync, write=False, effect="write")
    registry.register_tool(
        "vrcforge_inspect_outfit_package",
        "When to use: inspect a UnityPackage, Booth ZIP/folder, or loose outfit folder, or continue its sourceRead with the exact archiveCursor. "
        "Inspect .unitypackage files, asset folders and images for clothing, furniture and scene assets. "
        "When NOT to use: do not read paid asset binary contents, apply an import, or page an already retained tool result with this source tool.",
        "read/debug",
        wardrobe_outfit_workflows.inspect_outfit_package,
        write=False,
    )
    registry.register_tool(
        "vrcforge_inspect_chat_attachment",
        "when-to-use: inspect an attachment uploaded to the current chat by its exact payloadHash. Read physical PDF pages with startPage/maxPages, optionally render low-text pages with renderScannedPages, and follow nextRequest. Also supports guarded archive listings, single-entry text via entryPath, and image header metadata. when-NOT-to-use: do not use for direct paths, URLs, attachments from other chats, or writing into Unity. Negative example: use web_fetch for a linked PDF URL.",
        "read/debug",
        attachments.inspect_chat_attachment_sync,
        write=False,
    )
    registry.register_tool("vrcforge_plan_outfit_import", "When to use: preview a supervised import for a UnityPackage, Booth folder, all files in a loose outfit folder, or one authorized PNG/JPG/JPEG path without writing Unity project files. Plan a .unitypackage, asset folder or image import for clothing, furniture or scene assets. Compare same-name candidates using authorized reads and ask only if still ambiguous. For a single avatar texture use its filename in avatarTexturePaths even with a source .meta. For loose PNG/JPG/JPEG files without source .meta that will be assigned to avatar materials, list their exact source-folder-relative names in avatarTexturePaths to preview mip streaming setup and readback. When NOT to use: do not choose a primary model from multiple standalone FBX files or treat a lone FBX file as a complete source folder. Negative example: do not list a UI icon or an existing Unity texture in avatarTexturePaths.", "plan/preview", wardrobe_outfit_workflows.plan_outfit_import, write=False)
    registry.register_tool("vrcforge_health", "Read VRCForge backend and component health.", "read/debug", lambda _params: build_full_health_payload(), write=False)
    registry.register_tool(
        "vrcforge_doctor_report",
        "When to use: read VRCForge Doctor for environment or connection problems in the runtime, providers, Unity bridge, packages, skills, checkpoints and session storage. "
        "For a disconnected Unity warning in the right sidebar, pass projectPath. The embedded Agent refreshes that project's "
        "unitySidebar. Read currentNotice even when collapsed and currentStatus only when panel=visible. "
        "Missing display evidence leaves the UI unverified. "
        "Report errors, warnings and unknown checks separately. Use a finding's jsonPointer with read_tool_result for its full check, cause and guidance when available. "
        "When NOT to use: do not use it to mutate files, inspect Unity scene hierarchy/assets, or run repairs. Negative example: a fixable check does not authorize a repair.",
        "read/debug",
        doctor_report_for_agent_sync,
        write=False,
    )
    registry.register_tool(
        "vrcforge_know_yourself",
        "When to use: optionally read one broad VRCForge readiness snapshot when a connection problem spans unknown provider, project, Core or Unity layers. When NOT to use: documentation-only questions, a failure already identified by narrower current evidence, mandatory preflight for ordinary Unity reads, or unrelated Internet/GitHub support. Negative example: do not run a broad snapshot again after exact project and missing-Core evidence already identify the required installation. A diagnostic report alone does not complete an authorized repair.",
        "read/debug",
        know_yourself_readiness.know_yourself_sync,
        write=False,
    )
    registry.register_tool(
        "vrcforge_unity_status",
        "Read Unity MCP bridge status.",
        "read/debug",
        lambda params: workspace_processes.agent_unity_status_sync(
            params, load_dashboard_settings(build_agent_connection_request(params)), unity_status,
            logs=dashboard_logs, publish_state=publish_project_selection_state,
        ),
        write=False,
    )
    registry.register_tool(
        "vrcforge_physics_query",
        "when-to-use: Query colliders in one loaded scene with raycast or overlapBox, signed layerMask and trigger policy. when-NOT-to-use: Do not infer player movement. Negative example: certify a doorway from one ray.",
        "read/debug",
        unity_editor.physics_query_sync,
        write=False,
    )
    registry.register_tool(
        "vrcforge_list_execution_targets",
        "When to use: List current Unity execution targets to inspect the exact identity of the running project, Scene, Avatar, object or component before binding. Use sceneSearch=true with scope=object or component for paged scene discovery by scenePath, parentGlobalObjectId, name or componentType. When NOT to use: Do not use hierarchy names as identity or treat candidates as write approval. Negative example: Choose one of two same-named Avatars without an exact GlobalObjectId.",
        "read/debug",
        unity_editor.list_execution_targets_sync,
        write=False,
    )
    registry.register_tool(
        "vrcforge_get_scene_view_display",
        "When to use: inspect active Unity Scene View shading and lighting when a preview looks wrong. When NOT to use: do not use to inspect Game View or diagnose a missing material asset. Negative example: do not infer the build's lighting from Scene View settings.",
        "read/debug",
        lambda params: unity_observation._scene_view_display_sync(params, "vrc_get_scene_view_display"),
        write=False,
    )
    registry.register_tool(
        "vrcforge_unity_tools",
        "When to use: diagnose which commands are registered in Unity Core. "
        "When NOT to use: discover Agent-callable tools or select a task tool; use load_internal_tool_block "
        "to browse and load them. Returned vrc_* names are Core diagnostics, not callable Agent names.",
        "read/debug",
        lambda params: unity_status.build_unity_tools_snapshot(
            load_dashboard_settings(build_agent_connection_request(params))
        ),
        write=False,
    )


def register_tool_registry(register_tool, build_tool_registry) -> None:
    register_tool("vrcforge_tool_registry", "List standardized VRCForge tool metadata for Desktop, MCP, and CLI surfaces.", "read/debug", build_tool_registry, write=False)
