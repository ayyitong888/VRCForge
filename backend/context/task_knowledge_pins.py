"""Bounded, evidence-backed notes owned by the live TODOs, independent of retry level."""
from __future__ import annotations

import json
import re

from backend.common.values import ensure_dict
from backend.context.stall_guidance import ephemeral_fault
from backend.skills.knowledge_index import match_section


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def size(value):
    return len(encoded(value).encode())


def excerpt(text, budget):
    """Fit inside a JSON string, including any escaping on the wire."""
    raw = text.encode()[:max(0, budget)].decode(errors="ignore")
    while raw and (excess := size(raw) - 2 - budget) > 0:
        raw = raw[:max(0, len(raw) - (excess + 5) // 6)]
    return raw


def live_ids(todos, *, focused=False):
    live = [row for row in todos if row.get("progressId")
            and row.get("status") not in {"completed", "deleted", "cancelled"}]
    if focused:
        live = [row for row in live if row.get("status") == "in_progress"] or live
    return [row["progressId"] for row in live]


def retire(ledger, todos):
    live = set(live_ids(todos))
    for pin in ledger.get("pins", ()):
        if not live.intersection(pin["boundTodoIds"]):
            pin["status"] = "retired"


def receipt_evidence(step):
    """Use actual diagnostics and result text, never the assistant's plan or arguments."""
    result = ensure_dict(step.get("result"))
    outcome = ensure_dict(step.get("outcome"))
    failed = (outcome.get("status") in {"failed", "blocked", "not_executed", "error"}
              or result.get("ok") is False or step.get("error"))
    texts = [step.get("error"), step.get("why"), outcome.get("why"), outcome.get("reason"), outcome.get("errorCode")]
    notices = []
    # A loader can return a concrete contraindication before the first failure.
    warnings = [part.split("Negative example:", 1)[0].strip() for description in result.get("loadedDescriptions", ())
                for part in re.split(r"when[ -]not[ -]to[ -]use:", description, flags=re.I)[1:]]
    identifiers = dict.fromkeys(token for line in warnings
                                 for token in re.findall(r"\b[a-z]+(?:[A-Z][a-z]+)+\b", line))
    while result:
        texts.extend(result.get(key) for key in ("error", "errorCode", "message", "summary", "text", "diagnostic"))
        notices.extend(v for k, v in result.items() if k.endswith("ScopeNotice") and isinstance(v, str) and v)
        result = ensure_dict(result.get("result"))
    query = " ".join(v[:2000] for v in [*texts, *notices] if isinstance(v, str))
    return query, bool(failed and not ephemeral_fault(query)), notices, identifiers


def add_pin(ledger, todo_ids, epoch, tool, text, source=None):
    if not todo_ids or not text:
        return None
    pins = ledger.setdefault("pins", [])
    active = [p for p in pins if p["status"] == "active"]
    pin = {"track": "task_domain", "status": "active", "boundTodoIds": todo_ids,
           "compactionEpoch": epoch, "tool": tool, **(source or {}), "text": ""}
    row = {"taskKnowledgePin": pin}
    pin["text"] = excerpt(text, 800 - size(row))
    if not pin["text"]:
        return None
    for prior in active:
        if (source and all(prior.get(k) == v for k, v in source.items())) or prior["text"] == pin["text"]:
            prior["boundTodoIds"] = list(dict.fromkeys([*prior["boundTodoIds"], *todo_ids]))
            return None
    if len(active) >= 6:
        return None
    pins.append(pin)
    return {"taskKnowledgePin": dict(pin)}


def domain_pins(ledger, entries, tool, evidence, todo_ids, epoch):
    query, blocked, notices, identifiers = evidence
    if not todo_ids:
        return
    for entry in entries if identifiers else ():
        for ref in entry["references"]:
            for section in ref["sections"]:
                lines = section["body"].splitlines()
                line = next((line for term in identifiers for line in lines if term in line), None)
                if line:
                    source = {"name": entry["name"], "version": entry["version"],
                              "file": ref["file"], "heading": section["heading"]}
                    if row := add_pin(ledger, todo_ids, epoch, tool, line, source):
                        yield row
    if blocked and query:
        for entry in entries:
            section = match_section(entry, query)
            if section:
                source = {"name": entry["name"], "version": entry["version"],
                          "file": section["file"], "heading": section["heading"]}
                yield add_pin(ledger, todo_ids, epoch, tool, section["body"], source)
                break
    for notice in notices:
        if row := add_pin(ledger, todo_ids, epoch, tool, notice):
            yield row
