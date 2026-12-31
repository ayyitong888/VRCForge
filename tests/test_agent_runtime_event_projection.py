import pytest

from agent_runtime_event_projection import project_runtime_turn_event
from chat_display_projection import detail_step, project_response


def test_dispatched_tool_and_its_actual_outcome_are_distinct_in_chat():
    step = {"status": "executed", "outcome": {"status": "failed", "next": {"instruction": "private"}}}
    for key in ("shell", "skill", "write", "vision"):
        assert project_response({key: step})[key] == {"status": "executed", "outcome": {"status": "failed"}}


def test_failure_facts_are_public_on_delivery_and_history_without_rewriting_other_messages():
    raw = 'HTTP 409 {"error":{"code":"busy","message":"project locked"},"trace":"private"}'
    original = "  Keep this {example} and indentation.\n" + "x" * 560
    failed = {"tool": "read_target", "status": "unknown", "summary": raw}
    successful = {"tool": "inspect", "status": "ok", "summary": original}
    payload = {
        "continuationSource": "foreground_completed", "sessionId": "session", "turnId": "turn",
        "plan": {"businessStatus": {"code": "tool_failed", "message": raw}, "reply": original},
        "timeline": [
            {"id": "failed", "kind": "tool_result", "sequence": 1, "payload": failed},
            {"id": "ok", "kind": "tool_result", "sequence": 2, "payload": successful},
            {"id": "text", "kind": "assistant", "sequence": 3, "payload": {"summary": original}},
        ],
        "steps": [{**failed, "status": "executed", "result": {"ok": False}}, successful],
        "skill": {**failed, "status": "failed"},
    }
    history = project_response(payload)
    delivery = project_runtime_turn_event(payload)
    expected = "HTTP 409 busy project locked"
    for result in (history, delivery, project_runtime_turn_event(delivery)):
        assert result["plan"]["businessStatus"]["message"] == expected
        assert result["timeline"][0]["payload"]["summary"] == expected
        assert result["timeline"][1]["payload"]["summary"] == (original if result is history else original.strip())
        assert result["timeline"][2]["payload"]["summary"] == result["plan"]["reply"] == original
    assert history["steps"][0]["summary"] == history["skill"]["summary"] == detail_step(payload, 0)["summary"] == expected
    assert history["steps"][1]["summary"] == original
    assert payload["plan"]["businessStatus"]["message"] == failed["summary"] == raw


def test_old_incomplete_reply_private_guidance_is_not_a_business_message():
    notice = {"code": "native_incomplete_reply_limit", "blockerReason": "tool_failed", "message": "private guidance"}
    payload = {"continuationSource": "foreground_completed", "sessionId": "session", "turnId": "turn",
               "plan": {"businessStatus": notice}}
    for result in (project_response(payload), project_runtime_turn_event(payload)):
        assert result["plan"]["businessStatus"] == {"code": notice["code"], "blockerReason": "tool_failed"}


def test_visual_checkpoint_keeps_selected_captures_when_a_clipped_turn_reloads(tmp_path, monkeypatch):
    from backend.sessions import history
    from tests.test_agent_question_service import _service
    from tests.test_agent_runtime_run_ledger import make_ledger
    from tests.test_runtime_visual_review import IDS, observation, prepare

    ledger, lock = make_ledger(tmp_path)
    steps = observation()
    owner = {"sessionId": "parent", "turnId": "turn", "clientTurnId": "live",
             "continuationSource": "foreground_completed"}
    question = _service(tmp_path, lock, []).create({
        **prepare(steps), "sessionId": owner["sessionId"], "projectRoot": "Project",
    })["question"]
    gate = {"status": "blocked", "reason": "question_pending", "questionId": question["questionId"]}
    view = steps[-1]
    event = project_runtime_turn_event({
        **owner, "plan": {"nextStep": "needs_user_action", "completionGate": gate},
        "timeline": [{"id": "view", "sequence": 1, "kind": "tool_result",
                      "payload": {"actionId": view["actionId"], "tool": view["tool"], **view["result"]}}],
    })
    delivered = project_response(event)
    ledger.append({**owner, "event": "runtime_turn_completed", "status": "completed", "continuationEvent": event})

    restarted, lock = make_ledger(tmp_path)
    monkeypatch.setattr(history, "_runtime_history", restarted)
    clipped = {**delivered, "timeline": [], "timelineTruncated": True}
    restored = history._restore_public_chat_item(
        {"type": "agent", "id": "review", "response": clipped}, owner["sessionId"],
    )
    question_id = restored["response"]["plan"]["completionGate"]["questionId"]
    reopened = _service(tmp_path, lock, []).get_public(question_id)

    for timeline, card in ((delivered["timeline"], question), (restored["timeline"], reopened)):
        previews = {capture["preview"]["captureId"]: capture["preview"]["resourceUri"]
                    for capture in timeline[0]["payload"]["captures"]}
        assert [image["resourceUri"] for image in card["reviewedCaptures"]] == [previews[key] for key in IDS]


def test_output_truncation_stays_separate_across_terminal_reprojection() -> None:
    original = "    First fragment.\n\nSecond fragment. "
    partial = {"id": "public-final", "phase": "final_answer", "text": original}
    expected = {"reason": "output_limit_exhausted", "extensions": 3}
    payload = {
        "continuationSource": "foreground_completed", "sessionId": "session", "turnId": "turn",
        "plan": {"nextStep": "output_length_limit", "reply": original, "summary": original,
                 "publicMessages": [partial], "outputTruncation": {**expected, "secret": "private"},
                 "unresolvedArgumentValidation": {"actionId": "invalid-action", "validation": {"private": True}}},
        "timeline": [{"kind": "assistant", "payload": {"messageId": partial["id"],
                                                        "phase": partial["phase"], "summary": original}}],
    }
    event = project_runtime_turn_event(payload)
    repeated = project_runtime_turn_event(event)
    for result in (event, repeated):
        assert result["plan"]["outputTruncation"] == expected
        assert result["plan"]["reply"] == original
        assert result["plan"]["publicMessages"] == [partial]
        assert result["plan"]["unresolvedArgumentValidation"] == {"actionId": "invalid-action"}
        assert result["timeline"][0]["payload"]["summary"] == original


def test_runtime_turn_projection_preserves_terminal_time_across_reprojection() -> None:
    payload = {
        "continuationSource": "foreground_completed",
        "sessionId": "session",
        "turnId": "turn",
        "completedAt": "2026-10-22T22:05:23.405718+00:00",
        "plan": {"nextStep": "done"},
        "timeline": [{"kind": "assistant", "timestamp": "2026-10-22T22:05:10Z"}],
    }
    projected = project_runtime_turn_event(payload)
    assert projected["completedAt"] == payload["completedAt"]
    assert project_runtime_turn_event(projected)["completedAt"] == payload["completedAt"]


def test_runtime_turn_projection_never_invents_completion_time() -> None:
    payload = {
        "continuationSource": "question_answered",
        "sessionId": "session",
        "turnId": "turn",
        "createdAt": "2026-10-22T22:05:23Z",
        "updatedAt": "2026-10-22T22:05:24Z",
        "plan": {"nextStep": "needs_user_action"},
        "timeline": [{"kind": "assistant", "timestamp": "2026-10-22T22:05:10Z"}],
    }
    assert "completedAt" not in project_runtime_turn_event(payload)


def test_shell_runtime_turn_projection_is_bounded_and_drops_internal_state() -> None:
    projected = project_runtime_turn_event(
        {
            "continuationSource": "shell_process_finished",
            "sessionId": "owner-session",
            "turnId": "terminal-turn",
            "clientTurnId": "client-turn",
            "observe": {"secret": "must-not-cross"},
            "result": {"stdout": "private raw output"},
            "plan": {
                "summary": "finished",
                "reply": "done" * 9000 + "\n",
                "publicMessages": [{"id": "final", "phase": "final_answer", "text": "done" * 9000 + "\n"}],
                "planner": "runtime",
                "nextStep": "done",
                "taskCompletion": {
                    "status": "completed",
                    "taskId": "task-1",
                    "evidenceActionIds": ["action-1", "action-2", "action-3", "action-4"],
                },
            },
        }
    )

    assert projected is not None
    assert projected["sessionId"] == "owner-session"
    assert projected["plan"]["reply"] == "done" * 9000 + "\n"
    assert projected["plan"]["publicMessages"][0]["text"] == projected["plan"]["reply"]
    assert projected["plan"]["taskCompletion"]["evidenceActionIds"] == [
        "action-1",
        "action-2",
        "action-3",
    ]
    assert "observe" not in projected
    assert "result" not in projected


def test_runtime_turn_projection_preserves_bounded_context_usage() -> None:
    cache_stats = {
        "steady": {"requestCount": 2, "coveredRequestCount": 1, "inputTokens": 24573, "cacheReadTokens": 13824},
        "recent": {"requestCount": 3, "coveredRequestCount": 2, "inputTokens": 44773, "cacheReadTokens": 13824},
        "requests": [
            {"ordinal": 21, "inputTokens": 20200, "cacheReadTokens": 0},
            {"ordinal": 22, "inputTokens": 14573, "cacheReadTokens": 13824},
            {"ordinal": 23, "inputTokens": 10000, "cacheReadTokens": None},
        ],
    }
    projected = project_runtime_turn_event(
        {
            "continuationSource": "question_answered",
            "sessionId": "owner-session",
            "turnId": "question-terminal",
            "contextUsage": {
                "schema": "vrcforge.context_usage.v1",
                "exact": True,
                "provider": "chatgpt",
                "model": "gpt-6.1-sol",
                "inputTokens": 44773,
                "outputTokens": 148,
                "totalTokens": 44921,
                "requestCount": 3,
                "priorRequestCount": 20,
                "cacheReadTokens": 13824,
                "cacheStats": cache_stats,
                "cacheUsageComplete": True,
                "coverage": {
                    "planner": {"requestCount": 2, "reportedRequestCount": 2, "complete": True},
                    "compaction": {"requestCount": 3, "complete": False, "unknown": "drop"},
                },
                "cacheCoverage": {
                    "requestCount": 3,
                    "read": {"requestCount": 3, "reportedRequestCount": 2, "complete": False},
                    "write": {"requestCount": 3, "reportedRequestCount": 3, "complete": True},
                },
                "inputTokens": {"wrong": "type"},
                "secret": "must-not-cross",
            },
            "plan": {"reply": "蓝色", "nextStep": "done"},
        }
    )

    assert projected is not None
    assert projected["contextUsage"]["totalTokens"] == 44921
    assert projected["contextUsage"]["priorRequestCount"] == 20
    assert projected["contextUsage"]["cacheReadTokens"] == 13824
    assert projected["contextUsage"]["cacheStats"] == cache_stats
    assert project_runtime_turn_event(projected)["contextUsage"]["cacheStats"] == cache_stats
    assert projected["contextUsage"]["coverage"]["planner"]["complete"] is True
    assert projected["contextUsage"]["coverage"]["planner"]["reportedRequestCount"] == 2
    assert projected["contextUsage"]["coverage"]["compaction"] == {"requestCount": 3, "complete": False}
    assert projected["contextUsage"]["cacheCoverage"]["requestCount"] == 3
    assert projected["contextUsage"]["cacheCoverage"]["read"]["complete"] is False
    assert "inputTokens" not in projected["contextUsage"]
    assert "secret" not in projected["contextUsage"]


def test_runtime_turn_projection_rejects_non_shell_or_unowned_events() -> None:
    assert project_runtime_turn_event({"continuationSource": "approval", "sessionId": "s", "turnId": "t"}) is None
    assert project_runtime_turn_event({"continuationSource": "shell_process_finished", "turnId": "t"}) is None


def test_pending_review_reason_reaches_both_compact_receipts_without_the_execution_plan():
    approval = {"id": "review", "status": "pending", "targetTool": "vrcforge_import_outfit_package",
                "explicitApprovalReason": "The package was not selected.", "arguments": {"private": True}}
    write = {"tool": approval["targetTool"], "status": "awaiting_approval", "approval": approval}
    result = project_response({"write": write, "steps": [{"kind": "write", "result": write}]})
    for receipt in (result["write"]["approval"], result["steps"][0]["result"]["approval"]):
        assert receipt["explicitApprovalReason"] == approval["explicitApprovalReason"]
        assert "arguments" not in receipt


@pytest.mark.parametrize("source", ["approval_finished", "approval_revision_requested"])
def test_approval_runtime_turn_uses_the_same_bounded_owner_projection(source) -> None:
    projected = project_runtime_turn_event(
        {
            "continuationSource": source,
            "sessionId": "owner-session",
            "turnId": "approval-terminal",
            "execution": {"private": "must-not-cross"},
            "plan": {
                "reply": "done",
                "nextStep": "done",
                "taskCompletion": {"status": "completed", "taskId": "task-1"},
            },
        }
    )

    assert projected is not None
    assert projected["continuationSource"] == source
    assert projected["plan"]["taskCompletion"]["taskId"] == "task-1"
    assert "execution" not in projected


def test_sub_agent_runtime_turn_uses_the_same_bounded_owner_projection() -> None:
    projected = project_runtime_turn_event(
        {
            "continuationSource": "sub_agent_finished",
            "sessionId": "owner-session",
            "turnId": "sub-agent-terminal",
            "result": {"private": "must-not-cross"},
            "plan": {"summary": "review complete", "reply": "continue", "nextStep": "done"},
        }
    )
    assert projected is not None
    assert projected["continuationSource"] == "sub_agent_finished"
    assert "result" not in projected


def test_runtime_turn_projection_can_carry_only_the_safe_harness_receipt() -> None:
    receipt = {
        "schema": "vrcforge.agent_harness_journey_receipt.v1",
        "receiptId": "receipt-1",
        "signature": "a" * 64,
        "journey": {"schema": "vrcforge.agent_harness_journey.v1"},
    }
    projected = project_runtime_turn_event(
        {
            "continuationSource": "shell_process_finished",
            "sessionId": "owner-session",
            "turnId": "terminal-turn",
            "harnessJourneyReceipt": receipt,
            "result": {"stdout": "private"},
            "plan": {"nextStep": "done"},
        }
    )

    assert projected is not None
    assert projected["harnessJourneyReceipt"] == receipt
    assert "result" not in projected


def test_foreground_completion_projection_preserves_full_reply_and_safe_timeline() -> None:
    reply = "最终答复 " + ("x" * 12000)
    projected = project_runtime_turn_event(
        {
            "continuationSource": "foreground_completed",
            "sessionId": "session-1",
            "turnId": "turn-1",
            "clientTurnId": "client-1",
            "plan": {"summary": "done", "reply": reply, "planner": "runtime", "nextStep": "done"},
            "timeline": [
                {"id": "plan", "sequence": 0, "timestamp": "2026-09-22T00:00:00Z", "kind": "planner", "payload": {"summary": "private planner summary"}},
                {"id": "final", "sequence": 1, "timestamp": "2026-09-22T00:00:01Z", "kind": "assistant", "payload": {"summary": reply}},
            ],
            "observe": {"secret": "drop"},
        }
    )
    assert projected is not None
    assert projected["plan"]["reply"] == reply
    assert projected["timeline"][0]["payload"]["summary"] == "private planner summary"
    assert projected["timeline"][1]["payload"]["summary"] == reply
    assert "observe" not in projected


def test_runtime_turn_projection_preserves_bounded_retry_terminal_metadata() -> None:
    projected = project_runtime_turn_event(
        {
            "continuationSource": "foreground_completed",
            "sessionId": "owner-session",
            "turnId": "retry-terminal",
            "plan": {
                "nextStep": "planner_failed",
                "plannerFailure": {
                    "code": "provider_rate_limited",
                    "phase": "initial",
                    "transportPhase": "first_byte",
                    "retryable": True,
                    "retryAttempts": 5,
                    "retryDecision": "NO_MORE_RETRY",
                    "providerError": {
                        "statusCode": 429,
                        "type": "RateLimitError",
                        "code": "rate_limit_exceeded",
                        "streamStarted": False,
                        "message": "drop",
                        "body": {"headers": {"authorization": "drop"}},
                        "headers": {"x-retry-metadata": "drop"},
                        "stack": "drop",
                    },
                },
            },
        }
    )

    assert projected is not None
    assert projected["plan"]["plannerFailure"] == {
        "code": "provider_rate_limited",
        "phase": "initial",
        "transportPhase": "first_byte",
        "retryable": True,
        "retryAttempts": 5,
        "retryDecision": "NO_MORE_RETRY",
        "providerError": {
            "statusCode": 429,
            "type": "RateLimitError",
            "code": "rate_limit_exceeded",
            "streamStarted": False,
        },
    }


def test_runtime_turn_projection_preserves_started_stream_without_fabricating_retry() -> None:
    projected = project_runtime_turn_event(
        {
            "continuationSource": "foreground_completed",
            "sessionId": "owner-session",
            "turnId": "stream-terminal",
            "plan": {
                "nextStep": "planner_failed",
                "plannerFailure": {
                    "code": "provider_request_failed",
                    "phase": "initial",
                    "retryable": False,
                    "providerError": {
                        "statusCode": 200,
                        "type": "StreamError",
                        "code": "stream_failed",
                        "streamStarted": True,
                    },
                },
            },
        }
    )

    assert projected is not None
    failure = projected["plan"]["plannerFailure"]
    assert failure["providerError"] == {
        "statusCode": 200,
        "type": "StreamError",
        "code": "stream_failed",
        "streamStarted": True,
    }
    assert "retryDecision" not in failure


def test_runtime_turn_projection_rejects_invalid_failure_fields_and_absent_failure_stays_absent() -> None:
    without_failure = project_runtime_turn_event(
        {
            "continuationSource": "foreground_completed",
            "sessionId": "owner-session",
            "turnId": "no-failure",
            "plan": {"nextStep": "done"},
        }
    )
    assert without_failure is not None
    assert "plannerFailure" not in without_failure["plan"]

    projected = project_runtime_turn_event(
        {
            "continuationSource": "foreground_completed",
            "sessionId": "owner-session",
            "turnId": "malicious-failure",
            "plan": {
                "plannerFailure": {
                    "code": "bad value with spaces",
                    "phase": {"nested": "drop"},
                    "transportPhase": "first_byte\nforged",
                    "retryable": "true",
                    "retryAttempts": -1,
                    "retryDecision": "RETRY_FOREVER",
                    "providerError": {
                        "statusCode": 700,
                        "type": "bad type with spaces",
                        "code": "../secret",
                        "streamStarted": "true",
                        "message": "drop",
                        "body": {"api_key": "drop"},
                        "headers": {"authorization": "drop"},
                        "stack": "drop",
                    },
                },
            },
        }
    )

    assert projected is not None
    assert "plannerFailure" not in projected["plan"]


def test_runtime_turn_projection_ignores_container_retry_decision_without_raising() -> None:
    projected = project_runtime_turn_event(
        {
            "continuationSource": "foreground_completed",
            "sessionId": "owner-session",
            "turnId": "container-failure",
            "plan": {"plannerFailure": {"retryDecision": {"NO_MORE_RETRY": True}}},
        }
    )

    assert projected is not None
    assert "plannerFailure" not in projected["plan"]



def test_long_question_continuation_retains_captures_and_final_in_order() -> None:
    timeline = [
        {
            "id": f"event-{sequence}",
            "sequence": sequence,
            "timestamp": "2026-11-11T11:12:13Z",
            "kind": "tool_result",
            "payload": {"tool": "scan", "privateResult": "do not expose"},
        }
        for sequence in range(410)
    ]
    for sequence, angle in ((101, "back"), (402, "front"), (404, "oblique")):
        capture_id = f"00000000-0000-4000-8000-{sequence:012d}"
        timeline[sequence]["payload"]["captures"] = [{
            "angle": angle,
            "imagePath": "private.png",
            "preview": {
                "schema": "vrcforge.scene_capture_preview.v1",
                "mimeType": "image/png",
                "captureId": capture_id,
                "resourceUri": f"vrcforge://scene-capture-preview/{capture_id}?revision=1",
            },
        }]
    timeline[409].update(kind="assistant", payload={"phase": "final_answer", "summary": "Review both images."})
    payload = {
        "continuationSource": "question_answered",
        "sessionId": "session",
        "turnId": "turn",
        "clientTurnId": "client:question:original",
        "plan": {"completionGate": {
            "status": "blocked", "reason": "question_pending", "questionId": "decision-1", "private": "do not expose",
        }},
        "timeline": timeline,
    }

    projected = project_runtime_turn_event(payload)
    events = projected["timeline"]
    assert len(events) == 256
    assert [event["sequence"] for event in events] == sorted(event["sequence"] for event in events)
    assert [event["sequence"] for event in events if event["payload"].get("captures")] == [101, 402, 404]
    assert events[-1]["payload"] == {"phase": "final_answer", "summary": "Review both images."}
    assert projected["plan"]["completionGate"] == {"status": "blocked", "reason": "question_pending", "questionId": "decision-1"}
    assert "privateResult" not in repr(events) and "imagePath" not in repr(events)
    assert project_runtime_turn_event(projected) == projected


def test_visible_reasoning_and_targets_keep_their_shape_at_settlement_and_reopen():
    from backend.agent.turn_progress import tool_targets
    part = {"regime": "raw", "itemId": "part", "summary": "x" * 2000, "durationMs": 1234, "providerRequestIndex": 2}
    targets = tool_targets({"materialPath": "Assets/Example.mat", "changes": [{}, {}, {}], "projectRoot": "Projects/A"})
    assert targets == {"targetLabel": "Example.mat", "targetCount": 3, "projectLabel": "A"}
    assert tool_targets({"projectPath": "Projects/A"}) == {"projectLabel": "A"}
    package = {"packageName": "Example", "projectPath": "Projects/A"}
    assert tool_targets(package)["targetLabel"] == "Example"
    assert tool_targets({**package, "packageId": "org.example.package", "name": "Other"}) == {
        "targetLabel": "org.example.package", "projectLabel": "A"}
    assert tool_targets({"url":"https://user:pass@example.org/path?token=x"}) == {"targetLabel": "example.org"}
    assert tool_targets({"query":"api_key=hidden"}) == {}
    payload = {"continuationSource":"foreground_completed", "sessionId":"s", "turnId":"t", "plan":{},
               "timeline":[{"id":"r", "kind":"reasoning", "sequence":0, "payload":dict(part, signature="private")},
                           {"id":"o", "kind":"reasoning", "sequence":1, "payload":dict(part, regime="opaque")},
                           {"id":"c", "kind":"tool_call", "sequence":2, "payload":targets}]}
    for result in (project_response(payload), project_runtime_turn_event(payload)):
        reasoning, call = result["timeline"]
        assert reasoning["payload"] == part
        assert call["payload"]["targetCount"] == 3
        assert call["payload"]["targetLabel"] == "Example.mat" and call["payload"]["projectLabel"] == "A"
