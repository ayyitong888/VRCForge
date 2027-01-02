"""Append installed reference data after tool receipts, without activating a Skill."""
from __future__ import annotations

from copy import deepcopy
from functools import cache
from types import SimpleNamespace

from backend.common.values import ensure_dict
from backend.compaction.knowledge_pointers import rehydrate
from backend.context.receipt_lookup import archive_record
from backend.context.result_schema import is_scan_tool
from backend.context.task_knowledge_pins import (
    domain_pins, excerpt, live_ids, receipt_evidence, retire, size,
)
from backend.skills.knowledge_index import match_section, tokens


def _tools(step):
    tool = str(step.get("tool") or "").removeprefix("vrcforge_")
    result = ensure_dict(step.get("result"))
    if tool == "load_internal_tool_block" and result.get("ok") is True:
        return {name.removeprefix("vrcforge_") for name in result.get("selectedTools") or ()
                if isinstance(name, str)}
    return {tool} if tool else set()


def _source(entry, ids, section=None):
    return {"name": entry["name"], "version": entry.get("version"), "boundTodoIds": ids,
            "file": section["file"] if section else "SKILL.md",
            **({"heading": section["heading"]} if section and section.get("heading") else {})}


def _remember(ledger, source):
    skills = ledger.setdefault("skills", [])
    for prior in skills:
        if all(source.get(k) == prior.get(k) for k in ("name", "version", "file")):
            prior.update(source)
            return
    skills.append(source)


def _expansion(entry, match):
    index = []
    data = {"name": entry["name"], "version": entry["version"],
            "coreGuidance": excerpt(entry["coreGuidance"], 2500), "referenceIndex": index,
            "read": {"tool": "read_installed_skill", "arguments": {"name": entry["name"]}},
            "note": "Read-only reference. For full text use the reader with the indexed file. No permissions granted."}
    observation = {"skillAutoExpansion": data}
    if match:
        section = {"file": match["file"], "heading": match["heading"], "text": ""}
        section["text"] = excerpt(match["body"], 1500 - size(section))
        if section["text"]:
            data["matchedSection"] = section
    remaining = 5975 - size(observation)
    for ref in entry["references"]:
        item = {"file": ref["file"], "sections": []}
        cost = size(item) + 1
        if cost <= remaining:
            remaining -= cost
            index.append(item)
    for item in index:
        ref = next(r for r in entry["references"] if r["file"] == item["file"])
        for section in ref["sections"]:
            line = {"heading": section["heading"], "summary": excerpt(section["summary"], 108)}
            cost = size(line) + 1
            if cost > remaining:
                data["indexTruncated"] = True
                break
            item["sections"].append(line)
            remaining -= cost
    return observation


def deliver_knowledge(ledger, entries, steps, todos, epoch, read_archive, *, domain_hits=None,
                      audit_events=None):
    """Return new observations only. The caller commits them and the private ledger together."""
    retire(ledger, todos)
    ids = live_ids(todos, focused=True)
    events = [(step, _tools(step)) for step in steps if not step.get("historical")]
    for step, tools in events:
        result = ensure_dict(step.get("result"))
        tool = str(step.get("tool") or "")
        if step.get("actionId") and (is_scan_tool(tool) or tool == "vrcforge_read_subagent"):
            ledger.setdefault("scanBindings", {})[step["actionId"]] = ids
        if ("read_installed_skill" in tools and result.get("ok") is True and result.get("name")
                or step.get("skillActivationReceiptId") and result.get("name")):
            _remember(ledger, _source(result, ids, {"file": result.get("file") or "SKILL.md"}))
    tools = set().union(*(names for _, names in events))
    rows = []
    if restored := rehydrate(ledger, entries, steps, tools, todos, epoch, read_archive):
        rows.append(restored)
        sources = []
        for source in ensure_dict(restored.get("knowledgeRehydration")).get("sources", ()):
            if not isinstance(source, dict):
                continue
            sources.append({key: source[key] for key in (
                "kind", "name", "version", "file", "heading", "pinId", "archiveId", "read",
            )
                            if source.get(key) is not None})
        if audit_events is not None:
            audit_events.append({"event": "knowledge_rehydrated", "compactionEpoch": epoch,
                                 "sourceCount": len(sources), "sources": sources})
    live = set(live_ids(todos))
    delivered = {(s["name"], s.get("version")) for s in ledger.get("skills", ())}
    delivered.update((p["name"], p["version"]) for p in ledger.get("pointers", ())
                     if p["kind"] == "skill" and (not p["boundTodoIds"] or live.intersection(p["boundTodoIds"])))
    budget = 12000
    focus = tokens(" ".join(str(t.get("title") or "") for t in todos if t.get("progressId") in ids))
    for step, names in events:
        matched = [e for e in entries if names.intersection(e["tools"])]
        matched.sort(key=lambda e: (len(names & e["tools"]), len(focus & e["terms"])), reverse=True)
        evidence = receipt_evidence(step)
        for entry in matched:
            identity = entry["name"], entry["version"]
            if identity in delivered:
                for source in ledger.get("skills", ()):
                    if (source["name"], source["version"]) == identity and ids:
                        source["boundTodoIds"] = list(dict.fromkeys([*source["boundTodoIds"], *ids]))
                continue
            query = " ".join([evidence[0], *evidence[3]]).strip()
            match = match_section(entry, query) if query else None
            row = _expansion(entry, match)
            cost = size(row)
            if cost > budget:
                continue
            budget -= cost
            rows.append(row)
            section = ensure_dict(row.get("skillAutoExpansion")).get("matchedSection")
            if audit_events is not None:
                audit_events.append({"event": "skill_auto_expanded", "actionId": step.get("actionId"),
                                     "tool": step.get("tool"), "skillName": entry["name"],
                                     "version": entry["version"],
                                     **({"file": section["file"]}
                                        if isinstance(section, dict) and section.get("file") else {})})
            delivered.add(identity)
            _remember(ledger, _source(entry, ids))
            if "matchedSection" in row["skillAutoExpansion"]:
                _remember(ledger, _source(entry, ids, match))
        tool = str(step.get("tool") or "").removeprefix("vrcforge_")
        for row in domain_pins(ledger, matched, tool, evidence, ids, epoch):
            if domain_hits is not None:
                domain_hits.add(step.get("actionId"))
            if not row:
                continue
            pin = row["taskKnowledgePin"]
            if audit_events is not None:
                audit_events.append({"event": "task_domain_pin_added", "actionId": step.get("actionId"),
                                     "tool": step.get("tool"), "compactionEpoch": epoch,
                                     **{key: pin[key] for key in ("name", "version", "file", "heading")
                                        if pin.get(key)}})
            if pin.get("file"):
                _remember(ledger, _source(pin, ids, pin))
            rows.append(row)
    return rows


def append_knowledge(turn, ledger, entries, steps, todos, epoch, archive_lookup=None, domain_hits=None,
                     append_audit=None, session_id="", turn_id=""):
    from backend.context.instructions import knowledge_observation

    context = SimpleNamespace(archive_lookup=cache(archive_lookup) if archive_lookup else lambda digest: None)

    def read_archive(archive_id):
        try:
            return archive_record(context, archive_id)["text"]
        except (OSError, ValueError):
            return None

    updated = deepcopy(ledger)
    pending_audit = []
    rows = deliver_knowledge(updated, entries, steps, todos, epoch, read_archive, domain_hits=domain_hits,
                             audit_events=pending_audit)
    if rows or updated != ledger:
        turn.persist_following_context(
            [knowledge_observation(r) for r in rows],
            knowledge_ledger=updated,
        )
        if append_audit is not None:
            for event in pending_audit:
                try:
                    append_audit({**event, "sessionId": session_id, "turnId": turn_id})
                except Exception:
                    # A telemetry write cannot block persisted runtime context.
                    pass
    return rows
