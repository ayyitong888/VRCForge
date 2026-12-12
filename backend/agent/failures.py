"""Classify planner failures and project them into runtime results."""
from __future__ import annotations

import re
import sys
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Mapping
from urllib.error import HTTPError

from backend.agent import contracts as turn_contracts
from backend.agent import responses as planner_responses
from backend.common import redaction
from backend.compaction import budget as compaction_budget
from backend.context import observations
from backend.providers import errors as provider_errors
from backend.tools import schemas as planner_schemas
from credential_redaction import redact_credential_text
from provider_runtime_adapters import ProviderResponseError, ProviderTokenLimitError
from responses_native_protocol import NativeFinalAnswerMissing
from runtime_error_schema import PROVIDER_HARD_ERROR_CODES, runtime_failure_channel


def _loaded_exception_types(module_name: str, *attr_names: str) -> tuple[type[BaseException], ...]:
    """Return loaded exception classes without eagerly importing heavy provider SDKs."""
    module = sys.modules.get(module_name)
    if module is None:
        return ()
    types: list[type[BaseException]] = []
    for attr_name in attr_names:
        candidate = getattr(module, attr_name, None)
        if isinstance(candidate, type) and issubclass(candidate, BaseException):
            types.append(candidate)
    return tuple(types)


def blocked_compaction_plan(compaction: dict[str, object] | None, *,
                            phase: str, planner_label: str = "", cancelled: bool = False) -> dict[str, object]:
    failure = (compaction or {}).get("failureClass")
    if cancelled or failure == "cancelled":
        code = "cancelled"
    elif failure == "suppressed_after_attempt":
        return {
            **compaction_budget.compaction_pause_plan("suppressed_after_attempt", "这份历史已尝试压缩，自动续跑已暂停。可手动压缩或发送新消息继续。"),
            "contextCompaction": compaction,
        }
    elif failure in {"still_over_threshold", "no_reduction", "insufficient_reduction",
                     "compactor_unavailable"}:
        code = "context_compaction_required"
    elif failure in PROVIDER_HARD_ERROR_CODES:
        code = failure
    else:
        code = "context_compaction_failed"
    plan = planner_failure_plan(cause_code=code, phase=phase, planner_label=planner_label)
    plan["contextCompaction"] = compaction
    plan["summary"] = (plan.get("hardError") or plan["businessStatus"])["message"]
    if code in {"cancelled", "context_compaction_required"}:
        plan["nextStep"] = code
    return plan


def planner_failure_plan(
    *,
    cause_code: str,
    phase: str,
    planner_label: str,
    transport_phase: str = "",
    provider_error: Exception | None = None,
    invalid_response_preview: str = "",
    invalid_response_stage: str = "",
    format_correction: Mapping[str, object] | None = None,
    retry_attempts: int = 0,
    retry_decision: str = "",
    model_reply: str = "",
    public_messages: list[dict[str, str]] | None = None,
) -> dict[str, object]:
    post_tool = phase == "post_tool"
    invalid_response = cause_code == "planner_invalid_response"
    image_transport_unsupported = cause_code == "provider_image_transport_unsupported"
    image_not_bound = cause_code == "provider_image_not_bound"
    not_configured = cause_code == "provider_not_configured"
    token_limit = cause_code == "provider_token_limit"
    if cause_code == "native_final_answer_missing":
        message = "The model stopped without a final answer."
    elif cause_code == "cancelled":
        message = "Request cancelled."
    elif cause_code == "context_compaction_required":
        message = "上下文压缩未能腾出足够空间。请选择上下文窗口更大的模型，或在新对话中带上相关信息继续。"
    elif cause_code == "context_compaction_failed":
        message = "上下文压缩失败，本轮已暂停。请重新执行压缩。"
    elif cause_code == "native_runtime_state_missing":
        message = "本轮请求缺少运行状态快照，已停止发送。"
    elif cause_code == "context_window_exceeded":
        message = "模型拒绝了超出输入窗口的请求。已执行的工具结果已保留。请缩小本轮输入后继续。"
    elif not_configured:
        message = (
            "当前还没有配置可用的模型 Provider 或 API Key，所以这条请求没有执行任何工具。"
            "请先在设置里完成 Provider 配置后重试。"
        )
    elif token_limit:
        message = (
            ("上一步工具已经执行，结果也已保留，但模型响应达到 token 限制，未形成完整答复。" if post_tool
             else "模型响应达到 token 限制，未形成完整答复，本轮未执行工具。")
            + "已停止，未自动重试或执行不完整工具调用。请缩小本轮读取范围，或确认输出预算后再继续。"
        )
    elif image_transport_unsupported:
        message = "当前 Provider 协议无法在主规划请求中传输图片。本轮未调用独立识图模型，也未执行工具；请切换到支持图片的协议或启用独立识图模型。"
    elif image_not_bound:
        message = "当前图片无法安全绑定到本轮用户消息，因此没有发送模型请求或执行工具；请重试。"
    elif post_tool and invalid_response:
        message = (
            "上一步工具已经执行，结果也已保留，但模型返回的下一步规划格式无效。"
            "规划失败后未再执行工具，请重试。"
        )
    elif cause_code == "native_history_save_failed":
        message = (
            "本地会话历史保存失败，文件替换已作有限重试；已执行的工具没有重放。"
            "本轮已停止，请排除本地文件占用或权限问题后继续。"
        )
    elif cause_code in PROVIDER_HARD_ERROR_CODES:
        message = {
            "provider_connection_failed": "与模型 Provider 的连接中断。",
            "provider_timeout": "模型 Provider 请求超时。",
            "provider_rate_limited": "模型 Provider 限流（429）。",
            "provider_not_found": "模型 Provider 返回 404，所请求的模型或端点不存在。",
            "provider_server_error": "模型 Provider 返回服务器错误。",
            "provider_capacity": "模型 Provider 容量不足。",
            "provider_auth_failed": "模型 Provider 鉴权失败。",
            "provider_auth": "模型服务鉴权失败。请在设置中重新登录或更新 API Key，然后继续。",
            "provider_transient": "模型服务暂时不可用。请检查网络连接，稍后重试。",
            "provider_credit": "模型服务额度不足。请补充额度或切换有可用额度的账号后继续。",
            "provider_request": "模型服务拒绝了压缩请求。请检查所选模型和服务配置后重试。",
        }[cause_code]
        if post_tool:
            message = "上一步工具已执行，结果也已保留。" + message
    elif post_tool:
        message = (
            "上一步工具已经执行，结果也已保留，但读取结果后的下一次模型规划失败。"
            "规划失败后未再执行工具，请重试；如果仍然失败，再检查 Provider 连接或账户状态。"
        )
    elif invalid_response:
        message = (
            "模型已返回响应，但规划格式无效，所以本轮没有执行工具。"
            "请重试；如果持续出现，再检查所选模型是否支持结构化 JSON 输出。"
        )
    else:
        message = (
            "本轮模型规划请求失败，因此没有继续执行工具。"
            "请重试；如果仍然失败，再检查 Provider 连接、账户或模型可用性。"
        )
    planner_failure: dict[str, object] = {
        "code": cause_code,
        "phase": phase,
        "retryable": cause_code not in {"provider_not_configured", "provider_token_limit", "context_window_exceeded",
                                       "cancelled", "context_compaction_required", "provider_auth", "provider_credit", "provider_request"},
    }
    provider_error_details = (
        planner_provider_error_details(provider_error)
        if cause_code != "provider_not_configured"
        else {}
    )
    if provider_error_details:
        planner_failure["providerError"] = provider_error_details
    if provider_error is not None and provider_no_more_retry(provider_error):
        planner_failure["retryable"] = False
    if retry_attempts:
        planner_failure["retryAttempts"] = retry_attempts
    if retry_decision:
        planner_failure["retryDecision"] = retry_decision
    if cause_code == "planner_invalid_response":
        parse_diagnostics: dict[str, object] = {}
        planner_responses.parse_llm_plan_response(invalid_response_preview, diagnostics=parse_diagnostics)
        planner_failure["invalidResponse"] = {
            **parse_diagnostics,
            "responseCharacters": len(invalid_response_preview),
            "stage": str(invalid_response_stage or "response_validation")[:80],
            "preview": observations.sanitize_planner_observation_text(
                invalid_response_preview,
                1_200,
                preserve_whitespace=True,
            ),
        }
    plan: dict[str, object] = {
        **({"formatCorrection": dict(format_correction)} if format_correction else {}),
        **({"reason": cause_code} if cause_code == "native_final_answer_missing" else {}),
        "summary": (message if cause_code == "native_final_answer_missing"
                    else "The model planner failed before producing a valid next action."),
        "reply": model_reply,
        **({"_modelReply": model_reply} if model_reply.strip() else {}),
        **({"publicMessages": public_messages} if public_messages else {}),
        **runtime_failure_channel(
            cause_code,
            message=message,
            detail={
                "phase": phase,
                **provider_errors.upstream_detail(provider_error_details),
            },
            retryable=planner_failure["retryable"],
        ),
        "planner": "llm",
        "plannerLabel": planner_label,
        "plannerFailed": True,
        "plannerFailure": planner_failure,
        "shellNeeded": False,
        "shellCommand": "",
        "skillNeeded": False,
        "skillTool": "",
        "skillCategory": "",
        "skillParams": {},
        "writeNeeded": False,
        "writeTool": "",
        "writeParams": {},
        "continueLoop": False,
        "nextStep": "planner_failed",
    }
    if transport_phase in {"first_byte", "idle", "overall"}:
        plan["plannerFailure"]["transportPhase"] = transport_phase
    if not_configured:
        plan["providerConnected"] = False
    elif post_tool:
        # The same frozen Provider turn already produced the action that
        # led to the preserved tool result, so it was configured and
        # reachable earlier in this exact turn.
        plan["providerConnected"] = True
    return plan


def planner_argument_error_plan(
    *,
    base: Mapping[str, object],
    action_kind: str,
    tool_name: str,
    arguments: object,
    validation: Mapping[str, object],
    phase: str,
) -> dict[str, object]:
    return {
        **dict(base),
        "summary": str(
            validation.get("summary")
            or "Tool arguments do not match the registered shallow schema."
        ),
        "reply": base.get("_modelReply", ""),
        "argumentValidation": {
            "ok": False,
            "code": "planner_invalid_response",
            "actionKind": str(action_kind or ""),
            "tool": str(tool_name or ""),
            "actionId": planner_schemas.planner_argument_validation_id(
                action_kind,
                tool_name,
                arguments,
            ),
            "summary": str(validation.get("summary") or ""),
            "issues": list(validation.get("issues") or []),
            **({"nextRequest": {**validation["nextRequest"], "tool": tool_name}}
               if isinstance(validation.get("nextRequest"), dict) else {}),
            **({"legalBlocks": list(validation["legalBlocks"])} if "legalBlocks" in validation else {}),
        },
        "plannerFailure": {
            "code": "planner_invalid_response",
            "phase": phase,
            "retryable": True,
        },
        "continueLoop": True,
        "nextStep": "planner_invalid_response",
    }


def provider_http_status(exc: Exception) -> int | None:
    exc = provider_errors.transport_error(exc)
    status = getattr(exc, "status_code", None)
    if type(status) is not int:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    if type(status) is not int and isinstance(
        exc,
        (HTTPError, *_loaded_exception_types("google.genai.errors", "APIError")),
    ):
        status = exc.code
    return status if type(status) is int and 100 <= status <= 599 else None


def provider_input_overflow(exc: Exception) -> bool:
    status = provider_http_status(exc)
    if status not in {None, 400, 413, 422}:
        return False
    transport = provider_errors.transport_error(exc)
    error = provider_errors.error_fields(provider_errors.response_body(exc))
    code = (getattr(exc, "stream_error_code", None) or error.get("code")
            or getattr(transport, "code", None))
    if isinstance(code, str) and code in {"context_length_exceeded", "context_window_exceeded"}:
        return True
    if status not in {400, 422} and not getattr(exc, "stream_error_message", None):
        return False
    message = str(getattr(exc, "stream_error_message", None) or error.get("message") or transport).casefold()
    return bool(re.search(
        r"\b(?:input|prompt)(?: token count| length)?(?: \([\d,]+(?: tokens)?\))? exceeds (?:the )?"
        r"(?:(?:model's )?(?:maximum )?context (?:window|length)|maximum number of tokens allowed)"
        r"|\bprompt is too long\b|\binput token count is [\d,]+ but (?:the )?model only supports up to\b",
        message,
    ))


def planner_failure_code(exc: Exception) -> str:
    from backend.sessions.history_format import NativeHistoryPersistenceError
    if isinstance(exc, turn_contracts.NativeRuntimeStateMissing):
        return "native_runtime_state_missing"
    if isinstance(exc, NativeHistoryPersistenceError):
        return "native_history_save_failed"
    if isinstance(exc, provider_errors.PlannerProviderNotConfiguredError):
        return "provider_not_configured"
    if isinstance(exc, ProviderTokenLimitError):
        return "provider_token_limit"
    if isinstance(exc, NativeFinalAnswerMissing) or isinstance(exc.__cause__, NativeFinalAnswerMissing):
        return "native_final_answer_missing"
    if isinstance(exc, turn_contracts.RuntimePlannerError):
        return "planner_invalid_response"
    if provider_input_overflow(exc):
        return "context_window_exceeded"
    transport_error = provider_errors.transport_error(exc)
    message = str(exc).casefold()
    status_code = provider_http_status(exc)
    fields = provider_errors.error_fields(provider_errors.response_body(exc))
    stream_error_code = str(getattr(exc, "stream_error_code", None) or fields.get("code")
                            or fields.get("status") or fields.get("type") or "").strip().casefold()
    if status_code in {401, 403}:
        return "provider_auth_failed"
    if status_code == 404:
        return "provider_not_found"
    if status_code == 408:
        return "provider_timeout"
    if status_code == 429:
        return "provider_rate_limited"
    overloaded = stream_error_code in {
        "capacity", "capacity_exceeded", "model_capacity_exceeded",
        "server_overloaded", "server_is_overloaded", "overloaded", "overloaded_error",
    }
    if status_code in {502, 503, 504} and (overloaded or (
        stream_error_code in {"", "server_error", "internal_server_error"}
        and re.search(r"\b(?:overload(?:ed)?|at capacity|capacity (?:unavailable|exceeded))\b",
                      str(fields.get("message") or message), re.IGNORECASE)
    )):
        return "provider_capacity"
    if status_code is not None and 500 <= status_code <= 599:
        return "provider_server_error"
    if status_code is None:
        if stream_error_code in {"rate_limit_exceeded", "rate_limited", "rate_limit"}:
            return "provider_rate_limited"
        if overloaded:
            return "provider_capacity"
        if stream_error_code in {"server_error", "internal_server_error"}:
            return "provider_server_error"
        if stream_error_code in {"invalid_api_key", "authentication_error", "permission_denied"}:
            return "provider_auth_failed"
        if stream_error_code == "model_not_found":
            return "provider_not_found"
        if isinstance(
            transport_error,
            (
                TimeoutError,
                *_loaded_exception_types("openai", "APITimeoutError"),
                *_loaded_exception_types("anthropic", "APITimeoutError"),
                *_loaded_exception_types("httpx", "TimeoutException"),
            ),
        ) or (
            getattr(exc, "code", None) == "provider_timeout"
            and planner_transport_phase(exc)
        ):
            return "provider_timeout"
        if isinstance(
            transport_error,
            (
                ConnectionError,
                *_loaded_exception_types("openai", "APIConnectionError"),
                *_loaded_exception_types("anthropic", "APIConnectionError"),
                *_loaded_exception_types("httpx", "NetworkError", "RemoteProtocolError"),
            ),
        ):
            return "provider_connection_failed"
    if isinstance(exc, ProviderResponseError) and not stream_error_code:
        return "planner_invalid_response"
    if any(marker in message for marker in ("quota", "credit", "billing", "insufficient balance")):
        return "provider_credit_unavailable"
    return "provider_request_failed"


def provider_retry_reason(exc: Exception) -> str:
    """Return a retry reason only before provider output has started."""
    if getattr(exc, "stream_started", None) is not False:
        return ""
    code = planner_failure_code(exc)
    if code in {"provider_connection_failed", "provider_timeout", "provider_rate_limited", "provider_capacity"}:
        return {
            "provider_connection_failed": "connection",
            "provider_timeout": "timeout",
            "provider_rate_limited": "rate_limit",
            "provider_capacity": "capacity",
        }[code]
    # HTTP 503 is retryable without provider-specific capacity wording.
    # Keep its final diagnosis generic rather than claiming a connection
    # failure or capacity issue that the response did not establish.
    if code == "provider_server_error" and provider_http_status(exc) == 503:
        return "server_error"
    return ""


def _retry_headers(exc: Exception) -> dict[str, str]:
    source = provider_errors.transport_error(exc)
    body = provider_errors.response_body(exc)
    result = {}
    for headers in (provider_errors.error_fields(body).get("headers"),
                    body.get("headers") if isinstance(body, Mapping) else None,
                    getattr(source, "headers", None), getattr(getattr(source, "response", None), "headers", None)):
        if isinstance(headers, Mapping):
            for name, value in headers.items():
                if isinstance(name, str) and name.lower() in {"x-retry-metadata", "x-no-more-retry", "x-should-retry", "retry-after"}:
                    result[name.lower()] = str(value).strip()
    return result


def _retry_after(headers: Mapping[str, str]) -> float | None:
    value = headers.get("retry-after")
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        try:
            return (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return None


def provider_no_more_retry(exc: Exception) -> bool:
    if bool(getattr(exc, "no_more_retry", False)):
        return True
    headers = _retry_headers(exc)
    # A server's minimum delay must not be shortened to fit the interactive wait limit.
    if (headers.get("x-retry-metadata", "").upper() == "NO_MORE_RETRY"
            or headers.get("x-no-more-retry", "").lower() in {"1", "true", "yes"}
            or headers.get("x-should-retry", "").lower() == "false"
            or (_retry_after(headers) or 0) > 5):
        return True
    fields = provider_errors.error_fields(provider_errors.response_body(exc))
    code = str(getattr(exc, "stream_error_code", None) or fields.get("code") or "").casefold()
    # Only a structured terminal state can suppress an otherwise transient
    # failure. Free text (including quoted user input) is not a retry directive.
    return (fields.get("retryable") is False or code in {"no_more_retry", "no-more-retry"}
            or bool(re.search(r"(?:^|[._:-])(?:disabled|stopped)$", code)))


def provider_retry_delay(exc: Exception, attempt: int) -> float:
    retry_after = _retry_after(_retry_headers(exc))
    if retry_after is not None:
        return min(5.0, max(0.1, retry_after))
    return min(2.0, 0.25 * (2 ** max(0, attempt - 1)))


def planner_provider_error_details(exc: Exception | None) -> dict[str, object]:
    if exc is None:
        return {}
    details: dict[str, object] = {
        "type": type(exc).__name__,
        "message": redact_credential_text(str(exc)).replace("[REDACTED]", "<redacted>")[:2_000],
    }
    exception_fields = exc.__dict__
    if isinstance(started := exception_fields.get("stream_started"), bool):
        details["streamStarted"] = started
    if (status_code := provider_http_status(exc)) is not None:
        details["statusCode"] = status_code
    body = provider_errors.response_body(exc)
    if isinstance(body, Mapping):
        details["body"] = redaction.copy_planner_value(dict(body))
    elif isinstance(body, str) and body:
        details["body"] = redact_credential_text(body)
    if headers := _retry_headers(exc):
        retry_after = headers.get("retry-after")
        if retry_after is not None:
            details["retryAfter"] = str(retry_after)[:40]
        if str(headers.get("x-no-more-retry") or "").casefold() in {"1", "true", "yes"}:
            details["noMoreRetry"] = True
    stream_error_code = exception_fields.get("stream_error_code")
    if isinstance(stream_error_code, str) and stream_error_code.strip():
        details["streamErrorCode"] = stream_error_code.strip()[:100]
    stream_error_message = exception_fields.get("stream_error_message")
    if isinstance(stream_error_message, str) and stream_error_message.strip():
        details["streamErrorMessage"] = redact_credential_text(stream_error_message)
    stream_error_status = exception_fields.get("stream_error_status")
    if isinstance(stream_error_status, str) and stream_error_status.strip():
        details["streamErrorStatus"] = stream_error_status.strip()[:40]
    stream_error_status_code = exception_fields.get("stream_error_status_code")
    if type(stream_error_status_code) is int and stream_error_status_code > 0:
        details["streamErrorStatusCode"] = stream_error_status_code
    if code := provider_errors.upstream_detail(details).get("providerCode"):
        details["code"] = code
    return details


def planner_transport_phase(exc: Exception) -> str:
    phase = str(exc.__dict__.get("phase") or "").strip().lower()
    return phase if phase in {"first_byte", "idle", "overall"} else ""
