"""Project request metadata for timing and usage attribution before worker admission."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Mapping


_ATTEMPTS = ContextVar("provider_dispatch_attempts", default=None)


@dataclass
class DispatchAttempts:
    """One logical call or page. SDK resends update the ID without consuming caller retries."""

    count: int = 0
    previous: str = ""

    @staticmethod
    def current():
        return _ATTEMPTS.get() or DispatchAttempts()

    @contextmanager
    def bind(self):
        token = _ATTEMPTS.set(self)
        try:
            yield
        finally:
            _ATTEMPTS.reset(token)


def provider_request_context(context, config, request_index, request_phase, native_request):
    request_context: dict[str, Any] = {
        "sessionId": context.get("sessionId") or "",
        "turnId": context.get("turnId") or "",
        "clientTurnId": context.get("clientTurnId") or "",
        "taskId": context.get("clientTurnId") or "",
        "provider": config.provider,
        "model": str(config.model or ""),
        "requestOrdinal": request_index,
        "runtimePhase": request_phase,
    }
    if request_phase == "approval_review":
        request_context["phase"] = "审批"
    elif request_phase == "compaction":
        request_context["phase"] = "恢复"
    if native_request is not None:
        composition = native_request.get("_diagnosticComposition")
        if isinstance(composition, Mapping):
            request_context["nativeComposition"] = dict(composition)
        approval_context = native_request.get("_approvalTaskContext")
        if isinstance(approval_context, Mapping):
            request_context["approvalTaskContext"] = dict(approval_context)
        # Preserve only protocol/registry stage labels; the ledger helper
        # applies its allow-list and never stores arbitrary request text.
        for key in ("phase", "primaryPhase", "phases", "permission", "effect", "actionKind", "intent", "stage"):
            if key in native_request:
                request_context[key] = native_request[key]
        metadata = native_request.get("_requestMetadata")
        if isinstance(metadata, Mapping):
            for key in ("phase", "primaryPhase", "phases", "permission", "effect", "actionKind", "intent", "stage"):
                if key in metadata:
                    request_context[key] = metadata[key]
            if isinstance(metadata.get("toolMetadata"), Mapping):
                request_context["toolMetadata"] = metadata["toolMetadata"]
    return request_context
