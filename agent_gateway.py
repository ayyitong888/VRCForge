from __future__ import annotations
from backend.context import assembly as context_assembly

from dashboard_foundation import read_vrcforge_version
from agent_builtin_skill_catalog import (
    AVATAR_ENCRYPTION_TOOL_SPECS,
    AVATAR_ENCRYPTION_TOOL_NAMES,
    AVATAR_ENCRYPTION_READ_TOOL_NAMES,
    AVATAR_ENCRYPTION_PLAN_TOOL_NAMES,
    AVATAR_ENCRYPTION_STATUS_TOOL_NAMES,
    AVATAR_ENCRYPTION_APPLY_REQUEST_TOOL_NAMES,
    AVATAR_ENCRYPTION_REMOVE_REQUEST_TOOL_NAMES,
    AVATAR_ENCRYPTION_DISALLOWED_WRITE_TOOLS,
)

from external_mcp_tool_blocks import (
    EXTERNAL_MCP_DEFAULT_TOOL_BLOCK,
    EXTERNAL_MCP_TOOL_BLOCK_BRANCHES,
    EXTERNAL_MCP_TOOL_BLOCK_ROOTS,
    EXTERNAL_MCP_TOOL_BLOCKS,
    EXTERNAL_MCP_READ_TOOL_BLOCKS,
    EXTERNAL_MCP_WRITE_TOOL_BLOCKS,
)
import asyncio
import contextvars
import json
import os
from atomic_file_replace import rotate_jsonl_if_large
import re
import secrets
import shutil
import subprocess
import threading
import time
import zipfile
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping, Sequence

from agent_memory_store import AgentMemoryStore
from backend.memory.evidence import validated_memory_evidence_for_applied_write
from backend.application.memory import MemoryAccess
from backend.memory.instructions import UserInstructions, inject_user_constraints, serialize_user_constraints, with_user_constraints
from backend.memory.store import AcceptedMemory
from agent_memory_tools import MEMORY_TOOL_NAMES, MEMORY_WRITE_TOOLS
from agent_tool_result_reader import TOOL_NAME as RESULT_READER_TOOL, read_tool_result
from agent_scan_result_store import ScanResultStore
from know_yourself_skill import bind_know_yourself_caller
import agent_command_safety as command_safety
from backend.context import knowledge, observations as planner_observations
from backend.common import paths as backend_paths
from backend.common.atomic_io import (
    flush_and_fsync,
)
from backend.common.redaction import (
    redact_background_goal_persistence,
    redact_runtime_tool_result,
    redact_sensitive,
    summarize_params,
)
from backend.common.state_lock import local_state_write_guard
from backend.common.values import (
    ensure_dict,
    ensure_list,
    ensure_string_list,
    normalize_risk_level,
    summarize_text,
    utc_now_iso,
)
from backend.external.auth import authenticate
from backend.external.config import (
    AgentGatewayConfig,
    ExternalConfigStore,
    SHELL_PREFIX_APPROVAL_CATEGORY,
    normalize_execution_mode,
    normalize_project_category_allow_rules,
    roslyn_available,
)
from backend.providers.vision import run_vision_analysis
from backend.reflection import scheduler as review_scheduler
from backend.skills import catalog as skill_catalog
from backend.skills.catalog import _path_is_link_like
from backend.application.external_agent import EXTERNAL_CHECKPOINT_RESTORE_TOOLS, ExternalAgentTools, RegisteredToolCalls
from backend.tools.dispatch import ToolDispatch, reject_invalid_tool_arguments
from backend.tools import catalog as tool_catalog, contracts as tool_contracts
from backend.tools.catalog import EXTERNAL_AGENT_INTERNAL_TOOLS
from backend.tools.contracts import (
    EXPOSURE_LAYER_PLANNING,
    EXPOSURE_LAYER_EXECUTION,
    WRAPPER_ONLY_WRITE_TARGETS,
    normalize_exposure_layer,
    _gateway_tool_admission_error,
    AgentDesktopGatewayError,
    AgentGatewayError,
    AgentTool,
    AgentWriteHandler,
    ToolHandler,
)
from agent_shell_service import (
    SHELL_RUNNER_NATIVE as SHELL_OWNER_RUNNER_NATIVE,
    SHELL_RUNNER_POWERSHELL as SHELL_OWNER_RUNNER_POWERSHELL,
    AgentShellPorts,
    AgentShellService,
    ShellApprovalPorts,
    ShellApprovalRequest,
    ShellProcessPorts,
    summarize_shell_result as summarize_owned_shell_result,
)
from backend.desktop import actions as desktop_actions, images as desktop_images, shell as desktop_shell
from backend.desktop.agent_shell_process_supervisor import ShellSessionPorts

if TYPE_CHECKING:
    from backend.approval.transactions import AgentApprovalTransactionService
    from backend.approval.recovery import AgentCheckpointRecoveryService
from backend.tasks.goals import (
    AgentGoalService,
    GoalApprovalStatePorts,
    GoalEventPorts,
    GoalStorePorts,
    scoped_goal_requirement_gaps,
)
from agent_question_service import (
    AgentQuestionPersistence,
    AgentQuestionPersistencePorts,
    AgentQuestionScopePorts,
    AgentQuestionService,
    GoalQuestionResolutionPort,
    RuntimeQuestionResolutionPort,
)
from backend.application.progress import ProgressWrites
from backend.common.records import EventJournal
from backend.tasks.progress import (
    AgentProgressDomain,
    require_agent_item_scope,
)
from desktop_computer_use_service import DesktopComputerUsePorts, DesktopComputerUseService
from desktop_worker import DesktopActionBrokerError
from optimization_service import (
    OPTIMIZATION_GATEWAY_TOOL_NAMES,
    OPTIMIZATION_TOOL_DEFINITIONS,
    STABLE_OPTIMIZATION_APPLY_REQUEST_GATEWAY_NAMES,
)
from path_to_skill_controller import PATH_TO_SKILL_PREVIEW_INPUT_SCHEMA, PATH_TO_SKILL_WRITE_INPUT_SCHEMA
from agent_runtime_session_state import AgentRuntimeSessionState, AgentRuntimeSessionStatePorts
from agent_investigation_context import investigation_context
from agent_runtime_turn_identity import (
    continuation_client_turn_id,
    continuation_identity,
    dispatch_turn_id,
)
from agent_native_history_store import NativeHistoryStore, project_native_binding
from agent_runtime_native_turn import NativeRuntimeTurn
from agent_progress_evidence import accepted_receipt
from channel_project_selection import TOOL_NAME as PROJECT_SELECTION_TOOL, register_channel_project_selection
from backend.sessions.queue import (
    AgentRuntimeFollowupQueue,
    FollowupQueuePorts,
)
from backend.sessions import admission as session_admission, runs as session_runs
from backend.sessions.runs import AgentRuntimeRunLedger, AgentRuntimeRunLedgerPorts
from agent_runtime_event_projection import project_runtime_turn_event
from agent_runtime_skill_executor import (
    AgentRuntimeSkillExecutor,
    AgentRuntimeSkillExecutorPorts,
)
from agent_task_loop import (
    SUB_AGENT_TASK_TOOLS,
    repair_legacy_subagent_batch_identities,
    AgentTaskLoop,
    approval_task_context,
    prepare_approval_task_continuation,
    prepare_shell_task_continuation,
    prepare_sub_agent_task_continuation,
)
from checkpoint_user_policy import (
    bind_approved_write,
)
from agent_tool_result_contract import (
    normalize_agent_tool_result,
)
from external_tool_result_contract import (
    build_external_tool_error,
    external_exception_details,
    external_exception_raw_result,
    external_write_failure_view,
    is_mcp_error_status,
    PAGE_PROGRESS_FIELDS,
    strip_deleted_status_fields,
)
from agent_general_no_progress import (
    LOOP_REMINDER,
    general_read_observation_key,
)
from backend.common.paths import authorized_path
from backend.agent.planner import RuntimePlannerService
from backend.agent.turns import TurnEngine
from backend.agent.steering import RuntimeSteering
from backend.agent.cancellation import TurnCancellation
from backend.agent.turn_scope import TurnScope, _RUNTIME_TASK_LINK_AUTHORITY
from backend.agent.events import QuestionUpdates
from backend.tools.schemas import validate_planner_tool_arguments
from tool_effect import ToolEffect
from approved_unity_execution import (
    bind_approved_unity_execution,
    build_approved_unity_execution_plan,
    create_approved_unity_execution_plan,
    validate_approved_unity_execution_plan,
)
from external_mcp_approval import ExternalMcpApproval, create_agent_mcp_app
from external_mcp_knowledge import ExternalKnowledge
from backend.external.catalog import (
    external_mcp_activity_status, external_mcp_visible_value,
)
from backend.external.gateway_catalog import (
    ExternalMcpGatewayCatalog, _external_tool_requires_project_path, normalize_external_mcp_tool_blocks,
    project_external_descriptors,
)
from unity_mcp_core_client import (
    capture_unity_mcp_core_call_audits,
    list_connected_project_roots,
)
from execution_target import normalize_project_root, project_root_key, validate_execution_target
from outfit_import_receipt import (
    OUTFIT_IMPORT_PLAN_TOOL, OUTFIT_IMPORT_TOOL, package_preview_receipt,
)
from mcp_tool_descriptor import (
    canonical_mcp_tool_name,
    identity_scope,
)
from backend.external.resources import ExternalResources
from backend.tools.results import ToolResults
from backend.workspace.guard import PROJECT_PATH_KEYS, WorkspaceGuard
from backend.workspace.projects import extract_project_root
from mcp_resource_registry import McpResourceRegistry
from mcp_prompt_registry import McpPromptRegistry
from operation_context import bind_operation_context
from backend.approval.audit import AuditService
from backend.approval.checkpoints import PROJECT_CHAT_CHECKPOINT_TARGET, is_unity_project_root
from backend.approval.settings import AdvancedSettings


CONTEXT_USAGE_SCHEMA = "vrcforge.context_usage.v1"
RUNTIME_CONTEXT_COMPACTION_SCHEMA = "vrcforge.runtime_context_compaction.v1"
RUNTIME_CONTEXT_COMPACTION_TRIGGER_RATIO = 0.85
RUNTIME_CONTEXT_COMPACTION_HARD_RATIO = 0.95
# Runtime observation status is a bounded, read-only tool in its own category;
# its start operation remains a supervised write handler.
RUNTIME_DIRECT_SKILL_CATEGORIES = {"read/debug", "plan/preview", "runtime/observation"}
# Interactive work stops on the model's final assistant response. Automation
# may explicitly set maxAgenticTurns; tool calls remain telemetry only and
# completion remains Runtime-verified.
# The external MCP view is a block-scoped projection of the same registered
# Tool definitions and handlers used by the internal Agent. Chat, memory,
# generic file/Web access, planner controls, and runtime-management tools stay
# internal-only; shared Unity atoms must never be re-described independently.


# The texture-import preview and apply endpoints are two views of the same
# atomic operation. Keep one public schema so internal/external agents cannot
# drift into guessing different field names for the shared Core handler.
from unity_shared_input_schemas import (
    TEXTURE_IMPORT_SETTINGS_PUBLIC_INPUT_SCHEMA,
    _PROJECT_PATH_PROPERTY,
    _AVATAR_PATH_PROPERTY,
    MATERIAL_TEXTURE_ASSIGNMENT_PUBLIC_INPUT_SCHEMA,
    RENDERER_MATERIAL_SLOT_PUBLIC_INPUT_SCHEMA,
    SCENE_OBJECT_DUPLICATE_PUBLIC_INPUT_SCHEMA,
    SCENE_ASSET_DUPLICATE_PUBLIC_INPUT_SCHEMA,
    AVATAR_DESCRIPTOR_WRITE_PUBLIC_INPUT_SCHEMA,
    ANIMATION_CURVE_WRITE_PUBLIC_INPUT_SCHEMA,
    EXPRESSION_PARAMETERS_MANAGE_PUBLIC_INPUT_SCHEMA,
    EXPRESSION_MENU_MANAGE_PUBLIC_INPUT_SCHEMA,
    MANAGE_FX_ANIMATOR_PUBLIC_INPUT_SCHEMA,
)


# Unity read schemas are shared by the internal and external tool catalogues.
# Keeping only the task-disambiguating fields here makes lazy-loaded blocks
# useful without inflating every agent turn with handler implementation detail.
from unity_read_input_schemas import UNITY_READ_TOOL_INPUT_SCHEMAS

from unity_write_input_schemas import EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS


from unity_tool_schema_projection import (
    _with_execution_target_schema,
    canonical_unity_read_tool_input_schema,
    canonical_unity_write_tool_input_schema,
)


from backend.agent.tool_actions import GENERAL_READ_TOOLS as _EXTERNAL_GENERAL_READ_TOOLS, invoke_runtime_tool


# Goal 唤醒调度的护栏：重复间隔必须落在 [5 分钟, 7 天]，
# 防止误配置把网关变成高频自动执行器。


class AgentGateway(ExternalMcpApproval):
    def __init__(
        self,
        config_path: Path,
        audit_dir: Path,
        public_base_url: str = "http://127.0.0.1:8757",
        *,
        desktop_capture_dir: Path | None = None,
        desktop_actions_changed: Callable[[], None] | None = None,
        desktop_controller_factory: Callable[[Path], Any] | None = None,
        shell_process_ports: ShellProcessPorts | None = None,
        shell_session_ports: ShellSessionPorts | None = None,
        skill_package_write_lock: AbstractContextManager[object] | None = None,
        background_activity_started: Callable[[str], Any] | None = None,
        runtime_turn_completed: Callable[[dict[str, Any]], None] | None = None,
        runtime_status_changed: Callable[[dict[str, Any]], None] | None = None,
        runtime_timeline_changed: Callable[[dict[str, Any]], None] | None = None,
        runtime_progress_changed: Callable[[dict[str, Any]], None] | None = None,
        progress_config: Callable | None = None,
        runtime_question_posted: Callable[[Mapping[str, Any]], None] | None = None,
        vision_profile_enabled: Callable[[], bool] | None = None,
        runtime_subagent_active_parent_task_ids: Callable[..., list[str]] | None = None,
        runtime_subagent_cancel_task: Callable[[str], Any] | None = None,
        project_selection_request: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        load_mcp_resources: bool = True,
    ) -> None:
        self.audit_dir = audit_dir
        self.public_base_url = public_base_url.rstrip("/")
        self._project_selection_request = project_selection_request
        self._tools: dict[str, AgentTool] = {}
        self._write_handlers: dict[str, AgentWriteHandler] = {}
        # Explicit per-instance additions are used only when a host registers a
        # reviewed Unity-facing handler that is not in the built-in external
        # catalogue. Internal registration alone never exposes a tool.
        self._external_mcp_tool_block_overrides: dict[tuple[str, bool], str] = {}
        self._approvals: dict[str, dict[str, Any]] = {}
        # External MCP confirmation proposals are bounded to this gateway
        # lifetime, protected by the gateway lock, authenticated by the MCP
        # bearer boundary, and consumed exactly once.
        self._external_mcp_write_confirmations: dict[str, dict[str, Any]] = {}
        # The transport owns connection lifetime; the UI reads its existing
        # sessions instead of guessing from the age of a bearer-auth check.
        self._external_mcp_connection_status: Callable[[], dict[str, Any]] | None = None
        self._skill_package_write_lock_bound = skill_package_write_lock is not None
        self._skill_package_write_lock = skill_package_write_lock or nullcontext()
        self._lock = threading.RLock()
        self.external_config = ExternalConfigStore(config_path, self._lock)
        self.external_catalog = ExternalMcpGatewayCatalog(
            self._tools, self._write_handlers, self._external_mcp_tool_block_overrides, self._lock, self.external_config,
        )
        # Private, authenticated session/project-owned snapshots. Finite DB
        # handles belong to this gateway; permanent chat deletion removes data.
        self.tool_results = ToolResults(ScanResultStore(self.audit_dir / "scan-results", self._lock))
        # One process-owned registry backs the internal Agent and both MCP
        # protocol projections. Files live under the existing local audit
        # authority; access remains gated by the Gateway bearer boundary.
        # STDIO bridge processes proxy the already-running HTTP Gateway and do
        # not serve Resource endpoints themselves, so they must not load the
        # potentially large on-disk registry during bridge startup.
        registry = None
        if load_mcp_resources:
            registry = McpResourceRegistry(
                self.audit_dir / "mcp-resources",
            )
        self._runtime_shell_completion_ids: set[str] = set()
        self._runtime_shell_completion_order: list[str] = []
        self._runtime_continuations_inflight: set[str] = set()
        self._runtime_continuation_condition = threading.Condition(self._lock)
        self._question_continuations_inflight: set[str] = set()
        self._tool_agent_context: contextvars.ContextVar[str] = contextvars.ContextVar(
            "vrcforge_tool_agent",
            default="",
        )
        self._tool_owner_context: contextvars.ContextVar[str] = contextvars.ContextVar(
            "vrcforge_tool_owner",
            default="",
        )
        # Session context selects current resources, never project permissions.
        # HTTP binds a server-issued owner; runtime binds its accepted session.
        resource_context = (
            registry.context if registry is not None
            else contextvars.ContextVar("vrcforge_resource_session", default=None)
        )
        self.workspace_guard = WorkspaceGuard(resource_context, list_connected_project_roots, self._lock)
        self.resources = ExternalResources(
            registry, resource_context, self.workspace_guard, self._write_handlers.__contains__,
        )
        # One Gateway-owned, call-scoped runtime reference. No network caller
        # can supply it; the binding is reset after each synchronous dispatch.
        self._selection_recorded = contextvars.ContextVar("project_selection_recorded", default=False)
        self._runtime_skill_scope: contextvars.ContextVar[AgentTaskLoop | None] = contextvars.ContextVar(
            "vrcforge_runtime_skill_scope", default=None,
        )
        self._runtime_legacy_progress_graph: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
            "vrcforge_runtime_legacy_progress_graph", default=None,
        )
        self._runtime_subagent_read_scope: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar(
            "vrcforge_runtime_subagent_read_scope", default=(),
        )
        self._runtime_session_state = AgentRuntimeSessionState(
            AgentRuntimeSessionStatePorts(shared_state_lock=self._lock,
                native_history_store=NativeHistoryStore(self.audit_dir / "native-history"),
                recover_native_results=lambda session_id, snapshot, pending: self.approval_transactions.recover_native_results(
                    session_id, snapshot, pending
                ),
                discard_result_snapshots=lambda session_id: self.tool_results.scan_store.delete(session_id))
        )
        self._runtime_followup_queue = AgentRuntimeFollowupQueue(
            FollowupQueuePorts(path=self.audit_dir / "runtime-followups.json", lock=self._lock)
        )
        self.journal = EventJournal(self._lock)
        self.progress = AgentProgressDomain(
            self._lock, self.journal, self.audit_dir / "agent-progress.jsonl", runtime_progress_changed or (lambda _payload: None),
        )
        self._runtime_run_ledger = AgentRuntimeRunLedger(
            AgentRuntimeRunLedgerPorts(
                log_path=lambda: self.audit_dir / "runtime-runs.jsonl",
                shared_state_lock=self._lock,
                now=utc_now_iso,
                normalize_path=command_safety.normalize_filesystem_path,
                normalize_visual_accent=DesktopComputerUseService.normalize_visual_accent,
                summarize_text=summarize_text,
                redact=redact_sensitive,
                ensure_append_boundary=self.journal.ensure_append_boundary,
                flush_and_fsync=flush_and_fsync,
                error_factory=lambda detail, status: AgentGatewayError(detail, status_code=status),
            )
        )
        self.memory = AcceptedMemory(AgentMemoryStore(
            lambda: self.audit_dir / "agent-memory.jsonl",
            lambda: self.audit_dir / "memory-review" / "accepted-audit.jsonl",
            lock=self._lock,
        ))
        self.memory_access = MemoryAccess(self.memory)
        config_store = self.external_config
        self.instructions = UserInstructions(lambda: backend_paths.user_constraints_path(config_store.path))
        self.goal = AgentGoalService(
            GoalStorePorts(
                log_path=lambda: self.audit_dir / "agent-goals.jsonl",
                result_dir=lambda: self.audit_dir / "agent-goal-results",
                run_dir=lambda: self.audit_dir / "agent-goal-runs",
                append_event=self.journal.append,
                read_events=lambda path: self.journal.read(path, limit=0),
                shared_state_lock=self._lock,
                normalize_path=command_safety.normalize_filesystem_path,
                uncovered_requirements=lambda goal: scoped_goal_requirement_gaps(
                    goal,
                    turn=self.progress.turn.get(),
                    read_graph=self.runtime_sessions.native_handoff_graph,
                    scoped_todos=self.progress.scoped_todos,
                ),
            ),
            GoalApprovalStatePorts(
                get=lambda approval_id: self._approvals.get(approval_id),
                items=lambda: list(self._approvals.items()),
                ids=lambda: set(self._approvals),
            ),
            GoalEventPorts(
                redact=redact_sensitive,
                redact_persistence=redact_background_goal_persistence,
                summarize=summarize_text,
            ),
        )
        self.questions = AgentQuestionService(
            AgentQuestionPersistence(
                AgentQuestionPersistencePorts(
                    log_path=lambda: self.audit_dir / "agent-questions.jsonl",
                    shared_state_lock=self._lock,
                    redact=redact_sensitive,
                )
            ),
            AgentQuestionScopePorts(
                normalize_path=command_safety.normalize_filesystem_path,
                summarize=summarize_text,
                redact_goal_persistence=lambda value: planner_observations.sanitize_planner_observation_text(
                    value, 2_000, preserve_whitespace=True,
                ),
            ),
            GoalQuestionResolutionPort(
                resolve=lambda question_id, continuation_prompt: self.goal.resolve_agent_goal_question(
                    question_id,
                    continuation_prompt=continuation_prompt,
                ),
                skip=lambda question_id: self.goal.resolve_agent_goal_question(question_id, skipped=True),
            ),
            RuntimeQuestionResolutionPort(
                resolve=lambda question_id, task_seed, continuation_prompt: self._resume_runtime_task_after_question(
                    question_id,
                    task_seed,
                    continuation_prompt,
                ),
                interrupt=lambda question_id, seed, summary: self.record_interrupted_runtime_task(
                    task_seed=dict(seed), continuation_source="question_answered", owned_id=question_id, summary=summary,
                    continues_parent=seed.get("_continuedParent") is True,
                ),
                settle_skip=lambda seed: NativeRuntimeTurn.cancel_question(self._runtime_session_state, seed, skipped=True),
                accept_visual=lambda question: self.progress_writes.accept_visual(question, self.goal, self.questions),
                reject_visual=lambda question: self.progress_writes.reopen_visual(question, self.questions),
                separate_user_message=True,
            ),
        )
        self.progress_writes = ProgressWrites(
            self.progress, self._lock, self._runtime_run_ledger._exact_run_events,
            self.memory.store.list_diagnostic_records, self.questions.get_scoped,
            self.runtime_sessions.prepare_project_history, self.runtime_sessions.native_handoff_graph, progress_config,
        )
        # In-progress approved writes, keyed by approval id. This is a global,
        # deliberately conservative lane: even writes for different projects
        # remain serialized until per-project and shared-storage locking has its
        # own proof. It closes the gap before durable apply recovery exists.
        self._in_flight_apply_writes: dict[str, dict[str, Any]] = {}
        self._background_project_read_leases: set[str] = set()
        if background_activity_started is not None and not callable(background_activity_started):
            raise TypeError("background_activity_started must be callable")
        self.signal_background_activity = partial(review_scheduler._signal_background_activity, background_activity_started)
        if runtime_turn_completed is not None and not callable(runtime_turn_completed):
            raise TypeError("runtime_turn_completed must be callable")
        # App-lifetime, in-process notification only. It carries the already
        # redacted runtime turn projection and grants no execution authority.
        if runtime_status_changed is not None and not callable(runtime_status_changed):
            raise TypeError("runtime_status_changed must be callable")
        # App-lifetime, in-process notification only. It emits an allowlisted
        # phase plus bounded identifiers through the already
        # authenticated dashboard event channel. It carries no prompt,
        # reasoning, arguments, credentials, or execution authority.
        if runtime_timeline_changed is not None and not callable(runtime_timeline_changed):
            raise TypeError("runtime_timeline_changed must be callable")
        # Safe live timeline projection only. The callback receives the same
        # bounded event that is persisted on the final turn; raw arguments,
        # prompts, credentials, and model reasoning never cross this seam.
        # Optional vision-analysis hook injected by the host server. Receives
        # (message, image_attachments) and returns a dict:
        #   {"status": "analyzed", "text", "provider", "providerLabel",
        #    "model", "source", "usage"}
        # or {"status": "unconfigured", "reason"}. The vision call is a
        # separate provider request: its token usage is recorded on the vision
        # run step only and must NEVER be merged into text-planner context usage
        # (the chat context meter).
        # Host-owned and deliberately optional.  The gateway treats every
        # result other than the exact string ``allow_auto`` as manual review.
        # 审计 JSONL 追加锁：见 append_audit。
        self._audit_append_lock = threading.Lock()
        self.audit = AuditService(
            lock=self._audit_append_lock,
            path=self.audit_dir / "approvals.jsonl",
            rotate=rotate_jsonl_if_large,
        )
        self.settings = AdvancedSettings(self.external_config, self._lock, self.audit.append)
        # User-authored Skill CRUD and Doctor quarantine operate on the same
        # directory tree.  Keep that domain separate from the broad gateway
        # state lock so a repair cannot act on a stale manifest snapshot.
        user_skill_lock = threading.RLock()
        # Checkpoint archives, their JSONL projection, and storage relocation
        # form one consistency domain. Creation calls pruning recursively, so
        # this must be re-entrant.
        self._checkpoint_storage_lock = threading.RLock()
        self.local_state_write_guard = lambda: local_state_write_guard(self._checkpoint_storage_lock)
        # The host replaces this with the writer lock for project chat
        # transcripts. Checkpoint operations always acquire storage first and
        # this lock second; chat writers must never enter checkpoint storage
        # while holding their writer lock.
        project_chat_checkpoint_lock = threading.RLock()
        # 当用户把检查点存档目录迁出 C 盘后，这里缓存覆盖后的绝对路径，
        # 让 checkpoint_store_dir 走新位置；为空时回落到 audit_dir 下默认目录。
        from backend.approval.recovery import (
            AgentCheckpointRecoveryService,
            CheckpointApprovalRecoveryPorts,
            CheckpointRecoveryPorts,
            CheckpointRecoveryState,
            CheckpointSkillsPort,
        )

        self.checkpoint_recovery = AgentCheckpointRecoveryService(
            CheckpointRecoveryPorts(
                state=CheckpointRecoveryState(
                    checkpoint_storage_lock=self._checkpoint_storage_lock,
                    skill_package_write_lock=self._skill_package_write_lock,
                    apply_recovery_ledger_lock=threading.Lock(),
                ),
                approval=CheckpointApprovalRecoveryPorts(
                    apply_recovery_blocks_writes=lambda recovery: self.approval_transactions._apply_recovery_blocks_writes(recovery),
                    apply_recovery_is_active=lambda recovery: self.approval_transactions._is_unsettled_apply_recovery(recovery),
                    notify_recovery_changed=lambda: self.approval_transactions._notify_recovery_changed(),
                    create_pre_write_checkpoint=lambda approval, arguments: self.approval_transactions._create_pre_write_checkpoint(
                        approval, arguments
                    ),
                    finish_apply_recovery=lambda recovery, **kwargs: self.approval_transactions._finish_apply_recovery(
                        recovery, **kwargs
                    ),
                    resolve_apply_recoveries_for_checkpoint=lambda checkpoint_id, **kwargs: self.approval_transactions._resolve_apply_recoveries_for_checkpoint(
                        checkpoint_id, **kwargs
                    ),
                ),
                project_chat_checkpoint_lock=project_chat_checkpoint_lock,
                checkpoint_log_path=lambda: self.audit_dir / "checkpoints.jsonl",
                adjustment_checkpoint_log_path=lambda: self.audit_dir / "adjustment-checkpoints.json",
                apply_recovery_log_path=lambda: self.audit_dir / "apply-recoveries.jsonl",
                checkpoint_store_dir=lambda: self.external_config.checkpoint_store_override or self.audit_dir / "checkpoint-archives",
                default_checkpoint_store_dir=lambda: self.audit_dir / "checkpoint-archives",
                audit_dir=lambda: self.audit_dir,
                user_constraints_path=lambda: self.instructions.path,
                skills=CheckpointSkillsPort(
                    write_lock=user_skill_lock,
                    user_skills_dir=lambda: self.skills.user_skills_dir,
                ),
                ensure_config=self.external_config.ensure_config,
                save_config=self.external_config.save_config,
                append_audit=self.audit.append,
                recent_audit_logs=self.audit.recent_audit_logs,
                ensure_jsonl_append_boundary_locked=self.journal.ensure_append_boundary,
                invalidate_scan_results=self.tool_results.invalidate_scan_results,
            )
        )
        from backend.approval.transactions import (
            AgentApprovalTransactionService,
            ApprovalCheckpointRecoveryPorts,
            ApprovalGoalPorts,
            ApprovalSkillsPort,
            ApprovalTransactionPorts,
            ApprovalTransactionState,
        )

        reject_invalid_arguments = partial(reject_invalid_tool_arguments, validate=validate_planner_tool_arguments)
        dispatch = ToolDispatch(
            config=self.external_config, find_tool=self._tools.get, tool_available=self.external_catalog.tool_available,
            write_input_schema=self.external_catalog.write_input_schema, guard_project_scope=self._guard_external_mcp_project_scope,
            reject_invalid_arguments=reject_invalid_arguments,
            params_audit=self._tool_params_audit, instructions=self.instructions, resources=self.resources,
            audit=self.audit, agent_context=self._tool_agent_context, owner_context=self._tool_owner_context,
        )
        self.tool_calls = RegisteredToolCalls(dispatch, lambda request: self.approval_transactions.create_apply_request(request))
        self.approval_transactions = AgentApprovalTransactionService(
            ApprovalTransactionPorts(
                state=ApprovalTransactionState(
                    shared_state_lock=self._lock,
                    approvals=self._approvals,
                    write_handlers=self._write_handlers,
                    in_flight_apply_writes=self._in_flight_apply_writes,
                    background_project_read_leases=self._background_project_read_leases,
                    checkpoint_storage_lock=self._checkpoint_storage_lock,
                    skill_package_write_lock=self._skill_package_write_lock,
                    skill_package_write_lock_bound=self._skill_package_write_lock_bound,
                ),
                checkpoint=ApprovalCheckpointRecoveryPorts(
                    active_apply_recoveries=self.checkpoint_recovery._active_apply_recoveries,
                    append_apply_recovery_entry=self.checkpoint_recovery._append_apply_recovery_entry,
                    append_checkpoint=self.checkpoint_recovery._append_checkpoint,
                    build_checkpoint_rollback_coverage_audit=self.checkpoint_recovery._build_checkpoint_rollback_coverage_audit,
                    classify_apply_recovery_incident=self.checkpoint_recovery._classify_apply_recovery_incident,
                    create_archive_checkpoint=self.checkpoint_recovery._create_archive_checkpoint,
                    create_local_state_checkpoint=self.checkpoint_recovery._create_local_state_checkpoint,
                    create_project_chat_checkpoint=self.checkpoint_recovery._create_project_chat_checkpoint,
                    create_scene_precision_checkpoint=self.checkpoint_recovery._create_scene_precision_checkpoint,
                    create_shell_operation_checkpoint=lambda root, record: self.checkpoint_recovery.create_shell_operation_checkpoint(root, record),
                    bind_shell_operation_checkpoint=lambda checkpoint, session_id: self.checkpoint_recovery.bind_shell_operation_checkpoint(checkpoint, session_id),
                    settle_shell_operation_checkpoint=self.checkpoint_recovery.settle_shell_operation_checkpoint,
                    stop_shell_operation_for_restore=lambda arguments: self.checkpoint_recovery.stop_shell_operation_for_restore(arguments),
                    resolve_checkpoint_project_root=self.checkpoint_recovery._resolve_checkpoint_project_root,
                    prune_checkpoint_archives=self.checkpoint_recovery.prune_checkpoint_archives,
                    project_chat_checkpoint_lock=lambda: self.checkpoint_recovery.project_chat_checkpoint_lock,
                    project_storage_scope=self.checkpoint_recovery.project_storage_scope,
                ),
                audit_log_path=lambda: self.audit.path,
                skills=ApprovalSkillsPort(write_lock=user_skill_lock),
                shell_manual_approval_reason=lambda classification: self.shell.manual_approval_reason(classification),
                shell_execute_payload=lambda params, **lifecycle: shell_tools.execute_approved_process(params, **lifecycle),
                runtime_cancel_requested=self._runtime_session_state.cancel_requested,
                runtime_scene_save_deferred=self._runtime_scene_save_deferred,
                normalize_project_category_allow_rules=normalize_project_category_allow_rules,
                signal_background_activity=self.signal_background_activity,
                tool_params_audit=self._tool_params_audit,
                validated_memory_evidence_for_applied_write=validated_memory_evidence_for_applied_write,
                with_user_constraints=with_user_constraints,
                write_handler_visible=self.external_catalog.write_handler_available,
                append_audit=self.audit.append,
                authenticate=partial(authenticate, self.external_config),
                call_tool=partial(self.tool_calls.call_tool, require_external_gateway=False),
                ensure_config=self.external_config.ensure_config,
                read_user_constraints=self.instructions.read,
                roslyn_available=roslyn_available,
                save_config=self.external_config.save_config,
                resource_context_for_approval=self.resources.approved_resource_context,
                invalidate_scan_results=self.tool_results.invalidate_scan_results,
                complete_scan_mutation=self.tool_results.scan_store.end_mutation,
                freeze_native_history=self._runtime_session_state.freeze_native_conversation,
                native_result_observation=lambda step: planner_observations.native_result_observation(context_assembly.complete_model_information, None, step),
                session_checkpoint_choice=self._runtime_session_state.checkpoint_choice,
            ),
            ApprovalGoalPorts(
                deny_approval=self.goal.deny_agent_goal_approval,
                attach_terminal_resolution=self.goal.attach_linked_goal_resolution,
                delivery_for_approval=self.goal.raw_delivery_for_approval,
                reconcile_missing_approvals=self.goal.reconcile_missing_approvals,
            ),
            runtime_run_append=self._runtime_run_ledger.append,
        )

        def find_pending_shell_approval(session_id: str, turn_id: str) -> dict[str, Any] | None:
            with self._lock:
                return next(
                    (
                        approval
                        for approval in self._approvals.values()
                        if approval.get("status") == "pending"
                        and approval.get("targetTool") == "vrcforge_shell_execute"
                        and approval.get("sessionId") == session_id
                        and approval.get("turnId") == turn_id
                    ),
                    None,
                )

        def create_shell_approval(request: ShellApprovalRequest) -> dict[str, Any]:
            task_context = approval_task_context(
                request.task_context,
                tool=request.target_tool,
                arguments=request.arguments,
            )
            if task_context is not None and isinstance(
                task_context.get("checkpointUserPolicy"), Mapping
            ):
                task_context["operationId"] = request.task_context.get("operationId")
                bound_policy = bind_approved_write(
                    task_context.get("checkpointUserPolicy"),
                    task_context,
                    target_tool=request.target_tool,
                    requested_arguments=ensure_dict(task_context.get("requestedArguments")),
                    approved_arguments=request.arguments,
                    approved_project_root=str(extract_project_root(request.arguments) or ""),
                )
                if bound_policy is None:
                    task_context.pop("checkpointUserPolicy", None)
                else:
                    task_context["checkpointUserPolicy"] = bound_policy
            return self.approval_transactions._new_approval(
                agent_name=request.agent_name,
                target_tool=request.target_tool,
                arguments=request.arguments,
                reason=request.reason,
                preview=request.preview,
                risk_level=request.risk_level,
                user_constraints=request.user_constraints,
                requires_explicit_approval=request.requires_explicit_approval,
                explicit_approval_reason=request.explicit_approval_reason,
                goal_delivery_id=request.goal_delivery_id,
                task_context=task_context,
                saved_rule_scope=(
                    {"category": SHELL_PREFIX_APPROVAL_CATEGORY, "prefix": list(request.saved_rule_scope)}
                    if request.saved_rule_scope else None
                ),
            )

        def update_shell_approval_metadata(approval_id: str, metadata: dict[str, Any]) -> None:
            with self._lock:
                stored = self._approvals.get(approval_id)
                if stored is not None:
                    stored.update(metadata)

        def find_shell_approval(approval_id: str) -> dict[str, Any] | None:
            with self._lock:
                approval = self._approvals.get(approval_id)
            return approval or self.approval_transactions._load_approval_from_audit(approval_id)

        def default_shell_workspace_root() -> Path:
            app_dir = os.environ.get("VRCFORGE_APP_DIR", "").strip()
            return Path(app_dir).resolve() if app_dir else Path.cwd().resolve()

        def shell_session_finished(event: dict[str, Any]) -> None:
            result = ensure_dict(event.get("result"))
            safe_event = {
                "event": "shell_process_finished",
                "shellSessionId": str(event.get("shellSessionId") or ""),
                "status": str(event.get("status") or "unknown"),
                "exitCode": event.get("exitCode"),
                "timedOut": bool(event.get("timedOut")),
                "cancelled": bool(event.get("cancelled")),
                "terminationFailed": bool(event.get("terminationFailed")),
            }
            self.audit.append(safe_event)
            runtime_session_id = str(event.get("runtimeSessionId") or "")
            turn_id = str(event.get("turnId") or "")
            client_turn_id = str(event.get("clientTurnId") or "")
            if not (runtime_session_id or turn_id or client_turn_id):
                return
            status = (
                "cancelled"
                if safe_event["cancelled"]
                else "completed"
                if safe_event["status"] == "finished" and safe_event["exitCode"] == 0 and result.get("ok") is not False
                else "failed"
            )
            runtime_terminal_event = {
                **safe_event,
                "event": "runtime_shell_process_finished",
                "status": status,
                "sessionId": runtime_session_id,
                "turnId": turn_id,
                "clientTurnId": client_turn_id,
                **({"checkpointId": result["checkpointId"]} if result.get("checkpointId") else {}),
            }
            if isinstance(event.get("taskSeed"), dict):
                try:
                    durable_terminal_event = {
                        **safe_event,
                        "runtimeSessionId": runtime_session_id,
                        "turnId": turn_id,
                        "clientTurnId": client_turn_id,
                        "result": (
                            {
                                **summarize_owned_shell_result(event["result"]),
                                "readEvidence": planner_observations.planner_read_output_evidence("shell", event["result"]),
                            }
                            if isinstance(event.get("result"), dict)
                            else {}
                        ),
                    }
                    staged = self._runtime_run_ledger.stage_shell_continuation(
                        shell_session_id=safe_event["shellSessionId"],
                        task_seed=dict(event["taskSeed"]),
                        terminal_event=durable_terminal_event,
                    )
                    # Persist the recoverable result before publishing completion:
                    # restart can dispatch pending work if either following step fails.
                    self._runtime_run_ledger.append(runtime_terminal_event)
                    if staged:
                        self._dispatch_runtime_shell_continuation(safe_event["shellSessionId"])
                except Exception:  # noqa: BLE001 - process completion is already terminal.
                    self.audit.append(
                        {
                            "event": "runtime_shell_task_continuation_failed",
                            "shellSessionId": safe_event["shellSessionId"],
                            "status": "failed",
                        }
                    )
            else:
                self._runtime_run_ledger.append(runtime_terminal_event)

        # The service owns every child process for the gateway lifetime. Its
        # authority is limited to the caller-supplied cwd, approval identity is
        # still owned by the approval transaction service, and Dashboard owns
        # start/shutdown for the app lifecycle.
        self.shell = AgentShellService(
            AgentShellPorts(
                approvals=ShellApprovalPorts(
                    find_pending_shell=find_pending_shell_approval,
                    create=create_shell_approval,
                    update_metadata=update_shell_approval_metadata,
                    find=find_shell_approval,
                    apply=lambda approval_id: self.approval_transactions.apply_approved({"approval_id": approval_id}),
                    auto_enabled=self.approval_transactions.auto_approval_enabled,
                    auto_execute=self.approval_transactions._auto_execute_approval,
                    execution_mode=lambda: self.external_config.ensure_config().execution_mode,
                    read_user_constraints=self.instructions.read,
                    redact=redact_sensitive,
                    apply_saved_scope=self.approval_transactions.apply_saved_scope,
                ),
                append_audit=self.audit.append,
                permission_audit_context=self.approval_transactions.permission_audit_context,
                cancellation_requested=(
                    lambda session_id, turn_id, client_turn_id: self._runtime_session_state.cancel_requested(
                        session_id=session_id,
                        turn_id=turn_id,
                        client_turn_id=client_turn_id,
                    )
                ),
                default_workspace_root=default_shell_workspace_root,
                is_unity_project_root=is_unity_project_root,
                error_factory=lambda detail, status: AgentGatewayError(detail, status_code=status),
                session_finished=shell_session_finished,
                invalidate_scan_results=self.tool_results.invalidate_scan_results,
            ),
            process_ports=shell_process_ports,
            session_ports=shell_session_ports,
        )
        shell_tools = desktop_shell.ShellTools(self.shell, self._tool_agent_context, self._tool_owner_context)
        self.execute_shell_tool = shell_tools.execute
        self.control_shell_tool = shell_tools.control
        self.checkpoint_recovery.shell_operation_stop_handler = lambda checkpoint_id: self.shell.stop_checkpoint(checkpoint_id)
        from agent_skill_registry import (
            AgentSkillRegistryPorts,
            AgentSkillRegistryService,
            SkillToolDescriptor,
            SkillWriteHandlerDescriptor,
        )

        def skill_tools() -> tuple[SkillToolDescriptor, ...]:
            return tuple(
                SkillToolDescriptor(
                    name=tool.name,
                    description=tool.description,
                    category=tool.category,
                    write=tool.write,
                    advanced=tool.advanced,
                    requires_user_activation=tool.requires_user_activation,
                )
                for tool in self._tools.values()
            )

        def skill_write_handlers() -> tuple[SkillWriteHandlerDescriptor, ...]:
            return tuple(
                SkillWriteHandlerDescriptor(
                    name=handler.name,
                    description=handler.description,
                    risk_level=handler.risk_level,
                    advanced=handler.advanced,
                )
                for handler in self._write_handlers.values()
            )

        self.skills = AgentSkillRegistryService(
            AgentSkillRegistryPorts(
                config_path=lambda: self.external_config.path,
                ensure_config=self.external_config.ensure_config,
                list_tools=skill_tools,
                list_write_handlers=skill_write_handlers,
                tool_visible=lambda name, config: bool(
                    (tool := self._tools.get(name)) is not None
                    and self.external_catalog.tool_available(tool, config)
                ),
                write_handler_visible=lambda name, config: bool(
                    (handler := self._write_handlers.get(name)) is not None
                    and self.external_catalog.write_handler_available(handler, config)
                ),
                computer_use_model_invocable=lambda config: self._desktop.computer_use_model_invocable(config),
                append_audit=self.audit.append,
                user_skill_lock=user_skill_lock,
                local_state_write_guard=self.local_state_write_guard,
            )
        )
        from external_installed_skill_registry import ExternalInstalledSkillRegistryService

        installed_skills = ExternalInstalledSkillRegistryService(self.skills)
        self.project_knowledge = partial(
            knowledge.project_knowledge, installed_skills.knowledge_sources,
            self.memory_access.preferences, self.memory.store.list_diagnostic_records,
        )
        self.external_knowledge = ExternalKnowledge(self)
        self.external_tools = ExternalAgentTools(
            config=self.external_config, external_catalog=self.external_catalog, resources=self.resources,
            external_knowledge=self.external_knowledge, workspace_guard=self.workspace_guard,
            approval_transactions=self.approval_transactions, runtime_session_state=self._runtime_session_state,
            audit=self.audit, find_tool=self._tools.get, find_write_handler=self._write_handlers.get,
            write_input_schema=self.external_catalog.write_input_schema, guard_project_scope=self._guard_external_mcp_project_scope,
            recorded_checkpoint_project=self._recorded_checkpoint_project, reject_invalid_arguments=reject_invalid_arguments,
            call_read_tool=self._call_external_mcp_read_tool, invalid_confirmation=self._invalid_external_mcp_confirmation,
            confirm_write=self._confirm_external_mcp_write, no_write_error=self._external_mcp_no_write_error,
            propose_write=self._propose_external_mcp_write, write_result=self._external_mcp_write_result,
            read_confirmation_context=self.read_confirmation_context,
            remember_confirmation_context=self.remember_confirmation_context,
        )
        self.prompts = McpPromptRegistry(
            lambda: self.skills.build_skill_registry(
                self.external_config.ensure_config(),
                EXPOSURE_LAYER_EXECUTION,
            ),
            lambda layer: self.build_external_mcp_tools(layer, ["*"]),
            resource_validate=self.resources.validate_prompt_resource,
            skill_snapshot=partial(skill_catalog.installed_prompt_snapshot, installed_skills),
            knowledge_query=self.external_knowledge.query,
        )
        self._desktop = DesktopComputerUseService(
            audit_dir,
            desktop_capture_dir or audit_dir / "desktop-captures",
            DesktopComputerUsePorts(
                save_config=self.external_config.save_config,
                create_input_checkpoint=lambda action: self.approval_transactions.create_manual_project_checkpoint(
                    action, desktop_action_id=action["actionId"]),
                shared_state_lock=self._lock,
                ensure_config=self.external_config.ensure_config,
                runtime_cancel_requested=self._runtime_session_state.cancel_requested,
                signal_background_activity=self.signal_background_activity,
                has_tool=lambda name: name in self._tools,
                call_tool=partial(self.tool_calls.call_tool, require_external_gateway=False),
                run_vision_analysis=lambda message, images: run_vision_analysis(self.turns.vision_analyze_fn, message, images),
                build_screenshot_attachment=lambda path, root: desktop_images.desktop_screenshot_attachment(
                    path,
                    allowed_root=root,
                ),
                append_jsonl=self.journal.append,
                read_jsonl=lambda path, limit: self.journal.read(path, limit=limit),
                summarize_text=summarize_text,
                summarize_params=summarize_params,
                redact_sensitive=redact_sensitive,
                normalize_filesystem_path=command_safety.normalize_filesystem_path,
                normalize_execution_mode=normalize_execution_mode,
                error_factory=lambda detail, status: AgentDesktopGatewayError(
                    detail,
                    status,
                ),
                on_actions_changed=desktop_actions_changed,
                on_turn_stopped=lambda scope: self.turns.cancellation.request_runtime_cancel(scope),
                controller_factory=desktop_controller_factory,
            ),
        )
        self.external_catalog.desktop = self._desktop

        self._runtime_skill_executor = AgentRuntimeSkillExecutor(
            AgentRuntimeSkillExecutorPorts(
                ensure_config=self.external_config.ensure_config,
                tool_for_name=self._tools.get,
                package_write_lock=self._skill_package_write_lock,
                prepare_runtime_skill=self.skills.prepare_runtime_skill,
                package_audit_context=lambda skill: skill_catalog.runtime_skill_package_audit_context(
                    skill, user_skills_dir=self.skills.user_skills_dir,
                    package_store=self.instructions.path.parent / "skill-packages",
                ),
                computer_use_model_invocable=self._desktop.computer_use_model_invocable,
                tool_visible=partial(self.external_catalog.tool_available, external=False),
                tool_params_audit=self._tool_params_audit,
                read_user_constraints=self.instructions.read,
                inject_user_constraints=inject_user_constraints,
                append_audit=self.audit.append,
                redact=redact_sensitive,
                redact_runtime_result=redact_runtime_tool_result,
                summarize_params=summarize_params,
                ensure_string_list=ensure_string_list,
                build_runtime_skill_payload=skill_catalog.build_runtime_skill_payload,
                invoke_tool=partial(invoke_runtime_tool, self._tool_agent_context, self._tool_owner_context),
                pending_approval=lambda key: (find_shell_approval(key) or {}).get("status") == "pending",
                blocked_skills=frozenset(tool_contracts.RUNTIME_BLOCKED_SKILLS),
                direct_categories=frozenset(RUNTIME_DIRECT_SKILL_CATEGORIES),
                direct_write_tools=frozenset({"vrcforge_shell_process"}) | MEMORY_WRITE_TOOLS,
                request_supervised_write=lambda name, arguments, agent_name: (
                    self.approval_transactions.create_apply_request(
                        {
                            "target_tool": name,
                            "arguments": arguments,
                            "agent_name": agent_name,
                        },
                        internal_runtime=True,
                        manual_without_review_model=True,
                    )
                ),
            )
        )

        self.question_updates = QuestionUpdates(self.questions.get_public, runtime_question_posted or (lambda _question: None))
        self.turns = TurnEngine(
            _lock=self._lock,
            _runtime_session_state=self._runtime_session_state,
            _runtime_run_ledger=self._runtime_run_ledger,
            _runtime_followup_queue=self._runtime_followup_queue,
            _runtime_continuation_condition=self._runtime_continuation_condition,
            _desktop=self._desktop,
            progress=self.progress,
            questions=self.questions,
            approval_transactions=self.approval_transactions,
            audit=self.audit,
            audit_dir=self.audit_dir,
            resources=self.resources,
            workspace_guard=self.workspace_guard,
            external_config=self.external_config,
            external_catalog=self.external_catalog,
            goal=self.goal,
            memory_access=self.memory_access,
            memory=self.memory,
            instructions=self.instructions,
            shell=self.shell,
            skills=self.skills,
            tool_results=self.tool_results,
            checkpoint_recovery=self.checkpoint_recovery,
            _runtime_skill_executor=self._runtime_skill_executor,
            project_knowledge=self.project_knowledge,
            _selection_recorded=self._selection_recorded,
            signal_background_activity=self.signal_background_activity,
            tool_for_name=self._tools.get,
            registered_tools=self._tools.values,
            has_write_handler=self._write_handlers.__contains__,
            write_handler=self._write_handlers.get,
            approval_record=self._approvals.get,
            _runtime_turn_completed=runtime_turn_completed or (lambda _payload: None),
            _runtime_timeline_changed=runtime_timeline_changed or (lambda _payload: None),
            _runtime_status_changed=runtime_status_changed or (lambda _payload: None),
            _vision_profile_enabled=vision_profile_enabled or (lambda: False),
            scope=TurnScope(
                _runtime_skill_scope=self._runtime_skill_scope,
                _runtime_subagent_read_scope=self._runtime_subagent_read_scope,
                _runtime_legacy_progress_graph=self._runtime_legacy_progress_graph,
                progress=self.progress,
            ),
            steering=RuntimeSteering(
                _lock=self._lock, _runtime_followup_queue=self._runtime_followup_queue,
                _runtime_session_state=self._runtime_session_state,
            ),
            cancellation=TurnCancellation(
                _lock=self._lock,
                _runtime_session_state=self._runtime_session_state,
                _runtime_run_ledger=self._runtime_run_ledger,
                _runtime_followup_queue=self._runtime_followup_queue,
                _runtime_continuation_condition=self._runtime_continuation_condition,
                _desktop=self._desktop,
                questions=self.questions,
                approval_transactions=self.approval_transactions,
                shell=self.shell,
                _runtime_subagent_active_parent_task_ids=runtime_subagent_active_parent_task_ids,
                _runtime_subagent_cancel_task=runtime_subagent_cancel_task,
                publish_question_update=self.question_updates.publish,
            ),
            publish_question_update=self.question_updates.publish,
        )

        self.register_tool(
            RESULT_READER_TOOL,
            "When to use: page retained data by resultRef and jsonPointer, look up an exact member with matchNameOrPath, recover a compacted message by messageId or a receipt by receiptId or executionId, or search this conversation by historyQuery and follow the match's nextRequest. Honor scope and freshness. Owned expired references return needs_rescan. When NOT to use: do not read another session/project, files, credentials, or rerun a mutation. Negative example: guessing an ID cannot grant access. Legacy Unity result references remain current_turn only.",
            "read/debug",
            lambda params: read_tool_result(params, sanitize=planner_observations.sanitize_planner_observation_text),
            write=False,
        )
        self.register_tool(
            "vrcforge_exit_skill",
            "When to use: explicitly leave the exact active instruction Skill before returning to the original task or another Skill. Give its name and exit reason. When NOT to use: pending approvals/jobs, claiming a failed repair succeeded, or changing task permissions. Negative example: exiting cannot approve a write or complete the user's task.",
            "plan/preview", self.turns.scope._exit_runtime_skill,
            effect="session",
        )
        if self._project_selection_request is not None:
            register_channel_project_selection(self, self._project_selection_request)


    @property
    def desktop(self) -> DesktopComputerUseService:
        return self._desktop


    def _runtime_scene_save_deferred(self, session_id: str, project_root: str) -> bool:
        return bool(session_id and project_root and any(
            item.get("deferSceneSave") is True and item.get("status") in {"pending", "running", "in_progress", "blocked"}
            for item in self.progress.scoped_todos(session_id, project_root)
        ))

    def create_runtime_question(self, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Create a Question with a task seed supplied only by the runtime loop."""
        values = dict(params or {})
        if self._runtime_skill_scope.get() is None:
            values.pop("_validatedVisualEvidence", None)
        # Reserved continuation fields are never accepted from callers,
        # including when the authority marker is absent or forged.
        seed, runtime_session_id = self.turns.scope.consume_runtime_task_link(values)
        for key in ("_runtimeTaskSeed", "_runtimeTaskId", "_runtimeSessionId", "_runtimeClientTurnId"):
            values.pop(key, None)
        if isinstance(seed, Mapping) and seed:
            # The runtime snapshot is the sole source of continuation scope;
            # model or external params cannot relabel the owning session,
            # project, client turn, or task.
            values["sessionId"] = str(seed.get("sessionId") or runtime_session_id or "").strip()
            values["projectRoot"] = str(seed.get("projectRoot") or values.get("projectRoot") or "").strip()
            values["_runtimeTaskSeed"] = dict(seed)
            values["_runtimeSessionId"] = runtime_session_id
            values["_runtimeClientTurnId"] = str(seed.get("clientTurnId") or "")
        result = self.questions.create(values)
        question = ensure_dict(result.get("question"))
        if seed and question.get("blocking") is False and not result.get("deduplicated"):
            try:
                self.question_updates.notify(question)
            except Exception:
                # The durable question can still be loaded if notification fails.
                pass
        return result


    def run_browser_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        params = dict(params)
        seed, runtime_session_id = self.turns.scope.consume_runtime_task_link(params)
        result = self._desktop.run_browser_tool(params)
        if seed is None:
            return result
        if result.get("code") == "browser_open_confirmation_required":
            seed["_browserOpenRequest"] = {"operation": "open", "url": params["url"]}
            if params.get("browser"):
                seed["_browserOpenRequest"]["browser"] = params["browser"]
            if self._desktop.browser_adult_confirmed():
                seed["_browserOpenRequest"]["adultConfirmed"] = True
            header = "Open a website"
            prompt = f'Allow the Agent to open {result["site"]} to read the page? The website will receive a visit.'
            approve, deny = "Open this page", "Do not open it"
        elif result.get("code") == "browser_click_confirmation_required":
            seed["_browserClickTarget"] = result["target"]
            if result.get("ageConfirmation"):
                header = "Confirm your age"
                prompt = f'{result["site"]} asks if you are 18 or older. If you are, allow the Agent to select “{result["label"]}” once.'
                approve = "I am 18 or older. Continue"
            else:
                header = "Confirm a browser click"
                prompt = f'The page on {result["site"]} has a “{result["label"]}” control. Allow the Agent to select it once? This sends that choice to the website.'
                approve = "Send this choice once"
            deny = "Leave the page as it is"
        else:
            return result
        question = self.create_runtime_question({
            "sourceTool": "browser",
            "header": header,
            "question": prompt,
            "options": [{"id": "approve", "label": approve}, {"id": "deny", "label": deny}],
            "_runtimeTaskLinkAuthority": _RUNTIME_TASK_LINK_AUTHORITY,
            "_runtimeSessionId": runtime_session_id,
            "_taskSeed": seed,
        })
        return {**result, "ok": True, "status": "awaiting_approval", "question": question["question"]}

    def call_user(self, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Create a scope-bound user checkpoint through the existing Question service.

        The closing handoff is validated by the Question service. Internal
        and external callers share persistence, answer gating, and replay
        with the ordinary ``vrcforge_ask_user`` decision tool.
        Runtime continuation fields are accepted only through the same trusted
        task-link authority as the legacy entry point.
        """
        values = dict(params or {})
        external_authority = values.pop("_externalQuestionAuthority", None)
        if external_authority is not None:
            if not isinstance(external_authority, Mapping):
                raise AgentGatewayError("External Question authority is invalid.", status_code=409)
            trusted_session = str(external_authority.get("sessionId") or "").strip()
            trusted_project = str(external_authority.get("projectRoot") or "").strip()
            supplied_session = str(values.get("sessionId") or "").strip()
            supplied_project = str(values.get("projectRoot") or values.get("projectPath") or "").strip()
            if not trusted_session or not trusted_project:
                raise AgentGatewayError("External Question authority is incomplete.", status_code=409)
            if supplied_session and supplied_session != trusted_session:
                raise AgentGatewayError("Question session does not match the authenticated MCP session.", status_code=409)
            if supplied_project and os.path.normcase(os.path.abspath(supplied_project)) != os.path.normcase(os.path.abspath(trusted_project)):
                raise AgentGatewayError("Question project does not match the authenticated MCP project.", status_code=409)
            values["sessionId"] = trusted_session
            values["projectRoot"] = trusted_project
        values.setdefault("kind", "decision")
        if values["kind"] == "visual_checkpoint" and not values.get("options") and not values.get("choices"):
            values["options"] = [
                {"id": "pass", "label": "Pass", "value": "pass"},
                {"id": "fail", "label": "Fail", "value": "fail"},
                {"id": "uncertain", "label": "Uncertain", "value": "uncertain"},
                {"id": "later", "label": "Later", "value": "later"},
            ]
        values["sourceTool"] = "call_user"
        return self.create_runtime_question(values)

    def request_runtime_project_selection(
        self,
        params: Mapping[str, Any] | None = None,
        request_selection: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Forward only an in-process runtime's trusted selection scope."""
        values = dict(params or {})
        seed, runtime_session_id = self.turns.scope.consume_runtime_task_link(values)
        if not isinstance(seed, Mapping) or not runtime_session_id:
            return {"status": "failed", "errorCode": "runtime_scope_untrusted", "retryable": False}
        session_id = str(seed.get("sessionId") or seed.get("session_id") or runtime_session_id).strip()
        client_turn_id = str(seed.get("clientTurnId") or seed.get("client_turn_id") or "").strip()
        project_root = str(seed.get("projectRoot") or seed.get("project_path") or "").strip()
        chat_id = str(values.get("chatId") or values.get("chat_id") or "").strip()
        if session_id != runtime_session_id or not session_id or not client_turn_id or not chat_id:
            return {"status": "failed", "errorCode": "runtime_scope_invalid", "retryable": False}
        scope = {"sessionId": session_id, "chatId": chat_id, "clientTurnId": client_turn_id,
                 "projectRoot": project_root, "requestText": str(values.get("requestText") or "")}
        callback = request_selection or self._project_selection_request
        if callback is None:
            return {"status": "failed", "errorCode": "project_selection_unavailable", "retryable": False}
        result = callback(scope)
        if isinstance(result, Mapping) and result.get("ok") is True and result.get("projectSelectionRequested") is True:
            self._selection_recorded.set(True)
        return dict(result) if isinstance(result, Mapping) else {
            "status": "failed", "errorCode": "project_selection_invalid_response", "retryable": False,
        }

    @staticmethod
    def _question_continuation_client_turn_id(question_id: str, seed: Mapping[str, Any]) -> str:
        prefix = str(seed.get("clientTurnId") or "")
        try:
            feedback_revision = int(seed.get("_questionFeedbackRevision") or 0)
        except (TypeError, ValueError):
            feedback_revision = 0
        if str(seed.get("_questionKind") or seed.get("requestedKind") or "") != "visual_checkpoint":
            feedback_revision = 0
        return continuation_client_turn_id(prefix, "question", question_id, feedback_revision=feedback_revision)

    def _resume_runtime_task_after_question(
        self,
        question_id: str,
        task_seed: Mapping[str, Any],
        continuation_prompt: str,
    ) -> Mapping[str, Any] | None:
        """Queue one scope-bound continuation; app shutdown owns and drains it.

        The authenticated answer owns the dispatch. An open task can resume;
        a finished task's answer starts a new turn in its original session.
        """
        stable_id = str(question_id or "").strip()
        async_answer = task_seed.get("_questionBlocking") is False or task_seed.get("_questionKind") == "visual_checkpoint"
        if async_answer:
            routed = self._route_async_question_answer(stable_id, task_seed, continuation_prompt)
            if routed is not None:
                return routed
        session_id = str(task_seed.get("sessionId") or "")
        client_turn_id = self._question_continuation_client_turn_id(stable_id, task_seed)
        with self._lock:
            if not self.turns._runtime_continuation_accepting or stable_id in self._question_continuations_inflight:
                return {"ok": False, "status": "deferred", "questionId": stable_id}
            self.questions.record_runtime_continuation(stable_id, "queued",
                runtimeContinuationClientTurnId=client_turn_id, runtimeContinuationTurnId="")
            self._question_continuations_inflight.add(stable_id)
        def run() -> None:
            new_turn = True
            try:
                if not self.wait_runtime_session_idle(session_id):
                    return
                new_turn = async_answer or self._blocking_question_turn_closed(task_seed)
                if not self.questions.claim_runtime_continuation(stable_id, client_turn_id=client_turn_id, continues_parent=not new_turn):
                    return
                if not new_turn and self._runtime_session_state.cancel_requested(
                    session_id=session_id,
                    turn_id=dispatch_turn_id(task_seed),
                    client_turn_id=str(task_seed.get("clientTurnId") or ""),
                ):
                    raise AgentGatewayError("The original task was stopped; the answer was saved.", status_code=409)
                if new_turn:
                    NativeRuntimeTurn.cancel_question(self._runtime_session_state, task_seed, answer_saved=True)
                    result = self._dispatch_runtime_task_after_question(stable_id, task_seed, continuation_prompt, new_turn=True)
                else:
                    result = self._dispatch_runtime_task_after_question(stable_id, task_seed, continuation_prompt)
                if result is None:
                    raise AgentGatewayError("The Question has no resumable task context.", status_code=409)
                if not new_turn and task_seed.get("_authenticatedQuestionFeedbackPending") and isinstance(result, Mapping):
                    result = dict(result)
                    result["status"] = "needs_user_action"
                    result["completionGate"] = {"status": "needs_user_action", "reason": "visual_checkpoint_pending"}
                    plan = dict(ensure_dict(result.get("plan")))
                    plan["nextStep"] = "needs_user_action"
                    plan["continueLoop"] = False
                    plan["completionGate"] = dict(result["completionGate"])
                    result["plan"] = plan
                    task = dict(ensure_dict(result.get("task")))
                    task["status"] = "needs_user_action"
                    result["task"] = task
                self.questions.record_runtime_continuation(stable_id, "delivered",
                    **({"runtimeQuestionFeedbackPending": False} if new_turn else {}))
                self.turns.publish_question_update(stable_id)
                try:
                    self.turns._runtime_turn_completed(result)
                except Exception:  # noqa: BLE001 - the durable turn is replayed on reconnect.
                    pass
            except Exception as exc:  # noqa: BLE001 - durable failure marker for bounded recovery.
                self.questions.record_runtime_continuation(stable_id, "interrupted", error=summarize_text(str(exc), 500))
                self.turns.publish_question_update(stable_id)
                self.record_interrupted_runtime_task(
                    task_seed=dict(task_seed), continuation_source="question_answered", owned_id=stable_id,
                    summary="Your answer was saved, but the task continuation stopped. " + summarize_text(str(exc), 500),
                    continues_parent=not new_turn,
                )
            finally:
                retry_queued_question = False
                with self._lock:
                    self._question_continuations_inflight.discard(stable_id)
                    self._runtime_continuation_condition.notify_all()
                    retry_queued_question = self.turns._runtime_continuation_accepting
                # If the user answered the same visual checkpoint while the
                # prior provider turn was unwinding, its durable queued marker
                # must be drained after this worker releases its ownership.
                if retry_queued_question:
                    try:
                        self.questions.reconcile_runtime_continuation(stable_id)
                    except Exception:  # noqa: BLE001 - durable marker remains for startup recovery.
                        pass
        try:
            threading.Thread(target=run, name="vrcforge-question-continuation", daemon=True).start()
        except Exception:
            with self._lock:
                self._question_continuations_inflight.discard(stable_id)
                self._runtime_continuation_condition.notify_all()
            raise
        return {
            "ok": True, "status": "queued", "questionId": stable_id,
            "sessionId": str(task_seed.get("sessionId") or ""), "clientTurnId": client_turn_id, "turnId": "",
        }


    def _settle_saved_question_answer(
        self, question_id: str, task_seed: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        status = "settled_without_dispatch"
        with self._lock:
            if task_seed is not None:
                NativeRuntimeTurn.cancel_question(
                    self._runtime_session_state, task_seed, answer_saved=True,
                    settle_following_calls=not self._question_origin_active(task_seed),
                )
            self.questions.record_runtime_continuation(
                question_id, status, runtimeContinuationClientTurnId="", runtimeContinuationTurnId="",
                runtimeQuestionFeedbackPending=False,
            )
        self.turns.publish_question_update(question_id)
        return {"ok": True, "status": status, "questionId": question_id}

    def _question_origin_active(self, seed: Mapping[str, Any]) -> bool:
        session_id = str(seed.get("sessionId") or "")
        turn_id = dispatch_turn_id(seed)
        client_turn_id = str(seed.get("clientTurnId") or "")
        return bool(session_id and turn_id and client_turn_id) and self._runtime_session_state.owns_turn(
            session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
        )

    def _blocking_question_turn_closed(self, seed: Mapping[str, Any]) -> bool:
        """Only a genuinely suspended turn can reuse its pending tool call."""
        visual = seed.get("_questionKind") == "visual_checkpoint"
        session_id = str(seed.get("sessionId") or "")
        turn_id = dispatch_turn_id(seed)
        client_turn_id = str(seed.get("clientTurnId") or "")
        snapshot = ensure_dict(seed.get("_nativeConversation"))
        binding = str(snapshot.get("binding") or "")
        if session_id and binding and seed.get("_toolLoopPause") is not True:
            current = self._runtime_session_state.native_conversation(
                session_id, binding=project_native_binding(str(seed.get("projectRoot") or "")),
            ) or self._runtime_session_state.native_conversation(session_id, binding=binding)
            if current is not None:
                if current["turnId"] != snapshot.get("turnId"):
                    return True
                call_id = str(seed.get("_nativeCallId") or "")
                waiting_calls = self._runtime_session_state._native_pending(current)
                if call_id and call_id not in waiting_calls:
                    return True
                if not call_id and not waiting_calls & self._runtime_session_state._native_pending(snapshot):
                    return True
        # Reuse the exact terminal projection, including after a restart.
        if session_id and turn_id and client_turn_id:
            state = self.get_runtime_session(session_id, client_turn_id=client_turn_id)
            response = ensure_dict(state.get("response"))
            if str(response.get("turnId") or response.get("turn_id") or "") != turn_id:
                # The durable final may land before the in-process owner releases the slot.
                response = ensure_dict(self._runtime_run_ledger.read_terminal_continuation(
                    session_id=session_id, client_turn_id=client_turn_id, turn_id=turn_id,
                ))
            if str(response.get("turnId") or response.get("turn_id") or "") == turn_id:
                if visual:
                    return True
                step = ensure_dict(response.get("plan")).get("nextStep")
                if step and step not in {"needs_user_action", "paused"}:
                    return True
                if (seed.get("_toolLoopPause") is not True and not seed.get("_browserOpenRequest")
                        and not seed.get("_browserClickTarget") and seed.get("requestedTool") != PROJECT_SELECTION_TOOL):
                    # Synthetic final lines for pending tool calls carry no provider message ID.
                    return any(
                        item.get("kind") == "assistant"
                        and (payload := ensure_dict(item.get("payload"))).get("phase") == "final_answer"
                        and payload.get("messageId")
                        for item in ensure_list(response.get("timeline")) if isinstance(item, dict)
                    )
        return visual and not self._question_origin_active(seed)


    def _route_async_question_answer(self, question_id: str, seed: Mapping[str, Any], prompt: str) -> dict[str, Any] | None:
        session_id = str(seed.get("sessionId") or "")
        turn_id = dispatch_turn_id(seed)
        origin = str(seed.get("clientTurnId") or "")
        input_id = "question-answer:" + question_id
        lane = str(seed.get("followupLaneId") or session_id)
        attachments = seed.get("_authenticatedUserAttachments")
        with self._lock:
            if not self.turns._runtime_continuation_accepting:
                return {"ok": False, "status": "deferred", "questionId": question_id}
            # Earlier builds could spill an answer into the next-turn queue.
            # Its original turn is the only owner; keep the saved answer.
            existing = next((item for item in self._runtime_followup_queue.list(session_id=lane)
                             if item.get("clientTurnId") == input_id), None)
            if existing:
                if existing.get("status") in {"acked", "cancelled"}:
                    return self._settle_saved_question_answer(question_id)
                if existing.get("questionId") != question_id or existing.get("continuationSource") != "question_answered":
                    return {"ok": False, "status": "backpressure", "reason": "answer_queue_identity_mismatch", "questionId": question_id}
                if existing.get("status") in {"pending", "paused"}:
                    self._runtime_followup_queue.cancel(queue_id=existing["queueId"], session_id=lane)
                return self._settle_saved_question_answer(question_id)
            if not self._question_origin_active(seed):
                return None
            if self._runtime_run_ledger.read_terminal_continuation(
                session_id=session_id, client_turn_id=origin, turn_id=turn_id,
            ):
                return None
            result = {} if attachments else self._runtime_session_state.submit_steer(
                session_id=session_id, target_client_turn_id=origin,
                input_id=input_id, message=prompt, followup_lane_id=lane,
                authenticated_answer=str(seed.get("_authenticatedUserAnswer") or ""),
            )
            if result.get("accepted") is True:
                if seed.get("_questionKind") == "visual_checkpoint":
                    NativeRuntimeTurn.cancel_question(
                        self._runtime_session_state, seed, answer_saved=True, settle_following_calls=False,
                    )
                self.questions.record_runtime_continuation(question_id, "queued",
                    runtimeContinuationClientTurnId=origin, runtimeContinuationTurnId=turn_id)
                return {"ok": True, "mode": "steer", "status": "steered", "questionId": question_id,
                        "sessionId": session_id, "clientTurnId": origin, "turnId": turn_id, "inputId": input_id}
            return None

    def _dispatch_runtime_task_after_question(
        self,
        question_id: str,
        task_seed: Mapping[str, Any],
        continuation_prompt: str,
        *,
        new_turn: bool = False,
    ) -> Mapping[str, Any] | None:
        """Resume one foreground task through the existing planner continuation path."""
        seed = dict(task_seed or {})
        browser_open = ensure_dict(seed.pop("_browserOpenRequest", None))
        browser_adult_confirmed = browser_open.pop("adultConfirmed", False) is True
        browser_click_target = str(seed.pop("_browserClickTarget", "") or "")
        browser_approved = seed.pop("_authenticatedBrowserApproved", False) is True
        foreground_app = seed.pop("_foregroundAppQuestionAnswer", False) is True
        feedback_pending = bool(seed.pop("_authenticatedQuestionFeedbackPending", False))
        client_turn_id = self._question_continuation_client_turn_id(question_id, seed)
        seed.pop("_questionFeedbackRevision", None)
        task_context = approval_task_context(seed, tool="vrcforge_ask_user", arguments=ensure_dict(seed.get("requestedArguments")))
        if task_context is None:
            return None
        task_context["continueAfterApproval"] = True
        completion = {
            "actionId": seed.get("requestedActionId") or "",
            "kind": seed.get("requestedKind") or "skill",
            "tool": seed.get("requestedTool") or "vrcforge_ask_user",
            "status": "completed",
            "outcome": {
                "status": "completed",
                "summary": "The user answered the pending Question.",
                "questionId": question_id,
            },
        }
        prepared = prepare_approval_task_continuation(
            {"id": question_id, "taskContext": task_context, "agentName": seed.get("agentName")},
            {"status": "applied", "taskCompletion": completion, "result": {"questionId": question_id}},
        )
        if prepared is None:
            return None
        params = ensure_dict(prepared.get("params"))
        params["clientTurnId"] = client_turn_id
        params["planMode"] = task_context.get("planMode") is True
        project_type = seed.get("_projectType")
        project_root = str(params.get("projectRoot") or "")
        if foreground_app and project_type not in ("unity", "general"):
            # Older saved questions have a bound root but no project type.
            project_type = "unity" if project_root and is_unity_project_root(Path(project_root)) else "general"
        if project_type in ("unity", "general"):
            params["_projectType"] = project_type
            params["_projectContextActive"] = project_type == "unity" and bool(project_root)
        if seed.get("followupLaneId"):
            params["followupLaneId"] = str(seed["followupLaneId"])
        params["message"] = str(seed.get("objective") or "") + "\n" + continuation_prompt
        if feedback_pending and not new_turn:
            params["_questionFeedbackPending"] = True
        authenticated_attachments = seed.pop("_authenticatedUserAttachments", None)
        if isinstance(authenticated_attachments, list) and authenticated_attachments:
            params["attachments"] = authenticated_attachments
        continuation = ensure_dict(prepared.get("taskContinuation"))
        continuation["source"] = "question_answered"
        authenticated_answer = str(seed.pop("_authenticatedUserAnswer", "") or "")
        continuation["questionId"] = question_id
        if authenticated_answer:
            continuation["authenticatedQuestionAnswer"] = {
                "questionId": question_id,
                "answer": authenticated_answer,
                "sessionId": str(seed.get("sessionId") or ""),
                "turnId": str(seed.get("turnId") or ""),
                "clientTurnId": str(seed.get("clientTurnId") or ""),
                "projectRoot": str(seed.get("projectRoot") or ""),
            }
        if isinstance(authenticated_attachments, list) and authenticated_attachments:
            continuation["authenticatedQuestionAttachments"] = authenticated_attachments
        continuation["plannerObservation"] = {
            "tool": "vrcforge_ask_user", "kind": "skill", "status": "completed",
            "result": {"questionId": question_id, "answer": continuation_prompt},
        }
        if browser_open:
            continuation["plannerObservation"]["result"]["answer"] = (
                f"The user authorized only this browser open request: {json.dumps(browser_open, ensure_ascii=False)}. Repeat it once."
                if browser_approved else "The user did not allow opening the page. Continue without opening it."
            )
        elif browser_click_target:
            continuation["plannerObservation"]["result"]["answer"] = (
                f"The user authorized only browser click target {browser_click_target}. Repeat that exact click once."
                if browser_approved else "The user did not authorize the click. Continue without it."
            )
        if seed.get("_toolLoopPause") is True:
            # Tool-loop decisions have no pending native call to resume.
            # Keep task obligations, but append to the current conversation.
            context = dict(ensure_dict(continuation.get("context")))
            context.pop("_nativeConversation", None)
            context.pop("_nativeAdmittedToolNames", None)
            continuation["context"] = context
        if new_turn:
            params["message"] = authenticated_answer or "Please see my attached answer to the previous question."
            if authenticated_answer:
                params["_humanUserMessageSource"] = {
                    "source": "app_user_message", "message": authenticated_answer,
                    "sessionId": params["session_id"], "clientTurnId": client_turn_id,
                    "projectRoot": params["projectRoot"],
                }
            # Carry the reply and its question context, without restoring an old
            # task's tool proposals, approvals, or snapshot over newer history.
            continuation = {key: continuation[key] for key in ("source", "questionId", "plannerObservation")}
            continuation["previousObjective"] = str(seed.get("objective") or "")
        self.signal_background_activity("question_task_continuation")
        agent_name = str(prepared.get("agentName") or "desktop-agent")
        try:
            with self.turns.runtime_planner.turn_scope.bind_runtime_model(params) as metadata:
                with self._desktop.runtime_turn_context(
                    params, browser_parent_turn_id=str(seed.get("clientTurnId") or ""),
                    browser_open_decision=(browser_open["url"], browser_open.get("browser", ""), browser_approved) if browser_open else None,
                    browser_adult_confirmed=browser_adult_confirmed,
                    browser_click_target=browser_click_target, browser_click_approved=browser_approved,
                    browser_available=foreground_app,
                    desktop_foreground=foreground_app and not (browser_open or browser_click_target),
                    desktop_user_instruction=authenticated_answer if foreground_app else "",
                ):
                    return self.turns.execute(
                        params,
                        agent_name=agent_name,
                        task_continuation=continuation,
                        continuation_shutdown_guard=True,
                    )
        except DesktopActionBrokerError as exc:
            raise AgentGatewayError(str(exc), status_code=exc.status_code) from exc

    @property
    def runtime_sessions(self) -> AgentRuntimeSessionState:
        return self._runtime_session_state

    def bind_runtime_subagent_control(
        self,
        *,
        active_parent_task_ids: Callable[..., list[str]],
        cancel_task: Callable[[str], Any],
        role_catalog: Sequence[Any] | None = None,
        worker_turn_settled: Callable[[str, dict[str, Any]], None] | None = None,
        parent_delivery_pending: Callable[[str], bool] | None = None,
    ) -> None:
        """Bind the app-owned cooperative sub-agent cancellation port."""

        if not callable(active_parent_task_ids) or not callable(cancel_task):
            raise TypeError("sub-agent control callbacks must be callable")
        self.turns.cancellation._runtime_subagent_active_parent_task_ids = active_parent_task_ids
        self.turns.cancellation._runtime_subagent_cancel_task = cancel_task
        self.external_catalog.roles = role_catalog
        self.turns._worker_turn_settled = worker_turn_settled
        self.turns._runtime_subagent_parent_delivery_pending = parent_delivery_pending


    def bind_runtime_subagent_adoption(self, get_task: Callable[[str], dict[str, Any]]) -> None:
        self.turns._runtime_subagent_adopted_task = get_task


    @property
    def runtime_runs(self) -> AgentRuntimeRunLedger:
        return self._runtime_run_ledger

    @property
    def runtime_skills(self) -> AgentRuntimeSkillExecutor:
        return self._runtime_skill_executor

    # These two control-tool registrations are owned by the host.
    @property
    def runtime_message(self):
        return self.turns.run_turn

    @property
    def runtime_observe(self):
        return self.turns.runtime_observe

    def bind_runtime_planner(self, planner: RuntimePlannerService) -> None:
        if not isinstance(planner, RuntimePlannerService):
            raise TypeError("runtime planner must be a RuntimePlannerService")
        if self.turns._runtime_planner is not None:
            raise RuntimeError("runtime planner is already bound")
        self.turns._runtime_planner = planner
        self.external_catalog.profile_scope = planner.tool_profile_scope

    def reconcile_runtime_shell_continuations(self) -> dict[str, Any]:
        """Recover only never-dispatched Shell continuations after startup.

        A durable ``dispatching`` owner may already have produced external side
        effects before its process stopped, so restart always closes that state
        as ``interrupted`` instead of replaying it.
        """

        with self._lock:
            accepting = self.turns._runtime_continuation_accepting
        if not accepting:
            return {
                "ok": False,
                "schema": "vrcforge.runtime_shell_continuation_reconcile.v1",
                "pendingDispatched": 0,
                "delivered": 0,
                "interrupted": 0,
            }
        states = self._runtime_run_ledger.shell_continuation_states(limit=0)
        interrupted = 0
        dispatched = 0
        delivered = 0
        for state in states:
            if str(state.get("shellContinuationState") or "") != "dispatching":
                continue
            shell_session_id = str(state.get("shellSessionId") or "").strip()
            if self._runtime_run_ledger.interrupt_shell_continuation(
                shell_session_id,
                reason="process_restart_after_dispatch_claim",
            ):
                interrupted += 1
                self.record_interrupted_runtime_task(
                    task_seed=ensure_dict(state.get("continuationTaskSeed")),
                    continuation_source="shell_process_finished",
                    owned_id=shell_session_id,
                    summary=(
                        "VRCForge restarted after this background Shell continuation was claimed. "
                        "Its result is ambiguous; inspect the current state before retrying."
                    ),
                )
        for state in states:
            if str(state.get("shellContinuationState") or "") != "pending":
                continue
            shell_session_id = str(state.get("shellSessionId") or "").strip()
            dispatched += 1
            if self._dispatch_runtime_shell_continuation(shell_session_id):
                delivered += 1
            else:
                interrupted += 1
        return {
            "ok": True,
            "schema": "vrcforge.runtime_shell_continuation_reconcile.v1",
            "pendingDispatched": dispatched,
            "delivered": delivered,
            "interrupted": interrupted,
        }

    def start_runtime_continuations(self) -> None:
        """Open continuation admission for one app-owned backend lifecycle."""

        with self._lock:
            if self._runtime_continuations_inflight or self._question_continuations_inflight:
                raise RuntimeError("Cannot restart runtime continuations while work is active.")
            self.turns._runtime_continuation_accepting = True

    def shutdown_runtime_continuations(self, timeout_seconds: float = 5.0) -> dict[str, Any]:
        """Stop new continuation dispatch and boundedly drain real callback owners."""

        try:
            timeout = float(timeout_seconds)
        except (TypeError, ValueError) as exc:
            raise ValueError("continuation shutdown timeout must be non-negative") from exc
        if timeout != timeout or timeout < 0:
            raise ValueError("continuation shutdown timeout must be non-negative")
        deadline = time.monotonic() + min(timeout, 30.0)
        with self._lock:
            self.turns._runtime_continuation_accepting = False
            self._runtime_continuation_condition.notify_all()
            while self._runtime_continuations_inflight or self._question_continuations_inflight:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._runtime_continuation_condition.wait(remaining)
            timed_out = sorted(self._runtime_continuations_inflight | self._question_continuations_inflight)
        return {
            "ok": not timed_out,
            "shutdown": True,
            "timedOutShellSessionIds": timed_out,
        }


    def registered_tool_names(self) -> set[str]:
        with self._lock:
            return set(self._tools) | set(self._write_handlers)

    def register_tool(
        self,
        name: str,
        description: str,
        category: str,
        handler: ToolHandler,
        write: bool | None = None,
        advanced: bool = False,
        requires_user_activation: bool = False,
        polling: bool = False,
        progress_diagnostic_fields: tuple[str, ...] = (),
        await_observation: Callable[[Callable, Callable], tuple[dict[str, Any], bool]] | None = None,
        *,
        effect: ToolEffect | str | None = None,
        capabilities: Iterable[str] = (),
    ) -> None:
        tool = AgentTool(
            name=name,
            description=description,
            category=category,
            handler=handler,
            write=write,
            advanced=advanced,
            requires_user_activation=requires_user_activation,
            polling=polling,
            progress_diagnostic_fields=progress_diagnostic_fields,
            await_observation=await_observation,
            effect=effect,
            capabilities=tuple(capabilities),
        )
        with self._lock:
            self._tools[name] = tool
            registered_write = self._write_handlers.get(name)
            if tool.effect is None and (registered_write is None or not registered_write.effect_declared):
                self.approval_transactions.register_write_handler(
                    name, description, "high", handler,
                    advanced=advanced, effect_declared=False,
                )
            elif tool.effect is not None and registered_write is not None and not registered_write.effect_declared:
                self._write_handlers.pop(name)
                if block := self._external_mcp_tool_block_overrides.pop((name, True), None):
                    self._external_mcp_tool_block_overrides[(name, False)] = block

    def build_manifest(self, exposure_layer: str = EXPOSURE_LAYER_EXECUTION) -> dict[str, Any]:
        exposure_layer = normalize_exposure_layer(exposure_layer)
        config = self.external_config.ensure_config()
        permission_context = self.approval_transactions.permission_audit_context(config)
        user_constraints = self.instructions.read()
        tools = [
            self.external_catalog.serialize_tool(tool, config)
            for tool in self._tools.values()
            if self.external_catalog.tool_available(tool, config, exposure_layer)
            and (not tool.requires_user_activation or self._desktop.computer_use_model_invocable(config))
        ]
        return {
            "ok": True,
            "name": "VRCForge Agent Gateway",
            "version": "0.1",
            "enabled": config.enabled,
            "mcpUrl": f"{self.public_base_url}/mcp",
            "restUrl": f"{self.public_base_url}/api/agent",
            "requiresToken": config.require_token,
            "allowRoslynAdvanced": roslyn_available(config),
            "executionMode": normalize_execution_mode(config.execution_mode),
            "roslynFullAuto": normalize_execution_mode(config.execution_mode) == "roslyn_full_auto",
            "fullPermission": permission_context["fullPermission"],
            "permissionLabel": permission_context["permissionLabel"],
            "roslynRiskAcknowledged": config.roslyn_risk_acknowledged,
            "advancedSettings": self.settings.advanced_settings_state(config),
            "approvalTimeoutSeconds": config.approval_timeout_seconds,
            "exposureLayer": exposure_layer,
            "tools": tools,
            "toolCount": len(tools),
            "writeTargets": self.approval_transactions.visible_write_targets(config, exposure_layer),
            "skills": self.skills.build_skill_registry(config, exposure_layer)["skills"],
            "userConstraints": serialize_user_constraints(user_constraints),
        }

    def list_mcp_resources(self, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        params = params if isinstance(params, Mapping) else {}
        project_root = str(params.get("projectPath") or "").strip()
        connected = self.workspace_guard.connected_unity_projects() if not project_root else []
        if len(connected) == 1:
            project_root = connected[0]
        planning = self.build_external_mcp_tools(EXPOSURE_LAYER_PLANNING, ["*"])
        execution = self.build_external_mcp_tools(EXPOSURE_LAYER_EXECUTION, ["*"])
        return self.resources.list_mcp_resources(
            params, project_root, planning, execution, publish_identity=len(connected) < 2,
        )

    def build_external_mcp_tools(
        self, exposure_layer: str = EXPOSURE_LAYER_EXECUTION, tool_blocks: Any = None,
    ) -> list[dict[str, Any]]:
        layer = normalize_exposure_layer(exposure_layer)
        blocks = normalize_external_mcp_tool_blocks(tool_blocks)
        config = self.external_config.ensure_config()
        entries = [
            (self.external_catalog.shared_agent_tool_descriptor(name, write=write, config=config, exposure_layer=layer, block=block), write, block)
            for name, write, block in self.external_catalog.selected_entries(layer, blocks, config)
        ]
        return project_external_descriptors(entries)

    def build_tool_registry(
        self,
        config: AgentGatewayConfig | None = None,
        exposure_layer: str = EXPOSURE_LAYER_EXECUTION,
    ) -> dict[str, Any]:
        exposure_layer = normalize_exposure_layer(exposure_layer)
        config = config or self.external_config.ensure_config()
        registered_names = {*self._tools, *self._write_handlers}

        def canonical(name: str) -> bool:
            display_name = canonical_mcp_tool_name(name)
            return display_name == name or display_name not in registered_names

        direct = []
        for tool in self._tools.values():
            if tool.name in EXTERNAL_AGENT_INTERNAL_TOOLS or not self.external_catalog.tool_available(tool, config, exposure_layer):
                continue
            entry = self.external_catalog.registry_tool_entry(tool, config)
            if canonical(tool.name):
                direct.append(entry)
        writes = []
        for handler in self._write_handlers.values():
            if handler.name in WRAPPER_ONLY_WRITE_TARGETS or not self.external_catalog.write_handler_available(handler, config, exposure_layer):
                continue
            if canonical(handler.name):
                available = self.external_catalog.write_handler_available(handler, config)
                shared = self.external_catalog.shared_agent_tool_descriptor(handler.name, write=True, config=config)
                policy = self.approval_transactions._write_handler_rollback_policy(handler)
                writes.append(tool_catalog.registry_write_entry(handler, available, shared, policy))
        return tool_catalog.project_registry(exposure_layer, direct, writes)

    def build_health(self) -> dict[str, Any]:
        config = self.external_config.ensure_config()
        user_constraints = self.instructions.read()
        pending = [item for item in self.approval_transactions.list_approvals(include_expired=False) if item.get("status") == "pending"]
        skills = self.skills.build_skill_registry()
        return {
            "ok": True,
            "runtimeAlive": True,
            "enabled": config.enabled,
            "requiresToken": config.require_token,
            "configPath": str(self.external_config.path),
            "auditLogPath": str(self.audit.path),
            "mcpUrl": f"{self.public_base_url}/mcp",
            "restUrl": f"{self.public_base_url}/api/agent",
            "pendingApprovalCount": len(pending),
            "allowRoslynAdvanced": roslyn_available(config),
            "permission": self.approval_transactions.permission_state(config),
            "userConstraints": serialize_user_constraints(user_constraints, include_error=True),
            "shellExecutor": {
                "status": "ok",
                "defaultRunner": SHELL_OWNER_RUNNER_NATIVE,
                "fallbackRunner": SHELL_OWNER_RUNNER_POWERSHELL,
                "shell": "powershell",
                "shellRole": "fallback",
                "timeoutSeconds": 120,
            },
            "planner": {
                "mode": "provider_only",
                "providerRequired": True,
            },
            "skills": {
                "schema": skills["schema"],
                "count": skills["count"],
                "availableCount": skills["availableCount"],
                "builtinCount": skills["builtinCount"],
                "userCount": skills["userCount"],
                "roslynPresent": any(
                    "roslyn" in {str(tag).lower() for tag in ensure_list(skill.get("tags"))}
                    for skill in skills["skills"]
                ),
            },
            "runtimeSessions": self._runtime_session_state.session_count(),
        }

    def external_mcp_activity_status(self) -> dict[str, Any]:
        """Read active external requests and bridge presence for the desktop UI."""

        config = self.external_config.ensure_config()
        activity = self._external_mcp_connection_status() if self._external_mcp_connection_status else {"connected": False}
        return external_mcp_activity_status(config.enabled, activity)

    def _call_external_mcp_read_tool(
        self,
        tool: AgentTool,
        params: dict[str, Any],
        *,
        agent_name: str,
    ) -> dict[str, Any]:
        """Call an external direct tool through its registered domain authority."""

        write = tool.effective_effect is ToolEffect.WRITE
        request_id = (
            f"mcpread_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_"
            f"{secrets.token_hex(4)}"
        )
        started_at = time.perf_counter()
        params_summary = self._tool_params_audit(tool.name, params)
        user_constraints = self.instructions.read()
        tool_params = inject_user_constraints(params, tool, user_constraints)
        if tool.name == "vrcforge_call_user":
            question_project_bound = bool(tool_params.pop("_externalQuestionProjectBound", False))
            verified_question_target = None
            if params.get("executionTarget") is not None:
                try:
                    verified_question_target = validate_execution_target(
                        params["executionTarget"],
                        project_root=params.get("projectRoot") or params.get("projectPath"),
                    )
                except ValueError as exc:
                    raise _gateway_tool_admission_error(
                        tool.name, f"Unity MCP project validation rejected this call: {exc}", status_code=409,
                        cause_code="execution_target_invalid", failure_phase="argument_validation",
                    ) from exc
            elif not question_project_bound:
                raise _gateway_tool_admission_error(
                    tool.name, "External call_user requires an authenticated project binding.", status_code=409,
                    cause_code="external_project_binding_missing", failure_phase="argument_validation",
                )
            tool_params["_externalQuestionAuthority"] = {
                "sessionId": self.workspace_guard.execution_target_session_context(),
                "projectRoot": str((verified_question_target or {}).get("projectRoot") or params.get("projectRoot") or params.get("projectPath") or ""),
            }
        if tool.name in _EXTERNAL_GENERAL_READ_TOOLS:
            # The external argument schema excludes the private authorization
            # list. Mint it only after checking the selected source root.
            project_path = str(params.get("projectPath") or "").strip()
            if not project_path or not Path(project_path).is_absolute():
                raise _gateway_tool_admission_error(
                    tool.name, "External general file reads require an absolute projectPath root.",
                    status_code=400, cause_code="external_tool_arguments_invalid", failure_phase="argument_validation",
                )
            relative_path = str(params.get("path") or "").strip()
            if not relative_path or Path(relative_path).is_absolute():
                raise _gateway_tool_admission_error(
                    tool.name, "External general file reads require a non-empty relative path.",
                    status_code=400, cause_code="external_tool_arguments_invalid", failure_phase="argument_validation",
                )
            try:
                authorized_root = authorized_path(project_path, [project_path])
                if not authorized_root.is_dir():
                    raise NotADirectoryError(project_path)
            except (OSError, PermissionError, ValueError) as exc:
                raise _gateway_tool_admission_error(
                    tool.name, "projectPath is not an existing authorized directory.",
                    status_code=400, cause_code="external_tool_arguments_invalid", failure_phase="argument_validation",
                ) from exc
            tool_params["_generalAllowedRoots"] = [str(authorized_root)]
        core_call_audits: list[dict[str, Any]] = []
        try:
            with capture_unity_mcp_core_call_audits() as core_call_audits:
                agent_token = self._tool_agent_context.set(agent_name)
                owner_token = self._tool_owner_context.set(f"agent:{agent_name}")
                try:
                    with bind_operation_context(request_id, params.get("executionTarget")):
                        # The external caller context is process-bound and cannot be
                        # forged through MCP arguments; Know Yourself uses it only to
                        # omit the VRCForge-owned provider gate.
                        with bind_know_yourself_caller("external_mcp"):
                            raw_result = tool.handler(tool_params)
                finally:
                    self._tool_owner_context.reset(owner_token)
                    self._tool_agent_context.reset(agent_token)
            duration_ms = round((time.perf_counter() - started_at) * 1000, 3)
            request_trace = (
                {"gatewayRequestId": request_id, "unityCoreCallAudits": core_call_audits}
                if core_call_audits
                else None
            )
            question = ensure_dict(ensure_dict(raw_result).get("question"))
            pending_question = False
            if tool.effective_effect is ToolEffect.SESSION and question.get("questionId"):
                authority = ensure_dict(tool_params.get("_externalQuestionAuthority"))
                if authority:
                    owned = self.questions.get_scoped(str(question["questionId"]), session_id=authority["sessionId"],
                                                      project_root=authority["projectRoot"])
                    pending_question = owned.get("status") == "pending" and owned.get("blocking", True)
            outcome = normalize_agent_tool_result(
                {**raw_result, "status": "awaiting_approval"} if pending_question else raw_result,
                fallback_summary=str(question.get("question") or tool.description) if pending_question else tool.description,
                write=write or pending_question,
            )
            if tool.name == "vrcforge_gesture_manager_status" and isinstance(raw_result, Mapping):
                self.approval_transactions.reconcile_gesture_manager_pending_recovery(
                    params,
                    raw_result,
                )
            outcome_status = str(outcome.get("status") or ("unknown" if write else "failed"))
            explicit_failure = is_mcp_error_status(outcome_status)
            status = outcome_status
            result_summary = summarize_params(
                raw_result if isinstance(raw_result, dict) else {"result": raw_result}
            )
            audit_error = self.audit.append_tool_call(
                {
                    "event": "external_mcp_tool_call",
                    "requestId": request_id,
                    "tool": tool.name,
                    "agent": agent_name,
                    "paramsSummary": params_summary,
                    "resultSummary": result_summary,
                    "durationMs": duration_ms,
                    "status": status,
                    **({"requestTrace": request_trace} if request_trace is not None else {}),
                }
            )
            payload: dict[str, Any] = {
                "status": status,
                "operationId": request_id,
                "mutationStarted": outcome.get("mutationStarted") if write else False,
                "mutationApplied": outcome.get("mutationApplied") if write else False,
                "persistenceState": outcome.get("persistenceState", "not_applicable") if write else "not_applicable",
                "cleanupState": "not_applicable",
                "retryable": False,
                "nextAction": external_mcp_visible_value(outcome.get("nextAction")),
                **({"auditError": audit_error} if audit_error else {}),
                **{key: external_mcp_visible_value(outcome[key]) for key in (
                    "completionKnown", "jobId", "jobStatus", "changed", "reason", "readback",
                    "readbackEvidence", "consoleErrors", "affectedFiles", "committed", "toolRoutingStarted",
                    *PAGE_PROGRESS_FIELDS,
                ) if key in outcome},
                "tool": tool.name,
                "result": external_mcp_visible_value(raw_result),
                "outcome": external_mcp_visible_value(outcome),
                "gatewayContext": {
                    "requestId": request_id,
                    "durationMs": duration_ms,
                    "redactionPolicy": "sensitive_fields_only",
                    **({"requestTrace": request_trace} if request_trace is not None else {}),
                },
            }
            if explicit_failure and isinstance(raw_result, Mapping):
                error_value: Any = ""
                for key in ("error", "message", "reason"):
                    if key in raw_result:
                        error_value = raw_result[key]
                        break
                error_object = build_external_tool_error(
                    error=error_value,
                    failure_layer="external_mcp_direct_write_handler" if write else "external_mcp_read_handler",
                    failure_phase="tool_returned_rejection",
                    operation_kind="write" if write else "read",
                    tool=tool.name,
                    tool_routing_started=outcome.get("toolRoutingStarted", True),
                    retryable=False,
                    raw_result=raw_result,
                    **({} if write else {"mutation_started": False, "committed": False,
                                         "checkpoint_recovery_required": False, "temporary_cleanup_required": False}),
                )
                payload["error"] = external_mcp_visible_value(error_object["error"])
                payload["errorDetails"] = external_mcp_visible_value(error_object)
                for key in ("toolRoutingStarted", "mutationStarted", "committed"):
                    if isinstance(error_object.get(key), bool):
                        payload[key] = error_object[key]
            strip_deleted_status_fields(payload)
            if status == "rollback_failed":
                ordered_payload: dict[str, Any] = {"status": "rollback_failed"}
                if "affectedFiles" in payload:
                    ordered_payload["affectedFiles"] = payload["affectedFiles"]
                ordered_payload.update(payload)
                payload = ordered_payload
            return redact_sensitive(payload)
        except Exception as exc:  # noqa: BLE001 - preserve the complete external error contract.
            duration_ms = round((time.perf_counter() - started_at) * 1000, 3)
            request_trace = (
                {"gatewayRequestId": request_id, "unityCoreCallAudits": core_call_audits}
                if core_call_audits
                else None
            )
            legacy_details = external_exception_details(exc)
            raw_result = external_exception_raw_result(legacy_details)
            error_object = build_external_tool_error(
                exception=exc,
                raw_result=raw_result,
                failure_layer="external_mcp_direct_write_handler" if write else "external_mcp_read_handler",
                failure_phase="tool_handler_exception",
                operation_kind="write" if write else "read",
                tool=tool.name,
                **({} if write else {"mutation_started": False, "committed": False,
                                     "checkpoint_recovery_required": False, "temporary_cleanup_required": False}),
            )
            audit_error = self.audit.append_tool_call(
                {
                    "event": "external_mcp_tool_call",
                    "requestId": request_id,
                    "tool": tool.name,
                    "agent": agent_name,
                    "paramsSummary": params_summary,
                    "resultSummary": {"status": "error"},
                    "durationMs": duration_ms,
                    "status": "error",
                    "error": str(exc),
                    **({"requestTrace": request_trace} if request_trace is not None else {}),
                }
            )
            payload = {
                "status": str(error_object.get("status") or ("unknown" if write else "failed")),
                "operationId": request_id,
                "toolRoutingStarted": error_object["toolRoutingStarted"],
                "mutationStarted": error_object["mutationStarted"],
                "committed": error_object["committed"],
                "persistenceState": error_object.get("persistenceState", "unknown") if write else "not_applicable",
                "cleanupState": "not_applicable",
                "retryable": False,
                "nextAction": None,
                **({"auditError": audit_error} if audit_error else {}),
                "tool": tool.name,
                "result": external_mcp_visible_value(raw_result),
                "error": external_mcp_visible_value(error_object["error"]),
                "errorDetails": external_mcp_visible_value(error_object),
                "gatewayContext": {
                    "requestId": request_id,
                    "durationMs": duration_ms,
                    "redactionPolicy": "sensitive_fields_only",
                    **({"requestTrace": request_trace} if request_trace is not None else {}),
                },
            }
            payload["outcome"] = external_mcp_visible_value(
                normalize_agent_tool_result(
                    payload,
                    fallback_summary=tool.description,
                    write=write,
                )
            )
            payload["status"] = str(payload["outcome"].get("status") or payload["status"])
            strip_deleted_status_fields(payload)
            return redact_sensitive(payload)

    def _recorded_checkpoint_project(self, arguments: Mapping[str, Any]) -> str:
        checkpoint_id = str(arguments.get("checkpoint_id") or arguments.get("checkpointId") or "").strip()
        checkpoint = self.checkpoint_recovery._load_checkpoint(checkpoint_id)
        return str((checkpoint or {}).get("projectRoot") or "")

    def _guard_external_mcp_project_scope(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        schema: Mapping[str, Any] | None = None,
        prepared_project: str = "",
    ) -> str:
        """Bind a supplied or single connected project before external tool dispatch."""

        if schema is None:
            schema = (
                canonical_unity_write_tool_input_schema(tool_name)
                if tool_name in EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS
                else canonical_unity_read_tool_input_schema(tool_name)
            )
        catalogue = tool_name == "vrcforge_project_catalog_registration_status"
        properties = ensure_dict(schema.get("properties"))
        path_field = "projectPath" if "projectPath" in properties else "projectRoot"
        checkpoint_list = tool_name == "vrcforge_list_checkpoints"
        checkpoint_project = ""
        if tool_name in EXTERNAL_CHECKPOINT_RESTORE_TOOLS:
            checkpoint_project = prepared_project or self._recorded_checkpoint_project(arguments)
            if not checkpoint_project:
                return ""
        elif not catalogue and not checkpoint_list and not _external_tool_requires_project_path(tool_name, schema):
            return ""
        scopes = [arguments, *(
            ensure_dict(arguments.get(key)) for key in ("arguments", "params")
            if "projectPath" in ensure_dict(ensure_dict(properties.get(key)).get("properties"))
        )]
        supplied_paths = [
            value.strip() for scope in scopes for key in PROJECT_PATH_KEYS
            if isinstance(value := scope.get(key), str) and value.strip()
        ]
        if catalogue and not supplied_paths:
            return ""
        target_root = ensure_dict(ensure_dict(arguments.get("executionTarget")).get("project")).get("root")
        bound_root = checkpoint_project or prepared_project or (target_root if isinstance(target_root, str) else "")
        absolute_paths = all(Path(path).is_absolute() for path in supplied_paths)
        project_paths = []
        project_keys = set()
        try:
            bound_key = project_root_key(bound_root) if bound_root else ""
            if absolute_paths:
                project_paths = [normalize_project_root(path) for path in supplied_paths]
                project_keys = {os.path.normcase(path) for path in project_paths}
                if project_paths and bound_key:
                    project_keys.add(bound_key)
        except ValueError:
            absolute_paths = False
            bound_key = ""
        if absolute_paths and len(project_keys) == 1:
            project_path = project_paths[0]
            arguments[path_field] = project_path
            self.workspace_guard.register_runtime_project_scope(project_path)
            return project_path

        connected = self.workspace_guard.connected_unity_projects()
        if not supplied_paths and len(connected) == 1:
            if not bound_root or bound_key == os.path.normcase(connected[0]):
                arguments[path_field] = connected[0]
                self.workspace_guard.register_runtime_project_scope(connected[0])
                return connected[0]
        if not supplied_paths and len(connected) > 1:
            raise AgentGatewayError(
                "Multiple Unity projects are connected. Specify arguments.projectPath.",
                status_code=409,
                cause_code="multiple_projects_connected",
                failure_layer="gateway_validation",
                failure_phase="external_mcp_project_scope_validation",
                operation_kind="write" if tool_name in self._write_handlers else "read",
                tool=tool_name,
                tool_routing_started=False,
                mutation_started=False,
                committed=False,
                commit_state="not_started",
                status="not_executed",
                details={
                    "connectedProjects": connected,
                    "knownProjectPaths": connected,
                    "nextAction": "Choose the intended project root from connectedProjects and pass it in arguments.projectPath.",
                },
            )
        if not connected and not supplied_paths and (checkpoint_list or checkpoint_project):
            return checkpoint_project
        known_project_paths = self.workspace_guard.known_project_paths()
        next_action = "Provide the exact intended project root in arguments.projectPath and retry; do not guess."
        message = "An absolute projectPath is required in arguments.projectPath for every project-scoped external tool call."
        cause_code = "external_mcp_project_path_required"
        if (absolute_paths and len(project_keys) > 1) or (not supplied_paths and bound_root and connected):
            cause_code = "external_mcp_project_path_conflict"
            message = "arguments.projectPath, its supplied aliases, and the bound target must identify the same project."
        elif not supplied_paths and len(known_project_paths) > 1:
            cause_code = "external_mcp_project_scope_ambiguous"
            message += " The Gateway has seen multiple Unity project scopes."
            next_action = "Choose the exact intended projectPath from knownProjectPaths or ask the user for the exact root, then pass it in arguments.projectPath. Do not guess."
        raise AgentGatewayError(
            message, status_code=409, cause_code=cause_code,
            failure_layer="gateway_validation",
            failure_phase="external_mcp_project_scope_validation",
            operation_kind="write" if tool_name in self._write_handlers else "read",
            tool=tool_name, tool_routing_started=False, mutation_started=False,
            committed=False, commit_state="not_started",
            status="not_executed" if connected else None,
            details={"connectedProjects": connected, "knownProjectPaths": known_project_paths, "nextAction": next_action},
        )

    def run_sub_agent_llm(self, *, task: str, child_session_id: str, model: str = "",
                          system_prompt: str = "", max_steps: int | None = None,
                          project_path: str = "", selected_materials: list[dict] | None = None,
                          cancel_event: threading.Event, client_turn_id: str = "", is_resume: bool = False,
                          task_source: str = "parent_agent", thinking_level: str = "", execution_worker: bool = False,
                          allowed_tools: list[str] | tuple[str, ...] | None = None, provider: str = "",
                          general_read_roots: tuple[str, ...] | None = None) -> dict[str, Any]:
        from agent_subagent_runtime import run_child_runtime
        return run_child_runtime(self.turns, task=task, child_session_id=child_session_id, model=model,
                                 system_prompt=system_prompt, max_steps=max_steps, project_path=project_path,
                                 selected_materials=selected_materials or [], cancel_event=cancel_event,
                                 client_turn_id=client_turn_id, is_resume=is_resume,
                                 task_source=task_source,
                                 allowed_tools=allowed_tools, provider=provider,
                                 thinking_level=thinking_level, execution_worker=execution_worker,
                                 general_read_roots=general_read_roots)


    def resume_runtime_task_after_approval(
        self,
        approval: dict[str, Any] | None,
        execution: dict[str, Any] | None = None,
        *,
        rejected: bool = False,
        revision_requested: bool = False,
    ) -> dict[str, Any] | None:
        """Resume only a task-linked approval, after its transaction is terminal.

        Approval owns the write transaction.  This method owns the subsequent
        task decision and never calls the approved handler again.
        """

        approval = dict(approval or {})
        if ensure_dict(execution).get("status") == "running":
            return None
        restore_frozen_native = None
        trusted_context = self.approval_transactions.get_trusted_task_context(str(approval.get("id") or ""))
        if trusted_context is not None:
            approval["taskContext"] = trusted_context
            native_ref = trusted_context.get("_nativeConversationRef")
            if isinstance(native_ref, dict):
                session_id = str(native_ref.get("sessionId") or trusted_context.get("sessionId") or "").strip()
                binding = str(native_ref.get("binding") or "").strip()
                if not session_id or not binding or session_id != trusted_context.get("sessionId"):
                    raise AgentGatewayError(
                        "Private approval continuation reference is invalid; inspect the operation before retrying.",
                        status_code=409,
                    )
                native_snapshot = self._runtime_session_state.frozen_native_conversation(native_ref)
                if native_snapshot is None:
                    raise AgentGatewayError(
                        "Private approval continuation history is unavailable; inspect the operation before retrying.",
                        status_code=409,
                    )
                trusted_context["_nativeConversation"] = native_snapshot
                trusted_context.pop("_nativeConversationRef", None)
                restore_frozen_native = self._runtime_session_state._restore_frozen_native_conversation
        elif "_nativeConversation" in ensure_dict(approval.get("taskContext")):
            raise AgentGatewayError("Private approval continuation is unavailable; inspect the operation before retrying.", status_code=409)
        prepared = prepare_approval_task_continuation(
            approval,
            execution,
            rejected=rejected,
            revision_requested=revision_requested,
        )
        if not rejected and not revision_requested:
            context = ensure_dict(approval.get("taskContext"))
            applied = ensure_dict(execution)
            receipt = accepted_receipt(
                str(context.get("tool") or ""), "write", str(context.get("actionId") or ""),
                ensure_dict(context.get("requestedArguments")), applied.get("result"),
                ensure_dict(applied.get("outcome")), status=str(applied.get("status") or ""),
            )
            if receipt:
                goal_receipt_id = str(context.get("_nativeCallId") or applied.get("executionId") or "")
                self.goal.record_acceptance(str(context.get("acceptanceGoalId") or ""), {
                    **context, "chatId": context.get("parentChatId"),
                }, {**receipt, "id": goal_receipt_id})
                self.progress.advance(
                    str(context.get("sessionId") or ""), str(context.get("projectRoot") or ""), [receipt],
                )
        if prepared is None:
            return None
        params = ensure_dict(prepared.get("params"))
        continuation = ensure_dict(prepared.get("taskContinuation"))
        session_id = str(params.get("session_id") or "")
        client_turn_id = str(params.get("clientTurnId") or "")
        if self._runtime_session_state.final_response(
            session_id=session_id, client_turn_id=client_turn_id,
        )["status"] != "missing" or self._runtime_run_ledger.read_terminal_continuation(
            session_id=session_id, client_turn_id=client_turn_id,
        ) is not None:
            # This exact approval already delivered its callback.
            return None
        self.signal_background_activity("approval_task_continuation")
        agent_name = str(prepared.get("agentName") or "desktop-agent")
        resume_unity_desktop = (
            approval.get("targetTool") == "vrcforge_apply_unity_desktop_input"
            and trusted_context is not None and not rejected and not revision_requested
        )
        if resume_unity_desktop:
            params["_projectType"] = "unity"
        try:
            with self.turns.runtime_planner.turn_scope.bind_runtime_model(params) as metadata:
                with self._desktop.runtime_turn_context(
                    params, desktop_foreground=resume_unity_desktop,
                    desktop_user_instruction=str(ensure_dict(approval.get("arguments")).get("userInstruction") or "")
                    if resume_unity_desktop else "",
                ):
                    return self.turns.execute(
                        params,
                        agent_name=agent_name,
                        task_continuation=continuation,
                        restore_frozen_native=restore_frozen_native,
                    )
        except DesktopActionBrokerError as exc:
            raise AgentGatewayError(str(exc), status_code=exc.status_code) from exc
        except AgentGatewayError as exc:
            if exc.cause_code == "duplicate_runtime_turn":
                return None
            raise

    def resume_runtime_task_after_shell(
        self,
        event: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """Resume a task once from a terminal background Shell event."""

        event = event if isinstance(event, dict) else {}
        shell_session_id = str(event.get("shellSessionId") or "").strip()
        if not shell_session_id:
            return None
        prepared = prepare_shell_task_continuation(
            event.get("taskSeed") if isinstance(event.get("taskSeed"), dict) else None,
            event,
        )
        if prepared is None:
            return None
        with self._lock:
            if shell_session_id in self._runtime_shell_completion_ids:
                return None
            self._runtime_shell_completion_ids.add(shell_session_id)
            self._runtime_shell_completion_order.append(shell_session_id)
            while len(self._runtime_shell_completion_order) > 512:
                expired = self._runtime_shell_completion_order.pop(0)
                self._runtime_shell_completion_ids.discard(expired)
        params = ensure_dict(prepared.get("params"))
        continuation = ensure_dict(prepared.get("taskContinuation"))
        terminal_result = ensure_dict(event.get("result"))
        if terminal_result:
            terminal_result_summary = (
                dict(terminal_result)
                if "stdoutSummary" in terminal_result or "stderrSummary" in terminal_result
                else summarize_owned_shell_result(terminal_result)
            )
            terminal_result_summary["readEvidence"] = planner_observations.planner_read_output_evidence("shell", terminal_result)
            continuation["plannerObservation"] = {
                "tool": "shell",
                "kind": "shell",
                "status": str(event.get("status") or ""),
                "result": terminal_result_summary,
                "outcome": ensure_dict(ensure_dict(continuation.get("completion")).get("outcome")),
            }
        self.signal_background_activity("shell_task_continuation")
        agent_name = str(prepared.get("agentName") or "desktop-agent")
        try:
            with self.turns.runtime_planner.turn_scope.bind_runtime_model(params) as metadata:
                with self._desktop.runtime_turn_context(params):
                    return self.turns.execute(
                        params,
                        agent_name=agent_name,
                        task_continuation=continuation,
                        continuation_shutdown_guard=True,
                    )
        except DesktopActionBrokerError as exc:
            raise AgentGatewayError(str(exc), status_code=exc.status_code) from exc

    def record_interrupted_runtime_task(
        self,
        *,
        task_seed: dict[str, Any] | None,
        continuation_source: str,
        owned_id: str,
        summary: str,
        continues_parent: bool = True,
    ) -> dict[str, Any] | None:
        """Persist a UI-only ambiguous terminal without resampling or executing tools."""

        seed = task_seed if isinstance(task_seed, dict) else {}
        source = str(continuation_source or "").strip()
        if source not in {"shell_process_finished", "sub_agent_finished", "question_answered"}:
            return None
        session_id = str(seed.get("sessionId") or "").strip()[:180]
        stable_id = str(owned_id or "").strip()[:100]
        if not session_id or not stable_id:
            return None
        original_client_turn_id = str(seed.get("clientTurnId") or "").strip()
        suffix = {"shell_process_finished": "shell", "sub_agent_finished": "subagent", "question_answered": "question"}[source]
        client_turn_id = continuation_client_turn_id(original_client_turn_id, suffix, stable_id)
        if source == "question_answered":
            client_turn_id = str(seed.get("_interruptedRuntimeClientTurnId") or "").strip() or (
                self._question_continuation_client_turn_id(stable_id, seed)
            )
        notice = summarize_text(
            summary
            or (
                "The task continuation was interrupted after dispatch began. Its external result "
                "may already exist, so inspect the current state before retrying."
            ),
            1200,
        )
        requested_action_id = str(seed.get("requestedActionId") or "").strip()[:80]
        requested_kind = str(seed.get("requestedKind") or "").strip()[:32]
        requested_tool = str(seed.get("requestedTool") or "").strip()[:160]
        identity = continuation_identity(source, seed if continues_parent else None)
        projected = project_runtime_turn_event(
            {
                **identity,
                "sessionId": session_id,
                "turnId": f"interrupted:{suffix}:{stable_id}"[:180],
                "clientTurnId": client_turn_id,
                "plan": {
                    "businessStatus": {"code": "runtime_continuation_interrupted", "message": notice},
                    "planner": "runtime",
                    "nextStep": "needs_user_action",
                    "taskCompletion": {
                        "status": "needs_user_action",
                        "taskId": str(seed.get("taskId") or "")[:80],
                        "actionId": requested_action_id,
                        "kind": requested_kind,
                        "tool": requested_tool,
                        "evidenceActionIds": [],
                    },
                },
            }
        )
        if projected is None:
            return None
        terminal_record = self._runtime_run_ledger.append(
            {
                "event": "runtime_turn_completed",
                "status": "needs_user_action",
                **identity,
                "sessionId": session_id,
                "turnId": projected["turnId"],
                "clientTurnId": client_turn_id,
                "actionId": requested_action_id,
                "kind": requested_kind,
                "tool": requested_tool,
                "continuationEvent": projected,
            }
        )
        projected = ensure_dict(terminal_record).get("continuationEvent") or projected
        try:
            self.turns._runtime_turn_completed(projected)
        except Exception:  # noqa: BLE001 - reconnect reads the durable UI-only projection.
            pass
        return projected

    def _dispatch_runtime_shell_continuation(self, shell_session_id: str) -> bool:
        """Claim, dispatch and terminally record one durable Shell continuation."""

        stable_id = str(shell_session_id or "").strip()[:100]
        if not stable_id:
            return False
        with self._lock:
            if (
                not self.turns._runtime_continuation_accepting
                or stable_id in self._runtime_continuations_inflight
            ):
                return False
            self._runtime_continuations_inflight.add(stable_id)
        try:
            return self._dispatch_runtime_shell_continuation_owned(stable_id)
        finally:
            with self._lock:
                self._runtime_continuations_inflight.discard(stable_id)
                self._runtime_continuation_condition.notify_all()

    def _dispatch_runtime_shell_continuation_owned(self, shell_session_id: str) -> bool:
        """Dispatch one continuation after its app-lifecycle ownership is reserved."""

        with self._runtime_continuation_condition:
            pending = self._runtime_run_ledger._latest_shell_continuation_locked(shell_session_id)
            if pending is None or pending.get("shellContinuationState") != "pending":
                return False
            session_id = str(pending.get("sessionId") or "")
            while self._runtime_session_state.session_busy(session_id):
                if not self.turns._runtime_continuation_accepting:
                    return False
                self._runtime_continuation_condition.wait()
            if not self.turns._runtime_continuation_accepting:
                return False
            claimed = self._runtime_run_ledger.claim_shell_continuation(shell_session_id)
        if claimed is None:
            return False
        event = {
            **ensure_dict(claimed.get("terminalEvent")),
            "taskSeed": ensure_dict(claimed.get("taskSeed")),
        }
        try:
            continuation = self.resume_runtime_task_after_shell(event)
            if continuation is None:
                raise AgentGatewayError(
                    "The durable Shell continuation could not be reconstructed.",
                    status_code=409,
                )
            self.turns._runtime_turn_completed(continuation)
        except Exception as exc:  # noqa: BLE001 - never replay a claimed external action.
            try:
                interrupted = self._runtime_run_ledger.interrupt_shell_continuation(
                    shell_session_id,
                    reason=f"dispatch_failed:{type(exc).__name__}",
                )
                if interrupted:
                    self.record_interrupted_runtime_task(
                        task_seed=ensure_dict(claimed.get("taskSeed")),
                        continuation_source="shell_process_finished",
                        owned_id=shell_session_id,
                        summary=(
                            "The background Shell continuation was interrupted after dispatch began. "
                            "The command result may already exist; inspect it before retrying."
                        ),
                    )
            finally:
                self.audit.append(
                    {
                        "event": "runtime_shell_task_continuation_failed",
                        "shellSessionId": str(shell_session_id or "")[:100],
                        "status": "interrupted",
                        "failureClass": type(exc).__name__,
                    }
                )
            return False
        try:
            return self._runtime_run_ledger.deliver_shell_continuation(shell_session_id)
        except Exception as exc:  # noqa: BLE001 - dispatch already ran; restart must not replay it.
            self.audit.append(
                {
                    "event": "runtime_shell_task_continuation_delivery_record_failed",
                    "shellSessionId": str(shell_session_id or "")[:100],
                    "status": "dispatching",
                    "failureClass": type(exc).__name__,
                }
            )
            return False

    @staticmethod
    def _prepare_subagent_parent_result(event: dict[str, Any]) -> dict[str, Any] | None:
        prepared = prepare_sub_agent_task_continuation(ensure_dict(event.get("taskSeed")), event)
        if prepared is None:
            return None
        task_id = str(event.get("subAgentTaskId") or "").strip()
        continuation = ensure_dict(prepared.get("taskContinuation"))
        result = ensure_dict(event.get("result"))
        result_summary = result.get("summaryText") or result.get("summary") or event.get("summary")
        if isinstance(result_summary, dict):
            result_summary = json.dumps(result_summary, ensure_ascii=False, sort_keys=True, default=str)
        continuation["plannerObservation"] = {
            "tool": str(ensure_dict(event.get("taskSeed")).get("requestedTool") or "vrcforge_delegate_subagent"),
            "kind": "skill",
            "status": str(event.get("status") or ""),
            "result": {
                "taskId": task_id,
                "status": str(event.get("status") or ""),
                "summary": summarize_text(str(event.get("summary") or ""), 1000),
                "resultSummary": summarize_text(str(result_summary or ""), 1600),
            },
            "outcome": ensure_dict(ensure_dict(continuation.get("completion")).get("outcome")),
        }
        if isinstance(event.get("canResume"), bool):
            continuation["plannerObservation"]["result"]["canResume"] = event["canResume"]
        planner_evidence = result.get("plannerEvidence")
        if isinstance(planner_evidence, dict):
            continuation["plannerObservation"]["result"]["plannerEvidence"] = planner_evidence
        if event.get("status") == "paused":
            continuation["plannerObservation"]["result"].update({
                "reason": summarize_text(str(event.get("reason") or result.get("reason") or ""), 80),
                "resumable": result.get("resumable") is True,
                "remainingTask": summarize_text(str(result.get("remainingTask") or ""), 600),
            })
        elif event.get("status") in {"failed", "interrupted"}:
            error = event.get("error") or result.get("error")
            error_code = event.get("errorCode") or result.get("errorCode")
            if isinstance(error, str) and error:
                continuation["plannerObservation"]["result"]["error"] = summarize_text(error, 600)
            if isinstance(error_code, str) and error_code:
                continuation["plannerObservation"]["result"]["errorCode"] = error_code
        final_report = result.get("finalReport")
        if isinstance(final_report, str) and final_report.strip():
            continuation["_subAgentFinalReport"] = final_report
        return prepared

    def resume_runtime_task_after_sub_agent(
        self,
        event: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """Resume the original task once with all of its dispatched child receipts."""

        event = ensure_dict(event)
        task_id = str(event.get("subAgentTaskId") or "").strip()
        if not task_id:
            return None
        batch = event.get("batchResults")
        if isinstance(batch, list):
            prepared_members = [self._prepare_subagent_parent_result(member) for member in batch]
            if not prepared_members or any(member is None for member in prepared_members):
                return None
            prepared = prepared_members[-1]
            continuation = ensure_dict(prepared.get("taskContinuation"))
            continuation["_subAgentBatch"] = [
                ensure_dict(member.get("taskContinuation")) for member in prepared_members[:-1]
            ]
            repair_legacy_subagent_batch_identities([*continuation["_subAgentBatch"], continuation])
            # A child cancelled on its own is independent evidence. If the
            # parent already consumed Stop while launching children, recover
            # that disposition from its original durable turn.
            continuation["terminalPlan"] = None
            context = continuation["context"]
            parent_turn_id = context.get("usageParentTurnId") or context["turnId"]
            parent_session_id = context.get("sessionId")
            parent_client_turn_id = context.get("clientTurnId")
            stopped = self._runtime_run_ledger.read_events(
                limit=1, contains=parent_turn_id,
                session_id=parent_session_id or "",
                client_turn_id=parent_client_turn_id or "",
                predicate=lambda row: (
                    row.get("turnId") == parent_turn_id
                    and (parent_session_id or row.get("sessionId") == parent_session_id)
                    and (parent_client_turn_id or row.get("clientTurnId") == parent_client_turn_id)
                    and (row.get("event") == "runtime_turn_cancel_requested"
                         or (row.get("event") == "runtime_turn_completed" and row.get("status") == "cancelled"))
                ),
            )
            if stopped:
                continuation["_parentStopReason"] = stopped[0].get("cancellationReason") or "user_stop"
        else:
            prepared = self._prepare_subagent_parent_result(event)
            if prepared is None:
                return None
            continuation = ensure_dict(prepared.get("taskContinuation"))
        completion_key = f"subagent:{task_id}"
        with self._lock:
            if completion_key in self._runtime_shell_completion_ids:
                return None
            self._runtime_shell_completion_ids.add(completion_key)
            self._runtime_shell_completion_order.append(completion_key)
            while len(self._runtime_shell_completion_order) > 512:
                expired = self._runtime_shell_completion_order.pop(0)
                self._runtime_shell_completion_ids.discard(expired)
        params = ensure_dict(prepared.get("params"))
        self.signal_background_activity("sub_agent_task_continuation")
        agent_name = str(prepared.get("agentName") or "desktop-agent")
        try:
            with self.turns.runtime_planner.turn_scope.bind_runtime_model(params) as metadata:
                with self._desktop.runtime_turn_context(params):
                    return self.turns.execute(
                        params,
                        agent_name=agent_name,
                        task_continuation=continuation,
                        continuation_shutdown_guard=True,
                    )
        except DesktopActionBrokerError as exc:
            raise AgentGatewayError(str(exc), status_code=exc.status_code) from exc


    def runtime_session_idle_guard(self, session_id: str, timeout_seconds: float | None = None):
        return session_admission.runtime_session_idle_guard(
            self._runtime_continuation_condition, self._runtime_session_state.session_busy,
            session_id, timeout_seconds,
        )

    def wait_runtime_session_idle(self, session_id: str, *, cancelled: Callable[[], bool] | None = None) -> bool:
        return session_admission.wait_runtime_session_idle(
            self._runtime_continuation_condition, self._runtime_session_state.session_busy,
            lambda: self.turns._runtime_continuation_accepting, session_id, cancelled=cancelled,
        )


    def get_runtime_session(self, session_id: str, *, client_turn_id: str = "") -> dict[str, Any]:
        return session_runs.get_runtime_session(
            session_id, client_turn_id=client_turn_id, read_session=self._runtime_session_state.get_session,
            read_final_response=self._runtime_session_state.final_response, ledger=self._runtime_run_ledger,
        )


    def _tool_params_audit(self, tool_name: str, params: dict[str, Any]) -> dict[str, Any]:
        if tool_name in MEMORY_TOOL_NAMES:
            return {"memoryId": str(params.get("memoryId") or "")[:200], "textLength": len(str(params.get("text") or ""))}
        if tool_name in SUB_AGENT_TASK_TOOLS:
            params = {key: value for key, value in params.items() if key != "_runtimeTaskLinkAuthority"}
        if tool_name != "vrcforge_agent_desktop_action":
            return summarize_params(params)
        return desktop_actions.desktop_tool_params_audit(params)


    def _current_requirement_graph(self, session_id: str, project_root: str) -> dict[str, Any] | None:
        if not session_id:
            return None

        def native_graph() -> dict[str, Any] | None:
            binding = self.turns._scoped_history_binding(session_id, project_root)
            return self.runtime_sessions.native_handoff_graph(session_id, binding=binding) if binding else None

        scope = self._runtime_skill_scope.get()
        if scope is not None:
            if bool(project_root) != bool(scope.project_root):
                raise AgentGatewayError("Requirement graph does not belong to this project.", status_code=404)
            require_agent_item_scope(
                {"sessionId": scope.session_id, "projectRoot": scope.project_root},
                {"sessionId": session_id, "projectRoot": project_root},
                label="Requirement graph",
            )
            return native_graph() or self._runtime_legacy_progress_graph.get()
        with self.turns.runtime_planner.turn_scope.bind({"sessionId": session_id, "projectRoot": project_root}):
            return native_graph()
