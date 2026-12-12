"""Compaction keeps provider facts in the failure receipt, outside the handoff."""

import pytest

from backend.compaction.handoff import runtime_compaction_audit_view, runtime_compaction_cancelled_view
from backend.providers.errors import reported_error
from context_compaction import compact_context
from tests.test_native_context_compaction import fixture, plan
from tests.test_runtime_planner_service import FakeCompactor, service


HISTORY = [{"role": "user", "text": "Keep this goal."}, {"role": "agent", "text": "Still checking."}]
DETAIL = {"statusCode": 503, "providerCode": "pool_paused", "providerMessage": "Service unavailable."}


def provider_failure(code, message, **flags):
    error = reported_error("Fixture", {"code": code, "message": message, "debug": "omit-debug",
                                       "headers": {"x-private": "omit-header"}, **flags})
    error.status_code = 503
    return error


@pytest.mark.parametrize("code,flags", [("service_stopped", {}), ("pool_paused", {"retryable": False})])
def test_explicit_termination_prevents_compaction_retries_and_preserves_local_fallback(code, flags):
    def fail(_prompt):
        raise provider_failure(code, DETAIL["providerMessage"], **flags)

    waits = []
    result = compact_context(HISTORY, summarizer=fail, sleep=waits.append)
    assert result["ok"] and result["fidelity"] == "fallback"
    assert result["providerAttempts"] == 1 and not waits
    assert result["fallbackReason"] == "provider_error"
    assert result.pop("providerError") == {**DETAIL, "providerCode": code}
    assert code not in str(result) and DETAIL["providerMessage"] not in str(result)
    assert "Keep this goal." in result["summary"]


def test_transient_retries_publish_only_the_final_failure_and_never_a_recovered_one():
    def run(last):
        errors = iter(["pending", "busy", last])
        waits = []

        def summarize(_prompt):
            if code := next(errors):
                raise provider_failure(code, "Temporarily unavailable.")
            return "Recovered."

        result = compact_context(HISTORY, summarizer=summarize, sleep=waits.append)
        assert result["providerAttempts"] == 3 and len(waits) == 2
        return result

    failed = run("overloaded")
    assert failed["fallbackReason"] == "provider_transient"
    assert failed["providerError"]["providerCode"] == "overloaded"
    recovered = run(None)
    assert recovered["fidelity"] == "full" and "providerError" not in recovered


def rejected_compaction():
    return FakeCompactor({
        "fidelity": "fallback", "fallbackReason": "provider_error", "providerAttempts": 1,
        "completeness": {"summarizerInputComplete": False},
        "providerError": {**DETAIL, "body": {"debug": "omit-debug"}, "headers": {"x-private": "omit-header"}},
    })


def test_native_failure_exposes_only_public_diagnostics_and_keeps_the_transcript():
    _, planner, model, turn = fixture(rejected_compaction())
    result = plan(planner, turn)
    assert result["contextCompaction"]["providerError"] == DETAIL
    assert not model.requests and DETAIL["providerCode"] not in str(turn.messages())
    assert "providerError" not in runtime_compaction_cancelled_view(result["contextCompaction"])


def test_legacy_failure_and_audit_do_not_forward_private_provider_data():
    planner = service(compactor=rejected_compaction())
    history = [HISTORY[0], {"role": "agent", "text": "historical material " * 4000}, HISTORY[1]]
    original, metadata, blocked = planner.legacy_compaction.compact(
        message="continue", params={"_contextCompactionLimit": 10_000}, observe={}, history=history,
        loop_state=[], context_usage={"exact": True, "lastInputTokens": 5_200, "lastPromptEstimatedTokens": 5_000},
    )
    assert blocked and original is history and metadata["providerError"] == DETAIL
    projected = runtime_compaction_audit_view({**metadata, "providerError": {**DETAIL, "body": "omit-debug"}})
    assert projected["providerError"] == DETAIL
