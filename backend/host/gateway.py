"""Construct the Gateway and bind its app-lifetime owners."""

from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext
import contextvars
from functools import partial
from pathlib import Path
import threading
from typing import Any, Callable, Mapping, Sequence

import agent_command_safety as command_safety
from agent_memory_store import AgentMemoryStore
from agent_memory_tools import MEMORY_WRITE_TOOLS
from agent_native_history_store import NativeHistoryStore
from agent_question_service import (
    AgentQuestionPersistence,
    AgentQuestionPersistencePorts,
    AgentQuestionScopePorts,
    AgentQuestionService,
    GoalQuestionResolutionPort,
    RuntimeQuestionResolutionPort,
)
from agent_runtime_native_turn import NativeRuntimeTurn
from agent_runtime_session_state import AgentRuntimeSessionState, AgentRuntimeSessionStatePorts
from agent_runtime_skill_executor import AgentRuntimeSkillExecutor, AgentRuntimeSkillExecutorPorts
from agent_scan_result_store import ScanResultStore
from agent_shell_service import (
    AgentShellPorts,
    AgentShellService,
    ShellApprovalPorts,
    ShellProcessPorts,
)
from agent_task_loop import AgentTaskLoop
from agent_tool_result_reader import TOOL_NAME as RESULT_READER_TOOL, read_tool_result
from atomic_file_replace import rotate_jsonl_if_large
from backend.agent import visual_review
from backend.agent.cancellation import TurnCancellation
from backend.agent.continuations import RuntimeContinuations
from backend.agent.events import QuestionUpdates
from backend.agent.planner import RuntimePlannerService
from backend.agent.steering import RuntimeSteering
from backend.agent.tool_actions import invoke_runtime_tool
from backend.agent.turn_scope import TurnScope
from backend.agent.turns import TurnEngine
from backend.application.external_agent import ExternalAgentTools, RegisteredToolCalls
from backend.application.external_project_scope import ExternalProjectScope
from backend.application.external_tool_reads import ExternalToolReader
from backend.application.memory import MemoryAccess
from backend.application.progress import ProgressWrites
from backend.application.registry import RegistryProjection
from backend.approval.audit import AuditService
from backend.approval.checkpoints import is_unity_project_root
from backend.approval.settings import AdvancedSettings
from backend.common.atomic_io import flush_and_fsync
from backend.common.records import EventJournal
from backend.common.redaction import (
    redact_background_goal_persistence,
    redact_runtime_tool_result,
    redact_sensitive,
    summarize_params,
)
from backend.common.state_lock import local_state_write_guard
from backend.common.values import ensure_string_list, summarize_text, utc_now_iso
from backend.context import assembly as context_assembly
from backend.context import knowledge, observations as planner_observations
from backend.desktop import images as desktop_images, shell as desktop_shell
from backend.desktop.agent_shell_process_supervisor import ShellSessionPorts
from backend.external.auth import authenticate
from backend.external.config import (
    ExternalConfigStore,
    normalize_execution_mode,
    normalize_project_category_allow_rules,
    roslyn_available,
)
from backend.external.gateway_catalog import ExternalMcpGatewayCatalog
from backend.external.resources import ExternalResources
from backend.host.registry import GatewayRegistry
from backend.memory.evidence import validated_memory_evidence_for_applied_write
from backend.memory.instructions import (
    UserInstructions,
    inject_user_constraints,
    with_user_constraints,
)
from backend.memory.store import AcceptedMemory
from backend.providers.vision import run_vision_analysis
from backend.reflection import scheduler as review_scheduler
from backend.sessions.queue import AgentRuntimeFollowupQueue, FollowupQueuePorts
from backend.sessions.runs import AgentRuntimeRunLedger, AgentRuntimeRunLedgerPorts
from backend.sessions.turn_history import cited_observations
from backend.skills import catalog as skill_catalog
from backend.tasks.goal_recovery import GoalRecoveryPorts
from backend.tasks.goals import (
    AgentGoalService,
    GoalApprovalStatePorts,
    GoalEventPorts,
    GoalStorePorts,
    scoped_goal_requirement_gaps,
)
from backend.tasks.progress import AgentProgressDomain
from backend.tools import contracts as tool_contracts
from backend.tools.audit import tool_params_audit
from backend.tools.mcp_client.manager import McpClients
from backend.tools.mcp_client.runtime import McpAgentTools
from backend.tools.contracts import (
    EXPOSURE_LAYER_EXECUTION,
    AgentDesktopGatewayError,
    AgentGatewayError,
)
from backend.tools.dispatch import ToolDispatch, reject_invalid_tool_arguments
from backend.tools.results import ToolResults
from backend.tools.schemas import validate_planner_tool_arguments
from backend.workspace.guard import WorkspaceGuard
from channel_project_selection import register_channel_project_selection
from desktop_computer_use_service import DesktopComputerUsePorts, DesktopComputerUseService
from external_mcp_approval import ExternalMcpApproval
from external_mcp_knowledge import ExternalKnowledge
from mcp_prompt_registry import McpPromptRegistry
from mcp_resource_registry import McpResourceRegistry
from unity_mcp_core_client import list_connected_project_roots


RUNTIME_DIRECT_SKILL_CATEGORIES = {"read/debug", "plan/preview", "runtime/observation", "mcp"}


class AgentGateway(ExternalMcpApproval, GatewayRegistry):
    """Compose process-lifetime services over a single shared gateway state lock."""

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
        self._audit_append_lock = threading.Lock()
        self.audit = AuditService(
            lock=self._audit_append_lock,
            path=audit_dir / "approvals.jsonl",
            rotate=rotate_jsonl_if_large,
        )
        self.public_base_url = public_base_url.rstrip("/")
        self._project_selection_request = project_selection_request
        GatewayRegistry.__init__(self, threading.RLock())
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
        self._runtime_continuation_condition = threading.Condition(self._lock)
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
                cancelled_turns=lambda session_id: self._runtime_run_ledger.cancelled_turns(session_id),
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
                log_path=partial(self.audit.data_path, "runtime-runs.jsonl"),
                ledger_lock=threading.RLock(),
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
            partial(self.audit.data_path, "agent-memory.jsonl"),
            partial(self.audit.data_path, "memory-review", "accepted-audit.jsonl"),
            lock=self._lock,
        ))
        self.memory_access = MemoryAccess(self.memory)
        self.instructions = UserInstructions(self.external_config.user_instructions_path)
        self.goal = AgentGoalService(
            GoalStorePorts(
                log_path=partial(self.audit.data_path, "agent-goals.jsonl"),
                result_dir=partial(self.audit.data_path, "agent-goal-results"),
                run_dir=partial(self.audit.data_path, "agent-goal-runs"),
                append_event=self.journal.append,
                read_events=partial(self.journal.read, limit=0),
                shared_state_lock=self._lock,
                normalize_path=command_safety.normalize_filesystem_path,
                tool_effect=self.tool_effect,
                recovery=GoalRecoveryPorts(
                    run_events=self._runtime_run_ledger.read_events,
                    read_turn=self._runtime_run_ledger.read_chat_turn,
                    questions=lambda delivery_id, question_id: self.questions.goal_questions(delivery_id, question_id),
                ),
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
                    log_path=partial(self.audit.data_path, "agent-questions.jsonl"),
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
        self.settings = AdvancedSettings(self.external_config, self._lock, self.audit.append)
        # User-authored Skill CRUD and Doctor quarantine operate on the same
        # directory tree.  Keep that domain separate from the broad gateway
        # state lock so a repair cannot act on a stale manifest snapshot.
        user_skill_lock = threading.RLock()
        # Checkpoint archives, their JSONL projection, and storage relocation
        # form one consistency domain. Creation calls pruning recursively, so
        # this must be re-entrant.
        self._checkpoint_storage_lock = threading.RLock()
        self.local_state_write_guard = partial(local_state_write_guard, self._checkpoint_storage_lock)
        self.mcp_clients = McpClients(config_path.parent / "mcp-client.json", self.local_state_write_guard)
        mcp_tools = McpAgentTools(self.mcp_clients, self._tools.get, self._runtime_session_state.stream_context,
                                  self._runtime_session_state.cancel_requested, registry)
        # The host replaces this with the writer lock for project chat
        # transcripts. Checkpoint operations always acquire storage first and
        # this lock second; chat writers must never enter checkpoint storage
        # while holding their writer lock.
        project_chat_checkpoint_lock = threading.RLock()
        # 当用户把检查点存档目录迁出 C 盘后，这里缓存覆盖后的绝对路径，
        # 让 checkpoint_store_dir 走新位置；为空时回落到 audit_dir 下默认目录。
        from backend.approval import recovery as checkpoint

        self.checkpoint_recovery = checkpoint.AgentCheckpointRecoveryService(
            checkpoint.CheckpointRecoveryPorts(
                state=checkpoint.CheckpointRecoveryState(
                    checkpoint_storage_lock=self._checkpoint_storage_lock,
                    skill_package_write_lock=self._skill_package_write_lock,
                    apply_recovery_ledger_lock=threading.Lock(),
                ),
                approval=checkpoint.CheckpointApprovalRecoveryPorts(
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
                checkpoint_log_path=partial(self.audit.data_path, "checkpoints.jsonl"),
                adjustment_checkpoint_log_path=partial(self.audit.data_path, "adjustment-checkpoints.json"),
                apply_recovery_log_path=partial(self.audit.data_path, "apply-recoveries.jsonl"),
                read_observations=partial(cited_observations, self._runtime_run_ledger, self._runtime_session_state),
                checkpoint_store_dir=lambda: self.external_config.checkpoint_store_override or self.audit_dir / "checkpoint-archives",
                default_checkpoint_store_dir=partial(self.audit.data_path, "checkpoint-archives"),
                audit_dir=self.audit.data_path,
                user_constraints_path=lambda: self.instructions.path,
                skills=checkpoint.CheckpointSkillsPort(
                    write_lock=user_skill_lock,
                    user_skills_dir=lambda: self.skills.user_skills_dir,
                ),
                ensure_config=self.external_config.ensure_config,
                edit_config=self.external_config.edit_config,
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

        self.external_project_scope = ExternalProjectScope(
            self.workspace_guard, self.checkpoint_recovery._load_checkpoint, self._write_handlers.__contains__,
        )
        reject_invalid_arguments = partial(reject_invalid_tool_arguments, validate=validate_planner_tool_arguments)
        dispatch = ToolDispatch(
            config=self.external_config, find_tool=self._tools.get, tool_available=self.external_catalog.tool_available,
            write_input_schema=self.external_catalog.write_input_schema, guard_project_scope=self.external_project_scope.bind,
            reject_invalid_arguments=reject_invalid_arguments,
            params_audit=tool_params_audit, instructions=self.instructions, resources=self.resources,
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
                    settle_archive_checkpoint=self.checkpoint_recovery.settle_archive_checkpoint,
                    release_checkpoint=self.checkpoint_recovery.release_checkpoint,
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
                retire_external_confirmations=self._retire_external_mcp_confirmations_locked,
                skills=ApprovalSkillsPort(write_lock=user_skill_lock),
                shell_manual_approval_reason=lambda classification: self.shell.manual_approval_reason(classification),
                shell_execute_payload=lambda params, **lifecycle: shell_tools.execute_approved_process(params, **lifecycle),
                runtime_cancel_requested=self._runtime_session_state.cancel_requested,
                runtime_scene_save_deferred=self.progress.scene_save_deferred,
                runtime_turn_context=self._runtime_session_state.stream_context,
                runtime_steer_pending=self._runtime_session_state.steer_pending,
                owns_native_turn=self._runtime_session_state.owns_native_turn,
                normalize_project_category_allow_rules=normalize_project_category_allow_rules,
                signal_background_activity=self.signal_background_activity,
                tool_params_audit=tool_params_audit,
                validated_memory_evidence_for_applied_write=validated_memory_evidence_for_applied_write,
                with_user_constraints=with_user_constraints,
                write_handler_visible=self.external_catalog.write_handler_available,
                mcp_tools=mcp_tools,
                append_audit=self.audit.append,
                authenticate=partial(authenticate, self.external_config),
                call_tool=partial(self.tool_calls.call_tool, require_external_gateway=False),
                ensure_config=self.external_config.ensure_config,
                read_user_constraints=self.instructions.read,
                roslyn_available=roslyn_available,
                save_config=self.external_config.save_config,
                resource_context_for_approval=self.resources.approved_resource_context,
                invalidate_scan_results=self.tool_results.invalidate_scan_results,
                complete_scan_mutation=self.tool_results.complete_scan_mutation,
                freeze_native_history=self._runtime_session_state.freeze_native_conversation,
                native_result_observation=lambda step: planner_observations.native_result_observation(context_assembly.complete_model_information, None, step),
                transaction_step_allowed=self._transaction_step_allowed,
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

        # The service owns every child process for the gateway lifetime. Its
        # authority is limited to the caller-supplied cwd, approval identity is
        # still owned by the approval transaction service, and Dashboard owns
        # start/shutdown for the app lifecycle.
        self.shell = AgentShellService(
            AgentShellPorts(
                approvals=ShellApprovalPorts(
                    find_pending_shell=self.approval_transactions.find_pending_shell_approval,
                    create=self.approval_transactions.create_shell_approval,
                    update_metadata=self.approval_transactions.update_shell_approval_metadata,
                    find=self.approval_transactions.find_shell_approval,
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
                default_workspace_root=desktop_shell.default_workspace_root,
                checkpoint_paths=lambda: self.checkpoint_recovery.protected_storage_paths,
                is_unity_project_root=is_unity_project_root,
                error_factory=lambda detail, status: AgentGatewayError(detail, status_code=status),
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
        )

        self._desktop = DesktopComputerUseService(
            audit_dir,
            desktop_capture_dir or audit_dir / "desktop-captures",
            DesktopComputerUsePorts(
                save_config=self.external_config.save_config,
                create_input_checkpoint=lambda action: self.approval_transactions.create_manual_project_checkpoint(
                    action, desktop_action_id=action["actionId"]),
                settle_input_checkpoint=self.checkpoint_recovery.settle_archive_checkpoint,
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

        self.registry_projection = RegistryProjection(
            self.external_catalog, self.external_config, self.approval_transactions._write_handler_rollback_policy,
        )

        self.skills = AgentSkillRegistryService(
            AgentSkillRegistryPorts(
                config_path=self.registry_projection.config_path,
                ensure_config=self.external_config.ensure_config,
                list_tools=self.registry_projection.skill_tools,
                list_write_handlers=self.registry_projection.skill_write_handlers,
                tool_visible=self.registry_projection.tool_visible,
                write_handler_visible=self.registry_projection.write_handler_visible,
                computer_use_model_invocable=self._desktop.computer_use_model_invocable,
                append_audit=self.audit.append,
                user_skill_lock=user_skill_lock,
                local_state_write_guard=self.local_state_write_guard,
            )
        )
        from external_installed_skill_registry import ExternalInstalledSkillRegistryService

        from backend.skills.catalog import installed_knowledge_index
        installed_skills = ExternalInstalledSkillRegistryService(self.skills)
        self.project_knowledge = partial(
            knowledge.project_knowledge, installed_skills.knowledge_sources,
            self.memory_access.preferences, self.memory.store.list_diagnostic_records,
            installed_catalog=self.skills.enabled_skill_versions,
        )
        self.external_knowledge = ExternalKnowledge(self.resources, self.project_knowledge, self.build_external_mcp_tools)
        external_reads = ExternalToolReader(
            self._tool_agent_context, self._tool_owner_context, self.workspace_guard,
            self.instructions, self.questions, self.approval_transactions, self.audit,
        )
        self.external_tools = ExternalAgentTools(
            config=self.external_config, external_catalog=self.external_catalog, resources=self.resources,
            external_knowledge=self.external_knowledge, workspace_guard=self.workspace_guard,
            approval_transactions=self.approval_transactions, runtime_session_state=self._runtime_session_state,
            audit=self.audit, find_tool=self._tools.get, find_write_handler=self._write_handlers.get,
            write_input_schema=self.external_catalog.write_input_schema, guard_project_scope=self.external_project_scope.bind,
            recorded_checkpoint_project=self.external_project_scope.recorded_checkpoint_project, reject_invalid_arguments=reject_invalid_arguments,
            call_read_tool=external_reads.execute, invalid_confirmation=self._invalid_external_mcp_confirmation,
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

        self._runtime_skill_executor = AgentRuntimeSkillExecutor(
            AgentRuntimeSkillExecutorPorts(
                ensure_config=self.external_config.ensure_config,
                tool_for_name=mcp_tools.find,
                package_write_lock=self._skill_package_write_lock,
                prepare_runtime_skill=self.skills.prepare_runtime_skill,
                package_audit_context=lambda skill: skill_catalog.runtime_skill_package_audit_context(
                    skill, user_skills_dir=self.skills.user_skills_dir,
                    package_store=self.instructions.path.parent / "skill-packages",
                ),
                computer_use_model_invocable=self._desktop.computer_use_model_invocable,
                tool_visible=partial(self.external_catalog.tool_available, external=False),
                tool_params_audit=tool_params_audit,
                read_user_constraints=self.instructions.read,
                inject_user_constraints=inject_user_constraints,
                append_audit=self.audit.append,
                redact=redact_sensitive,
                redact_runtime_result=redact_runtime_tool_result,
                summarize_params=summarize_params,
                ensure_string_list=ensure_string_list,
                build_runtime_skill_payload=skill_catalog.build_runtime_skill_payload,
                invoke_tool=partial(invoke_runtime_tool, self._tool_agent_context, self._tool_owner_context,
                                    project_context=registry.project_context if registry else nullcontext),
                pending_approval=lambda key: (self.approval_transactions.find_shell_approval(key) or {}).get("status") == "pending",
                blocked_skills=frozenset(tool_contracts.RUNTIME_BLOCKED_SKILLS),
                direct_categories=frozenset(RUNTIME_DIRECT_SKILL_CATEGORIES),
                direct_write_tools=frozenset({"vrcforge_shell_process", "vrcforge_agent_desktop_action"}) | MEMORY_WRITE_TOOLS,
                request_supervised_write=lambda name, arguments, agent_name: (
                    self.approval_transactions.create_apply_request(
                        {
                            "target_tool": name,
                            "arguments": arguments,
                            "agent_name": agent_name,
                        },
                        internal_runtime=True,
                    )
                ),
                current_skill_policy=lambda: (
                    loop.skill_policy_snapshot()
                    if (loop := self._runtime_skill_scope.get()) is not None
                    else {}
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
            progress=self.progress, settle_progress_delta=self.progress_writes.settle_delta,
            questions=self.questions,
            approval_transactions=self.approval_transactions,
            audit=self.audit,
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
            installed_knowledge_index=partial(installed_knowledge_index, installed_skills),
            _selection_recorded=self._selection_recorded,
            signal_background_activity=self.signal_background_activity,
            tool_for_name=mcp_tools.find,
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
                _runtime_run_ledger=self._runtime_run_ledger,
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

        self.continuations = RuntimeContinuations(
            turns=self.turns, _lock=self._lock, _runtime_continuation_condition=self._runtime_continuation_condition,
            _runtime_session_state=self._runtime_session_state, _runtime_run_ledger=self._runtime_run_ledger,
            _runtime_followup_queue=self._runtime_followup_queue, _desktop=self._desktop, questions=self.questions,
            question_updates=self.question_updates, progress=self.progress, goal=self.goal,
            approval_transactions=self.approval_transactions, audit=self.audit,
            signal_background_activity=self.signal_background_activity, _project_selection_request=project_selection_request,
        )

        self.shell.bind_session_finished(self.continuations.shell_session_finished)
        self.questions.bind_runtime_resolution(RuntimeQuestionResolutionPort(
            withdrawn_reviews=self.progress.withdrawn_reviews,
            review_captures=self.turns.review_captures,
            review_current=self.turns.review_current,
            frame_requests=partial(visual_review.frame_requests, self.runtime_runs),
            resolve=self.continuations._resume_runtime_task_after_question,
            interrupt=self.continuations.interrupt_question,
            settle_skip=partial(NativeRuntimeTurn.cancel_question, self._runtime_session_state, skipped=True),
            accept_visual=partial(self.progress_writes.accept_visual, goal=self.goal, questions=self.questions),
            reject_visual=partial(self.progress_writes.record_visual_rejection, questions=self.questions),
            scoped_todos=self.progress.scoped_todos,
            separate_user_message=True,
        ))

        self.register_tool(
            RESULT_READER_TOOL,
            "When to use: page retained data by resultRef and jsonPointer, look up an exact member with matchNameOrPath, read an exact archived messageId or a receipt by receiptId or executionId, or search this conversation by historyQuery and follow the match's nextRequest. Honor scope and freshness. Owned expired references return needs_rescan. When NOT to use: do not read another session/project, files, credentials, or rerun a mutation. Negative example: do not construct a messageId from a live task ID. Legacy Unity result references remain current_turn only.",
            "read/debug",
            lambda params: read_tool_result(params, sanitize=planner_observations.sanitize_planner_observation_text),
            write=False,
        )
        self.register_tool(
            "vrcforge_exit_skill",
            "When to use: end one audit or restriction. Give its exact name from skillPolicy.activeGuards and a reason. "
            "Other guards stay active. When NOT to use: switching knowledge Skills or interrupting pending approvals or jobs. "
            "Negative example: exiting cannot approve a write or prove completion.",
            "plan/preview", self.turns.scope._exit_runtime_skill,
            effect="session",
        )
        if self._project_selection_request is not None:
            register_channel_project_selection(self.register_tool, self.continuations.request_runtime_project_selection, self._project_selection_request)

    @property
    def audit_dir(self) -> Path:
        return self.audit.data_path()

    @property
    def desktop(self) -> DesktopComputerUseService:
        return self._desktop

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
        read_background_task: Callable[..., dict[str, Any]] | None = None,
        child_turn_sessions: Callable[[str, str, str], dict[str, str]] | None = None,
    ) -> None:
        """Bind the app-owned cooperative sub-agent cancellation port."""

        if not callable(active_parent_task_ids) or not callable(cancel_task):
            raise TypeError("sub-agent control callbacks must be callable")
        self.turns.cancellation._runtime_subagent_active_parent_task_ids = active_parent_task_ids
        self.turns.cancellation._runtime_subagent_cancel_task = cancel_task
        self.external_catalog.roles = role_catalog
        self.turns._worker_turn_settled = worker_turn_settled
        self.turns._runtime_subagent_parent_delivery_pending = parent_delivery_pending
        self.turns.read_background_task = read_background_task
        self.turns.child_turn_sessions = child_turn_sessions

    def bind_runtime_subagent_adoption(self, get_task: Callable[[str], dict[str, Any]]) -> None:
        self.turns._runtime_subagent_adopted_task = get_task

    @property
    def runtime_runs(self) -> AgentRuntimeRunLedger:
        return self._runtime_run_ledger

    @property
    def runtime_skills(self) -> AgentRuntimeSkillExecutor:
        return self._runtime_skill_executor

    def _transaction_step_allowed(self, name, session_id):
        from internal_tool_blocks import internal_tool_block_for_name

        planner = self.turns._runtime_planner
        if planner and not planner.catalog_view.allows(name):
            return False
        return not session_id or internal_tool_block_for_name(name, "unity") not in self.runtime_sessions.unloaded_tool_blocks(session_id)

    def bind_runtime_planner(self, planner: RuntimePlannerService) -> None:
        if not isinstance(planner, RuntimePlannerService):
            raise TypeError("runtime planner must be a RuntimePlannerService")
        if self.turns._runtime_planner is not None:
            raise RuntimeError("runtime planner is already bound")
        self.turns._runtime_planner = planner
        self.external_catalog.profile_scope = planner.tool_profile_scope
