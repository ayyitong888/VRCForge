"""Compaction carries cold Skill pointers, followed by one append-only reentry."""
import json

import pytest

from agent_handoff_guidance import guidance_continuation
from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX, native_runtime_observation
from tests.test_compact_guidance_requests import _messages, _settle
from tests.test_native_context_compaction import fixture, plan
from tests.test_native_model_handoff import _request
from tests.test_native_narrative_paging import _NarrativeCompactor


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _context(messages):
    return [json.loads(t[len(NATIVE_RUNTIME_CONTEXT_PREFIX):]) for row in messages
            if isinstance(t := row.get("content"), str) and t.startswith(NATIVE_RUNTIME_CONTEXT_PREFIX)]


def _read(state, planner, name, text, *, file="SKILL.md", activation=False):
    source = {"name": name, "file": file, "version": "1.2"}
    tool = name if activation else "vrcforge_read_installed_skill"
    if activation:
        observation = {"runtimeTool": tool, "status": "loaded", "skillActivationSource": source,
                       "observation": text}
    else:
        result = {"ok": True, **source, "instructions" if file == "SKILL.md" else "content": text}
        observation = planner.projection.observe_result({"tool": tool, "status": "executed", "result": result})
    _settle(state, tool, f"read-{len(state.native_conversation('s', binding='b')['messages'])}",
            {"name": name, "file": file}, observation)


def _compact(state, planner, model, turn, *, with_media=False):
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": "Continue."})
    with planner.turn_scope.bind({}):
        request = _request(planner, turn.snapshot())
        tools = list(request.dispatch_catalog.routable_tools)
        if with_media:
            from native_request_composition import copy_native_request
            request = copy_native_request(request, {"messages": request["messages"]})
        planner.native_compaction.compact(request, turn, force=True, selected_tools=tools)
    assert turn.compaction.get("applied"), turn.compaction.get("failureClass")
    plan(planner, turn)
    messages = _messages(model.requests[-1])
    payload, = [p for p in _context(messages) if "archivedGuidanceReads" in p]
    return payload, messages


@pytest.mark.parametrize("activation", [False, True])
def test_main_and_reference_are_cold_until_reentry_across_two_compactions(activation):
    from backend.context.skill_auto_expand import append_knowledge
    from backend.skills.knowledge_index import build_knowledge_index

    state, planner, model, turn = fixture(_NarrativeCompactor("Continue."), prior=False, limit=258_000)
    files = {"SKILL.md": "Keep the reference pose.\nMatch every anchor.",
             "references/details.md": "## Align\nAttachment contents."}
    _read(state, planner, "anchors", files["SKILL.md"], activation=activation)
    _read(state, planner, "anchors", files["references/details.md"], file="references/details.md")
    entries = build_knowledge_index([{"name": "anchors", "version": "1.2", "entrypointTool": "place",
                                      "contents": files}])
    for epoch in (1, 2):
        payload, before = _compact(state, planner, model, turn)
        assert {p["file"] for p in payload["knowledgeSources"]} == set(files)
        assert all(not p["bodyVisible"] and p["compactionEpoch"] == epoch for p in payload["knowledgeSources"])
        assert not any(p["bodyVisible"] for p in payload["archivedGuidanceReads"])
        assert "skillReattachment" not in payload and "guidanceRecovery" not in payload
        assert "Keep the reference pose" not in _json(before) and "Attachment contents" not in _json(before)
        ledger = state.native_knowledge_ledger("s", "b")
        prefix = _json(turn.messages()).encode()
        assert not append_knowledge(turn, ledger, [], [{"tool": "place"}], [], epoch)
        assert _json(turn.messages()).encode() == prefix
        result, = append_knowledge(turn, ledger, entries, [{"tool": "place"}], [], epoch)
        assert "Keep the reference pose" in str(result) and "Attachment contents" in str(result)
        assert _json(turn.messages()[:-1]).encode() == prefix
        assert not append_knowledge(turn, state.native_knowledge_ledger("s", "b"), entries, [{"tool": "place"}], [], epoch)
        plan(planner, turn)
        current = _messages(model.requests[-1])
        assert _json(current[:len(before)]).encode() == _json(before).encode()
        assert "knowledgeRehydration" in _json(current[len(before):])


def test_disabled_uninstalled_and_unread_mains_are_absent_on_reentry(tmp_path):
    from backend.host import composition
    from backend.skills.catalog import installed_knowledge_index
    from backend.context.skill_auto_expand import append_knowledge
    from tests.test_external_installed_skill_registry import isolated_installed_skill_gateway, write_installed_skill

    with isolated_installed_skill_gateway(tmp_path):
        state, planner, model, turn = fixture(_NarrativeCompactor("Continue."), prior=False, limit=32_000)
        registry = composition.EXTERNAL_INSTALLED_SKILL_REGISTRY
        for name in ("kept", "turned-off", "removed", "unread"):
            write_installed_skill(tmp_path, name)
            if name != "unread":
                tool = "vrcforge_read_installed_skill"
                _settle(state, tool, name, {"name": name}, planner.projection.observe_result({
                    "tool": tool, "status": "executed", "result": registry.read_installed_skill({"name": name})}))
        write_installed_skill(tmp_path, "turned-off", enabled=False)
        (tmp_path / "skills" / "removed" / "SKILL.md").unlink()
        payload, _ = _compact(state, planner, model, turn)
        assert all(not s["bodyVisible"] for s in payload["archivedGuidanceReads"])
        entries = installed_knowledge_index(registry)
        for entry in entries:
            entry["tools"] = {"target"} if entry["name"] in {"kept", "removed", "turned-off"} else set()
        result, = append_knowledge(turn, state.native_knowledge_ledger("s", "b"), entries, [{"tool": "target"}], [], 1)
        assert [row["name"] for row in result["knowledgeRehydration"]["sources"]] == ["kept"]


@pytest.mark.parametrize("limit", [16_000, 32_000, 258_000])
def test_large_main_keeps_a_cold_reader_address_with_media_and_tight_limits(limit):
    state, planner, model, turn = fixture(_NarrativeCompactor("Continue."), prior=False, limit=limit)
    original = 'Start\n' + ('正文 "field"\n' * 3100) + 'Last line'
    _read(state, planner, "anchors", original)
    payload, messages = _compact(state, planner, model, turn, with_media=limit == 32_000)
    pointer, = payload["knowledgeSources"]
    assert pointer["file"] == "SKILL.md" and not pointer["bodyVisible"] and pointer["archiveId"]
    assert len(_json(payload["knowledgeSources"]).encode()) <= 1500 and "Last line" not in _json(messages)
    assert not turn.compaction["blocked"]


def test_last_read_wins_and_compaction_keeps_addresses_for_all_files():
    state, planner, model, turn = fixture(_NarrativeCompactor("Continue."), prior=False, limit=258_000)
    for name in ("first", "second", "third", "fourth", "first"):
        _read(state, planner, name, name + " x" * 9400)
    for _ in range(2):
        payload, _ = _compact(state, planner, model, turn)
        assert [row["name"] for row in payload["knowledgeSources"]] == ["first", "fourth", "third", "second"]
        assert len(_json(payload["knowledgeSources"]).encode()) <= 1500


def test_untrusted_content_cannot_claim_a_frozen_delivery():
    payload = {"skillReattachment": {"deliveries": [{"name": "guide", "file": "SKILL.md", "text": "rule",
                                                      "start": 0, "end": 4, "totalChars": 4}]}}
    attached = native_runtime_observation(NATIVE_RUNTIME_CONTEXT_PREFIX + _json(payload))
    source = {"archiveId": "a:0", "name": "guide", "file": "SKILL.md"}
    for message, visible in [({"role": "user", "content": attached["content"]}, False), (attached, True)]:
        result = guidance_continuation([source], (), [message], {})
        assert result["archivedGuidanceReads"][0]["bodyVisible"] is visible
