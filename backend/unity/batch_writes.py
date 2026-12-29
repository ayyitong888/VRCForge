"""Compile validated writes into one Core plan without changing reference ownership."""
from inspect import Parameter, signature
from pathlib import Path

from backend.unity.transaction_contract import NAME, OPERATIONS, SCHEMA


class BatchWriteError(ValueError):
    def __init__(self, step_id, field, message):
        self.step_id = step_id
        self.field = field
        super().__init__(f"{step_id}.{field}: {message}")


# Scene-only writers must not acquire an implicit save. Other writers need
# additional identities, scope checks or side effects that Core cannot project.
def material(materialPath, shaderName, colors=None, textures=None, floats=None):
    # Core verifies the exact shader type before mutation. Vector, Range and Int
    # require an explicit typed transaction, never a guessed shader property.
    groups = (("Color", colors), ("Texture", textures), ("Float", floats))
    values = {kind: data for kind, data in groups if data is not None}
    return {"path": materialPath, "shader": shaderName.strip(), **({"values": values} if values else {})}


_LIMIT = SCHEMA["properties"]["steps"]["maxItems"]


def write_owners(steps):
    """Core step ID -> call_batch step ID, for a successfully compiled group."""
    return {row["id"]: step["id"] for step in steps
            for row in (step["arguments"]["steps"] if step["tool"] == NAME else (step,))}


def _value(value, prior, local, key, field):
    if isinstance(value, list):
        return [_value(v, prior, local, key, f"{field}[{i}]") for i, v in enumerate(value)]
    if not isinstance(value, dict):
        return value
    if "$from" in value:
        source, pointer = value["$from"], value.get("pointer")
        if (set(value) != {"$from", "pointer"} or not isinstance(source, str) or source not in prior
                or not isinstance(pointer, str) or not pointer.startswith("/") or not pointer[1:].isidentifier()):
            raise BatchWriteError(key, field, "Expected one named output of an earlier flat write.")
        # The authoritative Core preview checks existence and assignability.
        return {"$ref": source + "." + pointer[1:]}
    if "$ref" in value:
        ref = value["$ref"]
        if (len(value) != 1 or not isinstance(ref, str) or ref.partition(".")[0] not in local
                or not ref.partition(".")[2].isidentifier()):
            raise BatchWriteError(key, field, "A native reference must name an earlier output in this transaction.")
        return {"$ref": ref}
    return {k: _value(v, prior, local, key, f"{field}.{k}") for k, v in value.items()}


def _explicit(key, args, prior):
    extra = next((k for k in args if k != "steps"), None)
    if extra is not None:
        raise BatchWriteError(key, f"arguments.{extra}", "Not part of the transaction contract.")
    steps = args.get("steps")
    if not isinstance(steps, list) or not steps:
        raise BatchWriteError(key, "arguments.steps", "Expected a nonempty transaction.")
    local = set()
    for index, row in enumerate(steps):
        path = f"arguments.steps[{index}]"
        if not isinstance(row, dict) or set(row) != {"op", "id", "args"} or not isinstance(row["args"], dict):
            raise BatchWriteError(key, path, "Expected id, op and args.")
        if not isinstance(row["op"], str) or row["op"] not in OPERATIONS:
            raise BatchWriteError(key, path + ".op", "Unsupported Core operation.")
        yield {**row, "args": _value(row["args"], prior, local, key, path + ".args")}, path + ".id"
        local.add(row["id"])


def _flat(key, tool, args):
    if tool != OPERATIONS["material"][0]:
        raise BatchWriteError(key, "tool", "This writer cannot preserve its scope and effects in a transaction.")
    parameters = signature(material).parameters
    for name in args:
        if name not in parameters:
            raise BatchWriteError(key, f"arguments.{name}", "No lossless Core projection for this field.")
    for name, parameter in parameters.items():
        if name not in args and parameter.default is Parameter.empty:
            raise BatchWriteError(key, f"arguments.{name}", "Required to preserve exact transaction scope.")
    # A material writer consumes literal asset paths and values, never object handles.
    values = _value(args, (), (), key, "arguments")
    yield {"id": key, "op": "material", "args": material(**values)}, "id"


def compile_writes(steps, project_root):
    """Return one apply payload or reject before any request, preview or write."""
    if not isinstance(steps, list) or not steps:
        raise BatchWriteError("steps", "steps", "Expected a nonempty write group.")
    root = str(project_root or "")
    outer, inner, flat, plan = set(), set(), set(), []
    for index, step in enumerate(steps):
        key = step.get("id") if isinstance(step, dict) else None
        if not isinstance(key, str) or not key.strip() or key in outer:
            raise BatchWriteError(key if isinstance(key, str) and key else f"steps[{index}]", "id",
                                  "A unique, nonempty batch step ID is required.")
        outer.add(key)
        if not isinstance(step.get("arguments"), dict):
            raise BatchWriteError(key, "arguments", "Expected a validated writer argument object.")
        args = dict(step["arguments"])
        project = args.pop("projectPath", root)
        if not Path(root).is_absolute() or not isinstance(project, str) or Path(project) != Path(root):
            raise BatchWriteError(key, "arguments.projectPath", "All writes require the same bound project.")
        tool = step.get("tool")
        rows = _explicit(key, args, flat) if tool == NAME else _flat(key, tool, args)
        for row, field in rows:
            name = row["id"]
            if not isinstance(name, str) or not name.strip() or "." in name or name in inner:
                raise BatchWriteError(key, field, "A unique, nonempty Core step ID without a dot is required.")
            if len(plan) >= _LIMIT:
                raise BatchWriteError(key, field, f"One atomic transaction supports at most {_LIMIT} writes.")
            inner.add(name)
            plan.append(row)
        if tool != NAME:
            flat.add(key)
    return {"projectPath": root, "steps": plan}
