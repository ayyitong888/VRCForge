from __future__ import annotations

from backend.application.turns import AppTurns
from backend.application.turn_completion import TurnCompletion
from backend.application.compaction import ManualCompaction
from backend.application.tool_blocks import InternalToolBlocks
from backend.application.mcp_selection import McpSelection
from backend.transport.http import turns as turn_routes, mcp_selection as selection_routes
from profiled_tool_registry import ProfiledToolRegistry
from backend.host import cli as host_cli, settings as host_settings
from backend.host import (
    register_controls,
    register_previews,
    register_reads,
    register_workflows,
    register_writes,
)
from backend.tools.general import register_general_tools
import asyncio
import copy
import json
import math
import os
import subprocess
import secrets
import shutil
import socket
import sys
import time
from collections import deque
from dataclasses import field
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from threading import Lock, RLock
from typing import Any

AGENT_MCP_STDIO_MODE = "--agent-mcp-stdio" in sys.argv

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from runtime_error_schema import runtime_error, runtime_error_from_exception
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import SecretStr, ValidationError, model_validator
from backend.common import atomic_io, redaction, values as backend_values
from backend.common.atomic_io import stable_hash
from backend.common.redaction import (
    _bounded_dashboard_cause,
    _bounded_dashboard_value,
    _redact_dashboard_text,
    _safe_transport_result,
    redact_background_goal_persistence,
)
from backend.common.values import (
    ensure_dict,
    ensure_dict_payload,
    ensure_list_payload,
    extract_json_block,
    McpResult,
    normalize_bool,
    normalize_path_string,
    normalize_string_list,
    public_runtime_payload,
    summarize_text,
    utc_now_iso,
)
from backend.external.config import roslyn_available
from backend.tools.contracts import AgentGatewayError

from backend.application import workspace as workspace_application
from backend.transport.http.workspace import build_bootstrap_router, build_health_router, build_workspace_router
from backend.application import capture as capture_application
from backend.application import protection as protection_application
from backend.application import supervised_writes
from backend.application import chats as chat_application
from backend.application import approvals as approvals_application
from backend.application import adjustments as adjustments_application
from backend.application import checkpoints as checkpoints_application
from backend.application import recoveries as recoveries_application
from backend.approval.recovery import RecoveryReadback, broadcast_agent_recoveries
from backend.application.cross_session import CrossSessionDelivery
from backend.application import handoff as handoff_application
from backend.application import questions as question_application, subagents as subagent_application
from backend.application import projects as projects_application
from backend.application import memory as memory_application, reflection as reflection_application
from backend.sessions import history as session_history
from backend.sessions import project_index
from backend.sessions import transcripts
from backend.transport.http import attachments as attachment_routes, chats as chat_routes
from backend.transport.http import approvals as approval_routes, checkpoints as checkpoint_routes
from backend.transport.http import recoveries as recovery_routes, adjustments as adjustment_routes
from backend.transport.http.memory import build_memory_routers, build_notes_router
from backend.transport.http.resources import build_resources_router
from backend.transport import auth as http_auth
from backend.transport.auth import (
    DashboardAuth,
    app_route_requires_auth,
    artifact_route_requires_auth,
    is_cors_preflight_request,
)
from backend.transport.errors import (
    http_error_detail,
    to_http_exception,
    with_supervised_write_http_errors,
    with_unity_http_errors,
)
from backend.transport.http.access import build_router as build_access_router
from backend.transport.http.connectors import build_app_connectors_router, build_connectors_router
from backend.transport.http.desktop import build_computer_use_grants_router, build_desktop_actions_router
from backend.application.external_agent import ExternalAgentConnections, ExternalAgentRequests
from backend.transport import mcp as mcp_transport
from backend.transport.http.external_agent import (
    build_external_catalog_router, build_external_logs_router, build_external_packages_router, build_external_tools_router,
)
from backend.unity import (
    animation as unity_animation,
    asset_previews as unity_asset_previews,
    build as unity_build,
    capture as unity_capture,
    editor as unity_editor,
    import_jobs as unity_import_jobs,
    inspection as unity_inspection,
    job_status as unity_job_status,
    observation as unity_observation,
    outfits as unity_outfits,
    optimization as unity_optimization,
    parameters as unity_parameters,
    protection as unity_protection,
    results as unity_results,
    scene as unity_scene,
    skinning as unity_skinning,
    shaders as unity_shaders,
    tuning as avatar_tuning,
    vision_audit,
    approved_writes as unity_approved_writes,
    backup as unity_backup,
    checkpoint_footprint as unity_checkpoint_footprint,
    checkpoint_io as unity_checkpoint_io,
)
from backend.transport.http import projects as project_routes, tuning as tuning_routes
from backend.unity.capture_angles import normalize_capture_angles
from backend.transport.http.optimization import build_optimization_router, build_validation_router
from backend.transport.http.outfits import build_outfits_router
from backend.transport.http.packages import build_packages_router
from backend.transport.http.wardrobe import build_wardrobe_http_router
from backend.transport.http.protection import build_protection_http_router
from backend.transport.http.shaders import build_shader_http_router
from backend.transport.http.vision import build_vision_http_router
from backend.transport.http.handoff import (
    build_handoff_action_router, build_handoff_fork_router, build_handoff_read_router, build_handoff_send_router,
)
from backend.transport.http.home import build_router as build_home_router
from backend.application.goals import BackgroundGoalActions
from backend.transport.http import goals as goal_routes
from backend.transport.http.progress import build_progress_router
from backend.transport.http import questions as question_routes
from backend.transport.http import subagents as subagent_routes
from backend.transport.http.runs import build_runs_http_routes
from dashboard_foundation import read_vrcforge_version
from bounded_process import BoundedProcessResult, run_bounded_process
from alcom_litedb_reader import read_alcom_litedb_projects
from backend.host import updates
from agent_command_safety import normalize_filesystem_path
from pdf_document_reader import read_pdf_path
from external_tool_result_contract import build_external_tool_error
from agent_unity_path_guard import UNITY_PROJECT_ACCESS
from backend.workspace import connection as workspace_connection, guard as workspace_guard
from backend.workspace.connection import build_agent_connection_request, build_agent_dashboard_request
from backend.context import observations as context_observations, resources as context_resources
from backend.tools import scoped_catalog
from agent_completion_verifier import UnityConsoleCompletionVerifier
from agent_harness_journey import RuntimeJourneyReceiptAuthority
from agent_visual_capture_evidence import ManagedVisualCaptureAuthority
from scene_capture_preview import publish_scene_capture_preview

from backend.workspace import processes as workspace_processes

from agent_gateway import (
    AgentGateway,
    canonical_unity_read_tool_input_schema,
    canonical_unity_write_tool_input_schema,
    RENDERER_MATERIAL_SLOT_PUBLIC_INPUT_SCHEMA,
    create_agent_mcp_app,
)
from external_installed_skill_registry import ExternalInstalledSkillRegistryService
import runtime_queue_port as runtime_queue_ports
from backend.approval import review as approval_review
from authoritative_unity_writes import (
    AuthoritativeUnityWriteError,
    authoritative_unity_write_has_strict_result,
    prepare_authoritative_unity_write,
    validate_authoritative_unity_write_result,
    validated_unity_write_receipt_fields,
)
from constraint_source_write import (
    TOOL_NAME as CONSTRAINT_SOURCE_TOOL,
    build_wrapper_arguments as build_constraint_source_wrapper_arguments,
)
from component_feature_write import (
    TOOL_NAME as COMPONENT_FEATURE_TOOL,
    build_wrapper_arguments as build_component_feature_wrapper_arguments,
)
from generated_asset_relocation import (
    TOOL_NAME as GENERATED_ASSET_RELOCATION_TOOL,
)
from unity_asset_move import (
    TOOL_NAME as ASSET_MOVE_CORE_TOOL,
    AssetMoveError,
    build_wrapper_arguments as build_asset_move_wrapper_arguments,
    prepare_asset_move_checkpoint,
)
from backend.host import lifecycle as host_lifecycle, server as host_server
from backend.workspace import readiness as workspace_readiness
from backend.application.system import request_owned_shutdown
from backend.transport.http.system import APP_INTERNAL_SHUTDOWN_PATH, build_router as build_system_router
from backend_owner_lease import BackendOwnerLease
from background_goal_delivery import (
    BackgroundGoalDeliveryCoordinator,
    GoalEventPort,
    GoalLifecyclePort,
    RuntimeExecutionPort,
)
from background_goal_runtime import (
    ProviderPreflightCache,
    RuntimeLaneBudget,
)
from chat_display_projection import pick, public_result, shell_summary

from material_shader_assignment import (
    TOOL_NAME as MATERIAL_SHADER_ASSIGNMENT_TOOL,
    build_wrapper_arguments as build_material_shader_wrapper_arguments,
)
from material_texture_assignment import (
    TOOL_NAME as MATERIAL_TEXTURE_ASSIGNMENT_TOOL,
    build_wrapper_arguments as build_material_texture_wrapper_arguments,
)
from material_variant_flatten import (
    TOOL_NAME as MATERIAL_VARIANT_FLATTEN_TOOL,
    build_wrapper_arguments as build_material_variant_flatten_wrapper_arguments,
)
from renderer_material_slot_assignment import (
    TOOL_NAME as RENDERER_MATERIAL_SLOT_TOOL,
    build_wrapper_arguments as build_renderer_material_slot_wrapper_arguments,
)
from atomic_reference_rename import (
    TOOL_NAME as ATOMIC_REFERENCE_RENAME_TOOL,
    build_wrapper_arguments as build_atomic_reference_rename_wrapper_arguments,
)
from parameter_bit_packing import (
    TOOL_NAME as PARAMETER_BIT_PACKING_TOOL,
    build_wrapper_arguments as build_parameter_bit_packing_wrapper_arguments,
)
from scene_object_copy import (
    PREFAB_TOOL_NAME as SAVE_SCENE_OBJECT_AS_PREFAB_TOOL,
    build_wrapper_arguments as build_scene_object_copy_wrapper_arguments,
)
from scene_asset_save import (
    TOOL_NAME as SAVE_NEW_SCENE_TOOL,
    build_wrapper_arguments as build_scene_asset_save_wrapper_arguments,
)
from scene_asset_save_current import (
    TOOL_NAME as SAVE_CURRENT_SCENE_TOOL,
    build_wrapper_arguments as build_current_scene_save_wrapper_arguments,
)
from stage1_atomic_writes import (
    SCENE_SAVE_TOOL,
    SCENE_TRANSITION_TOOL,
    TEXTURE_PATCH_TOOL,
    USER_ADJUSTMENT_HANDOFF_TOOL,
    build_wrapper_arguments as build_stage1_atomic_wrapper_arguments,
)
from texture_import_settings import (
    TOOL_NAME as TEXTURE_IMPORT_SETTINGS_TOOL,
    build_wrapper_arguments as build_texture_import_settings_wrapper_arguments,
)
from model_import_settings import (
    TOOL_NAME as MODEL_IMPORT_SETTINGS_TOOL,
    build_wrapper_arguments as build_model_import_settings_wrapper_arguments,
)
from project_asset_copy import (
    TOOL_NAME as PROJECT_ASSET_COPY_TOOL,
    build_wrapper_arguments as build_project_asset_copy_wrapper_arguments,
)
from scene_asset_duplicate import (
    TOOL_NAME as SCENE_ASSET_DUPLICATE_TOOL,
    build_wrapper_arguments as build_scene_asset_duplicate_wrapper_arguments,
)
from context_compaction import compact_context
from developer_options_guard import DeveloperOptionsGuard
from backend.application import settings as settings_workflow
from backend.transport.http.settings import build_settings_router
from backend.diagnostics import logs as dashboard_log_operations
from backend.application import diagnostics as diagnostic_workflow
from backend.diagnostics import doctor as doctor_checks, support as diagnostic_support
from backend.host import diagnostics as host_diagnostics
from backend.transport.http import diagnostics as diagnostic_routes
from backend.agent import events as runtime_events
from backend.notifications.events import RuntimeStatusPublisher, publish_sub_agent_task_status
from backend.transport.ws import DashboardEventBus, attach_ws
from diagnostic_logging import DiagnosticLogManager
from diagnostic_privacy import DiagnosticPrivacy
from doctor_readiness_report_service import DoctorReadinessReportPorts, DoctorReadinessReportService
from know_yourself_readiness_service import KnowYourselfReadinessPorts, KnowYourselfReadinessService
from model_provider_adapters import (
    normalize_provider_api_type,
    provider_model_descriptor,
    validate_provider_api_key,
)
from provider_runtime_adapters import ProviderRuntimeRequest
from prepared_unity_execution import (
    PREPARED_UNITY_EXECUTION_ARGUMENT_KEY,
    prepared_call,
    prepared_evidence,
)
from approved_unity_execution import current_approved_unity_execution
from prepared_file_imports import (
    capture_directory,
    capture_regular_file,
)
from prepared_archive_imports import (
    cleanup_owned_zip_materialization,
    execute_zip_member_materialization,
    prepare_zip_member_materialization,
)
from prepared_loose_outfit_import import execute_loose_outfit_import, prepare_loose_outfit_import
from prepared_shader_tuning_writes import (
    require_avatar_material_scope,
    require_shader_receipt_avatar,
    shader_scope_scan_arguments,
    SHADER_UNDO_LOCK,
    canonical_sha256 as shader_evidence_sha256,
    require_exact_evidence as require_exact_shader_evidence,
)
from prepared_file_imports import verify_directory, verify_regular_file
from unity_execution_plans_scene import (
    ASSET_SAVE_CORE_TOOL,
    build_save_asset_core_arguments,
    scene_object_selector_matches,
)
from backend.external.connectors import ExternalConnectors
from investigation_sources import collect_investigation_records
from memory_review_dashboard_adapter import (
    MEMORY_REVIEW_AUDIT_SCAN_MAX_BYTES,
    MEMORY_REVIEW_AUDIT_SCAN_MAX_ROWS,
    MemoryReviewDashboardAdapter,
)
from memory_review_composition import MemoryReviewComposition, MemoryReviewCompositionPorts, build_memory_review_composition
from backend.reflection import scheduler as review_scheduler, service as reflection_service
from backend.transport.http.reflection import build_reflection_router
from backend.transport.http.oauth import build_chatgpt_oauth_router
from backend.transport.http.providers import build_configuration_router, build_provider_tools_router
from backend.application import telegram as telegram_application
from backend.transport.http.telegram import build_telegram_router
from telegram_bot_service import TelegramBotService
from telegram_bot_settings import TelegramSettings
from telegram_dashboard_integration import make_telegram_runtime_factory
from telegram_dashboard_monitor import TelegramDashboardMonitorMapper
from channel_runtime_recovery import ChannelRuntimeRecovery
from telegram_bot_questions import TelegramBotQuestions
from memory_review_provider import invoke_memory_provider
from memory_review_runtime import MemoryReviewIdleGate, MemoryReviewRuntimeCoordinator
from optimization_service import (
    OPTIMIZATION_APPLY_REQUEST_DEFINITIONS,
    OPTIMIZATION_GATEWAY_TOOL_NAMES,
    OPTIMIZER_DEPENDENCIES,
    build_optimization_report,
    build_optimization_tool_result,
    normalize_tool_name,
)
from optimization_apply_preview import (
    OptimizationApplyPreviewPorts,
    OptimizationApplyPreviewService,
    invoke_authoritative_optimization_preview,
)
from backend.unity.optimization_validation_delta import build_optimization_validation_delta
from optimization_workflow_service import (
    OptimizationWorkflowPorts,
    OptimizationWorkflowService,
    OptimizerProofStore,
    OptimizerProofStorePorts,
)
from avatar_tuning_workflow_service import (
    AvatarTuningApprovedWriteHandlers,
    AvatarTuningPreparedPorts,
    AvatarTuningPreparedService,
    AvatarTuningStorePaths,
    AvatarTuningStorePorts,
    AvatarTuningStoreService,
    AvatarTuningWorkflowPorts,
    AvatarTuningWorkflowService,
)
from package_install_workflow_service import (
    PackageDetectionPorts,
    PackageDetectionService,
    PackageInstallApprovedWriteHandler,
    PackageInstallWorkflowPorts,
    PackageInstallWorkflowService,
    PackageManagerDiscoveryPorts,
    PackageManagerDiscoveryService,
    VpmPackageInstallExecutionPorts,
    VpmPackageInstallExecutor,
    VpmPackageInstallPreparationPorts,
    VpmPackageInstallPreparer,
    resolve_project_path,
)
from wardrobe_outfit_workflow_service import (
    AddModularAvatarComponentApprovedWritePorts,
    AddModularAvatarComponentApprovedWriteService,
    AddModularAvatarComponentPreviewPorts,
    AddModularAvatarComponentPreviewService,
    AddOutfitPartApprovedWritePorts,
    AddOutfitPartApprovedWriteService,
    AddOutfitPartPreviewPorts,
    AddOutfitPartPreviewService,
    AddWardrobeOutfitApprovedWritePorts,
    AddWardrobeOutfitApprovedWriteService,
    AddWardrobeOutfitPreviewPorts,
    AddWardrobeOutfitPreviewService,
    ClothingFxApprovedWritePorts,
    ClothingFxApprovedWriteService,
    ClothingFxReadPorts,
    ClothingFxReadService,
    CreateWardrobeApprovedWritePorts,
    CreateWardrobeApprovedWriteService,
    CreateWardrobePreviewPorts,
    CreateWardrobePreviewService,
    ManageWardrobeApprovedWritePorts,
    ManageWardrobeApprovedWriteService,
    ManageWardrobePreviewPorts,
    ManageWardrobePreviewService,
    SetupOutfitApprovedWritePorts,
    SetupOutfitApprovedWriteService,
    SetupOutfitPreviewPorts,
    SetupOutfitPreviewService,
    WardrobeArtifactReadPorts,
    WardrobeArtifactReadService,
    WardrobeOutfitApprovedWriteHandlers,
    WardrobeOutfitWorkflowError,
    WardrobeOutfitWorkflowPorts,
    WardrobeOutfitWorkflowService,
    build_avatar_item_scan_arguments,
    build_add_outfit_part_request as build_owned_add_outfit_part_request,
    build_add_modular_avatar_component_request as build_owned_add_modular_avatar_component_request,
    build_add_wardrobe_outfit_request as build_owned_add_wardrobe_outfit_request,
    build_create_wardrobe_core_calls as build_owned_create_wardrobe_core_calls,
    build_create_wardrobe_request as build_owned_create_wardrobe_request,
    build_manage_wardrobe_request as build_owned_manage_wardrobe_request,
    finalize_add_modular_avatar_component_verification,
    validate_add_modular_avatar_component_request as validate_owned_add_modular_avatar_component_request,
)
from prepared_add_outfit_workflow_service import (
    PreparedAddOutfitApprovedWritePorts,
    PreparedAddOutfitApprovedWriteService,
    PreparedAddOutfitPreparer,
    PreparedAddOutfitPreviewService,
    PreparedAddOutfitStateBuilder,
    PreparedAddOutfitStatePorts,
)
from prepared_outfit_import_workflow_service import (
    PreparedOutfitImportApprovedWritePorts,
    PreparedOutfitImportApprovedWriteService,
    PreparedOutfitImportPreparer,
    PreparedOutfitImportPreparerPorts,
    verify_unitypackage_asset_content,
)
import outfit_import_planner as outfit_import_planner_domain
from mcp_trigger_selection import SelectionReceiptAuthority
import outfit_package_inspector as outfit_package_inspector_domain
from outfit_package_inspector import normalize_archive_name
from runtime_settings_safety import (
    load_runtime_settings_safely,
    read_runtime_settings_document_safely,
    runtime_settings_diagnostic,
)
from backend.skills.packages import SkillPackages
from project_catalog_discovery import ProjectCatalogDiscovery, ProjectCatalogDiscoveryPorts
from project_catalog_registration_service import (
    ProjectCatalogRegistrationService,
)
from project_lifecycle_service import ProjectLifecycleService
from backend.common.paths import path_is_reparse_or_link
from backend.workspace import projects as workspace_projects, selection as workspace_selection
from backend.workspace.snapshot_selection_service import ProjectSnapshotSelectionPorts, ProjectSnapshotSelectionService
from backend.providers import accounts, probe as provider_probe, vision as provider_vision
from backend.providers.configuration import provider_auth_label, resolve_vertex_project_location
from backend.providers.model_catalog_service import (
    ProviderModelCatalogPolicyPorts,
    ProviderModelCatalogService,
)
from backend.providers.configuration_service import (
    ProviderApiConfig,
    ProviderConfigurationPersistencePorts,
    ProviderConfigurationPolicyPorts,
    ProviderConfigurationService,
)
from provider_test_integration_service import (
    ProviderProbePolicyPorts,
    ProviderTestIntegrationService,
    ProviderTestServicePorts,
    ProviderTextProbeRunner,
)
from chat_title_service import ChatTitleService
from backend.transport.http.prediction import build_input_prediction_router
from backend.transport.http.skills import (
    build_catalog_router, build_package_list_router, build_package_router,
)
from backend.transport.http.titles import build_title_router
from provider_vision_service import (
    ProviderVisionPolicyPorts,
    ProviderVisionSdkRunner,
    ProviderVisionService,
    ProviderVisionStatePorts,
)
from backend.agent.planner import RuntimePlannerService
from backend.agent import compaction as turn_compaction
from backend.agent import model as runtime_model
from backend.providers import turn_model
from shader_vision_protection_service import (
    ProtectionWorkflowPorts,
    ShaderVisionProtectionService,
    ShaderWorkflowPorts,
    VisionAuditWorkflowPorts,
)
from sub_agent_delegate import build_sub_agent_role_handlers, build_sub_agent_roles
from sub_agent_collaboration_service import SubAgentCollaborationPorts, SubAgentCollaborationService, SubAgentExecutionPorts
from vrchat_blendshape_agent import (
    DEFAULT_LLM_PROVIDER,
    DEFAULT_MVP_EXPORT_PATH,
    Settings,
    UnityMcpError,
    build_anthropic_request_payload,
    build_gemini_generate_config,
    build_openai_compatible_request_payload,
    get_provider_defaults,
    invoke_unity_mcp,
    load_settings,
    normalize_base_url,
    normalize_provider_name,
    normalize_reasoning_effort,
    model_rejects_fixed_temperature,
    reasoning_effort_variants,
    provider_display_name,
    provider_requires_api_key,
    request_llm_plan,
)
from unity_mcp_core_client import (
    UnityMcpCoreClient,
    UnityMcpCoreError,
    get_cached_session_token,
    load_unity_mcp_core_connection,
)
from unity_mcp_tool_contract import EXPECTED_TOOL_NAMES
from unity_status_service import UnityStatusPorts, UnityStatusService
from unity_dependency_preflight import VRCHAT_SDK_PACKAGE_IDS, build_unity_dependency_preflight_report
import vrcforge_runtime_paths as runtime_paths


DASHBOARD_DIR, LOG_DIR, ARTIFACTS_DIR, CONFIG_PATH = host_settings.configure_dashboard_paths()
TOOLS_DIR = runtime_paths.ROOT_DIR / "tools"
CONFIG_DOCUMENT_LOCK = RLock()
PROJECT_SELECTION_SCHEMA = "vrcforge.selected_project.v1"
LOCAL_LOG_PATH = LOG_DIR / "dashboard.log"
LOG_RETENTION = timedelta(days=5)
AGENT_GATEWAY_CONFIG_PATH = runtime_paths.CONFIG_DIR / "agent_gateway.json"
AGENT_GATEWAY_AUDIT_DIR = unity_results.DASHBOARD_ARTIFACTS_DIR / "agent_gateway"
DIAGNOSTICS_CONFIG_PATH = runtime_paths.CONFIG_DIR / "diagnostics.json"
INTERACTION_LOG_PATH = LOG_DIR / "interactions.jsonl"
workspace_projects.PROJECT_MEMORY_INDEX_DIR = runtime_paths.DATA_DIR / "project-indexes"
SUB_AGENT_TASK_DIR = unity_results.DASHBOARD_ARTIFACTS_DIR / "sub-agents"


APP_AUTH = DashboardAuth.from_environment()
unity_observation.to_artifact_url = APP_AUTH.to_artifact_url
unity_parameters.to_artifact_url = APP_AUTH.to_artifact_url
vision_audit.to_artifact_url = APP_AUTH.to_artifact_url
MCP_TRIGGER_SELECTION_RECEIPTS = SelectionReceiptAuthority(ttl_seconds=900, max_receipts=256)
AGENT_HARNESS_JOURNEY_RECEIPTS = RuntimeJourneyReceiptAuthority(
    default_ttl_seconds=300,
    max_outstanding=256,
)
VRCFORGE_UNITY_TOOL_REGISTRY = tuple(sorted(EXPECTED_TOOL_NAMES))
# The Core registry is the installation acceptance fact: all registered
# VRCForge tools must be discoverable from the project-scoped descriptor.
REQUIRED_VRCFORGE_UNITY_TOOLS = VRCFORGE_UNITY_TOOL_REGISTRY
VRCFORGE_UNITY_MCP_BACKED_WRITE_TARGETS = frozenset(
    {
        "vrcforge_apply_blendshapes",
        "vrcforge_run_face_tuning",
        "vrcforge_apply_shader_tuning",
        "vrcforge_restore_shader_tuning",
        "vrcforge_undo_blendshapes",
        "vrcforge_apply_clothing_fx",
        "vrcforge_apply_parameter_optimization",
        "vrcforge_build_and_upload_avatar",
        "vrcforge_build_test_avatar",
        "vrcforge_rollback_parameters",
        "vrcforge_setup_outfit",
        "vrcforge_add_wardrobe_outfit",
        "vrcforge_manage_wardrobe",
        "vrcforge_add_outfit_part",
        "vrcforge_add_modular_avatar_component",
        "vrcforge_create_wardrobe",
        "vrcforge_ensure_expression_parameter",
        "vrcforge_ensure_expression_menu_control",
        "vrcforge_ensure_animator_state",
        "vrcforge_write_avatar_descriptor",
        "vrcforge_write_animation_curve",
        "vrcforge_manage_expression_parameters",
        "vrcforge_manage_expression_menu",
        "vrcforge_manage_fx_animator",
        "vrcforge_add_outfit",
        "vrcforge_import_outfit_package",
        "vrcforge_refresh_asset_database",
        "vrcforge_execute_unity_editor_menu",
        "vrcforge_apply_diagnostic_fix",
        "vrcforge_add_component",
        "vrcforge_remove_component",
        "vrcforge_set_property",
        "vrcforge_gesture_manager_set_parameter",
        "vrcforge_gesture_manager_enter_play_mode",
        "vrcforge_select_scene_object",
        "vrcforge_restore_scene_view_shaded",
        "vrcforge_set_play_mode",
        "vrcforge_start_runtime_observation",
        "vrcforge_create_gameobject",
        "vrcforge_rename_gameobject",
        "vrcforge_reparent_gameobject",
        "vrcforge_delete_gameobject",
        "vrcforge_set_gameobject_active",
        "vrcforge_instantiate_prefab",
        "vrcforge_duplicate_scene_object",
        "vrcforge_duplicate_project_asset",
        "vrcforge_relocate_generated_assets",
        "vrcforge_move_asset",
        "vrcforge_duplicate_scene_asset",
        "vrcforge_set_material_shader",
        "vrcforge_set_renderer_material_slot",
        "vrcforge_set_material_texture",
        "vrcforge_set_constraint_sources",
        "vrcforge_convert_unity_constraint",
        "vrcforge_save_scene_object_as_prefab",
        "vrcforge_build_parameter_bit_packed_clone",
        "vrcforge_atomic_reference_rename",
        "vrcforge_create_component_feature",
        "vrcforge_scene_save",
        "vrcforge_save_asset",
        "vrcforge_scene_transition",
        "vrcforge_texture_patch",
        "vrcforge_user_adjustment_handoff",
        "vrcforge_save_new_scene",
        "vrcforge_unpack_prefab",
        "vrcforge_configure_optimizer_component",
        "vrcforge_create_safe_backup",
        "vrcforge_capture_screenshot",
        "vrcforge_capture_multi_screenshot",
        "vrcforge_restore_safe_backup",
        "vrcforge_unity_mcp_write",
        "vrcforge_export_vrm",
        "vrcforge_toggle_scene_object",
        "vrcforge_remap_skinned_mesh_bone",
        "vrcforge_set_model_import_settings",
    }
)
VRCFORGE_UNITY_MCP_WRITE_ALLOWLIST = frozenset(
    {
        "vrc_apply_diagnostic_fix",
        "vrc_apply_blendshapes",
        "vrc_apply_material_tuning",
        "vrc_apply_clothing_fx",
        "vrc_apply_parameter_optimization",
        "vrc_build_and_upload_avatar",
        "vrc_build_test_avatar",
        "vrc_rollback_avatar_parameters",
        "vrc_set_material_shader",
        "vrc_flatten_material_variant",
        "vrc_set_renderer_material_slot",
        MATERIAL_TEXTURE_ASSIGNMENT_TOOL,
        "vrc_duplicate_scene_object",
        PROJECT_ASSET_COPY_TOOL,
        GENERATED_ASSET_RELOCATION_TOOL,
        ASSET_MOVE_CORE_TOOL,
        SCENE_ASSET_DUPLICATE_TOOL,
        "vrc_save_scene_object_as_prefab",
        "vrc_save_asset",
        "vrc_set_texture_import_settings",
        MODEL_IMPORT_SETTINGS_TOOL,
        "vrc_set_constraint_sources",
        "vrc_convert_unity_constraint",
        "vrc_create_component_feature",
        PARAMETER_BIT_PACKING_TOOL,
        ATOMIC_REFERENCE_RENAME_TOOL,
        "vrc_toggle_scene_object",
        "vrc_remap_skinned_mesh_bone",
        "vrc_setup_outfit",
        "vrc_add_wardrobe_outfit",
        "vrc_manage_wardrobe",
        "vrc_add_outfit_part",
        "vrc_add_modular_avatar_component",
        "vrc_write_avatar_descriptor",
        "vrc_write_animation_curve",
        "vrc_manage_expression_parameters",
        "vrc_manage_expression_menu",
        "vrc_manage_fx_animator",
        "vrc_export_vrm",
        "vrc_add_component",
        "vrc_remove_component",
        "vrc_set_property",
        "vrc_gesture_manager_set_parameter",
        "vrc_gesture_manager_enter_play_mode",
        "vrc_select_scene_object",
        "vrc_restore_scene_view_shaded",
        "vrc_set_play_mode",
        "vrc_create_gameobject",
        "vrc_rename_gameobject",
        "vrc_reparent_gameobject",
        "vrc_delete_gameobject",
        "vrc_set_gameobject_active",
        "vrc_instantiate_prefab",
        "vrc_save_current_scene",
        "vrc_save_new_scene",
        SCENE_SAVE_TOOL,
        SCENE_TRANSITION_TOOL,
        TEXTURE_PATCH_TOOL,
        USER_ADJUSTMENT_HANDOFF_TOOL,
        "vrc_unpack_prefab",
    }
)

ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
unity_results.DASHBOARD_ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
vision_audit.MANAGED_VISUAL_CAPTURE_AUTHORITY = ManagedVisualCaptureAuthority(
    unity_results.DASHBOARD_ARTIFACTS_DIR / "latest",
    trusted_anchor=ARTIFACTS_DIR,
)
runtime_paths.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
LOG_DIR.mkdir(parents=True, exist_ok=True)

from dashboard_api_models import (
    DashboardRequest,
    ConnectionRequest,
    ManualBlendshapeItem,
    ManualBlendshapeApplyRequest,
    UndoBlendshapeRequest,
    ShaderMaterialPlanRequest,
    ShaderMaterialApplyRequest,
    ShaderMaterialRestoreRequest,
    AdjustmentCheckpointCreateRequest,
    AdjustmentCheckpointUpdateRequest,
    AdjustmentCheckpointOverwriteRequest,
    AdjustmentCheckpointSelectRequest,
    InterruptedApplyRecoveryResolveRequest,
    CameraVector3,
    VisionCaptureRequest,
    ClothingApplyFxRequest,
    VisionCaptureMultiRequest,
    ManagedVisionAuditMultiRequest,
    AgentRuntimeMessageRequest,
    AgentHarnessJourneyReceiptRequest,
    ChatTranscriptsRequest,
    McpSelectionAcceptanceRequest,
    AgentCompactRequest,
)


app = FastAPI(title="VRCForge Dashboard", version=read_vrcforge_version())
# The Tauri desktop webview runs on a different origin (tauri://localhost /
# http://tauri.localhost in production, http://127.0.0.1:1420 in dev), so
# without CORS headers every fetch() to this loopback server is blocked by
# the webview and the app shows "核心未连接" with zero skills/projects.
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "tauri://localhost",
        "http://tauri.localhost",
        "https://tauri.localhost",
        "http://127.0.0.1:1420",
        "http://localhost:1420",
    ],
    allow_methods=["*"],
    allow_headers=["*"],
)
app.mount("/dashboard", StaticFiles(directory=str(DASHBOARD_DIR), html=True), name="dashboard")
app.mount("/artifacts", StaticFiles(directory=str(unity_results.DASHBOARD_ARTIFACTS_DIR)), name="artifacts")
app.mount("/runtime-artifacts", StaticFiles(directory=str(ARTIFACTS_DIR)), name="runtime_artifacts")

DIAGNOSTIC_PRIVACY = DiagnosticPrivacy(runtime_paths.CONFIG_DIR)
DASHBOARD_LOGS = dashboard_log_operations.DashboardLogs(
    DiagnosticLogManager(LOG_DIR, DIAGNOSTICS_CONFIG_PATH, DIAGNOSTIC_PRIVACY),
    identity_context=lambda: dashboard_log_operations.current_diagnostic_identity_context(
        getattr(workspace_selection.DASHBOARD_STATE, "selected_project_path", ""),
        getattr(avatar_tuning.DASHBOARD_RUNTIME, "current_avatar_path", ""),
        getattr(avatar_tuning.DASHBOARD_RUNTIME, "current_avatar_name", ""),
    ),
    broadcast_from_sync=lambda event, payload: EVENT_BUS.broadcast_from_sync(event, payload),
    broadcast=lambda event, payload: EVENT_BUS.broadcast(event, payload),
)
avatar_tuning.emit_log = DASHBOARD_LOGS.emit_log
vision_audit.emit_log = DASHBOARD_LOGS.emit_log
unity_outfits.to_http_exception = to_http_exception
unity_parameters.to_http_exception = to_http_exception
unity_optimization.emit_log = DASHBOARD_LOGS.emit_log
unity_scene.emit_log = DASHBOARD_LOGS.emit_log
unity_outfits.emit_log = DASHBOARD_LOGS.emit_log
unity_parameters.emit_log = DASHBOARD_LOGS.emit_log
unity_import_jobs.emit_log = DASHBOARD_LOGS.emit_log
unity_shaders.emit_log = DASHBOARD_LOGS.emit_log
unity_protection.emit_log = DASHBOARD_LOGS.emit_log
EVENT_BUS = DashboardEventBus(DASHBOARD_LOGS.write_socket_warning)
RUNTIME_STATUS = RuntimeStatusPublisher(EVENT_BUS)
DEVELOPER_OPTIONS_GUARD = DeveloperOptionsGuard()
RECENT_LOGS = DASHBOARD_LOGS.manager.recent_entries
LOCAL_LOG_LOCK = DASHBOARD_LOGS.manager.lock
ADVANCED_SETTINGS_TRANSITION_LOCK = Lock()
UNITY_MCP_REPAIR_LOCK = Lock()
SKILL_PACKAGE_WRITE_LOCK = RLock()
workspace_projects.PROJECT_CATALOG_DISCOVERY = ProjectCatalogDiscovery(
    ProjectCatalogDiscoveryPorts(
        appdata_path=lambda: Path(os.environ.get("APPDATA", "")),
        local_appdata_path=lambda: Path(os.environ.get("LOCALAPPDATA", "")),
        path_exists=lambda path: path.exists(),
        read_text=lambda path, encoding, errors: path.read_text(
            encoding=encoding,
            errors=errors,
        ),
        list_children=lambda path: tuple(path.iterdir()),
        path_is_dir=lambda path: path.is_dir(),
        normalize_path_string=lambda value: normalize_path_string(value),
        is_unity_project_path=workspace_projects.is_unity_project_path,
        parse_editor_version=workspace_projects.parse_editor_version,
        read_litedb_projects=lambda path: read_alcom_litedb_projects(
            path,
            helper_path=runtime_paths.ROOT_DIR / "tools" / "alcom_litedb_reader" / "vrcforge_alcom_litedb_reader.exe",
        ),
    )
)
from agent_memory_tools import register_memory_tools
PROVIDER_MODEL_CATALOG = ProviderModelCatalogService(
    ProviderModelCatalogPolicyPorts(
        validate_provider_api_key=validate_provider_api_key,
        provider_requires_api_key=provider_requires_api_key,
        provider_display_name=provider_display_name,
        provider_model_descriptor=provider_model_descriptor,
        resolve_vertex_project_location=resolve_vertex_project_location,
    ),
    context_cache_path=runtime_paths.USER_DATA_DIR / "model-context-windows.json",
    write_json=lambda path, payload: atomic_io.atomic_write_json(path, payload),
)
PROVIDER_CONFIGURATION = ProviderConfigurationService(
    ProviderConfigurationPersistencePorts(
        config_path=CONFIG_PATH,
        load_runtime_settings=lambda: load_runtime_settings_safely(
            runtime_paths.RUNTIME_SETTINGS_PATH,
            loader=load_settings,
        ),
        atomic_write_json=lambda path, payload: atomic_io.atomic_write_json(path, payload),
        path_is_reparse_or_link=lambda path: path_is_reparse_or_link(path),
    ),
    ProviderConfigurationPolicyPorts(
        default_provider=DEFAULT_LLM_PROVIDER,
        normalize_provider_name=normalize_provider_name,
        get_provider_defaults=get_provider_defaults,
        normalize_base_url=normalize_base_url,
        normalize_provider_api_type=normalize_provider_api_type,
        normalize_reasoning_effort=normalize_reasoning_effort,
        reasoning_effort_variants=reasoning_effort_variants,
        validate_provider_api_key=validate_provider_api_key,
        provider_display_name=provider_display_name,
        provider_auth_label=provider_auth_label,
        provider_requires_api_key=provider_requires_api_key,
        provider_config_descriptor=PROVIDER_MODEL_CATALOG.provider_config_descriptor,
        official_context_window=lambda config: PROVIDER_MODEL_CATALOG.official_context_window(config),
        catalog_reasoning_efforts=lambda provider, api_key, base_url, model: (
            PROVIDER_MODEL_CATALOG.supported_reasoning_efforts(
                ProviderApiConfig(
                    provider=provider,
                    api_key=api_key,
                    base_url=base_url,
                    model=model,
                    api_type="messages",
                )
            )
        ),
    ),
    CONFIG_DOCUMENT_LOCK,
)
PROVIDER_TEXT_PROBE = ProviderTextProbeRunner(
    ProviderProbePolicyPorts(
        validate_provider_api_key=validate_provider_api_key,
        normalize_provider_api_type=normalize_provider_api_type,
        resolve_vertex_project_location=resolve_vertex_project_location,
        build_gemini_generate_config=build_gemini_generate_config,
        build_anthropic_request_payload=build_anthropic_request_payload,
        build_openai_compatible_request_payload=(
            build_openai_compatible_request_payload
        ),
        model_rejects_fixed_temperature=model_rejects_fixed_temperature,
        settings_factory=Settings,
        runtime_request_factory=ProviderRuntimeRequest,
    )
)
CHAT_TITLE_SERVICE = ChatTitleService(
    PROVIDER_CONFIGURATION.bind_runtime_config,
    PROVIDER_TEXT_PROBE.probe,
)
app.include_router(build_input_prediction_router(
    PROVIDER_CONFIGURATION,
    PROVIDER_TEXT_PROBE.probe_settings,
    resolve_vertex_project_location,
    PROVIDER_MODEL_CATALOG.cached_reasoning_efforts,
))
PROVIDER_TESTS = ProviderTestIntegrationService(
    ProviderTestServicePorts(
        resolve_api_request=PROVIDER_CONFIGURATION.resolve_api_request,
        normalize_provider_name=normalize_provider_name,
        provider_display_name=provider_display_name,
        provider_config_descriptor=PROVIDER_MODEL_CATALOG.provider_config_descriptor,
        provider_requires_api_key=provider_requires_api_key,
        extract_json_block=extract_json_block,
    ),
    PROVIDER_TEXT_PROBE,
)
PROVIDER_VISION_POLICY = ProviderVisionPolicyPorts(
    normalize_provider_name=normalize_provider_name,
    provider_requires_api_key=provider_requires_api_key,
    provider_display_name=provider_display_name,
    validate_provider_api_key=validate_provider_api_key,
    resolve_vertex_project_location=resolve_vertex_project_location,
    model_rejects_fixed_temperature=model_rejects_fixed_temperature,
)
def dashboard_state_snapshot() -> dict[str, Any]:
    return workspace_selection.serialize_dashboard_state(CONFIG_PATH, avatar_tuning.DASHBOARD_RUNTIME)


load_dashboard_settings = workspace_connection.bind_dashboard_settings(
    lambda: PROVIDER_CONFIGURATION.serialize_api_config(include_secret=True),
)
avatar_tuning.load_dashboard_settings = load_dashboard_settings
unity_animation.load_dashboard_settings = load_dashboard_settings
unity_asset_previews.load_dashboard_settings = load_dashboard_settings
unity_build.load_dashboard_settings = load_dashboard_settings
unity_observation.load_dashboard_settings = load_dashboard_settings
unity_import_jobs.load_dashboard_settings = load_dashboard_settings
unity_inspection.load_dashboard_settings = load_dashboard_settings
unity_job_status.load_dashboard_settings = load_dashboard_settings
unity_job_status.wait_out_unity_core_reload = unity_import_jobs._wait_out_unity_core_reload
unity_outfits.load_dashboard_settings = load_dashboard_settings
unity_parameters.load_dashboard_settings = load_dashboard_settings
unity_scene.load_dashboard_settings = load_dashboard_settings
unity_skinning.load_dashboard_settings = load_dashboard_settings
unity_capture.load_dashboard_settings = load_dashboard_settings
unity_protection.load_dashboard_settings = load_dashboard_settings
unity_shaders.load_dashboard_settings = load_dashboard_settings
unity_optimization.load_dashboard_settings = load_dashboard_settings
unity_editor.load_dashboard_settings = load_dashboard_settings


vision_audit.PROVIDER_VISION = ProviderVisionService(
    ProviderVisionStatePorts(
        main_config=partial(provider_vision.main_config, PROVIDER_CONFIGURATION),
        profile_config=partial(provider_vision.profile_config, PROVIDER_CONFIGURATION),
    ),
    PROVIDER_VISION_POLICY,
    ProviderVisionSdkRunner(PROVIDER_VISION_POLICY),
)
workspace_selection.PROJECT_SNAPSHOT_SELECTION = ProjectSnapshotSelectionService(
    ProjectSnapshotSelectionPorts(
        build_snapshot=lambda: _workspace_project_snapshot(),
        selected_project_path=lambda: workspace_selection.DASHBOARD_STATE.selected_project_path,
        unity_editor_path=lambda: workspace_selection.DASHBOARD_STATE.unity_editor_path,
        normalize_path=lambda value: normalize_path_string(value),
        is_unity_project_path=workspace_projects.is_unity_project_path,
        atomic_write_json=lambda path, payload: atomic_io.atomic_write_json(path, payload),
        utc_now_iso=lambda: utc_now_iso(),
        broadcast_projects=lambda payload: EVENT_BUS.broadcast_from_sync("projects", payload),
    ),
    cache_path=runtime_paths.DATA_DIR / "project-cache.json",
    selection_path=runtime_paths.CONFIG_DIR / "selected-project.json",
    selection_schema=PROJECT_SELECTION_SCHEMA,
)
UNITY_STATUS = UnityStatusService(
    UnityStatusPorts(
        load_settings=lambda: load_dashboard_settings(ConnectionRequest(settings_path=str(workspace_selection.DASHBOARD_STATE.settings_path))),
        selected_project_path=lambda: workspace_selection.DASHBOARD_STATE.selected_project_path,
        normalize_path=lambda value: normalize_path_string(value),
        core_installed=lambda project_root: workspace_projects.vrcforge_mcp_core_installed(project_root),
        required_tools=tuple(REQUIRED_VRCFORGE_UNITY_TOOLS),
        dependency_preflight=lambda project_root: build_unity_dependency_preflight(project_root),
    )
)
DOCTOR_READINESS_REPORT = DoctorReadinessReportService(
    DoctorReadinessReportPorts(
        build_health=lambda: WORKSPACE.build_agentic_app_health(),
        serialize_api_config=PROVIDER_CONFIGURATION.serialize_app_api_config,
        safe_agent_health=lambda: WORKSPACE.safe_agent_health(),
        safe_agent_manifest=lambda: WORKSPACE.safe_agent_manifest(),
        safe_permission_state=lambda: WORKSPACE.safe_permission_state(),
        selected_project_path_from_health=lambda health: doctor_checks._selected_project_path_from_health(
            health, workspace_selection.DASHBOARD_STATE.selected_project_path,
        ),
        doctor_check=doctor_checks._doctor_check,
        doctor_check_from_component=doctor_checks._doctor_check_from_component,
        package_doctor_check=lambda *args, **kwargs: DIAGNOSTICS._package_doctor_check(*args, **kwargs),
        status_from_counts=doctor_checks._status_from_counts,
        check_skill_registry=lambda: AGENT_GATEWAY.skills.check_skill_registry(),
        list_checkpoints=lambda params: AGENT_GATEWAY.checkpoint_recovery.list_checkpoints(params),
        checkpoint_paths=lambda: (str(AGENT_GATEWAY.checkpoint_recovery.checkpoint_log_path), str(AGENT_GATEWAY.checkpoint_recovery.checkpoint_store_dir)),
        package_manager_status=lambda params: PACKAGE_INSTALL_WORKFLOWS.package_manager_status(project_path=params["projectPath"]),
        merge_registered_checks=lambda checks, health, project_path: DIAGNOSTICS._merge_registered_doctor_checks(checks, health, project_path),
        doctor_summary=doctor_checks._doctor_summary,
        doctor_sections=doctor_checks._doctor_sections,
        redact_local_path=doctor_checks._redact_local_path,
        version=lambda: app.version,
    )
)
KNOW_YOURSELF_READINESS = KnowYourselfReadinessService(
    KnowYourselfReadinessPorts(
        load_settings_for_params=lambda params: load_dashboard_settings(build_agent_connection_request(params)),
        build_unity_status=lambda settings: UNITY_STATUS.build_unity_status_snapshot(settings),
        build_doctor_report=lambda: DOCTOR_READINESS_REPORT.build_app_doctor_report(),
        selected_project_path=lambda: workspace_selection.DASHBOARD_STATE.selected_project_path,
        unity_editor_path=lambda: workspace_selection.DASHBOARD_STATE.unity_editor_path,
        parse_editor_version=lambda version_file: workspace_projects.parse_editor_version(version_file),
        list_running_unity_processes_strict=lambda: workspace_processes.list_running_unity_processes(
            require_discovery_evidence=True, exclude_asset_import_workers=True
        ),
        process_matches_project=lambda process, project_root: workspace_processes.unity_process_exactly_matches_project(process, project_root),
        read_compile_errors=lambda params: unity_job_status.read_agent_compile_errors(params),
        normalize_path=lambda value: normalize_path_string(value),
        build_tool_registry=lambda: AGENT_GATEWAY.registry_projection.build_tool_registry(),
        build_skill_registry=lambda: AGENT_GATEWAY.skills.build_skill_registry(),
        permission_state=lambda: AGENT_GATEWAY.approval_transactions.permission_state(),
        project_snapshot=lambda: workspace_selection.PROJECT_SNAPSHOT_SELECTION.project_snapshot_payload(use_cache=True, refresh_async=False),
        ensure_dict=lambda value: ensure_dict(value),
        normalize_bool=lambda value, default: normalize_bool(value, default),
    )
)
memory_review_idle_gate = MemoryReviewIdleGate()


AGENT_GATEWAY = AgentGateway(
    config_path=AGENT_GATEWAY_CONFIG_PATH,
    audit_dir=AGENT_GATEWAY_AUDIT_DIR,
    skill_package_write_lock=SKILL_PACKAGE_WRITE_LOCK,
    desktop_capture_dir=AGENT_GATEWAY_AUDIT_DIR / "desktop-captures",
    desktop_actions_changed=lambda: EVENT_BUS.broadcast_from_sync(
        "agentDesktopActions",
        {"changed": True},
    ),
    background_activity_started=memory_review_idle_gate.signal_activity,
    progress_config=PROVIDER_CONFIGURATION.current_api_config,
    runtime_status_changed=RUNTIME_STATUS.publish,
    runtime_timeline_changed=partial(runtime_events.publish_timeline, RUNTIME_STATUS),
    runtime_progress_changed=lambda payload: EVENT_BUS.broadcast_from_sync("agentProgress", payload),
    runtime_question_posted=lambda question: EVENT_BUS.broadcast_from_sync("agentQuestions", {"questions": [question]}),
    vision_profile_enabled=lambda: bool(PROVIDER_CONFIGURATION.current_vision_config().enabled),
    load_mcp_resources=not AGENT_MCP_STDIO_MODE,
)
DIAGNOSTIC_SETTINGS = diagnostic_workflow.DiagnosticSettings(
    logs=DASHBOARD_LOGS,
    transition_lock=ADVANCED_SETTINGS_TRANSITION_LOCK,
    advanced_state=lambda: AGENT_GATEWAY.settings.advanced_settings_state(),
    permission_state=lambda: AGENT_GATEWAY.approval_transactions.permission_state(),
    recent_audit_logs=lambda **kwargs: AGENT_GATEWAY.audit.recent_audit_logs(**kwargs),
)
RECOVERY_READBACK = RecoveryReadback(AGENT_GATEWAY.audit, UNITY_STATUS, load_dashboard_settings)
unity_observation.resource_registry = AGENT_GATEWAY.resources.registry
authenticate_agent_request = partial(http_auth.authenticate_agent_request, config=AGENT_GATEWAY.external_config)
PROVIDER_CONFIGURATION.runtime_waiting = AGENT_GATEWAY.runtime_sessions.runtime_waiting_for_configuration
RUNTIME_QUEUE_PORT = runtime_queue_ports.CallbackRuntimeQueueAdapter(
    runtime_queue_ports.RuntimeQueueCallbacks(
        submit_runtime_steer=AGENT_GATEWAY.turns.steering.submit_runtime_steer,
        list_runtime_followups=AGENT_GATEWAY.turns.steering.list_runtime_followups,
        enqueue_runtime_followup=AGENT_GATEWAY.turns.steering.enqueue_runtime_followup,
        claim_runtime_followups=AGENT_GATEWAY.turns.steering.claim_runtime_followups,
        release_runtime_followup=AGENT_GATEWAY.turns.steering.release_runtime_followup,
        ack_runtime_followup=AGENT_GATEWAY.turns.steering.ack_runtime_followup,
        cancel_runtime_followup=AGENT_GATEWAY.turns.steering.cancel_runtime_followup,
    )
)
EXTERNAL_INSTALLED_SKILL_REGISTRY = ExternalInstalledSkillRegistryService(AGENT_GATEWAY.skills)
CROSS_SESSION = CrossSessionDelivery(
    runs=AGENT_GATEWAY.runtime_runs, approvals=AGENT_GATEWAY.approval_transactions,
    questions=AGENT_GATEWAY.questions, checkpoints=AGENT_GATEWAY.checkpoint_recovery,
    queue=RUNTIME_QUEUE_PORT, read_session=AGENT_GATEWAY.continuations.get_runtime_session,
    event_loop=EVENT_BUS.event_loop, broadcast=EVENT_BUS.broadcast_from_sync,
)


RUNTIME_LANE_BUDGET = RuntimeLaneBudget()
BACKGROUND_GOAL_PREFLIGHT = ProviderPreflightCache(provider_probe.probe_background_goal_provider)
BACKGROUND_GOALS = BackgroundGoalActions(
    AGENT_GATEWAY.goal, EVENT_BUS.broadcast, DASHBOARD_LOGS.emit_log, host_lifecycle.BACKGROUND_GOAL_WAKE_DRAIN_TASKS,
)
BACKGROUND_GOAL_COORDINATOR = BackgroundGoalDeliveryCoordinator(
    goal=AGENT_GATEWAY.goal,
    approval=AGENT_GATEWAY.goal,
    runtime=RuntimeExecutionPort(
        execute=AGENT_GATEWAY.turns.run_turn,
        request_cancel=AGENT_GATEWAY.turns.cancellation.request_runtime_cancel,
    ),
    events=GoalEventPort(state_changed=BACKGROUND_GOALS.broadcast_background_goal_state),
    lifecycle=GoalLifecyclePort(
        lane_budget=RUNTIME_LANE_BUDGET,
        preflight=BACKGROUND_GOAL_PREFLIGHT,
    ),
)

TURN_COMPLETION = TurnCompletion(
    AGENT_HARNESS_JOURNEY_RECEIPTS, AGENT_GATEWAY.runtime_runs, EVENT_BUS, DASHBOARD_LOGS,
    CROSS_SESSION.notify_available,
)
AGENT_GATEWAY.turns._runtime_turn_completed = TURN_COMPLETION.publish
APP_TURNS = AppTurns(
    engine=AGENT_GATEWAY.turns, read_session=AGENT_GATEWAY.continuations.get_runtime_session,
    runs=AGENT_GATEWAY.runtime_runs, queue=RUNTIME_QUEUE_PORT, configuration=PROVIDER_CONFIGURATION,
    goal_coordinator=BACKGROUND_GOAL_COORDINATOR, goals=BACKGROUND_GOALS, desktop=AGENT_GATEWAY.desktop,
    approvals=AGENT_GATEWAY.approval_transactions, events=EVENT_BUS, completion=TURN_COMPLETION,
)
CROSS_SESSION.execute = APP_TURNS.execute
turn_routes.turns = APP_TURNS
turn_routes.authenticate_agent_request = authenticate_agent_request

host_lifecycle.BACKEND_OWNER_LEASE = BackendOwnerLease(partial(AGENT_GATEWAY.audit.data_path, "backend-owner.lock"))
SUB_AGENT_COMPLETION = subagent_application.SubAgentCompletion(
    resume_parent=AGENT_GATEWAY.continuations.resume_runtime_task_after_sub_agent, publish=TURN_COMPLETION.publish,
    interrupt=AGENT_GATEWAY.continuations.record_interrupted_runtime_task, emit_log=DASHBOARD_LOGS.emit_log,
)
_SUB_AGENT_ROLES = build_sub_agent_roles()
SUB_AGENT_COLLABORATION = SubAgentCollaborationService(
    SubAgentCollaborationPorts(
        artifact_dir=SUB_AGENT_TASK_DIR,
        gateway=SubAgentExecutionPorts(
            execute=AGENT_GATEWAY.runtime_skills.execute,
            run_sub_agent_llm=AGENT_GATEWAY.continuations.run_sub_agent_llm,
            wait_runtime_session_idle=AGENT_GATEWAY.continuations.wait_runtime_session_idle,
        ),
        lane_budget=RUNTIME_LANE_BUDGET,
        build_roles=lambda: _SUB_AGENT_ROLES,
        build_handlers=lambda gateway: build_sub_agent_role_handlers(gateway, _SUB_AGENT_ROLES),
        task_finished=SUB_AGENT_COMPLETION.task_finished,
        task_status_changed=lambda payload: publish_sub_agent_task_status(EVENT_BUS.broadcast_from_sync, payload),
        parent_delivery_settled=CROSS_SESSION.notify_available,
        cancel_child_runtime=AGENT_GATEWAY.turns.cancellation.request_runtime_cancel,
        defer_cancelled_parent_delivery=partial(subagent_application.defer_cancelled_parent_delivery, EVENT_BUS.event_loop),
        defer_projection_load=True,
        resolve_model_route=partial(subagent_application.resolve_model_route, PROVIDER_CONFIGURATION),
    )
)
SUB_AGENT_ACTIONS = subagent_application.SubAgentActions(SUB_AGENT_COLLABORATION, AGENT_GATEWAY.turns.scope)
AGENT_GATEWAY.bind_runtime_subagent_control(
    active_parent_task_ids=SUB_AGENT_COLLABORATION.active_parent_task_ids,
    cancel_task=SUB_AGENT_COLLABORATION.cancel_task,
    role_catalog=_SUB_AGENT_ROLES,
    worker_turn_settled=SUB_AGENT_COLLABORATION.settle_worker_turn,
    parent_delivery_pending=SUB_AGENT_COLLABORATION.parent_delivery_pending,
)
AGENT_GATEWAY.bind_runtime_subagent_adoption(
    lambda task_id: SUB_AGENT_COLLABORATION.get_task(task_id, include_events=False)
)
BROADCAST_CURRENT_APPROVALS = partial(
    approvals_application.broadcast_current_approvals,
    list_approvals=AGENT_GATEWAY.approval_transactions.list_approvals,
    broadcast=EVENT_BUS.broadcast,
)
EXTERNAL_AGENT_REQUESTS = ExternalAgentRequests(
    calls=AGENT_GATEWAY.tool_calls, guard_project_scope=AGENT_GATEWAY.external_project_scope.bind,
    broadcast_approvals=BROADCAST_CURRENT_APPROVALS,
    transactions=AGENT_GATEWAY.approval_transactions,
    list_progress=AGENT_GATEWAY.progress.list,
    list_questions=AGENT_GATEWAY.questions.list,
    list_desktop_actions=AGENT_GATEWAY.desktop.list_desktop_actions,
    broadcast=EVENT_BUS.broadcast,
    broadcast_goal_state=BACKGROUND_GOALS.broadcast_background_goal_state,
)
AGENT_MCP_MOUNT = mcp_transport.AgentMcpMount()
AGENT_MCP_APP = None
AGENT_MCP_CONTEXT = None


def _publish_agent_mcp_app(app_payload) -> None:
    global AGENT_MCP_APP, AGENT_MCP_CONTEXT
    AGENT_MCP_APP = app_payload
    AGENT_MCP_CONTEXT = None
    AGENT_MCP_MOUNT.app = app_payload


_notify_mcp_pending_approval = partial(
    mcp_transport._notify_mcp_pending_approval, broadcast_approvals=EXTERNAL_AGENT_REQUESTS.broadcast_approvals,
)
_notify_mcp_connection_changed = partial(
    mcp_transport._notify_mcp_connection_changed, broadcast=EVENT_BUS.broadcast,
    connection_component=lambda: WORKSPACE.build_external_agent_connection_component(),
)
initialize_agent_mcp_mount = partial(
    mcp_transport.initialize_agent_mcp_mount,
    create_app=lambda: create_agent_mcp_app(
        AGENT_GATEWAY, on_pending_approval=_notify_mcp_pending_approval,
        on_connection_changed=_notify_mcp_connection_changed,
    ),
    publish_app=_publish_agent_mcp_app,
    emit_log=DASHBOARD_LOGS.emit_log,
)


@app.middleware("http")
async def authorize_local_requests(request: Request, call_next):
    started_at = time.perf_counter()
    status_code = 500
    error_message = ""
    is_preflight = is_cors_preflight_request(request)
    transport_component = APP_AUTH.request_transport_component(request)
    if not is_preflight and artifact_route_requires_auth(request):
        try:
            APP_AUTH.authenticate_artifact_request(request)
        except HTTPException as exc:
            status_code = exc.status_code
            DASHBOARD_LOGS.record_debug_interaction(
                {
                    "kind": "http",
                    "direction": "inbound",
                    "method": request.method,
                    "path": request.url.path,
                    "status": status_code,
                    "durationMs": round((time.perf_counter() - started_at) * 1000, 2),
                    "error": str(exc.detail),
                    "client": request.client.host if request.client else "",
                },
                component=transport_component,
            )
            return JSONResponse({"ok": False, "error": http_error_detail(exc)}, status_code=exc.status_code)
    if not is_preflight and app_route_requires_auth(request):
        try:
            APP_AUTH.authenticate_app_request(request)
        except HTTPException as exc:
            status_code = exc.status_code
            DASHBOARD_LOGS.record_debug_interaction(
                {
                    "kind": "http",
                    "direction": "inbound",
                    "method": request.method,
                    "path": request.url.path,
                    "status": status_code,
                    "durationMs": round((time.perf_counter() - started_at) * 1000, 2),
                    "error": str(exc.detail),
                    "client": request.client.host if request.client else "",
                },
                component=transport_component,
            )
            return JSONResponse({"ok": False, "error": http_error_detail(exc)}, status_code=exc.status_code)
    path = request.url.path
    if host_lifecycle.DASHBOARD_RUNTIME_STARTUP_TASK is not None and not is_preflight:
        handshake = request.method == "GET" and (
            path == "/api/app/session-challenge"
            or (path == "/api/health" and not APP_AUTH.health_request_has_app_auth(request))
        )
        shutdown = request.method == "POST" and path == APP_INTERNAL_SHUTDOWN_PATH
        if not (handshake or shutdown):
            error = await host_lifecycle.dashboard_runtime_startup_error()
            if error is not None:
                return JSONResponse({"ok": False, "error": error}, status_code=503)
    # MCP authentication reads the Gateway config under the recovery lock.
    if not is_preflight and (path == "/mcp" or path.startswith("/mcp/")):
        try:
            authenticate_agent_request(request, allow_disabled=False)
        except HTTPException as exc:
            status_code = exc.status_code
            DASHBOARD_LOGS.record_debug_interaction(
                {
                    "kind": "http",
                    "direction": "inbound",
                    "method": request.method,
                    "path": path,
                    "status": status_code,
                    "durationMs": round((time.perf_counter() - started_at) * 1000, 2),
                    "error": str(exc.detail),
                    "client": request.client.host if request.client else "",
                },
                component=transport_component,
            )
            return JSONResponse({"ok": False, "error": http_error_detail(exc)}, status_code=exc.status_code)
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    except Exception as exc:  # noqa: BLE001
        error_message = str(exc)
        raise
    finally:
        if request.url.path.startswith("/api/") or request.url.path == "/mcp" or request.url.path.startswith("/mcp/"):
            DASHBOARD_LOGS.record_debug_interaction(
                {
                    "kind": "http",
                    "direction": "inbound",
                    "method": request.method,
                    "path": request.url.path,
                    "query": dict(request.query_params),
                    "status": status_code,
                    "durationMs": round((time.perf_counter() - started_at) * 1000, 2),
                    "error": error_message,
                    "client": request.client.host if request.client else "",
                },
                component=transport_component,
            )


app.router.add_event_handler("startup", host_lifecycle.start_dashboard_runtime)


app.router.add_event_handler("shutdown", host_lifecycle.on_shutdown)


app.include_router(build_home_router(DASHBOARD_DIR, APP_AUTH))


WORKSPACE = workspace_application.WorkspaceSnapshots(
    version=app.version,
    auth_required=lambda: APP_AUTH.required,
    config_path=CONFIG_PATH,
    log_dir=LOG_DIR,
    artifacts_dir=ARTIFACTS_DIR,
    dashboard_dir=DASHBOARD_DIR,
    log_retention=LOG_RETENTION,
    providers=PROVIDER_CONFIGURATION,
    unity=UNITY_STATUS,
    agent_manifest=AGENT_GATEWAY.build_manifest,
    agent_health=AGENT_GATEWAY.build_health,
    external_activity=AGENT_GATEWAY.external_mcp_activity_status,
    external_confirmations=AGENT_GATEWAY.list_external_mcp_pending_confirmations,
    public_base_url=AGENT_GATEWAY.public_base_url,
    external_config=AGENT_GATEWAY.external_config,
    approvals=AGENT_GATEWAY.approval_transactions,
    settings=AGENT_GATEWAY.settings,
    runs=AGENT_GATEWAY.runtime_runs,
    desktop=AGENT_GATEWAY.desktop,
    goals=AGENT_GATEWAY.goal,
    progress=AGENT_GATEWAY.progress,
    questions=AGENT_GATEWAY.questions,
    memory=AGENT_GATEWAY.memory,
    memory_review_summary=lambda project_root: MEMORY_REVIEW.runtime_summary(project_root),
)
app.include_router(build_health_router(WORKSPACE, APP_AUTH))


app.include_router(build_access_router(APP_AUTH))


app.include_router(build_system_router(
    APP_AUTH,
    partial(request_owned_shutdown, host_server.current_owned_uvicorn_server, host_server.signal_owned_uvicorn_server_exit),
))


app.include_router(build_bootstrap_router(WORKSPACE))


app.include_router(turn_routes.continuations)


app.include_router(build_workspace_router(WORKSPACE, lambda: updates.get_app_update_service(app.version)))


app.include_router(project_routes.build_readiness_router(WORKSPACE, EVENT_BUS))


APP_SETTINGS = settings_workflow.AppSettings(
    permissions=AGENT_GATEWAY.approval_transactions,
    advanced=AGENT_GATEWAY.settings,
    desktop=AGENT_GATEWAY.desktop,
    guard=DEVELOPER_OPTIONS_GUARD,
    transition_lock=ADVANCED_SETTINGS_TRANSITION_LOCK,
    logs=DASHBOARD_LOGS,
    broadcast=EVENT_BUS.broadcast,
)
app.include_router(build_settings_router(APP_SETTINGS, LOG_DIR))
app.include_router(build_title_router(CHAT_TITLE_SERVICE))


app.include_router(turn_routes.messages)


app.include_router(build_computer_use_grants_router(AGENT_GATEWAY.desktop))


app.include_router(turn_routes.compaction)


runtime_run_http_routes = build_runs_http_routes(
    read_runtime_session=lambda session_id, **params: AGENT_GATEWAY.continuations.get_runtime_session(session_id, **params),
    runtime_ledger=lambda: AGENT_GATEWAY.runtime_runs,
    live_tool_step=lambda: getattr(getattr(AGENT_GATEWAY, "runtime_sessions", None), "live_tool_step", None),
    runtime_queue=lambda: RUNTIME_QUEUE_PORT,
    events=EVENT_BUS,
)
app.include_router(runtime_run_http_routes.session)


app.include_router(build_resources_router(
    lambda: AGENT_GATEWAY.resources.registry,
    lambda **kwargs: AGENT_GATEWAY.runtime_runs.read_timeline(**kwargs), lambda: ARTIFACTS_DIR,
))
app.include_router(runtime_run_http_routes.reads)


app.include_router(turn_routes.cancellation)


app.include_router(runtime_run_http_routes.queue)


def cancel_app_desktop_screenshot(approval_id: str, project_root: str) -> None:
    rejected = AGENT_GATEWAY.approval_transactions.reject(
        approval_id, expected_project_root=project_root, global_only=not project_root,
    )
    if not rejected.get("ok"):
        raise AgentGatewayError(str(rejected.get("message") or "Screenshot approval cannot be cancelled."), status_code=409)


app.include_router(build_desktop_actions_router(
    AGENT_GATEWAY.desktop,
    EVENT_BUS,
    request_screenshot=lambda arguments, root: capture_application.request_app_desktop_screenshot(
        arguments, root, request_capture=SHADER_VISION_PROTECTION.request_avatar_screenshot,
    ),
    cancel_screenshot=cancel_app_desktop_screenshot,
    list_display_approvals=lambda: [approvals_application.display_approval(row) for row in AGENT_GATEWAY.approval_transactions.list_approvals()],
))


goal_routes.goals = AGENT_GATEWAY.goal
goal_routes.events = EVENT_BUS
goal_routes.background = BACKGROUND_GOALS
app.include_router(goal_routes.collection)


app.include_router(goal_routes.deliveries)
app.include_router(build_progress_router(AGENT_GATEWAY.progress, AGENT_GATEWAY.progress_writes, EVENT_BUS))
QUESTION_ANSWERS = question_application.QuestionAnswers(AGENT_GATEWAY.questions, EVENT_BUS.broadcast, BACKGROUND_GOALS)
question_routes.answers = QUESTION_ANSWERS
question_routes.questions = AGENT_GATEWAY.questions
question_routes.events = EVENT_BUS
app.include_router(question_routes.router)


project_index.bind_state_root(lambda: AGENT_GATEWAY.instructions.path.parent)
session_history.bind_runtime_history(session_history.RuntimeHistoryReads(
    read_chat_turn=lambda *args, **kwargs: AGENT_GATEWAY.runtime_runs.read_chat_turn(*args, **kwargs),
    read_terminal_continuation=lambda **kwargs: AGENT_GATEWAY.runtime_runs.read_terminal_continuation(**kwargs),
    read_approval_step=lambda approval_id: AGENT_GATEWAY.runtime_runs.read_approval_step(approval_id),
    get_runtime_session=lambda *args, **kwargs: AGENT_GATEWAY.continuations.get_runtime_session(*args, **kwargs),
    native_recovery_index=lambda *args, **kwargs: AGENT_GATEWAY.runtime_sessions.native_recovery_index(*args, **kwargs),
))
transcripts.bind_storage_logs(
    emit_error=lambda *args, **kwargs: DASHBOARD_LOGS.manager.emit(*args, **kwargs),
    emit_warning=lambda *args, **kwargs: DASHBOARD_LOGS.emit_log(*args, **kwargs),
)


MEMORY_REVIEW: MemoryReviewComposition = build_memory_review_composition(
    MemoryReviewCompositionPorts(
        accepted_memory_store=AGENT_GATEWAY.memory.store,
        review_root=partial(AGENT_GATEWAY.audit.data_path, "memory-review"),
        shared_state_lock=AGENT_GATEWAY._lock,
        audit_append_lock=AGENT_GATEWAY._audit_append_lock,
        list_memory=lambda limit, project_root: AGENT_GATEWAY.memory.list(limit=limit, project_root=project_root),
        acquire_background_project_read=AGENT_GATEWAY.approval_transactions.try_acquire_background_project_read,
        release_background_project_read=AGENT_GATEWAY.approval_transactions.release_background_project_read,
        idle_gate=memory_review_idle_gate,
        lane_budget=RUNTIME_LANE_BUDGET,
        preflight=BACKGROUND_GOAL_PREFLIGHT,
        build_runtime=lambda lane_budget, preflight, on_state: MemoryReviewRuntimeCoordinator(
            lane_budget=lane_budget,
            preflight=preflight,
            on_state=on_state,
        ),
        adapter=MemoryReviewDashboardAdapter(
            project_snapshot=lambda: workspace_selection.PROJECT_SNAPSHOT_SELECTION.cached_project_snapshot_payload(refresh_async=False),
            selected_project_path=lambda: (
                str(workspace_selection.DASHBOARD_STATE.selected_project_path or "")
                if workspace_selection.DASHBOARD_STATE is not None
                else ""
            ),
            indexed_project_paths=lambda: project_index.load_chat_project_index_paths(),
            requested_project_paths=lambda: project_index.requested_chat_project_paths(),
            resolve_project_root=lambda candidate: project_index.resolve_chat_project_root(candidate),
            chat_lock=transcripts.CHAT_TRANSCRIPTS_LOCK,
            chat_transcripts_path=lambda: project_index.chat_transcripts_path(),
            project_chat_transcripts_path=lambda project_root: project_index.project_chat_transcripts_path(project_root),
            chat_store_target=lambda *args, **kwargs: transcripts.chat_store_target(*args, **kwargs),
            load_chat_transcript_file=lambda *args, **kwargs: transcripts.load_chat_transcript_file(*args, **kwargs),
            list_tasks=lambda: SUB_AGENT_COLLABORATION.list_tasks(
                include_events=False,
                limit=500,
            ),
            audit_log_path=lambda: AGENT_GATEWAY.audit.path,
            collect_investigation_records=partial(
                collect_investigation_records, list_diagnostics=AGENT_GATEWAY.memory.store.list_diagnostic_records,
                progress=AGENT_GATEWAY.progress, questions_store=AGENT_GATEWAY.questions,
                runtime_runs=AGENT_GATEWAY.runtime_runs, lookup_tool=AGENT_GATEWAY._tools.get,
                is_write_tool=AGENT_GATEWAY._write_handlers.__contains__, resources=AGENT_GATEWAY.resources,
            ),
            load_provider_settings=lambda: load_dashboard_settings(ConnectionRequest()),
            normalize_provider=normalize_provider_name,
            provider_display_name=provider_display_name,
            provider_requires_api_key=provider_requires_api_key,
            resolve_review_settings=partial(
                reflection_service._resolve_memory_review_settings, provider_model_catalog=PROVIDER_MODEL_CATALOG,
            ),
        ),
        broadcast=EVENT_BUS.broadcast,
        emit_warning=lambda failure_class: DASHBOARD_LOGS.emit_log(
            "warn",
            "agent",
            "Memory Review background run had a bounded failure.",
            {"failureClass": str(failure_class or "runtime")},
        ),
        provider_call=lambda settings, payload, token_cap: invoke_memory_provider(
            settings,
            payload,
            token_cap=token_cap,
        ),
        sub_agent_source_commit_lock=SUB_AGENT_COLLABORATION.source_commit_lock,
    )
)
AGENT_GATEWAY.memory_access.bind_preferences(MEMORY_REVIEW.service.memory_preferences)
del memory_review_idle_gate
app.include_router(build_reflection_router(MEMORY_REVIEW))
MEMORY_REVIEW_BACKGROUND_BLOCKER = partial(
    review_scheduler.memory_review_background_blocker,
    backend_owner_lease=host_lifecycle.BACKEND_OWNER_LEASE,
    approval_transactions=AGENT_GATEWAY.approval_transactions,
    checkpoint_recovery=AGENT_GATEWAY.checkpoint_recovery,
    desktop=AGENT_GATEWAY.desktop,
    runtime_lane_budget=RUNTIME_LANE_BUDGET,
    runtime_sessions=AGENT_GATEWAY.runtime_sessions,
)


MEMORY_RECORDS_ROUTER, MEMORY_CLEAR_ROUTER = build_memory_routers(
    AGENT_GATEWAY.memory_access, EVENT_BUS,
    delete_and_reconcile=partial(reflection_application.delete_memory_and_reconcile, AGENT_GATEWAY.memory, MEMORY_REVIEW),
    clear_and_reconcile=partial(reflection_application.clear_memory_and_reconcile, AGENT_GATEWAY.memory, MEMORY_REVIEW),
)
app.include_router(MEMORY_RECORDS_ROUTER)


chat_actions = chat_application.ChatActions(
    sessions=lambda: getattr(AGENT_GATEWAY, "runtime_sessions", None),
    cancel=AGENT_GATEWAY.turns.cancellation.request_runtime_cancel,
    idle_guard=lambda session, **kwargs: AGENT_GATEWAY.continuations.runtime_session_idle_guard(session, **kwargs),
    broadcast=lambda name, payload: EVENT_BUS.broadcast(name, payload), logs=DASHBOARD_LOGS,
    capture_memory=partial(memory_application.capture_automatic_memory_after_chat_storage,
                           capture=MEMORY_REVIEW.service.capture_automatic_chat_sources),
    notify_review_changed=MEMORY_REVIEW.notify_review_changed,
)
chat_routes.actions = chat_actions
app.include_router(chat_routes.deletion)
app.include_router(MEMORY_CLEAR_ROUTER)


RECHECK_INTERRUPTED_APPLY_RECOVERY = partial(
    recoveries_application.recheck_interrupted_apply_recovery_sync,
    approval_transactions=AGENT_GATEWAY.approval_transactions,
    load_settings=load_dashboard_settings,
    read_archive=AGENT_GATEWAY.checkpoint_recovery.read_recheck_archive_scope,
    probe_import=RECOVERY_READBACK.probe_interrupted_import_readback,
)
REQUEST_CHECKPOINT_RESTORE = partial(
    checkpoints_application.request_restore_checkpoint,
    checkpoint_recovery=AGENT_GATEWAY.checkpoint_recovery,
    create_apply_request=AGENT_GATEWAY.approval_transactions.create_apply_request,
    display_approval=approvals_application.display_approval,
    list_approvals=AGENT_GATEWAY.approval_transactions.list_approvals,
    broadcast=EVENT_BUS.broadcast,
)
REQUEST_INTERRUPTED_RESTORE = partial(
    recoveries_application.request_interrupted_recovery_restore,
    preview_recovery=AGENT_GATEWAY.checkpoint_recovery.preview_interrupted_apply_recovery,
    create_apply_request=AGENT_GATEWAY.approval_transactions.create_apply_request,
    list_approvals=AGENT_GATEWAY.approval_transactions.list_approvals,
    display_approval=approvals_application.display_approval,
    broadcast=EVENT_BUS.broadcast,
)
APPLY_ADJUSTMENT_RESTORE = partial(
    adjustments_application.request_adjustment_restore,
    checkpoint_recovery=AGENT_GATEWAY.checkpoint_recovery,
    create_apply_request=AGENT_GATEWAY.approval_transactions.create_apply_request,
    display_approval=approvals_application.display_approval,
    list_approvals=AGENT_GATEWAY.approval_transactions.list_approvals,
    broadcast=EVENT_BUS.broadcast,
    reason="Apply a selected high-frequency face/shader adjustment checkpoint for A/B comparison.",
)
REQUEST_ADJUSTMENT_RESTORE = partial(
    adjustments_application.request_adjustment_restore,
    checkpoint_recovery=AGENT_GATEWAY.checkpoint_recovery,
    create_apply_request=AGENT_GATEWAY.approval_transactions.create_apply_request,
    display_approval=approvals_application.display_approval,
    list_approvals=AGENT_GATEWAY.approval_transactions.list_approvals,
    broadcast=EVENT_BUS.broadcast,
    reason="Restore a high-frequency face/shader adjustment checkpoint.",
)
app.include_router(approval_routes.build_router(
    list_approvals=AGENT_GATEWAY.approval_transactions.list_approvals,
    display_approval=approvals_application.display_approval,
))
app.include_router(checkpoint_routes.build_router(
    list_checkpoints=AGENT_GATEWAY.checkpoint_recovery.list_checkpoints,
    preview_restore_checkpoint=AGENT_GATEWAY.checkpoint_recovery.preview_restore_checkpoint,
    request_restore_checkpoint=REQUEST_CHECKPOINT_RESTORE,
))
app.include_router(recovery_routes.build_router(
    AGENT_GATEWAY.checkpoint_recovery,
    recheck=RECHECK_INTERRUPTED_APPLY_RECOVERY,
    request_restore=REQUEST_INTERRUPTED_RESTORE,
    broadcast_goal_state=BACKGROUND_GOALS.broadcast_background_goal_state,
    broadcast_recoveries=partial(EVENT_BUS.broadcast, "agentRecoveries"),
))
app.include_router(checkpoint_routes.build_archive_router(
    archive_usage=AGENT_GATEWAY.checkpoint_recovery.checkpoint_archive_usage_summary,
))
app.include_router(adjustment_routes.build_router(
    AGENT_GATEWAY.checkpoint_recovery,
    apply_restore=APPLY_ADJUSTMENT_RESTORE,
    request_restore=REQUEST_ADJUSTMENT_RESTORE,
))



APPROVAL_DECISIONS = approvals_application.ApprovalDecisions(
    transactions=AGENT_GATEWAY.approval_transactions,
    desktop=AGENT_GATEWAY.desktop,
    goals=AGENT_GATEWAY.goal,
    shell=AGENT_GATEWAY.shell,
    continuations=AGENT_GATEWAY.continuations,
    runs=AGENT_GATEWAY.runtime_runs,
    events=EVENT_BUS,
    goal_coordinator=BACKGROUND_GOAL_COORDINATOR,
    background_goals=BACKGROUND_GOALS,
    completion=TURN_COMPLETION,
    owns_external=AGENT_GATEWAY.owns_external_mcp_confirmation,
    decide_external=AGENT_GATEWAY.decide_external_mcp_confirmation,
    notify_pending=_notify_mcp_pending_approval,
    emit_log=DASHBOARD_LOGS.emit_log,
)
app.include_router(approval_routes.build_decisions_router(APPROVAL_DECISIONS))


app.include_router(build_notes_router(AGENT_GATEWAY.instructions, EVENT_BUS))


AGENT_GATEWAY.checkpoint_recovery.bind_project_chat_checkpoint_lock(transcripts.CHAT_TRANSCRIPTS_LOCK)


app.include_router(chat_routes.documents)


HANDOFF_ACTIONS = handoff_application.HandoffActions(AGENT_GATEWAY.instructions, CROSS_SESSION)
app.include_router(build_handoff_fork_router(APP_AUTH, HANDOFF_ACTIONS))
app.include_router(build_handoff_send_router(APP_AUTH, HANDOFF_ACTIONS))
app.include_router(build_handoff_read_router(APP_AUTH, CROSS_SESSION.handoff))
app.include_router(build_handoff_action_router(APP_AUTH, HANDOFF_ACTIONS))


app.include_router(attachment_routes.router)

workspace_projects.PROJECT_LIFECYCLES = ProjectLifecycleService(
    prefs_path=workspace_projects.project_prefs_path(AGENT_GATEWAY.instructions.path),
    receipts_dir=unity_results.DASHBOARD_ARTIFACTS_DIR / "project-lifecycle-receipts",
    template_roots=workspace_projects.project_lifecycle_template_roots(),
)


workspace_projects.PROJECT_CATALOG_REGISTRATIONS = ProjectCatalogRegistrationService(
    receipts_dir=unity_results.DASHBOARD_ARTIFACTS_DIR / "project-catalog-registration-receipts",
    catalog_paths=workspace_projects.project_catalog_registration_paths(),
    alcom_database_paths=workspace_projects.PROJECT_CATALOG_DISCOVERY.discover_alcom_database_paths(),
    alcom_helper_path=TOOLS_DIR / "alcom_litedb_reader" / "vrcforge_alcom_litedb_reader.exe",
)


app.include_router(project_routes.build_project_prefs_router(
    lambda: workspace_projects.project_prefs_path(AGENT_GATEWAY.instructions.path), EVENT_BUS,
))


app.include_router(build_catalog_router(AGENT_GATEWAY.skills))


REQUEST_SUPERVISED_WRITE = with_supervised_write_http_errors(partial(
    supervised_writes.request_supervised_unity_write, approvals=AGENT_GATEWAY.approval_transactions,
))
REQUEST_VISION_CAPTURE = partial(
    capture_application.request_supervised_vision_capture, approvals=AGENT_GATEWAY.approval_transactions,
)

EXTERNAL_CONNECTORS = ExternalConnectors(AGENT_GATEWAY.external_config, AGENT_GATEWAY.skills)
SKILL_PACKAGES = SkillPackages(
    skills=AGENT_GATEWAY.skills,
    app_version=lambda: app.version,
    write_lock=SKILL_PACKAGE_WRITE_LOCK,
    local_state_write_guard=AGENT_GATEWAY.local_state_write_guard,
)


CONNECTOR_MANAGEMENT = ExternalAgentConnections(
    connectors=EXTERNAL_CONNECTORS, workspace=WORKSPACE, checkpoint_recovery=AGENT_GATEWAY.checkpoint_recovery,
    audit=AGENT_GATEWAY.audit, logs=DASHBOARD_LOGS,
)
app.include_router(build_app_connectors_router(CONNECTOR_MANAGEMENT))


app.include_router(build_package_list_router(SKILL_PACKAGES))


app.include_router(build_package_router(SKILL_PACKAGES, request_write=REQUEST_SUPERVISED_WRITE))


app.include_router(build_validation_router(lambda: VALIDATION_DIAGNOSTICS))


app.include_router(tuning_routes.app_avatars)


app.include_router(build_optimization_router(
    lambda: OPTIMIZATION, broadcast_approvals=BROADCAST_CURRENT_APPROVALS,
))


app.include_router(project_routes.build_project_index_router())


app.include_router(build_outfits_router(
    lambda: WARDROBE_OUTFIT_WORKFLOWS, broadcast_approvals=BROADCAST_CURRENT_APPROVALS,
))


app.include_router(build_packages_router(
    lambda: PACKAGE_INSTALL_WORKFLOWS, broadcast_approvals=BROADCAST_CURRENT_APPROVALS,
))


subagent_routes.queries = SUB_AGENT_COLLABORATION
subagent_routes.events = EVENT_BUS
app.include_router(subagent_routes.collection)
app.include_router(subagent_routes.detail)


app.include_router(build_connectors_router(AGENT_GATEWAY.external_config, EXTERNAL_CONNECTORS))
app.include_router(build_external_packages_router(AGENT_GATEWAY.external_config, SKILL_PACKAGES))


def build_unity_dependency_preflight(project_path: Path) -> dict[str, Any]:
    return build_unity_dependency_preflight_report(
        project_path,
        detect_package=PACKAGE_DETECTION.detect,
    )


DIAGNOSTICS = diagnostic_workflow.Diagnostics(
    skills=AGENT_GATEWAY.skills,
    checkpoints=AGENT_GATEWAY.checkpoint_recovery,
    state_root=lambda: AGENT_GATEWAY.instructions.path.parent,
    approvals=AGENT_GATEWAY.approval_transactions,
    gateway_lock=AGENT_GATEWAY._lock,
    local_write_guard=AGENT_GATEWAY.local_state_write_guard,
    runtime_run_path=lambda: AGENT_GATEWAY.runtime_runs.log_path,
    goals=AGENT_GATEWAY.goal,
    progress_path=lambda: AGENT_GATEWAY.progress.log_path,
    questions_path=lambda: AGENT_GATEWAY.questions.log_path,
    subagents=SUB_AGENT_COLLABORATION,
    skill_packages=SKILL_PACKAGES,
    skill_package_lock=SKILL_PACKAGE_WRITE_LOCK,
    artifact_url=lambda path: APP_AUTH.to_artifact_url(path, unity_results.DASHBOARD_ARTIFACTS_DIR),
    config_lock=CONFIG_DOCUMENT_LOCK,
    log_dir=LOG_DIR,
    config_path=CONFIG_PATH,
    external_config=AGENT_GATEWAY.external_config,
    listener_address=host_diagnostics.listener_address,
    gateway_url=lambda: AGENT_GATEWAY.public_base_url,
    lease_owned=lambda: host_lifecycle.BACKEND_OWNER_LEASE.owned,
    version=app.version,
    detect_package=lambda *args: PACKAGE_DETECTION.detect(*args),
    build_health=lambda *args: WORKSPACE.build_agentic_app_health(*args),
    build_bootstrap=lambda **kwargs: WORKSPACE.build_agentic_app_bootstrap_payload(**kwargs),
    readiness_report=DOCTOR_READINESS_REPORT,
    reload_config=PROVIDER_CONFIGURATION.reload_from_disk,
    unity_status=UNITY_STATUS,
    unity_repair_lock=UNITY_MCP_REPAIR_LOCK,
    load_settings=load_dashboard_settings,
    logs=DASHBOARD_LOGS,
    recent_audit_logs=lambda **kwargs: AGENT_GATEWAY.audit.recent_audit_logs(**kwargs),
    data_root_status=settings_workflow.data_root_status_payload,
    settings=DIAGNOSTIC_SETTINGS,
    archive=diagnostic_support.SupportArchive(
        unity_results.DASHBOARD_ARTIFACTS_DIR / "support-bundles", DIAGNOSTIC_PRIVACY, DASHBOARD_LOGS,
    ),
)
DIAGNOSTICS.doctor_service = partial(host_diagnostics.app_doctor_service, DIAGNOSTICS)
app.include_router(diagnostic_routes.build_router(DIAGNOSTICS))


app.include_router(build_external_catalog_router(
    AGENT_GATEWAY.external_config, AGENT_GATEWAY.skills, manifest=AGENT_GATEWAY.build_manifest,
    tool_registry=AGENT_GATEWAY.registry_projection.build_tool_registry, health=AGENT_GATEWAY.build_health,
))


app.include_router(turn_routes.external)


app.include_router(build_external_tools_router(AGENT_GATEWAY.external_config, EXTERNAL_AGENT_REQUESTS))


app.include_router(build_external_logs_router(AGENT_GATEWAY.external_config, AGENT_GATEWAY.audit))


attach_ws(
    app,
    EVENT_BUS,
    validate_request=APP_AUTH.validate_app_request_auth,
    startup_error=host_lifecycle.dashboard_runtime_startup_error,
    hello_snapshot=lambda: WORKSPACE.build_dashboard_socket_payload(),
)


app.include_router(project_routes.build_projects_router(
    APP_AUTH, EVENT_BUS, DASHBOARD_LOGS, lambda: PACKAGE_MANAGER_DISCOVERY.locate(),
))


app.include_router(project_routes.build_project_recycle_router(
    APP_AUTH, EVENT_BUS, DASHBOARD_LOGS,
    partial(projects_application.recycle_project, runs=AGENT_GATEWAY.runtime_runs,
            discard_runtime_session=chat_actions.discard_runtime_session),
    AGENT_GATEWAY.checkpoint_recovery.list_interrupted_apply_recoveries,
))


app.include_router(project_routes.build_project_state_router(
    dashboard_state_snapshot, EVENT_BUS, DASHBOARD_LOGS,
))


app.include_router(build_configuration_router(
    PROVIDER_CONFIGURATION, PROVIDER_MODEL_CATALOG, APP_AUTH, EVENT_BUS, DASHBOARD_LOGS,
    lambda: AGENT_GATEWAY.turns.runtime_planner.work_context_budget,
))


TELEGRAM_APPROVALS = telegram_application.approval_port(AGENT_GATEWAY.approval_transactions, APPROVAL_DECISIONS)
TELEGRAM_ACTIONS = telegram_application.TelegramActions(
    settings=TelegramSettings(runtime_paths.CONFIG_DIR / "telegram.dpapi"), answers=QUESTION_ANSWERS,
    approvals=TELEGRAM_APPROVALS, broadcast=EVENT_BUS.broadcast_from_sync, execute=APP_TURNS.execute,
    configuration=PROVIDER_CONFIGURATION, catalog=PROVIDER_MODEL_CATALOG, load_settings=load_dashboard_settings,
    request_plan=request_llm_plan, provider_requires_key=provider_requires_api_key, compact_context=compact_context,
)
TELEGRAM_SERVICE = TelegramBotService(
    permission_port=telegram_application.permission_port(APP_SETTINGS),
    recovery=ChannelRuntimeRecovery(AGENT_GATEWAY.runtime_runs),
    questions=TelegramBotQuestions(list_pending=TELEGRAM_ACTIONS.pending_questions,
        lookup=TELEGRAM_ACTIONS.lookup_question, answer=TELEGRAM_ACTIONS.answer_question),
    settings=TELEGRAM_ACTIONS.settings,
    database_path=runtime_paths.USER_DATA_DIR / "telegram" / "bot.sqlite3",
    owns_backend=lambda lease=host_lifecycle.BACKEND_OWNER_LEASE: lease.owned,
    monitor_snapshot=TelegramDashboardMonitorMapper(
        load_chats=TELEGRAM_ACTIONS.chat_snapshot,
        list_runs=partial(AGENT_GATEWAY.runtime_runs.list_runs, limit=10),
        unity_status=partial(telegram_application.monitor_unity_status, UNITY_STATUS.build_unity_status_snapshot),
    ).snapshot,
    approval_port=TELEGRAM_APPROVALS,
    runtime_factory=make_telegram_runtime_factory(
        recovery=ChannelRuntimeRecovery(AGENT_GATEWAY.runtime_runs),
        load_chats=TELEGRAM_ACTIONS.chat_snapshot,
        save_chats=TELEGRAM_ACTIONS.save_chats,
        message=TELEGRAM_ACTIONS.runtime_message,
        steer=RUNTIME_QUEUE_PORT.submit_runtime_steer,
        cancel=AGENT_GATEWAY.turns.cancellation.request_runtime_cancel,
        current_config=PROVIDER_CONFIGURATION.current_api_config,
        model_catalog=TELEGRAM_ACTIONS.model_catalog,
        compactor=TELEGRAM_ACTIONS.compact_chat,
        unresolved=TELEGRAM_ACTIONS.session_unresolved,
    ),
)
TURN_COMPLETION.observe_continuation = TELEGRAM_SERVICE.observe_continuation
APP_TURNS.notify_foreground = TELEGRAM_SERVICE.notify_foreground_result
RUNTIME_STATUS.observe_phase = TELEGRAM_SERVICE.observe_runtime_status
APPROVED_CAPTURE_PORTS = unity_capture.ApprovedCapturePorts(
    desktop_capture_lease=AGENT_GATEWAY.desktop.desktop_capture_lease,
    resource_context_id=AGENT_GATEWAY.resources.context.get,
    publish_preview=lambda path, project, binding, context: publish_scene_capture_preview(
        AGENT_GATEWAY.resources.registry, path, project, binding, context,
    ),
    record_capture=TELEGRAM_SERVICE.record_capture,
)
from channel_project_selection import (
    register_channel_project_selection, channel_project_selection_available,
)
register_channel_project_selection(AGENT_GATEWAY.register_tool, AGENT_GATEWAY.continuations.request_runtime_project_selection, TELEGRAM_SERVICE.request_project_selection)
app.include_router(build_telegram_router(
    authorize=APP_AUTH.authenticate_app_request, service=TELEGRAM_SERVICE,
))


app.include_router(build_chatgpt_oauth_router(
    authorize=lambda request: APP_AUTH.authenticate_app_request(request),
    current_config=PROVIDER_CONFIGURATION.current_api_config,
    activate=partial(
        accounts.activate_chatgpt_oauth_config, configuration=PROVIDER_CONFIGURATION,
        broadcast=EVENT_BUS.broadcast, emit_log=DASHBOARD_LOGS.emit_log_async,
    ),
    deactivate=partial(
        accounts.deactivate_chatgpt_account, configuration=PROVIDER_CONFIGURATION,
        broadcast=EVENT_BUS.broadcast, emit_log=DASHBOARD_LOGS.emit_log_async,
    ),
    configuration_change=PROVIDER_CONFIGURATION.configuration_change,
))


app.include_router(build_provider_tools_router(
    PROVIDER_CONFIGURATION, PROVIDER_MODEL_CATALOG, PROVIDER_TESTS, EVENT_BUS, DASHBOARD_LOGS,
))


MCP_SELECTION = McpSelection(PROVIDER_CONFIGURATION, PROVIDER_TESTS, MCP_TRIGGER_SELECTION_RECEIPTS)
selection_routes.selection = MCP_SELECTION
app.include_router(selection_routes.router)


def publish_project_selection_state() -> None:
    EVENT_BUS.broadcast_from_sync("state", dashboard_state_snapshot())


app.include_router(project_routes.build_unity_connection_router(
    load_dashboard_settings, UNITY_STATUS, dashboard_state_snapshot, EVENT_BUS, DASHBOARD_LOGS,
))


app.include_router(tuning_routes.router)


app.include_router(build_wardrobe_http_router(
    lambda: WARDROBE_OUTFIT_WORKFLOWS, request_write=REQUEST_SUPERVISED_WRITE,
))


def shader_vision_protection_service() -> ShaderVisionProtectionService:
    return SHADER_VISION_PROTECTION


app.include_router(build_shader_http_router(shader_vision_protection_service))


app.include_router(build_protection_http_router(shader_vision_protection_service))


app.include_router(build_vision_http_router(shader_vision_protection_service))


def apply_avatar_encryption_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = dict(params or {})
    return unity_protection.call_avatar_encryption_addon("apply", params)


def remove_avatar_encryption_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = dict(params or {})
    return unity_protection.call_avatar_encryption_addon("remove", params)


def apply_shader_material_plan_approved_sync(arguments: dict[str, Any]) -> dict[str, Any]:
    """Execute only the approval-sealed shader call after a fresh fact scan."""
    core_write_started = False
    try:
        request = ShaderMaterialApplyRequest(**arguments)
        evidence = prepared_evidence(arguments)
        if not isinstance(evidence, dict):
            raise RuntimeError("Prepared shader evidence is invalid.")
        state = unity_shaders._prepare_shader_tuning_apply_state(request)
        scope_facts = require_avatar_material_scope(arguments, state["avatarPath"], state.get("scopeInventory"), state["validatedChanges"])
        if evidence.get("avatarPath") != state["avatarPath"]:
            raise RuntimeError("Prepared shader avatar selection drifted after approval.")
        if evidence.get("historyId") != (request.history_id or ""):
            raise RuntimeError("Prepared shader history target drifted after approval.")
        require_exact_shader_evidence(evidence.get("scopeFacts"), scope_facts, "selected material scope")
        tool_name, tool_arguments = prepared_call(arguments, 1)
        if tool_name != "vrc_apply_material_tuning":
            raise RuntimeError("Prepared shader Core call is invalid.")
        if unity_shaders._shader_change_targets(tool_arguments["changes"]) != unity_shaders._shader_change_targets(state["validatedChanges"]):
            raise RuntimeError("Prepared shader target values drifted after approval.")
        core_write_started = True
        result = unity_shaders.apply_shader_material_tuning_direct(state["settings"], state["avatarPath"], tool_arguments["changes"])
        if result.get("ok") is False:
            raise RuntimeError(result.get("error") or "Shader material apply was rejected by Unity Core.")
        require_shader_receipt_avatar(arguments, state["avatarPath"], result)
        applied = unity_shaders.require_shader_apply_readback(result, tool_arguments["changes"])
        skipped = [*state["skippedChanges"], *list(result.get("skipped") or [])]
        backup_changes = unity_shaders.build_shader_restore_changes(applied)
        if backup_changes:
            with SHADER_UNDO_LOCK:
                avatar_tuning.DASHBOARD_RUNTIME.shader_undo_stack.setdefault(state["avatarPath"], []).append(backup_changes)
                undo_depth = len(avatar_tuning.DASHBOARD_RUNTIME.shader_undo_stack.get(state["avatarPath"], []))
        else:
            with SHADER_UNDO_LOCK:
                undo_depth = len(avatar_tuning.DASHBOARD_RUNTIME.shader_undo_stack.get(state["avatarPath"], []))
        committed_warning = ""
        if request.history_id:
            try:
                unity_shaders.mark_shader_tuning_history_applied(request.history_id)
            except Exception as exc:  # Core already committed; do not make retry appear safe.
                committed_warning = f"Unity changes committed, but history metadata was not updated: {exc}"
        response = {
            **unity_shaders.shader_verified_receipt_fields(result),
            "ok": True,
            "avatarPath": state["avatarPath"],
            "result": result,
            "appliedChanges": applied,
            "skippedChanges": skipped,
            "warnings": state["warnings"],
            "undoDepth": undo_depth,
        }
        if committed_warning:
            response.update({"committed": True, "committedWithWarning": True, "warning": committed_warning})
        return response
    except (RuntimeError, UnityMcpError, ValueError) as exc:
        DASHBOARD_LOGS.emit_log("error", "shader", "Failed to apply shader material tuning.", {"error": str(exc)})
        if not core_write_started:
            exc = AgentGatewayError(
                str(exc),
                cause_code="prepared_shader_prewrite_rejected",
                failure_layer="external_mcp_write_execution",
                failure_phase="before_unity_core_call",
                operation_kind="write",
                tool="vrcforge_apply_shader_tuning",
                tool_routing_started=False,
                mutation_started=False,
                committed=False,
                commit_state="not_started",
            )
        raise to_http_exception(exc) from exc


def restore_shader_material_plan_approved_sync(arguments: dict[str, Any]) -> dict[str, Any]:
    try:
        from prepared_shader_tuning_writes import _arguments_with_effective_target
        arguments = _arguments_with_effective_target(arguments)
        request = ShaderMaterialRestoreRequest(**arguments)
        evidence = prepared_evidence(arguments)
        if not isinstance(evidence, dict):
            raise RuntimeError("Prepared shader restore evidence is invalid.")
        avatar_path = (request.avatar_path or avatar_tuning.DASHBOARD_RUNTIME.current_avatar_path or "").strip()
        if avatar_path != evidence.get("avatarPath"):
            raise RuntimeError("Prepared shader restore avatar drifted after approval.")
        with SHADER_UNDO_LOCK:
            stack = avatar_tuning.DASHBOARD_RUNTIME.shader_undo_stack.get(avatar_path) or []
            has_scope = arguments.get("executionTarget") is not None
            tool_name, tool_arguments = prepared_call(arguments, 1 if has_scope else 0)
            if tool_name != "vrc_apply_material_tuning" or tool_arguments.get("avatarPath") != avatar_path:
                raise RuntimeError("Prepared shader restore Core call is invalid.")
            restore_changes = tool_arguments["changes"]
            require_avatar_material_scope(arguments, avatar_path)
            scope_facts = None
            if arguments.get("executionTarget") is not None:
                scan_arguments = shader_scope_scan_arguments(avatar_path, restore_changes)
                scan_tool, sealed_scan = prepared_call(arguments, 0)
                if scan_tool != "vrc_scan_avatar_materials":
                    raise RuntimeError("Prepared shader restore scope scan is invalid.")
                require_exact_shader_evidence(sealed_scan, scan_arguments, "restore scope scan")
                inventory = unity_shaders.scan_shader_materials_direct(load_dashboard_settings(request), avatar_path,
                    material_ids=scan_arguments["materialIds"], include_textures=False)
                scope_facts = require_avatar_material_scope(arguments, avatar_path, inventory, restore_changes)
            settings = load_dashboard_settings(request)
            result = unity_shaders.apply_shader_material_tuning_direct(settings, avatar_path, restore_changes)
            if result.get("ok") is False:
                raise RuntimeError(result.get("error") or "Shader material restore was rejected by Unity Core.")
            require_shader_receipt_avatar(arguments, avatar_path, result)
            applied = unity_shaders.require_shader_apply_readback(result, restore_changes)
            skipped = list(result.get("skipped") or [])
            # A failed Core call leaves the undo point intact.  Only success consumes it.
            for index in range(len(stack) - 1, -1, -1):
                if stack[index] == restore_changes:
                    del stack[index]
                    break
            undo_depth = len(stack)
        return {**unity_shaders.shader_verified_receipt_fields(result), "ok": True, "avatarPath": avatar_path, "result": result, "restoredChanges": applied, "skippedChanges": skipped, "undoDepth": undo_depth}
    except (RuntimeError, UnityMcpError, ValueError) as exc:
        DASHBOARD_LOGS.emit_log("error", "shader", "Failed to restore shader material tuning.", {"error": str(exc)})
        raise to_http_exception(exc) from exc


def _apply_saved_shader_tuning_approved_sync(arguments: dict[str, Any], source_type: str) -> dict[str, Any]:
    try:
        request = ShaderMaterialPlanRequest(**arguments)
        evidence = prepared_evidence(arguments)
        if not isinstance(evidence, dict) or evidence.get("sourceType") != source_type:
            raise RuntimeError("Prepared saved shader evidence is invalid.")
        source_id, saved_payload = unity_shaders._saved_shader_source_from_arguments(arguments, source_type)
        if source_id != evidence.get("sourceId"):
            raise RuntimeError("Prepared saved shader source record drifted after approval.")
        linked_history_id = str(evidence.get("linkedHistoryId") or "")
        state = unity_shaders._prepare_saved_shader_tuning_state(request, saved_payload, source_type)
        scope_facts = require_avatar_material_scope(arguments, state["avatarPath"], state.get("scopeInventory"), state["validatedChanges"])
        if state["avatarPath"] != evidence.get("avatarPath"):
            raise RuntimeError("Prepared saved shader avatar selection drifted after approval.")
        require_exact_shader_evidence(evidence.get("scopeFacts"), scope_facts, "selected material scope")
        tool_name, tool_arguments = prepared_call(arguments)
        if tool_name != "vrc_apply_material_tuning":
            raise RuntimeError("Prepared saved shader Core call is invalid.")
        if unity_shaders._shader_change_targets(tool_arguments["changes"]) != unity_shaders._shader_change_targets(state["validatedChanges"]):
            raise RuntimeError("Prepared shader target values drifted after approval.")
        result = unity_shaders.apply_shader_material_tuning_direct(state["settings"], state["avatarPath"], tool_arguments["changes"])
        if result.get("ok") is False:
            raise RuntimeError(result.get("error") or "Saved shader replay was rejected by Unity Core.")
        require_shader_receipt_avatar(arguments, state["avatarPath"], result)
        applied = unity_shaders.require_shader_apply_readback(result, tool_arguments["changes"])
        restore_changes = unity_shaders.build_shader_restore_changes(applied)
        if restore_changes:
            with SHADER_UNDO_LOCK:
                avatar_tuning.DASHBOARD_RUNTIME.shader_undo_stack.setdefault(state["avatarPath"], []).append(restore_changes)
                undo_depth = len(avatar_tuning.DASHBOARD_RUNTIME.shader_undo_stack.get(state["avatarPath"], []))
        else:
            with SHADER_UNDO_LOCK:
                undo_depth = len(avatar_tuning.DASHBOARD_RUNTIME.shader_undo_stack.get(state["avatarPath"], []))
        metadata_warning = unity_shaders._mark_saved_shader_metadata(source_type, source_id, linked_history_id)
        response = {
            **unity_shaders.shader_verified_receipt_fields(result),
            "ok": True,
            "sourceType": source_type,
            "avatarPath": state["avatarPath"],
            "result": result,
            "appliedChanges": applied,
            "skippedChanges": [*state["skippedChanges"], *list(result.get("skipped") or [])],
            "warnings": state["warnings"],
            "undoDepth": undo_depth,
        }
        if metadata_warning:
            response.update({"committed": True, "committedWithWarning": True, "warning": metadata_warning})
        return response
    except (RuntimeError, UnityMcpError, ValueError) as exc:
        DASHBOARD_LOGS.emit_log("error", "shader", "Failed to apply saved shader tuning.", {"error": str(exc)})
        raise to_http_exception(exc) from exc


def reapply_shader_tuning_history_approved_sync(arguments: dict[str, Any]) -> dict[str, Any]:
    return _apply_saved_shader_tuning_approved_sync(arguments, "history")


def apply_shader_tuning_preset_approved_sync(arguments: dict[str, Any]) -> dict[str, Any]:
    return _apply_saved_shader_tuning_approved_sync(arguments, "preset")


def _execute_prepared_scene_view_capture(
    arguments: dict[str, Any],
    request: VisionCaptureRequest | VisionCaptureMultiRequest,
    expected_calls: list[tuple[str, dict[str, Any]]],
    angles: list[str],
) -> dict[str, Any]:
    settings = load_dashboard_settings(request)
    captures: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    first_failure: dict[str, Any] | None = None
    active_plan = current_approved_unity_execution()
    start_index = int(getattr(active_plan, "next_index", 0) or 0) if active_plan is not None else 0
    for index, (expected_tool, expected_arguments) in enumerate(expected_calls):
        tool_name, tool_arguments = prepared_call(arguments, index)
        if tool_name != expected_tool or tool_arguments != expected_arguments:
            raise RuntimeError("Prepared screenshot Core call drifted after approval.")
        if index < start_index:
            prior_path = Path(expected_arguments["outputPath"]).resolve()
            if prior_path.is_file() and prior_path.stat().st_size > 0:
                captures.append({
                    "imagePath": str(prior_path),
                    "imageUrl": APP_AUTH.to_artifact_url(str(prior_path), unity_results.DASHBOARD_ARTIFACTS_DIR),
                    "capture": {"imagePath": str(prior_path)},
                    "rotation": {},
                    "captureScope": str(expected_arguments["captureScope"]).strip().lower(),
                    **({"angle": angles[index]} if angles else {}),
                })
            continue
        result = invoke_unity_mcp(settings, tool_name, tool_arguments, preserve_tool_error=True)
        payload = ensure_dict_payload(backend_values.extract_tool_result_payload(result), "vision capture")
        if result.exit_code != 0 or payload.get("ok") is False or payload.get("success") is False:
            payload.setdefault("ok", False)
            payload.setdefault("status", "failed")
            failure_angle = angles[index] if angles else None
            failure_record = {
                "index": index,
                **({"angle": failure_angle} if failure_angle else {}),
                "result": payload,
            }
            failures.append(failure_record)
            if first_failure is None:
                first_failure = payload
            if active_plan is not None:
                break
            continue
        image_path = str(payload.get("imagePath") or expected_arguments["outputPath"])
        approved_path = Path(expected_arguments["outputPath"]).resolve()
        returned_path = Path(image_path).resolve()
        if os.path.normcase(str(returned_path)) != os.path.normcase(str(approved_path)):
            raise RuntimeError("Unity returned a screenshot path outside the approved capture plan.")
        if not approved_path.is_file() or approved_path.stat().st_size <= 0:
            raise RuntimeError("Unity did not create the approved screenshot artifact.")
        image_path = str(approved_path)
        reported_rotation: dict[str, float] = {}
        if expected_arguments.get("cameraMode") != "free":
            for field in ("pitch", "yaw", "roll"):
                expected_value = float(expected_arguments[field])
                reported_value = float(payload.get(field, expected_value))
                if not math.isclose(reported_value, expected_value, rel_tol=0.0, abs_tol=0.0001):
                    raise RuntimeError(f"Unity returned screenshot {field} outside the approved capture plan.")
                reported_rotation[field] = reported_value
        reported_scope = str(payload.get("captureScope") or expected_arguments["captureScope"]).strip().lower()
        if reported_scope != expected_arguments["captureScope"]:
            raise RuntimeError("Unity returned a screenshot scope outside the approved capture plan.")
        camera_evidence = unity_capture._require_camera_evidence(payload, expected_arguments)
        capture = {
            "imagePath": image_path,
            "imageUrl": APP_AUTH.to_artifact_url(image_path, unity_results.DASHBOARD_ARTIFACTS_DIR),
            "capture": payload,
            "rotation": reported_rotation,
            "captureScope": reported_scope,
        }
        if camera_evidence is not None:
            capture["cameraEvidence"] = camera_evidence
        if angles:
            angle = angles[index]
            capture["angle"] = angle
        captures.append(capture)
        # The approved capture owner publishes immutable pixels. Native input
        # only receives the receipt, never an arbitrary filesystem path.
        execution = current_approved_unity_execution()
        binding = execution.diagnostic_context() if execution else {}
        context_id = APPROVED_CAPTURE_PORTS.resource_context_id()
        if context_id and binding.get("sessionId") and binding.get("approvalId"):
            capture["preview"] = APPROVED_CAPTURE_PORTS.publish_preview(
                approved_path,
                str(settings.unity_project_path), binding, context_id,
            )
    if first_failure is not None:
        failure = dict(first_failure)
        failure["captures"] = captures
        failure["failures"] = failures
        failure["completedCount"] = len(captures)
        failure["failedCount"] = len(failures)
        return failure
    if not captures:
        raise RuntimeError("Prepared screenshot plan contains no Core calls.")
    avatar_tuning.DASHBOARD_RUNTIME.latest_screenshot_path = captures[0]["imagePath"]
    avatar_tuning.DASHBOARD_RUNTIME.latest_screenshot_url = captures[0]["imageUrl"]
    # Retain this approved execution's bytes, never another session's latest image.
    try:
        execution = current_approved_unity_execution()
        binding = execution.diagnostic_context() if execution else {}
        session, approval = binding.get("sessionId"), binding.get("approvalId")
        image_path = Path(captures[0]["imagePath"])
        if session and approval and image_path.resolve().parent == unity_capture._vision_capture_output_path("preview.png").parent:
            with image_path.open("rb") as preview_handle:
                image = preview_handle.read(8 * 1024 * 1024 + 1)
            APPROVED_CAPTURE_PORTS.record_capture(project=str(load_dashboard_settings(request).unity_project_path),
                session=str(session), approval=str(approval), image=image)
    except Exception:
        DASHBOARD_LOGS.emit_log("warn", "telegram", "Approved capture could not be retained for remote preview.", {})
    return {"ok": True, "captures": captures}


def capture_avatar_screenshot_approved_sync(arguments: dict[str, Any]) -> dict[str, Any]:
    request_arguments = {
        key: value
        for key, value in arguments.items()
        if key not in {"rotation", "executionTarget"} and not key.startswith("_vrcforge_")
    }
    request = VisionCaptureRequest(**request_arguments)
    angle = normalize_capture_angles([request.angle])[0] if request.angle else None
    expected = unity_capture._scene_view_capture_call(
        request,
        unity_capture._vision_capture_output_path("vision_capture.png"),
        angle=angle,
    )
    with APPROVED_CAPTURE_PORTS.desktop_capture_lease():
        payload = _execute_prepared_scene_view_capture(
            arguments,
            request,
            [("vrc_capture_scene_view", expected)],
            [angle] if angle else [],
        )
    if payload.get("ok") is False:
        return payload
    capture = payload["captures"][0]
    DASHBOARD_LOGS.emit_log("success", "vision", "Screenshot captured through approval.", {"imagePath": capture["imagePath"]})
    return {
        "ok": True,
        "mutationStarted": True,
        "committed": True,
        "commitState": "complete",
        "commitStateKnown": True,
        "readbackVerified": True,
        **capture,
    }


def capture_avatar_multi_screenshot_approved_sync(arguments: dict[str, Any]) -> dict[str, Any]:
    request_arguments = {
        key: value
        for key, value in arguments.items()
        if key != "executionTarget" and not key.startswith("_vrcforge_")
    }
    request = VisionCaptureMultiRequest(**request_arguments)
    angles = normalize_capture_angles(request.angles)
    expected_calls = [
        ("vrc_capture_scene_view", unity_capture._scene_view_capture_call(request, unity_capture._vision_capture_output_path(f"vision_{angle}.png"), angle=angle))
        for angle in angles
    ]
    payload = _execute_prepared_scene_view_capture(arguments, request, expected_calls, angles)
    if payload.get("ok") is False:
        return payload
    settings = load_dashboard_settings(request)
    execution_plan = current_approved_unity_execution()
    execution_context = execution_plan.diagnostic_context() if execution_plan else {}
    binding = {
        key: str(execution_context.get(key) or "").strip()
        for key in ("taskId", "sessionId", "approvalId", "requestedActionId")
    }
    capability = (
        vision_audit.MANAGED_VISUAL_CAPTURE_AUTHORITY.issue(
            payload["captures"],
            project_path=settings.unity_project_path,
            avatar_path=request.avatar_path,
            binding=binding,
        )
        if all(binding.values())
        else {}
    )
    DASHBOARD_LOGS.emit_log("success", "vision", "Multi-angle screenshots captured through approval.", {"angles": angles, "count": len(payload["captures"])})
    return {
        "mutationStarted": True,
        "committed": True,
        "commitState": "complete",
        "commitStateKnown": True,
        "readbackVerified": True,
        **payload,
        **capability,
        "data": (
            {
                "captureReceipt": capability["captureReceipt"],
                "captureEvidenceId": capability["captureEvidenceId"],
                "angles": capability["angles"],
            }
            if capability
            else {"angles": angles}
        ),
    }


@with_unity_http_errors
def audit_managed_avatar_multi_screenshot_for_agent(
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Consume a receipt only from the in-process task that owns it."""

    arguments = dict(params or {})
    task_seed, runtime_session_id = AGENT_GATEWAY.turns.scope.consume_runtime_task_link(arguments)
    if not task_seed or not runtime_session_id:
        raise RuntimeError("Managed visual evidence requires its owning Runtime task.")
    task_id = str(task_seed.get("taskId") or "").strip()
    seeded_session_id = str(task_seed.get("sessionId") or "").strip()
    capture_action_ids = [
        str(item or "").strip()
        for item in list(task_seed.get("managedVisualCaptureActionIds") or [])[:2]
        if str(item or "").strip()
    ]
    if not task_id or not seeded_session_id or seeded_session_id != runtime_session_id:
        raise RuntimeError("Managed visual evidence task identity is invalid.")
    if not capture_action_ids:
        raise RuntimeError("Managed visual evidence is not bound to a completed capture action.")
    try:
        request = ManagedVisionAuditMultiRequest(**arguments)
    except ValidationError as exc:
        return {
            "ok": False, "errorCode": "invalid_tool_arguments", "error": str(exc),
            "failurePhase": "argument_validation", "retryable": True,
            "captureReceiptConsumed": False,
            "mutationStarted": False, "committed": False, "commitState": "not_started",
        }
    return vision_audit.audit_managed_avatar_multi_screenshot_sync(
        request,
        task_binding={
            "taskId": task_id,
            "sessionId": runtime_session_id,
            "captureActionIds": capture_action_ids,
        },
    )


AGENT_GATEWAY.turns.vision_analyze_fn = vision_audit.PROVIDER_VISION.analyze


def _workspace_project_snapshot() -> dict[str, Any]:
    catalogue_scan = workspace_projects.scan_project_catalogues()
    running = workspace_processes.discover_running_unity_projects()
    registered_paths = projects_application.registered_project_paths()
    status = workspace_readiness.CURRENT_UNITY_STATUS
    if status is None:
        try:
            settings = load_dashboard_settings(ConnectionRequest(settings_path=str(workspace_selection.DASHBOARD_STATE.settings_path)))
            status = UNITY_STATUS.build_unity_status_snapshot(settings)
        except Exception:  # Discovery can still report registered projects while the Editor is unavailable.
            status = None
    return workspace_projects.build_project_snapshot_payload(catalogue_scan, registered_paths, running, status)


def _initial_workspace_selection() -> workspace_selection.DashboardState:
    settings_path = runtime_paths.RUNTIME_SETTINGS_PATH
    settings = load_runtime_settings_safely(
        settings_path,
        llm_override=PROVIDER_CONFIGURATION.serialize_api_config(include_secret=True, include_context_window=False),
        loader=load_settings,
    )
    return workspace_selection.load_initial_dashboard_state(
        settings_path, settings, read_runtime_settings_document_safely(settings_path),
    )


def get_unitypackage_import_status_sync(params: dict[str, Any]) -> dict[str, Any]:
    payload = unity_job_status._read_unitypackage_import_status_sync(params)
    if payload.get("status") == "completed":
        reconciled = AGENT_GATEWAY.approval_transactions.reconcile_unitypackage_import_recovery(params, payload)
        if reconciled:
            payload["reconciledRecoveries"] = reconciled
    return payload


SETUP_OUTFIT_POLL_LANE = "app_setup_outfit_poll"


UNITY_CONSOLE_COMPLETION_VERIFIER = UnityConsoleCompletionVerifier(unity_job_status.read_agent_compile_errors)
unity_checkpoint_io.load_dashboard_settings = load_dashboard_settings
unity_checkpoint_io.UNITY_CONSOLE_COMPLETION_VERIFIER = UNITY_CONSOLE_COMPLETION_VERIFIER
unity_approved_writes.load_dashboard_settings = load_dashboard_settings
unity_approved_writes.UNITY_CONSOLE_COMPLETION_VERIFIER = UNITY_CONSOLE_COMPLETION_VERIFIER
unity_approved_writes.VRCFORGE_UNITY_MCP_WRITE_ALLOWLIST = VRCFORGE_UNITY_MCP_WRITE_ALLOWLIST
unity_backup.load_dashboard_settings = load_dashboard_settings
unity_backup.DASHBOARD_LOGS = DASHBOARD_LOGS
unity_checkpoint_footprint.load_dashboard_settings = load_dashboard_settings
unity_checkpoint_footprint.lookup_write_handler = AGENT_GATEWAY.approval_transactions.registered_write_handler
unity_checkpoint_footprint.REQUIRED_VRCFORGE_UNITY_TOOLS = REQUIRED_VRCFORGE_UNITY_TOOLS




def preview_material_shader_assignment_sync(params: dict[str, Any]) -> dict[str, Any]:
    _arguments, preview = unity_approved_writes.prepare_unity_mcp_write_request(
        build_material_shader_wrapper_arguments(params or {}),
        None,
    )
    return {"ok": True, "preview": preview}


def prepare_material_shader_assignment_request(
    params: dict[str, Any],
    caller_preview: Any,
) -> tuple[dict[str, Any], Any]:
    """Bind one direct material-shader atom to its authoritative Core preview."""

    return unity_approved_writes.prepare_unity_mcp_write_request(
        build_material_shader_wrapper_arguments(params or {}),
        caller_preview,
    )


def preview_material_variant_flatten_sync(params: dict[str, Any]) -> dict[str, Any]:
    _arguments, preview = unity_approved_writes.prepare_unity_mcp_write_request(build_material_variant_flatten_wrapper_arguments(params or {}), None)
    return {"ok": True, "preview": preview}


def prepare_material_variant_flatten_request(params: dict[str, Any], caller_preview: Any) -> tuple[dict[str, Any], Any]:
    return unity_approved_writes.prepare_unity_mcp_write_request(build_material_variant_flatten_wrapper_arguments(params or {}), caller_preview)


def preview_material_texture_assignment_sync(params: dict[str, Any]) -> dict[str, Any]:
    _arguments, preview = unity_approved_writes.prepare_unity_mcp_write_request(
        build_material_texture_wrapper_arguments(params or {}),
        None,
    )
    return {"ok": True, "preview": preview}


def prepare_material_texture_assignment_request(
    params: dict[str, Any],
    caller_preview: Any,
) -> tuple[dict[str, Any], Any]:
    return unity_approved_writes.prepare_unity_mcp_write_request(
        build_material_texture_wrapper_arguments(params or {}),
        caller_preview,
    )


def preview_renderer_material_slot_sync(params: dict[str, Any]) -> dict[str, Any]:
    _arguments, preview = unity_approved_writes.prepare_unity_mcp_write_request(
        build_renderer_material_slot_wrapper_arguments(params or {}),
        None,
    )
    return {"ok": True, "preview": preview}


def prepare_renderer_material_slot_request(
    params: dict[str, Any],
    caller_preview: Any,
) -> tuple[dict[str, Any], Any]:
    request = dict(params or {})
    return unity_approved_writes.prepare_unity_mcp_write_request(
        build_renderer_material_slot_wrapper_arguments(request),
        caller_preview,
    )


def preview_scene_object_copy_sync(params: dict[str, Any], tool_name: str) -> dict[str, Any]:
    try:
        _arguments, preview = unity_approved_writes.prepare_unity_mcp_write_request(
            build_scene_object_copy_wrapper_arguments(params or {}, tool_name),
            None,
        )
        return {"ok": True, "preview": preview}
    except AgentGatewayError as exc:
        details = dict(getattr(exc, "details", {}) or {})
        if details:
            return {"ok": False, **details}
        raise


def preview_project_asset_copy_sync(params: dict[str, Any]) -> dict[str, Any]:
    try:
        _arguments, preview = unity_approved_writes.prepare_unity_mcp_write_request(
            build_project_asset_copy_wrapper_arguments(params or {}),
            None,
        )
        return {"ok": True, "preview": preview}
    except AgentGatewayError as exc:
        details = dict(getattr(exc, "details", {}) or {})
        if details:
            return {"ok": False, **details}
        raise


def preview_scene_asset_duplicate_sync(params: dict[str, Any]) -> dict[str, Any]:
    try:
        _arguments, preview = unity_approved_writes.prepare_unity_mcp_write_request(
            build_scene_asset_duplicate_wrapper_arguments(params or {}),
            None,
        )
        return {"ok": True, "preview": preview}
    except AgentGatewayError as exc:
        details = dict(getattr(exc, "details", {}) or {})
        if details:
            return {"ok": False, **details}
        raise


def duplicate_project_asset_sync(params: dict[str, Any]) -> dict[str, Any]:
    """Execute the bound create-new project-asset copy Core tool."""

    request = dict(params or {})
    tool_name = str(request.get("toolName") or request.get("tool_name") or "").strip()
    if tool_name != PROJECT_ASSET_COPY_TOOL:
        return {
            "ok": False,
            "schema": "vrcforge.project_asset_copy.v1",
            "failureLayer": "gateway_validation",
            "errorCode": "invalid_tool_name",
            "error": "Project asset copy requires the vrc_duplicate_project_asset binding.",
            "mutationStarted": False,
            "committed": False,
            "commitState": "not_started",
            "requestMayHaveCommitted": False,
            "checkpointRecoveryRequired": False,
        }
    return unity_approved_writes.unity_mcp_write_sync(request)


def duplicate_scene_asset_sync(params: dict[str, Any]) -> dict[str, Any]:
    """Execute the bound create-new scene duplicate/open Core tool."""

    request = dict(params or {})
    tool_name = str(request.get("toolName") or request.get("tool_name") or "").strip()
    if tool_name != SCENE_ASSET_DUPLICATE_TOOL:
        return {
            "ok": False,
            "schema": "vrcforge.scene_asset_duplicate.v1",
            "failureLayer": "gateway_validation",
            "errorCode": "invalid_tool_name",
            "error": "Scene duplicate requires the vrc_duplicate_scene_asset binding.",
            "mutationStarted": False,
            "committed": False,
            "commitState": "not_started",
            "requestMayHaveCommitted": False,
            "checkpointRestoreRequired": False,
        }
    return unity_approved_writes.unity_mcp_write_sync(request)


def preview_texture_import_settings_sync(params: dict[str, Any]) -> dict[str, Any]:
    _arguments, preview = unity_approved_writes.prepare_unity_mcp_write_request(
        build_texture_import_settings_wrapper_arguments(params or {}),
        None,
    )
    return {"ok": True, "preview": preview}


def prepare_texture_import_settings_request(
    params: dict[str, Any],
    caller_preview: Any,
) -> tuple[dict[str, Any], Any]:
    """Bind one external atomic texture-import write to the Core preview receipt."""

    return unity_approved_writes.prepare_unity_mcp_write_request(
        build_texture_import_settings_wrapper_arguments(params or {}),
        caller_preview,
    )


def preview_model_import_settings_sync(params: dict[str, Any]) -> dict[str, Any]:
    _arguments, preview = unity_approved_writes.prepare_unity_mcp_write_request(
        build_model_import_settings_wrapper_arguments(params or {}),
        None,
    )
    return {"ok": True, "preview": preview}


def prepare_model_import_settings_request(
    params: dict[str, Any],
    caller_preview: Any,
) -> tuple[dict[str, Any], Any]:
    """Bind one model importer setting to its authoritative Core preview."""

    return unity_approved_writes.prepare_unity_mcp_write_request(
        build_model_import_settings_wrapper_arguments(params or {}),
        caller_preview,
    )


def preview_constraint_sources_sync(params: dict[str, Any]) -> dict[str, Any]:
    _arguments, preview = unity_approved_writes.prepare_unity_mcp_write_request(
        build_constraint_source_wrapper_arguments(params or {}),
        None,
    )
    return {"ok": True, "preview": preview}


def prepare_constraint_sources_request(
    params: dict[str, Any],
    caller_preview: Any,
) -> tuple[dict[str, Any], Any]:
    """Bind one direct constraint-source atom to its authoritative Core preview."""

    return unity_approved_writes.prepare_unity_mcp_write_request(
        build_constraint_source_wrapper_arguments(params or {}),
        caller_preview,
    )


def prepare_scene_object_prefab_request(
    params: dict[str, Any],
    caller_preview: Any,
) -> tuple[dict[str, Any], Any]:
    """Bind one create-new scene-object prefab atom to its authoritative preview."""

    return unity_approved_writes.prepare_unity_mcp_write_request(
        build_scene_object_copy_wrapper_arguments(
            params or {},
            SAVE_SCENE_OBJECT_AS_PREFAB_TOOL,
        ),
        caller_preview,
    )


def preview_component_feature_sync(params: dict[str, Any]) -> dict[str, Any]:
    _arguments, preview = unity_approved_writes.prepare_unity_mcp_write_request(
        build_component_feature_wrapper_arguments(params or {}),
        None,
    )
    return {"ok": True, "preview": preview}


def prepare_component_feature_request(
    params: dict[str, Any],
    caller_preview: Any,
) -> tuple[dict[str, Any], Any]:
    """Bind one external VRCFury feature write to the Core preview receipt."""

    return unity_approved_writes.prepare_unity_mcp_write_request(
        build_component_feature_wrapper_arguments(params or {}),
        caller_preview,
    )


def preview_parameter_bit_packing_sync(params: dict[str, Any]) -> dict[str, Any]:
    _arguments, preview = unity_approved_writes.prepare_unity_mcp_write_request(
        build_parameter_bit_packing_wrapper_arguments(params or {}),
        None,
    )
    return {"ok": True, "preview": preview}


def prepare_parameter_bit_packed_clone_request(
    params: dict[str, Any],
    caller_preview: Any,
) -> tuple[dict[str, Any], Any]:
    """Bind one source-preserving packed-clone atom to its authoritative preview."""

    return unity_approved_writes.prepare_unity_mcp_write_request(
        build_parameter_bit_packing_wrapper_arguments(params or {}),
        caller_preview,
    )


def preview_atomic_reference_rename_sync(params: dict[str, Any]) -> dict[str, Any]:
    _arguments, preview = unity_approved_writes.prepare_unity_mcp_write_request(
        build_atomic_reference_rename_wrapper_arguments(params or {}),
        None,
    )
    return {"ok": True, "preview": preview}


def prepare_atomic_reference_rename_request(
    params: dict[str, Any],
    caller_preview: Any,
) -> tuple[dict[str, Any], Any]:
    """Bind one complete reference-migration atom to its authoritative preview."""

    return unity_approved_writes.prepare_unity_mcp_write_request(
        build_atomic_reference_rename_wrapper_arguments(params or {}),
        caller_preview,
    )




VALIDATION_DELTA_SEVERITIES = ("Error", "Warning", "Suggestion", "Info", "Ignored")


















def gesture_manager_status_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    include_parameters = bool(params.get("include_parameters", params.get("includeParameters", False)))
    parameter_names = params.get("parameter_names", params.get("parameterNames", []))
    if not isinstance(parameter_names, list):
        return {
            "ok": False,
            "errorCode": "gesture_manager_parameter_names_invalid",
            "error": "parameterNames must be an array of exact parameter names.",
            "failureLayer": "external_tool_arguments",
            "failurePhase": "argument_validation",
            "toolRoutingStarted": False,
            "mutationStarted": False,
            "committed": False,
            "commitState": "not_started",
            "commitStateKnown": True,
        }
    parameter_names = [str(item).strip() for item in parameter_names if str(item).strip()]
    if len(parameter_names) > 128:
        return {
            "ok": False,
            "errorCode": "gesture_manager_parameter_names_too_many",
            "error": "parameterNames accepts at most 128 exact names per call.",
            "failureLayer": "external_tool_arguments",
            "failurePhase": "argument_validation",
            "toolRoutingStarted": False,
            "mutationStarted": False,
            "committed": False,
            "commitState": "not_started",
            "commitStateKnown": True,
        }
    parameter_prefix = str(params.get("parameter_prefix", params.get("parameterPrefix", "")) or "").strip()
    if len(parameter_prefix) > 256:
        return {
            "ok": False,
            "errorCode": "gesture_manager_parameter_prefix_too_long",
            "error": "parameterPrefix accepts at most 256 characters.",
            "failureLayer": "external_tool_arguments",
            "failurePhase": "argument_validation",
            "toolRoutingStarted": False,
            "mutationStarted": False,
            "committed": False,
            "commitState": "not_started",
            "commitStateKnown": True,
        }
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(
                settings,
                "vrc_capture_scene_view",
                {
                    "statusOnly": True,
                    "requirePlayMode": False,
                    "avatarPath": str(params.get("avatar_path") or params.get("avatarPath") or ""),
                    "includeGestureManagerParameters": include_parameters,
                    "gestureManagerParameterNames": parameter_names,
                    "gestureManagerParameterPrefix": parameter_prefix,
                },
                preserve_tool_error=True,
            )
        ),
        "Gesture Manager runtime status",
    )
    status = payload.get("gestureManager")
    if not isinstance(status, dict):
        return {
            "ok": False,
            "errorCode": "gesture_manager_runtime_status_unavailable",
            "error": "The running Unity Core does not expose Gesture Manager runtime status.",
            "failureLayer": "unity_core_capability",
            "failurePhase": "runtime_status_read",
            "toolRoutingStarted": True,
            "mutationStarted": False,
            "committed": False,
            "commitState": "not_started",
            "commitStateKnown": True,
            "captureStatus": payload,
        }
    requested_avatar = str(params.get("avatar_path") or params.get("avatarPath") or "").strip("/")
    if requested_avatar:
        managers = [
            item for item in status.get("managers", [])
            if isinstance(item, dict)
            and str(item.get("avatarPath") or "").strip("/") == requested_avatar
        ]
        status = {**status, "managerCount": len(managers), "detected": bool(managers), "managers": managers}
    result = {"ok": True, **status}
    AGENT_GATEWAY.approval_transactions.reconcile_gesture_manager_pending_recovery(params, result)
    return result


from editor_state_completion import (
    bound_editor_readback,
    fresh_play_mode_readback_arguments,
    verified_editor_receipt,
)


def gesture_manager_enter_play_mode_finalize(
    arguments: dict[str, Any],
    _baseline: dict[str, Any],
    result: Any,
) -> dict[str, Any]:
    """Wait outside the one-use Core plan and return only GM connection identity."""

    initial = dict(result) if isinstance(result, dict) else {"ok": False, "error": str(result)}
    if initial.get("ok") is False:
        return initial

    avatar_path = str(
        arguments.get("avatar_path") or arguments.get("avatarPath") or initial.get("avatarPath") or ""
    ).strip("/")
    deadline = time.monotonic() + unity_observation.GESTURE_MANAGER_ENTER_PLAY_MODE_TIMEOUT_SECONDS
    last_status: dict[str, Any] = {}
    last_exception: UnityMcpError | None = None
    while time.monotonic() <= deadline:
        try:
            # Entering Play Mode can domain-reload Unity and replace only the
            # Core instance identity.  Refresh the project-scoped target before
            # readback so the postcondition validates the live Core, while the
            # project/PID/process lifetime remains unchanged.
            readback_arguments = fresh_play_mode_readback_arguments(
                arguments, unity_editor.list_execution_targets_sync
            )
            with bound_editor_readback(readback_arguments) as identity_verification:
                status = gesture_manager_status_sync(
                    {**readback_arguments, "avatarPath": avatar_path, "includeParameters": False}
                )
            last_status = dict(status) if isinstance(status, dict) else {}
            last_exception = None
        except UnityMcpError as exc:
            last_exception = exc
            last_status = {}
        else:
            entry_error_code = str(last_status.get("enterPlayModeErrorCode") or "").strip()
            if entry_error_code:
                return dict(ok=False, **build_external_tool_error(
                    error=str(last_status.get("enterPlayModeError") or "Gesture Manager module connection failed."),
                    error_code=entry_error_code,
                    failure_layer="unity_core_gesture_manager",
                    failure_phase="module_connection_readback",
                    operation_kind="write",
                    tool="vrcforge_gesture_manager_enter_play_mode",
                    tool_routing_started=True,
                    mutation_started=True,
                    committed=False,
                    commit_state="partial",
                    retryable=False,
                    checkpoint_recovery_required=False,
                    temporary_cleanup_required=False,
                    raw_result=last_status,
                ))

            managers = last_status.get("managers")
            managers = managers if isinstance(managers, list) else []
            connected = [
                item for item in managers
                if isinstance(item, dict)
                and item.get("moduleConnected") is True
                and (
                    not avatar_path
                    or str(item.get("avatarPath") or "").strip("/") == avatar_path
                )
            ]
            if last_status.get("ok") is not False and last_status.get("isPlayMode") is True and len(connected) == 1:
                manager = connected[0]
                return verified_editor_receipt({
                    "ok": True,
                    "isPlayMode": True,
                    "packageDetected": bool(last_status.get("packageDetected")),
                    "packageVersion": str(last_status.get("packageVersion") or ""),
                    "managerCount": 1,
                    "managerPath": str(manager.get("managerPath") or ""),
                    "avatarPath": str(manager.get("avatarPath") or ""),
                    "moduleConnected": True,
                    "moduleType": str(manager.get("moduleType") or ""),
                }, initial, identity_verification)

        time.sleep(unity_observation.GESTURE_MANAGER_ENTER_PLAY_MODE_POLL_SECONDS)

    return dict(ok=False, **build_external_tool_error(
        error="Gesture Manager did not report one connected target avatar before the bounded wait expired.",
        error_code="gesture_manager_connection_readback_timeout",
        failure_layer="unity_core_gesture_manager",
        failure_phase="module_connection_readback",
        operation_kind="write",
        tool="vrcforge_gesture_manager_enter_play_mode",
        tool_routing_started=True,
        mutation_started=True,
        committed=None,
        commit_state="unknown",
        retryable=False,
        checkpoint_recovery_required=False,
        temporary_cleanup_required=False,
        raw_result=last_status or None,
        exception=last_exception,
    ))


def prepare_move_asset_request(params: dict[str, Any], caller_preview: Any) -> tuple[dict[str, Any], Any]:
    try:
        wrapper = build_asset_move_wrapper_arguments(params or {})
    except AssetMoveError as exc:
        raise AgentGatewayError(str(exc), status_code=400) from exc
    return unity_approved_writes.prepare_unity_mcp_write_request(wrapper, caller_preview)


def preview_move_asset_sync(params: dict[str, Any]) -> dict[str, Any]:
    _, preview = prepare_move_asset_request(params, None)
    return {"ok": True, **preview}


def register_agent_gateway_tools() -> None:
    register_write_handler = register_writes.bind_write_handler(
        approvals=AGENT_GATEWAY.approval_transactions,
        core_write_targets=VRCFORGE_UNITY_MCP_BACKED_WRITE_TARGETS,
    )
    register_writes.register_user_unity_tools(
        register_write_handler=register_write_handler,
        registry=AGENT_GATEWAY,
        load_dashboard_settings=load_dashboard_settings,
        official_app_tool_names=AGENT_GATEWAY.registered_tool_names,
        skill_packages=SKILL_PACKAGES,
    )
    register_general_tools(AGENT_GATEWAY.register_tool, register_write_handler)
    register_controls.register_observation_tools(
        AGENT_GATEWAY.register_tool, turns=AGENT_GATEWAY.turns, goals=AGENT_GATEWAY.goal,
    )
    register_memory_tools(AGENT_GATEWAY, MEMORY_REVIEW.service.reconcile_external_memory_deletions)
    register_controls.register_runtime_controls(
        AGENT_GATEWAY.register_tool, register_write_handler,
        turns=AGENT_GATEWAY.turns, goals=AGENT_GATEWAY.goal,
        continuations=AGENT_GATEWAY.continuations, desktop=AGENT_GATEWAY.desktop,
        progress=AGENT_GATEWAY.progress, progress_writes=AGENT_GATEWAY.progress_writes,
        sub_agents=SUB_AGENT_ACTIONS, cross_session=CROSS_SESSION, tool_blocks=INTERNAL_TOOL_BLOCKS,
        shell=AGENT_GATEWAY.shell, execute_shell_tool=AGENT_GATEWAY.execute_shell_tool,
        control_shell_tool=AGENT_GATEWAY.control_shell_tool,
        build_manifest=AGENT_GATEWAY.build_manifest, skills=AGENT_GATEWAY.skills,
    )
    register_reads.register_installed_skill_reads(
        registry=AGENT_GATEWAY,
        external_installed_skill_registry=EXTERNAL_INSTALLED_SKILL_REGISTRY,
        external_knowledge=AGENT_GATEWAY.external_knowledge,
    )
    register_reads.register_tool_registry(AGENT_GATEWAY.register_tool, INTERNAL_TOOL_BLOCKS.registry)
    register_reads.register_workspace_reads(
        registry=AGENT_GATEWAY,
        build_full_health_payload=WORKSPACE.build_full_health_payload,
        dashboard_logs=DASHBOARD_LOGS,
        doctor_report_for_agent_sync=DIAGNOSTICS.doctor_report_for_agent_sync,
        external_connectors=EXTERNAL_CONNECTORS,
        know_yourself_readiness=KNOW_YOURSELF_READINESS,
        load_dashboard_settings=load_dashboard_settings,
        publish_project_selection_state=publish_project_selection_state,
        skill_packages=SKILL_PACKAGES,
        unity_status=UNITY_STATUS,
        wardrobe_outfit_workflows=WARDROBE_OUTFIT_WORKFLOWS,
    )
    register_workflows.register_avatar_workflows(
        registry=AGENT_GATEWAY,
        addon_inspection=ADDON_INSPECTION,
        build_test_readiness_sync=VALIDATION_DIAGNOSTICS.build_test_readiness_sync,
        build_validation_report_sync=VALIDATION_DIAGNOSTICS.build_validation_report_sync,
        checkpoint_recovery=AGENT_GATEWAY.checkpoint_recovery,
        external_catalog=AGENT_GATEWAY.external_catalog,
        gesture_manager_status_sync=gesture_manager_status_sync,
        optimization=OPTIMIZATION,
        package_install_workflows=PACKAGE_INSTALL_WORKFLOWS,
        recheck_interrupted_apply_recovery=RECHECK_INTERRUPTED_APPLY_RECOVERY,
        shader_vision_protection=SHADER_VISION_PROTECTION,
        wardrobe_outfit_workflows=WARDROBE_OUTFIT_WORKFLOWS,
    )
    register_workflows.register_vision_audit(AGENT_GATEWAY.register_tool, audit_managed_avatar_multi_screenshot_for_agent)
    register_workflows.register_unity_workflows(
        registry=AGENT_GATEWAY,
        dashboard_logs=DASHBOARD_LOGS,
        get_unitypackage_import_status_sync=get_unitypackage_import_status_sync,
        preview_move_asset_sync=preview_move_asset_sync,
        publish_project_selection_state=publish_project_selection_state,
        read_recent_logs_tool=DIAGNOSTIC_SETTINGS.read_recent_logs_tool,
    )
    register_previews.register_previews(
        register_write_handler=register_write_handler,
        registry=AGENT_GATEWAY,
        preview_atomic_reference_rename_sync=preview_atomic_reference_rename_sync,
        preview_component_feature_sync=preview_component_feature_sync,
        preview_constraint_sources_sync=preview_constraint_sources_sync,
        preview_material_texture_assignment_sync=preview_material_texture_assignment_sync,
        preview_material_variant_flatten_sync=preview_material_variant_flatten_sync,
        preview_model_import_settings_sync=preview_model_import_settings_sync,
        preview_parameter_bit_packing_sync=preview_parameter_bit_packing_sync,
        preview_project_asset_copy_sync=preview_project_asset_copy_sync,
        preview_renderer_material_slot_sync=preview_renderer_material_slot_sync,
        preview_scene_asset_duplicate_sync=preview_scene_asset_duplicate_sync,
        preview_scene_object_copy_sync=preview_scene_object_copy_sync,
        preview_texture_import_settings_sync=preview_texture_import_settings_sync,
        shader_vision_protection=SHADER_VISION_PROTECTION,
    )
    register_writes.register_writes(
        approvals=AGENT_GATEWAY.approval_transactions,
        register_write_handler=register_write_handler,
        registry=AGENT_GATEWAY,
        apply_avatar_encryption_sync=apply_avatar_encryption_sync,
        apply_shader_material_plan_approved_sync=apply_shader_material_plan_approved_sync,
        apply_shader_tuning_preset_approved_sync=apply_shader_tuning_preset_approved_sync,
        avatar_tuning_approved_writes=AVATAR_TUNING_APPROVED_WRITES,
        capture_avatar_multi_screenshot_approved_sync=capture_avatar_multi_screenshot_approved_sync,
        capture_avatar_screenshot_approved_sync=capture_avatar_screenshot_approved_sync,
        checkpoint_recovery=AGENT_GATEWAY.checkpoint_recovery,
        core_write_targets=VRCFORGE_UNITY_MCP_BACKED_WRITE_TARGETS,
        doctor_safe_fix_for_agent_sync=DIAGNOSTICS.doctor_safe_fix_for_agent_sync,
        duplicate_project_asset_sync=duplicate_project_asset_sync,
        duplicate_scene_asset_sync=duplicate_scene_asset_sync,
        execute_shell_payload=AGENT_GATEWAY.shell.execute_payload,
        external_installed_skill_registry=EXTERNAL_INSTALLED_SKILL_REGISTRY,
        gesture_manager_enter_play_mode_finalize=gesture_manager_enter_play_mode_finalize,
        package_install_approved_write=PACKAGE_INSTALL_APPROVED_WRITE,
        prepare_atomic_reference_rename_request=prepare_atomic_reference_rename_request,
        prepare_component_feature_request=prepare_component_feature_request,
        prepare_constraint_sources_request=prepare_constraint_sources_request,
        prepare_material_shader_assignment_request=prepare_material_shader_assignment_request,
        prepare_material_texture_assignment_request=prepare_material_texture_assignment_request,
        prepare_material_variant_flatten_request=prepare_material_variant_flatten_request,
        prepare_model_import_settings_request=prepare_model_import_settings_request,
        prepare_move_asset_request=prepare_move_asset_request,
        prepare_parameter_bit_packed_clone_request=prepare_parameter_bit_packed_clone_request,
        prepare_renderer_material_slot_request=prepare_renderer_material_slot_request,
        prepare_scene_object_prefab_request=prepare_scene_object_prefab_request,
        prepare_texture_import_settings_request=prepare_texture_import_settings_request,
        reapply_shader_tuning_history_approved_sync=reapply_shader_tuning_history_approved_sync,
        remove_avatar_encryption_sync=remove_avatar_encryption_sync,
        restore_shader_material_plan_approved_sync=restore_shader_material_plan_approved_sync,
        skill_packages=SKILL_PACKAGES,
        unity_console_completion_verifier=UNITY_CONSOLE_COMPLETION_VERIFIER,
        wardrobe_outfit_approved_writes=WARDROBE_OUTFIT_APPROVED_WRITES,
        wardrobe_outfit_workflows=WARDROBE_OUTFIT_WORKFLOWS,
    )


PROVIDER_CONFIGURATION.current_api_config()


if workspace_selection.DASHBOARD_STATE is None:
    workspace_selection.DASHBOARD_STATE = _initial_workspace_selection()


WARDROBE_ARTIFACT_READ = WardrobeArtifactReadService(
    WardrobeArtifactReadPorts(
        scan_avatar_items=lambda params: unity_inspection.run_unity_artifact_scan_sync(
            params,
            "vrc_scan_avatar_items",
            "avatar_items",
            build_avatar_item_scan_arguments(params),
            "avatar item scan",
        ),
        scan_avatar_controls=lambda params: unity_outfits.scan_avatar_controls_direct(
            load_dashboard_settings(build_agent_connection_request(params)),
            str(params.get("avatar_path") or params.get("avatarPath") or "").strip(),
        ),
        scan_wardrobe=lambda params: unity_inspection.run_unity_artifact_scan_sync(
            params,
            "vrc_scan_wardrobe",
            "wardrobe",
            {},
            "wardrobe scan",
        ),
    )
)
SETUP_OUTFIT_PREVIEW = SetupOutfitPreviewService(
    SetupOutfitPreviewPorts(
        load_settings=lambda params: load_dashboard_settings(
            build_agent_connection_request(params)
        ),
        invoke_preview=lambda settings, request: ensure_dict_payload(
            backend_values.extract_tool_result_payload(
                invoke_unity_mcp(
                    settings,
                    "vrc_setup_outfit",
                    request,
                    execution_context={"lane": "app_preview"},
                )
            ),
            "setup outfit preview",
        ),
    )
)
SETUP_OUTFIT_APPROVED_WRITE = SetupOutfitApprovedWriteService(
    SetupOutfitApprovedWritePorts(
        load_settings=lambda params: load_dashboard_settings(
            build_agent_connection_request(params)
        ),
        start_approved=lambda settings, request: ensure_dict_payload(
            backend_values.extract_tool_result_payload(
                invoke_unity_mcp(settings, "vrc_setup_outfit", request)
            ),
            "setup outfit",
        ),
        poll_existing_job=lambda settings, job_id: ensure_dict_payload(
            backend_values.extract_tool_result_payload(
                invoke_unity_mcp(
                    settings,
                    "vrc_setup_outfit",
                    {"jobId": job_id},
                    execution_context={"lane": "app_setup_outfit_poll"},
                )
            ),
            "setup outfit job",
        ),
        retryable_poll_error=UnityMcpError,
        monotonic=time.monotonic,
        sleep=time.sleep,
        log=DASHBOARD_LOGS.emit_log,
    )
)
ADD_WARDROBE_OUTFIT_PREVIEW = AddWardrobeOutfitPreviewService(
    AddWardrobeOutfitPreviewPorts(
        build_request=build_owned_add_wardrobe_outfit_request,
        load_settings=lambda params: load_dashboard_settings(
            build_agent_connection_request(params)
        ),
        invoke_preview=lambda settings, request: ensure_dict_payload(
            backend_values.extract_tool_result_payload(
                invoke_unity_mcp(
                    settings,
                    "vrc_add_wardrobe_outfit",
                    request,
                    execution_context={"lane": "app_preview"},
                )
            ),
            "add wardrobe outfit preview",
        ),
    )
)
ADD_WARDROBE_OUTFIT_APPROVED_WRITE = AddWardrobeOutfitApprovedWriteService(
    AddWardrobeOutfitApprovedWritePorts(
        build_request=build_owned_add_wardrobe_outfit_request,
        load_settings=lambda params: load_dashboard_settings(
            build_agent_connection_request(params)
        ),
        invoke_approved=lambda settings, request: ensure_dict_payload(
            backend_values.extract_tool_result_payload(
                invoke_unity_mcp(settings, "vrc_add_wardrobe_outfit", request)
            ),
            "add wardrobe outfit",
        ),
        log=DASHBOARD_LOGS.emit_log,
    )
)
ADD_OUTFIT_PART_PREVIEW = AddOutfitPartPreviewService(
    AddOutfitPartPreviewPorts(
        build_request=build_owned_add_outfit_part_request,
        load_settings=lambda params: load_dashboard_settings(
            build_agent_connection_request(params)
        ),
        invoke_preview=lambda settings, request: ensure_dict_payload(
            backend_values.extract_tool_result_payload(
                invoke_unity_mcp(
                    settings,
                    "vrc_add_outfit_part",
                    request,
                    execution_context={"lane": "app_preview"},
                )
            ),
            "add outfit part preview",
        ),
    )
)
ADD_OUTFIT_PART_APPROVED_WRITE = AddOutfitPartApprovedWriteService(
    AddOutfitPartApprovedWritePorts(
        build_request=build_owned_add_outfit_part_request,
        load_settings=lambda params: load_dashboard_settings(
            build_agent_connection_request(params)
        ),
        invoke_approved=lambda settings, request: ensure_dict_payload(
            backend_values.extract_tool_result_payload(
                invoke_unity_mcp(settings, "vrc_add_outfit_part", request)
            ),
            "add outfit part",
        ),
        log=DASHBOARD_LOGS.emit_log,
    )
)
ADD_MODULAR_AVATAR_COMPONENT_PREVIEW = AddModularAvatarComponentPreviewService(
    AddModularAvatarComponentPreviewPorts(
        build_request=build_owned_add_modular_avatar_component_request,
        load_settings=lambda params: load_dashboard_settings(
            build_agent_connection_request(params)
        ),
        invoke_preview=lambda settings, request: ensure_dict_payload(
            backend_values.extract_tool_result_payload(
                invoke_unity_mcp(
                    settings,
                    "vrc_add_modular_avatar_component",
                    request,
                    execution_context={"lane": "app_preview"},
                )
            ),
            "add modular avatar component preview",
        ),
    )
)
ADD_MODULAR_AVATAR_COMPONENT_APPROVED_WRITE = (
    AddModularAvatarComponentApprovedWriteService(
        AddModularAvatarComponentApprovedWritePorts(
            build_request=build_owned_add_modular_avatar_component_request,
            load_settings=lambda params: load_dashboard_settings(
                build_agent_connection_request(params)
            ),
            invoke_approved=lambda settings, request: ensure_dict_payload(
                backend_values.extract_tool_result_payload(
                    invoke_unity_mcp(
                        settings,
                        "vrc_add_modular_avatar_component",
                        request,
                    )
                ),
                "add modular avatar component",
            ),
            log=DASHBOARD_LOGS.emit_log,
        )
    )
)
MANAGE_WARDROBE_PREVIEW = ManageWardrobePreviewService(
    ManageWardrobePreviewPorts(
        build_request=build_owned_manage_wardrobe_request,
        load_settings=lambda params: load_dashboard_settings(
            build_agent_connection_request(params)
        ),
        invoke_preview=lambda settings, request: ensure_dict_payload(
            backend_values.extract_tool_result_payload(
                invoke_unity_mcp(
                    settings,
                    "vrc_manage_wardrobe",
                    request,
                    execution_context={"lane": "app_preview"},
                )
            ),
            "manage wardrobe preview",
        ),
    )
)
MANAGE_WARDROBE_APPROVED_WRITE = ManageWardrobeApprovedWriteService(
    ManageWardrobeApprovedWritePorts(
        build_request=build_owned_manage_wardrobe_request,
        load_settings=lambda params: load_dashboard_settings(
            build_agent_connection_request(params)
        ),
        invoke_approved=lambda settings, request: ensure_dict_payload(
            backend_values.extract_tool_result_payload(
                invoke_unity_mcp(settings, "vrc_manage_wardrobe", request)
            ),
            "manage wardrobe",
        ),
        log=DASHBOARD_LOGS.emit_log,
    )
)
CREATE_WARDROBE_PREVIEW = CreateWardrobePreviewService(
    CreateWardrobePreviewPorts(
        build_request=build_owned_create_wardrobe_request,
        build_calls=build_owned_create_wardrobe_core_calls,
        ensure_parameter=lambda arguments: unity_animation.ensure_expression_parameter_sync(
            arguments, preview=True
        ),
        ensure_animator=lambda arguments: unity_animation.ensure_animator_state_sync(
            arguments, preview=True
        ),
        ensure_menu=lambda arguments: unity_animation.ensure_expression_menu_control_sync(
            arguments, preview=True
        ),
    )
)
CREATE_WARDROBE_APPROVED_WRITE = CreateWardrobeApprovedWriteService(
    CreateWardrobeApprovedWritePorts(
        build_request=build_owned_create_wardrobe_request,
        build_calls=build_owned_create_wardrobe_core_calls,
        ensure_parameter=lambda arguments: unity_animation.ensure_expression_parameter_sync(
            arguments, preview=False
        ),
        ensure_animator=lambda arguments: unity_animation.ensure_animator_state_sync(
            arguments, preview=False
        ),
        ensure_menu=lambda arguments: unity_animation.ensure_expression_menu_control_sync(
            arguments, preview=False
        ),
        log=DASHBOARD_LOGS.emit_log,
    )
)
PREPARED_ADD_OUTFIT_STATE = PreparedAddOutfitStateBuilder(
    PreparedAddOutfitStatePorts(
        resolve_project_root=lambda params: unity_import_jobs._resolve_unity_project_root_for_import(
            params, {}
        ),
        capture_project_identity=unity_import_jobs._prepared_import_project_identity,
        find_assets=unity_scene.find_assets_sync,
        get_asset_info=partial(unity_scene.get_asset_info_sync, registry=AGENT_GATEWAY.resources.registry),
        get_gameobject=unity_scene.get_gameobject_sync,
        scan_wardrobe=WARDROBE_ARTIFACT_READ.scan_wardrobe,
        ensure_dict=ensure_dict_payload,
        digest=shader_evidence_sha256,
    )
)
PREPARED_ADD_OUTFIT_PREVIEW = PreparedAddOutfitPreviewService(
    state_builder=PREPARED_ADD_OUTFIT_STATE,
    handled_errors=(RuntimeError, UnityMcpError, ValueError),
)
PREPARED_ADD_OUTFIT_PREPARER = PreparedAddOutfitPreparer(
    state_builder=PREPARED_ADD_OUTFIT_STATE,
)


PREPARED_ADD_OUTFIT_APPROVED_WRITE = PreparedAddOutfitApprovedWriteService(
    PreparedAddOutfitApprovedWritePorts(
        state_builder=PREPARED_ADD_OUTFIT_STATE,
        digest=shader_evidence_sha256,
        verify_project_identity=unity_import_jobs._verify_prepared_import_project_identity,
        require_evidence=unity_import_jobs._require_prepared_import_evidence,
        load_settings=lambda arguments: load_dashboard_settings(
            build_agent_connection_request(arguments)
        ),
        instantiate=lambda settings, arguments: unity_outfits._prepared_add_outfit_core_payload(
            settings,
            "vrc_instantiate_prefab",
            arguments,
            "prepared Add Outfit vrc_instantiate_prefab",
        ),
        unpack=lambda settings, arguments: unity_outfits._prepared_add_outfit_core_payload(
            settings,
            "vrc_unpack_prefab",
            arguments,
            "prepared Add Outfit vrc_unpack_prefab",
        ),
        start_setup=lambda settings, arguments: unity_outfits._prepared_add_outfit_core_payload(
            settings,
            "vrc_setup_outfit",
            arguments,
            "prepared Add Outfit vrc_setup_outfit",
        ),
        poll_setup=SETUP_OUTFIT_APPROVED_WRITE.wait_for_existing_job,
        add_wardrobe=lambda settings, arguments: unity_outfits._prepared_add_outfit_core_payload(
            settings,
            "vrc_add_wardrobe_outfit",
            arguments,
            "prepared Add Outfit vrc_add_wardrobe_outfit",
        ),
        read_gameobject=unity_scene.get_gameobject_sync,
        read_wardrobe=WARDROBE_ARTIFACT_READ.scan_wardrobe,
        log=DASHBOARD_LOGS.emit_log,
        map_error=lambda exc: to_http_exception(exc),
        handled_errors=(RuntimeError, UnityMcpError, ValueError),
    )
)
CLOTHING_FX_READ = ClothingFxReadService(
    ClothingFxReadPorts(
        load_settings=lambda request: load_dashboard_settings(request),
        current_avatar_path=lambda: avatar_tuning.DASHBOARD_RUNTIME.current_avatar_path,
        scan_controls=unity_outfits.scan_avatar_controls_direct,
        build_blueprint=unity_outfits.build_clothing_fx_blueprint_from_controls,
        build_apply_preview=unity_outfits.build_clothes_fx_apply_preview,
        ensure_list=ensure_list_payload,
        log=DASHBOARD_LOGS.emit_log,
    )
)
CLOTHING_FX_APPROVED_WRITE = ClothingFxApprovedWriteService(
    ClothingFxApprovedWritePorts(
        parse_request=lambda arguments: ClothingApplyFxRequest(**arguments),
        preview=CLOTHING_FX_READ.preview_apply_clothing_fx,
        load_settings=lambda request: load_dashboard_settings(request),
        current_avatar_path=lambda: avatar_tuning.DASHBOARD_RUNTIME.current_avatar_path,
        build_apply_preview=unity_outfits.build_clothes_fx_apply_preview,
        apply_approved=unity_outfits.apply_clothing_fx_direct,
        log=DASHBOARD_LOGS.emit_log,
        map_error=lambda exc: to_http_exception(exc),
        handled_errors=(RuntimeError, UnityMcpError),
    )
)


WARDROBE_OUTFIT_WORKFLOWS = WardrobeOutfitWorkflowService(
    WardrobeOutfitWorkflowPorts(
        selected_project_path=lambda: (
            workspace_selection.DASHBOARD_STATE.selected_project_path if workspace_selection.DASHBOARD_STATE else ""
        ),
        inspect_package=lambda path, **kwargs: outfit_package_inspector_domain.inspect_outfit_package(
            path,
            archive_index=unity_outfits._outfit_archive_index(AGENT_GATEWAY.workspace_guard.execution_target_session_context),
            **kwargs,
        ),
        build_import_plan=lambda **kwargs: outfit_import_planner_domain.build_outfit_import_plan(
            archive_index=unity_outfits._outfit_archive_index(AGENT_GATEWAY.workspace_guard.execution_target_session_context),
            **kwargs,
        ),
        create_apply_request=AGENT_GATEWAY.approval_transactions.create_apply_request,
        request_supervised_write=REQUEST_SUPERVISED_WRITE,
        scan_avatar_items=WARDROBE_ARTIFACT_READ.scan_avatar_items,
        scan_avatar_controls=WARDROBE_ARTIFACT_READ.scan_avatar_controls,
        scan_wardrobe=WARDROBE_ARTIFACT_READ.scan_wardrobe,
        scan_clothes=CLOTHING_FX_READ.scan_clothes,
        generate_clothing_fx=CLOTHING_FX_READ.generate_clothing_fx,
        preview_apply_clothing_fx=CLOTHING_FX_READ.preview_apply_clothing_fx,
        preview_setup_outfit=SETUP_OUTFIT_PREVIEW.preview,
        preview_add_wardrobe_outfit=ADD_WARDROBE_OUTFIT_PREVIEW.preview,
        preview_add_outfit_part=ADD_OUTFIT_PART_PREVIEW.preview,
        preview_add_modular_avatar_component=ADD_MODULAR_AVATAR_COMPONENT_PREVIEW.preview,
        preview_manage_wardrobe=MANAGE_WARDROBE_PREVIEW.preview,
        preview_create_wardrobe=CREATE_WARDROBE_PREVIEW.preview,
        preview_add_outfit=PREPARED_ADD_OUTFIT_PREVIEW.preview,
    )
)
PREPARED_OUTFIT_IMPORT_PREPARER = PreparedOutfitImportPreparer(
    PreparedOutfitImportPreparerPorts(
        plan_outfit_import=WARDROBE_OUTFIT_WORKFLOWS.plan_outfit_import,
        plan_error_type=WardrobeOutfitWorkflowError,
        map_plan_error=lambda exc: AgentGatewayError(
            str(exc),
            status_code=exc.status_code,
        ),
        resolve_project_root=lambda arguments, plan: (
            unity_import_jobs._resolve_unity_project_root_for_import(arguments, plan)
        ),
        capture_project_identity=unity_import_jobs._prepared_import_project_identity,
        capture_regular_file=lambda path, label: capture_regular_file(
            path,
            label=label,
        ),
        capture_directory=lambda path, label: capture_directory(
            path,
            label=label,
        ),
        prepare_loose_import=prepare_loose_outfit_import,
        prepare_zip_member=prepare_zip_member_materialization,
        normalize_archive_name=normalize_archive_name,
        digest=shader_evidence_sha256,
        ensure_dict=ensure_dict_payload,
        nonce_hex=secrets.token_hex,
        temp_parent=unity_results.DASHBOARD_ARTIFACTS_DIR / "outfit-imports" / "temp",
    )
)
PREPARED_OUTFIT_IMPORT_APPROVED_WRITE = PreparedOutfitImportApprovedWriteService(
    PreparedOutfitImportApprovedWritePorts(
        digest=shader_evidence_sha256,
        verify_project_identity=unity_import_jobs._verify_prepared_import_project_identity,
        require_evidence=unity_import_jobs._require_prepared_import_evidence,
        execute_loose_import=execute_loose_outfit_import,
        execute_zip_member=execute_zip_member_materialization,
        cleanup_zip_member=cleanup_owned_zip_materialization,
        verify_regular_file=lambda identity, digest, label: verify_regular_file(
            identity,
            digest,
            label=label,
        ),
        verify_directory=lambda identity, label: verify_directory(
            identity,
            label=label,
        ),
        load_settings=lambda arguments: load_dashboard_settings(
            build_agent_connection_request(arguments)
        ),
        start_import=lambda settings, arguments: ensure_dict_payload(
            backend_values.extract_tool_result_payload(
                invoke_unity_mcp(
                    settings,
                    "vrc_import_unitypackage",
                    arguments,
                )
            ),
            "prepared unitypackage import",
        ),
        poll_import=lambda settings, job_id: ensure_dict_payload(
            backend_values.extract_tool_result_payload(
                invoke_unity_mcp(
                    settings,
                    "vrc_import_unitypackage",
                    {"jobId": job_id},
                    execution_context={"lane": "app_unitypackage_import_poll"},
                )
            ),
            "prepared unitypackage import job",
        ),
        refresh_assets=unity_import_jobs._refresh_assets_after_outfit_import,
        supports_avatar_texture_refresh=lambda settings: UnityMcpCoreClient(
            Path(settings.unity_project_path), timeout_seconds=3.0,
        ).core_info().get("assetDatabaseRefreshAvatarTextureReadback") is True,
        read_model_renderers=lambda settings, path, offset: ensure_dict_payload(
            backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, "vrc_get_asset_info", {
                "assetPath": path,
                "includeRendererMaterials": True,
                "rendererOffset": offset,
                "rendererLimit": 16,
            })),
            "prepared FBX renderer readback",
        ),
        monotonic=time.monotonic,
        sleep=time.sleep,
        timeout_seconds=lambda: 180.0,
        poll_seconds=lambda: 0.5,
        log=DASHBOARD_LOGS.emit_log,
        map_error=lambda exc: to_http_exception(exc),
        handled_errors=(RuntimeError, UnityMcpError, ValueError),
        verify_imported_asset_content=lambda package_path, project_path, asset_paths: verify_unitypackage_asset_content(
            package_path, project_path, asset_paths,
            lambda path, label: capture_regular_file(path, label=label),
            lambda path, label: capture_directory(path, label=label),
        ),
    )
)
WARDROBE_OUTFIT_APPROVED_WRITES = WardrobeOutfitApprovedWriteHandlers(
    apply_clothing_fx=CLOTHING_FX_APPROVED_WRITE.execute,
    setup_outfit=SETUP_OUTFIT_APPROVED_WRITE.execute,
    add_wardrobe_outfit=ADD_WARDROBE_OUTFIT_APPROVED_WRITE.execute,
    add_outfit_part=ADD_OUTFIT_PART_APPROVED_WRITE.execute,
    add_modular_avatar_component=ADD_MODULAR_AVATAR_COMPONENT_APPROVED_WRITE.execute,
    manage_wardrobe=MANAGE_WARDROBE_APPROVED_WRITE.execute,
    create_wardrobe=CREATE_WARDROBE_APPROVED_WRITE.execute,
    prepare_add_outfit=PREPARED_ADD_OUTFIT_PREPARER.prepare,
    add_outfit=PREPARED_ADD_OUTFIT_APPROVED_WRITE.execute,
    prepare_import_package=PREPARED_OUTFIT_IMPORT_PREPARER.prepare,
    import_package=PREPARED_OUTFIT_IMPORT_APPROVED_WRITE.execute,
)

PACKAGE_MANAGER_DISCOVERY = PackageManagerDiscoveryService(
    PackageManagerDiscoveryPorts(
        get_environment_value=lambda name: os.environ.get(name, ""),
        find_executable=shutil.which,
        is_file=lambda path: path.is_file(),
    )
)
PACKAGE_DETECTION = PackageDetectionService(
    PackageDetectionPorts(
        path_exists=lambda path: path.exists(),
        read_utf8_sig_text=lambda path: path.read_text(encoding="utf-8-sig"),
    )
)
ADDON_INSPECTION = unity_inspection.AddonInspection(
    selected_project_path=workspace_selection.selected_project_path_or,
    detect_package=PACKAGE_DETECTION.detect,
    emit_log=DASHBOARD_LOGS.emit_log,
)
PACKAGE_INSTALL_WORKFLOWS = PackageInstallWorkflowService(
    PackageInstallWorkflowPorts(
        selected_project_path=lambda: (
            workspace_selection.DASHBOARD_STATE.selected_project_path if workspace_selection.DASHBOARD_STATE else ""
        ),
        locate_managers=PACKAGE_MANAGER_DISCOVERY.locate,
        detect_package=PACKAGE_DETECTION.detect,
        addon_frameworks=unity_inspection.ADDON_FRAMEWORKS,
        optimizer_dependencies=OPTIMIZER_DEPENDENCIES,
        summarize_debug=dashboard_log_operations.summarize_debug_payload,
        read_compile_errors=unity_job_status.read_agent_compile_errors,
        redact_support=redaction.redact_sensitive,
        create_apply_request=AGENT_GATEWAY.approval_transactions.create_apply_request,
        sdk_package_ids=VRCHAT_SDK_PACKAGE_IDS,
    )
)
VPM_PACKAGE_INSTALL_PREPARER = VpmPackageInstallPreparer(
    VpmPackageInstallPreparationPorts(
        resolve_project_path=lambda params: resolve_project_path(
            params,
            workspace_selection.DASHBOARD_STATE.selected_project_path if workspace_selection.DASHBOARD_STATE else "",
        ),
        locate_managers=PACKAGE_MANAGER_DISCOVERY.locate,
        select_strategy=PACKAGE_INSTALL_WORKFLOWS.select_strategy,
        detect_package=PACKAGE_DETECTION.detect,
        process_environment=lambda: os.environ,
        run_probe_process=run_bounded_process,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
)
VPM_PACKAGE_INSTALL_EXECUTOR = VpmPackageInstallExecutor(
    VpmPackageInstallExecutionPorts(
        detect_package=PACKAGE_DETECTION.detect,
        process_environment=lambda: os.environ,
        run_install_process=run_bounded_process,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
)
PACKAGE_INSTALL_APPROVED_WRITE = PackageInstallApprovedWriteHandler(
    prepare=VPM_PACKAGE_INSTALL_PREPARER.prepare,
    execute=VPM_PACKAGE_INSTALL_EXECUTOR.execute,
)

avatar_tuning.AVATAR_TUNING_STORES = AvatarTuningStoreService(
    AvatarTuningStorePorts(
        paths=lambda: AvatarTuningStorePaths(
            history=avatar_tuning.TUNING_HISTORY_PATH,
            presets=avatar_tuning.TUNING_PRESETS_PATH,
            locks=avatar_tuning.TUNING_LOCKS_PATH,
        ),
        lock=avatar_tuning.TUNING_STORE_LOCK,
        current_avatar_path=lambda: (
            avatar_tuning.DASHBOARD_RUNTIME.current_avatar_path if avatar_tuning.DASHBOARD_RUNTIME else ""
        ),
        now_utc=lambda: datetime.now(timezone.utc),
        emit_log=DASHBOARD_LOGS.emit_log,
    )
)
AVATAR_TUNING_PREPARED = AvatarTuningPreparedService(
    stores=avatar_tuning.AVATAR_TUNING_STORES,
    undo=avatar_tuning.AVATAR_TUNING_UNDO,
    ports=AvatarTuningPreparedPorts(
        parse_manual_arguments=lambda arguments: ManualBlendshapeApplyRequest(
            **arguments
        ).model_dump(exclude_unset=True),
        parse_mock_execute=lambda arguments: build_agent_dashboard_request(
            arguments
        ).mock_execute,
        make_prepare_error=lambda detail, status_code: AgentGatewayError(
            detail,
            status_code=status_code,
        ),
        resolve_write_settings=lambda arguments: load_dashboard_settings(
            UndoBlendshapeRequest(**arguments)
        ),
        resolve_live_context=avatar_tuning._resolve_avatar_tuning_live_context,
        invoke_unity=invoke_unity_mcp,
        serialize_result=backend_values.serialize_result,
        serialize_avatar=lambda context: avatar_tuning.serialize_selected_avatar(
            context.selected_avatar
        ),
        verify_live_changes=lambda context, changes: avatar_tuning.verify_live_blendshape_changes(
            context.settings,
            context.selected_avatar,
            changes,
        ),
        remember_avatar=avatar_tuning.remember_loaded_avatar,
        prepare_face_state=avatar_tuning._prepare_face_tuning_state,
        face_adjustments_from_plan=avatar_tuning._avatar_tuning_face_adjustments,
        render_face_summary=avatar_tuning._render_avatar_tuning_face_summary,
        save_face_artifacts=avatar_tuning._save_avatar_tuning_face_artifacts,
        save_face_history=avatar_tuning._save_avatar_tuning_face_history,
    ),
)
avatar_tuning.AVATAR_TUNING_WORKFLOWS = AvatarTuningWorkflowService(
    AvatarTuningWorkflowPorts(
        scan_scene_avatars=tuning_routes.with_tuning_http_errors(avatar_tuning._scan_scene_avatars_tuning_adapter),
        read_avatars=tuning_routes.with_tuning_http_errors(avatar_tuning._read_avatars_tuning_adapter),
        read_avatar_blendshapes=tuning_routes.with_tuning_http_errors(avatar_tuning._read_avatar_blendshapes_tuning_adapter),
        run_face_tuning=tuning_routes.with_tuning_http_errors(avatar_tuning._run_face_tuning_adapter),
        preview_manual_blendshapes=tuning_routes.with_tuning_http_errors(avatar_tuning._preview_manual_blendshapes_adapter),
        preview_agent_blendshape_apply=avatar_tuning._preview_agent_blendshape_adapter,
        request_supervised_write=REQUEST_SUPERVISED_WRITE,
        load_history=avatar_tuning.AVATAR_TUNING_STORES.load_history,
        load_presets=avatar_tuning.AVATAR_TUNING_STORES.load_presets,
        load_locked_blendshapes=avatar_tuning.AVATAR_TUNING_STORES.load_locked_blendshapes,
        current_avatar_path=lambda: (
            avatar_tuning.DASHBOARD_RUNTIME.current_avatar_path if avatar_tuning.DASHBOARD_RUNTIME else ""
        ),
        create_preset=avatar_tuning.AVATAR_TUNING_STORES.create_preset,
        rename_preset=avatar_tuning.AVATAR_TUNING_STORES.rename_preset,
        duplicate_preset=avatar_tuning.AVATAR_TUNING_STORES.duplicate_preset,
        delete_preset=avatar_tuning.AVATAR_TUNING_STORES.delete_preset,
        update_locks=avatar_tuning.AVATAR_TUNING_STORES.update_locks,
        ai_select_locks=avatar_tuning._ai_select_tuning_locks_adapter,
        preview_saved_history=tuning_routes.with_tuning_http_errors(avatar_tuning._preview_saved_tuning_history_adapter),
        preview_saved_preset=tuning_routes.with_tuning_http_errors(avatar_tuning._preview_saved_tuning_preset_adapter),
    )
)
AVATAR_TUNING_APPROVED_WRITES = AvatarTuningApprovedWriteHandlers(
    prepare_manual_apply=AVATAR_TUNING_PREPARED.prepare_manual_apply,
    execute_manual_apply=AVATAR_TUNING_PREPARED.execute_manual_apply,
    prepare_manual_undo=AVATAR_TUNING_PREPARED.prepare_manual_undo,
    execute_manual_undo=AVATAR_TUNING_PREPARED.execute_manual_undo,
    prepare_face_tuning=AVATAR_TUNING_PREPARED.prepare_face_tuning,
    execute_face_tuning=AVATAR_TUNING_PREPARED.execute_face_tuning,
    prepare_reapply_history=AVATAR_TUNING_PREPARED.prepare_reapply_history,
    execute_reapply_history=AVATAR_TUNING_PREPARED.execute_reapply_history,
    prepare_apply_preset=AVATAR_TUNING_PREPARED.prepare_apply_preset,
    execute_apply_preset=AVATAR_TUNING_PREPARED.execute_apply_preset,
)


unity_shaders.capture_material_scan_result = AGENT_GATEWAY.tool_results.capture_material_scan_result
protection_preview = with_unity_http_errors(unity_protection.preview_avatar_encryption_sync)
SHADER_VISION_PROTECTION = ShaderVisionProtectionService(
    ShaderWorkflowPorts(
        scan=with_unity_http_errors(unity_shaders.scan_shader_materials_sync),
        plan=with_unity_http_errors(unity_shaders.generate_shader_material_plan_sync),
        preview_apply=unity_shaders.preview_agent_shader_apply,
        preview_material_assignment=preview_material_shader_assignment_sync,
        request_supervised_write=REQUEST_SUPERVISED_WRITE,
        load_history_store=unity_shaders.load_shader_tuning_history_store,
        load_preset_store=unity_shaders.load_shader_tuning_preset_store,
        create_preset=with_unity_http_errors(unity_shaders.create_shader_tuning_preset_sync),
        rename_preset=with_unity_http_errors(unity_shaders.rename_shader_tuning_preset_sync),
        duplicate_preset=with_unity_http_errors(unity_shaders.duplicate_shader_tuning_preset_sync),
        delete_preset=unity_shaders.delete_shader_tuning_preset_sync,
        current_avatar_path=lambda: avatar_tuning.DASHBOARD_RUNTIME.current_avatar_path,
        load_locks=unity_shaders.load_shader_tuning_locks,
        update_locks=with_unity_http_errors(unity_shaders.update_shader_tuning_locks_sync),
        review_vision=with_unity_http_errors(unity_shaders.review_shader_material_vision_sync),
    ),
    VisionAuditWorkflowPorts(
        request_supervised_capture=REQUEST_VISION_CAPTURE,
        read_capture_status=with_unity_http_errors(unity_capture.read_vision_capture_status_sync),
        request_supervised_multi_capture=REQUEST_VISION_CAPTURE,
        audit_capture=with_unity_http_errors(unity_capture.audit_avatar_screenshot_sync),
        audit_multi_capture=with_unity_http_errors(vision_audit.audit_avatar_multi_screenshot_sync),
    ),
    ProtectionWorkflowPorts(
        research_report=unity_protection.build_avatar_encryption_research_report_sync,
        scan=with_unity_http_errors(unity_protection.scan_avatar_encryption_sync),
        plan=with_unity_http_errors(unity_protection.plan_avatar_encryption_sync),
        preview=protection_preview,
        addon_status=unity_protection.avatar_encryption_addon_status_sync,
        request_supervised_apply=partial(
            protection_application.request_avatar_encryption_apply_sync,
            approvals=AGENT_GATEWAY.approval_transactions, preview_protection=protection_preview,
        ),
        request_supervised_remove=partial(
            protection_application.request_avatar_encryption_remove_sync, approvals=AGENT_GATEWAY.approval_transactions,
        ),
    ),
)


VALIDATION_DIAGNOSTICS = diagnostic_workflow.ValidationDiagnostics(
    load_settings=load_dashboard_settings,
    dependency_preflight=build_unity_dependency_preflight,
    package_detection=PACKAGE_DETECTION,
    package_install=PACKAGE_INSTALL_WORKFLOWS,
    unity_status=UNITY_STATUS,
    workspace=WORKSPACE,
    wardrobe=WARDROBE_ARTIFACT_READ,
    shaders=SHADER_VISION_PROTECTION,
)
OPTIMIZATION = OptimizationWorkflowService(
    OptimizationWorkflowPorts(
        selected_project_path=lambda: (
            workspace_selection.DASHBOARD_STATE.selected_project_path if workspace_selection.DASHBOARD_STATE else ""
        ),
        build_validation_report=VALIDATION_DIAGNOSTICS.build_validation_report_sync,
        build_report=build_optimization_report,
        normalize_tool_name=normalize_tool_name,
        build_tool_result=build_optimization_tool_result,
        build_apply_preview=OptimizationApplyPreviewService(
            OptimizationApplyPreviewPorts(
                resolve_project_path=lambda params: resolve_project_path(
                    params,
                    workspace_selection.DASHBOARD_STATE.selected_project_path
                    if workspace_selection.DASHBOARD_STATE
                    else "",
                ),
                package_install_plan=PACKAGE_INSTALL_WORKFLOWS.plan_install,
                build_parameter_bit_packing_arguments=(
                    build_parameter_bit_packing_wrapper_arguments
                ),
                preview_parameter_bit_packing=lambda params: (
                    invoke_authoritative_optimization_preview(
                        preview_parameter_bit_packing_sync,
                        params,
                        handled_errors=(
                            AgentGatewayError,
                            AuthoritativeUnityWriteError,
                        ),
                    )
                ),
            )
        ).build,
        build_validation_delta=build_optimization_validation_delta,
        create_apply_request=AGENT_GATEWAY.approval_transactions.create_apply_request,
        proofs=OptimizerProofStore(
            OptimizerProofStorePorts(
                artifact_root=ARTIFACTS_DIR,
                to_artifact_url=lambda path: APP_AUTH.to_artifact_url(path, unity_results.DASHBOARD_ARTIFACTS_DIR),
                to_runtime_artifact_url=lambda path: APP_AUTH.to_runtime_artifact_url(path, ARTIFACTS_DIR),
            )
        ),
        parameter_bit_packing_tool=PARAMETER_BIT_PACKING_TOOL,
    )
)


AGENT_GATEWAY.checkpoint_recovery.checkpoint_project_root_resolver = lambda: workspace_selection.DASHBOARD_STATE.selected_project_path if workspace_selection.DASHBOARD_STATE else ""
AGENT_GATEWAY.checkpoint_recovery.project_lifecycle_receipts_dir_resolver = lambda: workspace_projects.PROJECT_LIFECYCLES.receipts_dir
AGENT_GATEWAY.approval_transactions.checkpoint_prepare_handler = unity_checkpoint_io.prepare_unity_checkpoint_sync
AGENT_GATEWAY.approval_transactions.checkpoint_scene_persist_handler = unity_checkpoint_io.persist_checkpoint_open_scenes_sync
AGENT_GATEWAY.approval_transactions.shell_asset_refresh_handler = lambda project, paths: unity_checkpoint_io.reload_unity_checkpoint_sync(
    project, {"restoredFiles": paths, "refreshAssets": True},
)
AGENT_GATEWAY.checkpoint_recovery.checkpoint_restore_prepare_handler = unity_checkpoint_io.prepare_unity_checkpoint_restore_sync
AGENT_GATEWAY.checkpoint_recovery.checkpoint_restore_handler = unity_checkpoint_io.reload_unity_checkpoint_sync
AGENT_GATEWAY.checkpoint_recovery.scene_precision_rollback_handler = unity_checkpoint_io.rollback_unity_scene_precision_sync
AGENT_GATEWAY.approval_transactions.recovery_readback_probe = RECOVERY_READBACK.probe_interrupted_apply_recovery_readback
AGENT_GATEWAY.approval_transactions.on_recovery_changed = partial(
    broadcast_agent_recoveries,
    list_recoveries=AGENT_GATEWAY.checkpoint_recovery.list_interrupted_apply_recoveries,
    broadcast_from_sync=EVENT_BUS.broadcast_from_sync,
)

_RUNTIME_PROFILED_TOOL_REGISTRY = ProfiledToolRegistry()


def create_runtime_planner_catalog() -> scoped_catalog.RuntimePlannerCatalog:
    return scoped_catalog.RuntimePlannerCatalog(
        definitions=AGENT_GATEWAY.external_catalog,
        profiled_tools=_RUNTIME_PROFILED_TOOL_REGISTRY,
        read_config=AGENT_GATEWAY.external_config.ensure_config,
        desktop_invocable=AGENT_GATEWAY.desktop.computer_use_model_invocable,
        read_skills=AGENT_GATEWAY.skills.build_skill_registry,
        package_service=SKILL_PACKAGES.skill_package_service,
        vision_capability=vision_audit.PROVIDER_VISION.capability,
        project_selection_available=channel_project_selection_available,
    )

RUNTIME_CATALOG = create_runtime_planner_catalog()
RUNTIME_CATALOG_SCOPE = scoped_catalog.CatalogScope()
INTERNAL_TOOL_BLOCKS = InternalToolBlocks(
    RUNTIME_CATALOG, RUNTIME_CATALOG_SCOPE, AGENT_GATEWAY.runtime_sessions, AGENT_GATEWAY.desktop,
    AGENT_GATEWAY.registry_projection.build_tool_registry, AGENT_GATEWAY.turns.scope._runtime_skill_scope,
)

register_agent_gateway_tools()
AGENT_GATEWAY.shell.bind_project_path_guard(workspace_guard.refresh_unity_project_path_guard)
scoped_catalog.build_runtime_profiled_tool_registry(
    *AGENT_GATEWAY.external_catalog.registered_definitions(), registry=_RUNTIME_PROFILED_TOOL_REGISTRY,
)

_RUNTIME_PLANNER_TURN = turn_model.RuntimePlannerProviderTurnBinding(PROVIDER_CONFIGURATION, PROVIDER_MODEL_CATALOG)
_RUNTIME_PLANNER_MODEL = runtime_model.RuntimePlannerModel(
    _RUNTIME_PLANNER_TURN,
    turn_model.ProviderWorkers(PROVIDER_TEXT_PROBE, PROVIDER_MODEL_CATALOG,
                               review_config=PROVIDER_MODEL_CATALOG.resolve_review_config),
    sessions=AGENT_GATEWAY.runtime_sessions, runs=AGENT_GATEWAY.runtime_runs, events=RUNTIME_STATUS,
)

_APPROVAL_REVIEW_REQUEST = partial(
    approval_review.request_approval_review, turn=_RUNTIME_PLANNER_TURN, workers=_RUNTIME_PLANNER_MODEL.workers,
    sessions=AGENT_GATEWAY.runtime_sessions, runs=AGENT_GATEWAY.runtime_runs, events=RUNTIME_STATUS,
)
AGENT_GATEWAY.approval_transactions.auto_approval_reviewer = partial(
    approval_review.review_auto_approval, request_text=_APPROVAL_REVIEW_REQUEST,
)
AGENT_GATEWAY.approval_transactions.scoped_approval_reviewer = AGENT_GATEWAY.approval_transactions.auto_approval_reviewer
AGENT_GATEWAY.shell.bind_auto_reviewer(partial(approval_review.review_auto_shell, request_text=_APPROVAL_REVIEW_REQUEST))


RUNTIME_PLANNER = RuntimePlannerService(
    catalog=RUNTIME_CATALOG, catalog_scope=RUNTIME_CATALOG_SCOPE,
    desktop=context_observations.RuntimePlannerDesktopObservation(AGENT_GATEWAY.desktop.desktop_action_observation),
    model=_RUNTIME_PLANNER_MODEL,
    compactor=turn_compaction.TurnCompactor(
        _RUNTIME_PLANNER_TURN, _RUNTIME_PLANNER_MODEL.prepare,
        goal=AGENT_GATEWAY.goal, memory_access=AGENT_GATEWAY.memory_access,
        checkpoint_recovery=AGENT_GATEWAY.checkpoint_recovery, approval_transactions=AGENT_GATEWAY.approval_transactions,
        runtime_runs=AGENT_GATEWAY.runtime_runs,
    ),
    turn=_RUNTIME_PLANNER_TURN,
    global_instructions=AGENT_GATEWAY.instructions.read_content,
    tool_image_reader=partial(context_resources.read_native_tool_image_resource, AGENT_GATEWAY.resources),
)
AGENT_GATEWAY.bind_runtime_planner(RUNTIME_PLANNER)
turn_routes.manual_compaction = ManualCompaction(
    planner=RUNTIME_PLANNER, turn=_RUNTIME_PLANNER_TURN, history_binding=AGENT_GATEWAY.turns._scoped_history_binding,
    sessions=AGENT_GATEWAY.runtime_sessions, progress=AGENT_GATEWAY.progress, goal=AGENT_GATEWAY.goal,
    questions=AGENT_GATEWAY.questions, settings=partial(load_dashboard_settings, ConnectionRequest()),
)


host_lifecycle.runtime = host_lifecycle.DashboardLifecycle(
    app_version=app.version,
    event_bus=EVENT_BUS,
    logs=DASHBOARD_LOGS,
    skill_package_write_lock=SKILL_PACKAGE_WRITE_LOCK,
    skill_packages=SKILL_PACKAGES,
    skills=AGENT_GATEWAY.skills,
    runtime_runs=AGENT_GATEWAY.runtime_runs,
    questions=AGENT_GATEWAY.questions,
    sub_agents=SUB_AGENT_COLLABORATION,
    goals=AGENT_GATEWAY.goal,
    memory_review=MEMORY_REVIEW,
    desktop=AGENT_GATEWAY.desktop,
    checkpoint_recovery=AGENT_GATEWAY.checkpoint_recovery,
    shell=AGENT_GATEWAY.shell,
    goal_coordinator=BACKGROUND_GOAL_COORDINATOR,
    background_goals=BACKGROUND_GOALS,
    provider_configuration=PROVIDER_CONFIGURATION,
    telegram=TELEGRAM_SERVICE,
    start_planner=_RUNTIME_PLANNER_MODEL.workers.start,
    shutdown_planner=_RUNTIME_PLANNER_MODEL.workers.shutdown,
    start_continuations=AGENT_GATEWAY.continuations.start_runtime_continuations,
    shutdown_continuations=AGENT_GATEWAY.continuations.shutdown_runtime_continuations,
    start_cross_session=CROSS_SESSION.start,
    close_cross_session=CROSS_SESSION.close,
    replay_parent_continuations=partial(
        subagent_application.replay_sub_agent_parent_continuations, SUB_AGENT_COLLABORATION,
        interrupt=AGENT_GATEWAY.continuations.record_interrupted_runtime_task,
        reconcile_shell=AGENT_GATEWAY.continuations.reconcile_runtime_shell_continuations,
        reconcile_questions=AGENT_GATEWAY.questions.reconcile_runtime_continuations,
        emit_log=DASHBOARD_LOGS.emit_log,
    ),
    review_background_blocker=MEMORY_REVIEW_BACKGROUND_BLOCKER,
    reconcile_trace_policy=DIAGNOSTIC_SETTINGS.reconcile_diagnostic_trace_policy,
    emit_safety_posture=DIAGNOSTIC_SETTINGS.emit_safety_posture_snapshot,
    initialize_mcp_mount=initialize_agent_mcp_mount,
    clear_mcp_mount=partial(_publish_agent_mcp_app, None),
    monitor_status=partial(
        workspace_readiness.status_monitor_loop,
        read_snapshot=UNITY_STATUS.build_unity_status_snapshot,
        broadcast=EVENT_BUS.broadcast,
        emit_log=DASHBOARD_LOGS.emit_log_async,
        active_apply_recoveries=AGENT_GATEWAY.checkpoint_recovery._active_apply_recoveries,
        reconcile_unsettled=AGENT_GATEWAY.approval_transactions.reconcile_unsettled_apply_recoveries,
        list_interrupted=AGENT_GATEWAY.checkpoint_recovery.list_interrupted_apply_recoveries,
    ),
)


app.mount("/", AGENT_MCP_MOUNT, name="agent_mcp")


def main() -> int:
    return host_cli.main(
        app,
        owner_lease=host_lifecycle.BACKEND_OWNER_LEASE,
        reconcile_scan_mutations=lambda: AGENT_GATEWAY.tool_results.scan_store.reconcile_orphaned_mutations(),
        log_manager=DASHBOARD_LOGS.manager,
    )


if __name__ == "__main__":
    raise SystemExit(main())
