"""Project the working investigation kept on an existing TODO."""

from collections.abc import Mapping
from typing import Any

from credential_redaction import redact_credential_text


INVESTIGATION_TEXT_FIELDS = ("desired", "observed", "currentQuestion", "next")
INVESTIGATION_LIST_FIELDS = ("feedbackRefs", "targetRefs", "deliveryRefs", "remaining")
CANDIDATE_FIELDS = ("controlRef", "purpose")
ATTEMPT_FIELDS = ("actionRef", "change", "expected", "effect", "disposition")
USE_OUTCOME_FIELDS = ("experienceId", "workItemRef", "actionRef", "outcome", "observationRef", "note")


def todo_investigation(value: Mapping[str, Any]) -> dict[str, Any] | None:
    """Keep the supplied working summary, with source references in place of tool payloads."""
    def text_fields(source, keys):
        return {key: redact_credential_text(source[key]) for key in keys if isinstance(source.get(key), str)}

    summary = text_fields(value, INVESTIGATION_TEXT_FIELDS)
    for key in INVESTIGATION_LIST_FIELDS:
        if isinstance(value.get(key), list):
            summary[key] = [redact_credential_text(ref) for ref in value[key] if isinstance(ref, str)]
    if isinstance(value.get("candidates"), list):
        summary["candidates"] = [text_fields(candidate, CANDIDATE_FIELDS) for candidate in value["candidates"]
                                 if isinstance(candidate, Mapping)]
    if isinstance(value.get("lastAttempt"), Mapping):
        summary["lastAttempt"] = text_fields(value["lastAttempt"], ATTEMPT_FIELDS)
        if isinstance(value["lastAttempt"].get("deliveryRefs"), list):
            summary["lastAttempt"]["deliveryRefs"] = [redact_credential_text(ref) for ref in value["lastAttempt"]["deliveryRefs"] if isinstance(ref, str)]
    if isinstance(value.get("useOutcomes"), list):
        summary["useOutcomes"] = [text_fields(item, USE_OUTCOME_FIELDS) for item in value["useOutcomes"]
                                  if isinstance(item, Mapping)]
    return summary or None


def compact_investigation(value):
    """Keep the current difference and attempt alongside exact owner references."""
    if not isinstance(value, dict):
        return {}

    def excerpt(text):
        return text if len(text) <= 200 else text[:199] + "…"

    view = {key: excerpt(value[key]) for key in INVESTIGATION_TEXT_FIELDS if value.get(key)}
    for key in ("targetRefs", "feedbackRefs", "deliveryRefs"):
        if refs := value.get(key):
            # Retain the original anchor and the latest references. activeTodo owns the full list.
            view[key] = refs if len(refs) <= 4 else [refs[0], *refs[-3:]]
            if len(refs) > len(view[key]):
                view.setdefault("refTotals", {})[key] = len(refs)
    if remaining := value.get("remaining"):
        view["remaining"] = [excerpt(item) for item in remaining[:3]]
    if attempt := value.get("lastAttempt"):
        view["lastAttempt"] = {
            key: attempt[key] if key == "actionRef" else excerpt(attempt[key])
            for key in ATTEMPT_FIELDS if attempt.get(key)
        }
        if refs := attempt.get("deliveryRefs"):
            view["lastAttempt"]["deliveryRefs"] = refs[:4]
    return view


def feedback_source(text: str, **source_ids: str) -> dict:
    """Point to the owned input; large messages remain in their original conversation."""
    if not text:
        return {}
    quote = redact_credential_text(text)
    return {**source_ids, "text": quote[:600], **({"truncated": True} if len(quote) > 600 else {})}


def investigation_focus(summary):
    """Current observations for selecting reference material."""
    return {key: summary[key] for key in ("targetRefs", "currentQuestion", "observed") if summary and summary.get(key)}


def feedback_projection(question_task, investigation, visible):
    """Retain disputed review exchanges and deduplicate other historical answers."""
    task = dict(question_task or {})
    investigation = dict(investigation or {})

    def missing(source, quote, truncated=False):
        if not quote:
            return False
        if any((not key or not source or key == source) and
               (text == quote or (truncated and text.startswith(quote))) for key, text in visible):
            return False
        visible.append((source, quote))
        return True

    for field in ("openVisualFeedback", "priorAnswers"):
        if field not in task:
            continue
        records = []
        for item in task[field]:
            if not isinstance(item, Mapping) or not item.get("questionId"):
                continue
            if field == "priorAnswers" and not item.get("resolution"):
                continue
            row = dict(item)
            question = row.pop("question", None)
            answer = row.pop("answer", None)
            absent = missing(row["questionId"], answer)
            if field == "openVisualFeedback" and question and row.get("resolution") != "later":
                # The original question identifies the observation the user rejected.
                # A verdict or detached user quote cannot establish that on its own.
                row["question"] = question
                if answer:
                    row["answer"] = answer
            elif absent:
                row["answer"] = answer
                if field == "priorAnswers" and question:
                    row["question"] = question
            records.append(row)
        task[field] = records
    if feedback := investigation.get("latestFeedback"):
        ref = dict(feedback)
        quote = ref.pop("text", None)
        truncated = ref.pop("truncated", False)
        source = ref.get("questionId") or ref.get("inputId") or ref.get("clientTurnId")
        if missing(source, quote, truncated):
            ref["text"] = quote
            if truncated:
                ref["truncated"] = True
        investigation["latestFeedback"] = ref
    return task, investigation


def investigation_context(feedback: dict, todos: list, steps: list) -> dict:
    """Join explicit feedback links and recent receipt addresses without copying their contents."""
    source_id = feedback.get("questionId") or feedback.get("inputId") or feedback.get("clientTurnId")
    view = {"latestFeedback": feedback} if feedback else {}
    linked = []
    has_investigation = False
    for item in todos:
        if item.get("status") in {"deleted", "cancelled", "completed"}:
            continue
        investigation = item.get("investigation") or {}
        has_investigation = has_investigation or bool(investigation)
        if source_id and (source_id in investigation.get("feedbackRefs", [])
                          or source_id in item.get("pendingVisualReviewIds", [])):
            linked.append(item["progressId"])
    if linked:
        view["linkedProgressIds"] = linked
    if has_investigation:
        receipts = []
        for step in reversed(steps):
            if step.get("historical") or not step.get("actionId"):
                continue
            reader = step.get("resultRead") or step.get("modelInformationRead") or {}
            refs = {key: reader[key] for key in ("resultRef", "source") if reader.get(key)}
            result = step.get("result")
            if isinstance(result, dict) and result.get("captureEvidenceId"):
                refs["captureEvidenceId"] = result["captureEvidenceId"]
            if refs:
                receipts.append({"actionId": step["actionId"], "tool": step["tool"], **refs})
                if len(receipts) == 3:
                    break
        if receipts:
            view["recentResults"] = receipts[::-1]
    return view
