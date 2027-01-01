"""Question tool contracts and shared guidance for decisions, user actions and reviews."""

QUESTION_TECHNICAL_DELEGATION_INSTRUCTION = (
    "Try an applicable authorized method before asking about a technical issue. Use supported tools and consult the relevant "
    "documentation when needed. When the user says 'figure it out' (such as '你想办法'), that delegates similar technical "
    "decisions in the current task. Apply that direction on follow-up and handoff. Ask only for a new permission, missing "
    "input, or preference that only the user can provide. Use the existing approval flow for actions that need approval. "
)

ASK_USER_USAGE_INSTRUCTION = (
    "Use ask_user for a missing fact, preference, or decision only the user can supply and that changes the next step. Answers do not authorize writes, certify manual actions or complete TODOs. "
    "Before asking, check the user's instructions and current evidence, and use the relevant tools to resolve factual uncertainty. "
    + QUESTION_TECHNICAL_DELEGATION_INSTRUCTION +
    "If the user gives you a criterion, apply it yourself. For example, capture and inspect current screenshots to identify clipping "
    "before asking which outfit needs adjustment. Continue once the evidence resolves the choice. "
    "Ask only about what remains unresolved and requires the user's input, and keep doing independent work when possible. "
    "If some work is independent, set blocking=false and take the next independent action as soon as the question is posted. "
    "Wait for the answer before doing anything that depends on it. Use blocking=true when the answer is required for further progress. "
    "Example: ask which color they prefer while checking the existing material setup. Apply the chosen texture after they reply. "
)
CALL_USER_USAGE_INSTRUCTION = (
    "Use call_user as an exceptional human handoff for a specific action or judgment the user must perform. "
    "Example: ask the user to inspect the screenshot and confirm whether the fitted outfit is acceptable. "
    "First inspect current evidence and relevant supported tools, "
    "and identify the specific capability or permission gap requiring a human action or judgment. "
    + QUESTION_TECHNICAL_DELEGATION_INSTRUCTION +
    "A failed tool call alone does not establish this gap. Do not use call_user for routine technical checks, "
    "untested UI guesses, progress acknowledgments, or work the agent can complete. "
    "Before requesting clicks, confirm the requested control and action exist; do not invent UI instructions. "
    "Consolidate the same unresolved issue into one pending request rather than repeatedly interrupting. "
    "At the requested review point or final delivery, show the actual result in Unity or a current screenshot. Do not request acceptance for routine intermediate adjustments. "
    "Continue dependent work when the user accepts. If a position needs adjustment, use vrcforge_select_scene_object to select the exact movable object in Unity, then hand it to the user. "
    "Pause edits to that target while the user adjusts it. On handback, read the current transform and bindings, preserve the user adjustment, and finish the remaining approved work and review. "
    "For manual actions only, use the response to establish what the user actually did. Approval alone cannot establish execution. Fill completedWork with the work actually finished, "
    "userAction with what the user must do, and afterUserAction with what you will do when they respond. "
    "For a decision or visual review that permits independent work, set blocking=false and continue that work unless the user asked you to wait. "
    "Existing approval and checkpoint requirements remain authoritative. "
)
QUESTION_CONFIRMATION_INSTRUCTION = (
    "If a tool already created a pending confirmation, reuse the existing confirmation card. "
    "A skippedQuestions receipt in host runtime context means the user skipped that question. Leave work that depends on its answer unresolved, continue independent work, and ask again only if the user reopens it or new facts require a distinct decision. "
    "Use the browser confirmation flow for age checks, cookie choices, or account authorization, and the dedicated approval flow for supervised Unity writes. "
)
QUESTION_LANGUAGE_INSTRUCTION = (
    "For both ask_user and call_user, write the heading, question and choices in the user's language, using everyday language. "
    "Start with what you found and why the user's help is needed. Ask for one concrete decision or action. "
    "Say what accepting or declining would do in this situation. Name the website or object and the specific change, permission, or data involved. "
    "For a manual action, use short numbered steps: where to click, what to change, important limits, and how to report the result. "
    "Keep exact visible names needed to find an object, component or button; explain unavoidable technical terms beside them. "
    "Leave API names, internal IDs, diagnostic details and the agent's verification plan out of the question. "
    "Use short, specific choices such as 'Use the green texture' and 'Keep the current texture' instead of a bare 'Yes' or 'No'. Include an unsure choice when relevant. "
    "For visual_checkpoint, ask one short question about the pictures. Omit the handoff summary. Use explicit pass and fail resolutions. "
    "A reply closes the question. Interpret acceptance within the user's stated scope. Preserve technical limitations. Use visual_feedback to update issues independently of TODOs. "
)

VISUAL_FEEDBACK_INPUT_SCHEMA = {
    "type": "object", "required": ["questionId"], "additionalProperties": False,
    "properties": {
        "questionId": {"type": "string", "minLength": 1, "description": "The answered visual checkpoint to inspect or update."},
        "status": {"type": "string", "enum": ["open", "partial", "resolved"],
                   "description": "Omit to read. Reopen with open. The decision affects only this feedback."},
        "summary": {"type": "string", "minLength": 1, "maxLength": 2000,
                    "description": "For updates explain what the evidence covers, including any accepted limitations."},
        "remaining": {"type": "string", "minLength": 1, "maxLength": 2000,
                      "description": "For partial, specify only the outstanding part."},
        "evidenceQuestionIds": {"type": "array", "items": {"type": "string"}, "uniqueItems": True,
                                "description": "Related answered reviews of this target. Cite without changing them."},
    },
}
