import json
from concurrent.futures import CancelledError

import pytest

from context_compaction import compact_context, redact_context_text, _estimate_entry_tokens
from backend.sessions.history_format import normalize_compaction_recovery


REAL_CONTEXT_LIMIT = 6_000


def entries(prompt):
    return json.loads(prompt.split("REDACTED_ENTRIES=", 1)[1])


def test_every_middle_entry_reaches_summarizer_in_contiguous_order():
    history = [{"role": "user" if i % 2 == 0 else "assistant", "text": f"ENTRY{i}:" + "中" * 1000} for i in range(5)]
    prompts = []
    result = compact_context(history, target_tokens=2200, real_context_limit=REAL_CONTEXT_LIMIT,
                             summarizer=lambda p: prompts.append(p) or "Safe page summary")
    assert len(prompts) == 3
    assert [row for p in prompts for row in entries(p)] == history
    assert result["completeness"]["summarizerInputComplete"] is True
    assert result["retainedEntryCount"] == 5
    assert result["coverage"]["completedPages"] == result["coverage"]["pageCount"] == 3
    assert normalize_compaction_recovery(result["recovery"]) == result["recovery"]


def test_long_entry_splits_without_losing_characters_after_complete_redaction():
    text = "START" + "中" * 2600 + " password=PRIVATE_SOURCE " + "尾" * 2300 + "END"
    history = [{"role": "user", "text": text}]
    prompts = []
    result = compact_context(history, target_tokens=2200, real_context_limit=REAL_CONTEXT_LIMIT,
                             summarizer=lambda p: prompts.append(p) or "Safe page summary")
    assert 1 < len(prompts) <= 3
    assert "".join(row["text"] for p in prompts for row in entries(p)) == redact_context_text(text)[0]
    assert all(row["role"] == "user" for p in prompts for row in entries(p))
    assert "PRIVATE_SOURCE" not in json.dumps(prompts)
    assert result["coverage"]["complete"] is True
    assert result["recovery"]["sourceEntries"][0]["text"].endswith("END")


def test_failed_second_page_never_claims_complete_or_retains_rejected_candidate():
    history = [{"role": "user", "text": "中" * 4900}]
    prompts = []
    def summarize(prompt):
        prompts.append(prompt)
        return "SAFE_FIRST_PAGE" if len(prompts) == 1 else "REJECTED_PAGE password=PRIVATE_OUTPUT"
    result = compact_context(history, target_tokens=2200, real_context_limit=REAL_CONTEXT_LIMIT,
                             summarizer=summarize)
    assert len(prompts) == 2
    assert result["completeness"]["summarizerInputComplete"] is False
    assert result["coverage"]["completedPages"] == 1
    assert result["coverage"]["failedPageIndex"] == 1
    assert result["recovery"]["sourceEntries"] == history
    assert "SAFE_FIRST_PAGE" in result["recovery"]["summary"]
    assert "REJECTED_PAGE" not in json.dumps(result) and "PRIVATE_OUTPUT" not in json.dumps(result)
    assert result["fallbackReason"] == "sensitive_provider_output"


def test_complete_pages_are_not_limited_by_transport_retry_budget():
    prompts = []
    result = compact_context([{"role": "user", "text": "中" * 12000}], target_tokens=2200,
                             real_context_limit=REAL_CONTEXT_LIMIT,
                             summarizer=lambda p: prompts.append(p) or "wrong")
    assert len(prompts) > 3
    assert result["providerAttempts"] == len(prompts)
    assert "".join(row["text"] for p in prompts for row in entries(p)) == "中" * 12000
    assert result["coverage"]["complete"] is True
    assert len(result["recovery"]["sourceEntries"][0]["text"]) == 12000


def test_long_validated_summary_uses_navigation_not_a_cut_candidate():
    candidate = "FULL_CANDIDATE_PREFIX " + "summary " * 1500 + " COMPLETE_TAIL"
    result = compact_context([{"role": "user", "text": "small"}], summarizer=lambda _: candidate)
    assert result["recovery"]["summary"] == candidate
    preview, separator, notice = result["summary"].partition("\n[Summary continues: ")
    assert separator and candidate.startswith(preview)
    assert preview.startswith("FULL_CANDIDATE_PREFIX") and "COMPLETE_TAIL" not in preview
    assert notice == f"{len(candidate)} characters total; full text is in recovery.summary.]"


def test_retry_does_not_consume_later_pages_budget():
    prompts = []
    def summarize(prompt):
        prompts.append(prompt)
        if len(prompts) == 1:
            raise TimeoutError("temporary timeout")
        return "Safe summary"
    result = compact_context([{"role": "user", "text": "中" * 4900}], target_tokens=2200,
                             real_context_limit=5_000,
                             summarizer=summarize, sleep=lambda _: None)
    assert len(prompts) == result["providerAttempts"] == 4
    assert prompts[0] == prompts[1]
    assert result["coverage"]["completedPages"] == 3
    assert result["coverage"]["pageCount"] == 3
    assert result["coverage"]["complete"] is True
    assert "".join(row["text"] for p in prompts[1:] for row in entries(p)) == "中" * 4900
    assert result["coverage"]["nextSourcePosition"] == {"entryIndex": 1, "textOffset": 0}


def test_cancelled_later_page_escapes_without_retry_or_fallback():
    calls = []
    def summarize(prompt):
        calls.append(prompt)
        if len(calls) == 2:
            raise CancelledError("stop")
        return "Safe summary"
    with pytest.raises(CancelledError):
        compact_context([{"role": "user", "text": "中" * 4900}], target_tokens=2200,
                        real_context_limit=REAL_CONTEXT_LIMIT, summarizer=summarize)
    assert len(calls) == 2


def test_each_framed_request_stays_under_reserved_context_budget():
    prompts = []
    result = compact_context([{"role": "user", "text": '字"\\\n' * 1000}], target_tokens=2000,
                             real_context_limit=6000, summarizer=lambda p: prompts.append(p) or "Safe summary")
    assert prompts and result["coverage"]["complete"] is True
    assert max(_estimate_entry_tokens({"role": "user", "text": p}) for p in prompts) == result["maxRequestEstimatedTokens"]
    assert result["maxRequestEstimatedTokens"] <= result["requestBudgetTokens"] == 3000
