"""Offline model responses through the runtime summary and shared compactor."""
import json
from types import SimpleNamespace

import pytest

from backend.compaction.summary import RuntimePlannerCompactor
from backend.providers.errors import RuntimePlannerProviderCancelledError
from backend.providers.turn_model import PlannerModelResult
from context_compaction import MAX_PROVIDER_ATTEMPTS, compact_context
from tests.test_provider_physical_usage import run


HISTORY = ({"role": "assistant", "text": "A 已完成，B 和 C 待做。"},)
DRAFT = "A 已完成。" + "A " * 15100 + "一定要复验 B"
ACTION = '{"action":"enter_execution"}'


def _compact(*responses, mode="narrative", calls=None, receipts=None):
    config = SimpleNamespace(provider="chatgpt", model="fixture", api_type="responses",
                             api_key="offline-placeholder", base_url="https://example.invalid")
    compactor = RuntimePlannerCompactor()
    deadline = compactor.deadline()
    requests = calls if calls is not None else []
    usage = receipts if receipts is not None else []

    def plan(prompt, **kwargs):
        requests.append((kwargs.get("_purpose"), kwargs["_deadline"], prompt))
        kwargs["_usage_callback"]({"inputTokens": len(requests), "exact": True})
        response = responses[min(len(requests), len(responses)) - 1]
        if isinstance(response, Exception):
            raise response
        text, finish = response
        return PlannerModelResult(text=text, finish_reason=finish)

    result = compactor.compact(
        HISTORY, dict(inputMode="native", handoff=mode != "ordinary", _nativeNarrative=mode == "narrative",
                      realContextLimit=128000, trigger="auto", phase="mid_turn",
                      _recordUsage=lambda prompt, receipt: usage.append((prompt, receipt["inputTokens"]))),
        config=config, model=SimpleNamespace(plan=plan), deadline=deadline, capture_project_memory=False,
        project_root="", pending_writes=(), recovery_warning="", live_handles=set(),
        goal_bindings=(), goal_acceptances=(),
    )
    assert len(requests) == result["providerAttempts"] == len(usage)
    assert all(end == deadline for _, end, _ in requests)
    assert usage == [(prompt, index) for index, (_, _, prompt) in enumerate(requests, 1)]
    return result


@pytest.mark.parametrize("mode,body", [
    ("narrative", "A 已完成，B 和"), ("ordinary", "Done."), ("graph", '{"nodes":{}}'),
])
@pytest.mark.parametrize("reason,failure", [
    ("length", "output_truncated"), ("", "missing_finish_reason"), ("tool_calls", "unexpected_finish_reason"),
])
def test_incomplete_model_output_does_not_validate_source_page(mode, body, reason, failure):
    result = _compact((body, reason), mode=mode)
    assert result["fidelity"] == "fallback"
    assert result["fallbackReason"] == failure
    assert result["coverage"]["completedPages"] == 0
    assert result["completeness"]["summarizerInputComplete"] is False
    assert result["recovery"]["sourceEntries"] == list(HISTORY)
    assert body not in result["recovery"]["summary"]
    if mode != "ordinary":
        assert not result["ok"] and result["summary"] == ""


def test_completed_handoff_accepts_extra_metadata_without_accepting_actions_or_truncation():
    result = _compact((json.dumps({"handoff": "A is done.", "modelNote": {"revision": 2}}), "stop"))
    assert result["ok"] and result["summary"] == "A is done."
    for control in ({"action": "enter_execution"}, {"tool_calls": [{"name": "write"}]},
                    {"truncated": True}, {"finish_reason": "tool_calls"}):
        result = _compact((json.dumps({"handoff": "Keep going.", **control}), "stop"))
        assert not result["ok"] and not result["summary"]


@pytest.mark.parametrize("body", [
    ACTION, '{"action":"call_tool","reply":"not a handoff"}', '{"reply":"unfinished',
    '```json\n' + ACTION + '\n```', '{"reply":' + json.dumps(ACTION) + '}',
])
def test_invalid_handoff_never_becomes_prose(body):
    result = _compact((body, "stop"))
    assert not result["ok"] and result["summary"] == result["recovery"]["summary"] == ""
    assert result["fallbackReason"] == "schema_error"
    assert result["providerAttempts"] <= MAX_PROVIDER_ATTEMPTS


@pytest.mark.parametrize("rewrite", [
    ("有待核对的", "length"), ("", "length"), ("Looks complete.", ""),
    (ACTION, "stop"), ('{"reply":', "stop"), ('{"nodes":{}}', "stop"),
    ("   ", "stop"), ("```json\n\n```", "stop"), TimeoutError("timeout"),
])
def test_rejected_rewrite_keeps_the_complete_budgeted_draft(rewrite):
    result = _compact((DRAFT, "stop"), rewrite)
    assert result["ok"] and result["providerAttempts"] == 2
    assert result["summary"] == result["recovery"]["summary"] == DRAFT
    assert result["completeness"]["inlineSummaryComplete"]


def test_short_rewrite_uses_explicit_purpose_and_same_deadline():
    calls = []
    result = _compact((DRAFT, "stop"), ("一定要复验 B，再交付。", "stop"), calls=calls)
    assert result["summary"] == result["recovery"]["summary"] == "一定要复验 B，再交付。"
    assert [purpose for purpose, _, _ in calls] == ["summary", "summary"]


def test_page_recovery_and_optional_rewrite_share_attempt_budget():
    result = _compact((ACTION, "stop"), RuntimeError("HTTP 503 temporary"), (DRAFT, "stop"))
    assert result["providerAttempts"] == MAX_PROVIDER_ATTEMPTS
    assert result["ok"] and result["recovery"]["summary"] == DRAFT


@pytest.mark.parametrize("prefix", [(), ((DRAFT, "stop"),)])
def test_cancellation_propagates_after_usage_even_during_rewrite(prefix):
    receipts = []
    with pytest.raises(RuntimePlannerProviderCancelledError):
        _compact(*prefix, RuntimePlannerProviderCancelledError("stop"), receipts=receipts)
    assert len(receipts) == len(prefix) + 1


def test_prose_and_optional_narrative_fields_survive_without_punctuation_heuristics():
    prose = '保留示例 {"action":"enter_execution"} 以及 [待办]'
    need = {"name": "fixture", "detail": "next step"}
    result = _compact((json.dumps({"reply": prose, "guidanceNeed": need, "supersededSourceIds": []}), "stop"))
    assert result["summary"] == prose and result["_guidanceNeed"] == need
    assert _compact((prose, "stop"), mode="ordinary")["summary"] == prose
    assert _compact(("A 已完成，B 和", "stop"))["summary"] == "A 已完成，B 和"
    assert _compact(('{"summary":"Verified"}', "stop"), mode="ordinary")["summary"] == "Verified"
    assert _compact(('{"nodes":{}}', "stop"), mode="graph")["ok"]


def test_direct_text_callback_keeps_its_contract():
    result = compact_context(HISTORY, summarizer=lambda _: "Plain handoff", handoff=True, native_narrative=True)
    assert result["ok"] and result["summary"] == "Plain handoff"


@pytest.mark.parametrize("reason", ["length", None])
def test_streamed_page_recovery_records_both_physical_requests(run, monkeypatch, reason):
    monkeypatch.setattr(run.model.workers.catalog, "resolve_output_limit", lambda config: 4096, raising=False)

    def respond():
        first = len(run.calls) == 1
        yield {"choices": [{"delta": {"content": "A 已完成，B 和" if first else "继续核对 B"}, "finish_reason": None}]}
        if not first or reason:
            yield {"choices": [{"delta": {}, "finish_reason": reason if first else "stop"}]}
        yield {"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 4, "total_tokens": 24}}

    run.respond = respond
    compactor = RuntimePlannerCompactor()
    result = compactor.compact(
        HISTORY, {"handoff": True, "_nativeNarrative": True,
                  "_recordUsage": lambda prompt, usage: run.receipts.append(usage)},
        config=run.config, model=run.model, deadline=compactor.deadline(), capture_project_memory=False,
        project_root="", pending_writes=(), recovery_warning="", live_handles=set(),
        goal_bindings=(), goal_acceptances=(),
    )
    assert result["ok"] and result["summary"] == result["recovery"]["summary"] == "继续核对 B"
    assert len(run.calls) == result["providerAttempts"] == 2
    assert [usage["outputTokens"] for usage in run.receipts] == [4, 4]
    first, retry = run.ledger.read_rows()
    assert first["runtimePhase"] == retry["runtimePhase"] == "compaction"
    assert retry["retryOfLocalDispatchId"] == first["localDispatchId"]
