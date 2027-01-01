"""Public TODO check selectors and citations for user-directed scope changes."""

COMPLETION_CHECKS = {
    "type": "array", "maxItems": 16,
    "description": "All selectors or independent milestones must match. Omit to keep, [] to remove all.",
    "items": {
        "type": "object", "additionalProperties": False,
        "properties": {
            "userQuote": {"type": "string", "minLength": 1, "maxLength": 600,
                          "description": "Only for user requirements. Quote the exact user input or linked requirement. Omit for your own checks."},
            "tool": {"type": "string", "minLength": 1, "description": "Exact runtime tool name."},
            "arguments": {"type": "object", "description": "Expected call arguments, matched by exact values for the fields provided."},
            "result": {"type": "object", "description": "Expected receipt fields. For fxClipDrivers use a full ordered array or {contains: <driver fields>} across all pages."},
            "subtaskId": {"type": "string", "pattern": r"\S", "description": "Stable within this TODO, including after reordering."},
            "target": {"type": "string", "pattern": r"\S"},
            "capability": {"type": "string", "pattern": r"\S"},
        },
        "anyOf": [
            {"required": ["tool"], "anyOf": [{"required": ["arguments"]}, {"required": ["result"]}],
             "not": {"anyOf": [{"required": [key]} for key in ("subtaskId", "target", "capability")]}},
            {"required": ["subtaskId", "target", "capability"],
             "not": {"anyOf": [{"required": [key]} for key in ("tool", "arguments", "result")]}},
        ],
    },
}

SCOPE_CHANGES = {
    "type": "array",
    "description": "For each withdrawn or revised user check, cite the latest user instruction verbatim. "
                   "Use old zero-based checkIndex and, for revisions, new replacementIndex on that TODO. "
                   "To withdraw a visual review, use its pending questionId instead of a check index. "
                   "Include the original progressId for list replacement.",
    "items": {
        "type": "object", "additionalProperties": False, "required": ["quote"],
        "oneOf": [{"required": ["checkIndex"]}, {"required": ["questionId"]}],
        "properties": {
            "progressId": {"type": "string", "minLength": 1},
            "questionId": {"type": "string", "minLength": 1},
            "checkIndex": {"type": "integer", "minimum": 0},
            "quote": {"type": "string", "minLength": 1, "maxLength": 600},
            "replacementIndex": {"type": "integer", "minimum": 0},
        },
    },
}

TODO_LINKS = {
    "type": "array", "uniqueItems": True,
    "description": "Relationships from this item to other TODOs in this list. Use belongs_to for a child, depends_on for "
                   "a prerequisite and related_to for context. No status changes propagate. Omit to retain, [] to clear.",
    "items": {
        "type": "object", "required": ["progressId", "relation"], "additionalProperties": False,
        "properties": {
            "progressId": {"type": "string", "minLength": 1},
            "relation": {"type": "string", "enum": ["belongs_to", "depends_on", "related_to"]},
        },
    },
}

USER_DECISION = {
    "acceptanceQuote": {
        "type": ["string", "null"], "minLength": 1, "maxLength": 606,
        "description": "Full verbatim user answer, optionally prefixed by 'user: '. Null removes this item's attribution "
                       "without changing the conversation. A quote never completes a TODO or verifies technical checks.",
    },
    "acceptanceInputId": {
        "type": "string", "minLength": 1,
        "description": "Source input or answered question ID for this quote. Defaults to the latest user input.",
    },
    "acceptanceScope": {
        "type": "string", "minLength": 1, "maxLength": 300,
        "description": "Your interpretation of exactly what the quoted choice or acceptance covers.",
    },
}
