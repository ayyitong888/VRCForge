import json
import re

from agent_native_history_store import NativeHistoryStore
from agent_runtime_session_state import native_model_history
from context_compaction import MODEL_HANDOFF_PREFIX, compact_context
from backend.context.attachments import _bind_native_image_blocks
from tests.test_native_context_compaction import fixture
from tests.test_native_model_handoff import _request


def _quotes(prompt):
    return json.loads(prompt.split("\nTASK_INPUTS=", 1)[1].split("\nPRIOR_HANDOFF=", 1)[0])


def test_native_handoff_orders_recent_inputs_and_keeps_source_links():
    prompts = []
    latest = "进度到哪了？"
    request = "整理季度报告的关键变化，并给出一页摘要。"
    prior = "助手建议把收入变化改成季度表格。"
    result = compact_context(
        [{"role": "assistant", "text": MODEL_HANDOFF_PREFIX + prior}],
        handoff=True,
        native_narrative=True,
        prior_handoff=prior,
        task_inputs=[
            {
                "id": "goal-message",
                "source": "user",
                "text": request,
                "recordIndex": 40,
            },
            {
                "id": "status-message",
                "source": "user",
                "text": latest,
                "previousReply": "assistant-status-reply",
                "latestUser": True,
                "recordIndex": 42,
            },
        ],
        summarizer=lambda prompt: prompts.append(prompt) or "handoff captured",
    )

    assert result["ok"] and len(prompts) == 1
    prompt = prompts[0]
    sources = json.loads(prompt.split("\nUSER_SOURCES=", 1)[1].split("\nTASK_INPUTS=", 1)[0])
    task_inputs = json.loads(prompt.split("\nTASK_INPUTS=", 1)[1].split("\nPRIOR_HANDOFF=", 1)[0])
    redacted_entries = json.loads(prompt.split("\nREDACTED_ENTRIES=", 1)[1])

    assert [row["messageId"] for row in sources] == ["status-message", "goal-message"]
    assert sources[0]["latestUser"] is True
    assert sources[0]["previousReply"] == "assistant-status-reply"
    assert [row["quoteIndex"] for row in sources] == [0, 1]
    assert task_inputs == [latest, request]
    assert any(row["role"] == "assistant" and prior in row["text"] for row in redacted_entries)


class _NarrativeCompactor:
    def __init__(self, prose):
        self.prose = prose
        self.prompts = []

    def compact(self, history, metadata):
        def summarize(prompt):
            self.prompts.append(prompt)
            return self.prose

        return compact_context(
            history, summarizer=summarize, handoff=True, native_narrative=metadata["_nativeNarrative"],
            prior_handoff=metadata["_priorHandoff"], prior_narrative=metadata["_priorNarrative"],
            recovery_history=metadata["_recoveryHistory"], handoff_archive_indices=metadata["_handoffArchiveIndices"],
            task_inputs=metadata["_handoffTaskInputs"], real_context_limit=metadata["realContextLimit"],
            prior_guidance=metadata["_priorGuidance"], retained_tail_messages=metadata["_handoffTailMessages"],
        )


def test_direct_narrative_compactor_keeps_oversize_source_in_its_existing_recovery():
    prompt = []
    raw = "帮我查一下组件为什么无法启动？\n" + "原始故障日志" * 18000
    result = compact_context(
        [{"role": "assistant", "text": "Previous diagnostic."}],
        handoff=True, native_narrative=True, real_context_limit=16000,
        task_inputs=[{"id": "question", "source": "user", "text": raw}],
        summarizer=lambda text: prompt.append(text) or "继续检查组件无法启动的原因。",
    )
    assert result["ok"] and result["providerAttempts"] == 1
    [quote] = _quotes(prompt[0])
    assert quote.startswith("帮我查一下组件为什么无法启动？\n")
    assert len(quote) < 300 and "archiveId=" in quote
    digest, index = re.search(r'archiveId="([0-9a-f]+):(\d+)"', quote).groups()
    assert result["recovery"]["sourceDigest"] == digest
    assert result["recovery"]["sourceEntries"][int(index)]["text"] == raw


def test_oversized_native_input_preserves_a_fixed_excerpt_and_the_full_file(tmp_path):
    question = "请根据日志判断哪个组件没有启动。"
    log = "".join(f"ERROR event {index} 原始故障细节\r\n" for index in range(4200))
    message = question + "\r\n" + log
    store = NativeHistoryStore(tmp_path / "history")
    compactor = _NarrativeCompactor(question)
    _, planner, _, turn = fixture(compactor, current=message, limit=16000, store=store)
    with planner.turn_scope.bind({}):
        planner.native_compaction.compact(_request(planner, turn.snapshot()), turn, force=True)
    assert turn.compaction["applied"] is True and turn.compaction["pressure"] is False
    assert turn.compaction["afterTokens"] < turn.compaction["triggerTokens"]
    quotes = [quote for prompt in compactor.prompts for quote in _quotes(prompt) if question in quote]
    assert len(quotes) == 1 and "pasted-text-1.txt" in quotes[0]
    assert quotes[0].startswith(message[:180] + "…")
    assert "ERROR event 20 " not in "".join(compactor.prompts)
    saved = turn.snapshot()
    model_history = native_model_history(saved["messages"], handoff_snapshot=saved)
    assert any(row["content"] == MODEL_HANDOFF_PREFIX + question for row in model_history)
    assert any("pasted-text-1.txt" in row["content"] for row in model_history)
    assert message.encode("utf-8") in [entry.read_bytes() for entry in store.directory.glob("*.attachments/*.txt")]


def test_paste_reference_and_direct_image_stay_on_the_same_active_user_message(tmp_path):
    user_text = "Read these together\n" + "log entry\n" * 1000
    fixture_store = NativeHistoryStore(tmp_path / "history")
    _, _, _, turn = fixture(prior=False, current=user_text, store=fixture_store)
    snapshot = turn.snapshot()
    observe = {"turn": {"directImageInput": True, "attachments": [{"dataUrl": "data:image/png;base64,YQ=="}]}}
    outgoing = _bind_native_image_blocks({"messages": snapshot["messages"]}, observe, user_text,
                                         message_index=snapshot["activeTurnStart"])
    message = outgoing["messages"][snapshot["activeTurnStart"]]["content"]
    assert [part["type"] for part in message] == ["text", "image_url"]
    assert "pasted-text-1.txt" in message[0]["text"] and user_text not in message[0]["text"]


def test_many_ordinary_quotes_stay_one_per_page_set_then_fit_below_read_only(tmp_path):
    store = NativeHistoryStore(tmp_path / "history")
    compactor = _NarrativeCompactor("接下来继续核对构建日志。")
    state, planner, _, turn = fixture(compactor, prior=False, current="请保留构建结果。", limit=16000, store=store)
    ordinary = [f"第 {index:02d} 条正常留言 " + "重复的是测试数据而不是附件" * 36 for index in range(60)]
    for index, quote in enumerate(ordinary):
        state.append_native_user("s", binding="b", input_id=f"note-{index}", message=quote)
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": "已经检查第一轮资产。"})
    with planner.turn_scope.bind({}):
        planner.native_compaction.compact(_request(planner, turn.snapshot()), turn, force=True)

    assert len(compactor.prompts) >= 2
    quoted = [quote for prompt in compactor.prompts for quote in _quotes(prompt)]
    assert quoted == [*reversed(ordinary), "请保留构建结果。"]
    assert turn.compaction["applied"] is True and turn.compaction["pressure"] is False
    assert turn.compaction["afterTokens"] < turn.compaction["triggerTokens"]
    saved = turn.snapshot()
    projected = native_model_history(saved["messages"], handoff_snapshot=saved)
    assert sum("earlier-user-messages.txt" in row["content"] for row in projected) == 1
    assert any(ordinary[-1] in row["content"] for row in projected)
    [group] = [entry.read_bytes().decode("utf-8") for entry in store.directory.glob("*.attachments/*.txt")]
    assert ordinary[0] in group and ordinary[-1] not in group
    archived = [int(index) for index in re.findall(r"\[User message note-(\d+)\]", group)]
    assert len(archived) > 1 and archived == sorted(archived)
