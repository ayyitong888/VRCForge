"""Join the current Goal invocation to its durable run and Question records."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from backend.common.values import ensure_dict, parse_iso_datetime


_RESPONSE_FIELDS = ("agentMode", "exposureLayer", "planMode", "model", "memoryUsage",
                    "resumedApprovalId", "consumedSteerInputIds")


def run_identity(params, delivery_id, *, read_only=None):
    fields = {"goalDeliveryId": delivery_id}
    if delivery_id and params.get("_backgroundGoalRun"):
        fields["goalAttempt"] = params.get("_goalAttempt")
        fields["goalRunRevision"] = params.get("_goalRunRevision")
        if read_only is not None:
            fields["goalReadOnly"] = read_only
    return fields


def terminal_fields(params, payload, turn_status):
    fields = run_identity(params, payload.get("goalDeliveryId", ""))
    if fields.get("goalRunRevision"):
        # Retain only response fields not already owned by chatTurnFields or the ledger.
        fields["goalResponseFields"] = {
            **{key: payload[key] for key in _RESPONSE_FIELDS if key in payload},
            "turnStatus": turn_status(payload["plan"]),
        }
    return fields


def _time(row, key):
    return parse_iso_datetime(str(row.get(key) or ""))


def _unmarked_window(delivery, events):
    """Older runtime rows lack an attempt. Only a single bounded dispatch can identify it."""
    if not delivery.get("sessionId") or delivery.get("phase") != "deliver":
        return None
    claim = running = provider = deliver = None
    for row in events:
        if row.get("deliveryId") != delivery["deliveryId"] or row.get("goalId") != delivery["goalId"]:
            continue
        if row.get("event") == "goal_delivery_claimed":
            claim = row
            running = provider = deliver = None
        elif row.get("event") == "goal_delivery_running":
            if running:
                claim = None
            running = row
        elif row.get("event") == "goal_delivery_phase_recorded" and row.get("phase") == "provider_call":
            provider = _time(row, "phaseStartedAt")
        elif row.get("event") == "goal_delivery_phase_recorded" and row.get("phase") == "deliver":
            deliver = _time(row, "phaseStartedAt")
    if (not claim or not running or not provider or not deliver
            or claim.get("attempt") != delivery["attempt"]
            or running.get("startedAt") != delivery.get("startedAt")
            or running.get("clientTurnId") != delivery["clientTurnId"]
            or claim.get("runnerInstanceId") != running.get("runnerInstanceId")):
        return None
    claimed, began = _time(claim, "claimedAt"), _time(running, "startedAt")
    if claimed and began and claimed <= began <= provider < deliver:
        return provider, deliver
    return None


@dataclass(frozen=True, slots=True)
class GoalRecoveryPorts:
    run_events: Callable[..., Iterable[dict[str, Any]]]
    read_turn: Callable[..., dict[str, Any]]
    questions: Callable[[str, str], tuple[dict[str, Any], ...]]


@dataclass(frozen=True, slots=True)
class RecoveredRun:
    response: dict[str, Any] | None = None
    completed_at: datetime | None = None
    retryable: bool = False


@dataclass(frozen=True, slots=True)
class GoalRecovery:
    ports: GoalRecoveryPorts
    normalize_path: Callable[[str], str]
    persistence_dict: Callable[[dict[str, Any]], dict[str, Any]]
    redact: Callable[[Any], Any]

    def _scope_matches(self, delivery, row):
        session = delivery.get("sessionId") or delivery.get("runtimeSessionId")
        if session and session != row.get("sessionId"):
            return False
        project = delivery.get("projectRoot")
        return not project or self.normalize_path(project) == self.normalize_path(str(row.get("projectRoot") or ""))

    def current_question(self, delivery):
        # Goal-owned questions have no runtimeTaskSeed. Bound their creation
        # to this invocation, including continuations that reuse the attempt.
        started = _time(delivery, "startedAt")
        if not started:
            return None
        candidates = [
            q for q in self.ports.questions(delivery["deliveryId"], "")
            if q.get("goalDeliveryId") == delivery["deliveryId"] and q.get("questionId")
            and q.get("questionId") != delivery.get("questionId")
            and q.get("status") in {"pending", "answered"} and q.get("blocking") is not False
            and (created := _time(q, "createdAt")) and created >= started
            and self._scope_matches(delivery, q)
        ]
        return candidates[0] if len(candidates) == 1 else None

    def resolve_linked(self, delivery, resolve):
        if (delivery.get("status") not in {"blocked", "parked"} or delivery.get("blockedKind") != "question"
                or not delivery.get("questionId") or delivery.get("questionAnsweredAt")):
            return None
        questions = self.ports.questions(delivery["deliveryId"], delivery["questionId"])
        if len(questions) != 1:
            return None
        question = questions[0]
        if question.get("status") != "answered" or not self._scope_matches(delivery, question):
            return None
        skipped = question.get("selectedOptionId") == "skip"
        prompt = "" if skipped else self.redact(question["continuationPrompt"])
        return resolve(delivery["questionId"], continuation_prompt=prompt, skipped=skipped)

    def inspect_run(self, delivery, is_success, goal_events) -> RecoveredRun | None:
        """Read without the Goal lock. A client turn is a search key, never proof of ownership."""
        session = delivery.get("sessionId") or delivery.get("runtimeSessionId") or ""
        client = delivery["clientTurnId"]
        revision = delivery.get("runRevision")
        window = None if revision else _unmarked_window(delivery, goal_events())
        if not client or not (revision or window):
            return None
        expected = {"goalDeliveryId": delivery["deliveryId"], "clientTurnId": client}
        if revision:
            expected.update(goalAttempt=delivery["attempt"], goalRunRevision=revision)
        started = terminal = None
        interrupted = False
        for row in self.ports.run_events(session_id=session, client_turn_id=client, limit=0):
            event = row.get("event")
            if window:
                recorded = _time(row, "createdAt")
                if not recorded or recorded < window[0]:
                    continue
                if recorded > window[1] and not (started and row.get("turnId") == started["turnId"]):
                    continue
                if "goalAttempt" in row or "goalRunRevision" in row:
                    return None
            if event == "runtime_turn_started":
                if any(row.get(k) != v for k, v in expected.items()):
                    if window:
                        return None
                    continue
                if (started or not row.get("turnId") or not row.get("sessionId")
                        or (row.get("projectRoot") and not self._scope_matches(delivery, row))):
                    return None
                started = row
                continue
            if not started or row.get("turnId") != started["turnId"]:
                continue
            if row.get("dispatchStopped") or row.get("unityWriteMayHaveExecuted"):
                return None
            if event == "runtime_turn_interrupted" and row.get("status") == "interrupted":
                interrupted = True
            elif event in {"runtime_turn_parked", "runtime_turn_waiting_user", "runtime_turn_interrupted",
                           "runtime_turn_cancel_requested"}:
                return None
            if event == "runtime_turn_completed":
                if terminal or any(row.get(k) != v for k, v in expected.items()):
                    return None
                terminal = row
        if revision and started and started.get("goalReadOnly") is True and not terminal:
            return RecoveredRun(retryable=True)
        if interrupted or not terminal or terminal.get("status") != "completed" or terminal.get("nextStep") != "done":
            return None
        identity = {key: started[key] for key in ("sessionId", "clientTurnId", "turnId")}
        continuation = ensure_dict(terminal.get("continuationEvent"))
        if ((terminal.get("projectRoot") and not self._scope_matches(delivery, terminal))
                or any(terminal.get(k) != v or continuation.get(k) != v for k, v in identity.items())
                or continuation.get("continuationSource") != "foreground_completed"
                or continuation.get("unityWriteMayHaveExecuted") or continuation.get("dispatchStopped")
                or ensure_dict(continuation.get("plan")).get("nextStep") != "done"):
            return None
        began, ended = _time(started, "createdAt"), _time(terminal, "completedAt")
        if (not began or not ended or ended < began or _time(terminal, "startedAt") != began
                or (window and ended > window[1])):
            return None
        # Restore original plan, step-linked results and timeline. The public
        # continuation alone can be truncated and is not a delivery result.
        try:
            response = self.ports.read_turn(started["sessionId"], client, started["turnId"], include_recovery=False)
        except (LookupError, TypeError, ValueError):
            return None
        if window and "chatTurnFields" not in terminal:
            # A plain text reply is retained verbatim in the public receipt.
            # Never reconstruct tool results or attachments from a summary.
            if (terminal.get("steps") != [] or terminal.get("stepCount") != 0 or terminal.get("attachmentCount") != 0
                    or terminal.get("approvalIds") or continuation.get("timelineTruncated")
                    or any(terminal.get(k) != "none" for k in ("writeStatus", "shellStatus", "skillStatus"))
                    or ensure_dict(continuation["plan"].get("taskCompletion")).get("status") != "completed"):
                return None
            response["plan"] = continuation["plan"]
        plan = ensure_dict(response.get("plan"))
        if (any(response.get(k) != v for k, v in identity.items())
                or not (str(plan.get("reply") or "").strip() or any(
                    isinstance(item, dict) and item.get("phase") == "final_answer" and item.get("text")
                    for item in plan.get("publicMessages") or []))
                or plan.get("hardError") or plan.get("outputTruncation") or not is_success(response)):
            return None
        response.pop("projectRoot", None)
        extra = ensure_dict(terminal.get("goalResponseFields"))
        response.update({key: extra[key] for key in (*_RESPONSE_FIELDS, "turnStatus") if key in extra})
        response.update(ok=True, goalDeliveryId=delivery["deliveryId"],
                        session_id=started["sessionId"], turn_id=started["turnId"])
        for key in ("startedAt", "completedAt", "contextUsage", "modelReplyCount"):
            if key in terminal:
                response[key] = terminal[key]
        return RecoveredRun(self.persistence_dict(response), ended)
