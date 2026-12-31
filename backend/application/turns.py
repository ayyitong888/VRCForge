"""Admit desktop and channel input and settle its durable queue lease."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import re
from typing import Any, Callable

from agent_runtime_event_projection import is_sub_agent_wait
from backend.agent.settlement import unconfirmed_followup
from backend.agent.turns import TurnEngine
from backend.application import approvals as approvals_application
from backend.application.goals import BackgroundGoalActions
from backend.application.turn_completion import TurnCompletion
from backend.common.values import ensure_dict
from backend.providers import errors as provider_errors, probe as provider_probe
from backend.providers.configuration_service import ProviderConfigurationService
from backend.sessions import (
    attachments,
    handoff as session_handoff_storage,
    project_index,
    timeline as run_timeline,
    transcripts,
)
from backend.sessions.queue import AGENT_RELAY_INPUT_PREFIX, cross_session_wake_chain
from backend.sessions.runs import AgentRuntimeRunLedger
from backend.tools.contracts import AgentGatewayError
from background_goal_delivery import BackgroundGoalDeliveryCoordinator, BackgroundGoalDeliveryError
from dashboard_api_models import AgentRuntimeCancelRequest, AgentRuntimeMessageRequest
from runtime_error_schema import runtime_error, runtime_error_from_exception, runtime_failure_channel
from runtime_queue_port import RuntimeQueuePort
from session_handoff_chat_port import ChatPortConflict


class TurnRequestError(Exception):
    def __init__(self, status_code: int, detail: dict[str, Any]):
        super().__init__(str(detail))
        self.status_code = status_code
        self.detail = detail


def agent_runtime_request_payload(
    runtime_request: AgentRuntimeMessageRequest,
) -> dict[str, Any]:
    bound_project = str(runtime_request.project_path or runtime_request.project_root or "").strip()
    project_type = runtime_request.project_type or ("unity" if bound_project else "general")
    return {
        "session_id": runtime_request.session_id,
        "chatId": runtime_request.chat_id,
        "clientTurnId": runtime_request.client_turn_id,
        "goalDeliveryId": runtime_request.goal_delivery_id,
        "message": runtime_request.message,
        "attachments": runtime_request.attachments,
        "shell_command": runtime_request.shell_command,
        "skill_tool": runtime_request.skill_tool,
        "skill_params": runtime_request.skill_params,
        "cwd": runtime_request.cwd,
        "workspace_root": runtime_request.workspace_root,
        "projectPath": runtime_request.project_path,
        "projectRoot": runtime_request.project_root,
        "projectType": project_type,
        "_projectType": project_type,
        "_projectContextActive": project_type == "unity" and bool(bound_project),
        "provider": runtime_request.provider,
        "providerLabel": runtime_request.provider_label,
        "model": runtime_request.model,
        "_requestedContextLimit": runtime_request.context_limit,
        "maxAgenticTurns": runtime_request.max_agentic_turns,
        "agentMode": runtime_request.agent_mode,
        **({"thinkingLevel": runtime_request.thinking_level}
           if runtime_request.agent_mode == "orchestrator" and runtime_request.thinking_level is not None else {}),
        "planMode": runtime_request.plan_mode,
        **({"subAgentRoute": runtime_request.sub_agent_route.model_dump(by_alias=True, exclude_none=True)}
           if runtime_request.sub_agent_route else {}),
        "history": runtime_request.history,
        "compactionRecovery": runtime_request.compaction_recovery,
        "_computerUseVisualTheme": runtime_request.computer_use_visual_theme,
        "_computerUseVisualAccent": runtime_request.computer_use_visual_accent,
    }


@dataclass
class AppTurns:
    engine: TurnEngine
    read_session: Callable
    runs: AgentRuntimeRunLedger
    queue: RuntimeQueuePort
    configuration: ProviderConfigurationService
    goal_coordinator: BackgroundGoalDeliveryCoordinator
    goals: BackgroundGoalActions
    approvals: Any
    events: Any
    completion: TurnCompletion
    notify_foreground: Callable[[dict], None] | None = None
    seed_handoff_progress: Callable[[str, str, list[dict[str, Any]]], None] | None = None

    async def execute(
        self,
        runtime_request: AgentRuntimeMessageRequest,
        *,
        human_user_message: bool,
        browser_available: bool = False,
        desktop_foreground: bool = False,
    ) -> dict[str, Any]:
        def business_failure(status_code: int, detail: dict[str, Any]) -> TurnRequestError:
            return TurnRequestError(status_code=status_code, detail={**detail, "businessStatus": detail})

        runtime_params = agent_runtime_request_payload(runtime_request)
        replacement = {}
        if runtime_request.chat_id:
            native_refs = []
            runtime_params["compactionRecovery"] = await asyncio.to_thread(
                transcripts._read_chat_compaction_recovery, runtime_request.chat_id,
                str(runtime_request.project_path or runtime_request.project_root or "").strip(),
                runtime_request.compaction_recovery_refs, runtime_params.get("compactionRecovery") or [],
                runtime_request.session_id, native_refs, client_turn_id=runtime_request.client_turn_id,
                replacement=replacement,
            )
            runtime_params["compactionRecoveryRefs"] = native_refs
            if replacement and any(
                approvals_application.blocks_branch_replacement(entry, runtime_request.session_id)
                for entry in await asyncio.to_thread(self.approvals.list_approvals)
            ):
                raise business_failure(409, runtime_error(
                    "request_rejected", message="Resolve the outstanding approval in this session before editing or retrying.",
                ))
        # Composer uploads use the chat ID. Replies to an active question can
        # use that chat's runtime session ID. This scope is owned by the App runner.
        runtime_params["_attachmentInspectionOwners"] = tuple(
            value for value in ((runtime_request.chat_id or "").strip(), (runtime_request.session_id or "").strip()) if value
        )
        if human_user_message and runtime_request.attachments and runtime_params["_attachmentInspectionOwners"]:
            runtime_params["attachments"] = await asyncio.to_thread(
                attachments._vault_inline_runtime_images, runtime_request.attachments, runtime_params["_attachmentInspectionOwners"][0],
            )
        browser_requested = False
        browser_adult_confirmed = False
        agent_relay = str(runtime_request.client_turn_id or "").startswith(AGENT_RELAY_INPUT_PREFIX)
        if human_user_message and not agent_relay and not runtime_request.goal_delivery_id:
            # A relay keeps its provenance when the visible chat drains its queue.
            # Only the authenticated App route creates owner authorization. Internal
            # agent-forwarded dispatch reuses this runner without minting that marker.
            runtime_params["_humanUserMessageSource"] = {
                "source": "app_user_message",
                **replacement,
                "message": runtime_request.message,
                "sessionId": runtime_request.session_id or "",
                "clientTurnId": runtime_request.client_turn_id or "",
                "projectRoot": str(runtime_request.project_root or runtime_request.project_path or "").strip(),
            }
            command = re.fullmatch(r"/browser(?:\s+(.*))?", runtime_request.message.strip(), flags=re.DOTALL)
            if command:
                task = (command[1] or "").strip()
                adult = re.fullmatch(r"--18-plus(?:\s+(.*))?", task, flags=re.DOTALL)
                if adult:
                    browser_adult_confirmed = True
                    task = (adult[1] or "").strip()
                if not task:
                    raise business_failure(400, {"code": "browser_task_missing", "message": "Add the browser task after /browser."})
                browser_requested = True
                runtime_params["message"] = task
        def take_session_handoff() -> str:
            if not (runtime_request.chat_id and runtime_request.session_id and runtime_request.client_turn_id):
                return ""
            project_root = str(runtime_params.get("projectRoot") or runtime_params.get("projectPath") or "").strip()
            try:
                context = session_handoff_storage._consume_handoff_context(
                    runtime_request.chat_id, runtime_request.client_turn_id, session_id=runtime_request.session_id,
                    project_root=project_root,
                    initial_only=bool(wake_chain),
                )
            except (OSError, ChatPortConflict):
                # Leave the handoff pending when the local owner cannot be read.
                return ""
            if context and context.get("initialHandoff") and self.seed_handoff_progress:
                items = ensure_dict(context.get("payload")).get("unfinishedTodo")
                if isinstance(items, list) and items:
                    try:
                        self.seed_handoff_progress(runtime_request.session_id, project_root, items)
                    except (AgentGatewayError, OSError):
                        # Keep the exact handoff available in the prompt and card.
                        pass
            return str((context or {}).get("promptPrefix") or "")

        wake_chain: tuple[str, ...] = ()
        followup_claim_token = ""
        runtime_returned = False
        pause_followup = False
        admission_rejected = False
        deferred_for_child = False
        if runtime_request.followup_queue_id:
            not_ready = {"code": "followup_queue_not_ready", "message": "The queued message is not ready to run."}
            followup_lane_id = runtime_request.followup_lane_id or runtime_request.session_id
            if not followup_lane_id or not runtime_request.client_turn_id:
                raise business_failure(409, not_ready)
            claimed = await asyncio.to_thread(
                self.queue.claim_runtime_followups,
                session_id=followup_lane_id,
                owner_id=f"app:{runtime_request.client_turn_id}",
                queue_id=runtime_request.followup_queue_id,
                expected_input={
                    "runtimeSessionId": runtime_request.session_id, "chatId": runtime_request.chat_id,
                    "clientTurnId": runtime_request.client_turn_id, "message": runtime_request.message,
                    "attachments": runtime_request.attachments,
                },
                limit=1,
            )
            if not claimed:
                raise business_failure(409, not_ready)
            queued = claimed[0]
            followup_claim_token = str(queued.get("claimToken") or "")
            queued_session_id = str(queued.get("runtimeSessionId") or "").strip()
            wake_chain = cross_session_wake_chain(queued.get("crossSessionWakeChain"), queued_session_id)
            request_root = str(runtime_request.project_root or runtime_request.project_path or "").strip()
            queued_root = str(queued.get("projectRoot") or "").strip()
            if wake_chain and (not agent_relay or queued.get("chatId") != runtime_request.chat_id
                    or queued.get("sessionId") != followup_lane_id
                    or project_index.normalize_chat_project_key(queued_root) != project_index.normalize_chat_project_key(request_root)):
                await asyncio.to_thread(
                    self.queue.release_runtime_followup, runtime_request.followup_queue_id,
                    followup_lane_id, followup_claim_token, keep_pending=True,
                )
                raise business_failure(409, not_ready)
            if not agent_relay:
                runtime_params["_followupQueueId"] = runtime_request.followup_queue_id
            # Replay retains the user's mode when this input was queued, including
            # after restart; a new composer's default cannot change that task.
            # Old rows have only planMode. Their local transcript can still supply
            # an orchestrator selection that the former queue transport omitted.
            mode = queued.get("agentMode")
            if not mode:
                mode = "plan" if queued.get("planMode") else (
                    "orchestrator" if runtime_params.get("agentMode") == "orchestrator" else "execute"
                )
            runtime_params["agentMode"] = mode
            runtime_params["planMode"] = mode == "plan"
            if mode == "orchestrator":
                for key in ("provider", "providerLabel", "model", "thinkingLevel"):
                    if queued.get(key) is not None:
                        runtime_params[key] = queued[key]
            else:
                runtime_params.pop("thinkingLevel", None)
            if queued.get("agentMode") or mode != "orchestrator":
                runtime_params.pop("subAgentRoute", None)
            if mode != "plan" and queued.get("subAgentRoute"):
                runtime_params["subAgentRoute"] = queued["subAgentRoute"]
            if wake_chain:
                runtime_params["message"] = queued["message"]
                runtime_params["projectRoot"] = runtime_params["projectPath"] = queued_root
                runtime_params["projectType"] = runtime_params["_projectType"] = queued["projectType"]
                runtime_params["_projectContextActive"] = queued["projectType"] == "unity" and bool(queued_root)
        try:
            if followup_claim_token and agent_relay:
                # The target may have settled before the previous holder could ACK.
                # A verified exact-turn receipt consumes this lease without replay.
                recovered = await asyncio.to_thread(
                    self.read_session,
                    runtime_request.session_id or "",
                    client_turn_id=runtime_request.client_turn_id or "",
                )
                if recovered.get("status") in {"completed", "failed"}:
                    runtime_returned = True
                    response = recovered.get("response")
                    if isinstance(response, dict) and response:
                        return response
                    return {"ok": False, "status": "failed", "sessionId": runtime_request.session_id,
                            "clientTurnId": runtime_request.client_turn_id}
            if runtime_request.goal_delivery_id:
                provider, base_url = provider_probe.background_goal_provider_endpoint(
                    runtime_request.provider, self.configuration.current_api_config(),
                )
                payload = await self.goal_coordinator.execute(
                    delivery_id=runtime_request.goal_delivery_id,
                    begin_params={
                        "clientTurnId": runtime_request.client_turn_id,
                        "provider": runtime_request.provider,
                        "providerLabel": runtime_request.provider_label,
                        "model": runtime_request.model,
                    },
                    runtime_params=runtime_params,
                    agent_name=runtime_request.agent_name,
                    provider=provider,
                    base_url=base_url,
                )
            else:
                browser_options = {}
                if browser_requested:
                    browser_options = {"browser_requested": True, "browser_adult_confirmed": browser_adult_confirmed}
                elif browser_available:
                    browser_options = {"browser_available": True}
                payload = await asyncio.to_thread(
                    self.engine.run_turn,
                    runtime_params,
                    agent_name=runtime_request.agent_name,
                    **({"desktop_foreground": True} if desktop_foreground and not agent_relay and not browser_requested else {}),
                    **({"wake_chain": wake_chain} if wake_chain else {}),
                    **({"take_session_handoff": take_session_handoff}
                       if runtime_request.chat_id and (
                           (human_user_message and not agent_relay)
                           or (wake_chain and str(runtime_request.session_id or "").startswith("session-handoff-"))
                       ) else {}),
                    **browser_options,
                )
            runtime_returned = True
            pause_followup = bool(runtime_params.get("_followupQueueId")) and unconfirmed_followup(payload)
            payload = self.completion.attach(payload)
        except BackgroundGoalDeliveryError as exc:
            raise business_failure(exc.status_code, runtime_error("request_rejected", message=str(exc.detail)[:400])) from exc
        except AgentGatewayError as exc:
            admission_rejected = getattr(exc, "runtime_admitted", None) is False
            deferred_for_child = admission_rejected and exc.cause_code == "sub_agent_parent_delivery_pending"
            detail = {"code": exc.cause_code, "message": str(exc)}
            if admission_rejected and followup_claim_token:
                code = "followup_queue_not_ready" if deferred_for_child else "followup_admission_rejected"
                detail = {"code": code, "message": str(exc)}
            raise business_failure(exc.status_code, detail) from exc
        except (ConnectionError, TimeoutError, provider_errors.RuntimePlannerProviderTimeoutError) as exc:
            code, message, status_code = (
                ("provider_timeout", "The runtime request timed out.", 504)
                if isinstance(exc, (TimeoutError, provider_errors.RuntimePlannerProviderTimeoutError))
                else ("provider_connection_failed", "The runtime connection was lost.", 502)
            )
            raise TurnRequestError(status_code=status_code, detail=runtime_failure_channel(code, message=message)) from exc
        except Exception as exc:
            admission_rejected = getattr(exc, "runtime_admitted", None) is False
            if admission_rejected and followup_claim_token:
                detail = {"code": "followup_admission_rejected", "message": str(exc)}
                raise business_failure(500, detail) from exc
            raise
        finally:
            followup_lane_id = runtime_request.followup_lane_id or runtime_request.session_id
            if runtime_request.followup_queue_id and followup_lane_id and followup_claim_token:
                try:
                    if admission_rejected or pause_followup:
                        await asyncio.to_thread(
                            self.queue.release_runtime_followup, runtime_request.followup_queue_id,
                            followup_lane_id, followup_claim_token,
                            **({"keep_pending": True} if deferred_for_child else {}),
                        )
                    elif runtime_returned:
                        await asyncio.to_thread(self.queue.ack_runtime_followup, runtime_request.followup_queue_id, followup_lane_id, followup_claim_token)
                    else:
                        recovery = await asyncio.to_thread(
                            self.read_session,
                            runtime_request.session_id or "",
                            client_turn_id=runtime_request.client_turn_id or "",
                        )
                        if recovery.get("status") in {"completed", "failed"}:
                            settle = (self.queue.release_runtime_followup if not agent_relay
                                      and unconfirmed_followup(ensure_dict(recovery.get("response")))
                                      else self.queue.ack_runtime_followup)
                            await asyncio.to_thread(settle, runtime_request.followup_queue_id, followup_lane_id, followup_claim_token)
                except (OSError, AgentGatewayError):
                    pass
            if not deferred_for_child:
                self.completion.notify_available()
        try:
            terminal_event = await asyncio.to_thread(
                self.runs.read_terminal_continuation,
                session_id=str(payload.get("sessionId") or payload.get("session_id") or ""),
                client_turn_id=str(payload.get("clientTurnId") or ""),
                turn_id=str(payload.get("turnId") or payload.get("turn_id") or ""),
                include_parked=True,
            )
        except AgentGatewayError:
            # A transient read failure cannot discard the already-completed HTTP
            # response. Subsequent exact timeline polling can retry the read.
            terminal_event = None
        await self.events.broadcast("agentRuntimeTurn", run_timeline._desktop_turn(terminal_event or payload))
        if self.notify_foreground and not is_sub_agent_wait(ensure_dict(payload.get("plan"))):
            self.notify_foreground(payload)
        await self.events.broadcast(
            "agentRuntimeRuns",
            await asyncio.to_thread(
                self.runs.list_runs,
                limit=30,
                session_id=payload.get("sessionId") or payload.get("session_id") or "",
                include_details=False,
            ),
        )
        await self.events.broadcast("agentApprovals", {"approvals": [approvals_application.display_approval(row) for row in self.approvals.list_approvals()]})
        if runtime_request.goal_delivery_id:
            await self.goals.broadcast_background_goal_state({})
        return payload

    async def issue_journey(self, request: AgentRuntimeMessageRequest) -> dict[str, Any]:
        payload = await self.execute(request, human_user_message=True)
        receipt = payload.get("harnessJourneyReceipt")
        if not isinstance(receipt, dict):
            raise TurnRequestError(409, {
                "code": "journey_not_terminal",
                "message": "The Runtime task has not produced an authenticated terminal journey yet.",
            })
        return {"ok": True, "receipt": receipt}

    async def cancel(
        self,
        cancel_request: AgentRuntimeCancelRequest, defer_cleanup: Callable,
    ) -> dict[str, Any]:
        params = {
            "session_id": cancel_request.session_id,
            "turnId": cancel_request.turn_id,
            "clientTurnId": cancel_request.client_turn_id,
            "reason": cancel_request.reason,
        }
        try:
            payload = self.engine.cancellation.try_signal_owned_stop(params, defer_cleanup=defer_cleanup)
            if payload is None:
                payload = await asyncio.to_thread(
                    self.engine.cancellation.request_runtime_cancel, params, defer_cleanup=defer_cleanup,
                )
        except AgentGatewayError as exc:
            raise TurnRequestError(exc.status_code, runtime_error_from_exception("agent_runtime_request_failed", exc, message=str(exc))) from exc
        if isinstance(continuation := payload.get("continuationEvent"), dict):
            await asyncio.to_thread(self.completion.publish, continuation)
        if payload.get("dispatchStopped") is True:
            self.events.broadcast_from_sync("agentRuntimeCancel", payload)
            return payload
        await self.events.broadcast("agentRuntimeCancel", payload)
        await self.events.broadcast(
            "agentRuntimeRuns",
            await asyncio.to_thread(
                self.runs.list_runs,
                limit=30,
                session_id=cancel_request.session_id or "",
                include_details=False,
            ),
        )
        return payload
