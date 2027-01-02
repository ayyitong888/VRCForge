from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Mapping, Protocol, Sequence

from backend.tools import schemas
from backend.unity.transaction_contract import NAME as TRANSACTION

from desktop_worker import DesktopActionBrokerError
from external_tool_result_contract import build_external_tool_error
from mcp_tool_descriptor import execution_target_recovery
from tool_effect import ToolEffect, declared_tool_effect


ToolHandler = Callable[[dict[str, Any]], Any]
RiskLevelResolver = Callable[[dict[str, Any]], str]
ManualApprovalResolver = Callable[[dict[str, Any], Any], str]
CheckpointPrepareHandler = Callable[[Path, dict[str, Any]], dict[str, Any]]
CompletionVerificationPrepareHandler = Callable[[dict[str, Any]], dict[str, Any]]
CompletionVerificationFinalizeHandler = Callable[
    [dict[str, Any], dict[str, Any], Any],
    Any,
]
WriteRequestPreparer = Callable[
    [dict[str, Any], Any],
    tuple[dict[str, Any], Any],
]
ApprovedUnityExecutionPlanBuilder = Callable[
    [dict[str, Any]],
    Sequence[tuple[str, dict[str, Any]]],
]
PreWriteCheckpointPolicy = bool | Callable[[Mapping[str, Any]], bool]


@dataclass(frozen=True)
class PreparedWritePreview:
    """Only a registered request preparer can produce a completed dry run."""
    result: dict[str, Any]

    def receipt(self) -> dict[str, Any]:
        return {
            "ok": True, "status": "done", "summary": "Preview generated. No write was sent.",
            "nonWrite": True, "persistent": False, "changed": False, "requestSent": False,
            "toolRoutingStarted": False, "mutationStarted": False, "committed": False,
            "commitState": "not_started", "result": self.result,
        }


def before_write_facts(exc: BaseException | None) -> dict[str, Any]:
    """Supply pre-dispatch facts only when no execution receipt would be overwritten."""
    facts = getattr(exc, "external_error", None) or {}
    details = facts.get("details") or {}
    if getattr(exc, "commit_state", ""):
        return {"commit_state": exc.commit_state}
    if (
        getattr(exc, "raw_result", None) or facts.get("rawResult")
        or facts.get("toolRoutingStarted") is True or facts.get("requestSent") is True
        or details.get("requestSent") is True
        or facts.get("mutationStarted") is not None or facts.get("committed") is not None
        or facts.get("checkpointId") or facts.get("recoveryId")
    ):
        return {}
    return {
        "tool_routing_started": False, "mutation_started": False, "committed": False,
        "commit_state": "not_started", "checkpoint_recovery_required": False,
        "temporary_cleanup_required": False,
    }


class AgentGatewayError(RuntimeError):
    def __init__(
        self,
        message: str,
        status_code: int = 400,
        *,
        cause_code: str = "agent_gateway_rejected",
        failure_layer: str = "unknown",
        failure_phase: str = "",
        operation_kind: str = "unknown",
        tool: str = "",
        tool_routing_started: bool | None = None,
        mutation_started: bool | None = None,
        committed: bool | None = None,
        commit_state: str = "",
        retryable: bool = False,
        details: Mapping[str, Any] | None = None,
        status: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.cause_code = cause_code
        self.failure_layer = failure_layer
        self.failure_phase = failure_phase
        self.retryable = retryable
        self.commit_state = commit_state
        self.external_error = build_external_tool_error(
            error=message,
            error_code=cause_code,
            failure_layer=failure_layer,
            failure_phase=failure_phase,
            operation_kind=operation_kind,
            tool=tool,
            tool_routing_started=tool_routing_started,
            mutation_started=mutation_started,
            committed=committed,
            commit_state=commit_state,
            retryable=retryable,
            checkpoint_recovery_required=(False if mutation_started is False else None),
            temporary_cleanup_required=(False if mutation_started is False else None),
            details=details,
        )
        if status is not None:
            self.external_error["status"] = status


def _gateway_tool_admission_error(
    tool: str, message: str, *, status_code: int, cause_code: str, failure_phase: str,
) -> AgentGatewayError:
    return AgentGatewayError(
        message, status_code=status_code, cause_code=cause_code,
        failure_layer="gateway_validation", failure_phase=failure_phase,
        operation_kind="tool", tool=tool,
        tool_routing_started=False, mutation_started=False, committed=False,
    )


def _execution_target_tool_rejection(
    error: AgentGatewayError, tool: str, arguments: Mapping[str, Any],
) -> dict[str, Any] | None:
    guidance = execution_target_recovery(error.external_error, tool, arguments, write=False)
    if not guidance:
        return None
    return {
        "ok": False,
        "status": "failed",
        "error": str(error),
        "errorCode": error.cause_code,
        "errorDetails": {**error.external_error, **guidance},
        **guidance,
    }


class AgentDesktopGatewayError(AgentGatewayError, DesktopActionBrokerError):
    """Desktop boundary error understood by both Gateway and worker callers."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        AgentGatewayError.__init__(self, message, status_code)


@dataclass
class AgentTool:
    name: str
    description: str
    category: str
    handler: ToolHandler
    write: bool | None = None
    advanced: bool = False
    requires_user_activation: bool = False
    polling: bool = False
    progress_diagnostic_fields: tuple[str, ...] = ()
    await_observation: Callable[[Callable, Callable], tuple[dict[str, Any], bool]] | None = None
    effect: ToolEffect | str | None = None
    capabilities: tuple[str, ...] = ()
    preview_for: str = ""
    after_poll: Callable[[str, dict[str, Any], Any], None] | None = field(default=None, repr=False, compare=False)
    batch_independent: bool = False

    def invoke(self, arguments: dict[str, Any]) -> Any:
        result = self.handler(arguments)
        if self.after_poll is not None:
            self.after_poll(self.name, arguments, result)
        return result

    def __post_init__(self) -> None:
        self.effect = declared_tool_effect(self.effect, self.write)
        if self.write is None:
            self.write = self.effective_effect is ToolEffect.WRITE
        self.capabilities = tuple(
            dict.fromkeys(str(item).strip() for item in self.capabilities if str(item).strip())
        )

    @property
    def effective_effect(self) -> ToolEffect:
        return self.effect or ToolEffect.WRITE


@dataclass
class AgentWriteHandler:
    name: str
    description: str
    risk_level: str
    handler: ToolHandler
    advanced: bool = False
    risk_level_resolver: RiskLevelResolver | None = None
    request_preparer: WriteRequestPreparer | None = None
    manual_approval_resolver: ManualApprovalResolver | None = None
    checkpoint_prepare_handler: CheckpointPrepareHandler | None = None
    verification_profile: str = ""
    verification_prepare_handler: CompletionVerificationPrepareHandler | None = None
    verification_finalize_handler: CompletionVerificationFinalizeHandler | None = None
    fresh_readback_required: bool = False
    requires_approved_execution_context: bool = False
    approved_execution_plan_builder: ApprovedUnityExecutionPlanBuilder | None = None
    # A category may be remembered only when the handler opts in.  This keeps
    # future approval rules narrowly tied to an explicitly reviewed tool.
    approval_category: str = ""
    allow_future_category: bool = False
    external_mcp_capability: str = ""
    # The host declares an exact Core operation only when the entire write is
    # undoable in the open scene and does not save any project files.
    unity_undo_tool: str = ""
    pre_write_checkpoint_required: PreWriteCheckpointPolicy = True
    closed_project_archive_check: Callable[[Path], bool] | None = None
    effect_declared: bool = True
    # A member must describe its exact effects and verify the actual result.
    batch_member: Callable | None = None
    batch_verify: Callable | None = None
    batch_rebind: Callable | None = None
    batch_effects: Callable | None = None
    batch_boundary: str = ""
    batch_independent: bool = False
    await_observation: Callable | None = None

    @property
    def shared_batch_boundary(self) -> str:
        if self.batch_boundary or self.batch_member and self.batch_verify:
            return self.batch_boundary
        return "No bounded preview, readback and durable recovery contract. Use a separate top-level call."


EXPOSURE_LAYER_PLANNING = "planning"
EXPOSURE_LAYER_EXECUTION = "execution"
WRAPPER_ONLY_WRITE_TARGETS = {
    "vrcforge_avatar_encryption_addon_apply",
    "vrcforge_avatar_encryption_addon_remove",
    "vrcforge_configure_optimizer_component",
    "vrcforge_install_vpm_package",
    "vrcforge_repair_project_chat_store",
    "vrcforge_shell_execute",
    "vrcforge_apply_unity_desktop_input",
}


def normalize_exposure_layer(value: Any) -> str:
    layer = str(value or EXPOSURE_LAYER_PLANNING).strip().lower()
    if layer not in {EXPOSURE_LAYER_PLANNING, EXPOSURE_LAYER_EXECUTION}:
        raise AgentGatewayError("exposureLayer must be planning or execution.", status_code=400)
    return layer


@dataclass(frozen=True, slots=True)
class PlannerTool:
    name: str
    description: str
    category: str
    runtime_name: str = ""
    capabilities: tuple[str, ...] = ()
    write: bool | None = None
    advanced: bool = False
    requires_user_activation: bool = False
    block: str = "core"
    input_contract: tuple[str, ...] = ()
    input_schema: Mapping[str, object] = field(default_factory=dict)
    effect: ToolEffect | str | None = None
    server_id: str = ""
    original_name: str = ""
    preview_for: str = ""
    preview_parameter: str = ""
    mode_targets: tuple[PlannerTool, ...] = ()
    batch_boundary: str = "No registered shared recovery contract. Use a separate top-level call."
    batch_independent: bool = False

    def __post_init__(self) -> None:
        effect = declared_tool_effect(self.effect, self.write)
        object.__setattr__(self, "effect", effect)
        if self.write is None:
            object.__setattr__(self, "write", self.effective_effect is ToolEffect.WRITE)
        runtime_name = str(self.runtime_name or self.name).strip()
        capabilities = tuple(
            dict.fromkeys(str(item).strip() for item in self.capabilities if str(item).strip())
        )
        contract = tuple(self.input_contract or schemas.planner_tool_input_contract(runtime_name))
        schema = self.input_schema or schemas._contract_shallow_schema(contract)
        if runtime_name.startswith("mcp__") and schema.get("type") == "object" and "properties" not in schema:
            # MCP permits no-argument schemas that omit properties.
            schema = {**schema, "properties": {}}
        schema = schemas.bounded_planner_tool_schema(schema)
        object.__setattr__(self, "runtime_name", runtime_name)
        object.__setattr__(self, "block", str(self.block or "core").strip() or "core")
        object.__setattr__(self, "capabilities", capabilities)
        object.__setattr__(self, "input_contract", contract)
        object.__setattr__(self, "input_schema", MappingProxyType(schema))

    @property
    def batch_mode(self) -> str:
        """Describe the writer's registered recovery boundary, without granting authority."""
        if self.runtime_name == TRANSACTION:
            return "transaction_only"
        if not self.batch_boundary:
            return "group"
        return "independent" if self.batch_independent else "separate_only"

    @property
    def effective_effect(self) -> ToolEffect:
        return self.effect or ToolEffect.WRITE


def resolve_catalog_tool(tools: tuple[PlannerTool, ...] | list[PlannerTool], name: str) -> PlannerTool | None:
    """Resolve only explicit typed names within the caller's existing catalogue."""
    exact = next((tool for tool in tools if tool.name == name), None)
    if exact is not None:
        return exact
    aliases = {tool.name: tool for tool in tools if tool.runtime_name == name}
    if not aliases:
        aliases = {tool.name: tool for tool in tools for target in tool.mode_targets
                   if name in (target.name, target.runtime_name)}
    # One implementation may have distinct capability projections (e.g. Shell).
    # An ambiguous runtime name must never pick one of those capabilities.
    return next(iter(aliases.values())) if len(aliases) == 1 else None


@dataclass(frozen=True, slots=True)
class PlannerSkill:
    name: str
    title: str = ""
    source: str = ""
    distribution: str = ""
    skill_type: str = ""
    category: str = ""
    description: str = ""
    when_to_use: str = ""
    enabled: bool = True
    available: bool = True
    disable_model_invocation: bool = False
    instruction_only: bool = False


@dataclass(frozen=True, slots=True)
class PlannerCatalogSnapshot:
    visible_tools: tuple[PlannerTool, ...] = ()
    routable_tools: tuple[PlannerTool, ...] = ()
    skills: tuple[PlannerSkill, ...] = ()
    computer_use_model_invocable: bool = False


class PlannerCatalogPort(Protocol):
    """Read visible prompt tools plus the full deterministic routing inventory."""
    def read(
        self,
        exposure_layer: str,
        *,
        project_context_active: bool = True,
    ) -> PlannerCatalogSnapshot: ...


RUNTIME_BLOCKED_SKILLS = {
    "vrcforge_agent_message",
    "vrcforge_execute_shell",
    "vrcforge_execute_approved_shell",
    "vrcforge_request_apply",
    "vrcforge_apply_approved",
    "vrcforge_restore_last_backup",
}
