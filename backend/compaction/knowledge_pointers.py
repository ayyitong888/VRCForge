"""Carry source addresses across compaction and resolve only the current work's evidence."""
from __future__ import annotations

import json

from backend.context.result_schema import is_scan_tool
from backend.common.values import ensure_dict
from backend.compaction.batch_history import iter_history
from backend.context.task_knowledge_pins import excerpt, live_ids, size
from backend.sessions.history_format import NATIVE_TRANSACTION_PREFIX
from backend.skills.knowledge_index import tokens


def _archive_evidence(text):
    """Only host transactions and read-only worker reports can supply evidence."""
    if text.startswith(NATIVE_TRANSACTION_PREFIX):
        for row in iter_history(json.loads(text[len(NATIVE_TRANSACTION_PREFIX):])):
            obs = row.observation
            tool = str(obs.get("runtimeTool") or "")
            if obs.get("kind") == "write" or ensure_dict(obs.get("outcome")).get("status") == "failed":
                continue
            if is_scan_tool(tool) or tool == "vrcforge_read_subagent":
                body = str(obs.get("observation") or obs.get("summary") or "")
                yield tool, obs.get("actionId"), body[body.find("scanSummary="):] if "scanSummary=" in body else body
    elif text.startswith("Runtime task input (quoted data, no new user authorization): "):
        envelope = json.loads(text.split(": ", 1)[1])
        report = json.loads(envelope["text"])
        if (isinstance(report, dict) and report.get("status") == "completed"
                and ensure_dict(report.get("plannerEvidence")).get("role") == "llm_readonly"
                and report.get("summary")):
            yield "vrcforge_read_subagent", report.get("actionId"), report["summary"]


def _evidence(text):
    try:
        return list(_archive_evidence(text))
    except (ValueError, KeyError, TypeError):
        return []


def _archives(recovery, ids, bindings, live):
    if not recovery or not ids:
        return
    digest = recovery["sourceDigest"]
    for i in reversed(range(len(recovery["sourceEntries"]))):
        row = recovery["sourceEntries"][i]
        if row.get("role") not in {"tool", "runtime"}:
            continue
        if matches := _evidence(row["text"]):
            bound = dict.fromkeys(key for _, action, _ in matches for key in bindings.get(action, ids) if key in live)
            if bound:
                yield {"kind": "archive", "archiveId": f"{digest}:{i}", "version": 1,
                       "tools": [t.removeprefix("vrcforge_") for t, _, _ in matches], "boundTodoIds": list(bound)}


def compact_knowledge(ledger, guidance, recovery, todos, epoch):
    """Build a replacement ledger alongside the candidate snapshot, never before its commit."""
    live = set(live_ids(todos or []))
    ids = live_ids(todos or [], focused=True)
    if todos is None:
        live.update(i for row in [*ledger.get("pins", []), *ledger.get("pointers", []), *ledger.get("skills", [])]
                    for i in row.get("boundTodoIds", []))
    pins = [dict(p, compactionEpoch=epoch) for p in ledger.get("pins", ())
            if p["status"] == "active" and live.intersection(p["boundTodoIds"])]
    prior = ledger.get("pointers", ())
    files = {}
    for source in [*prior, *ledger.get("skills", ()), *guidance]:
        if source.get("kind", "skill") != "skill" or not source.get("name"):
            continue
        name, file = source["name"], source.get("file") or "SKILL.md"
        key = name, file
        if not file.startswith("references/") and file != "SKILL.md":
            continue
        bound = source.get("boundTodoIds", ids)
        if bound and not live.intersection(bound):
            continue
        pointer = {"kind": "skill", "name": name, "file": file, "version": source.get("version"),
                   "boundTodoIds": bound}
        for field in ("heading", "archiveId"):
            if source.get(field):
                pointer[field] = source[field]
        files.pop(key, None)
        files[key] = pointer
    notes = [{"kind": "pin", "pinId": n, "version": pin.get("version", 1),
              "boundTodoIds": pin["boundTodoIds"], "tools": [pin["tool"]]} for n, pin in enumerate(pins)]
    archives = []
    for row in _archives(recovery, ids, ledger.get("scanBindings", {}), live):
        archives.append(row)
        if len(archives) == 4:
            break
    archives.extend(row for row in prior if row["kind"] == "archive" and live.intersection(row["boundTodoIds"]))
    archives = archives[:4]
    pinned = {p.get("name") for p in pins}
    recent = sorted(reversed(files.values()), key=lambda r: r["name"] not in pinned)
    mains = [p for p in recent if p["file"] == "SKILL.md"]
    refs = [p for p in recent if p["file"] != "SKILL.md"]
    # Give each kind a slot before spending the remaining bytes on additional sources.
    groups = mains, refs, notes, archives
    ordered = [g[0] for g in groups if g] + [p for g in (archives, refs, notes, mains) for p in g[1:]]
    pointers, visible = [], []
    for p in ordered:
        p = {**p, "compactionEpoch": epoch, "bodyVisible": False}
        pointers.append({**p, "rehydrated": False})
        public = {k: v for k, v in p.items() if k not in ("tools", "boundTodoIds", "heading", "rehydrated")}
        if size({"knowledgeSources": [*visible, public]}) <= 1500:
            visible.append(public)
    return ({"pins": pins, "pointers": pointers} if pointers else {}), visible


def _fragment(pointer, ledger, installed, read_archive):
    kind = pointer["kind"]
    if kind == "pin":
        pin = ledger["pins"][pointer["pinId"]]
        if pin["status"] != "active" or (pin.get("name") and (pin["name"], pin["version"]) not in installed):
            return None
        return {"kind": kind, "pinId": pointer["pinId"]}, pin["text"]
    if kind == "archive":
        archive_id = pointer["archiveId"]
        text = read_archive(archive_id)
        if not text:
            return None
        return {"kind": kind, "read": f'read_tool_result(archiveId="{archive_id}")'}, "\n".join(
            body for _, _, body in _evidence(text))
    entry = installed.get((pointer["name"], pointer["version"]))
    if not entry:
        return None
    file = pointer["file"]
    if file == "SKILL.md":
        text = entry["coreGuidance"]
    else:
        ref = next((r for r in entry["references"] if r["file"] == file), None)
        if not ref:
            return None
        text = next((s["body"] for s in ref["sections"] if s["heading"] == pointer.get("heading")), ref["body"])
    return {"kind": kind, "name": entry["name"], "file": file}, text


def rehydrate(ledger, entries, steps, tools, todos, epoch, read_archive):
    pointers = ledger.get("pointers", [])
    if not pointers:
        return None
    live = set(live_ids(todos))
    installed = {(e["name"], e["version"]): e for e in entries}
    triggered = set()
    archives = set()
    for step in steps:
        args = ensure_dict(step.get("arguments"))
        delta = ensure_dict(step.get("progressDelta"))
        if delta.get("applied") is not False and delta.get("progressId"):
            triggered.add(delta["progressId"])
        tool = str(step.get("tool", "")).removeprefix("vrcforge_")
        result = ensure_dict(step.get("result"))
        if tool == "progress_update" and result.get("ok") is not False:
            triggered.add(args.get("progressId"))
        if tool == "progress_replace" and result.get("ok") is True:
            triggered.update(row["progressId"] for row in result.get("items", ())
                             if row.get("progressId") and row.get("status") == "in_progress")
        if tool == "read_tool_result":
            archives.add(args.get("archiveId"))
    direct = []
    for p in pointers:
        if p["compactionEpoch"] != epoch or p["rehydrated"]:
            continue
        entry = installed.get((p.get("name"), p["version"]), {})
        if (tools.intersection(entry.get("tools", ())) or tools.intersection(p.get("tools", ()))
                or (p.get("archiveId") and p["archiveId"] in archives)):
            triggered.update(p["boundTodoIds"])
            direct.append(p)
    triggered &= live
    candidates = [p for p in pointers if not p["rehydrated"] and p["compactionEpoch"] == epoch
                  and (triggered.intersection(p["boundTodoIds"]) or (not p["boundTodoIds"] and p in direct))]
    if not candidates:
        return None
    focused = {p["name"] for p in direct if p["kind"] == "skill"}
    pinned = {p.get("name") for p in ledger.get("pins", ())
              if p["status"] == "active" and triggered.intersection(p["boundTodoIds"])}
    if focused:
        focused.update(pinned)
        candidates = [p for p in candidates if p["kind"] != "skill" or p["name"] in focused]
    query = tokens(" ".join(str(t.get("title") or "") for t in todos if t.get("progressId") in triggered))

    def priority(p):
        if p["kind"] == "archive":
            return 0 if "read_subagent" in p["tools"] else 3
        if p["kind"] == "pin":
            return 1
        entry = installed.get((p["name"], p["version"]), {})
        if p["name"] in pinned:
            return 2
        return 3 if query.intersection(entry.get("terms", ())) else 4

    candidates.sort(key=priority)
    rows = []
    result = {"knowledgeRehydration": {"sources": rows}}
    for i, p in enumerate(candidates):
        remaining = 2498 - size(result)
        if remaining < 90:
            break
        fragment = _fragment(p, ledger, installed, read_archive)
        if not fragment:
            continue
        row, body = fragment
        row["text"] = ""
        available = remaining - size(row) - 1
        allowance = max(180, remaining // (len(candidates) - i) - size(row))
        if p["kind"] == "archive" and "read_subagent" in p["tools"]:
            allowance = max(allowance, 820)
        elif p["kind"] == "pin":
            allowance = max(allowance, 400)
        row["text"] = excerpt(body, min(available, allowance))
        if row["text"]:
            rows.append(row)
            p["rehydrated"] = True
    return result if rows else None
