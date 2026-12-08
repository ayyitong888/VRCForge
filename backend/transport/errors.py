from __future__ import annotations

from functools import wraps
from typing import Any, Callable

from fastapi import HTTPException

from runtime_error_schema import runtime_error, runtime_error_from_exception


def http_error_detail(exc: HTTPException) -> Any:
    """Normalize middleware error responses onto the unified schema."""
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict) and detail.get("schema") == "vrcforge.runtime_error.v1":
        return detail
    return runtime_error("request_rejected", message=str(detail)[:400])


def runtime_http_error(
    code: str,
    status_code: int,
    exc: BaseException | None = None,
    *,
    message: str = "",
) -> HTTPException:
    """HTTPException carrying the unified error schema.

    Endpoint exception text here is endpoint-authored domain copy (these
    raises previously returned str(exc) verbatim); the schema keeps that
    message bounded at 500 chars while adding the stable code, and the
    frontend renders by code first. Raw str(exc) never bypasses the schema.
    """
    if exc is not None and not message:
        message = str(exc)
    error = (
        runtime_error_from_exception(code, exc, message=message)
        if exc is not None
        else runtime_error(code, message=message)
    )
    return HTTPException(status_code=status_code, detail=error)


def skill_package_error_response(exc: Exception) -> HTTPException:
    from backend.tools.contracts import AgentGatewayError
    from skill_packages import SkillPackageError

    if isinstance(exc, AgentGatewayError):
        status = exc.status_code
    else:
        status = 400 if isinstance(exc, SkillPackageError) else 500
    return runtime_http_error("skill_request_failed", status, exc)


def to_http_exception(exc: Exception) -> HTTPException:
    detail = str(exc)
    lowered = detail.lower()
    retryable = bool(getattr(exc, "retryable", False))
    status_code = 503 if retryable or "unity mcp server is not ready yet" in lowered or "cannot connect to unity mcp server" in lowered else 400
    result = HTTPException(status_code=status_code, detail=detail)
    # Preserve the established rejection object through HTTP/tool adapters.
    for field in ("external_error", "raw_result"):
        value = getattr(exc, field, None)
        if isinstance(value, dict):
            setattr(result, field, value)
    return result


def with_unity_http_errors[**P, R](operation: Callable[P, R]) -> Callable[P, R]:
    from backend.unity.results import UnityOperationRejected

    @wraps(operation)
    def call(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return operation(*args, **kwargs)
        except UnityOperationRejected as exc:
            raise to_http_exception(exc.error) from exc.error

    return call


def with_supervised_write_http_errors[**P, R](operation: Callable[P, R]) -> Callable[P, R]:
    from backend.application.supervised_writes import SupervisedWriteRejected

    @wraps(operation)
    def call(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return operation(*args, **kwargs)
        except SupervisedWriteRejected as exc:
            raise runtime_http_error("internal_error", exc.error.status_code, exc.error) from exc.error

    return call
