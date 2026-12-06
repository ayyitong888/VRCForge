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

from diagnostic_dreaming import diagnostic_mechanism
from memory_consolidation import MAX_PROVIDER_BATCH, MemoryConsolidationError, MemoryReviewStore, RevisionConflictError
from memory_consolidation_sources import MAX_SOURCE_TEXT_CHARS, MemoryScope, SourceProjection, redact_memory_text, select_investigation_attempts
from memory_review_inputs import select_project_chat_evidence

REQUEST_SCHEMA = "vrcforge.automatic_memory_request.v1"
STORE_SCHEMA = "vrcforge.automatic_memory.v1"
SUMMARY_LIMIT = 6_000
EXPERIENCE_FIELDS = ("appliesWhen", "usefulCheck", "observation", "resolution")
INVESTIGATION_PROJECTION_VERSION = 1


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


def _investigation_input(source: SourceProjection, cap: int) -> dict[str, Any] | None:
    if not source.text:
        return None
    def fits(case):
        payload = _request_payload("extract", _extract_input(source, case))
        return len(json.dumps(payload, ensure_ascii=False)) <= cap
    return select_investigation_attempts(json.loads(source.text), fits)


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
    def __init__(self, path: Path, accepted_store=None) -> None:
        self.path = Path(path)
        self.accepted_store = accepted_store
        self._lock = threading.RLock()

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
        eligible_types = {"project_chat", "investigation_record"} if scope.kind == "project" else {"user_chat"}
        complete = set(complete_source_types).intersection(
            {"project_chat", "internal", "external"} if scope.kind == "project" else {"user_chat"})
        current = {(source.source_type, source.source_id): source for source in sources
                   if source.source_type in eligible_types and source.scope.scope_key == scope.scope_key}
        requested = set(rebuild_source_ids)
        if len(requested) > MAX_PROVIDER_BATCH:
            raise MemoryConsolidationError("Automatic memory rebuild exceeds the existing source batch limit.")
        chat_type = "project_chat" if scope.kind == "project" else "user_chat"
        requested_keys = {(chat_type, key) if (chat_type, key) in current else ("investigation_record", key)
                          for key in requested}
        unavailable_rebuilds = requested_keys.difference(current)
        old = copy.deepcopy(state["scopes"].get(scope.scope_key, {"sources": {}, "summary": ""}))
        previous = {(row["sourceType"], key): row for key, row in old["sources"].items()}
        previous.update({("investigation_record", key): row for key, row in old.get("investigations", {}).items()})
        retained = {key: row for key, row in previous.items()
                    if key in current or key in unavailable_rebuilds or (row.get("producer") or row["sourceType"]) not in complete}
        for key, row in retained.items():
            if key[0] == "investigation_record" and key not in current:
                retained[key] = {**row, "inputLimit": {"reason": "source_unavailable", "inputCharCap": input_char_cap}}
        retired = []
        uses_by_target = {}
        for source in current.values():
            for use in source.use_outcomes:
                uses_by_target.setdefault(use["experienceId"], []).append(
                    {**use, "sourceRef": source.reference(), "producer": source.producer})
        feedback_updates = {}
        actual_experiences = {}
        if scope.kind == "project" and self.accepted_store is not None:
            for row in self.accepted_store.diagnostic_review_inventory(scope.project_root):
                if row["kind"] == "diagnostic_experience":
                    key = ("investigation_record", row["diagnosticKey"])
                    actual_experiences[key] = row
                    producer = row.get("producer") or previous.get(key, {}).get("producer")
                    if (row["status"] == "active" and key not in current and key not in unavailable_rebuilds and
                            (producer in complete or (not producer and {"internal", "external"} <= complete))):
                        retired.append(row["sourceRefs"][0])
                if row["status"] != "deleted":
                    old_uses = row.get("useOutcomes", [])
                    uses = [use for use in old_uses if ("investigation_record", use["sourceRef"]["sourceId"]) not in current
                            and use["producer"] not in complete]
                    uses.extend(uses_by_target.get(row["memoryId"], []))
                    uses.sort(key=lambda use: (use["sourceRef"]["sourceId"], use["actionRef"], use["observationRef"]))
                    if uses != old_uses:
                        feedback_updates[row["memoryId"]] = uses
        candidates = []
        quote_refs = {}
        for key, source in current.items():
            prior = previous.get(key, {})
            prior_input_limit = prior.get("inputLimit", {})
            actual = actual_experiences.get(key, {})
            if actual.get("status") == "deleted":
                retained[key] = {**source.reference(), "producer": source.producer, "hasExperience": False}
                continue
            if source.source_type == "investigation_record" and source.text:
                # A transcript may finish saving after its TODO and receipt. Track which
                # original quotes were actually available without changing the log revision.
                quote_refs[source.source_id] = [ref for row in json.loads(source.text)["feedback"]
                    if row.get("answer") and (ref := row.get("questionId") or row.get("inputId") or row.get("clientTurnId"))]
            available_quotes = quote_refs.get(source.source_id, [])
            if (actual.get("status") == "active" and key not in requested_keys
                    and actual.get("projectionVersion") == INVESTIGATION_PROJECTION_VERSION
                    and actual["sourceRefs"][0]["sourceRevision"] == source.source_revision
                    and not set(available_quotes).difference(actual.get("quotedFeedbackRefs", []))):
                # An earlier commit may have appended the case and lost its watermark.
                retained[key] = {**source.reference(), "producer": source.producer, "hasExperience": True,
                                 "projectionVersion": INVESTIGATION_PROJECTION_VERSION,
                                 "quotedFeedbackRefs": actual.get("quotedFeedbackRefs", [])}
                continue
            needs_projection = (source.source_type == "investigation_record"
                                and prior.get("projectionVersion") != INVESTIGATION_PROJECTION_VERSION)
            needs_repair = (source.source_type == "investigation_record" and self.accepted_store is not None
                            and (prior.get("hasExperience") or actual.get("status") == "active"))
            if (key in requested_keys
                or needs_projection
                or needs_repair
                or set(available_quotes).difference(prior.get("quotedFeedbackRefs", []))
                or (prior.get("sourceType"), prior.get("sourceRevision"), prior.get("sourceDigest", "")) != _identity(source)
                or (prior_input_limit and (prior_input_limit["reason"] == "source_unavailable"
                    or prior_input_limit["inputCharCap"] != (MAX_SOURCE_TEXT_CHARS if source.source_oversized else input_char_cap)))):
                candidates.append(source)
        # A requested source must fit this batch even when newer incremental work is pending.
        candidates.sort(key=lambda source: ((source.source_type, source.source_id) in requested_keys,
                                            source.observed_at, source.source_id), reverse=True)
        changed = []
        investigation_inputs = {}
        for source in candidates:
            if len(changed) == MAX_PROVIDER_BATCH:
                break
            key = (source.source_type, source.source_id)
            if source.source_type == "investigation_record":
                selected = _investigation_input(source, input_char_cap)
                if selected is None:
                    retained[key] = {**source.reference(), "producer": source.producer,
                                     "hasExperience": key in actual_experiences and actual_experiences[key]["status"] == "active",
                                     "inputLimit": {
                                         "reason": "input_oversized" if source.source_oversized or source.text else "source_unavailable",
                                         "inputCharCap": MAX_SOURCE_TEXT_CHARS if source.source_oversized else input_char_cap,
                                     }}
                    continue
                investigation_inputs[source.source_id] = selected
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
        needs_work = bool(changed or retired or feedback_updates or retained != previous)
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
                "investigations": investigation_inputs, "quotedFeedbackRefs": quote_refs,
                "retired": retired, "feedbackUpdates": feedback_updates,
                "published": {key[1] for key, row in actual_experiences.items() if row["status"] == "active"},
                "refreshSummary": refresh_summary, "sourceLimits": source_limits,
                "previousOverview": ({key: old[key] for key in ("summary", "sourceIds") if key in old}
                                     if scope.kind == "user" else {"summary": ""}),
                "providerCallCount": len(changed) + int(refresh_summary and bool(changed or any(row.get("summary") for row in retained.values()))),
                "maxInputBytes": input_char_cap * 4}

    def generate(self, plan: Mapping[str, Any], invoke: Callable, guard: Callable) -> dict[str, Any]:
        staged = {"plan": plan, "changed": bool(plan["changed"]),
                  "experiences": [], "retired": list(plan["retired"]),
                  "sources": {}, "investigations": {}, **plan["previousOverview"]}
        for (source_type, source_id), row in plan["retained"].items():
            bucket = "investigations" if source_type == "investigation_record" else "sources"
            staged[bucket][source_id] = copy.deepcopy(row)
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
            if source.source_type == "investigation_record":
                evidence = plan["investigations"][source.source_id]
                quoted_feedback = plan["quotedFeedbackRefs"].get(source.source_id, [])
                result = call("extract", _extract_input(source, evidence))
                if "experience" not in result:
                    raise MemoryConsolidationError("Missing diagnostic experience result.")
                experience = result["experience"]
                if experience is not None:
                    if not isinstance(experience, Mapping) or set(experience) != set(EXPERIENCE_FIELDS):
                        raise MemoryConsolidationError("Invalid diagnostic experience fields.")
                    record = {key: _summary(experience[key]) for key in EXPERIENCE_FIELDS}
                    if not all(record[key] for key in ("appliesWhen", "usefulCheck", "observation")) or record["resolution"] not in {"resolved", "unresolved"}:
                        raise MemoryConsolidationError("A diagnostic experience needs a scoped observation and check.")
                    attempts = evidence["attempts"]
                    receipts = [{"status": "failed" if row["observed"].get("failure") else row["status"], "effect": row["effect"],
                                 "observation": row["observed"].get("values", {})} for row in attempts]
                    feedback_refs = (row.get("questionId") or row.get("inputId") or row.get("clientTurnId") or row.get("ref")
                                     for row in evidence["feedback"])
                    refs = [*source.evidence_refs, *feedback_refs,
                            *(row[key] for row in attempts for key in ("actionRef", "evidenceRef")),
                            *(ref for row in attempts for ref in row.get("deliveryRefs", ()))]
                    record.update(scopeKey=plan["scopeKey"], sourceRefs=[source.reference()],
                                  originGroup=source.origin_group, producer=source.producer,
                                  observedTools=list(dict.fromkeys(row["tool"] for row in attempts if row.get("tool"))),
                                  evidenceRefs=list(dict.fromkeys(ref for ref in refs if isinstance(ref, str) and ref)),
                                  mechanism=diagnostic_mechanism(receipts), caseEvidence=evidence,
                                  projectionVersion=INVESTIGATION_PROJECTION_VERSION, quotedFeedbackRefs=quoted_feedback)
                    staged["experiences"].append(record)
                elif source.source_id in plan["published"]:
                    staged["retired"].append(source.reference())
                staged["investigations"][source.source_id] = {**source.reference(), "producer": source.producer,
                                                       "hasExperience": experience is not None,
                                                       "projectionVersion": INVESTIGATION_PROJECTION_VERSION,
                                                       "quotedFeedbackRefs": quoted_feedback}
                continue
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
            {"project_chat", "internal", "external"} if plan["scopeKind"] == "project" else {"user_chat"}
        ) != plan["complete"]:
            raise RevisionConflictError("Automatic memory evidence changed during extraction.")
        with self._lock:
            state = self._load()
            if state["revision"] != plan["baseRevision"]:
                raise RevisionConflictError("Automatic memory changed during extraction.")
            for record in staged["experiences"]:
                self.accepted_store.upsert_diagnostic_experience(plan["projectRoot"], record)
            for ref in staged["retired"]:
                self.accepted_store.retire_diagnostic_experience(plan["projectRoot"], ref)
            for memory_id, outcomes in plan["feedbackUpdates"].items():
                self.accepted_store.set_diagnostic_use_outcomes(plan["projectRoot"], memory_id, outcomes)
            saved = {"sources": staged["sources"]}
            if staged["investigations"]:
                saved["investigations"] = staged["investigations"]
            if plan["scopeKind"] == "user":
                saved.update({key: staged[key] for key in ("summary", "sourceIds") if key in staged})
            state["scopes"][plan["scopeKey"]] = saved
            state["revision"] += 1
            MemoryReviewStore._atomic_write(self.path, state)
        return {"changed": True, "revision": state["revision"], "summary": staged["summary"],
                "sourceCount": len(staged["sources"]) + len(staged["investigations"])}
