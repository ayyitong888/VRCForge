"""Model activation and tool admission for instruction-only Skills."""

ACTIVATION_SCHEMA = {
    "type": "object", "required": ["activate"],
    "properties": {"activate": {"type": "boolean", "const": True}},
    "additionalProperties": True,
}


def tool_block_reason(policy, tool: str) -> str:
    # Exiting the current scope is always possible and grants no authority.
    if not policy or tool == "vrcforge_exit_skill":
        return ""
    if tool in (policy.get("disallowedTools") or ()):
        return "skill_tool_disallowed"
    allowed = policy.get("allowedTools")
    if allowed and tool not in allowed:
        return "skill_tool_not_allowed"
    return ""
