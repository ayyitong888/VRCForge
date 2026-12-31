"""Bind, validate and execute scoped tool actions for a runtime turn."""
from __future__ import annotations

import json

from backend.agent import todo_gate_hooks
from backend.agent.child_results import PENDING_READ
from backend.diagnostics.dispatch_timing import tool_interval
from backend.agent.turn_scope import _RUNTIME_TASK_LINK_AUTHORITY
from backend.tools.contracts import AgentTool, resolve_catalog_tool
from channel_project_selection import TOOL_NAME as PROJECT_SELECTION_TOOL
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass

from pathlib import Path
from typing import Any, Mapping
from backend.common.redaction import redact_sensitive, summarize_params
from backend.common.values import ensure_dict, ensure_list, summarize_text, utc_now_iso
from backend.desktop import shell as desktop_shell
from agent_task_loop import SUB_AGENT_TASK_TOOLS, native_call_action_id
from agent_shell_service import summarize_shell_result as summarize_owned_shell_result
from agent_general_no_progress import is_visual_checkpoint
from agent_question_service import AgentQuestionServiceError
from backend.context import observations as planner_observations
from internal_tool_blocks import CONVERSATION_TOOL_NAMES
from tool_effect import ToolEffect
import agent_tool_wait
from agent_tool_result_contract import job_receipt, normalize_agent_tool_result
from external_tool_result_contract import tool_argument_recovery
from backend.workspace.guard import bind_runtime_unity_project
from backend.workspace.projects import extract_project_root
from unity_tool_schema_projection import canonical_unity_read_tool_input_schema


GENERAL_READ_TOOLS = frozenset(
    {
        "vrcforge_list_directory",
        "vrcforge_read_text_file",
        "vrcforge_read_local_image",
        "vrcforge_find_files",
        "vrcforge_search_text",
    }
)


def starts_task_action(name, arguments, tool, desktop):
    """Use the runtime effect, including mixed read/input tools and durable session edits."""
    if name == "vrcforge_agent_desktop_action":
        return desktop.desktop_action_is_interactive(ensure_dict(arguments.get("params")))
    if name == "vrcforge_browser":
        return arguments.get("operation") == "click"
    if name in todo_gate_hooks.PROGRESS_MUTATIONS or name in SUB_AGENT_TASK_TOOLS:
        return True
    if name in {"vrcforge_create_goal", "vrcforge_update_goal"}:
        return True
    if tool is None:
        return False
    return tool.effective_effect is ToolEffect.WRITE or (
        name in CONVERSATION_TOOL_NAMES and tool.effective_effect is ToolEffect.SESSION
    )


def bind_action_arguments(action_kind: str, planned_tool: str, arguments: dict[str, Any], *, project_root, is_child, write_input_schema) -> dict[str, Any]:
    execution_arguments = dict(arguments)
    if planned_tool.startswith("mcp__"):
        return execution_arguments
    if action_kind == "skill" and planned_tool in GENERAL_READ_TOOLS:
        # General projectPath describes the source workspace, not the
        # Unity execution target. Resolve it without granting access:
        # the handler still checks only server-owned allowed roots.
        source_root = str(execution_arguments.get("projectPath") or "").strip()
        source_path = str(execution_arguments.get("path") or "").strip()
        if source_root and source_path and not Path(source_path).is_absolute():
            execution_arguments["path"] = str(Path(source_root) / source_path)
    elif action_kind in {"write", "skill"} and (project_root or is_child):
        schema_tool = (
            planned_tool
            if planned_tool.startswith("vrcforge_")
            else f"vrcforge_{planned_tool}"
        )
        schema = (
            write_input_schema(planned_tool, schema_name=schema_tool)
            if action_kind == "write"
            else canonical_unity_read_tool_input_schema(schema_tool)
        )
        execution_arguments = bind_runtime_unity_project(
            schema,
            execution_arguments,
            project_root,
            child_scope=is_child,
            allow_projectless=schema_tool == "vrcforge_project_catalog_registration_status",
        )
    return execution_arguments


def record_planner_argument_failure(
    *, loop_state, steps, audit, session_id, turn_id, client_turn_id, native_turn, detect_tool_loop,
    plan: dict[str, Any],
    action_kind: str,
    tool_name: str,
    action_id: str,
    validation: dict[str, Any],
    in_batch: bool = False,
) -> dict[str, Any] | None:
    issues = redact_sensitive([
        {
            "path": summarize_text(str(item.get("path") or ""), 120),
            "code": summarize_text(str(item.get("code") or ""), 80),
            "expected": summarize_text(str(item.get("expected") or ""), 120),
            **(
                {"allowedFields": [
                    summarize_text(field, 120)
                    for field in item["allowedFields"][:24]
                    if isinstance(field, str)
                ]}
                if isinstance(item.get("allowedFields"), list) else {}
            ),
        }
        for item in ensure_list(validation.get("issues"))[:8]
        if isinstance(item, dict)
    ])
    summary = summarize_text(
        str(
            validation.get("summary")
            or "Tool arguments do not match the registered shallow schema."
        ),
        600,
    )
    recovery = tool_argument_recovery(issues)
    if action_kind != "write" and isinstance(validation.get("nextRequest"), dict):
        recovery["nextRequest"] = redact_sensitive(validation["nextRequest"])
    invalid_status = "not_executed" if (action_kind == "write" or in_batch) else "failed"
    outcome = normalize_agent_tool_result(
        {
            **recovery,
            "status": "not_executed" if action_kind == "write" else "failed",
            "summary": summary,
            "error": {
                "type": "input",
                "code": "planner_invalid_response",
                "summary": summary,
                "likelyCauses": [summary],
                "nextActions": [
                    summary if action_kind == "control" else
                    "Correct the tool arguments to match the registered schema before retrying."
                ],
                "retryable": True,
            },
        },
        fallback_summary=summary,
        write=action_kind == "write",
    )
    resolved_invalid_status = "not_executed" if in_batch else str(outcome.get("status") or invalid_status)
    loop_state.append(
        {
            "tool": tool_name,
            "kind": action_kind,
            "actionId": action_id,
            "argumentValidation": True,
            "status": resolved_invalid_status,
            "result": {
                "code": "planner_invalid_response",
                "status": resolved_invalid_status,
                "summary": summary,
                "what": outcome.get("what") or f"{tool_name} 未执行，因为调用参数无效。",
                "why": outcome.get("why") or summary,
                "next": outcome.get("next") or "修正该调用的参数，不影响批内其他独立调用。",
                **{key: value for key, value in recovery.items() if key != "status"},
                **({"inputSchema": validation["inputSchema"]} if "inputSchema" in validation else {}),
                **({"legalBlocks": list(validation["legalBlocks"])} if "legalBlocks" in validation else {}),
            },
            "outcome": outcome,
        }
    )
    steps.append(
        {
            "index": len(steps),
            "kind": "planner_validation",
            "tool": tool_name,
            **{key: value for key, value in recovery.items() if key != "status"},
            "summary": summary,
            "status": resolved_invalid_status,
        }
    )
    failure_info = {
        "actionKind": action_kind,
        "tool": tool_name,
        "actionId": action_id,
        "summary": summary,
        "issues": issues,
    }
    audit.append({
        "event": "runtime_planner_argument_rejected",
        "sessionId": session_id, "turnId": turn_id,
        "clientTurnId": client_turn_id,
        **failure_info,
    })
    if native_turn.has_queued_calls:
        return None
    # One provider response may contain several rejected proposals.
    # Give its other calls their own receipts before checking for a loop.
    # Changing a rejected value while repeating the same schema error
    # does not bring the proposal closer to a callable shape.
    signature = sorted((item["path"], item["code"], item["expected"]) for item in issues)
    return detect_tool_loop(plan, tool=tool_name, arguments=action_kind, result=signature)


def invoke_runtime_tool(
    agent_context, owner_context,
    tool: AgentTool,
    tool_params: dict[str, Any],
    tool_agent_name: str,
    tool_owner_id: str,
    *, project_context=nullcontext,
) -> Any:
    if tool.name in {
        "vrcforge_vision_audit_multi",
        "vrcforge_ask_user",
        "vrcforge_call_user",
        "vrcforge_browser",
        PROJECT_SELECTION_TOOL,
    }:
        tool_params = dict(tool_params)
        tool_params["_runtimeTaskLinkAuthority"] = _RUNTIME_TASK_LINK_AUTHORITY
    agent_token = agent_context.set(tool_agent_name)
    owner_token = owner_context.set(tool_owner_id)
    try:
        with project_context(extract_project_root(tool_params)), tool_interval("execute"):
            return tool.invoke(tool_params)
    except PermissionError as exc:
        # Only native denials from the fixed file-read handlers define
        # this boundary; tool prose or a generic nonretryable error does not.
        if tool.name in GENERAL_READ_TOOLS and str(exc).startswith((
            "path is outside every authorized root:",
            "path escapes its authorized root:",
        )):
            roots = tool_params.get("_generalAllowedRoots") or ()
            allowed = ", ".join(str(root) for root in roots) or "no local paths are authorized"
            return {
                "ok": False,
                "status": "failed",
                "error": str(exc),
                "errorCode": "authorization_scope_denied",
                "what": "No file was read.",
                "why": f"{exc} Current read scope: {allowed}.",
                "next": {"action": "follow_instruction", "instruction": (
                    "Use an authorized path or the project's scoped inspection tools. "
                    "If the task requires the refused path, ask the user to authorize it."
                )},
                "retryable": False,
                "mutationStarted": False,
                "committed": False,
            }
        raise
    finally:
        owner_context.reset(owner_token)
        agent_context.reset(agent_token)


@dataclass(frozen=True)
class SkillDispatch:
    payload: dict[str, Any]
    wait_timed_out: bool
    wait_target: dict[str, Any] | None
    trace: dict[str, Any] | None = None
    unconfirmed: bool = False


@dataclass(frozen=True)
class TurnToolDispatch:
    """Scope supplied by the engine when dispatching shell, write and skill actions."""

    session_id: str
    client_turn_id: str
    turn_id: str
    chat_id: str
    project_root: str
    project_context_active: bool
    agent_name: str
    goal_delivery_id: str

    def bind_call_trace(self, native_turn, task_loop, finished_native_calls, tool_for_name, audit, append_timeline_event):
        """Keep undelivered proposals distinct from calls dispatched to a handler."""
        def tool_call_trace(tool_name: str, *, call_id: str = "", ordinal: int | None = None) -> dict[str, Any]:
            definition = tool_for_name(tool_name)
            effect = definition.effective_effect if definition is not None else (
                ToolEffect.SESSION if tool_name in {
                    "call_batch", "vrcforge_runtime_action", "load_internal_tool_block", "unload_internal_tool_block",
                } else ToolEffect.WRITE
            )
            return {"toolCallId": call_id or None, "modelReplyOrdinal": ordinal,
                    "effect": effect.value, "startedAt": utc_now_iso()}

        def record_untraced_call(call: Mapping[str, Any], status: str, reason: str) -> None:
            call_id = str(call["id"])
            if call_id in finished_native_calls:
                return
            function = ensure_dict(call.get("function"))
            name = str(function.get("name") or "")
            if name == "call_tool" and isinstance(function.get("arguments"), str):
                try:
                    proposed = ensure_dict(json.loads(function["arguments"])).get("tool")
                except json.JSONDecodeError:
                    proposed = None
                if isinstance(proposed, str):
                    resolved = proposed if proposed.startswith("vrcforge_") else "vrcforge_" + proposed
                    if tool_for_name(resolved) is not None:
                        name = resolved
            trace = tool_call_trace(name, call_id=call_id, ordinal=task_loop.model_turns_used or None)
            trace.update(endedAt=trace["startedAt"], dispatchStarted=False)
            action_id = native_call_action_id(self.turn_id, call_id)
            if name == "vrcforge_runtime_action" and not reason:
                # Final replies and other transport controls have an audit receipt.
                # Preserve the conversation UI's assistant-message rendering.
                audit.append({"event": "runtime_control_receipt", "tool": name,
                    "sessionId": self.session_id, "turnId": self.turn_id, "clientTurnId": self.client_turn_id,
                    "actionId": action_id, "status": status, **trace})
            else:
                append_timeline_event(
                    "tool_result", label=name, tool=name, status=status,
                    action_id=action_id, summary=reason, call_trace=trace,
                )
            finished_native_calls.add(call_id)

        native_turn.on_call_settled = record_untraced_call
        return tool_call_trace

    def execute_shell(
        self, shell, *, step_tool, command, shell_cwd, shell_workspace_root, shell_step_params,
        summary, action_approval_seed, unity_shell_access, bound_shell_project,
        shell_poll_allowed,
    ) -> dict[str, Any]:
        step_payload = shell.execute(
            {
                **shell_step_params,
                "command": command,
                "cwd": shell_cwd,
                "workspace_root": shell_workspace_root,
                "projectRoot": self.project_root if self.project_context_active else "",
                "session_id": self.session_id,
                "turn_id": self.turn_id,
                "client_turn_id": self.client_turn_id,
                "_trusted_owner_id": desktop_shell.runtime_shell_owner(
                    self.turn_id,
                    self.client_turn_id,
                    self.session_id,
                ),
                "goalDeliveryId": self.goal_delivery_id,
                "reason": summary or "Agent shell step",
            },
            agent_name=self.agent_name,
            task_context=action_approval_seed(
                requested_kind="shell",
                requested_tool=step_tool,
                requested_arguments={"command": command, **shell_step_params},
            ),
            unity_project_access=unity_shell_access,
            bound_project_root=bound_shell_project or None,
            poll_on_yield=shell_poll_allowed(),
        )
        # Runtime turns already have a trusted owner; external control
        # capability must not enter model context or durable projections.
        step_payload.pop("controlToken", None)
        if not isinstance(step_payload.get("outcome"), dict):
            shell_failure_fallback = "Shell command did not complete successfully."
            # Keep the public policy decision separate from the execution receipt.
            receipt = step_payload
            if step_payload.get("status") == "rejected" and step_payload.get("toolRoutingStarted") is False:
                receipt = {**step_payload, "status": "not_executed"}
            shell_outcome = normalize_agent_tool_result(
                receipt,
                fallback_summary=shell_failure_fallback,
                write=receipt.get("status") == "pending_approval",
            )
            if shell_outcome.get("status") == "ok" and shell_outcome.get("summary") == shell_failure_fallback:
                shell_outcome["summary"] = (
                    "The shell process is running and no final result has been observed. Poll this session for its exit code."
                    if step_payload.get("status") == "running"
                    else "Shell command completed successfully."
                )
            step_payload["outcome"] = shell_outcome
        return step_payload

    def execute_supervised_write(
        self, approvals, step_tool, action_arguments, *, checkpoint_user_policy,
        checkpoint_policy, planned_action_id, action_approval_seed, play_reservation="",
    ):
        checkpoint_resolved_execution_target = None
        if checkpoint_policy.correction_block_reason:
            error_code = "checkpoint_skip_correction_scope_unverified"
            failure_facts = {
                "code": error_code,
                "message": checkpoint_policy.correction_block_reason,
                "what": "The checkpoint correction could not be applied.",
                "why": checkpoint_policy.correction_block_reason,
                "next": {"action": "follow_instruction", "instruction": "Review the original checkpoint choice and obtain the user's decision for the requested scope."},
                "toolRoutingStarted": False,
                "mutationStarted": False,
                "committed": False,
                "checkpointRecoveryRequired": False,
                "temporaryCleanupRequired": False,
                "safeToRetry": checkpoint_policy.correction_retryable,
            }
            correction_status = "not_executed" if checkpoint_policy.correction_retryable else "awaiting_approval"
            step_payload = {
                "status": correction_status,
                "reason": error_code,
                "tool": step_tool,
                "error": checkpoint_policy.correction_block_reason,
                **failure_facts,
                "outcome": {
                    "status": correction_status,
                    "reason": error_code,
                    "summary": checkpoint_policy.correction_block_reason,
                    "error": dict(failure_facts),
                    **{key: failure_facts[key] for key in ("what", "why", "next")},
                },
                **({"writeFailure": dict(failure_facts)} if checkpoint_policy.correction_retryable else {}),
            }
        else:
            if checkpoint_user_policy and isinstance(action_arguments.get("executionTarget"), Mapping):
                checkpoint_resolved_execution_target = dict(action_arguments["executionTarget"])
            step_payload = approvals._execute_write_request(
                step_tool,
                action_arguments,
                self.agent_name,
                goal_delivery_id=self.goal_delivery_id,
                task_context={
                    **action_approval_seed(requested_tool=step_tool, requested_arguments=action_arguments,
                                           requested_action_id=planned_action_id),
                    **({"playReservation": play_reservation} if play_reservation else {}),
                },
            )
        return step_payload, checkpoint_resolved_execution_target

    def bind_skill_arguments(
        self, step_tool, execution_arguments, *, bind_read_arguments, task_loop, action_approval_seed,
        occurrence_id, native_turn, message, runtime_exposure_layer, input_source,
        native_question_answer, planned_action_id, wake_chain,
    ):
        step_params = dict(execution_arguments)
        action_arguments = dict(execution_arguments)
        bind_read_arguments(step_tool, step_params)
        if step_tool in SUB_AGENT_TASK_TOOLS:
            # The task seed is runtime-only metadata. Keep it on a
            # detached execution payload so later injection cannot
            # back-reference the arguments used for action identity.
            step_params = deepcopy(execution_arguments)
            action_arguments = deepcopy(step_params)
            step_params["_runtimeSessionId"] = self.session_id
            step_params["_runtimeClientTurnId"] = self.client_turn_id
            step_params["_runtimeTaskLinkAuthority"] = _RUNTIME_TASK_LINK_AUTHORITY
            step_params["_taskSeed"] = action_approval_seed(
                requested_kind="skill",
                requested_tool=step_tool,
                requested_arguments=action_arguments,
                requested_action_id=occurrence_id,
            )
            if native_turn.subagent_batch_call_ids:
                step_params["_taskSeed"]["_nativeSubAgentBatchCallIds"] = list(native_turn.subagent_batch_call_ids)
        if step_tool == "vrcforge_vision_audit_multi":
            step_params["_runtimeSessionId"] = self.session_id
            step_params["_taskSeed"] = action_approval_seed(
                requested_kind="skill",
                requested_tool=step_tool,
                requested_arguments=action_arguments,
                requested_action_id=occurrence_id,
            )
        browser_decision = step_tool == "vrcforge_browser" and step_params.get("operation") in ("open", "click")
        if step_tool in {"vrcforge_ask_user", "vrcforge_call_user", PROJECT_SELECTION_TOOL} or browser_decision:
            for key in ("_runtimeTaskLinkAuthority", "_taskSeed", "_runtimeTaskSeed", "_runtimeTaskId", "_runtimeSessionId", "_runtimeClientTurnId", "_validatedVisualEvidence"):
                step_params.pop(key, None)
            step_params["sessionId"] = self.session_id
            step_params["projectRoot"] = self.project_root
            step_params["goalDeliveryId"] = self.goal_delivery_id
            if step_tool == PROJECT_SELECTION_TOOL:
                step_params["chatId"] = self.chat_id
                step_params["requestText"] = message
        if (step_tool in {"vrcforge_ask_user", "vrcforge_call_user", PROJECT_SELECTION_TOOL} or browser_decision) and not self.goal_delivery_id:
            step_params["_runtimeSessionId"] = self.session_id
            step_params["_runtimeClientTurnId"] = self.client_turn_id
            step_params["_taskSeed"] = action_approval_seed(
                requested_kind="skill",
                requested_tool=step_tool,
                requested_arguments=action_arguments,
            )
        if (
            step_tool == "vrcforge_agent_desktop_action"
            or step_tool.startswith("vrcforge_progress_")
            or step_tool in {"vrcforge_ask_user", "vrcforge_call_user", PROJECT_SELECTION_TOOL}
            or step_tool in {
                "vrcforge_load_internal_tool_block",
                "vrcforge_unload_internal_tool_block",
            }
        ):
            step_params.setdefault("sessionId", self.session_id)
            if step_tool in {
                "vrcforge_load_internal_tool_block",
                "vrcforge_unload_internal_tool_block",
            }:
                step_params.setdefault("exposureLayer", runtime_exposure_layer)
                step_params.setdefault("projectContextActive", self.project_context_active)
            if self.goal_delivery_id:
                step_params.setdefault("goalDeliveryId", self.goal_delivery_id)
            if self.project_root:
                step_params.setdefault("projectRoot", self.project_root)
        if step_tool in {"vrcforge_get_goal", "vrcforge_create_goal", "vrcforge_update_goal"}:
            # Goal ownership comes from the active App turn, never from
            # model-supplied scope fields. The turn id also prevents one
            # runtime turn from counting the same blocked report twice.
            for alias in ("chat_id", "session_id", "project_root", "projectPath", "turn_id"):
                step_params.pop(alias, None)
            step_params["sessionId"] = self.session_id
            step_params["chatId"] = self.chat_id
            step_params["projectRoot"] = self.project_root
            step_params["turnId"] = self.turn_id
            if step_tool == "vrcforge_create_goal":
                step_params.pop("sourceMessageId", None)
                if input_source.is_human and self.chat_id and self.session_id:
                    step_params["sourceMessageId"] = (
                        "question-answer:" + native_question_answer["id"]
                        if native_question_answer else self.client_turn_id
                    )
        if step_tool.startswith("vrcforge_progress_"):
            step_params.pop("project_root", None)
            step_params.pop("projectPath", None)
            step_params["sessionId"] = self.session_id
            step_params["projectRoot"] = self.project_root
        if step_tool == "vrcforge_agent_desktop_action":
            step_params.setdefault("clientTurnId", self.client_turn_id)
        if step_tool in CONVERSATION_TOOL_NAMES:
            step_params["_trustedConversationContext"] = {
                "chatId": self.chat_id,
                "sessionId": self.session_id,
                "clientTurnId": self.client_turn_id,
                "actionId": planned_action_id,
                "projectRoot": self.project_root,
                "projectType": "unity" if self.project_context_active and self.project_root else "general",
                "maxAgenticTurns": task_loop.budget_policy.max_model_turns,
                "_crossSessionWakeChain": wake_chain,
            }
        if step_tool == "vrcforge_tool_registry":
            # Bind the profile from the owned runtime, never from model input.
            step_params["exposureLayer"] = runtime_exposure_layer
            step_params["projectContextActive"] = self.project_context_active
        return step_params, action_arguments

    def execute_skill(
        self, skills, step_tool, step_params, *, action_arguments, planned_definition,
        read_continuation_allowed, wait_for_retry, job_poll_state,
        run_read_batch, call_trace, refresh_visual_checkpoint, restored_absent_paths, read_scope,
    ) -> SkillDispatch:
        tool_wait_timed_out = False
        tool_wait_target = None
        dispatched_trace = None

        def execute_scoped_skill():
            if (step_tool in {"vrcforge_ask_user", "vrcforge_call_user"} and self.project_context_active
                    and is_visual_checkpoint(step_params)):
                refresh_visual_checkpoint()
            return skills.execute(
                step_tool, step_params, self.agent_name,
                owner_id=desktop_shell.runtime_shell_owner(self.turn_id, self.client_turn_id, self.session_id),
                restored_absent_paths=restored_absent_paths, read_scope=read_scope,
            )

        if step_tool == "vrcforge_read_subagent":
            step_payload, _ = agent_tool_wait.await_tool_observation(
                execute_scoped_skill, wait_for_retry, timeout=step_params.get("waitSeconds", 0), interval=0.2,
                is_pending=lambda payload: ensure_dict(payload.get("result")).get("status") in PENDING_READ,
            )
        elif (planned_definition and planned_definition.await_observation
                and read_continuation_allowed(step_tool)):
            step_payload, tool_wait_timed_out = planned_definition.await_observation(
                execute_scoped_skill, wait_for_retry,
            )
            tool_wait_target = ensure_dict(step_payload.get("result")).get("nextAction")
        elif (planned_definition and planned_definition.polling
              and (job_id := step_params.get("jobId", step_params.get("job_id")))
              and read_continuation_allowed(step_tool)):
            # The query is complete even when the job is not. The original
            # write stays pending until its own verified readback arrives.
            with tool_interval("readback"):
                step_payload = execute_scoped_skill()
            tool_wait_target = {"tool": step_tool, "arguments": action_arguments}
            if job_receipt(step_payload) and not job_poll_state(step_payload, job_id):
                return SkillDispatch(step_payload, tool_wait_timed_out, tool_wait_target, unconfirmed=True)
        else:
            batch_result = run_read_batch(step_tool, step_params, call_trace)
            if batch_result is not None:
                step_payload, dispatched_trace = batch_result
            else:
                started_at = utc_now_iso()
                step_payload = execute_scoped_skill()
                dispatched_trace = {**call_trace, "startedAt": started_at, "endedAt": utc_now_iso(),
                                    "dispatchStarted": step_payload.get("status") != "blocked"}
        return SkillDispatch(step_payload, tool_wait_timed_out, tool_wait_target, dispatched_trace)

    def reconcile_question_result(self, step_tool, step_payload, planned_definition, *, questions, requested_selection):
        tool_result = ensure_dict(step_payload.get("result"))
        question = ensure_dict(tool_result.get("question"))
        question_tool = planned_definition and planned_definition.effective_effect in {ToolEffect.SESSION, ToolEffect.WRITE}
        owned_question = {}
        if question_tool and question.get("questionId"):
            try:
                owned_question = questions.get_scoped(str(question["questionId"]), session_id=self.session_id,
                                                           project_root=self.project_root)
            except AgentQuestionServiceError:
                pass
        posted_question = owned_question.get("status") == "pending"
        answered_question = (tool_result.get("ok") is True and owned_question.get("status") == "answered"
                             and question.get("status") == "pending"
                             and owned_question.get("blocking", True) is not False)
        if answered_question:
            step_payload["result"] = {**tool_result, "status": "ok", "question": {**question, "status": "answered"}}
            outcome = normalize_agent_tool_result(step_payload["result"], write=False,
                                                  fallback_summary=str(owned_question.get("question") or ""))
            step_payload.update(status="executed", outcome=outcome)
            step_payload.pop("error", None)
            if owned_question.get("runtimeContinuationClientTurnId") != self.client_turn_id:
                # The saved answer has its own continuation; the blocked caller must yield to it.
                step_payload["pendingInteraction"] = True
        if posted_question or requested_selection:
            step_payload["recordedInteraction"] = True
        if tool_result.get("ok") is True and ((posted_question and owned_question.get("blocking", True) is not False) or requested_selection):
            step_payload["pendingInteraction"] = True
            session_outcome = normalize_agent_tool_result(
                {**tool_result, "status": "awaiting_approval"},
                fallback_summary=str(question.get("question") or tool_result.get("summary") or ""),
                write=True, tool_name=step_tool,
            )
            step_payload.update(status=session_outcome["status"], outcome=session_outcome)
            step_payload.pop("error", None)
        return answered_question


def model_action_outcome(action, catalog, layer):
    """Keep the task's internal poll route and project the bound tool name for the model."""
    outcome = action["outcome"]
    route = outcome.get("nextAction")
    if action.get("killSessionId") and isinstance(route, Mapping):
        target = resolve_catalog_tool(catalog(layer), action["tool"])
        if target:
            return {**outcome, "next": {**outcome["next"], "tool": target.name},
                    "nextAction": {**route, "tool": target.name}}
    return outcome


def record_write_observation(loop_state, tool, payload, checkpoint_policy, arguments, resolved_target):
    observation = {"tool": tool, "kind": "write", "status": payload.get("status"),
                   "result": payload.get("result"), "outcome": payload.get("outcome")}
    if tool == "vrcforge_import_outfit_package":
        observation["_importSource"] = arguments.get("packagePath")
    if checkpoint_policy:
        observation.update(
            _checkpointUserPolicy=dict(checkpoint_policy), _checkpointWriteArguments=dict(arguments),
            _checkpointResolvedExecutionTarget=resolved_target,
        )
    loop_state.append(observation)


def record_shell_observation(loop_state, step_payload, *, command, shell_cwd):
    shell_observation = (
        summarize_owned_shell_result(step_payload.get("result"))
        if step_payload.get("result")
        else {
            "status": step_payload.get("status"),
            "sessionId": step_payload.get("sessionId"),
            "session": ensure_dict(step_payload.get("session")),
            **({"pollTarget": step_payload["pollTarget"]} if step_payload.get("pollTarget") else {}),
        }
    )
    receipt = step_payload if "decision" in step_payload else ensure_dict(step_payload.get("classification"))
    if "decision" in receipt and "facts" in receipt:
        shell_observation.update({key: receipt[key] for key in ("facts", "decision", "fullOutputPath", "archiveError")
                                  if key in receipt})
    if isinstance(step_payload.get("result"), dict):
        shell_observation["readEvidence"] = planner_observations.planner_read_output_evidence("shell", step_payload["result"])
    loop_state.append(
        {
            "tool": "shell",
            "kind": "shell",
            "executedInput": {"command": command, "cwd": shell_cwd},
            "status": step_payload.get("status"),
            "result": shell_observation,
            "outcome": step_payload.get("outcome"),
        }
    )
