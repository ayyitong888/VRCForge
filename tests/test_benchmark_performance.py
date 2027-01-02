from datetime import datetime, timezone

from scripts.benchmark_performance import performance


SESSION = "main-session"


def _iso(seconds):
    return f"2026-01-01T00:00:{seconds:02d}Z"


def _epoch(seconds):
    return datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp() + seconds


def _request(dispatch, turn, ordinal, seconds, tools_hash, input_tokens, output_tokens, latency_ms,
             *, ttft_ms=None, send_offset_ms=None, session=SESSION, phase="native", status="completed"):
    start = {
        "sessionId": session, "requestPhase": "start", "runtimePhase": phase,
        "localDispatchId": dispatch, "turnId": turn, "requestOrdinal": ordinal,
        "createdAt": _epoch(seconds), "payloadMetrics": {"tools": {"sha256": tools_hash}},
    }
    terminal = {
        "sessionId": session, "requestPhase": "terminal", "runtimePhase": phase,
        "localDispatchId": dispatch, "turnId": turn, "requestOrdinal": ordinal,
        "createdAt": _epoch(seconds + latency_ms / 1000), "latencyMs": latency_ms,
        "status": status,
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
    }
    if ttft_ms is not None:
        terminal["ttftMs"] = ttft_ms
    if send_offset_ms is not None:
        terminal["sendOffsetMs"] = send_offset_ms
    return start, terminal


def test_model_metrics_use_turn_local_input_growth_and_global_time_order_for_tool_hashes():
    requests = [
        _request("first", "turn-a", 1, 1, "tools-a", 100, 10, 1000, ttft_ms=200, send_offset_ms=100),
        _request("second", "turn-a", 2, 3, "tools-b", 1100, 8, 2000),
        # Ordinals restart on a new turn. Hash changes must still follow wall time.
        _request("third", "turn-b", 1, 6, "tools-a", 50000, 12, 1000, ttft_ms=100, send_offset_ms=250),
        _request("compact", "turn-b", 2, 8, "", 1, 1, 500, phase="compaction"),
        _request("bad-compact", "turn-b", 3, 9, "", 1, 1, 500, phase="compaction", status="failed"),
        _request("sub", "sub-turn", 1, 10, "tools-sub", 900000, 1000, 1000, session="sub-session"),
    ]
    provider = [row for pair in requests for row in pair]
    result = performance(
        provider,
        [{"sessionId": SESSION, "event": "runtime_turn_completed", "turnId": "turn-b", "createdAt": _iso(12)}],
        [], [], SESSION, started_at=_iso(0),
    )["model"]

    assert result["requestCount"] == 3
    assert result["meanLatencySeconds"] == round(4 / 3, 6)
    assert result["endToEndTokensPerSecond"] == 7.5
    assert result["ttftMs"] == 150
    assert result["ttftSampleCount"] == 2
    assert result["decodeTokensPerSecond"] == round(22 / 1.35, 6)
    assert result["decodeSampleCount"] == 2
    assert result["maxObservedInputGrowthTokens"] == 1000
    assert result["successfulCompactions"] == 1
    assert result["toolsSha256Changes"] == 2


def test_timing_unions_blocking_waits_and_subtracts_only_their_active_overlap():
    runs = [
        {"sessionId": SESSION, "event": "runtime_turn_started", "turnId": "turn-a", "clientTurnId": "client-a", "createdAt": _iso(0)},
        {"sessionId": SESSION, "event": "runtime_turn_completed", "turnId": "turn-a", "clientTurnId": "client-a", "createdAt": _iso(10)},
        {"sessionId": SESSION, "event": "runtime_turn_started", "turnId": "turn-b", "clientTurnId": "client-b", "createdAt": _iso(20)},
        {"sessionId": SESSION, "event": "runtime_turn_completed", "turnId": "turn-b", "clientTurnId": "client-b", "createdAt": _iso(30)},
    ]
    questions = [
        {"sessionId": SESSION, "event": "question_created", "questionId": "q1", "blocking": True, "createdAt": _iso(8)},
        {"sessionId": SESSION, "event": "question_answered", "questionId": "q1", "createdAt": _iso(15)},
        {"sessionId": SESSION, "event": "question_created", "questionId": "q2", "blocking": True, "createdAt": _iso(12)},
        {"sessionId": SESSION, "event": "question_answered", "questionId": "q2", "createdAt": _iso(22)},
        {"sessionId": SESSION, "event": "question_created", "questionId": "nonblocking", "blocking": False, "createdAt": _iso(23)},
        {"sessionId": SESSION, "event": "question_answered", "questionId": "nonblocking", "createdAt": _iso(27)},
    ]
    approvals = [
        {"sessionId": SESSION, "event": "approval_requested", "approvalId": "manual", "timestamp": _iso(24)},
        {"sessionId": SESSION, "event": "approval_approved", "approvalId": "manual", "timestamp": _iso(26)},
        {"sessionId": SESSION, "event": "approval_requested", "approvalId": "automatic", "timestamp": _iso(26)},
        {"sessionId": SESSION, "event": "approval_auto_approved", "approvalId": "automatic", "timestamp": _iso(29)},
    ]
    result = performance([], runs, approvals, questions, SESSION, started_at=_iso(0))["timing"]

    assert result["wallSeconds"] == 30
    assert result["blockingHumanWaitSeconds"] == 16
    assert result["netSeconds"] == 14
    # The blocking union overlaps active turns for 6s; the waiting gap is not deducted twice.
    assert result["systemActiveSeconds"] == 14


def test_terminal_evidence_keeps_the_latest_claim_todo_and_harness_reason():
    runs = [
        {"sessionId": SESSION, "taskId": "task-main", "event": "runtime_turn_completed", "turnId": "last-turn",
         "createdAt": _iso(20), "status": "blocked", "writeStatus": "unresolved", "writeTool": "avatar_write",
         "nextStep": "paused", "chatTurnFields": {"plan": {"reply": "模型声称已完成",
             "completionGate": {"reason": "unresolved_write"}}},
         "timelineEvent": {"kind": "assistant", "payload": {"phase": "final_answer", "status": "done", "summary": "最终 assistant event"}}},
    ]
    progress = [
        {"sessionId": SESSION, "timestamp": _iso(1), "event": "progress_replaced", "items": [
            {"instanceId": "todo:one", "progressId": "one", "ownerTaskId": "task-main", "title": "第一项", "status": "in_progress"},
            {"instanceId": "todo:two", "progressId": "two", "ownerTaskId": "task-main", "title": "第二项", "status": "pending"},
        ]},
        {"sessionId": SESSION, "timestamp": _iso(19), "event": "progress_updated", "instanceId": "todo:one", "progressId": "one", "title": "第一项", "status": "completed"},
    ]
    result = performance([], runs, [], [], SESSION, started_at=_iso(0), progress=progress)["endState"]

    assert result["modelClaim"]["statement"] == "模型声称已完成"
    assert result["todo"]["statusCounts"] == {"completed": 1, "pending": 1}
    assert result["harness"]["reason"] == "unresolved_write"


def test_missing_ttft_is_not_filled_and_send_offset_reduces_decode_time():
    provider = [
        *_request("known", "turn-a", 1, 1, "tools-a", 100, 20, 1000, ttft_ms=200, send_offset_ms=100),
        *_request("missing", "turn-a", 2, 3, "tools-a", 120, 40, 1000),
    ]
    result = performance(
        provider,
        [{"sessionId": SESSION, "event": "runtime_turn_completed", "turnId": "turn-a", "createdAt": _iso(5)}],
        [], [], SESSION, started_at=_iso(0),
    )["model"]

    assert result["ttftMs"] == 200
    assert result["ttftSampleCount"] == 1
    assert result["decodeTokensPerSecond"] == round(20 / 0.7, 6)
    assert result["decodeSampleCount"] == 1
