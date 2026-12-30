"""Select hosted search for a permitted agent request on its negotiated route."""
from __future__ import annotations

from urllib.parse import urlsplit

from backend.providers.errors import public_error_detail, transport_error
from credential_redaction import redact_credential_text, redact_persistence_text
from provider_protocol_negotiation import DEEPSEEK_CURRENT_FLASH_MODEL

# Identity token consumed by the host timeline writer. It never crosses the
# host boundary; the writer replaces it with the public marker after identity check.
_WEB_SEARCH_RECEIPT = object()


def native_search_tool(settings) -> dict | None:
    """Return a provider tool declaration, never a local callable or a credential."""
    if not getattr(settings, "native_web_search", False):
        return None
    provider, protocol = settings.llm_provider, settings.llm_api_type
    model = settings.llm_model.strip().lower().removeprefix("models/")
    if provider == "deepseek" and model == DEEPSEEK_CURRENT_FLASH_MODEL and protocol in {"responses", "messages", "chat_completions"}:
        tool = {"type": "deepseek_web_search"}
        if protocol == "messages":
            tool["name"] = tool["type"]
        return tool
    if provider in {"openai", "chatgpt"} and protocol == "responses":
        if model.startswith("gpt-4.1-nano") or (
            model.startswith("gpt-5") and settings.gemini_thinking_level == "minimal"
        ):
            return None
        return {"type": "web_search"}
    if provider == "anthropic" and protocol == "messages":
        return {"type": "web_search_20250305", "name": "web_search"}
    if provider in {"gemini", "vertexai"} and protocol == "generate_content" and model.startswith(("gemini-3", "gemini-4")):
        # Mixed function declarations and Google Search need the server parts
        # in GenerateContent. Older SDKs cannot preserve them for the next turn.
        from google.genai import types
        if "include_server_side_tool_invocations" in types.ToolConfig.model_fields:
            return {"google_search": {}}
    # OpenRouter can send even engine="native" to a third-party engine.
    # Keep unconfirmed routes on the existing client search.
    return None


def search_unsupported(exc: Exception, settings) -> bool:
    """Retry only an explicit refusal of this tool before the provider starts generating."""
    if getattr(exc, "stream_started", False) or not native_search_tool(settings):
        return False
    detail = public_error_detail(exc)
    status = detail.get("statusCode") or getattr(transport_error(exc), "code", None)
    if status not in (400, 422):
        return False
    reason = (detail.get("providerCode", "") + " " + detail.get("providerMessage", "")).lower().replace("_", " ")
    if settings.llm_api_type == "generate_content" and "tool use with function calling is unsupported" in reason:
        return True
    return (any(name in reason for name in ("web search", "google search", "googlesearch", "includeserversidetoolinvocations"))
            and any(word in reason for word in ("unsupported", "not support", "unknown tool",
                                               "invalid tool type", "not available", "cannot be combined",
                                               "not compatible", "unknown name", "invalid value")))


def _objects(items):
    if isinstance(items, list):
        yield from (item for item in items if isinstance(item, dict))


def _source(row):
    """Public projection only. Never expose queries, signatures or result documents."""
    if not isinstance(row, dict):
        return None
    if isinstance(row.get("url_citation"), dict):
        row = row["url_citation"]
    url = row.get("url") or row.get("uri")
    if not isinstance(url, str) or not url or redact_credential_text(url) != url:
        return None
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None:
            return None
    except ValueError:
        return None
    title = row.get("title")
    return {"url": url, "title": redact_persistence_text(title) if isinstance(title, str) else ""}


def publish_search_result(timeline, provider: str, receipt: dict, usage: dict) -> None:
    """Publish one activity for the provider request, without a second local tool dispatch."""
    citations = []
    results = []
    calls = []
    failed = False
    count = 0
    for step in _objects(receipt.get("server_tool_calls")):
        calls.extend(_objects(step.get("calls")))
    citations.extend(_objects(receipt.get("annotations")))
    for item in _objects(receipt.get("responses_output")):
        if item.get("type") == "web_search_call":
            calls.append(item)
        elif item.get("type") == "message":
            for part in _objects(item.get("content")):
                citations.extend(_objects(part.get("annotations")))
    for call in calls:
        action = call.get("action")
        if isinstance(action, dict):
            count += action.get("type") == "search"
            results.extend(_objects(action.get("sources")))
        results.extend(_objects(call.get("sources")))
        results.append(call.get("page"))
        failed |= bool(call.get("error")) or call.get("status") == "failed"

    for block in _objects(receipt.get("anthropic_content")):
        kind = block.get("type")
        if kind == "server_tool_use" and block.get("name") in ("web_search", "deepseek_web_search"):
            arguments = block.get("input")
            count += not isinstance(arguments, dict) or arguments.get("action", "search") == "search"
        elif kind in ("web_search_tool_result", "web_fetch_tool_result"):
            content = block.get("content")
            if isinstance(content, dict):
                failed |= bool(content.get("error_code"))
                results.append(content)
            else:
                results.extend(_objects(content))
        elif kind == "text":
            citations.extend(_objects(block.get("citations")))

    grounding = receipt.get("grounding_metadata") or {}
    queries = grounding.get("web_search_queries") or grounding.get("webSearchQueries")
    if isinstance(queries, list):
        count += len(queries)
    for chunk in _objects(grounding.get("grounding_chunks") or grounding.get("groundingChunks")):
        results.append(chunk.get("web"))

    counters = usage.get("server_tool_use") or {}
    count = counters.get("tool_search") or counters.get("web_search_requests") or count
    # A model may cite a URL from the prompt without doing a search.
    if not (count or calls or any(results) or failed):
        return
    sources = {}
    for row in [*citations, *results]:
        if source := _source(row):
            sources.setdefault(source["url"], source)
    search = {"provider": provider, "sources": list(sources.values())}
    if count:
        search["count"] = count
    timeline("tool_result", tool="vrcforge_web_search", status="failed" if failed else "completed",
             call_trace={"webSearch": search, "webSearchTrusted": _WEB_SEARCH_RECEIPT})
