"""World module public arguments and fixed Core command names."""

READS = {
    "vrcforge_inspect_udonsharp": "Inspect a scriptPath or behaviourId, loaded bindings and serialized variables.",
    "vrcforge_get_udonsharp_diagnostics": "Read the latest Udon and C# pass for scriptPath across domain reload.",
}
WRITES = {
    "vrcforge_write_udonsharp_source": "Create or update one runtime UdonSharp script. Supply scriptGuid for updates. Use write_and_compile to await SDK compilation.",
    "vrcforge_compile_udonsharp": "Compile all SDK programs when automatic compilation has not completed.",
    "vrcforge_ensure_udonsharp_program": "Find or create the program asset for a script GUID.",
    "vrcforge_bind_udonsharp": "Bind one program to objectId. Specify create or rebind with an exact behaviourId.",
    "vrcforge_set_udonsharp_variable": "Set variables:[{variable,declaredType,value,index?}] or one serialized variable on behaviourId. Use {globalObjectId: ...} for references.",
}
PREVIEWS = {"vrcforge_preview_" + name.removeprefix("vrcforge_"): name for name in WRITES}
CORE = {name: name.replace("vrcforge_", "vrc_", 1) for name in (*READS, *WRITES)}
FIELDS = {
    "vrcforge_write_udonsharp_source": ("scriptPath", "operation", "source", "scriptGuid?"),
    "vrcforge_compile_udonsharp": ("scriptPath", "scriptGuid"),
    "vrcforge_ensure_udonsharp_program": ("scriptPath", "scriptGuid"),
    "vrcforge_bind_udonsharp": ("scriptPath", "scriptGuid", "programGuid", "objectId", "operation", "behaviourId?"),
    "vrcforge_set_udonsharp_variable": ("behaviourId", "variable", "declaredType", "value", "index?"),
}
SCHEMAS = {
    name: {
        "type": "object", "additionalProperties": False,
        "required": [key for key in fields if not key.endswith("?")],
        "properties": {
            "projectPath": {"type": "string"},
            **{key.rstrip("?"): (
                {} if key == "value" else {"type": "integer", "minimum": 0} if key == "index?"
                else {"type": "string", "enum": ["create", "update" if "source" in name else "rebind"]}
                if key == "operation" else {"type": "string", "minLength": 1}
            ) for key in fields},
        },
    } for name, fields in FIELDS.items()
}

_source = SCHEMAS["vrcforge_write_udonsharp_source"]
_source["properties"]["operation"]["enum"].append("write_and_compile")
_variable = SCHEMAS["vrcforge_set_udonsharp_variable"]
_fields = {key: _variable["properties"][key] for key in ("variable", "declaredType", "value", "index")}
_variable.update(required=["behaviourId"], oneOf=[
    {"required": ["variable", "declaredType", "value"], "not": {"required": ["variables"]}},
    {"required": ["variables"], "not": {"anyOf": [{"required": [key]} for key in _fields]}},
])
_variable["properties"]["variables"] = {
    "type": "array", "minItems": 1, "items": {"type": "object", "additionalProperties": False,
    "required": ["variable", "declaredType", "value"], "properties": _fields},
}
