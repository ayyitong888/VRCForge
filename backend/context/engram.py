"""Append a compact observed structure summary at a fresh history boundary."""
import json

from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX, native_runtime_observation
from backend import engram


def opening(project):
    if project and engram.active is not None and (summary := engram.active.overview(project)):
        text = NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps({"engram": summary}, ensure_ascii=False, separators=(",", ":"))
        # UTF-8 length conservatively bounds byte-level tokens including the envelope.
        while len(text.encode()) > 500 and summary["roots"]:
            summary["roots"].pop()
            text = NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps({"engram": summary}, ensure_ascii=False, separators=(",", ":"))
        return [native_runtime_observation(text)]
    return []
