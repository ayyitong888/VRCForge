"""Project scoped experience into method synthesis without exposing storage identifiers."""

from collections.abc import Mapping
import json
import re


PLAN_SCHEMA = "vrcforge.memory_dreaming_method_plan_request.v1"
REVIEW_SCHEMA = "vrcforge.memory_dreaming_method_review_request.v1"

_EFFECTS = ("read", "write", "session")
_STATUSES = ("succeeded", "failed", "was not executed")
_COMPLETED_OPERATIONS = ("ok", "done", "executed", "committed", "completed", "success")
_RELATIONS = {"same_property_changed", "same_property_unchanged", "same_property_returned"}
_PROPERTY_KINDS = {"blendshape", "material", "component"}
_METHOD_FIELDS = ("condition", "check", "distinguishingObservation")


def method_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def review_request(cases, proposal):
    return {"schema": REVIEW_SCHEMA, "tools": [], "phase": "review", "cases": cases, "proposal": proposal}


def diagnostic_record_version(record):
    revision = record["revision"]
    if use_revision := record.get("useRevision"):
        return f"{revision}/{use_revision}"
    return revision


def _measurements(row, owner=(None, None, None), container=""):
    if isinstance(row, list):
        for child in row:
            yield from _measurements(child, owner, container)
    elif isinstance(row, Mapping):
        if row.get("verified") is False or row.get("preview") is True:
            return
        target = (row.get("materialAssetPath") or row.get("componentGlobalObjectId")
                  or row.get("rendererPath") or row.get("gameObjectPath") or owner[1])
        prop = (row.get("propertyPath") or row.get("propertyName") or row.get("blendshapeName")
                or row.get("blendShapeName") or row.get("name") or owner[2])
        owner = (row.get("avatarPath") or owner[0], target, prop)
        if isinstance(owner[0], (str, type(None))) and all(isinstance(part, str) and part for part in owner[1:]):
            for key in ("actualWeight", "currentWeight", "actualValue", "currentValue", "propertyValue", "value"):
                if key == "value" and container != "properties":
                    continue
                if key in row and isinstance(row[key], (int, float, str, list, Mapping)):
                    kind = ("blendshape" if key.endswith("Weight") else
                            "material" if container == "properties" or row.get("materialAssetPath") else "component")
                    yield (kind, owner), row[key]
                    break
        for key in ("readback", "verifiedChanges", "applied", "renderers", "blendshapes", "materials", "properties"):
            child = row.get(key)
            if isinstance(child, (list, Mapping)):
                yield from _measurements(child, owner, key)


def diagnostic_mechanism(receipts):
    """No case text, identifiers or settings leave this first projection."""
    operations, relations, history = [], [], {}
    for receipt in receipts:
        if not isinstance(receipt, Mapping):
            continue
        effect, status = receipt.get("effect"), receipt.get("status")
        if effect not in _EFFECTS:
            continue
        observation = receipt.get("observation")
        if isinstance(observation, Mapping) and observation.get("ok") is False:
            status = "failed"
        elif effect == "write" and isinstance(observation, Mapping) and observation.get("preview") is True:
            continue
        if status in _COMPLETED_OPERATIONS:
            status = "succeeded"
        elif status in ("failed", "error"):
            status = "failed"
        elif status in ("blocked", "not_executed", "denied"):
            status = "was not executed"
        else:
            continue
        operation = {"effect": effect, "status": status}
        if isinstance(observation, Mapping):
            for key in ("persistedReadback", "readbackVerified"):
                if type(observation.get(key)) is bool:
                    operation[key] = observation[key]
            if status == "succeeded":
                current = dict(_measurements(observation))
                if current:
                    operation["properties"] = sorted({kind for kind, _ in current})
                for owner, value in current.items():
                    readings = history.setdefault(owner, [])
                    if readings:
                        changed = value != readings[-1]
                        relation = "same_property_changed" if changed else "same_property_unchanged"
                        if relation not in relations:
                            relations.append(relation)
                        if changed and value in readings and "same_property_returned" not in relations:
                            relations.append("same_property_returned")
                    readings.append(value)
        operations.append(operation)
    return {"operations": operations, "relations": relations} if operations else {}


def _mechanism_projection(mechanism):
    # Only locally observed categories enter the provider. Never forward arbitrary
    # keys or strings from a stored case, including older mechanism records.
    if not isinstance(mechanism, Mapping) or not all(isinstance(mechanism.get(k), list) for k in ("operations", "relations")):
        return {}
    operations = []
    for operation in mechanism["operations"]:
        if not isinstance(operation, Mapping) or operation.get("effect") not in _EFFECTS or operation.get("status") not in _STATUSES:
            continue
        fact = {"effect": operation["effect"], "status": operation["status"]}
        for field in ("readbackVerified", "persistedReadback"):
            if type(operation.get(field)) is bool:
                fact[field] = operation[field]
        if isinstance(kinds := operation.get("properties"), list):
            fact["properties"] = sorted(kind for kind in _PROPERTY_KINDS if kind in kinds)
        if not operations or operations[-1] != fact:
            operations.append(fact)
    relations = [r for r in mechanism["relations"] if isinstance(r, str) and r in _RELATIONS]
    return {"operations": operations, "relations": relations} if operations else {}


def _case_projection(record):
    from memory_consolidation_sources import redact_memory_text

    def prose(source, fields):
        return {key: redact_memory_text(value, limit=None)[0] for key in fields
                if isinstance(value := source.get(key), str) and value}

    evidence = record.get("caseEvidence") or {}
    case = prose(record, ("appliesWhen", "usefulCheck", "observation", "resolution"))
    case.update(prose(evidence, ("desired", "issue", "observed", "currentQuestion", "next", "userIntent")))
    if remaining := evidence.get("remaining"):
        case["remaining"] = [redact_memory_text(value, limit=None)[0] for value in remaining if isinstance(value, str)]
    attempts = []
    for attempt in evidence.get("attempts", ()):
        entry = prose(attempt, ("tool", "change", "expected", "disposition", "effect", "status"))
        observed = attempt.get("observed") or {}
        if effect := prose(observed, ("effectReport",)):
            entry.update(effect)
        if observed.get("unavailable"):
            entry["observationUnavailable"] = True
        if observed.get("failure"):
            entry["failed"] = True
        if entry:
            attempts.append(entry)
    for attempt in evidence.get("unavailableAttempts", ()):
        if entry := prose(attempt, ("change", "expected", "disposition", "effect")):
            attempts.append({**entry, "receiptUnavailable": True})
    if attempts:
        case["attempts"] = attempts
    feedback = [prose(row, ("question", "answer", "resolution")) for row in evidence.get("feedback", ())]
    if feedback := [row for row in feedback if row]:
        case["feedback"] = feedback
    uses = [*evidence.get("useOutcomes", ()), *record.get("useOutcomes", ())]
    for use in uses:
        report = prose(use, ("outcome", "note", "actionStatus", "observationStatus", "attribution"))
        if use.get("reportKnown") is False:
            report.pop("outcome", None)
            report["reportKnown"] = False
        if report and report not in case.get("useOutcomes", ()):
            case.setdefault("useOutcomes", []).append(report)
    if mechanism := _mechanism_projection(record.get("mechanism")):
        case.update(mechanism)
    return case


def _bounded_method_case(case, cap):
    if cap is None or len(method_json(case)) <= cap:
        return case
    bounded = {"case": case["case"]}
    fields = [key for key in ("appliesWhen", "observation", "usefulCheck", "resolution", "issue", "next") if case.get(key)]
    history = [key for key in ("useOutcomes", "attempts", "feedback") if case.get(key)]
    budget = cap // 2 if history else cap
    available = budget - len(method_json({**bounded, **dict.fromkeys(fields, "")}))
    if available > 0:
        limit = available // max(1, len(fields))
        for key in fields:
            excerpt = case[key][:limit]
            if len(method_json({**bounded, key: excerpt})) <= budget:
                bounded[key] = excerpt
    for key in history:
        row = case[key][-1]
        row_cap = (cap - budget) // len(history)
        if len(method_json({key: [row]})) <= row_cap:
            excerpt = row
        elif key == "useOutcomes" and ("outcome" in row or "reportKnown" in row):
            # Preserve the reported outcome even when the full explanation and statuses do not fit.
            excerpt = {field: row[field] for field in ("outcome", "reportKnown") if field in row}
            if row.get("note"):
                note_room = row_cap - len(method_json({key: [{**excerpt, "note": ""}]}))
                if note_room > 0:
                    with_note = {**excerpt, "note": row["note"][:note_room]}
                    if len(method_json({key: [with_note]})) <= row_cap:
                        excerpt = with_note
        else:
            base = {field: "" if isinstance(value, str) else value for field, value in row.items()}
            text_room = row_cap - len(method_json({key: [base]}))
            if text_room <= 0 and key == "attempts":
                row = {field: row[field] for field in ("change", "disposition", "observationUnavailable", "receiptUnavailable")
                       if field in row}
                base = {field: "" if isinstance(value, str) else value for field, value in row.items()}
                text_room = cap - len(method_json({**bounded, key: [base]}))
            if text_room <= 0:
                continue
            limit = text_room // max(1, sum(isinstance(value, str) for value in row.values()))
            excerpt = {field: value[:limit] if isinstance(value, str) else value for field, value in row.items()}
        if len(method_json({**bounded, key: [excerpt]})) <= cap:
            bounded[key] = [excerpt]
    for key in ("attempts", "feedback", "useOutcomes", "currentQuestion", "desired", "observed",
                "userIntent", "remaining", "operations", "relations"):
        value = case.get(key)
        if isinstance(value, list):
            if key in bounded:
                value = value[:-1]
            for row in reversed(value):
                retained = bounded.get(key, ())
                candidate = [row, *retained]
                if len(method_json({**bounded, key: candidate})) <= cap:
                    bounded[key] = candidate
        elif value and len(method_json({**bounded, key: value})) <= cap:
            bounded[key] = value
    return bounded


def diagnostic_method_output(record):
    """Normalize method prose using the existing memory redaction and text budget."""
    from memory_consolidation_sources import MAX_SOURCE_TEXT_CHARS, redact_memory_text

    if not isinstance(record, Mapping):
        return {}
    body = {k: redact_memory_text(value, limit=MAX_SOURCE_TEXT_CHARS)[0]
            for k in _METHOD_FIELDS if isinstance(value := record.get(k), str)}
    if len(body) != len(_METHOD_FIELDS) or not all(body.values()):
        return {}
    return body


def eligible_method_source(record):
    """A model's resolution label alone cannot establish a successful investigation."""
    evidence = record.get("caseEvidence") or {}
    if record.get("resolution") != "resolved" or any(evidence.get(key) for key in (
        "remaining", "unavailableActionRefs", "unavailableAttempts", "excerpted",
    )):
        return False
    attempts = evidence.get("attempts") or []
    if any(row.get("status") not in _COMPLETED_OPERATIONS
           or ((record.get("producer") == "internal" or "runStatus" in row) and row.get("runStatus") != "completed")
           or row.get("observed", {}).get("failure") or row.get("observed", {}).get("unavailable")
           for row in attempts):
        return False
    decision = next((row["resolution"] for row in reversed(evidence.get("feedback", []))
                     if row.get("resolution")), None)
    if decision:
        return decision == "pass"
    return bool(attempts and attempts[-1].get("observed", {}).get("values"))


def method_cases(records, *, case_char_cap=None):
    cases, refs = [], {}
    origins = set()
    for row in records:
        origin = row.get("originGroup")
        if not origin or origin in origins or not eligible_method_source(row):
            continue
        label = f"case{len(cases) + 1}"
        case = _bounded_method_case({"case": label, **_case_projection(row)}, case_char_cap)
        origins.add(origin)
        refs[label] = {key: row[key] for key in ("experienceId", "revision", "useRevision") if key in row}
        cases.append(case)
    return cases, refs


def validate_method_cases(cases):
    if not isinstance(cases, list) or len(cases) < 2:
        raise ValueError("Method synthesis requires distinct cases.")
    available = set()
    for case in cases:
        if not isinstance(case, Mapping):
            raise ValueError("Invalid method case.")
        label = case.get("case")
        if not isinstance(label, str) or not re.fullmatch(r"case[1-9][0-9]*", label) or label in available:
            raise ValueError("Invalid method case reference.")
        available.add(label)
    return available


class ValidatedMethods(list):
    """Keep the ordinary JSON result shape and reuse the checked bytes for review and commit."""

    def __init__(self, cases, serialized):
        self.serialized = tuple(serialized)
        self.cases = cases
        super().__init__(self.rows())

    def rows(self):
        return [json.loads(row) for row in self.serialized]

    def review(self, cap):
        """Fit whole proposals together with the cases they actually cite."""
        selected, cited = [], set()
        for row, serialized in zip(self.rows(), self.serialized):
            candidate = cited.union(row["cases"])
            cases = [case for case in self.cases if case["case"] in candidate]
            proposal = ValidatedMethods(cases, [*selected, serialized])
            if len(method_json(review_request(cases, proposal))) <= cap:
                selected.append(serialized)
                cited = candidate
        cases = [case for case in self.cases if not cited or case["case"] in cited]
        if self.serialized and not selected:
            raise ValueError("No complete method proposal and its cited observations fit the review input budget.")
        return review_request(cases, ValidatedMethods(cases, selected))


def validated_methods(cases, methods, available=None):
    if isinstance(methods, ValidatedMethods) and methods.cases is cases:
        return methods
    if available is None:
        available = validate_method_cases(cases)
    if not isinstance(methods, list):
        raise ValueError("Expected a methods array.")
    groups = set()
    normalized = []
    for row in methods:
        if not isinstance(row, dict) or set(row) != {"cases", "condition", "check", "distinguishingObservation"}:
            raise ValueError("Invalid method proposal.")
        refs = row["cases"]
        if (not isinstance(refs, list) or not all(isinstance(r, str) and r in available for r in refs)
                or len(set(refs)) != len(refs) or len(refs) < 2 or tuple(sorted(refs)) in groups):
            raise ValueError("Invalid method source cases.")
        if body := diagnostic_method_output(row):
            normalized.append({"cases": refs, **body})
        groups.add(tuple(sorted(refs)))
    return ValidatedMethods(cases, (method_json(row) for row in normalized))
