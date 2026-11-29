import pytest

from context_compaction import compact_context


def _compact(summarizer):
    return compact_context(
        [{"role": "assistant", "text": "The previous step is complete."}],
        handoff=True,
        native_narrative=True,
        summarizer=summarizer,
    )


@pytest.mark.parametrize("reply", [
    "A 已完成。B 待做 [保存]",
    'A 已完成。B 使用现有参数 {"value": 1}。',
    'B 的代码如下。\n```json\n{"value": 1}\n```',
])
def test_native_narrative_accepts_readable_prose_on_first_response(reply):
    result = _compact(lambda _prompt: reply)

    assert result["ok"] and result["providerAttempts"] == 1
    assert result["summary"] == reply


@pytest.mark.parametrize("rewrite_failure", [
    TimeoutError("model request timed out"),
    ConnectionError("connection reset"),
    {"nodes": {"invalid": {"status": "done"}}},
])
def test_failed_native_narrative_rewrite_keeps_first_valid_response(rewrite_failure):
    original = "第一项已完成。下一步核对归档，保存后继续。\n" + "A " * 15_000
    prompts = []

    def summarize(prompt):
        prompts.append(prompt)
        if len(prompts) == 1:
            return original
        if isinstance(rewrite_failure, Exception):
            raise rewrite_failure
        return rewrite_failure

    result = _compact(summarize)

    assert result["ok"] and result["providerAttempts"] == len(prompts) == 2
    assert result["summary"].startswith("第一项已完成。下一步核对归档，保存后继续。")
    assert len(result["summary"]) <= 30_000
    assert result["recovery"]["summary"] == original.strip()
    assert result["completeness"]["summarizerInputComplete"] is True
    assert "fallbackReason" not in result


def test_successful_native_narrative_rewrite_is_preferred():
    replies = iter(("A " * 16_000, "A 已完成，下一步保存。"))

    result = _compact(lambda _prompt: next(replies))

    assert result["ok"] and result["providerAttempts"] == 2
    assert result["summary"] == result["recovery"]["summary"] == "A 已完成，下一步保存。"
