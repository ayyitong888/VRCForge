"""Select proposed actions and prepare their arguments and rejection feedback."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from backend.agent import completion_feedback
from backend.approval.checkpoints import is_unity_project_root
from backend.common.values import ensure_dict, ensure_list


def unstarted_change():
    """An idle conversation has no business action to dispatch or approve."""
    reason = "The current turn has not started a change. Previous tasks were not resumed."
    return {
        "ok": False, "status": "not_executed", "reason": reason,
        "toolRoutingStarted": False, "mutationStarted": False, "committed": False,
        "outcome": {"status": "not_executed", "summary": reason, "commitState": "not_started"},
    }


def selects_write(plan, tool_for_name, has_write_handler) -> bool:
    planned_tool_name = str(plan.get("writeTool") or plan.get("skillTool") or "").strip()
    planned_tool = tool_for_name(planned_tool_name)
    return bool(
        plan.get("enterExecution")
        or has_write_handler(planned_tool_name)
        or (planned_tool is not None and planned_tool.write)
    )


@dataclass(frozen=True)
class ShellStep:
    command: str
    options: dict[str, Any]
    unity_project_access: bool
    bound_project: str
    workspace_root: str
    cwd: str


def prepare_shell(plan, command, params, dispatch, general_write_roots, shell, clock) -> ShellStep:
    project_root = dispatch.project_root
    project_context_active = dispatch.project_context_active
    # Caller-supplied shell text is only an argument source after the
    # Provider has independently selected the Shell action.  It must
    # never bypass a failed/missing Provider plan and create an
    # approval on its own.
    shell_step_params = dict(ensure_dict(plan.get("shellParams")))
    shell_step_params.pop("command", None)  # Dispatch always uses the selected Shell command.
    unity_shell_access = "unity_project_access" in ensure_list(plan.get("toolCapabilities"))
    general_shell_root = general_write_roots[0] if general_write_roots else ""
    bound_shell_project = (
        project_root if project_context_active and is_unity_project_root(Path(project_root)) else ""
    )
    shell_workspace_root = (
        bound_shell_project
        or params.get("workspace_root")
        or params.get("workspaceRoot")
        or (str(shell.default_workspace_root) if project_context_active else general_shell_root)
    )
    shell_cwd = shell_step_params.get("cwd") or params.get("cwd") or shell_workspace_root
    shell_protection_scope = ""
    if command:
        clock.mark("prepare.action")
        shell_protection_scope = str(
            shell.classify(
                {
                    **shell_step_params,
                    "command": command,
                    "cwd": shell_cwd,
                    "workspace_root": shell_workspace_root,
                    "projectRoot": project_root if project_context_active else "",
                },
                unity_project_access=unity_shell_access,
                bound_project_root=bound_shell_project or None,
            ).get("protectionScope")
            or ""
        )
        clock.mark("prepare.shellClassify")
    if (
        command
        and shell_protection_scope != "unity_project"
    ):
        # Host commands use the same Shell lane in every chat. Freeze
        # the effective defaults before deriving action identity,
        # completion requirements, execution, and the async task seed.
        shell_step_params.setdefault("yieldMs", 10_000)
        shell_step_params.setdefault("timeout", 30 * 60)
    return ShellStep(
        command=command,
        options=shell_step_params,
        unity_project_access=unity_shell_access,
        bound_project=bound_shell_project,
        workspace_root=shell_workspace_root,
        cwd=shell_cwd,
    )


def action_kind(plan, command) -> str | None:
    if command:
        return "shell"
    if plan.get("writeNeeded") and plan.get("writeTool"):
        return "write"
    if plan.get("skillNeeded") and plan.get("skillTool"):
        return "skill"
    return None


def record_pagination_reminder(pagination_info, loop_state, plan, native_binding, native_turn) -> None:
    page_state = {"hasMore": True, **{key: pagination_info[key]
                  for key in ("cursor", "remainingPages", "nextRequest")
                  if pagination_info.get(key) is not None}}
    reminder_summary = "More results are available. Use nextRequest if the remaining results are relevant."
    loop_state.append(
        {
            "tool": "runtime_pagination_reminder",
            "kind": "verification",
            "status": "reminded",
            "outcome": {
                "status": "ok",
                "summary": reminder_summary,
                **page_state,
                "verification": {"state": "not_required", "checks": []},
            },
        }
    )
    if native_binding and not plan.get("nativeCallIds"):
        native_turn.append_hidden("Runtime pagination notice (data): " + json.dumps(page_state, ensure_ascii=False))


def record_incomplete_reply(
    plan, loop_state, incomplete_reply_reason, guidance, exhausted_incomplete, planner_observe, task_loop,
) -> dict[str, Any] | None:
    # A budget boundary can settle this plan before another sample.
    # Keep the rejected tool call paired in native history only.
    plan.update(reply="", summary="", publicMessages=[], completionClaim={"satisfied": False})
    loop_state.append({
        "kind": "runtime_completion_feedback",
        "tool": "vrcforge_runtime_action",
        "status": "incomplete" if exhausted_incomplete else "not_executed",
        **({"nativeCallIds": list(plan.get("nativeCallIds") or [])} if plan.get("nativeCallIds") else {}),
        "outcome": {
            "status": "incomplete",
            "summary": "The proposed final response did not resolve the recorded issues.",
            "why": incomplete_reply_reason,
            "next": guidance,
        },
    })
    if exhausted_incomplete:
        return {
            **plan,
            "completionGate": {
                "status": "pending",
                "reason": "native_incomplete_reply_limit",
            },
            "businessStatus": completion_feedback.incomplete_status(
                incomplete_reply_reason, guidance, planner_observe, task_loop.task_id,
            ),
            "reason": "native_incomplete_reply_limit",
            "nextStep": "paused",
            "continueLoop": False,
            "task": task_loop.snapshot("paused"),
        }
    return None


@dataclass(frozen=True)
class PolicyRejection:
    tool: str
    kind: str
    owner: str
    reason: str

    def record(
        self, plan, shell_step: ShellStep, loop_state, steps, repeated_failure_guard, normalize_result,
    ) -> dict[str, Any] | None:
        blocked_outcome = normalize_result(
            {
                "ok": False,
                "status": "blocked",
                "error": {
                    "type": "skill_policy",
                    "code": self.reason,
                    "likelyCauses": [f"The {self.owner} restricts this operation."],
                    "nextActions": ["Respect the active restrictions. Use a permitted operation or report the blocked work."],
                    "retryable": True,
                },
            },
            fallback_summary=f"The {self.owner} does not allow that tool.",
            write=self.kind in {"write", "shell"},
        )
        loop_state.append(
            {
                "tool": self.tool,
                "kind": self.kind,
                "status": "blocked",
                "outcome": blocked_outcome,
            }
        )
        steps.append(
            {
                "index": len(steps),
                "kind": "policy",
                "tool": self.tool,
                "summary": blocked_outcome.get("summary") or "",
                "status": "blocked",
            }
        )
        policy_arguments = (
            plan.get("writeParams") if self.kind == "write"
            else plan.get("skillParams") if self.kind == "skill"
            else {"command": shell_step.command, "shellParams": shell_step.options}
        )
        if repeated_failure_guard.record_failure(
            self.tool, policy_arguments, "skill_policy:" + self.reason,
        ):
            steps[-1]["loopSuppressed"] = True
            return {
                **plan,
                "summary": "Repeated Skill policy rejection was suppressed.",
                "businessStatus": {"code": "skill_action_rejected", "message":
                    f"VRCForge stopped after the {self.owner} rejected the same action three times."},
                "nextStep": "loop_suppressed",
                "loopSuppression": repeated_failure_guard.snapshot(),
            }
        return None


def policy_rejection(plan, action_kind, catalog_view, task_loop, tool_for_name=None, has_write_handler=None) -> PolicyRejection | None:
    policy_tool = (
        "vrcforge_execute_shell"
        if action_kind == "shell"
        else str(plan.get("writeTool") or plan.get("skillTool") or "").strip()
    )
    if not catalog_view.allows(policy_tool):
        return PolicyRejection(policy_tool, action_kind, "declared sub-agent role", "sub_agent_tool_not_allowed")
    if (action_kind in {"shell", "write"} or plan.get("writeNeeded") is True
            or (has_write_handler and has_write_handler(policy_tool))):
        reason = task_loop.skill_policy_block_reason(policy_tool, is_write=True)
    else:
        definition = tool_for_name(policy_tool) if tool_for_name else None
        reason = task_loop.skill_policy_block_reason(definition or policy_tool)
        # Knowledge activations are session operations, not registered tool handlers.
        # An activation flag alone cannot establish that an unknown target is safe.
        if (definition is None and reason == "skill_read_only_tool_status_unknown"
                and ensure_dict(plan.get("skillParams")).get("activate") is True
                and any(skill.name == policy_tool and skill.enabled and skill.available
                        and not skill.disable_model_invocation and (skill.instruction_only or skill.skill_type == "group")
                        for skill in catalog_view.read("execution").skills)):
            reason = ""
    if reason:
        return PolicyRejection(policy_tool, action_kind, "loaded Skill", reason)
    return None


def planned_call(plan, action_kind, shell_step: ShellStep) -> tuple[str, dict[str, Any]]:
    if action_kind == "shell":
        planned_tool = "shell"
    else:
        planned_tool = str(plan.get("writeTool") or plan.get("skillTool") or "")
    planned_arguments: dict[str, Any] = (
        dict(ensure_dict(plan.get("writeParams")))
        if action_kind == "write"
        else dict(ensure_dict(plan.get("skillParams")))
        if action_kind == "skill"
        else {"command": shell_step.command, **shell_step.options}
    )
    return planned_tool, planned_arguments
