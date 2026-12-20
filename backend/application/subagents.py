"""Start delegated tasks, deliver their results, and reconcile saved continuations."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from backend.common.paths import authorized_path
from backend.common.values import ensure_dict
from dashboard_api_models import SubAgentCreateRequest, SubAgentHandoffAckRequest, SubAgentMergeRequest
from general_agent_tools import extract_explicit_local_roots
from provider_protocol_negotiation import effective_reasoning_effort
from sub_agent_collaboration_service import SubAgentCollaborationService


if TYPE_CHECKING:
    from backend.agent.turn_scope import TurnScope
    from backend.providers.configuration_service import ProviderConfigurationService


def recover_blocked_worker(read_events: Callable, list_approvals: Callable,
                           session_id: str, task_id: str) -> dict[str, Any] | None:
    """Recover a final report mistaken for a wait because of a past approval ID."""
    rows = read_events(session_id=session_id, client_turn_id=task_id, limit=1,
                       predicate=lambda row: row.get("event") in {
                           "runtime_turn_started", "runtime_turn_completed", "runtime_turn_parked",
                           "runtime_turn_waiting_user"})
    if not rows:
        return None
    row = rows[0]
    plan = ensure_dict(ensure_dict(row.get("chatTurnFields")).get("plan"))
    if (row.get("event") != "runtime_turn_completed" or row.get("status") != "blocked"
            or plan.get("nextStep") != "done" or not isinstance(plan.get("reply"), str) or not plan["reply"].strip()
            or plan.get("completionGate") or not row.get("updatedAt") or not row.get("approvalIds")):
        return None
    if any(a.get("id") in row["approvalIds"] and a.get("status") in {"pending", "approved", "applying"}
           for a in list_approvals()):
        return None
    failure = next((issue for step in reversed(row.get("steps") or []) if step.get("status") == "failed"
                    for issue in step.get("issues") or [] if issue.get("code")), None)
    code = failure["code"] if failure else "sub_agent_blocked"
    return {"updatedAt": row["updatedAt"], "plan": {"reply": plan["reply"],
            "hardError": {"code": code, "message": (failure or {}).get("message") or code}}}


def _package_input_error(
    role: str, params: dict[str, Any], read_roots: tuple[str, ...] | None = None,
) -> str:
    if role not in {"outfit_package_inspection", "outfit_import_plan_review"}:
        return ""
    path = params.get("packagePath")
    if role == "outfit_package_inspection" and not path:
        path = params.get("package_path")
    if not isinstance(path, str) or not path.strip():
        return f"{role} requires params.packagePath. Pass one package or folder per call. No worker was started."
    if read_roots is not None:
        try:
            authorized_path(path.strip(), read_roots)
        except (OSError, ValueError) as exc:
            return f"{role} params.packagePath: {exc} No worker was started."
    return ""


def create_task(tasks: SubAgentCollaborationService, request: SubAgentCreateRequest) -> dict[str, Any]:
    worker_params = {**request.params, **request.model_dump(
        include={"provider", "model", "thinking_level",
                 "system_prompt", "max_steps", "selected_materials"},
        by_alias=True, exclude_unset=True)}
    worker_params.pop("_taskSeed", None)
    if error := _package_input_error(request.role.strip(), worker_params):
        raise ValueError(error)
    explicit_package = str(worker_params.get("packagePath") or worker_params.get("package_path") or "").strip()
    return tasks.create_task(
        role=request.role,
        task=request.task,
        display_name=request.display_name,
        parent_chat_id=request.parent_chat_id,
        parent_session_id=request.parent_session_id,
        project_path=request.project_path,
        params=worker_params,
        general_read_roots=tuple(
            root for root in (request.project_path, *extract_explicit_local_roots(request.task), explicit_package)
            if root
        ),
    )


async def merge_task(
    tasks: SubAgentCollaborationService, broadcast: Callable[[str, Any], Awaitable[None]],
    task_id: str, request: SubAgentMergeRequest,
) -> dict[str, Any]:
    payload = tasks.merge_task(
        task_id, decision=request.decision, chat_id=request.chat_id, expected_revision=request.expected_revision,
    )
    if payload.get("ok"):
        await broadcast("subAgentTasks", tasks.list_tasks())
    return payload


async def acknowledge_handoff(
    tasks: SubAgentCollaborationService, broadcast: Callable[[str, Any], Awaitable[None]],
    task_id: str, request: SubAgentHandoffAckRequest,
) -> dict[str, Any]:
    payload = tasks.acknowledge_handoff(task_id, expected_revision=request.expected_revision)
    if payload.get("ok"):
        await broadcast("subAgentTasks", tasks.list_tasks())
    return payload


@dataclass
class SubAgentActions:
    tasks: SubAgentCollaborationService
    scope: TurnScope
    child_catalog: Callable | None = None

    def capabilities(self, task):
        profile = task.get("toolProfile", "read-only")
        allowed = task.get("tools")
        worker = profile == "execution" and task.get("handler") == "llm_worker"
        desktop = False
        if worker and allowed is None and self.child_catalog:
            catalog = self.child_catalog(bool(task.get("projectPath")))
            desktop = any(t.runtime_name == "vrcforge_agent_desktop_action"
                          and (not t.requires_user_activation or catalog.computer_use_model_invocable)
                          for t in catalog.visible_tools)
        return {"toolProfile": profile, "tools": allowed, "desktop": desktop,
                **({} if desktop else {"desktopReason": "Desktop control is unavailable in this child tool profile or active catalog."})}

    def delegate(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Create one task-linked worker without exposing its task seed."""

        arguments = dict(params or {})
        task_seed, runtime_session_id = self.scope.consume_runtime_task_link(arguments)
        if not task_seed or not runtime_session_id:
            return {"ok": False, "status": "failed", "error": "Delegating a sub-agent requires an active Agent turn."}
        read_roots = self.scope.runtime_subagent_read_roots()
        worker_params = {key: value for key, value in ensure_dict(arguments.get("params")).items()
                         if not key.startswith("_")}
        for key in ("provider", "model", "thinkingLevel",
                    "systemPrompt", "maxSteps", "selectedMaterials"):
            if key in arguments:
                worker_params[key] = arguments[key]
        role = str(arguments.get("role") or "").strip()
        if error := _package_input_error(role, worker_params, read_roots):
            return {"ok": False, "status": "not_executed", "error": error, "mutationStarted": False}
        worker_params["_taskSeed"] = task_seed
        created = self.tasks.create_task(
            role=role,
            task=str(arguments.get("task") or arguments.get("prompt") or "Review the selected scope."),
            display_name=str(arguments.get("displayName") or arguments.get("display_name") or ""),
            parent_chat_id=str(task_seed.get("parentChatId") or ""),
            parent_session_id=runtime_session_id,
            project_path=str(task_seed.get("projectRoot") or ""),
            params=worker_params,
            general_read_roots=read_roots,
        )
        task = ensure_dict(created.get("task"))
        return {
            "ok": True,
            "status": "running",
            "taskId": str(task.get("id") or ""),
            "task": task,
            "capabilities": self.capabilities(task),
            "summary": "The delegated sub-agent task is running.",
        }

    def resume(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        arguments = dict(params or {})
        task_seed, runtime_session_id = self.scope.consume_runtime_task_link(arguments)
        if not task_seed or not runtime_session_id:
            return {"ok": False, "status": "failed", "error": "Resuming a sub-agent requires its owning Agent turn."}
        read_roots = self.scope.runtime_subagent_read_roots()
        result = self.tasks.resume_task(
            str(arguments.get("taskId") or ""), task=str(arguments.get("task") or ""),
            display_name=arguments.get("displayName"), task_seed=task_seed, thinking_level=arguments.get("thinkingLevel"),
            general_read_roots=read_roots)
        if not result.get("ok") or result.get("mode") in {"steer", "followup"}:
            return result
        task = result["task"]
        return {"ok": True, "status": "running", "taskId": task["id"], "task": task,
                "capabilities": self.capabilities(task),
                "summary": "The existing sub-agent session is continuing with the new question."}


@dataclass
class SubAgentCompletion:
    resume_parent: Callable[..., Any]
    publish: Callable[..., Any]
    interrupt: Callable[..., Any]
    emit_log: Callable[..., Any]

    def task_finished(self, event: dict[str, Any]) -> None:
        """Project one durable worker terminal event back to its owning task."""

        try:
            continuation = self.resume_parent(event)
            if continuation is not None:
                self.publish(continuation)
        except Exception:  # noqa: BLE001 - the durable worker result remains available for handoff.
            self.interrupt(
                task_seed=(
                    dict(event.get("taskSeed"))
                    if isinstance(event.get("taskSeed"), dict)
                    else None
                ),
                continuation_source="sub_agent_finished",
                owned_id=str(event.get("subAgentTaskId") or ""),
                summary=(
                    "The delegated task continuation was interrupted after dispatch began. "
                    "Its result may already have affected later planning; inspect the task before retrying."
                ),
            )
            self.emit_log(
                "warn",
                "agent",
                "Sub-agent task continuation had a bounded warning.",
                {
                    "taskId": str(event.get("subAgentTaskId") or "")[:100],
                    "status": str(event.get("status") or "unknown")[:40],
                },
            )
            # The registry owns durable retry.  Propagate the failure so it keeps
            # this continuation pending instead of falsely recording delivery.
            raise


async def replay_sub_agent_parent_continuations(
    tasks: SubAgentCollaborationService, interrupt: Callable[..., Any],
    reconcile_shell: Callable[..., Any], reconcile_questions: Callable[..., Any], emit_log: Callable[..., Any],
) -> int:
    """Replay safe never-dispatched task continuations off first paint."""

    recovered = 0
    try:
        interrupted_sub_agents = await asyncio.to_thread(
            tasks.interrupted_parent_continuations
        )
        for event in interrupted_sub_agents:
            await asyncio.to_thread(
                interrupt,
                task_seed=(
                    dict(event.get("taskSeed"))
                    if isinstance(event.get("taskSeed"), dict)
                    else None
                ),
                continuation_source="sub_agent_finished",
                owned_id=str(event.get("subAgentTaskId") or ""),
                summary=(
                    "VRCForge restarted after this delegated task continuation was claimed. "
                    "Its result is ambiguous; inspect the task before retrying."
                ),
            )
    except Exception as exc:  # noqa: BLE001 - the task remains visibly interrupted.
        emit_log(
            "warn",
            "subagent",
            "Interrupted sub-agent continuation projection had a warning.",
            {},
        )
    try:
        shell_result = await asyncio.to_thread(
            reconcile_shell
        )
        recovered += int(shell_result.get("delivered") or 0)
    except Exception as exc:  # noqa: BLE001 - interrupted state remains durable.
        emit_log(
            "warn",
            "agent",
            "Shell task continuation reconciliation had a warning.",
            {},
        )
    try:
        await asyncio.to_thread(reconcile_questions)
    except Exception as exc:  # noqa: BLE001 - saved answers remain available after recovery failure.
        emit_log("warn", "agent", "Question task continuation reconciliation failed.", {"error": str(exc)})
    try:
        recovered += await asyncio.to_thread(
            tasks.replay_parent_continuations
        )
    except Exception as exc:  # noqa: BLE001 - pending state remains durable for the next process.
        emit_log(
            "warn",
            "subagent",
            "Sub-agent parent continuation replay had a warning.",
            {},
        )
    return recovered


def resolve_model_route(
    configuration: ProviderConfigurationService, provider: str, model: str,
    thinking_level: str | None = None, inherited: bool = False,
) -> tuple[str, str, str]:
    # Resolve the destination credentials before checking its own model catalog.
    config = configuration.resolve_session_config(
        provider=provider, model=model, inherit_reasoning=False, thinking_level=None,
    )
    level = (thinking_level if thinking_level is not None else configuration.current_api_config().thinking_level).strip().lower()
    if level in {"", "default", "off"}:
        return config.provider, config.model, ""
    level = effective_reasoning_effort(config.provider, config.model, level)
    supported = configuration.supported_reasoning_efforts(config)
    if level not in supported:
        if inherited or thinking_level is None:
            return config.provider, config.model, ""
        choices = ", ".join(supported) or "provider default only"
        raise ValueError(f"Reasoning variant '{level}' is not supported by {config.provider}/{config.model}; supported: {choices}.")
    return config.provider, config.model, level


def defer_cancelled_parent_delivery(event_loop: Callable[[], asyncio.AbstractEventLoop | None], deliver: Callable[[], None]) -> None:
    # The stopped worker is already durable. Startup replays pending delivery
    # when the dashboard loop is unavailable during shutdown.
    loop = event_loop()
    if loop is not None and loop.is_running():
        loop.call_soon_threadsafe(loop.run_in_executor, None, deliver)
