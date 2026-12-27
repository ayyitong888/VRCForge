"""Request-local projection of explicitly visible provider parts."""
from typing import Any
from threading import Lock
from time import monotonic

from credential_redaction import redact_persistence_text


def request_progress(context, stream_phase, request_index, ordinary_request, events):
    def publish_request_progress(*, starting: bool = False, activity: bool = False, reasoning=None) -> None:
        if not context.get("clientTurnId"):
            return
        payload: dict[str, Any] = {**context, "phase": stream_phase}
        if request_index is not None:
            payload["providerRequestIndex"] = request_index
        if reasoning:
            payload["reasoningDelta"] = reasoning
        if activity:
            payload["activity"] = True
        try:
            if starting and ordinary_request:
                payload["providerRequestStarted"] = True
                events.publish(payload)
            else:
                events.delta(payload)
        except Exception:
            # Presentation must not affect the provider request.
            pass
    return publish_request_progress


class ReasoningStream:
    LIMIT = 16384

    def __init__(self, publish, append, request_index):
        self.publish = publish
        self.append = append
        self.request_index = request_index
        self.items = {}
        self.lock = Lock()
        self.closed = False

    def part(self, dispatch, key, value, delta):
        if not self.append or self.closed:
            return
        index, position, kind = key
        regime = "summary" if kind == "summary" else "raw"
        item_id = f"{dispatch}:{index}:{position}:{regime}"
        with self.lock:
            if self.closed:
                return
            item = self.items.setdefault(item_id, dict(itemId=item_id, regime=regime, start=monotonic(), text=""))
            previous = item["text"]
            if not delta:
                if not value.startswith(previous):
                    return
                value = value[len(previous):]
            piece = value[:self.LIMIT - len(previous)]
            if not piece:
                return
            item["text"] += piece
            self.publish(activity=True, reasoning=dict(itemId=item_id, regime=regime, delta=piece,
                                                      **({"done": True} if "end" in item else {})))

    def opaque(self, dispatch):
        with self.lock:
            if self.append and not self.closed:
                self.publish(activity=True, reasoning=dict(itemId=f"{dispatch}:opaque", regime="opaque"))

    def body(self):
        with self.lock:
            for item in self.items.values():
                if "end" not in item:
                    item["end"] = monotonic()
                    self.publish(activity=True, reasoning=dict(itemId=item["itemId"], regime=item["regime"], done=True))

    def settle(self, cancelled):
        with self.lock:
            if self.closed:
                return
            self.closed = True
        self.body()
        for item in self.items.values():
            if item["text"].strip():
                self.append("reasoning", status="cancelled" if cancelled else "completed", call_trace={
                    "itemId": item["itemId"], "regime": item["regime"],
                    "summary": redact_persistence_text(item["text"])[:self.LIMIT],
                    "providerRequestIndex": self.request_index,
                    "durationMs": round(1000 * (item["end"] - item["start"])),
                })


def merge_chat_reasoning(receipt, message):
    """Keep provider fields in native history, including opaque detail fragments."""
    for field in ("reasoning_content", "reasoning", "thinking"):
        text = message.get(field) if isinstance(message, dict) else getattr(message, field, None)
        if isinstance(text, str):
            receipt[field] = receipt.get(field, "") + text
    details = message.get("reasoning_details") if isinstance(message, dict) else getattr(message, "reasoning_details", None)
    for pos, block in enumerate(details or []):
        raw = block if isinstance(block, dict) else block.model_dump(exclude_none=True)
        blocks = receipt.setdefault("reasoning_details", [])
        index = raw.get("index")
        target = next((b for i, b in enumerate(blocks) if b.get("type") == raw.get("type")
                       and (b.get("index", i) == (index if isinstance(index, int) else pos))), None)
        if target is None:
            blocks.append(dict(raw))
        else:
            for k, v in raw.items():
                if k in ("text", "summary", "data", "signature") and isinstance(v, str):
                    v = (target.get(k) or "") + v
                target[k] = v
