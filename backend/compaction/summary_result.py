"""Decode a summary only after the provider has finished generating it."""
from __future__ import annotations

import json
from typing import Any, Mapping


class IncompleteSummary(ValueError):
    """A provider result without a normal text termination."""


def summary_content(result: Any) -> str | Mapping:
    # Direct summarizer callbacks supply content, not a provider response.
    if isinstance(result, (str, Mapping)):
        return result
    reason = getattr(result, "finish_reason", None)
    if reason != "stop":
        if not reason:
            raise IncompleteSummary("missing_finish_reason")
        raise IncompleteSummary("output_truncated" if reason == "length" else "unexpected_finish_reason")
    text = getattr(result, "text", None)
    if not isinstance(text, str):
        raise ValueError("schema_error")
    return text


def _narrative_payload(raw: str | Mapping) -> str | Mapping:
    if isinstance(raw, Mapping):
        return raw
    text = raw.strip()
    if not text:
        raise ValueError("empty_response")
    content = text
    if text.startswith("```"):
        fence, _, body = text.partition("\n")
        if fence.strip().lower() in {"```json", "```"}:
            content = body.removesuffix("```").strip()
            if not content:
                raise ValueError("empty_response")
            if fence.strip().lower() == "```json" and not content.startswith("{"):
                raise ValueError("schema_error")
    if not content.startswith(("{", "[")):
        return text
    try:
        envelope = json.loads(content)
    except json.JSONDecodeError as exc:
        if content.startswith("["):  # A bracketed heading can start ordinary prose.
            return text
        raise ValueError("schema_error") from exc
    if not isinstance(envelope, Mapping):
        raise ValueError("schema_error")
    return envelope


def narrative_response(result: Any, *, select_memory: bool) -> tuple[str, list[Any], set[str], dict | None]:
    envelope = _narrative_payload(summary_content(result))
    candidates = []
    superseded = set()
    need = None
    # A reply can itself contain a serialized handoff. Only unwrap whole
    # envelopes, leaving inline JSON examples and code in the prose untouched.
    for _ in range(2):
        if isinstance(envelope, str):
            break
        if envelope.get("truncated") or envelope.get("finish_reason") == "length":
            raise IncompleteSummary("output_truncated")
        if envelope.get("finish_reason", "stop") != "stop":
            raise IncompleteSummary("unexpected_finish_reason")
        if (envelope.get("action", "reply") != "reply" or envelope.get("actions")
                or envelope.get("tool_calls") or envelope.get("toolCalls")):
            raise ValueError("schema_error")
        reply = envelope.get("reply")
        if reply is None:
            reply = envelope.get("handoff")
        if not isinstance(reply, str):
            raise ValueError("schema_error")
        if select_memory and isinstance(envelope.get("memoryCandidates"), list):
            candidates = envelope["memoryCandidates"][:5]
        if isinstance(envelope.get("supersededSourceIds"), list):
            superseded.update(source_id.strip() for source_id in envelope["supersededSourceIds"]
                              if isinstance(source_id, str) and source_id.strip())
        if isinstance(envelope.get("guidanceNeed"), dict):
            need = envelope["guidanceNeed"]
        envelope = _narrative_payload(reply)
    if not isinstance(envelope, str):
        raise ValueError("schema_error")
    return envelope, candidates, superseded, need
