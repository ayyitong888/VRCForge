"""Derived conversation summaries, separate from user-managed accepted facts.

One host-owned review run stages the model work before replacing the scoped
snapshot. Only user memory has a shared overview. Project excerpts are always
owned by their originating chat.
"""
from __future__ import annotations

import copy
import json
import threading
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from memory_consolidation import MAX_PROVIDER_BATCH, MemoryConsolidationError, MemoryReviewStore, RevisionConflictError
from memory_consolidation_sources import MemoryScope, SourceProjection, redact_memory_text
from backend.reflection.sources import select_project_chat_evidence

REQUEST_SCHEMA = "vrcforge.automatic_memory_request.v1"
STORE_SCHEMA = "vrcforge.automatic_memory.v1"
SUMMARY_LIMIT = 6_000


def _identity(source: SourceProjection) -> tuple[str, str, str]:
    return source.source_type, source.source_revision, source.source_digest


def _summary(value: Any) -> str:
    if not isinstance(value, str) or len(value) > SUMMARY_LIMIT:
        raise MemoryConsolidationError("Automatic memory summary exceeds its contract.")
    text, _report = redact_memory_text(value, limit=SUMMARY_LIMIT)
    return text.strip()


def _request_payload(phase: str, data: Mapping[str, Any]) -> dict[str, Any]:
    return {"schema": REQUEST_SCHEMA, "phase": phase, "tools": [], "input": dict(data)}


def _extract_input(source: SourceProjection, evidence: Any) -> dict[str, Any]:
    return {"sourceId": source.source_id, "sourceType": source.source_type, "evidence": evidence}


def _bounded_evidence(source: SourceProjection, limit: int) -> str:
    if source.source_type == "project_chat":
        rows = json.loads(source.text)
        if isinstance(rows, list):
            evidence = select_project_chat_evidence(rows, limit)
            if evidence != "[]":
                return evidence
    elif len(json.dumps(source.text, ensure_ascii=False)) <= limit:
        return source.text
    raise MemoryConsolidationError("Automatic memory evidence does not fit the input budget.")


class AutomaticMemoryPipeline:
    def __init__(self, path: Path, *, lock=None) -> None:
        self.path = Path(path)
        self._lock = lock or threading.RLock()

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"schema": STORE_SCHEMA, "revision": 0, "scopes": {}}
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("schema") != STORE_SCHEMA or not isinstance(payload.get("scopes"), dict):
            raise MemoryConsolidationError("Automatic memory snapshot is invalid.")
        return payload

    def read(self, scope: MemoryScope, *, source_chat_id: str = "") -> dict[str, Any]:
        """Read projected memory or explicitly select one project chat's historical prose."""
        with self._lock:
            state = self._load()
            saved = state["scopes"].get(scope.scope_key, {})
            base = {"revision": state["revision"], "scopeKey": scope.scope_key}
            sources = saved.get("sources", {})
            if scope.kind == "project":
                # The stored v1 overview is free prose blended across chats. Its
                # attribution cannot safely identify which words were a decision.
                # Use the host-owned chat key to address historical prose instead.
                project_sources = {key: row for key, row in sources.items()
                                   if row.get("sourceType") == "project_chat"}
                selected = project_sources.get(source_chat_id)
                return {**base, "summary": "", "sources": [
                    {**{field: row[field] for field in ("sourceType", "sourceRevision", "sourceDigest", "observedAt")
                        if field in row}, "sourceId": key, "chatId": key}
                    for key, row in project_sources.items()
                ], **({"sourceSummary": {"sourceChatId": source_chat_id, "summary": selected.get("summary", "")}}
                      if selected is not None else {})}
            return {**base,
                    "summary": saved.get("summary", ""),
                    **({"sourceIds": list(saved["sourceIds"])} if "sourceIds" in saved else {}),
                    "sources": copy.deepcopy(list(sources.values()))}

    def prepare(
        self, scope: MemoryScope, sources: Sequence[SourceProjection],
        complete_source_types: Iterable[str], input_char_cap: int = 12_000,
        *, rebuild_source_ids: Iterable[str] = (),
    ) -> dict[str, Any]:
        with self._lock:
            state = self._load()
        # Only chat sources belong to this asynchronous summary pipeline.
        chat_type = "project_chat" if scope.kind == "project" else "user_chat"
        eligible_types = {chat_type}
        complete = set(complete_source_types).intersection(eligible_types)
        current = {(source.source_type, source.source_id): source for source in sources
                   if source.source_type in eligible_types and source.scope.scope_key == scope.scope_key}
        requested = set(rebuild_source_ids)
        if len(requested) > MAX_PROVIDER_BATCH:
            raise MemoryConsolidationError("Automatic memory rebuild exceeds the existing source batch limit.")
        requested_keys = {(chat_type, key) for key in requested}
        unavailable_rebuilds = requested_keys.difference(current)
        old = copy.deepcopy(state["scopes"].get(scope.scope_key, {"sources": {}, "summary": ""}))
        previous = {(row["sourceType"], key): row for key, row in old["sources"].items()}
        retained = {key: row for key, row in previous.items()
                    if key in current or key in unavailable_rebuilds or (row.get("producer") or row["sourceType"]) not in complete}
        changed = []
        # Explicit rebuilds retain priority over newer incremental work.
        ordered = sorted(current.items(), key=lambda item: (item[0] in requested_keys, item[1].observed_at, item[0][1]),
                         reverse=True)
        for key, source in ordered:
            prior = previous.get(key, {})
            prior_input_limit = prior.get("inputLimit", {})
            if len(changed) == MAX_PROVIDER_BATCH:
                continue
            if (key not in requested_keys
                    and (prior.get("sourceType"), prior.get("sourceRevision"), prior.get("sourceDigest", "")) == _identity(source)
                    and (not prior_input_limit or prior_input_limit["inputCharCap"] == input_char_cap)):
                continue
            if source.source_type == "user_chat":
                required_chars = len(json.dumps(_request_payload("extract", _extract_input(source, source.text)), ensure_ascii=False))
                if required_chars > input_char_cap:
                    # One user message has no safe task boundary to cut on. Retain its
                    # exact reference but produce no claim from a partial instruction.
                    retained[key] = {**source.reference(), "summary": "",
                        "observedAt": source.observed_at, "inputLimit": {
                            "reason": "input_oversized", "inputCharCap": input_char_cap, "requiredInputChars": required_chars,
                            **({"chatId": source.source_chat_id} if source.source_chat_id else {}),
                        }}
                    continue
            changed.append(source)
        needs_work = bool(changed or retained != previous)
        refresh_summary = scope.kind == "user" and bool(changed or any(
            row["summary"] and retained.get(key, {}).get("summary") != row["summary"]
            for key, row in previous.items()
        ))
        extracting_ids = {(source.source_type, source.source_id) for source in changed}
        source_limits = [{"sourceId": key[1], **row["inputLimit"]} for key, row in sorted(retained.items())
                         if "inputLimit" in row and key not in extracting_ids]
        source_limits.extend({"sourceId": key[1], "reason": "source_unavailable"}
                             for key in sorted(unavailable_rebuilds.difference(retained)))
        return {"changed": needs_work, "baseRevision": state["revision"], "scopeKey": scope.scope_key,
                "scopeKind": scope.kind, "inputCharCap": input_char_cap,
                "current": current, "retained": retained, "changedSources": changed,
                "complete": complete, "eligibleTypes": eligible_types, "projectRoot": scope.project_root,
                "refreshSummary": refresh_summary, "sourceLimits": source_limits,
                "previousOverview": ({key: old[key] for key in ("summary", "sourceIds") if key in old}
                                     if scope.kind == "user" else {"summary": ""}),
                "providerCallCount": len(changed) + int(refresh_summary and bool(changed or any(row.get("summary") for row in retained.values()))),
                "maxInputBytes": input_char_cap * 4}

    def generate(self, plan: Mapping[str, Any], invoke: Callable, guard: Callable) -> dict[str, Any]:
        staged = {"plan": plan, "changed": bool(plan["changed"]), "sources": {}, **plan["previousOverview"]}
        for (_source_type, source_id), row in plan["retained"].items():
            staged["sources"][source_id] = copy.deepcopy(row)
        if not staged["changed"]:
            return staged
        cap = int(plan["inputCharCap"])

        def call(phase: str, data: Mapping[str, Any]) -> Mapping[str, Any]:
            guard_result = guard()
            if guard_result is False:
                raise MemoryConsolidationError("Automatic memory work was revoked.")
            payload = _request_payload(phase, data)
            if len(json.dumps(payload, ensure_ascii=False)) > cap:
                raise MemoryConsolidationError("Automatic memory phase exceeds its input budget.")
            result = invoke(payload)
            if not isinstance(result, Mapping):
                raise MemoryConsolidationError("Automatic memory provider result is invalid.")
            return result

        for source in plan["changedSources"]:
            extract_input = _extract_input(source, "")
            envelope_size = len(json.dumps(_request_payload("extract", extract_input), ensure_ascii=False)) - 2
            extract_input["evidence"] = _bounded_evidence(source, cap - envelope_size)
            result = call("extract", extract_input)
            summary = _summary(result.get("summary"))
            staged["sources"][source.source_id] = {**source.reference(), "summary": summary,
                "observedAt": source.observed_at,
                **({"chatId": source.source_chat_id} if source.source_chat_id else {})}
        if not plan["refreshSummary"]:
            return staged
        # Empty extractions retain their revision watermark but contribute no claim.
        inputs = [{"sourceId": key, "summary": row["summary"], "observedAt": row.get("observedAt", "")}
                  for key, row in sorted(staged["sources"].items(), key=lambda pair: (pair[1].get("observedAt", ""), pair[0])) if row["summary"]]
        if inputs:
            # The complete per-chat summaries stay readable in the store. Mark
            # bounded excerpts explicitly rather than treating omitted text as
            # evidence that an older task or constraint no longer exists.
            consolidate_input = {"scope": plan["scopeKind"], "sources": inputs}
            while len(json.dumps(_request_payload("consolidate", consolidate_input), ensure_ascii=False)) > cap:
                longest = max(inputs, key=lambda row: len(row["summary"]))
                text = longest["summary"]
                if len(text) <= 256:
                    raise MemoryConsolidationError("Automatic memory source index exceeds its input budget.")
                # Preserve whole, self-contained claims. An oversized line
                # leaves its source pointer available for reading instead.
                remaining = len(text) // 2
                lines = []
                for line in reversed(text.splitlines()):
                    if len(line) + 1 <= remaining:
                        lines.append(line)
                        remaining -= len(line) + 1
                longest["summary"] = "\n".join(reversed(lines))
                longest["excerpted"] = True
            result = call("consolidate", consolidate_input)
            references = result.get("sourceIds")
            allowed = {row["sourceId"] for row in inputs}
            if not isinstance(references, list) or any(not isinstance(key, str) or key not in allowed for key in references):
                raise MemoryConsolidationError("Automatic memory summary has unknown sources.")
            staged["summary"] = _summary(result.get("summary"))
            if staged["summary"] and not references:
                raise MemoryConsolidationError("Automatic memory summary needs source attribution.")
            staged["sourceIds"] = sorted(set(references))
        else:
            staged["summary"] = ""
            staged["sourceIds"] = []
        return staged

    def commit(self, staged: Mapping[str, Any], current_sources: Sequence[SourceProjection],
               complete_source_types: Iterable[str]) -> dict[str, Any]:
        plan = staged["plan"]
        if not staged["changed"]:
            return {"changed": False, "revision": plan["baseRevision"]}
        current = {(source.source_type, source.source_id): source for source in current_sources
                   if source.source_type in plan["eligibleTypes"] and source.scope.scope_key == plan["scopeKey"]}
        if {key: _identity(value) for key, value in current.items()} != {
            key: _identity(value) for key, value in plan["current"].items()
        } or set(complete_source_types).intersection(
            plan["eligibleTypes"]
        ) != plan["complete"]:
            raise RevisionConflictError("Automatic memory evidence changed during extraction.")
        with self._lock:
            state = self._load()
            if state["revision"] != plan["baseRevision"]:
                raise RevisionConflictError("Automatic memory changed during extraction.")
            saved = {"sources": staged["sources"]}
            previous_scope = state["scopes"].get(plan["scopeKey"], {})
            if "investigations" in previous_scope:
                saved["investigations"] = copy.deepcopy(previous_scope["investigations"])
            if plan["scopeKind"] == "user":
                saved.update({key: staged[key] for key in ("summary", "sourceIds") if key in staged})
            state["scopes"][plan["scopeKey"]] = saved
            state["revision"] += 1
            MemoryReviewStore._atomic_write(self.path, state)
        return {"changed": True, "revision": state["revision"], "summary": staged["summary"],
                "sourceCount": len(staged["sources"])}
