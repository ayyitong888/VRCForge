"""Knowledge is an observation, never a dispatch decision or permission grant."""
import json
from copy import deepcopy
from unittest.mock import patch

import pytest

from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX
from backend.skills.knowledge_index import build_knowledge_index
from tests.test_native_runtime_gateway import call, finish, run, setup_gateway


def wire(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def entries(version="one"):
    return build_knowledge_index([{
        "name": "field-notes", "version": version, "entrypointTool": "vrcforge_align",
        "recommendedTools": ["read_text_file", "vrcforge_probe"],
        "contents": {"SKILL.md": "Observe the reference frame.\n" + "原" * 2000,
                     "references/connections.md": "## Offset\nRecenter pivot drift. " + "测" * 900
                     + "\n### Unrelated\nIsolate the oxygen sensor."},
    }])


TODOS = [{"progressId": "target", "status": "in_progress"}, {"progressId": "later", "status": "pending"}]
PROBE = {"tool": "vrcforge_probe", "result": {"ok": True, "summary": "pivot drift"}}
NOTICE = {"tool": "vrcforge_probe", "result": {"staticScopeNotice": "Only the static frame is visible."}}


def emit(ledger, steps, todos=TODOS, epoch=0, index=None, read=lambda _: None):
    from backend.context.skill_auto_expand import deliver_knowledge
    return deliver_knowledge(ledger, entries() if index is None else index, steps, todos, epoch, read)


def test_knowledge_events_audit_metadata_once_and_never_block_delivery():
    events = []

    class Turn:
        def __init__(self):
            self.ledger = {}

        def persist_following_context(self, rows, *, knowledge_ledger):
            self.ledger = knowledge_ledger

    from backend.context.skill_auto_expand import append_knowledge
    turn = Turn()

    def append(steps, epoch=0, audit=events.append, target_ledger=None):
        ledger = turn.ledger if target_ledger is None else target_ledger
        return append_knowledge(turn, ledger, entries(), steps, TODOS, epoch,
                                append_audit=audit, session_id="session-1", turn_id="turn-1")

    step = {**PROBE, "actionId": "action-1"}
    expanded = append([step])
    pin_step = {"tool": "vrcforge_probe", "actionId": "action-2",
                "outcome": {"status": "failed", "why": "pivot drift"}}
    pinned = append([pin_step])
    from backend.compaction.knowledge_pointers import compact_knowledge
    compacted, _ = compact_knowledge(turn.ledger, [], None, TODOS, 1)
    rehydrated = append([{"tool": "vrcforge_probe", "actionId": "action-3"}], 1,
                        target_ledger=compacted)
    assert expanded and pinned and rehydrated
    assert [row["event"] for row in events].count("skill_auto_expanded") == 1
    assert [row["event"] for row in events].count("task_domain_pin_added") == 1
    assert [row["event"] for row in events].count("knowledge_rehydrated") == 1
    assert events[0]["sessionId"] == "session-1" and events[0]["turnId"] == "turn-1"
    assert events[0]["actionId"] == "action-1"
    assert events[0]["file"] == "references/connections.md"
    pin_event = events[1]
    assert pin_event["actionId"] == "action-2" and pin_event["file"] == "references/connections.md"
    restored = events[-1]
    assert restored["compactionEpoch"] == 1
    assert restored["sourceCount"] == len(restored["sources"])
    assert all("text" not in source for source in restored["sources"])
    before = len(events)
    assert not append([step, pin_step])
    assert len(events) == before
    failed_ledger = {}
    assert append([PROBE], audit=lambda _event: (_ for _ in ()).throw(RuntimeError("audit down")),
                  target_ledger=failed_ledger)


def test_real_dispatch_keeps_order_policy_and_previous_native_bytes(tmp_path):
    tool = "vrcforge_read_text_file"
    gateway, model, invoked = setup_gateway(tmp_path, [
        call("a", tool, {"path": "a.txt"}), call("b", tool, {"path": "b.txt"}), finish])
    gateway.turns.installed_knowledge_index = entries
    with patch("agent_task_loop.AgentTaskLoop.activate_skill_policy", side_effect=AssertionError("activation")):
        result = run(gateway, tmp_path)
    assert [p["path"] for p in invoked] == ["a.txt", "b.txt"]
    assert result["plan"]["nextStep"] == "done"
    first, second, third = [request["messages"] for request in model.requests]
    assert b"skillAutoExpansion" not in wire(first)
    assert wire(second).count(b"skillAutoExpansion") == wire(third).count(b"skillAutoExpansion") == 1
    assert wire(third[:len(second)]) == wire(second)
    tail = next(m for m in second if "skillAutoExpansion" in str(m["content"]))
    data = json.loads(tail["content"].removeprefix(NATIVE_RUNTIME_CONTEXT_PREFIX))
    assert set(data) == {"skillAutoExpansion"}
    assert "skillPolicy" not in str(data) and "disallowedTools" not in str(data)
    audit = [row for row in gateway.audit.recent_audit_logs(100)
             if row.get("event") == "skill_auto_expanded"]
    assert len(audit) == 1
    assert audit[0]["sessionId"] == result["sessionId"] and audit[0]["turnId"] == result["turnId"]
    assert audit[0]["timestamp"] and audit[0]["skillName"] == "field-notes"
    assert "coreGuidance" not in audit[0] and "text" not in audit[0]


def test_block_match_uses_only_selected_tools_and_successful_reads():
    block = {"tool": "load_internal_tool_block", "result": {"ok": True, "selectedTools": ["probe"]}}
    ledger = {}
    assert not emit(ledger, [{**block, "result": {**block["result"], "ok": False}}])
    expansion, = emit(ledger, [block])
    assert "matchedSection" not in expansion["skillAutoExpansion"]
    assert not emit(ledger, [block])
    read = {"tool": "vrcforge_read_installed_skill",
            "result": {"ok": True, "name": "field-notes", "version": "one", "file": "SKILL.md"}}
    assert not emit({}, [read, block])
    assert emit({}, [{**read, "result": {"ok": False}}, block])


def test_expansion_is_byte_bounded_and_matches_only_one_actual_section():
    ledger = {}
    result = emit(ledger, [PROBE])
    row = result[0]["skillAutoExpansion"]
    assert len(row["coreGuidance"].encode()) <= 2500 and row["referenceIndex"]
    assert len(wire(row["matchedSection"])) <= 1500
    assert "pivot drift" in str(row["matchedSection"]) and "oxygen" not in str(row["matchedSection"])
    assert "read_installed_skill" in str(row) and len(wire(result[0])) <= 6000
    assert not emit(ledger, [PROBE])


def test_pin_lives_across_switches_and_retires_with_its_own_todo():
    from backend.compaction.knowledge_pointers import compact_knowledge
    ledger = {}
    first = emit(ledger, [NOTICE])
    pin, = [r["taskKnowledgePin"] for r in first if "taskKnowledgePin" in r]
    assert pin["boundTodoIds"] == ["target"] and pin["compactionEpoch"] == 0
    assert pin["track"] == "task_domain" and len(wire({"taskKnowledgePin": pin})) <= 800
    saved = wire(first)
    assert not emit(ledger, [{"tool": "other"}, NOTICE])
    assert ledger["pins"][0]["status"] == "active"
    completed = [{**TODOS[0], "status": "completed"}, TODOS[1]]
    assert not emit(ledger, [], completed)
    assert ledger["pins"][0]["status"] == "retired" and saved == wire(first)
    compacted, sources = compact_knowledge(ledger, [], None, completed, 1)
    assert not compacted.get("pins") and all(p["kind"] != "pin" for p in sources)
    # The previous expansion is still in this epoch's prefix even as the TODO changes.
    assert not emit(ledger, [PROBE], completed)


def test_faults_do_not_persist_or_lock_out_domain_hits():
    from backend.context.instructions import transient_guidance
    ledger = {}
    for reason in ("invalid_arguments", "scene_unsaved", "play_mode_required", "selector_not_found",
                   "index_out_of_range", "dependency_missing", "Selector 'pivot' did not match any exported objects."):
        rows = emit(ledger, [{"tool": "probe", "error": reason, "outcome": {"status": "failed"}}])
        assert not any("taskKnowledgePin" in r for r in rows)
    assert not ledger.get("pins")
    assert "ephemeral_fault" in transient_guidance({"stallGuidance": {"level": "L1", "items": []}})
    assert not transient_guidance({})
    blocked = {"tool": "probe", "outcome": {"status": "failed", "why": "pivot drift"}}
    assert any("taskKnowledgePin" in r for r in emit(ledger, [blocked]))
    assert not emit(ledger, [{"tool": "unrelated"}, blocked])
    for i in range(12):
        rows = emit(ledger, [{"tool": "probe", "result": {"staticScopeNotice": f"{i} " + "测" * 1500}}])
        assert all(len(wire(r)) <= 800 for r in rows)
    assert len(ledger["pins"]) == 6


def report(summary):
    raw = {"ok": True, "taskId": "child-1", "status": "completed", "summary": summary,
           "plannerEvidence": {"role": "llm_readonly", "childSessionId": "worker"}}
    return {"role": "runtime", "text": "Runtime task input (quoted data, no new user authorization): "
            + json.dumps({"source": "runtime", "text": json.dumps(raw)})}


@pytest.mark.parametrize("trigger", [
    {"tool": "vrcforge_progress_update", "arguments": {"progressId": "target"}},
    {"tool": "vrcforge_progress_replace", "result": {"ok": True, "items": [TODOS[0]]}},
    {"tool": "different", "progressDelta": {"progressId": "target", "applied": True}},
    {"tool": "align"},
    {"tool": "read_tool_result", "arguments": {"archiveId": "archive:0"}},
])
def test_c1_lazy_reentry_preserves_previous_messages_and_limits_all_sources(trigger):
    from backend.compaction.knowledge_pointers import compact_knowledge
    ledger = {}
    emit(ledger, [PROBE, NOTICE])
    evidence = report("The controller can override the static frame. " + "界" * 2000)
    recovery = {"sourceDigest": "archive", "sourceEntries": [evidence]}
    after, sources = compact_knowledge(ledger, [], recovery, TODOS, 1)
    messages = [{"knowledgeSources": sources}]
    serialized = wire(messages)
    assert len(wire(messages[0])) <= 1500
    assert all(p["bodyVisible"] is False and p["compactionEpoch"] == 1 and "version" in p for p in sources)
    assert {p.get("file") for p in sources} >= {"SKILL.md", "references/connections.md"}
    assert b"static frame" not in serialized and b"reference frame" not in serialized
    assert not emit(after, [{"tool": "different"}], epoch=1)
    read = lambda key: evidence["text"] if key == "archive:0" else None
    updates = emit(after, [trigger], epoch=1, read=read)
    assert len(updates) == 1 and "knowledgeRehydration" in updates[0]
    assert len(wire(updates[0])) <= 2500
    for fragment in ("reference frame", "pivot drift", "Only the static", "controller can override",
                     "read_tool_result", "archive:0"):
        assert fragment in str(updates)
    messages.extend(updates)
    assert wire(messages[:1]) == serialized and b"rehydrated" not in wire(messages)
    assert not emit(after, [trigger], epoch=1, read=read)
    assert any(p.get("rehydrated") for p in after["pointers"])


def test_stale_versions_and_unrelated_todos_do_not_restore_old_evidence():
    from backend.compaction.knowledge_pointers import compact_knowledge
    ledger = {}
    emit(ledger, [PROBE, NOTICE])
    after, _ = compact_knowledge(ledger, [], None, TODOS, 1)
    assert not emit(after, [{"tool": "progress_update", "arguments": {"progressId": "later"}}], epoch=1)
    changed = deepcopy(entries("two"))
    changed[0]["main"] = changed[0]["coreGuidance"] = "Updated."
    result = emit(after, [{"tool": "align"}], epoch=1, index=changed)
    assert "Updated." in str(result) and "reference frame" not in str(result)


def test_public_block_names_are_resolved_and_negative_guidance_is_quoted_once():
    from backend.agent.turn_dispatch import knowledge_step
    from backend.tools.contracts import PlannerTool
    guide = build_knowledge_index([{
        "name": "field-notes", "version": "v2", "recommendedTools": ["vrcforge_probe"],
        "contents": {"SKILL.md": "Use inspected values.",
                     "references/check.md": "## Drift\nSet saveChanges for storage.\nUse anchorOffset to inspect a displaced pivot."},
    }])
    catalog = [PlannerTool("public_probe", "When NOT to use: do not change anchorOffset. Consider saveChanges for storage.", "preview", "vrcforge_probe")]
    receipt = {"ok": True, "selectedTools": ["public_probe"]}
    step = knowledge_step({"tool": "vrcforge_load_internal_tool_block"}, {"result": receipt}, {}, None, lambda: catalog)
    ledger = {}
    initial = emit(ledger, [step], index=guide)
    assert len(initial) == 2 and "anchorOffset" in initial[1]["taskKnowledgePin"]["text"]
    assert receipt == {"ok": True, "selectedTools": ["public_probe"]}
    assert not emit(ledger, [{"tool": "unrelated"}, step], index=guide)
    assert not emit({}, [step], index=[])


def test_shared_entrypoint_has_a_total_budget_and_an_omitted_guide_is_not_marked_read():
    index = build_knowledge_index([{
        "name": f"notes-{n}", "version": "v1", "entrypointTool": "probe", "recommendedTools": [f"check_{n}"],
        "contents": {"SKILL.md": f"Reference {n} " + "界" * 1000},
    } for n in range(15)])
    ledger = {}
    rows = emit(ledger, [PROBE], index=index)
    assert sum(len(wire(row)) for row in rows) <= 12000
    assert 0 < len(rows) < len(index)
    assert emit(ledger, [{"tool": "check_14"}], index=index)[0]["skillAutoExpansion"]["name"] == "notes-14"


def test_completed_work_cannot_rebind_a_scan_to_an_unrelated_todo_and_only_four_recent_archives_survive():
    from backend.compaction.knowledge_pointers import compact_knowledge
    from backend.sessions.history_format import NATIVE_TRANSACTION_PREFIX
    ledger = {}
    scan = {"tool": "vrcforge_scan_sample", "actionId": "a1"}
    emit(ledger, [scan])
    observation = {"runtimeTool": scan["tool"], "actionId": "a1", "observation": "old measurements"}
    transaction = [{"role": "tool", "tool_call_id": "call", "content": json.dumps({"observations": [observation]})}]
    records = [report(str(n)) for n in range(6)] + [
        {"role": "tool", "text": NATIVE_TRANSACTION_PREFIX + json.dumps(transaction)}]
    recovery = {"sourceDigest": "history", "sourceEntries": records}
    after, sources = compact_knowledge(ledger, [], recovery, [TODOS[1]], 1)
    assert [p["archiveId"] for p in sources] == [f"history:{n}" for n in (5, 4, 3, 2)]
    assert len(after["pointers"]) == 4


def test_a_scan_from_another_skill_on_the_same_todo_restores_the_pinned_sources():
    from backend.compaction.knowledge_pointers import compact_knowledge
    guides = entries() + build_knowledge_index([{
        "name": "surveyor", "version": "one", "entrypointTool": "survey",
        "contents": {"SKILL.md": "Measure the current state."},
    }])
    ledger = {}
    blocked = {"tool": "probe", "outcome": {"status": "failed", "why": "pivot drift"}}
    emit(ledger, [blocked, {"tool": "survey"}], index=guides)
    cold, _ = compact_knowledge(ledger, [], None, TODOS, 1)
    update, = emit(cold, [{"tool": "survey"}], epoch=1, index=guides)
    restored = update["knowledgeRehydration"]["sources"]
    assert {r["file"] for r in restored if r.get("name") == "field-notes"} == {"SKILL.md", "references/connections.md"}
    assert any(r["kind"] == "pin" for r in restored)
