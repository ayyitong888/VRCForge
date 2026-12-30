"""Shared output policy for model calls, independent of any SDK or transport."""

RESPONSE_MODES = frozenset({"planner", "probe", "summary", "memory"})

DEFAULT_LLM_SYSTEM_INSTRUCTION = (
    "You are a VRChat blendshape planning assistant. Reply with JSON only and no Markdown."
)


def model_request_phase(purpose: str, *, native: bool, review: bool) -> str:
    """Attribute work by its caller, independently of any transport deadline."""
    if review:
        return "approval_review"
    if native:
        return "native"
    return "compaction" if purpose == "summary" else purpose


def system_instruction(purpose: str, configured: str) -> str:
    """Keep caller instructions, including the phase-specific memory schemas."""
    if instruction := str(configured or "").strip():
        return instruction
    if purpose == "planner":
        return DEFAULT_LLM_SYSTEM_INSTRUCTION
    if purpose == "memory":
        return "Return only the requested memory JSON object. Do not call tools."
    return ""


def requires_json_object(purpose: str) -> bool:
    """Chat Completions can also return unwrapped prose for handoffs."""
    return purpose in {"planner", "memory"}
