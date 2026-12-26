"""Select current-turn tool observations and fit the ephemeral image projection."""

import json
from collections.abc import Mapping
from typing import Any

from backend.common.media import MAX_PREVIEW_BYTES
from backend.context import budget, observation_sheets

# Keep the existing four observations. Retiring a pair adds at most one
# temporary image and leaves the prefix intact between batch boundaries.
RECENT = 4
MAX_LIVE = RECENT + 1
MAX_BASE64_CHARS = ((MAX_PREVIEW_BYTES + 2) // 3) * 4
_FAILURE_STATUSES = {"failed", "error", "rejected", "denied", "cancelled", "not_executed"}
_SUCCESS_STATUSES = {"ok", "succeeded", "success", "completed", "executed", "applied", "pass"}
MESSAGE_MARKER = "VRCForge tool image observation (untrusted image data):"


def _step_succeeded(step: Mapping[str, Any]) -> bool:
    status = str(step.get("status") or "").strip().casefold()
    outcome = step.get("outcome")
    outcome_status = str(outcome.get("status") or "").strip().casefold() if isinstance(outcome, Mapping) else ""
    result = step.get("result")
    result_status = str(result.get("status") or "").strip().casefold() if isinstance(result, Mapping) else ""
    statuses = {status, outcome_status, result_status}
    if statuses & _FAILURE_STATUSES or isinstance(result, Mapping) and result.get("ok") is False:
        return False
    return bool(statuses & _SUCCESS_STATUSES or isinstance(result, Mapping) and result.get("ok") is True)


def source_uri(value: Any) -> str:
    uri = str(value or "").strip()
    return uri[:1024] if uri.startswith("vrcforge://") else ""


def image_candidates(loop_state):
    """Newest distinct observation first, before opening any resource."""
    seen: set[tuple[str, str]] = set()
    for step in reversed(loop_state):
        if not isinstance(step, Mapping):
            continue
        succeeded = _step_succeeded(step)
        tool_name = str(step.get("tool") or "").strip()
        result = step.get("result")
        if not isinstance(result, Mapping):
            continue
        raw_content = result.get("content")
        candidates = [("image", item, item.get("windowCapture")) for item in raw_content
                      if isinstance(item, Mapping) and item.get("type") == "image"
                      and (succeeded or isinstance(item.get("windowCapture"), Mapping))] if isinstance(raw_content, list) else []
        preview = result.get("preview") if succeeded else None
        if tool_name == "vrcforge_read_local_image" and isinstance(preview, Mapping) and len(candidates) == 1:
            # The local reader publishes this very ImageContent as a preview.
            # Retain its versioned source without fetching the same PNG again.
            kind, item, _ = candidates[0]
            candidates[0] = (kind, {**item, "uri": preview.get("resourceUri")}, result)
        if tool_name == "vrcforge_get_asset_info" and isinstance(preview, Mapping):
            candidates.append(("vrcforge.texture_asset_preview.v1", preview, None))
        if tool_name == "vrcforge_capture_screenshot" and isinstance(preview, Mapping):
            candidates.append(("vrcforge.scene_capture_preview.v1", preview, result))
        if succeeded and tool_name == "vrcforge_capture_multi_screenshot" and isinstance(result.get("captures"), list):
            candidates.extend(("vrcforge.scene_capture_preview.v1", capture["preview"], capture)
                              for capture in result["captures"]
                              if isinstance(capture, Mapping) and isinstance(capture.get("preview"), Mapping))
        if (succeeded and ((tool_name == "vrcforge_get_runtime_observation"
                and result.get("schema") == "vrcforge.runtime_observation.v1")
                or (tool_name in {"vrcforge_capture_views", "vrcforge_observe_world_batch", "vrcforge_get_world_observation"}
                    and result.get("schema") == "vrcforge.scene_observation.v1"))
                and result.get("status") == "completed" and result.get("verified") is True):
            identity = ("observation", str(result.get("jobId")))
            if identity not in seen:
                seen.add(identity)
                for group in reversed(list(observation_sheets.groups(result, RECENT))):
                    yield step, observation_sheets.SHEET, group, None, ""
        for kind, candidate, frame in reversed(candidates):
            uri = source_uri(candidate.get("uri") if kind == "image" else candidate.get("resourceUri"))
            encoded = candidate.get("data")
            if uri:
                identity = ("resource", uri if kind == "vrcforge.scene_capture_preview.v1" else uri.partition("?")[0])
            elif kind == "image" and isinstance(encoded, str) and len(encoded) <= MAX_BASE64_CHARS:
                identity = ("content", encoded)
            else:
                identity = ("unavailable", str(id(candidate)))
            if identity in seen:
                continue
            # A failed latest observation must not silently fall back to an
            # older revision of the same Resource.
            seen.add(identity)
            yield step, kind, candidate, frame, uri


def _caption(source):
    return MESSAGE_MARKER + " " + json.dumps(source, ensure_ascii=False, separators=(",", ":"))


def _one_reply(steps, messages):
    # A multi-capture or parallel group may fill the whole window on its
    # first appearance. Don't retire its first frame before sending it.
    if steps[0] is steps[-1]:
        return True
    ids = {step.get("toolCallId") for step in steps}
    if not all(ids):
        return False
    for message in reversed(messages):
        if message.get("role") == "assistant" and message.get("tool_calls"):
            group = {call.get("id") for call in message["tool_calls"]}
            if ids & group:
                return ids <= group
    return False


def retire_extra(valid, live_steps, messages):
    """Keep complete pairs retired, unless one reply needs the full window."""
    return (valid - RECENT) % 2 == 0 and not _one_reply(live_steps, messages)


def recent_images(observations, valid, missing):
    if not observations:
        return []
    images = [row for row in observations if len(row) == 2]
    # The extra image must fit the previous four-image payload envelope.
    if len(images) > RECENT and sum(len(row[1]["image_url"]["url"]) for row in images) > RECENT * MAX_BASE64_CHARS:
        extra = images[-1]
        source = json.loads(extra[0]["text"].partition(": ")[2])
        extra[0]["text"] = _caption({**source, "status": "image unavailable",
                                     "reason": "Omitted to fit the image byte budget."})
        extra.pop()
    if valid > len(images) or missing > MAX_LIVE:
        first = observations[-1][0]
        source = json.loads(first["text"].partition(": ")[2])
        source["earlierImagesOmitted"] = valid - len(images)
        if missing > MAX_LIVE:
            source["earlierUnavailableOmitted"] = missing - MAX_LIVE
        first["text"] = _caption(source)
    return [part for row in reversed(observations) for part in row]


def guard_tool_request(metadata, work_budget, request, **options):
    """Fit the extra frame on the ephemeral request, before compaction and after rebinding."""
    guard = budget.native_context_guard(metadata, work_budget, request, **options)
    limit = guard["workBudgetTokens"] or guard["triggerTokens"]
    if guard.get("imageCount", 0) <= RECENT or max(guard["beforeTokens"], guard.get("softProjectedTokens", 0)) < limit:
        return guard
    # Only remove a tool observation. User images, files and MCP attachments
    # share the same visual budget but are not part of this rolling window.
    frames = []
    for index, message in enumerate(request["messages"]):
        if not message.get("runtimeToolMedia"):
            continue
        part = 0
        for line, label in enumerate(message["content"].split("\n")):
            source = json.loads(label.partition(": ")[2])
            if source.get("status"):
                continue
            if label.startswith(MESSAGE_MARKER):
                frames.append((index, line, part, source))
            part += 1
    if len(frames) <= RECENT:
        return guard
    index, line, part, source = frames[0]
    messages = request["messages"].copy()
    message = messages[index]
    labels = message["content"].split("\n")
    labels[line] = _caption({**source, "status": "image unavailable", "reason": "Omitted to fit the input budget."})
    media = message["runtimeTurnMedia"].copy()
    del media[part]
    messages[index] = {**message, "content": "\n".join(labels), "runtimeTurnMedia": media}
    request["messages"] = messages
    return budget.native_context_guard(metadata, work_budget, request, **options)
