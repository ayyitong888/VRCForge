"""Session-local projection of tool media. No media bytes enter the history store."""
from collections.abc import Mapping
from copy import deepcopy

from native_request_composition import copy_native_request


class ToolMediaHistory:
    """In-memory provider inputs for one session and project, outside the text transcript."""

    def __init__(self, binding):
        self.binding = binding
        self.rows = ()
        self.seen = set()
        self.delivered_sheets = set()

    def compact(self):
        self.rows = ()
        # The loop still supplies old calls. Only a new call may resend their sheets.
        self.delivered_sheets.clear()

    def pending(self, steps, start):
        fresh, keys = [], set()
        for index, step in enumerate(steps):
            if not isinstance(step, Mapping):
                continue
            result = step.get("result")
            if not isinstance(result, Mapping) or not any(
                result.get(k) for k in ("content", "preview", "captures", "frames", "historicalFrame", "mcpMedia")
            ):
                continue
            # A resumed action may carry its original observation again.
            call = step.get("toolCallId")
            key = (step.get("turnId"), call) if call else (start, index)
            if key not in self.seen:
                fresh.append(step)
            keys.add(key)
        return fresh, keys

    def project(self, request):
        if not self.rows:
            return request
        messages = request["messages"]
        projected = []
        offset = 0
        for anchor, message in self.rows:
            projected.extend(messages[offset:anchor])
            projected.append(deepcopy(message))
            offset = anchor
        projected.extend(messages[offset:])
        return copy_native_request(request, {"messages": projected})

    def remember(self, raw, sent, keys):
        # Capture the final budgeted representation, using coordinates from
        # before provider-specific history projection and tool quoting.
        if keys.issubset(self.seen):
            return
        self.seen.update(keys)
        count = len(self.rows)
        positions = [i for i, row in enumerate(raw) if row.get("runtimeToolMedia")][count:]
        media = [row for row in sent if row.get("runtimeToolMedia")][count:]
        self.rows += tuple((pos - index, deepcopy(message)) for index, (pos, message)
                           in enumerate(zip(positions, media, strict=True), count))
