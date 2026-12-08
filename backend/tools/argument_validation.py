"""Validate tool arguments against their JSON Schema and report field-level issues."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from functools import lru_cache


def _validate_schema_type(validator, declared_type, value, schema):
    from jsonschema import Draft202012Validator, ValidationError

    # Preserve fail-closed handling for malformed registered union types.
    if isinstance(declared_type, list) and (
        not declared_type
        or any(not isinstance(item, str) for item in declared_type)
        or len(set(declared_type)) != len(declared_type)
    ):
        yield ValidationError("Invalid schema type", validator="invalid_schema_type")
        return
    types = [declared_type] if isinstance(declared_type, str) else declared_type
    if not isinstance(types, list) or any(
        item not in {"string", "boolean", "integer", "number", "object", "array", "null"}
        for item in types
    ):
        yield ValidationError("Invalid schema type", validator="invalid_schema_type")
        return
    yield from Draft202012Validator.VALIDATORS["type"](validator, declared_type, value, schema)


def _finite_number(_checker, value):
    from jsonschema import Draft202012Validator

    return Draft202012Validator.TYPE_CHECKER.is_type(value, "number") and (
        not isinstance(value, float) or math.isfinite(value)
    )


@lru_cache(maxsize=1)
def _validator_factory():
    from jsonschema import Draft202012Validator, validators
    from referencing import Registry

    validator_cls = validators.extend(
        Draft202012Validator,
        {"type": _validate_schema_type},
        type_checker=Draft202012Validator.TYPE_CHECKER.redefine_many({
            "number": _finite_number,
            "object": lambda checker, value: isinstance(value, Mapping),
        }),
    )
    return validator_cls, Registry


_SCHEMA_CODES = {
    "type": "wrong_type", "required": "missing_required", "additionalProperties": "unknown_property",
    "oneOf": "branch_mismatch", "anyOf": "branch_mismatch", "minLength": "min_length",
    "maxLength": "max_length", "minItems": "min_items", "maxItems": "max_items",
}


def _schema_issue(error):
    from difflib import get_close_matches
    from jsonschema.exceptions import best_match
    # JSON Schema choice errors contain the errors from all attempted branches.
    # Prefer the closest branch unless the failing constraint supplies explicit guidance.
    hint = error.schema.get("x-validation-hint") if error.validator in {"oneOf", "anyOf", "not"} else None
    if error.context and not hint:
        error = best_match([error])
        hint = error.schema.get("x-validation-hint") if error.validator in {"oneOf", "anyOf", "not"} else None
    path = "".join(
        f"[{part}]" if isinstance(part, int) else f".{part}"
        for part in error.absolute_path
    ).lstrip(".")
    keyword = error.validator or "schema"
    code = _SCHEMA_CODES.get(keyword, keyword)
    expected = error.validator_value

    if hint:
        yield {"path": path or "$", "code": code, "expected": hint}
        return
    if keyword in {"required", "additionalProperties"} and isinstance(error.instance, Mapping):
        if keyword == "required":
            fields = [name for name in expected if name not in error.instance]
            guidance = "present"
        else:
            properties = error.schema.get("properties", {})
            patterns = error.schema.get("patternProperties", {})
            fields = [
                name for name in error.instance if name not in properties
                and not any(re.search(pattern, name) for pattern in patterns)
            ]
            guidance = "declared property"
        for field in fields:
            issue = {"path": f"{path}.{field}" if path else field, "code": code, "expected": guidance}
            if keyword == "additionalProperties":
                issue["allowedFields"] = sorted(properties)
                issue["suggestedFields"] = get_close_matches(field, sorted(properties), n=3, cutoff=0.6)
            yield issue
        return

    if keyword == "enum":
        yield {"path": path or "$", "code": code, "expected": json.dumps(expected, ensure_ascii=False), "allowedValues": expected}
        return
    if keyword == "type":
        candidates = [error.schema[key] for key in ("const", "default", "minimum") if key in error.schema]
        candidates.extend(error.schema.get("enum", []))
        if expected == "array":
            candidates.append([error.instance])
        candidates.extend(("value", 0, 1, False, [], {}, None))
        validator = tool_argument_validator(error.schema)
        issue = {"path": path or "$", "code": code, "expected": " | ".join(expected) if isinstance(expected, list) else str(expected)}
        for candidate in candidates:
            if validator.is_valid(candidate):
                issue["example"] = candidate
                break
        yield issue
        return
    if keyword in {"oneOf", "anyOf", "not", "uniqueItems", "invalid_schema_type"}:
        expected = {
            "oneOf": "exactly one declared branch",
            "anyOf": "at least one declared branch",
            "not": "remove the disallowed field combination",
            "uniqueItems": "remove duplicate entries",
            "invalid_schema_type": "non-empty unique JSON Schema types",
        }[keyword]
    elif not isinstance(expected, (str, int, float, bool)) and expected is not None:
        expected = "match the registered constraint"
    yield {"path": path or "$", "code": code, "expected": str(expected)}


def tool_argument_validator(schema):
    validator_cls, registry_cls = _validator_factory()
    return validator_cls(schema, registry=registry_cls())


def tool_argument_issues(validator, arguments: object) -> list[dict[str, object]]:
    issues: list[dict[str, object]] = []
    for error in validator.iter_errors(arguments):
        for issue in _schema_issue(error):
            if issue not in issues:
                issues.append(issue)
    return issues
