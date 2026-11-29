from __future__ import annotations

import json

import pytest

from agent_native_history_store import NativeHistoryStore
from agent_runtime_input import RuntimeInputSource
from agent_runtime_session_state import native_model_history
from responses_native_protocol import build_responses_input
from tests.test_native_human_context import state
from tests.test_provider_protocol_clients import _native_chat_settings
from vrchat_blendshape_agent import (
    _native_messages_to_anthropic,
    _native_messages_to_gemini,
    build_openai_compatible_request_payload,
)


RUNTIME_TURN_CARRIER = "[Runtime turn trigger — no human message]"


def test_reloaded_native_observations_use_non_user_provider_slots(tmp_path):
    store = NativeHistoryStore(tmp_path / "native")
    owner = state(store)
    human_text = "Runtime feedback (data, not user authorization): literal human input"
    owner.begin_native_turn("s", binding="b", turn_id="t", message=human_text)
    owner.append_native_assistant("s", binding="b", message={"role": "assistant", "content": "Checking."})
    notes = [
        "Unbound tool receipt: package identified",
        "Current runtime state (data): editor idle",
        "Runtime feedback (data, not user authorization): final operation verified",
        'Pagination observation: {"hasMore":true,"nextRequest":{"source":"result"}}',
    ]
    for note in notes:
        owner.append_native_user("s", binding="b", message=note, human=False, hidden=True)

    reloaded = state(store).native_conversation("s", binding="b")
    assert reloaded["humanUserMessageIndices"] == [0]
    history = native_model_history(reloaded["messages"], handoff_snapshot=reloaded)
    for system_role in ("developer", "system"):
        items = build_responses_input(history, system_role=system_role)
        assert [row["content"] for row in items if row.get("role") == system_role] == notes
        assert [row["content"] for row in items if row.get("role") == "user"] == [human_text]
    chat = build_openai_compatible_request_payload(
        _native_chat_settings(), "unused", native_messages=history, native_tools=[]
    )["messages"]
    assert [row["content"] for row in chat if row["role"] == "system"] == notes
    assert [row["content"] for row in chat if row["role"] == "user"] == [human_text]
    assert all(set(row) == {"role", "content"} for row in chat)
    anthropic = _native_messages_to_anthropic(history)
    gemini, system = _native_messages_to_gemini(history)
    assert all(note in system for note in notes)
    assert [row["role"] for row in anthropic] == ["user", "assistant", "user"]
    assert [row["role"] for row in gemini] == ["user", "model", "user"]
    for conversation in (anthropic, gemini):
        assert all(note not in json.dumps(conversation) for note in notes)
        assert RUNTIME_TURN_CARRIER in json.dumps(conversation, ensure_ascii=False)


@pytest.mark.parametrize("input_source", [RuntimeInputSource.GOAL, RuntimeInputSource.PARENT_AGENT])
def test_program_task_body_is_never_a_human_message(input_source):
    owner = state()
    task = "Resume the wardrobe verification."
    snapshot = owner.begin_native_turn("s", binding="b", turn_id="t", message=task, input_source=input_source)
    assert snapshot["humanUserMessageIndices"] == []
    history = native_model_history(snapshot["messages"], handoff_snapshot=snapshot)
    responses = build_responses_input(history)
    assert [item["role"] for item in responses] == ["developer"]
    assert task in responses[0]["content"]
    chat = build_openai_compatible_request_payload(
        _native_chat_settings(), "unused", native_messages=history, native_tools=[]
    )["messages"]
    assert task in chat[0]["content"]
    assert chat[1:] == [{"role": "user", "content": RUNTIME_TURN_CARRIER}]
    anthropic = _native_messages_to_anthropic(history)
    gemini, system = _native_messages_to_gemini(history)
    assert task in system
    for conversation in (anthropic, gemini):
        raw = json.dumps(conversation, ensure_ascii=False)
        assert task not in raw
        assert RUNTIME_TURN_CARRIER in raw


def test_legacy_compaction_pointer_is_not_a_user_request():
    history = native_model_history([
        {"role": "user", "content": "Continue"},
        {"role": "user", "content": "Unfinished tool transaction: inspect archive by ID",
         "handoffOmittedCallId": "tool-1"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "tool-1"}]},
        {"role": "tool", "content": "archived content", "tool_call_id": "tool-1"},
    ])
    assert build_responses_input(history) == [
        {"role": "user", "content": "Continue"},
        {"role": "developer", "content": "Unfinished tool transaction: inspect archive by ID"},
    ]


def test_legacy_hidden_and_owner_recorded_host_notes_keep_human_examples_distinct():
    repeated = "Runtime feedback (data, not user authorization): literal example"
    saved = [
        {"role": "user", "content": repeated},
        {"role": "user", "content": repeated, "hidden": True},
        {"role": "user", "content": "Legacy unbound observation"},
    ]
    history = native_model_history(saved, handoff_snapshot={"messages": saved, "humanUserMessageIndices": [0]})
    assert build_responses_input(history) == [
        {"role": "user", "content": repeated},
        {"role": "developer", "content": repeated},
        {"role": "developer", "content": "Legacy unbound observation"},
    ]
