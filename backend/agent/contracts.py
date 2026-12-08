from __future__ import annotations

from typing import Mapping, Protocol

from backend.providers.turn_model import PlannerModelResult, PlannerTurnMetadata


class RuntimePlannerError(ValueError):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


class NativeRuntimeStateMissing(ValueError):
    """A native request lacks its host-generated state message."""


class PlannerModelPort(Protocol):
    def plan(self, prompt: str) -> PlannerModelResult: ...

    def plan_native(self, request: Mapping[str, object]) -> PlannerModelResult: ...


class RuntimeHistoryCompactionPort(Protocol):
    def compact(self, history: tuple[Mapping[str, object], ...], request: Mapping[str, object]) -> Mapping[str, object]: ...


class DesktopPlanningObservationPort(Protocol):
    def summarize_action_result(self, result: object) -> str: ...


class NativeObservationPort(Protocol):
    """Project a settled tool step using the tools visible to this turn."""

    def __call__(
        self, step: Mapping[str, object], *, project_context_active: bool = False,
        retained_tool_definitions: Mapping[str, Mapping[str, object]] | None = None,
    ) -> dict[str, object]: ...
