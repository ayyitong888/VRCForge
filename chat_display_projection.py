"""Read projections of durable chat items and runtime responses for the desktop."""
from collections import defaultdict, deque
from datetime import datetime

from agent_runtime_event_projection import project_provider_failure
from backend.approval.review import manual_import_card
from chat_resource_image import public_capture_previews
from backend.sessions.display_projection import apply_timeline_span_metadata, timeline_preview_indices
from chat_transcript_archive import MODEL_CONTEXT_FIELDS

# Expanded history uses the existing timeline page size. Closed cards only need a preview.
PREVIEW_EVENTS = 24

def pick(value, keys):
    return {key: value[key] for key in keys.split() if isinstance(value, dict) and key in value}


def run_owner(response):
    return {key: val for key, val in (
        ("sessionId", response.get("sessionId") or response.get("session_id")),
        ("clientTurnId", response.get("clientTurnId")),
        ("turnId", response.get("turnId") or response.get("turn_id")),
    ) if isinstance(val, str) and val}


def merged_events(inner, outer):
    by_id = {}
    for ordinal, event in enumerate([*(inner or []), *(outer or [])]):
        if not isinstance(event, dict):
            continue
        event_id = event.get("id") or f"runtime-event-{ordinal}"
        previous = by_id.get(event_id, {})
        by_id[event_id] = {**previous, **event, "id": event_id,
                           "payload": {**(previous.get("payload") or {}), **(event.get("payload") or {})}}
    def order(row):
        try:
            timestamp = datetime.fromisoformat(row.get("timestamp") or "").timestamp()
        except (ValueError, TypeError, OSError):
            timestamp = float("inf")
        return timestamp, row.get("sequence") if type(row.get("sequence")) is int else 0, row["id"]
    duplicates = {"public-" + row["payload"]["messageId"] for row in by_id.values()
                  if row.get("kind") == "assistant" and row["payload"].get("summary")
                  and row["payload"].get("messageId") and row["payload"].get("authorRole") != "runtime"
                  and row["id"] != "public-" + row["payload"]["messageId"]}
    return sorted((row for row in by_id.values() if row["id"] not in duplicates), key=order)


def display_approval(approval: dict) -> dict:
    projected = {key: val for key, val in approval.items() if key not in ("lastExecutionReceipt", "taskContext")}
    if isinstance(approval.get("taskContext"), dict):
        projected["taskContext"] = pick(approval["taskContext"], "taskId sessionId turnId clientTurnId actionId approvalRevisionUsed checkpointUserPolicy")
    if projected.get("status") not in ("pending", "approved", "applying", "partial"):
        for key in ("arguments", "resultSummary", "paramsSummary", "preview"):
            projected.pop(key, None)
    if approval.get("targetTool") == "vrcforge_import_outfit_package":
        return manual_import_card(projected, approval.get("taskContext"))
    return projected


def public_tool_input(value):
    from credential_redaction import redact_credential_text
    from diagnostic_privacy import _is_secret_key

    if isinstance(value, dict):
        return {key: "[REDACTED]" if _is_secret_key(key) else public_tool_input(val)
                for key, val in value.items() if not key.startswith("_")}
    if isinstance(value, list):
        return [public_tool_input(item) for item in value]
    return redact_credential_text(value) if isinstance(value, str) else value


def public_result(value):
    info = pick(value, "ok status restored checkpointId checkpoint_id approvalId approval_id exitCode timedOut durationSeconds")
    if isinstance(value, dict):
        for key in ("approval", "question"):
            if isinstance(value.get(key), dict):
                info[key] = pick(value[key], "id approvalId status kind targetTool questionId blocking needsUserAction")
        if captures := public_capture_previews(value):
            info["captures"] = captures
        failures = [pick(row.get("providerError"), "errorType retainImages retryable")
                    for row in value.get("results", []) if isinstance(row, dict) and row.get("providerError")] if isinstance(value.get("results"), list) else []
        if failures:
            info["results"] = [{"providerError": failure} for failure in failures]
    return info


def stored_steps(response):
    steps = response.get("steps")
    if not isinstance(steps, list):
        steps = (response.get("plan") or {}).get("steps")
    if isinstance(steps, list) and steps:
        return steps
    # Old chats can have just the final shell/skill/write slot.
    slots = [{"kind": key, **response[key]} for key in ("shell", "skill", "write") if isinstance(response.get(key), dict)]
    if "result" in response:
        if not slots:
            slots.append({"kind": "tool_result"})
        slots[-1].setdefault("result", response["result"])
    return slots


def detail_step(response, index):
    steps = stored_steps(response)
    if type(index) is not int or index < 0 or index >= len(steps) or not isinstance(steps[index], dict):
        raise LookupError("Tool invocation was not found.")
    step = steps[index]
    # Never expose internal model-replay/evidence fields to the WebView.
    detail = pick(step, "index kind tool actionId status summary arguments params paramsSummary input result error stdout stderr command cwd exitCode timedOut durationSeconds classification")
    kind = step.get("kind")
    if kind in ("shell", "skill", "write") and isinstance(response.get(kind), dict):
        # The final slot belongs only to the final step of this kind.
        if all(not isinstance(other, dict) or other.get("kind") != kind for other in steps[index + 1:]):
            extra = pick(response[kind], "tool status arguments input params paramsSummary classification result error stdout stderr command cwd exitCode timedOut durationSeconds")
            detail = {**extra, **detail}
    for field in ("arguments", "params", "paramsSummary", "input"):
        if field in detail:
            detail[field] = public_tool_input(detail[field])
    return detail


def display_steps(steps, owner):
    output = []
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            continue
        row = pick(step, "index kind tool actionId status summary authorRole error historical provider providerLabel model source usage imageCount")
        if info := public_result(step.get("result")):
            row["result"] = info
        if owner and (step.get("tool") or any(k in step for k in ("result", "arguments", "params", "paramsSummary", "input", "classification"))):
            row["detailRef"] = {**owner, "stepIndex": index}
        output.append(row)
    return output


EVENT_DETAIL_FIELDS = "arguments params paramsSummary input result error stdout stderr command cwd exitCode timedOut durationSeconds"


def project_timeline(response, events, source):
    run = run_owner(response)
    return display_events(events, [] if response.get("timelineTruncated") else stored_steps(response),
                          source or run, ledger_owner=run if source and len(run) == 3 else None)


def paired_tool_calls(events):
    pending = defaultdict(deque)
    calls = {e["id"]: e for e in events if e.get("id") and e.get("kind") in ("tool_call", "command", "file_edit")}
    links = {e["id"]: (e.get("payload") or {}).get("callEventId") for e in events if e.get("id") and e.get("kind") == "tool_result"}
    pairs = {key: calls[call] for key, call in links.items() if call in calls}
    linked = set(links.values())
    for event in events:
        action = (event.get("payload") or {}).get("actionId")
        if not action or not event.get("id"):
            continue
        if event["id"] in calls and event["id"] not in linked:
            pending[action].append(event)
        elif event.get("kind") == "tool_result" and not links[event["id"]] and pending[action]:
            pairs[event["id"]] = pending[action].popleft()
    return pairs


def display_events(events, steps, owner, *, ledger_owner=None):
    # Pair the two stable event IDs using their occurrence in the original
    # durable turn. A page cursor never participates in invocation identity.
    calls = defaultdict(deque)
    results = defaultdict(deque)
    pairs = paired_tool_calls(events)
    projected_calls = {}
    positions = {}
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            continue
        for key, queue in (("callEventId", calls), ("resultEventId", results)):
            if step.get(key):
                positions[step[key]] = index
            elif step.get("actionId") and not step.get("historical"):
                queue[step["actionId"]].append(index)
    result = []
    for event in events:
        original = event.get("payload") or {}
        payload = pick(original, "label summary status tool phase messageId authorRole actionId callEventId correctionForActionId targetLabel subagentStatus dispatchBatchId subagentRole subagentProvider subagentModel subagentThinkingLevel subagentReportedModel pagination")
        if "pagination" in payload:
            payload["pagination"] = pick(original["pagination"], "hasMore offset returnedItems totalItems textLength totalChars remainingPages sourceKey")
        if captures := public_capture_previews(original):
            payload["captures"] = captures
        row = {**pick(event, "id kind sequence timestamp sessionId clientTurnId turnId"), "payload": payload}
        action = payload.get("actionId")
        kind = row.get("kind")
        if owner and kind in ("tool_call", "tool_result", "file_edit", "command") and row.get("id"):
            is_result = kind == "tool_result"
            queue = results if is_result else calls
            index = positions.get(row["id"])
            if row["id"] == f"chat-step-{original.get('stepIndex')}" and type(original.get("stepIndex")) is int:
                index = original["stepIndex"]
            elif index is None and queue.get(action):
                index = queue[action].popleft()
            embedded = any(key in original for key in EVENT_DETAIL_FIELDS.split())
            target = ledger_owner if ledger_owner and index is None and not embedded else owner
            ref = {**target, "eventId": row["id"]}
            if index is not None:
                ref["stepIndex"] = index
                if is_result and not payload.get("captures") and 0 <= index < len(steps):
                    if captures := public_capture_previews(steps[index].get("result")):
                        payload["captures"] = captures
            payload["detailRef"] = ref
            if not is_result and action:
                projected_calls[row["id"]] = (payload, embedded)
            elif is_result and row["id"] in pairs and pairs[row["id"]]["id"] in projected_calls:
                before, has_input = projected_calls[pairs[row["id"]]["id"]]
                # Keep an explicit call binding or embedded input when it has its own evidence.
                if not has_input and (embedded or index is not None) and before["detailRef"].get("stepIndex") in (None, index):
                    before["detailRef"] = dict(ref)
        result.append(row)
    return result


def response_events(response, outer=None):
    events = merged_events(response.get("timeline"), outer)
    steps = stored_steps(response)
    if not events and len(steps) > PREVIEW_EVENTS:
        # Older records sometimes contain only steps. Give each one its durable
        # full-record ordinal before applying the same history window.
        for index, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            tool = bool(step.get("tool") or "result" in step or step.get("kind") in ("shell", "skill", "write"))
            payload = pick(step, "summary tool status actionId authorRole")
            if tool:
                payload["stepIndex"] = index
            events.append({"id": f"chat-step-{index}", "kind": "tool_result" if tool else "assistant",
                           "sequence": index, "timestamp": "", "payload": payload})
    messages = {m["id"]: m for m in (response.get("plan") or {}).get("publicMessages", [])
                if isinstance(m, dict) and m.get("id") and m.get("text") and m.get("phase") in ("commentary", "final_answer")}
    for event in events:
        payload = event["payload"]
        if event.get("kind") == "assistant" and payload.get("authorRole") != "runtime":
            message = messages.pop(payload.get("messageId"), None)
            if message:
                payload.update(summary=message["text"], phase=message["phase"], authorRole="model")
    for message in messages.values():
        events.append({"id": "public-" + message["id"], "kind": "assistant",
                       "sequence": len(events), "timestamp": response.get("completedAt") or "",
                       "payload": {"messageId": message["id"], "authorRole": "model",
                                   "summary": message["text"], "phase": message["phase"]}})
    return events


def shell_summary(result):
    return {**pick(result, "ok exitCode timedOut durationSeconds"), "command": str(result.get("command", ""))[:160],
            "cwd": "", "stdout": "", "stderr": ""}


def project_response(response, *, source=None, events=None, context=False):
    owner = source or run_owner(response)
    plan = response.get("plan") or {}
    if events is None:
        events = response_events(response)
    steps = stored_steps(response)
    info = pick(response, "schema continuationSource parentTurnId parentClientTurnId sessionId session_id clientTurnId turnId turn_id ok consumedSteerInputIds deferredSteerFollowups deferredSteerFollowupOutcomes dispatchStopped unityWriteMayHaveExecuted goalDeliveryId backgroundGoalSkipped backgroundGoalDeferred status turnStatus timelineTruncated model provider providerLabel projectRoot completedAt startedAt providerWarningKey approval_id approvalId choicePrompt contextUsage memoryUsage reasoning agentMode exposureLayer planMode modelReplyCount attachments resumedApprovalId harnessJourneyReceipt error")
    info["plan"] = pick(plan, "summary reply reason pauseStatus outputTruncation businessStatus hardError publicMessages planner plannerLabel plannerFailed shellNeeded skillNeeded skillTool skillCategory skillReason nextStep choices plannerFailure unresolvedArgumentValidation completionGate visionStatus")
    for key, fields in (
        ("pauseStatus", "reason limit canResume"), ("outputTruncation", "reason extensions"),
        ("hardError", "code message detail retryable"), ("completionGate", "status reason questionId modelFailureReplyPreserved"),
        ("unresolvedArgumentValidation", "actionId"),
    ):
        if isinstance(plan.get(key), dict):
            info["plan"][key] = pick(plan[key], fields)
    if isinstance(plan.get("businessStatus"), dict):
        notice = plan["businessStatus"]
        summary = pick(notice, "code message questionId blockerReason")
        if isinstance(notice.get("userActionSummary"), dict):
            summary["userActionSummary"] = pick(notice["userActionSummary"], "completedWork userAction afterUserAction")
        for key in ("next", "pollTarget"):
            target = notice.get(key)
            if isinstance(target, dict):
                summary[key] = pick(target, "action tool instruction")
                if isinstance(target.get("arguments"), dict):
                    summary[key]["arguments"] = pick(target["arguments"], "jobId resultRef messageId jsonPointer avatarPath")
            elif isinstance(target, str):
                summary[key] = target
        info["plan"]["businessStatus"] = summary
    project_provider_failure(plan, info["plan"])
    if isinstance(plan.get("publicMessages"), list):
        info["plan"]["publicMessages"] = [pick(msg, "id text phase") for msg in plan["publicMessages"] if isinstance(msg, dict)]
    if isinstance(plan.get("task"), dict):
        info["plan"]["task"] = pick(plan["task"], "taskId status")
    if isinstance(plan.get("taskCompletion"), dict):
        info["plan"]["taskCompletion"] = pick(plan["taskCompletion"], "status taskId actionId kind tool evidenceActionIds")
    if "observe" in response:
        info["observe"] = pick(response["observe"], "ok")
    if "contextCompaction" in response:
        info["contextCompaction"] = pick(response["contextCompaction"], "schema applied trigger phase summary beforeTokens afterTokens contextLimit triggerTokens hardLimitTokens targetAfterTokens entryCount retainedEntryCount sourceDigest summaryDigest fidelity attempts latencyMs retainedSummaryCharacters failureClass suppressionReason blocked pressure target recoveryTurn")
        if not context:
            info["contextCompaction"].pop("summary", None)
    for field in ("shell", "skill", "write", "vision"):
        slot = response.get(field)
        if isinstance(slot, dict):
            value = pick(slot, "ok status tool category entrypointTool write advanced summary error approval_id approvalId provider providerLabel model source imageCount usage errorType retainImages retryable")
            if isinstance(slot.get("classification"), dict):
                value["classification"] = pick(slot["classification"], "risk reasons")
            if isinstance(slot.get("approval"), dict):
                value["approval"] = pick(slot["approval"], "id status targetTool checkpoint")
            if minimal := public_result(slot.get("result")):
                value["result"] = minimal
            info[field] = value
    if not context and isinstance(info.get("attachments"), list):
        info["attachments"] = [pick(row, "id name size type payloadKind payloadHash vaultPayloadHash vaultKind replayable discardedAfterVisionError truncated error")
                               for row in info["attachments"] if isinstance(row, dict)]
    projected_steps = display_steps(steps, owner)
    if events:
        rows = project_timeline(response, events, source)
        if not context and len(rows) > PREVIEW_EVENTS:
            rows = [rows[i] for i in timeline_preview_indices(rows, PREVIEW_EVENTS, tail=True)]
            visible_ids = {row["payload"].get("messageId") for row in rows}
            if "publicMessages" in info["plan"]:
                info["plan"]["publicMessages"] = [msg for msg in info["plan"]["publicMessages"] if msg.get("id") in visible_ids]
            info["timelineTruncated"] = True
            if source and not response.get("timelineTruncated"):
                info["timelineSource"] = dict(source)
            # Timeline events own tool rows. Retain control receipts needed to
            # group questions and answers, without a second long list of calls.
            projected_steps = [s for s in projected_steps if s.get("kind") in ("answer", "error", "vision")
                               or (s.get("result") or {}).get("question")]
        info["timeline"] = rows
    if projected_steps:
        info["steps"] = projected_steps
    return info


def display_chat_item(item, chat, *, context=False):
    if item.get("type") == "result" and isinstance(item.get("result"), dict):
        return {**item, "result": shell_summary(item["result"]),
                "detailRef": {"chatId": chat["id"], "itemId": item["id"], "projectPath": chat.get("projectPath", "")}}
    if item.get("type") not in ("compact", "agent"):
        return item
    result = {k: v for k, v in item.items() if k != "compactionRecovery"}
    if item.get("type") == "compact" and not context:
        result = {key: value for key, value in result.items() if key not in MODEL_CONTEXT_FIELDS}
    source = {"chatId": chat["id"], "itemId": item["id"], "projectPath": chat.get("projectPath", "")}
    result["displaySource"] = {**source, "context": True} if context else source
    if item.get("type") == "agent":
        events = response_events(item["response"], item.get("timeline"))
        response = project_response(item["response"], source=source, events=events, context=context)
        if "timeline" in response:
            result["timeline"] = response.pop("timeline")
        apply_timeline_span_metadata(events, response, result)
        result["response"] = response
    return result


def project_chat_page(chat, *, context=False):
    return {**chat, "items": [display_chat_item(item, chat, context=context) for item in chat["items"]]}

def retained_turn_fields(response):
    """Keep fields omitted by a desktop read on its existing terminal ledger row.

    Tool results, steps and public timeline events already have ledger owners.
    Link their repeated response slots to those steps rather than archiving them again.
    """
    fields = pick(response, "observe plan task shell skill write vision result contextCompaction attachments")
    steps = response.get("steps") or []
    plan = fields.get("plan") or {}
    if plan.get("steps") == steps and "steps" in plan:
        fields["plan"] = {k: v for k, v in plan.items() if k != "steps"}
        fields["planUsesSteps"] = True
    if "task" in fields and fields["task"] == plan.get("task"):
        fields.pop("task")
        fields["taskFromPlan"] = True
    slots = {}
    for key in ("shell", "skill", "write", "result"):
        slot = fields.get(key)
        value = slot if key == "result" else (slot or {}).get("result")
        if value is None:
            continue
        for index in range(len(steps) - 1, -1, -1):
            step = steps[index]
            if isinstance(step, dict) and step.get("result") == value and (key == "result" or key == step.get("kind")):
                if key == "result":
                    fields.pop(key)
                else:
                    fields[key] = {k: v for k, v in slot.items() if k != "result"}
                slots[key] = index
                break
    if slots:
        fields["resultSteps"] = slots
    return fields


def unpack_turn_fields(fields, steps):
    fields = dict(fields or {})
    if fields.pop("planUsesSteps", False):
        fields["plan"] = {**fields.get("plan", {}), "steps": steps}
    if fields.pop("taskFromPlan", False):
        fields["task"] = fields["plan"]["task"]
    for key, index in fields.pop("resultSteps", {}).items():
        value = steps[index]["result"]
        fields[key] = value if key == "result" else {**fields.get(key, {}), "result": value}
    return fields

def overlay_display_changes(raw, before, after):
    """Apply changes visible to the editor while preserving unprojected members."""
    if before == after:
        return raw
    if isinstance(raw, dict) and isinstance(before, dict) and isinstance(after, dict):
        result = {key: value for key, value in raw.items() if key not in before or key in after}
        for key, value in after.items():
            if key in ("detailRef", "displayTurn", "timelineSource", "displaySource"):
                continue
            if key in before:
                if value != before[key]:
                    result[key] = overlay_display_changes(raw.get(key), before[key], value)
            else:
                result[key] = value
        return result
    return after


def restore_display_edit(raw, before, after):
    if raw.get("type") != "agent" or after.get("type") != "agent":
        return overlay_display_changes(raw, before, after)
    raw = dict(raw)
    before, after = dict(before), dict(after)
    old_response, new_response = dict(before["response"]), dict(after["response"])
    raw_response = dict(raw["response"])
    owner = run_owner(raw_response)
    if len(owner) == 3 and owner == run_owner(new_response):
        # Even an untruncated continuation can omit the tool that owns the stored result.
        for field in ("shell", "skill", "write"):
            if field not in new_response:
                old_response.pop(field, None)
    # These two arrays can be a sparse preview or contain merged legacy events.
    if before.get("timeline") != after.get("timeline"):
        events = merged_events(raw_response.pop("timeline", None), raw.get("timeline"))
        old = {event["id"]: event for event in before.get("timeline", [])}
        new = {event["id"]: event for event in after.get("timeline", [])}
        restored = [overlay_display_changes(event, old[event["id"]], new[event["id"]])
                    if event["id"] in old else event for event in events if event["id"] in new or event["id"] not in old]
        by_id = {event["id"] for event in restored}
        restored.extend(event for key, event in new.items() if key not in by_id)
        raw["timeline"] = merged_events([], restored)
    before.pop("timeline", None)
    after.pop("timeline", None)
    if old_response.get("steps") != new_response.get("steps"):
        steps = stored_steps(raw_response)
        def row_index(row, default):
            return (row.get("detailRef") or {}).get("stepIndex", row.get("index", default))
        old = {row_index(row, i): row for i, row in enumerate(old_response.get("steps", []))}
        new = {row_index(row, i): row for i, row in enumerate(new_response.get("steps", []))}
        raw_response["steps"] = [overlay_display_changes(step, old[i], new[i]) if i in old else step
                                 for i, step in enumerate(steps) if i not in old or i in new]
        raw_response["steps"].extend(row for i, row in new.items() if i >= len(steps))
    old_plan = dict(old_response.get("plan") or {})
    new_plan = dict(new_response.get("plan") or {})
    if old_plan.get("publicMessages") != new_plan.get("publicMessages"):
        raw_plan = dict(raw_response.get("plan") or {})
        old = {row["id"]: row for row in old_plan.get("publicMessages", []) if row.get("id")}
        new = {row["id"]: row for row in new_plan.get("publicMessages", []) if row.get("id")}
        preserved = []
        for row in raw_plan.get("publicMessages", []):
            key = row.get("id")
            if key not in old:
                preserved.append(row)
            elif key in new:
                preserved.append(overlay_display_changes(row, old[key], new[key]))
        keys = {row.get("id") for row in preserved}
        raw_plan["publicMessages"] = [*preserved, *(row for key, row in new.items() if key not in keys)]
        raw_response["plan"] = raw_plan
        old_plan.pop("publicMessages", None)
        new_plan.pop("publicMessages", None)
        old_response["plan"], new_response["plan"] = old_plan, new_plan
    old_response.pop("steps", None)
    new_response.pop("steps", None)
    before["response"], after["response"], raw["response"] = old_response, new_response, raw_response
    return overlay_display_changes(raw, before, after)
