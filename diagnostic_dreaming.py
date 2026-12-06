"""Project observed case relationships into source-free choices for method synthesis."""

from collections.abc import Mapping
import json
import re


PLAN_SCHEMA = "vrcforge.memory_dreaming_method_plan_request.v1"
REVIEW_SCHEMA = "vrcforge.memory_dreaming_method_review_request.v1"

_OUTCOMES = {(effect, status): f"The {effect} operation {status}."
             for effect in ("read", "write", "session") for status in ("succeeded", "failed", "was not executed")}
_READBACK = {f"{field}={str(value).lower()}" for field in ("readbackVerified", "persistedReadback")
             for value in (True, False)}
_COMPARISON = {"same_property_changed": "The same property had different values on successive observations.",
               "same_property_unchanged": "The same property retained its value on successive observations."}
_COMPARE = "Compare successive readbacks of the same property."
_VERIFY = "Check the write receipt against its readback."
_FIELDS = {"condition": {*_OUTCOMES.values(), *_READBACK}, "check": {_COMPARE, _VERIFY},
           "distinguishingObservation": set(_COMPARISON.values())}


def method_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def review_request(cases, proposal):
    return {"schema": REVIEW_SCHEMA, "tools": [], "phase": "review", "cases": cases, "proposal": proposal}


def single_proposal_size(cases):
    """Leave space for one whole proposal, even one citing all selected cases."""
    longest = {field: max((v for case in cases for v in case[field]), key=len) for field in _FIELDS}
    longest["cases"] = [case["case"] for case in cases]
    return len(method_json(review_request(cases, [longest])))


def _measurements(row, owner=(None, None, None)):
    if isinstance(row, list):
        for child in row:
            yield from _measurements(child, owner)
    elif isinstance(row, Mapping):
        if row.get("verified") is False or row.get("preview") is True:
            return
        owner = (row.get("avatarPath") or owner[0],
                 row.get("componentGlobalObjectId") or row.get("rendererPath") or row.get("gameObjectPath") or owner[1],
                 row.get("propertyName") or row.get("blendshapeName") or row.get("blendShapeName") or row.get("name") or owner[2])
        if all(isinstance(part, str) and part for part in owner[1:]) and isinstance(owner[0], (str, type(None))):
            for key in ("actualWeight", "currentWeight", "actualValue", "currentValue"):
                if type(row.get(key)) in (float, int, str, bool):
                    yield owner, row[key]
                    break
        # Measurements in requested arguments, previews and expected-value trees
        # are not readbacks. Traverse the producer's observed collections only.
        for key in ("readback", "verifiedChanges", "applied", "renderers", "blendshapes"):
            child = row.get(key)
            if isinstance(child, (list, Mapping)):
                yield from _measurements(child, owner)


def diagnostic_mechanism(receipts):
    """No case text, identifiers or settings leave this first projection."""
    operations, relations, previous = [], [], {}
    for receipt in receipts:
        if not isinstance(receipt, Mapping):
            continue
        effect, status = receipt.get("effect"), receipt.get("status")
        if effect not in ("read", "write", "session"):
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
                for owner, value in current.items():
                    if owner in previous:
                        relation = "same_property_changed" if value != previous[owner] else "same_property_unchanged"
                        if relation not in relations:
                            relations.append(relation)
                previous.update(current)
        operations.append(operation)
    return {"operations": operations, "relations": relations} if operations else {}


def _fragments(mechanism):
    """Render only the operations and comparisons the producer can attest."""
    facts, checks = set(), set()
    for operation in mechanism.get("operations", ()):
        if fact := _OUTCOMES.get((operation.get("effect"), operation.get("status"))):
            facts.add(fact)
        for field in ("readbackVerified", "persistedReadback"):
            if type(operation.get(field)) is bool:
                facts.add(f"{field}={str(operation[field]).lower()}")
                checks.add(_VERIFY)
    differences = {_COMPARISON[r] for r in mechanism.get("relations", ()) if r in _COMPARISON}
    if differences:
        checks.add(_COMPARE)
    return {"condition": sorted(facts), "check": sorted(checks), "distinguishingObservation": sorted(differences)}


def diagnostic_method_output(record):
    """Validate generic wording even when replaying a previously stored method."""
    if not isinstance(record, Mapping):
        return {}
    for field, choices in _FIELDS.items():
        if not isinstance(record.get(field), str) or record[field] not in choices:
            return {}
    return {key: record[key] for key in _FIELDS}


def method_cases(records):
    cases, refs = [], {}
    origins = set()
    for row in records:
        origin = row.get("originGroup")
        if not origin or origin in origins:
            continue
        fragments = _fragments(row.get("mechanism") or {})
        if not all(fragments.values()):
            continue
        origins.add(origin)
        ref = {"experienceId": row["experienceId"], "revision": row["revision"]}
        label = f"case{len(cases) + 1}"
        refs[label] = ref
        cases.append({"case": label, **fragments})
    return cases, refs


def validate_method_cases(cases):
    if not isinstance(cases, list) or len(cases) < 2:
        raise ValueError("Method synthesis requires distinct cases.")
    available = {}
    for c in cases:
        if not isinstance(c, dict) or set(c) != {"case", "condition", "check", "distinguishingObservation"}:
            raise ValueError("Invalid method case.")
        label = c["case"]
        if not isinstance(label, str) or not re.fullmatch(r"case[1-9][0-9]*", label) or label in available:
            raise ValueError("Invalid case reference.")
        fields = {k: c[k] for k in c if k != "case"}
        if any(not isinstance(v, list) or not v for v in fields.values()):
            raise ValueError("Missing method evidence.")
        if any(not isinstance(value, str) or value not in _FIELDS[k] for k, values in fields.items() for value in values):
            raise ValueError("Unrecognized method fragment.")
        available[label] = fields
    return available


class ValidatedMethods(list):
    """Keep the ordinary JSON result shape and reuse the checked bytes for review and commit."""

    def __init__(self, cases, serialized):
        self.serialized = tuple(serialized)
        self.cases = cases
        super().__init__(self.rows())

    def rows(self):
        return [json.loads(row) for row in self.serialized]

    def bounded(self, cap):
        selected = []
        size = len(method_json(review_request(self.cases, [])))
        for row in self.serialized:
            cost = len(row) + bool(selected)
            if size + cost <= cap:
                selected.append(row)
                size += cost
        return ValidatedMethods(self.cases, selected)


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
        for field in ("condition", "check", "distinguishingObservation"):
            if not all(row[field] in available[r][field] for r in refs):
                raise ValueError("Method fragment is unsupported by the cited cases.")
        groups.add(tuple(sorted(refs)))
    return ValidatedMethods(cases, (method_json(row) for row in methods))
