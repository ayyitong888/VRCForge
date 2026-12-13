"""Project the working investigation kept on an existing TODO."""

from collections.abc import Mapping
from typing import Any

from agent_progress_evidence import investigation_refs, step_refs
from chat_resource_image import public_capture_previews
from credential_redaction import redact_credential_text


INVESTIGATION_TEXT_FIELDS = ("desired", "observed", "currentQuestion", "next", "avatarPath")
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


def compact_investigation(value, *, bound_references=False):
    """Keep the current difference and attempt alongside exact owner references."""
    if not isinstance(value, dict):
        return {}

    def excerpt(text):
        if bound_references:
            text = redact_credential_text(text)
        return text if len(text) <= 200 else text[:199] + "…"

    reference = excerpt if bound_references else str
    view = {key: excerpt(value[key]) for key in INVESTIGATION_TEXT_FIELDS if value.get(key)}
    for key in ("targetRefs", "feedbackRefs", "deliveryRefs"):
        if refs := value.get(key):
            # Retain the original anchor and the latest references. activeTodo owns the full list.
            view[key] = [reference(ref) for ref in (refs if len(refs) <= 4 else [refs[0], *refs[-3:]])]
            if len(refs) > len(view[key]):
                view.setdefault("refTotals", {})[key] = len(refs)
    if remaining := value.get("remaining"):
        view["remaining"] = [excerpt(item) for item in remaining[:3]]
    if attempt := value.get("lastAttempt"):
        view["lastAttempt"] = {
            key: reference(attempt[key]) if key == "actionRef" else excerpt(attempt[key])
            for key in ATTEMPT_FIELDS if attempt.get(key)
        }
        if refs := attempt.get("deliveryRefs"):
            view["lastAttempt"]["deliveryRefs"] = [reference(ref) for ref in refs[:4]]
            if bound_references and len(refs) > 4:
                view["lastAttempt"]["deliveryRefTotal"] = len(refs)
    return view


def feedback_source(text: str, **source_ids: str) -> dict:
    """Point to the owned input; large messages remain in their original conversation."""
    if not text:
        return {}
    quote = redact_credential_text(text)
    return {**source_ids, "text": quote[:600], **({"truncated": True} if len(quote) > 600 else {})}


def investigation_focus(summary, *, bound_references=False):
    """Bound the current comparison and keep the references behind its reported effect."""
    compact = compact_investigation(summary, bound_references=bound_references)
    return {key: compact[key] for key in ("targetRefs", "avatarPath", "currentQuestion", "desired", "observed",
                                           "lastAttempt", "feedbackRefs", "deliveryRefs", "refTotals") if key in compact}


def investigation_query(focus):
    """Search for a method using the question and the difference the work item reports."""
    attempt = focus.get("lastAttempt") or {}
    return "\n".join(filter(None, (focus.get("currentQuestion"), focus.get("desired"), focus.get("observed"),
                                    attempt.get("expected"), attempt.get("effect"), attempt.get("disposition"),
                                    *focus.get("targetRefs", ()))))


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


def investigation_context(feedback: dict, todos: list) -> dict:
    """Join an authenticated feedback source with existing work item references."""
    source_id = feedback.get("questionId") or feedback.get("inputId") or feedback.get("clientTurnId")
    source_ids = {source_id} if source_id else set()
    if question_id := feedback.get("questionId"):
        source_ids.add("question-answer:" + question_id)
    view = {"latestFeedback": feedback} if feedback else {}
    linked = []
    for item in todos:
        if item.get("status") in {"deleted", "cancelled", "completed"}:
            continue
        investigation = item.get("investigation") or {}
        if (source_ids.intersection(investigation.get("feedbackRefs", ()))
                or source_ids.intersection(item.get("pendingVisualReviewIds", ()))):
            linked.append(item["progressId"])
    if linked:
        view["linkedProgressIds"] = linked
    return view


def investigation_receipt(step):
    """Project the receipt addresses, their matching aliases and the underlying result."""
    reader = step.get("resultRead") or step.get("modelInformationRead") or {}
    fields = {key: reader[key] for key in ("resultRef", "source") if reader.get(key)}
    fields.update({key: step[key] for key in ("receiptId", "operationResource") if step.get(key)})
    aliases = step_refs(step)
    deliveries = []
    result = step.get("result")
    while isinstance(result, Mapping):
        if isinstance(result.get("deliveryRefs"), list):
            deliveries.extend(ref for ref in result["deliveryRefs"] if isinstance(ref, str) and ref)
        if isinstance(path := result.get("artifactPath"), str) and path:
            deliveries.append(path)
        if isinstance(capture := result.get("captureEvidenceId"), str) and capture:
            fields["captureEvidenceId"] = capture
            aliases.add(capture)
        if frames := public_capture_previews(result):
            fields.setdefault("captures", []).extend(frames)
            for frame in frames:
                aliases.update((frame["preview"]["captureId"], frame["preview"]["resourceUri"]))
        nested = next((result[key] for key in ("result", "payload", "structuredContent", "data")
                       if isinstance(result.get(key), Mapping)), None)
        if nested is None:
            break
        result = nested
    if deliveries:
        fields["deliveryRefs"] = list(dict.fromkeys(deliveries))
        aliases.update(deliveries)
    return fields, aliases, result


def investigation_results(questions, steps):
    """Keep cited receipts plus the latest three uncited observations."""
    cited = {ref for question in questions for ref in investigation_refs(question)}
    receipts = []
    uncited_count = 0
    for step in reversed(steps):
        if step.get("historical") or not step.get("actionId"):
            continue
        fields, aliases, _ = investigation_receipt(step)
        if cited.isdisjoint(aliases):
            if uncited_count >= 3 or not fields:
                continue
            uncited_count += 1
        receipts.append({**{key: step[key] for key in ("actionId", "tool", "status", "index") if key in step}, **fields})
    return receipts[::-1]
