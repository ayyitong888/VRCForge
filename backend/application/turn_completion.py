"""Publish durable terminal turn receipts and channel notifications."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from agent_harness_journey import JourneyReceiptError, RuntimeJourneyReceiptAuthority
from agent_runtime_event_projection import is_sub_agent_wait, project_runtime_turn_event
from backend.common.values import ensure_dict
from backend.sessions import timeline as run_timeline
from backend.sessions.runs import AgentRuntimeRunLedger


@dataclass
class TurnCompletion:
    authority: RuntimeJourneyReceiptAuthority
    runs: AgentRuntimeRunLedger
    events: Any
    logs: Any
    notify_available: Callable[[], None]
    observe_continuation: Callable[[dict], None] | None = None

    def attach(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Attach a receipt only after the complete Runtime-owned journey validates."""

        if is_sub_agent_wait(ensure_dict(payload.get("plan"))):
            return payload
        if isinstance(payload.get("harnessJourneyReceipt"), dict):
            return payload
        plan = ensure_dict(payload.get("plan"))
        failure = ensure_dict(plan.get("plannerFailure"))
        cause = failure.get("code")
        if isinstance(cause, str) and cause.startswith("provider_") and failure.get("providerError"):
            notice = ensure_dict(plan.get("hardError") or plan.get("businessStatus"))
            detail = ensure_dict(notice.get("detail"))
            # HTTP completed successfully even when the upstream request failed.
            # Log only the terminal public facts, never the SDK body or request.
            try:
                self.logs.emit_log("warn", "provider", "Model request failed.", {
                    "turnId": payload.get("turnId") or payload.get("turn_id"), "code": cause,
                    "phase": failure.get("phase"), "retryAttempts": failure.get("retryAttempts", 0),
                    **{key: failure[key] for key in ("retryDecision", "transportPhase") if key in failure},
                    **{key: detail[key] for key in ("statusCode", "providerCode", "providerMessage",
                                                    "streamStatusCode", "retryAfter", "responseFormat") if key in detail},
                }, essential=True)
            except Exception:  # A diagnostic sink cannot suppress the original error.
                pass
        elif (plan.get("nextStep") == "tool_failed" or plan.get("hardError")
              or ensure_dict(plan.get("completionGate")).get("status") == "failed"):
            gate = ensure_dict(plan.get("completionGate"))
            error = ensure_dict(plan.get("hardError")) or ensure_dict(plan.get("error"))
            code = error.get("code") or cause or gate.get("reason") or plan.get("nextStep")
            # Only attribute the error when a single outstanding action owns it.
            # Never write the model's report, tool arguments or raw response.
            matches = [
                action for action in ensure_dict(plan.get("task")).get("actions") or []
                if isinstance(action, dict) and action.get("status") == "failed"
                and ensure_dict(ensure_dict(action.get("outcome")).get("error")).get("code") == code
            ]
            try:
                self.logs.emit_log("error", "agent", "Agent turn failed.", {
                    "turnId": payload.get("turnId") or payload.get("turn_id"),
                    "nextStep": plan.get("nextStep"), "code": code, "reason": gate.get("reason"),
                    **({key: matches[0].get(key) for key in ("actionId", "tool")} if len(matches) == 1 else {}),
                }, essential=True)
            except Exception:  # Keep the terminal receipt even if the log cannot be written.
                pass
        try:
            receipt = self.authority.issue(payload)
        except JourneyReceiptError:
            return payload
        return {**payload, "harnessJourneyReceipt": receipt}

    def persist(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        """Persist only the safe terminal projection after a receipt is issued."""

        projected = project_runtime_turn_event(payload)
        if projected is None:
            return None
        if isinstance(projected.get("harnessJourneyReceipt"), dict):
            completion = ensure_dict(ensure_dict(projected.get("plan")).get("taskCompletion"))
            try:
                self.runs.append(
                    {
                        "event": "runtime_turn_journey_receipt_issued",
                        "status": str(completion.get("status") or "completed")[:40],
                        "sessionId": projected["sessionId"],
                        "turnId": projected["turnId"],
                        "clientTurnId": projected.get("clientTurnId") or "",
                        "continuationEvent": projected,
                    }
                )
            except Exception as exc:  # noqa: BLE001 - task completion must remain visible.
                try:
                    self.logs.emit_log(
                        "warning",
                        "agent",
                        "Harness journey receipt persistence failed; publishing the task result without release evidence.",
                        {"errorType": type(exc).__name__},
                        essential=True,
                    )
                except Exception:  # noqa: BLE001 - logging cannot suppress task completion.
                    pass
                projected = dict(projected)
                projected.pop("harnessJourneyReceipt", None)
        return projected

    def publish(self, payload: dict[str, Any]) -> None:
        """Publish the next visible boundary of an app-owned async continuation."""

        projected = self.persist(
            self.attach(payload)
        )
        if projected is None:
            return
        if projected.get("continuationSource") != "sub_agent_waiting":
            self.notify_available()
        self.events.broadcast_from_sync("agentRuntimeTurn", run_timeline._desktop_turn(projected))
        if projected.get("continuationSource") != "sub_agent_waiting" and self.observe_continuation:
            self.observe_continuation(projected)
        self.events.broadcast_from_sync(
            "agentRuntimeRuns",
            self.runs.list_runs(
                limit=30,
                session_id=payload.get("sessionId") or payload.get("session_id") or "",
                include_details=False,
            ),
        )
