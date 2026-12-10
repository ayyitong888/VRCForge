"""Shared planner and question-tool guidance for delegated technical decisions."""

QUESTION_TECHNICAL_DELEGATION_INSTRUCTION = (
    "Try an applicable authorized method before asking about a technical issue. Use supported tools and consult the relevant "
    "documentation when needed. When the user says 'figure it out' (such as '你想办法'), that delegates similar technical "
    "decisions in the current task. Apply that direction on follow-up and handoff. Ask only for a new permission, missing "
    "input, or preference that only the user can provide. Use the existing approval flow for actions that need approval. "
)
