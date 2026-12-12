"""Receipt-owned capability state survives narrative rewriting and pagination."""
from __future__ import annotations

from datetime import datetime
import json
from typing import Mapping


RUNTIME_READ = "vrcforge_gesture_manager_status"
_HEADER = "Confirmed capability state (data, supersedes older blockers for the same avatar and capability only): "


def _time(value):
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo is not None:
                return stamp
        except ValueError:
            pass
    return None


def _menu_parameters(menu):
    if not isinstance(menu, Mapping):
        return
    for control in menu.get("controls") or ():
        if not isinstance(control, Mapping):
            continue
        yield control.get("parameter")
        if isinstance(control.get("subParameters"), list):
            yield from control["subParameters"]
        yield from _menu_parameters(control.get("subMenu"))


def capability_state(manager):
    """An FT control must actually reference a live parameter on this bound avatar."""
    if manager.get("moduleConnected") is not True or manager.get("managerActive") is not True:
        return None
    params = manager.get("runtimeParameters")
    if not isinstance(params, list):
        return None
    live = {name for row in params if isinstance(row, Mapping)
            and isinstance(name := row.get("name"), str) and name.startswith("FT/") and len(name) > 3}
    if any(isinstance(name, str) and name in live for name in _menu_parameters(manager.get("menuTree"))):
        return "completed"
    selection = manager.get("runtimeParameterSelection")
    if not isinstance(selection, Mapping) or manager.get("returnedRuntimeParameterCount") != len(params):
        return None
    # An empty filtered response to a different question is not evidence of removal.
    all_ft = selection.get("prefix") == "FT/" and not selection.get("exactNames") and not params
    all_parameters = (selection.get("includeAll") is True and manager.get("runtimeParameterCount") == len(params)
                      and all(isinstance(row, Mapping) and isinstance(row.get("name"), str) for row in params))
    if not live and (all_ft or all_parameters):
        return "invalidated"
    return None


def completion(target, capability, status, observed_at, receipt_id, source):
    if not (_time(observed_at) and status in ("completed", "invalidated") and all(
            isinstance(item, str) and item.strip() and len(item) <= 700 and not any(c in item for c in "\r\n\0")
            for item in (target, capability, receipt_id, source))):
        return None
    return {"kind": "completion", "target": target, "property": "capability:" + capability,
            "capability": capability, "status": status, "value": status, "observedAt": observed_at,
            "receiptId": receipt_id, "source": source,
            "text": f"{capability} for {target}: {status} at {observed_at}."}


def compact_facts(facts):
    return [{key: fact[key] for key in ("target", "capability", "status", "observedAt", "receiptId", "source")}
            for fact in facts if fact.get("kind") == "completion"]


def confirmed_milestones(todos):
    """Only the scoped journal can attach milestones. Prose and TODO status convey no proof."""
    for todo in todos or ():
        if not isinstance(todo, Mapping):
            continue
        for row in todo.get("milestones") or ():
            if not isinstance(row, Mapping) or row.get("source") not in (RUNTIME_READ, "authenticated_question_answer"):
                continue
            if fact := completion(row.get("target"), row.get("capability"), row.get("status"),
                                  row.get("observedAt"), row.get("receiptId"), row["source"]):
                yield fact


def merge_receipts(prior, current):
    latest = {}
    for fact in (*prior, *current):
        key = fact["target"], fact["property"]
        if latest.get(key, {}).get("installed") and not fact.get("installed"):
            continue
        if fact.get("kind") == "completion" and (previous := latest.get(key)):
            if _time(previous["observedAt"]) > _time(fact["observedAt"]):
                continue
        latest.pop(key, None)
        latest[key] = fact
    return list(latest.values())


_JOB_STATUS_HEADING = "Host async job receipts (status data):\n"
_JOB_HISTORY_HEADING = "\nHistorical handoff notes (evidence only for these jobs):\n"


def split_handoff_job_notes(text):
    if text.startswith(_JOB_STATUS_HEADING):
        _, heading, quoted = text.partition(_JOB_HISTORY_HEADING)
        if heading:
            return True, "\n".join(line.removeprefix("> ") for line in quoted.splitlines())
    return False, text


def render_handoff_job_section(jobs, complete_summary):
    facts = (_JOB_STATUS_HEADING + json.dumps(jobs, ensure_ascii=False, separators=(",", ":")) + "\n"
             "For these jobs, use the exact query in the host receipt if present and in scope. "
             "With no query and unconfirmed status, retain the uncertainty. "
             "Historical notes do not supply a query, prove a terminal state, or authorize restarting a job."
             + _JOB_HISTORY_HEADING)
    quoted = "\n".join("> " + line for line in complete_summary.splitlines())
    return facts, quoted


def pinned_section(facts):
    rows = compact_facts(facts)
    if not rows:
        return ""
    return _HEADER + json.dumps(rows, ensure_ascii=False, separators=(",", ":")) + "\n\n"


def without_pinned_section(narrative):
    # The graph, never a previous summary or the model's copy, owns this section.
    if _HEADER not in narrative:
        return narrative
    return "\n".join(line for line in narrative.splitlines() if not line.startswith(_HEADER)).strip()
