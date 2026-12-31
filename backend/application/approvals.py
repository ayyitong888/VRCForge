"""Application orchestration for approval projections and restore requests."""
from __future__ import annotations

import asyncio
import copy
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeVar

from agent_runtime_event_projection import is_sub_agent_wait
from background_goal_delivery import BackgroundGoalDeliveryError
from backend.common.redaction import _redact_dashboard_text
from backend.common.values import ensure_dict, public_runtime_payload
from backend.sessions import timeline as run_timeline
from backend.tasks.goals import AgentGoalServiceError
from backend.tools.contracts import AgentGatewayError
from backend.unity.transaction_contract import public_transaction_receipt
from chat_display_projection import display_approval, pick, public_result, shell_summary
from runtime_error_schema import runtime_error, runtime_error_from_exception

if TYPE_CHECKING:
    from agent_shell_service import AgentShellService
    from background_goal_delivery import BackgroundGoalDeliveryCoordinator
    from backend.agent.continuations import RuntimeContinuations
    from backend.application.goals import BackgroundGoalActions
    from backend.application.turn_completion import TurnCompletion
    from backend.approval.transactions import AgentApprovalTransactionService
    from backend.sessions.runs import AgentRuntimeRunLedger
    from backend.tasks.goals import AgentGoalService
    from dashboard_api_models import AgentApprovalRevisionRequest, AgentApprovalScopeRequest
    from desktop_computer_use_service import DesktopComputerUseService


def blocks_branch_replacement(approval: dict[str, Any], session_id: str) -> bool:
    """Only a live approval or a resumable write still needs the original branch."""
    if session_id not in (approval.get("sessionId"), ensure_dict(approval.get("taskContext")).get("sessionId")):
        return False
    status = approval.get("status")
    if status == "partial":
        from unity_import_recovery import completed_import_readback_job
        return not completed_import_readback_job(approval.get("resultSummary"))
    return status in {"pending", "approved", "applying"}


_Delivery = TypeVar("_Delivery")


def broadcast_current_approvals(
    *, list_approvals: Callable[[], list[dict[str, Any]]], broadcast: Callable[..., _Delivery],
) -> _Delivery:
    return broadcast("agentApprovals", {"approvals": [display_approval(row) for row in list_approvals()]})


def public_approval_http_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Project approval responses without exposing native continuation state."""
    projected = public_runtime_payload(payload)
    if isinstance(projected, dict) and isinstance(projected.get("continuation"), dict):
        projected["continuation"] = run_timeline._desktop_turn(projected["continuation"])
    if isinstance(projected, dict) and isinstance(projected.get("execution"), dict):
        execution = projected["execution"]
        result = execution.get("result")
        approval_id = (projected.get("approval") or {}).get("id")
        brief = pick(execution, "ok status targetTool checkpoint executionId error")
        if isinstance(execution.get("next"), dict):
            brief["next"] = pick(execution["next"], "action instruction tool")
        if outcome := execution.get("outcome"):
            brief["outcome"] = pick(outcome, "status summary persistenceState")
        if isinstance(execution.get("taskCompletion"), dict):
            task = execution["taskCompletion"]
            resumed_task = ensure_dict(ensure_dict(payload.get("continuation")).get("task"))
            if resumed_task.get("status") and resumed_task.get("taskId") == task.get("taskId"):
                task = resumed_task
            brief["taskCompletion"] = pick(task, "taskId status")
        if isinstance(result, dict):
            brief["result"] = shell_summary(result) if "exitCode" in result and "command" in result else public_result(result)
            if result.get("unityReloadPending"):
                brief["result"].update(pick(result, "message recoveryId"))
            if "resolvedApplyRecoveries" in result:
                brief["result"]["resolvedApplyRecoveries"] = [pick(row, "id") for row in result["resolvedApplyRecoveries"] if isinstance(row, dict)]
            if approval_id:
                brief["detailRef"] = {"approvalId": approval_id}
        projected["execution"] = public_transaction_receipt(brief)
    if isinstance(projected, dict) and isinstance(projected.get("approval"), dict):
        projected["approval"] = display_approval(projected["approval"])
    return dict(projected) if isinstance(projected, Mapping) else {}


def request_agent_restore_last_backup(
    params: dict[str, Any], *, create_apply_request: Callable[[dict[str, Any]], dict[str, Any]]
) -> dict[str, Any]:
    kind = str(params.get("kind") or params.get("restoreKind") or "shader").strip().lower()
    arguments = dict(params)
    if kind in {"shader", "material", "materials"}:
        target_tool = "vrcforge_restore_shader_tuning"
    elif kind in {"blendshape", "blendshapes", "face"}:
        target_tool = "vrcforge_undo_blendshapes"
    else:
        raise RuntimeError("kind must be shader or blendshape.")
    arguments.pop("kind", None)
    arguments.pop("restoreKind", None)
    return create_apply_request(
        {
            "target_tool": target_tool,
            "arguments": arguments,
            "reason": f"Restore last {kind} backup requested by external agent.",
            "preview": {"kind": kind, "targetTool": target_tool},
        }
    )


APPROVAL_REVISION_REASON_CODES = frozenset({
    "wrong_arguments", "wrong_target", "insufficient_context", "policy_objection", "other",
})


class ApprovalDecisionError(Exception):
    """A decision was refused before a receipt could be returned."""

    def __init__(self, status_code: int, detail: str | dict[str, Any]) -> None:
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)

    @classmethod
    def from_error(cls, code: str, error, *, message: str = "") -> ApprovalDecisionError:
        return cls(error.status_code, runtime_error_from_exception(code, error, message=message or str(error)))


@dataclass(kw_only=True)
class ApprovalDecisions:
    transactions: AgentApprovalTransactionService
    desktop: DesktopComputerUseService
    goals: AgentGoalService
    shell: AgentShellService
    continuations: RuntimeContinuations
    runs: AgentRuntimeRunLedger
    events: Any
    goal_coordinator: BackgroundGoalDeliveryCoordinator
    background_goals: BackgroundGoalActions
    completion: TurnCompletion
    owns_external: Callable
    decide_external: Callable
    notify_pending: Callable
    emit_log: Callable

    async def external_decision(
        self, approval_id: str, decision: str, request: AgentApprovalScopeRequest | None,
    ) -> dict[str, Any]:
        if request and request.allow_future_category:
            raise ApprovalDecisionError(400, "External MCP approvals apply to this request only.")
        try:
            result = await asyncio.to_thread(
                self.decide_external,
                approval_id,
                decision,
                expected_project_root=(request.expected_project_root if request else "") or "",
                global_only=bool(request.global_only if request else True),
            )
        except AgentGatewayError as exc:
            raise ApprovalDecisionError.from_error("approval_request_failed", exc, message=_redact_dashboard_text(str(exc))) from exc
        self.notify_pending(result)
        return result

    def _announce_decision(self, result: dict[str, Any]) -> None:
        """The decision is durable before its tool or continuation starts."""
        if not result.get("ok"):
            return
        approval = ensure_dict(result.get("approval"))
        context = ensure_dict(approval.get("taskContext"))
        try:
            broadcast_current_approvals(
                list_approvals=self.transactions.list_approvals, broadcast=self.events.broadcast_from_sync,
            )
            if approval.get("status") == "approved" and context.get("clientTurnId"):
                self.events.broadcast_from_sync("agentRuntimeDelta", {
                    "sessionId": context.get("sessionId"),
                    "turnId": context.get("usageParentTurnId") or context.get("turnId"),
                    "clientTurnId": context["clientTurnId"],
                    "phase": "running_tool", "runningTool": approval.get("targetTool"),
                })
        except Exception as exc:  # The diagnostic log also uses the event bus.
            with suppress(Exception):
                self.emit_log("warn", "agent", "Could not announce the recorded approval decision.",
                              {"approvalId": approval.get("id"), "errorType": type(exc).__name__})

    async def publish(self, payload: dict[str, Any]) -> None:
        execution = ensure_dict(payload.get("execution"))
        approval = ensure_dict(payload.get("approval"))
        if payload.get("ok") and approval.get("targetTool") == "vrcforge_capture_screenshot":
            desktop_action = await asyncio.to_thread(
                self.desktop.settle_app_screenshot,
                str(approval.get("id") or ""),
                execution=execution,
                rejected=approval.get("status") == "rejected",
            )
            if desktop_action is not None:
                payload["desktopAction"] = desktop_action
                await self.events.broadcast("agentDesktopActions", self.desktop.list_desktop_actions(limit=30))
        await broadcast_current_approvals(list_approvals=self.transactions.list_approvals, broadcast=self.events.broadcast)
        continuation = ensure_dict(payload.get("continuation"))
        if continuation:
            continuation = self.completion.attach(continuation)
            persisted = self.completion.persist(continuation)
            if isinstance(continuation.get("harnessJourneyReceipt"), dict) and not isinstance(
                ensure_dict(persisted).get("harnessJourneyReceipt"),
                dict,
            ):
                continuation = dict(continuation)
                continuation.pop("harnessJourneyReceipt", None)
            payload["continuation"] = continuation
            delegated_wait = is_sub_agent_wait(ensure_dict(continuation.get("plan")))
            await self.events.broadcast("agentRuntimeTurn", run_timeline._desktop_turn(persisted or continuation))
            if not delegated_wait and self.completion.observe_continuation is not None:
                self.completion.observe_continuation(continuation)
            await self.events.broadcast(
                "agentRuntimeRuns",
                await asyncio.to_thread(
                    self.runs.list_runs,
                    limit=30,
                    session_id=continuation.get("sessionId") or continuation.get("session_id") or "",
                    include_details=False,
                ),
            )

    async def approve(
        self,
        approval_id: str,
        request: AgentApprovalScopeRequest | None = None,
    ) -> dict[str, Any]:
        if self.owns_external(approval_id):
            return await self.external_decision(approval_id, "approve", request)
        self.desktop.dismiss_unity_desktop_confirmation(approval_id)
        expected_project_root = (request.expected_project_root if request else "") or ""
        global_only = bool(request.global_only if request else True)

        def approve() -> dict[str, Any]:
            if request and request.allow_future_category:
                return self.transactions.approve_with_project_category_rule(
                    approval_id,
                    expected_project_root=expected_project_root,
                    global_only=global_only,
                )
            return self.transactions.approve(
                approval_id,
                expected_project_root=expected_project_root,
                global_only=global_only,
            )

        def execute_approved(approved: dict[str, Any]) -> dict[str, Any]:
            approval = approved.get("approval") if isinstance(approved, dict) else None
            if isinstance(approved, dict) and approved.get("alreadyApplied") and isinstance(approved.get("execution"), dict):
                return copy.deepcopy(approved["execution"])
            if not isinstance(approval, dict) or not approved.get("ok"):
                return {}
            self._announce_decision(approved)
            if approval.get("targetTool") == "vrcforge_shell_execute":
                return self.shell.execute_approved({"approval_id": approval_id})
            return self.transactions.apply_approved({"approval_id": approval_id})

        linked = await asyncio.to_thread(self.goals.agent_goal_delivery_for_approval, approval_id)
        linked_delivery = ensure_dict((linked or {}).get("delivery"))
        linked_delivery_id = str(linked_delivery.get("deliveryId") or "")

        if linked_delivery_id:
            try:
                approved, execution = await self.goal_coordinator.execute_approved_action(
                    delivery_id=linked_delivery_id,
                    approval_id=approval_id,
                    approve_operation=approve,
                    execute_operation=execute_approved,
                )
            except BackgroundGoalDeliveryError as exc:
                raise ApprovalDecisionError(exc.status_code, runtime_error("request_rejected", message=str(exc.detail)[:400])) from exc
            except (AgentGatewayError, AgentGoalServiceError) as exc:
                raise ApprovalDecisionError.from_error("approval_request_failed", exc) from exc
            payload = {
                "ok": bool(approved.get("ok")),
                "approval": approved.get("approval"),
                "execution": execution,
            }
            payload["goalDelivery"] = ensure_dict(execution).get("goalDelivery") or linked
        else:
            def approve_and_execute() -> dict[str, Any]:
                approved = approve()
                execution = execute_approved(approved)
                result = {
                    "ok": bool(approved.get("ok")),
                    "approval": approved.get("approval"),
                    "execution": execution or None,
                }
                if isinstance(approved, dict) and approved.get("alreadyApplied"):
                    return result
                terminal_approval = ensure_dict(ensure_dict(execution).get("approval"))
                if not terminal_approval:
                    terminal_approval = ensure_dict(approved.get("approval"))
                try:
                    continuation = self.continuations.resume_runtime_task_after_approval(
                        terminal_approval,
                        ensure_dict(execution),
                    )
                except Exception as exc:  # noqa: BLE001 - applied writes must remain visible.
                    self.emit_log(
                        "error",
                        "agent",
                        "Task continuation failed after an approved write.",
                        {"approvalId": approval_id, "errorType": type(exc).__name__},
                        essential=True,
                    )
                    result["continuationError"] = (
                        "The write transaction finished, but the original task could not resume. "
                        "The write result remains recorded and will not be replayed automatically."
                    )
                else:
                    if continuation is not None:
                        result["continuation"] = continuation
                return result

            try:
                payload = await asyncio.to_thread(approve_and_execute)
            except AgentGatewayError as exc:
                raise ApprovalDecisionError.from_error("approval_request_failed", exc) from exc
        await self.publish(payload)
        if linked_delivery_id:
            await self.background_goals.broadcast_background_goal_state({})
        return public_approval_http_payload(payload)

    async def reject(
        self,
        approval_id: str,
        request: AgentApprovalScopeRequest | None = None,
    ) -> dict[str, Any]:
        if self.owns_external(approval_id):
            return await self.external_decision(approval_id, "reject", request)
        self.desktop.dismiss_unity_desktop_confirmation(approval_id)
        def reject_and_resume() -> dict[str, Any]:
            result = self.transactions.reject(
                approval_id,
                expected_project_root=((request.expected_project_root if request else "") or ""),
                global_only=bool(request.global_only if request else True),
            )
            self._announce_decision(result)
            approval = ensure_dict(result.get("approval"))
            if result.get("ok") and result.get("goalDelivery") is None:
                try:
                    continuation = self.continuations.resume_runtime_task_after_approval(
                        approval,
                        rejected=True,
                    )
                except Exception as exc:  # noqa: BLE001 - rejection remains terminal.
                    self.emit_log(
                        "error",
                        "agent",
                        "Task continuation failed after approval rejection.",
                        {"approvalId": approval_id, "errorType": type(exc).__name__},
                        essential=True,
                    )
                    result["continuationError"] = (
                        "The rejection was recorded, but the original task result could not be "
                        "projected back into the conversation."
                    )
                else:
                    if continuation is not None:
                        result["continuation"] = continuation
            return result

        try:
            payload = await asyncio.to_thread(reject_and_resume)
        except AgentGatewayError as exc:
            raise ApprovalDecisionError.from_error("internal_error", exc) from exc
        denied_goal = payload.get("goalDelivery")
        await self.publish(payload)
        if denied_goal is not None:
            await self.background_goals.broadcast_background_goal_state({})
        return public_approval_http_payload(payload)

    async def request_revision(self, approval_id: str, request: AgentApprovalRevisionRequest) -> dict[str, Any]:
        if not request.reason.strip():
            raise ApprovalDecisionError(422, "A change reason is required.")
        if request.deny_reason_code and request.deny_reason_code not in APPROVAL_REVISION_REASON_CODES:
            raise ApprovalDecisionError(422, f"Unknown deny reason code: {request.deny_reason_code}")

        def request_revision_and_resume() -> dict[str, Any]:
            result = self.transactions.request_approval_revision(
                approval_id,
                deny_reason_code=request.deny_reason_code,
                reason=request.reason,
                note=request.note,
                expected_project_root=request.expected_project_root or "",
                global_only=bool(request.global_only),
            )
            self._announce_decision(result)
            approval = ensure_dict(result.get("approval"))
            if result.get("ok") and result.get("goalDelivery") is None:
                try:
                    continuation = self.continuations.resume_runtime_task_after_approval(
                        approval,
                        revision_requested=True,
                    )
                except Exception as exc:  # noqa: BLE001 - the decision remains durable.
                    self.emit_log(
                        "error",
                        "agent",
                        "Task continuation failed after approval revision request.",
                        {"approvalId": approval_id, "errorType": type(exc).__name__},
                        essential=True,
                    )
                    result["continuationError"] = (
                        "The requested changes were recorded, but the Agent task could not start its "
                        "single revision attempt. The original approval remains closed."
                    )
                else:
                    if continuation is not None:
                        result["continuation"] = continuation
            return result

        try:
            payload = await asyncio.to_thread(request_revision_and_resume)
        except AgentGatewayError as exc:
            raise ApprovalDecisionError.from_error("config_request_failed", exc) from exc
        denied_goal = payload.get("goalDelivery")
        await self.publish(payload)
        if denied_goal is not None:
            await self.background_goals.broadcast_background_goal_state({})
        return public_approval_http_payload(payload)
