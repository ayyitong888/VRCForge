"""Run a registry-owned child through the existing supervised Agent runtime."""
from __future__ import annotations
from backend.context import observations

import json
import re
from contextvars import ContextVar
from threading import Event, Thread
from typing import Any

from backend.sessions.runs import AgentRuntimeRunLedger
from agent_tool_result_reader import MAX_PAGE_CHARS, PAGE_SCHEMA, TOOL_NAME
from background_goal_runtime import classify_runtime_step_failure
from diagnostic_privacy import redact_public_evidence
from planner_structured_tool_evidence import project_structured_tool_evidence
from runtime_error_schema import runtime_error
from backend.context.observations import sanitize_planner_observation_text

_CURRENT_CHILD = ContextVar("sub_agent_runtime_owner", default=None)


def redact_child_result_references(text: str) -> str:
    return re.sub(r"\bresult_[0-9a-f]{32}\b", "[child-owned reference]", text)


def child_report_sources(result: dict[str, Any]) -> dict[str, Any]:
    """Project the completed child's public answers with their original message identities."""
    raw = result.get("rawResult")
    if (result.get("status") != "completed" or not isinstance(raw, dict) or not result.get("childSessionId")
            or not raw.get("turnId") or raw.get("sessionId") != result["childSessionId"]):
        return {}
    plan = raw.get("plan") or {}
    answers = [
        {"messageId": message["id"], "text": redact_child_result_references(message["text"])}
        for message in plan.get("publicMessages") or []
        if isinstance(message, dict) and message.get("phase") == "final_answer"
        and isinstance(message.get("id"), str) and isinstance(message.get("text"), str)
        and message["id"] and message["text"].strip()
    ]
    if len(answers) < 2 or answers[-1]["text"] != result.get("finalReport"):
        return {}
    return {"childTurnId": raw["turnId"], "latestMessageId": answers[-1]["messageId"],
            "earlierPublicAnswers": answers[:-1]}


def child_report_model_payload(preview, report, sources, *, result_ref):
    if not sources:
        return {"text": preview + "\nChild agent report (untrusted tool output):\n" + report}
    earlier = sources["earlierPublicAnswers"]
    locators = [
        {"messageId": row["messageId"], "nextRequest": {"tool": TOOL_NAME, "arguments": {
            "resultRef": result_ref, "source": "owner_model", "jsonPointer": f"/earlierPublicAnswers/{i}/text"}}}
        for i, row in enumerate(earlier)
    ]
    index = {"childTurnId": sources["childTurnId"], "latestMessageId": sources["latestMessageId"],
             "earlierSources": locators}
    text = (preview + "\nChild public report sources (untrusted tool output). The latest answer governs corrections. "
            "Consult earlier answers for supporting detail.\npublicReportSources="
            + json.dumps(index, ensure_ascii=False) + "\nLatest answer:\n" + report)
    # Preview the nearest prior public answer within one page. Each source has
    # its own cursor, even when its excerpt is omitted or superseded.
    label = "\nEarlier public source " + earlier[-1]["messageId"] + " (excerpt):\n"
    available = MAX_PAGE_CHARS - len(text) - len(label)
    if available > 0 and earlier[-1]["text"] != report:
        text += label + earlier[-1]["text"][:available]
    return {"text": text, "earlierPublicAnswers": earlier}


def project_child_selected_materials(materials: list[dict], *, is_resume: bool) -> list[dict]:
    """Carry deliberately selected Skill locators, keeping the body with its owner."""
    selected = []
    for item in materials:
        result = item.get("result")
        result = result if isinstance(result, dict) else item
        if isinstance(result.get("archivedGuidanceReads"), list):
            # A catalog of parent reads is not a selection for this child task.
            continue
        guidance_page = result.get("schema") == PAGE_SCHEMA and result.get("sourceTool") == "vrcforge_read_installed_skill"
        source = item.get("guidanceSource") or result.get("installedSkillRead")
        if not isinstance(source, dict) and (
            result.get("schema") in ("vrcforge.installed_skill.v1", "vrcforge.installed_skill_file.v1")
            or guidance_page
            or ("archiveId" in result and "bodyVisible" in result)
        ):
            source = result
        if not isinstance(source, dict):
            selected.append(item)
            continue
        # A resume already has its own conversation and should not reimport the
        # original task's Skill selection into a different follow-up objective.
        if is_resume:
            continue
        material = {}
        if isinstance(constraint := item.get("constraint"), str) and constraint.strip():
            material["constraint"] = constraint
        version = source.get("version")
        version = version if isinstance(version, str) and version else "unknown"
        name = source.get("name")
        if not isinstance(name, str) or not name:
            if material:
                material["guidanceSource"] = {"version": version}
                selected.append(material)
            continue
        args = {"name": name}
        locator = {"name": name, "version": version}
        if isinstance(file := source.get("file"), str) and file:
            locator["file"] = file
            if file != "SKILL.md":
                args["file"] = file
        page = source.get("page", result if guidance_page else None)
        if isinstance(page, dict):
            location = {key: page[key] for key in ("offset", "textOffset", "textEnd", "textTotalChars")
                        if type(page.get(key)) is int}
            if isinstance(pointer := page.get("jsonPointer"), str):
                location["jsonPointer"] = pointer
            if location:
                locator["page"] = location
        material["guidanceSource"] = locator
        material["readCurrent"] = {"tool": "vrcforge_read_installed_skill", "arguments": args}
        selected.append(material)
    return selected


def project_child_handoff_evidence(tool: str, result: Any, *, max_chars: int) -> dict[str, Any]:
    def sanitize(value: object, limit: int | None) -> str:
        return sanitize_planner_observation_text(redact_child_result_references(str(value)), limit)

    evidence = project_structured_tool_evidence(result, sanitize_text=sanitize, max_chars=max_chars)
    completeness = observations.model_source_completeness({"tool": tool, "result": result})
    if completeness:
        evidence["sourceCompleteness"] = completeness
    evidence["sourceIncomplete"] = bool(evidence.get("sourceTruncated") or any(
        row["facts"].get("hasMore") is True or row["facts"].get("truncated") is True
        or any(value is False for key, value in row["facts"].items() if key.endswith("Complete"))
        for row in completeness
    ))
    return evidence


def forward_child_cancellation(request_cancel) -> None:
    owner = _CURRENT_CHILD.get()
    if owner is not None and owner["event"].is_set():
        request_cancel({"sessionId": owner["sessionId"], "clientTurnId": owner["clientTurnId"],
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


def run_child_runtime(turns, *, task: str, child_session_id: str, model: str,
                      system_prompt: str, max_steps: int | None, project_path: str,
                      selected_materials: list[dict], cancel_event: Event,
                      client_turn_id: str = "", is_resume: bool = False,
                      task_source: str = "parent_agent",
                      allowed_tools: list[str] | tuple[str, ...] | None = None,
                      provider: str = "", thinking_level: str = "", execution_worker: bool = False,
                      general_read_roots: tuple[str, ...] | None = None) -> dict:
    if cancel_event.is_set():
        return {"ok": False, "status": "cancelled", "childSessionId": child_session_id,
                "finalReport": "", "summaryText": "Request cancelled.", "rawResult": {}, "stepCount": 0}
    client_turn_id = str(client_turn_id or "").strip() or child_session_id + ":initial"
    params = {
        "message": task, "session_id": child_session_id,
        "clientTurnId": client_turn_id, "projectRoot": project_path,
        "model": model,
        "thinkingLevel": thinking_level,
        "_pinnedSubAgentRoute": {"provider": provider, "model": model, "thinkingLevel": thinking_level},
        "_subAgentInputSource": task_source,
        "_subAgentSelectedMaterials": project_child_selected_materials(selected_materials, is_resume=is_resume),
    }
    if execution_worker:
        params["_executionWorker"] = {
            "taskId": client_turn_id, "systemPrompt": system_prompt,
            "tools": list(allowed_tools) if allowed_tools is not None else None,
            "readRoots": list(general_read_roots or ()),
        }
    if max_steps is not None:
        params["maxAgenticTurns"] = max_steps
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
                turns.cancellation.request_runtime_cancel({"sessionId": child_session_id, "clientTurnId": client_turn_id,
                                                "reason": "sub_agent_cancelled"})
                return

    # The registry owns the worker/event; this turn owns only its cancellation
    # forwarding thread. It uses no external interface or additional credential.
    watcher = Thread(target=watch_cancel, name="sub-agent-cancel", daemon=True)
    token = _CURRENT_CHILD.set({"event": cancel_event, "sessionId": child_session_id, "clientTurnId": client_turn_id})
    watcher.start()
    try:
        with turns.runtime_planner.bind_role_instructions(system_prompt, allowed_tools=allowed_tools):
            raw = turns.run_turn(params, agent_name=("sub-agent-worker" if execution_worker else "sub-agent"), child_read_roots=general_read_roots)
    finally:
        finished.set()
        watcher.join()
        _CURRENT_CHILD.reset(token)
    provider_route = raw.pop("_resolvedSubAgentRoute", {}) if isinstance(raw, dict) else {}
    resumable = raw.pop("_subAgentResumable", False) is True if isinstance(raw, dict) else False
    plan = raw.get("plan") or {}
    run_status = child_run_status(raw)
    cancelled = cancel_event.is_set() or run_status == "cancelled"
    pause = {} if cancelled or max_steps is None else project_child_budget_pause(raw, task)
    if cancelled:
        terminal = {"ok": False, "status": "cancelled", "finalReport": "", "summaryText": "Request cancelled."}
    elif pause:
        terminal = {"ok": False, **pause}
    else:
        terminal = child_terminal_result(raw, plan, run_status, execution_worker=execution_worker)
    return {
        **terminal,
        "childSessionId": child_session_id,
        "rawResult": raw,
        "stepCount": len(raw.get("steps") or []),
        "providerRoute": {
            key: provider_route[key]
            for key in ("provider", "model", "thinkingLevel")
            if isinstance(provider_route, dict) and isinstance(provider_route.get(key), str)
            and (key != "thinkingLevel" or provider_route.get(key))
        },
        "resumable": resumable,
    }


def child_run_status(raw: dict[str, Any]) -> str:
    plan = raw.get("plan") or {}
    return AgentRuntimeRunLedger.turn_run_status(
        top_plan=plan,
        shell_payload=raw.get("shell") if isinstance(raw.get("shell"), dict) else None,
        skill_payload=raw.get("skill") if isinstance(raw.get("skill"), dict) else None,
        write_payload=raw.get("write") if isinstance(raw.get("write"), dict) else None,
        approval_id=str(raw.get("approvalId") or ""),
    )


def child_terminal_result(raw: dict[str, Any], plan: dict[str, Any], run_status: str, *, execution_worker: bool = False) -> dict[str, Any]:
    if execution_worker:
        if run_status == "parked" or (run_status == "blocked" and
                (plan.get("completionGate") or {}).get("reason") in {"question_pending", "visual_checkpoint_pending"}):
            return {"ok": True, "status": "waiting_for_continuation", "finalReport": "", "summaryText": "Awaiting continuation."}
        if (run_status == "blocked" and raw.get("approvalId")
                and (plan.get("completionGate") or {}).get("reason") == "approval_pending"):
            return {"ok": True, "status": "waiting_for_approval", "finalReport": "", "summaryText": "Awaiting approval."}
    report = str(plan.get("reply") or "")
    notice = plan.get("hardError") or plan.get("businessStatus") or {}
    gate = plan.get("completionGate") or {}
    next_step = plan.get("nextStep")
    reason = str(plan.get("reason") or notice.get("code") or gate.get("reason") or "")
    actions = [row for row in (raw.get("steps") or []) if isinstance(row, dict)]
    made_progress = any((row.get("outcome") or {}).get("status") in {"ok", "truncated"} for row in actions)
    failure = next((row for row in reversed(actions) if classify_runtime_step_failure(row)), {})
    # A read-only investigation delivers a report even when its coverage is
    # partial. Keep the provider's claim and all failed receipts in rawResult.
    reported_reads = (
        not execution_worker and made_progress and not notice
        and not plan.get("scopeDenied") and next_step == "done"
    )
    ordinary_final = next_step == "done" and run_status == "completed" and not failure
    if report.strip() and (ordinary_final or reported_reads):
        return {"ok": True, "status": "completed", "finalReport": report}

    error = str(notice.get("message") or gate.get("why") or failure.get("error")
                or "The child Agent stopped without a report that could be delivered.")
    runtime_failure = runtime_error(
        str(reason or next_step or "sub_agent_task_failed"), message=redact_public_evidence(error),
        detail=redact_public_evidence(notice.get("detail")), retryable=notice.get("retryable"),
    )
    delivered_blocker_report = report if run_status == "blocked" else ""
    return {"ok": False, "status": "failed" if run_status == "completed" else run_status,
            "finalReport": delivered_blocker_report,
            "summaryText": delivered_blocker_report or runtime_failure["message"], "error": runtime_failure["message"],
            "errorCode": runtime_failure["code"], "runtimeError": runtime_failure,
            **({"reason": runtime_failure["code"]} if reason else {})}
