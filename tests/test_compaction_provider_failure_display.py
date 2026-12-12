"""Blocked compaction reports public provider facts through the existing terminal channel."""

import pytest

from backend.agent.failures import blocked_compaction_plan


DETAIL = {"statusCode": 503, "providerCode": "worker_paused", "providerMessage": "Service unavailable."}


@pytest.mark.parametrize("failure,channel", [
    ("provider_error", "businessStatus"),
    ("provider_transient", "hardError"),
])
def test_blocked_compaction_keeps_the_failure_channel_and_projects_only_the_receipt(failure, channel):
    receipt = {"applied": False, "failureClass": failure,
               "providerError": {**DETAIL, "body": "omit-body", "headers": {"private": "omit-header"}}}
    plan = blocked_compaction_plan(receipt, phase="pre_turn")
    assert plan[channel]["detail"] == {"phase": "pre_turn", **DETAIL}
    assert plan["contextCompaction"]["providerError"] == DETAIL
    assert plan["nextStep"] == "planner_failed" and not plan["reply"]
    assert "omit-" not in str(plan)
    assert DETAIL["providerMessage"] not in plan["summary"]
    assert "headers" in receipt["providerError"]


@pytest.mark.parametrize("reason,cancelled,step", [
    ("provider_error", True, "cancelled"),
    ("cancelled", False, "cancelled"),
    ("suppressed_after_attempt", False, "paused"),
])
def test_cancelled_or_suppressed_compaction_does_not_reuse_a_previous_provider_error(reason, cancelled, step):
    plan = blocked_compaction_plan({"failureClass": reason, "providerError": DETAIL},
                                   phase="pre_turn", cancelled=cancelled)
    assert plan["nextStep"] == step
    assert DETAIL["providerCode"] not in str(plan)
