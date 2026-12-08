from __future__ import annotations


class PlannerProviderNotConfiguredError(RuntimeError):
    """The selected planner lane has no usable credential/configuration."""
