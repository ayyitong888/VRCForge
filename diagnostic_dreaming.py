"""Project observed case relationships into source-free choices for method synthesis."""

from collections.abc import Mapping
import json
import re


PLAN_SCHEMA = "vrcforge.memory_dreaming_method_plan_request.v1"
REVIEW_SCHEMA = "vrcforge.memory_dreaming_method_review_request.v1"

_EFFECTS = ("read", "write", "session")
_STATUSES = ("succeeded", "failed", "was not executed")
_RELATIONS = {"same_property_changed", "same_property_unchanged", "same_property_returned"}
_PROPERTY_KINDS = {"blendshape", "material", "component"}
_METHOD_FIELDS = ("condition", "check", "distinguishingObservation")


def method_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def review_request(cases, proposal):
    return {"schema": REVIEW_SCHEMA, "tools": [], "phase": "review", "cases": cases, "proposal": proposal}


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
        if status in ("ok", "done", "executed", "committed", "completed", "success"):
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


def _case_projection(mechanism):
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
    return {"operations": operations, "relations": relations} if operations and relations else {}


def diagnostic_method_output(record):
    """Check bounded generic prose at the provider and accepted-memory boundaries."""
    from credential_redaction import redact_credential_text
    from memory_consolidation_sources import MAX_SOURCE_TEXT_CHARS, redact_memory_text

    if not isinstance(record, Mapping):
        return {}
    body = {k: value.strip() for k in _METHOD_FIELDS if isinstance(value := record.get(k), str)}
    if len(body) != len(_METHOD_FIELDS) or not all(body.values()):
        return {}
    text = "\n".join(body.values())
    # Reject concrete settings and path components. Domain names such as
    # Vector3 and a slash separating alternatives in prose are ordinary text.
    if len(text) > MAX_SOURCE_TEXT_CHARS or re.search(r"(?<![A-Za-z0-9])\d|\\|/(?=\S)", text):
        return {}
    if redact_memory_text(text, limit=None)[1]["total"] or redact_credential_text(text) != text:
        return {}
    return body


def method_cases(records):
    cases, refs = [], {}
    origins = set()
    for row in records:
        origin = row.get("originGroup")
        if not origin or origin in origins:
            continue
        mechanism = _case_projection(row.get("mechanism") or {})
        if not mechanism:
            continue
        origins.add(origin)
        label = f"case{len(cases) + 1}"
        refs[label] = {"experienceId": row["experienceId"], "revision": row["revision"]}
        cases.append({"case": label, **mechanism})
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
        mechanism = _case_projection(case)
        if not mechanism or case != {"case": label, **mechanism}:
            raise ValueError("Method cases must contain anonymous mechanism observations.")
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
        """Fit whole proposals together with the anonymous cases they actually cite."""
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
    for row in methods:
        if not isinstance(row, dict) or set(row) != {"cases", "condition", "check", "distinguishingObservation"}:
            raise ValueError("Invalid method proposal.")
        refs = row["cases"]
        if (not isinstance(refs, list) or not all(isinstance(r, str) and r in available for r in refs)
                or len(set(refs)) != len(refs) or len(refs) < 2 or tuple(sorted(refs)) in groups):
            raise ValueError("Invalid method source cases.")
        if not diagnostic_method_output(row):
            raise ValueError("Method must be a bounded, generic investigation strategy.")
        groups.add(tuple(sorted(refs)))
    return ValidatedMethods(cases, (method_json(row) for row in methods))
