"""Wire the process-wide dashboard owners, tools, routers and lifecycle in registration order."""
from __future__ import annotations

from backend.host.app import create_app
from backend.transport.middleware import install_request_middleware
from backend.unity import write_previews
from backend.unity.mesh_triangle_audit import scan_mesh_triangles_sync
from backend.unity.write_contract import REQUIRED_VRCFORGE_UNITY_TOOLS, VRCFORGE_UNITY_MCP_BACKED_WRITE_TARGETS
from backend.application.turns import AppTurns
from backend.application.turn_completion import TurnCompletion
from backend.application.compaction import ManualCompaction
from backend.application.tool_blocks import InternalToolBlocks
from backend.application.mcp_selection import McpSelection
from backend.transport.http.mcp_client import build_mcp_client_router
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
import os
import subprocess
import secrets
import shutil
import sys
import time
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from threading import Lock, RLock
from typing import Any

AGENT_MCP_STDIO_MODE = "--agent-mcp-stdio" in sys.argv

from backend.common import atomic_io, redaction, values as backend_values
from backend.common.values import (
    ensure_dict,
    ensure_dict_payload,
    ensure_list_payload,
    extract_json_block,
    normalize_bool,
    normalize_path_string,
    utc_now_iso,
)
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
from backend.transport.auth import DashboardAuth
from backend.transport.errors import (
    to_http_exception,
    with_supervised_write_http_errors,
    with_unity_http_errors,
)
from backend.transport.http.access import build_router as build_access_router
from backend.transport.http.connectors import build_app_connectors_router, build_connectors_router
from backend.transport.http.desktop import build_desktop_actions_router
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
from bounded_process import run_bounded_process
from alcom_litedb_reader import read_alcom_litedb_projects
from backend.host import updates
from backend.workspace import connection as workspace_connection, guard as workspace_guard
from backend.workspace.connection import build_agent_connection_request, build_agent_dashboard_request
from backend.context import observations as context_observations, resources as context_resources
from backend.tools import scoped_catalog
from agent_completion_verifier import UnityConsoleCompletionVerifier
from agent_harness_journey import RuntimeJourneyReceiptAuthority
from agent_visual_capture_evidence import ManagedVisualCaptureAuthority
from scene_capture_preview import publish_local_image_preview, publish_scene_capture_preview

from backend.workspace import processes as workspace_processes

from backend.host.gateway import AgentGateway
from external_mcp_approval import create_agent_mcp_app
from external_installed_skill_registry import ExternalInstalledSkillRegistryService
import runtime_queue_port as runtime_queue_ports
from backend.approval import review as approval_review
from authoritative_unity_writes import AuthoritativeUnityWriteError
from backend.host import lifecycle as host_lifecycle, server as host_server
from backend.workspace import readiness as workspace_readiness
from backend.application.system import request_owned_shutdown
from backend.transport.http.system import build_router as build_system_router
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

from parameter_bit_packing import (
    TOOL_NAME as PARAMETER_BIT_PACKING_TOOL,
    build_wrapper_arguments as build_parameter_bit_packing_wrapper_arguments,
)
from context_compaction import compact_context
from developer_options_guard import DeveloperOptionsGuard
from backend.application import settings as settings_workflow
from backend.transport.http.settings import build_settings_router
from backend.diagnostics import logs as dashboard_log_operations
from backend.application import diagnostics as diagnostic_workflow
from backend.diagnostics import doctor as doctor_checks, support as diagnostic_support
from backend.diagnostics.sidebar import DoctorSidebar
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
from prepared_shader_tuning_writes import canonical_sha256 as shader_evidence_sha256
from prepared_file_imports import verify_directory, verify_regular_file
from backend.external.connectors import ExternalConnectors
from investigation_sources import collect_investigation_records
from memory_review_dashboard_adapter import MemoryReviewDashboardAdapter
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
from backend.workspace.package_progress import PackageTransfers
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
from runtime_settings_safety import load_runtime_settings_safely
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
from backend.providers.configuration import catalog_reasoning_efforts, provider_auth_label, resolve_vertex_project_location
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
from unity_mcp_core_client import UnityMcpCoreClient
from unity_status_service import UnityStatusPorts, UnityStatusService
from unity_dependency_preflight import VRCHAT_SDK_PACKAGE_IDS, build_unity_dependency_preflight_report
import vrcforge_runtime_paths as runtime_paths


DASHBOARD_DIR, LOG_DIR, ARTIFACTS_DIR, CONFIG_PATH = host_settings.configure_dashboard_paths()
TOOLS_DIR = runtime_paths.ROOT_DIR / "tools"
CONFIG_DOCUMENT_LOCK = RLock()
PROJECT_SELECTION_SCHEMA = "vrcforge.selected_project.v1"
LOG_RETENTION = timedelta(days=5)
AGENT_GATEWAY_CONFIG_PATH = runtime_paths.CONFIG_DIR / "agent_gateway.json"
AGENT_GATEWAY_AUDIT_DIR = unity_results.DASHBOARD_ARTIFACTS_DIR / "agent_gateway"
DIAGNOSTICS_CONFIG_PATH = runtime_paths.CONFIG_DIR / "diagnostics.json"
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

ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
unity_results.DASHBOARD_ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
vision_audit.MANAGED_VISUAL_CAPTURE_AUTHORITY = ManagedVisualCaptureAuthority(
    unity_results.DASHBOARD_ARTIFACTS_DIR / "latest",
    trusted_anchor=ARTIFACTS_DIR,
)
runtime_paths.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
LOG_DIR.mkdir(parents=True, exist_ok=True)

from dashboard_api_models import (
    ConnectionRequest,
    ManualBlendshapeApplyRequest,
    UndoBlendshapeRequest,
    ClothingApplyFxRequest,
)


app = create_app(DASHBOARD_DIR, unity_results.DASHBOARD_ARTIFACTS_DIR, ARTIFACTS_DIR)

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
        cached_reasoning_efforts=PROVIDER_MODEL_CATALOG.cached_reasoning_efforts,
        catalog_reasoning_efforts=partial(catalog_reasoning_efforts, PROVIDER_MODEL_CATALOG),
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
unity_capture.to_artifact_url = APP_AUTH.to_artifact_url
unity_capture.emit_log = DASHBOARD_LOGS.emit_log
unity_shaders.map_write_error = to_http_exception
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
unity_observation.reconcile_gesture_manager_pending_recovery = AGENT_GATEWAY.approval_transactions.reconcile_gesture_manager_pending_recovery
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
    unfinished_handoff=AGENT_GATEWAY.progress_writes.unfinished_handoff,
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
    goal_coordinator=BACKGROUND_GOAL_COORDINATOR, goals=BACKGROUND_GOALS,
    approvals=AGENT_GATEWAY.approval_transactions, events=EVENT_BUS, completion=TURN_COMPLETION,
    seed_handoff_progress=AGENT_GATEWAY.progress_writes.seed_handoff,
)
CROSS_SESSION.execute = APP_TURNS.execute
turn_routes.turns = APP_TURNS
turn_routes.authenticate_agent_request = authenticate_agent_request

host_lifecycle.BACKEND_OWNER_LEASE = BackendOwnerLease(partial(AGENT_GATEWAY.audit.data_path, "backend-owner.lock"))
SUB_AGENT_COMPLETION = subagent_application.SubAgentCompletion(
    resume_parent=AGENT_GATEWAY.continuations.resume_runtime_task_after_sub_agent, publish=TURN_COMPLETION.publish,
    interrupt=AGENT_GATEWAY.continuations.record_interrupted_runtime_task, emit_log=DASHBOARD_LOGS.emit_log,
)


def _parent_delivery_settled() -> None:
    AGENT_GATEWAY.turns.notify_parent_delivery_settled()
    CROSS_SESSION.notify_available()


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
        recover_blocked_worker=partial(subagent_application.recover_blocked_worker,
                                       AGENT_GATEWAY.runtime_runs.read_events,
                                       AGENT_GATEWAY.approval_transactions.list_approvals),
        task_status_changed=lambda payload: publish_sub_agent_task_status(EVENT_BUS.broadcast_from_sync, payload),
        parent_delivery_settled=_parent_delivery_settled,
        cancel_child_runtime=AGENT_GATEWAY.turns.cancellation.request_runtime_cancel,
        child_steering=AGENT_GATEWAY.turns.steering,
        defer_cancelled_parent_delivery=partial(subagent_application.defer_cancelled_parent_delivery, EVENT_BUS.event_loop),
        defer_projection_load=True,
        resolve_model_route=partial(subagent_application.resolve_model_route, PROVIDER_CONFIGURATION),
    )
)
SUB_AGENT_ACTIONS = subagent_application.SubAgentActions(
    SUB_AGENT_COLLABORATION, AGENT_GATEWAY.turns.scope,
    child_catalog=lambda active: RUNTIME_CATALOG.read_tools("execution", project_context_active=active),
)
AGENT_GATEWAY.bind_runtime_subagent_control(
    active_parent_task_ids=SUB_AGENT_COLLABORATION.active_parent_task_ids,
    cancel_task=SUB_AGENT_COLLABORATION.cancel_task,
    role_catalog=_SUB_AGENT_ROLES,
    worker_turn_settled=SUB_AGENT_COLLABORATION.settle_worker_turn,
    parent_delivery_pending=SUB_AGENT_COLLABORATION.parent_delivery_pending,
    recent_resumable_tasks=SUB_AGENT_COLLABORATION.recent_resumable_tasks,
    child_turn_sessions=SUB_AGENT_COLLABORATION.child_turn_sessions,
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
    publish_app=AGENT_MCP_MOUNT.publish,
    emit_log=DASHBOARD_LOGS.emit_log,
)


install_request_middleware(
    app, auth=APP_AUTH, record_interaction=DASHBOARD_LOGS.record_debug_interaction,
    authenticate_agent_request=authenticate_agent_request,
    startup_pending=lambda: host_lifecycle.DASHBOARD_RUNTIME_STARTUP_TASK is not None,
    startup_error=host_lifecycle.dashboard_runtime_startup_error,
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
    SUB_AGENT_COLLABORATION.child_turn_sessions,
))
app.include_router(runtime_run_http_routes.reads)


app.include_router(turn_routes.cancellation)


app.include_router(runtime_run_http_routes.queue)


cancel_app_desktop_screenshot = partial(capture_application.cancel_app_desktop_screenshot, approvals=AGENT_GATEWAY.approval_transactions)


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
    manager_busy=projects_application.project_manager_busy,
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
MCP_CLIENTS = AGENT_GATEWAY.mcp_clients
app.include_router(build_mcp_client_router(MCP_CLIENTS))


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
    sidebar=DoctorSidebar(
        EVENT_BUS.send_to_desktop_from_sync,
        lambda: AGENT_GATEWAY.runtime_sessions.stream_context(),
        lambda **keys: AGENT_GATEWAY.runtime_sessions.cancel_requested(**keys),
    ),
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
app.include_router(diagnostic_routes.build_router(DIAGNOSTICS, APP_AUTH))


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
    desktop_bridge=lambda socket: APP_AUTH.request_transport_component(socket) == "ipc",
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
unity_capture.APPROVED_CAPTURE_PORTS = unity_capture.ApprovedCapturePorts(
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


audit_managed_avatar_multi_screenshot_for_agent = with_unity_http_errors(partial(
    capture_application.audit_managed_avatar_multi_screenshot_for_agent, turn_scope=AGENT_GATEWAY.turns.scope,
))


AGENT_GATEWAY.turns.vision_analyze_fn = vision_audit.PROVIDER_VISION.analyze


_workspace_project_snapshot = partial(
    projects_application.workspace_project_snapshot, load_settings=load_dashboard_settings, unity_status=UNITY_STATUS,
)


get_unitypackage_import_status_sync = partial(
    recoveries_application.get_unitypackage_import_status_sync, approvals=AGENT_GATEWAY.approval_transactions,
)


UNITY_CONSOLE_COMPLETION_VERIFIER = UnityConsoleCompletionVerifier(unity_job_status.read_agent_compile_errors)
unity_checkpoint_io.load_dashboard_settings = load_dashboard_settings
unity_checkpoint_io.UNITY_CONSOLE_COMPLETION_VERIFIER = UNITY_CONSOLE_COMPLETION_VERIFIER
unity_approved_writes.load_dashboard_settings = load_dashboard_settings
unity_approved_writes.UNITY_CONSOLE_COMPLETION_VERIFIER = UNITY_CONSOLE_COMPLETION_VERIFIER
unity_backup.load_dashboard_settings = load_dashboard_settings
unity_backup.DASHBOARD_LOGS = DASHBOARD_LOGS
unity_checkpoint_footprint.load_dashboard_settings = load_dashboard_settings
unity_checkpoint_footprint.lookup_write_handler = AGENT_GATEWAY.approval_transactions.registered_write_handler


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
    register_general_tools(
        AGENT_GATEWAY.register_tool,
        register_write_handler,
        publish_local_image_preview=lambda image, project_root, session_id: publish_local_image_preview(
            AGENT_GATEWAY.resources.registry, image, project_path=project_root,
            session_id=session_id, context_id=AGENT_GATEWAY.resources.context.get() or f"runtime:{session_id}",
        ),
    )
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
        gesture_manager_status_sync=unity_observation.gesture_manager_status_sync,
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
        preview_move_asset_sync=write_previews.preview_move_asset_sync,
        publish_project_selection_state=publish_project_selection_state,
        read_recent_logs_tool=DIAGNOSTIC_SETTINGS.read_recent_logs_tool,
    )
    register_previews.register_previews(
        register_write_handler=register_write_handler,
        registry=AGENT_GATEWAY,
        preview_atomic_reference_rename_sync=write_previews.preview_atomic_reference_rename_sync,
        preview_component_feature_sync=write_previews.preview_component_feature_sync,
        preview_constraint_sources_sync=write_previews.preview_constraint_sources_sync,
        preview_material_texture_assignment_sync=write_previews.preview_material_texture_assignment_sync,
        preview_material_variant_flatten_sync=write_previews.preview_material_variant_flatten_sync,
        preview_model_import_settings_sync=write_previews.preview_model_import_settings_sync,
        preview_parameter_bit_packing_sync=write_previews.preview_parameter_bit_packing_sync,
        preview_project_asset_copy_sync=write_previews.preview_project_asset_copy_sync,
        preview_renderer_material_slot_sync=write_previews.preview_renderer_material_slot_sync,
        preview_scene_asset_duplicate_sync=write_previews.preview_scene_asset_duplicate_sync,
        preview_scene_object_copy_sync=write_previews.preview_scene_object_copy_sync,
        preview_texture_import_settings_sync=write_previews.preview_texture_import_settings_sync,
        shader_vision_protection=SHADER_VISION_PROTECTION,
    )
    register_writes.register_writes(
        approvals=AGENT_GATEWAY.approval_transactions,
        register_write_handler=register_write_handler,
        registry=AGENT_GATEWAY,
        apply_avatar_encryption_sync=unity_protection.apply_avatar_encryption_sync,
        apply_shader_material_plan_approved_sync=unity_shaders.apply_shader_material_plan_approved_sync,
        apply_shader_tuning_preset_approved_sync=unity_shaders.apply_shader_tuning_preset_approved_sync,
        avatar_tuning_approved_writes=AVATAR_TUNING_APPROVED_WRITES,
        capture_avatar_multi_screenshot_approved_sync=unity_capture.capture_avatar_multi_screenshot_approved_sync,
        capture_avatar_screenshot_approved_sync=unity_capture.capture_avatar_screenshot_approved_sync,
        checkpoint_recovery=AGENT_GATEWAY.checkpoint_recovery,
        core_write_targets=VRCFORGE_UNITY_MCP_BACKED_WRITE_TARGETS,
        doctor_safe_fix_for_agent_sync=DIAGNOSTICS.doctor_safe_fix_for_agent_sync,
        duplicate_project_asset_sync=write_previews.duplicate_project_asset_sync,
        duplicate_scene_asset_sync=write_previews.duplicate_scene_asset_sync,
        execute_shell_payload=AGENT_GATEWAY.shell.execute_payload,
        external_installed_skill_registry=EXTERNAL_INSTALLED_SKILL_REGISTRY,
        gesture_manager_enter_play_mode_finalize=unity_observation.gesture_manager_enter_play_mode_finalize,
        package_install_approved_write=PACKAGE_INSTALL_APPROVED_WRITE,
        prepare_atomic_reference_rename_request=write_previews.prepare_atomic_reference_rename_request,
        prepare_component_feature_request=write_previews.prepare_component_feature_request,
        prepare_constraint_sources_request=write_previews.prepare_constraint_sources_request,
        prepare_material_shader_assignment_request=write_previews.prepare_material_shader_assignment_request,
        prepare_material_texture_assignment_request=write_previews.prepare_material_texture_assignment_request,
        prepare_material_variant_flatten_request=write_previews.prepare_material_variant_flatten_request,
        prepare_model_import_settings_request=write_previews.prepare_model_import_settings_request,
        prepare_move_asset_request=write_previews.prepare_move_asset_request,
        prepare_parameter_bit_packed_clone_request=write_previews.prepare_parameter_bit_packed_clone_request,
        prepare_renderer_material_slot_request=write_previews.prepare_renderer_material_slot_request,
        prepare_scene_object_prefab_request=write_previews.prepare_scene_object_prefab_request,
        prepare_texture_import_settings_request=write_previews.prepare_texture_import_settings_request,
        reapply_shader_tuning_history_approved_sync=unity_shaders.reapply_shader_tuning_history_approved_sync,
        remove_avatar_encryption_sync=unity_protection.remove_avatar_encryption_sync,
        restore_shader_material_plan_approved_sync=unity_shaders.restore_shader_material_plan_approved_sync,
        skill_packages=SKILL_PACKAGES,
        unity_console_completion_verifier=UNITY_CONSOLE_COMPLETION_VERIFIER,
        preview_clothing_fx=CLOTHING_FX_READ.preview_apply_clothing_fx,
        wardrobe_outfit_approved_writes=WARDROBE_OUTFIT_APPROVED_WRITES,
        wardrobe_outfit_workflows=WARDROBE_OUTFIT_WORKFLOWS,
    )


PROVIDER_CONFIGURATION.current_api_config()


if workspace_selection.DASHBOARD_STATE is None:
    workspace_selection.DASHBOARD_STATE = host_settings.initial_workspace_selection(PROVIDER_CONFIGURATION)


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
            read_roots=AGENT_GATEWAY.turns.scope.runtime_subagent_read_roots(),
            bound_project=getattr(AGENT_GATEWAY.turns.scope._runtime_skill_scope.get(), "project_root", ""),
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
PACKAGE_TRANSFERS = PackageTransfers(EVENT_BUS.broadcast_from_sync)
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
        active_transfers=PACKAGE_TRANSFERS.read,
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
        turn_context=AGENT_GATEWAY.runtime_sessions.stream_context,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
)
VPM_PACKAGE_INSTALL_EXECUTOR = VpmPackageInstallExecutor(
    VpmPackageInstallExecutionPorts(
        detect_package=PACKAGE_DETECTION.detect,
        process_environment=lambda: os.environ,
        run_install_process=run_bounded_process,
        progress_for=PACKAGE_TRANSFERS.publisher,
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
        preview_material_assignment=write_previews.preview_material_shader_assignment_sync,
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
        scan_mesh_triangles=scan_mesh_triangles_sync,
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
                        write_previews.preview_parameter_bit_packing_sync,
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


def _catalog_unity_status():
    loop = AGENT_GATEWAY.turns.scope._runtime_skill_scope.get()
    root = loop.project_root if loop else getattr(workspace_selection.DASHBOARD_STATE, "selected_project_path", "")
    status = workspace_readiness.CURRENT_UNITY_STATUS or {}
    if root and status.get("projectPath") and os.path.normcase(os.path.normpath(root)) == os.path.normcase(os.path.normpath(status["projectPath"])):
        return status
    return {}


AGENT_GATEWAY.external_catalog.unity_status = _catalog_unity_status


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
        mcp_tools=MCP_CLIENTS.planner_tools,
    )

RUNTIME_CATALOG = create_runtime_planner_catalog()
RUNTIME_CATALOG_SCOPE = scoped_catalog.CatalogScope()
INTERNAL_TOOL_BLOCKS = InternalToolBlocks(
    RUNTIME_CATALOG, RUNTIME_CATALOG_SCOPE, AGENT_GATEWAY.runtime_sessions,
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
    mcp_clients=MCP_CLIENTS,
    clear_mcp_mount=partial(AGENT_MCP_MOUNT.publish, None),
    monitor_status=partial(
        workspace_readiness.status_monitor_loop,
        read_snapshot=UNITY_STATUS.build_unity_status_snapshot,
        broadcast=EVENT_BUS.broadcast,
        emit_log=DASHBOARD_LOGS.emit_log_async,
        active_apply_recoveries=AGENT_GATEWAY.checkpoint_recovery._active_apply_recoveries,
        reconcile_unsettled=AGENT_GATEWAY.approval_transactions.reconcile_unsettled_apply_recoveries,
        next_checkpoint_job_poll=AGENT_GATEWAY.approval_transactions.next_checkpoint_job_poll,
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
