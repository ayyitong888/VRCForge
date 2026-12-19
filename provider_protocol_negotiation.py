"""Pure provider/model protocol negotiation policy.

The module decides which request protocols may be attempted.  It owns no
credentials, clients, persistence, or network activity.  Callers remain
responsible for enforcing the same configured endpoint and for retrying only
before any provider output has been observed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable

from backend.providers.errors import error_fields, response_body


DEEPSEEK_AUTO_MODEL = "deepseek-auto"
DEEPSEEK_FLASH_MODEL = "deepseek-v4-flash"
# The official DeepSeek harness also exposes this additional model identifier.
# Keep it distinct rather than rewriting the configured wire model.
DEEPSEEK_CURRENT_FLASH_MODEL = "deepseek-flash"
DEEPSEEK_FLASH_MODELS = frozenset({DEEPSEEK_FLASH_MODEL, DEEPSEEK_CURRENT_FLASH_MODEL})
DEEPSEEK_PRO_MODEL = "deepseek-v4-pro"


def effective_reasoning_effort(provider: str, model: str, level: str) -> str:
    """Canonicalize documented wire aliases only for the models that accept them."""
    if provider == "deepseek" and model in DEEPSEEK_FLASH_MODELS | {DEEPSEEK_PRO_MODEL}:
        if level == "minimal":
            return "low"
        if level in {"medium", "xhigh"}:
            return "high"
    return level


def require_explicit_provider_model(provider: str, model: str) -> None:
    if provider.strip().lower() == "deepseek" and model.strip() == DEEPSEEK_AUTO_MODEL:
        raise ValueError(
            "Select a DeepSeek model explicitly; automatic selection applies only to the communication protocol."
        )


@dataclass(frozen=True, slots=True)
class ProviderProtocolCandidate:
    """One same-provider endpoint candidate, ordered by preference."""

    provider: str
    model: str
    api_type: str


def provider_protocol_candidates(
    provider: str,
    model: str,
    requested_api_type: object,
) -> tuple[ProviderProtocolCandidate, ...]:
    """Return an ordered, bounded candidate list.

    Explicit protocol selections are pins and therefore always return exactly
    one candidate.  Only ``auto`` may return alternative protocols; every
    candidate preserves the user's selected model.
    """

    provider_id = str(provider).strip().lower()
    model_id = str(model).strip()
    requested = str(requested_api_type or "auto").strip().lower()

    require_explicit_provider_model(provider_id, model_id)

    if provider_id == "chatgpt":
        if requested not in {"auto", "responses"}:
            raise ValueError("ChatGPT plan usage requires Responses.")
        return (ProviderProtocolCandidate(provider_id, model_id, "responses"),)

    if requested != "auto":
        return (ProviderProtocolCandidate(provider_id, model_id, requested),)

    if provider_id == "deepseek":
        if model_id in DEEPSEEK_FLASH_MODELS | {DEEPSEEK_PRO_MODEL}:
            return (
                ProviderProtocolCandidate(provider_id, model_id, "responses"),
                ProviderProtocolCandidate(provider_id, model_id, "messages"),
                ProviderProtocolCandidate(provider_id, model_id, "chat_completions"),
            )
        return (ProviderProtocolCandidate(provider_id, model_id, "chat_completions"),)
    if provider_id == "openai":
        return (
            ProviderProtocolCandidate(provider_id, model_id, "responses"),
            ProviderProtocolCandidate(provider_id, model_id, "chat_completions"),
        )
    if provider_id == "custom":
        return tuple(
            ProviderProtocolCandidate(provider_id, model_id, api_type)
            for api_type in ("responses", "chat_completions", "messages", "generate_content")
        )
    if provider_id in {"gemini", "vertexai"}:
        return (ProviderProtocolCandidate(provider_id, model_id, "generate_content"),)
    if provider_id == "anthropic":
        return (ProviderProtocolCandidate(provider_id, model_id, "messages"),)
    return (ProviderProtocolCandidate(provider_id, model_id, "chat_completions"),)


def supported_provider_api_types(provider: str, model: str) -> tuple[str, ...]:
    """Return protocols a user may explicitly pin for this configuration."""

    provider_id = str(provider).strip().lower()
    model_id = str(model).strip()
    if provider_id == "chatgpt":
        return ("responses",)
    if provider_id == "custom":
        return ("responses", "chat_completions", "messages", "generate_content")
    if provider_id == "openai":
        return ("responses", "chat_completions")
    if provider_id == "deepseek":
        if model_id == DEEPSEEK_AUTO_MODEL:
            return ()
        if model_id in DEEPSEEK_FLASH_MODELS | {DEEPSEEK_PRO_MODEL}:
            return ("responses", "messages", "chat_completions")
        return ("chat_completions",)
    if provider_id in {"gemini", "vertexai"}:
        return ("generate_content",)
    if provider_id == "anthropic":
        return ("messages",)
    return ("chat_completions",)


def is_explicit_protocol_compatibility_error(error: BaseException) -> bool:
    """Classify only errors that safely prove a protocol is unavailable.

    Authentication, rate limits, timeouts, server failures, generic validation
    errors, and ambiguous transport failures deliberately return ``False``.
    """

    for current in _error_chain(error):
        status = _status_code(current)
        if status == 404 and isinstance(current, Exception):
            return not _identifies_resource(current)
        if status in {405, 415, 501}:
            return True
        if status != 400:
            continue
        text = _bounded_error_text(current)
        if any(marker in text for marker in (
            "unsupported endpoint",
            "unsupported protocol",
            "unknown endpoint",
            "responses api is not supported",
            "not enabled for the responses api",
            "messages api is not supported",
            "generatecontent is not supported",
        )):
            return True
    return False


def _identifies_resource(error: Exception) -> bool:
    # A missing model or deployment does not imply a missing API route.
    # Interpret only structured identifiers, never the provider's prose.
    fields = error_fields(response_body(error))
    for key in ("code", "type", "param"):
        value = fields.get(key) or getattr(error, key, None)
        if isinstance(value, str):
            identifier = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", value).casefold()
            if re.search(r"(?:^|[._:-])(?:model|deployment|resource)(?:$|[._:-])", identifier):
                return True
    return False


def _error_chain(error: BaseException) -> Iterable[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        cause = getattr(current, "__cause__", None)
        context = getattr(current, "__context__", None)
        current = cause if isinstance(cause, BaseException) else context if isinstance(context, BaseException) else None


def _status_code(error: BaseException) -> int | None:
    for value in (
        getattr(error, "status_code", None),
        getattr(getattr(error, "response", None), "status_code", None),
    ):
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _bounded_error_text(error: BaseException) -> str:
    values: list[Any] = [str(error)]
    body = getattr(error, "body", None)
    if isinstance(body, dict):
        values.extend(body.get(key) for key in ("code", "type", "message"))
        nested = body.get("error")
        if isinstance(nested, dict):
            values.extend(nested.get(key) for key in ("code", "type", "message"))
    return " ".join(str(value or "") for value in values)[:2000].lower()
