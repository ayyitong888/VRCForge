from __future__ import annotations

from agent_tool_result_reader import is_scan_tool

import json
import re
from typing import Any, Mapping

from agent_task_loop import SUB_AGENT_TASK_TOOLS
from backend.agent.contracts import PlannerModelResult
from backend.common.values import _unique_model_json_object, ensure_dict
from backend.context import selection as tool_selection
from backend.context.observations import sanitize_planner_observation_text
from profiled_tool_registry import UNITY_PROJECT_ACCESS
from responses_native_protocol import public_assistant_messages
from tool_effect import ToolEffect

_PLANNER_NATIVE_TOOL_CALL_PATTERN = re.compile(
    r"\A\s*<tool_call>\s*<function=(?P<function>[A-Za-z0-9_.:-]{1,160})>"
    r"(?P<body>.*?)</function>\s*</tool_call>\s*\Z",
    re.IGNORECASE | re.DOTALL,
)
_PLANNER_NATIVE_TOOL_PARAMETER_PATTERN = re.compile(
    r"<parameter=(?P<name>[A-Za-z_][A-Za-z0-9_]{0,63})>"
    r"(?P<value>.*?)</parameter>",
    re.IGNORECASE | re.DOTALL,
)


def parse_native_planner_tool_call(
    raw_response: str, *, diagnostics: dict[str, object] | None = None,
) -> dict[str, object] | None:
    """Decode one strict provider-native tool call into the normal planner envelope."""

    stripped = str(raw_response or "").strip()
    lowered = stripped.lower()
    if not stripped or len(stripped) > 12_000 or lowered.count("<tool_call>") != 1:
        return None
    start = lowered.find("<tool_call>")
    closing = "</tool_call>"
    end = lowered.find(closing, start)
    if end < 0 or lowered.find(closing, end + len(closing)) >= 0:
        return None
    end += len(closing)
    outside = stripped[:start] + stripped[end:]
    if "<" in outside or ">" in outside:
        return None
    match = _PLANNER_NATIVE_TOOL_CALL_PATTERN.fullmatch(stripped[start:end])
    if match is None:
        return None
    body = match.group("body")
    parameters: dict[str, object] = {}
    spans: list[tuple[int, int]] = []
    for parameter_match in _PLANNER_NATIVE_TOOL_PARAMETER_PATTERN.finditer(body):
        name = parameter_match.group("name")
        if name in parameters:
            return None
        raw_value = parameter_match.group("value").strip()
        if len(raw_value) > 4_000 or "<" in raw_value or ">" in raw_value:
            return None
        try:
            value = json.loads(raw_value, object_pairs_hook=_unique_model_json_object)
        except json.JSONDecodeError:
            value = raw_value
        except (ValueError, RecursionError):
            return None
        parameters[name] = value
        spans.append(parameter_match.span())
    remainder = body
    for start, end in reversed(spans):
        remainder = remainder[:start] + remainder[end:]
    if remainder.strip():
        return None
    function_name = match.group("function")
    if function_name == "call_tool":
        return {"action": "call_tool", **parameters} if "action" not in parameters else None
    if function_name == "skill_tool_selector":
        allowed = {"skill_tool", "skill_params", "summary", "reply", "correction_for_action_id", "progressDelta"}
        if set(parameters) - allowed:
            return None
        skill_tool = parameters.get("skill_tool")
        skill_params = parameters.get("skill_params", {})
        if not isinstance(skill_tool, str) or not skill_tool.strip() or not isinstance(skill_params, dict):
            return None
        return {
            "action": "skill",
            "skill_tool": skill_tool.strip(),
            "skill_params": skill_params,
            **({"progressDelta": parameters["progressDelta"]} if "progressDelta" in parameters else {}),
            "summary": str(parameters.get("summary") or "").strip(),
            "reply": parameters.get("reply") if isinstance(parameters.get("reply"), str) else "",
            "correction_for_action_id": str(
                parameters.get("correction_for_action_id") or ""
            ).strip(),
        }
    if diagnostics is not None:
        diagnostics["nativeFunction"] = function_name
    return {
        "action": "skill",
        "skill_tool": function_name,
        "skill_params": parameters,
    }


def parse_llm_plan_response(
    raw_response: str, *, diagnostics: dict[str, object] | None = None,
) -> dict[str, object] | None:
    """Extract JSON or one strict provider-native tool call from a planner response."""
    raw = str(raw_response or "")
    stripped = raw.strip()
    if diagnostics is not None:
        diagnostics.clear()
        diagnostics["selectedKeys"] = []
    if not stripped:
        return None
    # Decode the first outer JSON container once. Searching subsequent braces
    # after a malformed envelope could execute a nested object as a new plan.
    # Decode against the original text so diagnostic positions retain whitespace
    # and fence/prose offsets; raw_decode still permits those supported wrappers.
    start = re.search(r"[\[{]", raw)
    xml_start = raw.lower().find("<tool_call>")
    if xml_start != -1 and (start is None or xml_start < start.start()):
        payload = parse_native_planner_tool_call(stripped, diagnostics=diagnostics)
        if payload is None and diagnostics is not None:
            diagnostics["jsonError"] = {"reason": "invalid_tool_call_envelope"}
        return payload
    if start is None:
        return None
    try:
        payload, _ = json.JSONDecoder(object_pairs_hook=_unique_model_json_object).raw_decode(raw, start.start())
    except json.JSONDecodeError as exc:
        if diagnostics is not None:
            diagnostics["jsonError"] = {
                "reason": sanitize_planner_observation_text(exc.msg, 200),
                "position": exc.pos, "line": exc.lineno, "column": exc.colno,
            }
        return None
    except (ValueError, RecursionError):
        if diagnostics is not None:
            diagnostics["jsonError"] = {"reason": "ambiguous_or_overdeep_model_object"}
        return None
    if not isinstance(payload, dict):
        return None
    if diagnostics is not None:
        diagnostics["selectedKeys"] = [
            sanitize_planner_observation_text(key, 80) for key in list(payload)[:16]
        ]
    return payload


def normalize_llm_plan_result(
    raw_response: str | Mapping[str, object] | PlannerModelResult,
) -> tuple[str, dict[str, object]]:
    if isinstance(raw_response, PlannerModelResult):
        return raw_response.text, dict(raw_response.usage)
    if isinstance(raw_response, Mapping):
        text = str(
            raw_response.get("text")
            or raw_response.get("content")
            or raw_response.get("response")
            or raw_response.get("message")
            or ""
        )
        usage = raw_response.get("usage") or raw_response.get("tokenUsage")
        return text, dict(usage) if isinstance(usage, Mapping) else {}
    return str(raw_response or ""), {}


def classify_queued_call(call, tools) -> tuple[str, tuple[str, dict[str, Any]] | None]:
    payload, rejection = native_action_payload({"tool_calls": [call]}, tools)
    if rejection:
        return "validation", None
    if payload.get("action") != "skill":
        return "", None
    tool = next((item for item in tools if item.name == payload.get("skill_tool")), None)
    if tool is None or tool.effective_effect is ToolEffect.WRITE or tool.advanced or tool.requires_user_activation:
        return "", None
    if tool.runtime_name == "vrcforge_load_internal_tool_block":
        # Loading does not expand the names admitted in this response.
        return "discovery", None
    if tool.runtime_name in SUB_AGENT_TASK_TOOLS:
        return "delegation", None
    if tool.runtime_name == "vrcforge_progress_update" and tool.effective_effect is ToolEffect.SESSION:
        return "progress_update", None
    if tool.effective_effect is not ToolEffect.READ:
        return "", None
    scope = "project_read" if UNITY_PROJECT_ACCESS in tool.capabilities else "local_read"
    if call["function"]["name"] == "vrcforge_runtime_action":
        # Corrections must reach the serial action/evidence gate instead
        # of running speculatively with independent reads.
        return scope, None
    arguments = payload["skill_params"]
    # Unity READ also includes scene-view changes and multi-query samples.
    # Side-effecting scans have already been excluded by the effect check.
    if scope == "project_read" and (("independent_read" not in tool.capabilities
                                     and not is_scan_tool(tool.runtime_name)) or "queries" in arguments):
        return scope, None
    return scope, (tool.runtime_name, arguments)


def task_selection(payload, action):
    """Keep the outer decision out of tool arguments and operation identity."""
    fields = {}
    if isinstance(change := payload.get("requested_change"), str) and change.strip():
        fields["requestedChange"] = change.strip()
    if action in ("skill", "write") and payload.get("progressDelta"):
        fields["progressDelta"] = payload["progressDelta"]
    return fields


def checkpoint_selection(payload):
    checkpoint_choice = payload.get("checkpoint_choice") or payload.get("checkpointChoice")
    return (
        {"mode": checkpoint_choice.get("mode"), "quote": checkpoint_choice.get("quote")}
        if isinstance(checkpoint_choice, dict)
        and checkpoint_choice.get("mode") in {"skip", "require"}
        and isinstance(checkpoint_choice.get("quote"), str)
        and checkpoint_choice.get("quote", "").strip()
        else None
    )


def native_action_payload(receipt, tools, *, catalog=None, turn=None, project_root=None):
    calls = receipt.get("tool_calls") or []
    if not calls:
        messages = public_assistant_messages(receipt)
        final = next((item["text"] for item in reversed(messages) if item.get("phase") == "final_answer"), None)
        if final is None:
            final = next((item["text"] for item in reversed(messages) if item.get("phase") is None), "")
        # A natural final ends the model turn; the task loop still checks
        # actual failures and pending actions. No completion claim is
        # fabricated here: prose must never mint a verified completion
        # receipt, so the payload carries the reply text only.
        return {"action": "reply", "reply": final if messages else receipt.get("content") or ""}, None
    call = calls[0]
    function = ensure_dict(call.get("function"))
    name = str(function.get("name") or "")
    raw = function.get("arguments")
    if len(calls) != 1:
        return None, {"kind": "control" if name == "vrcforge_runtime_action" else "skill", "tool": name,
                      "arguments": raw, "summary": "Choose one tool at a time; none of these calls was executed.",
                      "issues": [{"path": "arguments", "code": "parallel_calls_unsupported"}]}
    if name == "call_batch" and turn is not None:
        from backend.agent.call_batch import next_action
        payload, rejection = next_action(turn, calls[0], tools, catalog, project_root, classify_queued_call)
        if payload:
            _note_preview_request(turn, payload, tools, project_root, calls[0]["id"], raw)
        return payload, rejection
    payload, rejection = tool_selection.model_tool_payload(name, raw, tools, catalog=catalog, receipt=receipt)
    if payload and turn is not None and calls:
        _note_preview_request(turn, payload, tools, project_root, calls[0]["id"], raw)
    return payload, rejection


def _note_preview_request(turn, payload, tools, project_root, call_id, raw_request=None):
    """Retain only a live preview request; the complete result is bound after dispatch."""
    plans = getattr(turn, "preview_plans", None)
    if plans is None or payload.get("action") != "skill":
        return
    name = str(payload.get("skill_tool") or "")
    args = payload.get("skill_params")
    raw_arguments = {}
    if isinstance(raw_request, str):
        try:
            raw_arguments = json.loads(raw_request)
        except (TypeError, ValueError):
            raw_arguments = {}
    elif isinstance(raw_request, Mapping):
        raw_arguments = dict(raw_request)
    step_id = ""
    batch = getattr(turn, "batch", None)
    if batch is not None and batch.index < len(batch.steps):
        step = batch.steps[batch.index]
        target = step.target
        name = str(target.runtime_name)
        args = payload.get("skill_params")
        raw_arguments = step.arguments
        step_id = step.id
        preview_for = str(getattr(target, "preview_for", "") or "")
    else:
        matches = []
        for item in tools:
            candidates = (*item.mode_targets, item) if item.mode_targets else (item,)
            matches.extend(target for target in candidates
                           if name in {str(target.name), str(target.runtime_name)})
        if len(matches) != 1:
            return
        target = matches[0]
        name = str(target.runtime_name)
        preview_for = str(getattr(target, "preview_for", "") or "")
    if preview_for and isinstance(args, Mapping):
        writers = [
            candidate
            for item in tools
            for candidate in (item.mode_targets if item.mode_targets else (item,))
            if candidate.name == preview_for and candidate.write
        ]
        if len(writers) != 1 or writers[0].batch_boundary:
            return
        writer = writers[0]
        writer_runtime = writer.runtime_name
        plans.note_request(tool_name=name, preview_for=preview_for, writer_runtime=writer_runtime, arguments=args,
                           project_root=str(project_root or ""), call_id=str(call_id or ""),
                           step_id=step_id, apply_mode=True, raw_arguments=raw_arguments)


def native_tool_calls(receipt: Mapping[str, object]) -> tuple[list[dict], list[str]]:
    calls = receipt.get("tool_calls") or []
    if not isinstance(calls, list) or any(not isinstance(call, dict) or not isinstance(call.get("function"), dict) for call in calls):
        raise ValueError("Invalid native tool call envelope.")
    native_call_ids = [call.get("id") for call in calls]
    if any(not isinstance(item, str) or not item.strip() for item in native_call_ids) or len(set(native_call_ids)) != len(native_call_ids):
        raise ValueError("Native tool call IDs must be nonempty and unique.")
    return calls, native_call_ids


_WAITING_STATUSES = {
    "approval_pending",
    "pending_approval",
    "pending",
    "running",
}


def is_waiting(item: Mapping[str, Any]) -> bool:
    from agent_tool_result_contract import pending_execution_receipt, runtime_observation_receipt
    status = str(item.get("status") or "")
    outcome = item.get("outcome")
    outcome_status = (
        str(outcome.get("status") or "")
        if isinstance(outcome, Mapping)
        else ""
    )
    if item.get("tool") == "vrcforge_read_subagent":
        return False
    if item.get("ownsInteraction"):
        return True
    # A write wrapper may retain approval_pending at the transport
    # layer even after its inner approved request has failed (for
    # example, the interrupted-apply recovery guard).  Preserve
    # real approval/question waits, but settle a call when the
    # canonical action outcome is already terminally failed.
    if outcome_status in {"failed", "denied", "rejected", "cancelled", "not_executed"}:
        return False
    if outcome_status == "pending" and (runtime_observation_receipt(item) or pending_execution_receipt(item)):
        # The dispatch/start/poll call returned its receipt. The
        # work remains unverified, but the model needs this result
        # before it can inspect or poll the existing operation.
        return False
    if outcome_status == "pending":
        result = item.get("result")
        if isinstance(result, Mapping) and result.get("ok") is True and (
            str(result.get("status") or "").casefold() == "completed"
            or (item.get("kind") == "shell" and status == "done")
        ):
            # A synchronous handler completed its dispatch, but a
            # durable write still lacks readback. Forward the
            # pending/unverified receipt to the model; it is not an
            # interrupted orphan and must never be rewritten as
            # runtime_interrupted by session recovery.
            return False
    result = item.get("result")
    if item.get("kind") == "shell" and isinstance(result, Mapping) and result.get("pollTarget"):
        return False
    if (
        item.get("tool") == "vrcforge_read_conversation"
        and isinstance(result, Mapping)
        and result.get("ok") is True
        and result.get("clientTurnId")
    ):
        # An exact read returned its observation. A peer may still
        # be running, but it owns no callback for this native call.
        return False
    if (
        item.get("tool") == "vrcforge_shell_process" and isinstance(result, Mapping)
        and result.get("action") and isinstance(result.get("session"), Mapping)
    ):
        # The control call returned. Its process may still be running.
        return False
    if (
        item.get("tool") in SUB_AGENT_TASK_TOOLS and isinstance(result, Mapping)
        and str(result.get("status") or "") == "running"
    ):
        # Only a supervised worker owns a terminal continuation.
        return result.get("background") is not True
    if status in _WAITING_STATUSES or outcome_status in _WAITING_STATUSES:
        return True
    if (status == "awaiting_approval" or outcome_status == "awaiting_approval") and (
        item.get("approvalId")
        or item.get("approval_id")
        or (isinstance(result, Mapping) and (result.get("approval") or result.get("approvalId")))
    ):
        return True
    return False
