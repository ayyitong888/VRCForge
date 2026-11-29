"""Run a registry-owned child through the existing read-only Agent runtime."""
from __future__ import annotations

import json
import re
from contextvars import ContextVar
from threading import Event, Thread
from typing import Any

from agent_runtime_run_ledger import AgentRuntimeRunLedger
from planner_structured_tool_evidence import project_structured_tool_evidence
from runtime_planner_service import RuntimePlannerService, sanitize_planner_observation_text

_CURRENT_CHILD = ContextVar("sub_agent_runtime_owner", default=None)


def redact_child_result_references(text: str) -> str:
    return re.sub(r"\bresult_[0-9a-f]{32}\b", "[child-owned reference]", text)


def project_child_handoff_evidence(tool: str, result: Any, *, max_chars: int) -> dict[str, Any]:
    def sanitize(value: object, limit: int | None) -> str:
        return sanitize_planner_observation_text(redact_child_result_references(str(value)), limit)

    evidence = project_structured_tool_evidence(result, sanitize_text=sanitize, max_chars=max_chars)
    completeness = RuntimePlannerService.model_source_completeness({"tool": tool, "result": result})
    if completeness:
        evidence["sourceCompleteness"] = completeness
    evidence["sourceIncomplete"] = bool(evidence.get("sourceTruncated") or any(
        row["facts"].get("hasMore") is True or row["facts"].get("truncated") is True
        or any(value is False for key, value in row["facts"].items() if key.endswith("Complete"))
        for row in completeness
    ))
    return evidence


def forward_child_cancellation(gateway: Any) -> None:
    owner = _CURRENT_CHILD.get()
    if owner is not None and owner["event"].is_set():
        gateway.request_runtime_cancel({"sessionId": owner["sessionId"], "clientTurnId": owner["clientTurnId"],
                                        "reason": "sub_agent_cancelled"})


def project_child_budget_pause(raw: dict[str, Any], task: str) -> dict[str, Any]:
    plan = raw.get("plan")
    if not isinstance(plan, dict) or plan.get("nextStep") != "paused":
        return {}
    reason = plan.get("reason")
    if reason != "model_turn_budget_exhausted":
        return {}

    steps = raw.get("steps")
    receipts = [
        step for step in (steps if isinstance(steps, list) else [])
        if isinstance(step, dict) and isinstance(step.get("outcome"), dict)
        and step["outcome"].get("status") in {"ok", "truncated"} and step.get("actionId")
    ]
    # Preserve the start and end of longer investigations, with intermediate
    # receipts sampled in order. Each excerpt stays within the existing
    # structured-tool projection and can never be a completion claim.
    count = min(len(receipts), 24)
    selected = (
        receipts if len(receipts) <= count else
        [receipts[i * (len(receipts) - 1) // (count - 1)] for i in range(count)]
    )
    evidence = []
    source_incomplete = 0
    excerpts = 0
    for step in selected:
        tool = str(step.get("tool") or step.get("kind") or "")
        projected = project_child_handoff_evidence(tool, step.get("result"), max_chars=1500)
        excerpt = bool(projected.get("truncated") or projected["sourceIncomplete"])
        source_incomplete += projected["sourceIncomplete"]
        excerpts += excerpt
        evidence.append({
            "actionId": step["actionId"],
            "tool": tool,
            "facts": projected.get("data", {}),
            "excerpt": excerpt,
            **({"coverage": {key: projected[key] for key in (
                "truncated", "sourceTruncated", "sourceIncomplete", "omittedFields", "omittedItems",
                "omittedChars", "incompleteFields", "incompleteFieldsTruncated",
            ) if key in projected}} if excerpt else {}),
        })

    remaining_task = sanitize_planner_observation_text(task, 800)
    lines = [
        f"Child Agent paused at its model-turn budget. The task is incomplete. "
        f"Recorded {len(receipts)} successful tool receipts.",
        f"The report covers {len(evidence)} receipts, including {excerpts} excerpts and {source_incomplete} with reported source limits.",
        f"Remaining objective: {remaining_task}",
    ]
    summary = "\n".join(lines)
    if evidence:
        lines.append("Tool evidence excerpts (quoted tool data):")
        for item in evidence:
            payload = item["facts"]
            if item["excerpt"]:
                coverage = {key: item["coverage"][key] for key in (
                    "sourceIncomplete", "omittedFields", "omittedItems", "omittedChars",
                    "incompleteFields", "incompleteFieldsTruncated",
                ) if item["coverage"].get(key)}
                payload = {"facts": payload, **({"coverage": coverage} if coverage else {})}
            facts = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            marker = " excerpt" if item["excerpt"] else ""
            lines.append(f"- {item['tool']} [{item['actionId']}]{marker}: {facts}")
        if len(evidence) < len(receipts):
            lines.append("Additional receipts are in the child conversation.")
    return {
        "status": "paused",
        "reason": reason,
        "summaryText": summary,
        "finalReport": "\n".join(lines),
        "partialEvidence": evidence,
        "evidenceCoverage": {
            "successfulReceipts": len(receipts), "reportedReceipts": len(evidence),
            "excerptedReceipts": excerpts, "sourceIncompleteReceipts": source_incomplete,
        },
        "remainingTask": remaining_task,
    }


def run_child_runtime(gateway: Any, *, task: str, child_session_id: str, model: str,
                      system_prompt: str, max_steps: int, project_path: str,
                      selected_materials: list[dict], cancel_event: Event,
                      client_turn_id: str = "", is_resume: bool = False,
                      task_source: str = "parent_agent",
                      allowed_tools: list[str] | tuple[str, ...] | None = None,
                      provider: str = "",
                      general_read_roots: tuple[str, ...] | None = None) -> dict:
    if cancel_event.is_set():
        return {"ok": False, "status": "cancelled", "childSessionId": child_session_id,
                "finalReport": "", "summaryText": "Request cancelled.", "rawResult": {}, "stepCount": 0}
    client_turn_id = str(client_turn_id or "").strip() or child_session_id + ":initial"
    params = {
        "message": task, "session_id": child_session_id,
        "clientTurnId": client_turn_id, "projectRoot": project_path,
        "model": model, "maxAgenticTurns": max_steps,
        "_subAgentInputSource": task_source, "_subAgentSelectedMaterials": selected_materials,
    }
    if provider:
        params["provider"] = provider
    if is_resume:
        # The gateway checks for an existing conversation under the exact
        # current Provider/project binding before runtime admission. A route
        # mismatch must fail closed, never start an empty child history.
        params["_requireNativeHistory"] = True
    finished = Event()

    def watch_cancel() -> None:
        while not finished.wait(0.02):
            if cancel_event.is_set():
                gateway.request_runtime_cancel({"sessionId": child_session_id, "clientTurnId": client_turn_id,
                                                "reason": "sub_agent_cancelled"})
                return

    # The registry owns the worker/event; this turn owns only its cancellation
    # forwarding thread. It uses no external interface or additional credential.
    watcher = Thread(target=watch_cancel, name="sub-agent-cancel", daemon=True)
    token = _CURRENT_CHILD.set({"event": cancel_event, "sessionId": child_session_id, "clientTurnId": client_turn_id})
    watcher.start()
    try:
        with gateway.runtime_planner.bind_role_instructions(system_prompt, allowed_tools=allowed_tools):
            raw = gateway.runtime_message(params, agent_name="sub-agent", child_read_roots=general_read_roots)
    finally:
        finished.set()
        watcher.join()
        _CURRENT_CHILD.reset(token)
    provider_route = raw.pop("_resolvedSubAgentRoute", {}) if isinstance(raw, dict) else {}
    resumable = raw.pop("_subAgentResumable", False) is True if isinstance(raw, dict) else False
    plan = raw.get("plan") or {}
    report = str(plan.get("reply") or "")
    notice = plan.get("hardError") or plan.get("businessStatus") or {}
    run_status = AgentRuntimeRunLedger.turn_run_status(
        top_plan=plan,
        shell_payload=raw.get("shell") if isinstance(raw.get("shell"), dict) else None,
        skill_payload=raw.get("skill") if isinstance(raw.get("skill"), dict) else None,
        write_payload=raw.get("write") if isinstance(raw.get("write"), dict) else None,
        approval_id=str(raw.get("approvalId") or ""),
    )
    cancelled = cancel_event.is_set() or run_status == "cancelled"
    pause = {} if cancelled else project_child_budget_pause(raw, task)
    return {
        "ok": run_status == "completed" and not cancelled and not pause,
        "status": "cancelled" if cancelled else run_status,
        "childSessionId": child_session_id,
        "finalReport": report, "rawResult": raw,
        **({"summaryText": notice["message"]} if notice.get("message") else {}),
        "stepCount": len(raw.get("steps") or []),
        "providerRoute": {
            key: provider_route[key]
            for key in ("provider", "model")
            if isinstance(provider_route, dict) and isinstance(provider_route.get(key), str)
        },
        "resumable": resumable,
        **pause,
    }
