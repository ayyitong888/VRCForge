"""Capture the current turn's scope before admitting a physical model request."""
from __future__ import annotations

from typing import Mapping

from backend.providers.turn_model import PlannerModelResult, PreparedModel, ProviderWorkers, RuntimePlannerProviderTurnBinding


class RuntimePlannerModel:
    def __init__(self, turn: RuntimePlannerProviderTurnBinding, workers: ProviderWorkers, *, sessions, runs, events) -> None:
        self._turn = turn
        self.workers = workers
        self._sessions = sessions
        self._runs = runs
        self._events = events

    def prepare(self) -> PreparedModel:
        return PreparedModel(
            self._turn, self.workers, self._sessions.capture_provider_scope(),
            self._runs.provider_request_ledger(), self._events, self._runs.append,
        )

    def plan_native(self, request: Mapping[str, object]) -> PlannerModelResult:
        return self.plan(str(request["instructions"]), native_request=request)

    def select_knowledge(self, prompt: str) -> PlannerModelResult:
        return self.prepare().plan(prompt, _knowledge=True)

    def plan(self, prompt: str, *, native_request: Mapping[str, object] | None = None) -> PlannerModelResult:
        return self.prepare().plan(prompt, native_request=native_request)
