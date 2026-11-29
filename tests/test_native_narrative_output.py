import json

import pytest

from agent_handoff_graph import apply_handoff_edits, serialize_handoff_graph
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
    scope = "待确认范围：Blue Orbit。"
    replies = iter(("A " * 16_000 + scope, scope + " 下一步保存。"))
    prompts = []

    def summarize(prompt):
        prompts.append(prompt)
        return next(replies)

    result = _compact(summarize)

    assert result["ok"] and result["providerAttempts"] == 2
    assert result["summary"] == result["recovery"]["summary"] == scope + " 下一步保存。"
    assert "all named pending candidates and their status" in prompts[1]
    assert scope in json.loads(prompts[1].split("\nPRIOR_HANDOFF=", 1)[1].split("\nPENDING_WRITES=", 1)[0])


def test_native_narrative_carries_unresolved_candidate_facts_into_each_page():
    evidence = [{"type": "receipt", "id": "historical-scan-receipt"}]
    prior_handoff = serialize_handoff_graph(apply_handoff_edits(None, {"nodes": {
        "outfit-scope": {"kind": "issue", "status": "open", "text": "Wardrobe selection is unresolved.",
                         "facts": [{"text": "Blue Orbit is an available uninstalled candidate.", "evidence": evidence}],
                         "evidence": evidence},
        "old-material": {"kind": "issue", "status": "closed", "text": "Old material question was resolved.",
                         "facts": [{"text": "Disused material scan details.", "evidence": evidence}],
                         "evidence": evidence},
    }}, fold=False))
    history = [{"role": "assistant", "text": f"Historical work batch {index}: " + "details " * 130}
               for index in range(36)]
    prompts = []

    def summarize(prompt):
        prompts.append(prompt)
        return "待确认范围：Blue Orbit（尚未加入衣柜）。"

    result = compact_context(history, summarizer=summarize, handoff=True, native_narrative=True,
                             prior_handoff=prior_handoff, real_context_limit=5400,
                             task_inputs=[{"id": "continue", "source": "user", "text": "继续"}])

    assert result["ok"] and len(prompts) > 1
    for index, prompt in enumerate(prompts):
        notes = json.loads(prompt.split("\nPRIOR_HANDOFF=", 1)[1].split("\nPENDING_WRITES=", 1)[0])
        assert "Blue Orbit" in notes
        assert "historical-scan-receipt" not in notes
        assert "List each by its exact name under pending confirmation or unfinished scope." in prompt
        assert "only when the user's explicit words authorize dropping or deferring" in prompt
        assert "a generic continuation request, or selecting the first item does not dismiss" in prompt
        if index == 0:
            assert "unresolved" in notes
            assert "Disused material scan details" not in notes
