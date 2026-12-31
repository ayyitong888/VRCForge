from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from backend.agent.shell_receipts import is_shell_process_observation, shell_stop_outcome
from backend.diagnostics.doctor import agent_read_receipt
from backend.skills.scope import tool_block_reason
from agent_tool_result_contract import normalize_agent_tool_result
from desktop_operations import (
    DESKTOP_REPLAY_SAFE_OPERATIONS,
    canonical_desktop_operation,
)
from desktop_worker import DesktopActionBrokerError
from tool_failure_guidance import search_error
from tool_effect import ToolEffect
from external_tool_result_contract import (
    build_external_tool_error,
    canonical_result_facts,
    external_exception_details,
    external_exception_raw_result,
    is_mcp_error_status,
    strip_deleted_status_fields,
)


def checkpoint_restore_absence_paths(continuation: dict[str, Any]) -> frozenset[str]:
    """Read the deleted paths from this turn's successful approved restore."""
    context = continuation.get("context") or {}
    execution = continuation.get("execution") or {}
    result = execution.get("result") or {}
    if (
        continuation.get("source") != "approval_finished"
        or context.get("tool") != "vrcforge_restore_checkpoint"
        or execution.get("status") not in {"applied", "done", "rolled_back"}
        or result.get("status") not in {"restored", "rolled_back"}
        or result.get("ok") is False
    ):
        return frozenset()
    return frozenset(result.get("deletedFiles") or ())


def _interpret_restore_asset_readback(
    result: Any, params: dict[str, Any], removed_paths: frozenset[str],
) -> Any:
    path = str(params.get("asset_path") or params.get("assetPath") or "").replace("\\", "/").strip()
    if (
        path in removed_paths
        and isinstance(result, dict)
        and result.get("ok") is False
        and result.get("code") == f"No asset found at '{path}'."
    ):
        # The installed Core reports an absent path using this exact error code.
        # The current restore receipt supplies the intent which makes it a verified read.
        return {"ok": True, "assetPath": path, "exists": False}
    return result


def _result_approval_id(result: Any) -> str:
    if not isinstance(result, dict):
        return ""
    direct = str(result.get("approvalId") or result.get("approval_id") or "").strip()
    if direct:
        return direct
    approval = result.get("approval")
    if isinstance(approval, dict):
        return str(approval.get("id") or "").strip()
    return ""


# Computer Use is exposed as a write-capable tool so interactive Unity input
# remains behind the execution boundary, but individual operations do not all
# have durable write semantics.  These operations only observe or affect the
# transient desktop session; feeding them to the write receipt contract would
# incorrectly turn a completed result into a pending readback obligation.
_DESKTOP_NON_DURABLE_OPERATIONS = frozenset({
    "launch_app",
    "focus_window",
    "move_pointer",
})


def _desktop_operations(params: Any, result: Any) -> tuple[str, ...]:
    source = params.get("params") if isinstance(params, dict) else None
    if not isinstance(source, dict):
        source = result.get("result") if isinstance(result, dict) else None
    if not isinstance(source, dict):
        return ()
    operation = canonical_desktop_operation(source.get("operation"))
    if operation != "sequence":
        return (operation,) if operation else ()
    operations = []
    for step in source.get("steps") or ():
        if isinstance(step, dict):
            step_operation = canonical_desktop_operation(step.get("operation"))
            if step_operation:
                operations.append(step_operation)
    return tuple(operations)


def _actual_write_effect(tool: RuntimeSkillTool, params: Any, result: Any = None) -> bool:
    if is_shell_process_observation(tool.name, params):
        return False
    if tool.name != "vrcforge_agent_desktop_action":
        return tool.effective_effect is ToolEffect.WRITE
    if isinstance(result, dict) and result.get("mutationStarted") is True and result.get("status") in {"unknown", "partial"}:
        return True  # Focus and launch can have an unresolved transient effect.
    operations = _desktop_operations(params, result)
    if operations and all(
        operation in DESKTOP_REPLAY_SAFE_OPERATIONS or operation in _DESKTOP_NON_DURABLE_OPERATIONS
        for operation in operations
    ):
        return False
    return tool.effective_effect is ToolEffect.WRITE


class RuntimeSkillTool(Protocol):
    name: str
    description: str
    category: str
    write: bool
    effect: ToolEffect | None
    effective_effect: ToolEffect
    advanced: bool
    requires_user_activation: bool
    handler: Callable[[dict[str, Any]], Any]


ReadScope = Callable[[RuntimeSkillTool, dict[str, Any]], dict[str, Any]]


@dataclass(frozen=True)
class AgentRuntimeSkillExecutorPorts:
    """Least-authority ports for runtime-direct Skill execution.

    The owner may resolve read/direct tools, load verified projected Skills,
    invoke only the already-filtered tool handler, and append audit events. It
    can submit signed fixed-plan writes only through the existing supervised
    approval transaction. It has no raw write-handler registry, checkpoint,
    Provider, session, filesystem-write, process, or network capability.
    """

    ensure_config: Callable[[], Any]
    tool_for_name: Callable[[str], RuntimeSkillTool | None]
    package_write_lock: AbstractContextManager[Any]
    prepare_runtime_skill: Callable[[str, Any, Callable[[dict[str, Any]], dict[str, Any]]], Any | None]
    package_audit_context: Callable[[dict[str, Any]], dict[str, Any]]
    computer_use_model_invocable: Callable[[Any], bool]
    tool_visible: Callable[[RuntimeSkillTool, Any], bool]
    tool_params_audit: Callable[[str, dict[str, Any]], dict[str, Any]]
    read_user_constraints: Callable[[], Any]
    inject_user_constraints: Callable[[dict[str, Any], RuntimeSkillTool, Any], dict[str, Any]]
    append_audit: Callable[[dict[str, Any]], None]
    redact: Callable[[Any], Any]
    redact_runtime_result: Callable[[Any], Any]
    summarize_params: Callable[[Any], dict[str, Any]]
    ensure_string_list: Callable[[Any], list[str]]
    build_runtime_skill_payload: Callable[..., dict[str, Any]]
    invoke_tool: Callable[[RuntimeSkillTool, dict[str, Any], str, str], Any]
    blocked_skills: frozenset[str]
    direct_categories: frozenset[str]
    direct_write_tools: frozenset[str]
    pending_approval: Callable[[str], bool] = lambda _approval_id: False
    request_supervised_write: Callable[[str, dict[str, Any], str], dict[str, Any]] | None = None
    current_skill_policy: Callable[[], Any] = lambda: {}


class AgentRuntimeSkillExecutor:
    """Execute runtime-direct tools and verified projected Skills."""

    __slots__ = ("_ports",)

    def __init__(self, ports: AgentRuntimeSkillExecutorPorts) -> None:
        self._ports = ports

    def _skill_block_reason(self, skill: dict[str, Any], tool: Any, *, is_write: bool | None = None) -> str:
        current_policy = self._ports.current_skill_policy()
        skill_policy = {
            "permissionMode": skill.get("permissionMode"),
            "disallowedTools": self._ports.ensure_string_list(skill.get("disallowedTools")),
        }
        return (
            tool_block_reason(current_policy, tool, is_write=is_write)
            or tool_block_reason(skill_policy, tool, is_write=is_write)
        )

    def execute(
        self,
        tool_name: str,
        params: dict[str, Any],
        agent_name: str,
        owner_id: str = "",
        *,
        read_scope: ReadScope | None = None,
        restored_absent_paths: frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        payload = self._execute(tool_name, params, agent_name, owner_id, read_scope, restored_absent_paths)
        if payload.get("status") == "loaded" and not payload.get("entrypointTool"):
            payload["outcome"] = normalize_agent_tool_result(
                {"status": "ok", "summary": payload.get("summary")},
                fallback_summary=f"{tool_name} loaded.",
                write=False,
            )
        if not isinstance(payload.get("outcome"), dict):
            outcome = normalize_agent_tool_result(
                payload,
                fallback_summary=str(
                    payload.get("error")
                    or payload.get("summary")
                    or f"{tool_name} did not complete."
                ),
                write=bool(payload.get("write")),
            )
            payload["outcome"] = outcome
            if is_mcp_error_status(outcome["status"]) and payload.get("status") not in {"blocked", "loaded", "approval_pending", "awaiting_approval"}:
                payload["status"] = outcome["status"]
                payload.setdefault("error", outcome["summary"])
        outcome = payload["outcome"]
        if outcome.get("what"):
            payload.update({key: outcome[key] for key in ("what", "why", "next")})
        strip_deleted_status_fields(payload)
        return payload

    def _direct_outcome(
        self, tool: RuntimeSkillTool, result: Any, params: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], str, str]:
        write = _actual_write_effect(tool, params or {}, result)
        if tool.name == "vrcforge_doctor_report" and isinstance(result, dict):
            result = agent_read_receipt(result)
        outcome = shell_stop_outcome(params, result) if tool.name == "vrcforge_shell_process" else None
        if outcome is None:
            outcome = normalize_agent_tool_result(result, write=write, tool_name=tool.name)
        approval_id = _result_approval_id(result)
        status = str(outcome["status"])
        if write and approval_id and status == "awaiting_approval":
            if self._ports.pending_approval(approval_id):
                return outcome, "approval_pending", approval_id
            outcome = normalize_agent_tool_result(
                {"status": "pending", "readbackState": "pending", "summary": "The reported approval is not pending.",
                 "next": "Read the operation and its approval before continuing."},
                write=True, tool_name=tool.name,
            )
            return outcome, str(outcome["status"]), ""
        return outcome, "executed" if status in {"ok", "done", "empty", "truncated"} else status, approval_id

    def _exception_evidence(
        self, tool: RuntimeSkillTool, error: Exception, write: bool | None = None,
    ) -> dict[str, Any]:
        write = tool.write if write is None else write
        raw = external_exception_raw_result(external_exception_details(error))
        desktop_preflight = tool.name == "vrcforge_agent_desktop_action" and isinstance(error, DesktopActionBrokerError)
        failure = build_external_tool_error(
            exception=error, raw_result=raw, tool=tool.name,
            failure_layer="runtime_skill_executor", failure_phase="preflight" if desktop_preflight else "tool_invocation",
            operation_kind="write" if write else "read",
            **({"mutation_started": False, "committed": False, "commit_state": "not_started"}
               if desktop_preflight or not write else {}),
            **({"error_code": "desktop_preflight_rejected", "retryable": error.status_code in {400, 409, 413}}
               if desktop_preflight else {}),
        )
        if raw is not None:
            original_source = raw
            structured = raw.get("structuredContent")
            if (raw.get("isError") is True and isinstance(structured, dict)
                    and structured.get("success") is False and isinstance(structured.get("data"), dict)):
                original_source = {**structured["data"], **{key: value for key, value in structured.items() if key != "data"}}
            original = normalize_agent_tool_result(original_source, fallback_summary=str(error), write=write)
            if is_mcp_error_status(original["status"]):
                failure.update(canonical_result_facts([original], success=False, status=original["status"]))
                failure["error"] = original["summary"]
                failure["errorCode"] = original["error"]["code"]
                if original.get("diagnostics"):
                    failure["diagnostics"] = original["diagnostics"]
        cause = failure.get("failureCause")
        if isinstance(cause, dict):
            # The canonical source outranks the wrapper cause. Fill only its
            # missing exception category; preserve any explicit domain type.
            cause.setdefault("category", type(error).__name__)
        # Keep the raw evidence once in the normal result channel, where the
        # runtime's existing result reader owns paging and context limits.
        failure.pop("rawResult", None)
        return {
            "error": failure["error"],
            "errorCode": failure["errorCode"],
            "errorDetails": self._ports.redact_runtime_result(failure),
            **({"result": self._ports.redact_runtime_result(raw)} if raw is not None else {}),
        }

    def _execute(
        self,
        tool_name: str,
        params: dict[str, Any],
        agent_name: str,
        owner_id: str,
        read_scope: ReadScope | None,
        restored_absent_paths: frozenset[str],
    ) -> dict[str, Any]:
        config = self._ports.ensure_config()
        tool = self._ports.tool_for_name(tool_name)
        if not tool:
            with self._ports.package_write_lock:
                snapshot = self._ports.prepare_runtime_skill(
                    tool_name,
                    config,
                    self._ports.package_audit_context,
                )
            if snapshot:
                return self._execute_skill_package(snapshot, params, agent_name, config, owner_id, read_scope)
            payload = {
                "status": "blocked",
                "tool": tool_name,
                "error": f"Unknown skill: {tool_name}",
                "what": "The requested skill could not be loaded.",
                "why": f"No available skill is registered as {tool_name}.",
                "next": search_error(tool_name, "internal"),
            }
            return payload
        user_activated_tool = bool(
            tool.requires_user_activation and self._ports.computer_use_model_invocable(config)
        )
        direct_write_tool = tool.name in self._ports.direct_write_tools
        if (
            tool.effect is None
            or tool.name in self._ports.blocked_skills
            or (read_scope is not None and (
                tool.effective_effect is ToolEffect.WRITE or tool.requires_user_activation or direct_write_tool
            ))
            or (tool.write and not user_activated_tool and not direct_write_tool)
            or (
                tool.category not in self._ports.direct_categories
                and not user_activated_tool
                and not direct_write_tool
            )
        ):
            return {
                "status": "blocked",
                "tool": tool.name,
                "category": tool.category,
                "write": tool.write,
                "advanced": tool.advanced,
                "error": "This skill cannot run directly from the runtime loop.",
            }
        if not self._ports.tool_visible(tool, config):
            return {
                "status": "blocked",
                "tool": tool.name,
                "category": tool.category,
                "write": tool.write,
                "advanced": tool.advanced,
                "error": "This skill is unavailable in the current permission mode.",
            }

        params_summary = self._ports.tool_params_audit(tool.name, params)
        user_constraints = self._ports.read_user_constraints()
        tool_params = self._ports.inject_user_constraints(params, tool, user_constraints)
        actual_write = _actual_write_effect(tool, tool_params)
        try:
            if read_scope is not None:
                tool_params = read_scope(tool, tool_params)
            result = self._ports.redact_runtime_result(
                self._ports.invoke_tool(tool, tool_params, agent_name, owner_id)
            )
            if tool.name == "vrcforge_get_asset_info" and restored_absent_paths:
                result = _interpret_restore_asset_readback(result, tool_params, restored_absent_paths)
            outcome, status, approval_id = self._direct_outcome(tool, result, tool_params)
            outcome_status = str(outcome["status"])
            payload = {
                "status": status,
                "tool": tool.name,
                "category": tool.category,
                "write": actual_write,
                "advanced": tool.advanced,
                "summary": outcome["summary"],
                "paramsSummary": params_summary,
                "result": result,
                "outcome": outcome,
            }
            if is_mcp_error_status(outcome_status):
                payload["error"] = outcome["summary"]
            if approval_id:
                payload["approvalId"] = approval_id
                payload["approval_id"] = approval_id
            self._ports.append_audit(
                {
                    "event": "runtime_skill_executed",
                    "tool": tool.name,
                    "agent": agent_name,
                    "paramsSummary": params_summary,
                    "status": outcome_status,
                }
            )
            return payload
        except Exception as exc:  # noqa: BLE001 - runtime keeps the agent loop alive.
            self._ports.append_audit(
                {
                    "event": "runtime_skill_executed",
                    "tool": tool.name,
                    "agent": agent_name,
                    "paramsSummary": params_summary,
                    "status": "error",
                    "error": str(exc),
                }
            )
            payload = {
                "status": "unknown" if actual_write else "failed",
                "tool": tool.name,
                "category": tool.category,
                "write": actual_write,
                "advanced": tool.advanced,
                "paramsSummary": params_summary,
                "error": str(exc),
                **(
                    {
                        "errorCode": "permission_denied",
                        "failureClass": "permission_denied",
                        "retryable": False,
                    }
                    if isinstance(exc, PermissionError)
                    else {}
                ),
            }
            payload["cause"] = {
                "layer": "runtime_skill_executor",
                "phase": "tool_invocation",
                "category": type(exc).__name__,
                "code": str(getattr(exc, "cause_code", "") or "runtime_tool_error"),
                "message": str(exc)[:600],
                "mutationStarted": None if actual_write else False,
                "committed": None if actual_write else False,
            }
            payload.update(self._exception_evidence(tool, exc, actual_write))
            payload["outcome"] = normalize_agent_tool_result(
                payload,
                fallback_summary=str(exc),
                write=actual_write,
            )
            payload["summary"] = payload["outcome"]["summary"]
            payload["status"] = str(payload["outcome"].get("status") or payload["status"])
            strip_deleted_status_fields(payload)
            return payload

    def _execute_skill_package(
        self,
        snapshot: Any,
        params: dict[str, Any],
        agent_name: str,
        config: Any,
        owner_id: str,
        read_scope: ReadScope | None,
    ) -> dict[str, Any]:
        skill = snapshot.skill
        package_audit_context = snapshot.package_audit_context
        validation = snapshot.validation
        status = "loaded" if snapshot.loaded else "blocked"
        support_files = list(snapshot.support_files)
        result = self._ports.redact(
            self._ports.build_runtime_skill_payload(skill, params, support_files=support_files)
        )
        if version := package_audit_context.get("packageVersion"):
            result.setdefault("version", version)
        payload = {
            "status": status,
            "tool": str(skill.get("name") or ""),
            "category": str(skill.get("category") or ""),
            "write": bool(skill.get("write")),
            "advanced": bool(skill.get("advanced")),
            "summary": str(skill.get("description") or skill.get("title") or ""),
            "paramsSummary": self._ports.summarize_params(params),
            "result": result,
        }
        if status != "loaded":
            payload["error"] = (
                "; ".join(self._ports.ensure_string_list(validation.get("reasons")))
                or "Skill is unavailable."
            )
            self._ports.append_audit(
                {
                    "event": "runtime_skill_package_loaded",
                    "skill": skill.get("name"),
                    "agent": agent_name,
                    "status": payload["status"],
                    "error": payload.get("error"),
                    **package_audit_context,
                }
            )
            return payload

        execution = str(
            package_audit_context.get("execution")
            or package_audit_context.get("executionMode")
            or "agentic"
        )
        payload["execution"] = execution
        payload["executionMode"] = execution
        if execution == "deterministic":
            return self._execute_deterministic_skill(
                skill,
                params,
                agent_name,
                config,
                owner_id,
                payload,
                package_audit_context,
                read_scope,
            )
        if skill.get("packageId") and not package_audit_context:
            payload.update(
                {
                    "status": "blocked",
                    "error": "The installed Skill package identity could not be verified.",
                }
            )
            return payload

        entrypoint = str(skill.get("entrypointTool") or "").strip()
        # Explicit activation loads agentic knowledge into the conversation.
        # Its optional tool entrypoint runs only for a direct call without the
        # activation marker; deterministic paths above keep their contract.
        if entrypoint and params.get("activate") is not True:
            entrypoint_result = self._execute_skill_entrypoint(
                skill,
                entrypoint,
                params,
                agent_name,
                config,
                owner_id,
                package_audit_context=package_audit_context,
                read_scope=read_scope,
            )
            payload["entrypointTool"] = entrypoint
            payload["entrypoint"] = entrypoint_result
            if isinstance(entrypoint_result.get("outcome"), dict):
                payload["outcome"] = entrypoint_result["outcome"]
            entrypoint_approval_id = str(
                entrypoint_result.get("approvalId")
                or entrypoint_result.get("approval_id")
                or ""
            ).strip()
            if entrypoint_approval_id:
                payload["approvalId"] = entrypoint_approval_id
                payload["approval_id"] = entrypoint_approval_id
            if entrypoint_result.get("status") == "executed":
                payload["status"] = "executed"
            elif entrypoint_result.get("status") in {
                "blocked",
                "failed",
                "needs_user_action",
                "awaiting_approval",
                "partial",
                "unknown",
                "not_executed",
                "denied",
                "rolled_back",
                "rollback_failed",
            }:
                payload["status"] = entrypoint_result.get("status")
                if entrypoint_result.get("error"):
                    payload["error"] = entrypoint_result.get("error")

        self._ports.append_audit(
            {
                "event": "runtime_skill_package_loaded",
                "skill": skill.get("name"),
                "agent": agent_name,
                "status": payload["status"],
                "entrypointTool": entrypoint,
                **package_audit_context,
            }
        )
        return payload

    def _execute_deterministic_skill(
        self,
        skill: dict[str, Any],
        params: dict[str, Any],
        agent_name: str,
        config: Any,
        owner_id: str,
        payload: dict[str, Any],
        package_audit_context: dict[str, Any],
        read_scope: ReadScope | None,
    ) -> dict[str, Any]:
        steps = package_audit_context.get("workflowSteps")
        digest = str(package_audit_context.get("workflowDigest") or "")
        if (
            package_audit_context.get("signatureStatus") != "signed"
            or package_audit_context.get("signerTrustStatus") != "trusted"
            or not isinstance(steps, list)
            or not steps
            or not digest
        ):
            payload.update(
                {
                    "status": "blocked",
                    "error": "The signed deterministic execution plan could not be verified.",
                }
            )
            return payload

        completed: list[dict[str, Any]] = []
        payload["workflowDigest"] = digest
        payload["runtimeEnforced"] = True
        payload["steps"] = completed
        audit_context = {
            key: value
            for key, value in package_audit_context.items()
            if key != "workflowSteps"
        }
        for index, step in enumerate(steps):
            if not isinstance(step, dict):
                payload.update(
                    {
                        "status": "blocked",
                        "failedStep": index,
                        "error": "The signed deterministic execution step is invalid.",
                    }
                )
                return payload
            tool_name = str(step.get("tool") or "")
            registered_tool = self._ports.tool_for_name(tool_name)
            arguments = step.get("arguments", {})
            if not isinstance(arguments, dict):
                payload.update(
                    {
                        "status": "blocked",
                        "failedStep": index,
                        "error": "The signed deterministic execution arguments are invalid.",
                    }
                )
                break
            if bool(step.get("writes")) or (
                registered_tool is not None and bool(registered_tool.write)
            ):
                # Signed writes may only have an approval handler. Read steps use
                # the same live policy check as direct entrypoints below.
                policy_reason = self._skill_block_reason(skill, tool_name, is_write=True)
                request_write = self._ports.request_supervised_write
                allowed_tools = self._ports.ensure_string_list(
                    skill.get("allowedTools") or skill.get("tools")
                )
                if (
                    policy_reason
                    or request_write is None
                    or read_scope is not None
                    or (allowed_tools and tool_name not in allowed_tools)
                ):
                    payload.update(
                        {
                            "status": "blocked",
                            "failedStep": index,
                            "targetTool": tool_name,
                            "error": policy_reason or "The signed deterministic write is not authorized by this Skill.",
                        }
                    )
                    break
                try:
                    write_result = self._ports.redact(
                        request_write(tool_name, {**params, **arguments}, agent_name)
                    )
                except Exception as exc:  # noqa: BLE001 - unsupported writes fail closed.
                    payload.update(
                        {
                            "status": "blocked",
                            "failedStep": index,
                            "targetTool": tool_name,
                            "error": str(exc),
                        }
                    )
                    break
                completed.append({"index": index, "tool": tool_name, "result": write_result})
                approval_id = _result_approval_id(write_result)
                if approval_id:
                    payload["approvalId"] = approval_id
                    payload["approval_id"] = approval_id
                write_status = str(write_result.get("status") or "")
                if write_status in {"executed", "done"} and write_result.get("ok") is not False:
                    continue
                approval = write_result.get("approval") or {}
                waiting_for_approval = approval.get("status") == "pending"
                write_outcome = write_result.get("outcome") or {}
                if write_status == "pending" and not waiting_for_approval and write_outcome:
                    payload["outcome"] = write_outcome
                payload.update(
                    {
                        "status": (
                            "awaiting_approval" if waiting_for_approval
                            else "pending" if write_status == "pending" else "failed"
                        ),
                        "failedStep": index,
                        "targetTool": tool_name,
                        "requiresApproval": waiting_for_approval,
                        "checkpointRequired": True,
                        "rollbackRequiresSeparateApproval": True,
                        "summary": str(
                            write_outcome.get("summary") or write_result.get("message")
                            or "Deterministic execution paused under the current write permission policy."
                        ),
                    }
                )
                if write_result.get("error"):
                    payload["error"] = str(write_result["error"])
                break
            step_result = self._execute_skill_entrypoint(
                skill,
                tool_name,
                {**params, **arguments},
                agent_name,
                config,
                owner_id,
                package_audit_context=audit_context,
                read_scope=read_scope,
                enforce_deterministic_allowlist=True,
            )
            completed.append({"index": index, "tool": tool_name, "result": step_result})
            if step_result.get("status") != "executed":
                payload.update(
                    {
                        "status": str(step_result.get("status") or "failed"),
                        "failedStep": index,
                        "targetTool": tool_name,
                        "error": str(
                            step_result.get("error")
                            or "A deterministic execution step did not complete."
                        ),
                    }
                )
                break
        else:
            payload["status"] = "executed"

        self._ports.append_audit(
            {
                "event": "runtime_skill_package_loaded",
                "skill": skill.get("name"),
                "agent": agent_name,
                "status": payload["status"],
                "completedStepCount": len(completed),
                **audit_context,
            }
        )
        return payload

    def _execute_skill_entrypoint(
        self,
        skill: dict[str, Any],
        entrypoint: str,
        params: dict[str, Any],
        agent_name: str,
        config: Any,
        owner_id: str,
        *,
        package_audit_context: dict[str, Any] | None = None,
        read_scope: ReadScope | None = None,
        enforce_deterministic_allowlist: bool = False,
    ) -> dict[str, Any]:
        tool = self._ports.tool_for_name(entrypoint)
        policy_reason = self._skill_block_reason(skill, tool or entrypoint)
        if policy_reason:
            return {
                "status": "blocked",
                "tool": entrypoint,
                "error": (
                    "Entrypoint tool is disallowed."
                    if policy_reason == "skill_tool_disallowed" else policy_reason
                ),
            }
        if not tool:
            return {
                "status": "blocked",
                "tool": entrypoint,
                "error": "Entrypoint requires approval or is not callable directly.",
            }
        if enforce_deterministic_allowlist:
            allowed_tools = self._ports.ensure_string_list(skill.get("allowedTools") or skill.get("tools"))
            if allowed_tools and entrypoint not in allowed_tools:
                return {
                    "status": "blocked",
                    "tool": entrypoint,
                    "error": "Entrypoint tool is not allowed.",
                }
        if (
            tool.effect is None
            or tool.name in self._ports.blocked_skills
            or tool.write
            or (read_scope is not None and (
                tool.effective_effect is ToolEffect.WRITE
                or tool.requires_user_activation
                or tool.name in self._ports.direct_write_tools
            ))
            or tool.category not in self._ports.direct_categories
        ):
            return {
                "status": "blocked",
                "tool": entrypoint,
                "error": "Entrypoint cannot run directly from the runtime loop.",
            }
        if not self._ports.tool_visible(tool, config):
            return {
                "status": "blocked",
                "tool": entrypoint,
                "error": "Entrypoint is unavailable in the current permission mode.",
            }
        tool_params = {
            key: value
            for key, value in params.items()
            if key not in {"arguments", "rawArguments", "skillArguments"}
        }
        user_constraints = self._ports.read_user_constraints()
        tool_params = self._ports.inject_user_constraints(tool_params, tool, user_constraints)
        try:
            if read_scope is not None:
                tool_params = read_scope(tool, tool_params)
            result = self._ports.redact_runtime_result(
                self._ports.invoke_tool(tool, tool_params, agent_name, owner_id)
            )
            outcome, status, approval_id = self._direct_outcome(tool, result)
            outcome_status = str(outcome["status"])
            self._ports.append_audit(
                {
                    "event": "runtime_skill_entrypoint_executed",
                    "skill": skill.get("name"),
                    "tool": entrypoint,
                    "agent": agent_name,
                    "status": outcome_status,
                    **(package_audit_context or {}),
                }
            )
            return {
                "status": status,
                "tool": entrypoint,
                "category": tool.category,
                "result": result,
                "outcome": outcome,
                **({"error": outcome["summary"]} if is_mcp_error_status(outcome_status) else {}),
                **(
                    {"approvalId": approval_id, "approval_id": approval_id}
                    if approval_id
                    else {}
                ),
            }
        except Exception as exc:  # noqa: BLE001 - keep the agent loop alive.
            payload = {
                "status": "unknown" if tool.write else "failed",
                "tool": entrypoint,
                "category": tool.category,
                "error": str(exc),
                "cause": {
                    "layer": "runtime_skill_executor",
                    "phase": "tool_invocation",
                    "category": type(exc).__name__,
                    "code": str(getattr(exc, "cause_code", "") or "runtime_tool_error"),
                    "message": str(exc)[:600],
                    "mutationStarted": None if tool.write else False,
                    "committed": None if tool.write else False,
                },
                **(
                    {
                        "errorCode": "permission_denied",
                        "failureClass": "permission_denied",
                        "retryable": False,
                    }
                    if isinstance(exc, PermissionError)
                    else {}
                ),
            }
            payload.update(self._exception_evidence(tool, exc))
            payload["outcome"] = normalize_agent_tool_result(
                payload,
                fallback_summary=str(exc),
                write=tool.write,
            )
            payload["status"] = str(payload["outcome"].get("status") or payload["status"])
            strip_deleted_status_fields(payload)
            return payload
