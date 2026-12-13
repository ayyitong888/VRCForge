"""Provider retry decisions, progress events and interruptible backoff."""
from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

from backend.agent import failures


def wait_for_provider_retry(
    delay: float, *, cancel_requested: Callable[..., bool],
    session_id: str, turn_id: str, client_turn_id: str,
) -> bool:
    deadline = time.monotonic() + max(0.0, min(float(delay), 5.0))
    while time.monotonic() < deadline:
        if cancel_requested(session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id):
            return False
        time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
    return not cancel_requested(session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id)


@dataclass
class ProviderRetries:
    attempts: int
    notify: Callable[[dict[str, object]], None] | None
    wait: Callable[[float], bool] | None
    decision: str = ""
    empty_retried: bool = False

    def _publish(self, event: dict[str, object]) -> None:
        if self.notify is not None:
            try:
                self.notify(event)
            except Exception:
                pass

    def retry_reason(
        self, error: Exception, *, queued: bool, cancelled: Callable[[], bool] | None,
    ) -> str:
        reason = failures.provider_retry_reason(error)
        if reason == "empty_response" and self.empty_retried:
            return ""
        exhausted = failures.provider_no_more_retry(error) or self.attempts >= 5
        if not reason:
            return ""
        if exhausted:
            self.decision = "NO_MORE_RETRY"
            self._publish({"attempt": min(self.attempts, 5), "max": 5, "reason": reason, "terminal": self.decision})
            return ""
        if queued or (cancelled is not None and cancelled()):
            return ""
        return reason

    def backoff(self, error: Exception, reason: str) -> None:
        self.attempts += 1
        if reason == "empty_response":
            self.empty_retried = True
        event = {"attempt": self.attempts, "max": 5, "reason": reason}
        details = failures.planner_provider_error_details(error)
        if isinstance(details.get("statusCode"), int):
            event["statusCode"] = details["statusCode"]
        self._publish(event)
        delay = failures.provider_retry_delay(error, self.attempts)
        if self.wait is None:
            time.sleep(delay)
        elif not self.wait(delay):
            self.decision = "CANCELLED"
            raise RuntimeError("Provider retry cancelled by user.") from error
