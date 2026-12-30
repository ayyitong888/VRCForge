"""Read-only workspace and session overview for a runtime turn."""
from __future__ import annotations

from typing import Any

from agent_command_safety import normalize_filesystem_path
from agent_shell_service import SHELL_RUNNER_NATIVE, SHELL_RUNNER_POWERSHELL
from automatic_memory_pipeline import AutomaticMemoryPipeline
from backend.common.values import ensure_dict, summarize_text, utc_now_iso
from backend.external.config import normalize_execution_mode
from backend.memory.instructions import serialize_user_constraints
from backend.skills.catalog import summarize_skill_registry
from memory_consolidation_sources import MemoryScope, project_scope_key


def automatic_memory_overview(audit_dir, project_root, memory_preferences):
    automatic_memory = {"summary": "", "sources": [], "items": []}
    if memory_preferences["memoryEnabled"] and memory_preferences["crossSessionEnabled"]:
        pipeline = AutomaticMemoryPipeline(
            audit_dir / "memory-review" / "automatic-memory.json"
        )
        user_memory = pipeline.read(MemoryScope("user", "user"))
        project_memory = pipeline.read(
            MemoryScope("project", project_scope_key(project_root, require_existing=False), project_root)
        ) if project_root else {}
        # Project conversation prose is source-owned. The only project
        # context here is a locator for an explicit conversation read.
        sources = project_memory if project_root else user_memory
        selected_ids = None if project_root else sources.get("sourceIds")
        chat_ids = list(dict.fromkeys(
            item["chatId"] for item in sources.get("sources", []) if item.get("chatId")
            and (selected_ids is None or item.get("sourceId") in selected_ids)
        ))
        user_summary = user_memory.get("summary") or ""
        automatic_memory = {
            "summary": f"User derived summary:\n{user_summary}" if user_summary else "",
            "items": [{"memoryId": "summary:user", "scope": "user", "source": "automatic_summary",
                       "text": user_summary, "sourceChatIds": chat_ids if not project_root else []}] if user_summary else [],
            "sources": [{"chatId": chat_id} for chat_id in chat_ids],
        }
    return automatic_memory


def runtime_overview(*, session_id, project_root, config, user_constraints, session_summary,
                     approvals, goal_rows, automatic_memory, memories, workspace_root, visible_tool_count, skills):
    pending = [
        item
        for item in approvals
        if item.get("status") == "pending"
    ]
    scope_key = normalize_filesystem_path(project_root) if project_root else ""
    owned_pending = [
        {"approvalId": item["id"], "tool": item["targetTool"], "status": "awaiting_user_decision"}
        for item in pending
        if session_id and ensure_dict(item.get("taskContext")).get("sessionId") == session_id
        and (normalize_filesystem_path(owner_root) if (
            owner_root := str(ensure_dict(item.get("taskContext")).get("projectRoot") or "").strip()
        ) else "") == scope_key
        and item.get("id") and item.get("targetTool")
    ][:8]
    goals = [
        goal
        for goal in goal_rows
        if str(goal.get("status") or "") in {"active", "paused"}
    ]
    return {
        "ok": True,
        "runtime": {
            "alive": True,
            "executionMode": normalize_execution_mode(config.execution_mode),
            "gatewayEnabled": config.enabled,
        },
        "workspaceRoot": str(workspace_root),
        "userConstraints": serialize_user_constraints(user_constraints, include_error=True),
        "approvalQueue": {
            "pendingCount": len(pending),
            **({"ownedPending": owned_pending} if owned_pending else {}),
        },
        "shellExecutor": {
            "available": True,
            "defaultRunner": SHELL_RUNNER_NATIVE,
            "fallbackRunner": SHELL_RUNNER_POWERSHELL,
            "shell": "powershell",
            "shellRole": "fallback",
            "timeoutSeconds": 120,
        },
        "planner": {
            "mode": "provider_only",
            "providerRequired": True,
        },
        "tools": {
            "count": visible_tool_count,
        },
        "skills": summarize_skill_registry(skills),
        "goals": {
            "count": len(goals),
            "items": [
                {
                    "goalId": goal.get("goalId"),
                    "status": goal.get("status"),
                    "title": goal.get("title"),
                    "summary": goal.get("summary"),
                    "projectRoot": goal.get("projectRoot"),
                }
                for goal in goals[:8]
            ],
        },
        "memory": {
            "count": len(memories),
            "items": [
                {
                    "memoryId": memory.get("memoryId"),
                    "scope": memory.get("scope"),
                    "kind": memory.get("kind"),
                    "source": memory.get("source"),
                    "text": memory.get("text"),
                    "projectRoot": memory.get("projectRoot"),
                    **{key: memory[key] for key in ("evidenceType", "receiptId") if key in memory},
                }
                for memory in memories[:12]
            ],
        },
        "automaticMemory": automatic_memory,
        "session": {
            "id": session_id or "",
            "turnCount": session_summary["turnCount"],
            "restoredFromTranscript": session_summary["restoredFromTranscript"],
        },
    }


def timeline_event(kind, *, turn_id, sequence, label, summary, status, tool, phase, subagent_status,
                   action_id, message_id, author_role, call_trace, capture_result, pagination):
    payload: dict[str, Any] = dict(call_trace or {})
    for key, value, limit in (
        ("label", label, 160),
        ("summary", summary, 1000),
        ("status", status, 80),
        ("tool", tool, 160),
        ("phase", phase, 80),
        ("subagentStatus", subagent_status, 40),
        ("actionId", action_id, 96),
        ("messageId", message_id, 180),
        ("authorRole", author_role, 40),
    ):
        if kind == "assistant" and key == "summary":
            bounded = str(value or "")
        else:
            bounded = summarize_text(str(value or ""), limit)
        if bounded:
            payload[key] = bounded
    if "webSearch" in payload or "webSearchTrusted" in payload:
        from backend.providers.web_search import _WEB_SEARCH_RECEIPT
        marker = payload.pop("webSearchTrusted", None)
        if kind == "tool_result" and marker is _WEB_SEARCH_RECEIPT and isinstance(payload.get("webSearch"), dict):
            payload["webSearchTrusted"] = "provider_receipt_v1"
        else:
            payload.pop("webSearch", None)
    if kind == "tool_result" and capture_result is not None:
        from agent_tool_result_contract import job_receipt
        from chat_resource_image import public_capture_previews
        if job := job_receipt(capture_result):
            payload["jobId"] = job.get("jobId") or job.get("job_id")
            payload["jobStatus"] = summarize_text(str(job.get("status") or status), 80)
        captures = public_capture_previews(capture_result)
        if captures:
            payload["captures"] = captures
    if kind == "tool_result" and pagination:
        payload["pagination"] = pagination
    return {
        "id": f"timeline-{turn_id}-{sequence}",
        "sequence": sequence,
        "timestamp": utc_now_iso(),
        "kind": kind,
        "payload": payload,
    }
