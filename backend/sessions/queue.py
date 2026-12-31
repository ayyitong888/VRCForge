from __future__ import annotations

import copy
import json
import os
from atomic_file_replace import replace_with_retry
import secrets
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

AGENT_RELAY_INPUT_PREFIX = "agent-forward-"
AGENT_RELAY_REPLAY_INPUT_PREFIX = AGENT_RELAY_INPUT_PREFIX + "replay-"
MAX_CROSS_SESSION_WAKE_HOPS = 3


def cross_session_wake_chain(value: object, session_id: str) -> tuple[str, ...]:
    if (not isinstance(value, (list, tuple)) or not 2 <= len(value) <= MAX_CROSS_SESSION_WAKE_HOPS + 1
            or not all(isinstance(item, str) and item == item.strip() and 0 < len(item) <= 180 for item in value)
            or value[-1] != session_id or len(set(value)) != len(value)):
        return ()
    return tuple(value)


@dataclass(frozen=True)
class FollowupQueuePorts:
    path: Path
    lock: Any
    now: Callable[[], float] = time.time


class AgentRuntimeFollowupQueue:
    """Durable FIFO follow-up queue owned by one AgentGateway instance.

    The file inherits the private VRCForge user-data boundary and is written
    with user-only permissions where the platform supports them. Dashboard
    session authentication is enforced before this module is called. Pending
    input survives process restarts; terminal entries become compact idempotency
    tombstones instead of retaining user content indefinitely.
    """
    MAX_MESSAGE = 4000
    MAX_ATTACHMENTS = 16
    MAX_ATTACHMENT_BYTES = 16_384
    MAX_STORE_BYTES = 16 * 1024 * 1024
    LEASE_SECONDS = 300.0
    LIVE_STEER_STATES = {"steering", "steer_inflight", "steer_stopping"}

    def __init__(self, ports: FollowupQueuePorts) -> None:
        self._ports = ports
        self._entries: list[dict[str, Any]] = []
        self._sequence = 0
        self._load_error = False
        self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(self._ports.path.read_text(encoding="utf-8")) if self._ports.path.exists() else []
            if not isinstance(raw, list):
                raise ValueError("follow-up queue root must be a list")
            self._entries = [x for x in raw if isinstance(x, dict)]
            self._entries.sort(key=lambda item: int(item.get("sequence", 0)))
            for entry in self._entries:
                if self.is_targeted_relay(entry) and entry.get("status") not in {"acked", "cancelled"}:
                    self._make_terminal_tombstone(entry, "cancelled")
                elif entry.get("status") in self.LIVE_STEER_STATES:
                    # A restart has no original turn. Only inputs that never
                    # crossed its drain boundary are eligible for auto-delivery.
                    if entry["status"] != "steering":
                        entry["status"] = "paused"
                        entry["steerNeedsConfirmation"] = True
                    else:
                        entry["status"] = "pending"
                    entry.pop("steerTurnId", None)
        except (OSError, ValueError, TypeError):
            self._entries = []
            self._load_error = True
        self._sequence = max((int(x.get("sequence", 0)) for x in self._entries), default=0)

    def _persist(self) -> None:
        self._ports.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=self._ports.path.name + ".", dir=str(self._ports.path.parent))
        try:
            os.chmod(tmp, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self._entries, handle, ensure_ascii=False, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            replace_with_retry(tmp, self._ports.path)
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _safe(self, value: Any) -> Any:
        if isinstance(value, dict):
            blocked = {"apiKey", "api_key", "authorization", "token", "password", "secret", "dataUrl", "content"}
            return {str(k): "<redacted>" if str(k) in blocked else self._safe(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._safe(v) for v in value]
        return value

    def enqueue(self, *, session_id: str, client_turn_id: str, message: str,
                target_client_turn_id: str = "", attachments: list[dict[str, Any]] | None = None,
                envelope: dict[str, Any] | None = None, steer_turn_id: str = "") -> dict[str, Any]:
        session_id, client_turn_id = str(session_id or "").strip()[:180], str(client_turn_id or "").strip()[:180]
        message = str(message or "")
        if not (envelope or {}).get("crossSessionWakeChain"):
            message = message.strip()
        if not session_id or not client_turn_id or (not message.strip() and not attachments):
            return {"accepted": False, "mode": "followup", "reason": "invalid_request"}
        if self._load_error:
            return {"accepted": False, "mode": "followup", "reason": "durable_store_unavailable", "status": "backpressure"}
        if len(message) > self.MAX_MESSAGE:
            return {"accepted": False, "mode": "followup", "reason": "message_oversize"}
        safe_attachments = self._safe(copy.deepcopy(attachments or []))
        if not isinstance(safe_attachments, list) or len(safe_attachments) > self.MAX_ATTACHMENTS:
            return {"accepted": False, "mode": "followup", "reason": "attachments_oversize"}
        # Persist only bounded metadata/reference fields; never inline bytes or secrets.
        compact: list[dict[str, Any]] = []
        for item in safe_attachments:
            if not isinstance(item, dict):
                return {"accepted": False, "mode": "followup", "reason": "invalid_attachment"}
            ref = {k: item[k] for k in ("id", "attachmentId", "name", "type", "size", "payloadHash", "vaultRef",
                                         "vaultPayloadHash", "vaultKind", "payloadKind") if k in item}
            if len(json.dumps(ref, ensure_ascii=False)) > self.MAX_ATTACHMENT_BYTES:
                return {"accepted": False, "mode": "followup", "reason": "attachment_oversize"}
            compact.append(ref)
        with self._ports.lock:
            for old in self._entries:
                if old.get("sessionId") == session_id and old.get("clientTurnId") == client_turn_id:
                    if steer_turn_id:
                        same_content = old.get("message") == message and old.get("attachments", []) == compact
                        requested_chat_id = (envelope or {}).get("chatId")
                        runtime_session = (envelope or {}).get("runtimeSessionId")
                        same_owner = ((old.get("chatId") == requested_chat_id or
                                       (not old.get("chatId") and old.get("sessionId") == requested_chat_id))
                                      and old.get("runtimeSessionId") == runtime_session)
                        if (old.get("status") in self.LIVE_STEER_STATES
                                and old.get("steerTurnId") == steer_turn_id
                                and old.get("targetClientTurnId") == target_client_turn_id
                                and same_content and same_owner):
                            return {"accepted": True, "mode": "steer", "status": "accepted", "deduped": True,
                                    "queueId": old["queueId"], "sequence": old["sequence"]}
                        if (old.get("status") not in {"pending", "paused"} or not same_content or not same_owner
                                or old.get("targetClientTurnId") not in ("", target_client_turn_id)):
                            return {"accepted": False, "mode": "followup", "reason": "input_already_recorded"}
                        previous = copy.deepcopy(old)
                        old.update(status="steering", steerTurnId=steer_turn_id,
                                   targetClientTurnId=target_client_turn_id, chatId=requested_chat_id)
                        old.pop("steerNeedsConfirmation", None)
                        try:
                            self._persist()
                        except OSError:
                            old.clear()
                            old.update(previous)
                            return {"accepted": False, "mode": "followup", "reason": "durable_store_unavailable", "status": "backpressure"}
                        return {"accepted": True, "mode": "steer", "status": "accepted", "queueId": old["queueId"], "sequence": old["sequence"]}
                    return {"accepted": True, "mode": "followup", "status": old.get("status"), "deduped": True, "queueId": old["queueId"], "sequence": old["sequence"]}
            self._sequence += 1
            item = {"queueId": f"followup_{self._sequence:08d}", "sequence": self._sequence, "sessionId": session_id,
                    "targetClientTurnId": str(target_client_turn_id or "")[:240], "clientTurnId": client_turn_id,
                    "message": message, "attachments": compact, "status": "pending"}
            for k, v in (envelope or {}).items():
                if k not in {"message", "attachments", "sessionId", "clientTurnId", "status", "steerTurnId"} and v not in (None, ""):
                    item[k] = self._safe(v)
            if steer_turn_id:
                item.update(status="steering", steerTurnId=steer_turn_id)
            projected_bytes = len(json.dumps([*self._entries, item], ensure_ascii=False, sort_keys=True).encode("utf-8"))
            if projected_bytes > self.MAX_STORE_BYTES:
                self._sequence -= 1
                return {
                    "accepted": False,
                    "mode": "followup",
                    "reason": "durable_store_capacity",
                    "status": "backpressure",
                }
            self._entries.append(item)
            try: self._persist()
            except OSError:
                self._entries.pop()
                self._sequence -= 1
                return {"accepted": False, "mode": "followup", "reason": "durable_store_unavailable", "status": "backpressure"}
            return {"accepted": True, "mode": "followup", "status": item["status"], "reason": "queued_followup", "queueId": item["queueId"], "sequence": item["sequence"]}

    def transition_steers(self, *, session_id: str, turn_id: str, client_turn_id: str,
                          draining: set[str] | None = None, consumed: set[str] | None = None,
                          stopped: bool = False, stopping: bool = False, only_consumed: bool = False) -> list[dict[str, Any]]:
        """Move exact turn-owned records before use or at terminal handoff."""
        consumed = consumed or set()
        with self._ports.lock:
            entries = [entry for entry in self._entries
                       if entry.get("status") in self.LIVE_STEER_STATES
                       and entry.get("runtimeSessionId") == session_id
                       and entry.get("steerTurnId") == turn_id
                       and entry.get("targetClientTurnId") == client_turn_id
                       and (not only_consumed or entry["clientTurnId"] in consumed)
                       and (not stopping or entry["status"] == "steering")
                       and (draining is None or entry["clientTurnId"] in draining)]
            if not entries:
                return []
            previous = copy.deepcopy(entries)
            for entry in entries:
                if draining is not None:
                    entry["status"] = "steer_inflight"
                elif stopping:
                    entry["status"] = "steer_stopping"
                elif entry["clientTurnId"] in consumed:
                    self._make_terminal_tombstone(entry, "acked")
                elif self.is_targeted_relay(entry):
                    # The attributed note is already saved in the transcript.
                    # Its attempt to join this turn must never outlive the turn.
                    self._make_terminal_tombstone(entry, "cancelled")
                else:
                    if stopped or entry["status"] != "steering":
                        entry.update(status="paused", steerNeedsConfirmation=True)
                    else:
                        entry["status"] = "pending"
                    entry.pop("steerTurnId", None)
            try:
                self._persist()
            except OSError:
                for entry, prior in zip(entries, previous):
                    entry.clear()
                    entry.update(prior)
                raise
            return copy.deepcopy(entries)

    def list(self, *, session_id: str = "", include_terminal: bool = True) -> list[dict[str, Any]]:
        with self._ports.lock:
            return copy.deepcopy([x for x in self._entries if (not session_id or x.get("sessionId") == session_id) and (include_terminal or x.get("status") not in {"acked", "cancelled"})])

    def cancelled_ids(self, lane: str) -> set[str]:
        with self._ports.lock:
            return {row["clientTurnId"] for row in self._entries
                    if row.get("sessionId") == lane and row.get("status") == "cancelled" and row.get("clientTurnId")}

    @staticmethod
    def _matches_dispatch(row: dict[str, Any], request: Mapping[str, Any]) -> bool:
        if any(row.get(key) and row[key] != request.get(key)
               for key in ("runtimeSessionId", "chatId", "clientTurnId")):
            return False
        if row["clientTurnId"].startswith(AGENT_RELAY_INPUT_PREFIX):
            return True  # Relay bodies are bound to the original transcript separately.
        refs = row.get("attachments") or []
        supplied = request.get("attachments") or []
        if refs and (len(refs) != len(supplied) or any(
            not isinstance(actual, dict) or any(actual.get(key) != value for key, value in ref.items())
            or (ref.get("payloadKind") == "text" and not isinstance(actual.get("text"), str))
            or (ref.get("payloadKind") == "data_url" and not actual.get("dataUrl"))
            for ref, actual in zip(refs, supplied)
        )):
            return False
        # Desktop appends a display summary to requests with attachments, including
        # historical references. Never accept a replacement for the queued text.
        original = row["message"]
        message = str(request.get("message") or "").strip()
        return message == original or bool(supplied and (not original or message.startswith(original + "\n\n")))

    def claim(self, *, session_id: str, owner_id: str, limit: int = 8, queue_id: str = "",
              expected_input: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        _ = limit  # retained for wire compatibility; a session lane claims one item at a time
        now = self._ports.now()
        with self._ports.lock:
            lane = [x for x in self._entries if x.get("sessionId") == session_id and x.get("status") not in {"acked", "cancelled"}]
            if not lane:
                return []
            head = lane[0]
            if head.get("status") in self.LIVE_STEER_STATES:
                return []
            if head.get("status") == "paused" and not queue_id:
                return []
            if queue_id and head.get("queueId") != queue_id:
                return []
            if expected_input is not None and not self._matches_dispatch(head, expected_input):
                return []
            if head.get("status") == "claimed" and float(head.get("leaseUntil", 0)) > now:
                return []
            # A session is a serialized lane. Claim exactly its oldest item;
            # worker concurrency exists across sessions, never within one.
            chosen = [head]
            previous = copy.deepcopy(head)
            if expected_input and expected_input.get("runtimeSessionId"):
                head.setdefault("runtimeSessionId", expected_input["runtimeSessionId"])
            for x in chosen:
                x.update(status="claimed", claimToken=secrets.token_urlsafe(18), claimOwner=str(owner_id)[:180], leaseUntil=now + self.LEASE_SECONDS)
            try:
                self._persist()
            except OSError:
                head.clear()
                head.update(previous)
                raise
            return copy.deepcopy(chosen)

    def _transition(self, queue_id: str, session_id: str, token: str, status: str) -> bool:
        with self._ports.lock:
            for x in self._entries:
                if x.get("queueId") == queue_id and x.get("sessionId") == session_id and x.get("status") == "claimed" and secrets.compare_digest(str(x.get("claimToken", "")), token):
                    previous = copy.deepcopy(x)
                    self._make_terminal_tombstone(x, status)
                    try:
                        self._persist()
                    except OSError:
                        x.clear()
                        x.update(previous)
                        raise
                    return True
            return False

    def release(self, *, queue_id: str, session_id: str, claim_token: str, keep_pending: bool = False) -> bool:
        """Release a lease and retain input for automatic or explicit retry."""
        with self._ports.lock:
            for item in self._entries:
                if (item.get("queueId") == queue_id and item.get("sessionId") == session_id
                        and item.get("status") == "claimed"
                        and secrets.compare_digest(str(item.get("claimToken", "")), claim_token)):
                    previous = copy.deepcopy(item)
                    item["status"] = "pending" if keep_pending else "paused"
                    for field in ("claimToken", "claimOwner", "leaseUntil"):
                        item.pop(field, None)
                    try:
                        self._persist()
                    except OSError:
                        item.clear()
                        item.update(previous)
                        raise
                    return True
            return False

    def ack(self, *, queue_id: str, session_id: str, claim_token: str) -> bool:
        return self._transition(queue_id, session_id, claim_token, "acked")

    @staticmethod
    def is_targeted_relay(item: dict[str, Any]) -> bool:
        return bool(item.get("targetClientTurnId")) and str(item.get("clientTurnId") or "").startswith(
            AGENT_RELAY_INPUT_PREFIX,
        )

    def cancel(self, *, queue_id: str, session_id: str, claim_token: str = "") -> bool:
        with self._ports.lock:
            for x in self._entries:
                if x.get("queueId") == queue_id and x.get("sessionId") == session_id and (x.get("status") in {"pending", "paused"} or (x.get("status") == "claimed" and claim_token and secrets.compare_digest(str(x.get("claimToken", "")), claim_token))):
                    previous = copy.deepcopy(x)
                    self._make_terminal_tombstone(x, "cancelled")
                    try:
                        self._persist()
                    except OSError:
                        x.clear()
                        x.update(previous)
                        raise
                    return True
            return False

    @staticmethod
    def _make_terminal_tombstone(item: dict[str, Any], status: str) -> None:
        retained = {
            key: item.get(key)
            for key in ("queueId", "sequence", "sessionId", "clientTurnId")
        }
        item.clear()
        item.update(retained, status=status)
