"""Decide whether to publish a model reply and record observations of existing jobs."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from backend.agent import events as runtime_events, settlement
from backend.common.values import ensure_dict
from backend.context import assembly as context_assembly


def blocked_plan(child_read_only: bool) -> dict[str, Any]:
    return {
        "businessStatus": {"code": "plan_mode_blocked", "message": (
            "This child can only research within its inherited scope."
            if child_read_only else
            "Plan allows inspection and bounded read-only delegation. Switch to Execute to make changes."
        )},
        "planner": "runtime",
        "shellNeeded": False,
        "nextStep": "plan_mode_blocked",
        "continueLoop": False,
    }


def classify_reply(plan, step_index, param_command):
    command = str(plan.get("shellCommand") or "").strip()
    if not command and step_index == 0 and plan.get("shellNeeded") is True:
        command = param_command
    # A failed plan is not a final answer. Pagination must not
    # replace the failure or trigger another model request.
    final_candidate = (
        not plan.get("plannerFailed")
        and not command
        and not (plan.get("writeNeeded") and plan.get("writeTool"))
        and not (plan.get("skillNeeded") and plan.get("skillTool"))
        and str(plan.get("planner") or "").strip().casefold() == "llm"
    )
    return command, final_candidate


@dataclass(frozen=True)
class ReplyDecision:
    """Use the same terminal assessment before polling and when publishing the reply."""

    plan: Mapping[str, Any]
    assessment: Mapping[str, Any]
    completion_gate: Mapping[str, Any]
    final_candidate: bool
    held: bool

    def prepare_poll(self, model_messages, turn_id, iterations):
        gate = self.completion_gate
        poll_target = gate.get("pollTarget") if gate.get("reason") == "tool_poll_required" else None
        # A model-marked successful reply is already an authored result;
        # retain it before the host-owned poll route can replace the
        # terminal plan. Explicitly incomplete candidates stay held.
        if (
            self.final_candidate and not self.held
            and ensure_dict(self.plan.get("completionClaim") or self.plan.get("completion_claim")).get("satisfied") is True
        ):
            runtime_events.remember_model_messages(
                model_messages, self.plan, turn_id=turn_id, iteration=iterations,
                from_planner=True,
            )
        return poll_target

    def pagination(self, task_loop, reminded_pagination_ids):
        pagination_info = task_loop.unfinished_pagination_info(settled=(
            self.assessment.get("nextStep") == "done" and not self.completion_gate
            and not self.held and not self.plan.get("todoCompletionAdvisory")
            and ensure_dict(self.plan.get("completionClaim") or self.plan.get("completion_claim")).get("satisfied") is not False
        )) if self.final_candidate else None
        pagination_key = str((pagination_info or {}).get("actionId") or "")
        pagination_terminal_exception = (
            self.completion_gate.get("status") in {"failed", "unknown", "needs_user_action"}
            or self.completion_gate.get("reason") in {
                "tool_observation_unavailable", "tool_poll_timeout", "user_adjustment_handoff",
                "user_adjustment_stop_unconfirmed",
            }
        )
        needs_pagination_reminder = bool(
            self.final_candidate
            and not self.plan.get("outputTruncation")
            and pagination_info is not None
            and pagination_key
            and pagination_key not in reminded_pagination_ids
            and not pagination_terminal_exception
        )
        return pagination_info, pagination_key, needs_pagination_reminder

    def publish(self, model_messages, publish_model_messages, turn_id, iterations, *, needs_pagination_reminder):
        failed_final = (
            (ensure_dict(self.plan.get("completionClaim")).get("satisfied") is False
             and self.completion_gate.get("status") == "failed")
            or (self.assessment.get("nextStep") == "done"
                and ensure_dict(self.assessment.get("task")).get("status") == "failed")
        )
        if not self.held and not needs_pagination_reminder:
            runtime_events.remember_model_messages(
                model_messages, self.plan, turn_id=turn_id, iteration=iterations,
                from_planner=True,
            )
            publish_model_messages(
                model_messages.values(),
                final_status="output_length_limit" if self.plan.get("outputTruncation") else "failed" if failed_final else "done",
            )
        else:
            publish_model_messages(
                (item for item in model_messages.values() if item.get("phase") == "commentary"),
                final_status="progress",
            )


def owned_poll_state(payload, poll_arguments, shell_poll, job_poll_state):
    if shell_poll:
        process = ensure_dict(ensure_dict(payload.get("result")).get("session"))
        if process.get("sessionId") != poll_arguments["sessionId"]:
            return ""
        if process.get("status") == "running":
            return "input" if process.get("waitingForInput") else "pending"
        return "terminal" if process.get("status") in {
            "finished", "timed_out", "killed", "termination_failed",
        } else ""
    return job_poll_state(payload, poll_arguments.get("jobId", poll_arguments.get("job_id")))


def record_pending_poll(poll_tool, observed, expired, steps):
    outcome = ensure_dict(observed.get("outcome"))
    if expired:
        outcome = settlement.timed_out_tool_observation(outcome)
    row = {"kind": "skill", "tool": poll_tool, "status": "pending",
           "result": observed.get("result"), "outcome": outcome}
    steps.append({**row, "index": len(steps)})
    return row


def record_terminal_poll(poll_route, observed, task_loop, steps, loop_state, append_timeline_event, clock):
    poll_tool, poll_arguments, _ = poll_route
    action = task_loop.record_action(
        kind="skill", tool=poll_tool, arguments=poll_arguments, raw_result=observed,
        outcome=ensure_dict(observed.get("outcome")),
    )
    result = observed.get("result")
    row = {"tool": poll_tool, "kind": "skill", "status": observed.get("status"),
           "result": result, "outcome": action["outcome"], "actionId": action["actionId"]}
    steps.append({**row, "index": len(steps)})
    loop_state.append(row)
    append_timeline_event(
        "tool_result", label=poll_tool, tool=poll_tool, action_id=action["actionId"],
        status=action["outcome"]["status"], summary=action["outcome"].get("summary") or "",
        capture_result=result, timing=clock.tool_timing(),
    )
    return row


def append_poll_observation(native_turn, projection, row):
    native_turn.append_hidden(
        "Runtime status observation (data): "
        + context_assembly.complete_model_information(projection, row, native_contract=True)
    )


def remind_pending_job(poll_target, loop_state, native_turn):
    if loop_state and loop_state[-1].get("pendingJobToRead") == poll_target:
        return False
    notice = f"作业 {poll_target} 仍在运行。请用已注册的只读状态工具查询原作业。"
    loop_state.append({"kind": "verification", "pendingJobToRead": poll_target,
                       "outcome": {"status": "pending", "summary": notice}})
    if native_turn is not None:
        native_turn.append_hidden(notice)
    return True
