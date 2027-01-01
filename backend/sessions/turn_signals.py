"""Cancellation and interjection signals for one runtime turn generation."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import threading
from typing import Any


@dataclass(slots=True)
class RuntimeTurnControl:
    turn_id: str
    # Only transitions of these in-memory flags share this lock. Never acquire
    # another lock or perform I/O while it is held.
    lock: Any = field(default_factory=threading.Lock, repr=False)
    active: bool = True
    waiting: threading.Event | None = None
    cancel_reason: str = ""
    reason_consumed: bool = False
    steer_pending: bool = False
    write_admitted: bool = False
    observed_write: tuple[str, str] | None = None
    write_settlement: threading.Event | None = None

    def stop(self, reason: str) -> tuple[bool, bool] | None:
        with self.lock:
            if self.cancel_reason:
                return False, self.write_admitted
            if not self.active and self.waiting is None:
                return None
            self.cancel_reason = reason
            if self.waiting is not None:
                self.waiting.set()
            return True, self.write_admitted

    def close(self) -> None:
        with self.lock:
            self.active = False
            self.waiting = None
            self.steer_pending = False


@dataclass(frozen=True, slots=True, repr=False)
class RuntimeTurnSignals:
    """Read flags for the generation that started this request."""
    session_id: str
    turn_id: str
    client_turn_id: str
    _control: RuntimeTurnControl | None
    _targets: dict[tuple[str, str, str], str]

    def observe_core_job(self, owner: tuple[str, str] | None) -> None:
        control = self._control
        if control:
            with control.lock:
                if control.active and not control.cancel_reason:
                    control.write_admitted = True
                    control.observed_write = owner

    @property
    def observed_write_owner(self):
        return self._control.observed_write if self._control else None

    def cancelled(self) -> bool:
        session_id = str(self.session_id or "").strip()
        turn_id = str(self.turn_id or "").strip()
        client_turn_id = str(self.client_turn_id or "").strip()
        if not (session_id or turn_id or client_turn_id):
            return False
        if self._control is not None:
            return bool(self._control.cancel_reason)
        return any(self.matches(target, session_id=session_id, turn_id=turn_id,
                                client_turn_id=client_turn_id) for target in self._targets.copy())

    def steer_pending(self) -> bool:
        control = self._control
        return bool(control and control.active and not control.cancel_reason and control.steer_pending)

    @staticmethod
    def matches(
        target: tuple[str, str, str],
        *,
        session_id: str,
        turn_id: str,
        client_turn_id: str,
    ) -> bool:
        target_session, target_turn, target_client = target
        provided = sum(bool(item) for item in (session_id, turn_id, client_turn_id))
        if not provided:
            return False
        # A session-only marker intentionally applies to every later turn in
        # that session, including a full identity supplied when the turn begins.
        if target_session and not target_turn and not target_client:
            return bool(session_id and target_session == session_id)
        # A session-only query must not accidentally match a turn-specific
        # target; it means "stop the whole session" only when such a marker was
        # explicitly created.
        if provided == 1 and session_id:
            return False
        shared_identity = any(
            query and stored and query == stored
            for query, stored in (
                (session_id, target_session),
                (turn_id, target_turn),
                (client_turn_id, target_client),
            )
        )
        if not shared_identity:
            return False
        return (
            (not session_id or not target_session or target_session == session_id)
            and (not turn_id or not target_turn or target_turn == turn_id)
            and (not client_turn_id or not target_client or target_client == client_turn_id)
        )


@dataclass(frozen=True, slots=True, repr=False)
class ProviderRequestScope:
    context: Mapping[str, str]
    signals: RuntimeTurnSignals
    _stream_context: threading.local

    def current_index(self) -> int | None:
        identity = tuple(self.context.get(key) or "" for key in ("sessionId", "turnId", "clientTurnId"))
        if getattr(self._stream_context, "request_identity", None) == identity:
            return self._stream_context.request_index
        return None

    def next_index(self) -> int | None:
        """Allocate each physical ordinal on the turn thread, independently of usage."""
        identity = tuple(self.context.get(key) or "" for key in ("sessionId", "turnId", "clientTurnId"))
        if not all(identity):
            return None
        if getattr(self._stream_context, "request_identity", None) != identity:
            self._stream_context.request_identity = identity
            self._stream_context.request_index = 0
        self._stream_context.request_index += 1
        return self._stream_context.request_index
