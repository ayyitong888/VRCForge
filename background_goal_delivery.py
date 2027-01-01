"""Async orchestration for one durable VRCForge background goal delivery."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from background_goal_runtime import (
    PHASE_TIMEOUT_SECONDS,
    ProviderPreflightCache,
    RuntimeLaneBudget,
    aggregate_bounded_usage,
    classify_provider_failure,
    classify_runtime_plan_outcome,
    classify_runtime_step_failure,
)
from agent_task_loop import settled_action_keys, settled_failure


class BackgroundGoalDeliveryError(RuntimeError):
    def __init__(self, detail: str, status_code: int) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


class GoalDeliveryPort(Protocol):
    """Durable delivery mutations supplied by the app-owned Goal service."""

    def defer_agent_goal_delivery_capacity(self, delivery_id: str) -> dict[str, Any]: ...

    def skip_unreachable_agent_goal_provider(self, delivery_id: str, **kwargs: Any) -> dict[str, Any]: ...

    def record_agent_goal_delivery_phase(self, delivery_id: str, phase: str) -> dict[str, Any]: ...

    def begin_agent_goal_delivery(self, delivery_id: str, params: dict[str, Any]) -> dict[str, Any]: ...

    def complete_agent_goal_delivery(
        self,
        delivery_id: str,
        response: dict[str, Any],
        *,
        context_usage: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    def fail_agent_goal_delivery(self, delivery_id: str, error: Any, **kwargs: Any) -> dict[str, Any]: ...

    def block_agent_goal_delivery(self, delivery_id: str, **kwargs: Any) -> dict[str, Any]: ...

    def deny_agent_goal_delivery(self, delivery_id: str, **kwargs: Any) -> dict[str, Any]: ...

    def park_agent_goal_delivery(self, delivery_id: str, **kwargs: Any) -> dict[str, Any]: ...

    def drain_agent_goal_delivery(self, delivery_id: str, **kwargs: Any) -> dict[str, Any]: ...

    def finish_agent_goal_delivery_drain(self, delivery_id: str, **kwargs: Any) -> dict[str, Any]: ...


class ApprovalGoalPort(Protocol):
    """Approval-to-Goal transitions, separate from approval execution itself."""

    def mark_agent_goal_approval_phase(self, approval_id: str, phase: str) -> dict[str, Any] | None: ...

    def restore_agent_goal_approval_wait(self, approval_id: str) -> dict[str, Any] | None: ...

    def reconcile_linked_agent_goal_approval(self, approval_id: str) -> dict[str, Any] | None: ...

    def resolve_agent_goal_approval(
        self,
        approval_id: str,
        execution: dict[str, Any],
    ) -> dict[str, Any] | None: ...


@dataclass(frozen=True, slots=True)
class RuntimeExecutionPort:
    """The runtime lane used by a Goal; it owns no Goal persistence."""

    execute: Callable[..., dict[str, Any]]
    request_cancel: Callable[[dict[str, Any]], dict[str, Any]]


@dataclass(frozen=True, slots=True)
class GoalEventPort:
    state_changed: Callable[[dict[str, Any]], Awaitable[None]] | None = None


@dataclass(frozen=True, slots=True)
class GoalLifecyclePort:
    """One app-owned lane budget and provider preflight cache."""

    lane_budget: RuntimeLaneBudget
    preflight: ProviderPreflightCache


@dataclass(frozen=True, slots=True)
class BackgroundGoalShutdownReport:
    """Bounded snapshot of app-owned drain work during shutdown."""

    snapshot_count: int
    drained_count: int
    pending_count: int


class BackgroundGoalDeliveryCoordinator:
    """Own capacity, timeout drainage, and durable outcome classification."""

    def __init__(
        self,
        *,
        goal: GoalDeliveryPort,
        runtime: RuntimeExecutionPort,
        approval: ApprovalGoalPort,
        events: GoalEventPort,
        lifecycle: GoalLifecyclePort,
    ) -> None:
        self._goal = goal
        self._runtime = runtime
        self._approval = approval
        self._events = events
        self._lane_budget = lifecycle.lane_budget
        self._preflight = lifecycle.preflight
        self._drain_tasks: set[asyncio.Task[Any]] = set()
        self._drain_workers: dict[asyncio.Task[Any], asyncio.Task[Any]] = {}
        self._accepting = True

    @property
    def drain_task_count(self) -> int:
        return len(self._drain_tasks)

    def start(self) -> None:
        """Open admission for one app lifecycle without replacing drain ownership."""

        self._accepting = True

    async def shutdown(self, *, grace_seconds: float = 5.0) -> BackgroundGoalShutdownReport:
        """Stop admission and wait a bounded interval for the current drain snapshot."""

        self._accepting = False
        snapshot = tuple(self._drain_tasks)
        if not snapshot:
            return BackgroundGoalShutdownReport(
                snapshot_count=0,
                drained_count=0,
                pending_count=0,
            )
        done, pending = await asyncio.wait(
            snapshot,
            timeout=max(0.0, float(grace_seconds)),
        )
        return BackgroundGoalShutdownReport(
            snapshot_count=len(snapshot),
            drained_count=len(done),
            pending_count=len(pending),
        )

    def _require_accepting(self) -> None:
        if not self._accepting:
            raise BackgroundGoalDeliveryError("Background goal delivery is shutting down.", 503)

    async def execute(
        self,
        *,
        delivery_id: str,
        begin_params: dict[str, Any],
        runtime_params: dict[str, Any],
        agent_name: str,
        provider: str,
        base_url: str,
    ) -> dict[str, Any]:
        self._require_accepting()
        lease_token = f"goal:{delivery_id}"
        lease_result = self._lane_budget.acquire_result("background", lease_token)
        if lease_result == "duplicate":
            raise BackgroundGoalDeliveryError("Background goal delivery is already running.", 409)
        if lease_result != "acquired":
            state = await _atomic_to_thread(
                self._goal.defer_agent_goal_delivery_capacity,
                delivery_id,
            )
            await self._emit_state(state)
            session_id = str(runtime_params.get("session_id") or runtime_params.get("sessionId") or "")
            client_turn_id = str(runtime_params.get("clientTurnId") or "")
            return {
                "ok": False,
                "status": "background_capacity",
                "backgroundGoalDeferred": True,
                "goalDeliveryId": delivery_id,
                "session_id": session_id,
                "sessionId": session_id,
                "turn_id": client_turn_id,
                "turnId": client_turn_id,
                "clientTurnId": client_turn_id,
                "observe": {},
                "plan": {
                    "summary": "",
                    "planner": "",
                    "shellNeeded": False,
                    "nextStep": "background_capacity",
                },
            }
        release_lease = True
        begin_attempted = True
        active_phase = "wake"
        worker: asyncio.Task[Any] | None = None
        try:
            preflight = await _atomic_to_thread(self._preflight.check, provider, base_url)
            if preflight.required and not preflight.reachable:
                state = await _atomic_to_thread(
                    self._goal.skip_unreachable_agent_goal_provider,
                    delivery_id,
                    provider=preflight.provider,
                    base_url=preflight.base_url,
                )
                await self._emit_state(state)
                session_id = str(
                    runtime_params.get("session_id") or runtime_params.get("sessionId") or ""
                )
                client_turn_id = str(runtime_params.get("clientTurnId") or "")
                delivery = state.get("delivery") if isinstance(state, dict) else {}
                return {
                    "ok": False,
                    "status": "provider_unreachable",
                    "backgroundGoalSkipped": True,
                    "goalDeliveryId": delivery_id,
                    "providerWarningKey": (
                        delivery.get("providerWarningKey") if isinstance(delivery, dict) else ""
                    ),
                    "session_id": session_id,
                    "sessionId": session_id,
                    "turn_id": client_turn_id,
                    "turnId": client_turn_id,
                    "clientTurnId": client_turn_id,
                    "observe": {},
                    "plan": {
                        "summary": "",
                        "planner": "",
                        "shellNeeded": False,
                        "nextStep": "provider_unreachable",
                    },
                }

            active_phase = "project_lock"
            phase_state = await _atomic_to_thread(
                self._goal.record_agent_goal_delivery_phase,
                delivery_id,
                active_phase,
            )
            projected = phase_state.get("delivery") if isinstance(phase_state, dict) else None
            if isinstance(projected, dict) and str(projected.get("status") or "") == "draining":
                state = await _atomic_to_thread(
                    self._goal.finish_agent_goal_delivery_drain,
                    delivery_id,
                    retryable=True,
                    failure_class="timeout",
                    error="Background goal project lock worker exited after its live watchdog deadline.",
                )
                await self._emit_state(state)
                raise BackgroundGoalDeliveryError("Background goal project lock exceeded its deadline.", 504)
            worker = self._start_owned_thread_worker(
                self._goal.begin_agent_goal_delivery,
                delivery_id,
                {**begin_params, "sessionId": runtime_params.get("session_id") or runtime_params.get("sessionId")},
            )
            try:
                delivery_start = await asyncio.wait_for(
                    asyncio.shield(worker),
                    timeout=PHASE_TIMEOUT_SECONDS.get(active_phase, 30),
                )
            except TimeoutError as exc:
                state = await _atomic_to_thread(
                    self._goal.drain_agent_goal_delivery,
                    delivery_id,
                    phase=active_phase,
                    failure_label="watchdog_project_lock_timeout",
                    error="Background goal project lock phase exceeded its deadline.",
                )
                self._start_drain(
                    delivery_id,
                    lease_token,
                    worker,
                    retryable=True,
                    failure_class="timeout",
                    error="Timed-out project lock worker exited after its deadline.",
                )
                release_lease = False
                await self._emit_state(state)
                raise BackgroundGoalDeliveryError("Background goal project lock timed out.", 504) from exc
            worker = None
            cached_response = delivery_start.get("response")
            if delivery_start.get("cached") and isinstance(cached_response, dict):
                return {**cached_response, "goalDeliveryId": delivery_id}
            active_phase = "provider_call"
            phase_state = await _atomic_to_thread(
                self._goal.record_agent_goal_delivery_phase,
                delivery_id,
                active_phase,
            )
            projected = phase_state.get("delivery") if isinstance(phase_state, dict) else None
            if isinstance(projected, dict) and str(projected.get("status") or "") == "draining":
                state = await _atomic_to_thread(
                    self._goal.finish_agent_goal_delivery_drain,
                    delivery_id,
                    retryable=True,
                    failure_class="timeout",
                    error="Background goal provider worker exited after its live watchdog deadline.",
                )
                await self._emit_state(state)
                raise BackgroundGoalDeliveryError("Background goal provider call exceeded its deadline.", 504)
            running = delivery_start.get("delivery") or {}
            worker = self._start_owned_thread_worker(
                self._runtime.execute,
                {**runtime_params, "_backgroundGoalRun": True, "_goalAttempt": running.get("attempt"),
                 "_goalRunRevision": running.get("runRevision")},
                agent_name=agent_name,
            )
            try:
                payload = await asyncio.wait_for(
                    asyncio.shield(worker),
                    timeout=PHASE_TIMEOUT_SECONDS.get(active_phase, 30),
                )
            except TimeoutError as exc:
                await _atomic_to_thread(
                    self._runtime.request_cancel,
                    {
                        "sessionId": runtime_params.get("session_id") or runtime_params.get("sessionId") or "",
                        "clientTurnId": runtime_params.get("clientTurnId") or "",
                        "reason": "background_goal_provider_timeout",
                    },
                )
                state = await _atomic_to_thread(
                    self._goal.drain_agent_goal_delivery,
                    delivery_id,
                    phase=active_phase,
                    failure_label="watchdog_provider_call_timeout",
                    error="Background goal provider call exceeded its deadline.",
                )
                self._start_drain(
                    delivery_id,
                    lease_token,
                    worker,
                    retryable=True,
                    failure_class="timeout",
                    error="Timed-out background goal worker exited after cancellation.",
                )
                release_lease = False
                await self._emit_state(state)
                raise BackgroundGoalDeliveryError("Background goal provider call timed out.", 504) from exc

            if not isinstance(payload, dict):
                raise RuntimeError("Background goal runtime returned an invalid response.")
            payload = {**payload, "goalDeliveryId": delivery_id}
            persisted = dict(payload)
            persisted.pop("contextCompaction", None)
            persisted.pop("context_compaction", None)
            usage = aggregate_bounded_usage(payload.get("contextUsage") or {})
            approval_id = _find_approval_id(payload)
            question_id = _find_question_id(payload)
            next_step = str((payload.get("plan") or {}).get("nextStep") or "").strip().lower()
            plan_outcome, plan_label = classify_runtime_plan_outcome(payload.get("plan"))
            outcome, outcome_label = _runtime_failure_outcome(
                payload, settled=settled_action_keys(payload.get("plan")),
            )

            def persist_outcome() -> dict[str, Any]:
                if approval_id:
                    blocked = self._goal.block_agent_goal_delivery(
                        delivery_id,
                        kind="approval",
                        reference=approval_id,
                        response=persisted,
                        context_usage=usage,
                    )
                    reconciled = self._approval.reconcile_linked_agent_goal_approval(approval_id)
                    return reconciled or blocked
                if question_id:
                    return self._goal.block_agent_goal_delivery(
                        delivery_id,
                        kind="question",
                        reference=question_id,
                        response=persisted,
                        context_usage=usage,
                    )
                if next_step == "loop_suppressed":
                    return self._goal.fail_agent_goal_delivery(
                        delivery_id,
                        "Repeated background tool failure was suppressed.",
                        failure_class="loop_suppressed",
                        failure_label="loop_suppressed",
                        retryable=False,
                        context_usage=usage,
                    )
                if next_step == "cancelled":
                    return self._goal.fail_agent_goal_delivery(
                        delivery_id,
                        "Background goal run was cancelled.",
                        failure_class="cancelled",
                        failure_label="cancelled",
                        retryable=False,
                        context_usage=usage,
                    )
                if outcome == "denied":
                    return self._goal.deny_agent_goal_delivery(
                        delivery_id,
                        reason=outcome_label,
                    )
                if outcome == "failed" or plan_outcome == "failed":
                    return self._goal.fail_agent_goal_delivery(
                        delivery_id,
                        "Background goal tool outcome was not successful.",
                        failure_class="tool_failed",
                        failure_label=outcome_label or plan_label,
                        retryable=False,
                        context_usage=usage,
                    )
                if plan_outcome == "parked":
                    return self._goal.park_agent_goal_delivery(
                        delivery_id,
                        reason=plan_label,
                        failure_class=plan_label,
                        context_usage=usage,
                    )
                return self._goal.complete_agent_goal_delivery(
                    delivery_id,
                    persisted,
                    context_usage=usage,
                )

            active_phase = "deliver"
            await _atomic_to_thread(
                self._goal.record_agent_goal_delivery_phase,
                delivery_id,
                active_phase,
            )
            worker = self._start_owned_thread_worker(persist_outcome)
            try:
                state = await asyncio.wait_for(
                    asyncio.shield(worker),
                    timeout=PHASE_TIMEOUT_SECONDS.get(active_phase, 30),
                )
            except TimeoutError as exc:
                state = await _atomic_to_thread(
                    self._goal.drain_agent_goal_delivery,
                    delivery_id,
                    phase=active_phase,
                    failure_label="watchdog_deliver_timeout",
                    error="Background goal delivery persistence exceeded its deadline.",
                )
                self._start_drain(
                    delivery_id,
                    lease_token,
                    worker,
                    retryable=True,
                    failure_class="timeout",
                    error="Timed-out delivery persistence worker exited after its deadline.",
                )
                release_lease = False
                await self._emit_state(state)
                raise BackgroundGoalDeliveryError("Background goal delivery timed out.", 504) from exc
            projected = state.get("delivery") if isinstance(state, dict) else None
            if isinstance(projected, dict) and str(projected.get("status") or "") == "draining":
                state = await _atomic_to_thread(
                    self._goal.finish_agent_goal_delivery_drain,
                    delivery_id,
                    retryable=True,
                    failure_class="timeout",
                    error="Background goal worker exited after its live watchdog deadline.",
                )
                await self._emit_state(state)
                raise BackgroundGoalDeliveryError("Background goal delivery exceeded its deadline.", 504)
            await self._emit_state(state)
            return payload
        except asyncio.CancelledError:
            if release_lease and begin_attempted:
                if worker is not None and active_phase == "provider_call":
                    try:
                        await _atomic_to_thread(
                            self._runtime.request_cancel,
                            {
                                "sessionId": runtime_params.get("session_id") or runtime_params.get("sessionId") or "",
                                "clientTurnId": runtime_params.get("clientTurnId") or "",
                                "reason": "background_goal_request_cancelled",
                            },
                        )
                    except Exception:
                        pass
                release_lease = await self._cancel_delivery(
                    delivery_id=delivery_id,
                    lease_token=lease_token,
                    phase=active_phase,
                    failure_label="background_goal_request_cancelled",
                    error="Background goal request was cancelled before its worker exited.",
                    worker=worker,
                )
            raise
        except BackgroundGoalDeliveryError:
            raise
        except Exception as exc:
            decision = classify_provider_failure(exc, getattr(exc, "status_code", None))
            if begin_attempted:
                state = await _atomic_to_thread(
                    self._goal.fail_agent_goal_delivery,
                    delivery_id,
                    f"Background goal provider failure: {decision.failure_class}.",
                    failure_class=decision.failure_class,
                    failure_label=f"provider_{decision.failure_class}",
                    retryable=decision.retryable,
                )
                await self._emit_state(state)
            status_code = int(getattr(exc, "status_code", 502) or 502)
            if not (400 <= status_code <= 599):
                status_code = 502
            raise BackgroundGoalDeliveryError(
                f"Background goal request failed ({decision.failure_class}).",
                status_code,
            ) from exc
        finally:
            if release_lease:
                self._lane_budget.release(lease_token)

    async def execute_approved_action(
        self,
        *,
        delivery_id: str,
        approval_id: str = "",
        approve_operation: Callable[[], dict[str, Any]],
        execute_operation: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Run one approved background action under the shared lane and apply watchdog.

        Python worker threads cannot be force-stopped safely. On timeout the
        delivery enters ``draining`` and keeps its lease until the worker exits,
        so a late result can never turn the run green.
        """

        self._require_accepting()
        lease_token = f"goal-apply:{delivery_id}"
        lease_result = self._lane_budget.acquire_result("background", lease_token)
        if lease_result == "duplicate":
            raise BackgroundGoalDeliveryError("Background approval delivery is already running.", 409)
        if lease_result != "acquired":
            raise BackgroundGoalDeliveryError("Background runtime capacity is currently full.", 429)
        release_lease = True
        approve_worker: asyncio.Task[Any] | None = None
        worker: asyncio.Task[Any] | None = None
        approved: dict[str, Any] = {}
        apply_started = False
        try:
            mark_approval_phase = self._approval.mark_agent_goal_approval_phase
            if approval_id:
                phase_state = await _atomic_to_thread(mark_approval_phase, approval_id, "apply")
                apply_started = True
                if isinstance(phase_state, dict):
                    await self._emit_state(phase_state)
            approve_worker = self._start_owned_thread_worker(approve_operation)
            try:
                approved_value = await asyncio.wait_for(
                    asyncio.shield(approve_worker),
                    timeout=PHASE_TIMEOUT_SECONDS.get("apply", 120),
                )
            except TimeoutError as exc:
                state = await _atomic_to_thread(
                    self._goal.drain_agent_goal_delivery,
                    delivery_id,
                    phase="apply",
                    failure_label="watchdog_approval_transition_timeout",
                    error="Background approval transition exceeded its deadline.",
                )
                self._start_drain(
                    delivery_id,
                    lease_token,
                    approve_worker,
                    retryable=False,
                    failure_class="apply_failed",
                    error="Timed-out approval transition worker exited after its deadline.",
                )
                release_lease = False
                await self._emit_state(state)
                raise BackgroundGoalDeliveryError("Background approval transition timed out.", 504) from exc
            except Exception:
                try:
                    state = (
                        await _atomic_to_thread(
                            self._approval.restore_agent_goal_approval_wait,
                            approval_id,
                        )
                        if approval_id
                        else None
                    )
                except Exception:
                    state = await _atomic_to_thread(
                        self._goal.fail_agent_goal_delivery,
                        delivery_id,
                        "Background approval transition could not be recovered.",
                        failure_class="approval_transition_failed",
                        failure_label="approval_transition_failed",
                        retryable=False,
                    )
                if isinstance(state, dict):
                    await self._emit_state(state)
                raise
            approved = approved_value if isinstance(approved_value, dict) else {}
            if not isinstance(approved, dict) or not approved.get("ok"):
                resolved_approval_id = str(
                    (approved.get("approval") or {}).get("id") or approval_id
                )
                if resolved_approval_id:
                    state = await _atomic_to_thread(
                        self._approval.restore_agent_goal_approval_wait,
                        resolved_approval_id,
                    )
                    if isinstance(state, dict):
                        await self._emit_state(state)
                return approved, None
            if not apply_started:
                resolved_approval_id = str((approved.get("approval") or {}).get("id") or approval_id)
                if resolved_approval_id:
                    phase_state = await _atomic_to_thread(
                        mark_approval_phase,
                        resolved_approval_id,
                        "apply",
                    )
                    if isinstance(phase_state, dict):
                        await self._emit_state(phase_state)
                else:
                    await _atomic_to_thread(
                        self._goal.record_agent_goal_delivery_phase,
                        delivery_id,
                        "apply",
                    )
                apply_started = True
            worker = self._start_owned_thread_worker(execute_operation, approved)
            try:
                execution = await asyncio.wait_for(
                    asyncio.shield(worker),
                    timeout=PHASE_TIMEOUT_SECONDS.get("apply", 120),
                )
                if isinstance(execution, dict) and execution.get("goalDeliveryResolutionPending"):
                    approval_id = str((approved.get("approval") or {}).get("id") or "")
                    if approval_id:
                        resolution = None
                        resolution_error: Exception | None = None
                        for _attempt in range(2):
                            try:
                                resolution = await _atomic_to_thread(
                                    self._approval.reconcile_linked_agent_goal_approval,
                                    approval_id,
                                )
                                resolution_error = None
                                break
                            except Exception as exc:  # noqa: BLE001 - retry the bounded state projection.
                                resolution_error = exc
                        if resolution is None and resolution_error is not None:
                            resolution = await _atomic_to_thread(
                                self._goal.fail_agent_goal_delivery,
                                delivery_id,
                                "Approved action finished, but its goal result could not be persisted.",
                                failure_class="deliver_failed",
                                failure_label="approval_result_persistence_failed",
                                retryable=False,
                            )
                            execution["goalDeliveryResolutionFailed"] = True
                        if resolution is not None:
                            execution["goalDelivery"] = resolution
                            execution.pop("goalDeliveryResolutionPending", None)
                            await self._emit_state(resolution)
                linked = execution.get("goalDelivery") if isinstance(execution, dict) else None
                linked_delivery = linked.get("delivery") if isinstance(linked, dict) else None
                if isinstance(linked_delivery, dict) and str(linked_delivery.get("status") or "") == "draining":
                    state = await _atomic_to_thread(
                        self._goal.finish_agent_goal_delivery_drain,
                        delivery_id,
                        retryable=False,
                        failure_class="apply_failed",
                        error="Approved action worker exited after its live watchdog deadline.",
                    )
                    await self._emit_state(state)
                    raise BackgroundGoalDeliveryError("Approved background action exceeded its deadline.", 504)
                return approved, execution
            except TimeoutError as exc:
                state = await _atomic_to_thread(
                    self._goal.drain_agent_goal_delivery,
                    delivery_id,
                    phase="apply",
                    failure_label="watchdog_apply_timeout",
                    error="Approved background action exceeded its deadline.",
                )
                self._start_drain(
                    delivery_id,
                    lease_token,
                    worker,
                    retryable=False,
                    failure_class="apply_failed",
                    error="Timed-out approved background action exited after its deadline.",
                )
                release_lease = False
                await self._emit_state(state)
                raise BackgroundGoalDeliveryError("Approved background action timed out.", 504) from exc
            except BackgroundGoalDeliveryError:
                raise
            except Exception:
                approval_id = str((approved.get("approval") or {}).get("id") or "")
                if approval_id:
                    state = await _atomic_to_thread(
                        self._approval.resolve_agent_goal_approval,
                        approval_id,
                        {
                            "ok": False,
                            "status": "failed",
                            "error": "Approved action did not complete successfully.",
                        },
                    )
                    if isinstance(state, dict):
                        await self._emit_state(state)
                raise
        except asyncio.CancelledError:
            if release_lease:
                active_worker = worker or approve_worker
                if apply_started or active_worker is not None:
                    release_lease = await self._cancel_delivery(
                        delivery_id=delivery_id,
                        lease_token=lease_token,
                        phase="apply",
                        failure_label="background_goal_apply_cancelled",
                        error="Approved background action was cancelled before its worker exited.",
                        worker=active_worker,
                    )
            raise
        finally:
            if release_lease:
                self._lane_budget.release(lease_token)

    async def _cancel_delivery(
        self,
        *,
        delivery_id: str,
        lease_token: str,
        phase: str,
        failure_label: str,
        error: str,
        worker: asyncio.Task[Any] | None,
    ) -> bool:
        try:
            state = await _atomic_to_thread(
                self._goal.drain_agent_goal_delivery,
                delivery_id,
                phase=phase,
                failure_label=failure_label,
                error=error,
            )
        except Exception:
            if worker is not None:
                self._start_drain(
                    delivery_id,
                    lease_token,
                    worker,
                    retryable=False,
                    failure_class="cancelled",
                    error=error,
                )
                return False
            return True
        delivery = state.get("delivery") if isinstance(state, dict) else None
        if not isinstance(delivery, dict) or str(delivery.get("status") or "") != "draining":
            await self._emit_state(state)
            return True
        if worker is not None:
            self._start_drain(
                delivery_id,
                lease_token,
                worker,
                retryable=False,
                failure_class="cancelled",
                error=error,
            )
            await self._emit_state(state)
            return False
        final_state = await _atomic_to_thread(
            self._goal.finish_agent_goal_delivery_drain,
            delivery_id,
            retryable=False,
            failure_class="cancelled",
            error=error,
        )
        await self._emit_state(final_state)
        return True

    @staticmethod
    def _start_owned_thread_worker(
        function: Callable[..., Any],
        /,
        *args: Any,
        **kwargs: Any,
    ) -> asyncio.Task[Any]:
        """Start a thread worker whose outer cancellation waits for the inner task."""

        async def run_owned() -> Any:
            inner = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
            cancelled: asyncio.CancelledError | None = None
            while True:
                try:
                    result = await asyncio.shield(inner)
                except asyncio.CancelledError as exc:
                    if inner.cancelled():
                        raise
                    cancelled = cancelled or exc
                    continue
                except BaseException:
                    if cancelled is not None:
                        raise cancelled
                    raise
                if cancelled is not None:
                    raise cancelled
                return result

        return asyncio.create_task(run_owned())

    def _start_drain(
        self,
        delivery_id: str,
        lease_token: str,
        worker: asyncio.Task[Any],
        *,
        retryable: bool,
        failure_class: str,
        error: str,
    ) -> None:
        drain_task = asyncio.create_task(
            self._drain_worker(
                delivery_id,
                lease_token,
                worker,
                retryable=retryable,
                failure_class=failure_class,
                error=error,
            )
        )
        self._drain_tasks.add(drain_task)
        self._drain_workers[drain_task] = worker

        def discard(completed: asyncio.Task[Any]) -> None:
            self._drain_tasks.discard(completed)
            self._drain_workers.pop(completed, None)

        drain_task.add_done_callback(discard)

    async def _drain_worker(
        self,
        delivery_id: str,
        lease_token: str,
        worker: asyncio.Task[Any],
        *,
        retryable: bool,
        failure_class: str,
        error: str,
    ) -> None:
        cancelled: asyncio.CancelledError | None = None
        worker_drained = False
        try:
            while True:
                try:
                    await asyncio.shield(worker)
                    break
                except asyncio.CancelledError as exc:
                    if worker.cancelled():
                        break
                    cancelled = exc
                    if worker.done():
                        break
                    continue
                except BaseException:
                    break
            worker_drained = True
            state = await _atomic_to_thread(
                self._goal.finish_agent_goal_delivery_drain,
                delivery_id,
                retryable=retryable,
                failure_class=failure_class,
                error=error,
            )
            await self._emit_state(state)
        finally:
            if worker_drained:
                self._lane_budget.release(lease_token)
        if cancelled is not None:
            raise cancelled

    async def _emit_state(self, state: dict[str, Any]) -> None:
        if self._events.state_changed is not None:
            await self._events.state_changed(state)


async def _atomic_to_thread(function: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    """Finish one short state mutation before propagating task cancellation."""

    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError as cancelled:
        try:
            await asyncio.shield(task)
        except BaseException:
            pass
        raise cancelled


def completed_goal_result(response: dict[str, Any]) -> bool:
    """Use the live delivery decision rules before accepting a recovered result."""
    plan = response.get("plan")
    return (classify_runtime_plan_outcome(plan)[0] in {"completed", "reported"}
            and not _find_approval_id(response) and not _find_question_id(response)
            and not _runtime_failure_outcome(response, settled=settled_action_keys(plan))[0])


def _find_approval_id(value: Any, *, depth: int = 0) -> str:
    if depth > 5:
        return ""
    if isinstance(value, dict):
        direct = str(value.get("approvalId") or value.get("approval_id") or "").strip()
        if direct:
            return direct
        for key in ("shell", "skill", "write", "result", "entrypoint", "response", "plan"):
            nested = _find_approval_id(value.get(key), depth=depth + 1)
            if nested:
                return nested
        for item in list(value.get("steps") or [])[:16]:
            nested = _find_approval_id(item, depth=depth + 1)
            if nested:
                return nested
    return ""


def _find_question_id(value: Any, *, depth: int = 0) -> str:
    if depth > 5:
        return ""
    if isinstance(value, dict):
        direct = str(value.get("questionId") or value.get("question_id") or "").strip()
        if direct:
            return direct
        question = value.get("question")
        if isinstance(question, dict):
            direct = str(question.get("id") or question.get("questionId") or "").strip()
            if direct:
                return direct
        for key in ("skill", "write", "result", "entrypoint", "response", "plan"):
            nested = _find_question_id(value.get(key), depth=depth + 1)
            if nested:
                return nested
        for item in list(value.get("steps") or [])[:16]:
            nested = _find_question_id(item, depth=depth + 1)
            if nested:
                return nested
    return ""


def _runtime_failure_outcome(
    value: Any, *, depth: int = 0, settled: frozenset[tuple[str, str]] = frozenset(),
) -> tuple[str, str]:
    """Return a fail-closed durable outcome for bounded runtime result fields."""

    if depth > 5 or not isinstance(value, dict):
        return "", ""
    status = str(value.get("status") or "").strip().lower().replace("-", "_")
    if status in {"denied", "rejected", "permission_denied"}:
        return "denied", f"runtime_{status}"
    if status in {"blocked", "pending_approval", "awaiting_approval"}:
        failure_class = classify_runtime_step_failure(value)
        if failure_class == "permission_denied":
            return "denied", "runtime_permission_denied"
        combined = " ".join(
            str(value.get(key) or "").strip().lower()
            for key in ("failureClass", "failure_class", "reason", "error", "message")
        )
        if any(marker in combined for marker in ("permission", "forbidden", "approval denied")):
            return "denied", "runtime_permission_denied"
        if any(marker in combined for marker in ("unavailable", "not found", "missing", "dependency")):
            return "failed", "runtime_unavailable"
        return "failed", f"runtime_{status}"
    if status in {"unavailable", "error", "failed", "failure", "timeout", "timed_out"}:
        return "failed", f"runtime_{status}"
    if value.get("ok") is False:
        if classify_runtime_step_failure(value) == "permission_denied":
            return "denied", "runtime_permission_denied"
        return "failed", "runtime_ok_false"
    for key in ("shell", "skill", "write", "result", "entrypoint", "response"):
        child = value.get(key)
        if depth == 0 and settled_failure(key, child, settled):
            continue
        if (depth == 0 and key == "result" and settled_failure("write", value.get("write"), settled)
                and child is value["write"].get("result")):
            continue
        outcome = _runtime_failure_outcome(child, depth=depth + 1)
        if outcome[0]:
            return outcome
    for item in list(value.get("steps") or [])[:16]:
        if isinstance(item, dict) and settled_failure(item.get("kind"), item, settled):
            continue
        outcome = _runtime_failure_outcome(item, depth=depth + 1)
        if outcome[0]:
            return outcome
    if classify_runtime_step_failure(value) == "permission_denied":
        return "denied", "runtime_permission_denied"
    return "", ""


__all__ = [
    "ApprovalGoalPort",
    "BackgroundGoalDeliveryCoordinator",
    "BackgroundGoalDeliveryError",
    "GoalDeliveryPort",
    "GoalEventPort",
    "GoalLifecyclePort",
    "RuntimeExecutionPort",
]
