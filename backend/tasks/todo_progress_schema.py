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
