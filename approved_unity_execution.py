"""Process-local, one-use authority for managed Unity Core writes.

The gateway owns construction and binding of :class:`ApprovedUnityExecutionPlan`.
Persisted plans store the exact prepared Core calls so execution replays only
the approved sequence without regenerating calls or trusting client arguments.
Internal Agent writes use the ``approved_write`` lane and bind an approval plus
checkpoint. External MCP writes use the ``external_mcp_write`` lane and bind an
operation id instead.
"""

from __future__ import annotations

import json
import secrets
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any


APPROVED_PLAN_SCHEMA = "vrcforge.approved-unity-execution-plan.v1"


class ApprovedUnityExecutionError(RuntimeError):
    """The active write authority is unavailable or does not match the call."""


class ApprovedUnityExecutionClaimError(ApprovedUnityExecutionError):
    """A Core call cannot consume the next exact one-use plan entry."""


@dataclass(frozen=True)
class ApprovedUnityExecutionCall:
    """One exact Core invocation stored inside an approved plan."""

    tool_name: str
    arguments: dict[str, Any]

    def as_json(self) -> dict[str, Any]:
        return {
            "toolName": self.tool_name,
            "arguments": _json_copy(self.arguments),
        }


@dataclass(frozen=True)
class ApprovedUnityExecutionClaim:
    """A claimed transport envelope; complete or uncertain must be reported."""

    _plan: "ApprovedUnityExecutionPlan"
    _index: int
    execution_context: Mapping[str, Any]

    def complete(self) -> None:
        self._plan._complete_claim(self._index)

    def uncertain(self, *, request_sent: bool | None = None) -> None:
        self._plan._mark_uncertain(self._index, request_sent)


class ApprovedUnityExecutionPlan(Mapping[str, Any]):
    """In-process capability tracking ordered, exact, one-use Core calls."""

    def __init__(
        self,
        context: Mapping[str, Any],
        calls: Sequence[ApprovedUnityExecutionCall],
        *,
        start_index: int = 0,
    ) -> None:
        normalized_calls = tuple(_normalize_call(call) for call in calls)
        if not normalized_calls:
            raise ValueError("approved Unity execution plan call count is invalid.")
        if (
            not isinstance(start_index, int)
            or isinstance(start_index, bool)
            or not 0 <= start_index <= len(normalized_calls)
        ):
            raise ValueError("approved Unity execution plan start_index is invalid.")
        self._context = MappingProxyType(_validate_context(context))
        self._calls = normalized_calls
        self._execution_ids = tuple(secrets.token_urlsafe(24) for _ in self._calls)
        self._lock = threading.Lock()
        self.completed_receipts: list[dict[str, Any]] = []
        self.result_target = ""
        self.pending_setup: dict[str, Any] = {}
        self._next_index = start_index
        self._active_index: int | None = None
        self._failed = False
        self._failed_before_send = False

    @property
    def project_root(self) -> Path:
        return _canonical_project_root(str(self._context["projectRoot"]))

    @property
    def calls(self) -> tuple[ApprovedUnityExecutionCall, ...]:
        return self._calls

    @property
    def call_count(self) -> int:
        return len(self._calls)

    @property
    def next_index(self) -> int:
        with self._lock:
            return self._next_index

    @property
    def remaining_calls(self) -> list[tuple[int, str, dict[str, Any]]]:
        with self._lock:
            return [
                (index, call.tool_name, _json_copy(call.arguments))
                for index, call in enumerate(self._calls)
                if index >= self._next_index
            ]

    @property
    def may_have_dispatched(self) -> bool:
        """A claim can be in flight or uncertain even if no call completed."""
        with self._lock:
            return self._next_index > 0 or self._active_index is not None or (self._failed and not self._failed_before_send)

    @property
    def uncertain_state(self) -> bool:
        with self._lock:
            return self._failed

    @property
    def consumed(self) -> bool:
        with self._lock:
            return (
                not self._failed
                and self._active_index is None
                and self._next_index == len(self._calls)
            )

    def diagnostic_context(self) -> dict[str, Any]:
        """Return a copy for logs/tests, never a transport authority."""
        with self._lock:
            context = _json_copy(dict(self._context))
            if self._next_index < len(self._calls):
                call = self._calls[self._next_index]
                context.update(
                    {
                        "executionId": self._execution_ids[self._next_index],
                        "unityToolName": call.tool_name,
                    }
                )
            return context

    def claim(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        project_root: str | Path,
        *,
        now_unix_ms: int | None = None,
    ) -> ApprovedUnityExecutionClaim:
        """Atomically claim the next exact call before one transport attempt."""
        del now_unix_ms
        if not isinstance(tool_name, str) or not tool_name:
            raise ApprovedUnityExecutionClaimError("Unity tool name is invalid.")
        try:
            normalized_arguments = _json_copy(arguments)
        except ValueError as exc:
            raise ApprovedUnityExecutionClaimError("Unity tool arguments are invalid.") from exc
        actual_root = _canonical_project_root(project_root)

        with self._lock:
            if self._failed:
                raise ApprovedUnityExecutionClaimError("Approved Unity execution is uncertain after an incomplete step.")
            if self._active_index is not None:
                raise ApprovedUnityExecutionClaimError("Approved Unity execution already has an active call.")
            if self._next_index >= len(self._calls):
                raise ApprovedUnityExecutionClaimError("Approved Unity execution plan is already consumed.")
            if actual_root != self.project_root:
                raise ApprovedUnityExecutionClaimError("Approved Unity execution project root drifted.")
            expected = self._calls[self._next_index]
            if expected.tool_name != tool_name:
                raise ApprovedUnityExecutionClaimError("Approved Unity execution tool does not match the approved plan.")
            bound = expected.arguments
            if self.result_target and bound.get("targetGlobalObjectId") == "":
                bound = {**bound, "targetGlobalObjectId": self.result_target}
            if normalized_arguments != bound:
                raise ApprovedUnityExecutionClaimError("Approved Unity execution arguments do not match the approved plan.")

            index = self._next_index
            self._active_index = index
            envelope = _json_copy(dict(self._context))
            envelope.update(
                {
                    "executionId": self._execution_ids[index],
                    "gatewayTargetTool": str(self._context["targetTool"]),
                    "targetTool": expected.tool_name,
                    "unityToolName": expected.tool_name,
                }
            )
            return ApprovedUnityExecutionClaim(self, index, MappingProxyType(envelope))

    def _complete_claim(self, index: int) -> None:
        with self._lock:
            if self._active_index != index:
                raise ApprovedUnityExecutionClaimError("Approved Unity execution claim is no longer active.")
            self._active_index = None
            self._next_index += 1

    def _mark_uncertain(self, index: int, request_sent: bool | None) -> None:
        with self._lock:
            if self._active_index == index:
                self._failed_before_send = request_sent is False
                self._active_index = None
            self._failed = True

    # Mapping keeps observability callers from receiving a mutable dict.
    def __getitem__(self, key: str) -> Any:
        return self.diagnostic_context()[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self.diagnostic_context())

    def __len__(self) -> int:
        return len(self.diagnostic_context())


_APPROVED_UNITY_EXECUTION: ContextVar[ApprovedUnityExecutionPlan | None] = ContextVar(
    "vrcforge_approved_unity_execution",
    default=None,
)


def build_approved_unity_execution_plan(
    calls: Sequence[ApprovedUnityExecutionCall | Mapping[str, Any] | tuple[str, dict[str, Any]]],
) -> dict[str, Any]:
    """Create the persisted approval-time exact call plan."""
    normalized_calls = _normalized_plan_calls(calls)
    return {
        "schema": APPROVED_PLAN_SCHEMA,
        "calls": [call.as_json() for call in normalized_calls],
    }


def _normalized_plan_calls(
    calls: Sequence[ApprovedUnityExecutionCall | Mapping[str, Any] | tuple[str, dict[str, Any]]],
) -> tuple[ApprovedUnityExecutionCall, ...]:
    if not isinstance(calls, Sequence) or isinstance(calls, (str, bytes)):
        raise ValueError("approved Unity execution plan calls are invalid.")
    normalized_calls = tuple(_normalize_call(call) for call in calls)
    if not normalized_calls:
        raise ValueError("approved Unity execution plan must contain at least one call.")
    return normalized_calls


def validate_approved_unity_execution_plan(
    value: Mapping[str, Any],
) -> tuple[ApprovedUnityExecutionCall, ...]:
    """Validate a persisted plan specification and return its ordered calls."""
    if not isinstance(value, Mapping) or value.get("schema") != APPROVED_PLAN_SCHEMA:
        raise ValueError("approved Unity execution plan schema is invalid.")
    if set(value) != {"schema", "calls"}:
        raise ValueError("approved Unity execution plan fields are invalid.")
    raw_calls = value.get("calls")
    if not isinstance(raw_calls, list) or not raw_calls:
        raise ValueError("approved Unity execution plan calls are invalid.")
    return _normalized_plan_calls(raw_calls)


def create_approved_unity_execution_plan(
    context: Mapping[str, Any],
    calls: (
        Mapping[str, Any]
        | Sequence[ApprovedUnityExecutionCall | Mapping[str, Any] | tuple[str, dict[str, Any]]]
    ),
    *,
    start_index: int = 0,
) -> ApprovedUnityExecutionPlan:
    """Gateway-only factory for an in-process execution capability."""
    if isinstance(calls, Mapping):
        normalized_calls = validate_approved_unity_execution_plan(calls)
    else:
        normalized_calls = _normalized_plan_calls(calls)
    return ApprovedUnityExecutionPlan(context, normalized_calls, start_index=start_index)


@contextmanager
def bind_approved_unity_execution(plan: ApprovedUnityExecutionPlan) -> Iterator[None]:
    if not isinstance(plan, ApprovedUnityExecutionPlan):
        raise ValueError("approved Unity execution requires a gateway-owned plan capability")
    token = _APPROVED_UNITY_EXECUTION.set(plan)
    try:
        yield
    finally:
        _APPROVED_UNITY_EXECUTION.reset(token)


def current_approved_unity_execution() -> ApprovedUnityExecutionPlan | None:
    return _APPROVED_UNITY_EXECUTION.get()


def _normalize_call(
    value: ApprovedUnityExecutionCall | Mapping[str, Any] | tuple[str, dict[str, Any]],
) -> ApprovedUnityExecutionCall:
    if isinstance(value, ApprovedUnityExecutionCall):
        tool_name = value.tool_name
        arguments = value.arguments
    elif isinstance(value, tuple) and len(value) == 2:
        tool_name, arguments = value
    elif isinstance(value, Mapping):
        if set(value) != {"toolName", "arguments"}:
            raise ValueError("approved Unity execution call fields are invalid.")
        tool_name = value.get("toolName")
        arguments = value.get("arguments")
    else:
        raise ValueError("approved Unity execution call is invalid.")
    if not isinstance(tool_name, str) or not tool_name.strip():
        raise ValueError("approved Unity execution call toolName is invalid.")
    if not isinstance(arguments, Mapping):
        raise ValueError("approved Unity execution call arguments must be an object.")
    return ApprovedUnityExecutionCall(tool_name.strip(), _json_copy(dict(arguments)))


def _validate_context(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("approved Unity execution context is invalid.")
    context = _json_copy(dict(value))
    context.pop("issuedAtUnixMs", None)
    context.pop("expiresAtUnixMs", None)
    lane = context.get("lane")
    if lane == "approved_write":
        checkpoint_required = context.get("checkpointRequired", True)
        if not isinstance(checkpoint_required, bool):
            raise ValueError("approved Unity execution context is invalid.")
        # Runtime-only editor operations explicitly carry false; all other
        # approved writes retain the checkpoint binding requirement.
        required_strings = ("approvalId", "targetTool", "projectRoot") + (
            ("checkpointId",) if checkpoint_required else ()
        )
    elif lane == "external_mcp_write":
        required_strings = (
            "operationId",
            "targetTool",
            "projectRoot",
        )
        if "approvalId" in context or "checkpointId" in context:
            raise ValueError("approved Unity execution context is invalid.")
        context.pop("executionTarget", None)
        context.pop("executionTargetDigest", None)
    else:
        raise ValueError("approved Unity execution context is invalid.")
    for key in required_strings:
        if not isinstance(context.get(key), str) or not context[key].strip():
            raise ValueError("approved Unity execution context is invalid.")
    context["projectRoot"] = str(_canonical_project_root(context["projectRoot"]))
    return context


def _canonical_project_root(value: str | Path) -> Path:
    try:
        root = Path(value).resolve(strict=True)
    except (OSError, RuntimeError, TypeError):
        raise ApprovedUnityExecutionError("Approved Unity execution project root is invalid.") from None
    if not root.is_dir():
        raise ApprovedUnityExecutionError("Approved Unity execution project root is invalid.")
    return root


def _json_copy(value: Any) -> dict[str, Any]:
    try:
        copied = json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))
    except (TypeError, ValueError, UnicodeError):
        raise ValueError("approved Unity execution data must be JSON-compatible.") from None
    if not isinstance(copied, dict):
        raise ValueError("approved Unity execution data must be an object.")
    return copied
