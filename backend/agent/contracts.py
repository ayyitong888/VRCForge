from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, Protocol


class RuntimePlannerError(ValueError):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


class NativeRuntimeStateMissing(ValueError):
    """A native request lacks its host-generated state message."""


@dataclass(frozen=True, slots=True)
class PlannerModelResult:
    text: str
    usage: Mapping[str, object] = field(default_factory=dict)
    reasoning: Mapping[str, object] = field(default_factory=dict)
    planner_label: str = ""
    # Exact provider replay is private transport state, never planner/UI reasoning.
    assistant_message: Mapping[str, object] = field(default_factory=dict, repr=False)
    finish_reason: str = ""
    model: str = ""
    truncation: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "usage", MappingProxyType(dict(self.usage)))
        object.__setattr__(self, "reasoning", MappingProxyType(dict(self.reasoning)))


class PlannerModelPort(Protocol):
    def plan(self, prompt: str) -> PlannerModelResult: ...

    def plan_native(self, request: Mapping[str, object]) -> PlannerModelResult: ...


@dataclass(frozen=True, slots=True)
class PlannerTurnMetadata:
    verified_context_limit: int | None = None
    planner_label: str = ""
    native_binding: str = ""
    provider: str = ""
    model: str = ""
    provider_route: str = ""
    thinking_level: str = ""
    override_base: str = ""


class PlannerTurnPort(Protocol):
    """Bind one host-owned provider snapshot without exposing its credentials."""

    def bind(self, request: Mapping[str, object]) -> AbstractContextManager[PlannerTurnMetadata]: ...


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
