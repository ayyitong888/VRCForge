from __future__ import annotations

from concurrent.futures import CancelledError


class PlannerProviderNotConfiguredError(RuntimeError):
    """The selected planner lane has no usable credential/configuration."""


class RuntimePlannerProviderCancelledError(CancelledError, RuntimeError):
    """The owning runtime turn cancelled an in-flight Provider planning call."""


class RuntimePlannerProviderTimeoutError(RuntimeError):
    """A bounded Provider turn exceeded its first-byte/idle/overall deadline."""

    def __init__(self, phase: str, timeout_seconds: float) -> None:
        self.code = "provider_timeout"
        self.phase = phase
        self.timeout_seconds = timeout_seconds
        super().__init__(f"Provider planning timed out ({phase}) after {timeout_seconds:.1f}s.")
