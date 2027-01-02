"""Model activation and tool admission for instruction-only Skills."""

from collections.abc import Mapping

ACTIVATION_SCHEMA = {
    "type": "object", "required": ["activate"],
    "properties": {"activate": {"type": "boolean", "const": True}},
    "additionalProperties": True,
}

ACTIVATE_SKILL_SCHEMA = {
    "type": "object", "required": ["name"], "additionalProperties": False,
    "properties": {
        "name": {"type": "string", "minLength": 1},
        "arguments": {"type": "object", "additionalProperties": True},
    },
}


def _tool_names(items):
    return list(dict.fromkeys(name for item in items or () if (name := str(item or "").strip()[:160])))


def bounded_skill_policy(value):
    """Retain each guard across approval/resume and derive admission from its owners."""
    if not isinstance(value, Mapping):
        return {}
    name = str(value.get("name") or "").strip()[:160]
    mode = str(value.get("permissionMode") or "").strip()[:64]
    recommended = _tool_names(value.get("recommendedTools") or value.get("allowedTools"))
    guards = {}
    # An older task snapshot contains its single guard at the top level.
    for entry in value.get("activeGuards", (value,)):
        owner = str(entry.get("name") or "").strip()[:160]
        permission = str(entry.get("permissionMode") or "").strip()[:64]
        denied = _tool_names(entry.get("disallowedTools"))
        if permission == "read_only" or denied:
            guards[owner] = {"name": owner, "permissionMode": permission, "disallowedTools": denied}
    active = list(guards.values())
    if active:
        name = active[-1]["name"]
        mode = "read_only" if any(g["permissionMode"] == "read_only" for g in active) else active[-1]["permissionMode"]
    if not (name or recommended or mode or active):
        return {}
    return {
        "name": name, "allowedTools": [], "recommendedTools": recommended,
        "permissionMode": mode, "activeGuards": active,
        "disallowedTools": list(dict.fromkeys(tool for g in active for tool in g["disallowedTools"])),
    }


def tool_block_reason(policy, tool, *, is_write: bool | None = None) -> str:
    # Exiting the current scope is always possible and grants no authority.
    if not policy:
        return ""
    name = str(getattr(tool, "runtime_name", "") or getattr(tool, "name", "") or tool)
    if name == "vrcforge_exit_skill":
        return ""
    if name in (policy.get("disallowedTools") or ()):
        return "skill_tool_disallowed"
    if policy.get("permissionMode") == "read_only":
        write = getattr(tool, "write", is_write)
        effect = getattr(tool, "effective_effect", None)
        if effect is not None:
            write = str(getattr(effect, "value", effect)) == "write"
        if write is None:
            return "skill_read_only_tool_status_unknown"
        if write:
            return "skill_read_only"
    return ""
